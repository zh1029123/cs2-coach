"""常用武器：变体归一、六项指标、主武器回合口径、击杀时间起点与跨场聚合。"""

from cs2_coach.scores import player_weapons
from cs2_coach.weapons import (MIN_KILLS_FOR_RANK, POLICY, SPOTTED_PROP, TONE_RULES, derive_weapons,
                               main_weapon, normalize, sightings, spotted_requests, tone, ttk_windows)


def death(tick, attacker, victim, weapon='ak47', headshot=False, round_number=1, teams=(2, 3),
          thrusmoke=False, penetrated=False, attackerblind=False, elapsed=30.0):
    return {'analysis_round': round_number, 'tick': tick, 'attacker_steamid': attacker, 'user_steamid': victim,
            'weapon': weapon, 'headshot': headshot, 'attacker_team_num': teams[0], 'user_team_num': teams[1],
            'game_time_seconds': tick / 64, 'round_elapsed_seconds': elapsed, 'thrusmoke': thrusmoke,
            'penetrated': penetrated, 'attackerblind': attackerblind, 'pre_live': False, 'post_round': False}


def hurt(tick, attacker, victim, weapon='ak47', damage=30, round_number=1, teams=(2, 3)):
    return {'analysis_round': round_number, 'tick': tick, 'attacker_steamid': attacker, 'user_steamid': victim,
            'weapon': weapon, 'attacker_team_num': teams[0], 'user_team_num': teams[1],
            'enemy_damage': damage, 'dmg_health': damage, 'game_time_seconds': tick / 64,
            'pre_live': False, 'post_round': False}


def shot(tick, player, hit, weapon='ak47'):
    return {'steamid': player, 'weapon': weapon, 'tick': tick, 'round': 1, 'matched_enemy_hit': hit}


def economy(round_number, inventory):
    return {'round': round_number, 'inventory': inventory}


def mask_rows(victim, end_tick, attacker=None, sighting_tick=None, lookback=320):
    """按 tick 造 spotted 掩码行：sighting_tick 起掩码里出现击杀者。"""
    rows = []
    for tick in range(end_tick - lookback, end_tick + 1):
        spotters = [attacker] if (attacker and sighting_tick is not None and tick >= sighting_tick) else []
        rows.append({'steamid': victim, 'tick': tick, 'game_time': tick / 64, SPOTTED_PROP: spotters})
    return rows


def test_normalize_merges_variants_and_drops_non_weapons():
    assert normalize('ak47_txz15') == 'ak47'
    assert normalize('awp_vip') == 'awp'
    assert normalize('m4a1_silencer_txz19') == 'm4a1_silencer'
    assert normalize('M4A1_SILENCER') == 'm4a1_silencer'
    assert normalize('  WEAPON_5ExVITALITY_M4A1_SILENCER_txz19 ') == 'm4a1_silencer'
    assert normalize('5ExClub2_ak47') == 'ak47'
    for unknown in ('5ex_ak47', 'other_ak47', '5exclub_other_ak47', '5exclub_hegrenade', '5exclub_inferno'):
        assert normalize(unknown) is None
    for value in ('world', 'planted_c4', 'inferno', 'hegrenade', 'knife_butterfly', 'taser', 'unknown_gun', None):
        assert normalize(value) is None


def test_main_weapon_prefers_primary_over_pistol():
    assert main_weapon(['AK-47', 'USP-S', 'Flashbang', 'Butterfly Knife']) == 'ak47'
    assert main_weapon(['AWP', 'Desert Eagle', 'Smoke Grenade']) == 'awp'
    assert main_weapon(['USP-S', 'Flashbang']) == 'usp_silencer'
    assert main_weapon(['Butterfly Knife', 'C4 Explosive']) is None
    assert main_weapon([]) is None


