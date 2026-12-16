from pathlib import Path
import json
from unittest.mock import Mock
from concurrent.futures import ThreadPoolExecutor
import httpx
import pytest
from fastapi.testclient import TestClient

from cs2_coach import analysis_backpressure as bp
from cs2_coach.codex_cli import failure_reason, parse_events, rejection_details, call_codex
from cs2_coach.reporting import run_report, attempt_paths
from cs2_coach.service import Service, atomic_json, read
from cs2_coach.web import create_app
from cs2_coach.ai_runtime import report_configuration
from cs2_coach import coach, crossmatch
from tests.test_coach_web import fixture_job, report
from tests.test_crossmatch import good_report


def config(tmp_path, **extra):
    return {'provider': 'deepseek', 'api_key': 'test-placeholder', 'base_url': 'https://gateway.example/v1',
            'model': 'deepseek/deepseek-v4.1-flash', 'reasoning_effort': 'high', 'billing': 'api_usage',
            'request_slots_dir': str(tmp_path / 'slots'), 'max_concurrency': 1, **extra}


def test_rejected_rate_limit_waits_without_burning_other_reports(tmp_path, monkeypatch):
    clock = [1000]
    monkeypatch.setattr(bp.time, 'time', lambda: clock[0])
    c = config(tmp_path)
    request = httpx.Request('POST', 'https://gateway.example/v1/chat/completions')
    response = httpx.Response(429, request=request, headers={'Retry-After': '300'})
    caller = Mock(side_effect=httpx.HTTPStatusError('sensitive server body', request=request, response=response))
    dest = tmp_path / 'first/result.json'
    result = run_report(dest, {'evidence': {}}, {}, c, caller, atomic_json)
    assert result['status'] == 'queued' and caller.call_count == 1
    assert read(attempt_paths(dest)[0])['request_rejected'] is True
    assert bp.active_pause(c)['until'] == 1300
    # Another process/Service reads the same durable cooldown and makes no request/journal.
    blocked = tmp_path / 'second/result.json'
    result = run_report(blocked, {'evidence': {}}, {}, dict(c), caller, atomic_json)
    assert result['status'] == 'queued' and not attempt_paths(blocked) and caller.call_count == 1
    assert 'sensitive' not in bp.pause_path(c).read_text()
    clock[0] = 1301
    caller.side_effect = None; caller.return_value = {'status': 'complete', 'report': {}}
    assert run_report(dest, {'evidence': {}}, {}, c, caller, atomic_json)['status'] == 'complete'
    assert caller.call_count == 2 and len(attempt_paths(dest)) == 2


def test_cooldown_after_legacy_unknown_does_not_replay_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(bp.time, 'time', lambda: 1000)
    c = config(tmp_path, provider='codex')
    unknown = {'status': 'failed', 'retryable': False, 'error_code': 'codex_execution_unknown',
               'failure_reasons': ['quota_or_rate_limit']}
    caller = Mock(return_value=unknown); dest = tmp_path / 'result.json'
    assert run_report(dest, {'evidence': {}}, {}, c, caller, atomic_json)['status'] == 'failed'
    monkeypatch.setattr(bp.time, 'time', lambda: 2000)
    assert run_report(dest, {'evidence': {}}, {}, c, caller, atomic_json)['status'] == 'failed'
    assert caller.call_count == 1


def test_different_channel_and_credential_have_separate_cooldowns(tmp_path):
    c = config(tmp_path)
    bp.record_pause(c, {'error_code': 'api_rate_limit', 'failure_reasons': ['quota_or_rate_limit']})
    assert bp.active_pause(c)
    assert bp.active_pause({**c, 'api_key': 'other-placeholder'}) is None
    assert bp.active_pause({**c, 'base_url': 'https://other.example/v1'}) is None
    assert bp.active_pause({**c, 'provider': 'codex'}) is None


def test_explicit_usage_exhaustion_waits_for_configured_account_reset(tmp_path, monkeypatch):
    monkeypatch.setattr(bp.time, 'time', lambda: 1000)
    quota = Mock(return_value={'buckets': {'codex': {'primary': {'usedPercent': 100, 'resetsAt': 9000}}}})
    monkeypatch.setattr('cs2_coach.codex_cli.read_quota', quota)
    c = config(tmp_path, provider='codex', codex_home=str(tmp_path / 'login'))
    bp.record_pause(c, {'error_code': 'codex_usage_limit', 'failure_reasons': ['quota_or_rate_limit']})
    assert bp.active_pause(c)['until'] == 9005
    assert quota.call_args.kwargs['config'] == c


def test_concurrent_cooldowns_never_shorten_server_delay(tmp_path):
    c = config(tmp_path)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda delay: bp.record_pause(c, {'error_code': 'api_rate_limit',
                      'failure_reasons': ['quota_or_rate_limit'], 'retry_after_seconds': delay}), [200, 400, 600, 300]))
    assert bp.active_pause(c)['until'] > bp.time.time() + 590


