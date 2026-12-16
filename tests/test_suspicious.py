"""单场可疑行为线索：三类信号的判定边界、视野窗口与回合时间换算。"""

import math

from cs2_coach.suspicious import (BLIND_MIN_DISTANCE, KILL_MIN_DISTANCE, KIND_ORDER, SAMPLE_STEP,
                                  TRACK_MIN_SECONDS, clock_text, derive_suspicious, sight_index,
                                  track_segments, view_vector, was_seen)

SHOOTER, MATE, ENEMY, OTHER = '76561198000000001', '76561198000000002', '76561198000000009', '76561198000000010'
INTERVAL = 1 / 64
ROUND = {'round': 1, 'start_tick': 0, 'freeze_end_tick': 100, 'end_tick': 4000}
MATCH = {'map_name': 'de_dust2', 'rounds': [ROUND]}
TEAM = {SHOOTER: 2, MATE: 2, ENEMY: 3, OTHER: 3}      # 2 = T、3 = CT，和 Demo 里的 team_num 一致


def event(tick, **fields):
    row = {'tick': tick, 'analysis_round': 1, 'pre_live': False, 'post_round': False, **fields}
    if row.get('attacker_steamid') is not None:
        row.setdefault('attacker_team_num', TEAM.get(row['attacker_steamid']))
    if row.get('user_steamid') is not None:
        row.setdefault('user_team_num', TEAM.get(row['user_steamid']))
    return row


def position(steamid, tick, x, y, yaw=0.0, alive=True):
    return {'steamid': int(steamid), 'tick': tick, 'X': float(x), 'Y': float(y), 'Z': 0.0,
            'yaw': yaw, 'is_alive': alive, 'team_num': TEAM[steamid]}


def mask(steamid, tick, *seen_by):
    return {'steamid': int(steamid), 'tick': tick,
            'CCSPlayerPawn.m_bSpottedByMask': [int(value) for value in seen_by]}


class FakeDecoder:
    """只实现 derive_suspicious 用到的三个只读方法；movement 按请求的玩家与 tick 过滤。"""

    def __init__(self, movement=(), masks=()):
        self._movement, self._masks = list(movement), list(masks)

    def times(self, ticks):
        return {tick: tick * INTERVAL for tick in ticks}

    def movement(self, players, ticks):
        wanted, at = {int(player) for player in players}, set(ticks)
        return [row for row in self._movement if row['steamid'] in wanted and row['tick'] in at]

    def spotted_masks(self, requests):
        return [row for row in self._masks if str(row['steamid']) in requests
                and row['tick'] in requests[str(row['steamid'])]]


def orbit(steamid, start_tick, samples, radius=1000.0, step_degrees=2.0, yaw_follows=True):
    """绕射手画一段圆弧：对手方位不断变化，射手的准星一直贴着他。"""
    rows = []
    for index in range(samples):
        degrees = index * step_degrees
        radians = math.radians(degrees)
        x, y = radius * math.cos(radians), radius * math.sin(radians)
        rows.append(position(steamid, start_tick + index * SAMPLE_STEP, x, y, degrees if yaw_follows else 0.0))
    return rows


def no_entries(data):
    return data['players'] == {}


def test_empty_result_keeps_policy_and_coverage():
    data = derive_suspicious(FakeDecoder(), {}, {'map_name': 'de_dust2', 'rounds': []}, [SHOOTER])
    assert data['players'] == {} and data['policy']['version'] == 'suspicious_v1'
    assert data['coverage']['signals'] == {kind: 0 for kind in KIND_ORDER}


def test_view_vector_and_clock_text():
    assert view_vector(0)[0] == 1 and abs(view_vector(90)[1] - 1) < 1e-9
    assert clock_text(0) == '00:00' and clock_text(81.6) == '01:21' and clock_text(-3) == '00:00'


def test_track_segments_break_on_gaps():
    rows = [(100, 1.0, 900.0), (108, 1.0, 900.0), (124, 1.0, 900.0)]
    assert [len(segment) for segment in track_segments(rows)] == [2, 1]


