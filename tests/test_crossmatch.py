"""跨场问题汇总：窗口指纹、输入组装、校验与自动生成纪律。"""

import json
from pathlib import Path

import pytest

from cs2_coach import crossmatch
from cs2_coach.blocks import _period
from cs2_coach.coordination import POLICY as COORDINATION_POLICY
from cs2_coach.service import Service, atomic_json, read
from cs2_coach.splits import POLICY as SPLIT_POLICY


def row(order, rating=1.0, adr=80.0, wins=6):
    match_id = f"{order:064x}"
    return {'match_id': match_id, 'outcome': 'win', 'parsed': '/tmp/run', 'analysis_id': 'run-1',
            'match': {'map_name': 'de_mirage'},
            'stats': {'local_rating': {'value': rating}, 'rws': {'value': 10.0}, 'adr': adr,
                      'k': 15, 'd': 12, 'a': 4, 'rounds_played': 20},
            'features': {'splits': {'policy': SPLIT_POLICY, 'buckets': {'ct': {'status': 'available', 'rounds': 10, 'wins': wins,
                                                        'kills': 12, 'deaths': 8, 'assists': 2,
                                                        'live_damage': 900, 'opening_kills': 2}}}}}


def block(rows, index=1, frozen=True):
    match_ids = [entry['match_id'] for entry in rows]
    return {'index': index, 'match_ids': match_ids, 'identity': 'me',
            'period': _period(rows), 'frozen_at': '2026-09-21T00:00:00+00:00' if frozen else None,
            'honors': {'mvp': 2, 'slump': 1},
            'totals': {'rating': {'value': 1.1}, 'rws': {'value': 11.0}},
            'detail': [{'match_id': entry['match_id'], 'mvp': order_index == 0, 'slump': False}
                       for order_index, entry in enumerate(rows)]}


def test_window_id_is_stable_and_changes_with_members_or_prompt():
    members = [f'{n:064x}' for n in range(10)]
    first = crossmatch.window_id('me', members)
    assert first == crossmatch.window_id('me', members)
    assert first != crossmatch.window_id('me', members[:-1])
    assert first != crossmatch.window_id('me', members, prompt_version='crossmatch-9.9.9')
    assert first != crossmatch.window_id('other', members)


def test_build_input_carries_window_matches_and_splits():
    rows = [row(order) for order in range(1, 11)]
    rows[0]['features']['survival_rate'] = {'numerator': 8, 'denominator': 20, 'value': 0.4}
    payload = crossmatch.build_input(rows, block(rows), names={'me': '我'})
    assert payload['window']['matches'] == 10
    assert payload['window']['match_ids'] == [entry['match_id'] for entry in rows]
    assert [item['order'] for item in payload['matches']] == list(range(1, 11))
    assert payload['matches'][0]['map'] == 'de_mirage' and payload['matches'][0]['outcome'] == 'win'
    assert payload['splits']['ct']['rounds'] == 100 and payload['splits']['ct']['wins'] == 60
    assert payload['allowed_evidence_ids'] == sorted(set(payload['evidence']) - {'cross_splits'})
    assert {f'cross_match_{n}' for n in range(1, 11)} <= set(payload['evidence'])
    assert 'cross_window' in payload['evidence'] and 'cross_splits' in payload['evidence']
    assert set(payload['matches'][0]['metrics']) == {
        'traded_death_rate', 'opening_duel_win_rate', 'utility', 'survival_rate', 'kast', 'sniper'}
    assert payload['matches'][0]['metrics']['survival_rate'] == {
        'label': '回合结束时存活率', 'definition': payload['policy']['definitions']['survival_rate'],
        'numerator': 8, 'denominator': 20, 'value': 0.4}
    assert '不是残局存活率' in payload['policy']['definitions']['survival_rate']


def test_build_input_skips_members_without_rows_but_keeps_window_order():
    rows = [row(order) for order in range(1, 11)]
    payload = crossmatch.build_input(rows[:9], block(rows), names={})
    assert payload['window']['matches'] == 10      # 窗口本身是十场
    assert payload['window']['rows'] == 9          # 其中九场有数据
    assert len(payload['matches']) == 9


