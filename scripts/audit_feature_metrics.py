"""Read-only audit of selected parse metrics and optional isolated demo reparses."""
import argparse
from collections import Counter, defaultdict
import json
import math
from pathlib import Path
from statistics import mean, median
import sys

PROJECT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT / "src"), str(PROJECT)]

import pyarrow.parquet as pq

from cs2_coach.analysis import (assist_candidate, credited_assist, enemy_event, index_snapshots,
                                score_credit, validated_manifest)
from cs2_coach.coordination import SIDECAR as COORDINATION, derive_coordination
from cs2_coach.engagement_roles import SIDECAR as ENGAGEMENT, derive_engagements
from cs2_coach.features import (RIFLES, SNIPERS, add_movement, blind_person_seconds, build_features,
                                build_shots, finite_nonnegative, first_kills_per_round, live,
                                parse_document_matches, personal_round_context, ratio, sniper_block,
                                weapon_name)
from cs2_coach.heatmap import SIDECAR as HEATMAP, heat_points, layer_of, radar_xy
from cs2_coach.spatial_roles import SIDECAR as SPATIAL, derive_positions
from cs2_coach.splits import LIVE_KDA_FIELDS, derive_splits
from cs2_coach.utility_traces import (SIDECAR as UTILITY, assign_effects, detonation_points,
                                     impact_of, smoke_windows)
from scripts._selected_runs import complete_event_stream, saved_event_rows, selected_run
from scripts.recover_archived_metrics import verify_reparse


FEATURES = "coaching_features.json"
DOCUMENTS = (FEATURES, COORDINATION, ENGAGEMENT, SPATIAL, HEATMAP, UTILITY)
EVENTS = (
    "player_death", "player_hurt", "weapon_fire", "player_blind", "round_end", "bomb_planted",
    "bot_takeover", "player_spawn", "player_disconnect", "smokegrenade_detonate",
    "smokegrenade_expired", "hegrenade_detonate", "flashbang_detonate", "inferno_startburn",
)
# These use target-team events/snapshots. Whole-team survival, all-player plant
# context, and opponents-on-entry are deliberately excluded from this replay.
TEAM_FEATURES = (
    "headshot_rate", "accuracy", "accuracy_by_weapon", "opening_duel_win_rate", "sniper",
    "multikill_rounds", "utility", "economy_by_round", "trade_kill_rate",
    "traded_death_rate", "mean_trade_delay_seconds",
)


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def equal(left, right):
    if type(left) in (float, int) and type(right) in (float, int):
        return math.isclose(left, right, rel_tol=1e-10, abs_tol=1e-10)
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(equal(left[k], right[k]) for k in left)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(equal(a, b) for a, b in zip(left, right))
    return left == right and type(left) is type(right)


def rows_by_account(document):
    rows = document["players"]
    return {row["steamid"]: row for row in rows} if isinstance(rows, list) else rows


def evidence_key(point):
    return point["steamid"], point["kind"], point["side"], point["round"], point["tick"], point.get("weapon")


def flat_ratios(value, path=()):
    if isinstance(value, dict):
        if {"numerator", "denominator", "value"} <= value.keys():
            yield path, value
        else:
            for key, part in value.items():
                yield from flat_ratios(part, (*path, key))


class Audit:
    def __init__(self):
        self.counts = Counter()
        self.versions = defaultdict(Counter)
        self.checks = defaultdict(Counter)
        self.matches = defaultdict(set)
        self.match = ""

    def check(self, key, result):
        state = "unavailable" if result is None else "ok" if result else "different"
        self.checks[key][state] += 1
        if state == "different":
            self.matches[key].add(self.match)

    def compare(self, key, actual, expected):
        self.check(key, equal(actual, expected))

    def result(self):
        return {
            "counts": dict(sorted(self.counts.items())),
            "versions": {key: dict(sorted(counts.items())) for key, counts in sorted(self.versions.items())},
            "checks": {key: {**counts, "different_matches": len(self.matches[key])}
                       for key, counts in sorted(self.checks.items())},
        }


def movement_summary(shots):
    first = [row for row in shots if row["weapon"] in RIFLES and row["first_shot_in_sequence"]]
    measured = [row for row in first if row["low_speed_at_fire"] is not None]
    candidates = [row for row in first if row["stop_candidate"]]
    speeds = [row["horizontal_speed"] for row in first if row["horizontal_speed"] is not None]
    delays = [row["milliseconds_since_low_speed_crossing"] for row in candidates
              if row["milliseconds_since_low_speed_crossing"] is not None]

    def rate(rows):
        hits = sum(row["low_speed_at_fire"] is True for row in rows)
        return {"numerator": hits, "denominator": len(rows), "value": hits / len(rows) if rows else None}

    return {"first_shots": len(first), "measured_first_shots": len(measured),
            "low_speed_first_shot_rate": rate(measured), "moving_start_low_speed_rate": rate(candidates),
            "median_first_shot_speed": median(speeds) if speeds else None,
            "mean_delay_after_low_speed_crossing_ms": mean(delays) if delays else None,
            "status_counts": dict(Counter(row["movement_status"] for row in first))}


