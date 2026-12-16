"""Reference cases for the scorecard, independent of the Demo decoder."""

from copy import deepcopy

import pytest

from cs2_coach.features import scoreboard_headshots
from cs2_coach.scores import RATING_VERSION, attach_scores, local_rating, player_totals


def score_rows():
    # Only round 1 is a loss with survival as the sole positive action.
    rows, facts, rounds = [], [], []
    for n, (side, winner, k, a, alive, traded) in enumerate([
        ('T', 'CT', 0, 0, True, False),
        ('T', 'CT', 1, 0, True, False),
        ('CT', 'T', 0, 1, True, False),
        ('CT', 'CT', 0, 0, True, False),
        ('CT', 'T', 0, 0, False, True),
        ('CT', 'T', 0, 0, False, False),
    ], start=1):
        rows.append(dict(round=n, steamid='p', side=side, live_k=k, live_a=a,
                         live_d=int(not alive), live_damage=70))
        facts.append(dict(round=n, kill=bool(k), assist=bool(a), survived=alive,
                          traded=traded, kast=n != 6))
        rounds.append(dict(round=n, winner=winner, reason='elimination'))
    feature = dict(steamid='p', kast=dict(numerator=5, denominator=6, value=5/6), kast_by_round=facts)
    return rows, feature, rounds


def test_rating_only_removes_lost_survival_and_preserves_classic_kast():
    rows, feature, rounds = score_rows()
    original = deepcopy(feature)
    player = dict(steamid='p', rounds_played=6)
    attach_scores([player], rounds, {}, rows, {'players': []}, [feature])
    rating = player['local_rating']
    assert feature == original
    assert rating['version'] == RATING_VERSION
    assert rating['coverage']['lost_survival_rounds'] == [1]
    assert rating['inputs']['classic_kast_numerator'] == 5
    assert rating['inputs']['kast_numerator'] == 4
    assert rating['components']['kast_percent'] == 66.67
    assert rating['profile'] == 'basic' and 'opening_kills' not in rating['inputs']
    expected = (.579186 + .373847/6 - .261269 * 2/6 + .258075 * .7 + .246731 * 4/6) ** 2
    assert rating['value'] == round(expected, 3)


@pytest.mark.parametrize('fault', ['winner', 'side', 'duplicate', 'unknown', 'contradiction', 'missing'])
def test_rating_needs_agreeing_round_evidence(fault):
    rows, feature, rounds = score_rows()
    facts = feature['kast_by_round']
    if fault == 'winner':
        rounds[0].pop('winner')
    elif fault == 'side':
        rows[0].pop('side')
    elif fault == 'duplicate':
        facts[1]['round'] = 1
    elif fault == 'unknown':
        facts[2]['kast'] = None
    elif fault == 'contradiction':
        facts[1]['kill'] = False
    else:
        facts.pop()
    result = local_rating({'rounds_played': 6}, feature, round_rows=rows, match_rounds=rounds)
    assert result['value'] is None and result['status'] == 'invalid_round_evidence'


def test_headshot_percentage_uses_exactly_the_credited_kills():
    event = dict(attacker_steamid='p', user_steamid='enemy', attacker_team_num=2, user_team_num=3,
                 analysis_round=1, headshot=False)
    hs = {**event, 'headshot': True}
    deaths = [event, {**hs, 'post_round': True}, {**hs, 'user_team_num': 2},
              {**hs, 'analysis_round': None}, {**hs, 'bot_score_credit': {'attacker': False}}]
    player = {'steamid': 'p', 'k': 2}
    rate = scoreboard_headshots(player, deaths)
    assert (rate['numerator'], rate['denominator'], rate['value']) == (1, 2, .5)
    assert scoreboard_headshots(player, deaths[1:])['value'] is None
    deaths[0].pop('headshot')
    assert scoreboard_headshots(player, deaths)['numerator'] is None
    assert scoreboard_headshots({'steamid': 'p', 'k': 0}, [])['value'] is None


