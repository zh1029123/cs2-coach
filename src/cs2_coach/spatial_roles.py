"""Versioned teammate-only spatial evidence for career playstyle badges."""

from bisect import bisect_right
from collections import defaultdict
from math import dist, isfinite

from .weapons import weapon_name

POLICY = {
    'version': 'spatial_roles_v2', 'sample_seconds': 1,
    'separation_units': 900, 'group_radius_units': 600, 'stationary_radius_units': 64,
    'stationary_seconds': 8, 'min_elapsed_seconds': 20,
    'scope': '正式回合、下包前、至少三名存活同队玩家；仅保存目标队伍位置。',
    'definitions': {
        'lurk_time': 'T 方回合开始 20 秒后，离所有存活队友都至少 900 单位、并且至少两名队友彼此在 600 单位内的次数，占有效 T 方记录次数的比例。',
        'lurk_kills': '上面那种远离队友的状态下拿到的击杀，且击杀前 8 秒移动距离超过 150 单位、有本人连续 8 秒位置记录及采样时的完整队伍快照。',
        'ambush_kills': '不是狙击枪的击杀，且击杀前 8 秒都待在 64 单位范围内、离最近存活队友超过 600 单位，并有本人连续 8 秒位置记录及采样时的完整队伍快照。',
    },
    'limitations': '位置每秒记录一次、用直线距离估算，看不出一条路走了多远，也看不出视野、背身或意图；'
                   '蹲在远离队友位置的击杀不参与当前老六判定，不评价道德或队伍贡献。',
}
SIDECAR = 'spatial_roles_v2.json'


def derive_positions(rows, rounds, kills, plants, ids):
    """Pure computation, shared by historical extraction and future parses."""
    states = defaultdict(dict)
    for s in rows:
        if s.get('steamid') in ids:
            states[s['tick']][s['steamid']] = s
    plant_ticks = {}
    for e in plants:
        if e.get('analysis_round') is not None and not e.get('pre_live') and not e.get('post_round'):
            n = e['analysis_round']
            plant_ticks[n] = min(plant_ticks.get(n, e['tick']), e['tick'])
    output = {sid: {key: {'numerator': 0, 'denominator': 0, 'rounds': set(), 'evidence': []}
                    for key in ('lurk_time', 'lurk_kills', 'ambush_kills')} for sid in ids}
    all_ticks = sorted(states)
    def alive(s):
        # demoparser2 的连接状态是整数枚举，当前 Demo 中正常连接值为 0，不是布尔 True。
        return (s.get('is_alive') is True and s.get('is_connected') == 0 and
                s.get('team_num') in (2, 3) and all(isinstance(s.get(k), (int, float)) and isfinite(s[k]) for k in ('X', 'Y', 'Z', 'game_time')))
    def point(s):
        return (s['X'], s['Y'], s['Z'])
    for r in rounds:
        n = r['round']
        start_time = r.get('freeze_end_game_time')
        if start_time is None:
            continue
        ticks = all_ticks[bisect_right(all_ticks, r['freeze_end_tick']):bisect_right(all_ticks, min(r['end_tick'], plant_ticks.get(n, r['end_tick'])))]
        histories = defaultdict(list)
        contexts = {}
        for tick in ticks:
            current = states[tick]
            for sid in ids:
                s = current.get(sid)
                if not s or not alive(s):
                    histories[sid] = []
                    continue
                history = histories[sid]
                if history and (s['game_time'] - history[-1]['game_time'] > 1.6 or s['game_time'] <= history[-1]['game_time'] or history[-1]['team_num'] != s['team_num']):
                    history.clear()
                history.append(s)
                while len(history) > 1 and s['game_time'] - history[1]['game_time'] >= 8:
                    history.pop(0)
                elapsed = s['game_time'] - start_time
                teammates = [q for key, q in current.items() if key != sid and alive(q) and q['team_num'] == s['team_num']]
                # Missing snapshots must not create an illusion of isolation.
                if len(current) != len(ids) or len(teammates) < 2 or elapsed < 20 or tick >= plant_ticks.get(n, r['end_tick'] + 1):
                    continue
                nearest = min(dist(point(s), point(q)) for q in teammates)
                cluster = any(dist(point(a), point(b)) <= 600 for i, a in enumerate(teammates) for b in teammates[i + 1:])
                separated = nearest >= 900 and cluster
                full = s['game_time'] - history[0]['game_time'] >= 7.8
                movement = max(dist(point(s), point(q)) for q in history)
                context = {'round': n, 'tick': tick, 'game_time': s['game_time'], 'elapsed': round(elapsed, 2),
                           'nearest_teammate': round(nearest, 1), 'window_displacement': round(movement, 1),
                           'full_window': full, 'separated': separated, 'side': s['team_num']}
                contexts[sid, tick] = context
                if s['team_num'] == 2:
                    metric = output[sid]['lurk_time']
                    metric['denominator'] += 1
                    metric['rounds'].add(n)
                    if separated:
                        metric['numerator'] += 1
                        metric['evidence'].append(context)
        for e in kills:
            sid = e.get('attacker_steamid')
            if (sid not in ids or e.get('analysis_round') != n or e.get('pre_live') or e.get('post_round')
                    or e.get('attacker_team_num') not in (2, 3) or e.get('user_team_num') not in (2, 3)
                    or e['attacker_team_num'] == e['user_team_num'] or e['tick'] >= plant_ticks.get(n, r['end_tick'] + 1)):
                continue
            index = bisect_right(ticks, e['tick']) - 1
            if index < 0:
                continue
            c = contexts.get((sid, ticks[index]))
            if not c or not c['full_window'] or e.get('game_time_seconds') is None or not 0 <= e['game_time_seconds'] - c['game_time'] <= 1.5:
                continue
            def record(key, matched):
                metric = output[sid][key]
                metric['denominator'] += 1
                metric['rounds'].add(n)
                if matched:
                    metric['numerator'] += 1
                    metric['evidence'].append({**c, 'event_tick': e['tick'], 'event_index': e.get('event_index')})
            if c['side'] == 2:
                record('lurk_kills', c['separated'] and c['window_displacement'] >= 150)
            if weapon_name(e.get('weapon')) not in ('awp', 'ssg08', 'scar20', 'g3sg1', 'hegrenade', 'inferno', 'knife'):
                record('ambush_kills', c['nearest_teammate'] >= 600 and c['window_displacement'] <= 64)
    for player in output.values():
        for metric in player.values():
            metric['value'] = metric['numerator'] / metric['denominator'] if metric['denominator'] else None
            metric['rounds'] = sorted(metric['rounds'])
    return {'policy': POLICY, 'players': output}


def extract_positions(decoder, rounds, kills, plants, ids):
    from .parser import records
    ticks = set()
    for r in rounds:
        seconds = (r.get('end_game_time') or 0) - (r.get('freeze_end_game_time') or 0)
        if seconds <= 0:
            continue
        step = max(1, round((r['end_tick'] - r['freeze_end_tick']) / seconds))
        ticks.update(range(r['freeze_end_tick'], r['end_tick'] + 1, step))
    if not ticks:
        return derive_positions([], rounds, kills, plants, ids), []
    rows = records(decoder.parser.parse_ticks(['X', 'Y', 'Z', 'game_time', 'team_num', 'is_alive', 'is_connected'],
                                             players=[int(sid) for sid in sorted(ids)], ticks=sorted(ticks)))
    return derive_positions(rows, rounds, kills, plants, ids), rows
