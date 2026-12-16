import json
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from cs2_coach.coach import configuration, decode_report
from cs2_coach.codex_cli import call_codex, cli_environment, strict_schema, quota_delta
from cs2_coach.experiments import run_experiment, restore_experiment
from cs2_coach.reporting import run_report
from cs2_coach.service import Service, atomic_json, read
from cs2_coach.web import create_app


def report(evidence="base_k", case="round_1"):
    finding = {"category": "aim", "title": "优势", "detail": "本场交战贡献", "evidence_ids": [evidence], "confidence": "supported"}
    return {"summary": "Codex 单局评价", "strengths": [finding], "improvements": [finding],
            "cases": [{"title": "回合复盘", "observation": "事实", "suggestion": "练习", "evidence_id": case}] * 2,
            "training": [{"title": "训练", "exercise": "方法", "next_match_check": "观察", "evidence_ids": [evidence]}],
            "limitations": ["仅单场"]}


def fixture_match(tmp_path, digest="a" * 64, players_count=3, tracked=2):
    service = Service(tmp_path)
    parsed = service.data / "parsed" / digest / "run"
    players = [{"steamid": str(76561198000000001 + i), "name": f"玩家{i}", "status": "present", "tracked": i < tracked,
                "k": 1, "d": 1, "a": 1, "adr": 100, "post_round_damage": 0, "team_damage": 0} for i in range(players_count)]
    ratio = {"numerator": 1, "denominator": 1, "value": 1.0}
    features = [{"steamid": p["steamid"], **{k: ratio for k in ("headshot_rate", "accuracy", "trade_kill_rate", "traded_death_rate",
                "clutch_success_rate", "kast", "survival_rate", "opening_duel_win_rate")},
                "rifle_first_shot_movement": {"moving_start_low_speed_rate": ratio}, "utility": {}, "evidence": {}} for p in players]
    atomic_json(parsed / "players.json", players)
    atomic_json(parsed / "manifest.json", {"status": "complete", "validation_status": "no_unexplained_differences",
                                          "source": {"demo_sha256": digest}})
    atomic_json(parsed / "coaching_features.json", {"players": features, "policy": {}})
    atomic_json(parsed / "ai_input.json", {"base_players": players, "features": {"players": features, "policy": {}, "coverage": {}},
                "player_rounds": [{"steamid": p["steamid"], "round": 1} for p in players], "match": {}, "analysis_guidance": []})
    job = {"id": digest, "filename": "sample.dem", "imported_at": "2026-09-13T00:00:00Z", "analysis_id": "original",
           "parsed": str(parsed), "status": "complete", "match": {"map_name": "de_nuke", "round_count": 1, "teams": []},
           "slump": {"steamid": players[0]["steamid"]}, "slump_computed_at": "frozen",
           "players": [{"steamid": p["steamid"], "name": p["name"], "status": "complete" if p["tracked"] else "teammate"} for p in players]}
    atomic_json(service.job_path(digest), job)
    for p in job["players"][:2]:
        atomic_json(service.report_path(job, p["steamid"]), {"status": "complete", "report": {"summary": "DeepSeek 原报告"}, "parsed_run": "run"})
    return service, job


def quota(percent=14, resets=1234):
    return {"status": "available", "buckets": {"codex": {"primary": {"usedPercent": percent, "windowDurationMins": 10080, "resetsAt": resets}}}}


def success(config, payload):
    from cs2_coach.analysis_review import QUALITY_VERSION
    value = report()
    if payload.get("quality_version") == QUALITY_VERSION:
        for section in ("strengths", "improvements"):
            value[section] = [{**value[section][0], "id": section + "1",
                               "observation": "记录中有一次个人交战贡献。",
                               "interpretation": "保留有效参与的动作。" if section == "strengths" else "继续观察相同场景的准备。",
                               "applicability": "仅限本场已有记录，不判断长期能力。",
                               "priority_reason": "可以在下一场记录相同动作。"}]
        value["cases"] = [{**value["cases"][0], "finding_ids": ["strengths1"]}]
        value["training"][0].update(kind="next_match", finding_ids=["strengths1"], trigger="下一场遇到相同交战场景时")
        if any(key.startswith("coord_mate_") for key in payload["evidence"]):
            value["coordination"] = {"summary": "已有互动证据不足以另列重点。", "items": []}
    return {**decode_report(json.dumps(value), payload["evidence"], quality=payload.get("quality_version", False)), "usage": {"input_tokens": 100, "output_tokens": 50}, "finish_reason": "stop"}


