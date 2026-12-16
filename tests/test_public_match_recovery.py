from pathlib import Path

from fastapi.testclient import TestClient

from cs2_coach.storage import atomic_json
from cs2_coach.web import create_app
from tests.test_coach_web import fixture_job


def test_missing_player_archive_does_not_hide_other_matches(tmp_path):
    service, job = fixture_job(tmp_path)
    sid = "76561198000000001"
    damaged_id = "b" * 64
    player = {"steamid": sid, "name": "合成选手", "status": "complete"}
    match = {"map_name": "de_nuke", "round_count": 21,
             "teams": [{"score": 13, "tracked_steamids": [sid]}, {"score": 8, "tracked_steamids": []}]}
    healthy = {**job, "status": "parsed_only", "players": [player], "match": match}
    atomic_json(service.job_path(job["id"]), healthy)
    archived = service.data / "parsed" / damaged_id / "run"
    atomic_json(archived / "manifest.json", {"status": "complete", "validation_status": "no_unexplained_differences"})
    atomic_json(service.job_path(damaged_id), {**healthy, "id": damaged_id, "parsed": str(archived)})
    job_before = service.job_path(damaged_id).read_bytes()

    with TestClient(create_app(service=service, worker=False)) as client:
        response = client.get("/api/matches")
        assert response.status_code == 200
        rows = {row["id"]: row for row in response.json()}
        assert rows[job["id"]]["statistics_eligible"] is True
        assert rows[damaged_id]["status"] == "blocked"
        assert rows[damaged_id]["statistics_eligible"] is False
        detail = client.get(f"/api/matches/{damaged_id}").json()
        assert detail["mvp_steamids"] == []
        assert "数据暂不可用" in detail["error"]
        assert detail["players"][0].get("stats") is None

    assert not (archived / "players.json").exists()
    assert Path(service.job_path(damaged_id)).read_bytes() == job_before


def test_overview_loads_shared_match_snapshot_once_and_refreshes(tmp_path, monkeypatch):
    service, job = fixture_job(tmp_path)
    sid = "76561198000000001"
    player = {"steamid": sid, "name": "原名", "status": "complete"}
    job.update(status="parsed_only", players=[player], match={"map_name": "de_nuke", "round_count": 21})
    atomic_json(service.job_path(job["id"]), job)
    original = service.public_jobs
    calls = []

    def counted(rows, **kwargs):
        calls.append(1)
        yield from original(rows, **kwargs)

    monkeypatch.setattr(service, "public_jobs", counted)
    with TestClient(create_app(service=service, worker=False)) as client:
        assert client.get("/api/matches").json()[0]["players"][0]["name"] == "原名"
        assert client.get("/api/summary").status_code == 200
        assert len(calls) == 1

        job["players"][0]["name"] = "改名"
        atomic_json(service.job_path(job["id"]), job)
        assert client.get("/api/summary").status_code == 200
        assert client.get("/api/matches").json()[0]["players"][0]["name"] == "改名"
        assert len(calls) == 2
