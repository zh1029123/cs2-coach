"""Production provider routing, durable attempts and the process-wide request budget."""

from concurrent.futures import ThreadPoolExecutor
import fcntl
from importlib.metadata import version
import json
import multiprocessing
from pathlib import Path
import shutil
import sys
import threading
import time
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest

from cs2_coach import crossmatch
from cs2_coach.analysis import POLICY
from cs2_coach.ai_runtime import configuration, report_configuration, request_slot
from cs2_coach.codex_cli import call_codex, cli_environment, parse_events, failure_reason
from cs2_coach.features import FEATURE_POLICY
from cs2_coach.inputs import sha256
from cs2_coach.reporting import run_report
from cs2_coach.service import Service, atomic_json, read
from cs2_coach.web import create_app
from tests.test_coach_web import fixture_job, report
from tests.test_crossmatch import row, good_report


def clone_parse(job, digest):
    original = Path(job["parsed"])
    run = original.parent.parent / digest / original.name
    shutil.copytree(original, run)
    manifest = read(run / "manifest.json")
    manifest["source"] = {**manifest.get("source", {}), "demo_sha256": digest}
    atomic_json(run / "manifest.json", manifest)
    inputs = read(run / "ai_input.json")
    inputs["source_demo_sha256"] = digest
    atomic_json(run / "ai_input.json", inputs)
    return run


def test_analysis_effort_can_change_without_changing_started_reports(tmp_path, monkeypatch):
    monkeypatch.delenv("COACH_CODEX_REASONING_EFFORT", raising=False)
    (tmp_path / ".env").write_text("COACH_ANALYSIS_PROVIDER=codex\nCOACH_CODEX_REASONING_EFFORT=low\n")
    config = configuration(tmp_path)
    assert config["model"] == "gpt-6.1-sol" and config["reasoning_effort"] == "low"
    destination = tmp_path / "report" / "result.json"
    atomic_json(destination, {"provider": "codex", "model_requested": "gpt-6.1-sol",
                              "reasoning_effort": "high"})
    assert report_configuration(tmp_path, config, destination)["reasoning_effort"] == "high"


def test_production_codex_without_deepseek_key_preserves_roster_and_journals(tmp_path, monkeypatch):
    _, job = fixture_job(tmp_path)
    (tmp_path / ".env").write_text("COACH_ANALYSIS_PROVIDER=codex\nCS2_COACH_REPORT_CONCURRENCY=3\n")
    players_path = Path(job["parsed"]) / "players.json"
    players = read(players_path)
    players[-1]["tracked"] = False
    atomic_json(players_path, players)
    preflight = Mock()
    monkeypatch.setattr("cs2_coach.service.preflight_codex", preflight)
    caller = Mock(return_value={"status": "complete", "report": report()})
    monkeypatch.setattr("cs2_coach.service.call_codex", caller)
    deepseek = Mock(side_effect=AssertionError("unexpected provider"))
    monkeypatch.setattr("cs2_coach.service.call_deepseek", deepseek)
    service = Service(tmp_path)
    service.process(job)
    assert service.concurrency == 3 and caller.call_count == 4
    assert preflight.call_count == 1 and not deepseek.called
    assert job["status"] == "complete" and job["players"][-1]["status"] == "teammate"
    for player in job["players"][:-1]:
        result = read(service.report_path(job, player["steamid"]))
        assert result["provider"] == "codex" and result["billing"] == "chatgpt_quota"
        assert result["model_requested"] == "gpt-6.1-sol" and result["reasoning_effort"] == "high"
        assert result["attempt_count"] == 1 and result["unknown_cost_requests"] == 0
    service.process(job)
    assert caller.call_count == 4  # A refresh/restart cannot recharge complete reports.


