"""Upload durability, independent merge locks and continuous discovery regressions."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import hashlib
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from cs2_coach.inbox import Inbox, LocalUploads
from cs2_coach.storage import atomic_json, file_lock
from tests.test_upload_inbox import cloud_app, upload, HEADERS, TOKEN


def test_local_ack_failure_can_finish_after_restart(tmp_path, monkeypatch):
    local = LocalUploads(tmp_path)
    upload_id = local.init('round.dem', 6, 'file')['id']
    local.put_chunk(upload_id, 0, b'abc')
    assert local.init('round.dem', 6, 'file')['received'] == [0]
    assert local.state(upload_id)['bytes'] == 3
    local.put_chunk(upload_id, 1, b'def')
    write = local.write_state

    def fail_ack(key, **fields):
        if fields.get('state') == 'stored':
            raise OSError('interrupted receipt')
        return write(key, **fields)

    monkeypatch.setattr(local, 'write_state', fail_ack)
    with pytest.raises(OSError):
        local.complete(upload_id)
    assert local.received(upload_id) == [0, 1]
    resumed = LocalUploads(tmp_path)
    result = resumed.complete(upload_id)
    assert result['state'] == 'stored' and resumed.complete(upload_id) == result
    assert list((resumed.data / 'demos').glob('*.dem')) == [Path(result['path'])]
    assert Path(result['path']).read_bytes() == b'abcdef'


def test_local_and_relay_receipts_are_independent_and_old_local_uploads_resume(tmp_path):
    local = LocalUploads(tmp_path)
    legacy = hashlib.sha256(b'sample.dem:5:file').hexdigest()[:32]
    local.write_state(legacy, state='pending', source='cloud')
    fresh = local.init('sample.dem', 5, 'file')['id']
    assert fresh != legacy and local.state(legacy)['state'] == 'pending'
    with pytest.raises(KeyError):
        local.put_chunk(legacy, 0, b'abc')
    local.put_chunk(fresh, 0, b'abc')
    with pytest.raises(ValueError):
        local.put_chunk(fresh, 1, b'def')
    assert local.received(fresh) == [0] and local.state(fresh)['bytes'] == 3

    previous = hashlib.sha256(b'older.dem:5:file').hexdigest()[:32]
    local.write_state(previous, source='local', state='uploading', filename='older.dem', size=5)
    local.put_chunk(previous, 0, b'older')
    assert local.init('older.dem', 5, 'file')['id'] == previous
    assert local.complete(previous)['state'] == 'stored'


def test_ready_relay_copy_preserves_inflight_legacy_lan_receipt(tmp_path, monkeypatch):
    cloud = cloud_app(tmp_path / "relay", monkeypatch)
    project = tmp_path / "local"
    local = LocalUploads(project)
    payload = b"current demo"
    with TestClient(cloud.app, base_url="http://inbox") as client:
        uid, ready = upload(client, payload, name="example.dem")
        legacy_key = f"example.dem:{len(payload)}:1"
        local.write_state(uid, source="local", state="uploading", filename="example.dem", size=len(payload))
        local.put_chunk(uid, 0, payload[:4])
        puller = Inbox(project, url="http://inbox", token=TOKEN, client=client)
        assert (uid, "stored") in puller.run_once()
        assert puller.state(uid)["sha256"] == ready["sha256"]
        resumed = local.init("example.dem", len(payload), legacy_key)
        assert resumed["id"] == uid and resumed["received"] == [0]
        assert local.state(uid)["source"] == "local" and puller.state(uid)["source"] == "cloud"
        local.put_chunk(uid, 1, payload[4:])
        assert local.complete(uid)["path"] == puller.state(uid)["path"]
        assert len(list(local.data.joinpath("demos").glob("*.dem"))) == 1


def test_accepted_files_survive_ttl_but_incomplete_uploads_expire(tmp_path, monkeypatch):
    cloud = cloud_app(tmp_path, monkeypatch)
    with TestClient(cloud.app) as client:
        ready_id, _ = upload(client, b'accepted', name='ready.dem')
        digest = hashlib.sha256(b'duplicate').hexdigest()
        client.post('/api/inbox/known', headers=HEADERS, json={'demos':[{'sha256':digest}]})
        duplicate_id, _ = upload(client, b'duplicate', name='duplicate.dem')
        pending = client.post('/api/inbox/init', headers=HEADERS,
                              json={'filename':'pending.dem','size':10,'client_key':'pending'}).json()['id']
        for upload_id in (ready_id, duplicate_id, pending):
            meta = cloud.read_meta(upload_id)
            meta['updated_at'] = time.time() - cloud.TTL_SECONDS - 1
            cloud.write_meta(upload_id, meta)
        cloud.cleanup_stale()
        assert cloud.read_meta(pending) is None
        assert cloud.read_meta(ready_id)['status'] == 'ready'
        assert cloud.read_meta(duplicate_id)['status'] == 'duplicate'
        assert client.get(f'/api/inbox/{ready_id}/file', headers=HEADERS).content == b'accepted'


def test_merge_does_not_block_other_uploads_and_is_idempotent(tmp_path, monkeypatch):
    cloud = cloud_app(tmp_path, monkeypatch)
    entered, release = threading.Event(), threading.Event()
    original = Path.open
    def open_path(path, *args, **kwargs):
        if path.name == 'merge.part' and not entered.is_set():
            entered.set()
            assert release.wait(5)
        return original(path, *args, **kwargs)
    with TestClient(cloud.app) as client:
        first = client.post('/api/inbox/init', headers=HEADERS,
                            json={'filename':'first.dem','size':4,'client_key':'first'}).json()['id']
        client.put(f'/api/inbox/{first}/chunk/0', headers=HEADERS, content=b'demo')
        monkeypatch.setattr(Path, 'open', open_path)
        with ThreadPoolExecutor(max_workers=3) as pool:
            future = pool.submit(client.post, f'/api/inbox/{first}/complete', headers=HEADERS)
            try:
                assert entered.wait(5)
                assert cloud.read_meta(first)['status'] == 'merging'
                other = pool.submit(client.post, '/api/inbox/init', headers=HEADERS,
                                    json={'filename':'second.dem','size':4,'client_key':'second'}).result(2)
                assert other.status_code == 200
                second = other.json()['id']
                assert pool.submit(client.put, f'/api/inbox/{second}/chunk/0',
                                   headers=HEADERS, content=b'next').result(2).status_code == 200
                # Quota remains reserved for both copies while merging.
                assert cloud.reserved_bytes() >= 16
                cloud.cleanup_stale()  # Active merge is skipped without waiting for its lock.
            finally:
                release.set()
            result = future.result(5)
            assert result.status_code == 200
            assert client.post(f'/api/inbox/{first}/complete', headers=HEADERS).json() == result.json()


def test_restart_recovers_interrupted_merge_with_chunks_intact(tmp_path, monkeypatch):
    cloud = cloud_app(tmp_path, monkeypatch)
    # No lifespan: explicitly run recovery to model a fresh process.
    client = TestClient(cloud.app)
    upload_id = client.post('/api/inbox/init', headers=HEADERS,
                           json={'filename':'restart.dem','size':8,'client_key':'restart'}).json()['id']
    for index, block in enumerate((b'left', b'over')):
        client.put(f'/api/inbox/{upload_id}/chunk/{index}', headers=HEADERS, content=block)
    meta = cloud.read_meta(upload_id)
    meta.update(status='merging', updated_at=0)
    cloud.write_meta(upload_id, meta)
    (cloud.folder(upload_id) / 'merge.part').write_bytes(b'partial')
    cloud.cleanup_stale()
    assert cloud.read_meta(upload_id)['status'] == 'merging'
    cloud.recover_merges()
    assert cloud.read_meta(upload_id)['sha256'] == hashlib.sha256(b'leftover').hexdigest()
    assert client.get(f'/api/inbox/{upload_id}/file', headers={**HEADERS,'Range':'bytes=4-'}).content == b'over'
    assert not (cloud.folder(upload_id) / 'chunks').exists()
    client.close()


def test_failed_acknowledgement_keeps_recovery_chunks(tmp_path, monkeypatch):
    cloud = cloud_app(tmp_path, monkeypatch)
    client = TestClient(cloud.app)
    upload_id = client.post('/api/inbox/init', headers=HEADERS,
                           json={'filename':'ack.dem','size':4,'client_key':'ack'}).json()['id']
    client.put(f'/api/inbox/{upload_id}/chunk/0', headers=HEADERS, content=b'demo')
    original = cloud.write_meta
    def fail_ack(upload_id, meta):
        if meta['status'] == 'ready':
            raise OSError('simulated acknowledgement failure')
        return original(upload_id, meta)
    monkeypatch.setattr(cloud, 'write_meta', fail_ack)
    with pytest.raises(OSError):
        client.post(f'/api/inbox/{upload_id}/complete', headers=HEADERS)
    assert (cloud.folder(upload_id) / 'chunks' / '000000').read_bytes() == b'demo'
    assert cloud.read_meta(upload_id)['status'] == 'merging'
    monkeypatch.setattr(cloud, 'write_meta', original)
    cloud.recover_merges()
    assert cloud.read_meta(upload_id)['status'] == 'ready'
    client.close()


@pytest.mark.parametrize('registered', [False, True])
def test_relay_delete_response_loss_preserves_local_receipt(tmp_path, registered):
    uid = 'a' * 32
    demo = b'accepted demo'
    digest = hashlib.sha256(demo).hexdigest()
    ready = [{'id': uid, 'sha256': digest, 'size': len(demo), 'filename': 'accepted.dem', 'status': 'ready'}]
    attempts, downloads = [], []

    def relay(request):
        path = request.url.path
        if path == '/api/inbox/known':
            return httpx.Response(200, json={'known': int(registered)})
        if path == '/api/inbox':
            return httpx.Response(200, json={'uploads': ready})
        if request.method == 'GET' and path == f'/api/inbox/{uid}/file':
            downloads.append(uid)
            return httpx.Response(200, content=demo)
        if request.method == 'DELETE' and path == f'/api/inbox/{uid}':
            attempts.append(uid)
            if len(attempts) == 2:
                ready.clear()  # The relay deletes the file but its response gets lost.
            raise httpx.ReadTimeout('synthetic lost acknowledgement')
        pytest.fail(f'unexpected relay request: {request.method} {path}')

    with httpx.Client(transport=httpx.MockTransport(relay)) as client:
        puller = Inbox(tmp_path, url='http://inbox', token=TOKEN, client=client)
        if registered:
            atomic_json(puller.data / 'service' / 'uploads' / f'{digest}.json',
                        {'status': 'registered', 'match_id': digest, 'filename': 'first.dem'})
        expected = 'duplicate' if registered else 'stored'
        assert puller.run_once() == [(uid, expected)]
        assert ready
        assert puller.state(uid)['state'] == expected
        assert puller.run_once() == [(uid, expected)]
        assert not ready and puller.run_once() == []
        state = Inbox(tmp_path, url='http://inbox', token=TOKEN, client=client).state(uid)
        assert state['state'] == expected and not state['cloud_deleted']
        assert len(attempts) == 2 and downloads == ([] if registered else [uid])
        if not registered:
            assert Path(state['path']).read_bytes() == demo


def test_continuous_discovery_during_download_and_fifo_completion(tmp_path, monkeypatch):
    box = Inbox(tmp_path, url='http://unused', token=TOKEN)
    assert box.concurrency == 1
    rows = [{'id':f'{i:032x}','filename':f'{i}.dem','size':100,'sha256':f'{i:064x}',
             'status':'ready','created_at':i} for i in (1,2)]
    entered, discovered, release, stop = (threading.Event() for _ in range(4))
    seen = []
    monkeypatch.setattr(box, 'publish_known', lambda: 0)
    def listing():
        visible = rows if entered.is_set() else rows[:1]
        return [row for row in visible if box.state(row['id']).get('state') != 'stored']
    def pull(item):
        seen.append(item['id'])
        if item['id'] == rows[0]['id']:
            entered.set()
            assert release.wait(5)
        box.write_state(item['id'], state='stored')
        return 'stored'
    original = box.write_state
    def write_state(upload_id, **fields):
        result = original(upload_id, **fields)
        if upload_id == rows[1]['id']:
            discovered.set()
        return result
    monkeypatch.setattr(box, 'listing', listing)
    monkeypatch.setattr(box, 'pull', pull)
    monkeypatch.setattr(box, 'write_state', write_state)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(box.run, stop, 0.02)
        try:
            assert entered.wait(5)
            assert discovered.wait(5)  # Second file becomes visible without first finishing.
            assert seen == [rows[0]['id']]
            with pytest.raises(BlockingIOError):
                with file_lock(box.root / 'cloud-pull.lock', blocking=False):
                    pass
            release.set()
            deadline = time.monotonic() + 5
            while rows[1]['id'] not in seen and time.monotonic() < deadline:
                time.sleep(0.01)
            assert seen[:2] == [row['id'] for row in rows]
        finally:
            release.set()
            stop.set()
            future.result(5)
            box.close()


def test_transfer_failures_back_off_without_losing_partial(tmp_path, monkeypatch):
    box = Inbox(tmp_path, url='http://unused', token=TOKEN)
    item = {'id':'a'*32,'filename':'partial.dem','size':100,'sha256':'b'*64}
    part = box.staging / f"{item['id']}.part"
    part.write_bytes(b'partial')
    monkeypatch.setattr(box, 'download', lambda *args: (_ for _ in ()).throw(httpx.ReadTimeout('offline')))
    try:
        result = box.transfer(item)
        state = box.state(item['id'])
        assert result[1] == 'retry:ReadTimeout'
        assert state['retry_after'] > time.time()
        assert state['failure_count'] == 1 and state['bytes'] == len(b'partial')
        assert part.read_bytes() == b'partial'
    finally:
        box.close()


def test_quota_full_rejects_new_files_and_preserves_accepted_one(tmp_path, monkeypatch):
    cloud = cloud_app(tmp_path, monkeypatch)
    monkeypatch.setattr(cloud, 'MAX_TOTAL', 16)
    with TestClient(cloud.app) as client:
        upload_id, _ = upload(client, b'12345678', name='accepted.dem')
        response = client.post('/api/inbox/init', headers=HEADERS,
                               json={'filename':'extra.dem','size':8,'client_key':'extra'})
        assert response.status_code == 507
        assert client.get(f'/api/inbox/{upload_id}/file', headers=HEADERS).content == b'12345678'


def test_progress_api_sums_remaining_bytes_and_only_active_speeds(tmp_path):
    from cs2_coach.web import create_app
    from cs2_coach.storage import atomic_json
    (tmp_path / '.env').write_text(f'COACH_ADMIN_TOKEN={TOKEN}\n')
    for index, (state, size, received, speed) in enumerate([
        ('downloading',100,40,20), ('pending',200,50,999), ('stored',10,10,999)]):
        atomic_json(tmp_path / 'data/service/incoming' / f'{index}.json',
                    {'id':str(index),'state':state,'size':size,'bytes':received,'speed_bps':speed})
    with TestClient(create_app(tmp_path, worker=False)) as client:
        data = client.get('/api/uploads', headers=HEADERS).json()
    assert data['pending_bytes'] == 210
    assert data['speed_bps'] == 20
    assert data['estimated_wait_seconds'] == 10.5


def test_resume_refreshes_expiry_and_replaces_unacknowledged_temporary_chunk(tmp_path, monkeypatch):
    cloud = cloud_app(tmp_path, monkeypatch)
    client = TestClient(cloud.app)
    body = {'filename':'temporary.dem','size':4,'client_key':'temporary'}
    upload_id = client.post('/api/inbox/init', headers=HEADERS, json=body).json()['id']
    meta = cloud.read_meta(upload_id)
    meta['updated_at'] = 0
    cloud.write_meta(upload_id, meta)
    assert client.post('/api/inbox/init', headers=HEADERS, json=body).status_code == 200
    cloud.cleanup_stale()
    assert cloud.read_meta(upload_id)['status'] == 'uploading'
    chunks = cloud.folder(upload_id) / 'chunks'
    chunks.mkdir()
    (chunks / '000000.tmp').write_bytes(b'incomplete')
    assert client.put(f'/api/inbox/{upload_id}/chunk/0', headers=HEADERS, content=b'demo').status_code == 200
    assert client.post(f'/api/inbox/{upload_id}/complete', headers=HEADERS).json()['status'] == 'ready'
    client.close()