def save_coordination(run, match_id, pairs, account='me'):
    atomic_json(run / 'coordination_v1.json', {'source_demo_sha256': match_id, 'parsed_run': run.name,
                                             'policy': COORDINATION_POLICY, 'players': {account: {'pairs': pairs}}})


def test_coordination_summary_adds_counts_and_averages_share(tmp_path):
    service = type('S', (), {'data': tmp_path})()
    for order, same_tier_rounds in ((1, 5), (2, 7)):
        run = tmp_path / f'run{order}'
        run.mkdir()
        save_coordination(run, f'{order:064x}', {'mate': {
            'trade': {'mate_died_i_traded': {'opportunities': 4, 'successes': 1},
                      'i_died_mate_traded': {'opportunities': 3, 'successes': 2}},
            'flash': {'i_flashed_for_mate_kill': 2, 'follow_up_kills_after_mate_flash': 1},
            'two_v_n': {'entries': 2, 'wins': 1, 'sampled_rounds': 10},
            'space': {'focus_fire_events': 3, 'mate_retaliations': 5},
            'economy': {'same_tier_rounds': same_tier_rounds, 'sampled_rounds': 10}}})
    rows = [{'match_id': f'{n:064x}', 'parsed': str(tmp_path / f'run{n}'), 'stats': {}, 'features': {}}
            for n in (1, 2)]
    summary = crossmatch.summarize_coordination(service, rows, 'me', {'mate': '队友A'})['mate']
    assert summary['name'] == '队友A'
    assert summary['trade_given_chances'] == 8 and summary['trade_given_success'] == 2
    assert summary['trade_given_rate'] == 0.25
    assert summary['focus_fire'] == 6 and summary['retaliations'] == 10
    assert summary['same_tier_share'] == 0.6


def test_coordination_economy_share_weights_sampled_rounds(tmp_path):
    service = type('S', (), {'data': tmp_path})()
    for order, (matching, rounds) in enumerate(((1, 5), (9, 15)), start=1):
        run = tmp_path / f'run{order}'
        run.mkdir()
        save_coordination(run, f'{order:064x}', {'mate': {
            'economy': {'same_tier_rounds': matching, 'sampled_rounds': rounds}}})
    rows = [{'match_id': f'{n:064x}', 'parsed': str(tmp_path / f'run{n}'), 'stats': {}, 'features': {}}
            for n in (1, 2)]
    summary = crossmatch.summarize_coordination(service, rows, 'me', {})['mate']
    assert summary['same_tier_sampled_rounds'] == 20
    assert summary['same_tier_rounds'] == 10
    assert summary['same_tier_share'] == 0.5


def test_previous_report_titles_are_not_sent_back_as_evidence(tmp_path):
    rows = [row(1)]
    run = tmp_path / 'run'
    run.mkdir()
    rows[0]['parsed'] = str(run)
    report = tmp_path / 'reports' / rows[0]['match_id'] / 'ai' / 'run-1' / 'me' / 'result.json'
    atomic_json(report, {'status': 'complete', 'report': {
        'improvements': [{'title': f'问题{n}'} for n in range(1, 5)]}})
    payload = crossmatch.build_input(rows, block(rows), names={})
    assert not any(key.startswith('cross_previous_') for key in payload['evidence'])
    assert '问题1' not in json.dumps(payload, ensure_ascii=False)


def good_report(evidence_ids=('cross_match_1', 'cross_match_2')):
    return {'summary': '这十场里补枪偏慢，最近几场有改善。',
            'repeated': [{'title': '补枪慢', 'detail': '第 2、5、7 场都有机会没补上。',
                          'evidence_ids': list(evidence_ids)}],
            'improved': [{'title': '首杀更稳', 'detail': '后半段首杀成功率提高。',
                          'evidence_ids': list(evidence_ids)}],
            'next_window': [{'title': '继续练补枪', 'detail': '下一组比赛盯补枪机会。',
                             'evidence_ids': list(evidence_ids)}],
            'limitations': ['样本只有 10 场。']}


