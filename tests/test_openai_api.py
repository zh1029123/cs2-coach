"""Responses integration, accounting and durable failure handling; synthetic data only."""
from copy import deepcopy
import json
from unittest.mock import Mock

import httpx
import pytest

from cs2_coach import openai_api as api
from cs2_coach import analysis_backpressure as bp
from cs2_coach.ai_runtime import configuration, configured, public_status, report_configuration
from cs2_coach.analysis_review import INPUT_VERSION, QUALITY_VERSION, model_input
from cs2_coach.coach import CoachReport
from cs2_coach.crossmatch import CrossReport
from cs2_coach.report_schema import strict_schema
from cs2_coach.reporting import run_report, attempt_paths
from cs2_coach.service import RetryUnavailable, atomic_json, read
from tests.test_coach_web import fixture_job
from tests.test_report_contract_v3 import report_v3, coaching_evidence, cross_payload, cross_report


def config(tmp_path=None, **kwargs):
    return {'provider':'openai','model':api.MODEL,'api_key':'synthetic-secret','reasoning_effort':'medium',
            'base_url':'https://api.openai.com/v1','billing':'api_usage',
            **({'request_slots_dir':str(tmp_path/'slots'),'max_concurrency':1} if tmp_path else {}), **kwargs}


def payload():
    return {'input_version':INPUT_VERSION,'quality_version':QUALITY_VERSION,'evidence':coaching_evidence(),
            'base':{'steamid':'76561198000000001'},'source_path':'private/not-sent'}


def response(report=None, **extra):
    return {'id':'resp_synthetic','status':'completed','model':api.MODEL,'service_tier':'default',
            'output':[{'type':'reasoning','summary':[]}, {'type':'message','content':[
                {'type':'output_text','text':json.dumps(report if report is not None else report_v3())}]}],
            'usage':{'input_tokens':1000,'output_tokens':300,'input_tokens_details':{'cached_tokens':200,
                     'cache_write_tokens':100,'cache_write_tokens_details':{'ttl_30m_tokens':100,'ttl_12h_tokens':0}},
                     'output_tokens_details':{'reasoning_tokens':200}}, **extra}


def test_responses_exact_model_medium_strict_output_and_minimized_input():
    sent=[]; p=payload()
    p.update(guidance=["重复注入示例"], retry_hint="修复错误的回合引用")
    before=deepcopy(p)
    def handler(request):
        sent.append(request)
        return httpx.Response(200,json=response())
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result=api.call_openai(config(),p,client)
    assert result['status']=='complete'
    body=json.loads(sent[0].content)
    assert str(sent[0].url)=='https://api.openai.com/v1/responses'
    assert body['model']==api.MODEL and body['reasoning']=={'effort':'medium'}
    assert body['store'] is False and body['service_tier']=='default'
    assert 'tools' not in body and 'previous_response_id' not in body and 'thinking' not in body
    assert body['text']['format']['strict'] is True
    assert body['prompt_cache_options']=={'mode':'explicit','ttl':'30m'}
    assert body['input'][0]['content'][0]['prompt_cache_breakpoint']=={'mode':'explicit'}
    prompt = body['input'][0]['content'][0]['text']
    sent_input = json.loads(body['input'][1]['content'][0]['text'])
    assert sent_input == model_input(p) and 'guidance' not in sent_input
    assert sent_input['retry_hint'] == p['retry_hint']
    assert '控制器确认的计分' in prompt and 'allowed_case_evidence_ids' in prompt
    assert 'replay_check' in prompt and prompt.count('只返回符合 Schema 的 JSON 对象') == 1
    assert p==before and 'synthetic-secret' not in json.dumps(result)
    assert result['usage']['reasoning_output_tokens']==200
    assert result['cost_estimate']['total']==pytest.approx(.00467)


def test_cross_uses_cross_schema_and_quality_contract():
    seen=[]
    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200,json=response(cross_report()))
    source = {**cross_payload(), 'policy': {'limits': '重复配额', 'inputs': '重复描述',
                                          'definitions': {'kast': '口径示例'}}}
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result=api.call_openai(config(report_kind='crossmatch'),source,client)
    assert result['status']=='complete'
    assert 'stable_strengths' in seen[0]['text']['format']['schema']['properties']
    sent_input = json.loads(seen[0]['input'][1]['content'][0]['text'])
    assert 'matches' not in sent_input
    assert sent_input['policy'] == {'definitions': {'kast': '口径示例'}}
    assert set(source['policy']) == {'limits', 'inputs', 'definitions'}
    prompt = seen[0]['input'][0]['content'][0]['text']
    assert '至少两场不同比赛' in prompt and '各至少3场有效样本' in prompt


