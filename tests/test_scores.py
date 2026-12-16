import pytest
from cs2_coach.scores import (attach_scores, match_mvp, player_totals, slump_map, team_totals, tracked_outcome,
                              trend_series)


def test_rating_pro_import_and_rws_objective_and_loss():
    players = [{'steamid': str(i + 1)} for i in range(5)]
    rounds = [{'round': 1, 'winner': 'T', 'reason': 'bomb_exploded', 'end_tick': 99},
              {'round': 2, 'winner': 'CT', 'reason': 't_killed', 'end_tick': 199}]
    rows = [{'round': n, 'steamid': str(i + 1), 'side': 'T', 'live_damage': 0 if i == 0 else 50}
            for n in (1, 2) for i in range(5)]
    events = {'bomb_planted': [{'analysis_round': 1, 'tick': 50, 'user_steamid': '1', 'user_team_num': 2}]}
    attach_scores(players, rounds, events, rows, {'players': [{'steamid': '1', 'metrics': {'rating': {'reference': 1.23}}}]}, [])
    assert players[0]['rating_pro']['value'] == 1.23
    assert players[1]['rating_pro']['value'] is None
    assert players[0]['rws']['value'] == 15
    assert players[1]['rws']['value'] == 8.75
    assert sum(p['rws']['value'] for p in players) == pytest.approx(50)
    rows[1]['live_damage'] = 0
    for row in rows: row['live_damage'] = 0
    attach_scores(players, rounds, events, rows, {'players': []}, [])
    assert all(p['rws']['value'] is None for p in players)


def test_local_rating_follows_the_published_formula():
    players = [{'steamid': '1', 'k': 16, 'd': 15, 'a': 10, 'rounds_played': 23}]
    features = [{'steamid': '1', 'kast': {'numerator': 17, 'denominator': 23, 'value': 17 / 23}}]
    rows = [{'round': n, 'steamid': '1', 'live_k': int(n <= 15), 'live_d': int(n <= 14),
             'live_a': int(n <= 9), 'live_damage': 74} for n in range(1, 24)]
    attach_scores(players, [], {}, rows, {'players': []}, features)
    kpr, dpr, apr, adr = 15 / 23, 14 / 23, 9 / 23, 1702 / 23
    impact = 2.13 * kpr + 0.42 * apr - 0.41
    expected = 0.0073 * (17 / 23 * 100) + 0.3591 * kpr - 0.5329 * dpr + 0.2372 * impact + 0.0032 * adr + 0.1587
    rating = players[0]['local_rating']
    assert rating['value'] == pytest.approx(round(expected, 3))
    assert rating['version'] == 'local_linear_v3'
    assert rating['status'] == 'available'
    assert rating['components']['kpr'] == pytest.approx(round(kpr, 4))
    assert rating['components']['kast_percent'] == pytest.approx(73.91, abs=0.01)
    assert 'Rating Pro' in rating['limitations'] and rating['inputs']['rounds'] == 23


def test_local_rating_stays_null_without_rounds_or_kast():
    missing = [{'steamid': '1', 'k': 15, 'd': 14, 'a': 9, 'rounds_played': 23, 'live_damage': 1702}]
    attach_scores(missing, [], {}, [], {'players': []}, [])
    assert missing[0]['local_rating']['value'] is None
    assert missing[0]['local_rating']['status'] == 'missing_kast'
    unknown = [{'steamid': '1', 'k': 1, 'd': 1, 'a': 1, 'rounds_played': 5, 'live_damage': 100}]
    attach_scores(unknown, [], {}, [], {'players': []}, [{'steamid': '1', 'kast': {'value': None}}])
    assert unknown[0]['local_rating']['status'] == 'missing_kast'
    empty = [{'steamid': '1', 'k': 0, 'd': 0, 'a': 0, 'rounds_played': 0, 'live_damage': 0}]
    attach_scores(empty, [], {}, [], {'players': []}, [{'steamid': '1', 'kast': {'value': .5}}])
    assert empty[0]['local_rating']['value'] is None
    assert empty[0]['local_rating']['status'] == 'no_rounds'


