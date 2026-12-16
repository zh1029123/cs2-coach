from pathlib import Path

import pytest

from cs2_coach import coach, coordination, crossmatch, mcp_evidence


PLAYER = "00000000000000001"
MATE = "00000000000000002"
ENEMY = "00000000000000003"
MATCH = "a" * 64


class Store:
    def __init__(self):
        self.history = [self.job(MATCH)]
        self.files = {}
        self.tables = {}
        self.reports = {}
        self.features = {}
        self.blocks = {}
        self.candidates = []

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
        return [r for r in self.tables.get(path, []) if all(r.get(key) == value for key, _, value in filters or [])]

    def feature_rows(self, job):
        return self.features.get(job["id"], [])

    def block_match_ids(self, sid):
        return self.blocks if sid == PLAYER else {}

    def cross_paths(self, sid):
        return self.candidates

    def report(self, job, sid):
        return self.reports.get((job["id"], sid))

    def link(self, match_id, sid=None):
        if match_id is None:
            return f"/#/players/{sid}"
        return f"/#/match/{match_id}" + (f"/player/{sid}" if sid else "")

    def cross_link(self, sid, window_id):
        return f"/reports/cross/{sid}/{window_id}"


@pytest.fixture
def store():
    data = Store()
    run = data.history[0]["run"]
    data.files[run / "match.json"] = {"rounds": [{"round": 1, "winner": "T", "start_tick": 0,
                                                  "freeze_end_tick": 10, "end_tick": 500}]}
    data.tables[run / "player_rounds.parquet"] = [{"round": 1, "steamid": PLAYER, "side": "CT", "k": 2},
                                                  {"round": 1, "steamid": ENEMY, "side": "T", "k": 1}]
    return data


def test_round_projection_paging_and_reparse(store):
    run = store.history[0]["run"]
    store.tables[run / "events/player_death.parquet"] = [
        {"analysis_round": 1, "tick": 100, "user_steamid": ENEMY, "user_name": "隐藏",
         "user_X": 23, "attacker_steamid": PLAYER, "headshot": True},
        {"analysis_round": 1, "tick": 110, "user_steamid": ENEMY},
        {"analysis_round": 1, "tick": 120, "user_steamid": PLAYER, "attacker_steamid": ENEMY},
        {"analysis_round": None, "tick": 1, "user_steamid": PLAYER},
    ]
    found = mcp_evidence.find_round_events(store, match_id=MATCH, limit=1)
    row = found["items"][0]
    assert (found["total"], found["next_cursor"]) == (2, 1)
    assert row["actors"]["事件参与者"] == {"team": "非本方或身份未知"}
    assert all(secret not in str(row) for secret in (ENEMY, "隐藏", "user_X"))
    detail = mcp_evidence.get_round(store, MATCH, 1, row["reference"], cursor=1, limit=1)
    assert detail["outcome"] == "负"
    assert detail["players"] == [{"steamid": PLAYER, "name": "合成甲", "k": 2}]
    assert detail["events"]["items"][0]["tick"] == 120
    with pytest.raises(ValueError, match="不可访问"):
        mcp_evidence.get_round(store, "b" * 64, 1)
    store.history[0]["run"] = Path(MATCH) / "run2"
    with pytest.raises(ValueError, match="已过期"):
        mcp_evidence.get_round(store, MATCH, 1, row["reference"])


def test_cross_match_cases_only_count_observed_samples(store):
    store.features[MATCH] = [{"steamid": PLAYER, "personal_round_context": {
        "version": "personal_round_context_v1", "events": [
            {"round": 1, "kind": "opening_kill", "died_within_5_seconds": True,
             "event": {"tick": 50}, "evidence": [{"tick": 90, "steamid": ENEMY}]},
            {"round": 1, "kind": "death", "firing_damage_state": "fired_no_damage",
             "enemy_damage_before_death": 0, "firearm_shots_before_death": 1},
            {"round": 1, "kind": "death", "firing_damage_state": "unknown", "enemy_damage_before_death": None},
        ]}}]
    old = store.job("b" * 64)
    store.history.append(old)
    store.files[old["run"] / "match.json"] = store.files[store.history[0]["run"] / "match.json"]
    for kind in ("opening_death_5s", "zero_damage_death", "multi_kill_round_loss"):
        result = mcp_evidence.find_round_events(store, player=PLAYER, event_type=kind, map_name="mirage")
        assert result["total"] == 1
        assert result["matches_examined"] == 2
        assert result["coverage"]["numerator"] == result["coverage"]["denominator"] == 1
        assert ENEMY not in str(result)
    assert result["items"][0]["kills"] == 2
    result = mcp_evidence.find_round_events(store, player=PLAYER, event_type="zero_damage_death")
    assert result["coverage"]["unknown_samples"] == 1
    assert result["coverage"]["matches_missing_context"] == 1


