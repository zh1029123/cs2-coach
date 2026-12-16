"""Documented coaching inputs. Ratios carry denominators, evidence and limits."""

from collections import Counter, defaultdict
from itertools import groupby
import math
from statistics import mean, median

from .analysis import credited_assist, score_credit, actor_life_key, enemy_event as enemy
from .weapon_usage import death_key
from .weapons import HURT_ALIASES, weapon_name

FIREARMS = set("ak47 aug awp bizon cz75a deagle elite famas fiveseven g3sg1 galilar glock hkp2000 m249 m4a1 m4a1_silencer mac10 mag7 mp5sd mp7 mp9 negev nova p250 p90 revolver sawedoff scar20 sg556 ssg08 tec9 ump45 usp_silencer xm1014".split())
RIFLES = set("ak47 aug famas galilar m4a1 m4a1_silencer sg556".split())
SNIPERS = {"awp", "ssg08"}
UTILITY = {"hegrenade", "flashbang", "smokegrenade", "molotov", "incgrenade", "decoy"}
HEADSHOT_VERSION = "scoreboard_hs_v2"
FEATURE_POLICY = {
    "version": "1.6.0",
    "scope": "Formal live rounds through round_end inclusive, except scoreboard headshot rate.",
    "headshot_rate": "Credited enemy headshot kills / all credited enemy kills, including post-round scoreboard kills.",
    "accuracy": "Firearm weapon_fire events with >=1 same-tick same-weapon enemy player_hurt / firearm fire events. Multiple victims or pellets count once. Includes prefires, smoke spam, and suppressive shots; no inference of visible targets.",
    "shot_matching": "Unique (round,tick,shooter,weapon) only. Known generic hurt keys require a single silenced fire with matching team, entity, serial and life. Ambiguity or unmatched firearm hurts yield null headline accuracy.",
    "trade_window_seconds": 5.0,
    "trade_kill_rate": "Trade kills / live enemy kills. Re-kill the killer of a teammate within 5 s in the same round; nearest eligible earlier death matched one-to-one. A confirmed re-kill with tied victims counts once for the trader. Not opportunity conversion or positioning quality.",
    "traded_death_rate": "Own live enemy-caused deaths matched to a teammate trade / own live enemy-caused deaths with evaluable trade assignment.",
    "bot_takeover": "Controlled-life personal kills/deaths follow verified scoreboard credit. Firing/hits retain controller action attribution, but controlled-pawn movement is unavailable. BOT rounds remain excluded from KAST/survival/clutches and target-team positional sidecars.",
    "clutch": "Enter 1vN when sole living member of a side, after same-tick death groups. One entry per player/round, grouped by N on entry; success determined by round-winning side, including bomb wins after death. Post-round deaths ignored.",
    "clutch_coverage": "Round excluded for incomplete/non-5v5 initial living lineup (including unknown health), BOT takeover, active-round spawn or living-player disconnect, or inconsistent death history. Disconnects after a known earlier death do not invalidate the round. KAST/survival share this coverage filter.",
    "kast": "Live kill OR valid demo assist OR alive at round decision OR enemy-caused death traded within 5s. Only reconstructible rounds. Tied trade assignments are unknown unless K, A or S independently proves success.",
    "movement": {"label": "Rifle first-shot movement-control proxy; not actual counter-strafe or weapon accuracy quality.",
                 "first_shot_gap_seconds": 0.5, "history_seconds": 0.25,
                 "low_speed_threshold_units_per_second": 80.0, "prior_moving_threshold_units_per_second": 120.0,
                 "candidate": "Grounded rifle first shot after >=0.5 s without a firearm shot, with grounded speed >120 u/s in preceding 0.25s. Pass if shot speed <=80 u/s.",
                 "limits": "Engineering thresholds, not Valve/Perfect World scores. Tick-sampled positions cannot prove opposite-key timing, inaccuracy recovery, visibility, intention or subtick shot velocity. Stationary and aerial starts not scored as failed stops."},
    "utilities": "Live throws by weapon_fire; enemy HE/inferno/molotov/incgrenade damage; Legacy blind sums retained; enemy_blind_person_seconds unions victim/round intervals and clips at round decision; unavailable without reliable decision times.",
    "sniper": ("Sniper rifles are awp and ssg08. Kills come from the death weapon, shots and hits from the same matched "
               "weapon_fire events as accuracy (>=1 same-tick enemy hurt counts once per shot). Kill share compares with the "
               "player's own enemy kills; opening kills are round-first kills made with a sniper; round share counts rounds "
               "with a sniper shot or kill over rounds played. It is a weapon-usage proxy, not a scoped-time or hold-quality measure."),
    "nulls": "Zero denominators or unreliable evidence give null, never a fabricated zero-percent skill score.",
}


def live(e):
    return (e.get("analysis_round") is not None and not e.get("post_round", False)
            and not e.get("pre_live", False))


