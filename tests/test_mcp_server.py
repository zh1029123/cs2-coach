import json
from pathlib import Path
import sys

import anyio
import pytest
from pydantic import ValidationError

from cs2_coach.mcp_session_insights import explain_data_change
from cs2_coach.mcp_stats import get_match, query_weapon_stats
from cs2_coach.mcp_store import QueryStore, Scope
from cs2_coach.weapons import POLICY as WEAPON_POLICY

A = "76561198000000001"
B = "76561198000000002"
MATCH = "a" * 64
HIDDEN = "b" * 64


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def fixture(data):
    for key, ids in ((MATCH, [A, B]), (HIDDEN, [B])):
        run = data / "parsed" / key / "r1"
        players = [{"steamid": sid, "name": "示例甲" if sid == A else "示例乙",
                    "status": "complete"} for sid in ids]
        save(data / "service/matches" / (key + ".json"), {
            "id": key, "status": "complete", "players": players, "parsed": str(run),
            "filename": "private-demo.dem", "analysis_id": "default",
            "match": {"map_name": "de_mirage", "teams": [
                {"initial_side": "T", "score": 13, "tracked_steamids": ids},
                {"initial_side": "CT", "score": 9, "tracked_steamids": []}]}})
        save(run / "manifest.json", {"status": "complete", "validation_status": "no_unexplained_differences"})
        save(run / "players.json", [{**p, "status": "present", "k": 12, "d": 9, "a": 1,
                                    "rounds_played": 22, "damage": 1200,
                                    "rating_pro": {"value": 3.45}} for p in players])
        save(run / "coaching_features.json", {"players": players})
    return data


def test_scope_filters_jobs_members_reports_and_file_access(tmp_path):
    data = fixture(tmp_path)
    report = data / "reports" / MATCH / "ai/default" / A / "result.json"
    save(report, {"status": "complete", "report": {"summary": "示例乙的配合"}})
    store = QueryStore(data, Scope(player_ids=[A]))
    visible, = store.jobs()
    assert visible["id"] == MATCH
    assert [p["steamid"] for p in visible["players"]] == [A]
    assert [p["steamid"] for p in store.player_rows(visible)] == [A]
    assert store.report(visible, B) is None
    assert store.report(visible, A) is None
    full_scope = QueryStore(data, Scope(player_ids=[A, B]))
    full_match = next(j for j in full_scope.jobs() if j["id"] == MATCH)
    assert full_scope.report(full_match, A)["status"] == "complete"
    assert store.parsed({"id": HIDDEN, "parsed": str(data / "parsed" / HIDDEN / "r1")}) is None
    assert store.json(data / "parsed" / HIDDEN / "r1" / "players.json") is None
    assert store.cross_paths(B) == []
    assert QueryStore(data, Scope(player_ids=[A], match_ids=[])).jobs() == []


def test_run_outside_data_and_symlink_are_inaccessible(tmp_path):
    data = fixture(tmp_path / "data")
    outside = tmp_path / "private.json"
    save(outside, {"secret": "sentinel"})
    run = data / "parsed" / MATCH / "r1"
    sidecar = run / "coordination_v1.json"
    sidecar.symlink_to(outside)
    store = QueryStore(data, Scope(player_ids=[A]))
    assert store.json(sidecar) is None
    assert store.json(outside) is None
    assert store._active_run(MATCH, str(outside.parent)) is None


def test_cross_window_alignment_uses_whole_history_but_releases_authorized_blocks(tmp_path):
    for number in range(1, 21):
        key = f"{number:064x}"
        run = tmp_path / "parsed" / key / "run"
        player = {"steamid": A, "status": "complete", "name": "示例甲"}
        save(tmp_path / "service/matches" / f"{key}.json", {
            "id": key, "status": "complete", "parsed": str(run),
            "players": [player], "filename": "fixture.dem", "imported_at": f"2026-10-{number:02d}T10:00:00+08:00"})
        save(run / "manifest.json", {"status": "complete", "validation_status": "no_unexplained_differences"})
        save(run / "players.json", [{**player, "status": "present"}])
    members = [f"{number:064x}" for number in range(11, 21)]
    store = QueryStore(tmp_path, Scope(player_ids=[A], match_ids=members))
    assert store.block_match_ids(A) == {tuple(members): 2}
    assert QueryStore(tmp_path, Scope(player_ids=[A], match_ids=members[:-1])).block_match_ids(A) == {}


def test_scope_config_requires_explicit_ids_and_rejects_credentials():
    with pytest.raises(ValidationError):
        Scope(player_ids=[])
    with pytest.raises(ValidationError):
        Scope(player_ids=[A], base_url="https://user:secret@example.com/")


