"""Report context regressions. Synthetic stats only, no remote calls."""
from copy import deepcopy
import json

import httpx
import pytest

from cs2_coach import coach, crossmatch
from cs2_coach.analysis_review import (INPUT_VERSION, QUALITY_VERSION, READABLE_CROSS_INPUTS,
                                       model_input, round_patterns, round_results)
from cs2_coach.report_schema import strict_schema
from scripts.audit_report_payloads import Audit
from tests.test_analysis_quality import coaching_evidence
from tests.test_crossmatch import row, block
from tests.test_report_contract_v3 import report_v3, cross_report, cross_payload


def game(tmp_path):
    match = dict(map_name="de_cache", round_count=4, teams=[{"score": 3}, {"score": 1}])
    results = [dict(round=n, winner=winner) for n, winner in enumerate(("CT", "CT", "CT", "T"), 1)]
    (tmp_path / "match.json").write_text(json.dumps(dict(match, rounds=results)))
    sides = [dict(round=n, side=side) for n, side in enumerate(("CT", "T", "CT", "T"), 1)]
    return dict(match, tracked_score={"ours": 3, "theirs": 1}), sides


def test_match_score_uses_actual_side_and_does_not_add_absent_rounds(tmp_path):
    match, sides = game(tmp_path)
    rows = [dict(sides[0], live_k=0, live_a=2, live_flash_assists=1),
            dict(sides[2], live_k=3, live_a=0), dict(sides[3], live_k=0, live_a=None)]
    results = round_results(tmp_path, match, rows, sides)
    assert results[1] == {"score_before": [0, 0], "won": True}
    assert results[2] == {"score_before": [1, 0], "won": False}
    assert results[3] == {"score_before": [1, 1], "won": True}
    assert results[4] == {"score_before": [2, 1], "won": True}
    patterns = round_patterns(rows, results)["data"]
    assert patterns["multikill"]["denominator"] == 3
    assert patterns["multikill"]["won_rounds"] == [3]
    assert patterns["assist_without_kill"]["denominator"] == 2
    assert patterns["assist_without_kill"]["won_rounds"] == [1]
    assert patterns["flash_support"]["denominator"] == 1
    assert patterns["flash_support"]["rounds"] == [1]
    assert round_results(tmp_path, match, rows) == {}
    assert "won_rounds" not in round_patterns(rows)["data"]["flash_support"]


@pytest.mark.parametrize("bad", ["score", "map", "order", "winner", "side", "missing", "broken"])
def test_never_publish_partial_or_inconsistent_match_context(tmp_path, bad):
    match, sides = game(tmp_path)
    path = tmp_path / "match.json"
    raw = json.loads(path.read_text())
    if bad == "score":
        match["tracked_score"] = {"ours": 1, "theirs": 3}
    elif bad == "map":
        match["map_name"] = "de_nuke"
    elif bad == "order":
        raw["rounds"][3]["round"] = 3
    elif bad == "winner":
        raw["rounds"][3]["winner"] = None
    elif bad == "side":
        sides.append(dict(round=3, side="T"))
    path.write_text("{" if bad == "broken" else json.dumps(raw))
    if bad == "missing":
        path.unlink()
    assert round_results(tmp_path, match, sides[:4], sides) == {}


def test_player_distribution_respects_zero_missing_and_different_game_lengths():
    rows = [row(n) for n in range(1, 11)]
    for entry, adr in zip(rows, [0, 10, 40, 90, *([None] * 6)]):
        entry["stats"]["adr"] = adr
    rows[0]["stats"].update(live_flash_assists=0, rounds_played=13)
    rows[0]["features"].update(multikill_rounds={"2": 3, "3": 1},
        clutches_by_size={"1v2": {"numerator": 1, "denominator": 2, "value": .5}})
    payload = crossmatch.build_input(rows, block(rows))
    evidence = model_input(payload)["evidence"]
    dist = evidence["cross_window"]["data"]["adr_distribution"]
    assert (dist["sample_matches"], dist["median"], dist["min"], dist["max"]) == (4, 25, 0, 90)
    detail = evidence["cross_match_1"]["data"]["contributions"]
    assert detail["flash_assists"] == 0 and detail["multikill_rounds"]["3"] == 1
    assert detail["clutches_by_size"]["1v2"]["value"] == .5
    assert evidence["cross_match_2"]["data"]["contributions"]["flash_assists"] is None
    assert crossmatch.adr_distribution([])["median"] is None
    assert "crossmatch_input_v9" in READABLE_CROSS_INPUTS