def test_match_mvp_needs_a_win_and_uses_highest_rws():
    def match(ours, theirs):
        return {'teams': [{'score': ours, 'tracked_steamids': ['1', '2']},
                          {'score': theirs, 'tracked_steamids': []}]}

    players = [{'steamid': '1', 'stats': {'rws': {'value': 9.5}}},
               {'steamid': '2', 'stats': {'rws': {'value': 12.25}}},
               {'steamid': '3', 'stats': {'rws': {'value': None}}}]
    assert match_mvp(match(13, 7), players) == ['2']
    assert match_mvp(match(7, 13), players) == []
    assert match_mvp(match(13, 13), players) == []
    assert match_mvp(match(13, 7), [{'steamid': '1', 'stats': {}}]) == []
    tied = [{'steamid': '1', 'stats': {'rws': {'value': 10.0}}},
            {'steamid': '2', 'stats': {'rws': {'value': 10.0}}}]
    assert match_mvp(match(13, 7), tied) == ['1', '2']


def test_tracked_outcome_reads_the_tracked_side():
    def match(ours, theirs):
        return {'teams': [{'score': ours, 'tracked_steamids': ['1']}, {'score': theirs, 'tracked_steamids': []}]}

    assert tracked_outcome(match(13, 7)) == 'win'
    assert tracked_outcome(match(7, 13)) == 'loss'
    assert tracked_outcome(match(12, 12)) == 'draw'
    assert tracked_outcome({'teams': []}) is None
    assert tracked_outcome({'teams': [{'score': None, 'tracked_steamids': ['1']}, {'score': 3, 'tracked_steamids': []}]}) is None


def test_player_totals_aggregate_with_weights_and_samples():
    def stats(**kw):
        return {'rounds_played': 10, 'damage': 800, 'k': 20, 'd': 10, 'a': 5,
                'local_rating': {'value': 1.1}, 'rws': {'value': 10.0}, **kw}

    def features(headshots, shots):
        return {'headshot_rate': {'numerator': headshots, 'denominator': shots},
                'opening_duel_win_rate': {'numerator': 3, 'denominator': 4, 'value': 0.75},
                'multikill_rounds': {'2': 2, '3': 1, '4': 0, '5': 0},
                'clutches_by_size': {f'1v{n}': {'numerator': 1 if n == 1 else 0, 'denominator': 1} for n in range(1, 6)}}

    totals = player_totals([
        {'stats': stats(), 'features': features(8, 20), 'outcome': 'win'},
        {'stats': stats(rounds_played=20, damage=1400, k=10, d=20, local_rating={'value': 0.9}, rws={'value': None}),
         'features': features(4, 20), 'outcome': 'loss'}])
    assert totals['matches'] == 2 and totals['rounds'] == 30
    assert totals['results'] == {'win': 1, 'loss': 1, 'draw': 0}
    assert totals['rating'] == {'value': 1.0, 'matches': 2, 'status': 'per_match_simple_average',
                                 'versions': {'legacy_unspecified': {'value': 1.0, 'matches': 2}}}
    assert totals['rws']['value'] == 10.0 and totals['rws']['matches'] == 1
    assert totals['rws']['round_weighted']['value'] is None
    assert totals['adr'] == {'numerator': 2200, 'denominator': 30, 'value': pytest.approx(2200 / 30)}
    assert totals['kd']['value'] == 1.0 and totals['kd']['kills'] == 30 and totals['kd']['deaths'] == 30
    assert totals['headshot_rate']['value'] == pytest.approx(12 / 40)
    assert totals['opening_kills'] == {'value': 3.0, 'kills': 6, 'matches': 2, 'status': 'per_match_average'}
    assert totals['win_rate'] == {'numerator': 1, 'denominator': 2, 'value': 0.5}
    assert totals['clutches']['1v1'] == {'won': 2, 'attempts': 2}
    assert totals['clutches']['1v3'] == {'won': 0, 'attempts': 2}
    assert totals['clutch_rate'] == {'numerator': 2, 'denominator': 10, 'value': 0.2}
    assert totals['multikills'] == {'2': 4, '3': 2, '4': 0, '5': 0}
    assert '简单平均' in totals['rule']


