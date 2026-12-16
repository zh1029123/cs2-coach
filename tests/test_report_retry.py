import json
from unittest.mock import Mock

import pytest

from cs2_coach.coach import decode_report, call_deepseek
from cs2_coach.reporting import run_report
from cs2_coach.service import atomic_json, read


def value():
    f = {'category': 'aim', 'title': '优势', 'detail': '说明', 'evidence_ids': ['metric'], 'confidence': 'supported'}
    return {'summary': '总结', 'strengths': [f], 'improvements': [f],
            'training': [{'title': '训练', 'exercise': '方法', 'next_match_check': '观察', 'evidence_ids': ['metric']}],
            'cases': [{'title': '案例', 'observation': '事实', 'suggestion': '建议', 'evidence_id': 'r1'}]*2,
            'limitations': ['单局']}


def payload():
    return {'evidence': {'metric': {}, 'r1': {'round': 1}}}


def test_extra_fields_allowed_but_citations_bounded():
    v = value(); v['rounds_played'] = 23
    v['strengths'] *= 4
    v['strengths'][0]['evidence_ids'] = [f'e{i}' for i in range(9)]
    evidence = {**payload()['evidence'], **{f'e{i}': {} for i in range(9)}}
    result = decode_report(json.dumps(v), evidence)
    assert result['error_code'] == 'invalid_schema'
    v['strengths'][0]['evidence_ids'] = ['e0', 'e8']
    result = decode_report(json.dumps(v), evidence)
    assert result['status'] == 'complete'
    assert 'rounds_played' not in result['report']
    del evidence['e8']
    assert decode_report(json.dumps(v), evidence)['error_code'] == 'invalid_evidence'


@pytest.mark.parametrize('content,finish,code', [('{}', 'length', 'output_incomplete'),
                                               ('{"broken":', 'stop', 'invalid_json'),
                                               ('{}', 'stop', 'invalid_schema')])
def test_specific_failures(content, finish, code):
    assert decode_report(content, {}, finish)['error_code'] == code


def execute(tmp_path, caller, stop=None):
    return run_report(tmp_path/'result.json', payload(), {'steamid':'test'}, {'model':'test'}, caller, atomic_json, stop)


def test_failure_retries_once_and_preserves_both_costs(tmp_path):
    cost = {'off_peak': .01, 'peak': .02}
    caller = Mock(side_effect=[{'status':'failed','error':'bad','cost_estimate':cost},
                               {'status':'complete','report':value(),'cost_estimate':cost}])
    result = execute(tmp_path, caller)
    assert caller.call_count == 2 and result['attempt_count'] == 2
    assert caller.call_args_list[1].args[0]['retry']
    assert result['cost_estimate']['off_peak'] == .02
    assert read(tmp_path/'attempts/1.json')['status'] == 'failed'
    execute(tmp_path, caller)
    assert caller.call_count == 2


def test_failure_retries_twice_then_stops(tmp_path):
    """用户已授权：首次失败后最多再重试两次（总共三次请求），之后不再重发。"""
    caller=Mock(return_value={'status':'failed','error':'bad'})
    assert execute(tmp_path,caller)['status']=='failed'
    execute(tmp_path,caller)
    assert caller.call_count==3
    assert read(tmp_path/'attempts/3.json')['status']=='failed'


def test_legacy_report_locally_recovered_without_request(tmp_path):
    v=value();v['rounds_played']=2
    old={'status':'failed','raw_content':json.dumps(v),'finish_reason':'stop',**payload()}
    atomic_json(tmp_path/'result.json',old)
    caller=Mock()
    assert execute(tmp_path,caller)['status']=='complete'
    caller.assert_not_called()
    assert read(tmp_path/'attempts/1.json')=={**old,'attempt':1}


def test_legacy_invalid_evidence_has_two_remaining_requests(tmp_path):
    v=value();v['strengths'][0]['evidence_ids']=['missing']
    atomic_json(tmp_path/'result.json',{'status':'failed','raw_content':json.dumps(v),'finish_reason':'stop',**payload()})
    caller=Mock(return_value={'status':'failed','error':'bad'})
    execute(tmp_path,caller);execute(tmp_path,caller)
    assert caller.call_count==2


def test_unknown_in_flight_request_is_not_reissued(tmp_path):
    atomic_json(tmp_path/'attempts/1.json',{'status':'requesting'})
    caller=Mock()
    assert execute(tmp_path,caller)['error_code']=='interrupted_unknown'
    caller.assert_not_called()


def test_persisted_response_recovers_after_crash_before_publication(tmp_path):
    atomic_json(tmp_path/'attempts/1.json',{'status':'failed','error':'bad'})
    atomic_json(tmp_path/'attempts/2.json',{'status':'complete','report':value()})
    caller=Mock()
    assert execute(tmp_path,caller)['status']=='complete'
    caller.assert_not_called()


def test_retry_hint_names_the_invented_evidence_ids(tmp_path):
    """重试时点名上一次编造的编号，避免同样的错误再犯一次。"""
    bad = value()
    bad['strengths'][0]['evidence_ids'] = ['metric_accuracy_by_weapon']
    atomic_json(tmp_path/'attempts/1.json', {'status': 'failed', 'error_code': 'invalid_evidence',
                                             'raw_content': json.dumps(bad),
                                             'evidence': {'metric_accuracy': {'round': None}}})
    caller = Mock(return_value={'status': 'complete', 'report': value()})
    result = execute(tmp_path, caller)
    sent = caller.call_args.args[1]
    assert 'metric_accuracy_by_weapon' in sent['retry_hint']
    assert 'allowed_case_evidence_ids' in sent['retry_hint']
    assert result['attempt_count'] == 2 and result['status'] == 'complete'
    assert read(tmp_path/'attempts/2-input.json')['retry_hint'] == sent['retry_hint']


def test_graceful_stop_between_requests_preserves_remaining_retry(tmp_path):
    from threading import Event
    stop=Event()
    def failed(*args):
        stop.set();return {'status':'failed','error':'bad'}
    first=Mock(side_effect=failed)
    assert execute(tmp_path,first,stop)['status']=='queued'
    second=Mock(return_value={'status':'complete','report':value()})
    assert execute(tmp_path,second)['status']=='complete'
    assert first.call_count==second.call_count==1


def test_retry_disables_thinking_and_still_validates_response():
    import httpx
    seen=[]
    def handler(req):
        seen.append(json.loads(req.content))
        return httpx.Response(200,json={'choices':[{'finish_reason':'stop','message':{'content':json.dumps(value())}}]})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result=call_deepseek({'model':'deepseek-flash','api_key':'dummy','retry':True},payload(),client)
    assert result['status']=='complete'
    assert seen[0]['thinking']=={'type':'disabled'} and seen[0]['max_tokens']==8000
