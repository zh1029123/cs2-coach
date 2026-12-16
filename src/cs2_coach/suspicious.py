"""单场「可疑行为」线索：把值得人工回看 Demo 的少数行为整理成清单（纯本地计算，不进 AI 输入）。

**当前状态：没有接入任何页面与接口（已关闭）。** 初版按下面口径在 38 场里跑出 24 场有线索，
判定为误报太多：判据依赖 Demo 的 `m_bSpottedByMask`，而它对短暂露头会漏记（实测长距离击杀里约
四分之一在击杀瞬间读不到），正常交火被算成「无视野」；同时初版只算名单内玩家，没有覆盖整局 10 人。
重定方案后再决定是否接回 `pipeline.py` / `web.py` / 前端。

定位先说清楚：这里只给**线索**，不作判定。每一条都可能是听声、穿烟、穿墙、常规预瞄或
队友报点的正常打法，也可能什么都不是；它的用途只是让人知道「这场比赛的第几回合
第几分钟，这个人做了什么值得打开 Demo 看一眼的事」。

- 只算正式回合里名单内玩家自己的行为；对手只参与判定，不写入身份、位置或轨迹，
  落盘的只有派生数字（秒数、角度、距离、次数）。
- 不调用 AI、不进 AI 输入，也不影响任何评分或「蛆」标志。
- 每类信号都要满足全部条件才写入，没有就是没有：本场可能一条都没有。
"""

import math
from bisect import bisect_left
from collections import defaultdict

from .features import enemy, live, weapon_name

SIDECAR = 'suspicious_v1.json'

SAMPLE_STEP = 8            # 8 tick（约 0.125 秒）一采样，准星与移动判定都用它
SIGHT_PAD_TICKS = 32       # 视野掩码按秒稀疏更新，判定时前后各容 0.5 秒

# 无视野跟枪
TRACK_MIN_SECONDS = 2.0
TRACK_MAX_ANGLE = 3.5
TRACK_MIN_DISTANCE = 200.0
TRACK_MAX_DISTANCE = 2500.0
TRACK_MIN_TRAVEL = 25.0
TRACK_MIN_MOVE = 150.0

# 看不见对手时击杀
KILL_MIN_DISTANCE = 1400.0
KILL_MIN_UNSEEN_SECONDS = 2.0   # 击杀前这段时间里本方一次都没看到过这个对手

# 闪光致盲中命中
BLIND_MIN_SECONDS = 4.0
BLIND_MIN_DISTANCE = 500.0
BLIND_MERGE_SECONDS = 3.0       # 同一次致盲里的连续命中只记一条（按第一次，那时致盲最重）

FIREARMS = {'ak47', 'm4a1', 'm4a1_silencer', 'galilar', 'famas', 'aug', 'sg556', 'awp', 'ssg08',
            'scar20', 'g3sg1', 'mac10', 'mp9', 'mp7', 'mp5sd', 'ump45', 'p90', 'bizon', 'glock',
            'usp_silencer', 'hkp2000', 'p250', 'fiveseven', 'tec9', 'elite', 'deagle', 'revolver',
            'xm1014', 'mag7', 'sawedoff', 'nova', 'm249', 'negev'}

# 页面按这个顺序分组展示；severity 只用来分颜色，不参与判定。
KIND_ORDER = ('no_sight_track', 'unsighted_kill', 'flash_hit')
KIND_RANK = {kind: index for index, kind in enumerate(KIND_ORDER)}
KIND_LABEL = {'no_sight_track': '无视野跟枪', 'unsighted_kill': '看不见对手时击杀', 'flash_hit': '闪光致盲中命中'}
SEVERITY = {'no_sight_track': 'high', 'unsighted_kill': 'medium', 'flash_hit': 'medium'}

