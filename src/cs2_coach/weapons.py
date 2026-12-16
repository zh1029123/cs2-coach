"""常用武器：从已保存的事件与开火记录算出每把枪的使用数据（纯本地，不调用 AI）。

- 只看正式回合、只看枪械；坠落（world）、C4、投掷物、电击枪不进武器榜。
- 同一把枪的变体键（ak47_txz15、ak47_vip、m4a1_silencer_txz19…）先归一化再统计，
  否则 AK 会被拆成十几条，前 10 名失去意义。
- 每把枪的分母都随值返回；击杀时间=Demo 标记为看到对手到击杀的毫秒数。
- 公共 K/D 与 ADR 经 weapon_usage.attach_usage 追加实测口径。枪械击杀按击杀事件，阵亡按
  死亡事件捕获的本人倒下前在手物品；ADR 分母为有该枪开火、敌伤或击杀的实际使用回合。
  derive_weapons 的开局装备中间统计不用于 v9 页面、MCP 或实际 K/D 聚合。
- 击杀时间只用 Demo 的 spotted 掩码（对手被标记为由击杀者看到）确定起点；
  看不到起点的击杀、穿墙/穿烟与长时间对峙不计入样本，不混入首次命中到击杀的时长。
- 样本不足时返回 null 与原因，不当作 0，也不参与前 10 排名。
"""

from collections import Counter, defaultdict
import math
import re
from statistics import mean, median

from .analysis import enemy_event, score_credit
from .inputs import ValidationError

SIDECAR = 'weapon_stats_v1.json'
TOP_LIMIT = 10
MIN_KILLS_FOR_RANK = 3          # 上榜门槛：至少这么多击杀
MIN_SHOTS_FOR_ACCURACY = 30     # 精准度样本门槛（开火次数）
MIN_KILLS_FOR_HEADSHOT = 3      # 爆头率样本门槛
MIN_KILLS_FOR_TTK = 3           # 击杀时间样本门槛
TTK_SIGHT_WINDOW_MS = 3000      # 只统计“看见对手后 3 秒内完成”的交火，更久算对峙
TTK_LOOKBACK_TICKS = 320        # 读 spotted 掩码的回看长度（64 tick ≈ 5 秒），实际按秒过滤
SPOTTED_PROP = 'CCSPlayerPawn.m_bSpottedByMask'
PRIMARY_CLASSES = ('rifle', 'sniper', 'smg', 'heavy')
HURT_ALIASES = {'m4a1': 'm4a1_silencer', 'hkp2000': 'usp_silencer'}

# 变体与噪声：txz=周年纪念版，vip/ace/fn=特殊版本；这些都要并回基础武器
VARIANT = re.compile(r'_(txz\d*|vip|ace|fn|beta\d*|t\d+)$')
# 5E 联名标记只出现在部分事件上，同一批开火和伤害仍可能用标准键。
EVENT_PREFIX = re.compile(r'^5ex[a-z0-9]+_')
NON_WEAPON = frozenset({'world', 'planted_c4', 'c4', 'inferno', 'hegrenade', 'molotov', 'incgrenade',
                        'decoy', 'flashbang', 'smokegrenade', 'taser'})
MELEE = re.compile(r'^knife')

