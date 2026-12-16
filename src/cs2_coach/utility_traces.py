"""地图热点 · 道具：名单内玩家的高影响手雷落点与飞行路径（纯本地计算，不进 AI 输入）。

- 只提取名单内玩家在正式回合投出的道具；对手与名单外队友的道具不提取、不展示。
- 只写入影响达标的道具，无效或低效的只留在覆盖计数里：
  闪光：致盲 ≥1 名敌人，或引爆后 6 秒内拿到助攻；
  高爆：对敌伤害 ≥25；燃烧：对敌伤害 ≥20（8 秒窗口）；
  烟：挡住敌人视线 ≥2 秒，或敌人在烟前折返（接近后 6 秒内退回 ≥250 单位）。
- 烟的判定会瞬时读取敌人位置与朝向，只落盘派生数字（秒数、次数、人数），
  不保存敌人的移动轨迹。
- 每条道具另外记录**被影响的敌人位置点**（被闪 / 被炸 / 被烧 / 被烟挡住的人），
  只在这条道具被点开时显示、不进 AI 输入；位置点是单帧快照，不是轨迹。
- 路径是道具自己的飞行轨迹：从投掷点截到落点，烟雾散开后的烟体行不算轨迹。
"""

import math
from collections import defaultdict

from .analysis import actor_life_key, credited_assist, enemy_event
from .features import finite_nonnegative, weapon_name
from .heatmap import MAP_DATA, SIDE_BY_TEAM, image_crop, image_for, layer_images, layer_of, radar_xy
from .weapons import live

SIDECAR = 'utility_v1.json'

MAX_PATH_POINTS = 16         # 路径下采样后的点数（首尾必留）
AFFECTED_MAX = 8             # 单条道具最多记录这么多个被影响的敌人（按影响大小取前几）
FLIGHT_GAP_TICKS = 32        # 相邻采样超过这个间隔视为另一次投掷（实体编号会复用）
# 一次投掷最多回看 12 秒：实测最长的一次烟是 618 tick（约 9.7 秒，满力跳投加贴地滚动），
# 原来的 5 秒上限会把这类道具从中间截断，起点落到半空。
FLIGHT_MAX_TICKS = 768
# 相邻两帧位移超过它（≈16000 单位/秒）只可能是实体编号被复用或坐标瞬移；
# 实测「落地那一帧」最多跳 101 单位，所以阈值留了 2.5 倍余量，不会切掉正常飞行。
FLIGHT_JUMP_UNITS = 256.0

KIND_BY_TYPE = {'CSmokeGrenadeProjectile': 'smoke', 'CFlashbangProjectile': 'flash',
                'CHEGrenadeProjectile': 'he', 'CMolotovProjectile': 'fire'}
DETONATE_EVENT = {'smoke': 'smokegrenade_detonate', 'flash': 'flashbang_detonate', 'he': 'hegrenade_detonate'}
KIND_LABEL = {'smoke': '烟', 'flash': '闪光', 'he': '高爆', 'fire': '燃烧'}
KIND_ORDER = ('smoke', 'flash', 'he', 'fire')

FLASH_BLIND_BEFORE = 4        # 引爆前后各留一点余量：致盲事件就发生在引爆那一帧附近
FLASH_BLIND_AFTER = 40
FLASH_ASSIST_SECONDS = 6
HE_WINDOW_BEFORE = 4
HE_WINDOW_AFTER = 64
HE_DAMAGE_MIN = 25
FIRE_DAMAGE_SECONDS = 8
FIRE_DAMAGE_MIN = 20

SMOKE_RADIUS = 144.0          # CS2 烟雾球半径：烟心到视线连线的距离小于它算挡住
SMOKE_SIGHT_RANGE = 1200.0    # 超出交战距离的视线不计
SMOKE_FACING_DEGREES = 45.0   # 敌人朝向与视线方向的夹角上限
SMOKE_SIGHT_MIN_SECONDS = 2.0
SMOKE_REVERSAL_NEAR = 350.0   # 敌人接近到这个距离算“到了烟前”
SMOKE_REVERSAL_SPEED = 100.0  # 接近速度下限（单位/秒）
SMOKE_REVERSAL_BACK = 250.0   # 折返至少退回的距离
SMOKE_REVERSAL_SECONDS = 6.0  # 折返的观察窗口
SMOKE_REVERSAL_EXIT = 600.0   # 折返后要离开到这么远才算数
SMOKE_INSIDE_NOTE_SECONDS = 2.0
# 一次烟从引爆到失效实测都是 1412 tick（约 22 秒）；同编号的失效事件离得比这还远，
# 只可能是实体编号跨回合被复用，宁可当成没读到这条烟的失效时刻。
SMOKE_MAX_TICKS = 2500
SAMPLE_STEP = 16              # 4Hz 采样：视线与移动判定都用它
SAMPLE_PRE = 128              # 烟前 2 秒用来判断敌人是不是在接近

