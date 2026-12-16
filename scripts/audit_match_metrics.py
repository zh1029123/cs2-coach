"""Read-only, source-bound checks of event ledgers, ratings and public match results.

Use --workspace for a reparse_recovery_demos.py workspace. The JSON summary
contains counters, not participant identifiers, names, access tokens or events.
"""

import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import sys

import pyarrow.parquet as pq

PROJECT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT / "src"), str(PROJECT)]

from cs2_coach.analysis import enemy_event, validated_manifest
from cs2_coach.features import (HEADSHOT_VERSION, build_shots, build_trades, parse_document_matches,
                                ratio, scoreboard_headshots)
from cs2_coach.rating_recovery import archived_lives, recover_personal_ratings
from cs2_coach.heatmap import SIDECAR as HEAT
from cs2_coach.spatial_roles import SIDECAR as SPATIAL
from cs2_coach.utility_traces import SIDECAR as UTILITY, POLICY as UTILITY_POLICY
from cs2_coach.recovered_metrics import (
    FEATURE_FIELDS, LIVE_COUNTS, load_recovery, recovered_players, use_features, use_player_rating, use_rounds,
)
from cs2_coach.cs2_rating import COEFFICIENTS
from cs2_coach.scores import (
    CLASSIC_RATING_VERSION, SURVIVAL_RATING_VERSION, RATING_VERSION, local_rating, match_mvp,
)
from cs2_coach.weapons import HURT_ALIASES, normalize
from cs2_coach.weapon_usage import collect_usage, for_weapon
from scripts._selected_runs import saved_event_rows, selected_run
from scripts.recover_archived_metrics import match_signature, verify_reparse


FULL_ROUND_VERSIONS = (CLASSIC_RATING_VERSION, SURVIVAL_RATING_VERSION, RATING_VERSION)


def read(path):
    return json.loads(path.read_bytes())


def indexed(rows):
    by_id = {row['steamid']: row for row in rows}
    if len(rows) != len(by_id):
        raise ValueError('duplicate player')
    return by_id


class Checks:
    def __init__(self):
        self.checked = Counter()
        self.different = Counter()
        self.limits = Counter()

    def check(self, name, actual, expected):
        self.checked[name] += 1
        if type(expected) in (float, int):
            ok = type(actual) in (float, int) and math.isclose(actual, expected, abs_tol=1e-8, rel_tol=1e-10)
        else:
            ok = actual == expected
        if not ok:
            self.different[name] += 1
        return ok


def credit(e, actor):
    return (e.get('bot_score_credit') or {}).get(actor) is not False


def is_live(e):
    return e.get('analysis_round') is not None and not e['pre_live'] and not e['post_round']


def verify_phases(events, rounds):
    by_number = {r['round']: r for r in rounds}
    for e in events:
        n = e.get('analysis_round')
        if n is None:
            continue
        r = by_number[n]
        tick = e['tick']
        if not r['start_tick'] <= tick < r['stop_tick_exclusive']:
            raise ValueError('event outside round')
        # Early archives omit pre_live, but the start and freeze ticks are saved.
        if (e.setdefault('pre_live', tick < r['freeze_end_tick']) is not (tick < r['freeze_end_tick'])
                or e.get('post_round') is not (tick > r['end_tick'])):
            raise ValueError('event phase conflicts with tick')


def accounted_deaths(deaths, participants):
    counts = defaultdict(Counter)
    firearms = defaultdict(Counter)
    for e in deaths:
        n = e.get('analysis_round')
        if n is None:
            continue
        a, v, s = (e.get(role + '_steamid') for role in ('attacker', 'user', 'assister'))
        live = is_live(e)
        if v in participants and credit(e, 'user'):
            counts[n, v]['d'] += 1
            counts[n, v]['live_d'] += int(live)
        if a in participants:
            if enemy_event(e) and credit(e, 'attacker'):
                counts[n, a]['k'] += 1
                counts[n, a]['live_k'] += int(live)
                if live and (weapon := normalize(e.get('weapon'))):
                    firearms[a, weapon]['kills'] += 1
                    firearms[a, weapon]['headshot_kills'] += int(bool(e.get('headshot')))
            elif a == v:
                counts[n, a]['suicides'] += 1
            elif e.get('attacker_team_num') in (2, 3) and e['attacker_team_num'] == e.get('user_team_num'):
                counts[n, a]['teamkills'] += 1
        if (s in participants and s != v and e.get('user_team_num') in (2, 3)
                and e.get('assister_team_num') == 5 - e['user_team_num'] and credit(e, 'assister')
                and (s != a or (e.get('assister_bot_takeover') and
                                (e.get('bot_score_credit') or {}).get('assister') is True))):
            counts[n, s]['a'] += 1
            counts[n, s]['live_a'] += int(live)
            if e.get('assistedflash'):
                counts[n, s]['flash_assists'] += 1
                counts[n, s]['live_flash_assists'] += int(live)
    return counts, firearms