def ratio(numerator, denominator):
    return {"numerator": numerator, "denominator": denominator,
            "value": numerator / denominator if denominator else None}


def ref(e):
    return {"event": e.get("event"), "event_index": e.get("event_index"), "tick": e["tick"],
            "round": e["analysis_round"], "game_time_seconds": e.get("game_time_seconds")}


def shot_key(e, actor):
    return e["analysis_round"], e["tick"], e[actor], weapon_name(e.get("weapon"))


def first_kills_per_round(kills):
    """每回合最早的那次击杀；同 tick 多人并列时不计，避免把同时交换当首杀。"""
    result = []
    for _, group in groupby(sorted(kills, key=lambda e: (e["analysis_round"], e["tick"])),
                            key=lambda e: e["analysis_round"]):
        group = list(group)
        if sum(e["tick"] == group[0]["tick"] for e in group) == 1:
            result.append(group[0])
    return result


def sniper_block(sid, shots, kills, openings, rounds_played, reliable=True, fire_available=True):
    """狙击枪（AWP / SSG08）单场表现：击杀、命中率、首杀与持枪回合占比。"""
    # 传进来的可能是全场事件，这里再按本人过滤一次，避免把队友的狙击数据算进来。
    sniper_shots = [s for s in shots if s.get("steamid", sid) == sid and s["weapon"] in SNIPERS]
    personal_kills = [e for e in kills if e["attacker_steamid"] == sid and score_credit(e, 'attacker')]
    sniper_kills = [e for e in personal_kills if weapon_name(e.get("weapon")) in SNIPERS]
    personal_openings = [e for e in openings if e["attacker_steamid"] == sid and score_credit(e, 'attacker')]
    sniper_openings = [e for e in personal_openings if weapon_name(e.get("weapon")) in SNIPERS]
    hits = sum(s["matched_enemy_hit"] is True for s in sniper_shots)
    used_rounds = {s["round"] for s in sniper_shots} | {e["analysis_round"] for e in sniper_kills}
    accuracy = ratio(hits, len(sniper_shots))
    accuracy["status"] = "available" if sniper_shots else "no_sniper_shots"
    if not reliable:
        accuracy["value"] = None
        accuracy["status"] = "unreliable_event_matching"
    status = "available" if sniper_shots or sniper_kills else "no_sniper_use"
    if not fire_available:
        accuracy = {"value": None, "numerator": None, "denominator": None, "status": "missing_weapon_fire_events"}
        status = "missing_weapon_fire_events"
    return {
        "status": status,
        "weapons": sorted({s["weapon"] for s in sniper_shots} | {weapon_name(e.get("weapon")) for e in sniper_kills}),
        "shots_total": len(sniper_shots) if fire_available else None, "hits_total": hits if fire_available else None, "accuracy": accuracy,
        "kills": len(sniper_kills), "kill_share": ratio(len(sniper_kills), len(personal_kills)),
        "opening_kills": len(sniper_openings), "opening_share": ratio(len(sniper_openings), len(personal_openings)),
        "headshot_kills": sum(bool(e.get("headshot")) for e in sniper_kills),
        "noscope_kills": sum(bool(e.get("noscope")) for e in sniper_kills),
        "rounds_total": len(used_rounds) if fire_available else None,
        "round_share": ratio(len(used_rounds), rounds_played) if fire_available else
                       {"value": None, "numerator": None, "denominator": None},
        "known_use_rounds": sorted(used_rounds),
    }


def parse_document_matches(document, match_id, parsed_run):
    """Accept legacy documents with missing origin fields and verify any declared origin."""
    return (isinstance(document, dict) and document.get('source_demo_sha256', match_id) == match_id
            and document.get('parsed_run', parsed_run) == parsed_run)


def stored_feature_rows(document):
    """Project old sniper blocks using explicit fire-stream coverage in their own parse."""
    rows = []
    for player in document.get('players') or []:
        sniper = player.get('sniper')
        missing = ((document.get('coverage') or {}).get('weapon_fire_event_available') is False
                   or (player.get('utility') or {}).get('throws_status') == 'missing_weapon_fire_events')
        if missing and sniper and sniper.get('status') != 'missing_weapon_fire_events':
            unknown = {'value': None, 'numerator': None, 'denominator': None}
            player = {**player, 'sniper': {**sniper, 'status': 'missing_weapon_fire_events',
                      'shots_total': None, 'hits_total': None, 'rounds_total': None, 'round_share': unknown,
                      'accuracy': {**unknown, 'status': 'missing_weapon_fire_events'}}}
        rows.append(player)
    return rows