@pytest.mark.parametrize('reason, damage, others, first, other', [
    ('ct_killed', 140, 90, 28, 18),
    ('bomb_exploded', 0, 50, 30, 17.5),
    ('bomb_defused', 100, 50, 30 + 70 / 3, 70 / 6),
])
def test_faceit_examples_with_a_loss_and_a_subset_of_tracked_players(reason, damage, others, first, other):
    # https://support.faceit.com/hc/en-us/articles/19309126922140-FACEIT-CS2-Advanced-Stats
    side, enemy = ('CT', 'T') if reason == 'bomb_defused' else ('T', 'CT')
    rounds = [dict(round=1, winner=side, reason=reason, end_tick=80),
              dict(round=2, winner=enemy, reason='elimination', end_tick=160)]
    # A plant followed by elimination does not earn the objective share.
    events = {'bomb_planted': [dict(analysis_round=1, tick=40, user_steamid='p0', user_team_num=2)],
              'bomb_defused': [dict(analysis_round=1, tick=80, user_steamid='p0', user_team_num=3)]}
    players = [dict(steamid=f'p{i}', rounds_played=2) for i in range(2)]
    rows = [dict(steamid=f'p{i}', round=n, side=side, live_damage=others if i else damage)
            for i in range(5) for n in (1, 2)]
    attach_scores(players, rounds, events, rows, {'players': []})
    for player, expected in zip(players, (first, other)):
        rws = player['rws']
        assert rws['numerator'] == pytest.approx(expected)
        assert rws['denominator'] == 2
        assert rws['rounds'][1]['points'] == 0
        assert rws['value'] == pytest.approx(expected / 2)


@pytest.mark.parametrize('fault', ['duplicate', 'missing', 'unknown_side', 'unknown_winner', 'bad_damage', 'wrong_team'])
def test_rws_incomplete_evidence_is_not_zero_or_a_smaller_sample(fault):
    players = [dict(steamid='p', rounds_played=2)]
    rows = [dict(steamid='p', round=n, side='CT', live_damage=40) for n in (1, 2)]
    rounds = [dict(round=n, winner='CT', reason='elimination', end_tick=n * 100) for n in (1, 2)]
    events = {}
    if fault == 'duplicate':
        rows[1]['round'] = 1
    elif fault == 'missing':
        rows.pop()
    elif fault == 'unknown_side':
        rows[0]['side'] = None
    elif fault == 'unknown_winner':
        rounds[0]['winner'] = None
    elif fault == 'bad_damage':
        rows.append(dict(steamid='q', round=1, side='CT', live_damage=None))
    else:
        rounds[0]['reason'] = 'bomb_exploded'
        events['bomb_planted'] = [dict(analysis_round=1, user_steamid='p', tick=12, user_team_num=3)]
    attach_scores(players, rounds, events, rows, {'players': []})
    score = players[0]['rws']
    assert score['value'] is None and score['status'] == 'unavailable'
    assert score.get('reason') or any(r['reason'] for r in score['rounds'])


def test_round_weighted_rws_uses_whole_ledgers_and_keeps_lost_rounds():
    def entry(score, played, points):
        return {'stats': {'rounds_played': played, 'rws': {
            'value': score, 'rounds': [{'round': n, 'points': p} for n, p in enumerate(points, 1)]}}}

    totals = player_totals([entry(14, 2, [28, 0]), entry(20, 1, [20]),
                            entry(15, 2, [30, None]), entry(12, 2, [24])])
    assert totals['rws']['value'] == 15.25  # Historical per-match summaries remain readable.
    assert totals['rws']['round_weighted'] == {'numerator': 48, 'denominator': 3, 'value': 16}


@pytest.mark.parametrize('change', [{'numerator': 29}, {'denominator': 3}, {'value': 28},
                                    {'rounds': [{'round': 1, 'points': 28}, {'round': 1, 'points': 0}]}])
