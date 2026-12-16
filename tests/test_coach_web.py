import json
from pathlib import Path
from unittest.mock import Mock

from fastapi.testclient import TestClient
import httpx
import pytest

from cs2_coach.coach import call_deepseek, estimate_cost, validate_report
from cs2_coach.reporting import attempt_paths
from cs2_coach.scores import team_totals
from cs2_coach.service import Service, atomic_json, read
from cs2_coach.web import create_app


def report():
    finding = {"category": "aim", "title": "保持", "detail": "本场有贡献", "evidence_ids": ["metric"], "confidence": "supported"}
    return {"summary": "本场值得复查。", "strengths": [finding], "improvements": [finding],
            "cases": [{"title": "案例", "observation": "观察", "suggestion": "建议", "evidence_id": "r1"}] * 2,
            "training": [{"title": "练习", "exercise": "练习方法", "next_match_check": "观察点", "evidence_ids": ["metric"]}],
            "limitations": ["单场样本"]}


def fixture_job(tmp_path, caller=None):
    service = Service(tmp_path, caller=caller or Mock())
    digest = "a" * 64
    parsed = service.data / "parsed" / digest / "run"
    atomic_json(parsed / "manifest.json", {"status": "complete", "validation_status": "no_unexplained_differences"})
    players = [{"steamid": str(76561198000000001+i), "name": f"P{i}", "status": "present", "k": 1, "d": 1, "a": 1, "adr": 100,
                "post_round_damage": 0, "team_damage": 0} for i in range(5)]
    atomic_json(parsed / "players.json", players)
    atomic_json(parsed / "match.json", {"map_name": "de_nuke", "round_count": 1, "teams": []})
    ratio = {"numerator": 1, "denominator": 1, "value": 1.0}
    features = [{"steamid": p["steamid"], **{k: ratio for k in ("headshot_rate", "accuracy", "trade_kill_rate", "traded_death_rate", "clutch_success_rate", "kast", "survival_rate", "opening_duel_win_rate")},
                 "rifle_first_shot_movement": {"moving_start_low_speed_rate": ratio}, "utility": {}, "evidence": {}} for p in players]
    atomic_json(parsed / "coaching_features.json", {"players": features, "policy": {}})
    atomic_json(parsed / "ai_input.json", {"base_players": players, "features": {"players": features, "policy": {}, "coverage": {}},
                "player_rounds": [{"steamid": p["steamid"], "round": 1} for p in players], "match": {}, "analysis_guidance": []})
    atomic_json(service.data / "roster.json", {"players": players})
    job = {"id": digest, "filename": "sample.dem", "imported_at": "2026-09-13T00:00:00Z", "analysis_id": "one", "status": "queued", "players": [], "parsed": str(parsed)}
    atomic_json(service.job_path(digest), job)
    (tmp_path / ".env").write_text("COACH_ANALYSIS_PROVIDER=deepseek\nDEEPSEEK_API_KEY=test-placeholder-not-a-real-key\nDEEPSEEK_MODEL=deepseek-flash\n")
    return service, job


def test_playstyle_evidence_reaches_both_providers_without_rewriting_history(tmp_path):
    from cs2_coach.coach import evidence_input
    from cs2_coach.codex_cli import prompt_text
    from cs2_coach.engagement_roles import SIDECAR, POLICY
    from cs2_coach.spatial_roles import SIDECAR as SPATIAL, POLICY as SPATIAL_POLICY

    _, job = fixture_job(tmp_path)
    parsed = Path(job['parsed'])
    source = read(parsed / 'ai_input.json')
    source['source_demo_sha256'] = job['id']
    sid = source['base_players'][0]['steamid']
    source['base_players'][0]['rounds_played'] = 20
    source['features']['players'][0]['utility'] = {'throws': {'flashbang': 4, 'decoy': 8}}
    source['features']['players'][0]['multikill_rounds'] = {'2': 3, '3': 1}
    atomic_json(parsed / 'ai_input.json', source)
    metric = {'numerator': 2, 'denominator': 8, 'value': .25,
              'evidence': [{'round': n, 'tick': n * 100, 'matched': n < 3} for n in range(1, 9)]}
    for filename, policy, keys in [(SIDECAR, POLICY, list(POLICY['definitions'])),
                                    (SPATIAL, SPATIAL_POLICY, ['lurk_time', 'lurk_kills'])]:
        atomic_json(parsed / filename, {'source_demo_sha256': job['id'], 'parsed_run': parsed.name,
                    'policy': policy, 'players': {sid: dict.fromkeys(keys, metric),
                    'outsider': {'secret': 'DO_NOT_INCLUDE'}}})
    before = {p: p.read_bytes() for p in parsed.glob('*.json')}
    payload = evidence_input(parsed, sid)
    for key in ['front_attempts', 'opening_attempts_clean', 'opening_success_clean', 'trade_attempts', 'lurk_time', 'lurk_kills']:
        ref = f'playstyle_{key}'
        assert payload['evidence'][ref]['value'] == .25
        assert payload['evidence'][ref]['definition']
        assert ref in payload['allowed_evidence_ids']
        refs = [r for r, item in payload['evidence'].items()
                if r.startswith(f'{ref}_') and item.get('round')]
        assert len(refs) == 6
        assert all(r in payload['allowed_case_evidence_ids'] for r in refs)
    assert 'metrics' not in payload['features']['playstyle']
    assert 'splits' not in payload['allowed_evidence_ids']
    assert payload['evidence']['playstyle_throws_per_round']['value'] == .2
    assert payload['evidence']['playstyle_multikill_rate']['value'] == .2
    assert payload['evidence']['playstyle_late_clutch']['value'] == 1
    prompt = prompt_text(payload)
    assert 'playstyle_front_attempts' in prompt and 'DO_NOT_INCLUDE' not in prompt
    assert '避免给人划分固定角色' in prompt
    seen = []
    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={'choices': [{'finish_reason': 'stop', 'message': {'content': '{}'}}]})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        call_deepseek({'model': 'deepseek-flash', 'api_key': 'dummy'}, payload, client)
    from cs2_coach.analysis_review import model_input
    assert json.loads(seen[0]['messages'][1]['content']) == model_input(payload)
    assert all(p.read_bytes() == content for p, content in before.items())


def test_playstyle_missing_mismatched_and_null_samples_are_not_zero(tmp_path):
    from cs2_coach.coach import evidence_input
    from cs2_coach.engagement_roles import SIDECAR, POLICY
    _, job = fixture_job(tmp_path)
    parsed = Path(job['parsed'])
    source = read(parsed / 'ai_input.json')
    source['source_demo_sha256'] = job['id']
    sid = source['base_players'][0]['steamid']
    atomic_json(parsed / 'ai_input.json', source)
    payload = evidence_input(parsed, sid)
    assert payload['features']['playstyle']['coverage'][SIDECAR] == 'missing'
    assert payload['evidence']['playstyle_throws_per_round']['value'] is None
    data = {'source_demo_sha256': 'wrong', 'parsed_run': parsed.name, 'policy': POLICY,
            'players': {sid: {'trade_attempts': {'numerator': 0, 'denominator': 0, 'value': None}}}}
    for digest, run in [('wrong', parsed.name), (job['id'], 'wrong')]:
        data.update(source_demo_sha256=digest, parsed_run=run)
        atomic_json(parsed / SIDECAR, data)
        payload = evidence_input(parsed, sid)
        assert payload['features']['playstyle']['coverage'][SIDECAR] == 'source_mismatch'
        assert 'playstyle_trade_attempts' not in payload['evidence']
    data.update(source_demo_sha256=job['id'], parsed_run=parsed.name)
    atomic_json(parsed / SIDECAR, data)
    assert evidence_input(parsed, sid)['evidence']['playstyle_trade_attempts']['value'] is None


def test_report_requires_real_evidence_and_rounds():
    valid = report()
    assert validate_report(valid, {"metric": {}, "r1": {"round": 1}})
    with pytest.raises(ValueError): validate_report(valid, {"metric": {}, "r1": {}})
    with pytest.raises(ValueError): validate_report(valid, {"r1": {"round": 1}})


