"""Evidence-based front-line and trading participation from saved demo events."""
from bisect import bisect_left
from collections import defaultdict, deque
from itertools import groupby
from math import dist, isfinite

from .analysis import actor_life_key, enemy_event, first_death_ticks
from .features import FIREARMS, finite_nonnegative, live, weapon_name

SIDECAR = 'engagement_roles_v1.json'
POLICY = {'version': 'engagement_roles_v2', 'nearby_units': 600, 'advance_units': 48,
          'advance_seconds': 3, 'trade_units': 800, 'trade_seconds': 5,
          'definitions': {
              'front_attempts': '下包前，移动并靠近队友时首先与某敌人发生枪械伤害交换的回合/可观测回合；枪械有效敌伤须大于零，同一目标生命已有队友先接战或并列首次接战时排除。可观测回合须有连续约三秒的位置窗口。',
              'opening_attempts_clean': '符合正面条件的全场首杀或首死/可观测回合；首杀者必须先接战，不能是队友先接战后的补枪。',
              'opening_success_clean': '符合条件的首杀/符合条件的首杀+首死。',
              'trade_attempts': '队友死亡时800单位内存活，随后5秒与凶手发生枪械伤害交换的次数/这种可补枪机会。',
          },
          'limitations': '只识别有伤害交换的尝试，空枪或只靠走位施压看不到；队友位置每秒记录一次、用直线距离估算，不能证明真实路线、视野或意图。'}


def _alive(state):
    return (state and state.get('is_alive') is True and state.get('is_connected') == 0
            and state.get('team_num') in (2, 3) and all(isinstance(state.get(k), (int, float))
            and isfinite(state[k]) for k in ('game_time', 'X', 'Y', 'Z')))


def _xyz(state):
    return state['X'], state['Y'], state['Z']


def _front_windows(ticks, frames, died, n, ids):
    """Keep measurable movement, including stationary windows and non-contacts."""
    history = {sid: deque() for sid in ids}
    windows = {}
    for tick in ticks:
        states = frames[tick]
        for sid, samples in history.items():
            me = states.get(sid)
            if not _alive(me) or died.get((n, sid), tick + 1) <= tick:
                samples.clear()
                continue
            now = me['game_time']
            if samples and (not 0 < now - samples[-1]['game_time'] <= 1.6 or me['team_num'] != samples[-1]['team_num']):
                samples.clear()
            samples.append(me)
            while now - samples[0]['game_time'] > 3.2:
                samples.popleft()
            if len(samples) < 4 or now - samples[0]['game_time'] < 2.8 or states.keys() != ids:
                continue
            mates = [other for other, state in states.items() if other != sid and _alive(state)
                     and state['team_num'] == me['team_num'] and died.get((n, other), tick + 1) > tick]
            if len(mates) >= 2:
                windows[tick, sid] = (max(dist(_xyz(me), _xyz(q)) for q in samples), mates)
    return windows


