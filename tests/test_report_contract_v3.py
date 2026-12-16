"""Synthetic regressions for explicit observation contracts, with no model requests."""
from copy import deepcopy

import pytest

from cs2_coach import coach, crossmatch
from cs2_coach.analysis_review import QUALITY_VERSION, model_input
from tests.test_analysis_quality import coaching_report, coaching_evidence
from tests.test_crossmatch import row, block


def report_v3():
    report = coaching_report()
    for section in ("strengths", "improvements"):
        for index, item in enumerate(report[section]):
            item.update(id=f"{section}{index}", observation=item["detail"],
                        interpretation="先根据记录确定这次接战可重复的环节。",
                        applicability="只适用于本场已记录回合，原因需要录像确认。",
                        priority_reason="多次出现且能核查准备动作，值得先看。", claims=[])
    report["cases"][0]["finding_ids"] = ["improvements0"]
    report["training"][0].update(kind="replay_check", finding_ids=["improvements0"],
                                     trigger="回看这场零伤害阵亡的交火前几秒时")
    return report


def test_v3_accepts_explicit_links_and_replay_check_without_claiming_semantic_proof():
    assert coach.validate_report(report_v3(), coaching_evidence(), quality=QUALITY_VERSION)
    legacy = coaching_report()
    assert coach.validate_report(legacy, coaching_evidence(), quality="report_quality_v1")
    assert coach.validate_report(legacy, coaching_evidence(), quality=True)
    with pytest.raises(coach.ReportQualityError, match="id"):
        coach.validate_report(legacy, coaching_evidence(), quality=QUALITY_VERSION)


@pytest.mark.parametrize("mutation, message", [
    (lambda r: r["strengths"][0].update(id="improvements0"), "唯一"),
    (lambda r: r["improvements"][0].update(applicability=""), "applicability"),
    (lambda r: r["cases"][0].update(finding_ids=["not-a-finding"]), "案例"),
    (lambda r: r["training"][0].update(finding_ids=[]), "finding_ids"),
    (lambda r: r["training"][0].update(kind="practice"), "replay_check"),
    (lambda r: r["training"][0].update(trigger=""), "trigger"),
    (lambda r: r["training"][0].update(finding_ids=["strengths0"]), "每个关联发现"),
])
def test_v3_rejects_broken_links_or_prescriptions_for_unknown_causes(mutation, message):
    report = report_v3()
    mutation(report)
    with pytest.raises(coach.ReportQualityError, match=message):
        coach.validate_report(report, coaching_evidence(), quality=QUALITY_VERSION)


@pytest.mark.parametrize("path,value,ok", [
    ("data.k", 2, True), ("data.missing", None, False), ("data.optional", None, True),
    ("data.events.0.tick", 321, True), ("data.events.3.tick", 321, False),
    ("data.k", True, False), ("data.k", "2", False), ("data.k", 3, False),
    ("data.events", None, False), ("data.optional.child", None, False),
])
def test_claims_resolve_actual_scalar_paths_and_never_treat_missing_as_null(path, value, ok):
    report = report_v3()
    evidence = coaching_evidence()
    evidence["round_3"]["data"] = {"k": 2, "optional": None, "events": [{"tick": 321}]}
    report["strengths"][0]["claims"] = [{"evidence_id": "round_3", "path": path, "value": value}]
    if ok:
        assert coach.validate_report(report, evidence, quality=QUALITY_VERSION)
    else:
        with pytest.raises(coach.ReportQualityError, match="claims"):
            coach.validate_report(report, evidence, quality=QUALITY_VERSION)


def test_claims_cannot_silently_use_evidence_outside_the_finding():
    report = report_v3()
    report["strengths"][0]["claims"] = [{"evidence_id": "round_1", "path": "round", "value": 1}]
    with pytest.raises(coach.ReportQualityError, match="直接证据"):
        coach.validate_report(report, coaching_evidence(), quality=QUALITY_VERSION)


def test_valid_chinese_numerals_and_reusing_a_fact_do_not_trigger_keyword_rejection():
    report = report_v3()
    report["improvements"][0]["observation"] = "前两次未造成伤害，不代表你的枪法差。"
    report["strengths"][0]["evidence_ids"] = ["round_patterns"]
    assert coach.validate_report(report, coaching_evidence(), quality=QUALITY_VERSION)


def cross_finding(ident, refs, **kwargs):
    return dict(id=ident, title="可核对的阶段表现", detail=f"{ident} 对应已保存的实际比赛。",
                observation="前后阶段的记录有差异。", interpretation="需结合机会和装备解释。",
                applicability="只比较已记录的同一指标，不代表能力改变。",
                priority_reason="可在下一组记录同类机会。", evidence_ids=refs, **kwargs)


def cross_payload(late_openings=2):
    rows = [row(n) for n in range(1, 11)]
    for order, item in enumerate(rows, start=1):
        item["match_date"] = f"2026-09-{order:02d}"
        wins = 1 if order <= 5 else late_openings
        item["features"]["opening_duel_win_rate"] = {"numerator": wins, "denominator": 4, "value": wins / 4}
    return crossmatch.build_input(rows, block(rows))


