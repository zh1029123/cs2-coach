import math

import pytest

from cs2_coach.features import blind_person_seconds, build_features
from cs2_coach.scores import local_rating, player_totals, trend_series, slump_map


def score_player(**changes):
    return {'live_k': 12, 'live_d': 10, 'live_a': 5, 'live_damage': 1400, 'rounds_played': 20, **changes}


def kast(n=15, d=20):
    return {'kast': {'numerator': n, 'denominator': d, 'value': n / d}}


@pytest.mark.parametrize('field,value', [('live_damage', None), ('live_k', None), ('live_d', math.nan),
                                         ('live_a', math.inf), ('live_k', True), ('live_damage', -1),
                                         ('live_k', 1.5), ('rounds_played', math.inf)])
def test_rating_missing_or_invalid_inputs_never_become_zero(field, value):
    result = local_rating(score_player(**{field: value}), kast())
    assert result['value'] is None and result['status'] == 'invalid_inputs'
    assert result['reason']


def test_rating_requires_same_complete_round_sample():
    result = local_rating(score_player(), kast(3, 4))
    assert result['value'] is None and result['status'] == 'incomplete_round_coverage'
    assert result['coverage'] == {'valid_rounds': 4, 'total_rounds': 20, 'value': .2, 'required': 1.0}
    assert local_rating(score_player(live_damage=0), kast())['value'] is not None


@pytest.mark.parametrize('metric', [{'value': .75}, {'numerator': 21, 'denominator': 20, 'value': 1.05},
                                  {'numerator': 15, 'denominator': 20, 'value': .9},
                                  {'numerator': 15, 'denominator': 20, 'value': math.nan}])
def test_rating_rejects_inconsistent_kast(metric):
    assert local_rating(score_player(), {'kast': metric})['status'] == 'invalid_kast'


def test_cross_version_totals_and_trends_do_not_mix_ratings():
    entries = [{'stats': {'local_rating': {'version': version, 'value': value}, 'rws': {'value': 10,
                         'rounds': [{'points': value}]}}}
               for version, value in [('old', .5), ('local_linear_v2', 1.5)]]
    result = player_totals(entries)
    assert result['rating']['value'] is None and result['rating']['status'] == 'mixed_versions'
    assert result['rating']['versions']['old']['value'] == .5
    assert result['rws']['round_weighted'] == {'value': 1, 'numerator': 2, 'denominator': 2}
    points = trend_series(entries)['metrics']['rating']['moving_average']
    assert points[-1]['value'] == 1.5 and points[-1]['samples'] == 1


def test_slump_does_not_compare_different_rating_versions():
    matches = [{'id': str(i), 'players': [{'steamid': 'p', 'stats': {
        'rounds_played': 20, 'local_rating': {'version': 'old' if i < 7 else 'local_linear_v2',
                                           'value': 1 + i / 20 if i < 7 else .1},
        'rws': {'value': 10 + i if i < 7 else 1}, 'adr': 80 + i if i < 7 else 10}}]}
               for i in range(8)]
    assert '7' not in slump_map(matches)


def blind(tick, duration, victim='enemy', **extra):
    return {'event': 'player_blind', 'event_index': tick, 'tick': tick, 'analysis_round': 1,
            'game_time_seconds': tick / 10, 'blind_duration': duration, 'user_steamid': victim, **extra}


def test_blind_union_merges_each_victim_and_clips_to_round_decision_without_identity_output():
    result = blind_person_seconds([blind(10, 3), blind(20, 3), blind(40, 9, 'another')],
                                 [{'round': 1, 'end_tick': 50}],
                                 {'round_end': [{'tick': 50, 'game_time_seconds': 5}]}, {'player_blind'})
    assert result['value'] == 5  # victim 1: [1,5], victim 2: [4,5]
    assert 'enemy' not in str(result) and 'another' not in str(result)


def test_blind_union_missing_decision_time_or_event_coverage_is_null():
    assert blind_person_seconds([blind(10, 3)], [{'round': 1, 'end_tick': 50}], {}, {'player_blind'})['value'] is None
    assert blind_person_seconds([], [{'round': 1, 'end_tick': 50}],
                                {'round_end': [{'tick': 50, 'game_time_seconds': 5}]}, set())['value'] is None


def event(tick, kind='player_death', **extra):
    return {'event': kind, 'event_index': tick, 'tick': tick, 'analysis_round': 1,
            'game_time_seconds': tick / 10, 'attacker_steamid': 'p0', 'user_steamid': 'p5',
            'attacker_team_num': 3, 'user_team_num': 2, 'weapon': 'ak47', **extra}


def context(events, available=None):
    rounds = [{'round': 1, 'freeze_end_tick': 1, 'end_tick': 100, 'winner': 'CT'}]
    states = {1: {f'p{i}': {'team_num': 3 if i < 5 else 2, 'health': 100} for i in range(10)}}
    return build_features([{'steamid': 'p0', 'name': 'Synthetic', 'status': 'present'}],
                          rounds, states, events, [], {}, [], available_events=available)['players'][0]['personal_round_context']


def test_personal_death_facts_and_opening_outcome_with_event_state():
    events = {'player_death': [event(10), event(30, attacker_steamid='p6', user_steamid='p0',
                                             attacker_team_num=2, user_team_num=3)],
              'player_hurt': [], 'weapon_fire': [event(20, 'weapon_fire', user_steamid='p0')],
              'bomb_planted': [event(25, 'bomb_planted')]}
    result = context(events)
    death, opening = result['events']
    assert death['firing_damage_state'] == 'fired_no_damage'
    assert death['living_before_tick'] == {'teammates_including_self': 5, 'opponents': 4}
    assert death['bomb_planted_before_tick'] is True
    assert opening['died_within_5_seconds'] is True and opening['round_won'] is True
    assert 'p6' not in str(result) and 'p5' not in str(result)


def test_missing_firing_events_do_not_claim_player_never_fired():
    events = {'player_death': [event(20, attacker_steamid='p5', user_steamid='p0',
                                    attacker_team_num=2, user_team_num=3)], 'player_hurt': []}
    result = context(events)
    assert result['events'][0]['firing_damage_state'] == 'unknown'
    assert result['death_facts']['denominator'] == 0


@pytest.mark.parametrize('fires,hurts,expected', [([], [], 'no_fire_no_damage'),
    ([event(10, 'weapon_fire', user_steamid='p0')], [event(12, 'player_hurt', enemy_damage=10)], 'dealt_damage')])
def test_death_facts_distinguish_no_fire_from_positive_damage(fires, hurts, expected):
    events = {'player_death': [event(20, attacker_steamid='p5', user_steamid='p0',
                                    attacker_team_num=2, user_team_num=3)],
              'weapon_fire': fires, 'player_hurt': hurts}
    result = context(events)
    assert result['events'][0]['firing_damage_state'] == expected
    assert result['death_facts']['value'] == (1 if expected == 'no_fire_no_damage' else 0)


def test_invalid_blind_duration_is_excluded_instead_of_poisoning_total():
    result = blind_person_seconds([blind(10, math.inf)], [{'round': 1, 'end_tick': 50}],
                                 {'round_end': [{'tick': 50, 'game_time_seconds': 5}]}, {'player_blind'})
    assert result['value'] is None
    assert result['coverage']['excluded'] == {'missing_or_invalid_interval': 1}