def trial(tmp_path, job, **kwargs):
    return run_experiment(tmp_path, tmp_path / "data", [job["id"]], "codex", "trial", **kwargs)


def test_trial_publish_restore_preserves_deepseek_and_frozen_data(tmp_path):
    service, job = fixture_match(tmp_path)
    caller = Mock(side_effect=success)
    sid = job["players"][0]["steamid"]
    canonical_sid = "76561198000000100"
    atomic_json(service.data / "reference" / "identities.json",
                {"aliases": {sid: canonical_sid}, "display_names": {canonical_sid: "固定名称"}})
    before = {str(p): p.read_bytes() for p in (service.data / "reports").rglob('*.json')}
    result = trial(tmp_path, job, caller=caller, quota_reader=Mock(side_effect=[quota(), quota(15)]))
    assert caller.call_count == 2  # The untracked teammate is never analyzed.
    prepared = service.data / "experiments" / "trial" / "inputs" / job["id"] / f"{sid}.json"
    assert read(prepared)["target_name"] == "固定名称"
    assert {call.args[1]["target_name"] for call in caller.call_args_list} == {"固定名称", "玩家1"}
    assert result["summary"]["usage"] == {"input_tokens": 200, "output_tokens": 100}
    assert result["segments"][0]["delta"][0]["delta_percentage_points"] == 1
    assert read(service.job_path(job["id"])) == job
    result = trial(tmp_path, job, publish=True, caller=caller)
    assert result["status"] == "published" and caller.call_count == 2
    current = read(service.job_path(job["id"]))
    assert current["slump"] == job["slump"] and current["slump_computed_at"] == "frozen"
    assert current["players"][2]["status"] == "teammate"
    assert current["players"][0]["name"] == job["players"][0]["name"]
    assert read(service.report_path(current, sid))["name"] == "固定名称"
    for path, content in before.items():
        assert Path(path).read_bytes() == content
    with TestClient(create_app(tmp_path, service=service, worker=False)) as client:
        data = client.get(f"/api/matches/{job['id']}/players/{job['players'][0]['steamid']}").json()
        assert data["analysis"]["report"]["summary"] == "Codex 单局评价"
        assert not data["analysis_outdated"]
    trial(tmp_path, job, publish=True, caller=caller)
    assert caller.call_count == 2
    assert configuration(tmp_path)["model"] == "deepseek-flash"
    restore_experiment(tmp_path, tmp_path / "data", "trial")
    assert read(service.job_path(job["id"])) == job
    assert list((service.data / "reports" / job["id"] / "ai" / "experiment-trial").rglob('result.json'))


def test_unknown_codex_outcome_never_retried_or_published(tmp_path):
    service, job = fixture_match(tmp_path)
    caller = Mock(return_value={"status": "failed", "retryable": False, "error_code": "interrupted_unknown"})
    result = trial(tmp_path, job, publish=True, caller=caller, quota_reader=quota)
    assert result["status"] == "incomplete" and caller.call_count == 1
    trial(tmp_path, job, publish=True, caller=caller, quota_reader=quota)
    # Explicitly resuming skips the unknown report, and can start the other player.
    assert caller.call_count == 2 and read(service.job_path(job["id"])) == job
    unknown = service.report_path({**job, "analysis_id": "experiment-trial"}, job["players"][0]["steamid"])
    assert len(list(unknown.parent.glob("attempts/[0-9].json"))) == 1


