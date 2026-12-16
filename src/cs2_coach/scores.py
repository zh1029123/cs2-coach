"""Platform Rating Pro imports and versioned, locally calculated classic RWS."""

from collections import Counter
import math
import statistics

from . import cs2_rating

RATING_VERSION = cs2_rating.VERSION
SURVIVAL_RATING_VERSION = 'local_linear_v4'
CLASSIC_RATING_VERSION = 'local_linear_v3'
RWS_VERSION = 'classic_local_v4'
# 玩家能看到的数据名：集中定义，页面、报告证据和 AI 输入都引用这里，避免同一指标出现两套叫法。
RATING_LABEL = 'Rating（本地估计）'
RWS_LABEL = 'RWS（本地计算，非平台官方值）'
RATING_PRO_LABEL = '完美 Rating Pro'
RWS_DEFINITION = ('胜方按正式回合内有效敌伤分配 100 分；爆炸或拆包获胜时目标玩家获 30 分，'
                  '其余 70 分按敌伤分配。败方 0 分，按全部参赛回合平均；表示胜方赢局份额，受队伍胜率影响，不是纯个人能力。并非完美官方 RWS。')
RWS_BOT_COVERAGE = '团队分母包含经事件核实的中途参战者敌伤，以及经实体核实的原生 BOT 敌伤。获胜方唯一目标事件可归属已核实的匿名 BOT，真人仍分配伤害份额。证据不足的胜局无法分配。'
CLASSIC_RATING_FORMULA = ('本地线性近似：Rating = 0.0073 x KAST% + 0.3591 x KPR - 0.5329 x DPR + 0.2372 x Impact '
                  '+ 0.0032 x ADR + 0.1587; Impact = 2.13 x KPR + 0.42 x APR - 0.41')
_RATING_BASE = ('采用社区对 Rating 2.0 的线性拟合。按本人完整参赛回合计算交战期击杀、死亡、游戏助攻和有效敌伤。')
RATING_DEFINITION = cs2_rating.DEFINITION
RATING_FORMULA = cs2_rating.FORMULAS['full']
RATING_LIMITATIONS = cs2_rating.LIMITATIONS
CLASSIC_RATING_DEFINITION = _RATING_BASE + '经典 KAST 计入有击杀、助攻、死亡被补枪或存活的回合，含失利保枪。'
CLASSIC_RATING_LIMITATIONS = ('本地估计，非完美 Rating Pro 或 HLTV 官方值。Impact 由 KPR 和 APR 估计。'
                      '未复现 HLTV 的分阵营权重、经济校正和 Round Swing。')
MVP_RULE = '目标玩家所在队伍获胜时，本场本地计算的 RWS 最高者为 MVP（并列同记）；平局或失利的比赛不评 MVP。'
# 「蛆」：纯本地计算、相对玩家自己历史的失常标志，与输赢无关。
SLUMP_RULE = ('失常标记：把这场表现和该玩家自己的历史比，标出明显失常的一场，不使用 AI，也不看输赢。'
              '每场比赛在完成时按当时已有的生涯数据算一次，结论保存在这场比赛记录里，'
              '之后新增比赛不会改写它；历史比赛由 scripts/backfill_slump.py 一次性补算冻结。'
              '参与比较的是本地 Rating（权重 0.5）、RWS（0.25）和 ADR（0.25）；基线是该玩家其它通过统计校验的比赛的'
              '中位数和波动幅度（用中位数绝对偏差衡量，换算系数 1.4826），三项都要有数据；'
              '只比较 Rating、RWS 版本均相同且每场身份可确定的记录；要求历史至少 6 场、本场正式回合至少 10 个、综合偏离分不高于 -0.7 且 Rating 单项偏离不高于 -0.6；'
              '每场最多一个，取偏离最大的那个（并列时看 Rating）。'
              '不区分地图、对手强度与经济局，历史不足 6 场不判定。')
SLUMP_VERSION = 'slump_v3'
SLUMP_WEIGHTS = {'rating': 0.5, 'rws': 0.25, 'adr': 0.25}
SLUMP_METRICS = ('rating', 'rws', 'adr')
SLUMP_THRESHOLD = -0.7
SLUMP_RATING_Z = -0.6
SLUMP_MIN_HISTORY = 6
SLUMP_MIN_ROUNDS = 10
TOTALS_RULE = ('跨场聚合：场数统计已参赛且通过统计校验的比赛。胜率按已知赛果计算，平局计入分母。Rating 和 RWS 各自按版本取各场简单平均，混合版本分别列出'
               '（各场权重相同，记录参与场数）；ADR 为总伤害/总回合，爆头率为总爆头击杀/总敌方击杀，'
               'K/D 为总击杀/总死亡，残局按各场进场次数相加。缺失或不可用的场次不计入对应分子分母。')
TEAM_TOTALS_RULE = ('五排战绩：只统计名单内五名玩家同队的比赛（每队最多五人，跟踪到 5 人即为五排），'
                    '胜负按这一方的比分判定，平局单列并计入胜率分母；地图分组方式与总胜率一致。'
                    '名单不足五人、无法判定比分的比赛不计入，被排除的场次记在 skipped_matches。')
# 趋势图：单场点 + 最近十场有效值的移动均值，只用已有比赛记录，不调用 AI。
TREND_WINDOW = 10
TREND_METRICS = (('rating', 'Rating'), ('adr', 'ADR'), ('rws', 'RWS'))
TREND_RULE = ('趋势点按当前比赛顺序（有确认日期按日期，否则按导入时间，同键按比赛 ID）从旧到新编号，'
              f'序号只表示记录顺序，不代表真实比赛间隔；每条线各自使用已有的计算方式，不把不同单位混在一起；'
              f'缺失值为 null 且不连线，移动均值为该点之前（含该点）最近 {TREND_WINDOW} 场的有效值平均并返回有效样本数，'
              'Rating 与 RWS 移动均值仅使用与当前点相同版本；不足十场不冒充完整十场均值。')


def trend_series(entries, window=TREND_WINDOW):
    """按时间升序的 entries 生成 Rating / ADR / RWS 三条趋势序列。"""
    def value(entry, key):
        stats = entry.get('stats') or {}
        if key == 'rating':
            return (stats.get('local_rating') or {}).get('value')
        if key == 'rws':
            return (stats.get('rws') or {}).get('value')
        return stats.get('adr')

    metrics = {}
    for key, label in TREND_METRICS:
        values = [v if finite_number(v := value(entry, key)) else None for entry in entries]
        points = [{'order': index, 'match_id': entry.get('match_id'), 'value': values[index - 1]}
                  for index, entry in enumerate(entries, start=1)]
        if key in ('rating', 'rws'):
            for point, entry in zip(points, entries):
                point['version'] = score_version(entry.get('stats') or {}, key)
        moving = []
        for index in range(len(values)):
            recent = [values[j] for j in range(max(0, index - window + 1), index + 1)
                      if values[j] is not None and points[j].get('version') == points[index].get('version')]
            moving.append({'order': index + 1, 'samples': len(recent),
                           'value': round(sum(recent) / len(recent), 4) if recent else None})
        metrics[key] = {'label': label, 'points': points, 'moving_average': moving,
                        'valid_points': len([v for v in values if v is not None])}
    return {'rule': TREND_RULE, 'window': window, 'matches': len(entries), 'metrics': metrics}
