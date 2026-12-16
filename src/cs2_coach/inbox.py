"""Cloud staging inbox: pull finished uploads into the local Demo folder.

Uploads land on the cloud relay first (its inbound direction is fast) and this loop copies them
home over the machine's own outbound connection, verifies SHA-256, publishes the file into
``data/demos/`` and only then deletes the cloud copy. States are journaled per upload so the web
page can show the second half of the progress after the browser has finished uploading.
"""

from functools import wraps
from concurrent.futures import ThreadPoolExecutor

import hashlib
import json
import os
from pathlib import Path
import shutil
import threading
import time

from dotenv import dotenv_values
import httpx

from .inputs import sha256
from .storage import atomic_json, file_lock, sync_directory
from .service import now, read

DEFAULT_CHUNK = 4 * 1024 * 1024
DEFAULT_INTERVAL = 20.0
TIMEOUT = httpx.Timeout(30.0, read=60.0)


def settings(project):
    env = {**dotenv_values(Path(project) / ".env"), **os.environ}
    url = (env.get("COACH_INBOX_URL") or "").strip().rstrip("/")
    token = (env.get("COACH_ADMIN_TOKEN") or "").strip()
    return {"url": url, "token": token, "enabled": bool(url and token),
            "concurrency": max(1, min(3, int(env.get("COACH_INBOX_CONCURRENCY") or 1)))}


class Staging:
    """本机落地：暂存目录、进度日志、交付到 data/demos/。云端拉取和局域网直传共用。"""

    def __init__(self, project, data_dir=None):
        self.project = Path(project).resolve()
        self.data = Path(data_dir).resolve() if data_dir else self.project / "data"
        self.chunk = DEFAULT_CHUNK
        self.root = self.data / "service" / "incoming"
        self.intent = self.data / "service" / "intent"
        self.staging = self.data / "demos" / ".incoming"
        self.heartbeat = self.root / ".heartbeat"
        for directory in (self.root, self.intent, self.staging):
            directory.mkdir(parents=True, exist_ok=True)

    # ---- journal -------------------------------------------------------------------------
    def state_path(self, upload_id):
        return self.root / f"{upload_id}.json"

    def state(self, upload_id):
        path = self.state_path(upload_id)
        return read(path) if path.exists() else {}

    def write_state(self, upload_id, **fields):
        state = {**self.state(upload_id), **fields, "id": upload_id, "updated_at": now()}
        atomic_json(self.state_path(upload_id), state)
        return state

    def beat(self, error=None):
        atomic_json(self.heartbeat, {"at": now(), "error": error})

    def known_demos(self):
        """本机已入库的来源哈希（就是上传文件的 SHA-256），用于重复判定。"""
        rows = []
        for path in (self.data / "service" / "uploads").glob("*.json"):
            receipt = read(path)
            if receipt.get("status") != "registered" or not receipt.get("source_sha256"):
                continue
            rows.append({"sha256": receipt["source_sha256"], "filename": receipt.get("filename"),
                         "match_id": receipt.get("match_id")})
        return rows

    def receipt(self, digest):
        path = self.data / "service" / "uploads" / f"{digest}.json"
        return read(path) if path.exists() else {}

    def mark_duplicate(self, upload_id, filename, size, digest, match_id=None, duplicate_of=None,
                       source="transfer", cloud_deleted=False):
        return self.write_state(upload_id, filename=filename, size=size, mode="analyze", state="duplicate",
                                bytes=0, sha256=digest, match_id=match_id, duplicate_of=duplicate_of,
                                source=source, cloud_deleted=cloud_deleted, error=None,
                                **({"received": 0} if source == "local" else {}))

    # ---- local ---------------------------------------------------------------------------
    def write_intent(self, digest, item):
        atomic_json(self.intent / f"{digest}.json",
                    {"mode": item.get("mode", "analyze"), "filename": item["filename"],
                     "upload_id": item["id"], "stored_at": now()})

    def publish(self, part, filename, upload_id, *, digest=None):
        """Move a verified part file into data/demos/ without ever overwriting other content."""
        target = self.data / "demos" / Path(filename).name
        # Hard-link publication is atomic and never replaces an existing directory entry.
        # Both staging areas live on the same filesystem as data/demos.
        for index in range(100):
            candidate = target if index == 0 else target.with_name(f"{target.stem}-{index}{target.suffix}")
            try:
                os.link(part, candidate)
            except FileExistsError:
                digest = digest or sha256(part)
                if not candidate.is_file() or sha256(candidate) != digest:
                    continue
            sync_directory(candidate.parent)
            part.unlink()
            sync_directory(part.parent)
            return candidate
        raise ValueError("本地同名文件过多，请先整理 data/demos")