def test_round_evidence_uses_readable_labels(tmp_path):
    """逐回合证据必须给玩家看得懂的词，不能把内部字段名当标签展示。"""
    from cs2_coach.coach import ROUND_EVIDENCE_LABELS, evidence_input

    _, job = fixture_job(tmp_path)
    parsed = Path(job['parsed'])
    source = read(parsed / 'ai_input.json')
    sid = source['base_players'][0]['steamid']
    row = next(p for p in source['features']['players'] if p['steamid'] == sid)
    row['evidence'] = {'trades': [{'round': 3, 'delay_seconds': 1.2}],
                       'traded_deaths': [{'round': 5, 'delay_seconds': 0.8}]}
    atomic_json(parsed / 'ai_input.json', source)
    evidence = evidence_input(parsed, sid)['evidence']
    assert evidence['trades_0']['label'] == ROUND_EVIDENCE_LABELS['trades']
    assert evidence['traded_deaths_0']['label'] == ROUND_EVIDENCE_LABELS['traded_deaths']
    assert 'trades' not in json.dumps([e['label'] for e in evidence.values()])


def test_parse_cache_rejects_old_parser_and_old_scoring_policy(tmp_path):
    from importlib.metadata import version
    from cs2_coach.analysis import POLICY
    from cs2_coach.features import FEATURE_POLICY
    from cs2_coach.inputs import sha256

    service, job = fixture_job(tmp_path)
    path = Path(job["parsed"]) / "manifest.json"
    parsed = path.parent
    players = read(parsed / "players.json")
    for player in players:
        player["tracked"] = True
    atomic_json(parsed / "players.json", players)
    roster = {"known_steamids": [p["steamid"] for p in players], "players": players, "source_demo_sha256": job["id"]}
    atomic_json(parsed / "roster.json", roster)
    atomic_json(service.data / "roster.json", roster)
    manifest = {"roster_policy": "known_roster_v3", "status": "complete", "source": {"demo_sha256": job["id"]},
                "validation_status": "no_unexplained_differences", "feature_policy": FEATURE_POLICY,
                "reference_sha256": None, "roster_sha256": sha256(parsed / "roster.json"),
                "versions": {"demoparser2": "0.42.0"}, "policy": POLICY}
    atomic_json(path, manifest)
    assert service.cached(job["id"]) is None
    manifest["versions"]["demoparser2"] = version("demoparser2")
    atomic_json(path, manifest)
    assert service.cached(job["id"]) == Path(job["parsed"])
    manifest["policy"] = {"version": "old"}
    atomic_json(path, manifest)
    assert service.cached(job["id"]) is None


def test_deepseek_request_no_retries_and_no_reasoning_saved():
    seen=[]
    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "test", "model": "deepseek-flash", "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(report()), "reasoning_content": "PRIVATE REASONING"}}],
                                        "usage": {"prompt_tokens": 1000, "completion_tokens": 2000}})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = call_deepseek({"model": "deepseek-flash", "api_key": "dummy"}, {"evidence": {"metric": {}, "r1": {"round": 1}}}, client)
    assert len(seen)==1 and seen[0]["response_format"]=={"type":"json_object"}
    assert result["status"]=="complete" and "PRIVATE REASONING" not in json.dumps(result)
    assert result["cost_estimate"]["off_peak"] == .009


def test_five_players_independent_failure_and_no_duplicate_requests(tmp_path):
    import threading

    failing="76561198000000002"
    counts={}
    lock=threading.Lock()

    def caller(config, payload):
        sid=payload["base"]["steamid"]
        with lock: counts[sid]=counts.get(sid,0)+1
        if sid==failing: raise httpx.ReadTimeout("secret in exception")
        return {"status":"complete","report":report()}

    service, job=fixture_job(tmp_path,Mock(side_effect=caller))
    service.process(job)
    job=read(service.job_path(job["id"]))
    assert job["status"]=="partial_failure"
    # 读超时结果未知，不自动重发；其余人正常完成且各请求一次。
    assert counts=={**{f"7656119800000000{i}":1 for i in (1,3,4,5)},failing:1}
    service.process(job)
    assert sum(counts.values())==5
    assert "secret in exception" not in json.dumps(job)
    assert len(list((service.data / "reports").rglob("result.json")))==5


def test_critical_difference_blocks_paid_calls(tmp_path):
    caller=Mock()
    service,job=fixture_job(tmp_path,caller)
    atomic_json(Path(job["parsed"])/"manifest.json",{"validation_status":"differences"})
    service.process(job)
    assert read(service.job_path(job["id"]))["status"]=="blocked"
    caller.assert_not_called()


def test_restart_does_not_repeat_uncertain_paid_request(tmp_path):
    service,job=fixture_job(tmp_path)
    job["status"]="analyzing"
    job["players"]=[{"steamid":"76561198000000001","name":"P0","status":"analyzing"}]
    atomic_json(service.job_path(job["id"]),job)
    service.acquire()
    try:
        restored=read(service.job_path(job["id"]))
        assert restored["players"][0]["status"]=="failed"
        other=Service(tmp_path)
        with pytest.raises(RuntimeError): other.acquire()
    finally: service.release()


def test_restart_does_not_repeat_interrupted_second_attempt(tmp_path):
    service,job=fixture_job(tmp_path)
    sid="76561198000000001"
    job.update(status="analyzing",players=[{"steamid":sid,"name":"P0","status":"analyzing"}])
    destination=service.report_path(job,sid)
    atomic_json(destination,{"status":"failed","error":"old format error"})
    atomic_json(destination.parent/'attempts/1.json',{"status":"failed"})
    atomic_json(destination.parent/'attempts/2.json',{"status":"requesting"})
    atomic_json(service.job_path(job['id']),job)
    service.acquire()
    try:
        recovered=read(service.job_path(job['id']))
        assert recovered['players'][0]['status']=='failed'
        assert '结果未知' in recovered['players'][0]['error']
        service.process(recovered)
        service.caller.assert_not_called()
    finally:
        service.release()


def test_web_routes_are_readonly_and_hide_private_paths(tmp_path):
    service,job=fixture_job(tmp_path, Mock(return_value={"status":"complete","report":report(),"usage":{},"raw_content":"PRIVATE"}))
    service.process(job)
    with TestClient(create_app(tmp_path, worker=False, service=service)) as client:
        for route in ("/", "/static/app.js", "/static/app.css", "/api/status", "/api/matches", "/api/players"):
            assert client.get(route).status_code==200
        payload=client.get(f"/api/matches/{job['id']}/players/76561198000000001").json()
        text=json.dumps(payload)
        assert "test-placeholder" not in text and "PRIVATE" not in text and str(tmp_path) not in text
        assert client.get('/.env').status_code==404
        assert client.get('/data/roster.json').status_code==404
        assert client.post('/api/matches').status_code==405
        assert client.get('/api/matches/not-a-hash').status_code==404


def test_zip_and_dem_deduplicate_by_demo_hash(tmp_path):
    import zipfile
    service=Service(tmp_path)
    demo=service.data/'demos'/'test.dem'
    demo.write_bytes(b'PBDEMS2\0data')
    archive=demo.with_suffix('.zip')
    with zipfile.ZipFile(archive,'w') as z: z.writestr('test.dem',demo.read_bytes())
    a=service.ingest(demo); b=service.ingest(archive)
    assert a['match_id']==b['match_id']
    assert len(list((service.root/'matches').glob('*.json')))==1


def test_incomplete_zip_is_reported_before_a_match_is_registered(tmp_path):
    import zipfile

    service = Service(tmp_path)
    archive = service.data / "demos" / "incomplete.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as writer:
        writer.writestr("test.dem", b"PBDEMS2\0data")
    truncated = archive.read_bytes()[:40]
    archive.write_bytes(truncated)

    receipt = service.ingest(archive)

    assert receipt["status"] == "failed"
    assert "ZIP 压缩包不完整" in receipt["error"]
    assert list(service.jobs()) == []
    assert archive.read_bytes() == truncated
    assert service.ingest(archive) == receipt


def test_cost_cache_accounting():
    cost=estimate_cost({'prompt_tokens':10000,'prompt_cache_hit_tokens':8000,'prompt_cache_miss_tokens':2000,'completion_tokens':3000},'deepseek-flash')
    assert cost['off_peak']==pytest.approx(.01416)