# 展示基准，不是全球玩家的实测百分位。来源、取值范围和换算见 docs/stat-colors.md。
# 保持残局规则原样；首杀与投掷数只在配色时按实际回合归一化，显示值仍为场均。
TONE_RULES = {
    'rating': (0.85, 0.95, 1.15),          # HLTV 类评分以 1.00 为平均
    'rws': (7.0, 9.0, 12.0),               # 经典 RWS 全场平均约 10（胜方分 100 分）
    'adr': (46.87, 65.04, 90.22),          # Leetify 跨段位显示基准 μ=77.63, σ=24
    'kd': (0.85, 0.95, 1.20),              # 全体击杀/死亡约 1；围绕均衡点的本地容差
    'win_rate': (0.40, 0.45, 0.60),        # 胜负均衡约 50%，正常档容纳小幅波动
    'clutch_rate': (0.15, 0.25, 0.40),     # 含 1vN 混合，25% 以上算正常
    'opening_kills': (0.05, 0.08, 0.15),    # 首杀/回合：十名玩家分享至多一次首杀，均衡点约 .10
    'utility_throws': (0.30, 0.70, 1.68),  # 保留放宽的低档；高档对齐公开六组样本的近似上界
    # 用户授权的经验分档；不是实测总体分位。场均项使用页面相同分母。
    'headshot_rate': (0.30, 0.40, 0.55),
    'sniper_kills': (0.30, 1.50, 4.0),
    'sniper_kill_share': (0.02, 0.08, 0.25),
    'sniper_accuracy': (0.15, 0.30, 0.50),
    'sniper_opening': (0.05, 0.20, 0.60),
    'utility_blind': (1.0, 3.0, 8.0),
    'utility_blind_seconds': (3.0, 8.0, 20.0),
    'utility_flash_assists': (0.10, 0.35, 0.80),
    'utility_damage': (20.0, 45.0, 100.0),
}
TONE_BASIS = {
    'version': 'population_reference_estimated_20260924',
    'scope': '公开基准与用户授权的经验阈值；不代表全部 CS2 玩家或精确百分位',
    'units': {'opening_kills': 'kills_per_round', 'utility_throws': 'non_decoy_throws_per_round'},
    'estimated': ['rating', 'rws', 'kd', 'win_rate', 'opening_kills', 'utility_throws',
                    'headshot_rate', 'sniper_kills', 'sniper_kill_share', 'sniper_accuracy',
                    'sniper_opening', 'utility_blind', 'utility_blind_seconds',
                    'utility_flash_assists', 'utility_damage'],
    'unavailable': [],
    'source': 'https://leetify.com/blog/cs2-benchmarks/',
    'details': 'docs/stat-colors.md',
}


SNIPER_ROLE_TONES = {
    'sniper': {'sniper_kills': (.3, 1.0, 3.0), 'sniper_kill_share': (.02, .06, .18),
               'sniper_accuracy': (.10, .25, .45), 'sniper_opening': (.02, .08, .30)},
    'secondary_sniper': {'sniper_kills': (.05, .30, 1.2), 'sniper_kill_share': (.003, .015, .06),
                         'sniper_accuracy': (.05, .15, .35), 'sniper_opening': (0, 0, .12)},
    # No minimum sniper output for players without a sniper role, including zero.
    'other': {'sniper_kills': (0, 0, .5), 'sniper_kill_share': (0, 0, .03),
              'sniper_accuracy': (0, 0, .30), 'sniper_opening': (0, 0, .05)},
}


def apply_sniper_role_tones(totals, roles):
    """Apply local role expectations after roster roles have been assigned."""
    labels = {tag['id'] for tag in roles.get('labels', [])}
    profile = ('sniper' if 'sniper' in labels else 'secondary_sniper' if 'secondary_sniper' in labels
               else 'other' if roles.get('status') in ('balanced', 'estimated') else 'unclassified')
    rules = SNIPER_ROLE_TONES.get(profile, SNIPER_ROLE_TONES['other'])
    names = {'sniper': '主狙', 'secondary_sniper': '副狙', 'other': '非狙击位置（不设下限）', 'unclassified': '未定位置（不设下限）'}
    sniper = totals.get('sniper') or {}
    for key, field in [('sniper_kills', 'kills'), ('sniper_kill_share', 'kill_share'),
                       ('sniper_accuracy', 'accuracy'), ('sniper_opening', 'opening_kills')]:
        totals['tones'][key] = tone(key, (sniper.get(field) or {}).get('value'), rules)
    totals['tone_rules'] = {**totals['tone_rules'], **rules}
    totals['tone_basis'] = {**totals['tone_basis'], 'sniper_role': {
        'version': 'sniper_role_expectations_v2', 'profile': profile, 'label': names[profile],
        'selection': '主狙优先，其次副狙；非狙击及样本不足的位置不设用狙下限，零值也不标红黄；副狙不要求首杀',
        'scope': '本地位置期望的经验阈值，不是全球玩家实测百分位；不改变统计值或位置判定',
    }}


def tone(metric, value, rules=None):
    """把数值映射为 low/below/normal/high 四档；无样本返回 None。"""
    rules = TONE_RULES if rules is None else rules
    if value is None or metric not in rules:
        return None
    low, below, high = rules[metric]
    if value < low:
        return 'low'
    if value < below:
        return 'below'
    if value < high:
        return 'normal'
    return 'high'


def finite_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def valid_number(value, integer=False):
    return finite_number(value) and value >= 0 and (not integer or value == int(value))


def score_version(stats, key):
    field = 'local_rating' if key == 'rating' else key
    return (stats.get(field) or {}).get('version') or 'legacy_unspecified'


def rating_version(stats):
    return score_version(stats, 'rating')


def live_totals(rows, rounds_played):
    """Only sum distinct, complete personal round records from this parse."""
    numbers = {row.get('round') for row in rows}
    if (not rows or len(rows) != rounds_played or len(numbers) != len(rows)
            or not all(valid_number(n, True) and n > 0 for n in numbers)):
        return {}
    return {key: sum(row[key] for row in rows)
            for key in ('live_k', 'live_d', 'live_a', 'live_damage')
            if all(valid_number(row.get(key), integer=key != 'live_damage') for row in rows)}