def audit_rating(checks, rating, stats, counts):
    values = rating.get('inputs') or {}
    if rating.get('value') is None:
        checks.limits['rating.missing'] += 1
        return
    n = values['rounds']
    checks.check('rating.rounds', n, stats['rounds_played'])
    checks.check('rating.live_damage', values['live_damage'], stats['live_damage'])
    for key, field in [('kills', 'k'), ('deaths', 'd'), ('assists', 'a')]:
        target = counts['live_' + field]
        if rating['version'] in FULL_ROUND_VERSIONS:
            checks.check('rating.live_' + field, values[key], target)
        elif target != values[key]:
            checks.limits['legacy.rating.non_live_' + field] += 1
    total = values['kast_denominator']
    if total != n and rating['version'] not in FULL_ROUND_VERSIONS:
        checks.limits['legacy.rating.partial_kast'] += 1
    else:
        checks.check('rating.kast_rounds', total, n)
    checks.check('rating.kast_range', 0 <= values['kast_numerator'] <= total, True)
    k, d, a = (values[key] / n for key in ('kills', 'deaths', 'assists'))
    kast, adr = values['kast_numerator'] / total * 100, values['live_damage'] / n
    parts = dict(kpr=k, dpr=d, apr=a, adr=adr, kast_percent=kast)
    if rating['version'] == RATING_VERSION:
        weights = COEFFICIENTS[rating['profile']]
        multi = values['multikill_rounds'] / n
        parts.update(multi_per_round=multi, adr_per_100=adr / 100, kast_fraction=kast / 100)
        terms = [1, k, d, adr / 100, kast / 100, multi]
        if rating['profile'] != 'basic':
            diff = (values['opening_kills'] - values['opening_deaths']) / n
            terms.append(diff)
            parts['opening_net_per_round'] = diff
        if rating['profile'] == 'full':
            for key in ('clutches_won', 'traded_deaths'):
                terms.append(values[key] / n)
                parts[key + '_per_round'] = values[key] / n
        raw = max(0., math.fsum(a * b for a, b in zip(terms, weights, strict=True))) ** 2
    else:
        impact = parts['impact'] = 2.13 * k + .42 * a - .41
        raw = .0073 * kast + .3591 * k - .5329 * d + .2372 * impact + .0032 * adr + .1587
    checks.check('rating.value', rating['value'], round(raw, 3))
    for key, value in parts.items():
        checks.check('rating.' + key, rating['components'][key], round(value, 2 if key in ('adr', 'kast_percent') else 4))


def score_updates(path, manifest, document, players, by_player, projection, rounds, events, checks):
    """Build a scores-only projection. Keep the original score if any round is undecidable."""
    features = indexed(document['players'])
    patches = dict(projection)
    selected, ledgers, verified = {}, {}, {}
    missing = set()
    for sid, player in players.items():
        patch = dict(projection.get(sid) or {})
        selected[sid] = use_player_rating(player, patch)
        ledgers[sid] = use_rounds(by_player[sid], patch)
        feature = verified[sid] = use_features(features[sid], patch)
        head = scoreboard_headshots(player, events['player_death'])
        if head['numerator'] is None:
            checks.limits['headshot.incomplete_kills'] += 1
        elif head != feature.get('headshot_rate'):
            patch['features'] = {**patch.get('features', {}), 'headshot_rate': head}
        prior = selected[sid].get('local_rating') or {}
        if prior.get('version') != RATING_VERSION or prior.get('value') is None:
            proof = (patch.get('rating') or {}).get('recovery') or feature.get('rating_evidence')
            if proof:
                facts = proof['rounds']
                feature = {**feature, 'kast': ratio(sum(r['kast'] for r in facts), len(facts)), 'kast_by_round': facts}
            rating = local_rating(player, feature, round_rows=ledgers[sid], match_rounds=rounds)
            if rating['value'] is not None:
                if proof:
                    rating['recovery'] = proof
                patch['rating'] = rating
                selected[sid] = {**selected[sid], 'local_rating': rating}
            else:
                missing.add(sid)
                selected[sid] = {**selected[sid], 'local_rating': None}
        if patch:
            patches[sid] = patch

    # Require the same life and trade evidence as the normal recovery path.
    if missing:
        unresolved = {r['round'] for sid in missing for r in ledgers[sid]}
        decisions = archived_lives(path, manifest, rounds, unresolved, players.keys(), events['player_death'])
        recovered = recover_personal_ratings(
            selected, verified, rounds, events['player_death'], events['player_hurt'],
            manifest['event_counts']['player_death']['parsed'], decisions, document['coverage'],
            [r for rows in ledgers.values() for r in rows], source='archive', run=path.name)
        for sid, rating in recovered.items():
            patches[sid] = {**patches.get(sid, {}), 'rating': rating}
        checks.limits['rating.retained_without_complete_evidence'] += len(missing - recovered.keys())
    return patches


