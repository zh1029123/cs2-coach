from copy import deepcopy

from cs2_coach.roles import career_roles, assign_roster_roles


def career(matches=3):
    return [{'match_id': str(i), 'stats': {'rounds_played': 20, 'k': 15, 'flash_assists': 1},
             'features': {'sniper': {'status': 'available', 'kills': 4},
                          'opening_duel_win_rate': {'numerator': 0, 'denominator': 5},
                          'trade_kill_rate': {'numerator': 3, 'denominator': 15, 'value': .2},
                          'accuracy_by_weapon': {'ak47': {'denominator': 80}, 'awp': {'denominator': 20}},
                          'utility': {'throws': {'flashbang': 15}, 'enemy_blind_events': 5}}}
            for i in range(matches)]


def test_multiple_roles_and_opening_losses_still_indicate_entry():
    entries = career()
    before = deepcopy(entries)
    result = career_roles(entries)
    assert result['labels'] == []  # 单人生涯只聚合，标签必须经名单内比较
    assert result['samples']['opening_attempts']['numerator'] == 15
    assert result['samples']['opening_attempts']['denominator'] == 60
    assert result['samples']['opening_attempts']['match_ids'] == ['0', '1', '2']
    assert entries == before


def test_short_history_and_missing_features_do_not_create_roles():
    assert career_roles(career()[:2])['status'] == 'insufficient'
    entries = career()
    for row in entries:
        row['features'] = {}
    assert career_roles(entries)['labels'] == []
    assert career_roles([])['status'] == 'insufficient'


def test_secondary_sniper_is_exclusive_and_missing_data_does_not_dilute():
    entries = career()
    for row in entries:
        row['features']['sniper']['kills'] = 2
    entries.append({'stats': {'rounds_played': 1000, 'k': 500}})
    result = career_roles(entries)
    assert result['labels'] == []
    assert result['samples']['sniper_share']['value'] == 6 / 45


def test_unreliable_trade_data_and_decoys_do_not_create_roles():
    entries = career()
    for row in entries:
        row['stats']['flash_assists'] = 0
        row['features']['trade_kill_rate']['value'] = None
        row['features']['utility']['throws'] = {'decoy': 100}
    ids = {x['id'] for x in career_roles(entries)['labels']}
    assert 'support' not in ids and 'trader' not in ids


def test_roster_relative_ranks_exclude_outsiders_and_follow_roster_changes():
    def player(sid, value):
        result = career_roles(career())
        for row in result['samples'].values():
            row['value'] = value
        return {'steamid': sid, 'roles': result}
    players = [player('a', .06), player('b', .04), player('c', .01), player('outsider', .99)]
    assign_roster_roles(players, {'a', 'b', 'c'})
    labels = lambda p: {v['id'] for v in p['roles']['labels']}
    assert 'sniper' in labels(players[0])  # 低于旧全局阈值，仍是名单内第一
    assert 'secondary_sniper' in labels(players[1])
    assert 'entry' not in labels(players[0]) and 'support' in labels(players[0])  # 旧首杀统计不能替代正面接战证据
    assert not labels(players[3])
    assert players[0]['roles']['comparisons']['sniper_share']['players'] == 3
    assign_roster_roles(players, {'b', 'c'})
    assert 'sniper' in labels(players[1]) and not labels(players[0])


def test_equal_zero_or_single_eligible_player_does_not_force_positions():
    players = [{'steamid': sid, 'roles': career_roles(career())} for sid in ('a', 'b')]
    assign_roster_roles(players, {'a', 'b'})
    assert all(not p['roles']['labels'] for p in players)
    for p in players:
        for row in p['roles']['samples'].values():
            row['value'] = 0
    assign_roster_roles(players, {'a', 'b'})
    assert all(not p['roles']['labels'] for p in players)
    assign_roster_roles(players, {'a'})
    assert players[0]['roles']['status'] == 'insufficient'


def test_distinctive_roles_need_combined_strength_and_enough_clutch_attempts():
    def player(sid, damage, kills, multi, wins, attempts):
        entries = career()
        for e in entries:
            e['stats'].update(damage=damage, k=kills)
            e['features'].update(multikill_rounds={'2': multi},
                                 survival_rate={'numerator': 10, 'denominator': 20, 'value': .5},
                                 clutch_success_rate={'numerator': wins, 'denominator': attempts, 'value': wins / attempts})
        return {'steamid': sid, 'roles': career_roles(entries)}
    players = [player('carry', 2000, 25, 5, 2, 5), player('clutch', 1500, 15, 2, 3, 5),
               player('small', 1000, 10, 1, 1, 1)]
    assign_roster_roles(players, {p['steamid'] for p in players})
    ids = lambda p: {tag['id'] for tag in p['roles']['labels']}
    assert 'carry' in ids(players[0])
    assert 'clutcher' in ids(players[1])
    assert 'clutcher' not in ids(players[2])  # 三次全胜不足以贴残局专家
    assert all(not ids(p) & {'rifler', 'trader'} for p in players)
    players[0]['roles']['samples']['multikill_rate']['value'] = 0
    assign_roster_roles(players, {p['steamid'] for p in players})
    assert 'carry' not in ids(players[0])  # 不能只凭高 ADR 称火力核心