def test_player_totals_stay_null_without_samples():
    empty = player_totals([])
    assert empty['matches'] == 0 and empty['rating']['value'] is None and empty['win_rate']['value'] is None
    assert empty['adr']['value'] is None and empty['headshot_rate']['value'] is None
    assert empty['clutch_rate'] == {'value': None, 'numerator': None, 'denominator': None}
    assert empty['opening_kills'] == {'value': None, 'kills': 0, 'matches': 0, 'status': 'per_match_average'}
    assert empty['multikills'] == {'2': None, '3': None, '4': None, '5': None}
    observed = player_totals([{'stats': {'rounds_played': 5}, 'features': {
        'survival_rate': {'denominator': 5}, 'clutches_by_size': {'1v1': {'numerator': 0, 'denominator': 0}},
        'multikill_rounds': {'2': 0}}}])
    assert observed['clutch_rate'] == {'value': None, 'numerator': 0, 'denominator': 0}
    assert observed['clutches']['1v1'] == {'won': 0, 'attempts': 0}
    assert observed['multikills'] == {'2': 0, '3': None, '4': None, '5': None}
    skipped = player_totals([{'stats': None, 'features': None, 'outcome': 'win'}])
    assert skipped['matches'] == 0 and skipped['results'] == {'win': 0, 'loss': 0, 'draw': 0}
    no_deaths = player_totals([{'stats': {'rounds_played': 5, 'damage': 100, 'k': 4, 'd': 0}, 'features': None, 'outcome': 'win'}])
    assert no_deaths['kd'] == {'value': None, 'kills': 4, 'deaths': 0}
    assert no_deaths['headshot_rate']['value'] is None and no_deaths['rating']['value'] is None


def test_team_totals_report_record_and_per_map_win_rate():
    def entry(map_name, ours, theirs, tracked=5, roster=5):
        teams = [{'score': ours, 'tracked_steamids': ['1'] * tracked}, {'score': theirs, 'tracked_steamids': []}]
        return {'roster_players': roster,
                'match': {'map_name': map_name, 'teams': teams} if map_name else {'teams': teams}}

    totals = team_totals([entry('de_mirage', 13, 7), entry('de_mirage', 5, 13), entry('de_nuke', 16, 14),
                          entry('de_nuke', 13, 13), entry(None, 13, 3), {'match': {}}])
    assert totals['matches'] == 5
    assert totals['results'] == {'win': 3, 'loss': 1, 'draw': 1}
    assert totals['win_rate'] == {'numerator': 3, 'denominator': 5, 'value': 0.6}
    assert totals['five_stack'] is True and totals['skipped_matches'] == 1
    rows = {row['map_name']: row for row in totals['maps']}
    assert rows['de_mirage'] == {'map_name': 'de_mirage', 'matches': 2, 'results': {'win': 1, 'loss': 1, 'draw': 0},
                                 'win_rate': {'numerator': 1, 'denominator': 2, 'value': 0.5}, 'tone': 'normal'}
    assert rows['de_nuke']['win_rate']['value'] == 0.5 and rows['未知地图']['matches'] == 1
    assert [row['map_name'] for row in totals['maps']] == ['de_mirage', 'de_nuke', '未知地图']
    assert '五排' in totals['rule']
    assert team_totals([])['win_rate'] == {'numerator': 0, 'denominator': 0, 'value': None}


def test_team_totals_only_counts_matches_where_the_five_played_together():
    def entry(score, score_against, tracked, roster=None):
        teams = [{'score': score, 'tracked_steamids': ['1'] * tracked}, {'score': score_against, 'tracked_steamids': []}]
        row = {'match': {'map_name': 'de_nuke', 'teams': teams}}
        if roster is not None:
            row['roster_players'] = roster
        return row

    # 五排只看名单内的账号：同队路人（tracked_steamids 里的其他人）不算，
    # 名单只有 2 人在场的那两场（正是最新上传的两场）不能影响胜率。
    totals = team_totals([entry(13, 7, 5, roster=5), entry(13, 7, 5, roster=2),
                          entry(4, 13, 5, roster=2), entry(13, 7, 4, roster=4), entry(13, 7, 1, roster=1)])
    assert totals['matches'] == 1 and totals['win_rate']['value'] == 1.0
    assert totals['skipped_matches'] == 4 and totals['results'] == {'win': 1, 'loss': 0, 'draw': 0}
    assert [row['map_name'] for row in totals['maps']] == ['de_nuke']