def _verified_fire_key(key, hurt, fire):
    """A generic hurt label alone never identifies which game item was used."""
    if (fire is not None and fire.get('silenced') is True
            and HURT_ALIASES.get(key[3]) == weapon_name(fire.get('weapon'))
            and fire.get('user_team_num') in (2, 3)
            and fire['user_team_num'] == hurt.get('attacker_team_num')
            and death_key(fire) is not None and death_key(fire) == death_key(hurt, 'attacker')
            and actor_life_key(fire, 'user') == actor_life_key(hurt, 'attacker')):
        return (*key[:3], HURT_ALIASES[key[3]])
    return key


def build_shots(events, ids):
    fires = [e for e in events.get("weapon_fire", []) if live(e) and e.get("user_steamid") in ids
             and weapon_name(e.get("weapon")) in FIREARMS]
    counts, unique = Counter(), {}
    for fire in fires:
        key = shot_key(fire, "user_steamid")
        counts[key] += 1
        unique[key[:3]] = None if key[:3] in unique else fire
    hurts = defaultdict(list)
    unmatched = []
    for e in events["player_hurt"]:
        if live(e) and enemy(e) and e.get("attacker_steamid") in ids and weapon_name(e.get("weapon")) in FIREARMS:
            key = shot_key(e, "attacker_steamid")
            if e.get("enemy_damage") == 0:
                continue
            if key[3] in HURT_ALIASES and not counts[key]:
                key = _verified_fire_key(key, e, unique.get(key[:3]))
            if not finite_nonnegative(e.get("enemy_damage")):
                unmatched.append({"steamid": e["attacker_steamid"], "weapon": key[3],
                                  "reason": "missing_enemy_damage", **ref(e)})
            elif counts[key] == 1:
                hurts[key].append(e)
            else:
                unmatched.append({"steamid": e["attacker_steamid"], "weapon": key[3],
                                  "reason": "no_unique_same_tick_fire", **ref(e)})
    shots = []
    for e in fires:
        key = shot_key(e, "user_steamid")
        hits = hurts.get(key, [])
        shots.append({"steamid": e["user_steamid"], "weapon": key[3], **ref(e),
                      "bot_takeover": e.get("user_bot_takeover"),
                      "matched_enemy_hit": bool(hits) if counts[key] == 1 else None,
                      "enemy_victims": sorted({h["user_steamid"] for h in hits if h.get("user_steamid") not in (None, "0")}),
                      "enemy_damage": sum(h.get("enemy_damage", 0) for h in hits),
                      "head_hit": any(h.get("hitgroup") == "head" for h in hits),
                      "hurt_event_indices": [h["event_index"] for h in hits]})
    return shots, unmatched


def add_movement(shots, states, rounds, interval):
    """Use actual adjacent positions, rejecting gaps, teleports and partial windows."""
    policy = FEATURE_POLICY["movement"]
    grouped = defaultdict(dict)
    for state in states:
        grouped[state["steamid"]][state["tick"]] = state
    speeds = {}
    for sid, rows in grouped.items():
        for tick, state in rows.items():
            previous = rows.get(tick - 1)
            speed = None
            if previous and all(s.get(k) is not None for s in (state, previous) for k in ("X", "Y", "game_time")):
                dt = state["game_time"] - previous["game_time"]
                if interval and 0.5 * interval <= dt <= 1.5 * interval:
                    value = math.hypot(state["X"] - previous["X"], state["Y"] - previous["Y"]) / dt
                    if math.isfinite(value) and value <= 1000:
                        speed = value
            speeds[sid, tick] = speed
    freeze = {r["round"]: r["freeze_end_tick"] for r in rounds}
    previous_shot = {}
    for shot in sorted(shots, key=lambda s: (s["tick"], s["event_index"])):
        sid, tick, timestamp = shot["steamid"], shot["tick"], shot["game_time_seconds"]
        key = sid, shot["round"]
        state = grouped[sid].get(tick, {})
        if timestamp is None:
            timestamp = state.get("game_time")
        previous = previous_shot.get(key)
        first = (None if timestamp is None or (key in previous_shot and previous is None)
                 else key not in previous_shot or timestamp - previous >= policy["first_shot_gap_seconds"])
        previous_shot[key] = timestamp
        shot.update({"first_shot_in_sequence": first, "horizontal_speed": speeds.get((sid, tick)),
                     "airborne": state.get("is_airborne"), "duck_amount": state.get("duck_amount"),
                     "scoped": state.get("is_scoped"), "movement_status": "unknown_shot_interval" if first is None else "not_rifle_first_shot",
                     "stop_candidate": False, "low_speed_at_fire": None, "prior_peak_speed": None,
                     "milliseconds_since_low_speed_crossing": None})
        if shot.get('bot_takeover'):
            shot.update(horizontal_speed=None, airborne=None, duck_amount=None, scoped=None,
                        movement_status='controlled_bot_position_unavailable')
            continue
        if shot["weapon"] not in RIFLES or not first:
            continue
        if shot["airborne"] is True:
            shot["movement_status"] = "airborne"
            continue
        if not interval or timestamp is None or shot["airborne"] is None or shot["horizontal_speed"] is None:
            shot["movement_status"] = "missing_state"
            continue
        # A full contiguous 0.25-second history, restricted to the same live round.
        length = math.ceil(policy["history_seconds"] / interval)
        history = [grouped[sid].get(t) for t in range(tick - length, tick)]
        if tick - length <= freeze[shot["round"]] or any(h is None or speeds.get((sid, h["tick"])) is None for h in history):
            shot["movement_status"] = "incomplete_history"
            continue
        if any(h.get("is_airborne") is not False for h in history):
            shot["movement_status"] = "landing_or_unknown_ground"
            continue
        if not policy["history_seconds"] - interval <= timestamp - history[0]["game_time"] <= policy["history_seconds"] + interval:
            shot["movement_status"] = "incomplete_history"
            continue
        shot["prior_peak_speed"] = max(speeds[sid, h["tick"]] for h in history)
        shot["low_speed_at_fire"] = shot["horizontal_speed"] <= policy["low_speed_threshold_units_per_second"]
        shot["stop_candidate"] = shot["prior_peak_speed"] > policy["prior_moving_threshold_units_per_second"]
        shot["movement_status"] = "moved_before_shot" if shot["stop_candidate"] else "no_recent_fast_movement"
        if shot["stop_candidate"] and shot["low_speed_at_fire"]:
            window = history + [state]
            crossings = [b for a, b in zip(window, window[1:])
                         if speeds[sid, a["tick"]] > policy["low_speed_threshold_units_per_second"] >= speeds[sid, b["tick"]]]
            if crossings:
                shot["milliseconds_since_low_speed_crossing"] = (timestamp - crossings[-1]["game_time"]) * 1000
    # Only return selected-player windows, with explicit speed evidence.
    return [{**row, "horizontal_speed": speeds.get((row["steamid"], row["tick"]))} for row in states]