def test_spatial_badges_require_repeated_direct_evidence_not_just_passive_stats():
    players = []
    for sid, hits in [('a', 2), ('b', 0), ('c', 0)]:
        entries = career()
        for entry in entries:
            rounds = list(range(1, 21))
            entry['stats']['k'] = 20
            entry['features']['spatial_roles'] = {
                'lurk_time': {'numerator': 10 if hits else 1, 'denominator': 20, 'value': .5 if hits else .05,
                              'rounds': rounds},
                'lurk_kills': {'numerator': hits, 'denominator': 20, 'value': hits / 20, 'rounds': rounds},
                'ambush_kills': {'numerator': hits, 'denominator': 20, 'value': hits / 20, 'rounds': rounds},
            }
        players.append({'steamid': sid, 'roles': career_roles(entries)})
    assign_roster_roles(players, {'a', 'b', 'c'})
    ids = {tag['id'] for tag in players[0]['roles']['labels']}
    assert 'lurker' in ids and 'ambusher' not in ids  # 蹲伏击杀不能推出老六
    assert players[0]['roles']['samples']['ambush_kills']['evidence_files'][0]['file'] == 'spatial_roles_v2.json'
    players[0]['roles']['samples']['ambush_kills']['numerator'] = 1
    players[0]['roles']['samples']['lurk_kills']['numerator'] = 1
    assign_roster_roles(players, {'a', 'b', 'c'})
    assert not {'lurker', 'ambusher'} & {tag['id'] for tag in players[0]['roles']['labels']}


def behavioral_player(sid, front, opening, success, trade, throws, lurk, clutch):
    entries = career(matches=6)
    rounds = list(range(1, 31))
    for entry in entries:
        entry['stats']['rounds_played'] = len(rounds)
        features = entry['features']
        features['engagement_roles'] = {
            key: {'numerator': round(value * len(rounds)), 'denominator': len(rounds), 'value': value,
                  'rounds': rounds}
            for key, value in [('front_attempts', front), ('opening_attempts_clean', opening),
                               ('trade_attempts', trade)]}
        attempts = round(opening * len(rounds))
        wins = round(success * attempts)
        features['engagement_roles']['opening_success_clean'] = {
            'numerator': wins, 'denominator': attempts, 'value': wins / attempts, 'rounds': rounds[:attempts],
        }
        features['utility']['throws'] = {'flashbang': round(throws * len(rounds))}
        features['spatial_roles'] = {'lurk_time': {'numerator': lurk * len(rounds), 'denominator': len(rounds),
                                                 'value': lurk, 'rounds': rounds}}
        features['clutch_success_rate'] = {'numerator': 0, 'denominator': round(clutch * len(rounds)), 'value': 0}
        features['survival_rate'] = {'numerator': 15, 'denominator': len(rounds), 'value': .5}
    return {'steamid': sid, 'roles': career_roles(entries)}


def role_ids(player):
    return {tag['id'] for tag in player['roles']['labels']}


def test_entry_combines_attempts_and_success_and_is_exclusive_with_passive():
    players = [behavioral_player('entry', .8, .5, .6, .7, 1, .1, .1),
               behavioral_player('middle', .5, .3, .5, .5, .5, .3, .3),
               behavioral_player('passive', .1, .1, 1, .1, .1, .8, .8)]
    assign_roster_roles(players, {p['steamid'] for p in players})
    assert 'entry' in role_ids(players[0])
    assert 'entry' not in role_ids(players[2])  # 成功率很高，但不常尝试
    assert 'ambusher' in role_ids(players[2])
    assert all(not {'entry', 'ambusher'} <= role_ids(p) for p in players)
    assert players[0]['roles']['samples']['front_attempts']['evidence_files']
    players[0]['roles']['samples']['opening_success_clean']['denominator'] = 9
    assign_roster_roles(players, {p['steamid'] for p in players})
    assert 'entry' not in role_ids(players[0])


def test_passive_requires_every_behavior_and_excludes_median_ties_or_missing_data():
    baseline = [behavioral_player('a', .7, .5, .6, .7, 1, .1, .1),
                behavioral_player('b', .5, .3, .5, .5, .5, .3, .3),
                behavioral_player('c', .1, .1, .4, .1, .1, .8, .8)]
    for key in ('front_attempts', 'trade_attempts', 'throws', 'lurk_time', 'late_clutch'):
        players = deepcopy(baseline)
        players[2]['roles']['samples'][key]['value'] = players[1]['roles']['samples'][key]['value']
        assign_roster_roles(players, {'a', 'b', 'c'})
        assert 'ambusher' not in role_ids(players[2]), key
        del players[2]['roles']['samples'][key]
        assign_roster_roles(players, {'a', 'b', 'c'})
        assert 'ambusher' not in role_ids(players[2]), key