@pytest.mark.parametrize('model',[CoachReport,CrossReport])
def test_strict_schema_recursively_requires_fields_and_forbids_extras(model):
    def inspect(node):
        if isinstance(node,dict):
            assert 'default' not in node
            if node.get('type')=='object':
                assert node['additionalProperties'] is False
                assert set(node['required'])==set(node.get('properties',{}))
            for value in node.values(): inspect(value)
        elif isinstance(node,list):
            for value in node: inspect(value)
    inspect(strict_schema(model))


def test_cost_counts_reasoning_once_and_cache_reads_writes_separately():
    usage=api.usage_of(response()['usage'])
    assert api.estimate_cost(usage)['output']==.003
    usage.update(input_tokens=12000,cached_input_tokens=4000,cache_write_input_tokens=7000,
                 cache_write_30m_tokens=3000,cache_write_12h_tokens=4000)
    assert api.estimate_cost(usage)['input']==.0299
    assert api.estimate_cost(usage,model='gpt-6.1-sol')['input']==.0299
    short = api.estimate_cost({'input_tokens': 272_000, 'output_tokens': 300})
    long = api.estimate_cost({'input_tokens': 272_001, 'output_tokens': 300})
    assert (short['input'], short['output']) == (.544, .003)
    assert (long['input'], long['output']) == (1.088004, .0045)
    assert api.estimate_cost(usage,model='unknown') is None
    assert api.estimate_cost(usage,service_tier='priority') is None
    assert api.estimate_cost({**usage,'input_tokens':1}) is None


@pytest.mark.parametrize('output,code', [
    ([{'type':'message','content':[{'type':'refusal','refusal':'secret-body'}]}],'api_refused'),
    ([{'type':'function_call','name':'shell','arguments':'secret-body'}],'api_unexpected_output')])
def test_refusals_and_tool_items_are_terminal_and_redacted(output,code):
    with httpx.Client(transport=httpx.MockTransport(lambda req:httpx.Response(200,json=response(output=output)))) as client:
        result=api.call_openai(config(),payload(),client)
    assert result['error_code']==code and result['retryable'] is False
    assert 'secret-body' not in json.dumps(result)


@pytest.mark.parametrize('status,code',[(401,'api_authentication'),(403,'api_authentication'),
                                        (400,'api_configuration'),(404,'api_configuration'),
                                        (503,'api_execution_unknown')])
def test_http_failures_never_persist_upstream_private_body(status,code):
    with httpx.Client(transport=httpx.MockTransport(lambda req:httpx.Response(status,json={'error':{'message':'synthetic-secret'}}))) as client:
        result=api.call_openai(config(),payload(),client)
    assert result['error_code']==code and result['retryable'] is False
    assert 'synthetic-secret' not in json.dumps(result)


@pytest.mark.parametrize('error,kind', [
    (httpx.ConnectTimeout, 'connect_timeout'),
    (httpx.ReadTimeout, 'read_timeout'),
    (httpx.RemoteProtocolError, 'remote_protocol_error'),
])
def test_transport_retry_is_durable_and_stops_after_three_attempts(tmp_path, monkeypatch, error, kind):
    requests=[]; c=config(tmp_path); dest=tmp_path/'r/result.json'
    waits = []
    def wait(last, number, stop):
        waits.append(number)
        assert last['transport_error'] == kind
        assert (tmp_path/'slots/0.lock').exists()
        return True
    monkeypatch.setattr('cs2_coach.reporting.wait_unknown_retry', wait)
    def handler(request):
        requests.append(request)
        assert read(attempt_paths(dest)[-1])['status']=='requesting'
        assert read(dest.parent/'input.json')['evidence']==payload()['evidence']
        raise error('synthetic-secret',request=request)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        caller=lambda cfg,p:api.call_openai(cfg,p,client)
        first=run_report(dest,payload(),{'model_requested':api.MODEL},c,caller,atomic_json)
        again=run_report(dest,payload(),{},c,caller,atomic_json)
    assert first['error_code']==again['error_code']=='api_execution_unknown'
    assert first['transport_error']==again['transport_error']==kind and again['elapsed_seconds'] >= 0
    assert len(requests)==3 and again['unknown_cost_requests']==3 and waits==[2, 3]
    attempts = [read(path) for path in attempt_paths(dest)]
    assert 'transport_retry_authorized' not in attempts[0]
    assert all(row['transport_retry_authorized'] for row in attempts[1:])
    assert 'synthetic-secret' not in dest.read_text()