def test_missing_player_input_does_not_block_other_players(tmp_path):
    caller = Mock(return_value={"status": "complete", "report": report()})
    service, job = fixture_job(tmp_path, caller)
    path = Path(job["parsed"]) / "ai_input.json"
    payload = read(path)
    payload["features"]["players"].pop(0)
    atomic_json(path, payload)
    service.process(job)
    assert caller.call_count == 4
    assert job["status"] == "partial_failure"
    assert job["players"][0]["status"] == "failed"
    assert len(list((service.data / "reports").rglob("result.json"))) == 5


def test_missing_key_waits_without_paid_request(tmp_path, monkeypatch):
    service, job = fixture_job(tmp_path)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "")
    service.process(job)
    assert job["status"] == "awaiting_configuration"
    service.caller.assert_not_called()


def test_parse_only_upload_keeps_data_and_skips_paid_analysis(tmp_path):
    service, job = fixture_job(tmp_path)
    job["analysis_mode"] = "parse_only"
    atomic_json(service.job_path(job["id"]), job)
    service.process(job)
    saved = read(service.job_path(job["id"]))
    assert saved["status"] == "parsed_only"
    assert [p["status"] for p in saved["players"]] == ["awaiting_analysis"] * 5
    service.caller.assert_not_called()


def test_same_job_never_runs_twice_at_once(tmp_path):
    import fcntl

    caller = Mock(return_value={"status": "complete", "report": report()})
    service, job = fixture_job(tmp_path, caller)
    other = service.job_lock(job["id"])          # 模拟另一个进程正在处理这场
    try:
        service.process(job)
        caller.assert_not_called()
    finally:
        fcntl.flock(other, fcntl.LOCK_UN)
        other.close()
    service.process(job)
    assert caller.call_count == 5


def test_scan_requires_stable_file_and_ignores_partial_uploads(tmp_path, monkeypatch):
    service = Service(tmp_path, quiet_seconds=20)
    service.ingest = Mock(return_value={"status": "registered"})
    clock = [0]
    monkeypatch.setattr("cs2_coach.service.time.monotonic", lambda: clock[0])
    demo = service.data / "demos" / "new.dem"
    demo.write_bytes(b"first")
    (demo.parent / "upload.zip.part").write_bytes(b"partial")
    service.scan()
    clock[0] = 19
    service.scan()
    service.ingest.assert_not_called()
    demo.write_bytes(b"still uploading")
    clock[0] = 21
    service.scan()
    clock[0] = 40
    service.scan()
    service.ingest.assert_not_called()
    clock[0] = 42
    service.scan()
    service.scan()
    service.ingest.assert_called_once_with(demo)


def test_platform_authorization_gates_paid_analysis(tmp_path, monkeypatch):
    service, job = fixture_job(tmp_path)
    monkeypatch.setattr('cs2_coach.service.settings', lambda p: {'enabled': True, 'token': '', 'steamid': ''})
    service.process(job)
    assert job['status'] == 'awaiting_platform'
    service.caller.assert_not_called()


def test_platform_scores_reach_ai_and_web_without_token(tmp_path, monkeypatch):
    caller = Mock(return_value={'status': 'complete', 'report': report()})
    service, job = fixture_job(tmp_path, caller)
    monkeypatch.setattr('cs2_coach.service.settings', lambda p: {'enabled': True, 'token': 'private-marker', 'steamid': '76561198000000001'})
    expected = {p['steamid']: {'value': 1.23, 'label': '完美 Rating Pro', 'status': 'imported', 'source': 'perfectworld_api'} for p in read(Path(job['parsed'])/'players.json')}
    fetch = Mock(return_value=expected)
    monkeypatch.setattr('cs2_coach.service.fetch_scores', fetch)
    service.process(job)
    assert caller.call_args.args[1]['base']['rating_pro']['value'] == 1.23
    assert caller.call_args.args[1]['evidence']['rating_pro']['value'] == 1.23
    service.process(job)
    fetch.assert_called_once()
    assert caller.call_count == 5
    with TestClient(create_app(tmp_path, worker=False, service=service)) as client:
        payload = client.get(f"/api/matches/{job['id']}/players/76561198000000001").json()
        assert payload['stats']['rating_pro']['value'] == 1.23
        assert 'private-marker' not in json.dumps(payload)


def test_report_caps_citations_and_rejects_unknown():
    value = report()
    value['strengths'][0]['evidence_ids'] = ['k', 'd', 'a', 'adr', 'kast']
    evidence = {k: {} for k in ('k', 'd', 'a', 'adr', 'kast', 'metric')}
    evidence['r1'] = {'round': 1}
    with pytest.raises(ValueError): validate_report(value, evidence)
    value['strengths'][0]['evidence_ids'] = ['k', 'kast']
    assert validate_report(value, evidence)
    evidence.pop('kast')
    with pytest.raises(ValueError): validate_report(value, evidence)


def coordination_block(evidence_ids=('coord_mate_1',)):
    return {'summary': '与队友的补枪几乎没有形成。', 'items': [
        {'title': '补枪机会没有转化', 'detail': '与队友 A 有 4 次补枪机会，一次都没补掉凶手。',
         'suggestion': '死后三秒内贴着队友身后跟进，主攻阵亡立刻对同一敌人开火。',
         'evidence_ids': list(evidence_ids)}]}


def test_report_requires_coordination_block_when_teammate_evidence_exists():
    evidence = {'metric': {}, 'r1': {'round': 1}, 'coord_mate_1': {'label': '与队友 A 的配合'}}
    valid = {**report(), 'coordination': coordination_block()}
    assert validate_report(valid, evidence)
    with pytest.raises(ValueError, match='缺少 coordination'):
        validate_report(report(), evidence)


def test_coordination_block_only_accepts_teammate_evidence():
    evidence = {'metric': {}, 'r1': {'round': 1}, 'coord_mate_1': {'label': '与队友 A 的配合'}}
    with pytest.raises(ValueError, match='coord_mate_'):
        validate_report({**report(), 'coordination': coordination_block(('metric',))}, evidence)
    with pytest.raises(ValueError, match='不存在'):
        validate_report({**report(), 'coordination': coordination_block(('coord_mate_9',))}, evidence)
    # 允许在配合证据之外补一条相关统计，只要每条至少带一个 coord_mate_*。
    assert validate_report({**report(), 'coordination': coordination_block(('coord_mate_1', 'metric'))}, evidence)
    # 没有队友证据时允许不写配合块（旧解析结果没有配合侧车）。
    assert validate_report(report(), {'metric': {}, 'r1': {'round': 1}})


def test_player_reports_run_concurrently_within_the_configured_limit(tmp_path):
    import threading
    import time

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
        return {"status": "complete", "report": report()}

    service, job = fixture_job(tmp_path, Mock(side_effect=caller))
    service.concurrency = 3
    worker = threading.Thread(target=service.process, args=(job,))
    worker.start()
    deadline = time.monotonic() + 10
    while state["peak"] < 3 and time.monotonic() < deadline:
        time.sleep(0.01)
    release.set()
    worker.join(15)

    assert not worker.is_alive()
    assert state["peak"] == 3  # 5 players, at most 3 requests in flight at once.
    assert service.caller.call_count == 5
    assert job["status"] == "complete"
    assert [p["status"] for p in job["players"]] == ["complete"] * 5
    attempts = sorted((service.data / "reports").rglob("attempts/1.json"))
    assert len(attempts) == 5
    assert all(read(path)["status"] == "complete" for path in attempts)
    saved = read(service.job_path(job["id"]))
    assert [p["attempt_count"] for p in saved["players"]] == [1] * 5


def test_concurrency_setting_is_bounded(monkeypatch):
    from cs2_coach.service import report_concurrency

    assert report_concurrency({}) == 5
    assert report_concurrency({"CS2_COACH_REPORT_CONCURRENCY": "5"}) == 5
    assert report_concurrency({"CS2_COACH_REPORT_CONCURRENCY": "3"}) == 3
    assert report_concurrency({"CS2_COACH_REPORT_CONCURRENCY": "0"}) == 1
    assert report_concurrency({"CS2_COACH_REPORT_CONCURRENCY": "99"}) == 8
    assert report_concurrency({"CS2_COACH_REPORT_CONCURRENCY": "many"}) == 5


