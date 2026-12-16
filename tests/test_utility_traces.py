"""地图热点 · 道具：飞行截断、路径下采样、四条影响规则与页面索引。"""

import math

from cs2_coach.heatmap import MAP_DATA
from cs2_coach.utility_traces import (FLIGHT_GAP_TICKS, KIND_ORDER, MAX_PATH_POINTS, SAMPLE_STEP,
                                      affected_points, damage_impact, derive_utility, detonation_points, fire_flight,
                                      flash_impact, flight_before, flight_index, light_entries,
                                      normalized_path, sight_blocked, smoke_impact, smoke_reversals,
                                      smoke_sight, smoke_windows, utility_index)

ATTACKER, MATE, ENEMY = '76561198000000001', '76561198000000002', '76561198000000009'
MAP = 'de_dust2'
CENTER = (MAP_DATA[MAP]['pos_x'] + MAP_DATA[MAP]['scale'] * 512,
          MAP_DATA[MAP]['pos_y'] - MAP_DATA[MAP]['scale'] * 512)


def event(tick, **fields):
    return {'tick': tick, 'analysis_round': 1, 'pre_live': False, 'post_round': False, **fields}


def flight(rows):
    """(tick, x, y) → parse_grenades 那样的飞行采样。"""
    return [{'grenade_type': 'CHEGrenadeProjectile', 'grenade_entity_id': 7, 'steamid': ATTACKER,
             'tick': tick, 'x': x, 'y': y, 'z': 0.0} for tick, x, y in rows]


def tracks(series):
    """{steamid: [(tick, x, y, yaw)]} → movement_tracks 那样的结构。"""
    return {sid: {tick: {'tick': tick, 'X': x, 'Y': y, 'Z': 0.0, 'yaw': yaw, 'is_alive': True, 'team_num': 3 if sid == ENEMY else 2, 'steamid': int(sid)}
                  for tick, x, y, yaw in rows} for sid, rows in series.items()}


def test_flight_before_stops_at_gaps_and_lookback_limit():
    samples = [(100, 0.0, 0.0), (116, 1.0, 0.0), (900, 2.0, 0.0), (916, 3.0, 0.0)]
    assert [row[0] for row in flight_before(sorted(samples), 916)] == [900, 916]
    assert flight_before(sorted(samples), 100) == [(100, 0.0, 0.0)]
    long_tail = [(0, 0.0, 0.0), (16, 1.0, 0.0), (900, 2.0, 0.0)]     # 超过 12 秒回看上限的不算同一次投掷
    assert [row[0] for row in flight_before(sorted(long_tail), 900)] == [900]
    # 长投掷（满力跳投 + 贴地滚动能到 9 秒以上）要整段留下，不能从中间截断
    long_throw = [(index, index * 4.0, 0.0) for index in range(600)]
    assert len(flight_before(long_throw, 599)) == 600
    teleport = [(0, 0.0, 0.0), (16, 4.0, 0.0), (32, 900.0, 0.0), (48, 904.0, 0.0)]   # 实体编号复用：瞬移处截断
    assert [row[0] for row in flight_before(sorted(teleport), 48)] == [32, 48]
    assert FLIGHT_GAP_TICKS == 32


def test_normalized_path_downsamples_but_keeps_endpoints():
    rows = [{'steamid': ATTACKER, 'tick': index, 'x': CENTER[0] + index * 4.4, 'y': CENTER[1] - index * 4.4,
             'z': 0.0} for index in range(60)]
    samples = [(row['tick'], row['x'], row['y'], row['z']) for row in rows]
    path = normalized_path(samples, MAP)
    assert len(path) <= MAX_PATH_POINTS
    assert path[0] == [0.5, 0.5]
    assert path[-1] == [round(0.5 + 59 / 1024, 4), round(0.5 + 59 / 1024, 4)]
    assert normalized_path(samples[:1], MAP) is None
    assert normalized_path([(0, 1e9, 1e9, 0.0), (1, 1e9, 1e9, 0.0)], MAP) is None   # 图外坐标不猜