def verified_event_scope(rows, rounds, *, allow_freeze=False):
    if rows is None:
        return None
    output = []
    for row in rows:
        number, tick = row.get("analysis_round"), row.get("tick")
        pre_live = row.get("pre_live")
        if (type(tick) is not int or (pre_live is not None and type(pre_live) is not bool)
                or type(row.get("post_round")) is not bool):
            return None
        if number is None:
            # A freeze death rolled back on reconnect is intentionally
            # unassigned. Keep it out of both ledgers.
            if row["post_round"] or (pre_live and (not allow_freeze or not any(
                    r["start_tick"] <= tick < r["freeze_end_tick"] for r in rounds.values()))):
                return None
            output.append(row)
            continue
        if type(number) is not int or number not in rounds:
            return None
        r = rounds[number]
        if pre_live is True:
            if not allow_freeze or row["post_round"] or not r["start_tick"] <= tick < r["freeze_end_tick"]:
                return None
        elif not (r["freeze_end_tick"] <= tick < r["stop_tick_exclusive"]
                  and row["post_round"] is (tick > r["end_tick"])):
            return None
        output.append({**row, "pre_live": False} if pre_live is None else row)
    return output


def lives_are_verifiable(events, manifest, document, ids):
    coverage = (manifest.get("feature_coverage") or {}, document.get("coverage") or {})
    saw_takeover = False
    roles = (("user", "deaths_total"), ("attacker", "kills_total"), ("assister", "assists_total"))
    for name, stream in events.items():
        for row in stream or []:
            if row["analysis_round"] is None:
                continue
            for role, field in roles:
                sid, team = row.get(f"{role}_steamid"), row.get(f"{role}_team_num")
                if sid in (None, "0") and team in (2, 3):
                    proof = row.get(f"{role}_bot_entity") or {}
                    if (not all(type(proof.get(key)) is int for key in
                                ("pawn_handle", "entity_id", "entity_serial", "health_before", "health_after"))
                            or proof["pawn_handle"] & 0x3FFF != proof["entity_id"]
                            or proof.get("tick") != row["tick"] or proof.get("before_tick") != row["tick"] - 1
                            or proof.get("team_num") != team):
                        return False
                take = row.get(f"{role}_bot_takeover")
                if take is None:
                    continue
                saw_takeover = True
                if (not all(type(take.get(key)) is int for key in ("tick", "pawn_handle", "health"))
                        or take["tick"] > row["tick"] or not 0 < take["health"] <= 100
                        or take.get("original_pawn_handle") == take["pawn_handle"]
                        or take.get("team_num", team) != team):
                    return False
                if name != "player_death" or sid not in ids:
                    continue
                eligible = (role == "user" or (role == "attacker" and enemy_event(row))
                            or (role == "assister" and assist_candidate(row, sid)))
                credit = (row.get("bot_score_credit") or {}).get(role)
                if not eligible and credit is False:
                    continue
                proof = (row.get("bot_score_evidence") or {}).get(role) or {}
                if (type(credit) is not bool or proof.get("field") != field or proof.get("tick") != row["tick"]
                        or not all(type(proof.get(key)) is int for key in ("before", "after", "group_events"))
                        or not 0 <= proof["before"] <= proof["after"] or proof["group_events"] < 1
                        or proof["after"] - proof["before"] != (proof["group_events"] if credit else 0)):
                    return False
    return saw_takeover or not any(source.get("bot_takeover_rounds") for source in coverage)


def recover_death_ledger(deaths, ids):
    all_kda, live_kda = defaultdict(Counter), defaultdict(Counter)
    for row in deaths:
        number = row["analysis_round"]
        if number is None:
            continue
        attacker, user, assister = (row.get(f"{role}_steamid") for role in ("attacker", "user", "assister"))
        credits = (
            ("k", attacker, enemy_event(row) and score_credit(row, "attacker")),
            ("d", user, score_credit(row, "user")),
            ("a", assister, credited_assist(row, assister)),
        )
        for metric, sid, credited in credits:
            if sid in ids and credited:
                all_kda[sid, number][metric] += 1
                if live(row):
                    live_kda[sid, number][metric] += 1
    return all_kda, live_kda


def recover_damage_ledger(hurts, ids):
    all_damage, live_damage = defaultdict(Counter), defaultdict(Counter)
    invalid = set()
    for row in hurts:
        sid, number = row.get("attacker_steamid"), row["analysis_round"]
        if sid not in ids or number is None or not enemy_event(row):
            continue
        value, before, raw = (row.get(key) for key in ("enemy_damage", "health_before", "dmg_health"))
        if not all(finite_nonnegative(item) for item in (value, before, raw)) or value != min(before, raw):
            invalid.add(sid)
            continue
        all_damage[sid][number] += value
        if live(row):
            live_damage[sid][number] += value
    return all_damage, live_damage, invalid


def preserve_context_facts(previous, rebuilt):
    """Preserve previously recorded full-demo facts on the exact same event."""
    def identity(row):
        event = row.get("event") or {}
        return row.get("kind"), row.get("round"), event.get("event_index"), event.get("tick")

    old = {identity(row): row for row in (previous or {}).get("events", [])}
    current = {identity(row): row for row in rebuilt["events"]}
    if not old.keys() <= current.keys():
        return None
    for key, row in current.items():
        for field in ("living_before_tick", "bomb_planted_before_tick"):
            if row.get(field) is None and (old.get(key) or {}).get(field) is not None:
                row[field] = old[key][field]
    return rebuilt