def cross_report():
    return dict(summary="这十场先保留可核对的优势，变化需要结合机会解释。", repeated=[], improved=[],
                stable_strengths=[cross_finding("stable1", ["cross_match_1", "cross_match_2"])],
                declined=[], changes=[], next_window=[], limitations=["不能据此推断训练效果。"])


def test_cross_can_report_stable_strengths_without_forcing_problems_or_actions():
    assert crossmatch.validate_report(cross_report(), cross_payload()["evidence"], quality=QUALITY_VERSION)
    legacy = {k: v for k, v in cross_report().items() if k not in ("stable_strengths", "declined", "changes")}
    assert crossmatch.validate_report(legacy, cross_payload()["evidence"])


@pytest.mark.parametrize("section,direction", [("improved", "improved"), ("declined", "declined"), ("changes", "uncertain")])
def test_cross_tracks_each_direction_without_duplicate_sections(section, direction):
    report = cross_report()
    report[section] = [cross_finding("change1", ["cross_phase_early", "cross_phase_late"],
                                  direction=direction, metric="opening_duel_win_rate")]
    assert crossmatch.validate_report(report, cross_payload(late_openings=0 if direction == "declined" else 2)["evidence"],
                                      quality=QUALITY_VERSION)


def test_cross_actual_selected_metric_must_have_samples_not_an_unrelated_metric():
    report = cross_report()
    report["improved"] = [cross_finding("change1", ["cross_phase_early", "cross_phase_late"],
                                      direction="improved", metric="kast")]
    with pytest.raises(coach.ReportQualityError, match="metric"):
        crossmatch.validate_report(report, cross_payload()["evidence"], quality=QUALITY_VERSION)


def test_cross_uncertainty_can_be_honest_about_missing_time_or_phase_evidence():
    report = cross_report()
    report["changes"] = [cross_finding("unknown1", ["cross_match_1"], direction="uncertain")]
    evidence = cross_payload()["evidence"]
    evidence["cross_phase_early"]["data"]["chronological"] = False
    assert crossmatch.validate_report(report, evidence, quality=QUALITY_VERSION)


def test_model_copy_removes_identity_paths_and_duplicate_facts_without_mutating_journal():
    payload = cross_payload()
    payload["evidence"]["cross_match_1"]["data"].update(steamid="synthetic-account", source_path="private/demo")
    original = deepcopy(payload)
    sent = model_input(payload)
    assert payload == original
    assert all(key not in sent for key in ("matches", "totals", "splits", "names"))
    assert "match_id" not in sent["evidence"]["cross_match_1"]["data"]
    assert "steamid" not in sent["evidence"]["cross_match_1"]["data"]
    assert "source_path" not in sent["evidence"]["cross_match_1"]["data"]
    assert sent["evidence"]["cross_match_1"]["data"]["order"] == 1
    metrics = sent["evidence"]["cross_match_1"]["data"]["metrics"]
    for key, saved in payload["matches"][0]["metrics"].items():
        if saved is None:
            assert metrics[key] is None
        else:
            definition = sent["policy"]["definitions"].get(key)
            assert "definition" not in metrics[key]
            assert {**metrics[key], "definition": definition} == saved


def test_v3_cross_does_not_reject_an_honest_limitation_using_clutch_vocabulary():
    report = cross_report()
    report["stable_strengths"][0]["interpretation"] = "回合结束时存活不等于残局能力，这里只描述已记录结果。"
    assert crossmatch.validate_report(report, cross_payload()["evidence"], quality=QUALITY_VERSION)


def test_coordination_uses_the_same_observation_and_tentative_check_contract():
    report = report_v3()
    report["coordination"] = {"summary": "只描述本场与合成队友的互动。", "items": [
        dict(id="mate1", title="跟进同伴的接战", detail="这一场有一次可核对的跟进。",
             suggestion="回看两人的接战时差。", evidence_ids=["coord_mate_1"], confidence="tentative",
             observation="保存的记录里出现一次跟进。", interpretation="能否及时支援需要回看。",
             applicability="距离无法证明双方视野。", priority_reason="核查后才能决定如何练习。",
             claims=[dict(evidence_id="coord_mate_1", path="data.count", value=1)])]}
    evidence = {**coaching_evidence(), "coord_mate_1": {"data": {"count": 1}}}
    assert coach.validate_report(report, evidence, quality=QUALITY_VERSION)
    report["training"][0].update(finding_ids=["mate1"], evidence_ids=["coord_mate_1"], kind="next_match")
    with pytest.raises(coach.ReportQualityError, match="replay_check"):
        coach.validate_report(report, evidence, quality=QUALITY_VERSION)


def test_cross_same_metric_change_cannot_be_reworded_into_two_sections():
    report = cross_report()
    report["improved"] = [cross_finding("change1", ["cross_phase_early", "cross_phase_late"],
                                      direction="improved", metric="opening_duel_win_rate")]
    report["changes"] = [cross_finding("change2", ["cross_phase_late", "cross_phase_early"],
                                     direction="improved", metric="opening_duel_win_rate")]
    with pytest.raises(coach.ReportQualityError, match="多个章节重复"):
        crossmatch.validate_report(report, cross_payload()["evidence"], quality=QUALITY_VERSION)