class Inbox(Staging):
    """云端中转：从云主机拉回本机，校验后落地并删除云端副本。"""

    def __init__(self, project, data_dir=None, client=None, url=None, token=None, chunk=None, concurrency=None):
        super().__init__(project, data_dir)
        config = settings(self.project)
        self.url = (url if url is not None else config["url"]).rstrip("/")
        self.token = token if token is not None else config["token"]
        self.chunk = chunk or DEFAULT_CHUNK
        self.client = client or httpx.Client(timeout=TIMEOUT, follow_redirects=True)
        self.headers = {"X-Coach-Token": self.token}
        self.published = None
        self.concurrency = concurrency or config["concurrency"]

    def close(self):
        self.client.close()

    def state_path(self, upload_id):
        legacy = super().state_path(upload_id)
        separate = self.root / f"cloud-{upload_id}.json"
        if separate.exists() or (legacy.exists() and read(legacy).get("source") == "local"):
            return separate
        return legacy

    def listing(self):
        response = self.client.get(f"{self.url}/api/inbox", headers=self.headers)
        response.raise_for_status()
        return response.json().get("uploads", [])

    def forget(self, upload_id):
        """Drop the cloud copy; a missing one already counts as dropped."""
        response = self.client.delete(f"{self.url}/api/inbox/{upload_id}", headers=self.headers)
        if response.status_code not in (200, 404):
            response.raise_for_status()

    def acknowledge(self, upload_id):
        try:
            self.forget(upload_id)
        except httpx.HTTPError:
            return  # Keep the local receipt; a relay copy still present will be discovered again.
        self.write_state(upload_id, cloud_deleted=True)

    def publish_known(self):
        rows = self.known_demos()
        signature = hashlib.sha256(json.dumps(sorted(row["sha256"] for row in rows)).encode()).hexdigest()
        if signature == self.published:
            return 0
        response = self.client.post(f"{self.url}/api/inbox/known", headers=self.headers, json={"demos": rows})
        response.raise_for_status()
        self.published = signature
        return len(rows)

    def download(self, upload_id, part, have, size):
        headers = {**self.headers, "Range": f"bytes={have}-"} if have else dict(self.headers)
        mode = "ab" if have else "wb"
        with self.client.stream("GET", f"{self.url}/api/inbox/{upload_id}/file", headers=headers) as response:
            if have and response.status_code == 200:      # 服务端不支持续传：从头再来
                have = 0
                mode = "wb"
            response.raise_for_status()
            written = have
            checkpoint = time.monotonic()
            checkpoint_bytes = have
            with part.open(mode) as stream:
                for block in response.iter_bytes(256 * 1024):
                    stream.write(block)
                    written += len(block)
                    if time.monotonic() - checkpoint > 2:
                        current = time.monotonic()
                        speed = (written - checkpoint_bytes) / (current - checkpoint)
                        checkpoint, checkpoint_bytes = current, written
                        self.write_state(upload_id, state="downloading", bytes=written, speed_bps=speed)
                        self.beat()
                stream.flush()
                os.fsync(stream.fileno())
        return written

    def pull(self, item):
        upload_id, filename, size = item["id"], item["filename"], int(item["size"])
        digest = item["sha256"]
        previous = self.state(upload_id)
        stored = Path(previous["path"]) if previous.get("path") else None
        if (previous.get("state") == "stored" and previous.get("sha256") == digest and stored
                and stored.is_file() and stored.stat().st_size == size and sha256(stored) == digest):
            self.acknowledge(upload_id)
            return "stored"
        receipt = self.receipt(digest)
        if receipt.get("status") == "registered":
            # 云中转的已知列表可能过期（例如本机刚解析完）：本机按来源哈希兜底，不再下载一遍。
            self.mark_duplicate(upload_id, filename, size, digest, match_id=receipt.get("match_id"),
                                duplicate_of=receipt.get("filename"))
            self.acknowledge(upload_id)
            return "duplicate"
        part = self.staging / f"{upload_id}.part"
        have = part.stat().st_size if part.exists() else 0
        if have > size or (previous.get("sha256") not in (None, digest) and part.exists()):
            part.unlink()
            have = 0
        self.write_state(upload_id, filename=filename, size=size, mode=item.get("mode", "analyze"),
                         sha256=digest, state="downloading", bytes=have, speed_bps=0, error=None, source="cloud")
        self.beat()
        for attempt in range(2):
            if have < size:
                try:
                    have = self.download(upload_id, part, have, size)
                except httpx.HTTPError as exc:
                    received = part.stat().st_size if part.exists() else 0
                    self.write_state(upload_id, state="pending", bytes=received, speed_bps=0,
                                     error=f"下载中断，稍后自动续传：{type(exc).__name__}")
                    raise
            self.write_state(upload_id, state="verifying", bytes=have)
            actual = sha256(part)
            if actual == digest and part.stat().st_size == size:
                break
            # A stale prefix or a damaged transfer cannot establish that the relay copy is bad.
            part.unlink(missing_ok=True)
            have = 0
            if attempt == 0:
                self.write_state(upload_id, state="downloading", bytes=0, speed_bps=0,
                                 error="文件校验失败，正在重新下载")
        else:
            self.write_state(upload_id, state="failed", bytes=0, speed_bps=0, verification_failed_for=digest,
                             cloud_deleted=False, error="重新下载后校验仍未通过，已保留云端文件")
            return "failed"
        try:
            self.write_intent(actual, item)
            target = self.publish(part, filename, upload_id, digest=actual)
        except Exception as exc:
            self.write_state(upload_id, state="failed", bytes=size, sha256=actual,
                             error=f"保存到本地失败，稍后重试：{type(exc).__name__}")
            raise
        self.write_state(upload_id, state="stored", bytes=size, sha256=actual, path=str(target),
                         cloud_deleted=False, error=None, speed_bps=0, retry_after=0, failure_count=0)
        self.acknowledge(upload_id)
        return "stored"

    def run_once(self):
        # One puller owns each batch; interrupted partials remain available for resume.
        with file_lock(self.root / 'cloud-pull.lock', blocking=False):
            return self._run_once()

    def discover(self, active=()):
        actions = []
        try:
            self.publish_known()
        except Exception:
            pass                                       # 上报失败不影响拉取
        try:
            listing = self.listing()
        except Exception as exc:
            self.beat(f"无法连接云中转：{type(exc).__name__}")
            raise
        self.beat()
        # Show every ready upload before the first slow download starts.
        ready = []
        for item in sorted((row for row in listing if row.get('status') == 'ready'),
                           key=lambda row: row.get('created_at', 0)):
            previous = self.state(item['id'])
            if previous.get('verification_failed_for') == item['sha256'] and previous.get('state') == 'failed':
                continue
            ready.append(item)
            if item['id'] not in active and previous.get('state') not in ('stored', 'duplicate'):
                part = self.staging / f"{item['id']}.part"
                self.write_state(item['id'], filename=item['filename'], size=item['size'],
                                 mode=item.get('mode', 'analyze'), sha256=item['sha256'], state='pending',
                                 bytes=part.stat().st_size if part.exists() else 0, source='cloud',
                                 created_at=item.get('created_at'), error=previous.get('error'))
        for item in listing:
            if item.get("status") == "duplicate":
                self.mark_duplicate(item["id"], item["filename"], item.get("size"), item.get("sha256"),
                                    match_id=item.get("match_id"), duplicate_of=item.get("duplicate_of"))
                self.acknowledge(item["id"])
                actions.append((item["id"], "duplicate"))
                continue
        return ready, actions

    def transfer(self, item):
        try:
            return item['id'], self.pull(item)
        except Exception as exc:
            previous = self.state(item['id'])
            part = self.staging / f"{item['id']}.part"
            have = part.stat().st_size if part.exists() else previous.get('bytes', 0)
            failures = previous.get('failure_count', 0) + 1
            self.write_state(item['id'], state='pending', bytes=have, speed_bps=0,
                             failure_count=failures, retry_after=time.time() + min(300, 20 * 2 ** min(failures-1, 4)),
                             error=f"同步中断，稍后自动续传：{type(exc).__name__}")
            return item['id'], f'retry:{type(exc).__name__}'

    def _run_once(self):
        ready, actions = self.discover()
        with ThreadPoolExecutor(max_workers=self.concurrency) as pool:
            actions.extend(pool.map(self.transfer, ready))
        self.beat()
        return actions

    def run(self, stop, interval):
        # A single owner discovers new jobs even while an existing transfer is slow.
        with file_lock(self.root / 'cloud-pull.lock', blocking=False):
            with ThreadPoolExecutor(max_workers=self.concurrency) as pool:
                active, ready = {}, []
                next_listing = 0
                error = None
                while not stop.is_set():
                    for upload_id, future in list(active.items()):
                        if future.done():
                            future.result()  # transfer journals failures; do not silently drop futures.
                            del active[upload_id]
                    if time.monotonic() >= next_listing:
                        try:
                            ready, _ = self.discover(active)
                            error = None
                        except Exception as exc:
                            error = f"无法连接云中转：{type(exc).__name__}"
                        next_listing = time.monotonic() + interval
                    for item in ready:
                        if len(active) >= self.concurrency:
                            break
                        upload_id = item['id']
                        if upload_id in active:
                            continue
                        state = self.state(upload_id)
                        if state.get('state') == 'failed' or state.get('retry_after', 0) > time.time():
                            continue
                        active[upload_id] = pool.submit(self.transfer, item)
                    # Remove scheduled jobs; they'll be rediscovered only if cloud cleanup failed.
                    ready = [item for item in ready if item['id'] not in active]
                    self.beat(error)
                    stop.wait(min(1.0, interval))


