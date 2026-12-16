from pathlib import Path
from unittest.mock import Mock

import pytest

from cs2_coach.service import Service, atomic_json, read
from tests.test_coach_web import fixture_job


def test_public_job_keeps_selected_ledger_when_report_or_parse_is_missing(tmp_path):
    service = Service(tmp_path)
    sid = "76561198000000001"
    key = "a" * 64
    job = {"id": key, "status": "queued", "players": [{"steamid": sid, "status": "queued"}]}
    other = service.data / "reports" / key / "ai" / "other" / sid / "result.json"
    atomic_json(other, {"report": {"summary": "其他版本"}, "unknown_cost_requests": 9})

    queued = service.public_job(job, timing={})
    assert queued["players"] == job["players"]
    assert queued["cost_estimate"]["unknown_requests"] == 0

    job["players"][0]["analysis_id"] = "selected"
    destination = service.report_path(job, sid)
    record = {"parsed_run": "r1", "report": {"summary": "已保存的报告"}, "unknown_cost_requests": 2}
    atomic_json(destination, record)
    unparsed = service.public_job(job, timing={})
    assert unparsed["players"][0]["summary"] is None
    assert unparsed["cost_estimate"]["unknown_requests"] == 2
    assert "summary" not in job["players"][0]

    run = service.data / "parsed" / key / "r1"
    job["parsed"] = str(run)
    stats = {"steamid": sid, "status": "present", "rounds_played": 20}
    atomic_json(run / "players.json", [stats])
    atomic_json(run / "manifest.json", {"status": "complete", "validation_status": "no_unexplained_differences"})
    atomic_json(destination, {**record, "report": None})
    parsed = service.public_job(job, timing={})
    assert parsed["statistics_eligible"]
    assert parsed["players"][0]["summary"] is None
    assert parsed["players"][0]["stats"] == stats
    assert parsed["cost_estimate"]["unknown_requests"] == 2

    atomic_json(destination, record)
    assert service.public_job(job, timing={})["players"][0]["summary"] == "已保存的报告"


@pytest.mark.parametrize("fault", ["other_demo", "other_folder", "missing_manifest", "unfinished_parse"])
def test_resumed_parse_revalidates_identity_before_queuing_paid_work(tmp_path, fault):
    caller = Mock()
    service, job = fixture_job(tmp_path, caller)
    run = Path(job["parsed"])
    manifest = read(run / "manifest.json")
    if fault == "other_demo":
        atomic_json(run / "manifest.json", {**manifest, "source": {"demo_sha256": "b" * 64}})
    elif fault == "other_folder":
        other = run.parent.with_name("b" * 64) / run.name
        atomic_json(other / "manifest.json", manifest)
        job["parsed"] = str(other)
    elif fault == "missing_manifest":
        (run / "manifest.json").unlink()
    else:
        atomic_json(run / "manifest.json", {**manifest, "status": "processing"})
    service.process_job(job)
    assert read(service.job_path(job["id"]))["status"] == "blocked"
    assert not service.public_job(job)["statistics_eligible"]
    assert not (service.data / "reports").exists()
    caller.assert_not_called()


def test_personal_input_from_other_demo_never_opens_request_journal(tmp_path):
    caller = Mock()
    service, job = fixture_job(tmp_path, caller)
    path = Path(job["parsed"]) / "ai_input.json"
    atomic_json(path, {**read(path), "source_demo_sha256": "b" * 64})
    service.process_job(job)
    for player in job["players"]:
        result = read(service.report_path(job, player["steamid"]))
        assert (result["status"], result["request_state"], result["attempt_count"]) == ("failed", "not_sent", 0)
    caller.assert_not_called()


@pytest.mark.parametrize("rows", [[], [{"steamid": "76561198000000999", "status": "present"}],
                                  [{"steamid": "76561198000000001", "status": "absent"}]])
def test_incomplete_scoreboard_cannot_count_or_start_paid_work(tmp_path, rows):
    caller = Mock()
    service, job = fixture_job(tmp_path, caller)
    job["players"] = [{"steamid": "76561198000000001", "name": "样例", "status": "queued"}]
    atomic_json(Path(job["parsed"]) / "players.json", rows)
    assert service.public_job(job)["statistics_eligible"] is False
    service.process_job(job)
    assert job["status"] == "blocked"
    caller.assert_not_called()