def test_claims_and_finding_identifiers_are_not_player_facing_prose():
    report = report_v3()
    report["strengths"][0].update(id="round_fact", claims=[
        {"evidence_id": "round_3", "path": "data.metric_count", "value": 2}])
    evidence = coaching_evidence()
    evidence["round_3"]["data"] = {"metric_count": 2}
    assert coach.validate_report(report, evidence, quality=QUALITY_VERSION)


@pytest.mark.parametrize("module", [coach, crossmatch])
def test_http_sends_only_model_copy_but_validates_against_original_evidence(module):
    import json
    import httpx
    if module is coach:
        payload = {"input_version": "coach_input_v3", "quality_version": QUALITY_VERSION,
                   "base": {"steamid": "synthetic-account"}, "evidence": coaching_evidence()}
        report = report_v3()
    else:
        payload, report = cross_payload(), cross_report()
    original = deepcopy(payload)
    def handler(request):
        sent = json.loads(json.loads(request.content)["messages"][1]["content"])
        assert sent == model_input(payload)
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps(report)}}]})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = module.call_deepseek({"model": "synthetic", "api_key": "dummy"}, payload, client)
    assert result["status"] == "complete"
    assert payload == original


def test_new_personal_process_input_preserves_denominators_and_event_locators_only(tmp_path):
    from pathlib import Path
    from tests.test_codex_analysis import fixture_match
    from cs2_coach.service import read, atomic_json
    _, job = fixture_match(tmp_path)
    path = Path(job["parsed"]) / "ai_input.json"
    source = read(path)
    player = source["features"]["players"][0]
    player["personal_round_context"] = {
        "version": "personal_round_context_v1", "death_facts": {
            "numerator": 1, "denominator": 2, "value": .5, "definition": "完整记录内的无伤害阵亡 / 本人阵亡"},
        "limitations": "未开枪不证明失误，五秒内阵亡不等于被补枪。",
        "events": [{"round": n, "kind": "death", "firing_damage_state": "unknown" if n == 4 else "fired_no_damage",
                    "firearm_shots_before_death": None if n == 4 else 1,
                    "enemy_damage_before_death": None if n == 4 else 0,
                    "living_before_tick": {"teammates_including_self": 4, "opponents": 3, "enemy_ids": ["PRIVATE_OPPONENT"]},
                    "event": {"event": "player_death", "event_index": n, "tick": n * 10, "round": n,
                              "attacker_steamid": "PRIVATE_OPPONENT"},
                    "evidence": [], "opponent_name": "PRIVATE_OPPONENT"} for n in range(1, 10)]}
    player["utility"]["enemy_blind_person_seconds"] = {
        "value": None, "numerator": None, "denominator": 0, "status": "incomplete_coverage",
        "coverage": {"rounds": 0, "total_rounds": 9}, "limitations": "缺少回合判定时间。",
        "evidence": [{"event": "player_blind", "event_index": 10, "tick": 100, "round": 1,
                      "user_steamid": "PRIVATE_OPPONENT"}]}
    atomic_json(path, source)
    before = path.read_bytes()
    payload = coach.evidence_input(job["parsed"], source["base_players"][0]["steamid"])
    assert payload["evidence"]["personal_process"]["data"]["death_facts"]["denominator"] == 2
    assert payload["evidence"]["personal_process"]["data"]["event_counts"]["death"] == 9
    refs = payload["evidence"]["personal_process"]["data"]["case_evidence_ids"]
    assert len(refs) == 6 and refs[-1] == "personal_process_event_8"
    assert all(ref in payload["allowed_case_evidence_ids"] for ref in refs)
    assert payload["evidence"][refs[-1]]["data"]["event"]["tick"] == 90
    assert "PRIVATE_OPPONENT" not in str(payload)
    assert any("personal_process" in topic["evidence_ids"] for topic in payload["review_topics"])
    blind = payload["evidence"]["utility_flash"]["enemy_blind_person_seconds"]
    assert blind["value"] is None and blind["denominator"] == 0 and blind["coverage"]["total_rounds"] == 9
    assert path.read_bytes() == before


def test_process_event_selection_retains_death_and_opening_from_same_round():
    from cs2_coach.analysis_review import attach_personal_process
    evidence = {}
    attach_personal_process(evidence, {"death_facts": {"numerator": 0, "denominator": 0, "value": None},
                                     "events": [{"round": 1, "kind": "death", "firing_damage_state": "unknown"},
                                                {"round": 1, "kind": "opening_kill", "died_within_5_seconds": None}]})
    assert evidence["personal_process_event_0"]["data"]["firing_damage_state"] == "unknown"
    assert evidence["personal_process_event_1"]["data"]["died_within_5_seconds"] is None
    assert evidence["personal_process"]["data"]["death_facts"]["value"] is None