def test_team_totals_falls_back_to_extracted_side_for_legacy_runs():
    """没有 roster_players 的旧数据按提取到的名单人数判断，避免把历史比赛全排除。"""
    teams = [{'score': 13, 'tracked_steamids': ['1'] * 5}, {'score': 7, 'tracked_steamids': []}]
    totals = team_totals([{'match': {'map_name': 'de_nuke', 'teams': teams}}])
    assert totals['matches'] == 1


def test_sniper_colors_follow_role_priority_without_mutating_stats_or_shared_rules():
    from copy import deepcopy
    from cs2_coach.scores import player_totals, apply_sniper_role_tones, TONE_RULES, TONE_BASIS
    original_rules, original_basis = deepcopy(TONE_RULES), deepcopy(TONE_BASIS)
    totals = player_totals([])
    for field, value in [('kills', 2), ('kill_share', .15), ('accuracy', .4), ('opening_kills', .3)]:
        totals['sniper'][field]['value'] = value
    stats = deepcopy(totals['sniper'])
    other_tones = {k: v for k, v in totals['tones'].items() if not k.startswith('sniper_')}
    for profile, expected in [('sniper', 'normal'), ('secondary_sniper', 'high'), ('other', 'high')]:
        labels = [{'id': profile}, {'id': 'entry'}, {'id': 'support'}]
        if profile == 'sniper':
            labels.append({'id': 'secondary_sniper'})
        apply_sniper_role_tones(totals, {'status': 'estimated', 'labels': labels})
        assert totals['tones']['sniper_kills'] == expected
        assert totals['tone_basis']['sniper_role']['profile'] == profile
        assert totals['sniper'] == stats
        assert {k: v for k, v in totals['tones'].items() if not k.startswith('sniper_')} == other_tones
    assert TONE_RULES == original_rules and TONE_BASIS == original_basis
    totals['sniper']['accuracy']['value'] = None
    totals['sniper']['opening_kills']['value'] = 0
    apply_sniper_role_tones(totals, {'status': 'insufficient', 'labels': []})
    assert totals['tone_basis']['sniper_role']['profile'] == 'unclassified'
    assert totals['tone_rules']['sniper_kills'] == (0, 0, .5)
    assert totals['tones']['sniper_accuracy'] is None
    assert totals['tones']['sniper_opening'] == 'normal'
    for field in ('kills', 'kill_share', 'accuracy', 'opening_kills'):
        totals['sniper'][field]['value'] = 0
    apply_sniper_role_tones(totals, {'status': 'estimated', 'labels': [{'id': 'entry'}]})
    assert all(v == 'normal' for k, v in totals['tones'].items() if k.startswith('sniper_'))
    totals['sniper']['kills']['value'] = .3
    apply_sniper_role_tones(totals, {'status': 'estimated', 'labels': [{'id': 'secondary_sniper'}]})
    assert totals['tones']['sniper_kills'] == 'normal'
    assert totals['tones']['sniper_opening'] == 'normal'


def test_sniper_role_color_boundaries():
    from cs2_coach.scores import SNIPER_ROLE_TONES, tone
    for rules in SNIPER_ROLE_TONES.values():
        for key, (low, normal, high) in rules.items():
            assert tone(key, low - .00001, rules) == 'low'
            assert tone(key, low, rules) == ('below' if low < normal else 'normal')
            assert tone(key, normal, rules) == 'normal'
            assert tone(key, high, rules) == 'high'


def test_tone_rules_map_values_to_four_levels():
    from cs2_coach.scores import tone

    assert tone('rating', None) is None
    assert tone('rating', 0.5) == 'low'
    assert tone('rating', 0.9) == 'below'
    assert tone('rating', 1.0) == 'normal'
    assert tone('rating', 1.2) == 'high'
    assert tone('adr', 82.0) == 'normal' and tone('adr', 55.0) == 'below'
    assert tone('kd', 1.0) == 'normal' and tone('kd', 1.2) == 'high'
    assert tone('win_rate', 0.5) == 'normal' and tone('win_rate', 0.25) == 'low'
    assert tone('headshot_rate', 0.5) == 'normal'
    assert tone('clutch_rate', 0.3) == 'normal' and tone('clutch_rate', 0.1) == 'low'
    assert tone('opening_kills', 0.1) == 'normal' and tone('opening_kills', 0.2) == 'high'