def test_detonation_points_only_track_roster_and_live_rounds():
    events = {'hegrenade_detonate': [event(100, entityid=7, user_steamid=ATTACKER, user_team_num=2, x=0, y=0, z=0),
                                     event(200, entityid=8, user_steamid=ENEMY, user_team_num=3, x=0, y=0, z=0),
                                     {**event(300, entityid=9, user_steamid=ATTACKER, user_team_num=2, x=0, y=0, z=0),
                                      'pre_live': True}],
              'inferno_startburn': [event(400, user_steamid=ATTACKER, user_team_num=2, x=0, y=0, z=0)]}
    points = detonation_points(events, {ATTACKER, MATE})
    assert [(point['kind'], point['tick']) for point in points] == [('he', 100), ('fire', 400)]


def test_flash_impact_needs_enemy_blind_or_assist():
    point = {'kind': 'flash', 'tick': 1000, 'round': 1, 'thrower': ATTACKER, 'team_num': 2}
    assert flash_impact(point, {}) is None
    blinds = {'player_blind': [event(1004, attacker_steamid=ATTACKER, user_steamid=ENEMY, user_team_num=3,
                                    attacker_team_num=2, blind_duration=2.5, entityid=1),
                               event(1004, attacker_steamid=ATTACKER, user_steamid=MATE, user_team_num=2,
                                     attacker_team_num=2, blind_duration=3.0, entityid=1)]}
    impact = flash_impact(point, blinds)
    assert impact[0] == {'enemy_blinded': 1, 'enemy_blind_seconds': 2.5, 'assists': 0}
    assert impact[1] == '致盲 1 名敌人共 2.5 秒'
    assert flash_impact(point, {'player_blind': blinds['player_blind'][1:]}) is None   # 只闪到队友不算
    assists = {'player_death': [event(1000 + 5 * 64, attacker_steamid=MATE, user_steamid=ENEMY,
                                      assister_steamid=ATTACKER, assister_team_num=2, user_team_num=3,
                                      assistedflash=True)]}
    assert flash_impact(point, assists)[0] == {'enemy_blinded': 0, 'enemy_blind_seconds': 0.0, 'assists': 1}
    late = {'player_death': [event(1000 + 7 * 64, attacker_steamid=MATE, user_steamid=ENEMY,
                                   assister_steamid=ATTACKER, assister_team_num=2, user_team_num=3)]}
    assert flash_impact(point, late) is None


def test_damage_impact_counts_enemy_damage_in_window_only():
    point = {'kind': 'he', 'tick': 1000, 'round': 1, 'thrower': ATTACKER, 'team_num': 2}
    hurts = {'player_hurt': [event(1010, attacker_steamid=ATTACKER, user_steamid=ENEMY, user_team_num=3,
                                   attacker_team_num=2, enemy_damage=20, weapon='hegrenade'),
                             event(1030, attacker_steamid=ATTACKER, user_steamid=ENEMY, user_team_num=3,
                                   attacker_team_num=2, enemy_damage=15, weapon='hegrenade'),
                             event(1040, attacker_steamid=ATTACKER, user_steamid=MATE, user_team_num=2,
                                   attacker_team_num=2, enemy_damage=0, dmg_health=60, weapon='hegrenade'),
                             event(1200, attacker_steamid=ATTACKER, user_steamid=ENEMY, user_team_num=3,
                                   attacker_team_num=2, enemy_damage=99, weapon='hegrenade')]}
    damage, hits = damage_impact(point, hurts, ('hegrenade',), 25, 4, 64, 'he')
    assert damage == 35                                     # 队友那 60 点不算，窗口外的 99 点也不算
    assert hits == [{'sid': ENEMY, 'tick': 1010, 'k': 'he', 'v': 35}]   # 同一人合并成一条、取最早一帧
    assert damage_impact(point, hurts, ('hegrenade',), 40, 4, 64, 'he') is None
    assert damage_impact(point, hurts, ('inferno', 'molotov'), 20, 0, 512, 'fire') is None


