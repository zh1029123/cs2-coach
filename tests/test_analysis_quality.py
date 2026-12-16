"""Coaching regressions: evidence coverage, grounded exercises and safe resumptions."""

from copy import deepcopy
import json
from pathlib import Path
import sys
from unittest.mock import Mock

import httpx
import pytest

from cs2_coach import crossmatch, experiments
from cs2_coach.analysis_review import QUALITY_VERSION, representative_events, round_patterns
from cs2_coach.coach import call_deepseek, decode_report, evidence_input, validate_report
from cs2_coach.reporting import retry_hint, run_report
from cs2_coach.service import atomic_json, read

from tests.test_codex_analysis import fixture_match, quota, success
from tests.test_crossmatch import block, row


def coaching_report():
    return {"summary": "伤害贡献集中在几个回合，优先查看无伤害阵亡前的交火准备。",
            "strengths": [{"title": "保留连续接战的火力", "detail": "第3回合完成两次击杀，值得查看这次接战的准备。",
                           "confidence": "supported", "evidence_ids": ["round_3"]}],
            "improvements": [{"title": "查清无伤害阵亡的原因", "detail": "第1、2回合无有效伤害阵亡，先看录像确认接战前是否有可用的信息。",
                              "confidence": "tentative", "evidence_ids": ["round_patterns"]}],
            "cases": [{"title": "第1回合的交火准备", "observation": "这一回合没有有效伤害便阵亡。",
                       "suggestion": "回看死亡前几秒，记录看到对手后是否来得及开枪。", "evidence_id": "round_1"}],
            "training": [{"title": "记录第一轮交火", "exercise": "回看这些回合，逐次记录看见对手、开枪和死亡的顺序，再挑一个确实能提前做的动作练习。",
                          "next_match_check": "下场记录相同场景下有没有完成这个动作，不只看存活结果。",
                          "evidence_ids": ["round_patterns"]}],
            "limitations": ["统计不能说明当时视野，需要结合录像核对。"]}


def coaching_evidence():
    return {"round_patterns": {}, "round_1": {"round": 1}, "round_3": {"round": 3},
            "utility_flash": {}, "metric_accuracy": {}}


def test_round_patterns_keep_live_damage_and_missing_samples_separate():
    rounds = [{"round": 1, "live_k": 0, "live_d": 1, "live_damage": 0, "damage": 70},
              {"round": 2, "live_k": 0, "live_d": 1, "live_damage": 40},
              {"round": 3, "live_k": 2, "live_d": 0, "live_damage": 180},
              {"round": 4, "k": 3, "d": 1, "live_damage": 0},  # No verified live kills or deaths.
              {"round": 5, "live_k": 0, "live_d": 1, "live_damage": None}]
    before = deepcopy(rounds)
    data = round_patterns(rounds)["data"]
    assert data["damage_free_deaths"]["rounds"] == [1]
    assert data["damage_free_deaths"]["denominator"] == 3
    assert data["damage_without_kill"]["rounds"] == [2]
    assert data["multikill"]["numerator"] == 1 and data["multikill"]["denominator"] == 4
    assert data["opening_kills"]["value"] is None
    assert rounds == before


def test_representative_events_cover_late_rounds_and_preserve_source_indices():
    events = [{"round": n, "tick": n * 100} for n in range(1, 21)]
    events.insert(1, {"round": 1, "tick": 101})
    selected = representative_events(events)
    assert len(selected) == 6 and len({e["round"] for _, e in selected}) == 6
    assert selected[0] == (0, events[0]) and selected[-1] == (20, events[20])
    assert any(9 <= e["round"] <= 12 for _, e in selected)
    assert all(events[index] is item for index, item in selected)


def test_small_samples_do_not_force_weak_findings_or_duplicate_cases():
    report = coaching_report()
    for section in ("strengths", "improvements", "cases", "training"):
        report[section] = []
    report["coordination"] = {"summary": "没有足够的可观测互动可单列。", "items": []}
    assert validate_report(report, {"coord_mate_1": {}}, quality=True)


def test_new_quality_contract_rejects_copying_but_preserves_historical_reading():
    report = coaching_report()
    report["improvements"].append({**report["improvements"][0], "title": "换个标题重复"})
    content = json.dumps(report)
    assert decode_report(content, coaching_evidence())["status"] == "complete"
    result = decode_report(content, coaching_evidence(), quality=True)
    assert result["error_code"] == "invalid_quality" and "improvements" in result["error"]


def test_training_must_follow_a_discussed_finding_not_a_new_unsupported_topic():
    report = coaching_report()
    report["training"][0]["evidence_ids"] = ["metric_accuracy"]
    result = decode_report(json.dumps(report), coaching_evidence(), quality=True)
    assert result["error_code"] == "invalid_quality" and "训练" in result["error"]
    evidence = {**coaching_evidence(), "playstyle_trade_attempts": {},
                "trade_event": {"round": 2, "metric_evidence_id": "playstyle_trade_attempts"}}
    report["improvements"][0]["evidence_ids"] = ["trade_event"]
    report["training"][0]["evidence_ids"] = ["playstyle_trade_attempts"]
    assert decode_report(json.dumps(report), evidence, quality=True)["status"] == "complete"