POLICY = {
    'version': 'suspicious_v1',
    'scope': '正式回合内名单内玩家自己的行为；名单外队友与对手只参与判定，不写入身份、位置或轨迹。',
    'nature': '这里只是线索、不是判定：每条都可能是听声、穿烟、穿墙、预瞄或队友报点这类正常打法，'
              '需要人工回看本场 Demo 核实。纯本地计算，不调用 AI、不进 AI 输入，也不影响任何评分。',
    'signals': {
        'no_sight_track': {
            'label': KIND_LABEL['no_sight_track'], 'severity': 'high',
            'definition': '准星连续 ≥%.1f 秒对准 %.0f–%.0f 单位外的一个对手，这段时间里本方没有任何人看到过他；'
                          '同时要求准星平均偏差 ≤%.1f°、对手方位累计变化 ≥%.0f°、对手位移 ≥%.0f 单位。'
                          % (TRACK_MIN_SECONDS, TRACK_MIN_DISTANCE, TRACK_MAX_DISTANCE,
                             TRACK_MAX_ANGLE, TRACK_MIN_TRAVEL, TRACK_MIN_MOVE),
            'evidence': '持续秒数、平均与最大准星偏差、平均距离、对手位移与方位变化。',
            'limits': '听脚步、队友报点、常见预瞄位、穿烟后继续跟人都会命中这一条；'
                      '只看准星与对方是否露头，不看有没有开枪，也不判断对方在哪一侧。',
        },
        'unsighted_kill': {
            'label': KIND_LABEL['unsighted_kill'], 'severity': 'medium',
            'definition': '在 ≥%.0f 单位外击杀一个对手，而击杀之前的 %.1f 秒里（再加前后各 0.5 秒的容忍）'
                          '本方都没有任何人看到过他。' % (KILL_MIN_DISTANCE, KILL_MIN_UNSEEN_SECONDS),
            'evidence': '击杀所在回合与时间、距离、使用的武器。',
            'limits': '穿烟、隔墙打到、听声提前开枪、对手刚露头就被点掉都会命中这一条，'
                      '它是三个信号里最容易被正常打法命中的一个；不区分是不是穿墙，也不判断子弹路径。',
        },
        'flash_hit': {
            'label': KIND_LABEL['flash_hit'], 'severity': 'medium',
            'definition': '自己还在闪光致盲期间（剩余 ≥%.1f 秒）命中 ≥%.0f 单位外的对手。'
                          % (BLIND_MIN_SECONDS, BLIND_MIN_DISTANCE),
            'evidence': '回合与时间、致盲剩余秒数、距离、使用的武器。',
            'limits': '闪光时长取自 Demo 的致盲事件，包含视力恢复中的尾部时间；'
                      '被闪后凭记忆开枪、听声开火都会命中这一条。',
        },
    },
}


def participants(events):
    """本场出现过的所有玩家，用来把对手与名单内玩家分开。"""
    seen = set()
    for name in ('player_death', 'player_hurt', 'player_blind', 'player_spawn'):
        for event in events.get(name, []):
            for key in ('attacker_steamid', 'user_steamid', 'assister_steamid'):
                if event.get(key):
                    seen.add(str(event[key]))
    return seen


def view_vector(yaw):
    """由偏航角得到水平朝向单位向量（本功能只判水平方向，不用俯仰）。"""
    angle = math.radians(yaw or 0.0)
    return math.cos(angle), math.sin(angle)


def angle_between(a, b):
    dot = max(-1.0, min(1.0, a[0] * b[0] + a[1] * b[1]))
    return math.degrees(math.acos(dot))


def bearing(dx, dy):
    return math.degrees(math.atan2(dy, dx))


def yaw_delta(a, b):
    delta = abs(a - b) % 360
    return min(delta, 360 - delta)


