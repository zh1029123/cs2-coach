from functools import lru_cache
import json
from pathlib import Path

from .weapons import CATALOG, MIN_KILLS_FOR_HEADSHOT, MIN_KILLS_FOR_RANK, MIN_SHOTS_FOR_ACCURACY, ratio, tone

LIVE_COUNTS = ('live_k', 'live_d', 'live_a', 'live_flash_assists')
FEATURE_FIELDS = frozenset({
    'sniper', 'accuracy', 'accuracy_by_weapon', 'personal_round_context', 'splits', 'headshot_rate',
    'rifle_first_shot_movement', 'utility', 'trade_kill_rate', 'traded_death_rate', 'kast',
})


@lru_cache(maxsize=4)
def _read(path, stamp):
    with path.open(encoding="utf-8") as stream:
        payload = json.load(stream)
    matches = payload.get("matches") if isinstance(payload, dict) and payload.get("version") == 1 else None
    return matches if isinstance(matches, dict) else {}


def load_recovery(data):
    path = Path(data) / "reference" / "historical_metric_recovery.json"
    try:
        stat = path.stat()
        return _read(path, (stat.st_ino, stat.st_mtime_ns, stat.st_size))
    except (OSError, ValueError, KeyError, AttributeError):
        return {}


def recovered_players(recovery, match_id, parsed):
    match = recovery.get(match_id)
    if not parsed or not isinstance(match, dict) or match.get("run") != Path(parsed).name:
        return {}
    players = match.get("players")
    return players if isinstance(players, dict) else {}


def use_rating(match, recovered):
    if not match.get("statistics_eligible") or not recovered:
        return match
    players = []
    for player in match["players"]:
        result = dict(player)
        if "stats" in player:
            result["stats"] = use_player_rating(player["stats"], recovered.get(player["steamid"]))
        players.append(result)
    return {**match, "players": players}


def use_player_rating(stats, recovered_player):
    """Only project verified replacements for the selected player and run."""
    if not stats or not recovered_player:
        return stats
    rating = recovered_player.get("rating")
    counts = recovered_player.get("live_counts") or {}
    if _valid_counts(stats, counts):
        stats = {**stats, **{key: counts[key] for key in LIVE_COUNTS}}
    if isinstance(rating, dict) and "recovery" in rating:
        rating = {k: v for k, v in rating.items() if k != "recovery"}
    return {**stats, "local_rating": rating} if rating is not None else stats


def _valid_counts(row, counts):
    return isinstance(counts, dict) and all(
        type(counts.get(key)) is int and type(row.get(total)) is int and 0 <= counts[key] <= row[total]
        and row.get(key, counts[key]) == counts[key]
        for key, total in zip(LIVE_COUNTS, ('k', 'd', 'a', 'flash_assists'))
    ) and counts['live_flash_assists'] <= counts['live_a']


def use_rounds(rows, recovered_player):
    """Use the complete per-player live ledger or leave the original rows intact."""
    saved = (recovered_player or {}).get('live_rounds')
    if not rows or not isinstance(saved, list) or len(saved) != len(rows):
        return rows
    by_number = {r.get('round'): r for r in saved if isinstance(r, dict) and type(r.get('round')) is int}
    if (len(by_number) != len(rows) or by_number.keys() != {r.get('round') for r in rows}
            or len({r.get('steamid') for r in rows}) != 1
            or any(not _valid_counts(r, by_number[r['round']]) for r in rows)):
        return rows
    totals = {k: sum(r[k] for r in saved) for k in LIVE_COUNTS}
    if totals != recovered_player.get('live_counts'):
        return rows
    return [{**r, **{k: by_number[r['round']][k] for k in LIVE_COUNTS}} for r in rows]


def use_feature_policy(policy, recovered_player):
    """Keep the original document version and identify any rechecked definitions."""
    from .features import FEATURE_POLICY

    restored = (recovered_player or {}).get('features') or {}
    if not isinstance(policy, dict) or not isinstance(restored, dict):
        return policy
    if 'headshot_rate' in restored:
        policy = {**policy, **{k: FEATURE_POLICY[k] for k in ('scope', 'headshot_rate')}}
    if 'accuracy' in restored:
        policy = {**policy, 'shot_matching': FEATURE_POLICY['shot_matching'],
                  'shot_matching_version': FEATURE_POLICY['version']}
    if isinstance(restored.get('kast'), dict) and restored['kast'].get('version') == 'trade_assignment_v2':
        policy = {**policy, **{k: FEATURE_POLICY[k] for k in ('trade_kill_rate', 'traded_death_rate', 'kast')}}
    return policy


