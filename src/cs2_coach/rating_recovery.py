"""Recover missing local Ratings from complete personal round evidence."""

from collections import Counter, defaultdict
import json
from pathlib import Path

import pyarrow.parquet as pq

from .analysis import (
    annotate, assist_candidate, build_rounds, calculate, credited_assist, enemy_event, index_snapshots,
    reconcile_bot_scoreboard, reconcile_bot_takeovers, reconcile_freeze_deaths,
    reconcile_native_bot_entities, reconcile_takeover_presence, score_credit,
    scoreboard_index, validate_roster, validated_manifest,
)
from .features import FEATURE_POLICY, build_trades, live, parse_document_matches, ratio, ref
from .inputs import ValidationError, sha256
from .parser import Decoder
from .scores import local_rating, valid_number


def _load(path):
    return json.loads(path.read_bytes())


def _archived_events(path, manifest, name):
    counts = manifest.get('event_counts', {}).get(name, {})
    total, saved = counts.get('parsed'), counts.get('saved')
    if type(total) is not int or type(saved) is not int or not 0 <= saved <= total:
        raise ValidationError('历史事件数量无法核实')
    table = path / 'events' / f'{name}.parquet'
    events = pq.read_table(table).to_pylist() if table.exists() else []
    if len(events) != saved:
        raise ValidationError('历史事件与清单数量或交战阶段不一致')
    _validate_event_stream(events, total)
    return events, total


def _validate_event_stream(events, total):
    indexes = {event.get('event_index') for event in events}
    if (type(total) is not int or total < len(events) or len(indexes) != len(events)
            or not all(type(index) is int and 0 <= index < total for index in indexes)
            or not all(type(event.get(key)) is bool for event in events for key in ('pre_live', 'post_round'))):
        raise ValidationError('事件编号或交战阶段无法核实')


def _death_gaps(deaths, total):
    """A missing original event index makes only its possible time range unknown."""
    ordered = sorted(deaths, key=lambda event: event['event_index'])
    if any(a['tick'] > b['tick'] for a, b in zip(ordered, ordered[1:])):
        raise ValidationError('历史死亡事件时间倒序')
    points = [(-1, -1), *((event['event_index'], event['tick']) for event in ordered), (total, float('inf'))]
    return [(a_tick, b_tick) for (a_index, a_tick), (b_index, b_tick) in zip(points, points[1:])
            if b_index > a_index + 1]


def archived_lives(path, manifest, rounds, unresolved, ids, deaths):
    """Reconstruct one human life using the same start and events as build_clutches.

    retained_events keeps all target-side spawns, disconnects, takeovers and
    deaths. An opposing substitution alone does not end a teammate's life.
    """
    table = path / 'player_snapshots.parquet'
    streams = ('player_spawn', 'player_disconnect', 'bot_takeover')
    if not table.is_file() or any(key not in manifest['event_counts'] for key in streams):
        return {}
    snapshots = index_snapshots(pq.read_table(table).to_pylist())
    changes = defaultdict(list)
    for name in streams:
        for e in _archived_events(path, manifest, name)[0]:
            if live(e):
                changes[e['analysis_round'], e.get('user_steamid')].append((name, e))
    victims = defaultdict(list)
    for e in deaths:
        if live(e) and not e.get('user_bot_takeover'):
            victims[e['analysis_round'], e.get('user_steamid')].append(e)
    decisions = {}
    for r in rounds:
        n, tick = r['round'], r['freeze_end_tick']
        if n not in unresolved:
            continue
        for sid, state in snapshots.get(tick, {}).items():
            side = state.get('team_num')
            if (sid not in ids or side not in (2, 3) or state.get('is_connected') != 0
                    or state.get('total_rounds_played') != n - 1 or state.get('is_controlling_bot') is not False
                    or state.get('is_alive') is not True or not (state.get('health') or 0) > 0):
                continue
            personal = victims[n, sid]
            if len(personal) > 1 or any(e.get('user_team_num') != side or not score_credit(e, 'user')
                                        or not tick <= e['tick'] <= r['end_tick'] for e in personal):
                continue
            # A counted death can precede a disconnect or a takeover. Neither
            # grants the original human life a second survival.
            changes_after_start = [(name, e) for name, e in changes[n, sid] if e['tick'] > tick]
            if any(name == 'player_spawn' or not personal or e['tick'] < personal[0]['tick']
                   for name, e in changes_after_start):
                continue
            decisions[n, sid] = {'source': 'archived_life', 'freeze_end_tick': tick, 'side': side,
                                 'survived': not personal, 'changes': [ref(e) for _, e in changes_after_start]}
    return decisions