POLICY = {
    'version': 'utility_v4',
    'scope': '正式回合内名单内玩家投出的道具；对手与名单外队友的道具不提取。',
    'shown': '只展示影响达标的道具：只闪到队友、零伤害的雷与火、没挡住视线也没让人折返的烟都不写入，'
             '只在覆盖计数里留数量。',
    'impact': '效果限同一正式交战回合；重叠时间窗内只归给实体可唯一绑定的道具，未能确定的事件单计覆盖。闪光＝致盲 ≥1 名敌人或引爆后 %d 秒内拿到计分助攻；高爆＝有效敌伤 ≥%d；'
              '燃烧＝对敌伤害 ≥%d（%d 秒窗口）；烟＝挡住视线 ≥%.1f 秒，或敌人在烟前折返。'
              % (FLASH_ASSIST_SECONDS, HE_DAMAGE_MIN, FIRE_DAMAGE_MIN, FIRE_DAMAGE_SECONDS, SMOKE_SIGHT_MIN_SECONDS),
    'smoke_sight': '烟挡住视线＝敌人与名单内队员的连线穿过烟雾球（半径 %.0f 单位、按三维直线算）、'
                   '两者在 %.0f 单位内且敌人朝这个方向（±%.0f°）；这是几何近似，不判断墙体遮挡。'
                   '判定时瞬时读取敌人位置与朝向，只落盘秒数与人数，不保存敌人坐标。'
                   % (SMOKE_RADIUS, SMOKE_SIGHT_RANGE, SMOKE_FACING_DEGREES),
    'smoke_push': '连续采样中以径向速度 ≥%.0f 单位/秒接近到烟心三维距离 %.0f 内，垂直差限定在烟半径内；随后 %.0f 秒内沿来向回撤 ≥%.0f 且离烟心 ≥%.0f。'
                  '只描述移动事实，不解释敌人意图。'
                  % (SMOKE_REVERSAL_SPEED, SMOKE_REVERSAL_NEAR, SMOKE_REVERSAL_SECONDS,
                     SMOKE_REVERSAL_BACK, SMOKE_REVERSAL_EXIT),
    'path': '路径是道具自己的飞行位置逐帧下采样（最多 %d 点，含投掷点与落点）；'
            '落点取引爆事件坐标，烟的结束时间取烟雾失效事件。' % MAX_PATH_POINTS,
    'affected': '被影响的敌人：闪光＝被致盲的人，高爆与燃烧＝吃到伤害的人，'
                '烟＝被挡住视线、在烟前折返或在烟里停留的人。只记录这些人的位置点（单帧快照、没有轨迹），'
                '选中这条道具时才在图上标出来，不进 AI 输入。',
    'limits': '不评价道具扔得好不好、不做战术推断；没有样本就不写入。',
}


def detonation_points(events, ids):
    """名单内玩家在正式回合引爆的道具；燃烧弹用燃烧起点事件。"""
    points = []
    for kind, name in DETONATE_EVENT.items():
        for event in events.get(name, []):
            if live(event) and event.get('user_steamid') in ids:
                points.append({'kind': kind, 'entityid': event.get('entityid'), 'tick': int(event['tick']),
                               'x': event.get('x'), 'y': event.get('y'), 'z': event.get('z'),
                               'thrower': event['user_steamid'], 'team_num': event.get('user_team_num'),
                               'round': event.get('analysis_round')})
    for event in events.get('inferno_startburn', []):
        if live(event) and event.get('user_steamid') in ids:
            points.append({'kind': 'fire', 'entityid': event.get('entityid'), 'tick': int(event['tick']),
                           'x': event.get('x'), 'y': event.get('y'), 'z': event.get('z'),
                           'thrower': event['user_steamid'], 'team_num': event.get('user_team_num'),
                           'round': event.get('analysis_round')})
    points.sort(key=lambda point: point['tick'])
    return points


def participants(events):
    """本场出现过的所有玩家；用来把对手与名单内玩家区分开。"""
    seen = set()
    for name in ('player_death', 'player_spawn', 'player_hurt', 'player_blind'):
        for event in events.get(name, []):
            for key in ('attacker_steamid', 'user_steamid', 'assister_steamid'):
                if event.get(key):
                    seen.add(event[key])
    return seen


