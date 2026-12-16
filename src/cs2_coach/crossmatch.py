"""每打满 10 局自动生成一次的跨场问题汇总（纯本地组装输入 + 一次 AI 调用）。

- 窗口＝分段战绩里刚打满的那个完整块（不是滚动窗口），成员就是那 10 场比赛。
- 不开放手动生成：只在比赛完成、且某个身份刚补齐第 10 场的块时由 worker 生成。
- 输入先落盘再请求；失败最多三次；结果未知不重发；失败达上限后同一窗口不再自动重试。
- 只引用给定证据编号，正文不出现内部字段名，证据不足时省略判断，不作因果结论。
"""

import hashlib
import json
import re
import math
from pathlib import Path
from statistics import median
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .blocks import BLOCK_SIZE
from .coach import Observation, ReportQualityError, _decode_report, _request_deepseek
from .analysis_prompts import CROSS_MATCH_PROMPT as SYSTEM_PROMPT
from .report_schema import generation_schema
from .analysis_review import CROSS_INPUT_VERSION, QUALITY_VERSION, report_quality_issues, claim_issues, model_input
from .splits import POLICY as SPLIT_POLICY
from .scores import player_totals, rating_version, valid_number
from .coordination import POLICY as COORDINATION_POLICY, SIDECAR as COORDINATION_FILE
from .recovered_metrics import load_recovery, recovered_players, use_player_rating

PROMPT_VERSION = 'crossmatch-1.7.0'
# Keep automatic windows and their attempt journals stable across prompt edits.
WINDOW_VERSION = 'crossmatch-1.5.0'
INPUT_VERSION = CROSS_INPUT_VERSION

POLICY = {
    'version': 'crossmatch_v4',
    'window': '分段战绩里刚打满 10 局的完整块；成员固定为这 10 场，不是一直往前滑的最近 10 场。',
    'scope': '只合并已解析完成、且该玩家上场的比赛；成员与顺序随输入保存。',
    'limits': '稳定优势、反复问题、改善、退步、不确定变化各最多3项，下一阶段行动0至3项；'
              '证据不足时可留空；不作因果结论；'
              '正文只写中文说法与场次序号，不得出现内部字段名或证据编号。',
    'inputs': '每场单场指标、这 10 场合计、前后五场按分子分母汇总、CT / T 与手枪局数据、与队友的可观测配合合计；'
              '不发送已有单场报告标题，避免把旧分析循环引用成新证据。',
    'definitions': {'scoreboard': '击杀、死亡、助攻、K/D 和个人爆头率按整场计分。ADR 包含已核验的结算后有效敌伤。',
                    'rating': '本地估计。CS2 新版按单图表现拟合，结合多杀回合和可核实的首杀净值、残局胜利、被补枪次数。仅存活时，评分 KAST 只计胜局，独立 KAST 仍计失利存活。',
                    'rws': '胜方按有效敌伤分配 100 分。爆炸或拆包获胜时目标玩家先得 30 分。败方 0 分，按全部参赛回合平均。',
                    'contributions': '交战期内按击杀数分组的回合数、按1对几分组的残局、闪光助攻、本人补枪击杀次数、本人拿首杀的回合和本方输赢。补枪数不代表机会数。',
                    'opening_kills': '交战期首杀击杀次数，首杀同一记录时刻无法区分时不计；不是首杀参与次数。',
                    'survival_rate': '回合结束时存活回合/可重建回合；不是残局存活率。',
                    'opening_duel_win_rate': '首杀击杀/(首杀击杀+首死)；不是参与率，样本少时只陈述次数。',
                    'traded_death_rate': '可唯一归属的被补枪次数/该口径下可判定的敌杀死亡次数；这是团队交换结果，不能归咎于个人或队友。',
                    'kast': '有击杀、助攻、存活或死亡被补枪的回合/能判定该项的回合；表示回合参与，不说明作用大小。',
                    'sniper': 'AWP/SSG08的击杀、首杀、命中开火/全部狙击开火及使用回合；不是架点质量。'},
}

METRIC_LABELS = {'traded_death_rate': '死亡后被队友补枪比例',
                 'opening_duel_win_rate': '首杀对枪胜率',
                 'survival_rate': '回合结束时存活率',
                 'kast': '有贡献或存活的回合比例',
                 'sniper': '本场狙击枪使用与效果',
                 'utility': '道具使用与效果'}

