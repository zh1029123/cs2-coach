"""分片上传 → 云端中转 → 本机拉取清理的端到端测试（不经过网络，直接用云端应用）。"""

import hashlib
import importlib.util
import io
from pathlib import Path
import zipfile
import pytest

from fastapi.testclient import TestClient

from cs2_coach.inbox import Inbox
from cs2_coach.service import Service, atomic_json, read

TOKEN = "test-code"                     # 仅测试用，真实口令只放在本机 .env
HEADERS = {"X-Coach-Token": TOKEN}


def demo_zip(inner=b"PBDEMS2\0demo-bytes"):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("20260918.dem", inner)
    return buffer.getvalue()


def cloud_app(tmp_path, monkeypatch, token=TOKEN):
    monkeypatch.setenv("INBOX_ROOT", str(tmp_path / "inbox"))
    monkeypatch.setenv("COACH_ADMIN_TOKEN", token)
    path = Path(__file__).resolve().parents[1] / "deploy" / "cloud-inbox" / "app.py"
    spec = importlib.util.spec_from_file_location("cloud_inbox_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def upload(client, payload, name="9000000000000000002_0.zip", mode="analyze", chunk=64 * 1024):
    init = client.post("/api/inbox/init", headers=HEADERS,
                       json={"filename": name, "size": len(payload), "mode": mode,
                             "client_key": f"{name}:{len(payload)}:1"}).json()
    for index, start in enumerate(range(0, len(payload), chunk)):
        response = client.put(f"/api/inbox/{init['id']}/chunk/{index}", headers=HEADERS,
                              content=payload[start:start + chunk])
        assert response.status_code == 200
    complete = client.post(f"/api/inbox/{init['id']}/complete", headers=HEADERS)
    assert complete.status_code == 200
    return init["id"], complete.json()


def test_cloud_inbox_needs_the_token_and_throttles_failures(tmp_path, monkeypatch):
    cloud = cloud_app(tmp_path, monkeypatch)
    with TestClient(cloud.app) as client:
        assert client.get("/api/inbox").status_code == 401
        assert client.get("/api/inbox", headers={"X-Coach-Token": "000000"}).status_code == 401
        for _ in range(4):
            client.get("/api/inbox", headers={"X-Coach-Token": "000000"})
        assert client.get("/api/inbox", headers=HEADERS).status_code == 429


def test_chunks_merge_with_server_digest_and_reject_bad_requests(tmp_path, monkeypatch):
    cloud = cloud_app(tmp_path, monkeypatch)
    payload = b"PBDEMS2\0" + bytes(range(256)) * 1000
    with TestClient(cloud.app) as client:
        assert client.post("/api/inbox/init", headers=HEADERS, json=[]).status_code == 400
        assert client.post("/api/inbox/init", headers=HEADERS,
                           json={"filename": "match.dem", "size": "large", "client_key": "k"}).status_code == 400
        assert client.post("/api/inbox/known", headers=HEADERS, content=b"null").status_code == 400
        assert client.post("/api/inbox/init", headers=HEADERS,
                           json={"filename": "x.exe", "size": 10, "client_key": "k"}).status_code == 400
        assert client.post("/api/inbox/init", headers=HEADERS,
                           json={"filename": "x.zip", "size": 0, "client_key": "k"}).status_code == 400
        upload_id, ready = upload(client, payload)
        assert ready["status"] == "ready" and ready["sha256"] == hashlib.sha256(payload).hexdigest()
        assert not (tmp_path / "inbox" / upload_id / "chunks").exists()


def test_init_resumes_an_upload_that_already_has_chunks(tmp_path, monkeypatch):
    cloud = cloud_app(tmp_path, monkeypatch)
    payload = b"PBDEMS2\0" + b"x" * 5000
    with TestClient(cloud.app) as client:
        body = {"filename": "match.zip", "size": len(payload), "mode": "parse_only", "client_key": "match.zip:5008:7"}
        first = client.post("/api/inbox/init", headers=HEADERS, json=body).json()
        client.put(f"/api/inbox/{first['id']}/chunk/0", headers=HEADERS, content=payload[:1000])
        second = client.post("/api/inbox/init", headers=HEADERS, json=body).json()
        assert second["id"] == first["id"] and second["received"] == [0]
        assert client.put(f"/api/inbox/{first['id']}/chunk/1", headers=HEADERS, content=payload[1000:]).status_code == 200
        assert client.post(f"/api/inbox/{first['id']}/complete", headers=HEADERS).json()["mode"] == "parse_only"


def test_known_hash_turns_a_repeat_upload_into_a_duplicate(tmp_path, monkeypatch):
    cloud = cloud_app(tmp_path, monkeypatch)
    payload = demo_zip()
    digest = hashlib.sha256(payload).hexdigest()
    with TestClient(cloud.app, base_url="http://inbox") as client:
        assert client.post("/api/inbox/known", json={"demos": []}).status_code == 401
        sent = client.post("/api/inbox/known", headers=HEADERS,
                           json={"demos": [{"sha256": digest, "filename": "旧文件.zip", "match_id": "a" * 64}]})
        assert sent.json() == {"known": 1}
        upload_id, done = upload(client, payload)
        assert done["status"] == "duplicate" and done["match_id"] == "a" * 64 and done["duplicate_of"] == "旧文件.zip"
        assert not (tmp_path / "inbox" / upload_id / "file").exists()      # 重复文件不保留字节

        service = Service(tmp_path)
        box = Inbox(tmp_path, client=client, url="http://inbox", token=TOKEN)
        assert box.run_once() == [(upload_id, "duplicate")]
        state = read(box.state_path(upload_id))
        assert state["state"] == "duplicate" and state["match_id"] == "a" * 64 and state["cloud_deleted"] is True
        assert not list((tmp_path / "data" / "demos").glob("*.zip"))       # 没有回传、也没有落盘
        assert client.get("/api/inbox", headers=HEADERS).json()["uploads"] == []


def test_local_receipt_stops_a_repeat_download(tmp_path, monkeypatch):
    cloud = cloud_app(tmp_path, monkeypatch)
    payload = demo_zip()
    digest = hashlib.sha256(payload).hexdigest()
    service = Service(tmp_path)
    atomic_json(service.root / "uploads" / f"{digest}.json",
                {"filename": "旧文件.zip", "size": len(payload), "source_sha256": digest, "status": "registered",
                 "match_id": "b" * 64})
    with TestClient(cloud.app, base_url="http://inbox") as client:
        upload_id, ready = upload(client, payload)
        assert ready["status"] == "ready"
        box = Inbox(tmp_path, client=client, url="http://inbox", token=TOKEN)
        assert box.run_once() == [(upload_id, "duplicate")]                 # 云中转已知列表过期时按本机收据兜底
        state = read(box.state_path(upload_id))
        assert state["state"] == "duplicate" and state["match_id"] == "b" * 64
        assert state["duplicate_of"] == "旧文件.zip"
        assert not (tmp_path / "data" / "demos" / "9000000000000000002_0.zip").exists()
        assert not list((tmp_path / "data" / "demos" / ".incoming").glob("*"))
        assert client.get("/api/inbox", headers=HEADERS).json()["uploads"] == []


def test_known_list_does_not_block_a_new_demo(tmp_path, monkeypatch):
    cloud = cloud_app(tmp_path, monkeypatch)
    with TestClient(cloud.app) as client:
        client.post("/api/inbox/known", headers=HEADERS,
                    json={"demos": [{"sha256": "c" * 64, "filename": "别的比赛.zip", "match_id": "d" * 64}]})
        upload_id, done = upload(client, demo_zip(b"PBDEMS2\0another-demo"))
        assert done["status"] == "ready" and done["sha256"] != "c" * 64
        assert (tmp_path / "inbox" / upload_id / "file").exists()


def test_pull_writes_the_demo_keeps_the_intent_and_clears_the_cloud(tmp_path, monkeypatch):
    cloud = cloud_app(tmp_path, monkeypatch)
    payload = demo_zip()
    with TestClient(cloud.app, base_url="http://inbox") as client:
        upload_id, ready = upload(client, payload, mode="parse_only")
        service = Service(tmp_path)
        box = Inbox(tmp_path, client=client, url="http://inbox", token=TOKEN)
        assert box.run_once() == [(upload_id, "stored")]

        stored = tmp_path / "data" / "demos" / "9000000000000000002_0.zip"
        assert stored.read_bytes() == payload
        state = read(box.state_path(upload_id))
        assert state["state"] == "stored" and state["bytes"] == len(payload) and state["cloud_deleted"] is True
        intent = read(tmp_path / "data" / "service" / "intent" / f"{ready['sha256']}.json")
        assert intent["mode"] == "parse_only" and intent["upload_id"] == upload_id
        assert client.get("/api/inbox", headers=HEADERS).json()["uploads"] == []      # 云端已清理
        assert not list((tmp_path / "data" / "demos" / ".incoming").glob("*"))
        assert read(box.heartbeat)["error"] is None

        # 重复一轮不会重复下载，也不会重建云端副本；解析时保留"仅解析"选择。
        assert box.run_once() == []
        assert stored.read_bytes() == payload
        receipt = service.ingest(stored)
        assert receipt["status"] == "registered"
        assert read(service.job_path(receipt["match_id"]))["analysis_mode"] == "parse_only"


def test_pull_keeps_unverified_cloud_copy_and_reports_persistent_failure(tmp_path, monkeypatch):
    cloud = cloud_app(tmp_path, monkeypatch)
    payload = demo_zip()
    with TestClient(cloud.app, base_url="http://inbox") as client:
        upload_id, ready = upload(client, payload)
        (tmp_path / "inbox" / upload_id / "file").write_bytes(b"tampered")
        box = Inbox(tmp_path, client=client, url="http://inbox", token=TOKEN)
        assert box.run_once() == [(upload_id, "failed")]
        state = read(box.state_path(upload_id))
        assert state["state"] == "failed" and state["verification_failed_for"] == ready["sha256"]
        assert state["cloud_deleted"] is False
        assert client.get("/api/inbox", headers=HEADERS).json()["uploads"][0]["id"] == upload_id
        assert box.run_once() == []
        assert not list((tmp_path / "data" / "demos").glob("*.zip"))


def test_corrupt_resumed_prefix_recovers_from_intact_relay_before_acknowledgement(tmp_path, monkeypatch):
    cloud = cloud_app(tmp_path, monkeypatch)
    payload = demo_zip()
    with TestClient(cloud.app, base_url="http://inbox") as client:
        upload_id, _ = upload(client, payload)
        box = Inbox(tmp_path, client=client, url="http://inbox", token=TOKEN)
        (box.staging / f"{upload_id}.part").write_bytes(b"bad prefix")
        assert box.run_once() == [(upload_id, "stored")]
        record = box.state(upload_id)
        assert Path(record["path"]).read_bytes() == payload
        assert record["sha256"] == hashlib.sha256(payload).hexdigest()
        assert record["cloud_deleted"] and cloud.read_meta(upload_id) is None


def test_upload_progress_api_needs_the_token_and_reports_the_job(tmp_path):
    from cs2_coach.web import create_app

    service = Service(tmp_path)
    (tmp_path / ".env").write_text(f"COACH_ADMIN_TOKEN={TOKEN}\n")
    atomic_json(tmp_path / "data" / "service" / "intent" / f"{'a' * 64}.json",
                {"mode": "analyze", "filename": "match.zip", "upload_id": "b" * 32})
    demo = service.data / "demos" / "match.zip"
    demo.write_bytes(b"PBDEMS2\0demo")
    demo_sha = hashlib.sha256(demo.read_bytes()).hexdigest()
    source = "a" * 64
    atomic_json(service.root / "incoming" / f"{'b' * 32}.json",
                {"id": "b" * 32, "filename": "match.zip", "size": 12, "mode": "analyze",
                 "state": "stored", "bytes": 12, "sha256": source, "path": str(demo),
                 "updated_at": "2026-09-18T10:00:00+00:00"})
    atomic_json(service.root / "incoming" / ".heartbeat", {"at": "2026-09-18T10:00:00+00:00", "error": None})
    job = {"id": demo_sha, "filename": "match.zip", "imported_at": "2026-09-18T10:00:00Z", "analysis_id": "one",
           "status": "parsed_only", "analysis_mode": "parse_only", "parsed": str(service.data / "parsed"),
           "players": [{"steamid": "76561198000000001", "name": "P0", "status": "awaiting_analysis"}]}
    atomic_json(service.job_path(demo_sha), job)
    atomic_json(service.root / "uploads" / f"{source}.json",
                {"filename": "match.zip", "size": len(demo.read_bytes()), "source_sha256": source, "status": "registered",
                 "imported_at": "2026-09-18T10:01:00Z", "match_id": demo_sha})
    with TestClient(create_app(tmp_path, worker=False, service=service)) as client:
        assert client.get("/api/uploads").status_code == 401
        assert client.get("/api/upload/config", headers={"X-Coach-Token": "nope"}).status_code == 401
        row = client.get("/api/uploads", headers=HEADERS).json()["uploads"][0]
        assert row["match_id"] == demo_sha and row["job"]["status"] == "parsed_only"
        assert row["job"]["analysis_mode"] == "parse_only" and row["job"]["total"] == 1
        config = client.get("/api/upload/config", headers=HEADERS).json()
        assert config["endpoint"] == "" and config["enabled"] is False
        assert "modes" not in config                                       # 上传页不再让用户选择处理方式
        assert config["demos"] == [{"filename": "match.zip", "size": len(demo.read_bytes()), "match_id": demo_sha}]


def local_client(tmp_path, host="192.168.1.10:8000"):
    from cs2_coach.web import create_app
    (tmp_path / ".env").write_text(f"COACH_ADMIN_TOKEN={TOKEN}\n")
    service = Service(tmp_path)
    app = create_app(tmp_path, worker=False, service=service)
    return TestClient(app, base_url=f"http://{host}"), service


def test_lan_direct_upload_lands_the_demo_without_the_cloud(tmp_path):
    client, service = local_client(tmp_path)
    payload = demo_zip()
    headers = {"X-Coach-Token": TOKEN}
    with client:
        init = client.post("/api/upload/init", headers=headers,
                           json={"filename": "9000000000000000002_0.zip", "size": len(payload),
                                 "client_key": "9000000000000000002_0.zip:%d:1" % len(payload)}).json()
        assert init["local"] is True and init["received"] == []
        total = -(-len(payload) // (64 * 1024))
        for index in range(total):
            chunk = payload[index * 64 * 1024:(index + 1) * 64 * 1024]
            assert client.put(f"/api/upload/{init['id']}/chunk/{index}", headers=headers, content=chunk).status_code == 200
        done = client.post(f"/api/upload/{init['id']}/complete", headers=headers).json()
        assert done["state"] == "stored" and done["source"] == "local"
        stored = service.data / "demos" / "9000000000000000002_0.zip"
        assert stored.read_bytes() == payload                      # 文件直接落在本机
        assert read(tmp_path / "data" / "service" / "intent" / f"{done['sha256']}.json")["mode"] == "analyze"
        assert not list((tmp_path / "data" / "demos" / ".incoming" / "local").glob("*"))   # 分片已清理
        assert client.get("/api/uploads", headers=headers).json()["uploads"][0]["source"] == "local"


def test_failed_archive_does_not_block_uploading_a_complete_archive_with_the_same_name(tmp_path):
    client, service = local_client(tmp_path)
    filename = "match.zip"
    archive = service.data / "demos" / filename
    payload = demo_zip()
    truncated = payload[:-22]
    archive.write_bytes(truncated)
    assert service.ingest(archive)["status"] == "failed"
    headers = {"X-Coach-Token": TOKEN}

    with client:
        assert client.get("/api/upload/config", headers=headers).json()["demos"] == []
        init = client.post("/api/upload/init", headers=headers,
                           json={"filename": filename, "size": len(payload), "client_key": "complete"}).json()
        assert client.put(f"/api/upload/{init['id']}/chunk/0", headers=headers, content=payload).status_code == 200
        done = client.post(f"/api/upload/{init['id']}/complete", headers=headers).json()
        assert done["state"] == "stored"

        corrected = Path(done["path"])
        assert corrected != archive and archive.read_bytes() == truncated
        receipt = service.ingest(corrected)
        assert receipt["status"] == "registered"
        assert client.get("/api/upload/config", headers=headers).json()["demos"] == [
            {"filename": corrected.name, "size": len(payload), "match_id": receipt["match_id"]}
        ]


def test_upload_failure_details_require_the_management_token(tmp_path):
    client, service = local_client(tmp_path)
    archive = service.data / "demos" / "incomplete.zip"
    payload = demo_zip()[:-22]
    archive.write_bytes(payload)
    receipt = service.ingest(archive)
    upload_id = "a" * 32
    atomic_json(service.root / "incoming" / f"{upload_id}.json", {
        "id": upload_id, "filename": archive.name, "sha256": receipt["source_sha256"], "state": "stored",
    })

    with client:
        status = client.get("/api/status")
        assert status.json()["uploads"] == []
        assert archive.name not in status.text
        assert client.get("/api/uploads").status_code == 401
        [upload] = client.get("/api/uploads", headers=HEADERS).json()["uploads"]
        assert upload["filename"] == archive.name
        assert upload["import_status"] == "failed"
        assert upload["error"] == receipt["error"]


def test_same_name_reuploads_keep_hash_joined_attempt_records_for_the_upload_page(tmp_path):
    client, service = local_client(tmp_path)
    old_hash, new_hash = "a" * 64, "b" * 64
    atomic_json(service.root / "incoming" / f"{'1' * 32}.json", {
        "id": "1" * 32, "filename": "corrupt.zip", "sha256": old_hash,
        "state": "stored", "updated_at": "2026-12-11T10:00:00Z",
    })
    atomic_json(service.root / "incoming" / f"{'2' * 32}.json", {
        "id": "2" * 32, "filename": "corrupt.zip", "sha256": new_hash,
        "state": "stored", "updated_at": "2026-12-11T10:01:00Z",
    })
    atomic_json(service.root / "uploads" / f"{old_hash}.json", {
        "filename": "corrupt.zip", "source_sha256": old_hash, "status": "failed", "error": "损坏",
    })
    atomic_json(service.root / "uploads" / f"{new_hash}.json", {
        "filename": "corrupt.zip", "source_sha256": new_hash, "status": "registered", "match_id": "c" * 64,
    })

    with client:
        rows = client.get("/api/uploads", headers=HEADERS).json()["uploads"]
        assert [row["id"] for row in rows] == ["2" * 32, "1" * 32]
        assert [(row["sha256"], row["import_status"]) for row in rows] == [
            (new_hash, "registered"), (old_hash, "failed"),
        ]
        status = client.get("/api/status").json()
        assert status["uploads"] == []


def test_lan_direct_upload_detects_a_repeat_without_storing_a_copy(tmp_path):
    client, service = local_client(tmp_path)
    payload = demo_zip()
    headers = {"X-Coach-Token": TOKEN}
    digest = hashlib.sha256(payload).hexdigest()
    atomic_json(service.root / "uploads" / f"{digest}.json",
                {"filename": "旧文件.zip", "source_sha256": digest, "status": "registered", "match_id": "e" * 64})
    with client:
        init = client.post("/api/upload/init", headers=headers,
                           json={"filename": "重复.zip", "size": len(payload), "client_key": "重复.zip:1:1"}).json()
        assert client.put(f"/api/upload/{init['id']}/chunk/0", headers=headers, content=payload).status_code == 200
        done = client.post(f"/api/upload/{init['id']}/complete", headers=headers).json()
        assert done["state"] == "duplicate" and done["match_id"] == "e" * 64
        assert not list((tmp_path / "data" / "demos").glob("*.zip"))       # 重复文件不落盘


def test_lan_direct_upload_is_closed_to_public_requests(tmp_path):
    from cs2_coach.web import create_app

    headers = {"X-Coach-Token": TOKEN}
    lan, service = local_client(tmp_path, host="192.168.1.10:8000")
    with lan:
        assert lan.get("/api/upload/config", headers=headers).json()["local"] is True
    public = TestClient(create_app(tmp_path, worker=False, service=service), base_url="http://coach-public.example:48237")
    with public:
        assert public.get("/api/upload/config", headers=headers).json()["local"] is False
        blocked = public.post("/api/upload/init", headers=headers,
                              json={"filename": "x.zip", "size": 10, "client_key": "x.zip:10:1"})
        assert blocked.status_code == 403
        assert public.post("/api/upload/init", headers={"X-Coach-Token": "wrong"},
                           json={"filename": "x.zip", "size": 10, "client_key": "x.zip:10:1"}).status_code == 401


def test_cloud_accepts_more_than_ten_small_pending_files(tmp_path, monkeypatch):
    cloud = cloud_app(tmp_path, monkeypatch)
    with TestClient(cloud.app) as client:
        for index in range(12):
            response = client.post('/api/inbox/init', headers=HEADERS,
                                   json={'filename':f'{index}.dem','size':100,'client_key':str(index)})
            assert response.status_code == 200


def test_ready_queue_is_visible_and_transfers_are_bounded(tmp_path, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from cs2_coach.storage import file_lock
    rows = [{'id':f'{i:032x}','filename':f'{i}.dem','size':100,'sha256':f'{i:064x}',
             'status':'ready','created_at':i} for i in range(6)]
    box = Inbox(tmp_path, url='http://unused', token=TOKEN, concurrency=3)
    monkeypatch.setattr(box, 'publish_known', lambda: 0)
    monkeypatch.setattr(box, 'listing', lambda: list(reversed(rows)))
    entered = threading.Barrier(4)
    release = threading.Event()
    seen = []
    guard = threading.Lock()
    def pull(item):
        with guard:
            seen.append(item['id'])
            first_batch = len(seen) <= 3
        assert all(box.state(row['id']) for row in rows)
        if first_batch:
            entered.wait(timeout=5)
            assert release.wait(timeout=5)
        return 'stored'
    monkeypatch.setattr(box, 'pull', pull)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(box.run_once)
            entered.wait(timeout=5)
            assert set(seen) == {row['id'] for row in rows[:3]}
            assert read(box.heartbeat)['error'] is None
            # A second process must not download the same batch concurrently.
            with pytest.raises(BlockingIOError):
                with file_lock(box.root / 'cloud-pull.lock', blocking=False):
                    pass
            release.set()
            assert future.result(timeout=5) == [(row['id'],'stored') for row in rows]
    finally:
        release.set()
        box.close()


def test_interrupted_download_records_actual_bytes_for_resume(tmp_path, monkeypatch):
    import httpx
    box = Inbox(tmp_path, url='http://unused', token=TOKEN)
    item = {'id':'a'*32,'filename':'one.dem','size':100,'sha256':'b'*64}
    partial = box.staging / (item['id']+'.part')
    partial.write_bytes(b'x'*20)
    def download(upload_id, part, have, size):
        assert have == 20
        with part.open('ab') as stream: stream.write(b'y'*30)
        raise httpx.ReadTimeout('interrupted')
    monkeypatch.setattr(box, 'download', download)
    try:
        with pytest.raises(httpx.ReadTimeout): box.pull(item)
        assert partial.stat().st_size == 50
        assert box.state(item['id'])['bytes'] == 50
        assert box.state(item['id'])['state'] == 'pending'
    finally:
        box.close()


def test_parse_validation_failure_keeps_explanation_without_calling_ai(tmp_path, monkeypatch):
    from cs2_coach.inputs import ValidationError
    import cs2_coach.service as service_module
    service=Service(tmp_path)
    source=service.data/'demos'/'bad.dem'
    source.write_bytes(b'PBDEMS2\0fixture')
    job={'id':hashlib.sha256(source.read_bytes()).hexdigest(),'demo_path':str(source),'source_path':str(source),
         'filename':source.name,'status':'queued','parsed':None,'players':[]}
    def parse(*args,**kwargs):raise ValidationError('BOT 个人计分归属证据不完整')
    def ai(*args,**kwargs):raise AssertionError('invalid Demo must never call AI')
    monkeypatch.setattr(service_module,'run',parse)
    monkeypatch.setattr(service,'analyze',ai)
    service.process(job)
    stored=read(service.job_path(job['id']))
    assert stored['status']=='failed'
    assert 'BOT 个人计分归属证据不完整' in stored['error']
    assert '未调用 AI' in stored['error']