def test_held_rounds_and_deaths_only_count_the_main_weapon():
    # 第 1、3 回合 AK + USP-S（副武器不该进手枪的回合数），第 2 回合只有手枪。
    rows = [economy(1, ['AK-47', 'USP-S']), economy(2, ['USP-S']), economy(3, ['AK-47', 'USP-S'])]
    deaths = [death(100, 'me', 'enemy1', round_number=1),
              death(200, 'me', 'enemy2', weapon='usp_silencer', round_number=2),
              death(300, 'enemy5', 'me', weapon='m4a1', round_number=1),
              death(400, 'enemy6', 'me', weapon='mac10', round_number=2)]
    hurts = [hurt(90, 'me', 'enemy1', round_number=1),
             hurt(190, 'me', 'enemy2', weapon='usp_silencer', round_number=2)]
    result = derive_weapons(deaths, hurts, [], {'me': rows}, {'me'})
    weapons = {row['key']: row for row in result['players']['me']['weapons']}
    assert weapons['ak47']['adr'] == {'damage': 30.0, 'rounds': 2, 'value': 15.0}
    assert weapons['ak47']['kd'] == {'kills': 1, 'deaths': 1, 'deaths_by_weapon': 0, 'value': 1.0}
    # 手枪只在自己是主武器的第 2 回合计入：ADR 与阵亡都只算那一个回合。
    assert weapons['usp_silencer']['adr'] == {'damage': 30.0, 'rounds': 1, 'value': 30.0}
    assert weapons['usp_silencer']['kd'] == {'kills': 1, 'deaths': 1, 'deaths_by_weapon': 0, 'value': 1.0}


def test_weapon_adr_and_kd_exclude_sidearm_output_from_main_weapon_rounds():
    rows = [economy(1, ['AK-47', 'USP-S']), economy(2, ['USP-S'])]
    deaths = [death(100, 'me', 'enemy1', weapon='usp_silencer', round_number=1),
              death(200, 'me', 'enemy2', weapon='usp_silencer', round_number=2),
              death(300, 'enemy3', 'me', round_number=2)]
    hurts = [hurt(90, 'me', 'enemy1', weapon='usp_silencer', round_number=1),
             hurt(190, 'me', 'enemy2', weapon='usp_silencer', round_number=2)]
    weapon = next(row for row in derive_weapons(deaths, hurts, [], {'me': rows}, {'me'})
                  ['players']['me']['weapons'] if row['key'] == 'usp_silencer')
    assert weapon['kills'] == 2  # 武器击杀总数仍用于排名和爆头率。
    assert weapon['adr'] == {'damage': 30.0, 'rounds': 1, 'value': 30.0}
    assert weapon['kd'] == {'kills': 1, 'deaths': 1, 'deaths_by_weapon': 0, 'value': 1.0}


def test_metrics_use_held_rounds_and_shot_accuracy():
    deaths = [death(100, 'me', 'enemy1', headshot=True), death(200, 'me', 'enemy2'),
              death(300, 'me', 'enemy3'), death(400, 'me', 'enemy4'),
              death(500, 'enemy5', 'me'),          # 我持该武器时阵亡
              death(600, 'enemy6', 'me', round_number=11)]
    hurts = [hurt(64, 'me', 'enemy1'), hurt(10, 'me', 'enemy3'),
             hurt(120, 'enemy5', 'me', teams=(3, 2)),    # 我受到的伤害不算我的武器输出
             hurt(150, 'teammate', 'me', teams=(2, 2))]  # 队伤不算
    shots = [shot(tick, 'me', tick % 2 == 0) for tick in range(40)]
    rows = [economy(n, ['AK-47', 'Flashbang']) for n in range(1, 11)]
    result = derive_weapons(deaths, hurts, shots, {'me': rows}, {'me', 'teammate'})['players']['me']
    weapon = result['weapons'][0]
    assert weapon['key'] == 'ak47' and weapon['kills'] == 4
    assert weapon['headshot_kills'] == 1 and weapon['headshot_rate']['value'] == 0.25
    assert weapon['accuracy'] == {'numerator': 20, 'denominator': 40, 'value': 0.5}
    assert weapon['adr'] == {'damage': 60.0, 'rounds': 10, 'value': 6.0}
    # deaths=持该武器时阵亡（第 1 回合那次）；deaths_by_weapon=被该武器击杀（两名敌人用 AK 击杀我）
    assert weapon['kd'] == {'kills': 4, 'deaths': 1, 'deaths_by_weapon': 2, 'value': 4.0}