def _demo_evidence(demo, digest, rounds, roster, ids, unresolved):
    demo = Path(demo)
    if sha256(demo) != digest:
        raise ValidationError('Rating 恢复所用录像与解析摘要不一致')
    decoder = Decoder(demo)
    events = decoder.events()
    if build_rounds(events) != [{key: value for key, value in r.items()
                                 if key not in ('freeze_end_game_time', 'end_game_time')} for r in rounds]:
        raise ValidationError('Rating 恢复所用录像的正式回合与解析不一致')
    ticks = [r[key] for r in rounds for key in ('start_tick', 'freeze_end_tick')]
    ticks.extend(r['end_tick'] for r in rounds if r['round'] in unresolved)
    snapshots = decoder.snapshots(ticks)
    by_tick = index_snapshots(snapshots)
    times = decoder.times([e['tick'] for e in events['player_death']])
    events = annotate(events, rounds, times)
    if takeovers := [e for e in events['bot_takeover'] if e['analysis_round'] is not None]:
        reconcile_bot_takeovers(events, decoder.takeover_states(takeovers), roster)
        reconcile_takeover_presence(rounds, events, snapshots, by_tick)
    reconcile_freeze_deaths(rounds, events, by_tick, roster)
    if any(e['analysis_round'] is not None and e.get(role + '_steamid') in (None, '0')
           and e.get(role + '_entity_id') is not None
           for stream in events.values() for e in stream for role in ('user', 'attacker', 'assister')):
        reconcile_native_bot_entities(events, decoder.native_bot_states(events))
    if takeovers:
        reconcile_bot_scoreboard(events, decoder.bot_score_states(events, ids), roster)
    calculate(rounds, events, by_tick, roster)
    return events['player_death'], events['player_hurt'], decision_snapshots(rounds, events, by_tick, ids, unresolved)


def decision_snapshots(rounds, events, by_tick, ids, unresolved):
    """Take the recorded round-decision state of an undisturbed human life."""
    ids = set(ids)
    decisions = {}
    for r in rounds:
        n = r['round']
        if n not in unresolved:
            continue
        disturbed = {e.get('user_steamid') for name in ('bot_takeover', 'player_spawn', 'player_disconnect')
                     for e in events.get(name, []) if live(e) and e['analysis_round'] == n
                     and e['tick'] > r['freeze_end_tick']}
        initial = by_tick.get(r['freeze_end_tick'], {})
        end = by_tick.get(r['end_tick'], {})
        for sid in (ids & end.keys() & initial.keys()) - disturbed:
            state = end[sid]
            if (state.get('team_num') == initial[sid].get('team_num')
                    and state.get('total_rounds_played') == n
                    and state.get('is_connected') == 0 and state.get('is_controlling_bot') is False
                    and valid_number(state.get('health'), integer=True)
                    and state.get('is_alive') is (state['health'] > 0)):
                decisions[n, sid] = {'tick': r['end_tick'], 'health': state['health'],
                                     'survived': state['is_alive']}
                # A retained freeze-time self-death affects participation, but
                # is never a live death or a candidate for a trade.
                start = initial[sid]
                if (not state['is_alive'] and start.get('is_alive') is False and start.get('health') == 0
                        and start.get('is_controlling_bot') is False and start.get('total_rounds_played') == n - 1
                        and valid_number(state.get('deaths_total'), integer=True)
                        and start.get('deaths_total') == state['deaths_total']):
                    for event in events['player_death']:
                        check = event.get('freeze_death_check') or {}
                        if (event.get('pre_live') and event['analysis_round'] == n
                                and event.get('user_steamid') == event.get('attacker_steamid') == sid
                                and check.get('status') == 'counted' and check.get('freeze_end_tick') == r['freeze_end_tick']
                                and check.get('freeze_end_deaths') == state['deaths_total']):
                            decisions[n, sid]['freeze_death'] = ref(event)
                            break
    return decisions


