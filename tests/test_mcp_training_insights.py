from pathlib import Path

import pytest

from cs2_coach import coach, crossmatch, mcp_evidence
from cs2_coach.features import FEATURE_POLICY
from cs2_coach.mcp_training_insights import build_review_plan, track_report_advice


PLAYER = "00000000000000001"
ENEMY = "12345678901234567"


class Store:
    def __init__(self):
        self.history = []
        self.files = {}
        self.reports = {}
        self.features = {}
        self.blocks = {}
        self.candidates = []

    def jobs(self):
        return self.history

    def parsed(self, job):
        return job["run"]

    def json(self, path):
        return self.files.get(path)

    def parquet(self, path, columns=None, filters=None):
        return []

    def feature_rows(self, job):
        return self.features[job["id"]]

    def block_match_ids(self, sid):
        return self.blocks

    def cross_paths(self, sid):
        return self.candidates

    def report(self, job, sid):
        return self.reports.get((job["id"], sid))

    def link(self, match_id, sid=None):
        return f"/matches/{match_id}"

    def cross_link(self, sid, window_id):
        return f"/reports/cross/{sid}/{window_id}"


def add_match(store, n, day=None, stamp=None, map_name="de_mirage", context=True, no_damage=True,
              opening_death=True, trade_version=FEATURE_POLICY["version"]):
    mid = format(n, "064x")
    job = {
        "id": mid, "run": Path(mid) / "run1", "match": {"map_name": map_name},
        "match_time": {"match_date": day, "started_at": stamp}, "imported_at": "2026-01-01T00:00:00Z",
        "players": [{"steamid": PLAYER, "canonical_steamid": PLAYER, "name": "合成玩家", "status": "complete"}],
    }
    store.history.append(job)
    parsed = job["run"]
    store.files[parsed / "match.json"] = {"rounds": [{"round": 1}, {"round": 2}, {"round": 3}]}
    store.files[parsed / "coaching_features.json"] = {"policy": {**FEATURE_POLICY, "version": trade_version}}
    features = {"steamid": PLAYER, "trade_kill_rate": {"value": 0.5, "numerator": 1, "denominator": 2},
                "evidence": {"trades": [{"round": 3, "trader_steamid": PLAYER, "enemy_steamid": ENEMY}]}}
    if context:
        features["personal_round_context"] = {
            "version": "personal_round_context_v1",
            "events": [
                {"kind": "death", "round": 1, "enemy_damage_before_death": 0 if no_damage else 20,
                 "firing_damage_state": "no_fire_no_damage" if no_damage else "dealt_damage", "event": {"tick": 100}},
                {"kind": "opening_kill", "round": 2, "died_within_5_seconds": opening_death, "event": {"tick": 200}},
                {"kind": "death", "round": 3, "firing_damage_state": "unknown"},
            ],
        }
    store.features[mid] = [features]
    return mid


def save_report(store, mid, parsed_run="run1", input_version=coach.INPUT_VERSION):
    report = {
        "status": "complete", "match_id": mid, "steamid": PLAYER, "parsed_run": parsed_run,
        "prompt_version": coach.PROMPT_VERSION, "input_version": input_version,
        "completed_at": "2026-09-01T00:00:00Z",
        "report": {"summary": "合成复盘", "training": [
            {"title": "复看开火", "exercise": "回看开始交战时是否有掩体。", "next_match_check": "记下首次开火。",
             "evidence_ids": ["round_1"]},
            {"title": "无回合证据", "exercise": "未定位练习", "evidence_ids": ["base_k"]},
        ]},
        "evidence": {"round_1": {"round": 1}, "base_k": {"data": 1}},
    }
    store.reports[mid, PLAYER] = report
    return next(row["reference"] for row in mcp_evidence.search_reports(store, PLAYER)["items"]
                if row.get("match_id") == mid)


@pytest.fixture
def store():
    return Store()