def test_ttk_uses_only_sighted_intervals():
    deaths = [death(1000, 'me', 'e1'), death(2000, 'me', 'e2'), death(3000, 'me', 'e3'),
              death(4000, 'me', 'e4'), death(5000, 'me', 'e5')]
    hurts = [hurt(3900, 'me', 'e4')]             # 无 spotted 起点，不能混入首次命中→击杀的时长。
    rows = (mask_rows('e1', 1000, 'me', sighting_tick=980)     # 看到 312ms 后击杀
            + mask_rows('e2', 2000, 'me', sighting_tick=1990)   # 156ms
            + mask_rows('e3', 3000, 'me', sighting_tick=2940)   # 938ms
            + mask_rows('e4', 4000)
            + mask_rows('e5', 5000, 'me', sighting_tick=None))
    windows = ttk_windows(deaths, {'me'})
    by_kill = sightings(windows, rows)
    assert by_kill[('me', 'e1', 1, 1000)]['status'] == 'ok'
    assert by_kill[('me', 'e2', 1, 2000)]['status'] == 'ok'
    result = derive_weapons(deaths, hurts, [], {'me': [economy(n, ['AK-47']) for n in range(1, 6)]},
                            {'me'}, sightings_by_kill=by_kill)['players']['me']['weapons'][0]
    ttk = result['ttk_ms']
    assert ttk['samples'] == 3 and ttk['sighted'] == 3
    assert ttk['excluded'] == {'not_spotted': 2}
    assert ttk['status'] == 'available'
    samples = [by_kill[('me', victim, 1, tick)]['visible_ms']
               for victim, tick in (('e1', 1000), ('e2', 2000), ('e3', 3000))]
    assert ttk['mean'] == round(sum(samples) / 3, 1)
    assert ttk['median'] == 312.5


def test_ttk_excludes_invisible_and_long_engagements():
    deaths = [death(1000, 'me', 'e1', thrusmoke=True), death(2000, 'me', 'e2', penetrated=True),
              death(3000, 'me', 'e3', attackerblind=True), death(4000, 'me', 'e4')]
    rows = (mask_rows('e1', 1000) + mask_rows('e2', 2000) + mask_rows('e3', 3000)
            + mask_rows('e4', 4000, 'me', sighting_tick=3745))   # 可见 255 tick ≈ 4 秒 → 长对峙
    by_kill = sightings(ttk_windows(deaths, {'me'}), rows)
    result = derive_weapons(deaths, [], [], {'me': [economy(n, ['AK-47']) for n in range(1, 5)]},
                            {'me'}, sightings_by_kill=by_kill)['players']['me']['weapons'][0]
    assert result['ttk_ms']['samples'] == 0
    assert result['ttk_ms']['excluded'] == {'invisible': 3, 'long_window': 1}
    assert result['ttk_ms']['mean'] is None and result['ttk_ms']['status'] == 'no_sighting_sample'


def test_sightings_take_the_last_contiguous_run_before_the_kill():
    death_row = death(3000, 'me', 'e1')
    rows = mask_rows('e1', 3000, 'me', sighting_tick=2880)
    # 更早还看到过一次（2740-2760），中间断开了：只取击杀前那一段。
    for row in rows:
        if 2740 <= row['tick'] < 2760:
            row[SPOTTED_PROP] = ['me']
    by_kill = sightings(ttk_windows([death_row], {'me'}), rows)
    assert by_kill[('me', 'e1', 1, 3000)]['sighting_tick'] == 2880
    assert by_kill[('me', 'e1', 1, 3000)]['visible_ms'] == round((3000 - 2880) / 64 * 1000, 1)


def test_sightings_mark_long_engagements_and_short_lookbacks():
    long_wall = death(3000, 'me', 'e1')
    by_kill = sightings(ttk_windows([long_wall], {'me'}), mask_rows('e1', 3000, 'me', sighting_tick=3000 - 260))
    assert by_kill[('me', 'e1', 1, 3000)]['status'] == 'long_window'
    # 起点落在可用回看边界上时，缺少此前未看见的采样。
    short_rows = mask_rows('e1', 3000, 'me', sighting_tick=3000 - 100, lookback=100)
    by_kill = sightings(ttk_windows([death(3000, 'me', 'e1')], {'me'}), short_rows)
    assert by_kill[('me', 'e1', 1, 3000)]['status'] == 'missing_onset'