def build_trades(deaths):
    eligible = [e for e in deaths if live(e) and enemy(e)]
    used, pairs, ambiguous = set(), [], []
    for kill in sorted(eligible, key=lambda e: (e["tick"], e["event_index"])):
        if not score_credit(kill, 'attacker'):
            continue
        candidates = []
        for death in eligible:
            if not score_credit(death, 'user'):
                continue  # A controlled BOT is not a second personal death of its controller.
            if (death["analysis_round"] != kill["analysis_round"] or death["tick"] >= kill["tick"]
                    or death["event_index"] in used or death["attacker_steamid"] != kill["user_steamid"]
                    or death["user_team_num"] != kill["attacker_team_num"]
                    or actor_life_key(death, "attacker") != actor_life_key(kill, "user")):
                continue
            t0, t1 = death.get("game_time_seconds"), kill.get("game_time_seconds")
            if t0 is not None and t1 is not None and 0 < t1 - t0 <= FEATURE_POLICY["trade_window_seconds"]:
                candidates.append(death)
        if not candidates:
            continue
        latest_tick = max(e["tick"] for e in candidates)
        nearest = [e for e in candidates if e["tick"] == latest_tick]
        if len(nearest) != 1:
            ambiguous.append({**ref(kill), "candidate_deaths": [ref(e) for e in nearest]})
            continue
        death = nearest[0]
        used.add(death["event_index"])
        pairs.append({"round": kill["analysis_round"], "trader_steamid": kill["attacker_steamid"],
                      "traded_steamid": death["user_steamid"], "enemy_steamid": kill["user_steamid"],
                      "delay_seconds": kill["game_time_seconds"] - death["game_time_seconds"],
                      "death": ref(death), "kill": ref(kill)})
    return pairs, ambiguous


def build_clutches(rounds, snapshots, events):
    attempts, survival, excluded = [], {}, []
    for r in rounds:
        n = r["round"]
        initial = snapshots.get(r["freeze_end_tick"], {})
        teams = {side: {sid for sid, s in initial.items() if s.get("team_num") == side and (s.get("health") or 0) > 0}
                 for side in (2, 3)}
        if any(e["analysis_round"] == n for e in events.get("bot_takeover", [])):
            excluded.append({"round": n, "reason": "bot_takeover"})
            continue
        deaths = sorted([e for e in events["player_death"] if live(e) and e["analysis_round"] == n], key=lambda e: (e["tick"], e["event_index"]))
        disturbance = any(live(e) and e["analysis_round"] == n and e["tick"] > r["freeze_end_tick"]
                          for e in events.get("player_spawn", []))
        disturbance |= any(live(e) and e["analysis_round"] == n
                           and not any(d["user_steamid"] == e.get("user_steamid") and d["tick"] < e["tick"] for d in deaths)
                           for e in events.get("player_disconnect", []))
        if any(len(t) != 5 for t in teams.values()) or disturbance:
            excluded.append({"round": n, "reason": "non_5v5_start_or_spawn_disconnect"})
            continue
        local, seen, valid = [], set(), True
        for tick, grouped_deaths in groupby(deaths, key=lambda e: e["tick"]):
            group = list(grouped_deaths)
            if len({e["user_steamid"] for e in group}) != len(group):
                valid = False
                break
            for e in group:
                side, sid = e.get("user_team_num"), e.get("user_steamid")
                if side not in teams or sid not in teams[side]:
                    valid = False
                    break
                teams[side].remove(sid)
            if not valid:
                break
            for side, living in teams.items():
                opponents = teams[5 - side]
                if len(living) == 1 and opponents:
                    sid = next(iter(living))
                    if sid not in seen:
                        seen.add(sid)
                        local.append({"round": n, "steamid": sid, "opponents_on_entry": len(opponents),
                                      "entry_tick": tick, "entry_game_time_seconds": group[0].get("game_time_seconds"),
                                      "won": r["winner"] == ("T" if side == 2 else "CT"), "side": side})
        if not valid:
            excluded.append({"round": n, "reason": "inconsistent_death_history"})
            continue
        for sid in initial:
            survival[n, sid] = any(sid in t for t in teams.values())
        for attempt in local:
            attempt["alive_at_round_end"] = survival[n, attempt["steamid"]]
        attempts.extend(local)
    return attempts, survival, excluded