def audit_score_evidence(checks, stats, feature, patch, personal, rounds, deaths):
    sid = stats['steamid']
    head = feature.get('headshot_rate') or {}
    if head.get('version') == HEADSHOT_VERSION:
        kills = [e for e in deaths if e.get('analysis_round') is not None and enemy_event(e)
                 and e.get('attacker_steamid') == sid and credit(e, 'attacker')]
        checks.check('headshot.kills', head['denominator'], stats['k'])
        checks.check('headshot.credited', len(kills), stats['k'])
        if all(type(e.get('headshot')) is bool for e in kills):
            hits = sum(e['headshot'] for e in kills)
            checks.check('headshot.numerator', head['numerator'], hits)
            checks.check('headshot.value', head['value'], hits / len(kills) if kills else None)
        else:
            checks.check('headshot.unavailable', head['value'], None)
    rating = stats['local_rating']
    if rating.get('version') not in (RATING_VERSION, SURVIVAL_RATING_VERSION) or rating.get('value') is None:
        return
    proof = (patch.get('rating') or {}).get('recovery') or feature.get('rating_evidence')
    facts = {r['round']: r for r in (proof['rounds'] if proof else feature['kast_by_round'])}
    wins = {r['round']: r['winner'] for r in rounds}
    checks.check('rating.personal_sample', set(facts), {r['round'] for r in personal})
    losses = sorted(r['round'] for r in personal if r['side'] != wins[r['round']] and not r['live_k']
                    and not r['live_a'] and facts[r['round']].get('survived') and not facts[r['round']].get('traded'))
    classic = sum(r['kast'] for r in facts.values())
    checks.check('rating.lost_survivals', rating['coverage']['lost_survival_rounds'], losses)
    checks.check('rating.classic_kast', rating['inputs']['classic_kast_numerator'], classic)
    checks.check('rating.adjusted_kast', rating['inputs']['kast_numerator'], classic - len(losses))
    if rating['version'] == RATING_VERSION:
        inputs = rating['inputs']
        checks.check('rating.multikill_rounds', inputs['multikill_rounds'], sum(r['live_k'] >= 2 for r in personal))
        if rating['profile'] != 'basic':
            for key in ('opening_kills', 'opening_deaths'):
                checks.check('rating.' + key, inputs[key], stats[key])
        if rating['profile'] == 'full':
            checks.check('rating.clutch_sample', feature['survival_rate']['denominator'], len(personal))
            checks.check('rating.clutches_won', inputs['clutches_won'], feature['clutch_success_rate']['numerator'])
            checks.check('rating.traded_deaths', inputs['traded_deaths'], feature['traded_death_rate']['numerator'])


def audit_rws(checks, rounds, events, roster, ledger):
    shares = {(entry['round'], sid): entry for sid, p in roster.items() for entry in p['rws']['rounds']}
    checks.check('rws.round_keys', set(shares), set(ledger))
    for r in rounds:
        number, winner = r['round'], r['winner']
        team = {s: row for (n, s), row in ledger.items() if n == number and row['side'] == winner}
        for n, sid in ledger:
            if n == number and sid not in team:
                checks.check('rws.loss', shares[n, sid]['points'], 0)
        if not team:
            continue
        damage = sum(row['live_damage'] for row in team.values())
        event_name = {'bomb_defused': 'bomb_defused', 'target_bombed': 'bomb_planted',
                      'bomb_exploded': 'bomb_planted'}.get(r['reason'])
        owners = [e.get('user_steamid') for e in events.get(event_name, [])
                  if e['analysis_round'] == number and is_live(e) and e['tick'] <= r['end_tick']]
        if (event_name and (len(owners) != 1 or owners[0] not in team)) or not damage:
            checks.limits['rws.incomplete_winner_sources'] += 1
            continue
        if len(team) != 5:
            checks.limits['rws.partial_lineup'] += 1
            if not math.isclose(sum(shares[number, s]['points'] or 0 for s in team), 100):
                continue
        checks.check('rws.winning_pool', sum(shares[number, s]['points'] or 0 for s in team), 100)
        for s, row in team.items():
            expected = row['live_damage'] / damage * (70 if event_name else 100) + (30 if s in owners else 0)
            checks.check('rws.win', shares[number, s]['points'], expected)
    for s, player in roster.items():
        values = [q['points'] for q in player['rws']['rounds']]
        checks.check('rws.matches', len(values), player['rounds_played'])
        checks.check('rws.mean', player['rws']['value'], sum(values)/len(values)
                     if values and None not in values else None)


