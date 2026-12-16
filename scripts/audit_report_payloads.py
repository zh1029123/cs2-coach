"""Audit local report inputs and journals without writing or calling a model."""

import argparse
from collections import Counter
import hashlib
import json
import math
from pathlib import Path
import re
from statistics import median
from unittest.mock import patch

import httpx

from cs2_coach import blocks, crossmatch, identities
from cs2_coach.analysis_review import CROSS_INPUT_VERSION, INPUT_VERSION, unique_rounds
from cs2_coach.coach import BASIC_LABELS, FEATURE_LABELS
from cs2_coach.coordination import SIDECAR as COORDINATION
from cs2_coach.engagement_roles import SIDECAR as ENGAGEMENT
from cs2_coach.features import HEADSHOT_VERSION
from cs2_coach.openai_api import call_openai
from cs2_coach.splits import POLICY as SPLIT_POLICY
from cs2_coach.recovered_metrics import load_recovery, recovered_players, use_features, use_player_rating, use_rounds
from cs2_coach.scores import RATING_VERSION, SURVIVAL_RATING_VERSION, tracked_outcome, tracked_score
from cs2_coach.service import Service
from cs2_coach.spatial_roles import SIDECAR as SPATIAL


STEAMID_PATTERN = re.compile(r'(?<!\d)7656119\d{10}(?!\d)')
LOCAL_FEATURE_KEYS = {'recovered_metrics', 'accuracy_by_weapon', 'heatmap', 'heatmap_v1',
                      'utility_traces', 'trajectory', 'grenade_trajectory'}
REFERENCE_LISTS = {'allowed_evidence_ids', 'allowed_case_evidence_ids', 'evidence_ids', 'case_evidence_ids'}
PRIVATE_KEYS = {'foe', 'enemy_victims', 'steamid', 'steamids', 'identity', 'match_id', 'match_ids', 'source_hash',
                'sha256', 'demo_sha256', 'source_sha256', 'parsed', 'parsed_path', 'source_path',
                'demo_path', 'file_path', 'source_demo_sha256', 'parsed_run', 'file', 'run_id',
                'frozen_at', 'honors', 'mvp', 'slump'}


def read(path):
    return json.loads(path.read_bytes())


def numeric(value):
    return type(value) in (int, float) and math.isfinite(value)