def test_player_filter_costs_one_report_and_rejects_other_ids(tmp_path):
    """按玩家试跑：只为指定 SteamID 花额度，换玩家必须换编号。"""
    service, job = fixture_match(tmp_path)
    caller = Mock(side_effect=success)
    picked = job["players"][1]["steamid"]
    result = run_experiment(tmp_path, service.data, [job["id"]], "codex", "one", steamids=[picked],
                            caller=caller, quota_reader=quota)
    assert caller.call_count == 1 and result["summary"]["report_count"] == 1
    assert result["matches"][0]["steamids"] == [picked]
    with pytest.raises(ValueError, match="不在本场可分析的名单内"):
        run_experiment(tmp_path, service.data, [job["id"]], "codex", "other", steamids=["76561198000001000"],
                       caller=caller, quota_reader=quota)
    with pytest.raises(ValueError, match="不能更换玩家名单"):
        run_experiment(tmp_path, service.data, [job["id"]], "codex", "one",
                       steamids=[job["players"][0]["steamid"]], caller=caller, quota_reader=quota)
    assert caller.call_count == 1


@pytest.mark.parametrize("concurrency", [1, 8])
def test_isolated_transport_failure_continues_without_replaying_unknown(tmp_path, concurrency):
    service, job = fixture_match(tmp_path)
    failed = {"status": "failed", "retryable": False, "error_code": "codex_execution_unknown",
              "failure_reasons": ["transport"]}
    caller = Mock()
    # Use the real decoder with each frozen input for the successful player.
    target = job["players"][0]["steamid"]
    caller.side_effect = lambda config, payload: failed if payload["base"]["steamid"] == target else success(config, payload)
    result = trial(tmp_path, job, publish=True, caller=caller, quota_reader=quota, concurrency=concurrency)
    assert caller.call_count == 2 and result["status"] == "incomplete"
    assert result["summary"]["complete"] == 1
    unknown = service.report_path({**job, "analysis_id": "experiment-trial"}, target)
    assert read(unknown)["failure_reasons"] == ["transport"]
    assert read(service.job_path(job["id"])) == job
    trial(tmp_path, job, publish=True, caller=caller, quota_reader=quota)
    assert caller.call_count == 2


def test_transport_circuit_breaker_and_global_failures():
    from cs2_coach.experiments import BatchFailureGuard
    guard = BatchFailureGuard()
    failed = {"status": "failed", "retryable": False, "error_code": "codex_execution_unknown",
              "failure_reasons": ["transport"]}
    assert not guard.should_stop(failed)
    assert not guard.should_stop(failed)
    assert not guard.should_stop({"status": "complete"})
    assert not guard.should_stop(failed)
    assert not guard.should_stop(failed)
    assert guard.should_stop(failed)
    for reasons in (["authentication"], ["quota_or_rate_limit"], ["transport", "authentication"], []):
        assert BatchFailureGuard().should_stop({**failed, "failure_reasons": reasons})


def test_partial_publish_keeps_other_players_on_their_own_report(tmp_path):
    """只试跑一个人的发布，不能让其他玩家的报告变回“生成中”。"""
    service, job = fixture_match(tmp_path)
    caller = Mock(side_effect=success)
    picked, other = job["players"][1]["steamid"], job["players"][0]["steamid"]
    job["players"][1].update(status="failed", error="旧通道不可用", retry_blocked="incompatible_provider")
    job["status"] = "partial_failure"
    atomic_json(service.job_path(job["id"]), job)
    run_experiment(tmp_path, service.data, [job["id"]], "codex", "one", steamids=[picked],
                   caller=caller, quota_reader=quota, publish=True)
    current = read(service.job_path(job["id"]))
    players = {p["steamid"]: p for p in current["players"]}
    assert current["analysis_id"] == "original"                       # 整场来源没有被切走
    assert players[picked]["analysis_id"] == "experiment-one"
    assert players[picked]["status"] == "complete"
    assert "retry_blocked" not in players[picked] and "error" not in players[picked]
    assert players[other].get("analysis_id") in (None, "original")     # 另一个人继续用自己的报告
    assert service.report_path(current, other).exists()
    with TestClient(create_app(tmp_path, service=service, worker=False)) as client:
        mine = client.get(f"/api/matches/{job['id']}/players/{picked}").json()
        theirs = client.get(f"/api/matches/{job['id']}/players/{other}").json()
    assert mine["analysis"]["report"]["summary"] == "Codex 单局评价"
    assert theirs["analysis"]["report"]["summary"] == "DeepSeek 原报告"
    assert not theirs["analysis_outdated"]