def _lost_survivals(rows, evidence, match_rounds, classic_numerator):
    """Only remove a proven survival that was the sole reason for a KAST point."""
    winners = {r.get('round'): r.get('winner') for r in match_rounds}
    facts = {r.get('round'): r for r in evidence}
    if (not rows or len(winners) != len(match_rounds) or len(facts) != len(evidence)
            or facts.keys() != {r['round'] for r in rows}
            or any(type(r.get('kast')) is not bool for r in evidence)
            or sum(r['kast'] for r in evidence) != classic_numerator):
        return None
    excluded = []
    for row in rows:
        n, side = row['round'], row.get('side')
        fact = facts[n]
        if side not in ('CT', 'T') or winners.get(n) not in ('CT', 'T'):
            return None
        kill, assist = bool(row['live_k']), bool(row['live_a'])
        if fact.get('kill', kill) is not kill or fact.get('assist', assist) is not assist:
            return None
        if kill or assist or fact.get('traded') is True or fact.get('source') == 'trade':
            if not fact['kast']:
                return None
            continue
        if fact.get('survived') is not fact['kast'] or (not fact['kast'] and 'traded' in fact and fact['traded'] is None):
            return None
        if fact['kast'] and side != winners[n]:
            excluded.append(n)
    return sorted(excluded)


def local_rating(player, feature, *, round_rows=None, match_rounds=None):
    """New scores require round outcomes. Aggregate-only archives retain their v3 definition."""
    rounds = player.get('rounds_played') or 0
    if round_rows is not None:
        player = live_totals(round_rows, rounds)
    kast = (feature or {}).get('kast') or {}
    inputs = {'kills': player.get('live_k'), 'deaths': player.get('live_d'), 'assists': player.get('live_a'),
              'rounds': rounds, 'live_damage': player.get('live_damage'),
              'kast_numerator': kast.get('numerator'), 'kast_denominator': kast.get('denominator')}
    inputs = {key: None if isinstance(value, float) and not math.isfinite(value) else value
              for key, value in inputs.items()}
    current = match_rounds is not None
    result = {'version': RATING_VERSION if current else CLASSIC_RATING_VERSION, 'label': RATING_LABEL,
              'formula': RATING_FORMULA if current else CLASSIC_RATING_FORMULA,
              'definition': RATING_DEFINITION if current else CLASSIC_RATING_DEFINITION,
              'limitations': RATING_LIMITATIONS if current else CLASSIC_RATING_LIMITATIONS,
              'inputs': inputs, 'components': None, 'reason': None}
    if not valid_number(rounds, integer=True):
        return {**result, 'value': None, 'status': 'invalid_inputs', 'reason': '正式回合数不是有限非负整数'}
    if rounds <= 0:
        return {**result, 'value': None, 'status': 'no_rounds', 'reason': '没有可用的正式回合样本'}
    if kast.get('value') is None:
        return {**result, 'value': None, 'status': 'missing_kast',
                'reason': '本次运行的 KAST 不可用（缺少可靠事件时间或存活状态），不使用猜测值'}
    if not all(valid_number(inputs[key], integer=key != 'live_damage')
               for key in ('kills', 'deaths', 'assists', 'live_damage')):
        return {**result, 'value': None, 'status': 'invalid_inputs',
                'reason': '击杀、死亡、助攻或有效伤害缺失或不是有限非负数字，不补零'}
    numerator, denominator = kast.get('numerator'), kast.get('denominator')
    if (not valid_number(numerator, integer=True) or not valid_number(denominator, integer=True)
            or denominator <= 0 or numerator > denominator or not valid_number(kast.get('value'))
            or not math.isclose(kast['value'], numerator / denominator, abs_tol=1e-8)):
        return {**result, 'value': None, 'status': 'invalid_kast', 'reason': 'KAST 分子分母与比率不完整或不一致'}
    result['coverage'] = {'valid_rounds': denominator, 'total_rounds': rounds,
                          'value': denominator / rounds, 'required': 1.0}
    if denominator != rounds:
        return {**result, 'value': None, 'status': 'incomplete_round_coverage',
                'reason': 'KAST 未覆盖全部正式回合，无法与交战期击杀、死亡、助攻和伤害使用相同样本'}
    if current:
        excluded = _lost_survivals(round_rows or [], feature.get('kast_by_round') or [], match_rounds, numerator)
        if excluded is None:
            return {**result, 'value': None, 'status': 'invalid_round_evidence',
                    'reason': '个人回合、KAST 证据或胜方不完整或不一致'}
        result['coverage']['lost_survival_rounds'] = excluded
        inputs['classic_kast_numerator'] = numerator
        inputs['kast_numerator'] -= len(excluded)
        return {**result, **cs2_rating.estimate(inputs, round_rows, feature, match_rounds)}

    # Compatibility for archives without round outcomes.
    kast_percent = inputs['kast_numerator'] / denominator * 100
    kpr = inputs['kills'] / rounds
    dpr = inputs['deaths'] / rounds
    apr = inputs['assists'] / rounds
    adr = inputs['live_damage'] / rounds
    impact = 2.13 * kpr + 0.42 * apr - 0.41
    value = (0.0073 * kast_percent + 0.3591 * kpr - 0.5329 * dpr
             + 0.2372 * impact + 0.0032 * adr + 0.1587)
    return {**result, 'value': round(value, 3), 'status': 'available',
            'components': {'kpr': round(kpr, 4), 'dpr': round(dpr, 4), 'apr': round(apr, 4),
                           'kast_percent': round(kast_percent, 2), 'adr': round(adr, 2),
                           'impact': round(impact, 4)}}


def anonymous_team_damage(hurts):
    damage, unknown = Counter(), set()
    sides = {2: 'T', 3: 'CT'}
    for event in hurts:
        number = event.get('analysis_round')
        if (number is None or event.get('pre_live') or event.get('post_round')
                or event.get('attacker_steamid') not in (None, '0') or event.get('effective_damage') == 0):
            continue
        attacker_side = sides.get(event.get('attacker_team_num'))
        victim_side = sides.get(event.get('user_team_num'))
        bot = event.get('attacker_bot_entity') or {}
        if not (bot or attacker_side or event.get('attacker_entity_id') is not None):
            continue  # No participant identified for world damage.
        verified_side = sides.get(bot.get('team_num'))
        if verified_side and verified_side == attacker_side and victim_side:
            if verified_side != victim_side:
                amount = event.get('enemy_damage')
                if not valid_number(amount):
                    unknown.add((number, verified_side))
                else:
                    damage[number, verified_side] += amount
            continue
        # Only verified sides can narrow which team's denominator is uncertain.
        possible = {verified_side} if verified_side else set(sides.values()) - {victim_side}
        unknown.update((number, side) for side in possible)
    return damage, unknown