def verified_live_counts(player, rows, counts):
    """Never publish an inferred zero if an export is incomplete or a player is absent."""
    if not rows or len(rows) != player.get('rounds_played') or len({r['round'] for r in rows}) != len(rows):
        return None
    sid = player['steamid']
    numbers = {r['round'] for r in rows}
    if any(s == sid and n not in numbers for n, s in counts):
        return None
    result = {}
    totals = [counts.get((r['round'], sid), Counter()) for r in rows]
    for field in LIVE_COUNTS:
        original = field.removeprefix('live_')
        if any(r.get('steamid') != sid or r.get(original) != c[original] or
               r.get(field, c[field]) != c[field] for r, c in zip(rows, totals)):
            return None
        if player.get(original) != sum(c[original] for c in totals):
            return None
        result[field] = sum(c[field] for c in totals)
        if player.get(field, result[field]) != result[field]:
            return None
    return result


def feature_updates(path, evidence):
    if evidence == path:
        from scripts.audit_feature_metrics import recover_feature_updates
        return recover_feature_updates(path, read(path / 'manifest.json'))[0]
    rows = indexed(read(evidence / 'coaching_features.json')['players'])
    return {s: {**{k: r[k] for k in FEATURE_FIELDS if isinstance(r.get(k), dict)},
                'unmatched_firearm_hurts': r['evidence']['unmatched_firearm_hurts']} for s, r in rows.items()}


def shot_supplement(events, features, updates, projection, checks):
    """Reconcile each verified fire ledger with damage, usage and the exact cited shots."""
    shots, unmatched = build_shots(events, features.keys())
    usage = collect_usage(events['player_death'], events['player_hurt'], shots, features.keys(), None, True)
    by_actor = defaultdict(dict)
    grouped = defaultdict(list)
    for row in shots:
        sid = row['steamid']
        by_actor[sid][row['round'], row['tick'], row['event_index']] = row
        grouped[sid, row['weapon']].append(row)
    missing = Counter((h['steamid'], h['weapon']) for h in unmatched)
    for sid, original in features.items():
        update = updates.get(sid, {})
        if 'accuracy_by_weapon' not in update:
            checks.limits['shooting.unverified'] += 1
            continue
        totals = update['accuracy']
        checks.check('shot.total', len(by_actor[sid]), totals['denominator'])
        checks.check('shot.hits', sum(s['matched_enemy_hit'] is True for s in by_actor[sid].values()),
                     totals['numerator'])
        checks.check('shot.unmatched', sum(n for (s, w), n in missing.items() if s == sid),
                     totals['unmatched_firearm_hurt_events'])
        previous = projection.get(sid, {})
        weapons = dict(previous.get('weapons') or {})
        keys = set(usage[sid]['rounds']) | update['accuracy_by_weapon'].keys() | weapons.keys()
        for key in keys:
            part = dict(weapons.get(key) or {})
            adr = for_weapon(usage[sid], key)['adr']
            if adr['rounds']:
                part['adr'] = adr
            elif key in HURT_ALIASES and 'adr' in part:
                # Old generic damage was the only action attributed to this item.
                del part['adr']
            group = grouped[sid, key]
            rate = update['accuracy_by_weapon'].get(key)
            if rate:
                hits = sum(s['matched_enemy_hit'] is True for s in group)
                checks.check('shot.item_count', len(group), rate['denominator'])
                checks.check('shot.item_hits', hits, rate['numerator'])
                reliable = not missing[sid, key] and all(type(s['matched_enemy_hit']) is bool for s in group)
                checks.check('shot.item_reliable', rate['value'] is not None, reliable)
                if reliable:
                    old = part.get('accuracy') or {}
                    if (old.get('numerator'), old.get('denominator')) != (hits, len(group)):
                        part['accuracy'] = {'numerator': hits, 'denominator': len(group)}
                else:
                    part.pop('accuracy', None)
            if part:
                weapons[key] = part
            else:
                weapons.pop(key, None)
        projection[sid] = {**previous, 'weapons': weapons}
        examples = (original.get('evidence') or {}).get('moving_first_shot_examples') or []
        verified = []
        for event in examples:
            shot = by_actor[sid].get((event['round'], event['tick'], event['event_index']))
            if shot is None or normalize(event['weapon']) != shot['weapon']:
                raise ValueError('unverified movement example')
            verified.append({**event, **{k: shot[k] for k in (
                'matched_enemy_hit', 'enemy_damage', 'head_hit', 'hurt_event_indices', 'enemy_victims')}})
        if verified != examples:
            update['moving_first_shot_examples'] = verified