PHASE_METRICS = ('traded_death_rate', 'opening_duel_win_rate', 'survival_rate', 'kast')
DIRECTIONAL_PHASE_METRICS = {'traded_death_rate', 'opening_duel_win_rate', 'kast'}
PHASE_REFS = ('cross_phase_early', 'cross_phase_late')


def labelled_metrics(features):
    result = {}
    for key, label in METRIC_LABELS.items():
        value = (features or {}).get(key)
        result[key] = ({'label': label, 'definition': POLICY['definitions'].get(key), **value}
                       if isinstance(value, dict) else None)
    return result

FORBIDDEN_TOKENS = ('metric_', 'coord_mate_', 'round_', 'playstyle_', 'cross_', 'splits', 'local_rating')


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)


class CrossFinding(Observation):
    direction: Literal["improved", "declined", "uncertain"] | None = None
    metric: Literal["traded_death_rate", "opening_duel_win_rate", "survival_rate", "kast"] | None = None
    title: str = Field(min_length=1, max_length=40)
    detail: str = Field(min_length=1, max_length=500)
    evidence_ids: list[str] = Field(min_length=1, max_length=2)


class CrossReport(StrictModel):
    summary: str = Field(min_length=1, max_length=400)
    repeated: list[CrossFinding] = Field(max_length=3)
    improved: list[CrossFinding] = Field(max_length=3)
    stable_strengths: list[CrossFinding] = Field(default_factory=list, max_length=3)
    declined: list[CrossFinding] = Field(default_factory=list, max_length=3)
    changes: list[CrossFinding] = Field(default_factory=list, max_length=3)
    next_window: list[CrossFinding] = Field(max_length=3)
    limitations: list[str] = Field(max_length=4)


def window_id(identity, match_ids, prompt_version=WINDOW_VERSION):
    """窗口指纹由身份、有序成员与窗口版本组成。显式修复可传独立版本。"""
    payload = '|'.join([identity, prompt_version, *[str(value) for value in match_ids]])
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()[:16]


def result_path(data, identity, window):
    return Path(data) / 'reports' / identity / 'cross' / window / 'result.json'


def freeze_snapshot(service, identity, block, pairs):
    """新报告固定本次读到的成员与统计。历史冻结块只在分段战绩中展示。"""
    return {**block, 'identity': identity}


def rows_of(pairs):
    """blocks.collect_pairs 返回 (比赛, 行) 对；跨场输入只用行里的统计与来源路径。"""
    return [row for _, row in pairs]


def summarize_splits(rows):
    """这 10 场里各场的数据按分组相加，规则同 splits.py（只加有数据的组，缺的不当 0）。"""
    totals = {}
    for entry in rows:
        splits = (entry.get('features') or {}).get('splits') or {}
        if (splits.get('policy') or {}).get('version') != SPLIT_POLICY['version']:
            continue
        for name, bucket in (splits.get('buckets') or {}).items():
            fields = ('rounds', 'wins', 'kills', 'deaths', 'assists', 'live_damage', 'opening_kills')
            if (bucket.get('status') != 'available' or not all(valid_number(bucket.get(key), key != 'live_damage') for key in fields)
                    or not bucket['rounds'] or bucket['wins'] > bucket['rounds']):
                continue
            acc = totals.setdefault(name, dict.fromkeys((*fields, 'matches_covered'), 0))
            for key in fields:
                acc[key] += bucket[key]
            acc['matches_covered'] += 1
    output = {}
    for name, acc in totals.items():
        rounds = acc['rounds']
        output[name] = {**acc,
                        'adr': round(acc['live_damage'] / rounds, 2) if rounds else None,
                        'kd': round(acc['kills'] / acc['deaths'], 2) if acc['deaths'] else None,
                        'win_rate': round(acc['wins'] / rounds, 4) if rounds else None,
                        'opening_per_round': round(acc['opening_kills'] / rounds, 4) if rounds else None}
    return output