def test_unchanged_queued_report_does_not_rewrite_match(tmp_path, monkeypatch):
    caller = Mock()
    service, job = fixture_job(tmp_path, caller)
    monkeypatch.setattr("cs2_coach.service.report_configuration",
                        Mock(side_effect=ValueError("original provider unavailable")))
    path = service.job_path(job["id"])
    service.process(job)
    first = path.stat()
    service.process(job)
    second = path.stat()
    assert (second.st_ino, second.st_mtime_ns) == (first.st_ino, first.st_mtime_ns)
    assert read(path)["status"] == "queued"
    assert not caller.called


def test_stop_before_analysis_keeps_players_queued(tmp_path):
    import threading

    service, job = fixture_job(tmp_path, Mock(return_value={"status": "complete", "report": report()}))
    stop = threading.Event()
    stop.set()
    service.process(job, stop)
    assert service.caller.call_count == 0
    assert job["status"] == "queued"
    assert [p["status"] for p in job["players"]] == ["queued"] * 5


def test_local_rating_reaches_ai_input_without_platform_rating(tmp_path):
    caller = Mock(return_value={"status": "complete", "report": report()})
    service, job = fixture_job(tmp_path, caller)
    parsed = Path(job["parsed"])
    players = read(parsed / "players.json")
    for player in players:
        player["local_rating"] = {"value": 1.1, "label": "Rating（HLTV 2.1 风味，本地计算）",
                                  "status": "available", "definition": "本地公式", "limitations": "非官方",
                                  "components": {"kpr": .7}, "reason": None}
    atomic_json(parsed / "players.json", players)
    source = read(parsed / "ai_input.json")
    source["base_players"] = players
    atomic_json(parsed / "ai_input.json", source)
    service.process(job)
    payload = caller.call_args.args[1]
    assert payload["evidence"]["local_rating"]["value"] == 1.1
    assert payload["evidence"]["local_rating"]["components"] == {"kpr": .7}
    assert "不是 HLTV 官方值" in payload["evidence"]["local_rating"]["scope"]
    assert "rating_pro" not in payload["evidence"] and "rating_pro" not in payload["base"]
    assert caller.call_count == 5


def test_public_job_only_marks_mvp_in_won_matches(tmp_path):
    service, job = fixture_job(tmp_path)
    parsed = Path(job["parsed"])
    players = read(parsed / "players.json")
    for index, player in enumerate(players):
        player["rws"] = {"value": float(index)}
    atomic_json(parsed / "players.json", players)
    job["players"] = [{"steamid": p["steamid"], "name": p["name"], "status": "complete"} for p in players]
    teams = [{"score": 13, "tracked_steamids": [p["steamid"] for p in players]}, {"score": 9, "tracked_steamids": []}]
    job["match"] = {"map_name": "de_nuke", "round_count": 24, "teams": teams}
    assert service.public_job(job)["mvp_steamids"] == [players[4]["steamid"]]
    job["match"] = {"map_name": "de_nuke", "round_count": 24,
                    "teams": [{"score": 9, "tracked_steamids": [p["steamid"] for p in players]}, {"score": 13, "tracked_steamids": []}]}
    assert service.public_job(job)["mvp_steamids"] == []


def test_players_api_returns_cross_match_totals(tmp_path):
    service, job = fixture_job(tmp_path)
    parsed = Path(job["parsed"])
    players = read(parsed / "players.json")
    for index, player in enumerate(players):
        player.update(rounds_played=10, damage=800, live_damage=700, k=20, d=10, a=5,
                      rws={"value": 10.0 + index}, local_rating={"value": 1.1})
    atomic_json(parsed / "players.json", players)
    features = read(parsed / "coaching_features.json")
    for row in features["players"]:
        row["headshot_rate"] = {"numerator": 8, "denominator": 20, "value": 0.4}
        row["opening_duel_win_rate"] = {"numerator": 3, "denominator": 5, "value": 0.6}
        row["multikill_rounds"] = {"2": 2, "3": 1, "4": 0, "5": 0}
        row["clutches_by_size"] = {f"1v{n}": {"numerator": 1 if n == 1 else 0, "denominator": 1, "value": None} for n in range(1, 6)}
    atomic_json(parsed / "coaching_features.json", features)
    job = read(service.job_path(job["id"]))
    job["players"] = [{"steamid": p["steamid"], "name": p["name"], "status": "complete"} for p in players]
    job["match"] = {"map_name": "de_nuke", "round_count": 10,
                    "teams": [{"score": 13, "tracked_steamids": [p["steamid"] for p in players]}, {"score": 9, "tracked_steamids": []}]}
    atomic_json(service.job_path(job["id"]), job)
    with TestClient(create_app(tmp_path, worker=False, service=service)) as client:
        data = client.get("/api/players").json()
    entry = next(p for p in data if p["steamid"] == players[0]["steamid"])
    totals = entry["totals"]
    assert totals["matches"] == 1 and totals["results"]["win"] == 1 and totals["win_rate"]["value"] == 1
    assert totals["rating"]["value"] == 1.1 and totals["rws"]["value"] == 10.0
    assert totals["adr"]["value"] == 80 and totals["kd"]["value"] == 2
    assert totals["headshot_rate"]["value"] == 0.4
    assert totals["clutches"]["1v1"] == {"won": 1, "attempts": 1}
    assert totals["clutch_rate"] == {"numerator": 1, "denominator": 5, "value": 0.2}
    assert totals["opening_kills"] == {"value": 3.0, "kills": 3, "matches": 1, "status": "per_match_average"}
    assert totals["multikills"] == {"2": 2, "3": 1, "4": 0, "5": 0}
    assert entry["matches"][0]["mvp_steamids"] == [players[4]["steamid"]]


def test_players_api_reads_each_job_once_and_skips_single_match_reports(tmp_path, monkeypatch):
    from collections import Counter

    service, job = fixture_job(tmp_path)
    sid = "76561198000000001"
    job.update(status="complete", players=[{"steamid": sid, "name": "P0", "status": "complete"}])
    first = service.job_path(job["id"])
    atomic_json(first, job)
    other = {**job, "id": "b" * 64, "parsed": None}
    second = service.job_path(other["id"])
    atomic_json(second, other)
    times = service.data / "reference" / "match_times.json"
    atomic_json(times, {job["id"]: {"date": "2026-09-14"}})
    saved = service.report_path(job, sid)
    atomic_json(saved, {"parsed_run": "run", "report": {"summary": "已保存小结"}})
    reads = Counter()
    read_text = Path.read_text

    def counted(path, *args, **kwargs):
        reads[path] += 1
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counted)
    with TestClient(create_app(tmp_path, worker=False, service=service)) as client:
        response = client.get("/api/players")
        assert response.status_code == 200
        assert reads[first] == reads[second] == reads[times] == 1
        assert reads[saved] == 0
        assert response.json()[0]["matches"][0]["match_date"] == "2026-09-14"
        detail = client.get(f"/api/matches/{job['id']}")
        assert detail.json()["players"][0]["summary"] == "已保存小结"


def test_5e_upload_name_supplies_match_time_to_web(tmp_path):
    service, job = fixture_job(tmp_path)
    job["filename"] = "g161-20261115004641000000000_de_mirage.zip"
    atomic_json(service.job_path(job["id"]), job)
    with TestClient(create_app(tmp_path, worker=False, service=service)) as client:
        item, = client.get("/api/matches").json()
        detail = client.get(f"/api/matches/{job['id']}").json()
    assert item["match_date"] == "2026-11-15"
    assert item["started_at"] == detail["started_at"] == "2026-11-14T16:46:41+00:00"
    assert detail["time_source"] == "5e_filename"