def test_new_trial_writes_its_own_reports_after_a_partial_publish(tmp_path):
    """上一条试跑发布过的玩家，换新编号重跑时仍写新编号的目录，不会被旧编号接管。"""
    service, job = fixture_match(tmp_path)
    before = {str(path): path.read_bytes()
              for path in (service.data / "reports").rglob("*.json")}
    first = Mock(side_effect=success)
    run_experiment(tmp_path, service.data, [job["id"]], "codex", "first",
                   steamids=[job["players"][0]["steamid"]], caller=first,
                   quota_reader=quota, publish=True)
    published = {str(path): path.read_bytes()
                 for path in (service.data / "reports").rglob("*.json")}

    second = Mock(side_effect=success)
    result = run_experiment(tmp_path, service.data, [job["id"]], "codex", "second",
                            caller=second, quota_reader=quota, publish=True)

    assert second.call_count == 2 and result["status"] == "published"
    assert result["summary"]["complete"] == result["summary"]["report_count"] == 2
    current = read(service.job_path(job["id"]))
    assert {player["analysis_id"] for player in current["players"][:2]} == {"experiment-second"}
    for player in current["players"][:2]:
        assert service.report_path(current, player["steamid"]).exists()
    for path, content in published.items():  # 上一条试跑的报告与尝试记录保持原样
        assert Path(path).read_bytes() == content
    assert set(published) > set(before)  # 第一条试跑确实留下过新文件


def test_changed_job_and_job_lock_prevent_requests(tmp_path):
    service, job = fixture_match(tmp_path)
    caller = Mock(side_effect=success)
    handle = service.job_lock(job["id"])
    try:
        with pytest.raises(RuntimeError):
            trial(tmp_path, job, caller=caller)
        caller.assert_not_called()
    finally:
        handle.close()
    trial(tmp_path, job, caller=caller, quota_reader=quota)
    atomic_json(service.job_path(job["id"]), {**job, "analysis_id": "newer"})
    with pytest.raises(ValueError, match="比赛已变化"):
        trial(tmp_path, job, publish=True, caller=caller)
    assert caller.call_count == 2


def test_two_matches_not_published_if_any_report_fails(tmp_path):
    service, first = fixture_match(tmp_path)
    _, second = fixture_match(tmp_path, "b" * 64)
    caller = Mock(side_effect=[success({}, {"evidence": {"base_k": {}, "round_1": {"round": 1}}})] * 3
                             + [{"status": "failed", "retryable": False}])
    result = run_experiment(tmp_path, service.data, [first["id"], second["id"]], "codex", "both", True,
                            caller=caller, quota_reader=quota)
    assert result["summary"]["complete"] == 3
    assert read(service.job_path(first["id"])) == first
    assert read(service.job_path(second["id"])) == second


def test_trial_concurrency_is_bounded(tmp_path):
    """并发度有上限，参数不合法时不发请求、不花额度。"""
    from cs2_coach.experiments import trial_concurrency

    assert trial_concurrency(1) == 1 and trial_concurrency("3") == 3
    for bad in (0, 9, "many", None):
        with pytest.raises(ValueError):
            trial_concurrency(bad)
    service, job = fixture_match(tmp_path)
    caller = Mock(side_effect=success)
    with pytest.raises(ValueError, match="并发度"):
        trial(tmp_path, job, caller=caller, quota_reader=quota, concurrency=9)
    caller.assert_not_called()