def test_sight_blocked_needs_facing_range_and_smoke_in_between():
    enemy = {'X': 0.0, 'Y': 0.0, 'Z': 0.0, 'yaw': 0.0}
    mate = {'X': 600.0, 'Y': 0.0, 'Z': 0.0}
    smoke = {'x': 300.0, 'y': 0.0, 'z': 0.0}
    assert sight_blocked(enemy, mate, smoke) is True
    assert sight_blocked({**enemy, 'yaw': 180.0}, mate, smoke) is False             # 背对着
    assert sight_blocked({**enemy, 'yaw': 90.0}, mate, smoke) is False              # ±45° 之外
    assert sight_blocked(enemy, {'X': 2000.0, 'Y': 0.0, 'Z': 0.0}, smoke) is False  # 超出交战距离
    assert sight_blocked(enemy, mate, {'x': 900.0, 'y': 900.0, 'z': 0.0}) is False  # 烟不在连线上
    assert sight_blocked(enemy, mate, {'x': 300.0, 'y': 300.0, 'z': 0.0}) is False  # 偏离连线超过烟半径


def test_smoke_sight_counts_seconds_and_enemies():
    smoke = {'tick': 1000, 'end': 1000 + 2 * 64, 'x': 300.0, 'y': 0.0, 'z': 0.0}
    rows = [(tick, 0.0, 0.0, 0.0) for tick in range(1000, smoke['end'] + 1, SAMPLE_STEP)]
    series = tracks({ENEMY: rows, ATTACKER: [(tick, 600.0, 0.0, 0.0) for tick, *_ in rows]})
    seconds, enemies, pairs, per_enemy = smoke_sight(series, smoke, [ATTACKER], [ENEMY])
    assert seconds == 2.0 and enemies == 1 and pairs == {(ENEMY, ATTACKER)}
    assert per_enemy == {ENEMY: {'tick': 1000, 'ticks': 128, 'seconds': 2.0}}  # 失效帧之后没有持续时间
    empty = smoke_sight(tracks({ENEMY: [(1000, 0.0, 0.0, 180.0)]}), smoke, [ATTACKER], [ENEMY])
    assert empty[0] == 0.0 and empty[1] == 0


def near_smoke(ticks, x):
    return [(tick, x, 0.0, 0.0) for tick in ticks]


def test_smoke_reversals_need_approach_and_retreat():
    smoke = {'tick': 1000, 'end': 1000 + 4 * 64, 'x': 300.0, 'y': 0.0, 'z': 0.0}
    ticks = [1000, 1000 + 16, 1000 + 32, 1000 + 48]
    # 一步从烟心 500 外接近到 300（800 单位/秒），随后退回 650：算一次折返
    rows = list(zip(ticks, [800.0, 600.0, 700.0, 950.0], [0.0] * 4, [0.0] * 4))
    count, turns = smoke_reversals(tracks({ENEMY: rows}), smoke, [ENEMY])
    assert count == 1 and turns == {ENEMY: ticks[1]}                 # 折返点在离烟最近的那一帧
    wobble = list(zip(ticks[:3], [800.0, 600.0, 700.0], [0.0] * 3, [0.0] * 3))
    assert smoke_reversals(tracks({ENEMY: wobble}), smoke, [ENEMY])[0] == 0         # 没退回烟心 600 以外
    slow = list(zip(ticks[:2], [660.0, 645.0], [0.0] * 2, [0.0] * 2))
    assert smoke_reversals(tracks({ENEMY: slow}), smoke, [ENEMY])[0] == 0           # 接近速度不够