def finite_nonnegative(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def blind_person_seconds(blinds, rounds, events, available_events):
    """Union each victim's intervals locally; persist only aggregate and event references."""
    ends = {r['round']: next((e.get('game_time_seconds') for e in events.get('round_end', [])
                             if e['tick'] == r['end_tick']), None) for r in rounds}
    intervals = defaultdict(list)
    excluded = Counter()
    evidence = []
    for e in blinds:
        start, duration, end = e.get('game_time_seconds'), e.get('blind_duration'), ends.get(e['analysis_round'])
        victim = actor_life_key(e, 'user')
        if (not finite_nonnegative(start) or not finite_nonnegative(duration)
                or not finite_nonnegative(end) or victim in (None, '', '0') or start > end):
            excluded['missing_or_invalid_interval'] += 1
            continue
        intervals[e['analysis_round'], victim].append((start, min(start + duration, end)))
        evidence.append(ref(e))
    total = 0.0
    for spans in intervals.values():
        merged = []
        for start, end in sorted(spans):
            if merged and start <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])
        total += sum(end - start for start, end in merged)
    covered = sum(finite_nonnegative(end) for end in ends.values())
    reliable = 'player_blind' in available_events and covered == len(rounds) and not excluded and bool(rounds)
    return {'version': 'blind_union_v1', 'value': round(total, 4) if reliable else None,
            'numerator': round(total, 4) if reliable else None, 'denominator': 1 if reliable else 0,
            'unit': 'person_seconds', 'status': 'available' if reliable else 'incomplete_coverage',
            'coverage': {'rounds': covered, 'total_rounds': len(rounds), 'excluded': dict(excluded),
                         'event_available': 'player_blind' in available_events}, 'evidence': evidence,
            'limitations': '同一玩家投出的闪光按受害者去重；不同投掷者间不可相加去重；包含视力恢复尾部，不衡量战术价值'}