# 归一化键 → (显示名, 类别)：类别决定配色分档，也决定前台分组
CATALOG = {
    'ak47': ('AK-47', 'rifle'), 'm4a1': ('M4A4', 'rifle'), 'm4a1_silencer': ('M4A1-S', 'rifle'),
    'galilar': ('Galil AR', 'rifle'), 'famas': ('FAMAS', 'rifle'), 'aug': ('AUG', 'rifle'),
    'sg556': ('SG 553', 'rifle'), 'awp': ('AWP', 'sniper'), 'ssg08': ('SSG 08', 'sniper'),
    'scar20': ('SCAR-20', 'sniper'), 'g3sg1': ('G3SG1', 'sniper'),
    'mac10': ('MAC-10', 'smg'), 'mp9': ('MP9', 'smg'), 'mp7': ('MP7', 'smg'), 'mp5sd': ('MP5-SD', 'smg'),
    'ump45': ('UMP-45', 'smg'), 'p90': ('P90', 'smg'), 'bizon': ('PP-Bizon', 'smg'),
    'glock': ('Glock-18', 'pistol'), 'usp_silencer': ('USP-S', 'pistol'), 'hkp2000': ('P2000', 'pistol'),
    'p250': ('P250', 'pistol'), 'fiveseven': ('Five-SeveN', 'pistol'), 'tec9': ('Tec-9', 'pistol'),
    'elite': ('Dual Berettas', 'pistol'), 'deagle': ('Desert Eagle', 'pistol'),
    'revolver': ('R8 Revolver', 'pistol'), 'cz75a': ('CZ75-Auto', 'pistol'),
    'xm1014': ('XM1014', 'heavy'), 'mag7': ('MAG-7', 'heavy'),
    'sawedoff': ('Sawed-Off', 'heavy'), 'nova': ('Nova', 'heavy'), 'm249': ('M249', 'heavy'),
    'negev': ('Negev', 'heavy'),
}
# 回合开始装备表里的显示名 → 归一化键（用来算持枪回合与“持枪时死亡”）
INVENTORY = {
    'AK-47': 'ak47', 'M4A4': 'm4a1', 'M4A1-S': 'm4a1_silencer', 'Galil AR': 'galilar', 'FAMAS': 'famas',
    'AUG': 'aug', 'SG 553': 'sg556', 'AWP': 'awp', 'SSG 08': 'ssg08', 'SCAR-20': 'scar20', 'G3SG1': 'g3sg1',
    'MAC-10': 'mac10', 'MP9': 'mp9', 'MP7': 'mp7', 'MP5-SD': 'mp5sd', 'UMP-45': 'ump45', 'P90': 'p90',
    'PP-Bizon': 'bizon', 'Glock-18': 'glock', 'USP-S': 'usp_silencer', 'P2000': 'hkp2000', 'P250': 'p250',
    'Five-SeveN': 'fiveseven', 'Tec-9': 'tec9', 'Dual Berettas': 'elite', 'Desert Eagle': 'deagle',
    'R8 Revolver': 'revolver', 'CZ75-Auto': 'cz75a', 'XM1014': 'xm1014', 'MAG-7': 'mag7', 'Sawed-Off': 'sawedoff', 'Nova': 'nova',
    'M249': 'm249', 'Negev': 'negev',
}

# 四档阈值：(低, 偏低, 高)：值 < 低 → 红；< 偏低 → 黄；< 高 → 绿；否则紫。
# 击杀时间越小越好，单列 descending=True。
#
# 基准和玩家页一致：ADR / K/D / 爆头率用 docs/stat-colors.md 记录的全体玩家参考基准
# （ADR 46.87/65.04/90.22、K/D .85/.95/1.20、爆头率 30%/40%/55%），不按本队样本分位标定，
# 否则“紫色”会变成“本队前 25%”，打得好的数据只能拿到黄绿。
# 只有两处按武器类别调整，都是分母算法不同导致的：
#   - 手枪只算手枪是主武器的回合（多为手枪局与经济局），ADR/K/D 量级天然更高；
#   - 狙击枪一发入魂多、爆头占比低，K/D 与爆头率单独放宽。
# 开火命中率与“看到到击杀”的毫秒数没有公开基准，用本地经验档（偏宽），写入 docs/stat-colors.md。
TONE_RULES = {
    'rifle': {'kd': (0.85, 0.95, 1.20), 'headshot_rate': (0.30, 0.40, 0.55),
              'accuracy': (0.12, 0.16, 0.22), 'adr': (46.87, 65.04, 90.22), 'ttk_ms': (720, 480, 300)},
    'sniper': {'kd': (1.00, 1.25, 1.60), 'headshot_rate': (0.08, 0.18, 0.32),
               'accuracy': (0.15, 0.30, 0.50), 'adr': (46.87, 65.04, 90.22), 'ttk_ms': (420, 250, 140)},
    'smg': {'kd': (0.85, 0.95, 1.20), 'headshot_rate': (0.30, 0.40, 0.55),
            'accuracy': (0.13, 0.18, 0.24), 'adr': (46.87, 65.04, 90.22), 'ttk_ms': (780, 520, 340)},
    'pistol': {'kd': (0.85, 0.95, 1.20), 'headshot_rate': (0.35, 0.48, 0.62),
               'accuracy': (0.15, 0.20, 0.28), 'adr': (46.87, 65.04, 90.22), 'ttk_ms': (820, 580, 380)},
    'heavy': {'kd': (0.85, 0.95, 1.20), 'headshot_rate': (0.25, 0.35, 0.50),
              'accuracy': (0.15, 0.20, 0.28), 'adr': (46.87, 65.04, 90.22), 'ttk_ms': (780, 520, 340)},
}

