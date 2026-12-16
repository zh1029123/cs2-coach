"""Cloud staging inbox for demo uploads.

Clients upload chunks here (the cloud's inbound direction is fast), the home server pulls the
assembled file in the background (the outbound direction is the slow 4 Mbps link) and deletes it
as soon as the copy is verified. Token protected, size capped; incomplete uploads expire, accepted files wait for acknowledgement.

Run with: uvicorn app:app --host 0.0.0.0 --port 80
"""

import fcntl
from functools import wraps
from contextlib import contextmanager

import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import threading
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

ROOT = Path(os.environ.get("INBOX_ROOT", "/srv/coach-inbox"))
KNOWN_PATH = ROOT / ".known.json"        # 本机已入库 Demo 的来源哈希表，由本机拉取服务上报
TOKEN = os.environ.get("COACH_ADMIN_TOKEN", "")
MAX_FILE = int(os.environ.get("INBOX_MAX_FILE", str(4 * 1024 ** 3)))
MAX_TOTAL = int(os.environ.get("INBOX_MAX_TOTAL", str(5 * 1024 ** 3)))
MAX_UPLOADS = int(os.environ.get("INBOX_MAX_UPLOADS", "32"))
TTL_SECONDS = int(os.environ.get("INBOX_TTL_SECONDS", str(6 * 3600)))
CHUNK_LIMIT = int(os.environ.get("INBOX_MAX_CHUNK", str(32 * 1024 ** 2)))
KNOWN_LIMIT = 20000
NAME_RE = re.compile(r"[A-Za-z0-9._\- \u4e00-\u9fff]{1,120}")
FAILS: dict[str, list[float]] = {}
FAIL_LIMIT, FAIL_WINDOW = 5, 900

