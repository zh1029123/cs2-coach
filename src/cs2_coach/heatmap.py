"""地图热点：个人击杀/死亡点位（纯本地计算，不调用 AI，不进 AI 输入）。

- 只取正式回合里“我参与”的事件：我击杀敌人算击杀点，我被敌人击杀算死亡点。
- 点位只用玩家自己的位置：击杀点＝我开枪时的位置，死亡点＝我倒下的位置；不保存敌人位置。
- 世界坐标 → 雷达画布用官方 overview 的 pos_x/pos_y/scale（见 MAP_DATA），再归一化成 0-1，
  前端按容器尺寸缩放，不接触世界坐标。
- 分层地图按 Z 切上下层（当前只配了 de_nuke），上下层分开统计，避免楼上楼下叠在一个点上。
- 标签只描述频次，不评价点位好坏，也不推断战术意图。
"""

import json
import math
from collections import Counter, defaultdict
from pathlib import Path

from .analysis import enemy_event
from .weapons import live

SIDECAR = 'heatmap_v1.json'
RADAR_IMAGE_DIR = 'static/maps/radar'      # 官方雷达图（scripts/extract_map_radars.py 导出后放这里）
FALLBACK_IMAGE_DIR = 'static/maps/heat'    # 没有官方图时用本机走位生成的地形底图
RADAR_SIZE = 1024          # 官方雷达纹理的像素尺寸
CLUSTER_PIXELS = 64        # 统计网格边长（像素，1024 画布上约 6%）
MIN_SPOT_COUNT = 3         # 成为“高频点位”的最少次数
MIN_MAP_SAMPLES = 8        # 单图（击杀＋死亡）样本下限，低于此不展示该图
TOP_SPOTS = 6              # 每类每阵营最多返回几个高频点位
BOX_ASPECT = 1.1           # 页面统一的地图框宽高比（11:10）：每张图都按它裁切框，切图不跳大小
SIDE_BY_TEAM = {2: 't', 3: 'ct'}
KIND_CODE = {'kill': 'k', 'death': 'd'}
LAYER_CODE = {'all': 'a', 'upper': 'u', 'lower': 'l'}

# 官方 overview 变换：pos_x/pos_y 为左上角世界坐标，scale 为每个像素对应多少单位。
# 来源：SteamDatabase/GameTracking-CS2 的 game/csgo/pak01_dir/resource/overviews/de_*.txt（Valve 数据）。
MAP_DATA = {
    'ar_baggage': {'pos_x': -1316.0, 'pos_y': 1288.0, 'scale': 2.539062},
    'ar_shoots': {'pos_x': -1368.0, 'pos_y': 1952.0, 'scale': 2.6875},
    'cs_italy': {'pos_x': -2647.0, 'pos_y': 2592.0, 'scale': 4.6},
    'cs_office': {'pos_x': -1838.0, 'pos_y': 1858.0, 'scale': 4.1},
    'de_ancient': {'pos_x': -2953.0, 'pos_y': 2164.0, 'scale': 5.0},
    'de_anubis': {'pos_x': -2796.0, 'pos_y': 3328.0, 'scale': 5.22},
    'de_cache': {'pos_x': -2000.0, 'pos_y': 3250.0, 'scale': 5.5},
    'de_dust2': {'pos_x': -2476.0, 'pos_y': 3239.0, 'scale': 4.4},
    'de_inferno': {'pos_x': -2087.0, 'pos_y': 3870.0, 'scale': 4.9},
    'de_mirage': {'pos_x': -3230.0, 'pos_y': 1713.0, 'scale': 5.0},
    'de_nuke': {'pos_x': -3453.0, 'pos_y': 2887.0, 'scale': 7.0},
    'de_overpass': {'pos_x': -4831.0, 'pos_y': 1781.0, 'scale': 5.2},
    'de_train': {'pos_x': -2308.0, 'pos_y': 2078.0, 'scale': 4.082077},
    'de_vertigo': {'pos_x': -3168.0, 'pos_y': 1762.0, 'scale': 4.0},
}

# 分层地图：Z 高于切点算上层，否则下层；只配需要区分的图，其余按单层统计。
# nuke 的 A 点／外场／大厅在 z≈-415，地下（B 点、管道）在 z≈-700，天台在 z≈0；
# 切点取 -550，把天台并进上层，地下单独一层（-200 会把整个 A 点层划到下层）。
LAYER_SPLIT = {'de_nuke': -550.0}
PLACE_PROP = 'CCSPlayerPawn.m_szLastPlaceName'