def flight_index(rows):
    """按（道具类型、实体编号、投掷者）收拢飞行采样；实体编号会跨回合复用，交给截断逻辑处理。"""
    index = defaultdict(list)
    for row in rows:
        kind = KIND_BY_TYPE.get(row.get('grenade_type'))
        if kind is None or row.get('x') is None or row.get('y') is None or row.get('tick') is None:
            continue
        index[(kind, int(row['grenade_entity_id']), str(row['steamid']))].append(
            (int(row['tick']), row['x'], row['y'], row.get('z')))
    for samples in index.values():
        samples.sort()
    return index


def flight_before(samples, tick):
    """从落点往回截一段连续飞行；间隔过大、瞬移或超过回看上限就停。"""
    picked = [sample for sample in samples if sample[0] <= tick]
    if not picked:
        return []
    segment = []
    for index in range(len(picked) - 1, -1, -1):
        if segment and (picked[index + 1][0] - picked[index][0] > FLIGHT_GAP_TICKS
                        or picked[-1][0] - picked[index][0] > FLIGHT_MAX_TICKS
                        or math.dist(picked[index][1:4], picked[index + 1][1:4]) > FLIGHT_JUMP_UNITS):
            break
        segment.append(picked[index])
    return segment[::-1]


def normalized_path(samples, map_name, points=MAX_PATH_POINTS):
    """飞行采样 → 雷达坐标折线（0-1）；下采样到固定点数，首尾保留。"""
    mapped = []
    for _, x, y, _ in samples:
        xy = radar_xy(map_name, x, y)
        if xy and (not mapped or mapped[-1] != xy):
            mapped.append(xy)
    if len(mapped) < 2:
        return None
    if len(mapped) > points:
        step = (len(mapped) - 1) / (points - 1)
        picked = [mapped[round(index * step)] for index in range(points)]
        mapped = [point for index, point in enumerate(picked) if index == 0 or point != picked[index - 1]]
    return [[point[0], point[1]] for point in mapped]


def fire_flight(flights, thrower, tick):
    """燃烧瓶的实体编号与燃烧事件对不上：按投掷者 + 燃烧开始前最近一次飞行匹配。"""
    best = None
    for (kind, _, owner), rows in flights.items():
        if kind != 'fire' or owner != thrower:
            continue
        landing = [row for row in rows if tick - 400 < row[0] <= tick]
        if not landing:
            continue
        segment = flight_before(rows, landing[-1][0])
        if segment and (best is None or segment[0][0] > best[0][0]):
            best = segment
    return best or []


def smoke_windows(points, events):
    """烟雾的生效区间：引爆 → 这条烟自己的失效事件；缺失效事件的烟不参与判定。

    实体编号会跨回合复用（同一场里两个人的烟可能拿到同一个编号），所以不能按编号取「最后一次失效」：
    那会把这条烟的有效期拉到几分钟以后，挡住秒数、折返次数与受影响的敌人全都跟着失真。
    只取同回合、同编号、引爆之后且不超过 SMOKE_MAX_TICKS 的最近一次失效，时长截到回合结束。
    """
    expired = defaultdict(list)
    for event in events.get('smokegrenade_expired', []):
        if event.get('tick') and event.get('entityid') is not None:
            expired[event.get('entityid')].append(event)
    decisions = {e['analysis_round']: e['tick'] for e in events.get('round_end', []) if live(e)}
    windows = {}
    for point in points:
        end = smoke_end(point, expired.get(point['entityid']))
        if end:
            windows[(point['tick'], point['thrower'], point['entityid'])] = min(end, decisions.get(point['round'], end))
    return windows


def smoke_end(point, expiries):
    """取同回合同编号在引爆后的第一次失效。"""
    candidates = []
    for event in expiries or []:
        tick = int(event.get('tick') or 0)
        if tick <= point['tick'] or tick - point['tick'] > SMOKE_MAX_TICKS:
            continue
        if point.get('round') is not None and event.get('analysis_round') == point['round']:
            candidates.append(tick)
    return min(candidates) if candidates else None


def movement_tracks(decoder, windows, players):
    """按烟的时间窗读所有参赛者的位置与朝向，返回 {steamid: {tick: 行}}（按 tick 升序）。"""
    ticks = sorted({tick for start, end in windows
                    for tick in range(start - SAMPLE_PRE, end + 1, SAMPLE_STEP) if tick >= 0})
    if not ticks:
        return {}
    tracks = defaultdict(dict)
    for row in decoder.movement(players, ticks):
        if row.get('X') is None or row.get('tick') is None or row.get('is_alive') is False:
            continue
        tracks[str(row['steamid'])][int(row['tick'])] = row
    return {sid: dict(sorted(series.items())) for sid, series in tracks.items()}