def summarize_coordination(service, rows, steamid, names):
    """窗口内与每名队友的可观测配合合计（读取各场配合侧车，读不到就跳过）。"""
    from . import identities
    aliases = identities.load(service.data)
    from .coordination import preferred_pair_version
    pairs = {}
    for entry in rows:
        path = Path(entry['parsed']) / COORDINATION_FILE
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if data.get('source_demo_sha256') != entry['match_id'] or data.get('parsed_run') != path.parent.name:
            continue
        player = (data.get('players') or {}).get(entry.get('account_steamid') or steamid)
        if not player:
            continue
        by_identity = {}
        for account, pair in (player.get('pairs') or {}).items():
            mate = identities.canonical(aliases, account)
            if mate != steamid:
                by_identity.setdefault(mate, []).append(pair)
        version = (data.get('policy') or {}).get('version')
        for mate, samples in by_identity.items():
            if len(samples) == 1:
                pairs.setdefault(mate, {}).setdefault(version, []).append((entry['match_id'], samples[0]))
    totals = {}
    for mate, groups in pairs.items():
        version = preferred_pair_version(groups)
        if version is None:
            continue
        for match_id, pair in groups[version]:
            acc = totals.setdefault(mate, {'policy_version': version, 'matches_covered': len(groups[version]),
                                           'match_ids': [],
                                           'trade_given_success': 0, 'trade_given_chances': 0,
                                           'trade_taken_success': 0, 'trade_taken_chances': 0,
                                           'flash_assists_given': 0, 'follow_up_kills': 0,
                                           'two_v_n_entries': 0, 'two_v_n_wins': 0,
                                           'focus_fire': 0, 'retaliations': 0, 'same_tier': [],
                                           'two_v_n_sampled_rounds': 0})
            acc['match_ids'].append(match_id)
            trade = pair.get('trade') or {}
            given, taken = trade.get('mate_died_i_traded') or {}, trade.get('i_died_mate_traded') or {}
            flash = pair.get('flash') or {}
            two = pair.get('two_v_n') or {}
            space = pair.get('space') or {}
            economy = pair.get('economy') or {}
            acc['trade_given_chances'] += given.get('opportunities') or 0
            acc['trade_given_success'] += given.get('successes') or 0
            acc['trade_taken_chances'] += taken.get('opportunities') or 0
            acc['trade_taken_success'] += taken.get('successes') or 0
            acc['flash_assists_given'] += flash.get('i_flashed_for_mate_kill') or 0
            acc['follow_up_kills'] += flash.get('follow_up_kills_after_mate_flash') or 0
            if two.get('entries') is not None and two.get('wins') is not None and two.get('sampled_rounds'):
                acc['two_v_n_entries'] += two['entries']
                acc['two_v_n_wins'] += two['wins']
                acc['two_v_n_sampled_rounds'] += two['sampled_rounds']
            acc['focus_fire'] += space.get('focus_fire_events') or 0
            acc['retaliations'] += space.get('mate_retaliations') or 0
            n, d = economy.get('same_tier_rounds'), economy.get('sampled_rounds')
            if valid_number(n, True) and valid_number(d, True) and 0 <= n <= d and d > 0:
                acc['same_tier'].append((n, d))
    output = {}
    for mate, acc in totals.items():
        shares = acc.pop('same_tier')
        if not acc['two_v_n_sampled_rounds']:
            acc['two_v_n_entries'] = acc['two_v_n_wins'] = None
        output[mate] = {**acc, 'mate_steamid': mate, 'name': names.get(mate) or '同队队友',
                        'same_tier_rounds': sum(n for n, _ in shares),
                        'same_tier_share': round(sum(n for n, _ in shares)
                                                 / sum(rounds for _, rounds in shares), 4) if shares else None,
                        'same_tier_sampled_rounds': sum(rounds for _, rounds in shares),
                        'trade_given_rate': round(acc['trade_given_success'] / acc['trade_given_chances'], 4)
                        if acc['trade_given_chances'] else None}
    return output


def adr_distribution(matches):
    """Show the player's own typical game and spread, separately from pooled ADR."""
    values = [m['adr'] for m in matches if valid_number(m['adr'])]
    return {'definition': '本人各场 ADR 的中位数与范围，每场等权', 'sample_matches': len(values),
            'median': median(values) if values else None,
            'min': min(values, default=None), 'max': max(values, default=None)}


def game_contributions(stats, features):
    context = features.get('personal_round_context') or {}
    openings = [e for e in context.get('events') or [] if e.get('kind') == 'opening_kill']
    numbers = {e.get('round') for e in openings}
    verified = (isinstance(context.get('events'), list)
                and len(numbers) == len(openings) == stats.get('opening_kills')
                and all(type(n) is int and n > 0 for n in numbers))
    return {'multikill_rounds': features.get('multikill_rounds'),
            'clutches_by_size': features.get('clutches_by_size'),
            'flash_assists': stats.get('live_flash_assists'),
            'trade_kills': (features.get('trade_kill_rate') or {}).get('numerator'),
            'opening_rounds': [{'round': e['round'], 'won': e.get('round_won')} for e in openings]
                              if verified else None}