# 点位名称：以游戏自带的中文本地化（resource/csgo_schinese.txt 的 Place names）为基准，
# 再把一批太书面化的官方译名换成日常叫法（A 点／CT 家／A 大／猫道…）。
# 表里没有的 callout 直接显示游戏原名，不猜。
PLACE_LABELS = {
    'ExtendedA': 'A 大尽头',
    'LowerTunnel': 'B 通下层',
    'OutsideLong': 'A 大外场',
    'UnderA': 'A 点下方',
    'UpperTunnel': 'B 通上层',
    'ARamp': 'A 斜坡',
    'CTSpawn': 'CT 家',
    'Connector': '连接',
    'HutRoof': '小屋顶',
    'LongDoors': 'A 大门',
    'PalaceAlley': '宫殿巷',
    'SecondMid': '中路后段',
    'Secret': '秘密通道',
    'TRamp': 'T 斜坡',
    'TSideLower': 'T 侧下方',
    'TSideUpper': 'T 侧上方',
    'TopofMid': '中路上方',
    'TunnelStairs': '通道楼梯',
    'Underpass': '下水道',
    'Admin': '管理室',
    'BDoors': 'B 门',
    'Banana': '香蕉道',
    'BombsiteA': 'A 点',
    'BombsiteB': 'B 点',
    'Control': '控制室',
    'Decon': '洗消间',
    'Hell': '地狱',
    'Library': '图书馆',
    'LockerRoom': '衣帽间',
    'LongA': 'A 大',
    'Observation': '观察室',
    'PalaceInterior': '宫殿里',
    'Pit': 'A 坑',
    'Quad': '四合院',
    'Scaffolding': '脚手架',
    'SnipersNest': '狙位',
    'TSpawn': 'T 家',
    'Trophy': '奖杯房',
    'Vending': '贩卖机',
    'Alley': '巷子',
    'Apartments': '公寓',
    'Arch': '拱门',
    'BackAlley': '后巷',
    'Balcony': '阳台',
    'Bridge': '天桥',
    'Catwalk': '猫道',
    'Crane': '吊车',
    'Garage': '车库',
    'Heaven': '天堂',
    'House': '房子',
    'Hut': '小屋',
    'Jungle': '丛林',
    'Ladder': '梯子',
    'Lobby': '大厅',
    'MainHall': '大厅',
    'MidDoors': '中门',
    'Middle': '中路',
    'Mini': '迷你',
    'Outside': '外场',
    'Rafters': '房梁',
    'Ramp': '斜坡',
    'Roof': '屋顶',
    'Ruins': '废墟',
    'Shop': '商店',
    'ShortStairs': '短梯',
    'Side': '侧翼',
    'SideAlley': '侧巷',
    'SideEntrance': '侧门',
    'SideHall': '侧厅',
    'Squeaky': '铁门',
    'Stairs': '楼梯',
    'Truck': '卡车',
    'Tunnels': '通道',
    'Vents': '管道',
    'Hole': '洞',
}


def place_label(place):
    """把 Demo 里的英文 callout 换成中文，未收录的按原样显示。"""
    if not place:
        return None
    return PLACE_LABELS.get(place, place)