def _rws_objective(round_, events, team):
    """An ordinary win after a plant has no objective bonus."""
    event_type = {'bomb_defused': 'bomb_defused', 'bomb_exploded': 'bomb_planted',
                  'target_bombed': 'bomb_planted'}.get(round_['reason'])
    if not event_type:
        return None, None
    side = 3 if event_type == 'bomb_defused' else 2
    candidates = [e for e in events.get(event_type, []) if e.get('analysis_round') == round_['round']
                  and not e.get('pre_live') and not e.get('post_round') and e['tick'] <= round_['end_tick']]
    if len(candidates) != 1:
        return None, '缺少唯一的获胜下包或拆包事件'
    event = candidates[0]
    actor, event_side = event.get('user_steamid'), event.get('user_team_num')
    if round_['winner'] == ('T' if side == 2 else 'CT'):
        if actor not in (None, '0'):
            if event_side == side or (event_side is None and actor in team):
                return actor, None
        else:
            native = event.get('user_bot_entity') or {}
            if (event_side == native.get('team_num') == side
                    and native.get('entity_id') is not None and native.get('entity_serial') is not None):
                return '0', None
    return None, '获胜目标事件的参与者或阵营无法核实'


def _rws_shares(rounds, per_round, events):
    """Resolve each winning pool once, including players outside the analysis roster."""
    from .analysis import enemy_event

    bot_damage, unknown = anonymous_team_damage(events.get('player_hurt', []))
    participants = set()
    by_round = {}
    for row in per_round:
        n, sid = row['round'], row['steamid']
        if (n, sid) in participants or row.get('side') not in ('T', 'CT'):
            unknown.update(((n, 'T'), (n, 'CT')))
        participants.add((n, sid))
        by_round.setdefault(n, []).append(row)
    additional = Counter()
    for e in events.get('player_hurt', []):
        n, attacker = e.get('analysis_round'), e.get('attacker_steamid')
        if (n is None or e.get('post_round') or e.get('pre_live') or attacker in (None, '0')
                or (n, attacker) in participants or not enemy_event(e)):
            continue
        key = (n, 'T' if e['attacker_team_num'] == 2 else 'CT')
        if valid_number(e.get('enemy_damage')):
            additional[key] += e['enemy_damage']
        else:
            unknown.add(key)

    shares = {}
    for round_ in rounds:
        n, winner = round_['round'], round_['winner']
        rows = by_round.get(n, [])
        team = {r['steamid']: r.get('live_damage') for r in rows if r.get('side') == winner}
        key = (n, winner)
        actor, reason = _rws_objective(round_, events, team)
        total = None
        if key in unknown or not all(valid_number(d) for d in team.values()):
            reason = '缺少伤害来源、阵营或有效敌伤证据，无法确认获胜队伍的伤害'
        else:
            total = sum(team.values()) + bot_damage[key] + additional[key]
            if not total:
                reason = '获胜队伍有效伤害为零，无法可靠确定分配方式'
        for row in rows:
            sid = row['steamid']
            won = row.get('side') == winner
            error = reason if won else None
            if row.get('side') not in ('T', 'CT') or winner not in ('T', 'CT'):
                error = '无法确定该回合的胜负'
            points = None if error else 0.0
            if won and not error:
                points = (70 if actor else 100) * team[sid] / total + (30 if actor == sid else 0)
            shares.setdefault(sid, []).append({
                'round': n, 'points': points, 'reason': error,
                'player_live_damage': row.get('live_damage'), 'team_live_damage': total if won else None,
                'anonymous_bot_objective_points': 30 if won and actor == '0' else None,
                'team_anonymous_bot_damage': bot_damage[key] if won and total is not None else None,
                'team_additional_player_damage': additional[key] if won and total is not None else None,
            })
    return shares


def attach_scores(players, rounds, events, per_round, validation, features=None):
    references = {p['steamid']: p['metrics']['rating']['reference'] for p in validation['players']}
    feature_by_id = {f['steamid']: f for f in (features or [])}
    by_player = _rws_shares(rounds, per_round, events)
    for player in players:
        sid = player['steamid']
        player['rating_pro'] = {'value': references.get(sid), 'source': 'user_csv' if sid in references else None,
                                'status': 'imported' if sid in references else 'unavailable',
                                'label': RATING_PRO_LABEL, 'reason': None if sid in references else '尚未取得本场平台评分；不使用近似公式'}
        personal_rows = [r for r in per_round if r['steamid'] == sid]
        shares = by_player.get(sid, [])
        count = player.get('rounds_played', len(personal_rows))
        complete = (len(shares) == len(personal_rows) == count > 0
                    and {r['round'] for r in shares} == {r['round'] for r in personal_rows}
                    and len({r['round'] for r in shares}) == count)
        total = math.fsum(r['points'] for r in shares) if complete and all(r['points'] is not None for r in shares) else None
        player['rws'] = {'value': total / count if total is not None else None,
                         'numerator': total, 'denominator': count,
                         'version': RWS_VERSION, 'label': RWS_LABEL,
                         'rounds': shares, 'status': 'available' if total is not None else 'unavailable',
                         'definition': RWS_DEFINITION + RWS_BOT_COVERAGE}
        if not complete:
            player['rws']['reason'] = 'RWS 逐回合记录与本人参赛回合不一致'
        player['local_rating'] = local_rating(player, feature_by_id.get(sid), round_rows=personal_rows,
                                              match_rounds=rounds or None)


def tracked_score(match):
    """Return the final score from the perspective of the original roster."""
    teams = sorted(match.get('teams') or [], key=lambda t: len(t.get('tracked_steamids') or []), reverse=True)
    if (len(teams) != 2 or len(teams[0].get('tracked_steamids') or []) == len(teams[1].get('tracked_steamids') or [])):
        return None
    ours, theirs = teams[0].get('score'), teams[1].get('score')
    if not all(valid_number(value, integer=True) for value in (ours, theirs)):
        return None
    return {'ours': ours, 'theirs': theirs}


def score_outcome(score):
    if score is None:
        return None
    ours, theirs = score['ours'], score['theirs']
    return 'win' if ours > theirs else 'loss' if ours < theirs else 'draw'


def tracked_outcome(match):
    return score_outcome(tracked_score(match))


def is_five_stack(entry):
    """名单内五名玩家同队才算五排。

    ``roster_players`` 是接口按解析结果算出的"本场上场的名单账号数"，同队路人（tracked=False）
    不计入；只有它达到 5 人（一队最多五人）才算五排。老的、没有这个字段的数据回退到按
    ``tracked_steamids`` 长度判断。
    """
    count = entry.get('roster_players')
    if isinstance(count, int):
        return count >= 5
    teams = (entry.get('match') or {}).get('teams') or []
    return bool(teams) and max((len(t.get('tracked_steamids') or []) for t in teams), default=0) >= 5