def recover_feature_updates(run, manifest):
    """Return verified per-account feature replacements and aggregate coverage, without writing.

    Caller selects the archive run and persists any desired overlay. This verifies
    source/run binding, target-team event counts, combat boundaries and per-round
    totals before reconstructing statistics. Split buckets are made from the live
    ledger; the older K/D/A columns include actions after the decision.
    The unmatched-firearm list is the replacement for that evidence child only.
    """
    run = Path(run)
    coverage = Counter()
    document = load(run / FEATURES)
    match_id = run.parent.name
    if (not validated_manifest(manifest, match_id)
            or (manifest.get("source") or {}).get("demo_sha256") != match_id
            or manifest.get("run_id") != run.name or not parse_document_matches(document, match_id, run.name)):
        return {}, {"source_unverified": 1}
    saved = rows_by_account(document)
    players = {row["steamid"]: row for row in load(run / "players.json") if row["status"] == "present"}
    ids = set(players)
    rounds = load(run / "match.json")["rounds"]
    by_round = {row["round"]: row for row in rounds}
    raw = {}
    for key in ("player_death", "player_hurt", "weapon_fire"):
        recorded = saved_event_rows(run, manifest, key)
        raw[key] = verified_event_scope(recorded, by_round, allow_freeze=key == "player_death")
        if recorded is not None and raw[key] is None:
            coverage[f"{key}_scope_unverified"] += 1
    if not lives_are_verifiable(raw, manifest, document, ids):
        return {}, {**coverage, "unverified_actor_life": 1}
    death, hurt, fire = (raw[key] for key in ("player_death", "player_hurt", "weapon_fire"))
    blind = verified_event_scope(saved_event_rows(run, manifest, "player_blind"), by_round)
    ends = saved_event_rows(run, manifest, "round_end")
    complete_ends = ends is not None and complete_event_stream(manifest, "round_end", len(ends))
    plant = verified_event_scope(saved_event_rows(run, manifest, "bomb_planted"), by_round)
    complete_plant = plant is not None and complete_event_stream(manifest, "bomb_planted", len(plant))
    ledger = defaultdict(list)
    for row in pq.read_table(run / "player_rounds.parquet").to_pylist():
        if row["steamid"] in ids:
            ledger[row["steamid"]].append(row)
    all_kda, live_kda = recover_death_ledger(death or [], ids)
    all_damage, live_damage, invalid_damage = recover_damage_ledger(hurt or [], ids)
    kills = [row for row in death or [] if live(row) and enemy_event(row)]
    opening = first_kills_per_round(kills)
    first_kills, first_deaths = Counter(), Counter()
    for event in opening:
        for counter, role in ((first_kills, "attacker"), (first_deaths, "user")):
            if score_credit(event, role):
                counter[event[f"{role}_steamid"], event["analysis_round"]] += 1
    fires_available = (fire is not None and (
        (document.get("coverage") or {}).get("weapon_fire_event_available") is True
        or (manifest.get("feature_coverage") or {}).get("weapon_fire_event_available") is True)
        and all((source or {}).get("weapon_fire_event_available") is not False
                for source in (document.get("coverage"), manifest.get("feature_coverage"))))
    shots_by_account, unmatched_by_account = defaultdict(list), defaultdict(list)
    if fires_available and hurt is not None:
        shots, unmatched = build_shots({"weapon_fire": fire, "player_hurt": hurt}, ids)
        for shot in shots:
            shots_by_account[shot["steamid"]].append(shot)
        for hit in unmatched:
            unmatched_by_account[hit["steamid"]].append(hit)

    # Determine the actual team side from every participant before filtering
    # down to the accounts with independently verified scoring and damage.
    recorded_sides = defaultdict(set)
    for rows in ledger.values():
        for row in rows:
            recorded_sides[row["round"]].add(row["side"])
    sides_complete = all(recorded_sides[n] in ({"T"}, {"CT"}) for n in by_round)
    verified_split_rows, updates = [], {}
    for sid, player in players.items():
        old = saved.get(sid)
        rows = ledger[sid]
        numbers = {row["round"] for row in rows}
        if (old is None or not rows or len(numbers) != len(rows) or len(rows) != player.get("rounds_played")
                or not numbers <= by_round.keys()):
            coverage["player_rounds_unverified"] += 1
            continue
        old_kda_verified = (death is not None and
                            all(all(all_kda[sid, row["round"]][k] == row.get(k) for k in "kda") for row in rows)
                            and all((who != sid or number in numbers) for who, number in all_kda)
                            and all(sum(row[k] for row in rows) == player.get(k) for k in "kda"))
        damage_verified = (hurt is not None and sid not in invalid_damage and
                           all(all_damage[sid][row["round"]] == row.get("damage") for row in rows)
                           and all_damage[sid].keys() <= numbers
                           and sum(all_damage[sid].values()) == player.get("damage"))
        opening_verified = (old_kda_verified and all(
            first_kills[sid, row["round"]] == row.get("opening_kills")
            and first_deaths[sid, row["round"]] == row.get("opening_deaths") for row in rows))
        if not old_kda_verified:
            coverage["kda_ledger_unverified"] += 1
        if not damage_verified:
            coverage["damage_ledger_unverified"] += 1
        if not opening_verified:
            coverage["opening_ledger_unverified"] += 1
        fields = {}
        if fires_available and damage_verified:
            shots, unmatched = shots_by_account[sid], unmatched_by_account[sid]
            uncertain = sum(shot["matched_enemy_hit"] is None for shot in shots)
            accuracy = ratio(sum(shot["matched_enemy_hit"] is True for shot in shots), len(shots))
            accuracy["status"] = "available" if shots else "no_shots"
            if uncertain or unmatched:
                accuracy.update(value=None, status="unreliable_event_matching")
            accuracy.update(ambiguous_shots=uncertain, unmatched_firearm_hurt_events=len(unmatched))
            per_weapon = {}
            unmatched_weapons = {hit["weapon"] for hit in unmatched}
            for weapon in sorted({shot["weapon"] for shot in shots}):
                subset = [shot for shot in shots if shot["weapon"] == weapon]
                row = ratio(sum(shot["matched_enemy_hit"] is True for shot in subset), len(subset))
                if weapon in unmatched_weapons or any(shot["matched_enemy_hit"] is None for shot in subset):
                    row["value"] = None
                per_weapon[weapon] = row
            fields.update(accuracy=accuracy, accuracy_by_weapon=per_weapon, unmatched_firearm_hurts=unmatched)
            coverage["shooting_verified"] += 1
            if old_kda_verified and opening_verified:
                own_sniper_kills = [event for event in kills if event.get("attacker_steamid") == sid
                                    and weapon_name(event.get("weapon")) in SNIPERS]
                if all(type(event.get(key)) is bool for event in own_sniper_kills for key in ("headshot", "noscope")):
                    sniper = sniper_block(sid, shots, kills, opening, len(rows),
                                          reliable=not (unmatched_weapons & SNIPERS)
                                          and not any(shot["weapon"] in SNIPERS and shot["matched_enemy_hit"] is None
                                                      for shot in shots))
                    sniper["known_enemy_damage"] = sum(
                        event["enemy_damage"] for event in hurt if live(event)
                        and event.get("attacker_steamid") == sid and enemy_event(event)
                        and weapon_name(event.get("weapon")) in SNIPERS)
                    fields["sniper"] = sniper
                    coverage["sniper_verified"] += 1
        else:
            coverage["shooting_stream_unverified"] += 1
        if old_kda_verified and damage_verified and opening_verified and sides_complete:
            for row in rows:
                number = row["round"]
                verified_split_rows.append({
                    **row, **{f"live_{key}": live_kda[sid, number][key] for key in "kda"},
                    "live_damage": live_damage[sid][number], "opening_kills": first_kills[sid, number],
                })
            coverage["splits_verified"] += 1
        if old_kda_verified and damage_verified and opening_verified and fires_available:
            available = {"weapon_fire", "player_hurt"}
            if complete_plant:
                available.add("bomb_planted")
            rebuilt_context = personal_round_context(
                sid, rounds, {}, {"weapon_fire": fire, "player_hurt": hurt, "bomb_planted": plant or []},
                [row for row in death if live(row)], kills, {}, available)
            previous_context = old.get("personal_round_context")
            context = preserve_context_facts(previous_context, rebuilt_context)
            if context is not None:
                fields["personal_round_context"] = context
                coverage["personal_round_context_verified"] += 1
            else:
                coverage["personal_round_context_unverified"] += 1
        old_utility = old.get("utility") or {}
        if (blind is not None and complete_ends and old_utility.get("enemy_blind_events") is not None
                and "enemy_blind_person_seconds" not in old_utility):
            thrown = [row for row in blind if live(row) and row.get("attacker_steamid") == sid]
            enemy_blinks = [row for row in thrown if enemy_event(row)]
            known_enemy_blinks = sum(finite_nonnegative(row.get("blind_duration")) and row["blind_duration"] > 0
                                     for row in enemy_blinks)
            if (known_enemy_blinks == old_utility["enemy_blind_events"]
                    and lives_are_verifiable({"player_blind": thrown}, {}, {}, ids)):
                union = blind_person_seconds(enemy_blinks, rounds, {"round_end": ends}, {"player_blind"})
                if union["status"] == "available":
                    fields["utility"] = {**old_utility, "enemy_blind_person_seconds": union}
                    coverage["flash_person_seconds_verified"] += 1
        if fields:
            updates[sid] = fields
    if verified_split_rows and {row["round"] for row in verified_split_rows} == by_round.keys():
        valid_ids = {row["steamid"] for row in verified_split_rows}
        splits = derive_splits(verified_split_rows, rounds, valid_ids)
        for sid in valid_ids:
            updates.setdefault(sid, {})["splits"] = splits[sid]
    elif verified_split_rows:
        coverage["split_side_unverified"] = coverage.pop("splits_verified")
    return updates, dict(coverage)


