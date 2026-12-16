import json
from pathlib import Path

import pytest

from cs2_coach import mcp_evidence, mcp_round_insights as insights


PLAYER, MATE, ENEMY = (f"{n:017}" for n in range(1, 4))
MATCH = "a" * 64


class Store:
    def __init__(self):
        self.history = [self.job(MATCH)]
        self.files = {}
        self.tables = {}
        self.features = {}

    @staticmethod
    def job(match_id):
        return {"id": match_id, "match_time": {"match_date": "2026-01-01"},
                "match": {"map_name": "de_mirage"},
                "players": [{"steamid": sid, "canonical_steamid": sid, "name": name, "status": "complete"}
                            for sid, name in ((PLAYER, "合成甲"), (MATE, "合成乙"))],
                "run": Path(match_id) / "run1"}

    def jobs(self):
        return self.history

    def parsed(self, job):
        return job["run"]

    def json(self, path):
        return self.files.get(path)

    def parquet(self, path, columns=None, filters=None):
        return [r if columns is None else {key: r[key] for key in columns} for r in self.tables.get(path, [])
                if all((r.get(key) in value) if op == "in" else r.get(key) == value
                       for key, op, value in filters or [])]

    def feature_rows(self, job):
        return self.features.get(job["id"], [])

    def link(self, match_id):
        return f"/#/match/{match_id}"


@pytest.fixture
def data():
    store = Store()
    job = store.history[0]
    job["match"]["teams"] = [{"score": 2, "tracked_steamids": [PLAYER, MATE]}, {"score": 2}]
    run = job["run"]
    store.files[run / "match.json"] = {"rounds": [
        {"round": n, "winner": winner, "freeze_end_tick": n * 1000, "end_tick": n * 1000 + 700}
        for n, winner in enumerate(("CT", "CT", "T", "T"), 1)
    ]}
    store.tables[run / "player_rounds.parquet"] = [
        {"round": n, "steamid": PLAYER, "side": "CT", "k": k, "opening_kills": opening}
        for n, k, opening in ((1, 2, 1), (2, 1, 1), (3, 0, 0), (4, 0, 0))
    ]

    return store, run


def death(n, tick, attacker, victim, attacker_side, victim_side, **extra):
    return {"analysis_round": n, "tick": tick, "game_time_seconds": tick / 64,
            "attacker_steamid": attacker, "user_steamid": victim, "attacker_team_num": attacker_side,
            "user_team_num": victim_side, "user_name": "隐藏昵称", **extra}


def test_turning_points_validate_terminal_score_and_redact(data):
    store, run = data
    store.tables[run / "events/player_death.parquet"] = [
        death(1, 1100, PLAYER, "00000000000000004", 3, 2),
        death(1, 1200, ENEMY, MATE, 2, 3),
        death(1, 1250, PLAYER, ENEMY, 3, 2),
    ]
    store.tables[run / "events/bomb_planted.parquet"] = [
        {"analysis_round": 1, "tick": 1150, "user_steamid": ENEMY},
    ]
    result = insights.inspect_match_turning_points(store, MATCH)
    assert [(run["outcome"], run["rounds"]) for run in result["streaks"]] == [("胜", 2), ("负", 2)]
    detail = insights.inspect_match_turning_points(store, MATCH, "0:0", "1:0")["segments"][0]["round_evidence"][0]
    assert detail["opening"]["tick"] == 1100
    assert detail["trades"][0]["death_tick"] == 1200
    assert detail["objectives"][0]["kind"] == "bomb_planted"
    assert [e["tick"] for e in detail["key_events"]] == [1100, 1150, 1200, 1250]
    assert ENEMY not in str(detail) and "隐藏昵称" not in str(detail)
    assert mcp_evidence.get_round(store, MATCH, 1, detail["reference"])["outcome"] == "胜"
    with pytest.raises(ValueError, match="未出现在"):
        insights.inspect_match_turning_points(store, MATCH, "1:1")
    store.history[0]["match"]["teams"][0]["score"] = 3
    assert insights.inspect_match_turning_points(store, MATCH)["score_progression"] is None


def test_turning_points_page_long_overtime_under_mcp_response_limit(data):
    store, run = data
    job = store.history[0]
    job["players"][0]["name"] = "𠮷" * 240
    for team in job["match"]["teams"]:
        team["score"] = 30
    store.files[run / "match.json"]["rounds"] = [
        {"round": n, "winner": "CT" if n % 2 else "T"} for n in range(1, 61)
    ]
    store.tables[run / "player_rounds.parquet"] = [
        {"round": n, "steamid": PLAYER, "side": "CT", "opening_kills": 1} for n in range(1, 61)
    ]
    store.tables[run / "events/player_death.parquet"] = [
        death(n, n * 1000 + tick, PLAYER, ENEMY, 3, 2, assister_steamid=MATE)
        for n in range(1, 61) for tick in range(15)
    ]
    for kind in insights.BOMB_EVENTS:
        store.tables[run / "events" / f"{kind}.parquet"] = [
            {"analysis_round": n, "tick": n * 1000 + tick, "user_steamid": PLAYER}
            for n in range(1, 61) for tick in range(6)
        ]
    for start, end in ((None, None), ("0:0", "30:30")):
        cursor = 0
        observed = []
        while cursor is not None:
            result = insights.inspect_match_turning_points(store, MATCH, start, end, 10, cursor)
            assert len(json.dumps({"data": result}, ensure_ascii=False, allow_nan=False).encode()) < 64 * 1024
            assert len(result["score_progression"]) == 60
            page = [row for segment in result["segments"] for row in segment["round_evidence"]]
            assert 0 < len(page) <= 8
            assert all(row["key_events_total"] == 33 and len(row["key_events"]) == 4 for row in page)
            observed.extend(row["round"] for row in page)
            cursor = result["next_evidence_cursor"]
        assert observed == list(range(1, 61 if start else 11))