class Audit:
    def __init__(self):
        self.counts = Counter()
        self.issues = Counter()
        self.body = None
        self.compact = False
        self.policy_definitions = {}
        self.transport = httpx.MockTransport(self.capture)

    def check(self, passed, label):
        self.counts['checks'] += 1
        if not passed:
            self.issues[label] += 1

    def capture(self, request):
        self.check(request.url.path == '/v1/responses', 'Responses endpoint')
        self.body = json.loads(request.content)
        return httpx.Response(200, json={'status': 'completed', 'output': []})

    def wire(self, client, payload, *, cross=False):
        self.body = None
        call_openai({'api_key': 'offline-audit', 'base_url': 'https://audit.invalid/v1',
                     'report_kind': 'crossmatch' if cross else 'personal'}, payload, client=client)
        body = self.body
        self.check(body['model'] == 'gpt-6.2-sol' and body['reasoning']['effort'] == 'medium'
                   and body['store'] is False, 'Responses configuration')
        sent = json.loads(body['input'][1]['content'][0]['text'])
        self.check(not STEAMID_PATTERN.search(json.dumps(sent, ensure_ascii=False)), 'wire account value')
        self.check(not set(sent) & ({'matches', 'totals', 'splits', 'names'} if cross else {'base', 'guidance'}),
                   'wire duplicated or local top-level field')
        self.check(set(sent['evidence']) == set(payload['evidence']), 'wire evidence completeness')
        expected_refs = set(sent['evidence']) - ({'cross_splits'} if cross else {'splits'})
        self.check(set(sent['allowed_evidence_ids']) == expected_refs, 'wire reference whitelist')
        if not cross:
            self.check('rating_pro' not in sent['evidence'], 'platform score off')
            expected_cases = {key for key, row in sent['evidence'].items() if row.get('round') is not None}
            self.check(set(sent['allowed_case_evidence_ids']) == expected_cases, 'wire case whitelist')
        omitted = {'matches', 'totals', 'splits', 'names'} if cross else {'base', 'guidance'}
        self.compact = payload.get('input_version') in (INPUT_VERSION, CROSS_INPUT_VERSION)
        if self.compact:
            omitted.add('review_topics')
            self.check('review_topics' not in sent, 'local topic index not sent')
        self.policy_definitions = (sent.get('policy') or {}).get('definitions') or {}
        self.verify_wire_tree(sent, payload, sent['evidence'], omitted=omitted)
        self.counts['cross_requests' if cross else 'personal_requests'] += 1
        for key, value in sent['evidence'].items():
            family = re.sub(r'_\d+$', '', key)
            self.counts[f'evidence/{family}'] += 1
            self.check(isinstance(value.get('unit'), str), 'evidence unit')
        return sent

    def verify_wire_tree(self, wire, journal, evidence, *, omitted=(), path=()):
        if isinstance(wire, dict):
            self.check(isinstance(journal, dict), 'wire dictionary in journal')
            private = {key for key in journal if key in PRIVATE_KEYS or key.endswith(('_steamid', '_steamids', '_sha256'))}
            omitted = set(omitted)
            if self.compact and path == ('policy',) and 'round_patterns' in evidence:
                omitted.update({'trade_kill_rate', 'bot_takeover', 'utilities', 'sniper', 'nulls'})
                if 'movement_proxy' not in evidence:
                    omitted.add('movement')
            if self.compact and len(path) >= 2 and path[0] == 'evidence':
                ref = path[1]
                if path[-1] == 'enemy_blind_person_seconds' or (
                        ref.startswith('personal_process_event_') and path[2:] == ('data',)):
                    omitted.add('evidence')
                if len(path) == 2 and ref.startswith('personal_process_event_'):
                    if journal.get('limitation') == evidence.get('personal_process', {}).get('limitation'):
                        omitted.add('limitation')
                if len(path) == 5 and ref.startswith('cross_match_') and path[2:4] == ('data', 'metrics'):
                    definition = self.policy_definitions.get(path[-1])
                    if journal.get('definition') == definition:
                        omitted.add('definition')
                if len(path) == 2 and (ref.startswith(('coord_mate_', 'playstyle_')) or journal.get('unit') == 'round'):
                    for field in ('scope', 'definitions', 'limitation'):
                        if field in journal and field not in wire:
                            self.check(any(item.get('unit') == journal.get('unit') and item.get(field) == journal[field]
                                           for item in evidence.values()), 'shared definition missing from entire request')
                            omitted.add(field)
            self.check(wire.keys() == journal.keys() - omitted - private, 'wire dictionary completeness')
            for key, value in wire.items():
                self.check(key not in private and key not in LOCAL_FEATURE_KEYS, 'wire private or local key')
                if key in REFERENCE_LISTS:
                    self.check(all(ref in evidence for ref in value), 'nested evidence reference')
                if key in journal:
                    trimmed_policy = ('limits', 'inputs') if key == 'policy' and 'totals' in omitted else ()
                    self.verify_wire_tree(value, journal[key], evidence, omitted=trimmed_policy, path=(*path, key))
                else:
                    self.check(False, 'wire key in journal')
            n, d, v = (wire.get(key) for key in ('numerator', 'denominator', 'value'))
            if all(numeric(x) for x in (n, d, v)) and d > 0 and wire.get('unit') != 'person_seconds':
                self.counts['scalar_fractions'] += 1
                self.check(math.isclose(v, n / d, abs_tol=0.005), 'value differs from numerator/denominator')
        elif isinstance(wire, list):
            self.check(isinstance(journal, list) and len(wire) == len(journal), 'wire list length')
            for value, raw in zip(wire, journal):
                self.verify_wire_tree(value, raw, evidence, path=path)
        else:
            self.counts['wire_scalars'] += 1
            self.check(type(wire) is type(journal) and wire == journal, 'wire scalar differs from journal')

    def personal(self, payload, base, feature, rounds, sides, match=None, team_rounds=()):
        ev = payload['evidence']
        for key in BASIC_LABELS:
            self.check(ev[f'base_{key}']['value'] == base[key], 'single scoreboard value')
        self.check((ev['base_adr']['numerator'], ev['base_adr']['denominator']) ==
                   (base['damage'], base['rounds_played']), 'personal ADR basis')
        for key in FEATURE_LABELS:
            self.check(all(ev[f'metric_{key}'].get(k) == value for k, value in feature[key].items()),
                       'single feature ratio')
        head = ev['metric_headshot_rate']
        if head.get('version') == HEADSHOT_VERSION:
            self.check(head['denominator'] == base['k'], 'personal scoreboard headshot sample')
        for key in ('local_rating', 'rws'):
            for field, value in ev.get(key, {}).items():
                if field not in {'label', 'scope', 'unit'}:
                    self.check(value == base.get(key, {}).get(field), f'personal {key}')
        self.counts['personal_rating_missing'] += ev.get('local_rating', {}).get('value') is None
        self.counts['personal_live_flash_assists_unknown'] += ev['utility_flash']['flash_assists'] is None
        rating = ev.get('local_rating') or {}
        kast = ev['metric_kast']
        inputs = rating.get('inputs') or {}
        if rating.get('version') in (SURVIVAL_RATING_VERSION, RATING_VERSION) and numeric(rating.get('value')):
            losses = rating['coverage']['lost_survival_rounds']
            self.check(inputs['kast_denominator'] == base['rounds_played']
                       and inputs['classic_kast_numerator'] - len(set(losses)) == inputs['kast_numerator'],
                       'personal rating KAST adjustment')
        if rating.get('version') == RATING_VERSION and numeric(rating.get('value')):
            self.counts['cs2_rating_profile/' + rating['profile']] += 1
            self.check(inputs['multikill_rounds'] == sum(r['live_k'] >= 2 for r in rounds), 'rating multi sample')
            if rating['profile'] != 'basic':
                self.check(all(inputs[key] == base[key] for key in ('opening_kills', 'opening_deaths')),
                           'rating opening sample')
            if rating['profile'] == 'full':
                self.check(inputs['clutches_won'] == feature['clutch_success_rate']['numerator']
                           and inputs['traded_deaths'] == feature['traded_death_rate']['numerator'],
                           'rating context sample')
        rws = ev.get('rws') or {}
        if numeric(rws.get('value')) and 'numerator' in base.get('rws', {}):
            self.check(rws.get('denominator') == base['rounds_played']
                       and math.isclose(rws['numerator'] / base['rounds_played'], rws['value'], abs_tol=1e-8),
                       'personal RWS sample')
        if numeric(rating.get('value')) and all(key in inputs for key in ('kast_numerator', 'kast_denominator')):
            self.counts['personal_rating_kast_differs_from_metric_sample'] += (
                (inputs['kast_numerator'], inputs['kast_denominator']) != (kast['numerator'], kast['denominator']))
        self.counts[f'personal_rating_version/{rating.get("version")}'] += 1
        self.check(ev['utility_flash']['flash_assists'] == base.get('live_flash_assists'), 'live flash assists')
        self.check(ev['utility_damage']['total_damage'] == base['live_damage'], 'live total damage')
        self.check(ev['utility_damage']['enemy_damage'] == feature['utility']['enemy_damage'], 'utility damage')
        for key in ('enemy_blind_events', 'enemy_blind_seconds_sum', 'friendly_or_self_blind_events',
                    'friendly_or_self_blind_seconds_sum'):
            self.check(ev['utility_flash'][key] == feature['utility'].get(key), 'utility flash measure')
        if 'sniper' in ev:
            for key, value in feature['sniper'].items():
                if key in ev['sniper']:
                    self.check(ev['sniper'][key] == value, 'single sniper')
        if 'economy_by_round' in ev:
            self.check(ev['economy_by_round']['data'] == feature['economy_by_round'], 'round equipment')
        if 'splits' in ev:
            self.check(ev['splits']['data'] == feature['splits']['buckets'], 'single division buckets')
        if 'clutches_by_size' in ev:
            self.check(ev['clutches_by_size']['data'] == feature['clutches_by_size'], 'clutch size groups')
        if 'movement_proxy' in ev:
            self.check(all(ev['movement_proxy'][k] == value
                           for k, value in feature['rifle_first_shot_movement']['moving_start_low_speed_rate'].items()),
                       'movement sample')
        if 'mean_trade_delay_seconds' in ev:
            delays = [row['delay_seconds'] for row in feature['evidence']['trades']]
            self.check(ev['mean_trade_delay_seconds']['denominator'] == len(delays)
                       and math.isclose(ev['mean_trade_delay_seconds']['value'], sum(delays) / len(delays)),
                       'mean trade delay with denominator')
        round_ids = {r['round'] for r in rounds}
        if match and match.get('rounds'):
            sides_by_round = {row['round']: row.get('side') for row in team_rounds or rounds}
            score = [0, 0]
            for row in match['rounds']:
                n = row['round']
                won = sides_by_round.get(n) == row['winner']
                if n in round_ids:
                    item = ev[f'round_{n}']
                    self.check(item.get('score_before') == score and item.get('won') is won, 'round outcome and running score')
                else:
                    self.check(f'round_{n}' not in ev, 'no invented participation')
                score[int(not won)] += 1
            self.check(dict(zip(('ours', 'theirs'), score)) == tracked_score(match), 'round winners match final')
            self.counts['personal_round_results'] += len(round_ids)
        for row in rounds:
            data = ev[f"round_{row['round']}"]['data']
            self.check({k: v for k, v in data.items() if k != 'name'} == {k: v for k, v in row.items() if k != 'name'},
                       'round stats')
            if 'name' in row:
                self.check(data['name'] == payload['target_name'], 'round name matches target display name')
        shapes = {
            'damage_free_deaths': ('live_d', 'live_damage', lambda d, damage: d > 0 and damage == 0),
            'damage_without_kill': ('live_k', 'live_damage', lambda k, damage: k == 0 and damage > 0),
            'multikill': ('live_k', 'live_k', lambda k, _: k >= 2),
            'assist_without_kill': ('live_k', 'live_a', lambda k, a: k == 0 and a > 0),
            'flash_support': ('live_flash_assists', 'live_flash_assists', lambda a, _: a > 0),
            'opening_kills': ('opening_kills', 'opening_kills', lambda k, _: k > 0),
            'opening_deaths': ('opening_deaths', 'opening_deaths', lambda d, _: d > 0),
        }
        for key, (first, second, predicate) in shapes.items():
            pattern = ev['round_patterns']['data'][key]
            sampled = [row for row in rounds if numeric(row.get(first)) and numeric(row.get(second))]
            expected = sorted(row['round'] for row in sampled if predicate(row[first], row[second]))
            self.check(pattern['denominator'] == len(sampled) and pattern['numerator'] == len(expected)
                       and pattern['rounds'] == expected, 'round-pattern basis and examples')
            if match and match.get('rounds'):
                self.check(pattern.get('won_rounds') == [n for n in expected if ev[f'round_{n}'].get('won')],
                           'round-pattern wins')
            self.counts[f'personal_pattern_completely_unknown/{key}'] += not sampled
        for key, row in ev.items():
            if 'round' in row:
                self.check(row['round'] in round_ids, 'event belongs to a personal formal round')
            family, _, index = key.rpartition('_')
            if family in feature['evidence'] and index.isdecimal():
                self.check(row['data'] == feature['evidence'][family][int(index)], 'feature event locator')
            if family == 'personal_process_event':
                original = feature['personal_round_context']['events'][int(index)]
                self.check(all(original.get(k) == value for k, value in row['data'].items()
                               if k not in {'event', 'evidence', 'timing_policy'}), 'personal process values')
                for event, full in zip([row['data']['event'], *row['data']['evidence']],
                                       [original['event'], *original['evidence']], strict=True):
                    self.check(all(full.get(k) == value for k, value in event.items()), 'personal process event locator')
            source = row.get('source') or {}
            sidecar = sides.get(source.get('file'))
            if sidecar is None:
                continue
            self.check(source['source_demo_sha256'] == sidecar['source_demo_sha256']
                       and source['parsed_run'] == sidecar['parsed_run'], 'sidecar origin')
            player = sidecar['players'][base['steamid']]
            if key.startswith('coord_mate_'):
                self.check(player['pairs'][row['mate_steamid']] == row['data'], 'pair evidence details')
            elif 'evidence_index' in source:
                metric = family.removeprefix('playstyle_').removesuffix('_event')
                original = player[metric]['evidence'][source['evidence_index']]
                self.check(all(original.get(k) == value for k, value in row['data'].items()
                               if k not in {'contacts', 'contact_count'}), 'playstyle event locator')
                if 'contacts' in row['data']:
                    self.check(row['data']['contact_count'] == len(original['contacts']), 'playstyle contact coverage')
                    self.check(all(all(full.get(k) == value for k, value in contact.items())
                                   for contact, full in zip(row['data']['contacts'], original['contacts'][:2], strict=True)),
                               'playstyle contact fields')
            else:
                metric = key.removeprefix('playstyle_')
                self.check(all(row[k] == player[metric].get(k) for k in ('value', 'denominator', 'numerator')),
                           'playstyle metric')

    def archived(self, path, *, scope, identity, members):
        result = read(path)
        self.counts[f'{scope}_archived_results'] += 1
        self.counts[f'{scope}_archive_version/{result.get("input_version")}'] += 1
        if result.get('status') == 'complete':
            self.counts[f'{scope}_archived_complete'] += 1
        self.check(result.get('steamid') in (None, identity), f'{scope} saved identity')
        if scope == 'personal':
            self.check(result.get('match_id') == members[0], 'personal saved match')
        else:
            self.check(list(result.get('match_ids') or []) == members, 'cross saved member order')
        archived_input = path.parent / 'input.json'
        frozen = {}
        if archived_input.exists():
            self.counts[f'{scope}_archived_inputs'] += 1
            frozen = read(archived_input)
            if scope == 'cross':
                ids = (frozen.get('window') or {}).get('match_ids')
                if ids is not None:
                    self.counts['cross_archive_with_independent_member_order'] += 1
                    self.check(ids == members, 'cross saved result and input member order')
            else:
                rating = (frozen.get('evidence') or {}).get('local_rating')
                self.counts['personal_archive_missing_rating'] += (rating or {}).get('value') is None
        saved_evidence = result.get('evidence') or {}
        report = result.get('report') or {}
        for section in ('strengths', 'improvements', 'training', 'repeated', 'improved', 'declined',
                        'stable_strengths', 'changes', 'next_window', 'cases'):
            for item in report.get(section) or []:
                for ref in item.get('evidence_ids') or ([item['evidence_id']] if 'evidence_id' in item else []):
                    self.counts[f'{scope}_archived_references'] += 1
                    if ref not in saved_evidence and ref in (frozen.get('evidence') or {}) and not result.get('input_version'):
                        self.counts[f'{scope}_archive_legacy_refs_in_input_only'] += 1
                    else:
                        self.check(ref in saved_evidence, f'{scope} archived reference resolves')
        attempts = sorted((path.parent / 'attempts').glob('*-input.json'))
        for input_path in attempts:
            self.counts[f'{scope}_archived_attempt_inputs'] += 1
            attempt_path = input_path.with_name(input_path.name.replace('-input.json', '.json'))
            if not attempt_path.exists():
                self.counts[f'{scope}_archived_input_only'] += 1
                continue
            raw = input_path.read_bytes()
            attempt = read(attempt_path)
            frozen = json.loads(raw)
            if attempt.get('input_sha256'):
                self.counts[f'{scope}_verified_attempt_digest'] += 1
                self.check(hashlib.sha256(raw).hexdigest() == attempt['input_sha256'], f'{scope} attempt digest')
            if 'evidence' in attempt:
                self.check(frozen.get('evidence') == attempt['evidence'], f'{scope} saved attempt evidence')

    def cross(self, payload, rows, expected_stats, expected_features):
        ev = payload['evidence']
        mids = [entry['match_id'] for entry in rows]
        self.check(payload['window']['match_ids'] == mids and len(mids) == len(set(mids)) == 10, 'cross membership')
        self.check(len(payload['matches']) == 10, 'cross member count')
        for order, (saved, entry, stats, features) in enumerate(zip(payload['matches'], rows, expected_stats, expected_features), 1):
            self.check(saved['match_id'] == entry['match_id'] and saved['order'] == order
                       and saved['account_steamid'] == entry['account_steamid'], 'cross participant identity')
            self.check(ev[f'cross_match_{order}']['data'] == saved, 'cross match evidence')
            for key, raw in (('kills', 'k'), ('deaths', 'd'), ('assists', 'a'), ('rounds', 'rounds_played'),
                             ('adr', 'adr'), ('opening_kills', 'opening_kills'), ('opening_deaths', 'opening_deaths')):
                self.check(saved[key] == stats.get(raw), 'cross scoreboard value')
            self.check(saved['rating'] == stats.get('local_rating', {}).get('value'), 'cross rating source')
            self.counts['cross_rating_missing'] += saved['rating'] is None
            self.counts['cross_alias_members'] += entry['account_steamid'] != payload['window']['identity']
            self.check(saved['rws'] == stats.get('rws', {}).get('value'), 'cross RWS source')
            self.check(saved['outcome'] == tracked_outcome(entry['match']), 'cross outcome source')
            self.check(saved['map'] == entry['match']['map_name'], 'cross map source')
            contributions = saved['contributions']
            self.check(contributions['multikill_rounds'] == features.get('multikill_rounds')
                       and contributions['clutches_by_size'] == features.get('clutches_by_size')
                       and contributions['flash_assists'] == stats.get('live_flash_assists'),
                       'cross per-game contributions')
            self.check(contributions['trade_kills'] == (features.get('trade_kill_rate') or {}).get('numerator'),
                       'cross trade kills')
            openings = contributions['opening_rounds']
            events = (features.get('personal_round_context') or {}).get('events')
            if openings is not None:
                self.check(openings == [{'round': event['round'], 'won': event.get('round_won')}
                                        for event in events if event['kind'] == 'opening_kill']
                           and len({r['round'] for r in openings}) == len(openings) == stats.get('opening_kills'),
                           'cross opening outcomes')
                self.counts['cross_opening_rounds'] += len(openings)
            else:
                self.counts['cross_unverified_opening_games'] += 1
            for key, metric in saved['metrics'].items():
                if metric is None:
                    self.check(not isinstance(features.get(key), dict), 'cross missing per-match metric')
                    continue
                self.check(all(metric[field] == value for field, value in features[key].items()),
                           'cross per-match metric value')
        totals = ev['cross_window']['data']['totals']
        values = sorted(s['adr'] for s in expected_stats if numeric(s.get('adr')) and s['adr'] >= 0)
        dist = ev['cross_window']['data']['adr_distribution']
        self.check((dist['sample_matches'], dist['median'], dist['min'], dist['max']) == (
            len(values), median(values) if values else None, min(values, default=None), max(values, default=None)),
            'cross ADR distribution')
        for key, raw in (('kills', 'k'), ('deaths', 'd'), ('assists', 'a'), ('rounds', 'rounds_played')):
            self.check(totals[key] == sum(stats[raw] for stats in expected_stats), 'cross pooled count')
        self.check(totals['adr']['numerator'] == sum(stats['damage'] for stats in expected_stats)
                   and totals['adr']['denominator'] == sum(stats['rounds_played'] for stats in expected_stats),
                   'cross ADR basis')
        heads = [row['headshot_rate'] for row in expected_features
                 if numeric((row.get('headshot_rate') or {}).get('numerator'))]
        for field in ('numerator', 'denominator'):
            self.check(totals['headshot_rate'][field] == sum(row[field] for row in heads), 'cross headshot basis')
        self.check(totals['results'] == {name: sum(row['outcome'] == name for row in rows)
                                         for name in ('win', 'loss', 'draw')}, 'cross match outcomes')
        for key, source in (('rating', 'local_rating'), ('rws', 'rws')):
            scores = Counter()
            for stats in expected_stats:
                record = stats.get(source) or {}
                if numeric(record.get('value')):
                    scores[record.get('version', 'legacy_unspecified')] += 1
            self.check(sum(scores.values()) == totals[key]['matches'], f'cross {key} coverage')
            if len(scores) == 1:
                values = [row[source]['value'] for row in expected_stats if numeric((row.get(source) or {}).get('value'))]
                self.check(math.isclose(totals[key]['value'], sum(values) / len(values), abs_tol=.001), f'cross mean {key}')
            elif len(scores) > 1:
                self.check(totals[key]['value'] is None, f'cross mixed {key} versions')
        for field, bucket in (ev.get('cross_splits') or {}).get('data', {}).items():
            sources = [((features.get('splits') or {}).get('buckets') or {}).get(field) for features in expected_features]
            self.check(bucket['matches_covered'] == sum(bool(src and src.get('status') == 'available') for src in sources),
                       'cross division effective matches')
            for key in ('rounds', 'wins', 'kills', 'deaths', 'assists', 'live_damage', 'opening_kills'):
                self.check(bucket[key] == sum(src[key] for src in sources if src and src.get('status') == 'available'),
                           'cross division totals')
        for name, start in (('early', 0), ('late', 5)):
            phase = ev[f'cross_phase_{name}']['data']
            self.check(phase['match_ids'] == mids[start:start + 5], 'cross phase composition')
            for key, metric in phase['metrics'].items():
                valid = [row for row in payload['matches'][start:start + 5]
                         if numeric((row['metrics'][key] or {}).get('value'))
                         and ((row['metrics'][key] or {}).get('denominator') or 0) > 0]
                if len({row['metrics'][key].get('version', 'legacy_unspecified') for row in valid}) > 1:
                    self.check(metric['value'] is None and not metric['orders'], 'cross mixed phase metric')
                    continue
                self.check(metric['orders'] == [row['order'] for row in valid], 'cross phase metric source matches')
                for part in ('numerator', 'denominator'):
                    self.check(metric[part] == sum(row['metrics'][key][part] for row in valid), 'cross phase pooled sample')
        self.counts['cross_coordination_matches'] += ev['cross_window']['data']['coordination_coverage']['covered_matches']