def trade_updates(deaths, document, players, updates, checks):
    """Recheck unique links and ties against the saved references before updating KAST."""
    coverage = document['coverage']
    eligible = [e for e in deaths if is_live(e) and enemy_event(e)]
    if (coverage.get('missing_trade_event_times') or 'ambiguous_trade_matches' not in coverage
            or any(e.get('game_time_seconds') is None for e in eligible)):
        checks.limits['trade.missing_times_or_coverage'] += 1
        return
    pairs, tied = build_trades(eligible)
    def ref(event):
        return event['round'], event['tick'], event['event_index']

    checks.check('trade.ties', list(map(ref, tied)), list(map(ref, coverage['ambiguous_trade_matches'])))
    unclear = {r['event_index'] for group in tied for r in group['candidate_deaths']}
    confirmed = {r['event_index'] for r in tied}
    for sid, old in indexed(document['players']).items():
        kills = [e for e in eligible if e['attacker_steamid'] == sid and credit(e, 'attacker')]
        lost = [e for e in eligible if e['user_steamid'] == sid and credit(e, 'user')]
        uncertain = [e for e in lost if e['event_index'] in unclear]
        unknown = {e['analysis_round'] for e in uncertain}
        for group, role in [('trades', 'trader_steamid'), ('traded_deaths', 'traded_steamid')]:
            current = [pair for pair in pairs if pair[role] == sid]
            checks.check('trade.links.' + group,
                         [(ref(p['death']), ref(p['kill'])) for p in current],
                         [(ref(p['death']), ref(p['kill'])) for p in old['evidence'][group]])
        own = len(old['evidence']['trades']) + sum(e['event_index'] in confirmed for e in kills)
        version = 'trade_assignment_v2'
        restored = updates.setdefault(sid, {})
        restored['trade_kill_rate'] = {**ratio(own, len(kills)), 'version': version}
        restored['traded_death_rate'] = {
            **ratio(len(old['evidence']['traded_deaths']), len(lost) - len(uncertain)),
            'ambiguous_deaths': len(uncertain), 'version': version,
        }
        rows = []
        for event in old['kast_by_round']:
            if event['round'] in unknown and not event.get('traded'):
                success = event['kill'] or event['assist'] or event['survived'] or None
                event = {**event, 'traded': None, 'kast': success}
            rows.append(event)
        known = [e for e in rows if e['kast'] is not None]
        total = players[sid]['rounds_played']
        restored['kast'] = {
            **ratio(sum(r['kast'] for r in known), len(known)), 'version': version,
            'coverage': {'valid_rounds': len(known), 'total_rounds': total,
                         'ambiguous_trade_rounds': [e['round'] for e in rows if e['kast'] is None],
                         'value': len(known) / total if total else None},
        }
        if rows != old['kast_by_round']:
            restored['kast_by_round'] = rows


def supplement(player, personal, counts, valid, feature, updates, previous):
    """A patch belongs to one selected parse. Do not replace a frozen score or a source file."""
    if valid is None:
        raise ValueError('unverified live counts')
    patch = dict(previous)
    if not all(k in player and all(k in r for r in personal) for k in LIVE_COUNTS):
        patch['live_counts'] = valid
        patch['live_rounds'] = [
            {'round': r['round'], **{k: counts[r['round'], player['steamid']][k] for k in LIVE_COUNTS}}
            for r in personal
        ]
    groups = dict(patch.get('features') or {})
    for key in FEATURE_FIELDS:
        if key in updates and updates[key] != feature.get(key):
            groups[key] = updates[key]
    unmatched = updates.get('unmatched_firearm_hurts')
    if unmatched is not None and unmatched != (feature.get('evidence') or {}).get('unmatched_firearm_hurts'):
        groups.update(accuracy=updates['accuracy'], unmatched_firearm_hurts=unmatched)
    if 'moving_first_shot_examples' in updates:
        groups['moving_first_shot_examples'] = updates['moving_first_shot_examples']
    if 'kast_by_round' in updates:
        groups.update(kast=updates['kast'], kast_by_round=updates['kast_by_round'])
    if groups:
        patch['features'] = groups
    return patch