def test_summary_api_reports_five_stack_record(tmp_path):
    service, job = fixture_job(tmp_path)
    job = read(service.job_path(job["id"]))
    tracked = [p["steamid"] for p in read(Path(job["parsed"]) / "players.json")]
    job["match"] = {"map_name": "de_nuke", "round_count": 24,
                    "teams": [{"score": 13, "tracked_steamids": tracked}, {"score": 8, "tracked_steamids": []}]}
    atomic_json(service.job_path(job["id"]), job)
    with TestClient(create_app(tmp_path, worker=False, service=service)) as client:
        payload = client.get("/api/summary").json()
    assert payload["matches"] == 1 and payload["results"] == {"win": 1, "loss": 0, "draw": 0}
    assert payload["five_stack"] is True and payload["skipped_matches"] == 0
    assert payload["win_rate"] == {"numerator": 1, "denominator": 1, "value": 1}
    assert payload["win_rate_tone"] == "high"
    assert payload["maps"] == [{"map_name": "de_nuke", "matches": 1, "results": {"win": 1, "loss": 0, "draw": 0},
                                "win_rate": {"numerator": 1, "denominator": 1, "value": 1}, "tone": "high"}]


def test_untracked_teammate_is_extracted_but_never_analyzed(tmp_path):
    caller = Mock(return_value={"status": "complete", "report": report()})
    service, job = fixture_job(tmp_path, caller)
    parsed = Path(job["parsed"])
    players = read(parsed / "players.json")
    players[0]["tracked"] = False           # 名单外队友：只提取数据
    atomic_json(parsed / "players.json", players)
    service.process(job)
    saved = read(service.job_path(job["id"]))
    statuses = {p["steamid"]: p["status"] for p in saved["players"]}
    assert statuses[players[0]["steamid"]] == "teammate"
    assert all(statuses[p["steamid"]] == "complete" for p in players[1:])
    assert caller.call_count == 4                                        # 不为队友调用 AI
    assert len(list((service.data / "reports").rglob("result.json"))) == 4
    with TestClient(create_app(tmp_path, worker=False, service=service)) as client:
        listed = {p["steamid"] for p in client.get("/api/players").json()}
        assert players[0]["steamid"] not in listed                       # 玩家列表不含名单外队友
        detail = client.get(f"/api/matches/{job['id']}").json()
        assert players[0]["steamid"] in {p["steamid"] for p in detail["players"]}


def test_solo_or_small_stack_is_complete_and_not_counted_as_five_stack(tmp_path):
    """只有 2 名名单玩家上场时：2/2 报告完成就是完成，也不能算进五排胜率。"""
    caller = Mock(return_value={"status": "complete", "report": report()})
    service, job = fixture_job(tmp_path, caller)
    parsed = Path(job["parsed"])
    players = read(parsed / "players.json")
    for player in players[:3]:
        player["tracked"] = False
    atomic_json(parsed / "players.json", players)
    service.process(job)
    saved = read(service.job_path(job["id"]))
    statuses = [p["status"] for p in saved["players"]]
    assert statuses.count("teammate") == 3 and statuses.count("complete") == 2
    assert saved["status"] == "complete"                     # 不是 partial_failure
    assert caller.call_count == 2                            # 不为队友调用 AI
    public = service.public_job(saved)
    assert public["roster_players"] == 2
    assert team_totals([public])["matches"] == 0              # 名单只有 2 人 → 不算五排


def test_admin_add_player_needs_token_and_queues_that_match(tmp_path):
    import time

    caller = Mock(return_value={"status": "complete", "report": report()})
    service, job = fixture_job(tmp_path, caller)
    (tmp_path / ".env").write_text("COACH_ANALYSIS_PROVIDER=deepseek\nDEEPSEEK_API_KEY=dummy\nDEEPSEEK_MODEL=deepseek-flash\nCOACH_ADMIN_TOKEN=secret\n", encoding="utf-8")
    parsed = Path(job["parsed"])
    players = read(parsed / "players.json")
    teammate = players[0]["steamid"]
    players[0]["tracked"] = False
    atomic_json(parsed / "players.json", players)
    service.process(job)
    assert caller.call_count == 4                      # 名单外队友不调用 AI
    payload = {"match_id": job["id"], "steamid": teammate}
    with TestClient(create_app(tmp_path, worker=False, service=service)) as client:
        assert client.post("/api/roster/players", json=payload).status_code == 401
        assert client.post("/api/roster/players", json=payload, headers={"X-Coach-Token": "wrong"}).status_code == 401
        response = client.post("/api/roster/players", json=payload, headers={"X-Coach-Token": "secret"})
        assert response.status_code == 200 and response.json()["added"] is True
        report_path = service.report_path(job, teammate)
        assert not report_path.exists()               # 网站只入队，不执行付费调用
        assert caller.call_count == 4
        service.process(read(service.job_path(job['id'])))
    assert report_path.exists()                        # 补了这一场的报告
    assert caller.call_count == 5
    assert teammate in (service.data / "reference" / "steamid.csv").read_text()
    assert read(service.job_path(job["id"]))["players"][0]["status"] == "complete"


def test_admin_retry_needs_token_and_buys_one_more_attempt(tmp_path):
    """「再次尝试」是口令保护的手动动作：自动三次跑满后，只给点名的那份报告再发一次请求。"""
    caller = Mock(return_value={"status": "failed", "error_code": "invalid_json", "error": "模型返回的 JSON 格式损坏"})
    service, job = fixture_job(tmp_path, caller)
    (tmp_path / ".env").write_text("COACH_ANALYSIS_PROVIDER=deepseek\nDEEPSEEK_API_KEY=dummy\nDEEPSEEK_MODEL=deepseek-flash\nCOACH_ADMIN_TOKEN=secret\n", encoding="utf-8")
    service.process(job)
    saved = read(service.job_path(job["id"]))
    target = saved["players"][0]["steamid"]
    report_path = service.report_path(saved, target)
    assert saved["status"] == "failed" and saved["players"][0]["status"] == "failed"
    assert [p.stem for p in attempt_paths(report_path)] == ["1", "2", "3"]
    spent = caller.call_count
    route = f"/api/matches/{job['id']}/players/{target}/retry"
    with TestClient(create_app(tmp_path, worker=False, service=service)) as client:
        assert client.post(route).status_code == 401
        assert client.post(route, headers={"X-Coach-Token": "wrong"}).status_code == 401
        response = client.post(route, headers={"X-Coach-Token": "secret"})
        assert response.status_code == 200 and response.json()["steamid"] == target
    queued = read(service.job_path(job["id"]))
    assert queued["status"] == "queued" and queued["players"][0]["status"] == "queued"
    assert read(report_path.parent / "manual_retry.json")["count"] == 1
    service.process(read(service.job_path(job["id"])))      # worker 把这一场捡起来重跑
    assert caller.call_count == spent + 1                   # 只多花这一次，其它人不动
    assert [p.stem for p in attempt_paths(report_path)] == ["1", "2", "3", "4"]
    assert read(service.job_path(job["id"]))["players"][0]["status"] == "failed"


def test_retry_is_refused_when_there_is_nothing_to_redo(tmp_path):
    """已经成功的报告、已经解析完的比赛、不存在的场次都不给重试，避免白花钱。"""
    caller = Mock(return_value={"status": "complete", "report": report()})
    service, job = fixture_job(tmp_path, caller)
    (tmp_path / ".env").write_text("COACH_ANALYSIS_PROVIDER=deepseek\nDEEPSEEK_API_KEY=dummy\nDEEPSEEK_MODEL=deepseek-flash\nCOACH_ADMIN_TOKEN=secret\n", encoding="utf-8")
    service.process(job)
    saved = read(service.job_path(job["id"]))
    target = saved["players"][0]["steamid"]
    assert saved["status"] == "complete" and caller.call_count == 5
    with TestClient(create_app(tmp_path, worker=False, service=service)) as client:
        headers = {"X-Coach-Token": "secret"}
        assert client.post(f"/api/matches/{job['id']}/players/{target}/retry", headers=headers).status_code == 409
        assert client.post(f"/api/matches/{job['id']}/retry", headers=headers).status_code == 409
        assert client.post(f"/api/matches/{'b' * 64}/players/{target}/retry", headers=headers).status_code == 404
    assert caller.call_count == 5