def read_only_service(project):
    service = object.__new__(Service)
    service.project = project
    service.data = project / 'data'
    service.root = service.data / 'service'
    service.recovery_failures = set()
    return service


def run(project, recovery=None):
    service = read_only_service(project)
    jobs = [job for job in service.jobs() if job['status'] == 'complete']
    aliases = identities.load(service.data)
    names = service.identity_names()
    recovery = load_recovery(service.data) if recovery is None else recovery
    audit = Audit()
    audit.counts['matches'] = len(jobs)
    stats_by_player = {}
    features_by_player = {}
    with httpx.Client(transport=audit.transport) as client:
        for job in jobs:
            parsed = Path(job['parsed'])
            match = read(parsed / 'match.json')
            raw = read(parsed / 'ai_input.json')
            stats = {row['steamid']: row for row in read(parsed / 'players.json')}
            features = {row['steamid']: row for row in read(parsed / 'coaching_features.json')['players']}
            supplements = recovered_players(recovery, job['id'], parsed)
            sides = {name: read(parsed / name) for name in (ENGAGEMENT, SPATIAL, COORDINATION) if (parsed / name).exists()}
            audit.counts['matches_with_archived_coordination_v1'] += sides.get(COORDINATION, {}).get('policy', {}).get('version') == 'coordination_v1'
            rounds_by_player = {sid: unique_rounds(row for row in raw['player_rounds'] if row['steamid'] == sid)
                                for sid in stats}
            for player in job['players']:
                if player['status'] == 'teammate':
                    audit.counts['non_analyzed_teammates'] += 1
                sid = player['steamid']
                if sid not in stats or player['status'] == 'absent':
                    continue
                supplement = supplements.get(sid)
                base = use_player_rating(stats[sid], supplement)
                rounds = use_rounds(rounds_by_player[sid], supplement)
                verified_features = use_features(features[sid], supplement)
                audit.counts['all_player_rows'] += 1
                audit.counts['all_player_rows_with_current_divisions'] += (
                    (verified_features.get('splits') or {}).get('policy', {}).get('version') == SPLIT_POLICY['version'])
                live_counts = [key for key in ('live_k', 'live_d', 'live_a', 'live_flash_assists') if key in base]
                if live_counts:
                    audit.counts['all_players_with_live_ledger'] += 1
                    for key in live_counts:
                        audit.check(all(key in row for row in rounds) and sum(row[key] for row in rounds) == base[key],
                                    'all player live round sum')
                rating = base.get('local_rating') or {}
                kast = verified_features.get('kast') or {}
                if rating.get('version') == 'hltv_2_1_flavor_local_v1' and numeric(rating.get('value')):
                    audit.counts['all_player_rows_with_legacy_rating'] += 1
                    inputs = rating['inputs']
                    audit.check((inputs['kast_numerator'], inputs['kast_denominator']) ==
                                (kast['numerator'], kast['denominator']), 'legacy rating KAST input agrees with original archive')
                if player['status'] != 'complete':
                    continue
                originals = next(row for row in raw['base_players'] if row['steamid'] == sid)
                audit.check(originals == stats[sid], 'prepared source and scoreboard agree')
                stats_by_player[(job['id'], sid)] = base
                payload = service.player_report_input(job, parsed, sid, include_platform_rating=False)
                audit.check(payload['match']['tracked_score'] == tracked_score(job['match']), 'personal own final score')
                audit.check(payload['base']['steamid'] == sid, 'personal actual account')
                features_by_player[(job['id'], sid)] = verified_features
                audit.personal(payload, base, verified_features, rounds, sides, match, raw['player_rounds'])
                audit.wire(client, payload)
                audit.archived(service.report_path(job, sid), scope='personal', identity=sid, members=[job['id']])
        for identity in sorted({identities.canonical(aliases, sid) for _, sid in stats_by_player}):
            ready = blocks.ready_blocks(blocks.collect_pairs(service, identity, jobs, include_features=False))
            for block, pairs in ready:
                rows = crossmatch.rows_of(pairs)
                payload = crossmatch.build_input(rows, crossmatch.freeze_snapshot(service, identity, block, pairs),
                                               names=names, data=service.data)
                crossmatch.attach_coordination(payload, crossmatch.summarize_coordination(service, rows, identity, names))
                expected = [stats_by_player[(row['match_id'], row['account_steamid'])] for row in rows]
                expected_features = [features_by_player[(row['match_id'], row['account_steamid'])] for row in rows]
                audit.cross(payload, rows, expected, expected_features)
                audit.wire(client, payload, cross=True)
            for path in sorted((service.data / 'reports' / identity / 'cross').glob('*/result.json')):
                audit.archived(path, scope='cross', identity=identity, members=read(path).get('match_ids') or [])
    return audit


