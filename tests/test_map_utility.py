from pathlib import Path

from fastapi.testclient import TestClient

from cs2_coach.service import atomic_json, read
from cs2_coach.utility_traces import POLICY, SIDECAR
from cs2_coach.web import create_app
from tests.test_coach_web import fixture_job


ME = "76561198000000001"
MATE = "76561198000000002"
UNTRACKED = "76561198000000003"


def map_fixture(tmp_path):
    service, job = fixture_job(tmp_path)
    run = Path(job["parsed"])
    job.update(status="complete", match=read(run / "match.json"), players=[
        {"steamid": ME, "name": "样例甲", "status": "complete"},
        {"steamid": MATE, "name": "样例乙", "status": "complete"},
        {"steamid": UNTRACKED, "name": "样例丙", "status": "teammate"},
    ])
    atomic_json(service.job_path(job["id"]), job)
    return service, job, run


def save_utility(run, match_id, participants, *, first_x=0.2, parsed_run=None):
    entry = {"id": "1-smoke-1", "kind": "smoke", "round": 1, "side": "t", "layer": "upper",
             "x": 0.5, "y": 0.5, "label": "挡住视线 3 秒", "path": [[first_x, 0.3], [0.5, 0.5]],
             "affected": [{"k": "smoke", "x": 0.55, "y": 0.54, "l": "upper", "v": 3.0}]}
    atomic_json(run / SIDECAR, {"source_demo_sha256": match_id, "parsed_run": parsed_run or run.name,
                                "map_name": "de_nuke", "policy": POLICY,
                                "players": {sid: [entry] for sid in participants}})


def test_squad_only_utility_offers_a_map_without_loading_team_points_or_paths(tmp_path):
    service, job, run = map_fixture(tmp_path)
    key = job["id"]
    save_utility(run, key, [MATE, UNTRACKED])
    # Utility evidence has its own sidecar and may survive independently of other analytical features.
    (run / "coaching_features.json").unlink()
    with TestClient(create_app(service=service, worker=False)) as client:
        profile = client.get(f"/api/players/{ME}").json()
        own = profile["utility"]
        assert profile["heat"]["maps"] == own["maps"] == []
        assert own["squad_maps"] == ["de_nuke"]
        assert set(own["match_revisions"]) == {key}
        assert "paths" not in own and "affected" not in own

        teammate = client.get(f"/api/players/{MATE}").json()["utility"]
        assert [point["h"] for point in teammate["maps"][0]["points"]] == [MATE]
        team = client.get(f"/api/players/{ME}/utility").json()
        assert team["match_revisions"] == own["match_revisions"]
        assert team["maps"][0]["match_ids"] == [key]
        point, = team["maps"][0]["points"]
        assert point["h"] == MATE and point["m"] == 0
        assert "path" not in point and "affected" not in point
        track = client.get(f"/api/matches/{key}/utility").json()
        assert track["revision"] == own["match_revisions"][key]
        assert set(track["paths"]) == {f"{MATE}:1-smoke-1"}
        assert track["affected"][f"{MATE}:1-smoke-1"] == [
            {"k": "smoke", "x": 0.55, "y": 0.54, "l": "upper", "v": 3.0},
        ]
        service.caller.assert_not_called()


def test_utility_revisions_follow_sidecar_and_selected_run_with_same_match_id(tmp_path):
    service, job, old = map_fixture(tmp_path)
    key = job["id"]
    url = f"/api/players/{ME}"
    track_url = f"/api/matches/{key}/utility"
    save_utility(old, key, [MATE])
    with TestClient(create_app(service=service, worker=False)) as client:
        profile = client.get(url)
        original = profile.json()["utility"]["match_revisions"][key]
        save_utility(old, key, [MATE], first_x=0.4)
        changed = client.get(url, headers={"If-None-Match": profile.headers["ETag"]})
        assert changed.status_code == 200
        updated = changed.json()["utility"]["match_revisions"][key]
        assert updated != original
        assert client.get(track_url).json()["revision"] == updated

        new = old.with_name("selected-next")
        atomic_json(new / "manifest.json", read(old / "manifest.json"))
        atomic_json(new / "players.json", read(old / "players.json"))
        atomic_json(service.job_path(key), {**job, "parsed": str(new)})
        save_utility(new, key, [MATE], parsed_run=old.name)
        stale = client.get(url).json()["utility"]
        assert stale["squad_maps"] == [] and stale["match_revisions"] == {}
        assert client.get(f"{url}/utility").json()["maps"] == []
        assert client.get(track_url).status_code == 404

        save_utility(new, key, [MATE], first_x=0.6)
        final = client.get(url).json()["utility"]["match_revisions"][key]
        assert final not in (original, updated)
        track = client.get(track_url).json()
        assert track["revision"] == final and track["paths"][f"{MATE}:1-smoke-1"][0][0] == 0.6


def test_profile_cache_keeps_only_the_point_index_and_drops_trajectory_payloads(tmp_path):
    from cs2_coach.web import utility_sidecar

    _, job, run = map_fixture(tmp_path)
    save_utility(run, job["id"], [MATE])
    path = run / SIDECAR
    saved = read(path)
    record = saved["players"][MATE][0]
    record["path"] = [[i / 2000, .5] for i in range(2000)]
    atomic_json(path, saved)
    cached = utility_sidecar(job)
    point, = cached["players"][MATE]
    assert "path" not in point and "affected" not in point
    assert point["d"] == "挡住视线 3 秒"