def test_retry_reports_a_busy_match_and_a_failed_parse(tmp_path):
    """解析失败的整场只重新排队、不调用 AI；worker 正在跑这一场时拒绝重试。"""
    service, job = fixture_job(tmp_path)
    (tmp_path / ".env").write_text("COACH_ANALYSIS_PROVIDER=deepseek\nDEEPSEEK_API_KEY=dummy\nDEEPSEEK_MODEL=deepseek-flash\nCOACH_ADMIN_TOKEN=secret\n", encoding="utf-8")
    atomic_json(service.job_path(job["id"]), {**job, "parsed": None, "players": [], "status": "failed",
                                             "error": "Demo 解析或关键数据校验失败，未调用 AI；请查看本地解析记录"})
    with TestClient(create_app(tmp_path, worker=False, service=service)) as client:
        assert client.post(f"/api/matches/{job['id']}/retry").status_code == 401
        held = service.job_lock(job["id"])
        try:
            assert client.post(f"/api/matches/{job['id']}/retry", headers={"X-Coach-Token": "secret"}).status_code == 409
        finally:
            held.close()
        response = client.post(f"/api/matches/{job['id']}/retry", headers={"X-Coach-Token": "secret"})
        assert response.status_code == 200 and response.json()["match_id"] == job["id"]
    requeued = read(service.job_path(job["id"]))
    assert requeued["status"] == "queued" and requeued["parsed"] is None and "error" not in requeued


def test_slump_is_computed_once_when_the_match_finishes(tmp_path, monkeypatch):
    """「蛆」在比赛完成时算一次就冻结：后来的比赛或规则变化都不改写已有结论。"""
    caller = Mock(return_value={"status": "complete", "report": report()})
    service, job = fixture_job(tmp_path, caller)
    frozen = {"steamid": "76561198000000001", "identity": "76561198000000001", "name": "P0",
              "score": -2.5, "z": {"rating": -2.0}, "history_matches": 7, "rounds": 24, "rule": "x"}
    monkeypatch.setattr("cs2_coach.service.slump_map", lambda rows: {job["id"]: frozen})
    service.process(job)
    saved = read(service.job_path(job["id"]))
    assert saved["slump"] == frozen and saved["slump_computed_at"]
    monkeypatch.setattr("cs2_coach.service.slump_map",
                        lambda rows: {job["id"]: {**frozen, "score": -9.9}})
    service.process(read(service.job_path(job["id"])))       # 再跑一次也不重算
    again = read(service.job_path(job["id"]))
    assert again["slump"] == frozen
    assert service.public_job(again)["slump"] == frozen      # 页面读到的是冻结值


def test_slump_history_excludes_the_match_itself(tmp_path):
    caller = Mock(return_value={"status": "complete", "report": report()})
    service, job = fixture_job(tmp_path, caller)
    service.process(job)
    history = service.slump_history(exclude=job["id"])
    assert history == []
    assert [row["id"] for row in service.slump_history()] == [job["id"]]


def test_players_api_counts_mvps_and_slumps(tmp_path):
    """玩家列表直接展示的荣誉计数：MVP 场数与「蛆」场数分开统计。"""
    service, job = fixture_job(tmp_path)
    parsed = Path(job["parsed"])
    players = read(parsed / "players.json")
    for index, player in enumerate(players):
        player["rws"] = {"value": float(index)}
    atomic_json(parsed / "players.json", players)
    job = read(service.job_path(job["id"]))
    job["players"] = [{"steamid": p["steamid"], "name": p["name"], "status": "complete"} for p in players]
    job["match"] = {"map_name": "de_nuke", "round_count": 24,
                    "teams": [{"score": 13, "tracked_steamids": [p["steamid"] for p in players]},
                              {"score": 9, "tracked_steamids": []}]}
    job["slump"] = {"steamid": players[0]["steamid"], "identity": players[0]["steamid"], "name": players[0]["name"],
                    "score": -1.0, "z": {"rating": -1.0}, "history_matches": 6, "rounds": 24, "rule": "x"}
    job["slump_computed_at"] = "2026-09-18T00:00:00+00:00"
    atomic_json(service.job_path(job["id"]), job)
    with TestClient(create_app(tmp_path, worker=False, service=service)) as client:
        rows = client.get("/api/players").json()
    mvp = next(row for row in rows if row["steamid"] == players[4]["steamid"])
    worst = next(row for row in rows if row["steamid"] == players[0]["steamid"])
    assert mvp["mvp_count"] == 1 and mvp["slump_count"] == 0
    assert worst["mvp_count"] == 0 and worst["slump_count"] == 1


def test_sniper_and_utility_evidence_reach_the_model(tmp_path):
    """狙击与道具数据必须出现在发给模型的证据里，并给出可用编号。"""
    caller = Mock(return_value={"status": "complete", "report": report()})
    service, job = fixture_job(tmp_path, caller)
    parsed = Path(job["parsed"])
    features = read(parsed / "coaching_features.json")
    for row in features["players"]:
        row["sniper"] = {"status": "available", "weapons": ["awp"], "kills": 4, "shots_total": 9, "hits_total": 5,
                         "accuracy": {"numerator": 5, "denominator": 9, "value": 5 / 9}, "opening_kills": 2,
                         "kill_share": {"numerator": 4, "denominator": 20, "value": 0.2}, "round_share": {"numerator": 6, "denominator": 24, "value": 0.25}}
    atomic_json(parsed / "coaching_features.json", features)
    source = read(parsed / "ai_input.json")
    for row in source["features"]["players"]:
        row["sniper"] = next(f["sniper"] for f in features["players"] if f["steamid"] == row["steamid"])
    atomic_json(parsed / "ai_input.json", source)
    service.process(job)
    payload = caller.call_args.args[1]
    evidence = payload["evidence"]
    assert evidence["sniper"]["kills"] == 4 and evidence["sniper"]["accuracy"]["value"] == pytest.approx(5 / 9)
    # 限制说明要写人话，不能把内部状态名（如 no_sniper_use）带进模型输入。
    assert "没有用狙" in evidence["sniper"]["limitation"]
    assert "no_sniper_use" not in evidence["sniper"]["limitation"]
    assert "utility_flash" in evidence and "enemy_blind_events" in evidence["utility_flash"]
    assert "utility_damage" in evidence and "只统计 HE" in evidence["utility_damage"]["limitation"]
    for key in ("sniper", "utility_flash", "utility_damage"):
        assert key in payload["allowed_evidence_ids"]


# 玩家能看到的每一个数据名都必须是正常说法：不能出现内部字段名、方法学术语或状态枚举。
JARGON_TOKENS = ("代理", "判胜", "分离", "分项", "启发式", "同 tick", "补刀", "同档", "反打", "复赛",
                 "口径", "no_sniper_use")


def _evidence_wording_issues(payload):
    issues = []
    for ref, item in payload["evidence"].items():
        if not isinstance(item, dict):
            continue
        for field in ("label", "limitation", "limitations", "definition", "scope", "definitions"):
            value = item.get(field)
            if isinstance(value, dict):
                value = " ".join(str(v) for v in value.values())
            text = str(value or "")
            for token in JARGON_TOKENS:
                if token in text:
                    issues.append(f"{ref}.{field}: {token}")
            if field == "label" and "_" in text:
                issues.append(f"{ref}.{field}: {text}")
    return issues