def test_diagnostics_distinguish_rejection_from_dropped_stream():
    message = {'type': 'turn.failed', 'error': {'message': '429 rate_limit_exceeded private detail'}}
    stdout = json.dumps(message); metrics = parse_events(stdout)
    details = rejection_details(stdout, '', metrics)
    assert details == {'rejection_codes': ['rate_limit'], 'request_rejected': True}
    # A 429 after streamed work remains unknown and must not be automatically resent.
    stdout = json.dumps({'type': 'item.started', 'item': {'type': 'reasoning'}}) + '\n' + stdout
    assert rejection_details(stdout, '', parse_events(stdout))['request_rejected'] is False
    assert 'private' not in json.dumps(details)
    assert failure_reason('elapsed 142950, trace id abc401def') == 'execution_unknown'


def test_configured_high_survives_retry_for_single_and_cross(tmp_path):
    c = config(tmp_path, retry=True)
    for call, data in [(coach.call_deepseek, report()), (crossmatch.call_deepseek, good_report())]:
        seen = []
        def handle(request):
            seen.append(request)
            return httpx.Response(200, json={'model': c['model'], 'choices': [{'message': {'content': json.dumps(data)},
                'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 100, 'completion_tokens': 50}})
        with httpx.Client(transport=httpx.MockTransport(handle)) as client:
            call(c, {'evidence': {}}, client=client)
        body = json.loads(seen[0].content)
        assert str(seen[0].url) == c['base_url'] + '/chat/completions'
        assert body['reasoning_effort'] == 'high' and body['thinking']['type'] == 'enabled'
        assert body['model'] == c['model'] and body['max_tokens'] > 8000
    assert coach.deepseek_cost(c, {'completion_tokens': 100}) is None


def test_started_legacy_deepseek_keeps_official_channel_and_key(tmp_path):
    (tmp_path / '.env').write_text('DEEPSEEK_LEGACY_API_KEY=legacy-placeholder\n')
    p = tmp_path / 'report/result.json'
    atomic_json(p, {'provider': 'deepseek', 'model_requested': 'deepseek-flash', 'raw_content': '{}'})
    c = report_configuration(tmp_path, config(tmp_path), p)
    assert c['base_url'] == 'https://api.deepseek.com' and c['api_key'] == 'legacy-placeholder'
    assert c['model'] == 'deepseek-flash' and c['reasoning_effort'] is None


def test_paused_service_keeps_new_reports_queued_and_status_read_is_safe(tmp_path, monkeypatch):
    service, job = fixture_job(tmp_path)
    c = config(tmp_path)
    monkeypatch.setattr(service, 'analysis_configuration', lambda: c)
    bp.record_pause(c, {'error_code': 'api_rate_limit', 'failure_reasons': ['quota_or_rate_limit']})
    caller = Mock(); service.caller = caller
    service.process_job(job)
    assert job['status'] == 'queued' and not caller.called
    with TestClient(create_app(tmp_path, service=service, worker=False)) as client:
        status = client.get('/api/status').json()
        assert status['analysis_pause']['reason'] == 'rate_limit'
        assert c['api_key'] not in json.dumps(status)


def test_cross_pause_leaves_pending_work(tmp_path, monkeypatch):
    service, job = fixture_job(tmp_path)
    job['status'] = 'complete'
    job['players'] = [{'steamid': '76561198000000001', 'status': 'complete'}]
    monkeypatch.setattr(service, 'freeze_slump', Mock())
    monkeypatch.setattr(service, 'freeze_blocks', Mock())
    monkeypatch.setattr(service, 'generate_cross_report', Mock(side_effect=bp.AnalysisPaused('wait')))
    service.freeze_conclusions(job)
    service.tick()
    assert read(service.job_path(job['id']))['cross_analysis_pending'] is True


@pytest.mark.parametrize('failure', [httpx.ReadTimeout('private'), httpx.ConnectError('private')])
def test_unknown_http_failure_is_not_replayed(tmp_path, failure):
    c = config(tmp_path); caller = Mock(side_effect=failure)
    dest = tmp_path / 'result.json'
    result = run_report(dest, {'evidence': {}}, {}, c, caller, atomic_json)
    assert result['status'] == 'failed' and result['retryable'] is False and caller.call_count == 1
    run_report(dest, {'evidence': {}}, {}, c, caller, atomic_json)
    assert caller.call_count == 1
    assert 'private' not in dest.read_text()


def test_mixed_stderr_transport_evidence_vetoes_safe_rejection():
    stdout = json.dumps({'type': 'turn.failed', 'error': {'message': '429 rate_limit_exceeded'}})
    assert not rejection_details(stdout, 'stream disconnected: connection timed out', parse_events(stdout))['request_rejected']


def test_cooldown_is_visible_before_releasing_request_slot(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from cs2_coach import reporting, ai_runtime
    observed = []
    @contextmanager
    def slot(c, stop=None):
        with ai_runtime.request_slot(c, stop) as acquired:
            yield acquired
            observed.append(bp.active_pause(c) is not None)
    monkeypatch.setattr(reporting, 'request_slot', slot)
    c = config(tmp_path)
    request = httpx.Request('POST', c['base_url'])
    response = httpx.Response(429, request=request)
    caller = Mock(side_effect=httpx.HTTPStatusError('limit', request=request, response=response))
    result = run_report(tmp_path / 'first/result.json', {'evidence': {}}, {}, c, caller, atomic_json)
    assert result['status'] == 'queued' and observed == [True]