def build_input(rows, block, names=None, *, data=None):
    """rows 与 block 都来自同一个身份；rows 为该身份的逐场记录（含 stats/features/match/outcome）。"""
    names = names or {}
    from .recovered_metrics import use_features
    by_id = {entry.get('match_id'): entry for entry in rows}
    recovery = load_recovery(data) if data is not None else {}
    members = []
    for mid in block['match_ids']:
        entry = by_id.get(mid)
        if entry is None:
            continue
        if recovery:
            supplement = recovered_players(recovery, mid, entry['parsed']).get(entry['account_steamid'])
            if supplement:
                entry = {**entry, 'stats': use_player_rating(entry['stats'], supplement),
                         'features': use_features(entry['features'], supplement)}
        members.append(entry)
    by_id = {entry['match_id']: entry for entry in members}
    detail = {row['match_id']: row for row in block.get('detail') or []}
    evidence = {}
    matches = []
    for order, match_id in enumerate(block['match_ids'], start=1):
        entry = by_id.get(match_id)
        if entry is None:
            continue  # Keep the original order number even when an older row is missing.
        stats = entry.get('stats') or {}
        features = entry.get('features') or {}
        row = {'order': order, 'match_id': entry['match_id'],
               'account_steamid': entry.get('account_steamid'),
               'map': (entry.get('match') or {}).get('map_name'),
               'outcome': entry.get('outcome'),
               'rating': (stats.get('local_rating') or {}).get('value'),
               'rating_version': rating_version(stats),
               'rws': (stats.get('rws') or {}).get('value'),
               'rws_version': (stats.get('rws') or {}).get('version') or 'legacy_unspecified',
               'adr': stats.get('adr'),
               'kd': round(stats['k'] / stats['d'], 2) if valid_number(stats.get('k'), True)
                     and valid_number(stats.get('d'), True) and stats['d'] else None,
               'kills': stats.get('k'), 'deaths': stats.get('d'), 'assists': stats.get('a'),
               'opening_kills': stats.get('opening_kills'), 'opening_deaths': stats.get('opening_deaths'),
               'rounds': stats.get('rounds_played'),
               'contributions': game_contributions(stats, features),
               'metrics': labelled_metrics(features),
               'mvp': (detail.get(entry['match_id']) or {}).get('mvp'),
               'slump': (detail.get(entry['match_id']) or {}).get('slump')}
        matches.append(row)
        evidence[f'cross_match_{order}'] = {
            'label': f'第 {order} 场比赛', 'unit': 'group', 'kind': 'cross_match',
            'data': row, 'scope': '这 10 场里的一场'}
    honors = {key: sum(m[key] for m in matches) if matches and all(type(m[key]) is bool for m in matches) else None
              for key in ('mvp', 'slump')}
    window = {'identity': block.get('identity'), 'block_index': block.get('index'),
              'snapshot_source': '本次输入的逐场记录', 'matches': len(block.get('match_ids') or members), 'rows': len(members),
              'match_ids': [entry['match_id'] for entry in members],
              'period': block.get('period'), 'frozen_at': block.get('frozen_at'), 'stats_version': block.get('stats_version'),
              'honors': honors}
    ai_totals = {key: value for key, value in player_totals(members).items()
                 if key not in ('clutch_rate', 'clutches', 'tones', 'tone_rules', 'tone_basis', 'tone_inputs')}
    evidence['cross_window'] = {'label': '这 10 场合计', 'unit': 'group', 'kind': 'cross_window',
                                'data': {'matches': len(members), 'totals': ai_totals,
                                         'adr_distribution': adr_distribution(matches),
                                         'honors': honors},
                                'scope': '本次输入逐场记录的合计，与历史冻结战绩可能有差异'}
    chronological = (block.get('period') or {}).get('ordered_phases') is True
    for key, label, orders in (('early', '前五场', range(1, 6)), ('late', '后五场', range(6, 11))):
        evidence[f'cross_phase_{key}'] = {
            'label': label, 'unit': 'group', 'kind': 'cross_phase',
            'data': phase_summary([m for m in matches if m['order'] in orders], chronological),
            'scope': '固定前五场/后五场，缺数据不补零；不代表训练效果'}
    splits = summarize_splits(members)
    evidence['cross_window']['data']['split_coverage'] = {
        'policy_version': SPLIT_POLICY['version'], 'available_buckets': len(splits),
        'limitation': '仅使用有兼容交战期记录的分项，缺数据不参与汇总',
    }
    if splits:
        evidence['cross_splits'] = {'label': '这 10 场的 CT / T 与手枪局合计', 'unit': 'group', 'kind': 'splits',
                                   'data': splits, 'scope': '仅汇总有正式交战分项证据的场次，样本小'}
    return {'input_version': INPUT_VERSION, 'quality_version': QUALITY_VERSION,
            'target_name': names.get(block.get('identity')),
            'policy': POLICY, 'window': window, 'matches': matches,
            'totals': ai_totals, 'splits': splits, 'evidence': evidence,
            'allowed_evidence_ids': sorted(key for key in evidence if key != 'cross_splits'), 'names': names}