POLICY = {
    'version': 'heatmap_v2',
    'scope': '正式回合内本人的击杀与死亡事件；不含热身、终场后与对手事件。',
    'position': '按击杀或阵亡事件发生的 tick 读玩家本人的位置。接管 BOT 的生命没有可靠本人位置，不生成点位。不保存或展示敌人位置。',
    'transform': '官方 overview 的 pos_x / pos_y / scale 把世界坐标换算到 %d×%d 雷达画布，再归一化成 0-1 百分比；'
                 '不使用 rotate / zoom（那是游戏内 HUD 的显示参数，社区通用的俯视纹理换算不含它们）。' % (RADAR_SIZE, RADAR_SIZE),
    'sides': '按事件里的阵营编号区分 CT / T（队伍编号 2=T，3=CT），同一场比赛换边后各点位跟着换。',
    'layers': '分层地图按 Z 切上下层（de_nuke 切点 -550：A 点／外场／天台算上层，地下算下层），'
              '上下层分开统计并各用一张雷达图，避免楼上楼下重叠。',
    'places': '点位名称取 Demo 里选手的站位名（`m_szLastPlaceName`，游戏自带的 callout），'
              '每个高频点位用格内出现最多的那个名字；同一格里名字并列时取先出现的。',
    'spots': '把归一化点位量化到 %.3f 网格并按格子计数，取次数最多的前 %d 个格子作为高频点位'
             '（位置用格内点的平均坐标，次数 ≥%d 才算），圆点大小与列表里的次数只表示频次。'
             % (CLUSTER_PIXELS / RADAR_SIZE, TOP_SPOTS, MIN_SPOT_COUNT),
    'coverage': '单图样本（击杀＋死亡）少于 %d 个时不展示该图；无样本的点位不伪造。' % MIN_MAP_SAMPLES,
    'frame': '页面所有地图用同一个显示框比例（宽高比 %.2f）：每张图按内容外框居中扩到该比例，'
             '多出来的是透明区域，内容不缩放、不拉伸，点位坐标与内容仍严格对齐，只为了让切图时地图大小不变。'
             % BOX_ASPECT,
    'limits': '不判断点位对错、不评价站位好坏，也不含对手水平、经济局与道具影响；'
              '击杀点不区分对枪过程，死亡点不含被道具击杀以外的具体原因。',
}


def radar_xy(map_name, x, y, size=RADAR_SIZE):
    """世界坐标 → 0-1 归一化雷达坐标；越界或未知地图返回 None。"""
    data = MAP_DATA.get(map_name)
    if not data or x is None or y is None:
        return None
    nx = (x - data['pos_x']) / data['scale'] / size
    ny = (data['pos_y'] - y) / data['scale'] / size
    if not (0.0 <= nx <= 1.0 and 0.0 <= ny <= 1.0):
        return None
    return round(nx, 4), round(ny, 4)


def layer_of(map_name, z):
    """分层地图的层号；单层地图返回 'all'。"""
    split = LAYER_SPLIT.get(map_name)
    if split is None:
        return 'all'
    if z is None:
        return None
    return 'upper' if z > split else 'lower'


def heat_points(deaths, ids):
    """每个“本人参与”的击杀/死亡事件一条记录；位置稍后按 tick 补齐。"""
    ids = set(ids)
    points = []
    for event in deaths:
        if not live(event) or not enemy_event(event):
            continue
        attacker, victim = event.get('attacker_steamid'), event.get('user_steamid')
        tick, round_number = event.get('tick'), event.get('analysis_round')
        if tick is None or round_number is None or attacker == victim:
            continue
        if attacker in ids and victim not in ids and not event.get('attacker_bot_takeover'):
            points.append({'steamid': attacker, 'kind': 'kill', 'side': SIDE_BY_TEAM.get(event.get('attacker_team_num')),
                           'round': round_number, 'tick': int(tick), 'weapon': event.get('weapon')})
        elif victim in ids and attacker not in ids and not event.get('user_bot_takeover'):
            points.append({'steamid': victim, 'kind': 'death', 'side': SIDE_BY_TEAM.get(event.get('user_team_num')),
                           'round': round_number, 'tick': int(tick), 'weapon': event.get('weapon')})
    return points


def position_request(points):
    """按玩家合并要读的 tick：{steamid: {tick, …}}。"""
    request = defaultdict(set)
    for point in points:
        request[point['steamid']].add(point['tick'])
    return dict(request)


def attach_positions(points, rows, map_name):
    """把 parse_ticks 读到的 X/Y/Z 与站位名贴回点位，并换算成归一化坐标。"""
    positions = {}
    for row in rows:
        steamid, tick = row.get('steamid'), row.get('tick')
        if steamid is None or tick is None:
            continue
        positions[(str(steamid), int(tick))] = (row.get('X'), row.get('Y'), row.get('Z'), row.get(PLACE_PROP))
    output = []
    for point in points:
        x, y, z, place = positions.get((point['steamid'], point['tick']), (None, None, None, None))
        if x is None or y is None:
            continue
        xy = radar_xy(map_name, x, y)
        layer = layer_of(map_name, z)
        if xy is None or layer is None:
            continue
        output.append({**point, 'x': xy[0], 'y': xy[1], 'layer': layer, 'place': place})
    return output