def test_conversion_denominators_and_matched_opening_examples(data):
    store, run = data
    store.tables[run / "events/player_death.parquet"] = [
        death(1, 1100, PLAYER, ENEMY, 3, 2), death(1, 1150, PLAYER, "00000000000000004", 3, 2),
        death(2, 2100, PLAYER, ENEMY, 3, 2), death(2, 2300, "00000000000000004", PLAYER, 2, 3),
    ]
    context = {"version": "personal_round_context_v1", "events": [
        {"round": 1, "kind": "opening_kill", "died_within_5_seconds": False, "event": {"tick": 1100}},
        {"round": 2, "kind": "opening_kill", "died_within_5_seconds": True, "event": {"tick": 2100}},
    ]}
    store.features[MATCH] = [{"steamid": PLAYER, "personal_round_context": context}]
    older = store.job("b" * 64)
    store.history.append(older)
    older_run = older["run"]
    store.files[older_run / "match.json"] = {"rounds": [{"round": 1, "winner": "T"}]}
    store.tables[older_run / "player_rounds.parquet"] = [
        {"round": 1, "steamid": PLAYER, "side": "CT", "k": 1, "opening_kills": 1},
    ]
    result = insights.query_opening_conversion(store, PLAYER, "mirage")
    assert result["opening_rounds"] == 3 and result["matches_missing_context"] == 1
    assert (result["round_win"]["numerator"], result["round_win"]["denominator"]) == (2, 3)
    for key in ("death_within_5_seconds", "later_kill"):
        assert (result[key]["numerator"], result[key]["denominator"], result[key]["unknown_samples"]) == (1, 2, 1)
    paired = insights.compare_round_examples(store, PLAYER, "opening")
    assert [(row["positive"]["round"], row["contrast"]["round"]) for row in paired["pairs"]] == [(1, 2)]


def test_trade_requires_observed_opportunity_and_covered_absence(data):
    store, run = data
    store.tables[run / "events/player_death.parquet"] = [
        death(1, 1100, ENEMY, MATE, 2, 3), death(1, 1150, PLAYER, ENEMY, 3, 2),
        death(2, 2100, ENEMY, MATE, 2, 3),
        death(3, 3100, ENEMY, MATE, 2, 3), death(4, 4100, ENEMY, MATE, 2, 3),
    ]
    store.tables[run / "player_rounds.parquet"][1]["k"] = 0
    store.tables[run / "role_positions_v2.parquet"] = [
        {"steamid": sid, "tick": n * 1000 + 64, "game_time": (n * 1000 + 64) / 64,
         "team_num": 3, "is_alive": True, "is_connected": 0, "X": x, "Y": 0, "Z": 0}
        for n, distance in ((1, 300), (2, 300), (3, 900))
        for sid, x in ((PLAYER, 0), (MATE, distance))
    ]
    result = insights.compare_round_examples(store, PLAYER, "trade")
    assert result["coverage"] == {"positive_samples": 1, "contrast_samples": 1, "unknown_samples": 1,
                                  "matches_missing_context": 0, "matched_pairs": 1}
    pair = result["pairs"][0]
    assert (pair["positive"]["kill_tick"], pair["contrast"]["kill_tick"]) == (1150, None)
    assert (pair["positive"]["round"], pair["contrast"]["round"]) == (1, 2)
    assert ENEMY not in str(result)
    store.tables[run / "player_rounds.parquet"][1]["k"] = 1
    assert insights.compare_round_examples(store, PLAYER, "trade")["coverage"]["contrast_samples"] == 0


def test_damage_examples_pair_only_same_side(data):
    store, _ = data
    store.features[MATCH] = [{"steamid": PLAYER, "personal_round_context": {
        "version": "personal_round_context_v1", "events": [
            {"round": 1, "kind": "death", "firing_damage_state": "dealt_damage", "enemy_damage_before_death": 25},
            {"round": 2, "kind": "death", "firing_damage_state": "fired_no_damage", "enemy_damage_before_death": 0},
            {"round": 3, "kind": "death", "firing_damage_state": "unknown", "enemy_damage_before_death": None},
        ]}}]
    result = insights.compare_round_examples(store, PLAYER, "zero_damage_death")
    assert result["coverage"]["unknown_samples"] == 1
    assert result["pairs"][0]["contrast"]["enemy_damage_before_death"] == 0