def test_ttk_windows_and_spotted_requests_cover_each_kill():
    deaths = [death(1000, 'me', 'e1'), death(1200, 'enemy', 'me'), death(1400, 'me', 'e2', round_number=2)]
    windows = ttk_windows(deaths, {'me'})
    assert [w['victim'] for w in windows] == ['e1', 'e2']
    requests = spotted_requests(windows)
    assert set(requests) == {'e1', 'e2'} and len(requests['e1']) == 321


def test_small_samples_return_null_instead_of_zero():
    deaths = [death(100, 'me', 'enemy1'), death(200, 'me', 'enemy2')]
    result = derive_weapons(deaths, [], [shot(10, 'me', True)], {'me': [economy(1, ['AK-47'])]}, {'me'})
    weapon = result['players']['me']['weapons'][0]
    assert weapon['headshot_rate']['value'] is None and weapon['ttk_ms']['mean'] is None
    assert weapon['accuracy']['value'] is None
    assert weapon['adr']['rounds'] == 1 and weapon['adr']['value'] == 0.0
    assert weapon['status'] == 'low_sample' if weapon['kills'] < MIN_KILLS_FOR_RANK else True


def test_no_deaths_with_weapon_returns_null_kd():
    deaths = [death(100, 'me', f'enemy{n}') for n in range(3)]
    result = derive_weapons(deaths, [], [], {'me': [economy(1, ['AK-47'])]}, {'me'})
    weapon = result['players']['me']['weapons'][0]
    assert weapon['key'] == 'ak47' and weapon['kd'] == {'kills': 3, 'deaths': 0, 'deaths_by_weapon': 0, 'value': None}


def test_tone_rules_use_class_thresholds_and_reverse_ttk():
    assert tone('rifle', 'kd', 0.5) == 'low'
    assert tone('rifle', 'kd', 0.9) == 'below'
    assert tone('rifle', 'kd', 1.1) == 'normal'
    assert tone('rifle', 'kd', 1.5) == 'high'
    # ADR 沿用玩家页的全体玩家参考基准：90.22 起为紫。
    assert tone('rifle', 'adr', 93.2) == 'high' and tone('rifle', 'adr', 70.0) == 'normal'
    assert tone('sniper', 'accuracy', 0.55) == 'high'          # 狙击枪的精准度档位更严
    assert tone('rifle', 'ttk_ms', 800) == 'low'                # 击杀时间越小越好
    assert tone('rifle', 'ttk_ms', 100) == 'high'
    assert tone('rifle', 'kd', None) is None
    assert tone('pistol', 'adr', 70.0) == 'normal'
    assert tone('pistol', 'kd', 1.0) == 'normal'
    assert POLICY['version'] == 'weapon_stats_v9' and 'ttk_ms' in TONE_RULES['rifle']


def match_row(kills, hits, shots, damage, rounds, deaths, ttk_mean, ttk_samples, key='ak47', name='AK-47', held_kills=None):
    adr = {'damage': damage, 'rounds': rounds, 'value': None}
    kd = {'kills': kills if held_kills is None else held_kills, 'deaths': deaths, 'value': None}
    return {'features': {'weapon_policy_version': POLICY['version'], 'weapons': [{
        'key': key, 'name': name, 'class': 'rifle', 'icon': f'{key}.webp', 'kills': kills,
        'headshot_kills': kills // 2, 'hits': hits, 'shots': shots, 'matching_reliable': True,
        'accuracy': {'numerator': hits, 'denominator': shots, 'value': None},
        'adr': adr, 'kd': {**kd, 'deaths_by_weapon': 0}, 'usage': {'adr': adr, 'kd': kd},
        'ttk_ms': {'mean': ttk_mean, 'median': ttk_mean, 'samples': ttk_samples, 'sum_ms': ttk_mean * ttk_samples},
        'tones': {}, 'status': 'available'}]}}