def test_follow_up_uses_match_time_same_day_precision_and_map_filter(store):
    before = add_match(store, 1, stamp="2026-03-01T11:00:00+08:00", trade_version="1.5.1")
    anchor = add_match(store, 2, stamp="2026-03-01T12:00:00+08:00")
    after = add_match(store, 3, stamp="2026-03-01T13:00:00+08:00", no_damage=False, opening_death=False)
    add_match(store, 4, "2026-03-01")
    add_match(store, 5)
    add_match(store, 6, stamp="2026-03-01T12:30:00+08:00", map_name="de_nuke")
    reference = save_report(store, anchor)
    result = track_report_advice(store, reference, map_name="Mirage", last_n=1)
    assert result["before_match_ids"] == [before]
    assert result["after_match_ids"] == [after]
    assert result["excluded_matches"] == {"missing_dates": 1, "overlapping_window": 1}
    assert result["advice"][0]["action"] == "回看开始交战时是否有掩体。"
    for key in ("zero_damage_death", "opening_death_5s"):
        metric = result["metrics"][key]
        assert (metric["before"]["numerator"], metric["before"]["denominator"]) == (1, 1)
        assert metric["after"]["numerator"] == 0 and metric["difference"] == -1
        source = metric["before"]["representative_rounds"][0]
        assert mcp_evidence.get_round(store, before, source["round"], source["reference"])["match_id"] == before
    assert result["metrics"]["zero_damage_death"]["before"]["unknown_samples"] == 1
    trade = result["metrics"]["trade_kill_rate"]
    assert trade["before"]["value"] == trade["after"]["value"] == 0.5
    assert trade["after"]["representative_rounds"][0]["round"] == 3
    assert ENEMY not in str(result)


def test_cross_report_uses_full_window_and_rejects_missing_member_date(store):
    after = add_match(store, 90, "2026-03-30")
    before = add_match(store, 91, "2026-03-01")
    members = tuple(add_match(store, n, f"2026-03-{n:02}") for n in range(10, 20))
    add_match(store, 93, "2026-03-15")
    store.blocks[members] = 1
    path = Path("cross/result.json")
    store.candidates.append(path)
    store.files[path] = {"status": "complete", "steamid": PLAYER, "match_ids": list(members), "block_index": 1,
                         "input_version": crossmatch.INPUT_VERSION, "report": {"summary": "合成十局"}}
    reference = mcp_evidence.search_reports(store, PLAYER, kind="cross")["items"][0]["reference"]
    result = track_report_advice(store, reference, metrics=["opening_death_5s"])
    assert list(result["metrics"]) == ["opening_death_5s"]
    assert result["before_match_ids"] == [before]
    assert result["after_match_ids"] == [after]
    assert result["anchor_period"]["through"].startswith("2026-03-19")
    assert result["excluded_matches"]["overlapping_window"] == 1
    store.history[2]["match_time"] = {}
    assert track_report_advice(store, reference)["missing_anchor_dates"] == [members[0]]
    store.history.pop(2)
    with pytest.raises(ValueError, match="不可访问"):
        track_report_advice(store, reference)


def test_historical_report_and_missing_or_incompatible_samples(store):
    add_match(store, 1, "2026-03-01", context=False, trade_version="old")
    anchor = add_match(store, 2, "2026-03-02")
    add_match(store, 3, "2026-03-03")
    reference = save_report(store, anchor, input_version="old")
    result = track_report_advice(store, reference)
    assert result["report"]["status"] == "historical"
    for metric in result["metrics"].values():
        assert metric["before"]["value"] is None
        assert metric["before"]["denominator"] == 0
        assert metric["before"]["matches_without_sample"] == 1
        assert metric["status"] == "insufficient_samples"
    outdated = save_report(store, anchor, parsed_run="old")
    with pytest.raises(ValueError, match="已过期"):
        track_report_advice(store, reference)
    result = track_report_advice(store, outdated)
    assert result["status"] == "outdated" and result["metrics"] == {}


def test_review_plan_requires_round_citation_and_deduplicates_local_cases(store):
    mid = add_match(store, 1, "2026-03-01")
    reference = save_report(store, mid)
    plan = build_review_plan(store, PLAYER)
    assert len(plan["items"]) == 3
    report, opening, trade = plan["items"]
    assert report["report"]["reference"] == reference
    assert [item["evidence"][0]["round"] for item in (report, opening, trade)] == [1, 2, 3]
    assert "未定位练习" not in str(plan)
    assert ENEMY not in str(plan)
    assert build_review_plan(store, PLAYER, map_name="nuke")["items"] == []
    store.reports.clear()
    assert all("report" not in item for item in build_review_plan(store, PLAYER, limit=1)["items"])


def test_review_and_tracking_validate_bounds(store):
    with pytest.raises(ValueError, match="last_n"):
        track_report_advice(store, "unused", last_n=21)
    with pytest.raises(ValueError, match="追踪指标"):
        track_report_advice(store, "unused", metrics=[])
    with pytest.raises(ValueError, match="limit"):
        build_review_plan(store, PLAYER, limit=6)