def clock_text(seconds):
    seconds = max(0, int(seconds))
    return '%02d:%02d' % (seconds // 60, seconds % 60)


def sampled_frames(decoder, players, ticks):
    """逐 tick 的位置与朝向；返回 {tick: {steamid: 行}}（跳过没读到的行）。"""
    frame = defaultdict(dict)
    if not ticks:
        return frame
    for row in decoder.movement(players, ticks):
        if row.get('X') is None or row.get('tick') is None:
            continue
        frame[int(row['tick'])][str(row['steamid'])] = row
    return frame


def positions_at(decoder, wanted):
    """按 (steamid, tick) 精确取位置，用于事件发生那一帧的距离判定。"""
    wanted = sorted({(str(sid), int(tick)) for sid, tick in wanted if tick is not None})
    found = {}
    if not wanted:
        return found
    for row in decoder.movement([int(sid) for sid, _ in wanted], sorted({tick for _, tick in wanted})):
        if row.get('X') is None or row.get('tick') is None:
            continue
        found[(str(row['steamid']), int(row['tick']))] = row
    return found


def distance(a, b):
    return math.sqrt((a['X'] - b['X']) ** 2 + (a['Y'] - b['Y']) ** 2 + (a['Z'] - b['Z']) ** 2)


def sight_index(decoder, pairs, ids):
    """本方「看到过谁」的时间点：返回 {steamid: 升序 tick 列表}。

    掩码是稀疏更新的，按事件 tick 前后各 0.5 秒扫一遍，只要有一帧标着本方就算看到过。
    """
    requests = defaultdict(set)
    for sid, tick in pairs:
        requests[sid].update(range(tick - SIGHT_PAD_TICKS, tick + SIGHT_PAD_TICKS + 1, SAMPLE_STEP))
    seen = defaultdict(set)
    for row in decoder.spotted_masks(requests):
        mask = {str(value) for value in (row.get('CCSPlayerPawn.m_bSpottedByMask') or [])}
        if mask & ids:
            seen[str(row['steamid'])].add(int(row['tick']))
    return {sid: sorted(ticks) for sid, ticks in seen.items()}


def was_seen(index, sid, tick):
    ticks = index.get(sid)
    if not ticks:
        return False
    position = bisect_left(ticks, tick - SIGHT_PAD_TICKS)
    return position < len(ticks) and ticks[position] <= tick + SIGHT_PAD_TICKS


def live_events(events, name, ids):
    """正式回合里名单内玩家**打到对手**的伤害/击杀事件（队友伤害与自伤不算）。

    武器名按项目统一的写法归一（去掉 `weapon_` 前缀与 `_txz` 后缀），
    否则 `m4a1_silencer_txz15` 这种变体会漏掉。
    """
    rows = []
    for event in events.get(name, []):
        if str(event.get('attacker_steamid') or '') not in ids or not live(event) or not enemy(event):
            continue
        if event.get('tick') is None:
            continue
        weapon = weapon_name(event.get('weapon'))
        if weapon not in FIREARMS:
            continue
        rows.append({'tick': int(event['tick']), 'attacker': str(event['attacker_steamid']),
                     'victim': str(event['user_steamid']), 'weapon': weapon})
    return rows


def track_segments(rows):
    """把「准星一直挂在同一个对手身上」的采样点切成连续段；采样断口（含跨回合）即断开。"""
    segments, current, last = [], [], None
    for item in rows:
        if current and item[0] - last != SAMPLE_STEP:
            segments.append(current)
            current = []
        current.append(item)
        last = item[0]
    if current:
        segments.append(current)
    return segments


def derive_suspicious(decoder, events, match, ids):
    """生成一场比赛的可疑行为边车；按玩家分组，只保留全部条件都满足的条目。"""
    ids = [str(sid) for sid in dict.fromkeys(ids)]
    id_set = set(ids)
    opponents = sorted(participants(events) - id_set)
    rounds = match.get('rounds') or []
    coverage = {'rounds': len(rounds), 'signals': {kind: 0 for kind in KIND_ORDER},
                'without_position': 0, 'without_visibility': 0}
    result = {'schema_version': 1, 'map_name': match.get('map_name'), 'policy': POLICY,
              'players': {}, 'coverage': coverage}
    if not rounds or not ids or not opponents:
        return result
    marks = decoder.times([1, 2])
    interval = marks.get(2, 0) - marks.get(1, 0)
    if not interval or interval <= 0:
        return result

    def locate(tick):
        for row in rounds:
            if row['freeze_end_tick'] <= tick <= row['end_tick']:
                return row['round'], (tick - row['freeze_end_tick']) * interval
        return None, None

    entries = defaultdict(list)

    def note(kind, sid, tick, **fields):
        number, seconds = locate(tick)
        if number is None:
            return
        entries[sid].append({'kind': kind, 'severity': SEVERITY[kind], 'round': number, 'tick': tick,
                             'seconds_into_round': round(seconds, 1), 'clock': clock_text(seconds), **fields})
        coverage['signals'][kind] += 1

    # ---- 1 无视野跟枪 ----
    ticks = sorted({tick for row in rounds
                    for tick in range(row['freeze_end_tick'], row['end_tick'] + 1, SAMPLE_STEP)})
    frame = sampled_frames(decoder, [*ids, *opponents], ticks)
    aimed = defaultdict(list)
    for tick in sorted(frame):
        standing = frame[tick]
        for sid in ids:
            me = standing.get(sid)
            if not me or me.get('is_alive') is False or me.get('yaw') is None:
                continue
            look = view_vector(me['yaw'])
            for foe in opponents:
                target = standing.get(foe)
                if not target or target.get('is_alive') is False:
                    continue
                # 只算对手：同队的名单外队友永远不在「本方看到过」的掩码里，会把队友当成无视野目标。
                if None in (me.get('team_num'), target.get('team_num')) or me['team_num'] == target['team_num']:
                    continue
                gap = (target['X'] - me['X'], target['Y'] - me['Y'])
                span = math.hypot(*gap)
                if span > TRACK_MAX_DISTANCE or span < TRACK_MIN_DISTANCE:
                    continue
                angle = angle_between(look, (gap[0] / span, gap[1] / span))
                if angle <= TRACK_MAX_ANGLE:
                    aimed[(sid, foe)].append((tick, angle, distance(me, target)))
    if aimed:
        index = sight_index(decoder, [(foe, tick) for (_, foe), rows in aimed.items() for tick, _, _ in rows], id_set)
        for (sid, foe), rows in aimed.items():
            for segment in track_segments(rows):
                span = (segment[-1][0] - segment[0][0]) * interval
                if span < TRACK_MIN_SECONDS:
                    continue
                if any(was_seen(index, foe, tick) for tick, _, _ in segment):
                    continue
                bearings, moved, previous = [], 0.0, None
                for tick, _, _ in segment:
                    me, target = frame[tick].get(sid), frame[tick].get(foe)
                    bearings.append(bearing(target['X'] - me['X'], target['Y'] - me['Y']))
                    if previous is not None:
                        moved += math.hypot(target['X'] - previous['X'], target['Y'] - previous['Y'])
                    previous = target
                travel = sum(yaw_delta(a, b) for a, b in zip(bearings, bearings[1:]))
                if travel < TRACK_MIN_TRAVEL or moved < TRACK_MIN_MOVE:
                    continue
                angles = [item[1] for item in segment]
                gaps = [item[2] for item in segment]
                note('no_sight_track', sid, segment[0][0], seconds=round(span, 1),
                     angle_avg=round(sum(angles) / len(angles), 2), angle_max=round(max(angles), 2),
                     distance=round(sum(gaps) / len(gaps)), moved=round(moved), travel=round(travel))

    # ---- 2 看不见对手时击杀 ----
    kills = live_events(events, 'player_death', id_set)
    if kills:
        shots = positions_at(decoder, [(row['attacker'], row['tick']) for row in kills]
                                      + [(row['victim'], row['tick']) for row in kills])
        # 击杀前留出的那段「一直没看到」窗口：每一帧都要扫到，不能只看击杀那一帧。
        window = int(KILL_MIN_UNSEEN_SECONDS / interval)
        watched = [(row['victim'], tick) for row in kills
                   for tick in range(row['tick'] - window, row['tick'] + 1, SAMPLE_STEP)]
        index = sight_index(decoder, watched, id_set)
        for kill in kills:
            tick = kill['tick']
            shooter = shots.get((kill['attacker'], tick))
            victim = shots.get((kill['victim'], tick))
            if not shooter or not victim:
                coverage['without_position'] += 1
                continue
            if any(was_seen(index, kill['victim'], t)
                   for t in range(tick - window, tick + 1, SAMPLE_STEP)):
                coverage['without_visibility'] += 1
                continue
            span = distance(shooter, victim)
            if span < KILL_MIN_DISTANCE:
                continue
            note('unsighted_kill', kill['attacker'], tick, distance=round(span), weapon=kill['weapon'])

    # ---- 3 闪光致盲中命中 ----
    hurts = live_events(events, 'player_hurt', id_set)
    blinds = defaultdict(list)
    for event in events.get('player_blind', []):
        if str(event.get('user_steamid')) not in id_set or not live(event) or event.get('tick') is None:
            continue
        duration = float(event.get('blind_duration') or 0)
        if duration > 0:
            blinds[str(event['user_steamid'])].append((int(event['tick']), int(event['tick']) + duration / interval))
    if hurts and blinds:
        shots = positions_at(decoder, [(row['attacker'], row['tick']) for row in hurts]
                                      + [(row['victim'], row['tick']) for row in hurts])
        merge_ticks = int(BLIND_MERGE_SECONDS / interval)
        noted = {}
        for hurt in hurts:
            tick, sid = hurt['tick'], hurt['attacker']
            if sid in noted and tick - noted[sid] <= merge_ticks:
                continue
            left = max([(end - tick) * interval for start, end in blinds.get(sid, []) if start <= tick <= end] or [0.0])
            if left < BLIND_MIN_SECONDS:
                continue
            shooter = shots.get((sid, tick))
            victim = shots.get((hurt['victim'], tick))
            if not shooter or not victim:
                coverage['without_position'] += 1
                continue
            span = distance(shooter, victim)
            if span < BLIND_MIN_DISTANCE:
                continue
            noted[sid] = tick
            note('flash_hit', sid, tick, blind_left=round(left, 1), distance=round(span),
                 weapon=hurt['weapon'])

    for sid, rows in entries.items():
        rows.sort(key=lambda row: (KIND_RANK.get(row['kind'], len(KIND_ORDER)), row['tick']))
        result['players'][sid] = rows
    return result