def personal_round_context(sid, rounds, snapshots, events, deaths, kills, survival, available_events):
    """Personal event facts only, without enemy identities, positions or per-enemy summaries."""
    openings = first_kills_per_round(kills)
    rows = []
    for r in rounds:
        n = r['round']
        own_deaths = [e for e in deaths if e['analysis_round'] == n and e.get('user_steamid') == sid
                      and score_credit(e, 'user')]
        own_opening = next((e for e in openings if e['analysis_round'] == n
                            and e.get('attacker_steamid') == sid and score_credit(e, 'attacker')), None)
        for death in own_deaths:
            fires = [e for e in events.get('weapon_fire', []) if live(e) and e['analysis_round'] == n
                           and e.get('user_steamid') == sid and e['tick'] <= death['tick']
                           and weapon_name(e.get('weapon')) in FIREARMS]
            hurts = [e for e in events.get('player_hurt', []) if live(e) and e['analysis_round'] == n
                           and e.get('attacker_steamid') == sid and e['tick'] <= death['tick'] and enemy(e)]
            prior_fires = [e for e in fires if e['tick'] < death['tick']]
            prior_hurts = [e for e in hurts if e['tick'] < death['tick']]
            damage_known = ('player_hurt' in available_events
                            and all(finite_nonnegative(e.get('enemy_damage')) for e in hurts))
            damage = sum(e['enemy_damage'] for e in prior_hurts) if damage_known else None
            same_damage = sum(e['enemy_damage'] for e in hurts if e['tick'] == death['tick']) if damage_known else None
            same_shots = len(fires) - len(prior_fires)
            state = 'unknown'
            if 'weapon_fire' in available_events and damage_known:
                if damage > 0:
                    state = 'dealt_damage'
                elif not same_damage and (prior_fires or not same_shots):
                    state = 'fired_no_damage' if prior_fires else 'no_fire_no_damage'
            initial = snapshots.get(r['freeze_end_tick'], {})
            side = initial.get(sid, {}).get('team_num')
            living = None
            if (n, sid) in survival and side in (2, 3):
                dead = {e.get('user_steamid') for e in deaths if e['analysis_round'] == n and e['tick'] < death['tick']}
                living = {'teammates_including_self': sum(s.get('team_num') == side and who not in dead for who, s in initial.items()),
                          'opponents': sum(s.get('team_num') == 5 - side and who not in dead for who, s in initial.items())}
            planted = None
            if 'bomb_planted' in available_events:
                planted = any(live(e) and e['analysis_round'] == n and e['tick'] < death['tick']
                              for e in events.get('bomb_planted', []))
            rows.append({'round': n, 'kind': 'death', 'event': ref(death), 'firing_damage_state': state,
                         'firearm_shots_before_death': len(prior_fires) if 'weapon_fire' in available_events else None,
                         'enemy_damage_before_death': damage, 'same_tick_enemy_damage': same_damage,
                         'same_tick_firearm_shots': same_shots if 'weapon_fire' in available_events else None,
                         'living_before_tick': living,
                         'bomb_planted_before_tick': planted,
                         'evidence': [ref(e) for e in fires + hurts]})
        if own_opening:
            t0 = own_opening.get('game_time_seconds')
            later_deaths = [e for e in own_deaths if enemy(e) and e['tick'] > own_opening['tick']]
            timed = finite_nonnegative(t0) and all(finite_nonnegative(e.get('game_time_seconds')) for e in later_deaths)
            returned = [e for e in later_deaths if timed
                        and 0 < e['game_time_seconds'] - t0 <= FEATURE_POLICY['trade_window_seconds']]
            side = own_opening.get('attacker_team_num')
            rows.append({'round': n, 'kind': 'opening_kill', 'event': ref(own_opening),
                         'died_within_5_seconds': bool(returned) if timed else None,
                         'round_won': r.get('winner') == ('T' if side == 2 else 'CT') if side in (2, 3) and r.get('winner') in ('T', 'CT') else None,
                         'evidence': [ref(e) for e in returned]})
    no_damage = sum(row.get('firing_damage_state') in ('fired_no_damage', 'no_fire_no_damage') for row in rows)
    covered_deaths = sum(row['kind'] == 'death' and row.get('firing_damage_state') != 'unknown' for row in rows)
    return {'version': 'personal_round_context_v2', 'events': rows,
            'death_facts': {**ratio(no_damage, covered_deaths),
                            'definition': '本回合截至阵亡未造成敌伤的阵亡次数 / 开火与伤害事件完整的本人阵亡次数'},
            'limitations': '死前开火及敌伤严格早于阵亡 tick，同 tick 单列，可能改变分类时排除；未开枪不等于失误，道具伤害也计入；同 tick 人数取事件组之前，下包同 tick 不判先后；BOT 回合人数不可用；首杀后五秒内被敌人击杀仅表示时间关系'}


def scoreboard_headshots(player, deaths):
    """Use the same credited kills as the scoreboard, including the round-end interval."""
    kills = [e for e in deaths if e.get('analysis_round') is not None
             and e.get('attacker_steamid') == player['steamid'] and enemy(e) and score_credit(e, 'attacker')]
    total = player.get('k', len(kills))
    if total != len(kills) or any(type(e.get('headshot')) is not bool for e in kills):
        return {'version': HEADSHOT_VERSION, 'numerator': None, 'denominator': total, 'value': None,
                'status': 'incomplete_kill_evidence'}
    return {'version': HEADSHOT_VERSION, **ratio(sum(e['headshot'] for e in kills), total)}


