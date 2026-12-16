"""Selected-run statistics must be backed by the complete personal ledger."""

from collections import Counter
from copy import deepcopy
from hashlib import sha256
import json

import pytest

from cs2_coach.recovered_metrics import use_features, use_player_rating, use_rounds, verified_smokes
from cs2_coach.web import utility_sidecar
from scripts.audit_match_metrics import accounted_deaths, verify_phases, verified_live_counts, supplement


def ledger():
    events = [
        {'tick': 10, 'analysis_round': 1, 'attacker_steamid': 'p', 'user_steamid': 'x',
         'attacker_team_num': 2, 'user_team_num': 3, 'weapon': 'ak47', 'post_round': False},
        {'tick': 11, 'analysis_round': 1, 'attacker_steamid': 'y', 'user_steamid': 'p',
         'attacker_team_num': 3, 'user_team_num': 2, 'post_round': True},
    ]
    verify_phases(events, [{'round': 1, 'start_tick': 1, 'freeze_end_tick': 3,
                            'end_tick': 10, 'stop_tick_exclusive': 14}])
    counts, _ = accounted_deaths(events, {'p'})
    row = {'steamid': 'p', 'round': 1, 'k': 1, 'd': 1, 'a': 0, 'flash_assists': 0}
    player = {**row, 'rounds_played': 1}
    return player, [row], counts


def test_overlay_reconciles_the_entire_actor_ledger_not_just_total_kills():
    player, rows, counts = ledger()
    totals = verified_live_counts(player, rows, counts)
    assert totals == {'live_k': 1, 'live_d': 0, 'live_a': 0, 'live_flash_assists': 0}
    patch = supplement(player, rows, counts, totals, {}, {}, {})
    patched = use_rounds(rows, patch)
    assert patched[0]['live_d'] == 0 and patched[0]['d'] == 1 and 'live_d' not in rows[0]
    assert use_player_rating(player, patch)['live_d'] == 0 and 'live_d' not in player
    assert verified_live_counts(player, [], counts) is None
    assert verified_live_counts(player, rows * 2, counts) is None
    assert verified_live_counts(player, [{**rows[0], 'a': 1}], counts) is None
    assert verified_live_counts({**player, 'live_d': 1}, rows, counts) is None
    assert verified_live_counts(player, rows, {**counts, (2, 'p'): Counter(d=1)}) is None
    assert use_rounds(rows, {**patch, 'live_counts': {**totals, 'live_k': 0}}) is rows
    assert use_rounds(rows, {**patch, 'live_rounds': [{**totals, 'round': 2}]}) is rows
    for invalid in (-1, 2, False):
        bad = {**patch, 'live_counts': {**totals, 'live_k': invalid}}
        assert use_player_rating(player, bad) is player
    assert use_rounds(rows, None) is rows
    with pytest.raises(ValueError):
        supplement(player, rows, counts, None, {}, {}, {})


def test_phase_markers_do_not_overrule_the_verified_boundary():
    rounds = [{'round': 1, 'start_tick': 1, 'freeze_end_tick': 3, 'end_tick': 10, 'stop_tick_exclusive': 12}]
    for tick, fields in [(0, {}), (3, {'pre_live': True}), (10, {'post_round': True}), (12, {})]:
        with pytest.raises(ValueError):
            verify_phases([{'tick': tick, 'analysis_round': 1, 'post_round': False, **fields}], rounds)


def test_verified_groups_only_replace_calculations_and_their_own_evidence():
    raw = {'steamid': 'p', 'name': '队员', 'accuracy': {}, 'spatial_version': 'spatial_roles_v2',
           'spatial_roles': {'ambush_kills': {'denominator': 9}},
           'evidence': {'trades': [1], 'unmatched_firearm_hurts': [2]},
           'weapons': [{'key': 'ak47', 'class': 'rifle', 'kills': 0, 'headshot_kills': 0,
                        'accuracy': {'value': 0}, 'headshot_rate': {'value': None}, 'kd': {'kills': 2}}]}
    patch = {'features': {'name': {}, 'steamid': {}, 'evidence': {}, 'accuracy': {'unmatched_firearm_hurt_events': 0},
                          'unmatched_firearm_hurts': [], 'sniper': {'kills': 3}},
             'weapons': {'ak47': {'event_counts': {'kills': 6, 'headshot_kills': 2},
                                  'accuracy': {'numerator': 12, 'denominator': 40}}},
             'ambush_kills': {'previous': {'denominator': 9}, 'verified': {'denominator': 8}}}
    before = deepcopy(raw)
    row = use_features(raw, patch)
    assert row == use_features(row, patch) and raw == before
    assert (row['steamid'], row['name']) == ('p', '队员')
    assert row['evidence'] == {'trades': [1], 'unmatched_firearm_hurts': []}
    assert row['sniper']['kills'] == 3 and row['spatial_roles']['ambush_kills']['denominator'] == 8
    assert use_features({**raw, 'spatial_version': 'other'}, patch)['spatial_roles'] == raw['spatial_roles']
    item, = row['weapons']
    assert item['headshot_rate'] == {'numerator': 2, 'denominator': 6, 'value': .3333}
    assert item['accuracy'] == {'numerator': 12, 'denominator': 40, 'value': .3}
    assert item['kd'] == {'kills': 2}
    assert raw['evidence']['unmatched_firearm_hurts'] == [2]