def match_metrics(player):
    """单场可用于对比的三项指标；任一缺失或没打够回合就不参与判定。"""
    stats = player.get('stats') or {}
    values = {'rating': (stats.get('local_rating') or {}).get('value'),
              'rws': (stats.get('rws') or {}).get('value'),
              'adr': stats.get('adr')}
    if any(not finite_number(values[key]) for key in SLUMP_METRICS):
        return None
    values['rating_version'] = rating_version(stats)
    values['rws_version'] = score_version(stats, 'rws')
    values['rounds'] = stats.get('rounds_played') or 0
    return values


def robust_scale(history):
    """中位数与稳健尺度：1.4826×MAD，MAD 为 0 时退回 IQR/1.349；都无法估计返回 None。"""
    median = statistics.median(history)
    scale = 1.4826 * statistics.median([abs(x - median) for x in history])
    if scale <= 1e-9 and len(history) >= 4:
        quartiles = statistics.quantiles(history, n=4, method='inclusive')
        scale = (quartiles[2] - quartiles[0]) / 1.349
    return median, (scale if scale > 1e-9 else None)


def slump_map(matches):
    """每场最多一个「蛆」：相对本人历史（留一法）显著失常的名单内玩家。

    matches: 已套用身份合并的 public_job 结果（players[].stats 带 local_rating / RWS / ADR）。
    """
    series = {}
    participants = {}
    for entry in matches:
        accounts = {}
        for player in entry.get('players') or []:
            if player.get('status') not in ('absent', 'teammate'):
                identity = player.get('canonical_steamid') or player['steamid']
                accounts.setdefault(identity, {})[player['steamid']] = player
        selected = []
        for identity, people in accounts.items():
            player = people.get(identity) if len(people) > 1 else next(iter(people.values()))
            values = match_metrics(player) if player else None
            if values is not None:
                series.setdefault(identity, {})[entry['id']] = values
                selected.append((identity, player, values))
        participants[entry['id']] = selected
    flagged = {}
    for match_id, players in participants.items():
        best = None
        for identity, player, current in players:
            if current['rounds'] < SLUMP_MIN_ROUNDS:
                continue
            history = [row for mid, row in series[identity].items() if mid != match_id
                       and row['rating_version'] == current['rating_version'] and row['rws_version'] == current['rws_version']]
            if len(history) < SLUMP_MIN_HISTORY:
                continue
            z = {}
            for metric in SLUMP_METRICS:
                median, scale = robust_scale([row[metric] for row in history])
                if scale is None:
                    z = None
                    break
                z[metric] = (current[metric] - median) / scale
            if not z:
                continue
            score = sum(SLUMP_WEIGHTS[metric] * z[metric] for metric in SLUMP_METRICS)
            if score > SLUMP_THRESHOLD or z['rating'] > SLUMP_RATING_Z:
                continue
            candidate = {'steamid': player['steamid'], 'identity': identity, 'name': player.get('name'),
                         'score': round(score, 3), 'z': {key: round(value, 3) for key, value in z.items()},
                         'history_matches': len(history), 'rounds': current['rounds'], 'rule': SLUMP_RULE,
                         'rule_version': SLUMP_VERSION, 'rating_version': current['rating_version'],
                         'rws_version': current['rws_version']}
            key = (candidate['score'], candidate['z']['rating'], candidate['steamid'])
            if best is None or key < best[0]:
                best = (key, candidate)
        if best:
            flagged[match_id] = best[1]
    return flagged


def match_mvp(match, players):
    """MVP steamids of one match: highest local RWS of the winning side, nothing without a win."""
    if tracked_outcome(match) != 'win':
        return []
    scored = [(p['steamid'], value, score_version(p['stats'], 'rws')) for p in players
              if valid_number(value := ((p.get('stats') or {}).get('rws') or {}).get('value'))]
    if len({version for _, _, version in scored}) != 1:
        return []
    best = max(value for _, value, _ in scored)
    return sorted(sid for sid, value, _ in scored if abs(value - best) < 1e-9)


def rws_points(score, rounds_played):
    """A damaged ledger must not drop just the low (or high) rounds from an average."""
    rows = score.get('rounds') or []
    if not rows or (rounds_played is not None and len(rows) != rounds_played):
        return []
    if any(not isinstance(r, dict) or not valid_number(r.get('points')) or r['points'] > 100 for r in rows):
        return []
    if any('round' in r for r in rows):
        numbers = [r.get('round') for r in rows]
        if not all(type(n) is int and n > 0 for n in numbers) or len(set(numbers)) != len(rows):
            return []
    points = [r['points'] for r in rows]
    total = math.fsum(points)
    if score.get('denominator', len(rows)) != len(rows):
        return []
    if 'numerator' in score and (not valid_number(score['numerator'])
                                 or not math.isclose(total, score['numerator'], abs_tol=1e-8)):
        return []
    if rounds_played is not None and not math.isclose(total / len(rows), score['value'], abs_tol=1e-8):
        return []
    return points


def score_average(stat_rows, key):
    """A score is comparable only within its own version (including unspecified legacy)."""
    groups = {}
    points = {}
    for stats in stat_rows:
        score = stats.get('local_rating' if key == 'rating' else key) or {}
        value = score.get('value')
        if not (finite_number(value) if key == 'rating' else valid_number(value)):
            continue
        version = score_version(stats, key)
        groups.setdefault(version, []).append(score)
        if key == 'rws':
            points.setdefault(version, []).extend(rws_points(score, stats.get('rounds_played')))
    versions = {}
    for version, rows in groups.items():
        group = {'matches': len(rows), 'value': round(sum(s['value'] for s in rows) / len(rows), 3)}
        if key == 'rws':
            group['round_weighted'] = ratio(math.fsum(points[version]), len(points[version]))
        versions[version] = group
    single = next(iter(versions.values())) if len(versions) == 1 else {}
    result = {'value': single.get('value'), 'matches': sum(v['matches'] for v in versions.values()),
              'versions': versions, 'status': 'mixed_versions' if len(versions) > 1 else 'per_match_simple_average'}
    if key == 'rws':
        result['round_weighted'] = single.get('round_weighted', {'value': None, 'numerator': None, 'denominator': None})
    return result