POLICY = {
    'version': 'weapon_stats_v9',
    'scope': '正式回合内的枪械击杀、伤害与开火；不含回合结束后事件。',
    'bot_takeover': '枪械总击杀按计分归属；实际用枪 ADR/KD 只看本人原生角色，不混入控制 BOT 的击杀、死亡和动作。任一方接管 BOT 的击杀不估算击杀时间。',
    'normalization': r'统一去掉 weapon_、5Ex联名_ 前缀和 _txz\d+/_vip/_ace/_fn 等变体后缀；坠落、C4、投掷物与电击枪不计入武器榜。',
    'definitions': {
        'kills': '正式交战时间内用该枪取得的全部计分敌杀，含捡枪、副武器及接管后获记的击杀。',
        'total_damage': '正式交战时间内该枪造成的全部有效敌伤，包含捡枪、副武器与接管后的输出。',
        'headshot_rate': '该武器爆头击杀 / 该武器击杀；样本少于 %d 次击杀返回 null。' % MIN_KILLS_FOR_HEADSHOT,
        'accuracy': '同一回合、同一 tick 的一次开火造成正有效敌伤即计一次命中，穿透和多弹丸只计一次。'
                    '伤害事件记录为基础键时，只有同一人、同一实体和生命的唯一开火事件能证明对应变体。'
                    '按该枪匹配可靠的场次累加命中和开火，少于 %d 次开火时比率为空。' % MIN_SHOTS_FOR_ACCURACY,
        'adr': '实际用枪 ADR＝本人该枪有效敌伤 / 本人用该枪开火、造成有效敌伤或取得击杀的正式回合数。没有使用回合或开火证据不完整则为空。',
        'kd': '实际持枪 K/D＝本人用该枪取得的正式交战计分敌杀 / 本人阵亡前手里正拿着该枪的计分阵亡。'
              '只汇总本人所有合资格阵亡都有可识别在手物品证据的场次；刀、道具等阵亡单列不归枪，零阵亡时比值为空。',
        'used_rounds': '每场该枪至少有一次本人开火、有效敌伤或计分敌杀的正式回合；同一回合可使用多把枪。',
        'ttk_ms': '对手被 Demo spotted 掩码标记为由击杀者看到、到击杀的平均毫秒数：'
                  '取击杀前最后一段连续标记的开头；超过 %d 秒的长对峙不计入。'
                  '没有可靠看到起点、对手接管 BOT、穿烟、穿墙或被闪的击杀不计入，也不以首次命中或 0 毫秒代替；'
                  '样本少于 %d 次击杀返回 null。' % (TTK_SIGHT_WINDOW_MS // 1000, MIN_KILLS_FOR_TTK),
        'rank': '全量击杀数取前 %d，至少 %d 杀。并列按该枪全部有效敌伤降序，再按武器键排序。'
                '同分组有旧记录缺全量伤害时，该组直接按武器键排序。' % (TOP_LIMIT, MIN_KILLS_FOR_RANK),
    },
    'tone_rules': TONE_RULES,
    'tone_note': '四档配色沿用玩家页的全体玩家参考基准（ADR 46.87/65.04/90.22、K/D .85/.95/1.20、'
                 '爆头率 30%/40%/55%，见 docs/stat-colors.md），不按本队样本分位标定；'
                 '实际持枪 K/D 和实际用枪 ADR 没有同口径公开基准，v9 显示中性数字，不套用全枪综合分档；'
                 '开火命中率与击杀时间没有公开基准，用偏宽的经验档。'
                 '分档只表示该项数值相对参考区间的位置，不是平台或全体玩家实测百分位；击杀时间越小越好。',
    'limitations': '倒下前在手物品按 Demo 的死亡事件快照，不表示一直持枪的时长；证据不全不猜。'
                   '击杀时间的起点是 Demo 的 spotted 标记（游戏自己用于雷达的“被谁看到”状态），可能漏记短暂露头，不能等同真实视野；只能逐帧读取：'
                   '没有可靠看到起点的近身瞬杀、穿烟/穿墙/被闪与长时间对峙（可见超过 %d 秒）不计入样本，'
                   '因此样本数少于击杀数；' % (TTK_SIGHT_WINDOW_MS // 1000) +
                   '同一把枪的变体（周年纪念版等）已合并统计；本模块不评价枪械优劣，也不含对手强度与经济局。',
}


def weapon_name(key):
    """事件和统计共用命名规则，保留道具和未知事件类别。"""
    if not isinstance(key, str):
        return ''
    value = key.strip().lower().removeprefix('weapon_')
    return VARIANT.sub('', EVENT_PREFIX.sub('', value))


def normalize(key):
    """只接受目录中的枪械，不能按任意后缀猜测。"""
    value = weapon_name(key)
    if value in NON_WEAPON or MELEE.match(value):
        return None
    return value if value in CATALOG else None


def tone(weapon_class, metric, value):
    """四档：红（低）/ 黄（偏低）/ 绿（正常）/ 紫（高）；击杀时间为反向。"""
    rule = (TONE_RULES.get(weapon_class) or {}).get(metric)
    if value is None or not rule:
        return None
    if metric == 'ttk_ms':
        return 'low' if value > rule[0] else 'below' if value > rule[1] else 'normal' if value > rule[2] else 'high'
    return 'low' if value < rule[0] else 'below' if value < rule[1] else 'normal' if value < rule[2] else 'high'


def ratio(numerator, denominator):
    return round(numerator / denominator, 4) if denominator else None


def live(event):
    return (event.get('analysis_round') is not None and not event.get('pre_live')
            and not event.get('post_round'))


def matched_hurts(hurts, shots):
    """Use the exact positive hit links verified in build_shots, without editing raw events."""
    links = {(s['round'], s['tick'], s['steamid'], i): s['weapon']
             for s in shots if s.get('matched_enemy_hit') and s.get('weapon') in HURT_ALIASES.values()
             for i in s.get('hurt_event_indices') or () if i is not None}
    for event in hurts:
        key = (event.get('analysis_round'), event.get('tick'), event.get('attacker_steamid'), event.get('event_index'))
        if (chosen := links.get(key)) and HURT_ALIASES.get(weapon_name(event.get('weapon'))) == chosen:
            yield {**event, 'weapon': chosen}
        else:
            yield event


def weapon_damage_source(event, ids):
    if not live(event):
        return None
    attacker, victim = event.get('attacker_steamid'), event.get('user_steamid')
    weapon = normalize(event.get('weapon'))
    if weapon and attacker in ids and victim not in ids and enemy_event(event):
        return attacker, weapon
    return None


def has_enemy_damage(event):
    amount = event.get('enemy_damage')
    return type(amount) in (int, float) and math.isfinite(amount) and amount >= 0


def main_weapon(inventory):
    """回合开始时的主武器：有长枪就算长枪，只有手枪时才算手枪。"""
    held = [key for name in (inventory or []) if (key := INVENTORY.get(name) or normalize(name))]
    for key in held:
        if CATALOG[key][1] in PRIMARY_CLASSES:
            return key
    return held[0] if held else None


def ranked_weapons(rows):
    incomplete = {row['kills'] for row in rows if row.get('total_damage') is None}
    return sorted(rows, key=lambda row: (-row['kills'], 0 if row['kills'] in incomplete else -row['total_damage'],
                                         row['key']))


def ttk_windows(deaths, ids):
    """每个“自己击杀敌人”的观察窗口；击杀时间要回看对手被自己看到的起点。"""
    ids = set(ids)
    windows = []
    for event in deaths:
        if (not live(event) or event.get('user_bot_takeover') or event.get('attacker_bot_takeover')
                or event.get('user_bot_entity') or event.get('attacker_bot_entity')):
            continue
        attacker, victim = event.get('attacker_steamid'), event.get('user_steamid')
        if attacker not in ids or victim in ids or not enemy_event(event) or not normalize(event.get('weapon')):
            continue
        tick = event.get('tick')
        game_time = event.get('game_time_seconds')
        if tick is None or game_time is None or event.get('round_elapsed_seconds') is None:
            continue
        windows.append({'attacker': attacker, 'victim': victim, 'round': event['analysis_round'],
                        'tick': int(tick), 'game_time': float(game_time),
                        'live_seconds': float(event['round_elapsed_seconds']),
                        'start_tick': max(0, int(tick) - TTK_LOOKBACK_TICKS)})
    return windows


def spotted_requests(windows):
    """按对手合并要读的 tick：{victim: set(tick)}。"""
    requests = defaultdict(set)
    for window in windows:
        requests[window['victim']].update(range(window['start_tick'], window['tick'] + 1))
    return requests


def sightings(windows, rows):
    """把 spotted 掩码行折成每个击杀的“看到起点”。"""
    mask, times = {}, {}
    for row in rows:
        tick = row.get('tick')
        steamid = row.get('steamid')
        if tick is None or steamid is None or row.get(SPOTTED_PROP) is None:
            continue
        key = (str(steamid), int(tick))
        mask[key] = {str(value) for value in (row.get(SPOTTED_PROP) or [])}
        times[key] = row.get('game_time')
    result = {}
    for window in windows:
        attacker, victim, tick = window['attacker'], window['victim'], window['tick']
        key = (attacker, victim, window['round'], tick)
        if attacker not in mask.get((victim, tick), set()):
            result[key] = {'status': 'not_spotted', 'sighting_tick': None, 'visible_ms': None}
            continue
        start = tick
        while start - 1 >= window['start_tick'] and attacker in mask.get((victim, start - 1), set()):
            start -= 1
        first, last = times.get((victim, start)), times.get((victim, tick))
        if first is None or last is None or not math.isfinite(first) or not math.isfinite(last) or first > last:
            result[key] = {'status': 'missing_time', 'sighting_tick': start, 'visible_ms': None}
            continue
        visible = last - first
        limit = min(TTK_SIGHT_WINDOW_MS / 1000, window['live_seconds'])
        # A missing preceding mask (including a gap inside the window) cannot establish onset.
        if visible > limit:
            result[key] = {'status': 'long_window', 'sighting_tick': start,
                           'visible_ms': round(visible * 1000, 1)}
            continue
        if start == window['start_tick'] or (victim, start - 1) not in mask:
            result[key] = {'status': 'missing_onset', 'sighting_tick': None, 'visible_ms': None}
            continue
        result[key] = {'status': 'ok', 'sighting_tick': start, 'visible_ms': round(visible * 1000, 1)}
    return result


def derive_weapons(deaths, hurts, shots, economy_by_player, ids, sightings_by_kill=None, *, unmatched_hits=(), fire_available=True):
    """按玩家 × 武器统计。economy_by_player 为 {steamid: 逐回合装备表（回合开始时）}。"""
    ids = set(ids)
    kills = defaultdict(Counter)
    headshots = defaultdict(Counter)
    deaths_by = defaultdict(Counter)
    deaths_held = defaultdict(Counter)
    held_rounds = defaultdict(Counter)
    damage = defaultdict(Counter)
    held_damage = defaultdict(Counter)
    held_kills = defaultdict(Counter)
    fire = defaultdict(Counter)
    hits = defaultdict(Counter)
    unreliable = {(event['steamid'], normalize(event['weapon'])) for event in unmatched_hits}
    ttk = defaultdict(lambda: defaultdict(list))
    ttk_kind = defaultdict(lambda: defaultdict(Counter))
    ttk_excluded = defaultdict(lambda: defaultdict(Counter))
    sightings_by_kill = sightings_by_kill or {}
    main_by_round = {}
    inventory_rounds = Counter()
    for player in ids:
        for row in (economy_by_player or {}).get(player) or []:
            key = (player, row['round'])
            if key in main_by_round:
                raise ValidationError("同一玩家同回合有重复的开局装备记录")
            weapon = main_weapon(row.get('inventory'))
            main_by_round[key] = weapon
            inventory_rounds[player] += row.get('inventory') is not None
            if weapon:
                held_rounds[player][weapon] += 1
    for event in matched_hurts(hurts, shots):
        source = weapon_damage_source(event, ids)
        if source is None:
            continue
        if not has_enemy_damage(event):
            raise ValidationError("正式回合的枪械伤害缺少有效敌伤证据")
        attacker, weapon = source
        amount = event['enemy_damage']
        damage[attacker][weapon] += amount
        if not event.get('attacker_bot_takeover') and main_by_round.get((attacker, event.get('analysis_round'))) == weapon:
            held_damage[attacker][weapon] += amount
    for event in deaths:
        if not live(event):
            continue
        attacker, victim = event.get('attacker_steamid'), event.get('user_steamid')
        primary = main_by_round.get((victim, event['analysis_round']))
        if primary and score_credit(event, 'user') and not event.get('user_bot_takeover'):
            deaths_held[victim][primary] += 1
        weapon = normalize(event.get('weapon'))
        if not weapon:
            continue
        if victim in ids and enemy_event(event) and score_credit(event, 'user'):
            deaths_by[victim][weapon] += 1
        if attacker in ids and victim not in ids and enemy_event(event) and score_credit(event, 'attacker'):
            kills[attacker][weapon] += 1
            if not event.get('attacker_bot_takeover') and main_by_round.get((attacker, event.get('analysis_round'))) == weapon:
                held_kills[attacker][weapon] += 1
            if event.get('headshot'):
                headshots[attacker][weapon] += 1
            # 击杀时间：对手进入视野（spotted）到击杀；看不到人、长时间对峙的击杀不计入样本。
            key = (attacker, victim, event['analysis_round'], event['tick'])
            sighting = sightings_by_kill.get(key)
            status = (sighting or {}).get('status') or 'not_spotted'
            visible_ms = (sighting or {}).get('visible_ms')
            if event.get('user_bot_takeover') or event.get('attacker_bot_takeover') or event.get('user_bot_entity'):
                ttk_excluded[attacker][weapon]['controlled_bot'] += 1
            elif event.get('thrusmoke') or event.get('penetrated') or event.get('attackerblind'):
                ttk_excluded[attacker][weapon]['invisible'] += 1
            elif status == 'ok' and visible_ms is not None:
                ttk[attacker][weapon].append(float(visible_ms))
                ttk_kind[attacker][weapon]['sighted'] += 1
            elif status in ('long_window', 'missing_time', 'missing_onset'):
                ttk_excluded[attacker][weapon][status] += 1
            else:
                ttk_excluded[attacker][weapon]['not_spotted'] += 1
    for shot in shots:
        player = shot.get('steamid')
        weapon = normalize(shot.get('weapon'))
        if player not in ids or not weapon:
            continue
        fire[player][weapon] += 1
        if shot.get('matched_enemy_hit') is None:
            unreliable.add((player, weapon))
        elif shot['matched_enemy_hit'] is True:
            hits[player][weapon] += 1
    output = {}
    for player in sorted(ids):
        entries = []
        observed = set().union(*(source[player] for source in
                                 (kills, fire, damage, held_rounds, deaths_by)))
        for weapon in sorted(observed):
            count = kills[player][weapon]
            name, weapon_class = CATALOG[weapon]
            shots_n, hits_n = fire[player][weapon], hits[player][weapon]
            held = held_rounds[player][weapon]
            damage_value = held_damage[player][weapon]
            ttk_values = ttk[player][weapon]
            adr = round(damage_value / held, 2) if held else None
            kd = ratio(held_kills[player][weapon], deaths_held[player][weapon]) if deaths_held[player][weapon] else None
            headshot_rate = ratio(headshots[player][weapon], count) if count >= MIN_KILLS_FOR_HEADSHOT else None
            accuracy = ratio(hits_n, shots_n) if shots_n >= MIN_SHOTS_FOR_ACCURACY else None
            matching_ok = fire_available and (player, weapon) not in unreliable
            ttk_value = round(mean(ttk_values), 1) if len(ttk_values) >= MIN_KILLS_FOR_TTK else None
            excluded = dict(ttk_excluded[player][weapon])
            kinds = dict(ttk_kind[player][weapon])
            entries.append({
                'key': weapon, 'name': name, 'class': weapon_class,
                'icon': None if weapon in ('mp5sd', 'cz75a') else f'{weapon}.webp',
                'kills': count, 'headshot_kills': headshots[player][weapon],
                'total_damage': damage[player][weapon], 'matching_reliable': matching_ok,
                'accuracy': {'numerator': hits_n, 'denominator': shots_n, 'value': accuracy if matching_ok else None},
                'headshot_rate': {'numerator': headshots[player][weapon], 'denominator': count, 'value': headshot_rate},
                'adr': {'damage': round(damage_value, 2) if inventory_rounds[player] else None,
                        'rounds': held if inventory_rounds[player] else None, 'value': adr},
                'kd': {'kills': held_kills[player][weapon] if inventory_rounds[player] else None,
                       'deaths': deaths_held[player][weapon] if inventory_rounds[player] else None, 'value': kd,
                       'deaths_by_weapon': deaths_by[player][weapon]},
                'ttk_ms': {'mean': ttk_value, 'median': round(median(ttk_values), 1) if ttk_values else None,
                           'samples': len(ttk_values), 'sum_ms': round(sum(ttk_values), 1),
                           'window_ms': TTK_SIGHT_WINDOW_MS,
                           'sighted': kinds.get('sighted', 0),
                           'excluded': excluded,
                           'status': ('available' if ttk_value is not None
                                      else 'low_sample' if ttk_values else 'no_sighting_sample')},
                'tones': {'kd': tone(weapon_class, 'kd', kd), 'headshot_rate': tone(weapon_class, 'headshot_rate', headshot_rate),
                          'accuracy': tone(weapon_class, 'accuracy', accuracy) if matching_ok else None, 'adr': tone(weapon_class, 'adr', adr),
                          'ttk_ms': tone(weapon_class, 'ttk_ms', ttk_value)},
                'status': 'available' if count >= MIN_KILLS_FOR_RANK else 'low_sample',
            })
        ranked = ranked_weapons(entries)
        equipment = (economy_by_player or {}).get(player) or []
        output[player] = {'weapons': ranked, 'ranked': min(sum(w['kills'] >= MIN_KILLS_FOR_RANK for w in ranked), TOP_LIMIT),
                          'observed': len(entries),
                          'coverage': {'rounds': len(equipment),
                                       'known_inventory_rounds': inventory_rounds[player],
                                       'min_kills': MIN_KILLS_FOR_RANK}}
    return {'policy': POLICY, 'players': output}