def test_sight_index_and_was_seen_window():
    index = sight_index(FakeDecoder(masks=[mask(ENEMY, 132, SHOOTER)]), [(ENEMY, 100)], {SHOOTER})
    assert index == {ENEMY: [132]}
    assert was_seen(index, ENEMY, 100) and was_seen(index, ENEMY, 160)
    assert not was_seen(index, ENEMY, 100 + 2 * 32 + SAMPLE_STEP)   # 超出 ±0.5 秒就不算
    assert not was_seen(index, OTHER, 100)
    # 掩码里是队友看到的，不算“本方看到对手”？本方就是名单，看到就算
    assert was_seen(sight_index(FakeDecoder(masks=[mask(ENEMY, 132, MATE)]), [(ENEMY, 100)], {SHOOTER, MATE}),
                    ENEMY, 100)


def test_no_sight_track_needs_lock_travel_and_no_sight():
    movement = [position(SHOOTER, ROUND['freeze_end_tick'], 0.0, 0.0, 0.0)] \
               + orbit(ENEMY, ROUND['freeze_end_tick'], 18)
    shooter_yaws = orbit(ENEMY, ROUND['freeze_end_tick'], 18)      # 射手跟着转，靠 yaw 对齐在下面改写
    movement += [position(SHOOTER, row['tick'], 0.0, 0.0, row['yaw']) for row in shooter_yaws]
    data = derive_suspicious(FakeDecoder(movement=movement), {
        'player_death': [event(500, attacker_steamid=ENEMY, user_steamid=SHOOTER, weapon='ak47')],
    }, MATCH, [SHOOTER])
    entries = data['players'][SHOOTER]
    assert [entry['kind'] for entry in entries] == ['no_sight_track']
    entry = entries[0]
    assert entry['severity'] == 'high' and entry['round'] == 1 and entry['clock'] == '00:00'
    assert entry['seconds'] >= TRACK_MIN_SECONDS and entry['angle_avg'] <= 3.5
    assert entry['travel'] >= 25 and entry['moved'] >= 150 and 200 <= entry['distance'] <= 2500
    # 同一段时间里本方有人看到过他，就不算“无视野”
    seen = derive_suspicious(FakeDecoder(movement=movement, masks=[mask(ENEMY, 148, MATE)]), {
        'player_death': [event(500, attacker_steamid=ENEMY, user_steamid=SHOOTER, weapon='ak47')],
    }, MATCH, [SHOOTER, MATE])
    assert no_entries(seen)
    # 只是站着对准不动（对手没横向移动）也不算
    still = [position(SHOOTER, ROUND['freeze_end_tick'], 0.0, 0.0, 0.0)] + \
            [position(ENEMY, ROUND['freeze_end_tick'] + index * SAMPLE_STEP, 1000.0, 0.0, 0.0) for index in range(18)]
    assert no_entries(derive_suspicious(FakeDecoder(movement=still), {}, MATCH, [SHOOTER]))
    # 名单外队友不会被当成「无视野」的目标：队友永远不在本方看到的掩码里
    mate_orbit = [position(SHOOTER, ROUND['freeze_end_tick'], 0.0, 0.0, 0.0)] \
                 + [position(SHOOTER, row['tick'], 0.0, 0.0, row['yaw']) for row in orbit(MATE, ROUND['freeze_end_tick'], 18)] \
                 + orbit(MATE, ROUND['freeze_end_tick'], 18)
    assert no_entries(derive_suspicious(FakeDecoder(movement=mate_orbit), {}, MATCH, [SHOOTER, MATE]))


def test_unsighted_kill_needs_distance_and_unseen_window():
    tick = 1000
    movement = [position(SHOOTER, tick, 0.0, 0.0), position(ENEMY, tick, 1500.0, 0.0)]
    events = {'player_death': [event(tick, attacker_steamid=SHOOTER, user_steamid=ENEMY, weapon='ak47')]}
    entries = derive_suspicious(FakeDecoder(movement=movement), events, MATCH, [SHOOTER])['players'][SHOOTER]
    assert [(entry['kind'], entry['distance'], entry['weapon_label'] if 'weapon_label' in entry else entry['weapon'])
            for entry in entries] == [('unsighted_kill', 1500, 'ak47')]
    # 击杀前 2 秒内本方看到过他，说明是正常交火
    watched = derive_suspicious(FakeDecoder(movement=movement, masks=[mask(ENEMY, tick - 64, MATE)]),
                                events, MATCH, [SHOOTER, MATE])
    assert no_entries(watched)
    # 距离不够近战距离时不算
    close = derive_suspicious(FakeDecoder(movement=[position(SHOOTER, tick, 0.0, 0.0),
                                                    position(ENEMY, tick, KILL_MIN_DISTANCE - 100, 0.0)]),
                              events, MATCH, [SHOOTER])
    assert no_entries(close)
    # 对手的击杀不进来（只算名单内玩家）
    theirs = derive_suspicious(FakeDecoder(movement=movement),
                               {'player_death': [event(tick, attacker_steamid=OTHER, user_steamid=ENEMY, weapon='ak47')]},
                               MATCH, [SHOOTER])
    assert no_entries(theirs)
    # 队友伤害也不算「看不见对手时击杀」：名单外队友永远不在「本方看到过」的掩码里
    teammate = derive_suspicious(FakeDecoder(movement=[position(SHOOTER, tick, 0.0, 0.0),
                                                       position(MATE, tick, 1500.0, 0.0)]),
                                 {'player_death': [event(tick, attacker_steamid=SHOOTER, user_steamid=MATE, weapon='ak47')]},
                                 MATCH, [SHOOTER])
    assert no_entries(teammate)


