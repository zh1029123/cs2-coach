from pathlib import Path

import pytest

from cs2_coach.mcp_session_insights import compare_player_periods, summarize_session
from cs2_coach.mcp_stats import compare_stats, find_matches, find_players, get_match, query_stats, query_team

ALICE = "76561198000000001"
ALIAS = "76561198000000002"
BOB = "76561198000000003"
TEAMMATE = "76561198000000004"
OPPONENT = "76561198000000005"


class Store:
    def __init__(self, *jobs):
        self.matches = list(jobs)

    def jobs(self):
        return self.matches

    def parsed(self, job):
        return None if job.get("blocked") else Path("synthetic") / job["id"]

    def player_rows(self, job):
        return job["rows"]

    def feature_rows(self, job):
        return job.get("features", [])

    def link(self, match_id, sid=None):
        return f"/?match={match_id}" + (f"&player={sid}" if sid else "")

    def json(self, path):
        job = next(row for row in self.matches if row["id"] == path.parent.name)
        return {"rounds": job.get("round_evidence", [])}

    def parquet(self, path, columns, filters):
        job = next(row for row in self.matches if row["id"] == path.parent.name)
        return job["round_sides"]


def player(sid, name, **fields):
    return {"steamid": sid, "name": name, "status": "complete", **fields}


def scoreboard(sid, kills=10, deaths=6, rounds=10, rating=1.2, version="local_linear_v2"):
    return {
        "steamid": sid, "status": "present", "k": kills, "d": deaths, "a": 3, "damage": 800,
        "rounds_played": rounds, "adr": 800 / rounds, "local_rating": {"value": rating, "version": version},
        "rws": {"value": 10, "rounds": [{"points": 10}]},
        "rating_pro": {"value": 2.3}, "weapons": {"secret": True},
    }


def match(match_id, day, players=None, rows=None, map_name="de_mirage", score=(13, 7), **fields):
    players = players if players is not None else [player(ALICE, "Alice")]
    return {
        "id": match_id, "status": "complete", "filename": "/private/demo.dem",
        "match_time": {"match_date": day, "started_at": None},
        "match": {"map_name": map_name, "round_count": 20, "teams": [
            {"tracked_steamids": [p["steamid"] for p in players], "score": score[0]},
            {"tracked_steamids": [OPPONENT], "score": score[1]},
        ]},
        "roster_players": len(players), "players": players,
        "rows": rows if rows is not None else [scoreboard(p["steamid"]) for p in players],
        **fields,
    }


def test_find_matches_filters_before_limiting_and_paginates():
    store = Store(
        match("other-map", "2026-11-11", map_name="de_ancient"),
        match("unknown-time", None, imported_at="2026-11-11T01:00:00Z"),
        {**match("latest", None), "match_time": {"started_at": "2026-11-10T16:30:00Z"}},
        match("earliest", "2026-11-10"),
        match("outside", "2026-11-09"),
    )
    filters = {"map_name": "Mirage", "after": "2026-11-10", "before": "2026-11-11", "last_n": 2, "limit": 1}
    first = find_matches(store, **filters)
    assert [row["match_id"] for row in first["matches"]] == ["latest"]
    assert first["matches"][0]["match_date"] == "2026-11-11"
    assert first["scope"]["selected_matches"] == 2
    assert first["scope"]["excluded_missing_dates"] == 1
    assert first["scope"]["first_match_date"] == "2026-11-10"
    assert first["next_cursor"] == 1
    second = find_matches(store, **filters, cursor=first["next_cursor"])
    assert [row["match_id"] for row in second["matches"]] == ["earliest"]
    assert second["next_cursor"] is None
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        find_matches(store, after="20261101")
    with pytest.raises(ValueError, match="last_n"):
        find_matches(store, last_n=201)


def test_identity_projection_and_same_match_alias_deduplication():
    store = Store(
        match("one", "2026-11-11", [
            player(ALIAS, "Alt", canonical_steamid=ALICE),
            player(ALICE, "Alice"),
            player(TEAMMATE, "Guest", status="teammate"),
        ], [scoreboard(ALIAS, kills=12), scoreboard(ALICE, kills=99), scoreboard(TEAMMATE)],
            mvp_steamids=[ALIAS, TEAMMATE, OPPONENT], slump={"steamid": ALICE, "private": "secret"}),
        match("two", "2026-11-10", rows=[scoreboard(ALICE, kills=4, version="local_linear_v1")]),
    )
    assert find_players(store, "guest") == {"players": []}
    entry, = find_players(store, "alt")["players"]
    assert entry["steamid"] == ALICE
    assert entry["aliases"] == [ALIAS]
    assert entry["matches"] == 2
    stats = query_stats(store, "Alice")
    assert stats["metrics"]["kills"] == 16
    assert stats["metrics"]["adr"] == {"value": 80, "numerator": 1600, "denominator": 20, "matches": 2}
    assert stats["metrics"]["rating"]["value"] is None
    assert set(stats["metrics"]["rating"]["versions"]) == {"local_linear_v1", "local_linear_v2"}
    assert stats["sources"][0]["steamid"] == ALIAS

    detail = get_match(store, "one")
    assert detail["mvp_steamids"] == [ALIAS, TEAMMATE]
    assert detail["players"][-1]["status"] == "队友 · 不做 AI 分析"
    assert detail["slump"]["steamid"] == ALICE
    assert [row["steamid"] for row in get_match(store, "one", player="Alt")["players"]] == [ALIAS, ALICE]
    assert not any(value in repr(detail) for value in (OPPONENT, "/private/", "rating_pro", "secret", "tracked_steamids"))
    with pytest.raises(ValueError, match="未找到已授权"):
        get_match(store, "../../private")
    with pytest.raises(ValueError, match="未找到已授权"):
        query_stats(store, TEAMMATE)


