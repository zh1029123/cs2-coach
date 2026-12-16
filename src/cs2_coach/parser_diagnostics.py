"""Persist bounded compatibility decisions; missing evidence never means retrying blindly."""
from collections import Counter

VERSION = 'demo_compat_v2'


def compatibility_summary(events, snapshots=()):
    rules = Counter()
    for rows in (events or {}).values():
        for event in rows:
            proof = event.get('health_check') or {}
            if proof.get('prior_life') == 'inactive_original_pawn':
                rules['inactive_controller_takeover'] += 1
            if (event.get('assister_steamid') not in (None, '0')
                    and event.get('assister_steamid') == event.get('attacker_steamid')
                    and (event.get('bot_score_credit') or {}).get('assister') is True):
                rules['prior_life_assist'] += 1
            for role in ('user', 'attacker', 'assister'):
                if event.get(role + '_bot_entity'):
                    rules['anonymous_bot_actor'] += 1
    rules['controller_round_presence'] += sum(bool(row.get('controller_presence')) for row in snapshots)
    return {'version': VERSION, 'applied_rules': {key: value for key, value in rules.items() if value},
            'mode': 'evidence_verified', 'scoreboard_required': True, 'retry_without_new_evidence': False}


def failure_diagnostics(error, stage='unknown', events=None, snapshots=()):
    text = str(error)
    categories = [
        ('anonymous_bot_evidence', ('匿名 BOT',), '匿名BOT的实体或生命证据不完整，保留原件与失败记录，需要补充兼容规则。'),
        ('bot_takeover_evidence', ('BOT 接管', 'BOT 控制器'), 'BOT接管的生命或阵营证据不足，已停止计算，不猜血量。'),
        ('bot_score_evidence', ('BOT 个人计分',), 'BOT计分变化无法核实，保留记录，不用终场差值补分。'),
        ('missing_initial_health', ('初始血量',), '缺少受击前的可验证血量，保留事件，不假设满血。'),
        ('health_discontinuity', ('血量不连续',), '生命中的血量变化存在冲突，需要新的实体或生命证据。'),
        ('scoreboard_mismatch', ('终场', '计分板', '比分'), '统计未通过独立计分校验，停止后续AI分析。'),
        ('round_boundaries', ('回合', '比赛起止', '截断', '重开'), '回合边界或比赛完整性不足，保留原始文件等待核实。'),
    ]
    code, message = 'unclassified_parse_failure', '解析失败已保留记录；没有新增证据时不反复处理同一文件。'
    for candidate, fragments, explanation in categories:
        if any(fragment in text for fragment in fragments):
            code, message = candidate, explanation
            break
    return {**compatibility_summary(events, snapshots), 'code': code, 'stage': stage,
            'message': message, 'automatic_action': 'preserve_and_wait_for_new_evidence'}
