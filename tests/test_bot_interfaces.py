import json
from unittest.mock import Mock
import pytest
from fastapi.testclient import TestClient
from cs2_coach import codex_qa, crossmatch
from cs2_coach.cross_catalog import catalog
from cs2_coach.service import atomic_json
from cs2_coach.web import create_app
from tests.test_codex_analysis import fixture_match

SID='76561198000000001'


def save(data, name, members, version=None, completed='2026-09-27'):
    atomic_json(data/'reports'/SID/'cross'/name/'result.json',{
        'status':'complete','input_version':version or crossmatch.INPUT_VERSION,'match_ids':members,
        'completed_at':completed,'report':{'summary':'<script>恶意脚本</script>合成报告'},'cost_estimate':123})


def test_catalog_current_windows_latest_and_no_cost(tmp_path):
    blocks=[{'complete':True,'index':1,'match_ids':['a','b']},{'complete':True,'index':2,'match_ids':['c','d']}]
    save(tmp_path,'first',['a','b']);save(tmp_path,'later',['a','b'],completed='2026-09-28')
    save(tmp_path,'other',['c','d']);save(tmp_path,'obsolete',['x','y']);save(tmp_path,'old',['c','d'],version='old')
    rows=catalog(tmp_path,SID,blocks)
    assert len(rows)==2 and rows[0]['completed_at']=='2026-09-28'
    assert 'cost_estimate' not in rows[0]
    assert rows[0]['window_id']!=rows[1]['window_id']


def test_cross_api_pagination_deeplink_and_escaping(tmp_path):
    for n in range(10):service,job=fixture_match(tmp_path,digest=f'{n:064x}')
    with TestClient(create_app(tmp_path,worker=False,service=service)) as client:
        players=client.get('/api/players').json()
        block=next(p for p in players if p['steamid']==SID)['blocks'][0]
        save(service.data,'valid',block['match_ids'])
        response=client.get(f'/api/players/{SID}/cross-reports?limit=1')
        assert response.status_code==200
        rows=response.json();assert len(rows['items'])==1 and rows['next_cursor'] is None
        window=rows['items'][0]['window_id']
        page=client.get(f'/reports/cross/{SID}/{window}')
        assert page.status_code==200 and '<script>恶意' not in page.text
        assert '&lt;script&gt;' in page.text
        assert client.get(f'/api/players/{SID}/cross-reports?cursor=-1').status_code==422
        assert client.get('/api/players/not-an-id/cross-reports').status_code==404
        assert client.post(f'/api/players/{SID}/cross-reports').status_code==405


def fake_codex(monkeypatch, answer=None, tools=False, exit_code=0):
    calls=[]
    def popen(args,**kwargs):
        calls.append((args,kwargs))
        from pathlib import Path
        Path(args[args.index('--output-last-message')+1]).write_text(json.dumps(answer or {'answer':'合成回答','evidence_refs':['one'],'limitations':['样本少']}))
        process=Mock(returncode=exit_code)
        stdout=json.dumps({'type':'turn.completed','usage':{'input_tokens':3}})
        if tools:stdout+='\n'+json.dumps({'type':'item.completed','item':{'type':'command_execution'}})
        process.communicate.return_value=(stdout,'secret stderr')
        return process
    monkeypatch.setattr(codex_qa.subprocess,'Popen',popen)
    return calls


def test_historical_cross_findings_link_only_to_evidenced_actual_accounts(tmp_path):
    identity = '76561198000000009'
    for n in range(10):
        service, _ = fixture_match(tmp_path, digest=f'{n:064x}')
    atomic_json(service.data / 'reference/identities.json', {'aliases': {SID: identity}})
    with TestClient(create_app(tmp_path, worker=False, service=service)) as client:
        profile_url = f'/api/players/{identity}'
        members = client.get(profile_url).json()['blocks'][0]['match_ids']
        path = service.data / 'reports' / identity / 'cross/example/result.json'
        atomic_json(path, {
            'status': 'complete', 'steamid': identity, 'input_version': 'crossmatch_input_v7',
            'match_ids': members, 'evidence': {
                'cross_match_1': {}, 'cross_phase_early': {'data': {'metrics': {
                    'kast': {'orders': [3]}, 'survival_rate': {'orders': [2]}}}}},
            'report': {'repeated': [{'title': '回看交战贡献', 'metric': 'kast',
                       'evidence_ids': ['cross_match_1', 'cross_phase_early', 'cross_match_4']}]},
        })
        url = client.get(profile_url).json()['crossmatch']['url']
        page = client.get(url)
        assert page.is_success and page.text.count('class="cross-sources"') == 1
        for index, key in enumerate(members, start=1):
            assert (f'/#/match/{key}/player/{SID}' in page.text) == (index in (1, 3))
        assert f'/player/{identity}' not in page.text