def test_trial_default_concurrency_stays_serial(tmp_path):
    """不传并发度时一次只有一份报告在飞：默认留存、不改变原有行为。"""
    import threading
    import time

    service, job = fixture_match(tmp_path, players_count=3, tracked=3)
    state = {"in_flight": 0, "peak": 0}
    lock = threading.Lock()

    def caller(config, payload):
        with lock:
            state["in_flight"] += 1
            state["peak"] = max(state["peak"], state["in_flight"])
        time.sleep(0.05)
        with lock:
            state["in_flight"] -= 1
        return success(config, payload)

    result = run_experiment(tmp_path, service.data, [job["id"]], "codex", "serial",
                            caller=caller, quota_reader=quota)
    assert state["peak"] == 1
    assert result["status"] == "ready" and result["summary"]["complete"] == 3


def test_trial_concurrency_runs_players_at_the_same_time(tmp_path):
    """并发度 2 时两份报告同时在飞，各自的尝试记录与汇总都不丢。"""
    import threading
    import time

    service, job = fixture_match(tmp_path, players_count=3, tracked=3)
    state = {"in_flight": 0, "peak": 0}
    lock = threading.Lock()
    release = threading.Event()

    def caller(config, payload):
        with lock:
            state["in_flight"] += 1
            state["peak"] = max(state["peak"], state["in_flight"])
        release.wait(10)
        with lock:
            state["in_flight"] -= 1
        return success(config, payload)

    outcome = {}
    worker = threading.Thread(target=lambda: outcome.update(trial=run_experiment(
        tmp_path, service.data, [job["id"]], "codex", "parallel",
        caller=caller, quota_reader=quota, concurrency=2)))
    worker.start()
    deadline = time.monotonic() + 10
    while state["peak"] < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    release.set()
    worker.join(15)

    assert not worker.is_alive()
    assert state["peak"] == 2
    assert outcome["trial"]["status"] == "ready"
    assert outcome["trial"]["summary"]["complete"] == 3
    saved = read(service.data / "experiments" / "parallel" / "experiment.json")
    assert saved["summary"]["complete"] == 3 and saved["summary"]["report_count"] == 3
    assert len(list((service.data / "reports").rglob("attempts/1.json"))) == 3


def test_trial_concurrency_stops_new_requests_after_unknown_outcome(tmp_path):
    """并发下遇到结果未知：已在飞的跑完，队列里没开始的绝不再发请求。"""
    import threading
    import time

    service, job = fixture_match(tmp_path, players_count=4, tracked=4)
    failing = job["players"][0]["steamid"]
    manifest = service.data / "experiments" / "stop" / "experiment.json"
    entered = threading.Barrier(2, timeout=10)
    release = threading.Event()
    calls = []
    lock = threading.Lock()

    def caller(config, payload):
        with lock:
            calls.append(payload["base"]["steamid"])
        entered.wait()  # 两份请求都已在飞
        if payload["base"]["steamid"] == failing:
            return {"status": "failed", "retryable": False, "error_code": "interrupted_unknown",
                    "error": "Codex 请求超时，结果及额度消耗未知，未自动重发"}
        release.wait(10)  # 等失败那份落盘，确定停批标记已经写上
        return success(config, payload)

    def status_of_failing_player():
        if not manifest.exists():
            return None
        reports = read(manifest).get("summary", {}).get("reports", [])
        return next((item["status"] for item in reports if item["steamid"] == failing), None)

    outcome = {}
    worker = threading.Thread(target=lambda: outcome.update(trial=run_experiment(
        tmp_path, service.data, [job["id"]], "codex", "stop",
        caller=caller, quota_reader=quota, concurrency=2)))
    worker.start()
    deadline = time.monotonic() + 10
    while status_of_failing_player() != "failed" and time.monotonic() < deadline:
        time.sleep(0.01)
    release.set()
    worker.join(15)

    assert not worker.is_alive()
    result = outcome["trial"]
    assert result["status"] == "incomplete"
    assert sorted(calls) == sorted(job["players"][i]["steamid"] for i in range(2))
    assert result["summary"]["complete"] == 1
    untouched = (service.data / "reports" / job["id"] / "ai" / "experiment-stop")
    assert [path.name for path in sorted(untouched.glob("*"))] == sorted(calls)