def _personal_inputs(deaths, hurts, ids):
    all_counts, live_counts, damage = defaultdict(Counter), defaultdict(Counter), defaultdict(Counter)
    facts = defaultdict(list)
    unreliable = set()
    for e in deaths:
        n = e['analysis_round']
        if n is None:
            continue
        attacker, victim, assister = (e.get(f'{role}_steamid') for role in ('attacker', 'user', 'assister'))
        for metric, role, sid, eligible in (
            ('kill', 'attacker', attacker, enemy_event(e)),
            ('death', 'user', victim, True),
            ('assist', 'assister', assister, assist_candidate(e, assister)),
        ):
            if sid not in ids or not eligible:
                continue
            if e.get(f'{role}_bot_takeover') and (
                    type((e.get('bot_score_credit') or {}).get(role)) is not bool
                    or not (e.get('bot_score_evidence') or {}).get(role)):
                unreliable.add(sid)
            credited = credited_assist(e, sid) if role == 'assister' else score_credit(e, role)
            if credited:
                all_counts[sid][n, metric[0]] += 1
                if live(e):
                    live_counts[sid][n, metric[0]] += 1
                    facts[sid, n, metric].append(e)
    for e in hurts:
        sid = e.get('attacker_steamid')
        if sid not in ids or e['analysis_round'] is None or not enemy_event(e):
            continue
        if not valid_number(e.get('enemy_damage'), integer=True):
            unreliable.add(sid)
        else:
            damage[sid][e['analysis_round'], 'damage'] += e['enemy_damage']
            if live(e):
                damage[sid][e['analysis_round'], 'live_damage'] += e['enemy_damage']
    return all_counts, live_counts, damage, facts, unreliable


def _verified_inputs(player, ledger, all_counts, live_counts, damage):
    numbers = {row['round'] for row in ledger}
    if (not numbers or len(numbers) != len(ledger) or len(ledger) != player.get('rounds_played')
            or any(n not in numbers for n, _ in all_counts.keys() | damage.keys())):
        return None
    checked = []
    for row in ledger:
        n = row['round']
        expected = {k: all_counts[n, k] for k in 'kda'}
        expected.update({f'live_{k}': live_counts[n, k] for k in 'kda'})
        expected.update({k: damage[n, k] for k in ('damage', 'live_damage')})
        if any(not valid_number(row.get(k), integer=True) or row[k] != value
               for k, value in expected.items() if k not in ('live_k', 'live_d', 'live_a') or k in row):
            return None
        checked.append({**row, **expected})
    metrics = ('k', 'd', 'a', 'damage', 'live_damage', 'live_k', 'live_d', 'live_a')
    if any(not valid_number(player.get(k), integer=True) or player[k] != sum(row[k] for row in checked)
           for k in metrics if k not in ('live_k', 'live_d', 'live_a') or k in player):
        return None
    return checked


def _stored_kast(e, facts, sid, trade_times_complete):
    n = e['round']
    kill, assist, survived, traded, kast = (e.get(k) for k in ('kill', 'assist', 'survived', 'traded', 'kast'))
    if (kill is bool(facts[sid, n, 'kill']) and assist is bool(facts[sid, n, 'assist'])
            and type(survived) is bool and type(kast) is bool
            and kast is (kill or assist or survived or traded)
            and (trade_times_complete or kill or assist or survived)):
        return {'round': n, 'kast': kast, 'source': 'stored_kast',
                'kill': kill, 'assist': assist, 'survived': survived, 'traded': traded}
    return None