def map_supplement(path, evidence, rounds, players, deaths, projection, checks):
    """Bind map corrections to the selected run and to the exact original sidecar."""
    mid = path.parent.name
    if evidence != path and (path / SPATIAL).is_file() and (evidence / SPATIAL).is_file():
        original, verified = (read(p / SPATIAL) for p in (path, evidence))
        if (all(row.get('source_demo_sha256') == mid and row.get('parsed_run') == p.name
                for p, row in ((path, original), (evidence, verified)))
                and original['policy']['version'] == verified['policy']['version'] == 'spatial_roles_v2'):
            for sid in players:
                before = original['players'][sid]['ambush_kills']
                after = verified['players'][sid]['ambush_kills']
                if before != after:
                    checks.check('spatial.eligible_kills', after['numerator'], len(after['evidence']))
                    projection.setdefault(sid, {})['ambush_kills'] = {'previous': before, 'verified': after}
    heat = read(path / HEAT) if (path / HEAT).is_file() else {}
    if heat and heat.get('source_demo_sha256') == mid and heat.get('parsed_run') == path.name:
        world = {(e['user_steamid'], e['analysis_round'], e['tick']) for e in deaths
                 if is_live(e) and e.get('weapon') == 'worldent' and not e.get('attacker_steamid')
                 and e.get('attacker_team_num') not in (2, 3)}
        for sid, points in heat['players'].items():
            ignored = [p for p in points if p.get('kind') == 'death' and p.get('weapon') == 'worldent'
                       and p['steamid'] == sid and (sid, p['round'], p['tick']) in world]
            if ignored and sid in players:
                projection.setdefault(sid, {})['excluded_heat'] = ignored
                checks.checked['map.excluded_world'] += len(ignored)
    if not (path / UTILITY).is_file() or not (evidence / UTILITY).is_file():
        return None
    raw = (path / UTILITY).read_bytes()
    current = json.loads(raw)
    source = read(evidence / UTILITY) if evidence != path else current
    if (any(row.get('source_demo_sha256') != mid or row.get('parsed_run') != p.name
            for p, row in ((path, current), (evidence, source)))
            or source['map_name'] != read(path / 'match.json')['map_name']):
        raise ValueError('map evidence source mismatch')
    ends = {r['round']: r['end_tick'] for r in rounds}
    patch = {'sha256': sha256(raw).hexdigest()}
    if evidence == path:
        if any(e['kind'] == 'smoke' and e.get('end_tick', 0) > ends[e['round']]
               for entries in source['players'].values() for e in entries):
            return {**patch, 'decisions': {str(n): tick for n, tick in ends.items()}}
        return None
    if source['policy']['version'] != UTILITY_POLICY['version']:
        raise ValueError('unexpected reparse version')
    for sid, entries in source['players'].items():
        checks.check('map.tracked', players[sid]['tracked'], True)
        checks.check('map.unique', len({e['id'] for e in entries}), len(entries))
        for entry in entries:
            checks.check('map.owner', entry.get('thrower'), sid)
            checks.check('map.window', entry.get('end_tick', entry['tick']) <= ends[entry['round']], True)
    return {**patch, 'version': source['policy']['version'], 'players': source['players']}


