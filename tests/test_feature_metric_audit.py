"""Archived-feature audit tests using synthetic selected parse evidence."""
from copy import deepcopy
import json

import pyarrow as pa
import pyarrow.parquet as pq

from scripts.audit_feature_metrics import (lives_are_verifiable, preserve_context_facts,
                                           recover_feature_updates, verified_event_scope)


ACCOUNT = "76561198000000100"
OPPONENT = "76561198000000101"


def event(tick, name, **fields):
    return {"event": name, "event_index": tick, "analysis_round": 1,
            "tick": tick, "pre_live": None, "post_round": tick > 100, **fields}


def archived_run(tmp_path):
    match_id = "a" * 64
    run = tmp_path / match_id / "run"
    (run / "events").mkdir(parents=True)
    rounds = [{"round": 1, "start_tick": 0, "freeze_end_tick": 10, "end_tick": 100,
               "stop_tick_exclusive": 120, "winner": "CT"}]
    players = [{"steamid": ACCOUNT, "name": "Synthetic", "status": "present", "rounds_played": 1,
                "k": 2, "d": 0, "a": 0, "damage": 115}]
    features = {"players": players, "coverage": {"weapon_fire_event_available": True}}
    for name, payload in (("match.json", {"rounds": rounds}), ("players.json", players),
                          ("coaching_features.json", features)):
        (run / name).write_text(json.dumps(payload), encoding="utf-8")
    entries = {"user_team_num": 2, "attacker_team_num": 3, "user_steamid": OPPONENT, "attacker_steamid": ACCOUNT}
    deaths = [event(20, "player_death", weapon="5ExExample_awp", headshot=True, noscope=False, **entries),
              event(110, "player_death", weapon="ak47", headshot=False, noscope=False, **entries)]
    hurts = [
        event(20, "player_hurt", weapon="awp", enemy_damage=90, health_before=90, dmg_health=115, **entries),
        event(25, "player_hurt", weapon="ak47", enemy_damage=10, health_before=100, dmg_health=10, **entries),
        event(110, "player_hurt", weapon="ak47", enemy_damage=15, health_before=100, dmg_health=15, **entries),
    ]
    fires = [event(20, "weapon_fire", weapon="awp", user_steamid=ACCOUNT),
             event(30, "weapon_fire", weapon="ak47", user_steamid=ACCOUNT)]
    streams = {"player_death": deaths, "weapon_fire": fires, "player_hurt": hurts}
    for name, rows in streams.items():
        pq.write_table(pa.Table.from_pylist(rows), run / "events" / f"{name}.parquet")
    pq.write_table(pa.Table.from_pylist([{"steamid": ACCOUNT, "round": 1, "side": "CT",
                                        "k": 2, "d": 0, "a": 0, "damage": 115,
                                        "opening_kills": 1, "opening_deaths": 0}]),
                   run / "player_rounds.parquet")
    manifest = {"run_id": run.name, "status": "complete", "source": {"demo_sha256": match_id},
                "validation_status": "no_unexplained_differences",
                "event_counts": {name: {"saved": len(rows), "parsed": len(rows) + 1}
                                 for name, rows in streams.items()}}
    return run, manifest, players, features


def test_archived_recovery_rebuilds_live_splits_and_independent_sniper_confidence(tmp_path):
    run, manifest, _, _ = archived_run(tmp_path)
    updates, coverage = recover_feature_updates(run, manifest)

    assert coverage == {"shooting_verified": 1, "sniper_verified": 1, "splits_verified": 1,
                        "personal_round_context_verified": 1}
    player = updates[ACCOUNT]
    assert player["accuracy"] == {"numerator": 1, "denominator": 2, "value": None,
                                  "status": "unreliable_event_matching", "ambiguous_shots": 0,
                                  "unmatched_firearm_hurt_events": 1}
    assert player["accuracy_by_weapon"]["ak47"]["value"] is None
    assert [row["tick"] for row in player["unmatched_firearm_hurts"]] == [25]
    assert player["sniper"]["accuracy"]["value"] == 1
    assert player["sniper"]["kills"] == player["sniper"]["headshot_kills"] == 1
    assert player["sniper"]["opening_kills"] == 1
    assert player["sniper"]["known_enemy_damage"] == 90
    assert player["splits"]["buckets"]["all"]["kills"] == 1
    assert player["splits"]["buckets"]["all"]["live_damage"] == 100