def use_features(row, recovered_player):
    """Keep original identities and restrict recovery to calculated feature groups."""
    if not row or not recovered_player:
        return row
    spatial = row.get('spatial_roles') or {}
    change = recovered_player.get('ambush_kills')
    if (row.get('spatial_version') == 'spatial_roles_v2' and isinstance(change, dict)
            and isinstance(change.get('verified'), dict) and spatial.get('ambush_kills') == change.get('previous')):
        row = {**row, 'spatial_roles': {**spatial, 'ambush_kills': change['verified']}}
    groups = recovered_player.get('features') or {}
    if isinstance(groups, dict):
        row = {**row, **{k: v for k, v in groups.items() if k in FEATURE_FIELDS and isinstance(v, dict)}}
        unmatched = groups.get('unmatched_firearm_hurts')
        if (isinstance(unmatched, list) and isinstance(groups.get('accuracy'), dict)
                and len(unmatched) == groups['accuracy'].get('unmatched_firearm_hurt_events')):
            row['evidence'] = {**(row.get('evidence') or {}), 'unmatched_firearm_hurts': unmatched}
        examples = groups.get('moving_first_shot_examples')
        if isinstance(examples, list) and len(examples) <= 3:
            row['evidence'] = {**(row.get('evidence') or {}), 'moving_first_shot_examples': examples}
        rounds = groups.get('kast_by_round')
        if isinstance(rounds, list) and 'kast' in groups:
            row['kast_by_round'] = rounds
    return use_weapons(row, recovered_player.get('weapons'))


def verified_smokes(entries, decisions):
    """A legacy effect rounded to tenths gives a lower bound, never an exact live duration."""
    for entry in entries:
        end = decisions.get(str(entry.get('round')))
        if entry.get('kind') != 'smoke' or end is None or entry.get('end_tick', 0) <= end:
            yield entry
            continue
        blocked = (entry.get('impact') or {}).get('blocked_seconds')
        if type(blocked) not in (int, float) or entry.get('tick', end) >= end:
            continue
        # Deduct the whole post-decision window and the largest possible rounding error.
        lower = blocked - (entry['end_tick'] - end) / 64 - 0.05
        if lower >= 2 and end - entry['tick'] >= 128:
            yield {**entry, 'end_tick': end, 'impact': {'blocked_seconds_min': 2},
                   'label': '挡住敌人视线至少 2 秒', 'affected': []}


def event_counts(item):
    """Keep the two scoreboard counts together and separate from native-life K/D."""
    if not isinstance(item, dict):
        return {}
    kills, heads = item.get("kills"), item.get("headshot_kills")
    if type(kills) is not int or type(heads) is not int or not 0 <= heads <= kills:
        return {}
    return {"kills": kills, "headshot_kills": heads}


def _restored_weapon(item, metrics):
    """Update dependent rates too. Original start-of-round K/D and ADR have a separate meaning."""
    counts = event_counts(metrics.get('event_counts'))
    item = {**item, **counts, "recovered_metrics": metrics}
    tones = dict(item.get('tones') or {})
    if counts:
        n, h = counts['kills'], counts['headshot_kills']
        value = ratio(h, n) if n >= MIN_KILLS_FOR_HEADSHOT else None
        item['headshot_rate'] = {'numerator': h, 'denominator': n, 'value': value}
        item['status'] = 'available' if n >= MIN_KILLS_FOR_RANK else 'low_sample'
        tones['headshot_rate'] = tone(item.get('class'), 'headshot_rate', value)
    acc = metrics.get('accuracy')
    if isinstance(acc, dict):
        h, n = acc.get('numerator'), acc.get('denominator')
        if type(h) is int and type(n) is int and 0 <= h <= n and n > 0:
            value = ratio(h, n) if n >= MIN_SHOTS_FOR_ACCURACY else None
            item['accuracy'] = {'numerator': h, 'denominator': n, 'value': value}
            tones['accuracy'] = tone(item.get('class'), 'accuracy', value)
    if tones:
        item['tones'] = tones
    return item


def use_weapons(row, recovered):
    from .scores import valid_number

    original = row.get("weapons")
    if not recovered or not isinstance(original, list):
        return row
    weapons = []
    for item in original:
        metrics = recovered.get(item["key"])
        if isinstance(metrics, dict):
            item = _restored_weapon(item, metrics)
        weapons.append(item)
    known = {item["key"] for item in original}
    for key in sorted(recovered.keys() - known):
        if key not in CATALOG or not isinstance(recovered[key], dict):
            continue
        metrics = recovered[key]
        counts = event_counts(metrics.get("event_counts"))
        kd = metrics.get("kd") or {}
        death_only = (isinstance(kd, dict) and valid_number(kd.get("kills"), integer=True)
                      and kd["kills"] == 0 and valid_number(kd.get("deaths"), integer=True) and kd["deaths"] > 0)
        acc, adr = metrics.get('accuracy') or {}, metrics.get('adr') or {}
        observed = any(isinstance(field, dict) and valid_number(field.get(key), integer=True) and field[key] > 0
                       for field, key in ((acc, 'denominator'), (adr, 'rounds')))
        if not counts.get("kills") and not death_only and not observed:
            continue
        name, weapon_class = CATALOG[key]
        weapons.append(_restored_weapon({
            "key": key, "name": name, "class": weapon_class,
            "icon": None if key in ("mp5sd", "cz75a") else f"{key}.webp", "kills": 0,
        }, metrics))
    return {**row, "weapons": weapons}