def test_validate_report_accepts_good_and_rejects_bad():
    evidence = {'cross_window': {}, 'cross_match_1': {'data': {'match_id': 'one'}}, 'cross_match_2': {'data': {'match_id': 'two'}}}
    assert crossmatch.validate_report(good_report(), evidence)['summary'].startswith('这十场')
    with pytest.raises(ValueError, match='不存在'):
        crossmatch.validate_report(good_report(('cross_match_9',)), evidence)
    leaked = good_report()
    leaked['repeated'][0]['detail'] = '和 metric_trade_kill_rate 一起看'
    with pytest.raises(ValueError, match='内部字段名'):
        crossmatch.validate_report(leaked, evidence)
    misleading = good_report()
    misleading['repeated'][0]['title'] = '残局存活率偏低'
    with pytest.raises(ValueError, match='没有分级残局'):
        crossmatch.validate_report(misleading, evidence)
    weak_improvement = good_report()
    weak_improvement['improved'][0]['evidence_ids'] = ['cross_match_2']
    with pytest.raises(ValueError, match='已改善项必须引用前后两场'):
        crossmatch.validate_report(weak_improvement, evidence)
    too_many = good_report()
    too_many['repeated'] = [{**too_many['repeated'][0], 'title': f'问题{n}'} for n in range(4)]
    with pytest.raises(Exception):
        crossmatch.validate_report(too_many, evidence)


def test_run_report_retries_once_then_keeps_result(tmp_path):
    destination = tmp_path / 'cross' / 'w1' / 'result.json'
    payload = {'evidence': {'cross_window': {}, 'cross_match_1': {'data': {'match_id': 'one'}}, 'cross_match_2': {'data': {'match_id': 'two'}}}, 'allowed_evidence_ids': ['cross_window']}
    calls = []

    def caller(config, request):
        calls.append(config)
        if len(calls) == 1:
            return {'status': 'failed', 'error_code': 'invalid_json', 'error': 'JSON 损坏', 'raw_content': '{'}
        return {**crossmatch.decode_report(json.dumps(good_report()), request['evidence']), 'usage': {}}

    result = crossmatch.run_report(destination, payload, {'steamid': 'me'}, {'model': 'deepseek-flash'},
                                   caller, atomic_json)
    assert result['status'] == 'complete' and result['attempt_count'] == 2
    assert len(calls) == 2 and calls[1]['retry'] is True
    assert read(destination)['status'] == 'complete'
    assert (destination.parent / 'attempts' / '2-input.json').exists()
    # 已经有完整结果：再次调用不会发请求
    crossmatch.run_report(destination, payload, {'steamid': 'me'}, {'model': 'deepseek-flash'},
                          caller, atomic_json)
    assert len(calls) == 2


def test_run_report_never_resends_an_unknown_request(tmp_path):
    destination = tmp_path / 'cross' / 'w2' / 'result.json'
    atomic_json(destination.parent / 'attempts' / '1.json', {'status': 'requesting', 'attempt': 1})
    calls = []
    result = crossmatch.run_report(destination, {'evidence': {}}, {'steamid': 'me'},
                                   {'model': 'deepseek-flash'}, lambda *_: calls.append(1), atomic_json)
    assert calls == [] and result['status'] == 'failed'
    assert result['error_code'] == 'interrupted_unknown'


def test_run_report_stops_after_three_attempts(tmp_path):
    destination = tmp_path / 'cross' / 'w3' / 'result.json'
    for number in range(1, 4):
        atomic_json(destination.parent / 'attempts' / f'{number}.json',
                    {'status': 'failed', 'attempt': number, 'error_code': 'invalid_json'})
    calls = []
    result = crossmatch.run_report(destination, {'evidence': {}}, {'steamid': 'me'},
                                   {'model': 'deepseek-flash'}, lambda *_: calls.append(1), atomic_json)
    assert calls == [] and result['status'] == 'failed'


def test_generate_cross_report_skips_without_api_key_or_complete_result(tmp_path, monkeypatch):
    service = Service(tmp_path, caller=lambda *_: None)
    monkeypatch.setattr(service, 'identity_names', lambda: {})
    monkeypatch.setattr('cs2_coach.blocks.collect_pairs', lambda *_, **__: [])
    assert service.generate_cross_report('me', {'api_key': ''}) == []
    assert service.generate_cross_report('me', {'api_key': 'x'}) == []      # 没有完整块