def audit_pair_invariants(audit, document, ids):
    players = rows_by_account(document)
    for sid, row in players.items():
        audit.check("coordination.pair_members", set(row["pairs"]) == ids - {sid})
        for mate, pair in row["pairs"].items():
            reciprocal = players.get(mate, {}).get("pairs", {}).get(sid)
            if reciprocal is None:
                continue
            audit.counts["directional_pairs"] += 1
            audit.check("coordination.crossfire_unknown", pair["space"]["crossfire_angle_events"] is None)
            for group in ("two_v_n", "economy"):
                audit.compare(f"coordination.reciprocal.{group}", pair[group], reciprocal[group])
            for key in ("median_distance_units", "focus_fire_events", "synchronized_advances"):
                audit.compare(f"coordination.reciprocal.space.{key}", pair["space"][key], reciprocal["space"][key])
            given = pair["trade"]["mate_died_i_traded"]
            taken = reciprocal["trade"]["i_died_mate_traded"]
            audit.check("coordination.reciprocal.trade", all(given[k] == taken[k] for k in ("opportunities", "successes")))
            audit.check("coordination.reciprocal.flash",
                        pair["flash"]["i_flashed_for_mate_kill"] == reciprocal["flash"]["mate_flashed_for_my_kill"])
            audit.check("coordination.reciprocal.utility",
                        pair["utility"]["my_utility_then_mate_kill"] == reciprocal["utility"]["mate_utility_then_my_kill"])
            shared, reverse = pair["shared_kills"], reciprocal["shared_kills"]
            audit.check("coordination.reciprocal.shared",
                        shared["i_finished"] == reverse["mate_finished"]
                        and shared["i_finished"] + shared["mate_finished"] == shared["total"])


