"""Local CS2 scorecard calibration. See docs/cs2-rating.md for the evaluation."""

import math

VERSION = 'cs2_scorecard_v1'
DEFINITION = ('按 CS2 公开单图评分拟合。击杀、死亡、有效敌伤和多杀只取交战期。'
              '评分 KAST 计击杀、助攻、被补枪或胜局存活，单纯失利存活只计入独立 KAST。'
              '首杀净值、赢下的残局及被补枪次数按证据覆盖选用，助攻不单独加减分。')
LIMITATIONS = ('本地估计，未重建逐次交战的装备差异和官方 Round Swing。'
               '职业赛样本与日常对局可能有差异，不能用作 HLTV 或平台官方分。')

# Independently fitted on the same maps. Each shorter model omits unavailable
# columns, rather than scoring an unknown opening or clutch as a failure.
COEFFICIENTS = {
    'full': (.631493, .351860, -.295231, .276168, .170048, .065807, .074183, .647851, .139669),
    'openings': (.594177, .359212, -.254083, .250389, .235885, .087674, .072796),
    'basic': (.579186, .373847, -.261269, .258075, .246731, .067684),
}
TERMS = ('kpr', 'dpr', 'adr_per_100', 'kast_fraction', 'multi_per_round', 'opening_net_per_round',
         'clutches_won_per_round', 'traded_deaths_per_round')
_LABELS = ('KPR', 'DPR', '(ADR/100)', '评分KAST比例', '多杀回合率', '每回合首杀净值',
           '每回合赢下残局数', '每回合被补枪次数')


def _formula(weights):
    terms = ''.join(f' {weight:+.6f}×{label}' for weight, label in zip(weights[1:], _LABELS))
    return f'Rating = max(0, {weights[0]:.6f}{terms})²'


FORMULAS = {key: _formula(weights) for key, weights in COEFFICIENTS.items()}


def _context(rows, feature, rounds):
    """Use the two situational counts only with a complete, consistent record."""
    facts = feature.get('kast_by_round') or []
    if ((feature.get('survival_rate') or {}).get('denominator') != len(rows)
            or any(type(f.get('traded')) is not bool for f in facts)):
        return None
    deaths = {r['round'] for r in rows if r['live_d']}
    traded = {f['round'] for f in facts if f['traded']}
    rate = feature.get('traded_death_rate') or {}
    if (not traded <= deaths or rate.get('ambiguous_deaths') or rate.get('status') == 'missing_trade_event_times'
            or rate.get('numerator') != len(traded)):
        return None
    attempts = (feature.get('evidence') or {}).get('clutches')
    clutch = feature.get('clutch_success_rate') or {}
    if not isinstance(attempts, list) or len(attempts) != clutch.get('denominator'):
        return None
    winners = {r['round']: r['winner'] for r in rounds}
    won = {r['round']: r['side'] == winners[r['round']] for r in rows}
    seen = set()
    for attempt in attempts:
        n = attempt.get('round')
        if (n not in won or n in seen or attempt.get('won') is not won[n]
                or attempt.get('steamid') != feature.get('steamid')):
            return None
        seen.add(n)
    wins = sum(won[n] for n in seen)
    return (wins, len(traded)) if wins == clutch.get('numerator') else None


def estimate(base, rows, feature, rounds):
    """Score verified personal rounds, retaining counts before normalization."""
    n = base['rounds']
    counts = {'multikill_rounds': sum(row['live_k'] >= 2 for row in rows)}
    terms = dict(kpr=base['kills'] / n, dpr=base['deaths'] / n, adr_per_100=base['live_damage'] / (100 * n),
                 kast_fraction=base['kast_numerator'] / n, multi_per_round=counts['multikill_rounds'] / n)
    profile = 'basic'
    if all(type(r.get('opening_kills')) is int and type(r.get('opening_deaths')) is int
           and 0 <= r['opening_kills'] <= r['live_k'] and 0 <= r['opening_deaths'] <= r['live_d']
           and r['opening_kills'] + r['opening_deaths'] <= 1 for r in rows):
        profile = 'openings'
        counts.update({key: sum(row[key] for row in rows) for key in ('opening_kills', 'opening_deaths')})
        terms['opening_net_per_round'] = (counts['opening_kills'] - counts['opening_deaths']) / n
        context = _context(rows, feature, rounds)
        if context is not None:
            profile = 'full'
            counts['clutches_won'], counts['traded_deaths'] = context
            terms['clutches_won_per_round'], terms['traded_deaths_per_round'] = (v / n for v in context)
    weights = COEFFICIENTS[profile]
    linear = weights[0] + math.sumprod(weights[1:], (terms[k] for k in TERMS if k in terms))
    components = {k: round(v, 4) for k, v in terms.items()}
    components.update(apr=round(base['assists'] / n, 4), adr=round(base['live_damage'] / n, 2),
                      kast_percent=round(100 * terms['kast_fraction'], 2), impact=None)
    return {'value': round(max(0., linear) ** 2, 3), 'status': 'available', 'formula': FORMULAS[profile],
            'inputs': {**base, **counts}, 'components': components, 'profile': profile}