def slump_entry(match_id, players, scores=(13, 8)):
    """一个用于「蛆」判定的最小公开比赛结构：players 为 (steamid, rating, rws, adr, rounds)。"""
    return {'id': match_id, 'status': 'complete',
            'match': {'map_name': 'de_nuke', 'round_count': 24,
                      'teams': [{'score': scores[0], 'tracked_steamids': [p[0] for p in players]},
                                {'score': scores[1], 'tracked_steamids': []}]},
            'players': [{'steamid': sid, 'status': 'complete', 'name': sid,
                         'stats': {'local_rating': {'value': rating}, 'rws': {'value': rws}, 'adr': adr,
                                   'rounds_played': rounds}}
                        for sid, rating, rws, adr, rounds in players]}


def history(prefix, sid, count, rating, rws, adr, jitter=0.03):
    """给某个玩家造一段波动正常的历史：中位数固定，MAD 不为零。"""
    rows = []
    for index in range(count):
        step = (index % 3 - 1) * jitter
        rows.append(slump_entry(f'{prefix}{index}', [(sid, rating + step, rws + step * 20, adr + step * 80, 24)]))
    return rows


def test_slump_flags_only_the_worst_deviation_of_one_match():
    sid, mate = '76561198000000001', '76561198000000002'
    matches = history('hist', sid, 7, 1.10, 11.0, 80.0) + history('mate', mate, 7, 1.05, 10.0, 78.0)
    bad = slump_entry('bad', [(sid, 0.45, 3.0, 42.0, 24), (mate, 1.02, 10.4, 79.0, 24)], scores=(13, 5))
    flagged = slump_map([*matches, bad])
    assert list(flagged) == ['bad']                      # 赢了的比赛照样可能出蛆
    assert flagged['bad']['steamid'] == sid and flagged['bad']['history_matches'] == 7
    assert flagged['bad']['score'] <= -2.0 and flagged['bad']['z']['rating'] <= -1.5
    assert 'rule' in flagged['bad']


def test_slump_ignores_a_player_who_is_consistently_low():
    sid = '76561198000000009'
    matches = history('low', sid, 7, 0.78, 6.0, 52.0)
    steady = slump_entry('steady', [(sid, 0.76, 6.1, 51.0, 24)])
    assert slump_map([*matches, steady]) == {}            # 数据低但对他自己是常态


def test_slump_needs_enough_history():
    sid = '76561198000000003'
    matches = history('few', sid, 4, 1.10, 11.0, 80.0)
    bad = slump_entry('bad', [(sid, 0.30, 2.0, 35.0, 24)])
    assert slump_map([*matches, bad]) == {}


def test_slump_skips_flat_history_and_short_matches():
    sid = '76561198000000004'
    flat = [slump_entry(f'flat{i}', [(sid, 1.10, 11.0, 80.0, 24)]) for i in range(7)]
    assert slump_map([*flat, slump_entry('bad', [(sid, 0.20, 2.0, 30.0, 24)])]) == {}
    normal = history('ok', sid, 7, 1.10, 11.0, 80.0)
    assert slump_map([*normal, slump_entry('short', [(sid, 0.20, 2.0, 30.0, 6)])]) == {}


def test_slump_keeps_one_flag_per_match():
    first, second = '76561198000000005', '76561198000000006'
    matches = history('a', first, 7, 1.10, 11.0, 80.0) + history('b', second, 7, 1.10, 11.0, 80.0)
    bad = slump_entry('bad', [(first, 0.50, 3.5, 45.0, 24), (second, 0.10, 1.0, 25.0, 24)])
    flagged = slump_map([*matches, bad])
    assert list(flagged) == ['bad'] and flagged['bad']['steamid'] == second   # 只留最差的那个