def audit_sidecars(audit, documents, events, rounds, match, ids, tracked, raw_positions, feature_rows,
                   manifest):
    available_streams = manifest.get("event_counts") or {}
    bot_rounds = {event["analysis_round"] for event in events["bot_takeover"]
                  if event.get("analysis_round") is not None and event.get("user_steamid") in ids}
    bot_known = "bot_takeover" in available_streams or (
        (manifest.get("feature_coverage") or {}).get("bot_takeover_rounds") == [])
    rounds_clean = [row for row in rounds if row["round"] not in bot_rounds]
    events_clean = {key: [event for event in rows if event.get("analysis_round") not in bot_rounds]
                    for key, rows in events.items()}

    heat = documents[HEATMAP]
    expected = Counter(map(evidence_key, heat_points(events["player_death"], ids)))
    actual = Counter()
    for sid, points in rows_by_account(heat).items():
        for point in points:
            audit.counts["heatmap_points"] += 1
            actual[evidence_key(point)] += 1
            audit.check("heatmap.point_coordinates", all(0 <= point[key] <= 1 for key in ("x", "y")))
            audit.check("heatmap.point_owner", sid == point["steamid"] and sid in ids)
    audit.check("heatmap.live_event_support", not (actual - expected))
    audit.counts["heatmap_unsupported_points"] += sum((actual - expected).values())
    audit.compare("heatmap.positioned_coverage", sum(actual.values()), heat["coverage"]["with_position"])
    audit.compare("heatmap.eligible_events", sum(expected.values()), heat["coverage"]["events"])

    utility = documents[UTILITY]
    point_rows = detonation_points(events_clean, tracked)
    effects, _ = assign_effects(point_rows, events_clean)
    windows = smoke_windows([point for point in point_rows if point["kind"] == "smoke"], events_clean)
    effects_by_throw = defaultdict(list)
    for point, assigned in zip(point_rows, effects, strict=True):
        effects_by_throw[point["thrower"], point["round"], point["tick"], point["kind"]].append((point, assigned))
    coverage = utility["coverage"]
    decision_by_round = {row["round"]: row["end_tick"] for row in rounds}
    shown, affected = 0, 0
    for sid, entries in rows_by_account(utility).items():
        for entry in entries:
            shown += 1
            affected += len(entry["affected"])
            keys = (sid, entry["round"], entry["tick"], entry["kind"])
            audit.counts[f"utility_entries.{entry['kind']}"] += 1
            audit.check("utility.tracked_owner", sid in tracked and entry["thrower"] == sid)
            audit.check("utility.path_shape", 1 <= len(entry["path"]) <= 16
                        and equal(entry["path"][0], [entry["start_x"], entry["start_y"]])
                        and all(len(p) == 2 and all(0 <= value <= 1 for value in p) for p in entry["path"])
                        and 0 <= entry["tick"] - entry["start_tick"] <= 768)
            audit.check("utility.affected_only_single_points", all(
                {"k", "x", "y", "l", "v"} == item.keys() and all(0 <= item[key] <= 1 for key in ("x", "y"))
                for item in entry["affected"]))
            candidates = effects_by_throw.get(keys, [])
            audit.check("utility.detonation", len(candidates) == 1)
            if len(candidates) != 1:
                continue
            point, assigned = candidates[0]
            audit.compare("utility.landing", radar_xy(match["map_name"], point["x"], point["y"]),
                          (entry["x"], entry["y"]))
            audit.compare("utility.layer", layer_of(match["map_name"], point["z"]), entry["layer"])
            if point["kind"] == "smoke":
                audit.check("utility.smoke_threshold", entry["impact"]["blocked_seconds"] >= 2
                            or entry["impact"]["reversals"] > 0)
                decision = decision_by_round[entry["round"]]
                excess = entry["end_tick"] - decision
                if excess > 0:
                    seconds = entry["impact"]["blocked_seconds"]
                    audit.counts["smokes_extending_past_decision"] += 1
                    audit.counts["smokes_still_demonstrably_above_threshold"] += seconds - excess / 64.0 >= 2
                    audit.counts["smokes_reported_block_exceeds_live_window"] += seconds > (decision - entry["tick"]) / 64.0
                end = windows.get((point["tick"], point["thrower"], point["entityid"]))
                audit.compare("utility.smoke_round_window", entry.get("end_tick"), end)
            else:
                expected = impact_of(point, assigned, {}, tracked, set())
                audit.compare(f"utility.impact.{point['kind']}", entry["impact"], expected[0] if expected else None)
    audit.compare("utility.coverage.shown", shown, coverage["shown"])
    audit.compare("utility.coverage.affected", affected, coverage["affected"])
    audit.compare("utility.coverage.detonations", len(point_rows), coverage["detonations"])
    audit.compare("utility.coverage.partition", coverage["detonations"], shown + coverage["without_path"]
                  + coverage["without_position"] + sum(coverage["skipped"].values()))

    audit.check("position.target_team_only", all(row["steamid"] in ids for row in raw_positions))
    audit.counts["position_samples"] += len(raw_positions)
    for filename in (SPATIAL, ENGAGEMENT):
        for player in documents[filename]["players"].values():
            for metric, box in player.items():
                evidence = box["evidence"]
                audit.check(f"{filename}.{metric}.evidence_count", box["numerator"] ==
                            (sum(item["matched"] for item in evidence) if filename == ENGAGEMENT else len(evidence)))
    audit_pair_invariants(audit, documents[COORDINATION], ids)

    if not bot_known or not complete_event_stream(manifest, "bomb_planted", len(events["bomb_planted"])):
        for filename in (SPATIAL, ENGAGEMENT, COORDINATION):
            audit.check(f"{filename}.recorded_input", None)
        return

    death, hurt, plant = (events_clean[key] for key in ("player_death", "player_hurt", "bomb_planted"))
    audit.compare(f"{SPATIAL}.recorded_input", documents[SPATIAL]["players"],
                  derive_positions(raw_positions, rounds_clean, death, plant, ids)["players"])
    audit.compare(f"{ENGAGEMENT}.recorded_input", documents[ENGAGEMENT]["players"],
                  derive_engagements(raw_positions, rounds_clean, hurt, death, plant, ids)["players"])
    complete_deaths = complete_event_stream(manifest, "player_death", len(events["player_death"]))
    actual = derive_coordination(raw_positions, rounds_clean, hurt, death, events_clean["player_blind"], plant,
                                 feature_rows, ids, complete_deaths=complete_deaths)["players"]
    for sid, player in actual.items():
        for mate, pair in player["pairs"].items():
            saved = documents[COORDINATION]["players"][sid]["pairs"][mate]
            for key in pair:
                if key == "two_v_n" and not complete_deaths:
                    audit.check(f"{COORDINATION}.recorded_input.{key}", None)
                else:
                    audit.compare(f"{COORDINATION}.recorded_input.{key}", saved[key], pair[key])