def phase_summary(matches, chronological):
    """Pooled ratios preserve opportunities; never average percentages or fill nulls."""
    metrics = {}
    for key in PHASE_METRICS:
        samples = [(m, m['metrics'].get(key)) for m in matches]
        samples = [(m, v) for m, v in samples if isinstance(v, dict) and valid_number(v.get('value'))
                   and valid_number(v.get('numerator'), True) and valid_number(v.get('denominator'), True)
                   and 0 <= v['numerator'] <= v['denominator'] and v['denominator'] > 0
                   and math.isclose(v['value'], v['numerator'] / v['denominator'], abs_tol=0.0001)]
        versions = sorted({v.get('version') or 'legacy_unspecified' for _, v in samples})
        mixed_versions = len(versions) > 1
        if mixed_versions:
            samples = []
        numerator = sum(v['numerator'] for _, v in samples)
        denominator = sum(v['denominator'] for _, v in samples)
        metrics[key] = {'label': METRIC_LABELS[key], 'definition': POLICY['definitions'][key],
                        'numerator': None if mixed_versions else numerator, 'denominator': None if mixed_versions else denominator,
                        'value': numerator / denominator if denominator else None,
                        'versions': versions, 'sample_matches': len(samples), 'orders': [m['order'] for m, _ in samples]}
    return {'match_ids': [m['match_id'] for m in matches], 'orders': [m['order'] for m in matches],
            'matches': len(matches), 'chronological': chronological,
            'maps': [m['map'] for m in matches], 'metrics': metrics,
            'limitation': '仅当前五场的最晚可能时间早于后五场的最早可能时间时才可判断方向；两阶段每项至少各3场有样本，仍需检查地图、装备和机会是否可比。'}


def public_phase_claim(claim, evidence):
    if not isinstance(claim, dict):
        return None
    ref = claim.get('evidence_id')
    if not isinstance(claim.get('path'), str):
        return None
    path = claim['path'].split('.')
    if ref not in PHASE_REFS or len(path) != 4 or path[:2] != ['data', 'metrics']:
        return None
    metric, field = path[2:]
    if metric not in PHASE_METRICS or field not in ('value', 'numerator', 'denominator', 'sample_matches'):
        return None
    saved = (evidence.get(ref) or {}).get('data', {}).get('metrics', {}).get(metric) or {}
    actual = saved.get(field)
    if not valid_number(actual) or not valid_number(claim.get('value')) or actual != claim['value']:
        return None
    value = saved.get('value')
    if not valid_number(value) or value > 1:
        return None
    phase = '前五场' if ref == PHASE_REFS[0] else '后五场'
    return f'{phase} · {METRIC_LABELS[metric]} {value:.1%}'


def phase_orders(evidence):
    """Public links include exactly the saved inputs to each pooled ratio."""
    return {ref: {key: metric['orders'] for key, metric in
                  ((evidence.get(ref) or {}).get('data', {}).get('metrics') or {}).items()
                  if key in PHASE_METRICS and isinstance(metric, dict) and isinstance(metric.get('orders'), list)}
            for ref in PHASE_REFS}


