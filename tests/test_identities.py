import json

from fastapi.testclient import TestClient

from cs2_coach import identities
from cs2_coach.service import Service, atomic_json
from cs2_coach.web import create_app

PRIMARY = "76561198000001002"
ALIAS = "76561198000001003"


def test_load_ignores_invalid_entries(tmp_path):
    assert identities.load(tmp_path) == {}
    reference = tmp_path / "reference"
    reference.mkdir()
    (reference / "identities.json").write_text(
        json.dumps({"aliases": {ALIAS: PRIMARY, PRIMARY: PRIMARY, "bad": PRIMARY, ALIAS + "1": "not-a-steamid"}}), encoding="utf-8")
    assert identities.load(tmp_path) == {ALIAS: PRIMARY}
    (reference / "identities.json").write_text("{broken", encoding="utf-8")
    assert identities.load(tmp_path) == {}
    (reference / "identities.json").write_text(json.dumps({"aliases": []}), encoding="utf-8")
    assert identities.load(tmp_path) == {}


def test_canonical_follows_chains_and_survives_cycles():
    third = "76561198000000003"
    assert identities.canonical({ALIAS: PRIMARY}, ALIAS) == PRIMARY
    assert identities.canonical({ALIAS: PRIMARY}, "76561198000000009") == "76561198000000009"
    chained = {ALIAS: PRIMARY, PRIMARY: third}
    assert identities.canonical(chained, ALIAS) == third
    cyclic = {ALIAS: PRIMARY, PRIMARY: ALIAS}  # 配置写错也不能死循环
    assert identities.canonical(cyclic, ALIAS) in {ALIAS, PRIMARY}


def test_names_prefer_the_canonical_account(tmp_path):
    matches = [
        {"players": [{"steamid": ALIAS, "name": "示例别名账号"}]},
        {"players": [{"steamid": PRIMARY, "name": "示例主账号"}]},
    ]
    names = identities.names_by_identity(matches, {ALIAS: PRIMARY})
    assert names == {PRIMARY: "示例主账号"}


def build_job(service, digest, rows, map_name="de_nuke"):
    parsed = service.data / "parsed" / digest / "run"
    base = [{"steamid": sid, "name": name, "status": "present", "k": 10, "d": 10, "a": 5, "adr": 80.0,
             "rounds_played": 10, "damage": 800, "live_damage": 800, "rws": {"value": 10.0},
             "local_rating": {"value": 1.1, "status": "available"}} for sid, name in rows]
    atomic_json(parsed / "players.json", base)
    atomic_json(parsed / "coaching_features.json", {"players": [{
        "steamid": sid, "kast": {"numerator": 8, "denominator": 10, "value": 0.8},
        "headshot_rate": {"numerator": 5, "denominator": 10, "value": 0.5},
        "opening_duel_win_rate": {"numerator": 2, "denominator": 4, "value": 0.5},
        "multikill_rounds": {"2": 1}, "clutches_by_size": {}} for sid, _ in rows], "policy": {}})
    atomic_json(parsed / "manifest.json", {"status": "complete", "validation_status": "no_unexplained_differences"})
    atomic_json(parsed / "match.json", {"map_name": map_name, "round_count": 10, "teams": []})
    job = {"id": digest, "filename": f"{digest[:8]}.dem", "imported_at": "2026-09-18T00:00:00Z", "analysis_id": "one",
           "status": "complete", "parsed": str(parsed),
           "match": {"map_name": map_name, "round_count": 10,
                     "teams": [{"score": 13, "tracked_steamids": [sid for sid, _ in rows]}, {"score": 7, "tracked_steamids": []}]},
           "players": [{"steamid": sid, "name": name, "status": "complete"} for sid, name in rows]}
    atomic_json(service.job_path(digest), job)
    return job


def test_api_merges_alias_accounts_into_one_player(tmp_path):
    service = Service(tmp_path)
    reference = service.data / "reference"
    reference.mkdir(parents=True, exist_ok=True)
    (reference / "identities.json").write_text(json.dumps({"aliases": {ALIAS: PRIMARY}}), encoding="utf-8")
    build_job(service, "a" * 64, [(ALIAS, "示例别名账号")], map_name="de_mirage")
    build_job(service, "b" * 64, [(PRIMARY, "示例主账号")], map_name="de_nuke")

    with TestClient(create_app(tmp_path, worker=False, service=service)) as client:
        players = client.get("/api/players").json()
        matches = client.get("/api/matches").json()
        index = client.get("/api/players/index")
        assert index.status_code == 200
        assert index.json()[0]["match_count"] == 2
        assert set(index.json()[0]).isdisjoint({"matches", "blocks", "heat", "utility"})
        assert client.get("/api/players/index", headers={"If-None-Match": index.headers["etag"]}).status_code == 304
        assert client.get(f"/api/players/{ALIAS}").json() == players[0]

    assert len(players) == 1
    merged = players[0]
    assert merged["steamid"] == PRIMARY and merged["name"] == "示例主账号"
    assert merged["aliases"] == [ALIAS]
    assert len(merged["matches"]) == 2
    assert {m["account_steamid"] for m in merged["matches"]} == {ALIAS, PRIMARY}
    assert merged["totals"]["matches"] == 2 and merged["totals"]["rating"]["value"] == 1.1
    aliased = next(m for m in matches if m["id"] == "a" * 64)
    assert aliased["players"][0]["name"] == "示例主账号"          # 展示名统一
    assert aliased["players"][0]["steamid"] == ALIAS              # 原始账号保留
    assert aliased["players"][0]["canonical_steamid"] == PRIMARY
    assert aliased["players"][0]["merged"] is True
    plain = next(m for m in matches if m["id"] == "b" * 64)
    assert plain["players"][0].get("merged") is None