def side_counts(points, kind):
    counts = Counter(point['side'] for point in points if point['kind'] == kind)
    return {side: counts.get(side, 0) for side in ('t', 'ct')}, counts.get('t', 0) + counts.get('ct', 0)


def clusters(points, size=CLUSTER_PIXELS):
    """量化成网格后按格计数，取最密集的几个格子作为高频点位。

    只做“格子计数 + 取前列”，不做相邻合并：合并会把整片活动区域连成一簇，
    反而看不出真正的高频点（nuke 上下层叠加时尤其明显）。
    """
    cell = size / RADAR_SIZE
    last = math.ceil(1 / cell) - 1
    buckets = defaultdict(list)
    for point in points:
        buckets[(min(last, int(point['x'] / cell)), min(last, int(point['y'] / cell)))].append(point)
    ranked = sorted(buckets.values(), key=len, reverse=True)
    spots = []
    for items in ranked:
        if len(items) < MIN_SPOT_COUNT:
            break
        names = Counter(item.get('place') for item in items if item.get('place'))
        top_place = names.most_common(1)[0][0] if names else None
        spots.append({'x': round(sum(p['x'] for p in items) / len(items), 4),
                      'y': round(sum(p['y'] for p in items) / len(items), 4),
                      'count': len(items),
                      'place': top_place, 'place_label': place_label(top_place)})
        if len(spots) >= TOP_SPOTS:
            break
    return spots


def player_heat(entries, radar_maps=frozenset(), crops=None):
    """跨场聚合：按地图给出点位、高频点位与样本数。entries 为逐场行（带 heat）。"""
    by_map = defaultdict(list)
    for entry in entries:
        # 边车读到的点位挂在逐场 features 行上（和常用武器同一层）；也兼容直接挂在 entry 上。
        heat = ((entry.get('features') or {}).get('heat')) or entry.get('heat') or {}
        points = heat.get('points') or []
        if not points:
            continue
        by_map[heat.get('map_name')].append(heat)
    maps = []
    for map_name, records in by_map.items():
        groups = defaultdict(list)
        for record in records:
            groups[record.get('policy_version') or 'legacy_unspecified'].append(record)
        for version in sorted(groups, key=lambda v: (v == POLICY['version'], v), reverse=True):
            selected = groups[version]
            points = [p for record in selected for p in record['points'] if isinstance(p, dict)
                      and p.get('kind') in KIND_CODE
                      and p.get('side') in ('ct', 't') and p.get('layer') in LAYER_CODE
                      and all(type(p.get(k)) in (float, int) and 0 <= p[k] <= 1 for k in ('x', 'y'))]
            if len(points) >= MIN_MAP_SAMPLES:
                break
        else:
            continue
        kill_sides, kills = side_counts(points, 'kill')
        death_sides, deaths = side_counts(points, 'death')
        layers = sorted({point['layer'] for point in points})
        layer_counts = {layer: sum(1 for point in points if point['layer'] == layer) for layer in layers}
        layer_keys = sorted(set(layers) | {'all'})
        spots = {}
        for kind in ('kill', 'death'):
            spots[kind] = {layer: {} for layer in layer_keys}
            for side in ('all', 't', 'ct'):
                for layer in layer_keys:
                    subset = [p for p in points if p['kind'] == kind and (side == 'all' or p['side'] == side)
                              and (layer == 'all' or p['layer'] == layer)]
                    spots[kind][layer][side] = clusters(subset) if subset else []
        maps.append({
            'map_name': map_name, 'matches': len(selected), 'historical': version != POLICY['version'],
            'policy_version': version, 'excluded_historical_matches': sum(len(group) for v, group in groups.items()
                                                                         if v not in (version, POLICY['version'])),
            'excluded_current_matches': 0 if version == POLICY['version'] else len(groups.get(POLICY['version'], [])),
            'image': image_for(map_name, radar_maps),
            'images': layer_images(map_name, layers, radar_maps),
            'crops': {'main': image_crop(map_name, radar_maps, crops),
                      'lower': image_crop(f'{map_name}_lower', radar_maps, crops)},
            'kills': kills, 'deaths': deaths,
            'kill_sides': kill_sides, 'death_sides': death_sides,
            'layers': layers,
            'layer_counts': layer_counts,
            'points': [{'x': point['x'], 'y': point['y'], 'k': KIND_CODE[point['kind']],
                        's': point['side'], 'l': LAYER_CODE[point['layer']]} for point in points],
            'spots': spots,
        })
    maps.sort(key=lambda row: -(row['kills'] + row['deaths']))
    return {'policy': POLICY, 'maps': maps,
            'rule_limits': {'min_map_samples': MIN_MAP_SAMPLES, 'min_spot_count': MIN_SPOT_COUNT,
                            'cluster_pixels': CLUSTER_PIXELS, 'top_spots': TOP_SPOTS}}