def test_partnership_uses_current_pair_and_adds_denominators(store):
    run = store.history[0]["run"]
    store.files[run / coordination.SIDECAR] = {
        "source_demo_sha256": MATCH, "parsed_run": run.name, "policy": {"version": coordination.POLICY["version"]},
        "players": {PLAYER: {"coverage": {"rounds": 20}, "pairs": {MATE: {
            "trade": {"mate_died_i_traded": {"successes": 2, "opportunities": 3}},
            "entry": {"paired_first_contacts": 0, "mate_followed_up": 0},
            "space": {"focus_fire_events": 3, "crossfire_angle_events": 5, "enemy_name": "隐藏"},
        }}}},
    }
    result = mcp_evidence.query_partnership(store, PLAYER, MATE)
    assert result["metrics"]["trade_given"]["denominator"] == 3
    assert result["metrics"]["entry_follow_up"]["denominator"] == 0
    assert result["metrics"]["entry_follow_up"]["value"] is None
    assert result["metrics"]["two_v_n"]["denominator"] is None
    assert "crossfire" not in str(result) and "隐藏" not in str(result)
    store.files[run / coordination.SIDECAR]["parsed_run"] = "old"
    assert mcp_evidence.query_partnership(store, PLAYER, MATE)["matches_covered"] == 0


def test_report_search_sections_safe_evidence_and_revisions(store):
    report = {"status": "complete", "match_id": MATCH, "steamid": PLAYER, "parsed_run": "run1",
              "prompt_version": coach.PROMPT_VERSION, "input_version": coach.INPUT_VERSION,
              "usage": "私有", "report": {"summary": "复盘", "debug": "不应检索",
                                          "cases": [{"title": "补枪", "detail": f"看 round_1，{ENEMY}",
                                                     "evidence_ids": ["round_1", "splits"], "claims": ["秘密"]}]},
              "evidence": {"round_1": {"round": 1, "data": {"enemy": ENEMY}},
                           "splits": {"round": 1, "data": {"hidden": True}}}}
    store.reports[(MATCH, PLAYER)] = report
    result = mcp_evidence.search_reports(store, PLAYER, query="补枪")["items"][0]
    assert result["matched_sections"] == ["cases"]
    assert mcp_evidence.search_reports(store, PLAYER, query="不应检索")["total"] == 0
    record = mcp_evidence.read_report(store, result["reference"], section="cases")
    assert record["status"] == "current" and record["sections"] == ["summary", "limitations", "cases"]
    assert len(record["report"]["cases"][0]["evidence"]) == 1
    for token in ("不应检索", "私有", "秘密", ENEMY, "round_1"):
        assert token not in str(record)
    report.pop("input_version")
    with pytest.raises(ValueError, match="已过期"):
        mcp_evidence.read_report(store, result["reference"])
    assert mcp_evidence.search_reports(store, PLAYER)["items"][0]["status"] == "historical"
    report["parsed_run"] = "old"
    old = mcp_evidence.search_reports(store, PLAYER)["items"][0]
    assert mcp_evidence.read_report(store, old["reference"])["report"] is None


def test_cross_report_requires_ordered_block_and_every_member_authorized(store):
    for n in range(10, 19):
        store.history.append(store.job(format(n, "064x")))
    members = tuple(job["id"] for job in store.history)
    store.blocks[members] = 2
    path = Path("cross/result.json")
    store.candidates.append(path)
    saved = {"status": "complete", "steamid": PLAYER, "match_ids": list(members), "block_index": 2,
             "input_version": crossmatch.INPUT_VERSION, "report": {"summary": "十局"}}
    store.files[path] = saved
    found = mcp_evidence.search_reports(store, PLAYER, kind="cross")["items"][0]
    assert found["block_index"] == 2
    assert found["link"].startswith("/reports/cross/")
    assert mcp_evidence.read_report(store, found["reference"])["report"]["summary"] == "十局"
    saved["input_version"] = "old"
    historical = mcp_evidence.search_reports(store, PLAYER, kind="cross")["items"][0]
    assert historical["status"] == "historical" and historical["link"] == f"/#/players/{PLAYER}"
    saved["match_ids"] = list(reversed(members))
    assert mcp_evidence.search_reports(store, PLAYER, kind="cross")["total"] == 0
    saved["match_ids"] = list(members)
    store.history.pop()
    assert mcp_evidence.search_reports(store, PLAYER, kind="cross")["total"] == 0