def run_isolated(project, manifest):
    service = read_only_service(project)
    jobs = {job['id']: job for job in service.jobs() if job['status'] == 'complete'}
    audit = Audit()
    with httpx.Client(transport=audit.transport) as client:
        for line in manifest.read_text().splitlines():
            entry = json.loads(line)
            parsed = Path(entry['out'])
            job = jobs[entry['key']]
            origin = read(parsed / 'manifest.json')
            audit.check(entry['valid'] and origin['source']['demo_sha256'] == job['id']
                        and origin['run_id'] == parsed.name, 'isolated parse source')
            raw = read(parsed / 'ai_input.json')
            match = read(parsed / 'match.json')
            audit.check(tracked_score(match) == tracked_score(job['match']), 'isolated score agrees with selected match')
            stats = {row['steamid']: row for row in read(parsed / 'players.json')}
            features = {row['steamid']: row for row in read(parsed / 'coaching_features.json')['players']}
            sides = {name: read(parsed / name) for name in (ENGAGEMENT, SPATIAL, COORDINATION) if (parsed / name).exists()}
            audit.counts['matches'] += 1
            audit.counts['matches_with_current_coordination'] += sides.get(COORDINATION, {}).get('policy', {}).get('version') == 'coordination_v3'
            for player in job['players']:
                if player['status'] != 'complete':
                    continue
                sid = player['steamid']
                payload = service.player_report_input(job, parsed, sid, include_platform_rating=False)
                rounds = unique_rounds(row for row in raw['player_rounds'] if row['steamid'] == sid)
                audit.personal(payload, stats[sid], features[sid], rounds, sides, match, raw['player_rounds'])
                audit.wire(client, payload)
    return audit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', type=Path, default=Path.cwd(), help='Project whose local data to read')
    parser.add_argument('--isolated-manifest', type=Path, help='Verify an existing reparse.jsonl in an isolated workspace')
    parser.add_argument('--recovery-file', type=Path, help='Use a separate candidate recovery file without installing it')
    args = parser.parse_args()
    project = args.project.resolve()
    if args.isolated_manifest and args.recovery_file:
        parser.error('isolated parses and a candidate recovery file must be audited separately')
    if args.isolated_manifest:
        audit = run_isolated(project, args.isolated_manifest)
    elif args.recovery_file:
        candidate = read(args.recovery_file)
        if candidate.get('version') != 1 or not isinstance(candidate.get('matches'), dict):
            parser.error('candidate uses an unrecognized recovery format')
        recovery = candidate['matches']
        with patch('cs2_coach.service.load_recovery', return_value=recovery), \
             patch('cs2_coach.crossmatch.load_recovery', return_value=recovery):
            audit = run(project, recovery)
    else:
        audit = run(project)
    print(json.dumps({'counts': audit.counts, 'issues': audit.issues}, indent=2, sort_keys=True))
    return bool(audit.issues)


if __name__ == '__main__':
    raise SystemExit(main())