def player_totals(entries):
    """Aggregate one player's matches. entries: {'stats': row, 'features': row, 'outcome': outcome}."""
    entries = [entry for entry in entries if entry.get('stats')]
    results = {'win': 0, 'loss': 0, 'draw': 0}
    stat_rows = [entry['stats'] for entry in entries]

    def count(field):
        values = [row[field] for row in stat_rows if valid_number(row.get(field), integer=True)]
        return sum(values) if values else None

    kills, deaths, assists, rounds = (count(field) for field in ('k', 'd', 'a', 'rounds_played'))
    kd_rows = [s for s in stat_rows if valid_number(s.get('k'), True) and valid_number(s.get('d'), True)]
    kd_kills, kd_deaths = (sum(s[key] for s in kd_rows) for key in ('k', 'd'))
    adr_rows = [s for s in stat_rows if valid_number(s.get('damage')) and valid_number(s.get('rounds_played'), True)
                and s['rounds_played'] > 0]
    damage, adr_rounds = (sum(s[key] for s in adr_rows) for key in ('damage', 'rounds_played'))
    rating = score_average(stat_rows, 'rating')
    rws = score_average(stat_rows, 'rws')
    headshots = headshot_shots = 0
    opening_kills = opening_matches = opening_rounds = 0
    sniper = Counter()
    sniper_weapons = set()
    utility = Counter()
    utility_samples = Counter()
    throws_by_type = Counter()
    utility_matches = utility_rounds = utility_color_throws = 0
    opening_color_kills = 0
    clutches = {f'1v{n}': {'won': 0, 'attempts': 0} for n in range(1, 6)}
    multikills = {str(n): 0 for n in range(2, 6)}
    multi_samples, clutch_samples = Counter(), Counter()
    played = len(entries)
    for entry in entries:
        stats = entry['stats']
        if entry.get('outcome') in results:
            results[entry['outcome']] += 1
        feature = entry.get('features') or {}
        head = feature.get('headshot_rate') or {}
        if (valid_number(head.get('numerator'), True) and valid_number(head.get('denominator'), True)
                and head['numerator'] <= head['denominator']):
            headshots += head['numerator']
            headshot_shots += head['denominator']
        opening = feature.get('opening_duel_win_rate') or {}
        if valid_number(opening.get('numerator'), True):
            opening_matches += 1
            opening_kills += opening['numerator']
            if valid_number(stats.get('rounds_played'), True) and stats['rounds_played'] > 0:
                opening_rounds += stats['rounds_played']
                opening_color_kills += opening['numerator']
        sniper_row = feature.get('sniper') or {}
        if sniper_row:
            sniper['used_matches'] += sniper_row.get('status') == 'available' or bool(sniper_row.get('known_use_rounds') or sniper_row.get('kills') or sniper_row.get('known_enemy_damage'))
            for field, key in [('kills', 'kills'), ('openings', 'opening_kills'),
                               ('headshots', 'headshot_kills'), ('noscopes', 'noscope_kills')]:
                if valid_number(sniper_row.get(key), True):
                    sniper[field] += sniper_row[key]
                    sniper[field + '_matches'] += 1
            acc = sniper_row.get('accuracy') or {}
            h, n = sniper_row.get('hits_total'), sniper_row.get('shots_total')
            if (valid_number(h, True) and valid_number(n, True) and h <= n
                    and acc.get('status') != 'unreliable_event_matching' and not (n and acc.get('value', 0) is None)):
                sniper['hits'] += h
                sniper['shots'] += n
            for key, part, total in [('kill_share', 'kills', 'k'), ('round_share', 'rounds_total', 'rounds_played')]:
                numerator = sniper_row.get(part)
                denominator = (sniper_row.get(key) or {}).get('denominator', stats.get(total))
                if valid_number(numerator, True) and valid_number(denominator, True) and numerator <= denominator:
                    sniper[key + '_n'] += numerator
                    sniper[key + '_d'] += denominator
            sniper_weapons.update(sniper_row.get('weapons') or [])
        utility_row = feature.get('utility') or {}
        if valid_number(stats.get('flash_assists'), True):
            utility['flash_assists'] += stats['flash_assists']
            utility_samples['flash_assists'] += 1
        if utility_row:
            utility_matches += 1
            throws = utility_row.get('throws')
            if isinstance(throws, dict) and utility_row.get('throws_status', 'available') == 'available':
                utility_samples['throws'] += 1
                utility['throws'] += sum(throws.values())
                throws_by_type.update(throws)
                if valid_number(stats.get('rounds_played'), True) and stats['rounds_played'] > 0:
                    utility_rounds += stats['rounds_played']
                    utility_color_throws += sum(throws.get(w, 0) for w in
                                                ('flashbang', 'smokegrenade', 'hegrenade', 'molotov', 'incgrenade'))
            for field, value in [('blind_events', utility_row.get('enemy_blind_events')),
                                 ('blind_seconds', utility_row.get('enemy_blind_seconds_sum')),
                                 ('friendly_blind', utility_row.get('friendly_or_self_blind_events')),
                                 ('utility_damage', utility_row.get('enemy_damage'))]:
                if valid_number(value):
                    utility[field] += value
                    utility_samples[field] += 1
        for size, count in (feature.get('multikill_rounds') or {}).items():
            if size in multikills and valid_number(count, True):
                multikills[size] += count
                multi_samples[size] += 1
        for size, value in (feature.get('clutches_by_size') or {}).items():
            n, d = value.get('numerator'), value.get('denominator')
            reconstructed = (feature.get('survival_rate') or {}).get('denominator')
            if (size in clutches and valid_number(n, True) and valid_number(d, True) and n <= d
                    and (d > 0 or valid_number(reconstructed, True) and reconstructed > 0)):
                clutch_samples[size] += 1
                clutches[size]['won'] += n
                clutches[size]['attempts'] += d
    adr_value = damage / adr_rounds if adr_rounds else None
    kd_value = kd_kills / kd_deaths if kd_deaths else None
    headshot_value = headshots / headshot_shots if headshot_shots else None
    decided = sum(results.values())
    win_value = results['win'] / decided if decided else None
    clutch_won = sum(c['won'] for c in clutches.values())
    clutch_tried = sum(c['attempts'] for c in clutches.values())
    clutch_value = clutch_won / clutch_tried if clutch_tried else None
    opening_value = round(opening_kills / opening_matches, 3) if opening_matches else None
    def per_match(total, matches):
        """场均指标：保留总量与场数，样本为 0 时为 null。"""
        return {'value': round(total / matches, 3) if matches else None, 'total': total,
                'matches': matches, 'status': 'per_match_average'}

    sniper_kills = per_match(sniper['kills'], sniper['kills_matches'])
    sniper_openings = per_match(sniper['openings'], sniper['openings_matches'])
    sniper_share = ratio(sniper['kill_share_n'], sniper['kill_share_d'])
    sniper_accuracy = ratio(sniper['hits'], sniper['shots'])
    utility_means = {key: per_match(utility[key], utility_samples[key]) for key in
                     ('throws', 'blind_events', 'blind_seconds', 'flash_assists', 'utility_damage', 'friendly_blind')}
    estimated_values = {
        'sniper_kills': sniper_kills['value'], 'sniper_kill_share': sniper_share['value'],
        'sniper_accuracy': sniper_accuracy['value'], 'sniper_opening': sniper_openings['value'],
        'utility_blind': utility_means['blind_events']['value'], 'utility_blind_seconds': utility_means['blind_seconds']['value'],
        'utility_flash_assists': utility_means['flash_assists']['value'], 'utility_damage': utility_means['utility_damage']['value'],
    }
    return {
        'rule': TOTALS_RULE,
        'matches': played, 'results': results, 'rounds': rounds,
        'kills': kills, 'deaths': deaths, 'assists': assists,
        'rating': rating, 'rws': rws,
        'adr': {'numerator': damage, 'denominator': adr_rounds, 'value': adr_value},
        'kd': {'value': kd_value, 'kills': kd_kills if kd_rows else None, 'deaths': kd_deaths if kd_rows else None},
        'sample_matches': {'adr': len(adr_rows), 'kd': len(kd_rows), 'win_rate': decided,
                           'multikills': {k: multi_samples[k] for k in multikills},
                           'clutches': {k: clutch_samples[k] for k in clutches}},
        'headshot_rate': {'numerator': headshots, 'denominator': headshot_shots, 'value': headshot_value},
        'opening_kills': {'value': opening_value,
                          'kills': opening_kills, 'matches': opening_matches, 'status': 'per_match_average'},
        'win_rate': {'numerator': results['win'], 'denominator': decided, 'value': win_value},
        'clutch_rate': {'numerator': clutch_won if clutch_samples else None,
                        'denominator': clutch_tried if clutch_samples else None, 'value': clutch_value},
        'clutches': {k: v if clutch_samples[k] else {'won': None, 'attempts': None} for k, v in clutches.items()},
        'multikills': {k: v if multi_samples[k] else None for k, v in multikills.items()},
        'sniper': {
            'played': sniper['kills_matches'], 'used_matches': sniper['used_matches'],
            'kills': sniper_kills, 'opening_kills': sniper_openings, 'kill_share': sniper_share,
            'accuracy': sniper_accuracy, 'round_share': ratio(sniper['round_share_n'], sniper['round_share_d']),
            'headshot_kills': sniper['headshots'], 'noscope_kills': sniper['noscopes'], 'weapons': sorted(sniper_weapons),
        },
        'utility': {
            'played': utility_matches, 'throws_by_type': dict(throws_by_type), 'throws': utility_means['throws'],
            'blind_events': utility_means['blind_events'], 'blind_seconds': utility_means['blind_seconds'],
            'flash_assists': utility_means['flash_assists'], 'damage': utility_means['utility_damage'],
            'friendly_blind_events': utility_means['friendly_blind'],
        },
        'tones': {**{key: tone(key, value) for key, value in estimated_values.items()},
                  'rating': tone('rating', rating['value']), 'rws': tone('rws', rws['value']),
                  'adr': tone('adr', adr_value), 'kd': tone('kd', kd_value),
                  'win_rate': tone('win_rate', win_value), 'headshot_rate': tone('headshot_rate', headshot_value),
                  'clutch_rate': tone('clutch_rate', clutch_value),
                  'opening_kills': tone('opening_kills', opening_color_kills / opening_rounds if opening_rounds else None),
                  'utility_throws': tone('utility_throws', utility_color_throws / utility_rounds if utility_rounds else None)},
        'tone_rules': TONE_RULES,
        'tone_basis': TONE_BASIS,
        'tone_inputs': {'opening_kills': ratio(opening_color_kills, opening_rounds),
                        'utility_throws': ratio(utility_color_throws, utility_rounds)},
    }