def test_report_count_change_tracks_same_selection(tmp_path):
    data = fixture(tmp_path)
    scope = Scope(player_ids=[A, B])
    previous = explain_data_change(QueryStore(data, scope), [MATCH], player=A)
    assert previous["report_status_counts"] == {"unavailable": 1}
    save(data / "reports" / MATCH / "ai/default" / A / "result.json", {
        "status": "complete", "parsed_run": "r1", "report": {"summary": "合成报告"},
    })
    current = explain_data_change(QueryStore(data, scope), [MATCH], player=A,
                                  previous_report_status_counts=previous["report_status_counts"])
    assert current["report_status_deltas"] == {"complete": 1, "unavailable": -1}


def test_weapon_stats_keeps_low_samples_and_distinguishes_missing_from_known_zero(tmp_path):
    data = fixture(tmp_path)
    first = data / "parsed" / MATCH / "r1/coaching_features.json"
    second = data / "parsed" / HIDDEN / "r1/coaching_features.json"
    usp = {"key": "usp_silencer", "name": "USP-S", "class": "pistol", "icon": "usp.svg",
           "kills": 2, "headshot_kills": 1, "matching_reliable": True,
           "accuracy": {"numerator": 10, "denominator": 29}}
    save(first, {"players": [{"steamid": A, "weapons": [usp], "weapon_policy_version": WEAPON_POLICY["version"]},
                             {"steamid": B}]})
    save(second, {"players": [{"steamid": B, "weapons": []}]})
    store = QueryStore(data, Scope(player_ids=[A, B]))
    result = query_weapon_stats(store, "USP")
    left, right = result["players"]
    assert result["weapon"]["key"] == "usp_silencer"
    assert left["player"] == A and left["kills"] == 2
    assert left["headshot_rate"] == {"numerator": 1, "denominator": 2, "value": None}
    assert left["accuracy"] == {"numerator": 10, "denominator": 29, "value": None}
    assert right["player"] == B and right["matches_played"] == 2
    assert right["matches_with_weapon_data"] == 1 and right["kills"] == 0
    assert right["headshot_rate"]["value"] is None
    scoped = QueryStore(data, Scope(player_ids=[A], match_ids=[MATCH]))
    assert query_weapon_stats(scoped, "USP-S")["players"] == [left]
    with pytest.raises(ValueError, match="未找到已授权"):
        query_weapon_stats(scoped, "USP-S", B)
    unavailable, = query_weapon_stats(QueryStore(data, Scope(player_ids=[B], match_ids=[MATCH])), "usp")["players"]
    assert unavailable["matches_played"] == 1 and unavailable["kills"] is None


def test_promoted_teammate_keeps_archived_party_size_and_scoped_recovered_stats(tmp_path):
    data = fixture(tmp_path)
    parsed = data / "parsed" / MATCH / "r1"
    raw = json.loads((parsed / "players.json").read_text())
    raw[0]["tracked"] = False  # A has since joined the roster and has a personal report.
    save(parsed / "players.json", raw)
    save(parsed / "coaching_features.json", {"players": [
        {"steamid": A, "weapon_policy_version": "weapon_stats_v7", "weapons": []},
        {"steamid": B, "weapon_policy_version": "weapon_stats_v7", "weapons": []},
    ]})
    rating = {"version": "local_linear_v3", "value": 1.22}
    path = data / "reference/historical_metric_recovery.json"
    recovered = {"run": "r1", "players": {
        A: {"rating": rating, "weapons": {"galilar": {"kd": {"kills": 0, "deaths": 1}}}},
        B: {"rating": {"version": rating["version"], "value": 1.99}},
    }}
    save(path, {"version": 1, "matches": {MATCH: recovered}})
    scope = Scope(player_ids=[A])
    store = QueryStore(data, scope)
    job, = store.jobs()
    assert job["roster_players"] == 1
    member, = get_match(store, MATCH)["players"]
    assert member["steamid"] == A and member["rating"] == rating
    weapon, = query_weapon_stats(store, "galilar", A)["players"]
    assert weapon["matches_played"] == 1 and weapon["kd"]["deaths"] == 1
    assert [r["steamid"] for r in store.feature_rows(job)] == [A]
    assert json.loads((parsed / "players.json").read_text()) == raw
    save(path, {"version": 1, "matches": {MATCH: {**recovered, "run": "prior-run"}}})
    assert get_match(QueryStore(data, scope), MATCH)["players"][0]["rating"]["value"] is None