def test_same_evidence_can_support_a_benefit_and_cost():
    report = coaching_report()
    report["strengths"][0]["evidence_ids"] = ["utility_flash"]
    report["improvements"][0]["evidence_ids"] = ["utility_flash"]
    report["training"][0]["evidence_ids"] = ["utility_flash"]
    assert decode_report(json.dumps(report), coaching_evidence(), quality=True)["status"] == "complete"


@pytest.mark.parametrize("provider", ["deepseek", "codex"])
def test_both_providers_enforce_new_quality_contract(tmp_path, provider):
    report = coaching_report()
    report["training"][0]["evidence_ids"] = ["metric_accuracy"]
    payload = {"quality_version": QUALITY_VERSION, "evidence": coaching_evidence()}
    if provider == "codex":
        from cs2_coach.codex_cli import call_codex
        fake = tmp_path / "codex"
        fake.write_text(f'''#!{sys.executable}
import json, sys
from pathlib import Path
sys.stdin.read()
Path(sys.argv[sys.argv.index('--output-last-message')+1]).write_text({json.dumps(json.dumps(report))})
print(json.dumps({{"type":"turn.completed","usage":{{}}}}))
''')
        fake.chmod(0o700)
        result = call_codex({"model": "test", "codex_bin": str(fake),
                             "request_dir": str(tmp_path / "request")}, payload)
        assert result["error_code"] == "invalid_quality"
        return
    def handler(request):
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps(report)}}]})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = call_deepseek({"model": "test", "api_key": "dummy"}, payload, client)
    assert result["error_code"] == "invalid_quality"


@pytest.mark.parametrize("code,error", [
    ("invalid_evidence", "本场有队友配合证据，报告缺少配合分析"),
    ("invalid_evidence", "报告正文出现内部字段名"),
    ("invalid_schema", "字段不符合要求：cases.0.observation"),
    ("invalid_quality", "训练建议没有对应报告中的发现"),
])
def test_retry_hint_repairs_the_actual_problem(tmp_path, code, error):
    p = tmp_path / "1.json"
    atomic_json(p, {"error_code": code, "error": error})
    hint = retry_hint([p])
    assert error in hint
    assert "不存在的证据 ID" not in hint


def test_quality_failure_cannot_be_recovered_under_legacy_validation(tmp_path):
    report = coaching_report()
    report["training"][0]["evidence_ids"] = ["metric_accuracy"]
    destination = tmp_path / "result.json"
    atomic_json(tmp_path / "attempts/1.json", {"status": "failed", "error_code": "invalid_quality",
                "error": "训练建议没有对应发现", "quality_version": QUALITY_VERSION,
                "raw_content": json.dumps(report), "finish_reason": "stop", "evidence": coaching_evidence()})
    caller = Mock(return_value={"status": "complete", "report": coaching_report()})
    result = run_report(destination, {"quality_version": QUALITY_VERSION, "evidence": coaching_evidence()},
                        {}, {}, caller, atomic_json)
    assert caller.call_count == 1 and result["attempt_count"] == 2
    assert read(tmp_path / "attempts/2.json")["quality_version"] == QUALITY_VERSION


def test_codex_keeps_non_displayable_evidence_out_of_whitelist(tmp_path):
    _, job = fixture_match(tmp_path)
    path = Path(job["parsed"]) / "ai_input.json"
    source = read(path)
    source["features"]["players"][0]["splits"] = {"buckets": {"t": {"rounds": 8}}}
    atomic_json(path, source)
    payload = experiments.analysis_payload(job, job["players"][0])
    assert "splits" in payload["evidence"] and "splits" not in payload["allowed_evidence_ids"]
    assert "splits" not in {ref for topic in payload["review_topics"] for ref in topic["evidence_ids"]}
    assert payload["quality_version"] == QUALITY_VERSION


def test_trial_freezes_effective_inputs_and_reuses_them_when_sidecars_change(tmp_path):
    service, job = fixture_match(tmp_path)
    seen = []
    def caller(config, payload):
        seen.append(deepcopy(payload))
        if len(seen) == 1:
            return {"status": "failed", "retryable": False}
        return success(config, payload)
    result = experiments.run_experiment(tmp_path, service.data, [job["id"]], "codex", "frozen",
                                        caller=caller, quota_reader=quota)
    assert result["status"] == "incomplete"
    root = service.data / "experiments/frozen"
    sid = job["players"][1]["steamid"]
    prepared = read(root / "inputs" / job["id"] / (sid + ".json"))
    atomic_json(Path(job["parsed"]) / "coordination_v1.json", {"status": "changed-after-preparation"})
    experiments.run_experiment(tmp_path, service.data, [job["id"]], "codex", "frozen",
                               caller=caller, quota_reader=quota)
    assert seen[-1] == prepared
    assert result["prompt_version"] == experiments.PROMPT_VERSION