def test_compare_common_matches_and_excludes_unavailable_data():
    both = [player(ALICE, "Alice"), player(BOB, "Bob")]
    store = Store(
        match("blocked", "2026-11-11", both, blocked=True),
        match("only-one-row", "2026-11-10", both, [scoreboard(ALICE)]),
        match("common", "2026-11-09", both, [scoreboard(ALICE), scoreboard(BOB, kills=6, deaths=0)],
              score=(15, 15)),
        match("alice-only", "2026-11-08"),
    )
    result = compare_stats(store, ["Bob", "Alice"])
    assert result["scope"]["selected_matches"] == 3
    bob, alice = result["players"]
    assert bob["player"]["steamid"] == BOB
    assert bob["excluded_without_stats"] == alice["excluded_without_stats"] == 2
    assert bob["metrics"]["matches"] == alice["metrics"]["matches"] == 1
    assert bob["metrics"]["results"] == {"win": 0, "loss": 0, "draw": 1}
    assert bob["metrics"]["kd"]["value"] is None
    assert "kd" not in result["rankings"]
    assert [row["rank"] for row in result["rankings"]["rating"]["rows"]] == [1, 1]
    assert result["rankings"]["kills"]["first_minus_second"] == -4
    separate = compare_stats(store, ["Bob", "Alice"], common_matches=False)
    assert [row["metrics"]["matches"] for row in separate["players"]] == [1, 3]
    assert get_match(store, "blocked")["players"] == []
    assert query_stats(store, "Alice", map_name="nuke")["metrics"]["adr"]["value"] is None


def test_team_filters_five_stack_and_groups_draws_by_map():
    store = Store(
        match("five-win", "2026-11-11", roster_players=5),
        match("five-draw", "2026-11-10", roster_players=5, score=(15, 15), map_name="de_nuke"),
        match("four-loss", "2026-11-09", roster_players=4, score=(5, 13)),
        match("blocked", "2026-11-08", roster_players=5, blocked=True),
    )
    for job in store.jobs():
        job["match"]["teams"][1]["tracked_steamids"] = []
    totals = query_team(store)
    assert totals["results"] == {"win": 1, "loss": 0, "draw": 1}
    assert totals["win_rate"] == {"value": 0.5, "numerator": 1, "denominator": 2}
    assert [row["map_name"] for row in totals["maps"]] == ["de_mirage", "de_nuke"]
    assert query_team(store, five_stack=False)["results"]["loss"] == 1
    assert query_team(store, five_stack=None)["matches"] == 3
    assert query_team(store, outcome="draw")["matches"] == 1


def test_optional_metrics_use_only_available_samples_and_group_by_shanghai_week():
    recent = match("one", "2026-11-09", mvp_steamids=[ALICE], slump={"steamid": ALICE}, slump_computed_at="confirmed")
    old = match("two", "2026-11-08", map_name="de_nuke")
    for job in (recent, old):
        job["match"]["teams"][1]["tracked_steamids"] = []
    recent["features"] = [{
        "steamid": ALICE, "kast": {"numerator": 8, "denominator": 10, "value": 0.8},
        "trade_kill_rate": {"numerator": 2, "denominator": 10, "value": 0.2},
        "utility": {"enemy_blind_seconds_sum": 99, "enemy_blind_person_seconds": {"status": "available", "value": 4}},
    }]
    old["features"] = [{
        "steamid": ALICE, "kast": {"numerator": 9, "denominator": 12, "value": None},
        "utility": {"enemy_blind_seconds_sum": 99},
    }]
    store = Store(recent, old)
    result = query_stats(store, ALICE, metrics=["kast", "trade_kill_rate", "utility", "honors"], group_by="week")
    assert set(result["metrics"]) == {"kast", "trade_kill_rate", "utility", "honors"}
    assert result["metrics"]["kast"] == {"value": 0.8, "numerator": 8, "denominator": 10, "matches": 1}
    assert result["metrics"]["trade_kill_rate"]["value"] == 0.2
    assert result["metrics"]["utility"]["enemy_blind_person_seconds"] == {"value": 4, "numerator": 4, "denominator": 1}
    assert result["metrics"]["honors"] == {"mvp": 1, "slump": 1, "matches": 2, "slump_frozen_matches": 1}
    assert [row["week"] for row in result["groups"]] == ["2026-11-09", "2026-11-02"]
    assert result["groups"][1]["metrics"]["kast"]["value"] is None
    with pytest.raises(ValueError, match="metrics"):
        query_stats(store, ALICE, metrics=["rating_pro"])


