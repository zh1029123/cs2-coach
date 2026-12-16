from pathlib import Path
from unittest.mock import Mock

import httpx

from cs2_coach import crossmatch
from cs2_coach.engagement_roles import POLICY, SIDECAR
from cs2_coach.experiments import analysis_payload
from cs2_coach.service import atomic_json, read
from scripts.audit_report_payloads import Audit
from tests.test_coach_web import fixture_job


def test_current_personal_request_is_bound_to_the_account_and_run(tmp_path):
    service, job = fixture_job(tmp_path)
    parsed = Path(job['parsed'])
    archive = parsed / 'ai_input.json'
    raw = read(archive)
    target, teammate = raw['base_players'][:2]
    sid = target['steamid']
    foe = '76561198000001012'
    target.update(damage=80, live_damage=80, adr=80, rounds_played=1, flash_assists=1,
                  rating_pro={'value': 2.4}, local_rating={'value': None})
    raw['match']['teams'] = [{'score': 13, 'tracked_steamids': [sid, teammate['steamid']]},
                            {'score': 8, 'tracked_steamids': []}]
    raw.update(source_demo_sha256=job['id'], parsed_run=parsed.name)
    raw['player_rounds'][0].update(k=1, d=1, a=1, flash_assists=1, live_damage=80)
    feature = raw['features']['players'][0]
    feature.update(mean_trade_delay_seconds=1.25, evidence={'trades': [{'round': 1, 'delay_seconds': 1.25}]})
    atomic_json(archive, raw)
    contact = {'round': 1, 'tick': 45, 'event_index': 0, 'advance': 75, 'foe': foe, 'enemy_victims': [foe]}
    atomic_json(parsed / SIDECAR, {'source_demo_sha256': job['id'], 'parsed_run': parsed.name,
                                   'policy': POLICY, 'players': {sid: {'front_attempts': {
                                       'numerator': 1, 'denominator': 1, 'value': 1,
                                       'evidence': [{'round': 1, 'contacts': [contact]}]}}}})
    recovery_path = service.data / 'reference' / 'historical_metric_recovery.json'
    live_counts = {'live_k': 1, 'live_d': 1, 'live_a': 1, 'live_flash_assists': 1}
    recovered = {'rating': {'value': 1.25, 'version': 'local_linear_v3'}, 'live_counts': live_counts,
        'live_rounds': [{'round': 1, **live_counts}],
        'features': {'sniper': {'kills': 2}, 'weapons': {'local_only_data': True},
                     'headshot_rate': {'version': 'scoreboard_hs_v2', 'numerator': 1, 'denominator': 1, 'value': 1}}}
    recovery = {'version': 1, 'matches': {job['id']: {'run': parsed.name, 'players': {sid: recovered}}}}
    atomic_json(recovery_path, recovery)
    old_input = archive.read_bytes()

    payload = service.player_report_input(job, parsed, sid, include_platform_rating=False)
    audit = Audit()
    with httpx.Client(transport=audit.transport) as client:
        wire = audit.wire(client, payload)
    assert not audit.issues
    evidence = wire['evidence']
    assert evidence['local_rating']['value'] == 1.25
    assert evidence['metric_headshot_rate']['numerator'] == 1
    assert '判胜后' in evidence['metric_headshot_rate']['scope']
    assert evidence['utility_flash']['flash_assists'] == 1
    assert evidence['round_1']['data']['live_flash_assists'] == 1
    assert evidence['round_patterns']['data']['damage_without_kill']['value'] == 0
    assert evidence['sniper']['kills'] == 2
    assert evidence['mean_trade_delay_seconds']['value'] == 1.25
    assert evidence['mean_trade_delay_seconds']['unit'] == 'seconds'
    assert evidence['playstyle_front_attempts_event_0']['data']['contacts'] == [{
        'round': 1, 'tick': 45, 'event_index': 0, 'advance': 75}]
    assert evidence['base_adr']['denominator'] == 1
    assert wire['match']['tracked_score'] == {'ours': 13, 'theirs': 8}
    assert wire['match']['outcome'] == 'win'
    assert archive.read_bytes() == old_input
    assert analysis_payload(job, target, data=service.data)['evidence']['local_rating'] == payload['evidence']['local_rating']

    recovery['matches'][job['id']]['run'] = 'another-run'
    atomic_json(recovery_path, recovery)
    assert service.player_report_input(job, parsed, sid, include_platform_rating=False)['evidence']['local_rating']['value'] is None


def test_cross_request_projects_actual_participant_recovery_and_preserves_finished_window(tmp_path, monkeypatch):
    from tests.test_crossmatch import row

    service, _ = fixture_job(tmp_path)
    actual, identity = '76561198000001000', '76561198000001001'
    rows = []
    for order in range(1, 11):
        entry = row(order, rating=None)
        entry['account_steamid'] = actual
        rows.append(entry)
    pairs = [({'id': entry['match_id'], 'account_steamid': actual}, entry) for entry in rows]
    monkeypatch.setattr(service, 'identity_names', lambda: {identity: '固定成员'})
    monkeypatch.setattr('cs2_coach.blocks.collect_pairs', lambda *_, **__: pairs)
    recovered = {'version': 1, 'matches': {entry['match_id']: {'run': Path(entry['parsed']).name, 'players': {
        actual: {'rating': {'value': 1.4, 'version': 'local_linear_v3'}},
        identity: {'rating': {'value': 9.9, 'version': 'local_linear_v3'}},
    }} for entry in rows}}
    atomic_json(service.data / 'reference' / 'historical_metric_recovery.json', recovered)

    audit = Audit()
    with httpx.Client(transport=audit.transport) as client:
        def caller(_config, payload):
            wire = audit.wire(client, payload, cross=True)
            assert wire['target_name'] == '固定成员'
            assert all(wire['evidence'][f'cross_match_{n}']['data']['rating'] == 1.4 for n in range(1, 11))
            assert wire['evidence']['cross_window']['data']['coordination_coverage']['covered_matches'] == 0
            return {'status': 'complete', 'report': {'summary': '离线测试'}}

        capture = Mock(side_effect=caller)
        monkeypatch.setattr(crossmatch, 'call_deepseek', capture)
        config = {'api_key': 'offline-audit', 'model': 'synthetic'}
        [window] = service.generate_cross_report(identity, config)
        path = crossmatch.result_path(service.data, identity, window)
        stored = read(path)
        assert stored['evidence']['cross_match_1']['data']['account_steamid'] == actual
        assert stored['input_version'] == crossmatch.INPUT_VERSION
        stored['input_version'] = 'crossmatch_input_v8'
        atomic_json(path, stored)
        previous = path.read_bytes()
        assert service.generate_cross_report(identity, config) == []
        assert path.read_bytes() == previous
    capture.assert_called_once()
    assert not audit.issues