def ratio(numerator, denominator):
    return {'numerator': numerator, 'denominator': denominator,
            'value': numerator / denominator if denominator else None}


def team_totals(matches):
    """五排战绩：只有名单内五人同队的比赛计入。matches: public match dicts with a 'match' block."""
    results = {'win': 0, 'loss': 0, 'draw': 0}
    maps = {}
    skipped = 0
    for entry in matches:
        match = entry.get('match') or {}
        outcome = tracked_outcome(match)
        if outcome is None or not is_five_stack(entry):
            skipped += 1
            continue
        results[outcome] += 1
        name = match.get('map_name') or '未知地图'
        row = maps.setdefault(name, {'map_name': name, 'matches': 0, 'results': {'win': 0, 'loss': 0, 'draw': 0}})
        row['matches'] += 1
        row['results'][outcome] += 1
    played = sum(results.values())
    rows = [{**row, 'win_rate': ratio(row['results']['win'], row['matches']),
             'tone': tone('win_rate', row['results']['win'] / row['matches'] if row['matches'] else None)}
            for row in maps.values()]
    overall = ratio(results['win'], played)
    return {'rule': TEAM_TOTALS_RULE, 'five_stack': True, 'matches': played,
            'skipped_matches': skipped, 'results': results,
            'win_rate': overall, 'win_rate_tone': tone('win_rate', overall['value']),
            'tone_rules': TONE_RULES,
            'maps': sorted(rows, key=lambda row: (-row['matches'], row['map_name']))}


def _weapon_start_stats(rows):
    """Pool both sides of each ratio from the same saved rows."""
    adrs = [row.get('adr') or {} for row in rows]
    kds = [row.get('kd') or {} for row in rows]
    adrs = [a for a in adrs if valid_number(a.get('damage')) and valid_number(a.get('rounds'), integer=True)
            and a['rounds'] > 0]
    kds = [k for k in kds if all(valid_number(k.get(field), integer=True) for field in ('kills', 'deaths'))
           and k['kills'] + k['deaths'] > 0]
    damage = sum(a['damage'] for a in adrs)
    rounds = sum(a['rounds'] for a in adrs)
    kills = sum(k['kills'] for k in kds)
    deaths = sum(k['deaths'] for k in kds)
    return {
        'adr': {'damage': damage if adrs else None, 'rounds': rounds if adrs else None,
                'value': round(damage / rounds, 2) if rounds else None},
        'kd': {'kills': kills if kds else None, 'deaths': deaths if kds else None,
               'value': round(kills / deaths, 3) if deaths else None},
        'adr_matches': len(adrs), 'kd_matches': len(kds),
    }


