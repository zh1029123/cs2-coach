"""Explainable career playstyle estimates; no AI calls or fixed team assignments."""

ROLE_RULE = {
    'version': 'roster_career_roles_v6', 'min_matches': 3, 'min_rounds': 50,
    'entry_weights': {'opening_attempts_clean': .4, 'front_attempts': .4, 'opening_success_clean': .2},
    'entry_min_duels': 10,
    'passive_gates': '正面突破尝试、补枪参与、道具投掷都低于队内中位；远离队友的时间和残局进入率都高于中位；与突破互斥，不强行命中。',
    'spatial_min_kills': 3, 'spatial_min_eligible_kills': 10,
    'min_clutch_attempts': 10,
    'selection': '当前名单合并身份后比较：一般位置取有效玩家前1/3（向上取整）；狙击第一为主狙，第二为副狙。支援按三项队内百分位均值排名。并列同记，全员相同或全零不判。至少两人有效。',
    'scope': '当前名单内玩家的已保存生涯比赛、合并账号；各项只计有效样本，多个标签可共存。',
    'limitations': '本地打法推断，不是固定分工；自由人/老六依据每秒记录一次的位置估算；不推断指挥或固定守点。',
}
RIFLES = {'ak47', 'm4a1', 'm4a1_silencer', 'aug', 'sg556', 'famas', 'galilar'}


def career_roles(entries):
    samples = {}
    historical = {}

    def add(key, numerator, denominator, entry, valid_rounds, *, legacy=False):
        if numerator is None or denominator is None or denominator < 0 or (denominator == 0 and key != 'clutch_conversion'):
            return
        group = historical if legacy else samples
        row = group.setdefault(key, {'numerator': 0, 'denominator': 0, 'matches': 0,
                                       'rounds': 0, 'match_rounds': 0, 'unknown_coverage_matches': 0, 'match_ids': []})
        row['numerator'] += numerator
        row['denominator'] += denominator
        row['matches'] += 1
        row['match_rounds'] += entry['stats']['rounds_played']
        if valid_rounds is None:
            row['unknown_coverage_matches'] += 1
        else:
            row['rounds'] += valid_rounds
        if entry.get('match_id'):
            row['match_ids'].append(entry['match_id'])
        return row

    def covered_rounds(metric, played):
        numbers = metric.get('rounds')
        if isinstance(numbers, list) and all(type(n) is int and n > 0 for n in numbers):
            count = len(set(numbers))
            if 0 < count <= played and count <= metric.get('denominator', 0):
                return count
        return None

    for entry in entries:
        stats, f = entry.get('stats') or {}, entry.get('features') or {}
        rounds = stats.get('rounds_played') or 0
        if rounds <= 0:
            continue
        for key, metric in (f.get('engagement_roles') or {}).items():
            if key in ('front_attempts', 'opening_attempts_clean', 'opening_success_clean', 'trade_attempts') and metric.get('value') is not None:
                coverage = covered_rounds(metric, rounds)
                legacy = coverage is None or f.get('engagement_version') not in (None, 'engagement_roles_v2')
                sample = add(key, metric['numerator'], metric['denominator'], entry, coverage, legacy=legacy)
                if sample:
                    sample.setdefault('evidence_files', []).append({'match_id': entry.get('match_id'), 'file': 'engagement_roles_v1.json', 'metric': key})
        spatial = f.get('spatial_roles') or {}
        for key in ('lurk_time', 'lurk_kills', 'ambush_kills'):
            metric = spatial.get(key) or {}
            if metric.get('value') is not None:
                coverage = covered_rounds(metric, rounds)
                legacy = coverage is None or f.get('spatial_version') not in (None, 'spatial_roles_v2')
                sample = add(key, metric.get('numerator'), metric.get('denominator'), entry, coverage, legacy=legacy)
                if sample and entry.get('match_id'):
                    sample.setdefault('evidence_files', []).append({'match_id': entry['match_id'],
                        'file': 'spatial_roles_v2.json', 'metric': key})
        add('adr', stats.get('damage'), rounds, entry, rounds)
        add('kills_per_round', stats.get('k'), rounds, entry, rounds)
        multi = f.get('multikill_rounds')
        if multi is not None:
            add('multikill_rate', sum(multi.get(str(n), 0) for n in range(2, 6)), rounds, entry, rounds)
        clutch = f.get('clutch_success_rate') or {}
        survival = f.get('survival_rate') or {}
        rebuilt = survival.get('denominator')
        attempts, wins = clutch.get('denominator'), clutch.get('numerator')
        if (type(rebuilt) is int and 0 < rebuilt <= rounds and attempts is not None and wins is not None
                and 0 <= wins <= attempts <= rebuilt and (attempts == 0 or clutch.get('value') is not None)):
            add('late_clutch', attempts, rebuilt, entry, rebuilt)
            add('clutch_wins_per_round', wins, rebuilt, entry, rebuilt)
            add('clutch_conversion', wins, attempts, entry, rebuilt)
        sniper = f.get('sniper') or {}
        if sniper.get('status') in ('available', 'no_sniper_use', 'missing_weapon_fire_events'):
            add('sniper_share', sniper.get('kills'), (sniper.get('kill_share') or {}).get('denominator', stats.get('k')), entry, rounds)
        opening = f.get('opening_duel_win_rate') or {}
        add('opening_attempts', opening.get('denominator'), rounds, entry, rounds)
        trade = f.get('trade_kill_rate') or {}
        if trade.get('value') is not None:
            add('trade_share', trade.get('numerator'), trade.get('denominator'), entry, rounds)
        weapons = f.get('accuracy_by_weapon') or {}
        if weapons:
            add('rifle_share', sum(v.get('denominator') or 0 for k, v in weapons.items() if k in RIFLES),
                sum(v.get('denominator') or 0 for v in weapons.values()), entry, rounds)
        utility = f.get('utility') or {}
        add('flash_assists', stats.get('flash_assists'), rounds, entry, rounds)
        if utility:
            add('blinds', utility.get('enemy_blind_events'), rounds, entry, rounds)
            if utility.get('throws') is not None and utility.get('throws_status', 'available') == 'available':
                add('throws', sum(v for k, v in utility['throws'].items() if k != 'decoy'), rounds, entry, rounds)

    for key, row in historical.items():
        row['historical'] = True
        samples.setdefault(key, row)
    for row in [*samples.values(), *historical.values()]:
        row['value'] = row['numerator'] / row['denominator'] if row['denominator'] else None
        if row['unknown_coverage_matches']:
            row['rounds'] = None
        row['eligible'] = (row['value'] is not None and not row.get('historical') and row['matches'] >= ROLE_RULE['min_matches'] and row['rounds'] is not None
                           and row['rounds'] >= ROLE_RULE['min_rounds'])
    return {'status': 'insufficient', 'labels': [], 'samples': samples, 'historical_samples': historical, 'rule': ROLE_RULE}


