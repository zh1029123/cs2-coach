"""Apply a local backfill to the validated run selected by each match."""

from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
import re

import pyarrow.parquet as pq

from cs2_coach.analysis import validated_manifest
from cs2_coach.features import parse_document_matches
from cs2_coach.inputs import sha256
from cs2_coach.service import read
from cs2_coach.storage import atomic_json, backup_once, file_lock


def read_parse_document(run, filename):
    document = read(run / filename)
    return document if parse_document_matches(document, run.parent.name, run.name) else None


def complete_event_stream(manifest, name, saved=None):
    """A target-team event export alone cannot establish full-match coverage."""
    counts = (manifest.get("event_counts") or {}).get(name) or {}
    parsed = counts.get("parsed")
    return (type(parsed) is int and parsed >= 0 and parsed == counts.get("saved")
            and (saved is None or parsed == saved))


def saved_event_rows(run, manifest, name):
    """Verify an event export count, including intentionally omitted empty tables."""
    saved = (manifest.get("event_counts") or {}).get(name, {}).get("saved")
    if type(saved) is not int or saved < 0:
        return None
    path = run / "events" / f"{name}.parquet"
    rows = pq.read_table(path).to_pylist() if path.is_file() else []
    return rows if len(rows) == saved else None


def verified_demo(run, manifest):
    value = manifest.get("demo_path")
    if not value or not Path(value).is_file():
        return None, "原始 Demo 缺失"
    demo = Path(value)
    try:
        digest = sha256(demo)
    except OSError:
        return None, "无法读取原始 Demo"
    if digest != run.parent.name:
        return None, "原始 Demo 与已选解析的摘要不一致"
    return demo, None


def position_round_events(run, manifest, events, ids):
    """Reuse the live parser's exclusion of target-team controlled BOT rounds."""
    takeovers = saved_event_rows(run, manifest, "bot_takeover")
    if takeovers is None:
        coverage = manifest.get("feature_coverage") or {}
        if "bot_takeover" in (manifest.get("event_counts") or {}) or coverage.get("bot_takeover_rounds") != []:
            return None, None
    excluded = {e["analysis_round"] for e in (takeovers or [])
                if e.get("analysis_round") is not None and e.get("user_steamid") in ids}
    return {k: [e for e in rows if e.get("analysis_round") not in excluded]
            for k, rows in events.items()}, sorted(excluded)


def selected_run(data, job_path):
    key = job_path.stem
    try:
        job = read(job_path)
        if job.get("id") != key or job.get("status") == "blocked" or not job.get("parsed"):
            return None
        run = Path(job["parsed"])
        if run.parent != data / "parsed" / key or run.resolve() != run:
            return None
        manifest = read(run / "manifest.json")
        if validated_manifest(manifest, key):
            return run, manifest
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    return None


@contextmanager
def locked_matches(root, match_ids):
    """Acquire match locks in order, after the caller holds the worker lock."""
    keys = sorted(set(match_ids))
    with ExitStack() as locks:
        for key in keys:
            if not re.fullmatch(r"[0-9a-f]{64}", key):
                raise ValueError("比赛 ID 无效")
            locks.enter_context(file_lock(root / "locks" / f"{key}.lock", blocking=False))
        yield set(keys)


def run_backfill(data, apply, archive, plan):
    service = data / "service"

    def lock(path):
        return file_lock(path, blocking=False) if apply else nullcontext()

    results = []
    with lock(service / "worker.lock"):
        for job_path in sorted((service / "matches").glob("*.json")):
            if not re.fullmatch(r"[0-9a-f]{64}", job_path.stem):
                continue
            with lock(service / "locks" / (job_path.stem + ".lock")):
                selected = selected_run(data, job_path)
                if selected is None:
                    continue
                run, manifest = selected
                result, updates = plan(run, manifest)
                if result is None:
                    continue
                if apply:
                    backup = archive / run.relative_to(data)
                    for name in updates:
                        target = run / name
                        if target.is_file():
                            backup_once(target, backup / name)
                    for name, value in updates.items():
                        atomic_json(run / name, value)
                results.append(result)
    return results