def _weapon_summary(samples):
    from .weapons import (MIN_KILLS_FOR_HEADSHOT, MIN_KILLS_FOR_RANK, MIN_KILLS_FOR_TTK,
                          MIN_SHOTS_FOR_ACCURACY, POLICY, TTK_SIGHT_WINDOW_MS, tone)

    rows = [row for _, row in samples]
    current = [row for version, row in samples if version == POLICY['version']]
    historical = [row for version, row in samples if version == 'weapon_stats_v7']
    fields = {field: rows[0][field] for field in ('key', 'name', 'class', 'icon')}
    kills = sum(row['kills'] for row in rows)
    head_rows = [row for row in rows if valid_number(row.get('headshot_kills'), integer=True)
                 and row['headshot_kills'] <= row['kills']]
    headshots = sum(row['headshot_kills'] for row in head_rows)
    head_kills = sum(row['kills'] for row in head_rows)
    head_rate = round(headshots / head_kills, 4) if head_kills >= MIN_KILLS_FOR_HEADSHOT else None
    total_damage = (sum(row['total_damage'] for row in current)
                    if len(current) == len(rows) and all(valid_number(row.get('total_damage')) for row in current)
                    else None)
    usage = []
    for version, row in samples:
        native = row.get('usage') or {} if version == POLICY['version'] else {}
        restored = row.get('recovered_metrics') or {}
        if native or restored:
            usage.append({**native,
                          'adr': restored.get('adr') or native.get('adr'),
                          'kd': restored.get('kd') or native.get('kd')})
    start = _weapon_start_stats(usage)
    actual_known = sum(row.get('known_deaths') or 0 for row in usage)
    actual_eligible = sum(row.get('eligible_deaths') or 0 for row in usage)
    actual_non_firearm = sum(row.get('non_firearm_deaths') or 0 for row in usage)
    by_weapon = [n for row in current if valid_number(n := (row.get('kd') or {}).get('deaths_by_weapon'), integer=True)]
    start['kd']['deaths_by_weapon'] = sum(by_weapon) if by_weapon else None
    old_scope = _weapon_start_stats(historical)

    shots = hits = matched_shots = matched_hits = matching_matches = 0
    for version, row in samples:
        acc = row.get('accuracy') or {}
        h, n = acc.get('numerator'), acc.get('denominator')
        if not valid_number(h, integer=True) or not valid_number(n, integer=True) or h > n:
            continue
        hits += h
        shots += n

    for version, row in samples:
        restored = (row.get('recovered_metrics') or {}).get('accuracy')
        acc = restored or (row.get('accuracy') if version == POLICY['version'] and row.get('matching_reliable') is True else None)
        if not acc:
            continue
        h, n = acc.get('numerator'), acc.get('denominator')
        if valid_number(h, integer=True) and valid_number(n, integer=True) and 0 < n and h <= n:
            matching_matches += 1
            matched_hits += h
            matched_shots += n
    accuracy = round(matched_hits / matched_shots, 4) if matched_shots >= MIN_SHOTS_FOR_ACCURACY else None

    times = [(row.get('recovered_metrics') or {}).get('ttk_ms')
             or (row.get('ttk_ms') if version == POLICY['version'] else None) or {}
             for version, row in samples]
    timed = [t for t in times if valid_number(t.get('sum_ms')) and valid_number(t.get('samples'), integer=True)
             and t['samples'] > 0]
    samples_ms = sum(t['samples'] for t in timed)
    sum_ms = sum(t['sum_ms'] for t in timed)
    ttk = round(sum_ms / samples_ms, 1) if samples_ms >= MIN_KILLS_FOR_TTK else None
    excluded = Counter()
    for t in times:
        excluded.update(t.get('excluded') or {})

    metrics = {'kd': start['kd']['value'], 'adr': start['adr']['value'], 'headshot_rate': head_rate,
               'accuracy': accuracy, 'ttk_ms': ttk}
    return {
        **fields, 'kills': kills, 'total_damage': total_damage, 'headshot_kills': headshots if head_rows else None,
        'shots': shots, 'hits': hits,
        'headshot_rate': {'numerator': headshots, 'denominator': head_kills, 'value': head_rate},
        'accuracy': {'numerator': matched_hits, 'denominator': matched_shots, 'value': accuracy},
        'adr': start['adr'], 'kd': start['kd'],
        'ttk_ms': {'mean': ttk, 'sum_ms': sum_ms, 'samples': samples_ms, 'window_ms': TTK_SIGHT_WINDOW_MS,
                   'sighted': sum(t.get('sighted') or 0 for t in times), 'excluded': dict(excluded),
                   'status': 'available' if ttk is not None else 'low_sample'},
        'coverage': {'weapon_matches': len(rows), 'current_matches': len(current),
                     'kd_matches': start['kd_matches'], 'adr_matches': start['adr_matches'],
                     'matching_matches': matching_matches, 'historical_matches': len(rows) - len(current),
                     'known_deaths': actual_known, 'eligible_deaths': actual_eligible,
                     'non_firearm_deaths': actual_non_firearm},
        'historical_v7': old_scope if old_scope['adr_matches'] or old_scope['kd_matches'] else None,
        'tones': {key: None if key in ('kd', 'adr') else tone(fields['class'], key, v) for key, v in metrics.items()},
        'status': 'available' if kills >= MIN_KILLS_FOR_RANK else 'low_sample',
    }


def player_weapons(entries, limit=None, *, weapon=None):
    """Aggregate all observed firearms before applying display thresholds."""
    from .weapons import (MIN_KILLS_FOR_HEADSHOT, MIN_KILLS_FOR_RANK, MIN_KILLS_FOR_TTK,
                          MIN_SHOTS_FOR_ACCURACY, POLICY, TOP_LIMIT, ranked_weapons)
    limit = TOP_LIMIT if limit is None else limit
    by_weapon, versions = {}, Counter()
    matches = missing = known_inventory = equipment_rounds = 0
    for entry in entries:
        feature = entry.get('features') or {}
        rows = feature.get('weapons')
        if not isinstance(rows, list):
            missing += 1
            continue
        matches += 1
        version = feature.get('weapon_policy_version') or 'unknown'
        versions[version] += 1
        coverage = feature.get('weapon_coverage') or {}
        if version == POLICY['version'] and valid_number(coverage.get('known_inventory_rounds')) and valid_number(coverage.get('rounds')):
            known_inventory += coverage['known_inventory_rounds']
            equipment_rounds += coverage['rounds']
        for row in rows:
            if weapon is None or row['key'] == weapon:
                by_weapon.setdefault(row['key'], []).append((version, row))
    weapons = ranked_weapons([_weapon_summary(rows) for rows in by_weapon.values()])
    if weapon is None:
        weapons = [row for row in weapons if row['kills'] >= MIN_KILLS_FOR_RANK][:limit]
    display_rule = (f'取累计至少 {MIN_KILLS_FOR_RANK} 杀的前 {limit} 把。' if weapon is None
                    else '指定枪械保留低击杀样本。')
    return {'rule': display_rule + POLICY['definitions']['kd'], 'policy': POLICY,
            'matches': matches, 'missing_matches': missing, 'versions': dict(versions),
            'inventory_coverage': {'known_rounds': known_inventory, 'rounds': equipment_rounds},
            'rule_limits': {'min_kills': MIN_KILLS_FOR_RANK, 'min_shots': MIN_SHOTS_FOR_ACCURACY,
                            'min_kills_headshot': MIN_KILLS_FOR_HEADSHOT, 'min_kills_ttk': MIN_KILLS_FOR_TTK},
            'limit': limit, 'weapons': weapons}