def positions_at(decoder, wanted):
    """按 (steamid, tick) 取被影响敌人的位置；只用来写单帧展示点，不保存轨迹。"""
    wanted = sorted({(str(sid), int(tick)) for sid, tick in wanted if tick is not None})
    if not wanted:
        return {}
    found = defaultdict(dict)
    for row in decoder.movement([int(sid) for sid, _ in wanted], sorted({tick for _, tick in wanted})):
        if row.get('X') is None or row.get('Y') is None or row.get('tick') is None:
            continue
        found[str(row['steamid'])][int(row['tick'])] = row
    return found


def affected_points(hits, positions, map_name, fallback_layer=None):
    """被影响敌人的命中记录 → 雷达图上的标记（含层）；同一人只留一条最要紧的。"""
    weight = {'blind': 3, 'he': 3, 'fire': 3, 'push': 2, 'smoke': 1, 'inside': 0}
    picked = {}
    for hit in hits:
        row = positions.get(str(hit['sid']), {}).get(hit['tick'])
        if row is None:
            continue
        xy = radar_xy(map_name, row['X'], row['Y'])
        if xy is None:
            continue
        layer = layer_of(map_name, row.get('Z')) or fallback_layer
        current = picked.get(str(hit['sid']))
        if current and weight[current['k']] >= weight[hit['k']]:
            continue
        picked[str(hit['sid'])] = {'k': hit['k'], 'x': xy[0], 'y': xy[1], 'l': layer, 'v': hit['v']}
    return sorted(picked.values(), key=lambda item: -weight[item['k']])[:AFFECTED_MAX]


def sight_blocked(enemy, mate, smoke):
    """敌人到名单内队员的三维连线是否被烟球挡住，且敌人朝这个方向。"""
    if any(enemy.get(k) is None for k in ('X', 'Y', 'Z', 'yaw')) or any(mate.get(k) is None for k in ('X', 'Y', 'Z')) or smoke.get('z') is None:
        return False
    ex, ey, ez = enemy['X'], enemy['Y'], enemy['Z']
    dx, dy, dz = mate['X'] - ex, mate['Y'] - ey, (mate.get('Z') or 0.0) - ez
    length2 = dx * dx + dy * dy + dz * dz
    if length2 <= 1.0 or length2 > SMOKE_SIGHT_RANGE ** 2:
        return False
    vx, vy, vz = smoke['x'] - ex, smoke['y'] - ey, (smoke.get('z') or 0.0) - ez
    ratio = (vx * dx + vy * dy + vz * dz) / length2
    if not 0.0 <= ratio <= 1.0:
        return False
    if math.dist((vx - ratio * dx, vy - ratio * dy, vz - ratio * dz), (0.0, 0.0, 0.0)) > SMOKE_RADIUS:
        return False
    flat = math.hypot(dx, dy)
    if flat <= 1.0:
        return False
    yaw = math.radians(enemy.get('yaw') or 0.0)
    # yaw 0 = +X、逆时针为正（Source 的视角朝向）：用它和“敌人→队员”方向的夹角判断是否朝着烟。
    angle = math.degrees(math.acos(max(-1.0, min(1.0, (math.cos(yaw) * dx + math.sin(yaw) * dy) / flat))))
    return angle <= SMOKE_FACING_DEGREES


def smoke_sight(tracks, smoke, ids, enemies):
    """挡住视线的秒数、涉及的敌人数、（敌人, 队员）组合，以及每人被挡住的时长与第一帧。"""
    blocked, pairs, per_enemy = 0, set(), {}
    for tick in range(smoke['tick'], smoke['end'], SAMPLE_STEP):
        duration = min(SAMPLE_STEP, smoke['end'] - tick)
        hit = False
        for enemy in enemies:
            enemy_row = tracks.get(enemy, {}).get(tick)
            if enemy_row is None:
                continue
            seen = False
            for mate in ids:
                mate_row = tracks.get(mate, {}).get(tick)
                if mate_row is not None and sight_blocked(enemy_row, mate_row, smoke):
                    pairs.add((enemy, mate))
                    seen = True
            if seen:
                info = per_enemy.setdefault(enemy, {'tick': tick, 'ticks': 0})
                info['ticks'] += duration
                hit = True
        if hit:
            blocked += duration
    for info in per_enemy.values():
        info['seconds'] = info['ticks'] / 64.0
    return blocked / 64.0, len(per_enemy), pairs, per_enemy