def test_round_weighted_rws_rejects_conflicting_totals(change):
    score = {'value': 14, 'numerator': 28, 'denominator': 2,
             'rounds': [{'round': 1, 'points': 28}, {'round': 2, 'points': 0}], **change}
    totals = player_totals([{'stats': {'rounds_played': 2, 'rws': score}}])
    assert totals['rws']['round_weighted']['value'] is None


def contextual_scorecard():
    rows, feature, rounds = score_rows()
    for row in rows:
        row.update(opening_kills=0, opening_deaths=0)
    rows[1].update(live_k=3, opening_kills=1)
    feature.update(survival_rate={'denominator': 6}, traded_death_rate={'numerator': 1},
                   clutch_success_rate={'numerator': 1, 'denominator': 1},
                   evidence={'clutches': [{'round': 4, 'steamid': 'p', 'won': True}]})
    return rows, feature, rounds


def test_cs2_context_recomputes_from_rounds_without_old_impact_or_rounding_rates():
    rows, feature, rounds = contextual_scorecard()
    score = local_rating({'rounds_played': 6}, feature, round_rows=rows, match_rounds=rounds)
    assert score['profile'] == 'full'
    assert score['inputs']['multikill_rounds'] == 1
    assert score['inputs']['traded_deaths'] == score['inputs']['clutches_won'] == 1
    assert score['components']['impact'] is None and 'Impact' not in score['formula']
    expected = (.631493 + .35186*3/6 - .295231*2/6 + .276168*.7 + .170048*4/6
                + (.065807 + .074183 + .647851 + .139669)/6) ** 2
    assert score['value'] == round(expected, 3)
    # Same K/D, damage and classic KAST. Losing an opener or no longer winning
    # a clutch should lower the score, without changing the recorded box score.
    rows[5]['opening_deaths'] = 1
    lower = local_rating({'rounds_played': 6}, feature, round_rows=rows, match_rounds=rounds)
    assert lower['value'] < score['value']
    feature['evidence']['clutches'] = []
    feature['clutch_success_rate'] = {'numerator': 0, 'denominator': 0}
    no_clutch = local_rating({'rounds_played': 6}, feature, round_rows=rows, match_rounds=rounds)
    assert no_clutch['profile'] == 'full' and no_clutch['value'] < lower['value']


@pytest.mark.parametrize('fault', ['partial_lives', 'ambiguous', 'missing', 'wrong_round', 'wrong_player', 'wrong_result'])
def test_unverified_context_selects_a_refit_without_inventing_zeros(fault):
    rows, feature, rounds = contextual_scorecard()
    attempt = feature['evidence']['clutches'][0]
    if fault == 'partial_lives':
        feature['survival_rate']['denominator'] -= 1
    elif fault == 'ambiguous':
        feature['traded_death_rate']['ambiguous_deaths'] = 1
    elif fault == 'missing':
        feature.pop('evidence')
    elif fault == 'wrong_round':
        attempt['round'] = 7
    elif fault == 'wrong_player':
        attempt['steamid'] = 'q'
    else:
        attempt['won'] = False
    score = local_rating({'rounds_played': 6}, feature, round_rows=rows, match_rounds=rounds)
    assert score['profile'] == 'openings'
    assert 'traded_deaths' not in score['inputs'] and 'clutches_won' not in score['inputs']
    expected = (.594177 + .359212*3/6 - .254083*2/6 + .250389*.7 + .235885*4/6 + (.087674 + .072796)/6) ** 2
    assert score['value'] == round(expected, 3)


def test_unknown_opening_has_its_own_model_and_is_not_a_loss():
    rows, feature, rounds = contextual_scorecard()
    rows[0].pop('opening_deaths')
    score = local_rating({'rounds_played': 6}, feature, round_rows=rows, match_rounds=rounds)
    assert score['profile'] == 'basic'
    assert 'opening_deaths' not in score['inputs'] and '首杀' not in score['formula']
    assert score['inputs']['multikill_rounds'] == 1