def test_codex_invalid_response_retries_with_reason_and_same_high_effort(tmp_path):
    evidence = {"base_k": {}, "round_1": {"round": 1}}
    bad = report("invented")
    caller = Mock(side_effect=[{**decode_report(json.dumps(bad), evidence), "finish_reason": "stop"},
                              decode_report(json.dumps(report()), evidence)])
    result = run_report(tmp_path / 'result.json', {"evidence": evidence}, {"billing": "chatgpt_quota"},
                        {"provider": "codex", "reasoning_effort": "high"}, caller, atomic_json)
    assert result["status"] == "complete" and caller.call_count == 2
    assert "invented" in caller.call_args.args[1]["retry_hint"]
    assert caller.call_args.args[0]["reasoning_effort"] == "high"
    assert result["unknown_cost_requests"] == 0
    assert read(tmp_path / 'attempts/2.json')["request_mode"] == "codex_high"


def test_trial_stop_reaches_requests_waiting_for_a_shared_slot(tmp_path, monkeypatch):
    from contextlib import contextmanager
    import threading
    from cs2_coach.ai_runtime import request_slot

    service, job = fixture_match(tmp_path)
    (tmp_path / ".env").write_text("CS2_COACH_REPORT_CONCURRENCY=1\n")
    waiting = threading.Event()
    lock = threading.Lock()
    entered = 0

    @contextmanager
    def gated(config, stop=None):
        nonlocal entered
        with lock:
            entered += 1
            second = entered == 2
        if second:
            waiting.set()
            if stop is not None:
                assert stop.wait(5)
        with request_slot(config, stop) as acquired:
            yield acquired

    def unknown(*_):
        assert waiting.wait(5)
        return {"status": "failed", "error_code": "interrupted_unknown", "retryable": False}

    monkeypatch.setattr("cs2_coach.reporting.request_slot", gated)
    caller = Mock(side_effect=unknown)
    result = trial(tmp_path, job, caller=caller, quota_reader=quota, concurrency=2)
    assert result["status"] == "incomplete" and caller.call_count == 1
    assert len(list((service.data / "reports").rglob("attempts/1.json"))) == 1


def test_quota_reset_or_missing_window_is_not_counted_as_usage():
    assert quota_delta(quota(), quota(15, resets=5678))[0]["delta_percentage_points"] is None
    assert quota_delta(quota(), {"status": "unavailable"}) == []


def test_analyze_cli_accepts_the_concurrency_flag():
    from cs2_coach.cli import main

    # 比赛 ID 不全会走到参数校验（退出码 1）；这里同时证明 --concurrency 能被解析，
    # 未知参数会让 argparse 直接 SystemExit(2)。
    assert main(["analyze", "--provider", "codex", "--run-id", "shelf", "--match", "short",
                 "--concurrency", "3"]) == 1