def smoke_reversals(tracks, smoke, enemies):
    """敌人以一定速度接近烟体后又明显退回的次数，以及折返时的位置 tick。"""
    count, turns = 0, {}
    center = (smoke['x'], smoke['y'], smoke.get('z'))
    if any(v is None for v in center):
        return count, turns
    for enemy in enemies:
        rows = [row for row in tracks.get(enemy, {}).values()
                if smoke['tick'] - SAMPLE_PRE <= row['tick'] <= smoke['end']
                and (row['tick'] - smoke['tick']) % SAMPLE_STEP == 0]
        if len(rows) < 3:
            continue
        rows = sorted((row for row in rows if all(row.get(k) is not None for k in ('X', 'Y', 'Z'))
                       and abs(row['Z'] - center[2]) <= SMOKE_RADIUS), key=lambda row: row['tick'])
        coords = [(row['X'], row['Y'], row['Z']) for row in rows]
        distances = [math.dist(xyz, center) for xyz in coords]
        for index in range(1, len(rows)):
            if rows[index]['tick'] < smoke['tick'] or not (distances[index] <= SMOKE_REVERSAL_NEAR < distances[index - 1]):
                continue
            if rows[index]['tick'] - rows[index - 1]['tick'] != SAMPLE_STEP:
                continue
            speed = (distances[index - 1] - distances[index]) * 64 / SAMPLE_STEP
            if speed < SMOKE_REVERSAL_SPEED:
                continue
            horizon = rows[index]['tick'] + int(SMOKE_REVERSAL_SECONDS * 64)
            back = [a - b for a, b in zip(coords[index - 1], coords[index])]
            length = math.hypot(*back)
            for j in range(index + 1, len(rows)):
                if rows[j]['tick'] > horizon or rows[j]['tick'] - rows[j-1]['tick'] != SAMPLE_STEP:
                    break
                retreat = sum((a - b) * v for a, b, v in zip(coords[j], coords[index], back)) / length
                if distances[j] >= SMOKE_REVERSAL_EXIT and retreat >= SMOKE_REVERSAL_BACK:
                    count += 1
                    turns[enemy] = rows[index]['tick']
                    break
            if enemy in turns:
                break
    return count, turns


def smoke_inside(tracks, smoke, enemies):
    """单一敌人在烟体内部累计时长的最大值（秒）与每人第一次进烟的 tick；只作为附带事实展示。"""
    worst, entries = 0.0, {}
    for enemy in enemies:
        inside = [row['tick'] for row in tracks.get(enemy, {}).values()
                  if smoke['tick'] <= row['tick'] < smoke['end'] and (row['tick'] - smoke['tick']) % SAMPLE_STEP == 0
                  and math.dist((row['X'], row['Y'], row.get('Z') or 0.0),
                                (smoke['x'], smoke['y'], smoke.get('z') or 0.0)) <= SMOKE_RADIUS]
        if not inside:
            continue
        seconds = sum(min(SAMPLE_STEP, smoke['end'] - tick) for tick in inside) / 64.0
        worst = max(worst, seconds)
        entries.setdefault(enemy, (min(inside), seconds))
    return round(worst, 1), entries


def flash_impact(point, events):
    """闪光：致盲敌人，或引爆后 6 秒内拿到助攻。"""
    tick, thrower = point['tick'], point['thrower']
    blinds = [event for event in events.get('player_blind', [])
              if live(event) and event['analysis_round'] == point['round'] and event.get('attacker_steamid') == thrower
              and tick - FLASH_BLIND_BEFORE <= (event.get('tick') or 0) <= tick + FLASH_BLIND_AFTER
              and enemy_event(event) and finite_nonnegative(event.get('blind_duration')) and event['blind_duration'] > 0
              and (event.get('entityid') is None or point.get('entityid') is None or event['entityid'] == point['entityid'])]
    victims = {}
    for event in blinds:
        life = actor_life_key(event, 'user')
        if life not in victims or victims[life]['blind_duration'] < event['blind_duration']:
            victims[life] = event
    blinds = list(victims.values())
    seconds = round(sum(event['blind_duration'] for event in blinds), 1)
    assists = [event for event in events.get('player_death', [])
               if live(event) and event['analysis_round'] == point['round'] and credited_assist(event, thrower)
               and tick <= (event.get('tick') or 0) <= tick + FLASH_ASSIST_SECONDS * 64]
    if not blinds and not assists:
        return None
    parts = []
    if blinds:
        parts.append(f'致盲 {len(blinds)} 名敌人共 {seconds:.1f} 秒')
    if assists:
        flash_assists = sum(1 for event in assists if event.get('assistedflash'))
        parts.append(f'引爆后拿到 {len(assists)} 次助攻' + (f'（闪光助攻 {flash_assists}）' if flash_assists else ''))
    hits = [{'sid': event['user_steamid'], 'tick': int(event['tick']), 'k': 'blind',
             'v': round(event['blind_duration'], 1)} for event in blinds
            if not event.get('user_bot_takeover') and not event.get('user_bot_entity')]
    return ({'enemy_blinded': len(blinds), 'enemy_blind_seconds': seconds, 'assists': len(assists)},
            ' · '.join(parts), hits)