def audit_match(path, evidence, recovery, checks, *, prepare=False, scores_only=False):
    mid = path.parent.name
    manifest = read(evidence / 'manifest.json')
    if (not validated_manifest(manifest, mid) or manifest.get('run_id', evidence.name) != evidence.name
            or (manifest.get('source') or {}).get('demo_sha256') != mid):
        raise ValueError('invalid manifest')
    match = read(path / 'match.json')
    rounds = match['rounds']
    players = indexed(read(path / 'players.json'))
    checks.check('match.rounds', len(rounds), match['round_count'])
    checks.check('match.team_size', len(players), 5)
    rows = pq.read_table(path / 'player_rounds.parquet').to_pylist()
    ledger = {(r['round'], r['steamid']): r for r in rows}
    checks.check('round.unique', len(rows), len(ledger))
    events = {name: saved_event_rows(evidence, manifest, name)
              for name in ('player_death', 'player_hurt', 'bomb_planted', 'bomb_defused')}
    if None in events.values():
        raise ValueError('missing export')
    for stream in events.values():
        verify_phases(stream, rounds)
    counts, firearms = accounted_deaths(events['player_death'], players)
    incomplete_damage = set()
    for e in events['player_hurt']:
        if e['analysis_round'] is None:
            continue
        a = e.get('attacker_steamid')
        if 'health_before' not in e or e.get('health_before') is None:
            checks.limits['damage.unknown_hp'] += 1
            incomplete_damage.add((e['analysis_round'], a))
            continue
        amount = min(e['dmg_health'], e['health_before'])
        checks.check('hurt.effective', e['effective_damage'], amount)
        checks.check('hurt.delta', e['health_delta'], e['health_before'] - e['health'])
        checks.check('hurt.overkill', e['overkill_damage'], e['dmg_health'] - amount)
        checks.check('hurt.enemy', e['enemy_damage'], amount if enemy_event(e) else 0)
        if a in players:
            c = counts[e['analysis_round'], a]
            if enemy_event(e):
                c['damage'] += amount
                c['post_round_damage' if e['post_round'] else 'live_damage'] += amount
            elif a != e.get('user_steamid') and e.get('user_team_num') in (2, 3) and e['user_team_num'] == e.get('attacker_team_num'):
                c['team_damage'] += amount
    by_player = defaultdict(list)
    for pair, row in ledger.items():
        by_player[row['steamid']].append(row)
        c = counts[pair]
        for field in ('k', 'd', 'a', 'suicides', 'teamkills', 'flash_assists', 'team_damage',
                      'damage', 'post_round_damage', 'live_damage', *LIVE_COUNTS):
            if field.endswith('damage') and pair in incomplete_damage:
                checks.limits['round.' + field] += 1
            elif field in row:
                checks.check('round.' + field, row[field], c[field])
    by_number = defaultdict(set)
    for row in rows:
        by_number[row['round']].add(row['side'])
    won = 0
    for r in rounds:
        sides = by_number[r['round']]
        checks.check('match.same_side', len(sides), 1)
        won += r['winner'] in sides
    teams = sorted(match['teams'], key=lambda t: -len(t.get('tracked_steamids', [])))
    checks.check('match.scores', [t['score'] for t in teams], [won, len(rounds)-won])
    audit_rws(checks, rounds, events, players, ledger)
    board = indexed(read(path / 'validation.json')['scoreboard'])
    document = read(path / 'coaching_features.json')
    if not parse_document_matches(document, mid, path.name):
        raise ValueError('feature source mismatch')
    features = indexed(document['players'])
    if players.keys() != features.keys():
        raise ValueError('feature roster mismatch')
    projection = recovered_players(recovery, mid, path)
    if prepare or scores_only:
        if mid in recovery and (recovery[mid]['run'] != path.name or projection.keys() - players.keys()):
            raise ValueError('stale projection')
    if scores_only:
        projection = score_updates(path, manifest, document, players, by_player, projection, rounds, events, checks)
    if prepare:
        updates = feature_updates(path, evidence)
        trade_updates(events['player_death'], document, players, updates, checks)
        projection = dict(projection)
        fires = saved_event_rows(evidence, manifest, 'weapon_fire')
        if fires is not None and not incomplete_damage:
            verify_phases(fires, rounds)
            shot_supplement({**events, 'weapon_fire': fires}, features, updates, projection, checks)
        else:
            checks.limits['shooting.incomplete_stream'] += 1
    for sid, raw in players.items():
        personal = by_player[sid]
        if prepare:
            patch = supplement(raw, personal, counts, verified_live_counts(raw, personal, counts),
                               features[sid], updates.get(sid, {}), projection.get(sid, {}))
            if patch:
                projection[sid] = patch
        p = use_player_rating(raw, projection.get(sid))
        personal = use_rounds(personal, projection.get(sid))
        checks.check('player.rounds', p['rounds_played'], len(personal))
        for key in ('k', 'd', 'a', 'suicides', 'teamkills', 'flash_assists', 'team_damage', 'opening_kills',
                    'opening_deaths', 'damage', 'live_damage', 'post_round_damage'):
            checks.check('player.' + key, p[key], sum(r[key] for r in personal))
        for field in 'kda':
            checks.check('scoreboard.' + field, p[field], board[sid]['metrics'][field]['scoreboard'])
        for field in ('', 'live_'):
            checks.check('player.' + field + 'adr', p[field+'adr'], p[field+'damage'] / len(personal))
        valid = verified_live_counts(p, personal, counts)
        checks.check('player.live_consistent', valid is not None, True)
        if valid:
            for key, amount in valid.items():
                if key in p:
                    checks.check('player.' + key, p[key], amount)
            audit_rating(checks, p['local_rating'], p, valid)
        f = use_features(features[sid], projection.get(sid))
        audit_score_evidence(checks, p, f, projection.get(sid, {}), personal, rounds, events['player_death'])
        if p.get('live_k') is not None:
            for key in LIVE_COUNTS:
                checks.check('live.' + key, sum(r.get(key, -1) for r in personal), p[key])
        else:
            checks.limits['missing.live_counts'] += 1
        if (f.get('splits') or {}).get('policy', {}).get('version') == 'splits_v3' and valid:
            total = f['splits']['buckets']['all']
            for key, column in zip(('kills', 'deaths', 'assists'), LIVE_COUNTS):
                checks.check('splits.' + key, total[key], valid[column])
            checks.check('splits.live_damage', total['live_damage'], p['live_damage'])
        unmatched = (f.get('evidence') or {}).get('unmatched_firearm_hurts')
        if unmatched is not None and 'unmatched_firearm_hurt_events' in f['accuracy']:
            checks.check('accuracy.unmatched', len(unmatched), f['accuracy']['unmatched_firearm_hurt_events'])
        base = {row['key']: row for row in f.get('weapons', [])}
        keys = base.keys() | {k for s, k in firearms if s == sid}
        for k in keys:
            row = base.get(k, {})
            for key in ('kills', 'headshot_kills'):
                checks.check('firearm.' + key, row.get(key, 0), firearms[sid, k][key])
            if row.get('headshot_rate') and row.get('headshot_kills') is not None:
                for a, b in [('numerator', 'headshot_kills'), ('denominator', 'kills')]:
                    checks.check('firearm.headshot_rate.' + a, row['headshot_rate'][a], row[b])
    if (prepare or scores_only) and projection:
        source = 'archive' if path == evidence else 'demo'
        utility = map_supplement(path, evidence, rounds, players, events['player_death'], projection, checks) if prepare else None
        recovery[mid] = {**recovery.get(mid, {'source': source}), 'run': path.name, 'players': projection}
        if utility:
            recovery[mid]['map_utility'] = utility
    public = [{'steamid': s, 'stats': p} for s, p in players.items()]
    points = {s: p['rws']['value'] for s, p in players.items() if p['rws']['value'] is not None}
    winners = sorted(s for s, v in points.items() if v == max(points.values())) if won*2 > len(rounds) else []
    checks.check('match.mvp', match_mvp(match, public), winners)