def audit_movement(audit, run, manifest, rounds, ids, reconstructed, recorded):
    states = pq.read_table(run / "shooting_movement.parquet", columns=[
        "steamid", "tick", "X", "Y", "game_time", "is_airborne", "duck_amount", "is_scoped", "horizontal_speed",
    ]).to_pylist()
    audit.counts["shooting_movement_samples"] += len(states)
    audit.check("movement.positions_target_team_only", all(row["steamid"] in ids for row in states))
    interval = (manifest.get("movement_sampling") or {}).get("tick_interval_seconds")
    updated = add_movement(reconstructed, states, rounds, interval)
    mismatched_speed = sum(not equal(a["horizontal_speed"], b["horizontal_speed"])
                           for a, b in zip(states, updated, strict=True))
    audit.counts["movement_samples_with_different_velocity"] += mismatched_speed
    audit.check("movement.velocity_from_consecutive_ticks", mismatched_speed == 0)
    fields = ("first_shot_in_sequence", "horizontal_speed", "airborne", "duck_amount", "scoped",
              "movement_status", "stop_candidate", "low_speed_at_fire", "prior_peak_speed",
              "milliseconds_since_low_speed_crossing")
    for shot in reconstructed:
        saved = recorded.get(shot["event_index"], {})
        for key in fields:
            audit.compare(f"movement.from_recorded_tick_samples.{key}", saved.get(key), shot[key])
        if saved.get("movement_status") != shot["movement_status"]:
            audit.counts[f"movement_status.{saved.get('movement_status')}→{shot['movement_status']}"] += 1