def damage_impact(point, events, weapons, minimum, before, after, kind):
    """按类型汇总对敌伤害；队伤不算，低于门槛返回 None；同一人合并成一条被影响记录。"""
    hits = {}
    for event in events.get('player_hurt', []):
        tick = int(event.get('tick') or 0)
        if (not live(event) or event['analysis_round'] != point['round'] or event.get('attacker_steamid') != point['thrower']
                or not point['tick'] - before <= tick <= point['tick'] + after
                or weapon_name(event.get('weapon')) not in weapons or not enemy_event(event)):
            continue
        if not finite_nonnegative(event.get('enemy_damage')):
            return None
        if not event['enemy_damage']:
            continue
        victim = actor_life_key(event, 'user')
        row = hits.setdefault(victim, {'sid': event.get('user_steamid'), 'tick': tick, 'k': kind, 'v': 0})
        row['v'] += event['enemy_damage']
        row['tick'] = min(row['tick'], tick)
    damage = sum(row['v'] for row in hits.values())
    if damage < minimum:
        return None
    return damage, [row for life, row in hits.items() if isinstance(life, str)]


def smoke_impact(point, events, tracks, ids, enemies):
    """烟：挡住视线或让敌人折返才算有效；敌人钻烟只作为附带事实。"""
    smoke = {**point, 'end': point['end']}
    # Team membership belongs to this frame (halftime can swap sides). Unknown is not enemy.
    tracks = {sid: {tick: row for tick, row in series.items()
                    if row.get('team_num') in (2, 3)
                    and ((sid in ids and row['team_num'] == point.get('team_num'))
                         or (sid in enemies and row['team_num'] != point.get('team_num')))}
              for sid, series in tracks.items()}
    seconds, enemies_hit, _, blocked_at = smoke_sight(tracks, smoke, ids, enemies)
    reversals, turned_at = smoke_reversals(tracks, smoke, enemies)
    if seconds < SMOKE_SIGHT_MIN_SECONDS and not reversals:
        return None
    inside, inside_at = smoke_inside(tracks, smoke, enemies)
    impact = {'blocked_seconds': seconds, 'blocked_enemies': enemies_hit, 'reversals': reversals,
              'enemy_inside_seconds': inside}
    parts = []
    if seconds >= SMOKE_SIGHT_MIN_SECONDS:
        parts.append(f'挡住 {enemies_hit} 名敌人的视线共 {seconds:.1f} 秒')
    if reversals:
        parts.append(f'敌人在烟前折返 {reversals} 次')
    if inside >= SMOKE_INSIDE_NOTE_SECONDS:
        parts.append(f'单一敌人在烟内累计 {inside:.1f} 秒')
    # 同一个敌人只留一条：折返（最明显）→ 被挡住视线 → 只是在烟里停留。
    hits = [{'sid': enemy, 'tick': tick, 'k': 'push', 'v': None} for enemy, tick in turned_at.items()]
    for enemy, info in blocked_at.items():
        if not any(item['sid'] == enemy for item in hits):
            hits.append({'sid': enemy, 'tick': info['tick'], 'k': 'smoke', 'v': info['seconds']})
    for enemy, (tick, seconds_inside) in inside_at.items():
        if not any(item['sid'] == enemy for item in hits):
            hits.append({'sid': enemy, 'tick': tick, 'k': 'inside', 'v': seconds_inside})
    return impact, ' · '.join(parts), hits


def impact_of(point, events, tracks, ids, enemies):
    """按类型算影响、中文说明与被影响敌人；不达标返回 None。"""
    if point['kind'] == 'flash':
        return flash_impact(point, events)
    if point['kind'] == 'he':
        hit = damage_impact(point, events, ('hegrenade',), HE_DAMAGE_MIN, HE_WINDOW_BEFORE, HE_WINDOW_AFTER, 'he')
        return None if hit is None else ({'enemy_damage': hit[0]}, f'对敌伤害 {hit[0]}', hit[1])
    if point['kind'] == 'fire':
        hit = damage_impact(point, events, ('inferno', 'molotov', 'incgrenade'), FIRE_DAMAGE_MIN,
                            0, FIRE_DAMAGE_SECONDS * 64, 'fire')
        return None if hit is None else ({'enemy_damage': hit[0]}, f'燃烧伤害 {hit[0]}', hit[1])
    if point['kind'] == 'smoke':
        return smoke_impact(point, events, tracks, ids, enemies)
    return None