def test_smoke_impact_keeps_enemy_inside_as_note_only():
    smoke = {'kind': 'smoke', 'tick': 1000, 'end': 1000 + 3 * 64, 'thrower': ATTACKER, 'team_num': 2,
             'x': 300.0, 'y': 0.0, 'z': 0.0}
    inner = [tick for tick in range(1000, smoke['end'] + 1, SAMPLE_STEP)]
    blocked = near_smoke(inner, 0.0)
    series = tracks({ENEMY: blocked, ATTACKER: near_smoke(inner, 600.0)})
    impact, label, hits = smoke_impact(smoke, {}, series, [ATTACKER], [ENEMY])
    assert impact['blocked_seconds'] == 3.0 and '挡住 1 名敌人的视线共 3.0 秒' in label
    assert [hit['k'] for hit in hits] == ['smoke'] and hits[0]['sid'] == ENEMY
    # 只是钻烟、没挡住视线也没让人折返：不算有效
    assert smoke_impact(smoke, {}, tracks({ENEMY: near_smoke(inner, 300.0)}), [ATTACKER], [ENEMY]) is None


def test_smoke_windows_take_this_smokes_own_expiry_not_a_reused_entity_id():
    """实体编号跨回合复用：不能按编号取最后一次失效，否则烟的有效期会拉到几分钟后。"""
    points = [{'kind': 'smoke', 'tick': 1000, 'thrower': ATTACKER, 'entityid': 11, 'round': 1},
              {'kind': 'smoke', 'tick': 5000, 'thrower': ENEMY, 'entityid': 11, 'round': 2}]
    events = {'smokegrenade_expired': [{'tick': 2412, 'entityid': 11, 'analysis_round': 1},
                                       {'tick': 6412, 'entityid': 11, 'analysis_round': 2},
                                       {'tick': 999999, 'entityid': 11, 'analysis_round': 9}]}   # 同编号、超出上限
    assert smoke_windows(points, events) == {(1000, ATTACKER, 11): 2412, (5000, ENEMY, 11): 6412}
    # 只有编号对不上或时间离谱的失效事件：当成没读到，不参与判定
    assert smoke_windows(points[:1], {'smokegrenade_expired': [{'tick': 2412, 'entityid': 99}]}) == {}
    assert smoke_windows(points[:1], {'smokegrenade_expired': [{'tick': 999999, 'entityid': 11}]}) == {}


class FakeDecoder:
    """只实现 derive_utility 用到的两个只读方法。"""

    def __init__(self, grenades, movement):
        self._grenades, self._movement, self.asked = grenades, movement, []

    def grenades(self, steamids):
        self.asked.append(sorted(steamids))
        return self._grenades

    def movement(self, players, ticks):
        return self._movement


def test_affected_points_keep_one_marker_per_enemy_and_drop_off_map():
    other = '76561198000000010'
    hits = [{'sid': ENEMY, 'tick': 10, 'k': 'smoke', 'v': 3.0},
            {'sid': ENEMY, 'tick': 20, 'k': 'push', 'v': None},          # 同一人以折返为准
            {'sid': other, 'tick': 10, 'k': 'blind', 'v': 2.0}]
    positions = {ENEMY: {10: {'X': CENTER[0], 'Y': CENTER[1], 'Z': 0.0},
                         20: {'X': CENTER[0] + 100, 'Y': CENTER[1], 'Z': 0.0}},
                 other: {10: {'X': 1e9, 'Y': 1e9, 'Z': 0.0}}}             # 图外的点不猜坐标
    points = affected_points(hits, positions, MAP)
    assert points == [{'k': 'push', 'x': 0.5222, 'y': 0.5, 'l': 'all', 'v': None}]
    assert affected_points(hits, {}, MAP) == []


