"""按阵营与回合类型拆分单场个人数据（纯本地计算，不调用 AI）。

按正式交战时间的逐回合数据分组求和，不推断战术。
手枪局很少（MR12 只有第 1 与第 13 回合），加时回合单独一组，避免把它们混进常规局结论。
"""

LIVE_KDA_FIELDS = ('live_k', 'live_d', 'live_a')

POLICY = {
    'version': 'splits_v3',
    'scope': '从冻结结束到决胜时刻（含该 tick）；排除热身、冻结阶段与决胜之后的事件。',
    'definitions': {
        'pistol': '每个半场的第一回合：第 1 回合，以及本队在常规时间内换边后的第一个回合（MR12 通常是第 13 回合）。',
        'regular': '常规时间内除手枪局以外的回合。',
        'overtime': '常规时间之后的加时回合（第 25 回合起），单独一组，不当作手枪局。',
        'ct': '按该回合本队所处阵营统计，包含手枪局与加时。',
        't': '按该回合本队所处阵营统计，包含手枪局与加时。',
        'kda': '从冻结结束到决胜时刻，沿用基础计分的事件归属计算击杀、死亡、助攻。',
        'adr': '该范围内的回合内有效伤害 / 该范围内回合数，不是各范围的简单平均。',
        'opening_per_round': '该范围内首杀次数 / 该范围内回合数；同一帧里分不出先后的首杀不上报。',
        'win_rate': '该范围内本队获胜的回合数 / 该范围内回合数。',
    },
    'limitations': '手枪局与加时通常只有 1~6 个回合，样本很小，只能作单场观察；'
                   '阵营数据同时受地图、经济与对手强度影响，不能单独当能力结论。',
}

DERIVED = ('win_rate', 'kd', 'adr', 'kpr', 'dpr', 'opening_per_round')


def _empty():
    return {'status': 'no_rounds', 'rounds': 0, 'wins': None, 'kills': None, 'deaths': None, 'assists': None,
            'live_damage': None, 'opening_kills': None, **{key: None for key in DERIVED}}


def _bucket(rows, side_by_round, winner):
    if not rows:
        return _empty()
    rounds = len(rows)
    kills, deaths, assists = (sum(row[key] for row in rows) for key in LIVE_KDA_FIELDS)
    live_damage = sum(row['live_damage'] for row in rows) if all(row.get('live_damage') is not None for row in rows) else None
    openings = sum(row['opening_kills'] for row in rows) if all(row.get('opening_kills') is not None for row in rows) else None
    known_results = all(side_by_round.get(row['round']) in ('T', 'CT') and winner.get(row['round']) in ('T', 'CT')
                        for row in rows)
    wins = sum(side_by_round[row['round']] == winner[row['round']] for row in rows) if known_results else None
    return {'status': 'available', 'rounds': rounds, 'wins': wins, 'kills': kills, 'deaths': deaths,
            'assists': assists, 'live_damage': round(live_damage, 3) if live_damage is not None else None, 'opening_kills': openings,
            'win_rate': round(wins / rounds, 4) if wins is not None else None,
            'kd': round(kills / deaths, 4) if deaths else None,
            'adr': round(live_damage / rounds, 4) if live_damage is not None else None,
            'kpr': round(kills / rounds, 4), 'dpr': round(deaths / rounds, 4),
            'opening_per_round': round(openings / rounds, 4) if openings is not None else None}


def pistol_rounds(round_numbers, side_by_round, regulation_last):
    """每个半场的第一回合：开局，以及常规时间内第一次换边的那一回合。"""
    if not round_numbers:
        return set()
    found = {round_numbers[0]}
    for previous, current in zip(round_numbers, round_numbers[1:]):
        if current > regulation_last:
            break
        if (current == previous + 1 and side_by_round.get(current) in ('CT', 'T')
                and side_by_round.get(previous) in ('CT', 'T') and side_by_round[current] != side_by_round[previous]):
            found.add(current)
            break
    return found


def derive_splits(per_round, rounds, ids):
    """按阵营与回合类型拆分：ids 是名单内玩家，per_round 是逐回合统计（含名单外玩家）。"""
    ids = set(ids)
    winner = {row['round']: row.get('winner') for row in rounds}
    numbers = sorted(winner)
    regulation_last = min(24, numbers[-1]) if numbers else 0
    side_by_round = {}
    for row in per_round:
        if row['steamid'] in ids and row.get('side'):
            side_by_round[row['round']] = row['side']
    pistols = pistol_rounds(numbers, side_by_round, regulation_last)
    conditions = {
        'all': lambda n: True,
        'pistol': lambda n: n in pistols,
        # A regulation round with an unknown side transition cannot be assigned to a half.
        'regular': lambda n: n <= regulation_last and n not in pistols and side_by_round.get(n) in ('T', 'CT')
                             and side_by_round.get(n - 1) == side_by_round[n],
        'ct': lambda n: side_by_round.get(n) == 'CT',
        't': lambda n: side_by_round.get(n) == 'T',
    }
    if numbers and numbers[-1] > regulation_last:
        conditions['overtime'] = lambda n: n > regulation_last
    output = {}
    for sid in sorted(ids):
        rows = [row for row in per_round if row['steamid'] == sid]
        output[sid] = {'policy': POLICY, 'side_by_round': side_by_round,
                       'regulation_last_round': regulation_last, 'pistol_rounds': sorted(pistols),
                       'buckets': {name: _bucket([row for row in rows if test(row['round'])],
                                                 side_by_round, winner)
                                   for name, test in conditions.items()}}
    return output