def test_transport_retry_resumes_a_legacy_failure_then_stops_on_success(tmp_path, monkeypatch):
    dest = tmp_path / 'result.json'
    old = {'status': 'failed', 'provider': 'openai', 'retryable': False, 'attempt_limit': 1,
           'error_code': 'api_execution_unknown', 'error': 'OpenAI连接或超时，结果及费用未知；未自动重发'}
    initial = dest.parent / 'attempts/1.json'
    atomic_json(initial, old)
    atomic_json(dest, old)
    monkeypatch.setattr('cs2_coach.reporting.wait_unknown_retry', Mock(return_value=False))
    caller = Mock(return_value={'status': 'complete'})
    assert run_report(dest, payload(), {}, config(tmp_path), caller, atomic_json)['status'] == 'queued'
    assert not caller.called and len(attempt_paths(dest)) == 1
    monkeypatch.setattr('cs2_coach.reporting.wait_unknown_retry', Mock(return_value=True))
    result = run_report(dest, payload(), {}, config(tmp_path), caller, atomic_json)
    assert result['status'] == 'complete' and result['attempt_count'] == 2 and caller.call_count == 1
    assert read(initial) == old


@pytest.mark.parametrize('record', [
    {'status': 'requesting'},
    {'status': 'failed', 'error_code': 'api_execution_unknown', 'http_status': 503, 'retryable': False},
])
def test_transport_policy_does_not_replay_unknown_process_or_server_failures(tmp_path, record):
    dest = tmp_path / 'result.json'
    atomic_json(dest.parent / 'attempts/1.json', {'provider': 'openai', **record})
    caller = Mock()
    result = run_report(dest, payload(), {}, config(tmp_path), caller, atomic_json)
    assert result['status'] == 'failed' and not caller.called and result['attempt_count'] == 1


def test_openai_rate_limit_shared_cooldown_and_usd_sum(tmp_path,monkeypatch):
    clock=[1000]; monkeypatch.setattr(bp.time,'time',lambda:clock[0])
    c=config(tmp_path); dest=tmp_path/'r/result.json'; counter=[0]
    def handler(request):
        counter[0]+=1
        return httpx.Response(429,headers={'Retry-After':'300'},json={'error':{'code':'rate_limit_exceeded'}}) if counter[0]==1 else httpx.Response(200,json=response())
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        caller=lambda cfg,p:api.call_openai(cfg,p,client)
        first=run_report(dest,payload(),{},c,caller,atomic_json)
        assert first['status']=='queued'
        assert bp.active_pause(c)['until']==1300
        other=run_report(tmp_path/'other/result.json',payload(),{},c,caller,atomic_json)
        assert other['status']=='queued' and counter[0]==1
        clock[0]=1301
        result=run_report(dest,payload(),{},c,caller,atomic_json)
    assert result['status']=='complete' and result['attempt_count']==2
    assert result['unknown_cost_requests']==0
    assert result['cost_estimate']['currency']=='USD'
    assert result['cost_estimate']['total']==pytest.approx(.00467)


def test_preflight_no_model_generation_and_runtime_safe_status(tmp_path):
    (tmp_path/'.env').write_text('COACH_ANALYSIS_PROVIDER=openai\nOPENAI_API_KEY=synthetic-secret\n')
    c=configuration(tmp_path)
    assert c['model']=='gpt-6.2-sol' and c['reasoning_effort']=='medium' and configured(c)
    assert 'synthetic-secret' not in json.dumps(public_status(c))
    requests=[]
    def handler(req):
        requests.append(req)
        return httpx.Response(200,json={'id':api.MODEL})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert api.preflight_openai(c,client)
    assert requests[0].method=='GET'
    assert str(requests[0].url).endswith('/models/'+api.MODEL)


def test_openai_production_never_restarts_legacy_codex_or_sends_key_to_changed_route(tmp_path):
    dest=tmp_path/'old/result.json'; dest.parent.mkdir()
    atomic_json(dest,{'provider':'codex','raw_content':'{}'})
    with pytest.raises(ValueError,match='仅使用GPT API'):
        report_configuration(tmp_path,config(tmp_path),dest)
    atomic_json(dest,{'provider':'openai','api_base_url':'https://other.example/v1'})
    with pytest.raises(ValueError,match='原OpenAI通道'):
        report_configuration(tmp_path,config(tmp_path),dest)

    atomic_json(dest,{'provider':'openai','model_requested':'gpt-6.1-sol','reasoning_effort':'medium'})
    assert report_configuration(tmp_path,config(tmp_path),dest)['model']=='gpt-6.1-sol'