def test_prompt_change_or_frozen_input_corruption_stops_before_requests(tmp_path, monkeypatch):
    service, job = fixture_match(tmp_path)
    caller = Mock(return_value={"status": "failed", "retryable": False})
    kwargs = {"caller": caller, "quota_reader": quota}
    experiments.run_experiment(tmp_path, service.data, [job["id"]], "codex", "versions", **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(experiments, "PROMPT_VERSION", "new-version")
        with pytest.raises(ValueError, match="版本已变化"):
            experiments.run_experiment(tmp_path, service.data, [job["id"]], "codex", "versions", **kwargs)
    assert caller.call_count == 1
    root = service.data / "experiments/versions/inputs" / job["id"]
    path = root / (job["players"][1]["steamid"] + ".json")
    atomic_json(path, {"tampered": True})
    with pytest.raises(ValueError, match="已冻结"):
        experiments.run_experiment(tmp_path, service.data, [job["id"]], "codex", "versions", **kwargs)
    assert caller.call_count == 1


def test_cross_phase_ratios_pool_opportunities_and_ignore_unreliable_values():
    rows = [row(n) for n in range(1, 11)]
    for index, n, d, value in ((0, 1, 1, 1), (1, 1, 9, 1/9), (2, 50, 50, None)):
        rows[index]["features"]["opening_duel_win_rate"] = {"numerator": n, "denominator": d, "value": value}
    payload = crossmatch.build_input(rows, block(rows))
    metric = payload["evidence"]["cross_phase_early"]["data"]["metrics"]["opening_duel_win_rate"]
    assert metric["numerator"] == 2 and metric["denominator"] == 10 and metric["value"] == .2
    assert metric["sample_matches"] == 2 and metric["orders"] == [1, 2]
    assert payload["evidence"]["cross_phase_late"]["data"]["metrics"]["kast"]["value"] is None


def test_missing_cross_rows_do_not_renumber_later_evidence():
    rows = [row(n) for n in range(1, 11)]
    payload = crossmatch.build_input([r for i, r in enumerate(rows) if i != 3], block(rows))
    assert "cross_match_4" not in payload["evidence"]
    assert payload["evidence"]["cross_match_5"]["data"]["match_id"] == rows[4]["match_id"]
    assert payload["evidence"]["cross_phase_late"]["data"]["orders"] == [6, 7, 8, 9, 10]


def test_cross_improvement_needs_two_usable_phases_and_real_time_order():
    rows = [row(n) for n in range(1, 11)]
    for r in rows:
        r["features"]["opening_duel_win_rate"] = {"numerator": 1, "denominator": 4, "value": .25}
    window = block(rows)
    report = {"summary": "前后阶段可作比较。", "repeated": [],
              "improved": [{"title": "首杀对枪的前后对照", "detail": "前五场与后五场的数据需要结合机会比较。",
                            "evidence_ids": ["cross_phase_early", "cross_phase_late"]}],
              "next_window": [{"title": "记录首轮交火准备", "detail": "下一组记录首轮交火是否有道具帮助。",
                               "evidence_ids": ["cross_match_1"]}], "limitations": ["不代表训练效果。"]}
    evidence = crossmatch.build_input(rows, window)["evidence"]
    with pytest.raises(ValueError, match="时间缺失"):
        crossmatch.validate_report(report, evidence, quality=True)
    for order, item in enumerate(rows, start=1):
        item["match_date"] = f"2026-09-{order:02d}"
    window = block(rows)
    evidence = crossmatch.build_input(rows, window)["evidence"]
    assert crossmatch.validate_report(report, evidence, quality=True)
    rows[5]["features"] = rows[6]["features"] = rows[7]["features"] = {}
    evidence = crossmatch.build_input(rows, window)["evidence"]
    with pytest.raises(ValueError, match="至少三场"):
        crossmatch.validate_report(report, evidence, quality=True)


def test_match_file_keeps_explicit_batch_order_and_existing_cli_options(tmp_path, monkeypatch):
    from cs2_coach.cli import main
    path = tmp_path / "matches.txt"
    ids = ["b" * 64, "a" * 64]
    path.write_text("\n" + ids[0] + "\n  " + ids[1] + " \n")
    runner = Mock(return_value={"status": "ready"})
    monkeypatch.setattr(experiments, "run_experiment", runner)
    assert main(["analyze", "--provider", "codex", "--run-id", "batch",
                 "--match-file", str(path), "--concurrency", "2"]) == 0
    assert runner.call_args.args[2] == ids and runner.call_args.kwargs["concurrency"] == 2


@pytest.mark.parametrize("contents", ["", "invalid-id", "a" * 64 + "\n" + "a" * 64])
def test_invalid_match_files_are_rejected_before_model_calls(tmp_path, monkeypatch, contents):
    from cs2_coach.cli import main
    path = tmp_path / "matches.txt"
    path.write_text(contents)
    caller = Mock()
    monkeypatch.setattr(experiments, "preflight_codex", caller)
    assert main(["analyze", "--provider", "codex", "--run-id", "batch", "--match-file", str(path)]) == 1
    caller.assert_not_called()