def test_cli_structured_output_usage_and_environment(tmp_path, monkeypatch):
    fake = tmp_path / 'codex'
    fake.write_text(f'''#!{sys.executable}
import sys,json
from pathlib import Path
prompt=sys.stdin.read()
assert 'CS2' in prompt
args=sys.argv
assert args[args.index('--model')+1]=='gpt-5.6-sol'
assert 'model_reasoning_effort="high"' in args
assert '--ignore-user-config' in args
schema=json.loads(Path(args[args.index('--output-schema')+1]).read_text())
assert schema['additionalProperties'] is False
Path(args[args.index('--output-last-message')+1]).write_text({json.dumps(json.dumps(report()))})
print(json.dumps({{'type':'thread.started','thread_id':'test-thread'}}))
print(json.dumps({{'type':'turn.completed','usage':{{'input_tokens':100,'cached_input_tokens':40,'output_tokens':60}}}}))
''')
    fake.chmod(0o700)
    monkeypatch.setenv('DEEPSEEK_API_KEY', 'must-not-be-forwarded')
    monkeypatch.setenv('CODEX_API_KEY', 'must-not-switch-to-api-billing')
    assert 'DEEPSEEK_API_KEY' not in cli_environment() and 'CODEX_API_KEY' not in cli_environment()
    evidence = {"base_k": {}, "round_1": {"round": 1}}
    result = call_codex({"codex_bin": str(fake), "model": "gpt-5.6-sol", "request_dir": str(tmp_path / 'request')}, {"evidence": evidence})
    assert result["status"] == "complete" and result["billing"] == "chatgpt_quota"
    assert result["usage"]["cached_input_tokens"] == 40
    assert result["returned_model"] is None  # CLI doesn't attest to returned model in JSONL.
    assert (tmp_path / 'request/prompt.txt').exists()
    assert all(s['additionalProperties'] is False for s in strict_schema()['$defs'].values())


def test_ambiguous_cli_exit_no_retry_even_with_final_file(tmp_path):
    fake = tmp_path / 'codex'
    fake.write_text(f'''#!{sys.executable}
import sys
sys.stdin.read()
from pathlib import Path
Path(sys.argv[sys.argv.index('--output-last-message')+1]).write_text('{{}}')
sys.exit(1)
''')
    fake.chmod(0o700)
    result = call_codex({"codex_bin": str(fake), "model": "gpt-5.6-sol", "request_dir": str(tmp_path/'request')}, {"evidence": {}})
    assert result["status"] == "failed" and result["retryable"] is False


def test_preflight_rejects_unsupported_cli_config_without_prompt(monkeypatch):
    import subprocess
    from cs2_coach.codex_cli import preflight_codex
    runner = Mock(return_value=subprocess.CompletedProcess([], 1, '', 'Error loading config.toml'))
    monkeypatch.setattr('cs2_coach.codex_cli.subprocess.run', runner)
    with pytest.raises(RuntimeError, match='未发送模型请求'):
        preflight_codex({'model': 'gpt-5.6-sol'})
    assert runner.call_count == 1 and runner.call_args.kwargs['input'] == ''


def test_preflight_requires_chatgpt_login(monkeypatch):
    import subprocess
    from cs2_coach.codex_cli import preflight_codex
    runner = Mock(side_effect=[subprocess.CompletedProcess([], 1, '', 'No prompt provided via stdin.\n'),
                               subprocess.CompletedProcess([], 0, '', 'Logged in using API key')])
    monkeypatch.setattr('cs2_coach.codex_cli.subprocess.run', runner)
    with pytest.raises(RuntimeError, match='登录 ChatGPT'):
        preflight_codex({'model': 'gpt-5.6-sol'})


def test_codex_timeout_is_unknown_and_never_retried(tmp_path):
    fake = tmp_path / 'codex'
    fake.write_text(f'#!{sys.executable}\nimport sys,time\nsys.stdin.read()\ntime.sleep(30)\n')
    fake.chmod(0o700)
    result = call_codex({'codex_bin': str(fake), 'model': 'gpt-5.6-sol',
                         'request_dir': str(tmp_path/'request'), 'timeout': .1}, {'evidence': {}})
    assert result['error_code'] == 'interrupted_unknown' and result['retryable'] is False


def test_restore_refuses_to_clobber_later_updates(tmp_path):
    service, job = fixture_match(tmp_path)
    trial(tmp_path, job, publish=True, caller=success, quota_reader=quota)
    current = read(service.job_path(job['id']))
    current['analysis_id'] = 'later-analysis'
    atomic_json(service.job_path(job['id']), current)
    with pytest.raises(ValueError, match='拒绝覆盖'):
        restore_experiment(tmp_path, service.data, 'trial')
    assert read(service.job_path(job['id'])) == current