def test_live_window_cannot_inherit_unobserved_seconds_reversals_or_points():
    row = {'kind': 'smoke', 'round': 2, 'tick': 10, 'end_tick': 330,
           'impact': {'blocked_seconds': 3.1, 'reversals': 1}, 'affected': [1]}
    doubtful = {**row, 'impact': {'blocked_seconds': 3.0, 'reversals': 1}}
    valid = {**row, 'end_tick': 266}
    exact, limited = verified_smokes([valid, doubtful, row], {'2': 266})
    assert exact is valid and limited['end_tick'] == 266
    assert limited['impact'] == {'blocked_seconds_min': 2} and limited['affected'] == []
    assert row['end_tick'] == 330 and row['affected'] == [1]


def test_utility_projection_is_source_bound_and_paths_always_use_the_index_revision(tmp_path):
    run = tmp_path / 'parse'
    run.mkdir()
    entry = {'id': '1-he-1', 'kind': 'he', 'round': 1, 'layer': 'all', 'x': .1, 'y': .2,
             'label': '前', 'thrower': 'p', 'path': [[.4, .5]]}
    path = run / 'utility_v1.json'
    raw = json.dumps({'source_demo_sha256': 'm', 'parsed_run': run.name, 'map_name': 'de_cache',
                      'players': {'p': [entry]}}).encode()
    path.write_bytes(raw)
    job = {'parsed': str(run), 'id': 'm', 'players': [{'steamid': 'p', 'status': 'complete'}]}
    patch = {'sha256': sha256(raw).hexdigest(), 'version': 'utility_v4',
             'players': {'p': [{**entry, 'label': '后'}]}}
    candidate = {'m': {'run': run.name, 'map_utility': patch}}
    before = utility_sidecar(job)
    after = utility_sidecar(job, recovery=candidate)
    assert after['players']['p'][0]['d'] == '后'
    assert after['revision'] != before['revision']
    assert after['revision'] == utility_sidecar(job, include_tracks=True, recovery=candidate)['revision']
    assert utility_sidecar(job, recovery={'m': {'run': 'other', 'map_utility': patch}}) == before
    path.write_bytes(raw + b' ')
    assert utility_sidecar(job, recovery=candidate)['players']['p'][0]['d'] == '前'


def test_replay_uses_one_link_for_aggregate_accuracy_damage_and_movement():
    from scripts.audit_match_metrics import Checks, shot_supplement

    actor = {'analysis_round': 1, 'tick': 10, 'post_round': False, 'pre_live': False}
    firing = {**actor, 'user_steamid': 'p', 'user_team_num': 2, 'weapon': 'weapon_usp_silencer',
              'silenced': True, 'event_index': 1, 'user_entity_id': 50, 'user_entity_serial': 4}
    hurt = {**actor, 'attacker_steamid': 'p', 'user_steamid': 'x', 'attacker_team_num': 2,
            'user_team_num': 3, 'event_index': 4, 'enemy_damage': 40, 'weapon': 'hkp2000',
            'attacker_entity_id': 50, 'attacker_entity_serial': 4}
    example = {'round': 1, 'tick': 10, 'weapon': 'usp_silencer', 'event_index': 1,
               'matched_enemy_hit': False, 'enemy_damage': 0}
    original = {'evidence': {'moving_first_shot_examples': [example]}, 'weapons': []}
    previous = {'hkp2000': {'adr': {'damage': 40, 'rounds': 1}}, 'usp_silencer': {'kd': {'deaths': 1}}}
    projection = {'p': {'weapons': previous}}
    rate = {'numerator': 1, 'denominator': 1, 'value': 1}
    restored = {'p': {'accuracy': {**rate, 'unmatched_firearm_hurt_events': 0},
                      'accuracy_by_weapon': {'usp_silencer': rate}}}
    checks = Checks()
    shot_supplement({'weapon_fire': [firing], 'player_hurt': [hurt], 'player_death': []},
                    {'p': original}, restored, projection, checks)
    assert not checks.different and 'hkp2000' in previous and not example['matched_enemy_hit']
    projected = use_features(original, {**projection['p'], 'features': restored['p']})
    item, = projected['weapons']
    assert item['key'] == 'usp_silencer' and item['accuracy']['numerator'] == 1
    assert item['recovered_metrics']['adr'] == {'rounds': 1, 'value': 40, 'damage': 40}
    assert item['recovered_metrics']['kd']['deaths'] == 1
    assert projected['evidence']['moving_first_shot_examples'][0]['enemy_damage'] == 40