def test_archived_recovery_rejects_incomplete_damage_and_wrong_source(tmp_path):
    run, manifest, _, _ = archived_run(tmp_path)
    wrong_source = deepcopy(manifest)
    wrong_source["run_id"] = "other-run"
    assert recover_feature_updates(run, wrong_source) == ({}, {"source_unverified": 1})

    manifest["event_counts"]["player_hurt"]["saved"] += 1
    updates, coverage = recover_feature_updates(run, manifest)
    assert updates == {}
    assert coverage == {"damage_ledger_unverified": 1, "shooting_stream_unverified": 1}


def test_legacy_missing_freeze_flag_requires_confirmed_live_tick():
    rounds = {1: {"start_tick": 0, "freeze_end_tick": 10, "end_tick": 100, "stop_tick_exclusive": 120}}
    unknown_at_live = event(10, "player_death")
    assert verified_event_scope([unknown_at_live], rounds)[0]["pre_live"] is False
    unknown_at_freeze = event(9, "player_death")
    assert verified_event_scope([unknown_at_freeze], rounds, allow_freeze=True) is None


def test_controlled_pawn_requires_actual_scoreboard_credit():
    takeover = {"tick": 15, "pawn_handle": 5000, "health": 40, "team_num": 3, "original_pawn_handle": 1}
    kill = event(20, "player_death", attacker_steamid=ACCOUNT, user_steamid=OPPONENT,
                 attacker_team_num=3, user_team_num=2, attacker_bot_takeover=takeover,
                 bot_score_credit={"attacker": True},
                 bot_score_evidence={"attacker": {"field": "kills_total", "tick": 20, "before": 1,
                                                  "after": 2, "group_events": 1}})
    events = {"player_death": [kill]}
    assert lives_are_verifiable(events, {}, {}, {ACCOUNT})
    kill["bot_score_evidence"]["attacker"]["after"] = 1
    assert not lives_are_verifiable(events, {}, {}, {ACCOUNT})


def test_personal_context_keeps_original_complete_facts_only_for_same_death():
    previous = {"events": [{"kind": "death", "round": 1, "event": {"event_index": 5, "tick": 20},
                            "enemy_damage_before_death": 30,
                            "living_before_tick": {"teammates_including_self": 4, "opponents": 2},
                            "bomb_planted_before_tick": True}]}
    current = deepcopy(previous)
    current["events"][0].update(enemy_damage_before_death=0, same_tick_enemy_damage=30,
                                living_before_tick=None, bomb_planted_before_tick=None)
    restored = preserve_context_facts(previous, current)["events"][0]
    assert restored["enemy_damage_before_death"] == 0
    assert restored["same_tick_enemy_damage"] == 30
    assert restored["living_before_tick"] == {"teammates_including_self": 4, "opponents": 2}
    assert restored["bomb_planted_before_tick"] is True
    current["events"][0]["event"]["event_index"] = 6
    assert preserve_context_facts(previous, current) is None


def test_archived_flash_intervals_merge_per_victim_and_clip_at_decision(tmp_path):
    run, manifest, _, features = archived_run(tmp_path)
    features["players"][0]["utility"] = {"enemy_blind_events": 2, "enemy_blind_seconds_sum": 7}
    (run / "coaching_features.json").write_text(json.dumps(features), encoding="utf-8")
    enemy = {"user_team_num": 2, "attacker_team_num": 3, "user_steamid": OPPONENT, "attacker_steamid": ACCOUNT}
    blinds = [event(70, "player_blind", game_time_seconds=7, blind_duration=4, **enemy),
              event(80, "player_blind", game_time_seconds=8, blind_duration=3, **enemy)]
    ends = [event(100, "round_end", game_time_seconds=10)]
    for key, stream in (("player_blind", blinds), ("round_end", ends)):
        pq.write_table(pa.Table.from_pylist(stream), run / "events" / f"{key}.parquet")
        manifest["event_counts"][key] = {"parsed": len(stream), "saved": len(stream)}

    updated, coverage = recover_feature_updates(run, manifest)
    assert coverage["flash_person_seconds_verified"] == 1
    utility = updated[ACCOUNT]["utility"]
    assert utility["enemy_blind_seconds_sum"] == 7
    assert utility["enemy_blind_person_seconds"]["value"] == 3

    manifest["event_counts"]["round_end"]["parsed"] += 1
    updated, _ = recover_feature_updates(run, manifest)
    assert "utility" not in updated[ACCOUNT]
