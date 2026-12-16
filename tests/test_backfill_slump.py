"""历史「蛆」补算脚本的口径测试：前六把用全部数据，第七把起只用更早的比赛。"""

import importlib.util
from pathlib import Path

import pytest

from cs2_coach.service import Service, atomic_json, read
from cs2_coach.storage import file_lock


def load_script():
    path = Path(__file__).resolve().parents[1] / "scripts" / "backfill_slump.py"
    spec = importlib.util.spec_from_file_location("backfill_slump", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_jobs(tmp_path, count):
    service = Service(tmp_path)
    for index in range(count):
        digest = f"{index:064x}"
        parsed = service.data / "parsed" / digest / "run"
        atomic_json(parsed / "players.json", [
            {"steamid": "76561198000000001", "name": "P", "status": "present", "tracked": True,
             "local_rating": {"value": 1.0}, "rws": {"value": 10.0}, "adr": 80.0, "rounds_played": 24}])
        atomic_json(parsed / "match.json", {"map_name": "de_nuke", "round_count": 24, "teams": []})
        atomic_json(parsed / "manifest.json", {"status": "complete", "validation_status": "no_unexplained_differences",
                                               "source": {"demo_sha256": digest}})
        atomic_json(service.job_path(digest), {
            "id": digest, "filename": f"m{index:02d}.zip", "imported_at": f"2026-09-18T00:00:{index:02d}Z",
            "analysis_id": "run-one",
            "status": "complete", "parsed": str(parsed), "match": {"map_name": "de_nuke", "round_count": 24, "teams": []},
            "players": [{"steamid": "76561198000000001", "name": "P", "status": "complete"}]})
    return service


def test_new_baselines_use_the_same_selected_rating_as_the_match_page(tmp_path):
    service = make_jobs(tmp_path, 2)
    jobs = list(service.jobs())
    sid = jobs[0]['players'][0]['steamid']
    replacement = {'version': 'local_linear_v4', 'value': 1.16}
    atomic_json(service.data / 'reference/historical_metric_recovery.json', {
        'version': 1, 'matches': {
            job['id']: {'run': 'other' if i else 'run', 'players': {sid: {'rating': replacement}}}
            for i, job in enumerate(jobs)
        }})
    history = {r['id']: r['players'][0]['stats']['local_rating'] for r in service.slump_history()}
    assert history[jobs[0]['id']] == service.scored_job(jobs[0])['players'][0]['stats']['local_rating'] == replacement
    assert history[jobs[1]['id']] == {'value': 1.0}


def test_hybrid_mode_uses_all_data_for_the_first_six_matches(tmp_path, monkeypatch):
    module = load_script()
    service = make_jobs(tmp_path, 9)
    jobs = module.ordered_jobs(service)
    calls = []

    def fake_slump(rows):
        calls.append(len(rows))
        return {}

    monkeypatch.setattr(module, "slump_map", fake_slump)
    module.verdicts_for(service, jobs, "hybrid")
    # 先整体算一次（前六把用它），之后第 7 把起每次带上"本场 + 更早的场次"。
    assert calls == [9, 7, 8, 9]


def test_apply_freezes_only_missing_verdicts_without_force(tmp_path, monkeypatch):
    module = load_script()
    service = make_jobs(tmp_path, 3)
    job = read(service.job_path(f"{0:064x}"))
    job.update(slump={"score": -5.0, "name": "old"}, slump_computed_at="2026-09-18T00:00:00+00:00")
    atomic_json(service.job_path(f"{0:064x}"), job)
    monkeypatch.setattr(module, "slump_map", lambda rows: {})
    results, archive = module.backfill(tmp_path, tmp_path / "data", True, "hybrid", force=False)
    assert results[0]["status"] == "already_frozen"
    assert read(service.job_path(f"{0:064x}"))["slump"]["score"] == -5.0
    assert results[1]["status"] == "computed"
    assert read(service.job_path(f"{1:064x}"))["slump_rule_version"] == module.SLUMP_VERSION
    assert "slump_computed_at" not in read(archive / f"{1:064x}.json")


@pytest.mark.parametrize("lock_name", ["worker.lock", f"locks/{0:064x}.lock"])
def test_apply_does_not_overwrite_a_locked_job(tmp_path, lock_name):
    module = load_script()
    service = make_jobs(tmp_path, 1)
    path = service.job_path(f"{0:064x}")
    before = path.read_bytes()
    with file_lock(service.root / lock_name):
        with pytest.raises(BlockingIOError):
            module.backfill(tmp_path, service.data, True)
        assert path.read_bytes() == before
    assert not (service.data / "archive").exists()
