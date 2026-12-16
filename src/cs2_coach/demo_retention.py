"""Retain a single playable Demo for a limited time after a validated import."""

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
from hashlib import file_digest
import json
from lzma import LZMAError
from pathlib import Path
import re
import stat
import zipfile
from zlib import error as ZlibError

from .inputs import sha256
from .service import Service, read
from .storage import atomic_json


RETENTION_DAYS = 30
DIGEST = re.compile(r'[0-9a-f]{64}')


def same_file(path, original):
    current = path.lstat()
    return (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns, current.st_ctime_ns) == (
        original.st_dev, original.st_ino, original.st_size, original.st_mtime_ns, original.st_ctime_ns)


def recorded_files(service, job, upload=None):
    """Identify the upload and playable file using the task, manifest and receipt."""
    if job['status'] not in ('complete', 'parsed_only') or not job.get('parsed'):
        return None
    if any(not job.get(field) for field in ('source_path', 'demo_path', 'imported_at')):
        return None
    match_id = job['id']
    parsed = Path(job['parsed'])
    runs = service.data / 'parsed' / match_id
    if parsed.parent != runs or parsed.resolve() != parsed:
        return None
    if not all((parsed / name).is_file() for name in
               ('manifest.json', 'match.json', 'players.json', 'coaching_features.json', 'ai_input.json')):
        return None
    manifest = read(parsed / 'manifest.json')
    if (manifest.get('status') != 'complete' or manifest.get('validation_status') != 'no_unexplained_differences'
            or (manifest.get('source') or {}).get('demo_sha256') != match_id):
        return None

    demos = service.data / 'demos'
    if upload is None:
        source, demo = Path(job['source_path']), Path(job['demo_path'])
    else:
        receipt = read(upload)
        if receipt.get("match_id") != match_id or receipt.get("source_sha256") != upload.stem:
            return None
        filename = receipt.get("filename")
        if not filename or Path(filename).name != filename:
            return None
        source = demos / filename
        if receipt.get("source_path") and Path(receipt["source_path"]) != source:
            return None
        if receipt.get("demo_path"):
            demo = Path(receipt["demo_path"])
        elif (association := service.root / "retention-sources" / upload.name).is_file():
            saved = read(association)
            if (saved.get("source_sha256") != upload.stem or saved.get("match_id") != match_id
                    or saved.get("source_path") != str(source)):
                return None
            demo = Path(saved["demo_path"])
        elif source.suffix.lower() == ".zip" and source.is_file() and source.resolve() == source:
            # A legacy secondary wrapper has no task pointer of its own.
            with zipfile.ZipFile(source) as archive:
                entries = [e for e in archive.infolist() if not e.is_dir()]
            if len(entries) != 1:
                return None
            demo = demos / "extracted" / upload.stem / Path(entries[0].filename.replace("\\", "/")).name
        else:
            return None
    if (source.parent != demos or source.resolve() != source or demo.resolve() != demo
            or demo.suffix.lower() != '.dem'):
        return None
    if source.suffix.lower() == '.zip':
        if demo.parent.parent != demos / 'extracted':
            return None
        upload_id = demo.parent.name
    elif source == demo:
        upload_id = match_id
    else:
        return None
    if not DIGEST.fullmatch(upload_id):
        return None
    if upload is not None and upload_id != upload.stem:
        return None
    receipt_path = service.root / 'uploads' / (upload_id + '.json')
    if not receipt_path.is_file():
        return None
    receipt = read(receipt_path)
    if (receipt.get('status') != 'registered' or receipt.get('source_sha256') != upload_id
            or receipt.get('match_id') != match_id or receipt.get('filename') != source.name):
        return None
    imported_at = (job["imported_at"] if source == Path(job["source_path"]) and demo == Path(job["demo_path"])
                   else receipt["imported_at"])
    return source, demo, upload_id, receipt.get('size'), imported_at


