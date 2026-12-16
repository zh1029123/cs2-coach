"""Attach target-player playstyle evidence to either analysis provider's input."""
import json
from pathlib import Path

from .engagement_roles import SIDECAR as ENGAGEMENT_SIDECAR
from .spatial_roles import SIDECAR as SPATIAL_SIDECAR
from .analysis_review import representative_events

LABELS = {
    'front_attempts': '正面突破尝试率', 'opening_attempts_clean': '正面首杀尝试率',
    'opening_success_clean': '正面首杀成功率', 'trade_attempts': '补枪参与率',
    'lurk_time': 'T 方远离队友的时间占比', 'lurk_kills': 'T 方远离队友时的击杀占比',
}
LIMITS = '按伤害交换或致盲记录接战。队友直线距离按每秒位置估算，视野、意图和未命中的交火未知。'
# 证据读法：这几项是比例（乘 100），只有每回合投掷数是频率（不乘 100）。
UNITS = {'front_attempts': 'ratio', 'opening_attempts_clean': 'ratio', 'opening_success_clean': 'ratio',
         'trade_attempts': 'ratio', 'lurk_time': 'ratio', 'lurk_kills': 'ratio',
         'late_clutch': 'ratio', 'multikill_rate': 'ratio', 'throws_per_round': 'per_round'}
# 回合事件的种类，页面按它写一句中文，不显示内部字段名。
EVENT_KINDS = {'front_attempts': 'front_attempt', 'opening_attempts_clean': 'opening_attempt',
               'opening_success_clean': 'opening_success', 'trade_attempts': 'trade_attempt',
               'lurk_time': 'lurk_time', 'lurk_kills': 'lurk_kill'}


def attach_playstyle(parsed, source, feature, base, evidence):
    root = Path(parsed)
    context = {'version': 'playstyle_input_v2', 'scope': '仅目标玩家本场，非生涯位置判定',
               'limitations': LIMITS, 'coverage': {}, 'metrics': {}}
    for filename, keys in (
        (ENGAGEMENT_SIDECAR, ('front_attempts', 'opening_attempts_clean', 'opening_success_clean', 'trade_attempts')),
        (SPATIAL_SIDECAR, ('lurk_time', 'lurk_kills')),
    ):
        path = root / filename
        if not path.exists():
            context['coverage'][filename] = 'missing'
            continue
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            context['coverage'][filename] = 'unreadable'
            continue
        if (not source.get('source_demo_sha256') or data.get('source_demo_sha256') != source['source_demo_sha256']
                or data.get('parsed_run') != root.name):
            context['coverage'][filename] = 'source_mismatch'
            continue
        player = data.get('players', {}).get(base['steamid'])
        if player is None:
            context['coverage'][filename] = 'player_missing'
            continue
        context['coverage'][filename] = 'available'
        for key in keys:
            metric = player.get(key)
            if metric is None:
                continue
            ref = f'playstyle_{key}'
            provenance = {'file': filename, 'source_demo_sha256': data['source_demo_sha256'],
                          'parsed_run': data['parsed_run'], 'policy_version': data['policy']['version']}
            definition = data['policy']['definitions'][key]
            if isinstance(definition, str):
                definition = definition.replace('凶手', '击杀该队友的对手')
            evidence[ref] = {'label': LABELS[key],
                             'unit': UNITS[key],
                             **{k: metric.get(k) for k in ('numerator', 'denominator', 'value')},
                             'definition': definition,
                             'scope': data['policy'].get('scope', '正式回合内，正面接战仅下包前'),
                             'limitation': LIMITS, 'source': provenance}
            # One representative per round, including missed trading opportunities.
            # Full event/sample streams remain in the local sidecar, not in the prompt.
            refs = []
            for index, item in representative_events(metric.get('evidence', [])):
                n = item.get('round')
                case_ref = f'{ref}_event_{index}'
                row = dict(item)
                if 'contacts' in row:
                    row['contact_count'] = len(row['contacts'])
                    row['contacts'] = [{k: contact[k] for k in ('round', 'tick', 'event_index', 'advance') if k in contact}
                                       for contact in row['contacts'][:2]]
                evidence[case_ref] = {'label': LABELS[key], 'round': n, 'data': row,
                                      'unit': 'event', 'kind': EVENT_KINDS[key],
                                      'metric_evidence_id': ref, 'source': {**provenance, 'evidence_index': index}}
                refs.append(case_ref)
            context['metrics'][key] = {'evidence_id': ref, 'case_evidence_ids': refs,
                                        'case_selection': '每回合首条，按回合顺序均匀选取最多6回合，含首尾；保留原始索引，汇总使用全部有效样本'}

    def ratio(key, label, numerator, denominator, definition):
        value = numerator / denominator if numerator is not None and denominator else None
        ref = f'playstyle_{key}'
        evidence[ref] = {'label': label, 'numerator': numerator, 'denominator': denominator,
                         'value': value, 'unit': UNITS[key], 'definition': definition, 'scope': '仅本场已保存统计'}
        context['metrics'][key] = {'evidence_id': ref}

    rounds = (feature.get('survival_rate') or {}).get('denominator')
    ratio('late_clutch', '残局进入率', (feature.get('clutch_success_rate') or {}).get('denominator'), rounds,
          '进入1vN残局的回合数/有存活状态记录的正式回合数；不等于残局胜率或单纯存活率')
    multi = feature.get('multikill_rounds')
    ratio('multikill_rate', '多杀回合比例', sum(multi.get(str(n), 0) for n in range(2, 6)) if multi is not None else None,
          base.get('rounds_played'), '2至5杀回合数/本场比赛回合数；结合ADR与每回合击杀理解输出')
    utility = feature.get('utility') or {}
    throws = utility.get('throws')
    ratio('throws_per_round', '每回合道具投掷',
          sum(v for k, v in throws.items() if k != 'decoy') if throws is not None and utility.get('throws_status', 'available') == 'available' else None,
          base.get('rounds_played'), '非诱饵投掷次数/本场比赛回合数；频率不等于道具效果')
    feature['playstyle'] = context