def test_archived_simultaneous_trade_preserves_known_contributions_and_excludes_unknown():
    from scripts.audit_match_metrics import Checks, trade_updates

    def death(actor, victim, side, tick, index):
        return {'event': 'player_death', 'tick': tick, 'game_time_seconds': tick / 10,
                'event_index': index, 'analysis_round': 1, 'pre_live': False, 'post_round': False,
                'attacker_steamid': actor, 'user_steamid': victim, 'attacker_team_num': side, 'user_team_num': 5 - side}

    events = [death('x', 'a', 3, 10, 1), death('x', 'b', 3, 10, 2), death('c', 'x', 2, 20, 3)]
    players = {sid: {'rounds_played': 1} for sid in 'abc'}
    rows = [{'steamid': sid, 'evidence': {'trades': [], 'traded_deaths': []},
             'kast_by_round': [{'round': 1, 'kill': sid == 'c', 'assist': sid == 'a', 'survived': sid == 'c',
                                'traded': False, 'kast': sid != 'b'}]} for sid in players]
    tie = {'round': 1, 'tick': 20, 'event_index': 3}
    document = {'players': rows, 'coverage': {'ambiguous_trade_matches': [tie]}}
    original = deepcopy(document)
    checks, updates = Checks(), {}
    trade_updates(events, document, players, updates, checks)
    assert document == original and not checks.different
    assert updates['c']['trade_kill_rate']['numerator'] == 1
    assert updates['a']['traded_death_rate']['value'] is None
    assert updates['a']['kast']['value'] == 1
    assert updates['b']['kast']['value'] is None
    assert updates['b']['kast_by_round'][0]['traded'] is None
    assert updates['b']['kast']['coverage']['ambiguous_trade_rounds'] == [1]
    tie['tick'] += 1
    trade_updates(events, document, players, {}, checks)
    assert checks.different['trade.ties'] == 1


def test_rechecked_policy_keeps_source_version_and_updates_only_verified_definitions():
    from cs2_coach.features import FEATURE_POLICY
    from cs2_coach.recovered_metrics import use_feature_policy

    raw = {'version': 'old', 'shot_matching': 'old', 'kast': 'old', 'utility': 'original'}
    patch = {'features': {'kast': {'version': 'trade_assignment_v2'}, 'accuracy': {'numerator': 4}}}
    assert use_feature_policy(raw, None) is raw
    assert use_feature_policy(None, patch) is None
    policy = use_feature_policy(raw, patch)
    assert policy['version'] == 'old' and policy['utility'] == 'original'
    assert policy['shot_matching_version'] == FEATURE_POLICY['version']
    assert policy['shot_matching'] == FEATURE_POLICY['shot_matching']
    assert policy['kast'] == FEATURE_POLICY['kast']
    assert raw['kast'] == raw['shot_matching'] == 'old'


@pytest.mark.parametrize('known', [True, False])
def test_score_projection_is_repeatable_and_preserves_unrelated_evidence(tmp_path, known):
    from cs2_coach.scores import RATING_VERSION
    from scripts.audit_match_metrics import Checks, score_updates

    player = dict(steamid='p', rounds_played=1, status='present', k=0, d=0, a=0, damage=0, live_damage=0)
    row = dict(player, round=1, side='CT', live_k=0, live_d=0, live_a=0)
    feature = {'steamid': 'p'}
    if known:
        feature.update(kast={'numerator': 1, 'denominator': 1, 'value': 1},
                       kast_by_round=[dict(round=1, kast=True, survived=True, traded=False, kill=False, assist=False)])
    legacy = {'version': 'old', 'value': 1.1}
    prior = {'p': {'rating': legacy, 'features': {'accuracy': {'value': .2}}, 'weapons': {}}}
    source = deepcopy(prior)
    checks = Checks()

    def update(projection):
        return score_updates(tmp_path, {'event_counts': {'player_death': {'parsed': 0}}},
                             {'players': [feature], 'coverage': {}}, {'p': player}, {'p': [row]}, projection,
                             [dict(round=1, winner='T', freeze_end_tick=1, end_tick=42)],
                             {'player_death': [], 'player_hurt': []}, checks)

    result = update(prior)
    assert prior == source
    assert update(result) == result
    assert result['p']['features']['accuracy'] == {'value': .2}
    assert result['p']['features']['headshot_rate']['value'] is None
    assert result['p']['weapons'] == {}
    if known:
        assert result['p']['rating']['version'] == RATING_VERSION
        assert result['p']['rating']['inputs']['kast_numerator'] == 0
    else:
        assert result['p']['rating'] == legacy
        assert checks.limits['rating.retained_without_complete_evidence'] == 2