def test_flash_hit_needs_blind_time_and_distance():
    blind_tick, hurt_tick = 2000, 2000 + 64
    movement = [position(SHOOTER, hurt_tick, 0.0, 0.0), position(ENEMY, hurt_tick, 700.0, 0.0)]
    events = {'player_blind': [event(blind_tick, user_steamid=SHOOTER, blind_duration=5.0)],
              'player_hurt': [event(hurt_tick, attacker_steamid=SHOOTER, user_steamid=ENEMY, weapon='m4a1')]}
    entries = derive_suspicious(FakeDecoder(movement=movement), events, MATCH, [SHOOTER])['players'][SHOOTER]
    assert [entry['kind'] for entry in entries] == ['flash_hit']
    assert 4.0 <= entries[0]['blind_left'] <= 5.0 and entries[0]['distance'] == 700
    # 同一次致盲里连续命中只留一条
    both = [position(SHOOTER, hurt_tick, 0.0, 0.0), position(ENEMY, hurt_tick, 700.0, 0.0),
            position(SHOOTER, hurt_tick + 8, 0.0, 0.0), position(ENEMY, hurt_tick + 8, 700.0, 0.0)]
    events2 = {'player_blind': events['player_blind'],
               'player_hurt': events['player_hurt'] + [event(hurt_tick + 8, attacker_steamid=SHOOTER,
                                                              user_steamid=ENEMY, weapon='m4a1')]}
    assert len(derive_suspicious(FakeDecoder(movement=both), events2, MATCH, [SHOOTER])['players'][SHOOTER]) == 1
    # 距离太近或被闪太久才命中都不算
    near = derive_suspicious(FakeDecoder(movement=[position(SHOOTER, hurt_tick, 0.0, 0.0),
                                                   position(ENEMY, hurt_tick, BLIND_MIN_DISTANCE - 100, 0.0)]),
                             events, MATCH, [SHOOTER])
    assert no_entries(near)
    late = derive_suspicious(FakeDecoder(movement=movement), {
        'player_blind': events['player_blind'],
        'player_hurt': [event(blind_tick + 200, attacker_steamid=SHOOTER, user_steamid=ENEMY, weapon='m4a1')]},
        MATCH, [SHOOTER])
    assert no_entries(late)


def test_entries_carry_round_and_clock():
    rounds = [{'round': 1, 'start_tick': 0, 'freeze_end_tick': 100, 'end_tick': 2000},
              {'round': 2, 'start_tick': 2000, 'freeze_end_tick': 2100, 'end_tick': 8000}]
    tick = 2100 + int(75 / INTERVAL)      # 第 2 回合开了 75 秒
    data = derive_suspicious(FakeDecoder(movement=[position(SHOOTER, tick, 0.0, 0.0),
                                                   position(ENEMY, tick, 1500.0, 0.0)]),
                             {'player_death': [event(tick, attacker_steamid=SHOOTER, user_steamid=ENEMY, weapon='awp')]},
                             {'map_name': 'de_dust2', 'rounds': rounds}, [SHOOTER])
    entry = data['players'][SHOOTER][0]
    assert (entry['round'], entry['clock'], entry['seconds_into_round']) == (2, '01:15', 75.0)
    assert data['coverage']['signals']['unsighted_kill'] == 1