def test_real_stdio_contract(tmp_path):
    pytest.importorskip("mcp")
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    data = fixture(tmp_path / "data")
    parsed = data / "parsed" / MATCH / "r1"
    save(parsed / "match.json", {"rounds": [{"round": 1, "winner": "T"}]})
    scope = tmp_path / "scope.json"
    save(scope, {"player_ids": [A]})
    project = Path(__file__).resolve().parents[1]
    server = StdioServerParameters(
        command=sys.executable, args=["-m", "cs2_coach.mcp_server", "--data", str(data), "--scope", str(scope)],
        cwd=project,
    )

    async def run():
        with anyio.fail_after(20):
            async with stdio_client(server) as (reader, writer):
                async with ClientSession(reader, writer) as client:
                    assert (await client.initialize()).serverInfo.name == "cs2-coach"
                    tools = (await client.list_tools()).tools
                    names = {tool.name for tool in tools}
                    assert len(tools) == 22 and all(t.annotations.readOnlyHint for t in tools)
                    assert {"inspect_match_turning_points", "compare_round_examples", "query_opening_conversion",
                            "track_report_advice", "build_review_plan", "summarize_session",
                            "compare_player_periods", "build_match_cards", "explain_data_change"} <= names
                    assert all(t.inputSchema["additionalProperties"] is False for t in tools)
                    detail = await client.call_tool("get_match", {"match_id": MATCH})
                    assert not detail.isError, detail.content
                    output = json.dumps(detail.structuredContent, ensure_ascii=False)
                    assert A in output and B not in output and "rating_pro" not in output
                    assert "private-demo" not in output
                    blocked = await client.call_tool("get_match", {"match_id": HIDDEN})
                    assert blocked.isError
                    injected = await client.call_tool("get_match", {"match_id": MATCH, "player_ids": [B]})
                    assert injected.isError
                    stats = await client.call_tool("query_stats", {"player": A})
                    assert not stats.isError, stats.content
                    assert stats.structuredContent["schema_version"] == 1
                    weapon = await client.call_tool("query_weapon_stats", {"weapon": "USP-S"})
                    assert not weapon.isError, weapon.content
                    assert [row["player"] for row in weapon.structuredContent["data"]["players"]] == [A]
                    assert (await client.call_tool("query_weapon_stats", {"weapon": "USP-S", "player": B})).isError
                    first = await client.call_tool("get_data_status", {"match_id": MATCH})
                    assert first.structuredContent["data"]["statistics_ready"] is True
                    card = await client.call_tool("build_match_cards", {
                        "match_ids": [MATCH], "rounds": [{"match_id": MATCH, "round_number": 1}],
                    })
                    assert not card.isError, card.content
                    card_data = card.structuredContent["data"]
                    assert card_data["rounds"][0]["reference"].startswith("round:")
                    assert B not in json.dumps(card_data)
                    assert (await client.call_tool("explain_data_change", {"match_ids": [MATCH, HIDDEN]})).isError
                    assert (await client.call_tool("build_match_cards", {"match_ids": [MATCH], "rounds": [
                        {"match_id": MATCH, "round_number": 1, "reference": "invalid"},
                    ]})).isError
                    current = await client.call_tool("explain_data_change", {"match_ids": [MATCH]})
                    assert not current.isError, current.content
                    counts = current.structuredContent["data"]["report_status_counts"]
                    save(parsed / "manifest.json", {"status": "complete", "validation_status": "differences"})
                    second = await client.call_tool("get_data_status", {"match_id": MATCH})
                    assert second.structuredContent["data"]["statistics_ready"] is False
                    changed = await client.call_tool("explain_data_change", {
                        "match_ids": [MATCH], "previous_revisions": card_data["revisions"],
                        "previous_report_status_counts": counts,
                    })
                    assert not changed.isError, changed.content
                    assert changed.structuredContent["data"]["matches"][0]["revision_changed"] is True
                    assert changed.structuredContent["data"]["report_status_deltas"] == {"restricted": 0}

    anyio.run(run)


def test_promoted_member_can_read_team_result_with_only_their_own_account_in_scope(tmp_path):
    from cs2_coach.mcp_stats import find_matches

    data = fixture(tmp_path)
    job_path = data / "service/matches" / (MATCH + ".json")
    original = json.loads(job_path.read_text())
    original["match"]["teams"][0]["tracked_steamids"] = [B]
    save(job_path, original)
    parsed = Path(original["parsed"]) / "players.json"
    rows = json.loads(parsed.read_text())
    rows[0].update(tracked=False, rws={"version": "classic_local_v4", "value": 11})
    rows[1].update(rws={"version": "classic_local_v4", "value": 8})
    save(parsed, rows)
    store = QueryStore(data, Scope(player_ids=[A]))
    job, = store.jobs()
    assert not job["team_scope_complete"]
    detail = get_match(store, MATCH)
    assert detail["score"] == {"ours": 13, "theirs": 9}
    assert detail["outcome"] == "win" and detail["mvp_steamids"] == [A]
    assert B not in json.dumps(detail)
    assert job["match"]["teams"][0]["tracked_steamids"] == []
    assert find_matches(store, outcome="win")["matches"][0]["match_id"] == MATCH
    assert store.report(job, A) is None
