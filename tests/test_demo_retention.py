from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from cs2_coach.demo_retention import prune_demos
from cs2_coach.inputs import sha256
from cs2_coach.service import Service, atomic_json, read


NOW = datetime(2026, 11, 29, tzinfo=timezone.utc)


def completed_demo(service, name, *, age, status='complete',
                   validation='no_unexplained_differences', extra_file=False):
    source = service.data / 'demos' / name
    content = b'PBDEMS2\0' + name.encode()
    if source.suffix == '.zip':
        with ZipFile(source, 'w') as archive:
            archive.writestr('sample.dem', content)
            if extra_file:
                archive.writestr('notes.txt', 'fixture')
    else:
        source.write_bytes(content)
    receipt = service.ingest(source)
    match_id = receipt['match_id']
    job_file = service.job_path(match_id)
    job = read(job_file)
    demo = Path(job['demo_path'])
    imported_at = NOW - timedelta(days=age)
    for path in {source, demo}:
        os.utime(path, (imported_at.timestamp(), imported_at.timestamp()))
    parsed = service.data / 'parsed' / match_id / 'run'
    for filename in ('match.json', 'players.json', 'coaching_features.json', 'ai_input.json'):
        atomic_json(parsed / filename, {})
    atomic_json(parsed / 'manifest.json', {
        'status': 'complete', 'validation_status': validation, 'source': {'demo_sha256': match_id},
    })
    job.update(status=status, parsed=str(parsed), imported_at=imported_at.isoformat())
    atomic_json(job_file, job)
    return source, demo, job_file


def test_prune_keeps_recent_replay_and_leaves_dedup_receipts(tmp_path):
    service = Service(tmp_path)
    recent_zip, recent_demo, recent_job = completed_demo(service, 'recent.zip', age=5)
    expired_zip, expired_demo, expired_job = completed_demo(service, 'expired.zip', age=35)
    expired_direct, _, _ = completed_demo(service, 'expired.dem', age=35)
    legacy_path = service.root / 'uploads' / f'{expired_demo.parent.name}.json'
    legacy_receipt = read(legacy_path)
    legacy_receipt.pop('size')
    atomic_json(legacy_path, legacy_receipt)
    archived_job = expired_job.read_bytes()
    recent_bytes = recent_demo.read_bytes()

    assert prune_demos(service, now=NOW)['zip'] == 2
    assert expired_demo.exists() and recent_zip.exists()
    stats = prune_demos(service, apply=True, now=NOW)
    assert (stats['zip'], stats['dem'], stats['errors']) == (2, 2, 0)
    assert not any(p.exists() for p in (recent_zip, expired_zip, expired_demo, expired_direct))
    assert recent_demo.read_bytes() == recent_bytes
    assert Path(read(recent_job)['demo_path']) == recent_demo and expired_job.read_bytes() == archived_job
    assert len(list((service.root / 'uploads').glob('*.json'))) == 3
    later = prune_demos(service, apply=True, now=NOW + timedelta(days=30))
    assert later['zip'] == 0 and later['dem'] == 1 and not recent_demo.exists()


def test_prune_skips_unvalidated_changed_busy_and_unknown_files(tmp_path):
    service = Service(tmp_path)
    keep = [
        completed_demo(service, 'blocked.zip', age=60, status='blocked'),
        completed_demo(service, 'mismatch.zip', age=60, validation='differences'),
        completed_demo(service, 'extra.zip', age=60, extra_file=True),
        completed_demo(service, 'changed.zip', age=60),
        completed_demo(service, 'busy.zip', age=60),
    ]
    changed_demo = keep[-2][1]
    data = changed_demo.read_bytes()
    changed_demo.write_bytes(data[:-1] + b'X')
    os.utime(changed_demo, (0, 0))
    unknown = service.data / 'demos/unknown.dem'
    unknown.write_bytes(b'unknown')
    with service.job_lock(keep[-1][2].stem):
        assert prune_demos(service, apply=True, now=NOW) == {
            'zip': 0, 'dem': 0, 'bytes': 0, 'busy': 1, 'errors': 0,
        }
    assert unknown.exists() and all(source.exists() and demo.exists() for source, demo, _ in keep)


def test_prune_keeps_zip_when_its_same_size_demo_has_a_different_digest(tmp_path):
    service = Service(tmp_path)
    source, demo, job_file = completed_demo(service, 'expired.zip', age=60)
    original = demo.read_bytes()
    receipt = read(service.root / 'uploads' / f'{demo.parent.name}.json')
    with ZipFile(source, 'w', compression=ZIP_DEFLATED) as wrapper:
        wrapper.writestr(demo.name, original[:-1] + b'X')
    digest = sha256(source)
    folder = demo.parent.rename(demo.parent.with_name(digest))
    demo = folder / demo.name
    atomic_json(job_file, {**read(job_file), 'demo_path': str(demo)})
    atomic_json(service.root / 'uploads' / f'{digest}.json',
                {**receipt, 'source_sha256': digest, 'size': source.stat().st_size, 'demo_path': str(demo)})

    assert prune_demos(service, now=NOW)['zip'] == 0
    result = prune_demos(service, apply=True, now=NOW)
    assert (result['zip'], result['dem'], result['errors']) == (0, 0, 0)
    assert source.exists() and demo.read_bytes() == original