def assign_effects(points, events):
    """Partition direct effects before applying any display threshold or path filter."""
    buckets = [defaultdict(list) for _ in points]
    candidates = defaultdict(list)
    for i, point in enumerate(points):
        candidates[point['round'], point['thrower'], point['kind']].append(i)
    ambiguous = defaultdict(int)
    for name in ('player_blind', 'player_death', 'player_hurt'):
        for event in events.get(name, []):
            if not live(event):
                continue
            owner = event.get('attacker_steamid')
            entity = None
            if name == 'player_blind':
                kind, before, after = 'flash', FLASH_BLIND_BEFORE, FLASH_BLIND_AFTER
                entity = event.get('entityid')
                if not enemy_event(event) or not finite_nonnegative(event.get('blind_duration')) or not event['blind_duration']:
                    continue
            elif name == 'player_death':
                kind, before, after = 'flash', 0, FLASH_ASSIST_SECONDS * 64
                owner = event.get('assister_steamid')
                if not credited_assist(event, owner):
                    continue
            else:
                weapon = weapon_name(event.get('weapon'))
                if not enemy_event(event) or event.get('enemy_damage') == 0:
                    continue
                if weapon == 'hegrenade':
                    kind, before, after = 'he', HE_WINDOW_BEFORE, HE_WINDOW_AFTER
                elif weapon in ('inferno', 'incgrenade', 'molotov'):
                    kind, before, after = 'fire', 0, FIRE_DAMAGE_SECONDS * 64
                else:
                    continue
                entity = event.get('inflictor_entindex')
            slots = [i for i in candidates[event['analysis_round'], owner, kind]
                     if -before <= event['tick'] - points[i]['tick'] <= after]
            if entity is not None:
                exact = [i for i in slots if points[i].get('entityid') == entity]
                slots = exact or [i for i in slots if points[i].get('entityid') is None]
            if len(slots) == 1:
                buckets[slots[0]][name].append(event)
            elif slots:
                ambiguous[kind] += 1
    return buckets, dict(ambiguous)


def derive_utility(decoder, events, map_name, ids):
    """生成一场比赛的道具边车；按玩家分组，只保留影响达标的条目。"""
    ids = list(dict.fromkeys(ids))
    id_set = set(ids)
    points = detonation_points(events, id_set)
    coverage = {'detonations': len(points), 'shown': 0, 'without_path': 0, 'without_position': 0,
                'affected': 0, 'ambiguous_effects': {}, 'skipped': {kind: 0 for kind in KIND_BY_TYPE.values()}}
    if not points:
        return {'schema_version': 1, 'map_name': map_name, 'policy': POLICY, 'players': {}, 'coverage': coverage}

    flights = flight_index(decoder.grenades(ids))
    enemies = sorted(participants(events) - id_set)
    smoke_points = [point for point in points if point['kind'] == 'smoke']
    windows = smoke_windows(smoke_points, events)
    for point in smoke_points:
        point['end'] = windows.get((point['tick'], point['thrower'], point['entityid']))
    tracks = movement_tracks(decoder, [(point['tick'], point['end']) for point in smoke_points if point.get('end')],
                             [*ids, *enemies])

    by_player = defaultdict(list)
    wanted, impacts = [], {}
    effects, coverage['ambiguous_effects'] = assign_effects(points, events)
    for point, assigned in zip(points, effects, strict=True):
        if point['kind'] == 'smoke' and not point.get('end'):
            coverage['skipped']['smoke'] += 1
            continue
        impact = impact_of(point, assigned, tracks, ids, enemies)
        if impact is None:
            coverage['skipped'][point['kind']] += 1
            continue
        metrics, label, hits = impact
        impacts[id(point)] = (metrics, label, hits)
        if point['kind'] != 'smoke':
            wanted.extend((hit['sid'], hit['tick']) for hit in hits)
    # 被影响敌人的位置：一次读齐（烟的部分直接用已有的 4Hz 采样），不保存轨迹、只留单帧点。
    head_positions = positions_at(decoder, wanted)
    for point in points:
        if id(point) not in impacts:
            continue
        metrics, label, hits = impacts[id(point)]
        if point['kind'] == 'fire':
            samples = fire_flight(flights, point['thrower'], point['tick'])
        else:
            samples = flight_before(flights.get((point['kind'], point['entityid'], point['thrower']), []), point['tick'])
        landing = radar_xy(map_name, point['x'], point['y'])
        layer = layer_of(map_name, point.get('z'))
        path = normalized_path(samples, map_name)
        if not samples:
            coverage['without_path'] += 1
            continue
        if path is None or landing is None or layer is None:
            coverage['without_position'] += 1
            continue
        positions = tracks if point['kind'] == 'smoke' else head_positions
        affected = affected_points(hits, positions, map_name, fallback_layer=layer)
        coverage['affected'] += len(affected)
        entry = {'kind': point['kind'], 'round': point['round'], 'tick': point['tick'],
                 'start_tick': int(samples[0][0]),
                 'side': SIDE_BY_TEAM.get(point['team_num']), 'thrower': point['thrower'],
                 'x': landing[0], 'y': landing[1], 'layer': layer,
                 'start_x': path[0][0], 'start_y': path[0][1], 'start_layer': layer_of(map_name, samples[0][3]),
                 'path': path, 'impact': metrics, 'label': label, 'affected': affected}
        if point['kind'] == 'smoke':
            entry['end_tick'] = point['end']
        by_player[point['thrower']].append(entry)
        coverage['shown'] += 1

    for entries in by_player.values():
        for index, entry in enumerate(entries, start=1):
            entry['id'] = f"{entry['round']}-{entry['kind']}-{index}"
    return {'schema_version': 1, 'map_name': map_name, 'policy': POLICY,
            'players': dict(by_player), 'coverage': coverage}