def test_derive_utility_keeps_only_impactful_entries():
    x, y = CENTER[0] + 100, CENTER[1]
    events = {
        'hegrenade_detonate': [event(1000, entityid=7, user_steamid=ATTACKER, user_team_num=2, x=x, y=y, z=0.0)],
        'player_hurt': [event(1010, attacker_steamid=ATTACKER, user_steamid=ENEMY, user_team_num=3,
                              attacker_team_num=2, enemy_damage=30, weapon='hegrenade')],
        'smokegrenade_detonate': [event(2000, entityid=11, user_steamid=ATTACKER, user_team_num=2, x=x, y=y, z=0.0)],
        'smokegrenade_expired': [event(2200, entityid=11)],
        'player_spawn': [event(1, user_steamid=ENEMY, user_team_num=3)],
    }
    grenades = flight([(968, x, y), (984, x, y + 20), (1000, x, y)])
    grenades += [{'grenade_type': 'CSmokeGrenadeProjectile', 'grenade_entity_id': 11, 'steamid': ATTACKER,
                  'tick': tick, 'x': x, 'y': y, 'z': 0.0} for tick in (1984, 2000)]
    decoder = FakeDecoder(grenades, [{'steamid': int(ENEMY), 'tick': 1010, 'X': x, 'Y': y + 40, 'Z': 0.0,
                                      'is_alive': True}])
    data = derive_utility(decoder, events, MAP, [ATTACKER])
    assert decoder.asked == [[ATTACKER]]                        # 只读名单内玩家的道具
    assert data['coverage']['detonations'] == 2
    assert data['coverage']['shown'] == 1
    assert data['coverage']['skipped'] == {'smoke': 1, 'flash': 0, 'he': 0, 'fire': 0}
    entries = data['players'][ATTACKER]
    assert len(entries) == 1
    entry = entries[0]
    assert (entry['kind'], entry['round'], entry['side'], entry['id']) == ('he', 1, 't', '1-he-1')
    assert entry['label'] == '对敌伤害 30' and entry['impact'] == {'enemy_damage': 30}
    assert entry['start_layer'] == entry['layer'] == 'all'
    assert len(entry['path']) >= 2
    # 被影响的敌人只落一个位置点（雷达坐标 + 层），用来在选中这条道具时标出来
    assert entry['affected'] == [{'k': 'he', 'x': round(x / MAP_DATA[MAP]['scale'] / 1024 - (MAP_DATA[MAP]['pos_x'] / MAP_DATA[MAP]['scale'] / 1024), 4),
                                  'y': round((MAP_DATA[MAP]['pos_y'] - (y + 40)) / MAP_DATA[MAP]['scale'] / 1024, 4),
                                  'l': 'all', 'v': 30}]
    assert data['coverage']['affected'] == 1
    assert ENEMY not in data['players']


def test_fire_flight_matches_by_thrower_and_landing_time():
    rows = [{'grenade_type': 'CMolotovProjectile', 'grenade_entity_id': 3, 'steamid': ATTACKER,
             'tick': tick, 'x': CENTER[0], 'y': CENTER[1], 'z': 0.0} for tick in (1368, 1384, 1400)]
    index = flight_index(rows)
    assert len(fire_flight(index, ATTACKER, 1410)) == 3         # 实体编号对不上时按投掷者就近匹配
    assert fire_flight(index, MATE, 1410) == []
    assert fire_flight(index, ATTACKER, 9999) == []


def test_utility_index_groups_by_map_and_keeps_match_slots():
    entries = light_entries([{'id': '1-he-1', 'kind': 'he', 'layer': 'all', 'round': 1, 'x': 0.5, 'y': 0.5,
                              'side': 't', 'label': '对敌伤害 30'}], thrower=ATTACKER, name='甲')
    assert entries[0]['h'] == ATTACKER and entries[0]['n'] == '甲'
    index = utility_index([('match-a', MAP, entries), ('match-a', MAP, entries),
                           ('match-b', 'de_unknown_map', entries)], radar_maps=frozenset({MAP}), crops={})
    assert len(index['maps']) == 1                              # 没有 overview 换算的地图不猜坐标
    block = index['maps'][0]
    assert block['map_name'] == MAP and block['match_ids'] == ['match-a'] and block['matches'] == 1
    assert [point['m'] for point in block['points']] == [0, 0]
    assert block['kind_counts']['he'] == 2 and list(block['kind_counts']) == list(KIND_ORDER)
    assert block['layers'] == ['all'] and block['layer_counts'] == {'all': 2}
    assert index['kinds'][0] == {'id': 'smoke', 'label': '烟'}
    box = block['crops']['main']
    assert math.isclose((box[2] - box[0]) / (box[3] - box[1]), 1.1, abs_tol=0.02)   # 统一成同一个显示框比例