def test_generate_cross_report_does_not_resend_or_repeat(tmp_path, monkeypatch):
    service = Service(tmp_path, caller=lambda *_: None)
    rows = [row(order) for order in range(1, 11)]
    pairs = [({'id': entry['match_id']}, entry) for entry in rows]
    monkeypatch.setattr(service, 'identity_names', lambda: {})
    monkeypatch.setattr('cs2_coach.blocks.collect_pairs', lambda *_, **__: pairs)
    calls = []
    monkeypatch.setattr('cs2_coach.crossmatch.call_deepseek', lambda config, payload: (
        calls.append(payload) or {**crossmatch.decode_report(json.dumps(good_report()), payload['evidence']),
                                  'usage': {}}))
    service.generate_cross_report('me', {'api_key': 'x', 'model': 'deepseek-flash'})
    assert len(calls) == 1
    # 已完成：不再请求
    service.generate_cross_report('me', {'api_key': 'x', 'model': 'deepseek-flash'})
    assert len(calls) == 1
    stored = list((tmp_path / 'data' / 'reports' / 'me' / 'cross').glob('*/result.json'))
    assert stored and read(stored[0])['status'] == 'complete'
    monkeypatch.setattr(crossmatch, 'PROMPT_VERSION', 'crossmatch-new-prompt')
    service.generate_cross_report('me', {'api_key': 'x', 'model': 'deepseek-flash'})
    assert len(calls) == 1  # 提示词升级不能让旧窗口自动重新收费。


def test_automatic_window_keeps_unknown_attempt_after_prompt_update(tmp_path, monkeypatch):
    service = Service(tmp_path)
    entries = [row(order) for order in range(1, 11)]
    pairs = [({'id': entry['match_id']}, entry) for entry in entries]
    monkeypatch.setattr('cs2_coach.blocks.collect_pairs', lambda *_, **__: pairs)
    monkeypatch.setattr(service, 'identity_names', lambda: {})
    members = [entry['match_id'] for entry in entries]
    window = crossmatch.window_id('me', members, prompt_version='crossmatch-1.5.0')
    destination = crossmatch.result_path(service.data, 'me', window)
    attempt = destination.parent / 'attempts/1.json'
    atomic_json(attempt, {'status': 'requesting', 'attempt': 1, 'match_ids': members,
                          'prompt_version': 'crossmatch-1.5.0'})
    original = attempt.read_bytes()

    def unexpected_request(*_):
        pytest.fail('提示词升级后重发了结果未知的报告')

    monkeypatch.setattr(crossmatch, 'call_deepseek', unexpected_request)
    assert service.generate_cross_report('me', {'api_key': 'x', 'model': 'deepseek-flash'}) == [window]
    assert attempt.read_bytes() == original
    assert read(destination)['error_code'] == 'interrupted_unknown'


def test_automatic_cross_reports_only_generate_the_triggering_complete_block(tmp_path, monkeypatch):
    service = Service(tmp_path)
    entries = [row(order) for order in range(1, 23)]
    pairs = [({'id': entry['match_id']}, entry) for entry in entries]
    monkeypatch.setattr('cs2_coach.blocks.collect_pairs', lambda *_, **__: pairs)
    monkeypatch.setattr(service, 'identity_names', lambda: {})
    monkeypatch.setattr(service, 'analysis_configuration', lambda: {'api_key': 'x', 'model': 'deepseek-flash'})
    monkeypatch.setattr(service, 'check_analysis', lambda _: None)
    requested = []

    def collect(_config, payload):
        requested.append(tuple(payload['window']['match_ids']))
        return {'status': 'complete', 'report': good_report()}

    monkeypatch.setattr(crossmatch, 'call_deepseek', collect)
    job = {'parsed': 'synthetic', 'players': [{'steamid': 'me', 'status': 'complete'}]}
    assert service.generate_cross_reports({**job, 'id': entries[21]['match_id']})
    assert requested == []
    assert service.generate_cross_reports({**job, 'id': entries[18]['match_id']})
    assert requested == [tuple(entry['match_id'] for entry in entries[10:20])]
    assert service.generate_cross_reports({**job, 'id': entries[19]['match_id']})
    assert len(requested) == 1


