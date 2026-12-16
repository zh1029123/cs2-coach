from pathlib import Path
import pytest
from cs2_coach import codex_query


def test_query_enables_shell_without_changing_existing_report_runner(tmp_path):
    args=codex_query.query_command(tmp_path)
    assert '--sandbox' not in args
    assert 'default_permissions="coach-query"' in args
    assert args[args.index('shell_tool')-1]=='--enable'
    assert args[args.index('multi_agent')-1]=='--disable'
    assert args[args.index('--cd')+1]==str(codex_query.PROJECT)
    profile=next(x for x in args if x.startswith('permissions.coach-query='))
    assert 'network={enabled=false}' in profile
    assert '/data/parsed' in profile
    assert '/.codex' not in profile
    assert '"write"' not in profile


def test_unapproved_payload_cannot_select_paths_or_commands():
    with pytest.raises(ValueError):codex_query.run({'question':'x','sources':[], 'cwd':'/'})
    with pytest.raises(ValueError):codex_query.run({'question':'x','sources':[{'id':'project','data':{'mode':'anything'}}]})


def test_query_accepts_read_tools_and_rejects_escaping_evidence(monkeypatch):
    import json
    from unittest.mock import Mock
    calls=[]
    answer={'answer':'已查询已有比赛。','evidence_refs':['src/cs2_coach/web.py'],'limitations':[]}
    def popen(args,**kw):
        calls.append(kw)
        Path(args[args.index('--output-last-message')+1]).write_text(json.dumps(answer))
        p=Mock(returncode=0)
        p.communicate.return_value=('\n'.join(json.dumps(e) for e in [
            {'type':'item.completed','item':{'type':'command_execution'}},
            {'type':'turn.completed','usage':{'input_tokens':3}}]),'private stderr')
        return p
    monkeypatch.setattr(codex_query.subprocess,'Popen',popen)
    monkeypatch.setenv('DEEPSEEK_API_KEY','private-key')
    payload={'question':'所有比赛统计','sources':[{'id':'project','data':{'mode':'project-query-v1'}}]}
    result=codex_query.run(payload)
    assert result['status']=='complete' and result['tool_count']==1
    assert 'DEEPSEEK_API_KEY' not in calls[0]['env']
    assert 'private stderr' not in json.dumps(result)
    answer['evidence_refs']=['../../.codex/auth.json']
    assert codex_query.run(payload)['status']=='failed'