def finding_evidence(item, evidence, phases):
    """The profile preview and standalone page use the same archived evidence."""
    refs = [ref for ref in item.get('evidence_ids') or [] if ref in evidence]
    orders = set()
    for ref in refs:
        match = re.fullmatch(r'cross_(?:match|previous)_(\d+)', ref)
        if match:
            orders.add(int(match[1]))
        elif ref in phases:
            orders.update(order for order in phases[ref].get(item.get('metric'), []) if type(order) is int)
    facts = []
    for claim in item.get('claims') or []:
        if isinstance(claim, dict) and claim.get('evidence_id') in refs:
            fact = public_phase_claim(claim, evidence)
            if fact:
                metric = claim['path'].split('.')[2]
                if fact not in facts:
                    facts.append(fact)
                orders.update(n for n in phases[claim['evidence_id']].get(metric, []) if type(n) is int)
    return {'orders': sorted(n for n in orders if 1 <= n <= BLOCK_SIZE), 'facts': facts}


def attach_coordination(payload, coordination):
    evidence = payload['evidence']
    summaries = coordination or {}
    for index, summary in enumerate(summaries.values(), start=1):
        ref = f'cross_mate_{index}'
        payload['evidence'][ref] = {'label': f'与队友 {summary.get("name")} 的配合合计',
                                    'unit': 'group', 'kind': 'coord', 'data': summary,
                                    'scope': '这 10 场里可观测配合的合计；不代表默契或分工'}
    evidence['cross_window']['data']['coordination_coverage'] = {
        'covered_matches': len({mid for summary in summaries.values() for mid in summary.get('match_ids') or []}),
        'covered_teammates': len(summaries),
        'limitation': '只使用来源匹配且可按同一口径比较的场次，缺数据不可解释成没有配合',
    }
    payload['allowed_evidence_ids'] = sorted(key for key in evidence if key != 'cross_splits')
    return payload


def validate_report(value, evidence, *, quality=False):
    report = CrossReport.model_validate(value)
    for finding in [*report.repeated, *report.improved, *report.next_window, *report.stable_strengths, *report.declined, *report.changes]:
        if any(ref not in evidence or ref == 'cross_splits' for ref in finding.evidence_ids):
            raise ValueError('跨场汇总引用了不可展示或不存在的数据证据')
        text = ' '.join(str(v) for k, v in finding.model_dump().items() if k not in ('evidence_ids', 'id', 'claims', 'metric', 'direction') and v is not None)
        leaked = [token for token in FORBIDDEN_TOKENS if token in text]
        if leaked:
            raise ValueError('跨场汇总正文里出现了内部字段名：' + '、'.join(leaked[:3]))
        if quality != QUALITY_VERSION and '残局' in text:
            raise ValueError('当前跨场输入没有分级残局证据，不得用全场存活率代替')
    for item in [report.summary, *report.limitations]:
        leaked = [token for token in FORBIDDEN_TOKENS if token in item]
        if leaked:
            raise ValueError('跨场汇总正文里出现了内部字段名：' + '、'.join(leaked[:3]))
    for finding in report.repeated:
        matches = {(evidence[ref].get('data') or {}).get('match_id') for ref in finding.evidence_ids}
        matches.discard(None)
        if len(matches) < 2:
            raise ValueError('反复问题至少需要两场不同比赛的同类证据；不足时 repeated 留空')
    for finding in [*report.improved, *report.declined,
                    *(item for item in report.changes if item.direction != "uncertain")]:
        refs = set(finding.evidence_ids)
        if refs == set(PHASE_REFS):
            phases = [evidence[ref]['data'] for ref in PHASE_REFS]
            if not all(p.get('chronological') for p in phases):
                raise ValueError('比赛时间缺失或阶段时间范围重叠，无法确认变化方向')
            common = [key for key in phases[0]['metrics'] if all(
                (p['metrics'].get(key) or {}).get('sample_matches', 0) >= 3 for p in phases)]
            if not common:
                raise ValueError('改善项的前后阶段缺少各至少三场的有效指标样本')
            continue
        matches = {(evidence[ref].get('data') or {}).get('match_id') for ref in refs}
        matches.discard(None)
        if len(matches) < 2:
            raise ValueError('已改善项必须引用前后两场不同比赛的数据；不足时 improved 留空')
        if quality:
            raise ReportQualityError('新报告的改善项应比较前后五场汇总；仅两场波动不足以证明改善')
    if quality == QUALITY_VERSION:
        issues = cross_contract_issues(report, evidence)
        if issues:
            raise ReportQualityError('；'.join(issues[:2]))
    if quality and (issues := report_quality_issues(report.model_dump(), evidence)):
        raise ReportQualityError('；'.join(issues[:2]))
    return report.model_dump()