def test_failed_codex_preflight_waits_without_api_fallback_or_attempt(tmp_path, monkeypatch):
    _, job = fixture_job(tmp_path)
    (tmp_path / ".env").write_text("COACH_ANALYSIS_PROVIDER=codex\nDEEPSEEK_API_KEY=placeholder\n")
    monkeypatch.setattr("cs2_coach.service.preflight_codex", Mock(side_effect=RuntimeError("login missing")))
    codex, deepseek = Mock(), Mock()
    monkeypatch.setattr("cs2_coach.service.call_codex", codex)
    monkeypatch.setattr("cs2_coach.service.call_deepseek", deepseek)
    service = Service(tmp_path)
    service.process(job)
    assert job["status"] == "awaiting_configuration"
    assert not list(service.data.rglob("attempts/[0-9].json"))
    assert not codex.called and not deepseek.called


def test_codex_status_is_read_only_and_does_not_expose_login_paths(tmp_path, monkeypatch):
    home = tmp_path / "login"
    home.mkdir()
    (home / "auth.json").write_text("{}")
    (tmp_path / ".env").write_text(f"COACH_ANALYSIS_PROVIDER=codex\nCOACH_CODEX_BIN={sys.executable}\n"
                                   f"COACH_CODEX_HOME={home}\nCS2_COACH_REPORT_CONCURRENCY=3\n")
    preflight = Mock(side_effect=AssertionError("GET must not run CLI"))
    monkeypatch.setattr("cs2_coach.service.preflight_codex", preflight)
    with TestClient(create_app(tmp_path, worker=False)) as client:
        status = client.get("/api/status").json()
    assert status["provider"] == "codex" and status["api_configured"] is True
    assert status["report_concurrency"] == 3
    assert str(home) not in json.dumps(status) and not preflight.called
    env = cli_environment({"codex_bin": sys.executable, "codex_home": str(home)})
    assert env["CODEX_HOME"] == str(home)
    assert env["PATH"].split(":")[0] == str(Path(sys.executable).parent)


def test_started_report_keeps_original_provider_after_switch(tmp_path):
    destination = tmp_path / "report/result.json"
    atomic_json(destination.parent / "attempts/1.json", {"status": "failed", "model_requested": "deepseek-flash"})
    selected = configuration(tmp_path, "codex")
    pinned = report_configuration(tmp_path, selected, destination)
    assert pinned["provider"] == "deepseek" and pinned["model"] == "deepseek-flash"
    assert pinned["request_slots_dir"] == selected["request_slots_dir"]
    atomic_json(destination.parent / "attempts/1.json", {"status": "failed", "provider": "codex",
                "model_requested": "original-model", "reasoning_effort": "high"})
    assert report_configuration(tmp_path, configuration(tmp_path, "deepseek"), destination)["model"] == "original-model"