def audit_recordings(audit, run, manifest, documents, *, recompute_movement=False):
    match = load(run / "match.json")
    rounds = match["rounds"]
    players = load(run / "players.json")
    ids = {row["steamid"] for row in players}
    tracked = {row["steamid"] for row in players if row.get("tracked", True)}
    audit.counts["player_rows"] += len(players)
    audit.counts["rounds"] += len(rounds)
    feature_rows = list(rows_by_account(documents[FEATURES]).values())
    for filename, document in documents.items():
        version = document.get("policy", {}).get("version", "unknown")
        audit.versions[filename][version] += 1
        audit.check(f"{filename}.owners", set(rows_by_account(document)) <= ids)
        if "source_demo_sha256" not in document or "parsed_run" not in document:
            audit.check(f"{filename}.origin", None)
        else:
            audit.check(f"{filename}.origin", document["source_demo_sha256"] == run.parent.name
                        and document["parsed_run"] == run.name)
        if filename not in (FEATURES, SPATIAL, ENGAGEMENT):
            continue
        for stored in rows_by_account(document).values():
            # Weapon books and recovered Rating have their own audit.
            local = {key: value for key, value in stored.items()
                     if key not in {"weapons", "weapon_coverage", "rating_evidence"}}
            for path, box in flat_ratios(local):
                label = ".".join(path if len(path) < 2 or path[0] != "accuracy_by_weapon" else path[:1])
                if box["value"] is None:
                    audit.check(f"{filename}.ratio.{label}", None)
                else:
                    audit.check(f"{filename}.ratio.{label}", bool(box["denominator"]) and
                                equal(box["value"], box["numerator"] / box["denominator"]))

    events = {}
    available = set()
    for name in EVENTS:
        raw = saved_event_rows(run, manifest, name)
        if raw is not None:
            available.add(name)
        else:
            path = run / "events" / f"{name}.parquet"
            raw = pq.read_table(path).to_pylist() if path.exists() else []
        events[name] = raw
        audit.counts[f"event_rows.{name}"] += len(raw)
        audit.counts[f"whole_stream.{name}"] += complete_event_stream(manifest, name, len(raw))

    snapshot = index_snapshots(pq.read_table(run / "player_snapshots.parquet").to_pylist())
    shots = pq.read_table(run / "shots.parquet").to_pylist()
    audit.counts["shot_rows"] += len(shots)
    reconstructed, unmatched = build_shots(events, ids)
    recorded_by_event = {row["event_index"]: row for row in shots}
    audit.compare("shooting.event_count", len(shots), len(reconstructed))
    for row in reconstructed:
        stored = recorded_by_event.get(row["event_index"], {})
        for name, value in row.items():
            audit.compare(f"shooting.event.{name}", stored.get(name), value)
    if recompute_movement:
        audit_movement(audit, run, manifest, rounds, ids, reconstructed, recorded_by_event)

    shots_by_account = defaultdict(list)
    for row in shots:
        shots_by_account[row["steamid"]].append(row)
    rebuilt = build_features(players, rounds, snapshot, events, shots, manifest.get("movement_sampling"),
                             unmatched, available)
    rebuilt_rows = rows_by_account(rebuilt)
    death_refs = {(row["event_index"], row["tick"], row["analysis_round"]): row
                  for row in events["player_death"]}
    for stored in feature_rows:
        sid = stored["steamid"]
        actual = rebuilt_rows[sid]
        for name in TEAM_FEATURES:
            if name not in stored:
                audit.check(f"features.recorded_input.{name}", None)
            elif isinstance(stored[name], dict) and isinstance(actual[name], dict):
                for key in stored[name].keys() & actual[name].keys() - {"version", "status"}:
                    audit.compare(f"features.recorded_input.{name}.{key}", stored[name][key], actual[name][key])
                for key in actual[name].keys() - stored[name].keys() - {"version", "status"}:
                    audit.check(f"features.recorded_input.{name}.{key}", None)
            else:
                audit.compare(f"features.recorded_input.{name}", stored[name], actual[name])
        for name, value in movement_summary(shots_by_account[sid]).items():
            audit.compare(f"movement.from_recorded_shots.{name}", stored["rifle_first_shot_movement"].get(name), value)
        evidence = stored.get("evidence") or {}
        own = evidence.get("clutches") or []
        audit.compare("features.clutch_evidence_total", stored["clutch_success_rate"]["denominator"], len(own))
        audit.compare("features.clutch_evidence_wins", stored["clutch_success_rate"]["numerator"],
                      sum(case["won"] for case in own))
        for case in own:
            audit.check("features.clutch_winner", case["won"] is
                        (rounds[case["round"] - 1]["winner"] == ("T" if case["side"] == 2 else "CT")))
        for group in ("trades", "traded_deaths"):
            for pair in evidence.get(group) or []:
                for key in ("death", "kill"):
                    ref = pair[key]
                    event = death_refs.get((ref["event_index"], ref["tick"], ref["round"]))
                    audit.check(f"features.{group}.event", event is not None and enemy_event(event))
                audit.check(f"features.{group}.time_window", 0 < pair["delay_seconds"] <= 5)
        kast_rows = stored.get("kast_by_round") or []
        if kast_rows:
            valid = [row for row in kast_rows if row["kast"] is not None]
            audit.compare("features.kast_round_total", stored["kast"]["denominator"], len(valid))
            audit.compare("features.kast_round_successes", stored["kast"]["numerator"], sum(row["kast"] for row in valid))
            audit.compare("features.survival_round_successes", stored["survival_rate"]["numerator"],
                          sum(row["survived"] for row in kast_rows))

    per_round = pq.read_table(run / "player_rounds.parquet").to_pylist()
    if all(all(type(row.get(key)) is int for key in LIVE_KDA_FIELDS) for row in per_round):
        splits = derive_splits(per_round, rounds, ids)
        for row in feature_rows:
            stored = row.get("splits")
            if stored is None:
                audit.check("splits.recorded_input", None)
                continue
            expected = splits[row["steamid"]]
            for key, bucket in expected["buckets"].items():
                audit.compare(f"splits.recorded_input.{key}", (stored.get("buckets") or {}).get(key), bucket)
            audit.compare("splits.pistol_rounds", stored["pistol_rounds"], expected["pistol_rounds"])
    else:
        audit.check("splits.recorded_input", None)

    positions = pq.read_table(run / "role_positions_v2.parquet").to_pylist()
    audit_sidecars(audit, documents, events, rounds, match, ids, tracked, positions, feature_rows, manifest)