def light_entries(entries, thrower=None, name=None, *, policy_version=None):
    """边车条目 → 页面索引用的条目：去掉飞行路径（点开某一条时才按场次取）。"""
    output = []
    for entry in entries:
        item = {'i': entry.get('id'), 'k': entry['kind'], 'l': entry['layer'], 'r': entry['round'],
                'x': entry['x'], 'y': entry['y'], 's': entry.get('side'), 'd': entry['label'],
                'policy_version': policy_version, 'historical': policy_version != POLICY['version']}
        if entry.get('impact') and entry['kind'] == 'flash':
            item['enemy_blinded'] = entry['impact'].get('enemy_blinded')
            item['assists'] = entry['impact'].get('assists')
        if thrower:
            item['h'], item['n'] = thrower, name
        output.append(item)
    return output


def utility_index(matches, radar_maps=frozenset(), crops=None):
    """页面索引：按地图把道具条目分组，附底图、层与场次信息。

    matches 为 (match_id, map_name, [(thrower, name, 条目), …])；条目由 light_entries 生成。
    每条里的 m 是所在图的 match_ids 下标，点开时用它去 /api/matches/<match_id>/utility 取路径。
    只按“能不能画到雷达图上”筛选，不设次数门槛；类型 / 阵营 / 层的筛选都在前端做。
    """
    by_map = defaultdict(lambda: {'match_ids': [], 'points': []})
    for match_id, map_name, rows in matches:
        if not rows or map_name not in MAP_DATA:
            continue   # 没有官方 overview 换算的地图画不出来，直接跳过（不猜坐标）。
        block = by_map[map_name]
        if match_id not in block['match_ids']:
            block['match_ids'].append(match_id)
        slot = block['match_ids'].index(match_id)
        block['points'].extend({**point, 'm': slot} for point in rows)

    maps = []
    for map_name, block in by_map.items():
        points = block['points']
        layers = sorted({point['l'] for point in points})
        layer_keys = sorted(set(layers) | {'all'})
        maps.append({
            'map_name': map_name, 'matches': len(block['match_ids']), 'match_ids': block['match_ids'],
            'image': image_for(map_name, radar_maps),
            'images': layer_images(map_name, layers, radar_maps),
            'crops': {'main': image_crop(map_name, radar_maps, crops),
                      'lower': image_crop(f'{map_name}_lower', radar_maps, crops)},
            'layers': layers,
            'layer_counts': {layer: len(points) if layer == 'all' else sum(point['l'] == layer for point in points)
                             for layer in layer_keys},
            'kind_counts': {kind: sum(1 for point in points if point['k'] == kind) for kind in KIND_ORDER},
            'points': points,
        })
    maps.sort(key=lambda row: -len(row['points']))
    return {'policy': POLICY, 'kinds': [{'id': kind, 'label': KIND_LABEL[kind]} for kind in KIND_ORDER],
            'maps': maps}