def test_legacy_report_leaves_queue_without_rewriting_attempts(tmp_path):
    caller = Mock()
    service, job = fixture_job(tmp_path, caller)
    (tmp_path / '.env').write_text('COACH_ANALYSIS_PROVIDER=openai\nOPENAI_API_KEY=synthetic-secret\n')
    sid = "76561198000000001"
    job["players"] = [{"steamid": sid, "name": "P0", "status": "queued"}]
    path = service.job_path(job["id"])
    atomic_json(path, job)
    dest = service.report_path(job, sid)
    saved = {"status": "failed", "provider": "deepseek", "raw_content": "{}"}
    atomic_json(dest, saved)
    attempt = dest.parent / "attempts/1.json"
    atomic_json(attempt, saved)
    marker = service.retry_marker(job, sid)
    atomic_json(marker, {"count": 1})
    service.tick()
    current = read(path)
    assert current["status"] == "failed"
    assert current["players"][0]["retry_blocked"] == "incompatible_provider"
    assert not current.get("cross_analysis_pending")
    assert read(dest) == read(attempt) == saved and read(marker)["count"] == 1
    assert not caller.called
    with pytest.raises(RetryUnavailable, match="独立新版本|新建独立版本"):
        service.grant_retry(job["id"], sid)
    assert read(marker)["count"] == 1


def test_content_repair_bounded_three_charged_requests_usd_aggregated(tmp_path):
    c=config(tmp_path); dest=tmp_path/'r/result.json'
    with httpx.Client(transport=httpx.MockTransport(lambda req:httpx.Response(200,json=response({})))) as client:
        call=Mock(side_effect=lambda cfg,p:api.call_openai(cfg,p,client))
        result=run_report(dest,payload(),{},c,call,atomic_json)
    assert result['status']=='failed' and result['attempt_count']==call.call_count==3
    assert result['cost_estimate']['total']==pytest.approx(3*.00467)
    assert read(dest.parent/'attempts/2-input.json')['retry_hint']


@pytest.mark.parametrize('raw_usage',[None,{}, {'input_tokens':100}, {'input_tokens':True,'output_tokens':1}])
def test_missing_or_invalid_usage_is_unknown_cost_not_free(tmp_path,raw_usage):
    c=config(tmp_path); dest=tmp_path/'r/result.json'
    with httpx.Client(transport=httpx.MockTransport(lambda req:httpx.Response(200,json=response(usage=raw_usage)))) as client:
        result=run_report(dest,payload(),{},c,lambda cfg,p:api.call_openai(cfg,p,client),atomic_json)
    assert result['status']=='complete' and result['cost_estimate'] is None
    assert result['unknown_cost_requests']==1


def test_experiment_pins_endpoint_and_never_uses_codex_quota(tmp_path):
    from cs2_coach.experiments import run_experiment
    from tests.test_codex_analysis import fixture_match,success
    service,job=fixture_match(tmp_path)
    (tmp_path/'.env').write_text('OPENAI_API_KEY=synthetic-secret\nCOACH_OPENAI_BASE_URL=https://first.example/v1\n')
    quota=Mock(side_effect=AssertionError('API must not inspect Codex quota'))
    call=Mock(side_effect=success)
    trial=run_experiment(tmp_path,service.data,[job['id']],'openai','api-trial',caller=call,quota_reader=quota)
    assert trial['api_base_url']=='https://first.example/v1'
    assert call.call_count==2 and not quota.called
    (tmp_path/'.env').write_text('OPENAI_API_KEY=synthetic-secret\nCOACH_OPENAI_BASE_URL=https://second.example/v1\n')
    with pytest.raises(ValueError,match='端点已变化'):
        run_experiment(tmp_path,service.data,[job['id']],'openai','api-trial',caller=call,quota_reader=quota)
    assert call.call_count==2


def test_public_job_keeps_usd_separate_from_cny(tmp_path):
    from tests.test_codex_analysis import fixture_match
    service,job=fixture_match(tmp_path)
    p=job['players'][0]
    atomic_json(service.report_path(job,p['steamid']),{'status':'complete','parsed_run':'run','report':{},
                'cost_estimate':{'currency':'USD','total':.125},'unknown_cost_requests':0})
    costs=service.public_job(job)['cost_estimate']
    assert costs['usd_total']==.125 and costs['off_peak']==costs['peak']==0


def test_incomplete_unknown_cause_does_not_retry_as_length():
    with httpx.Client(transport=httpx.MockTransport(lambda req:httpx.Response(200,json=response(
            status='incomplete',incomplete_details={'reason':'content_filter'})))) as client:
        result=api.call_openai(config(),payload(),client)
    assert result['error_code']=='api_incomplete' and result['retryable'] is False