def _trade_results(rounds, deaths, gaps, complete_rounds, decisions):
    """Return only provable trades or negatives, keyed by the original death."""
    reliable = {r['round']: r for r in rounds}
    for e in deaths:
        if live(e) and enemy_event(e) and not valid_number(e.get('game_time_seconds')):
            reliable.pop(e['analysis_round'], None)
    eligible = [e for e in deaths if live(e) and e['analysis_round'] in reliable and enemy_event(e)]
    trades, ambiguous = build_trades(eligible)
    unknown = {d['event_index'] for m in ambiguous for d in m['candidate_deaths']}
    pairs = {t['death']['event_index']: t for t in trades}
    results = {}
    for death in eligible:
        n, index = death['analysis_round'], death['event_index']
        if index in unknown or not score_credit(death, 'user'):
            continue
        pair = pairs.get(index)
        if n in complete_rounds:
            results[index] = pair or False
            continue
        if (n, death['user_steamid']) not in decisions:
            continue
        # Matching is chronological. A later gap cannot change a completed
        # assignment. A gap ending at death cannot conceal a later trade, but
        # in that case reject any potential candidate regardless of assignment.
        r = reliable[n]
        if pair and all(b < r['freeze_end_tick'] or a > pair['kill']['tick'] for a, b in gaps):
            results[index] = pair
        elif all(b <= death['tick'] or a > r['end_tick'] for a, b in gaps) and not any(
            e['analysis_round'] == n and e['tick'] > death['tick']
            and e.get('user_steamid') == death.get('attacker_steamid')
            and e['game_time_seconds'] - death['game_time_seconds'] <= FEATURE_POLICY['trade_window_seconds']
            for e in eligible
        ):
            results[index] = False
    return results


def _recover_round(n, sid, facts, decisions, trades):
    for kind in ('kill', 'assist'):
        if evidence := facts[sid, n, kind]:
            return {'round': n, 'kast': True, 'source': kind, 'events': [ref(e) for e in evidence]}
    death = facts[sid, n, 'death']
    snapshot = decisions.get((n, sid))
    if snapshot and snapshot['survived'] and not death:
        return {'round': n, 'kast': True, 'source': 'decision_snapshot', **snapshot}
    if snapshot and not snapshot['survived'] and not death and snapshot.get('freeze_death'):
        return {'round': n, 'kast': False, 'source': 'counted_freeze_death', **snapshot}
    for event in death:
        if trade := trades.get(event['event_index']):
            return {'round': n, 'kast': True, 'source': 'trade', 'events': [trade['death'], trade['kill']]}
    if (snapshot and not snapshot['survived'] and death
            and all(not enemy_event(e) or trades.get(e['event_index']) is False for e in death)):
        return {'round': n, 'kast': False, 'source': 'death_and_decision_snapshot', **snapshot,
                'events': [ref(e) for e in death]}
    return None


def _missing_ratings(players):
    return {sid: player for sid, player in players.items() if player.get('status') == 'present'
            and (player.get('local_rating') or {}).get('value') is None}


def recover_ratings(path, manifest, *, demo=None):
    """Return available replacements for missing Ratings in one validated parse.

    This only reads archives and, if provided, a matching local Demo. The caller
    selects and verifies the authoritative run and decides where to save results.
    """
    path = Path(path)
    digest = path.parent.name
    if (not validated_manifest(manifest, digest) or (manifest.get('source') or {}).get('demo_sha256') != digest
            or manifest.get('run_id', path.name) != path.name):
        return {}
    players = scoreboard_index(_load(path / 'players.json'), ())
    candidates = _missing_ratings(players)
    if not candidates:
        return {}
    roster_path = path / 'roster.json'
    roster = _load(roster_path)
    ids = validate_roster(roster)
    features = _load(path / 'coaching_features.json')
    indexed_features = scoreboard_index(features['players'], ())
    if (roster.get('source_demo_sha256', digest) != digest
            or ('roster_sha256' in manifest and sha256(roster_path) != manifest['roster_sha256'])
            or ids != players.keys() or ids != indexed_features.keys()
            or not parse_document_matches(features, digest, path.name)):
        raise ValidationError('Rating 恢复的解析名单或特征来源不一致')
    rounds = _load(path / 'match.json')['rounds']
    numbers = {r['round'] for r in rounds}
    if numbers != set(range(1, len(rounds) + 1)):
        raise ValidationError('Rating 恢复的正式回合编号不连续')
    deaths, total = _archived_events(path, manifest, 'player_death')
    hurts, _ = _archived_events(path, manifest, 'player_hurt')
    coverage = features.get('coverage') or {}
    unresolved = set()
    for sid in candidates:
        verified = {row['round'] for row in indexed_features[sid].get('kast_by_round', [])
                    if type(row.get('kast')) is bool}
        unresolved.update(numbers - verified)
    decisions = {}
    if demo is not None and unresolved:
        deaths, hurts, decisions = _demo_evidence(demo, digest, rounds, roster, ids, unresolved)
        total = len(deaths)
    elif unresolved:
        decisions = archived_lives(path, manifest, rounds, unresolved, ids, deaths)
    per_round = pq.read_table(path / 'player_rounds.parquet').to_pylist()
    return recover_personal_ratings(players, indexed_features, rounds, deaths, hurts, total, decisions, coverage,
                                    per_round, source='demo' if demo is not None and unresolved else 'archive',
                                    run=path.name)