def audit_reparse(audit, run, other, documents, sidecars_audit):
    verify_reparse(other, run, run.parent.name, other.parents[3])
    local, rebuilt = (load(path / "match.json") for path in (run, other))
    audit.compare("reparse.map", local["map_name"], rebuilt["map_name"])
    audit.compare("reparse.round_winners", [r["winner"] for r in local["rounds"]],
                  [r["winner"] for r in rebuilt["rounds"]])
    audit.counts["isolated_reparses"] += 1
    candidate_docs = {}
    for filename, historical in documents.items():
        candidate = load(other / filename)
        candidate_docs[filename] = candidate
        audit.versions[f"reparse.{filename}"][str(candidate.get("policy", {}).get("version"))] += 1
        current, old = rows_by_account(candidate), rows_by_account(historical)
        audit.compare(f"reparse.{filename}.player_set", set(current), set(old))
        for sid in current.keys() & old.keys():
            a, b = old[sid], current[sid]
            if filename == FEATURES:
                keys = (a.keys() | b.keys()) - {"name", "steamid", "status", "weapons", "weapon_coverage",
                                              "weapon_policy_version", "rating_evidence"}
                for key in sorted(keys):
                    if key not in a or key not in b:
                        audit.check(f"reparse.features.{key}", None)
                    elif key in {"splits", "evidence", "utility", "sniper", "rifle_first_shot_movement"}:
                        for item in sorted(a[key].keys() | b[key].keys()):
                            if item not in a[key] or item not in b[key]:
                                audit.check(f"reparse.features.{key}.{item}", None)
                            elif item not in {"policy", "sampling"}:
                                audit.compare(f"reparse.features.{key}.{item}", a[key][item], b[key][item])
                    else:
                        audit.compare(f"reparse.features.{key}", a[key], b[key])
            elif filename in (HEATMAP, UTILITY):
                identify = (lambda r: (r["kind"], r["round"], r["tick"], r["side"]))
                by_entry = [{identify(row): row for row in entries} for entries in (a, b)]
                former, latter = by_entry
                audit.compare(f"reparse.{filename}.events", set(former), set(latter))
                audit.counts[f"reparse.{filename}.historical_entries"] += len(a)
                audit.counts[f"reparse.{filename}.current_entries"] += len(b)
                for entry in former.keys() & latter.keys():
                    for key in (("x", "y", "layer", "place") if filename == HEATMAP
                                else ("x", "y", "layer", "impact", "path", "affected", "end_tick")):
                        audit.compare(f"reparse.{filename}.{key}", former[entry].get(key), latter[entry].get(key))
            elif filename == COORDINATION:
                for mate in a["pairs"].keys() & b["pairs"].keys():
                    for name in a["pairs"][mate].keys() & b["pairs"][mate].keys():
                        audit.compare(f"reparse.{filename}.{name}", a["pairs"][mate][name], b["pairs"][mate][name])
            else:
                for name in a.keys() & b.keys():
                    audit.compare(f"reparse.{filename}.{name}", a[name], b[name])
    manifest = load(other / "manifest.json")
    players = load(other / "players.json")
    events = {name: saved_event_rows(other, manifest, name) or [] for name in EVENTS}
    sidecars_audit.match = audit.match
    sidecars_audit.counts["matches"] += 1
    audit_sidecars(sidecars_audit, candidate_docs, events, rebuilt["rounds"], rebuilt,
                   {row["steamid"] for row in players}, {row["steamid"] for row in players if row.get("tracked")},
                   pq.read_table(other / "role_positions_v2.parquet").to_pylist(),
                   candidate_docs[FEATURES]["players"], manifest)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=PROJECT / "data")
    parser.add_argument("--reparse-jsonl", type=Path, help="Validated isolated reparse output from reparse_recovery_demos.py")
    parser.add_argument("--archive-recovery", action="store_true",
                        help="Count provable field replacements from the stored runs without isolated reparses")
    parser.add_argument("--recompute-movement", action="store_true",
                        help="Recompute every saved shooting position window and compare the per-shot fields")
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    references = {}
    if args.reparse_jsonl:
        for line in args.reparse_jsonl.read_text(encoding="utf-8").splitlines():
            document = json.loads(line)
            if document["valid"]:
                references[document["key"]] = Path(document["out"])
    audit, sidecars_audit = Audit(), Audit()
    data = args.data_dir.resolve()
    for job in sorted((data / "service" / "matches").glob("*.json")):
        selection = selected_run(data, job)
        if selection is None:
            audit.counts["unselected_jobs"] += 1
            continue
        run, manifest = selection
        audit.match = run.parent.name
        audit.counts["selected_matches"] += 1
        documents = {name: load(run / name) for name in DOCUMENTS}
        audit_recordings(audit, run, manifest, documents, recompute_movement=args.recompute_movement)
        if audit.match in references:
            audit_reparse(audit, run, references[audit.match], documents, sidecars_audit)
        elif args.archive_recovery:
            updates, coverage = recover_feature_updates(run, manifest)
            for key, count in coverage.items():
                audit.counts[f"archive_recovery.{key}"] += count
            saved = rows_by_account(documents[FEATURES])
            for sid, replacement in updates.items():
                for key, value in replacement.items():
                    row = saved[sid]
                    if key == "unmatched_firearm_hurts":
                        row = row.get("evidence") or {}
                    audit.compare(f"archive_recovery.{key}", row.get(key), value)
        if args.limit is not None and audit.counts["selected_matches"] >= args.limit:
            break
    result = audit.result()
    if references:
        result["reparsed_sidecars"] = sidecars_audit.result()
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