def test_worker_cross_window_routes_to_codex_and_reuses_completed_result(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("COACH_ANALYSIS_PROVIDER=codex\n")
    service = Service(tmp_path)
    monkeypatch.setattr("cs2_coach.service.preflight_codex", Mock())
    rows = [row(n) for n in range(1, 11)]
    pairs = [({"id": entry["match_id"]}, entry) for entry in rows]
    monkeypatch.setattr("cs2_coach.blocks.collect_pairs", lambda *_, **__: pairs)
    caller = Mock(return_value={"status": "complete", "report": good_report()})
    monkeypatch.setattr("cs2_coach.service.call_codex", caller)
    service.generate_cross_report("me", service.analysis_configuration())
    assert caller.call_count == 1 and caller.call_args.args[0]["report_kind"] == "crossmatch"
    destination = next((service.data / "reports/me/cross").glob("*/result.json"))
    assert read(destination)["billing"] == "chatgpt_quota"
    service.generate_cross_report("me", service.analysis_configuration())
    assert caller.call_count == 1


def test_codex_cross_request_uses_cross_schema_prompt_and_decoder(tmp_path):
    response = good_report()
    response["improved"] = []
    fake = tmp_path / "codex"
    fake.write_text(f'''#!{sys.executable}
import json,sys
from pathlib import Path
prompt=sys.stdin.read()
assert '十' in prompt
schema=json.loads(Path(sys.argv[sys.argv.index('--output-schema')+1]).read_text())
assert 'repeated' in schema['properties'] and 'strengths' not in schema['properties']
Path(sys.argv[sys.argv.index('--output-last-message')+1]).write_text({json.dumps(json.dumps(response))})
print(json.dumps({{'type':'turn.completed','usage':{{'input_tokens':42,'output_tokens':12}}}}))
''')
    fake.chmod(0o700)
    evidence = {"cross_match_1": {"data": {"match_id": "one"}}, "cross_match_2": {"data": {"match_id": "two"}}}
    result = call_codex({"codex_bin": str(fake), "model": "gpt-6.1-sol", "report_kind": "crossmatch",
                         "request_dir": str(tmp_path / "request")}, {"evidence": evidence})
    assert result["status"] == "complete" and result["report"]["next_window"]


def test_separate_runs_share_a_request_limit(tmp_path):
    active = peak = 0
    lock = threading.Lock()
    release = threading.Event()
    config = {"provider": "codex", "request_slots_dir": str(tmp_path / "slots"), "max_concurrency": 2}

    def caller(*_):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        release.wait(5)
        with lock:
            active -= 1
        return {"status": "complete"}

    with ThreadPoolExecutor(max_workers=6) as pool:
        tasks = [pool.submit(run_report, tmp_path / str(n) / "result.json", {"evidence": {}}, {},
                             dict(config), caller, atomic_json) for n in range(6)]
        deadline = time.monotonic() + 5
        while peak < 2 and time.monotonic() < deadline:
            time.sleep(.01)
        assert peak == 2
        assert len(list(tmp_path.glob("*/attempts/1.json"))) == 2
        release.set()
        assert all(task.result(timeout=5)["status"] == "complete" for task in tasks)
    assert peak == 2 and len(list(tmp_path.glob("*/attempts/1.json"))) == 6


def hold_slot(path, ready, release):
    with Path(path).open("a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        ready.set()
        release.wait(10)


def test_stop_while_another_process_owns_slot_does_not_record_request(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    ready, release = ctx.Event(), ctx.Event()
    slots = tmp_path / "slots"
    slots.mkdir()
    owner = ctx.Process(target=hold_slot, args=(str(slots / "0.lock"), ready, release))
    owner.start()
    try:
        assert ready.wait(5)
        stop = threading.Event()
        caller = Mock(return_value={"status": "complete"})
        destination = tmp_path / "report/result.json"
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(run_report, destination, {"evidence": {}}, {},
                                 {"request_slots_dir": str(slots), "max_concurrency": 1}, caller, atomic_json, stop)
            time.sleep(.2)
            assert not list(destination.parent.glob("attempts/*.json"))
            stop.set()
            assert future.result(timeout=5)["status"] == "queued"
        assert not caller.called
    finally:
        release.set()
        owner.join(5)
        if owner.is_alive():
            owner.terminate()
            owner.join()
    assert (slots / "0.lock").exists()


def test_manual_unknown_retry_grants_exactly_one_request(tmp_path):
    destination = tmp_path / "result.json"
    config = {"provider": "codex"}
    unknown = Mock(return_value={"status": "failed", "retryable": False, "error_code": "interrupted_unknown"})
    run_report(destination, {"evidence": {}}, {}, config, unknown, atomic_json)
    run_report(destination, {"evidence": {}}, {}, config, unknown, atomic_json)
    assert unknown.call_count == 1
    atomic_json(tmp_path / "manual_retry.json", {"count": 1})
    invalid = Mock(return_value={"status": "failed", "error_code": "invalid_schema"})
    result = run_report(destination, {"evidence": {}}, {}, config, invalid, atomic_json)
    assert result["attempt_count"] == 2 and invalid.call_count == 1
    run_report(destination, {"evidence": {}}, {}, config, invalid, atomic_json)
    assert invalid.call_count == 1  # The manually granted call did not restart automatic retries.
    atomic_json(tmp_path / "manual_retry.json", {"count": 2})
    success = Mock(return_value={"status": "complete"})
    assert run_report(destination, {"evidence": {}}, {}, config, success, atomic_json)["attempt_count"] == 3
    assert success.call_count == 1


def test_interrupted_request_requires_a_new_manual_grant(tmp_path):
    atomic_json(tmp_path / "attempts/1.json", {"status": "requesting", "billing": "chatgpt_quota"})
    caller = Mock(return_value={"status": "complete"})
    destination = tmp_path / "result.json"
    result = run_report(destination, {"evidence": {}}, {}, {"provider": "codex"}, caller, atomic_json)
    assert result["error_code"] == "interrupted_unknown" and not caller.called
    atomic_json(tmp_path / "manual_retry.json", {"count": 1})
    assert run_report(destination, {"evidence": {}}, {}, {"provider": "codex"}, caller, atomic_json)["status"] == "complete"
    assert caller.call_count == 1 and read(tmp_path / "attempts/1.json")["status"] == "requesting"


def test_worker_recovery_publishes_interrupted_request_costs_without_resending(tmp_path):
    caller = Mock(side_effect=AssertionError("unexpected model request"))
    original, job = fixture_job(tmp_path, caller)
    parsed = Path(job["parsed"])
    players = read(parsed / "players.json")[:2]
    job.update(status="analyzing", match=read(parsed / "match.json"),
               players=[{**player, "status": "analyzing"} for player in players])
    atomic_json(original.job_path(job["id"]), job)
    for index, player in enumerate(players, 1):
        result = original.report_path(job, player["steamid"])
        if index == 2:
            price = {"currency": "USD", "input": 0.01, "output": 0.02, "total": 0.03}
            priced = {"status": "failed", "error_code": "invalid_schema", "cost_estimate": price}
            atomic_json(result.parent / "attempts/1.json", priced)
            atomic_json(result, {**priced, "attempt_count": 1, "unknown_cost_requests": 0})
        attempt = result.parent / "attempts" / f"{index}.json"
        atomic_json(attempt, {"status": "requesting", "provider": "openai", "billing": "api_usage",
                              "attempt": index, "steamid": player["steamid"], "match_id": job["id"],
                              "parsed_run": parsed.name})
    journal = {path: path.read_bytes() for path in original.data.rglob("attempts/[0-9].json")}

    worker = Service(tmp_path, caller=caller)
    worker.acquire()
    try:
        recovered = read(worker.job_path(job["id"]))
        assert [player["status"] for player in recovered["players"]] == ["failed", "failed"]
        costs = worker.public_job(recovered)["cost_estimate"]
        assert costs["unknown_requests"] == 2 and costs["usd_total"] == 0.03
        for index, player in enumerate(recovered["players"], 1):
            result = read(worker.report_path(job, player["steamid"]))
            assert result["error_code"] == "interrupted_unknown"
            assert result["attempt_count"] == index and result["unknown_cost_requests"] == 1
        worker.tick(prepare=False)
        assert {path: path.read_bytes() for path in worker.data.rglob("attempts/[0-9].json")} == journal
        caller.assert_not_called()
    finally:
        worker.release()


@pytest.mark.parametrize("status", ["complete", "failed", "requesting"])
def test_worker_restores_damaged_result_from_its_attempt(tmp_path, status):
    caller = Mock(side_effect=AssertionError("unexpected model request"))
    service, job = fixture_job(tmp_path, caller)
    parsed = Path(job["parsed"])
    sid = "76561198000000001"
    job.update(status="analyzing", match=read(parsed / "match.json"),
               players=[{"steamid": sid, "name": "P0", "status": "analyzing"}])
    atomic_json(service.job_path(job["id"]), job)
    result = service.report_path(job, sid)
    attempt = result.parent / "attempts/1.json"
    outcome = {"status": status, "attempt": 1, "steamid": sid, "match_id": job["id"],
               "parsed_run": parsed.name, "billing": "api_usage"}
    if status == "complete":
        outcome["report"] = report()
    elif status == "failed":
        outcome.update(error_code="invalid_schema", error="报告格式不完整", retryable=True)
    atomic_json(attempt, outcome)
    damaged = b'{"status":'
    result.write_bytes(damaged)
    original_attempt = attempt.read_bytes()

    service.acquire()
    try:
        saved = read(result)
        expected = "complete" if status == "complete" else "failed"
        assert saved["status"] == expected and saved["attempt_count"] == 1
        if status == "complete":
            assert saved["report"] == outcome["report"]
        elif status == "requesting":
            assert saved["error_code"] == "interrupted_unknown" and saved["unknown_cost_requests"] == 1
        else:
            assert saved["error_code"] == "invalid_schema"
        archived = service.root / "quarantine" / "reports" / result.parent.relative_to(service.data / "reports")
        assert [path.read_bytes() for path in archived.glob("*.json")] == [damaged]
    finally:
        service.release()

    # Simulate another interruption after restoring the report but before saving the job state.
    atomic_json(service.job_path(job["id"]), job)
    service.acquire()
    try:
        service.tick(prepare=False)
        assert read(service.job_path(job["id"]))["players"][0]["status"] == expected
        assert read(result) == saved
        assert attempt.read_bytes() == original_attempt
        assert list(attempt.parent.glob("*.json")) == [attempt]
        caller.assert_not_called()
    finally:
        service.release()


def test_worker_keeps_published_success_even_if_attempt_read_would_fail(tmp_path):
    service, job = fixture_job(tmp_path)
    sid = "76561198000000001"
    job.update(status="analyzing", players=[{"steamid": sid, "name": "P0", "status": "analyzing"}])
    atomic_json(service.job_path(job["id"]), job)
    result = service.report_path(job, sid)
    atomic_json(result, {"status": "complete", "report": report()})
    before = result.read_bytes()
    attempts = result.parent / "attempts"
    attempts.mkdir()
    (attempts / "1.json").write_bytes(b'{"status":')

    service.acquire()
    try:
        assert read(service.job_path(job["id"]))["players"][0]["status"] == "complete"
        assert result.read_bytes() == before
        service.caller.assert_not_called()
    finally:
        service.release()


def test_failure_diagnostics_only_keep_categories():
    events = json.dumps({"type": "turn.failed", "error": {"message": "stream disconnected: private-upstream-detail"}})
    parsed = parse_events(events)
    assert parsed["failure_reasons"] == ["transport"]
    assert "private-upstream-detail" not in json.dumps(parsed)
    assert failure_reason("usage limit reached") == "quota_or_rate_limit"
    assert failure_reason("refresh token failed") == "authentication"


def test_shutdown_does_not_launch_cross_reports(tmp_path, monkeypatch):
    service = Service(tmp_path)
    stop = threading.Event()
    stop.set()
    caller = Mock(side_effect=AssertionError("unexpected model request"))
    monkeypatch.setattr("cs2_coach.service.call_codex", caller)
    preflight = Mock(side_effect=AssertionError("unnecessary CLI startup"))
    monkeypatch.setattr("cs2_coach.service.preflight_codex", preflight)
    service.generate_cross_reports({"parsed": "unused"}, stop)
    assert not caller.called and not preflight.called


def test_shutdown_keeps_unstarted_cross_work_for_the_next_worker(tmp_path, monkeypatch):
    service, job = fixture_job(tmp_path)
    job["status"] = "complete"
    stop = threading.Event()
    stop.set()
    monkeypatch.setattr(service, "freeze_slump", Mock())
    monkeypatch.setattr(service, "freeze_blocks", Mock())
    service.freeze_conclusions(job)
    assert read(service.job_path(job["id"]))["cross_analysis_pending"] is True
    generator = Mock(return_value=True)
    monkeypatch.setattr(service, "generate_cross_reports", generator)
    service.tick(stop)
    assert not generator.called
    stop.clear()
    service.tick(stop)
    assert generator.call_args.args[0]["status"] == "complete"
    assert "cross_analysis_pending" not in read(service.job_path(job["id"]))


def test_worker_runs_single_match_first_and_yields_cross_work_to_new_job(tmp_path, monkeypatch):
    service, old = fixture_job(tmp_path)
    old.update(status="complete", cross_analysis_pending=True, match=read(Path(old["parsed"]) / "match.json"))
    recent = {**old, "id": "b" * 64, "status": "queued"}
    incoming = {**old, "id": "c" * 64, "status": "queued"}
    atomic_json(service.job_path(old["id"]), old)
    atomic_json(service.job_path(recent["id"]), recent)
    order = []

    def foreground(job, stop, *, report_pool):
        order.append(job["id"])
        job.update(status="complete", cross_analysis_pending=False)
        atomic_json(service.job_path(job["id"]), job)

    def cross(job, stop, *, should_yield, report_pool):
        order.append(job["id"])
        assert not should_yield()
        atomic_json(service.job_path(incoming["id"]), incoming)
        assert should_yield()
        return False

    monkeypatch.setattr(service, "process_job", foreground)
    monkeypatch.setattr(service, "generate_cross_reports", cross)
    service.tick()
    assert order == [recent["id"], old["id"], incoming["id"]]
    assert read(service.job_path(old["id"]))["cross_analysis_pending"]
    monkeypatch.setattr(service, "generate_cross_reports", Mock(return_value=True))
    service.tick()
    assert order[-1] == incoming["id"]
    assert not read(service.job_path(old["id"])).get("cross_analysis_pending")


def test_worker_fills_shared_slots_across_matches_while_first_match_is_still_running(tmp_path, monkeypatch):
    monkeypatch.setenv("CS2_COACH_REPORT_CONCURRENCY", "8")
    first_started, slots_filled, release = threading.Event(), threading.Event(), threading.Event()
    lock = threading.Lock()
    active, peak = 0, 0
    seen = set()

    def caller(config, payload):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
            seen.add(Path(config["request_dir"]).parents[4].name)
            first_started.set()
            if active == 8:
                slots_filled.set()
        try:
            assert release.wait(10)
            return {"status": "complete", "report": report()}
        finally:
            with lock:
                active -= 1

    service, first = fixture_job(tmp_path, caller)
    first["match"] = read(Path(first["parsed"]) / "match.json")
    next_digest = "b" * 64
    second = {**first, "id": next_digest, "parsed": str(clone_parse(first, next_digest))}
    atomic_json(service.job_path(first["id"]), first)

    with ThreadPoolExecutor(max_workers=1) as executor:
        tick = executor.submit(service.tick, prepare=False)
        try:
            assert first_started.wait(5)
            atomic_json(service.job_path(second["id"]), second)
            assert slots_filled.wait(5)
            with lock:
                assert seen == {first["id"], second["id"]}
        finally:
            release.set()
        tick.result(timeout=10)

    assert peak == 8
    for job in (first, second):
        saved = read(service.job_path(job["id"]))
        assert saved["status"] == "complete"
        assert [player["attempt_count"] for player in saved["players"]] == [1] * 5


def test_worker_runs_cross_reports_concurrently_and_starts_new_match_in_free_slot(tmp_path, monkeypatch):
    monkeypatch.setenv("CS2_COACH_REPORT_CONCURRENCY", "3")
    cross_started, foreground_started, release = threading.Event(), threading.Event(), threading.Event()
    lock = threading.Lock()
    active_cross = 0

    def caller(config, payload):
        foreground_started.set()
        return {"status": "complete", "report": report()}

    service, settled = fixture_job(tmp_path, caller)
    settled["match"] = read(Path(settled["parsed"]) / "match.json")
    next_digest = "b" * 64
    new = {**settled, "id": next_digest, "parsed": str(clone_parse(settled, next_digest))}
    settled.update(status="complete", cross_analysis_pending=True, players=[
        {"steamid": f"7656119800000000{i}", "status": "complete"} for i in (1, 2)
    ])
    atomic_json(service.job_path(settled["id"]), settled)

    def cross(identity, config, *, stop, should_yield, trigger_match_id):
        nonlocal active_cross
        with request_slot(config, stop) as acquired:
            assert acquired
            with lock:
                active_cross += 1
                if active_cross == 2:
                    cross_started.set()
            assert release.wait(10)

    monkeypatch.setattr(service, "generate_cross_report", cross)
    with ThreadPoolExecutor(max_workers=1) as executor:
        tick = executor.submit(service.tick, prepare=False)
        try:
            assert cross_started.wait(5)
            atomic_json(service.job_path(new["id"]), new)
            assert foreground_started.wait(5)
        finally:
            release.set()
        tick.result(timeout=10)

    assert read(service.job_path(new["id"]))["status"] == "complete"


def test_cross_pass_keeps_pending_work_after_a_transient_foreground_arrival(tmp_path, monkeypatch):
    service, job = fixture_job(tmp_path)
    ids = ["76561198000000001", "76561198000000002"]
    job["players"] = [{"steamid": identity, "status": "complete"} for identity in ids]
    entered = threading.Barrier(2)
    foreground = threading.Event()
    yielded = threading.Event()

    def cross(identity, config, *, stop, should_yield, trigger_match_id):
        entered.wait(5)
        if identity == ids[0]:
            foreground.set()
            assert should_yield()
            foreground.clear()
            yielded.set()
        else:
            assert yielded.wait(5)

    monkeypatch.setattr(service, "generate_cross_report", cross)
    with ThreadPoolExecutor(max_workers=2) as reports:
        assert not service.generate_cross_reports(job, should_yield=foreground.is_set, report_pool=reports)
    assert yielded.is_set() and not foreground.is_set()


def test_worker_parses_new_upload_during_a_running_report(tmp_path, monkeypatch):
    started, release, stop = threading.Event(), threading.Event(), threading.Event()

    def caller(config, payload):
        started.set()
        assert release.wait(5)
        return {"status": "failed", "retryable": False}

    service, old = fixture_job(tmp_path, caller)
    service.quiet_seconds = 0
    monkeypatch.setattr(stop, "wait", lambda seconds: threading.Event.wait(stop, min(seconds, 0.02)))
    monkeypatch.setattr("cs2_coach.service.refresh_one_avatar", Mock())
    monkeypatch.setattr("cs2_coach.service.refresh_one_cosmetics", Mock())
    upload = service.data / "demos" / "new.dem"
    sample = b"PBDEMS2\0synthetic demo"
    sample_path = tmp_path / "fixture.dem"
    sample_path.write_bytes(sample)
    digest = sha256(sample_path)
    parsed = Path(old["parsed"]).parent.parent / digest / "run"
    players = read(Path(old["parsed"]) / "players.json")
    known = [p["steamid"] for p in players]
    atomic_json(service.data / "roster.json", {"known_steamids": known, "players": players})

    def parse(*args, **kwargs):
        assert clone_parse(old, digest) == parsed
        base = [{**p, "tracked": True} for p in players]
        atomic_json(parsed / "players.json", base)
        roster = parsed / "roster.json"
        atomic_json(roster, {"source_demo_sha256": digest, "known_steamids": known, "players": base})
        manifest = read(parsed / "manifest.json")
        manifest.update(roster_policy="known_roster_v3", policy=POLICY, feature_policy=FEATURE_POLICY,
                        versions={"demoparser2": version("demoparser2")},
                        reference_sha256=None, roster_sha256=sha256(roster))
        atomic_json(parsed / "manifest.json", manifest)
        return {"output": str(parsed)}

    parser = Mock(side_effect=parse)
    monkeypatch.setattr("cs2_coach.service.run", parser)

    with ThreadPoolExecutor(max_workers=1) as executor:
        worker = executor.submit(service.loop, stop)
        try:
            assert started.wait(5)
            upload.write_bytes(sample)
            path = service.job_path(digest)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if path.exists() and read(path).get("parsed"):
                    break
                stop.wait(0.02)
            new = read(path)
            assert new["parsed"] == str(parsed) and new["status"] == "queued"
            assert new["match"]["map_name"] == "de_nuke"
            assert all(p["status"] == "queued" for p in new["players"])
            assert read(service.job_path(old["id"]))["status"] == "analyzing"
            parser.assert_called_once()
        finally:
            stop.set()
            release.set()
        worker.result(timeout=5)