def derive_engagements(rows, rounds, hurts, kills, plants, ids):
    ids = set(ids)
    frames = defaultdict(dict)
    for row in rows:
        if row.get('steamid') in ids:
            frames[row['tick']][row['steamid']] = row
    ticks = sorted(frames)
    died = first_death_ticks(kills)
    metrics = ('front_attempts', 'opening_attempts_clean', 'opening_success_clean', 'trade_attempts')
    out = {sid: {k: {'numerator': 0, 'denominator': 0, 'evidence': []} for k in metrics} for sid in ids}

    def mark(sid, key, hit, evidence):
        metric = out[sid][key]
        metric['denominator'] += 1
        metric['numerator'] += int(hit)
        metric['evidence'].append({**evidence, 'matched': hit})

    def before(event, start):
        index = bisect_left(ticks, event['tick']) - 1
        if index < 0 or ticks[index] < start:
            return None, {}
        tick = ticks[index]
        stamp = next(iter(frames[tick].values())).get('game_time')
        now = event.get('game_time_seconds')
        if stamp is None or now is None or not 0 < now - stamp <= 1.6:
            return None, {}
        return tick, frames[tick]

    def actors(event):
        return actor_life_key(event, 'attacker'), actor_life_key(event, 'user')

    for r in rounds:
        n, start, end = r['round'], r['freeze_end_tick'], r['end_tick']
        plant = min((e['tick'] for e in plants if live(e) and e['analysis_round'] == n), default=end + 1)
        damage = sorted((e for e in hurts if live(e) and e['analysis_round'] == n and enemy_event(e)
                         and weapon_name(e.get('weapon')) in FIREARMS and finite_nonnegative(e.get('enemy_damage'))
                         and e['enemy_damage'] > 0), key=lambda e: e['tick'])
        deaths = sorted((e for e in kills if live(e) and e['analysis_round'] == n and enemy_event(e)),
                        key=lambda e: e['tick'])
        window_ticks = ticks[bisect_left(ticks, start):bisect_left(ticks, min(end, plant))]
        windows = _front_windows(window_ticks, frames, died, n, ids)
        observed = {sid for tick, sid in windows}
        first_contacts, front = {}, defaultdict(list)
        for hit_tick, events in groupby(damage, key=lambda e: e['tick']):
            if hit_tick >= plant:
                break
            encounters = defaultdict(list)
            for e in events:
                attacker, victim = actors(e)
                sid, foe = (attacker, victim) if attacker in ids else (victim, attacker)
                if sid in ids:
                    encounters[foe].append((sid, e))
            for foe, group in encounters.items():
                first = first_contacts.setdefault(foe, {sid for sid, _ in group})
                for sid, e in group:
                    tick, state = before(e, start)
                    if first != {sid} or (tick, sid) not in windows or died.get((n, sid), hit_tick) < hit_tick:
                        continue
                    advance, mates = windows[tick, sid]
                    alive_mates = [mate for mate in mates if died.get((n, mate), hit_tick + 1) > hit_tick]
                    if (advance >= POLICY['advance_units'] and len(alive_mates) >= 2 and
                            any(dist(_xyz(state[sid]), _xyz(state[mate])) <= POLICY['nearby_units'] for mate in alive_mates)):
                        front[sid].append((foe, {'round': n, 'tick': hit_tick, 'event_index': e.get('event_index'),
                                                 'advance': round(advance, 1)}))
                # After this group no new teammate can be a sole first participant.
                first.update(sid for sid, _ in group)
        opening = deaths[0] if deaths and (len(deaths) == 1 or deaths[0]['tick'] != deaths[1]['tick']) else None
        for sid in observed:
            mark(sid, 'front_attempts', bool(front[sid]), {'round': n, 'contacts': [case for _, case in front[sid]]})
            attempt = {'round': n}
            if opening and opening['tick'] < plant and sid in actors(opening):
                attacker, victim = actors(opening)
                opponent = victim if attacker == sid else attacker
                contacts = [case for foe, case in front[sid] if foe == opponent and case['tick'] <= opening['tick']]
                if contacts:
                    attempt.update(tick=opening['tick'], contacts=contacts)
                    mark(sid, 'opening_success_clean', attacker == sid, {'round': n, 'tick': opening['tick']})
            mark(sid, 'opening_attempts_clean', 'tick' in attempt, attempt)
        for death in deaths:
            killer, victim = actors(death)
            if victim not in ids or death.get('game_time_seconds') is None:
                continue
            _, state = before(death, start)
            fallen = state.get(victim)
            if not _alive(fallen):
                continue
            for sid, me in state.items():
                if (sid == victim or not _alive(me) or me['team_num'] != fallen['team_num']
                        or died.get((n, sid), end + 1) <= death['tick']
                        or dist(_xyz(me), _xyz(fallen)) > POLICY['trade_units']):
                    continue
                attempts = [e for e in damage if death['tick'] < e['tick'] <= died.get((n, sid), end)
                            and e.get('game_time_seconds') is not None and set(actors(e)) == {sid, killer}
                            and 0 < e['game_time_seconds'] - death['game_time_seconds'] <= POLICY['trade_seconds']]
                mark(sid, 'trade_attempts', bool(attempts), {'round': n, 'death_tick': death['tick'],
                     'contact_ticks': [e['tick'] for e in attempts],
                     'delay_seconds': attempts[0]['game_time_seconds'] - death['game_time_seconds'] if attempts else None})
    for player in out.values():
        for metric in player.values():
            metric['rounds'] = sorted({case['round'] for case in metric['evidence']})
            metric['value'] = metric['numerator'] / metric['denominator'] if metric['denominator'] else None
    return {'policy': POLICY, 'players': out}