def test_team_round_evidence_and_average_scores():
    overtime = match("overtime", "2026-11-11", roster_players=5, score=(16, 12))
    regulation = match("regulation", "2026-11-10", roster_players=5, score=(13, 8))
    for job in (overtime, regulation):
        job["match"]["teams"][1]["tracked_steamids"] = []
    sides = ["T"] * 12 + ["CT"] * 12 + ["T"] * 4
    winners = ["CT"] * 6 + ["T"] * 6 + ["T"] * 6 + ["CT"] * 6 + ["T"] * 4
    overtime["round_evidence"] = [{"round": n, "winner": side} for n, side in enumerate(winners, 1)]
    overtime["round_sides"] = [{"round": n, "side": side} for n, side in enumerate(sides, 1)]
    totals = query_team(Store(overtime, regulation))
    assert totals["average_score"]["ours"] == {"value": 14.5, "numerator": 29, "denominator": 2}
    assert totals["streaks"]["latest"] == {"outcome": "win", "matches": 2}
    assert totals["round_results"]["comebacks"][0]["deficit"] == 6
    assert totals["round_results"]["comebacks"][0]["round"] == 6
    assert totals["round_results"]["overtimes"][0]["round"] == 24
    assert totals["round_results"]["unknown_matches"] == 1

    overtime["match"]["teams"][0]["score"], overtime["match"]["teams"][1]["score"] = 12, 16
    overtime["round_evidence"] = [
        {"round": n, "winner": "CT" if side == "T" else "T"} for n, side in enumerate(winners, 1)
    ]
    round_results = query_team(Store(overtime))["round_results"]
    blown, = round_results["blown_leads"]
    assert blown["lead"] == 6
    assert blown["round"] == 6
    assert round_results["lead_to_loss_rate"] == {"value": 1, "numerator": 1, "denominator": 1}


def test_session_includes_date_only_games_but_groups_only_confirmed_starts():
    late = match("late", "2026-11-11", score=(7, 13))
    early = match("early", "2026-11-11")
    date_only = match("day", "2026-11-11", score=(12, 12))
    next_day = match("next", "2026-11-12")
    missing = match("missing", None)
    late["match_time"]["started_at"] = "2026-11-11T12:00:00Z"
    early["match_time"]["started_at"] = "2026-11-11T10:00:00Z"
    for job in (late, early, date_only):
        job["match"]["teams"][1]["tracked_steamids"] = []
    result = summarize_session(Store(next_day, late, early, date_only, missing), "2026-11-11")
    assert result["scope"]["excluded_missing_dates"] == 1
    assert result["results"] == {"win": 1, "loss": 1, "draw": 1}
    assert result["match_ids"] == ["late", "early", "day"]
    assert result["without_start_time"] == 1
    assert [row["match_ids"] for row in result["time_groups"]] == [["early"], ["late"]]
    assert result["time_groups"][0]["first_start"] == "2026-11-11T18:00:00+08:00"


def test_personal_periods_keep_sample_and_rating_definition_boundaries():
    old = match("old", "2026-11-01", rows=[scoreboard(ALICE, rounds=10, version="local_linear_v1")])
    new = match("new", "2026-11-10", rows=[scoreboard(ALICE, rounds=8, version="local_linear_v2")])
    store = Store(new, old)
    kwargs = {"players": [ALICE], "after": "2026-11-09", "before": "2026-11-11",
              "baseline_after": "2026-11-01", "baseline_before": "2026-11-08",
              "metrics": ["adr", "rating", "kast"]}
    short = compare_player_periods(store, **kwargs)
    assert short["players"][0]["changes"]["adr"]["status"] == "small_sample"
    result = compare_player_periods(store, **kwargs, min_matches=1)
    changes = result["players"][0]["changes"]
    assert changes["adr"]["delta"] == 20
    assert changes["adr"]["baseline"]["denominator"] == 10
    assert changes["rating"]["status"] == "rating_versions_differ"
    assert changes["kast"]["status"] == "missing_data"
    assert result["changes_by_absolute_size"]["adr"] == [{"player": ALICE, "delta": 20}]
    with pytest.raises(ValueError, match="区间"):
        compare_player_periods(store, **(kwargs | {"baseline_before": "2026-11-09"}))