def build_features(players, rounds, snapshots, events, shots, movement_info, unmatched_hits, available_events=None):
    available_events = set(events) if available_events is None else available_events
    ids = {p["steamid"] for p in players}
    deaths = [e for e in events["player_death"] if live(e)]
    kills = [e for e in deaths if enemy(e)]
    trades, trade_ambiguities = build_trades(deaths)
    opening = first_kills_per_round(kills)
    missing_trade_times = any(e.get("game_time_seconds") is None for e in kills)
    clutches, survival, excluded_rounds = build_clutches(rounds, snapshots, events)
    ambiguous_deaths = {d['event_index'] for match in trade_ambiguities for d in match['candidate_deaths']}
    ambiguous_kills = {match['event_index'] for match in trade_ambiguities}
    result = []
    for player in players:
        sid = player["steamid"]
        personal_kills = [e for e in kills if e["attacker_steamid"] == sid and score_credit(e, 'attacker')]
        personal_deaths = [e for e in kills if e["user_steamid"] == sid and score_credit(e, 'user')]
        personal_shots = [s for s in shots if s["steamid"] == sid]
        unmatched = [e for e in unmatched_hits if e["steamid"] == sid]
        ambiguous_shots = sum(s["matched_enemy_hit"] is None for s in personal_shots)
        accuracy = ratio(sum(s["matched_enemy_hit"] is True for s in personal_shots), len(personal_shots))
        accuracy["status"] = "available" if personal_shots else "no_shots"
        if "weapon_fire" not in available_events:
            accuracy["status"] = "missing_weapon_fire_events"
        if unmatched or ambiguous_shots:
            accuracy["value"] = None
            accuracy["status"] = "unreliable_event_matching"
        accuracy.update({"unmatched_firearm_hurt_events": len(unmatched), "ambiguous_shots": ambiguous_shots})
        per_weapon = {}
        for weapon in sorted({s["weapon"] for s in personal_shots}):
            subset = [s for s in personal_shots if s["weapon"] == weapon]
            per_weapon[weapon] = ratio(sum(s["matched_enemy_hit"] is True for s in subset), len(subset))
            if any(s["matched_enemy_hit"] is None for s in subset) or any(e.get("weapon") == weapon for e in unmatched):
                per_weapon[weapon]["value"] = None
        first = [s for s in personal_shots if s["weapon"] in RIFLES and s["first_shot_in_sequence"]]
        candidates = [s for s in first if s["stop_candidate"]]
        measured = [s for s in first if s["low_speed_at_fire"] is not None]
        speeds = [s["horizontal_speed"] for s in first if s["horizontal_speed"] is not None]
        delays = [s["milliseconds_since_low_speed_crossing"] for s in candidates if s["milliseconds_since_low_speed_crossing"] is not None]
        own_trades = [t for t in trades if t["trader_steamid"] == sid]
        traded_deaths = [t for t in trades if t["traded_steamid"] == sid]
        unknown_deaths = [e for e in personal_deaths if e["event_index"] in ambiguous_deaths]
        unknown_rounds = {e["analysis_round"] for e in unknown_deaths}
        confirmed_trades = len(own_trades) + sum(e["event_index"] in ambiguous_kills for e in personal_kills)
        attempts = [c for c in clutches if c["steamid"] == sid]
        kast_rounds = []
        for r in rounds:
            n = r["round"]
            if (n, sid) not in survival:
                continue
            k = any(e["analysis_round"] == n for e in personal_kills)
            a = any(e["analysis_round"] == n and credited_assist(e, sid) for e in deaths)
            t = any(e["round"] == n for e in traded_deaths)
            if not t and n in unknown_rounds:
                t = None
            kast_rounds.append({"round": n, "kill": k, "assist": a, "survived": survival[n, sid], "traded": t,
                                "kast": k or a or survival[n, sid] or t})
        hurts = [e for e in events["player_hurt"] if live(e) and e.get("attacker_steamid") == sid]
        fires = [e for e in events.get("weapon_fire", []) if live(e) and e.get("user_steamid") == sid]
        blinds = [e for e in events.get("player_blind", []) if live(e) and e.get("attacker_steamid") == sid and (e.get("blind_duration") or 0) > 0]
        enemy_blinds = [e for e in blinds if enemy(e)]
        friend_blinds = [e for e in blinds if e.get("attacker_team_num") == e.get("user_team_num")]
        equipment = [{"round": r["round"], "side": s["team_num"], "balance": s.get("balance"),
                      "equipment_value": s.get("current_equip_value"), "armor": s.get("armor_value"),
                      "helmet": s.get("has_helmet"), "defuser": s.get("has_defuser"), "inventory": s.get("inventory")}
                     for r in rounds if (s := snapshots.get(r["freeze_end_tick"], {}).get(sid)) is not None]
        opening_kills = sum(e["attacker_steamid"] == sid and score_credit(e, 'attacker') for e in opening)
        opening_deaths = sum(e["user_steamid"] == sid and score_credit(e, 'user') for e in opening)
        histogram = Counter(Counter(e["analysis_round"] for e in personal_kills).values())
        trade_rate = ratio(confirmed_trades, len(personal_kills))
        traded_rate = ratio(len(traded_deaths), len(personal_deaths) - len(unknown_deaths))
        traded_rate["ambiguous_deaths"] = len(unknown_deaths)
        evaluable = [k for k in kast_rounds if k["kast"] is not None]
        kast = ratio(sum(k["kast"] for k in evaluable), len(evaluable))
        for metric in (trade_rate, traded_rate, kast):
            metric["version"] = "trade_assignment_v2"
        played = player.get("rounds_played", len(rounds))
        kast['coverage'] = {'valid_rounds': len(evaluable), 'total_rounds': played,
                            'ambiguous_trade_rounds': [k["round"] for k in kast_rounds if k["kast"] is None],
                            'value': len(evaluable) / played if played else None}
        if missing_trade_times:
            for metric in (trade_rate, traded_rate, kast):
                metric["value"] = None
                metric["status"] = "missing_trade_event_times"
        result.append({"steamid": sid, "name": player["name"], "status": player["status"],
            "headshot_rate": scoreboard_headshots(player, events["player_death"]),
            "accuracy": accuracy, "accuracy_by_weapon": per_weapon,
            "rifle_first_shot_movement": {"status": "proxy", "first_shots": len(first), "measured_first_shots": len(measured),
                "low_speed_first_shot_rate": ratio(sum(s["low_speed_at_fire"] is True for s in measured), len(measured)),
                "moving_start_low_speed_rate": ratio(sum(s["low_speed_at_fire"] is True for s in candidates), len(candidates)),
                "median_first_shot_speed": median(speeds) if speeds else None,
                "mean_delay_after_low_speed_crossing_ms": mean(delays) if delays else None,
                "status_counts": dict(Counter(s["movement_status"] for s in first)), "sampling": movement_info},
            "trade_kill_rate": trade_rate,
            "traded_death_rate": traded_rate,
            "mean_trade_delay_seconds": mean(t["delay_seconds"] for t in own_trades) if own_trades else None,
            "clutch_success_rate": ratio(sum(c["won"] for c in attempts), len(attempts)),
            "clutches_by_size": {f"1v{n}": ratio(sum(c["won"] for c in attempts if c["opponents_on_entry"] == n), sum(c["opponents_on_entry"] == n for c in attempts)) for n in range(1, 6)},
            "kast": kast,
            "survival_rate": ratio(sum(k["survived"] for k in kast_rounds), len(kast_rounds)),
            "opening_duel_win_rate": ratio(opening_kills, opening_kills + opening_deaths),
            "sniper": {**sniper_block(sid, personal_shots, personal_kills, opening, player.get("rounds_played", len(rounds)),
                                   reliable=not any(s["weapon"] in SNIPERS and s["matched_enemy_hit"] is None
                                                    for s in personal_shots)
                                   and not any(e.get("weapon") in SNIPERS for e in unmatched),
                                   fire_available="weapon_fire" in available_events),
                      "known_enemy_damage": sum(e["enemy_damage"] for e in hurts if weapon_name(e.get("weapon")) in SNIPERS
                                               and enemy(e) and finite_nonnegative(e.get("enemy_damage")))},
            "multikill_rounds": {str(n): histogram[n] for n in range(2, 6)},
            "utility": {"throws_status": "available" if "weapon_fire" in available_events else "missing_weapon_fire_events",
                        "throws": dict(Counter(weapon_name(e.get("weapon")) for e in fires if weapon_name(e.get("weapon")) in UTILITY)),
                        "enemy_damage": sum(e.get("enemy_damage", 0) for e in hurts if weapon_name(e.get("weapon")) in {"hegrenade", "inferno", "molotov", "incgrenade"}),
                        "enemy_blind_person_seconds": blind_person_seconds([e for e in events.get('player_blind', []) if live(e)
                            and e.get('attacker_steamid') == sid and enemy(e)], rounds, events, available_events),
                        "enemy_blind_events": len(enemy_blinds) if 'player_blind' in available_events else None,
                        "enemy_blind_seconds_sum": sum(e["blind_duration"] for e in enemy_blinds) if 'player_blind' in available_events else None,
                        "friendly_or_self_blind_events": len(friend_blinds) if 'player_blind' in available_events else None,
                        "friendly_or_self_blind_seconds_sum": sum(e["blind_duration"] for e in friend_blinds) if 'player_blind' in available_events else None},
            "personal_round_context": personal_round_context(sid, rounds, snapshots, events, deaths, kills, survival, available_events),
            "economy_by_round": equipment, "kast_by_round": kast_rounds,
            "evidence": {"trades": own_trades, "traded_deaths": traded_deaths, "clutches": attempts,
                         "unmatched_firearm_hurts": unmatched,
                         "moving_first_shot_examples": [s for s in candidates if s["low_speed_at_fire"] is False][:3]},
        })
    return {"schema_version": 1, "policy": FEATURE_POLICY, "players": result,
            "coverage": {"clutch_kast_excluded_rounds": excluded_rounds, "ambiguous_trade_matches": trade_ambiguities,
                         "bot_takeover_rounds": sorted({e['analysis_round'] for e in events.get('bot_takeover', []) if e.get('analysis_round') is not None}),
                         "weapon_fire_event_available": "weapon_fire" in available_events,
                         "missing_trade_event_times": missing_trade_times,
                         "unknown_weapon_fire_counts": dict(Counter(weapon_name(e.get("weapon")) for e in events.get("weapon_fire", [])
                             if live(e) and e.get("user_steamid") in ids and weapon_name(e.get("weapon")) not in FIREARMS | UTILITY | {"taser"}
                             and not weapon_name(e.get("weapon")).startswith("knife")))}}
