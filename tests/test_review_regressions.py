"""2026-09 审查：并发、请求恢复、口径边界的可复现回归。"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from cs2_coach import crossmatch, reporting
from cs2_coach.ai_features import document, player_features
from cs2_coach.inbox import LocalUploads, Staging
from cs2_coach.inputs import append_roster, read_roster
from cs2_coach.service import atomic_json, read
from cs2_coach.web import create_app
from tests.test_coach_web import fixture_job
from tests.test_upload_inbox import cloud_app, HEADERS
from tests.test_weapons import death, economy, shot
from cs2_coach.weapons import derive_weapons
from cs2_coach.scores import player_weapons


def test_publish_concurrent_different_content_never_overwrites(tmp_path):
    staging = Staging(tmp_path)
    gate = Barrier(2)
    def publish(index):
        part = staging.staging / f'{index}.part'
        part.write_bytes(bytes([index]) * 100)
        gate.wait()
        return staging.publish(part, 'same.dem', str(index))
    with ThreadPoolExecutor(2) as pool:
        paths = list(pool.map(publish, (1, 2)))
    assert len(set(paths)) == 2
    assert {p.read_bytes() for p in paths} == {b'\x01' * 100, b'\x02' * 100}


@pytest.mark.parametrize('number', [1, 3])
def test_cross_recover_success_without_another_paid_request(tmp_path, number):
    destination = tmp_path / 'result.json'
    for n in range(1, number + 1):
        atomic_json(tmp_path / 'attempts' / f'{n}.json', {
            'status': 'complete' if n == number else 'failed', 'report': {'summary': '已保存'},
            'cost_estimate': {'off_peak': n, 'peak': n}})
    caller = Mock()
    result = crossmatch.run_report(destination, {'evidence': {}}, {}, {}, caller, atomic_json)
    caller.assert_not_called()
    assert result['status'] == 'complete'
    assert result['cost_estimate']['peak'] == sum(range(1, number + 1))


def test_cross_cost_includes_current_attempt_without_compounding(tmp_path):
    caller = Mock(side_effect=[{'status': 'failed', 'cost_estimate': {'off_peak': 1, 'peak': 1}},
                               {'status': 'complete', 'cost_estimate': {'off_peak': 2, 'peak': 2}}])
    result = crossmatch.run_report(tmp_path / 'result.json', {'evidence': {}}, {}, {}, caller, atomic_json)
    assert result['cost_estimate']['peak'] == 3
    assert read(tmp_path / 'attempts/2.json')['cost_estimate']['peak'] == 2


def test_manual_attempt_ten_is_never_overwritten(tmp_path):
    destination = tmp_path / 'result.json'
    for n in range(1, 10):
        atomic_json(tmp_path / 'attempts' / f'{n}.json', {'status': 'failed'})
    atomic_json(tmp_path / 'manual_retry.json', {'count': 7})
    caller = Mock(return_value={'status': 'failed'})
    reporting.run_report(destination, {'evidence': {}}, {}, {}, caller, atomic_json)
    saved = (tmp_path / 'attempts/10.json').read_bytes()
    reporting.run_report(destination, {'evidence': {}}, {}, {}, caller, atomic_json)
    assert caller.call_count == 1
    assert len(reporting.attempt_paths(destination)) == 10
    assert (tmp_path / 'attempts/10.json').read_bytes() == saved


def test_local_complete_and_init_are_idempotent(tmp_path):
    uploads = LocalUploads(tmp_path)
    key = uploads.init('same.dem', 4, 'client')['id']
    uploads.put_chunk(key, 0, b'demo')
    first = uploads.complete(key)
    assert uploads.complete(key) == first
    assert uploads.init('same.dem', 4, 'client')['status'] == 'stored'
    with pytest.raises(ValueError):
        uploads.put_chunk(key, 0, b'evil')
    assert Path(first['path']).read_bytes() == b'demo'


def test_ai_feature_contract_excludes_local_and_future_fields():
    feature = {'steamid': 'me', 'accuracy': {}, 'weapons': [1], 'heatmap': {}, 'utility_map': {}, 'future': {}}
    assert player_features(feature) == {'steamid': 'me', 'accuracy': {}}
    assert document({'players': [feature], 'weapon_policy': {}}) == {'players': [player_features(feature)]}


def test_zero_kill_game_contributes_shots_and_used_rounds():
    from cs2_coach.weapon_usage import attach_usage
    from cs2_coach.weapons import POLICY as WEAPON_POLICY

    ids = {'me'}
    loadout = {'me': [economy(1, ['AK-47'])]}
    kills = [death(n, 'me', f'foe-{n}') for n in range(3)]
    landed = [shot(n, 'me', n < 10) for n in range(30)]
    missed = [shot(n, 'me', False) for n in range(30)]
    good = attach_usage(derive_weapons(kills, [], landed, loadout, ids), kills, [], landed, ids, {}, True)
    bad = attach_usage(derive_weapons([], [], missed, loadout, ids), [], [], missed, ids, {}, True)
    rows = [{'features': {'weapon_policy_version': WEAPON_POLICY['version'],
                          'weapons': data['players']['me']['weapons']}} for data in (good, bad)]
    result = player_weapons(rows)['weapons'][0]
    assert result['accuracy']['denominator'] == 60
    assert result['accuracy']['numerator'] == 10
    assert result['adr']['rounds'] == 2
    assert player_weapons(rows[1:])['weapons'] == []


@pytest.mark.parametrize('flag', ['thrusmoke', 'penetrated', 'attackerblind'])
def test_invisible_kill_excluded_even_when_spotted(flag):
    result = derive_weapons([death(100, 'me', 'enemy', **{flag: True})], [], [], {}, {'me'},
                            sightings_by_kill={('me', 'enemy', 1): {'status': 'ok', 'visible_ms': 100}})
    ttk = result['players']['me']['weapons'][0]['ttk_ms']
    assert ttk['samples'] == 0 and ttk['excluded']['invisible'] == 1


def test_roster_concurrent_append_preserves_all_accounts(tmp_path):
    path = tmp_path / 'steamid.csv'
    ids = [f'7656119800000000{n}' for n in range(1, 6)]
    with ThreadPoolExecutor(5) as pool:
        list(pool.map(lambda sid: append_roster(path, sid), ids))
    assert set(read_roster(path)) == set(ids)


def test_roster_locked_job_is_not_mutated(tmp_path):
    service, job = fixture_job(tmp_path)
    (tmp_path / '.env').write_text('COACH_ADMIN_TOKEN=test')
    before = service.job_path(job['id']).read_bytes()
    handle = service.job_lock(job['id'])
    try:
        with TestClient(create_app(tmp_path, service=service, worker=False)) as client:
            response = client.post('/api/roster/players', headers={'X-Coach-Token': 'test'},
                                   json={'match_id': job['id'], 'steamid': '76561198000000001'})
        assert response.status_code == 409
        assert service.job_path(job['id']).read_bytes() == before
        assert not (service.data / 'reference/steamid.csv').exists()
    finally:
        handle.close()


@pytest.mark.parametrize(('host', 'local'), [('http://[2606:4700:4700::1111]', False),
                                            ('http://100.64.0.1', True), ('http://[::1]', True)])
def test_upload_host_classification(tmp_path, host, local):
    service, _ = fixture_job(tmp_path)
    (tmp_path / '.env').write_text('COACH_ADMIN_TOKEN=test')
    with TestClient(create_app(tmp_path, service=service, worker=False)) as client:
        response = client.post('/api/upload/init', headers={'X-Coach-Token': 'test', 'Host': host.removeprefix('http://')},
                               json={'filename': 'test.dem', 'size': 4, 'client_key': 'test'})
    assert response.status_code == (200 if local else 403)


def test_cloud_reserves_concurrent_uploads_and_counts_chunks(tmp_path, monkeypatch):
    cloud = cloud_app(tmp_path, monkeypatch)
    cloud.MAX_TOTAL = 20
    with TestClient(cloud.app) as client:
        response = client.post('/api/inbox/init', headers=HEADERS,
                               json={'filename': 'one.dem', 'size': 8, 'client_key': 'one'})
        key = response.json()['id']
        assert client.post('/api/inbox/init', headers=HEADERS,
                           json={'filename': 'two.dem', 'size': 8, 'client_key': 'two'}).status_code == 507
        assert client.put(f'/api/inbox/{key}/chunk/0', headers=HEADERS, content=b'12345678').status_code == 200
        assert cloud.total_bytes() == 8
        assert client.put(f'/api/inbox/{key}/chunk/1', headers=HEADERS, content=b'x').status_code == 400


def test_cross_repeated_needs_two_matches_but_can_be_empty():
    from tests.test_crossmatch import good_report
    evidence = {'cross_window': {}, 'cross_match_1': {'data': {'match_id': 'one'}}}
    value = good_report(('cross_match_1',))
    with pytest.raises(ValueError, match='两场'):
        crossmatch.validate_report(value, evidence)
    value['repeated'] = []
    value['improved'] = []
    value['limitations'] = ['样本不足，不能确认反复问题']
    assert crossmatch.validate_report(value, evidence)['repeated'] == []


def test_cached_players_304_avoids_json_reads_and_invalidates(tmp_path, monkeypatch):
    import cs2_coach.web as web
    service, job = fixture_job(tmp_path)
    sid = '76561198000000001'
    job.update(status='complete', match={'map_name': 'de_nuke'}, players=[{'steamid': sid, 'name': '队员甲', 'status': 'complete'}])
    atomic_json(service.job_path(job['id']), job)
    with TestClient(create_app(tmp_path, service=service, worker=False)) as client:
        first = client.get('/api/players')
        reader = Mock(wraps=web.read)
        monkeypatch.setattr(web, 'read', reader)
        second = client.get('/api/players', headers={'If-None-Match': first.headers['etag']})
        assert second.status_code == 304
        reader.assert_not_called()
        atomic_json(service.data / 'reference/identities.json', {'display_names': {sid: '新展示名'}})
        changed = client.get('/api/players', headers={'If-None-Match': first.headers['etag']})
        assert changed.status_code == 200 and changed.headers['etag'] != first.headers['etag']
        assert changed.json()[0]['name'] == '新展示名'
        assert reader.called


def test_parse_retry_never_invokes_single_or_cross_ai(tmp_path, monkeypatch):
    service, job = fixture_job(tmp_path)
    parsed = job.pop('parsed')
    job['status'] = 'failed'
    atomic_json(service.job_path(job['id']), job)
    service.grant_retry(job['id'])
    current = read(service.job_path(job['id']))
    assert current['analysis_mode'] == 'parse_only'
    current['parsed'] = parsed
    atomic_json(service.job_path(job['id']), current)
    cross = Mock()
    monkeypatch.setattr(service, 'generate_cross_reports', cross)
    service.process(job)  # stale argument is replaced under the match lock
    assert job['status'] == 'parsed_only'
    service.caller.assert_not_called()
    cross.assert_not_called()


def test_cross_window_coordination_uses_only_its_members(tmp_path, monkeypatch):
    from tests.test_crossmatch import row, block
    from cs2_coach import blocks
    service, _ = fixture_job(tmp_path)
    rows = [row(n) for n in range(1, 21)]
    windows = [{**block(rows[:10]), 'complete': True}, {**block(rows[10:], index=2), 'complete': True}]
    monkeypatch.setattr(blocks, 'collect_pairs', lambda *_, **__: [({'id': r['match_id']}, r) for r in rows])
    monkeypatch.setattr(crossmatch, 'freeze_snapshot', lambda s, i, b, p: b)
    seen = []
    monkeypatch.setattr(crossmatch, 'summarize_coordination', lambda s, r, i, n: seen.append([x['match_id'] for x in r]) or {})
    monkeypatch.setattr(crossmatch, 'run_report', Mock())
    service.generate_cross_report('me', {'model': 'test'})
    assert seen == [window['match_ids'] for window in windows]


def test_smoke_excludes_untracked_mate_and_unknown_team():
    from tests.test_utility_traces import ATTACKER, MATE, ENEMY, tracks, near_smoke, SAMPLE_STEP
    from cs2_coach.utility_traces import smoke_impact
    smoke = {'kind': 'smoke', 'tick': 1000, 'end': 1192, 'thrower': ATTACKER, 'team_num': 2,
             'x': 300., 'y': 0., 'z': 0.}
    ticks = list(range(1000, 1193, SAMPLE_STEP))
    series = tracks({ATTACKER: near_smoke(ticks, 600.), MATE: near_smoke(ticks, 0.)})
    assert smoke_impact(smoke, {}, series, [ATTACKER], [MATE]) is None
    series[ENEMY] = series.pop(MATE)
    for item in series[ENEMY].values():
        item['team_num'] = 3
    assert smoke_impact(smoke, {}, series, [ATTACKER], [ENEMY]) is not None
    for item in series[ENEMY].values():
        item.pop('team_num')
    assert smoke_impact(smoke, {}, series, [ATTACKER], [ENEMY]) is None


def test_block_excludes_invalid_or_unfinished_matches():
    from tests.test_blocks import build
    from cs2_coach.blocks import build_blocks
    pairs = build(10)
    for status in ('blocked', 'queued', 'analyzing', 'parsing'):
        pairs[-1][0]['status'] = status
        result = build_blocks(pairs)
        assert result[0]['matches'] == 9 and not result[0]['complete']


def test_cross_uses_alias_for_coordination(tmp_path):
    from tests.test_crossmatch import row, block, save_coordination
    service = type('S', (), {'data': tmp_path})()
    atomic_json(tmp_path / 'reference/identities.json', {'aliases': {'76561198000000002': '76561198000000003'}})
    entry = {**row(1), 'parsed': str(tmp_path / 'parsed'), 'account_steamid': 'raw-me', 'analysis_id': 'selected'}
    save_coordination(tmp_path / 'parsed', entry['match_id'], {
        '76561198000000002': {'flash': {'i_flashed_for_mate_kill': 3}}}, account='raw-me')
    summary = crossmatch.summarize_coordination(service, [entry], 'me', {'76561198000000003': '队友'})
    assert summary['76561198000000003']['flash_assists_given'] == 3
    payload = crossmatch.build_input([entry], block([entry]))
    assert not any(key.startswith('cross_previous_') for key in payload['evidence'])
