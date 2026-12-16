"""Observed firearm usage, independent of freeze-end inventory."""
from collections import Counter, defaultdict
from math import isfinite
from .analysis import enemy_event, score_credit

NON_FIREARM_NAMES = frozenset({
    "c4", "c4 explosive", "flashbang", "smoke grenade", "high explosive grenade", "he grenade",
    "molotov", "incendiary grenade", "decoy grenade", "zeus x27", "taser", "healthshot", "health shot",
    "weapon_c4", "hegrenade", "smokegrenade", "incgrenade", "decoy",
})


def active_kind(name):
    """Return a catalog key, 'non_firearm' for known other equipment, or None."""
    from .weapons import INVENTORY, normalize
    if not isinstance(name, str) or not name.strip():
        return None
    label = name.strip()
    key = INVENTORY.get(label) or normalize(label)
    if key:
        return key
    lower = label.lower()
    if lower in NON_FIREARM_NAMES or "knife" in lower or lower in {
        "bayonet", "karambit", "shadow daggers", "gut knife", "talon knife", "kukri knife", "ursus knife"
    }:
        return "non_firearm"
    return None


def death_key(event, role="user"):
    """Match the separate parser read to the exact pawn and tick, not display name."""
    def integer(key):
        v = event.get(key)
        return int(v) if type(v) in (int, float) and isfinite(v) and v >= 0 and v == int(v) else None

    sid = event.get(role + "_steamid")
    tick = integer("tick")
    entity = integer(role + "_entity_id")
    serial = integer(role + "_entity_serial")
    if isinstance(sid, str) and sid not in ("", "0") and None not in (tick, entity, serial):
        return sid, tick, entity, serial
    return None


def match_death_states(events, samples, ids):
    """Use the alive victim snapshot recorded alongside player_death; reject ambiguous rows."""
    wanted = {key for e in events if e.get("user_steamid") in ids and (key := death_key(e)) is not None}
    states = {}
    for row in samples:
        key = death_key(row)
        if key not in wanted:
            continue
        n = row.get("user_health")
        firearm = active_kind(row.get("user_active_weapon_name"))
        verified = (type(n) in (int, float) and n > 0 and row.get("user_is_alive") is True
                    and row.get("user_is_controlling_bot") is False)
        # A duplicate snapshot for the same death is not proof of which weapon was in use.
        states[key] = firearm if verified and key not in states else None
    return states


def collect_usage(deaths, hurts, shots, ids, states, fire_observed):
    """Collect same-scope recorded deaths, weapon actions and exposure coverage."""
    from .weapons import has_enemy_damage, live, matched_hurts, normalize, weapon_damage_source

    samples = {sid: {"deaths": 0, "known": 0, "non_firearm": 0, "damage": Counter(),
                     "kills": Counter(), "weapon_deaths": Counter(), "rounds": defaultdict(set),
                     "actions_complete": fire_observed is True, "death_source": states is not None}
               for sid in ids}
    for row in deaths:
        if not live(row):
            continue
        a, v, w = row.get("attacker_steamid"), row.get("user_steamid"), normalize(row.get("weapon"))
        if v in ids and score_credit(row, "user") and not row.get("user_bot_takeover"):
            sample = samples[v]
            sample["deaths"] += 1
            active = (states or {}).get(death_key(row))
            if active is not None:
                sample["known"] += 1
                if active == "non_firearm":
                    sample["non_firearm"] += 1
                else:
                    sample["weapon_deaths"][active] += 1
        if w and a in ids and enemy_event(row) and score_credit(row, "attacker") and not row.get("attacker_bot_takeover"):
            samples[a]["kills"][w] += 1
            samples[a]["rounds"][w].add(row["analysis_round"])
    for row in matched_hurts(hurts, shots):
        pair = weapon_damage_source(row, ids)
        if pair is not None and has_enemy_damage(row) and row["enemy_damage"] > 0 and not row.get("attacker_bot_takeover"):
            a, w = pair
            samples[a]["damage"][w] += row["enemy_damage"]
            samples[a]["rounds"][w].add(row["analysis_round"])
    for row in shots:
        a, w = row.get("steamid"),normalize(row.get("weapon"))
        if a not in ids or not w or row.get("bot_takeover"):
            continue
        if row.get("round") is None:
            samples[a]["actions_complete"] = False
        else:
            samples[a]["rounds"][w].add(row["round"])
    return samples


def for_weapon(sample, weapon):
    """K/D abstains when even one eligible death in the match has unknown equipment."""
    kills = sample["kills"][weapon]
    deaths = sample["weapon_deaths"][weapon]
    rounds = len(sample["rounds"][weapon])
    damage = sample["damage"][weapon]
    kd_ok = sample["death_source"] and sample["known"] == sample["deaths"]
    adr_ok = sample["actions_complete"]
    return {
        "kd": {"kills": kills if kd_ok else None, "deaths": deaths if kd_ok else None,
               "value": round(kills / deaths, 4) if kd_ok and deaths else None},
        "adr": {"damage": damage if adr_ok else None, "rounds": rounds if adr_ok else None,
                "value": round(damage / rounds, 2) if adr_ok and rounds else None},
        "eligible_deaths": sample["deaths"], "known_deaths": sample["known"],
        "non_firearm_deaths": sample["non_firearm"], "verified_weapon_deaths": deaths,
        "kd_complete": kd_ok, "adr_complete": adr_ok,
    }


def attach_usage(payload, deaths, hurts, shots, ids, states, fire_observed):
    """Persist only per-player tallies, not the additional event or opponent state."""
    from .weapons import CATALOG, ranked_weapons

    stats = collect_usage(deaths, hurts, shots, ids, states, fire_observed)
    for sid, player in payload["players"].items():
        score = stats[sid]
        rows = player["weapons"]
        keys = {row["key"] for row in rows}
        used = set(score["weapon_deaths"]) | set(score["rounds"])
        for key in sorted(used - keys):
            name, kind = CATALOG[key]
            rows.append({
                "key": key, "name": name, "class": kind, "icon": None if key in ("mp5sd", "cz75a") else f"{key}.webp",
                "kills": 0, "headshot_kills": 0, "total_damage": 0, "matching_reliable": fire_observed is True,
                "accuracy": {"numerator": 0, "denominator": 0, "value": None},
                "headshot_rate": {"numerator": 0, "denominator": 0, "value": None},
                "ttk_ms": {"mean": None, "median": None, "samples": 0, "sum_ms": 0.0,
                           "sighted": 0, "excluded": {}, "status": "no_sighting_sample"},
                "kd": {"deaths_by_weapon": 0}, "tones": {}, "status": "low_sample",
            })
        for row in rows:
            usage = for_weapon(score, row["key"])
            row["usage"] = usage
            row["kd"] = {**usage["kd"], "deaths_by_weapon": (row.get("kd") or {}).get("deaths_by_weapon", 0)}
            row["adr"] = usage["adr"]
            row.setdefault("tones", {}).update({"kd": None, "adr": None})
        player["weapons"] = ranked_weapons(rows)
        player["coverage"].update({
            "actual_eligible_deaths": score["deaths"], "actual_known_deaths": score["known"],
            "actual_non_firearm_deaths": score["non_firearm"],
        })
    return payload