def recover_personal_ratings(players, indexed_features, rounds, deaths, hurts, total, decisions, coverage,
                             per_round, *, source, run=None):
    """Calculate missing ratings from verified inputs and label their provenance.

    The caller supplies current participants and feature rows indexed by SteamID.
    The death stream keeps original event indexes and `total` is its unfiltered size.
    """
    candidates = _missing_ratings(players)
    if not candidates:
        return {}
    numbers = {r['round'] for r in rounds}
    if numbers != set(range(1, len(rounds) + 1)):
        raise ValidationError('Rating 恢复的正式回合编号不连续')
    _validate_event_stream(deaths, total)
    all_counts, live_counts, damage, facts, unreliable = _personal_inputs(deaths, hurts, players)
    ledgers = defaultdict(list)
    for row in per_round:
        if row['round'] not in numbers:
            raise ValidationError('个人统计超出正式回合')
        if row['steamid'] in players:
            ledgers[row['steamid']].append(row)
    verified = {sid: _verified_inputs(p, ledgers[sid], all_counts[sid], live_counts[sid], damage[sid])
                for sid, p in players.items() if sid not in unreliable}
    gaps = _death_gaps(deaths, total)
    complete_rounds = {r['round'] for r in rounds
                       if all(b < r['freeze_end_tick'] or a > r['end_tick'] for a, b in gaps)}
    if len(players) == 5 and all(verified.get(sid) for sid in players):
        # With five uninterrupted human lives and all five score ledgers
        # reconciled, a discarded opponent-only event cannot be our trade.
        for n in numbers - complete_rounds:
            lives = [decisions.get((n, sid), {}) for sid in players]
            if (all(s.get('source') == 'archived_life' and not s['changes'] for s in lives)
                    and len({s['side'] for s in lives}) == 1
                    and all(any(row['round'] == n for row in verified[sid]) for sid in players)):
                complete_rounds.add(n)
    traded = _trade_results(rounds, deaths, gaps, complete_rounds, decisions)
    output = {}
    for sid, player in candidates.items():
        ledger = verified.get(sid)
        if not ledger:
            continue
        saved = indexed_features[sid].get('kast_by_round', [])
        by_round = {row['round']: row for row in saved}
        if len(by_round) != len(saved):
            continue
        evidence = []
        for row in ledger:
            n = row['round']
            previous = by_round.get(n)
            fact = previous and _stored_kast(previous, facts, sid, coverage.get('missing_trade_event_times') is False)
            evidence.append(fact or _recover_round(n, sid, facts, decisions, traded))
        if not all(evidence):
            continue
        feature = {**indexed_features[sid], 'kast_by_round': evidence,
                   'kast': ratio(sum(e['kast'] for e in evidence), len(ledger))}
        rating = local_rating(player, feature, round_rows=ledger, match_rounds=rounds)
        if rating['value'] is not None:
            rating['recovery'] = {'version': 'personal_round_evidence_v1', 'source': source, 'rounds': evidence}
            if run is not None:
                rating['recovery']['run'] = run
            output[sid] = rating
    return output