def verified_files(job, cutoff, files):
    if files is None:
        return []
    source, demo, upload_id, upload_size, imported_at = files
    if not demo.is_file():
        return []
    demo_info = demo.lstat()
    if not stat.S_ISREG(demo_info.st_mode):
        return []
    removed = []
    if source != demo and source.exists():
        source_info = source.lstat()
        if not stat.S_ISREG(source_info.st_mode) or (upload_size is not None and source_info.st_size != upload_size):
            return []
        with zipfile.ZipFile(source) as archive:
            payload = [entry for entry in archive.infolist() if not entry.is_dir()]
            if (len(payload) != 1 or Path(payload[0].filename.replace('\\', '/')).name != demo.name
                    or payload[0].file_size != demo_info.st_size or payload[0].flag_bits & 1
                    or sha256(source) != upload_id):
                return []
            with archive.open(payload[0]) as contents:
                if file_digest(contents, 'sha256').hexdigest() != job['id']:
                    return []
        removed.append((source, source_info))

    imported = datetime.fromisoformat(imported_at)
    if imported.tzinfo is None:
        return []
    if imported <= cutoff and demo_info.st_mtime <= cutoff.timestamp():
        removed.append((demo, demo_info))
    if not removed or sha256(demo) != job['id']:
        return []
    if any(not same_file(path, info) for path, info in [*removed, (demo, demo_info)]):
        return []
    return removed


def prune_demos(service, *, apply=False, now=None, days=RETENTION_DAYS):
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=days)
    totals = Counter()
    receipts = {}
    for path in (service.root / "uploads").glob("*.json"):
        if DIGEST.fullmatch(path.stem):
            try:
                receipt = read(path)
                if receipt.get("status") == "registered" and receipt.get("source_sha256") == path.stem:
                    receipts.setdefault(receipt["match_id"], []).append(path)
            except (OSError, ValueError, KeyError, AttributeError, TypeError):
                totals["errors"] += 1
    for record in sorted((service.root / 'matches').glob('*.json')):
        if not DIGEST.fullmatch(record.stem):
            continue
        try:
            job = read(record)
            if job.get('id') != record.stem or job.get('status') not in ('complete', 'parsed_only'):
                continue
            lock = service.job_lock(record.stem)
            if lock is None:
                totals['busy'] += 1
                continue
            with lock:
                job = read(record)
                if job.get('id') != record.stem:
                    continue
                primary = recorded_files(service, job)
                verified = dict(verified_files(job, cutoff, primary))
                for receipt in receipts.get(record.stem, []):
                    if primary and receipt.stem == primary[2]:
                        continue
                    files = recorded_files(service, job, receipt)
                    removals = dict(verified_files(job, cutoff, files))
                    if apply and files and files[0] in removals and not read(receipt).get("demo_path"):
                        # Retain the verified link after disposing of the legacy wrapper.
                        atomic_json(service.root / "retention-sources" / receipt.name,
                                    {"match_id": job["id"], "source_sha256": receipt.stem,
                                     "source_path": str(files[0]), "demo_path": str(files[1])})
                    verified.update(removals)
                for path, info in verified.items():
                    if apply:
                        if not same_file(path, info):
                            break
                        path.unlink()
                    totals['zip' if path.suffix.lower() == '.zip' else 'dem'] += 1
                    totals['bytes'] += info.st_size
        except (OSError, ValueError, TypeError, KeyError, EOFError, NotImplementedError, zipfile.BadZipFile,
                LZMAError, ZlibError):
            totals['errors'] += 1
    return {key: totals[key] for key in ('zip', 'dem', 'bytes', 'busy', 'errors')}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path)
    parser.add_argument('--days', type=int, default=RETENTION_DAYS)
    parser.add_argument('--apply', action='store_true', help='删除已核验的文件，默认仅预览')
    args = parser.parse_args()
    if args.days < 1:
        parser.error('--days 必须至少为 1')
    result = prune_demos(Service(Path.cwd(), args.data_dir), apply=args.apply, days=args.days)
    print(json.dumps({'applied': args.apply, 'days': args.days, **result}))
    return int(result['errors'] > 0)


if __name__ == '__main__':
    raise SystemExit(main())