def test_evidence_labels_read_like_plain_chinese(tmp_path):
    """数据名和限制说明里不能出现内部术语；标签不能是字段名。"""
    from cs2_coach.coach import evidence_input
    from cs2_coach.coordination import POLICY as COORD_POLICY
    from cs2_coach.engagement_roles import SIDECAR, POLICY
    from cs2_coach.spatial_roles import SIDECAR as SPATIAL, POLICY as SPATIAL_POLICY
    from cs2_coach.splits import POLICY as SPLITS_POLICY

    _, job = fixture_job(tmp_path)
    parsed = Path(job["parsed"])
    source = read(parsed / "ai_input.json")
    source["source_demo_sha256"] = job["id"]
    sid = source["base_players"][0]["steamid"]
    mate = source["base_players"][1]["steamid"]
    source["base_players"][0].update({"rounds_played": 20, "rating_pro": {"label": "完美 Rating Pro", "value": 1.0, "status": "available"},
                                      "local_rating": {"label": "Rating（HLTV 2.1 风味，本地计算）", "value": 1.0, "status": "available"},
                                      "rws": {"label": "RWS（本地计算，非平台官方值）", "value": 10.0, "status": "available"},
                                      "damage": 500, "flash_assists": 1})
    row = source["features"]["players"][0]
    row["utility"] = {"throws": {"flashbang": 4}, "enemy_damage": 40, "enemy_blind_events": 3,
                      "enemy_blind_seconds_sum": 5.0, "friendly_or_self_blind_events": 1, "friendly_or_self_blind_seconds_sum": 0.5}
    row["splits"] = {"buckets": {"pistol": {"rounds": 2}}, "pistol_rounds": [1, 13], "policy": SPLITS_POLICY}
    row["sniper"] = {"status": "available", "kills": 2, "accuracy": {"numerator": 1, "denominator": 2, "value": .5}}
    row["evidence"] = {"trades": [{"round": 3, "tick": 300}], "traded_deaths": [{"round": 4, "tick": 400}],
                       "clutches": [{"round": 5, "opponents_on_entry": 1}],
                       "moving_first_shot_examples": [{"round": 6, "horizontal_speed": 100}]}
    atomic_json(parsed / "ai_input.json", source)
    for filename, policy, keys in ((SIDECAR, POLICY, list(POLICY["definitions"])),
                                  (SPATIAL, SPATIAL_POLICY, ["lurk_time", "lurk_kills"])):
        metric = {"numerator": 1, "denominator": 4, "value": .25, "evidence": [{"round": 2, "matched": True}]}
        atomic_json(parsed / filename, {"source_demo_sha256": job["id"], "parsed_run": parsed.name,
                                        "policy": policy, "players": {sid: dict.fromkeys(keys, metric)}})
    atomic_json(parsed / "coordination_v1.json", {
        "source_demo_sha256": job["id"], "parsed_run": parsed.name, "policy": COORD_POLICY,
        "players": {sid: {"pairs": {mate: {"trade": {"mate_died_i_traded": {"opportunities": 2, "successes": 1}}}}}}})

    payload = evidence_input(parsed, sid)
    # 分析须知用当前代码里的一份：老解析结果里存的旧文案（"急停是位置差分代理"）不再发给模型。
    assert payload["guidance"] and all("代理" not in g for g in payload["guidance"])
    assert payload["evidence"]["splits"]["label"] == "CT / T 与手枪局数据"
    assert "movement_proxy" not in payload["evidence"]  # 无足够事件样本时不发给模型。
    assert payload["evidence"]["metric_survival_rate"]["label"] == "回合结束时存活率"
    assert payload["evidence"]["playstyle_lurk_time"]["label"] == "T 方远离队友的时间占比"
    assert _evidence_wording_issues(payload) == []
    from cs2_coach.codex_cli import prompt_text
    prompt = prompt_text(payload)
    assert "coord_mate_1" in payload["evidence"]          # 配合侧车确实进入了证据
    assert "CT / T 与手枪局数据" in prompt and "远离队友" in prompt
    for token in JARGON_TOKENS:
        assert token not in prompt, token


def test_report_input_uses_fixed_member_names_without_editing_demo_input(tmp_path):
    from cs2_coach.coach import evidence_input
    from cs2_coach.coordination import POLICY

    _, job = fixture_job(tmp_path)
    parsed = Path(job["parsed"])
    source_path = parsed / "ai_input.json"
    source = read(source_path)
    first, second = source["base_players"][:2]
    sid, mate = first["steamid"], second["steamid"]
    source["source_demo_sha256"] = job["id"]
    atomic_json(source_path, source)
    atomic_json(parsed / "coordination_v1.json", {
        "source_demo_sha256": job["id"], "parsed_run": parsed.name, "policy": POLICY,
        "players": {sid: {"pairs": {mate: {}}}},
    })
    payload = evidence_input(parsed, sid, display_names={sid: "固定成员甲", mate: "固定成员乙"})
    assert payload["target_name"] == payload["base"]["name"] == "固定成员甲"
    assert payload["evidence"]["coord_mate_1"]["mate_name"] == "固定成员乙"
    assert read(source_path) == source


def test_ai_input_filters_weak_movement_and_incompatible_trade_ratio(tmp_path):
    from cs2_coach.coach import evidence_input

    _, job = fixture_job(tmp_path)
    parsed = Path(job['parsed'])
    source = read(parsed / 'ai_input.json')
    sid = source['base_players'][0]['steamid']
    feature = source['features']['players'][0]
    feature['rifle_first_shot_movement']['moving_start_low_speed_rate'] = {
        'numerator': 13, 'denominator': 15, 'value': 13 / 15}
    feature['evidence']['moving_first_shot_examples'] = [
        {'round': n, 'tick': n, 'matched_enemy_hit': False, 'horizontal_speed': 110} for n in (1, 2)]
    atomic_json(parsed / 'ai_input.json', source)
    weak = evidence_input(parsed, sid)
    assert 'movement_proxy' not in weak['evidence']
    assert not any(k.startswith('moving_first_shot_examples_') for k in weak['evidence'])
    assert 'rifle_first_shot_movement' not in weak['features']
    assert 'metric_trade_kill_rate' not in weak['evidence']
    assert 'trade_kill_rate' not in weak['features']

    feature['rifle_first_shot_movement']['moving_start_low_speed_rate'] = {
        'numerator': 12, 'denominator': 15, 'value': 0.8}
    feature['evidence']['moving_first_shot_examples'].append(
        {'round': 3, 'tick': 3, 'matched_enemy_hit': False, 'horizontal_speed': 110})
    atomic_json(parsed / 'ai_input.json', source)
    clear = evidence_input(parsed, sid)
    assert clear['evidence']['movement_proxy']['denominator'] == 15
    assert len([k for k in clear['evidence'] if k.startswith('moving_first_shot_examples_')]) == 3
    feature['rifle_first_shot_movement']['moving_start_low_speed_rate'] = {
        'numerator': 15, 'denominator': 20, 'value': 0.75}
    atomic_json(parsed / 'ai_input.json', source)
    longer = evidence_input(parsed, sid)
    assert longer['evidence']['movement_proxy']['denominator'] == 20  # 事件例子最多保留三条。


def test_ai_input_does_not_diagnose_zero_opening_from_two_t_rounds(tmp_path):
    from cs2_coach.coach import evidence_input
    from cs2_coach.engagement_roles import SIDECAR, POLICY

    _, job = fixture_job(tmp_path)
    parsed = Path(job['parsed'])
    source = read(parsed / 'ai_input.json')
    sid = source['base_players'][0]['steamid']
    source['source_demo_sha256'] = job['id']
    source['features']['players'][0]['splits'] = {'buckets': {'t': {'rounds': 2}, 'ct': {'rounds': 12}}}
    atomic_json(parsed / 'ai_input.json', source)
    metric = {'numerator': 0, 'denominator': 14, 'value': 0, 'evidence': []}
    atomic_json(parsed / SIDECAR, {'source_demo_sha256': job['id'], 'parsed_run': parsed.name,
                                  'policy': POLICY, 'players': {sid: dict.fromkeys(POLICY['definitions'], metric)}})
    payload = evidence_input(parsed, sid)
    assert 'playstyle_opening_attempts_clean' not in payload['evidence']
    assert 'playstyle_front_attempts' not in payload['evidence']


def test_ai_input_keeps_utility_without_sniper_data(tmp_path):
    from cs2_coach.coach import evidence_input

    _, job = fixture_job(tmp_path)
    parsed = Path(job['parsed'])
    source = read(parsed / 'ai_input.json')
    sid = source['base_players'][0]['steamid']
    source['features']['players'][0]['utility'] = {
        'throws': {'flashbang': 3}, 'enemy_blind_events': 2, 'enemy_damage': 40}
    source['features']['players'][0].pop('sniper', None)
    atomic_json(parsed / 'ai_input.json', source)
    evidence = evidence_input(parsed, sid)['evidence']
    assert 'sniper' not in evidence
    assert evidence['utility_flash']['enemy_blind_events'] == 2
    assert evidence['utility_damage']['enemy_damage'] == 40