def test_clear_win_and_sparse_window_need_no_mandatory_homework_or_disclaimer():
    report = report_v3()
    report.update(improvements=[], training=[], cases=[], limitations=[])
    assert coach.validate_report(report, coaching_evidence(), quality=QUALITY_VERSION)["limitations"] == []
    assert crossmatch.validate_report(dict(cross_report(), limitations=[]),
                                       cross_payload()["evidence"], quality=QUALITY_VERSION)["limitations"] == []


def test_generation_limits_are_separate_from_the_archived_report_schema():
    for model, keys in [(coach.CoachReport, ("improvements", "training")),
                        (crossmatch.CrossReport, ("repeated", "next_window"))]:
        new = strict_schema(model)
        assert "limitations" in new["required"]
        assert list(new["properties"])[-1] == "summary"
        assert new["required"] == list(new["properties"])
        assert not new["properties"]["limitations"].get("minItems")
        for field in keys:
            assert new["properties"][field]["maxItems"] == 1
            assert model.model_json_schema()["properties"][field]["maxItems"] > 1


def test_cross_opening_context_requires_complete_distinct_personal_rounds():
    first = dict(round=1, kind="opening_kill", round_won=False, attacker_steamid="private")
    last = dict(round=18, kind="opening_kill", round_won=None)
    features = {"personal_round_context": {"events": [first, last, dict(kind="death")]},
                "trade_kill_rate": {"numerator": 2, "denominator": 11}}
    facts = crossmatch.game_contributions({"opening_kills": 2}, features)
    assert facts["opening_rounds"] == [{"round": 1, "won": False}, {"round": 18, "won": None}]
    assert facts["trade_kills"] == 2 and "private" not in str(facts)
    assert crossmatch.game_contributions({"opening_kills": 1}, features)["opening_rounds"] is None
    last["round"] = 1
    assert crossmatch.game_contributions({"opening_kills": 2}, features)["opening_rounds"] is None
    assert crossmatch.game_contributions({"opening_kills": 0}, {})["opening_rounds"] is None


def test_wire_retains_distinct_definitions_and_facts_without_repeated_support_traces():
    mate = dict(unit="coord", definitions={"trade": "首次交换"}, limitation="局限", data={"total": 2})
    evidence = {"coord_mate_1": mate, "coord_mate_2": dict(mate, data={"total": 0}),
                "coord_mate_3": dict(mate, definitions={"trade": "全部交换"}),
                "personal_process": dict(unit="group", limitation="记录范围"),
                "personal_process_event_1": dict(unit="event", round=1, limitation="记录范围",
                    data={"event": {"round": 1, "tick": 31}, "evidence": [{"tick": 24}], "enemy_damage_before_death": 32}),
                "utility_flash": dict(unit="group", enemy_blind_person_seconds={
                    "value": 5, "coverage": {"rounds": 1}, "evidence": [{"tick": 32}]})}
    payload = dict(input_version=INPUT_VERSION, evidence=evidence, review_topics=[{"topic": "本地索引"}],
                   allowed_evidence_ids=list(evidence), allowed_case_evidence_ids=["personal_process_event_1"])
    original = deepcopy(payload)
    audit = Audit()
    with httpx.Client(transport=audit.transport) as client:
        sent = audit.wire(client, payload)
    assert not audit.issues
    assert payload == original
    assert "review_topics" not in sent
    wire = sent["evidence"]
    assert wire["coord_mate_1"]["definitions"] == mate["definitions"]
    assert "definitions" not in wire["coord_mate_2"] and wire["coord_mate_2"]["data"]["total"] == 0
    assert wire["coord_mate_3"]["definitions"] == {"trade": "全部交换"}
    event = wire["personal_process_event_1"]
    assert "limitation" not in event and "evidence" not in event["data"]
    assert event["data"]["event"]["tick"] == 31 and event["data"]["enemy_damage_before_death"] == 32
    assert wire["utility_flash"]["enemy_blind_person_seconds"] == {"value": 5, "coverage": {"rounds": 1}}
    with httpx.Client(transport=audit.transport) as client:
        old = audit.wire(client, dict(payload, input_version="coach_input_v5"))
    assert old["evidence"] == original["evidence"]
    assert not audit.issues