def test_player_totals_aggregate_sniper_and_utility():
    """跨场聚合：狙击（击杀/占比/命中率/首杀）与道具（投掷、致盲、闪光助攻、道具伤害）。"""
    def row(sniper_kills, hits, shots, openings, my_kills, blind, seconds, damage, assists, throws):
        return {'stats': {'rounds_played': 24, 'k': my_kills, 'flash_assists': assists},
                'features': {'sniper': {'status': 'available', 'kills': sniper_kills, 'shots_total': shots,
                                        'hits_total': hits, 'opening_kills': openings, 'rounds_total': 6,
                                        'headshot_kills': 1, 'noscope_kills': 0, 'weapons': ['awp']},
                             'utility': {'throws': {'flashbang': throws, 'smokegrenade': throws}, 'enemy_damage': damage,
                                         'enemy_blind_events': blind, 'enemy_blind_seconds_sum': seconds,
                                         'friendly_or_self_blind_events': 1, 'friendly_or_self_blind_seconds_sum': 1.5}},
                'outcome': 'win'}

    totals = player_totals([row(4, 3, 8, 2, 20, 5, 12.0, 90, 1, 4), row(2, 3, 12, 0, 20, 3, 6.0, 30, 0, 6)])
    sniper, utility = totals['sniper'], totals['utility']
    assert sniper['kills']['total'] == 6 and sniper['kills']['value'] == 3        # 场均狙击击杀
    assert sniper['kill_share']['value'] == pytest.approx(6 / 40)
    assert sniper['accuracy']['value'] == pytest.approx(6 / 20)
    assert sniper['opening_kills']['total'] == 2 and sniper['used_matches'] == 2
    assert sniper['round_share']['value'] == pytest.approx(12 / 48)
    assert utility['throws']['total'] == 20 and utility['throws_by_type']['flashbang'] == 10
    assert utility['blind_events']['value'] == 4 and utility['flash_assists']['value'] == 0.5
    assert utility['damage']['value'] == 60 and utility['friendly_blind_events']['value'] == 1
    assert player_totals([{'stats': {'rounds_played': 5}, 'features': {}, 'outcome': 'win'}])['sniper']['kills']['value'] is None
    unused = {'stats': {'rounds_played': 5}, 'features': {'sniper': {'kills': 0}}, 'outcome': 'win'}
    assert player_totals([unused])['sniper']['kills']['value'] == 0
    tones = totals['tones']
    # 放宽后 .417 颗/回合落在偏低档，不再标红。
    assert tones['utility_throws'] == 'below'
    assert {key: tones[key] for key in (
        'sniper_kills', 'sniper_accuracy', 'sniper_kill_share', 'sniper_opening',
        'utility_blind', 'utility_blind_seconds', 'utility_flash_assists', 'utility_damage')} == {
        'sniper_kills': 'normal', 'sniper_accuracy': 'normal', 'sniper_kill_share': 'normal',
        'sniper_opening': 'high', 'utility_blind': 'normal', 'utility_blind_seconds': 'normal',
        'utility_flash_assists': 'normal', 'utility_damage': 'normal'}
    empty = player_totals([{'stats': {'rounds_played': 5}, 'features': {}, 'outcome': 'win'}])
    assert empty['tones']['utility_throws'] is None
    assert empty['tones']['sniper_accuracy'] is None
    assert empty['tones']['utility_damage'] is None