def assign_roster_roles(players, roster_ids):
    """Rank already merged career samples only against current roster identities."""
    from math import ceil, isclose
    from statistics import median

    cohort = [p for p in players if p['steamid'] in roster_ids]
    for p in players:
        p['roles'].update(labels=[], comparisons={}, cohort=[q['steamid'] for q in cohort], status='insufficient')

    def rank(values):
        if len(values) < 2:
            return {}
        lo, hi = min(values.values()), max(values.values())
        return {sid: {'rank': 1 + sum(v > value and not isclose(v, value) for v in values.values()),
                      'players': len(values), 'value': value,
                      'median': median(values.values()),
                      'percentile': sum(v < value and not isclose(v, value) for v in values.values()) / (len(values) - 1),
                      'distinct': not isclose(lo, hi)} for sid, value in values.items()}

    comparisons = {}
    for key in ('sniper_share', 'opening_attempts', 'blinds', 'throws', 'flash_assists',
                'adr', 'kills_per_round', 'multikill_rate', 'clutch_conversion', 'clutch_wins_per_round',
                'lurk_time', 'lurk_kills', 'late_clutch', 'front_attempts', 'opening_attempts_clean',
                'opening_success_clean', 'trade_attempts'):
        comparisons[key] = rank({p['steamid']: s['value'] for p in cohort
                                 if (s := p['roles']['samples'].get(key)) and s['eligible']
                                 and (not key.startswith('clutch_') or
                                      p['roles']['samples'].get('clutch_conversion', {}).get('denominator', 0)
                                      >= ROLE_RULE['min_clutch_attempts'])})
    support_keys = ('blinds', 'throws', 'flash_assists')
    comparisons['support'] = rank({p['steamid']: sum(comparisons[k][p['steamid']]['percentile'] for k in support_keys) / 3
                                  for p in cohort if all(p['steamid'] in comparisons[k] for k in support_keys)})
    composites = {'carry': ('adr', 'kills_per_round', 'multikill_rate'),
                  'clutcher': ('clutch_conversion', 'clutch_wins_per_round'),
                  'lurker': ('lurk_time', 'lurk_kills')}
    for key, metrics in composites.items():
        comparisons[key] = rank({p['steamid']: sum(comparisons[m][p['steamid']]['percentile'] for m in metrics) / len(metrics)
                                 for p in cohort if all(p['steamid'] in comparisons[m] for m in metrics)})
    entry_keys = tuple(ROLE_RULE['entry_weights'])
    comparisons['entry'] = rank({p['steamid']: sum(comparisons[k][p['steamid']]['percentile'] * weight for k, weight in ROLE_RULE['entry_weights'].items())
                                for p in cohort if all(p['steamid'] in comparisons[k] for k in entry_keys)
                                and p['roles']['samples']['opening_success_clean']['denominator'] >= ROLE_RULE['entry_min_duels']})
    passive_low = ('front_attempts', 'trade_attempts', 'throws')
    passive_high = ('lurk_time', 'late_clutch')
    passive_keys = passive_low + passive_high
    comparisons['passive'] = rank({p['steamid']: (sum(1-comparisons[k][p['steamid']]['percentile'] for k in passive_low)
                                   + sum(comparisons[k][p['steamid']]['percentile'] for k in passive_high)) / 5
                                  for p in cohort if all(p['steamid'] in comparisons[k] for k in passive_keys)})
    for p in cohort:
        r, sid = p['roles'], p['steamid']
        r['comparisons'] = {k: v[sid] for k, v in comparisons.items() if sid in v}
        r['status'] = 'balanced' if r['comparisons'] else 'insufficient'
        for metric, key, label, evidence in (
            ('sniper_share', 'sniper', '主狙', ['sniper_share']),
            ('carry', 'carry', '火力核心', list(composites['carry'])),
            ('entry', 'entry', '突破手', list(entry_keys)),
            ('clutcher', 'clutcher', '残局专家', list(composites['clutcher'])),
            ('lurker', 'lurker', '自由人', list(composites['lurker'])),
            ('passive', 'ambusher', '老六', list(passive_keys)),
            ('support', 'support', '支援位', list(support_keys)),
        ):
            c = r['comparisons'].get(metric)
            if not c or not c['distinct'] or c['value'] <= 0:
                continue
            if key == 'entry' and any(r['comparisons'][m]['value'] < r['comparisons'][m]['median'] for m in ('front_attempts', 'opening_attempts_clean')):
                continue
            if key == 'ambusher':
                if (any(tag['id'] == 'entry' for tag in r['labels'])
                        or any(not r['comparisons'][m]['distinct'] or r['comparisons'][m]['value'] >= r['comparisons'][m]['median'] for m in passive_low)
                        or any(not r['comparisons'][m]['distinct'] or r['comparisons'][m]['value'] <= r['comparisons'][m]['median'] for m in passive_high)):
                    continue
            if key == 'lurker':
                sample = r['samples']['lurk_kills']
                if sample['numerator'] < ROLE_RULE['spatial_min_kills'] or sample['denominator'] < ROLE_RULE['spatial_min_eligible_kills']:
                    continue
            # 专家型标签要求每个组成指标都至少达到队内中位，不能靠单项抬高。
            if metric in composites and any(r['comparisons'][m]['value'] < r['comparisons'][m]['median'] for m in composites[metric]):
                continue
            if metric == 'sniper_share':
                if c['rank'] == 2:
                    key, label = 'secondary_sniper', '副狙'
                elif c['rank'] != 1:
                    continue
            elif c['rank'] > ceil(c['players'] / 3):
                continue
            r['labels'].append({'id': key, 'label': label, 'evidence': evidence,
                                'rank': c['rank'], 'peers': c['players']})
        if r['labels']:
            r['status'] = 'estimated'