def test_generation_skips_incomplete_features_and_keeps_the_unrelated_third_window(tmp_path, monkeypatch):
    from tests.test_blocks import archived_windows

    service, account, ids, files = archived_windows(tmp_path)
    files[4].unlink()
    atomic_json(files[14], {'players': []})
    requested = []

    def run(_destination, payload, metadata, *_):
        requested.append((metadata['block_index'], tuple(item['match_id'] for item in payload['matches'])))
        return {'status': 'complete'}

    monkeypatch.setattr(crossmatch, 'run_report', run)
    config = {'model': 'synthetic'}
    assert service.generate_cross_report(account, config, only_match_ids={tuple(ids[:10]), tuple(ids[10:20])}) == []
    assert requested == []
    assert service.generate_cross_report(account, config, trigger_match_id=ids[25]) == [
        crossmatch.window_id(account, ids[20:])]
    assert requested == [(3, tuple(ids[20:]))]


def test_worker_keeps_complete_window_pending_until_features_return(tmp_path, monkeypatch):
    from tests.test_blocks import archived_windows

    service, account, ids, files = archived_windows(tmp_path)
    job = read(service.job_path(ids[9]))
    job["cross_analysis_pending"] = True
    atomic_json(service.job_path(job["id"]), job)
    feature = read(files[4])
    files[4].unlink()
    monkeypatch.setattr(service, "analysis_configuration", lambda: {"model": "synthetic"})
    monkeypatch.setattr(service, "check_analysis", lambda _: None)
    requested = []

    def run(destination, payload, metadata, *_):
        requested.append(metadata["match_ids"])
        result = {**metadata, "status": "complete"}
        atomic_json(destination, result)
        return result

    monkeypatch.setattr(crossmatch, "run_report", run)
    service.process(job, should_yield=lambda: False)
    waiting = read(service.job_path(job["id"]))
    assert waiting["cross_analysis_pending"] and requested == []
    assert waiting["cross_analysis"]["identities"][account] == {"status": "waiting", "reason": "missing_features"}
    atomic_json(files[4], feature)
    service.process(job, should_yield=lambda: False)
    assert "cross_analysis_pending" not in read(service.job_path(job["id"]))
    assert requested == [ids[:10]]
    files[4].unlink()
    assert service.generate_cross_reports(job)
    assert requested == [ids[:10]]


def test_completed_windows_are_read_once_and_never_recharged(tmp_path, monkeypatch):
    from cs2_coach import service as service_module
    from cs2_coach import blocks
    service = Service(tmp_path)
    entries = [row(order) for order in range(1, 31)]
    pairs = [({'id': entry['match_id']}, entry) for entry in entries]
    monkeypatch.setattr(blocks, 'collect_pairs', lambda *_, **__: pairs)
    monkeypatch.setattr(service, 'identity_names', lambda: {})
    for block in blocks.build_blocks(pairs):
        atomic_json(service.data / 'reports/me/cross' / str(block['index']) / 'result.json',
                    {'status': 'complete', 'match_ids': block['match_ids']})
    reads = []
    original_read = service_module.read
    def counted_read(path):
        if Path(path).name == 'result.json':
            reads.append(path)
        return original_read(path)
    monkeypatch.setattr(service_module, 'read', counted_read)
    def unexpected_request(*_):
        pytest.fail('Completed history must not call AI')
    monkeypatch.setattr(crossmatch, 'call_deepseek', unexpected_request)
    assert service.generate_cross_report('me', {'api_key': 'dummy'}) == []
    assert len(reads) == len(set(reads)) == 3


def test_verified_phase_claim_cites_the_matches_that_contributed_to_its_own_metric():
    ref = "cross_phase_late"
    metric = "opening_duel_win_rate"
    evidence = {ref: {"data": {"metrics": {metric: {"value": .5, "orders": [6, 9]}}}}}
    item = {"evidence_ids": [ref], "claims": [
        {"evidence_id": ref, "path": f"data.metrics.{metric}.value", "value": .5}]}
    assert crossmatch.finding_evidence(item, evidence, crossmatch.phase_orders(evidence)) == {
        "orders": [6, 9], "facts": ["后五场 · 首杀对枪胜率 50.0%"]}
    item["claims"][0]["value"] = .8
    assert crossmatch.finding_evidence(item, evidence, crossmatch.phase_orders(evidence)) == {"orders": [], "facts": []}