def workspace_runs(workspace):
    if not workspace:
        return {}
    return {r['key']: Path(r['out']) for r in map(json.loads, (workspace / 'reparse.jsonl').read_text().splitlines())
            if r.get('valid') is True}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--project', type=Path, default=PROJECT)
    cli.add_argument('--workspace', type=Path)
    cli.add_argument('--candidate', type=Path, help='Write only a new, private file outside the project')
    cli.add_argument('--scores-only', action='store_true', help='Only update verified Rating and headshot data')
    args = cli.parse_args()
    if args.scores_only and (not args.candidate or args.workspace):
        cli.error('--scores-only needs --candidate and uses the selected archives only')
    data = args.project.resolve() / 'data'
    workspace = args.workspace.resolve() if args.workspace else None
    fresh = workspace_runs(workspace)
    recovery = dict(load_recovery(data))
    if args.candidate:
        if (args.candidate.resolve().is_relative_to(data.parent)
                or args.candidate.resolve().is_relative_to(PROJECT) or args.candidate.exists()):
            cli.error('candidate must be a new file outside this project')
        if (data / 'reference/historical_metric_recovery.json').exists() and not recovery:
            raise ValueError('unreadable previous projection')
    checks = Checks()
    for job in sorted((data / 'service/matches').glob('*.json')):
        run = selected_run(data, job)
        if run is None:
            checks.limits['unselected'] += 1
            continue
        path, manifest = run
        evidence = fresh.get(job.stem, path)
        if evidence != path:
            verify_reparse(evidence, path, job.stem, workspace)
        elif args.candidate:
            match_signature(path, manifest, job.stem)
        audit_match(path, evidence, recovery, checks, prepare=bool(args.candidate) and not args.scores_only,
                    scores_only=args.scores_only)
    if args.candidate and not checks.different:
        content = json.dumps({'version': 1, 'matches': recovery}, ensure_ascii=False, allow_nan=False,
                             separators=(',', ':'))
        with os.fdopen(os.open(args.candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'w') as out:
            out.write(content)
    print(json.dumps(vars(checks), sort_keys=True))
    return 1 if checks.different else 0


if __name__ == '__main__':
    sys.exit(main())