def test_career_aggregation_sums_then_recomputes_and_ranks():
    entries = [match_row(6, 20, 100, 600.0, 10, 3, 300.0, 6)]
    entries.append(match_row(4, 20, 100, 400.0, 10, 1, 500.0, 4))
    entries.append(match_row(30, 80, 400, 3000.0, 40, 10, 200.0, 30, key='awp', name='AWP'))
    result = player_weapons(entries)
    assert result['matches'] == 3 and [row['key'] for row in result['weapons']] == ['awp', 'ak47']
    ak, awp = result['weapons'][1], result['weapons'][0]
    assert ak['kills'] == 10 and ak['shots'] == 200 and ak['hits'] == 40
    assert ak['accuracy']['value'] == 0.2 and ak['adr']['damage'] == 1000.0 and ak['adr']['rounds'] == 20
    assert ak['adr']['value'] == 50.0 and ak['kd']['value'] == 2.5
    assert ak['ttk_ms']['samples'] == 10 and ak['ttk_ms']['mean'] == 380.0
    assert awp['kills'] == 30 and awp['class'] == 'rifle'


def test_career_ttk_does_not_mix_old_first_hit_measurements():
    old = match_row(5, 20, 100, 500, 10, 3, 0, 5)
    old['features']['weapon_policy_version'] = 'weapon_stats_v2'
    current = match_row(5, 20, 100, 500, 10, 3, 400, 5)
    result = player_weapons([old, current])['weapons'][0]['ttk_ms']
    assert result['samples'] == 5 and result['mean'] == 400


def test_career_adr_and_kd_use_only_current_policy_observed_weapon_actions():
    old = match_row(8, 20, 100, 800, 10, 2, 300, 8)
    old['features']['weapon_policy_version'] = 'weapon_stats_v7'
    current = match_row(6, 20, 100, 360, 10, 3, 400, 6, held_kills=3)
    weapon = player_weapons([old, current])['weapons'][0]
    assert weapon['kills'] == 14
    assert weapon['adr'] == {'damage': 360.0, 'rounds': 10, 'value': 36.0}
    assert weapon['kd']['kills'] == 3 and weapon['kd']['deaths'] == 3
    assert weapon['kd']['value'] == 1.0
    assert weapon['historical_v7']['adr'] == {'damage': 800.0, 'rounds': 10, 'value': 80.0}


def test_career_aggregation_limits_to_ten_and_ignores_missing_matches():
    entries = [match_row(3, 12, 60, 300.0, 6, 1, 400.0, 3, key=f'w{n}', name=f'Gun {n}') for n in range(12)]
    entries.append({'features': {}})
    result = player_weapons(entries)
    assert result['matches'] == 12 and len(result['weapons']) == 10
    assert all(row['kills'] == 3 for row in result['weapons'])


def test_takeover_kill_does_not_use_dead_human_spotted_mask():
    kill = death(3000, 'me', 'e1')
    kill['user_bot_takeover'] = {'tick': 2900, 'health': 100}
    assert not ttk_windows([kill], {'me'})


def test_bot_lives_do_not_reuse_sighting_or_human_equipment():
    marker={'tick':120}
    normal=death(100,'p','enemy')
    bot_victim=dict(death(150,'p','enemy'),user_bot_takeover=marker)
    human_death=death(170,'other','p',teams=(3,2))
    bot_kill=dict(death(190,'p','third'),attacker_bot_takeover=marker,bot_score_credit={'attacker':True})
    uncredited=dict(death(191,'p','fourth'),attacker_bot_takeover=marker,bot_score_credit={'attacker':False})
    bot_death=dict(death(200,'other','p',teams=(3,2)),user_bot_takeover=marker,bot_score_credit={'user':False})
    hurts=[hurt(80,'p','enemy',damage=40),dict(hurt(185,'p','third',damage=30),attacker_bot_takeover=marker)]
    sightings_by_kill={('p','enemy',1,100):{'status':'ok','visible_ms':100},
                      ('p','third',1,190):{'status':'ok','visible_ms':100}}
    weapons=derive_weapons([normal,bot_victim,human_death,bot_kill,uncredited,bot_death],hurts,[],
                           {'p':[economy(1,['AK-47'])]},['p'],sightings_by_kill)['players']['p']['weapons']
    row=next(w for w in weapons if w['key']=='ak47')
    assert row['kills']==3  # The uncredited controlled kill is not a personal kill.
    assert row['kd']['kills']==2 and row['kd']['deaths']==1
    assert row['kd']['deaths_by_weapon']==1
    assert row['adr']['damage']==40  # BOT gun/equipment cannot inherit the human's inventory.
    assert row['ttk_ms']['samples']==1
    assert row['ttk_ms']['excluded']['controlled_bot']==2