def test_color_rates_use_matching_rounds_and_exclude_decoys_without_changing_display():
    def entry(rounds, openings, throws, decoys=0):
        return {'stats': {'rounds_played': rounds}, 'features': {
            'opening_duel_win_rate': {'numerator': openings},
            'utility': {'throws': {'flashbang': throws, 'decoy': decoys}}}}

    short = player_totals([entry(10, 1, 13)])
    long = player_totals([entry(30, 3, 39)])
    assert short['opening_kills']['value'] == 1 and long['opening_kills']['value'] == 3
    assert short['utility']['throws']['value'] == 13 and long['utility']['throws']['value'] == 39
    for metric in ('opening_kills', 'utility_throws'):
        assert short['tones'][metric] == long['tones'][metric]
        assert short['tones'][metric] == 'normal'
    assert player_totals([entry(10, 1, 17)])['tones']['utility_throws'] == 'high'
    with_decoys = player_totals([entry(10, 1, 13, decoys=50)])
    assert with_decoys['utility']['throws']['value'] == 63
    assert with_decoys['tones']['utility_throws'] == short['tones']['utility_throws']
    mixed = player_totals([entry(10, 1, 13), {'stats': {'rounds_played': 100}}])
    assert mixed['tone_inputs'] == short['tone_inputs']
    missing_rounds = player_totals([entry(None, 4, 50)])
    assert missing_rounds['tones']['utility_throws'] is None
    assert missing_rounds['tones']['opening_kills'] is None
    missing_events = entry(20, 2, 0)
    missing_events['features']['utility']['throws_status'] = 'missing_weapon_fire_events'
    assert player_totals([missing_events])['tones']['utility_throws'] is None


def test_population_color_boundaries_and_clutch_rule_preserved():
    from cs2_coach.scores import TONE_RULES, tone

    assert TONE_RULES['clutch_rate'] == (0.15, 0.25, 0.40)
    assert tone('kd', .98) == 'normal'
    assert tone('win_rate', .48) == 'normal'
    for key in TONE_RULES:
        low, normal, high = TONE_RULES[key]
        assert tone(key, low - .00001) == 'low'
        assert tone(key, low) == 'below'
        assert tone(key, normal) == 'normal'
        assert tone(key, high) == 'high'


def trend_entry(match_id, rating=1.0, adr=80.0, rws=10.0):
    return {'match_id': match_id,
            'stats': {'local_rating': {'value': rating}, 'adr': adr, 'rws': {'value': rws}}}


def test_trend_moving_average_uses_last_ten_valid_points():
    entries = [trend_entry(f'm{i:02d}', rating=i) for i in range(1, 13)]
    series = trend_series(entries)['metrics']['rating']
    assert [p['order'] for p in series['points']] == list(range(1, 13))
    assert series['valid_points'] == 12
    assert series['moving_average'][0] == {'order': 1, 'samples': 1, 'value': 1.0}
    assert series['moving_average'][9] == {'order': 10, 'samples': 10, 'value': 5.5}
    assert series['moving_average'][11] == {'order': 12, 'samples': 10, 'value': 7.5}


def test_trend_skips_missing_values_without_counting_them_as_zero():
    entries = [trend_entry('a', rating=None), trend_entry('b', rating=1.0), trend_entry('c', rating=2.0)]
    series = trend_series(entries)['metrics']['rating']
    assert series['points'][0]['value'] is None and series['valid_points'] == 2
    assert series['moving_average'][0] == {'order': 1, 'samples': 0, 'value': None}
    assert series['moving_average'][1] == {'order': 2, 'samples': 1, 'value': 1.0}
    assert series['moving_average'][2] == {'order': 3, 'samples': 2, 'value': 1.5}


def test_trend_window_edges_and_empty_history():
    nine = [trend_entry(f'm{i}', rating=1.0) for i in range(9)]
    assert trend_series(nine)['metrics']['rating']['moving_average'][-1]['samples'] == 9
    eleven = [trend_entry(f'm{i}', rating=i) for i in range(1, 12)]
    edge = trend_series(eleven)['metrics']['rating']['moving_average'][-1]
    assert edge == {'order': 11, 'samples': 10, 'value': 6.5}
    empty = trend_series([])
    assert empty['matches'] == 0 and empty['metrics']['rating']['points'] == []
    assert empty['rule'].startswith('趋势点按当前比赛顺序')


def test_trend_covers_rating_adr_and_rws_separately():
    entries = [trend_entry('a', rating=1.2, adr=90.0, rws=12.0), trend_entry('b', rating=0.8, adr=60.0, rws=6.0)]
    series = trend_series(entries)['metrics']
    assert [p['value'] for p in series['rating']['points']] == [1.2, 0.8]
    assert [p['value'] for p in series['adr']['points']] == [90.0, 60.0]
    assert [p['value'] for p in series['rws']['points']] == [12.0, 6.0]
    assert series['adr']['label'] == 'ADR'