@asynccontextmanager
async def lifespan(application):
    ROOT.mkdir(parents=True, exist_ok=True)
    stop = threading.Event()
    thread = threading.Thread(target=cleanup_loop, args=(stop,), daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        await run_in_threadpool(thread.join)


app = FastAPI(title="cs2-coach inbox", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
                   allow_headers=["Content-Type", "X-Coach-Token", "Range"], expose_headers=["ETag"])


def folder(upload_id):
    if not re.fullmatch(r"[a-f0-9]{32}", upload_id):
        raise HTTPException(404, detail="上传任务不存在")
    return ROOT / upload_id


def meta_path(upload_id):
    return folder(upload_id) / "meta.json"


def read_meta(upload_id):
    try:
        return json.loads(meta_path(upload_id).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def write_meta(upload_id, data):
    path = meta_path(upload_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        stream.write(json.dumps(data, ensure_ascii=False, indent=1))
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)
    sync_directory(path.parent)
    sync_directory(ROOT)


def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


@contextmanager
def upload_lock(upload_id, blocking=True):
    folder(upload_id)  # Validate before constructing the persistent lock path.
    locks = ROOT / '.locks'
    locks.mkdir(parents=True, exist_ok=True)
    with (locks / f'{upload_id}.lock').open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def read_known():
    try:
        return json.loads(KNOWN_PATH.read_text(encoding="utf-8")).get("demos", {})
    except (OSError, json.JSONDecodeError):
        return {}


@contextmanager
def storage_lock():
    ROOT.mkdir(parents=True, exist_ok=True)
    with (ROOT / '.storage.lock').open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def serialized(method):
    @wraps(method)
    def guarded(*args, **kwargs):
        with storage_lock():
            return method(*args, **kwargs)
    return guarded


def total_bytes():
    total = 0
    for pattern in ('*/*.part', '*/file', '*/chunks/*'):
        for path in ROOT.glob(pattern):
            try:
                if path.is_file():
                    total += path.stat().st_size
            except FileNotFoundError:
                pass
    return total


def reserved_bytes():
    # Each uploading job reserves both chunks and merge output. Completed jobs reserve one copy.
    total = 0
    for path in ROOT.glob('*/meta.json'):
        meta = read_meta(path.parent.name)
        if meta and meta.get('status') != 'duplicate':
            total += int(meta['size']) * (1 if meta.get('status') == 'ready' else 2)
    return max(total, total_bytes())


def require_token(token):
    if not TOKEN or not token or not secrets.compare_digest(token.encode(), TOKEN.encode()):
        raise HTTPException(401, detail="管理口令不正确")


def rate_limit(request: Request):
    ip = request.client.host if request.client else "?"
    now = time.time()
    recent = [t for t in FAILS.get(ip, []) if now - t < FAIL_WINDOW]
    FAILS[ip] = recent
    if len(recent) >= FAIL_LIMIT:
        raise HTTPException(429, detail="口令错误次数过多，请稍后再试")


def note_failure(request: Request):
    ip = request.client.host if request.client else "?"
    FAILS.setdefault(ip, []).append(time.time())


def check_token(request: Request, token):
    rate_limit(request)
    try:
        require_token(token)
    except HTTPException:
        note_failure(request)
        raise


def cleanup_stale():
    # Always take a file lock before the quota lock. Accepted files never expire.
    for path in ROOT.glob('*/meta.json'):
        try:
            with upload_lock(path.parent.name, blocking=False):
                with storage_lock():
                    meta = read_meta(path.parent.name)
                    if (meta and meta.get('status') == 'uploading'
                            and time.time() - meta.get('updated_at', time.time()) > TTL_SECONDS):
                        shutil.rmtree(path.parent)
        except (BlockingIOError, FileNotFoundError):
            continue


def recover_merges():
    for path in ROOT.glob('*/meta.json'):
        meta = read_meta(path.parent.name)
        if meta and meta.get('status') == 'merging':
            try:
                with upload_lock(path.parent.name, blocking=False):
                    merge_upload(path.parent.name)
            except BlockingIOError:
                continue
            except Exception:
                # Keep all chunks and merging state for the next recovery pass.
                continue


def cleanup_loop(stop):
    while not stop.is_set():
        try:
            recover_merges()
            cleanup_stale()
        except Exception:
            pass
        stop.wait(600)


@app.get("/healthz")
def health():
    return {"ok": True, "uploads": len(list(ROOT.glob("*/meta.json"))), "bytes": total_bytes()}


@app.get("/api/inbox")
def list_inbox(request: Request, x_coach_token: str = Header(default="")):
    check_token(request, x_coach_token)
    uploads = []
    for path in sorted(ROOT.glob("*/meta.json")):
        meta = read_meta(path.parent.name)
        if meta:
            uploads.append(meta)
    return {"uploads": uploads, "bytes": total_bytes(), "max_total": MAX_TOTAL}


async def request_object(request):
    try:
        body = await request.json()
    except (ValueError, UnicodeError):
        raise HTTPException(400, detail="请求格式无效") from None
    if not isinstance(body, dict):
        raise HTTPException(400, detail="请求格式无效")
    return body


@app.post("/api/inbox/init")
async def init_upload(request: Request, x_coach_token: str = Header(default="")):
    check_token(request, x_coach_token)
    body = await request_object(request)
    name = str(body.get("filename") or "").strip()
    try:
        size = int(body.get("size") or 0)
    except (ValueError, TypeError, OverflowError):
        raise HTTPException(400, detail="文件大小无效") from None
    # 浏览器在 http 下没有 WebCrypto，摘要由中转端在合并分片时计算并作为唯一文件名。
    client_key = str(body.get("client_key") or "").strip()
    mode = "parse_only" if body.get("mode") == "parse_only" else "analyze"
    if not NAME_RE.fullmatch(name) or not name.lower().endswith((".zip", ".dem")):
        raise HTTPException(400, detail="文件名无效，只接受 .zip / .dem")
    if not 0 < size <= MAX_FILE:
        raise HTTPException(400, detail="文件大小超出限制")
    if not client_key or len(client_key) > 200 or any(ord(char) < 32 for char in client_key):
        raise HTTPException(400, detail="缺少上传标识")
    upload_id = hashlib.sha256(f"{name}:{size}:{client_key}".encode()).hexdigest()[:32]
    return await run_in_threadpool(create_upload, upload_id, name, size, mode)


def create_upload(upload_id, name, size, mode):
    with upload_lock(upload_id), storage_lock():
        existing = read_meta(upload_id)
        if existing:
            if existing.get("status") == "uploading":
                existing["updated_at"] = time.time()
                write_meta(upload_id, existing)
            return {"id": upload_id, "received": existing.get("received", []), "status": existing.get("status")}
        if len(list(ROOT.glob("*/meta.json"))) >= MAX_UPLOADS:
            raise HTTPException(429, detail="云端排队任务过多，请稍后再试")
        if reserved_bytes() + 2 * size > MAX_TOTAL:
            raise HTTPException(507, detail="云端暂存空间不足（含分片合并空间），请等待同步完成")
        write_meta(upload_id, {"id": upload_id, "filename": name, "size": size, "sha256": None, "mode": mode,
                               "status": "uploading", "received": [], "created_at": time.time(), "updated_at": time.time()})
        return {"id": upload_id, "received": [], "status": "uploading"}



@app.post("/api/inbox/known")
async def publish_known(request: Request, x_coach_token: str = Header(default="")):
    """本机上报已入库 Demo 的来源哈希；合并后命中即判为重复，直接丢弃不再回传。"""
    check_token(request, x_coach_token)
    body = await request_object(request)
    rows = body.get("demos")
    if not isinstance(rows, list) or len(rows) > KNOWN_LIMIT:
        raise HTTPException(400, detail="已知 Demo 列表无效")
    known = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        digest = str(row.get("sha256") or "").lower()
        if not re.fullmatch(r"[a-f0-9]{64}", digest):
            continue
        known[digest] = {"filename": str(row.get("filename") or "")[:200],
                         "match_id": str(row.get("match_id") or "")[:64]}
    with storage_lock():
        temporary = KNOWN_PATH.with_suffix(".tmp")
        temporary.write_text(json.dumps({"updated_at": time.time(), "demos": known}, ensure_ascii=False), encoding="utf-8")
        temporary.replace(KNOWN_PATH)
        return {"known": len(known)}



@app.put("/api/inbox/{upload_id}/chunk/{index}")
async def put_chunk(upload_id: str, index: int, request: Request, x_coach_token: str = Header(default="")):
    check_token(request, x_coach_token)
    payload = bytearray()
    async for block in request.stream():
        payload.extend(block)
        if len(payload) > CHUNK_LIMIT:
            raise HTTPException(400, detail="分片大小无效")
    return await run_in_threadpool(store_chunk, upload_id, index, payload)


def store_chunk(upload_id, index, payload):
    # init reserves twice the declared size; bounded chunks cannot exceed that reservation.
    with upload_lock(upload_id):
        meta = read_meta(upload_id)
        if not meta or meta.get("status") != "uploading":
            raise HTTPException(404, detail="上传任务不存在或已完成")
        if not 0 <= index < 100000:
            raise HTTPException(400, detail="分片序号无效")
        if not payload or len(payload) > CHUNK_LIMIT:
            raise HTTPException(400, detail="分片大小无效")
        chunk = folder(upload_id) / "chunks" / f"{index:06d}"
        chunk.parent.mkdir(parents=True, exist_ok=True)
        # Unacknowledged temporary writes are safely replaced on retry, not counted as received.
        for stale in chunk.parent.glob("*.tmp"):
            stale.unlink()
        current = sum(p.stat().st_size for p in chunk.parent.iterdir() if p.is_file() and p.name.isdigit())
        replaced = chunk.stat().st_size if chunk.exists() else 0
        if current - replaced + len(payload) > meta['size']:
            raise HTTPException(400, detail='分片总大小超出声明大小')
        temporary = chunk.with_suffix(".tmp")
        with temporary.open("wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(chunk)
        sync_directory(chunk.parent)
        received = sorted(int(p.name) for p in chunk.parent.iterdir() if p.is_file() and not p.name.endswith(".tmp"))
        meta["received"] = received
        meta["updated_at"] = time.time()
        write_meta(upload_id, meta)
        return {"received": received}



@app.post("/api/inbox/{upload_id}/complete")
def complete_upload(upload_id: str, request: Request, x_coach_token: str = Header(default="")):
    check_token(request, x_coach_token)
    with upload_lock(upload_id):
        return merge_upload(upload_id)


def merge_upload(upload_id):
    """Caller owns upload_lock; global lock is only held when changing reservations."""
    meta = read_meta(upload_id)
    if not meta:
        raise HTTPException(404, detail="上传任务不存在")
    if meta.get('status') in ('ready', 'duplicate'):
        return meta
    chunks_dir = folder(upload_id) / 'chunks'
    chunks = sorted((p for p in chunks_dir.glob('*') if p.is_file() and p.name.isdigit()),
                    key=lambda p: int(p.name))
    if not chunks or [int(p.name) for p in chunks] != list(range(len(chunks))):
        raise HTTPException(400, detail="分片缺失，请重传缺失分片")
    if sum(p.stat().st_size for p in chunks) != meta['size']:
        raise HTTPException(400, detail="分片合并后大小不一致，请重新上传")
    with storage_lock():
        meta.update(status='merging', updated_at=time.time())
        write_meta(upload_id, meta)
    target = folder(upload_id) / 'file'
    temporary = folder(upload_id) / 'merge.part'
    digest = hashlib.sha256()
    with temporary.open('wb') as stream:
        for chunk in chunks:
            with chunk.open('rb') as source:
                for block in iter(lambda: source.read(256 * 1024), b''):
                    digest.update(block)
                    stream.write(block)
        stream.flush()
        os.fsync(stream.fileno())
    merged = digest.hexdigest()
    temporary.replace(target)
    sync_directory(target.parent)
    with storage_lock():
        duplicate = read_known().get(merged)
        meta.update(status='duplicate' if duplicate else 'ready', sha256=merged,
                    updated_at=time.time(), received=list(range(len(chunks))))
        if duplicate:
            meta.update(duplicate=True, match_id=duplicate.get('match_id') or None,
                        duplicate_of=duplicate.get('filename') or None)
        # Persist acknowledgement before removing recovery chunks.
        write_meta(upload_id, meta)
        shutil.rmtree(chunks_dir)
        if duplicate:
            target.unlink(missing_ok=True)
        sync_directory(target.parent)
    return meta


@app.get("/api/inbox/{upload_id}/file")
def download(upload_id: str, request: Request, x_coach_token: str = Header(default="")):
    check_token(request, x_coach_token)
    meta = read_meta(upload_id)
    target = folder(upload_id) / "file"
    if not meta or meta.get("status") != "ready" or not target.is_file():
        raise HTTPException(404, detail="文件尚未就绪")
    headers = {"ETag": f'"{meta["sha256"]}"', "Accept-Ranges": "bytes", "Cache-Control": "no-store"}
    range_header = request.headers.get("range")
    if range_header and (match := re.fullmatch(r"bytes=(\d+)-(\d*)", range_header)):
        start = int(match.group(1))
        end = int(match.group(2)) if match.group(2) else meta["size"] - 1
        end = min(end, meta["size"] - 1)
        if start > end:
            raise HTTPException(416, detail="Range 无效")
        def blocks():
            with target.open("rb") as stream:
                stream.seek(start)
                remaining = end - start + 1
                while remaining:
                    block = stream.read(min(256 * 1024, remaining))
                    if not block:
                        break
                    remaining -= len(block)
                    yield block
        headers["Content-Range"] = f"bytes {start}-{end}/{meta['size']}"
        headers["Content-Length"] = str(end - start + 1)
        return StreamingResponse(blocks(), status_code=206, media_type="application/octet-stream", headers=headers)
    return FileResponse(target, media_type="application/octet-stream", headers=headers)


@app.delete("/api/inbox/{upload_id}")
def delete_upload(upload_id: str, request: Request, x_coach_token: str = Header(default="")):
    check_token(request, x_coach_token)
    with upload_lock(upload_id), storage_lock():
        if not read_meta(upload_id):
            raise HTTPException(404, detail="上传任务不存在")
        shutil.rmtree(folder(upload_id))
        sync_directory(ROOT)
    return {"deleted": upload_id}