def image_for(map_name, radar_maps=frozenset()):
    """有官方雷达图就用官方图（webp），否则退回本机生成的地形底图。"""
    if map_name in radar_maps:
        return f'/{RADAR_IMAGE_DIR}/{map_name}.webp'
    return f'/{FALLBACK_IMAGE_DIR}/{map_name}.webp'


def available_radars(static_root):
    """扫一遍 static/maps/radar/，返回有官方雷达图的地图名。"""
    folder = Path(static_root) / 'maps' / 'radar'
    if not folder.exists():
        return set()
    return {path.stem for path in folder.iterdir() if path.suffix.lower() in ('.png', '.webp')}


def radar_crops(static_root):
    """读 static/maps/radar/crops.json：每张图裁掉透明留白后的范围（0-1）。"""
    path = Path(static_root) / 'maps' / 'radar' / 'crops.json'
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (ValueError, OSError):
        return {}


def image_crop(map_name, radar_maps=frozenset(), crops=None):
    """返回该图（或它的下层图）的裁切框，并统一成 BOX_ASPECT 比例。

    各张雷达图内容外框的形状不一样（nuke 很扁、dust2 接近正方），如果按内容外框显示，
    切地图时地图框会忽大忽小。这里把外框以中心为基准扩到统一比例：多出来的部分落在
    地图内容之外，是透明区域，不缩放、不拉伸内容，也不影响点位坐标对齐。
    """
    crops = crops or {}
    if map_name in radar_maps and map_name in crops:
        return uniform_crop(crops[map_name])
    return uniform_crop([0.0, 0.0, 1.0, 1.0])


def uniform_crop(rect, aspect=BOX_ASPECT):
    """把裁切框扩成统一宽高比（以内容中心为基准），内容本身不动。"""
    try:
        x0, y0, x1, y1 = (float(value) for value in rect)
    except (TypeError, ValueError):
        return [0.0, 0.0, 1.0, 1.0]
    width, height = x1 - x0, y1 - y0
    if width <= 0 or height <= 0:
        return [0.0, 0.0, 1.0, 1.0]
    center_x, center_y = (x0 + x1) / 2, (y0 + y1) / 2
    if width / height > aspect:
        box_w, box_h = width, width / aspect
    else:
        box_w, box_h = height * aspect, height
    return [round(center_x - box_w / 2, 4), round(center_y - box_h / 2, 4),
            round(center_x + box_w / 2, 4), round(center_y + box_h / 2, 4)]


def layer_images(map_name, layers, radar_maps=frozenset()):
    """每层对应的底图：上层／单层用主图，下层用 <地图>_lower（没有就退回主图）。

    下层图不跟着「这份数据里有没有下层点位」走：只有上层的块（比如只统计上层的道具索引）
    也可能被切到下层看，这时候拿主图当底层图会像是换了一张地图。
    """
    main = image_for(map_name, radar_maps)
    images = {'all': main, 'upper': main, 'lower': main}
    if len(layers) > 1 or f'{map_name}_lower' in radar_maps:
        lower = image_for(f'{map_name}_lower', radar_maps)
        images['lower'] = lower
    return images


RULE = ('地图热点：把每场本人的击杀点与死亡点按官方 overview 变换换算成雷达画布坐标后合并，'
        '按地图分组、按事件里的阵营区分 CT/T、分层地图按 Z 分上下层；'
        '点位量化到 %.3f 网格后按格计数，取次数最多的前 %d 个格子作为高频点位（每格至少 %d 次），'
        '单图样本少于 %d 不展示。只描述频次，不评价点位好坏。'
        % (CLUSTER_PIXELS / RADAR_SIZE, TOP_SPOTS, MIN_SPOT_COUNT, MIN_MAP_SAMPLES))