def test_fixed_name_preserves_member_identity_across_platforms(tmp_path):
    from cs2_coach.mcp_stats import find_players, get_match
    from cs2_coach.mcp_store import QueryStore, Scope

    service = Service(tmp_path)
    atomic_json(service.data / "reference/identities.json", {
        "aliases": {ALIAS: PRIMARY},
        "display_names": {PRIMARY: "固定成员名"},
    })
    build_job(service, "a" * 64, [(PRIMARY, "原平台昵称")])
    job = build_job(service, "b" * 64, [(ALIAS, "5E平台昵称")])
    job["filename"] = "g161-20261115004641000000000_de_nuke.zip"
    atomic_json(service.job_path(job["id"]), job)

    with TestClient(create_app(tmp_path, worker=False, service=service)) as client:
        player, = client.get("/api/players").json()
        assert player["steamid"] == PRIMARY and player["name"] == "固定成员名"
        response = client.get(f"/api/matches/{job['id']}/players/{ALIAS}").json()
        assert response["player"]["steamid"] == ALIAS and response["player"]["name"] == "固定成员名"
        assert response["match"]["players"][0]["name"] == "固定成员名"
        assert response["stats"]["name"] == "5E平台昵称"

    store = QueryStore(service.data, Scope(player_ids=[PRIMARY]))
    entry, = find_players(store, "5E平台昵称")["players"]
    assert entry["name"] == get_match(store, job["id"])["players"][0]["name"] == "固定成员名"
    assert entry["steamid"] == PRIMARY
    assert json.loads(service.job_path(job["id"]).read_text())["players"][0]["name"] == "5E平台昵称"


def test_admin_merge_keeps_reports_and_uses_main_account_profile(tmp_path):
    service = Service(tmp_path)
    (tmp_path / ".env").write_text("COACH_ADMIN_TOKEN=synthetic-admin")
    older_alias = "76561198000001004"
    config = service.data / "reference/identities.json"
    atomic_json(config, {"aliases": {older_alias: ALIAS}, "display_names": {ALIAS: "旧固定名"}})
    job = build_job(service, "a" * 64, [(ALIAS, "原账号")])
    build_job(service, "b" * 64, [(PRIMARY, "主账号")])
    build_job(service, "c" * 64, [(older_alias, "此前合并的账号")])
    report = service.report_path(job, ALIAS)
    atomic_json(report, {"status": "complete", "parsed_run": "run", "report": {"summary": "原报告"}})
    avatar = service.data / "avatars"
    avatar.mkdir()
    for sid in (PRIMARY, ALIAS):
        (avatar / f"{sid}.jpg").write_bytes(b"synthetic avatar")
    before = service.job_path(job["id"]).read_bytes(), report.read_bytes()
    path = "/api/roster/merge"
    data = {"source": ALIAS, "target": PRIMARY}
    auth = {"X-Coach-Token": "synthetic-admin"}

    with TestClient(create_app(tmp_path, worker=False, service=service)) as client:
        previous = client.get("/api/players/index")
        assert len(previous.json()) == 2
        # The group bot polls the full roster, which has a separate response cache.
        bot_roster = client.get("/api/players")
        assert {p["steamid"]: p["aliases"] for p in bot_roster.json()} == {
            ALIAS: [older_alias], PRIMARY: []}
        assert client.post(path, json=data).status_code == 401
        assert client.post(path, headers=auth, json={**data, "source": int(ALIAS)}).status_code == 400
        assert client.post(path, headers=auth, json={**data, "target": "76561198000001005"}).status_code == 404
        assert client.post(path, headers=auth, json={**data, "target": ALIAS}).status_code == 400
        assert client.post(path, headers=auth, json=data).json() == {"steamid": PRIMARY, "merged": True}
        assert client.post(path, headers=auth, json=data).json() == {"steamid": PRIMARY, "merged": False}
        index = client.get("/api/players/index", headers={"If-None-Match": previous.headers["etag"]})
        assert index.status_code == 200
        player, = index.json()
        assert (player["steamid"], player["name"], player["match_count"]) == (PRIMARY, "主账号", 3)
        assert player["avatar_url"] == f"/avatars/{PRIMARY}.jpg"
        assert set(player["aliases"]) == {ALIAS, older_alias}
        refreshed = client.get("/api/players", headers={"If-None-Match": bot_roster.headers["etag"]})
        assert refreshed.status_code == 200
        profile, = refreshed.json()
        assert (profile["steamid"], profile["name"]) == (PRIMARY, "主账号")
        assert set(profile["aliases"]) == {ALIAS, older_alias}
        assert {m["account_steamid"] for m in profile["matches"]} == {PRIMARY, ALIAS, older_alias}
        assert client.get(f"/api/players/{ALIAS}").json()["steamid"] == PRIMARY
        saved = client.get(f"/api/matches/{job['id']}/players/{ALIAS}").json()
        assert saved["player"]["steamid"] == ALIAS and saved["player"]["canonical_steamid"] == PRIMARY
        assert saved["player"]["name"] == "主账号" and saved["analysis"]["report"]["summary"] == "原报告"

    assert identities.load(service.data) == {ALIAS: PRIMARY, older_alias: PRIMARY}
    assert (service.job_path(job["id"]).read_bytes(), report.read_bytes()) == before