def test_map_hotspots_serve_utility_index_and_paths_read_only(tmp_path):
    """地图热点 · 道具：列表接口只下发索引与文案，飞行路径按单场按需取；队友的道具不进「自己」。"""
    from cs2_coach.utility_traces import POLICY as UTILITY_POLICY, SIDECAR as UTILITY_SIDECAR

    service, job = fixture_job(tmp_path)
    parsed = Path(job["parsed"])
    me, mate, ringer = ("76561198000000001", "76561198000000002", "76561198000000003")
    entries = {}
    for sid, label in ((me, "挡住 1 名敌人的视线共 3.5 秒"), (mate, "对敌伤害 30"), (ringer, "燃烧伤害 44")):
        entries[sid] = [{"id": f"1-{sid[-1]}-1", "kind": "smoke", "round": 1, "tick": 100, "side": "t",
                         "thrower": sid, "x": 0.5, "y": 0.5, "layer": "upper", "start_x": 0.4, "start_y": 0.4,
                         "start_layer": "upper", "path": [[0.4, 0.4], [0.5, 0.5]],
                         "impact": {"blocked_seconds": 3.5}, "label": label, "end_tick": 200,
                         "affected": [{"k": "smoke", "x": 0.52, "y": 0.54, "l": "upper", "v": 3.5}]}]
    atomic_json(parsed / UTILITY_SIDECAR, {"schema_version": 1, "source_demo_sha256": job["id"],
                                           "parsed_run": parsed.name, "map_name": "de_nuke", "policy": UTILITY_POLICY,
                                           "players": entries, "coverage": {"detonations": 3, "shown": 3}})
    job["players"] = [{"steamid": me, "name": "P0", "status": "complete"},
                      {"steamid": mate, "name": "P1", "status": "complete"},
                      {"steamid": ringer, "name": "P2", "status": "teammate"}]
    atomic_json(service.job_path(job["id"]), job)
    client = TestClient(create_app(service=service, worker=False))

    me_row = next(row for row in client.get("/api/players").json() if row["steamid"] == me)
    block = next(row for row in me_row["utility"]["maps"] if row["map_name"] == "de_nuke")
    assert [point["d"] for point in block["points"]] == ["挡住 1 名敌人的视线共 3.5 秒"]
    assert block["points"][0]["h"] == me and "path" not in block["points"][0]
    assert block["kind_counts"]["smoke"] == 1 and block["match_ids"] == [job["id"]]

    squad = client.get(f"/api/players/{mate}/utility").json()
    squads = {point["d"]: point for point in squad["maps"][0]["points"]}
    assert set(squads) == {"挡住 1 名敌人的视线共 3.5 秒", "对敌伤害 30"}     # 名单外队友的道具不出现
    assert squads["对敌伤害 30"]["n"] == "P1"
    assert squad["maps"][0]["points"][0]["m"] == 0

    paths = client.get(f"/api/matches/{job['id']}/utility").json()["paths"]
    assert paths[f"{me}:1-1-1"] == [[0.4, 0.4], [0.5, 0.5]]
    # 被影响的敌人随路径一起按场次下发，列表索引里不带（首屏只背索引）。
    track = client.get(f"/api/matches/{job['id']}/utility").json()
    assert track["affected"][f"{me}:1-1-1"] == [{"k": "smoke", "x": 0.52, "y": 0.54, "l": "upper", "v": 3.5}]
    assert "affected" not in block["points"][0]
    assert client.get("/api/matches/" + "b" * 64 + "/utility").status_code == 404

    # 名单外队友不进玩家列表，也不进「全队」的道具索引（只展示名单内的人）。
    assert ringer not in {row["steamid"] for row in client.get("/api/players").json()}


def test_player_totals_keep_parsed_utility_metrics_apart_from_hotspot_index(tmp_path):
    """回归：地图热点的道具索引不能顶掉解析阶段的道具指标，否则「个人数据」里道具全是 0。"""
    from cs2_coach.utility_traces import SIDECAR as UTILITY_SIDECAR

    service, job = fixture_job(tmp_path)
    parsed = Path(job["parsed"])
    me = "76561198000000001"
    features = read(parsed / "coaching_features.json")["players"]
    for row in features:
        if row["steamid"] == me:
            row["utility"] = {"throws": {"flashbang": 3, "smokegrenade": 2}, "enemy_blind_events": 4,
                              "enemy_blind_seconds_sum": 12.5, "enemy_damage": 44,
                              "friendly_or_self_blind_events": 1}
    atomic_json(parsed / "coaching_features.json", {"players": features, "policy": {}})
    atomic_json(parsed / UTILITY_SIDECAR, {
        "schema_version": 1, "source_demo_sha256": job["id"], "parsed_run": parsed.name, "map_name": "de_nuke",
        "policy": {}, "coverage": {"detonations": 1, "shown": 1},
        "players": {me: [{"id": "1-smoke-1", "kind": "smoke", "round": 1, "tick": 100, "side": "t", "thrower": me,
                          "x": 0.5, "y": 0.5, "layer": "upper", "start_x": 0.4, "start_y": 0.4,
                          "start_layer": "upper", "path": [[0.4, 0.4], [0.5, 0.5]], "impact": {"blocked_seconds": 3.5},
                          "label": "挡住 1 名敌人的视线共 3.5 秒", "end_tick": 200, "affected": []}]}})
    job["players"] = [{"steamid": me, "name": "P0", "status": "complete",
                       "stats": {"rounds_played": 20, "k": 15, "d": 10, "a": 5, "damage": 2000}}]
    atomic_json(service.job_path(job["id"]), job)
    client = TestClient(create_app(service=service, worker=False))

    row = next(item for item in client.get("/api/players").json() if item["steamid"] == me)
    totals = row["totals"]["utility"]
    assert totals["throws"]["total"] == 5 and totals["throws_by_type"] == {"flashbang": 3, "smokegrenade": 2}
    assert totals["blind_events"]["total"] == 4 and totals["damage"]["total"] == 44
    assert totals["played"] == 1
    assert row["utility"]["maps"][0]["points"][0]["d"] == "挡住 1 名敌人的视线共 3.5 秒"   # 热点索引照常


@pytest.mark.parametrize('only_obsolete', [False, True])
def test_cross_report_uses_current_latest_block_before_completion_time(tmp_path, only_obsolete):
    """补跑早期块或保留成员已变化的旧窗口，不能顶掉当前最新十局。"""
    from cs2_coach import crossmatch
    service, job = fixture_job(tmp_path)
    players = read(Path(job['parsed']) / 'players.json')
    sid = players[0]['steamid']
    members = [job['id'], *[f'{n:064x}' for n in range(1, 20)]]
    for n, match_id in enumerate(members, 1):
        run = service.data / 'parsed' / match_id / 'run'
        if match_id != job['id']:
            for filename in ('players.json', 'manifest.json', 'coaching_features.json'):
                atomic_json(run / filename, read(Path(job['parsed']) / filename))
        atomic_json(service.job_path(match_id), {**job, 'id': match_id, 'status': 'complete',
            'parsed': str(run),
            'imported_at': f'2026-09-{n:02d}T00:00:00Z',
            'players': [{'steamid': p['steamid'], 'name': p['name'], 'status': 'complete'} for p in players]})
    root = service.data / 'reports' / sid / 'cross'
    reports = [('obsolete', [f'{n:064x}' for n in range(50, 60)], 29)]
    if not only_obsolete:
        reports += [('earlier-block-repaired', members[:10], 28),
                    ('latest-block-old', members[10:], 23), ('latest-block-new', members[10:], 24)]
    for name, ids, day in reports:
        atomic_json(root / name / 'result.json', {'status': 'complete', 'match_ids': ids,
            'completed_at': f'2026-09-{day:02d}T00:00:00Z', 'input_version': crossmatch.INPUT_VERSION,
            'report': {'summary': name}})
    originals = {p: p.read_bytes() for p in root.rglob('*.json')}
    with TestClient(create_app(tmp_path, worker=False, service=service)) as client:
        response = client.get('/api/players')
    assert response.status_code == 200
    player = next(p for p in response.json() if p['steamid'] == sid)
    assert len(player['blocks']) == 2
    if only_obsolete:
        assert player['crossmatch'] is None
    else:
        assert player['crossmatch']['window'] == 'latest-block-new'
        assert player['crossmatch']['block_index'] == 2
        assert player['crossmatch']['match_ids'] == members[10:]
    assert all(p.read_bytes() == content for p, content in originals.items())
    service.caller.assert_not_called()
