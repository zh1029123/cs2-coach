"""Independent, temporary match history. Exercise the actual read routes and local upload lifecycle."""
from collections import Counter
from pathlib import Path

from fastapi.testclient import TestClient

from cs2_coach.service import Service, atomic_json
from cs2_coach.web import create_app


SID, MATE = "76561198000000001", "76561198000000002"
KEY = "a" * 64


def history(project):
    service = Service(project)
    parsed = service.data / "parsed" / KEY / "old-run"
    match = {"map_name": "de_nuke", "round_count": 24,
             "teams": [{"score": 12, "tracked_steamids": [SID]}, {"score": 12, "tracked_steamids": []}]}
    players = [{"steamid": SID, "name": "甲", "status": "complete"},
               {"steamid": MATE, "name": "乙", "status": "absent"}]
    job = {"id": KEY, "filename": "fixture.dem", "match": match, "analysis_id": "old", "status": "complete",
           "players": players, "parsed": str(parsed)}
    atomic_json(parsed / "players.json", [{"steamid": SID, "status": "present", "tracked": True, "k": 0}])
    atomic_json(parsed / "manifest.json", {"status": "complete", "source": {"demo_sha256": KEY},
                                          "validation_status": "no_unexplained_differences"})
    atomic_json(service.report_path(job, SID), {"status": "complete", "parsed_run": parsed.name,
                                               "report": {"summary": "既有单场总结"}})
    atomic_json(service.job_path(KEY), job)
    return service, parsed, job


def test_old_report_absent_player_and_partial_platform_snapshot(tmp_path):
    service, parsed, job = history(tmp_path)
    platform = service.data / "platform" / "sample.json"
    atomic_json(platform, {"scores": {}})
    atomic_json(service.job_path(KEY), {**job, "platform_scores": str(platform)})
    with TestClient(create_app(service=service, worker=False)) as client:
        url = f"/api/matches/{KEY}/players/"
        full = client.get(url + SID)
        assert full.is_success
        assert full.json()["analysis"]["report"]["summary"] == "既有单场总结"
        assert full.json()["stats"]["k"] == 0
        assert full.json()["features"] is None
        atomic_json(parsed / "coaching_features.json", {"players": [{"steamid": SID}], "policy": {}})
        absent = client.get(url + MATE)
        assert absent.is_success and absent.json()["player"]["status"] == "absent"
        assert absent.json()["stats"] is None and absent.json()["features"] is None
        assert client.get(f"/api/matches/{KEY}").json()["mvp_steamids"] == []
    assert not service.report_path(job, MATE).exists()


def test_homepage_shares_cold_reads_and_revalidates_both_routes(tmp_path, monkeypatch):
    service, parsed, job = history(tmp_path)
    reads = Counter()
    read_text = Path.read_text

    def counted(path, *args, **kwargs):
        reads[path] += 1
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counted)
    with TestClient(create_app(service=service, worker=False)) as client:
        routes = ["/api/matches", "/api/summary"]
        initial = [client.get(route) for route in routes]
        assert all(response.is_success for response in initial)
        assert reads[service.job_path(KEY)] == reads[parsed / "players.json"] == 1
        assert reads[service.report_path(job, SID)] == 0
        reads.clear()
        for route, original in zip(routes, initial, strict=True):
            assert client.get(route, headers={"If-None-Match": original.headers["etag"]}).status_code == 304
        assert not reads
        atomic_json(service.job_path(KEY), {**job, "status": "analyzing"})
        changed = client.get(routes[0], headers={"If-None-Match": initial[0].headers["etag"]})
        assert changed.status_code == 200 and changed.json()[0]["status"] == "analyzing"
        assert reads[service.job_path(KEY)] == 1


def test_upload_progress_uses_public_visibility_and_keeps_distinct_sizes(tmp_path):
    service, _, job = history(tmp_path)
    for size, digit in [(94, "1"), (148, "2")]:
        atomic_json(service.root / "uploads" / (digit * 64 + ".json"),
                    {"filename": "same.dem", "size": size, "status": "registered", "match_id": KEY})
    failed_id = "b" * 64
    atomic_json(service.job_path(failed_id), {"id": failed_id, "status": "failed", "players": [], "error": "解析失败"})
    for marker, key in [("a", KEY), ("b", failed_id)]:
        atomic_json(service.root / "incoming" / (marker * 32 + ".json"),
                    {"id": marker * 32, "filename": "fixture.dem", "state": "stored", "match_id": key})
    app = create_app(service=service, worker=False)
    with TestClient(app) as client:
        assert client.get("/api/uploads").status_code == 401
        assert client.get(f"/api/matches/{failed_id}").status_code == 404
        (tmp_path / ".env").write_text("COACH_ADMIN_TOKEN=fixture-only\n")
        headers = {"X-Coach-Token": "fixture-only"}
        known = client.get("/api/upload/config", headers=headers).json()["demos"]
        assert {row["size"] for row in known if row["filename"] == "same.dem"} == {94, 148}
        rows = client.get("/api/uploads", headers=headers).json()["uploads"]
        assert {r["job"]["id"]: r["job"]["viewable"] for r in rows} == {job["id"]: True, failed_id: False}
        assert client.get("/api/status").json()["uploads"] == []


def test_repeated_add_after_completion_does_not_requeue_or_mutate_any_record(tmp_path):
    service, _, job = history(tmp_path)
    job["players"][1]["status"] = "teammate"
    atomic_json(service.job_path(KEY), job)
    (tmp_path / ".env").write_text("COACH_ADMIN_TOKEN=fixture-only\n")
    headers = {"X-Coach-Token": "fixture-only"}
    body = {"match_id": KEY, "steamid": MATE}
    with TestClient(create_app(service=service, worker=False)) as client:
        assert client.post("/api/roster/players", json=body, headers=headers).json()["added"]
        job["players"][1]["status"] = "complete"
        atomic_json(service.job_path(KEY), job)
        before = service.job_path(KEY).read_bytes()
        repeat = client.post("/api/roster/players", json=body, headers=headers)
        assert repeat.json()["added"] is False and repeat.json()["status"] == "complete"
        assert service.job_path(KEY).read_bytes() == before
        assert not service.report_path(job, MATE).exists()