def cross_contract_issues(report, evidence):
    issues = []
    seen_ids, seen_details, seen_changes = set(), set(), set()
    for section in ("repeated", "improved", "stable_strengths", "declined", "changes", "next_window"):
        for item in getattr(report, section):
            for field in ("id", "observation", "interpretation", "applicability", "priority_reason"):
                if not getattr(item, field):
                    issues.append(f"十局发现缺少 {field}")
            if item.id in seen_ids:
                issues.append("十局发现 id 必须全报告唯一")
            seen_ids.add(item.id)
            detail = ''.join(c for c in ' '.join(str(getattr(item, key) or '') for key in
                             ('detail', 'observation', 'interpretation', 'applicability', 'priority_reason')).casefold() if c.isalnum())
            if detail in seen_details:
                issues.append("十局章节重复同一内容，请合并发现")
            seen_details.add(detail)
            issues.extend(claim_issues(item.model_dump(), evidence))
            if section in ("repeated", "stable_strengths"):
                matches = {(evidence[ref].get('data') or {}).get('match_id') for ref in item.evidence_ids}
                matches.discard(None)
                if len(matches) < 2:
                    issues.append("稳定优势或反复问题必须有至少两场不同比赛的直接证据")
            if section in ("improved", "declined", "changes"):
                signature = (item.metric, item.direction, tuple(sorted(item.evidence_ids)))
                if item.metric and signature in seen_changes:
                    issues.append("同一指标、方向和阶段证据的变化不得在多个章节重复")
                seen_changes.add(signature)
                wanted = {"improved": "improved", "declined": "declined"}.get(section)
                if item.direction is None or wanted and item.direction != wanted:
                    issues.append("变化方向必须与所属章节一致，无法确定时用 changes 的 uncertain")
                if item.direction in ("improved", "declined"):
                    issue = phase_direction_issue(item, evidence)
                    if issue:
                        issues.append(issue)
    return issues


def phase_direction_issue(item, evidence):
    samples = [((evidence.get(ref, {}).get('data') or {}).get('metrics') or {}).get(item.metric) or {}
               for ref in PHASE_REFS]
    if not item.metric or not all(sample.get('sample_matches', 0) >= 3 for sample in samples):
        return "变化项必须指定实际比较的 metric，且该指标两阶段各至少三场有效样本"
    if item.metric not in DIRECTIONAL_PHASE_METRICS:
        return "该指标无法单凭增减判断改善或退步，请使用 uncertain"
    if samples[0].get('versions') != samples[1].get('versions'):
        return '两阶段指标口径不同，无法判断变化方向'
    early, late = (sample.get('value') for sample in samples)
    if not all(type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 1 for value in (early, late)):
        return "两阶段的指标缺少可信数值，请使用 uncertain"
    if early == late:
        return "两阶段的指标数值持平，请使用 uncertain"
    expected = "improved" if late > early else "declined"
    if item.direction != expected:
        return "变化方向与前后阶段的实际指标数值不一致"
    return None


def call_deepseek(config, payload, client=None):
    body = {"model": config["model"], "messages": [
        {"role": "system", "content": SYSTEM_PROMPT + "\nJSON Schema:\n"
         + json.dumps(generation_schema(CrossReport), ensure_ascii=False)},
        {"role": "user", "content": json.dumps(
            model_input({k: v for k, v in payload.items() if k not in ('matches', 'totals')}), ensure_ascii=False,
            separators=(",", ":"))}],
        "thinking": {"type": "enabled"}, "reasoning_effort": "high", "max_tokens": 12000,
        "response_format": {"type": "json_object"}, "stream": False}
    return _request_deepseek(config, body, payload, decode_report, client)


def decode_report(content, evidence, finish_reason="stop", *, quality=False):
    return _decode_report(content, evidence, finish_reason, quality, validate_report, "跨场汇总")


def run_report(destination, payload, metadata, config, caller, save, stop=None):
    """与单场报告同样的持久化与重试纪律：先落盘、未知不重发、最多三次。"""
    from .reporting import run_report as persisted_report
    metadata = {**metadata, "input_version": payload.get("input_version")}
    return persisted_report(destination, payload, metadata, config, caller, save, stop,
                            decoder=decode_report, prompt_version=PROMPT_VERSION, allow_manual=False)