def test_qa_fixed_sandbox_and_no_secret_env(monkeypatch):
    monkeypatch.setenv('DEEPSEEK_API_KEY','private-test');calls=fake_codex(monkeypatch)
    result=codex_qa.run({'question':'分析CS2','sources':[{'id':'one','data':{}}]})
    assert result['status']=='complete'
    args,kw=calls[0];assert args[args.index('--sandbox')+1]=='read-only'
    assert 'DEEPSEEK_API_KEY' not in kw['env']
    assert 'secret stderr' not in json.dumps(result)
    assert '--ignore-user-config' in args and 'shell_tool' in args


@pytest.mark.parametrize('tools,exit_code',[(True,0),(False,1)])
def test_qa_rejects_tool_or_incomplete_turn(monkeypatch,tools,exit_code):
    calls=fake_codex(monkeypatch,tools=tools,exit_code=exit_code)
    assert codex_qa.run({'question':'CS2','sources':[{'id':'one'}]})['status']=='unknown'
    assert len(calls)==1


def test_qa_rejects_fabricated_reference(monkeypatch):
    fake_codex(monkeypatch,answer={'answer':'x','evidence_refs':['invented'],'limitations':[]})
    assert codex_qa.run({'question':'CS2','sources':[{'id':'one'}]})['status']=='failed'


def test_qa_invalid_input_no_process(monkeypatch):
    calls=fake_codex(monkeypatch)
    with pytest.raises(ValueError):codex_qa.run({'question':'x','sources':[],'shell':'evil'})
    assert calls==[]


def test_qa_timeout_kills_process_group_without_retry(monkeypatch):
    process=Mock(pid=1234,returncode=None)
    process.communicate.side_effect=[codex_qa.subprocess.TimeoutExpired('codex',1), ('','')]
    start=Mock(return_value=process);kill=Mock()
    monkeypatch.setattr(codex_qa.subprocess,'Popen',start)
    monkeypatch.setattr(codex_qa.os,'killpg',kill)
    result=codex_qa.run({'question':'CS2','sources':[]},timeout=1)
    assert result['status']=='unknown'
    start.assert_called_once();kill.assert_called_once_with(1234,codex_qa.signal.SIGKILL)


def test_profile_and_full_review_keep_the_same_facts_actions_and_evidenced_matches(tmp_path):
    for n in range(10):
        service, _ = fixture_match(tmp_path, digest=f'{n:064x}')
    with TestClient(create_app(service=service, worker=False)) as client:
        url = f'/api/players/{SID}'
        members = client.get(url).json()['blocks'][0]['match_ids']
        path = service.data / 'reports' / SID / 'cross/example/result.json'
        metric = {'numerator': 3, 'denominator': 5, 'sample_matches': 2, 'value': 0.6, 'orders': [1, 3]}
        evidence = {'cross_phase_early': {'data': {'metrics': {'opening_duel_win_rate': metric}}}}
        finding = {'title': '首杀对枪', 'observation': '两次从中路先接敌。', 'interpretation': '可调整第一次接敌的位置。',
                   'suggestion': '下场先和队友约好接枪位置。', 'applicability': '仅供开发核查的范围说明',
                   'metric': 'opening_duel_win_rate', 'evidence_ids': ['cross_phase_early', 'cross_match_7'],
                   'claims': [{'evidence_id': 'cross_phase_early', 'path': f'data.metrics.opening_duel_win_rate.{field}',
                               'value': metric[field]} for field in ('numerator', 'denominator', 'sample_matches', 'value')]}
        atomic_json(path, {'status': 'complete', 'steamid': SID, 'input_version': crossmatch.INPUT_VERSION,
                           'match_ids': members, 'report': {'summary': '窗口总结', 'improved': [finding]}, 'evidence': evidence})
        before = path.read_bytes()
        preview = client.get(url).json()['crossmatch']
        page = client.get(preview['url']).text
        for text in ('窗口总结', finding['observation'], finding['suggestion'], '60.0%'):
            assert text in page
        for text in ('适用条件', '分子', '分母', '有样本场数', finding['applicability']):
            assert text not in page
        assert page.count('60.0%') == 1
        links = [f'/#/match/{key}/player/{SID}' for key in members]
        assert [i for i, link in enumerate(links, 1) if link in page] == [1, 3]
        evidence_view = preview['finding_evidence']['improved'][0]
        assert evidence_view['orders'] == [1, 3] and len(evidence_view['facts']) == 1
        assert evidence_view['facts'][0] in page
        assert preview['report']['improved'][0] == finding
        assert path.read_bytes() == before