def local_upload_operation(method):
    @wraps(method)
    def guarded(self, upload_id, *args, **kwargs):
        with file_lock(self.lock_path(upload_id)):
            return method(self, upload_id, *args, **kwargs)
    return guarded


class LocalUploads(Staging):
    """局域网直传：浏览器分片直接传到本机，不经过云主机。"""

    TTL_SECONDS = 6 * 3600

    def __init__(self, project, data_dir=None):
        super().__init__(project, data_dir)
        self.parts = self.staging / "local"
        self.parts.mkdir(parents=True, exist_ok=True)

    def upload_id(self, filename, size, client_key):
        key = f"{filename}:{size}:{client_key}".encode()
        legacy = hashlib.sha256(key).hexdigest()[:32]
        if self.state(legacy).get('source') == 'local':
            return legacy  # Preserve resumable parts and completed receipts from older clients.
        return hashlib.sha256(b'local:' + key).hexdigest()[:32]

    def lock_path(self, upload_id):
        return self.root / 'local-locks' / f'{upload_id}.lock'

    def folder(self, upload_id):
        return self.parts / upload_id

    def received(self, upload_id):
        folder = self.folder(upload_id)
        if not folder.is_dir():
            return []
        return sorted(int(path.name) for path in folder.iterdir() if path.is_file() and path.name.isdigit())

    def init(self, filename, size, client_key, mode="analyze"):
        self.cleanup()
        upload_id = self.upload_id(filename, size, client_key)
        return self._init(upload_id, filename, size, mode)

    @local_upload_operation
    def _init(self, upload_id, filename, size, mode):
        previous = self.state(upload_id)
        if previous.get('state') in ('stored', 'duplicate'):
            return {'id': upload_id, 'received': [], 'status': previous['state'], 'local': True}
        folder = self.folder(upload_id)
        folder.mkdir(parents=True, exist_ok=True)
        os.utime(folder)
        received = self.received(upload_id)
        received_bytes = sum((folder / f"{n:06d}").stat().st_size for n in received)
        self.write_state(upload_id, filename=filename, size=size, mode=mode, state="uploading",
                         bytes=received_bytes, received=len(received), source="local", error=None)
        return {"id": upload_id, "received": received, "status": "uploading", "local": True}

    @local_upload_operation
    def put_chunk(self, upload_id, index, payload):
        state = self.state(upload_id)
        if state.get('source') != 'local':
            raise KeyError(upload_id)
        if state.get('state') in ('stored', 'duplicate'):
            raise ValueError('上传已完成')
        folder = self.folder(upload_id)
        folder.mkdir(parents=True, exist_ok=True)
        chunk = folder / f"{index:06d}"
        received = self.received(upload_id)
        other_bytes = sum((folder / f"{n:06d}").stat().st_size for n in received if n != index)
        if other_bytes + len(payload) > state['size']:
            raise ValueError('分片总大小超出文件大小')
        temporary = chunk.with_suffix(".tmp")
        with temporary.open("wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(chunk)
        sync_directory(folder)
        if index not in received:
            received.append(index)
            received.sort()
        self.write_state(upload_id, state="uploading", bytes=other_bytes + len(payload), received=len(received))
        return received

    @local_upload_operation
    def complete(self, upload_id):
        state = self.state(upload_id)
        if state.get('source') != 'local':
            raise KeyError(upload_id)
        if state.get('state') in ('stored', 'duplicate'):
            return state
        folder = self.folder(upload_id)
        chunks = sorted((path for path in folder.glob('*') if path.is_file() and path.name.isdigit()),
                        key=lambda path: int(path.name))
        if not chunks:
            raise ValueError("没有收到任何分片")
        if [int(path.name) for path in chunks] != list(range(len(chunks))):
            raise ValueError("分片缺失，请重传缺失分片")
        filename, size = state["filename"], int(state["size"])
        part = folder / 'merge.part'
        digest = hashlib.sha256()
        written = 0
        with part.open("wb") as stream:
            for chunk in chunks:
                block = chunk.read_bytes()
                written += len(block)
                digest.update(block)
                stream.write(block)
            stream.flush()
            os.fsync(stream.fileno())
        if written != size:
            part.unlink(missing_ok=True)
            raise ValueError("分片合并后大小不一致，请重新上传")
        actual = digest.hexdigest()
        receipt = self.receipt(actual)
        if receipt.get("status") == "registered":
            result = self.mark_duplicate(upload_id, filename, size, actual, match_id=receipt.get("match_id"),
                                         duplicate_of=receipt.get("filename"), source="local")
        else:
            self.write_intent(actual, {"id": upload_id, "filename": filename, "mode": state.get("mode", "analyze")})
            target = self.publish(part, filename, upload_id, digest=actual)
            result = self.write_state(upload_id, state="stored", bytes=size, sha256=actual, path=str(target),
                                      received=0, source="local", cloud_deleted=False, error=None)
        # A restarted complete() can rebuild from chunks until the durable receipt exists.
        shutil.rmtree(folder, ignore_errors=True)
        return result

    def cleanup(self):
        """清理超时未完成的分片目录：中断的上传不该长期占着磁盘。"""
        cutoff = time.time() - self.TTL_SECONDS
        for folder in self.parts.glob("*"):
            try:
                if not folder.is_dir() or folder.stat().st_mtime >= cutoff:
                    continue
                with file_lock(self.lock_path(folder.name), blocking=False):
                    if self.state(folder.name).get('source') == 'local' and folder.stat().st_mtime < cutoff:
                        shutil.rmtree(folder)
            except (FileNotFoundError, BlockingIOError):
                continue


def pull_loop(inbox, stop, once=False, interval=None):
    """Poll the cloud relay until ``stop`` is set; ``once`` runs a single pass for tests."""
    interval = interval or DEFAULT_INTERVAL
    if once:
        inbox.run_once()
    else:
        inbox.run(stop, interval)


def main(project, data_dir=None, once=False, interval=None):
    inbox = Inbox(project, data_dir)
    stop = threading.Event()
    try:
        pull_loop(inbox, stop, once=once, interval=interval)
    except KeyboardInterrupt:
        stop.set()
    finally:
        inbox.close()
    return 0
