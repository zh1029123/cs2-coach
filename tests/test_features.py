from copy import deepcopy

import pytest

from cs2_coach.features import (add_movement, build_clutches, build_features, build_shots,
                                build_trades, ratio)


def event(tick, actor="p0", victim="p5", kind="player_death", **kw):
    return {"event": kind, "event_index": tick, "tick": tick, "analysis_round": 1, "post_round": False,
            "game_time_seconds": tick / 10, "attacker_steamid": actor, "user_steamid": victim,
            "attacker_team_num": 3 if int(actor[1:]) < 5 else 2,
            "user_team_num": 3 if int(victim[1:]) < 5 else 2,
            "weapon": "ak47", **kw}


def fire(tick=10, **kw):
    return event(tick, kind="weapon_fire", victim="p0", weapon="weapon_ak47", **kw)


def setup_round():
    rounds = [{"round": 1, "freeze_end_tick": 1, "end_tick": 100, "winner": "CT"}]
    snapshots = {1: {f"p{i}": {"health": 100, "team_num": 3 if i < 5 else 2} for i in range(10)}}
    return rounds, snapshots


def test_shot_hit_counts_once_for_multiple_victims_and_pellets():
    e = {"weapon_fire": [fire(), fire(20), event(30, kind="weapon_fire", victim="p0", weapon="weapon_knife")],
         "player_hurt": [event(10, kind="player_hurt", enemy_damage=10),
                         event(10, victim="p6", kind="player_hurt", event_index=11, enemy_damage=20),
                         event(10, victim="p6", kind="player_hurt", event_index=12, enemy_damage=5)]}
    shots, unmatched = build_shots(e, {"p0"})
    assert not unmatched
    assert len(shots) == 2 and sum(s["matched_enemy_hit"] for s in shots) == 1
    assert shots[0]["enemy_damage"] == 35


def test_ambiguous_or_delayed_hits_are_not_guessed():
    e = {"weapon_fire": [fire(), fire(event_index=11)],
         "player_hurt": [event(10, kind="player_hurt"), event(11, kind="player_hurt")]}
    shots, unmatched = build_shots(e, {"p0"})
    assert all(s["matched_enemy_hit"] is None for s in shots)
    assert len(unmatched) == 2


def test_accuracy_excludes_team_damage_and_post_round_fire():
    e = {"weapon_fire": [fire(), fire(20, post_round=True)],
         "player_hurt": [event(10, victim="p1", kind="player_hurt")]}
    shots, _ = build_shots(e, {"p0"})
    assert len(shots) == 1 and not shots[0]["matched_enemy_hit"]


def test_shot_matching_merges_special_weapon_suffixes():
    firing = fire()
    firing['weapon'] = 'weapon_ak47_vip'
    impact = event(10, kind='player_hurt', enemy_damage=30, weapon='ak47_vip')
    shots, unmatched = build_shots({'weapon_fire': [firing], 'player_hurt': [impact]}, {'p0'})
    assert not unmatched and shots[0]['weapon'] == 'ak47' and shots[0]['matched_enemy_hit'] is True


@pytest.mark.parametrize("tick,round_,post,expected", [(60, 1, False, 1), (61, 1, False, 0), (40, 2, False, 0), (40, 1, True, 0), (10, 1, False, 0)])
def test_trade_window_round_post_round_and_simultaneous_boundaries(tick, round_, post, expected):
    death = event(10, actor="p5", victim="p0")
    trade = event(tick, actor="p1", victim="p5", event_index=100, analysis_round=round_, post_round=post)
    pairs, _ = build_trades([death, trade])
    assert len(pairs) == expected


def test_trade_matches_latest_death_once_not_every_killed_teammate():
    deaths = [event(10, actor="p5", victim="p0"), event(20, actor="p5", victim="p1"), event(30, actor="p2", victim="p5")]
    pairs, _ = build_trades(deaths)
    assert len(pairs) == 1 and pairs[0]["traded_steamid"] == "p1"


def test_trade_ambiguous_prior_same_tick_deaths_are_flagged():
    deaths = [event(10, actor="p5", victim="p0"), event(10, actor="p5", victim="p1", event_index=11), event(30, actor="p2", victim="p5")]
    pairs, ambiguous = build_trades(deaths)
    assert not pairs and len(ambiguous) == 1


def test_clutch_entry_n_not_recounted_as_enemies_die_and_post_round_ignored():
    rounds, snapshots = setup_round()
    # p0 enters 1v5, then wins; no new 1v4, 1v3, ... attempts for p0.
    deaths = [event(10 + i, actor="p5", victim=f"p{i}") for i in range(1, 5)]
    deaths += [event(20 + i, victim=f"p{i}") for i in range(5, 10)]
    deaths.append(event(101, actor="p0", victim="p0", post_round=True))
    attempts, survival, excluded = build_clutches(rounds, snapshots, {"player_death": deaths})
    own = [a for a in attempts if a["steamid"] == "p0"]
    assert not excluded and len(own) == 1
    assert own[0]["opponents_on_entry"] == 5 and own[0]["won"]
    assert survival[1, "p0"]


def test_simultaneous_team_wipe_does_not_invent_clutch():
    rounds, snapshots = setup_round()
    deaths = [event(10, actor="p5", victim=f"p{i}", event_index=i) for i in range(5)]
    attempts, _, _ = build_clutches(rounds, snapshots, {"player_death": deaths})
    assert not attempts


def test_disconnect_after_death_is_safe_but_living_disconnect_excludes_round():
    rounds, snapshots = setup_round()
    events = {"player_death": [event(10)], "player_disconnect": [event(20, victim="p5")]}
    assert not build_clutches(rounds, snapshots, events)[2]
    events["player_disconnect"][0]["user_steamid"] = "p6"
    assert build_clutches(rounds, snapshots, events)[2]


def movement_case(fire_speed=40, moving=True, airborne=False):
    states, x = [], 0
    # 10 ms observed tick spacing, full 250 ms history, speed changes before shot.
    for tick in range(1, 42):
        speed = (200 if moving else 0) if tick < 35 else fire_speed
        x += speed * .01
        states.append({"steamid": "p0", "tick": tick, "X": x, "Y": 0., "game_time": tick * .01,
                       "is_airborne": airborne, "duck_amount": 0, "is_scoped": False})
    shots = [{"steamid": "p0", "tick": 40, "round": 1, "game_time_seconds": .4, "event_index": 1, "weapon": "ak47"}]
    rounds = [{"round": 1, "freeze_end_tick": 1}]
    return states, shots, rounds


@pytest.mark.parametrize("speed,passed", [(40, True), (150, False)])
def test_movement_proxy_requires_recent_motion_and_low_speed(speed, passed):
    states, shots, rounds = movement_case(speed)
    add_movement(shots, states, rounds, .01)
    assert shots[0]["stop_candidate"] and shots[0]["low_speed_at_fire"] is passed
    assert shots[0]["horizontal_speed"] == pytest.approx(speed)
    if passed:
        assert shots[0]["milliseconds_since_low_speed_crossing"] == pytest.approx(50)


def test_stationary_and_airborne_shots_are_not_failed_counterstrafes():
    for moving, airborne in [(False, False), (True, True)]:
        states, shots, rounds = movement_case(0, moving, airborne)
        add_movement(shots, states, rounds, .01)
        assert not shots[0]["stop_candidate"]


def test_missing_history_and_burst_followups_not_scored():
    states, shots, rounds = movement_case()
    shots.append({**deepcopy(shots[0]), "tick": 41, "game_time_seconds": .41, "event_index": 2})
    states = [s for s in states if s["tick"] != 20]
    add_movement(shots, states, rounds, .01)
    assert shots[0]["movement_status"] == "incomplete_history"
    assert shots[1]["movement_status"] == "not_rifle_first_shot"


def test_feature_no_sample_null_and_kast_survival_not_zero_skill():
    rounds, snapshots = setup_round()
    events = {"player_death": [], "player_hurt": [], "weapon_fire": []}
    players = [{"steamid": "p0", "name": "Test", "status": "present"}]
    output = build_features(players, rounds, snapshots, events, [], {}, [])
    p = output["players"][0]
    assert p["accuracy"]["value"] is None and p["clutch_success_rate"]["value"] is None
    assert p["headshot_rate"]["value"] is None and p["trade_kill_rate"]["value"] is None
    assert p["kast"]["value"] == 1
    assert ratio(0, 0)["value"] is None


def test_missing_timestamps_do_not_report_zero_trade_skill():
    rounds, snapshots = setup_round()
    events = {"player_death": [event(10, game_time_seconds=None)], "player_hurt": [], "weapon_fire": []}
    players = [{"steamid": "p0", "name": "Test", "status": "present"}]
    result = build_features(players, rounds, snapshots, events, [], {}, [])
    assert result["players"][0]["trade_kill_rate"]["value"] is None
    assert result["players"][0]["kast"]["value"] is None


def test_kast_includes_game_assist_when_enemy_is_finished_by_friendly_fire():
    rounds, snapshots = setup_round()
    events = {"player_death": [event(10, actor="p6", victim="p0"),
                               event(20, actor="p6", victim="p5", assister_steamid="p0", assister_team_num=3)],
              "player_hurt": [], "weapon_fire": []}
    result = build_features([{"steamid": "p0", "name": "Test", "status": "present"}],
                            rounds, snapshots, events, [], {}, [])
    assert result["players"][0]["kast"]["value"] == 1


def test_sniper_block_counts_only_own_sniper_use():
    from cs2_coach.features import sniper_block

    shots = [{"weapon": "awp", "matched_enemy_hit": True, "round": 1},
             {"weapon": "awp", "matched_enemy_hit": False, "round": 2},
             {"weapon": "ssg08", "matched_enemy_hit": True, "round": 2},
             {"weapon": "ak47", "matched_enemy_hit": True, "round": 3}]
    kills = [{"attacker_steamid": "p0", "weapon": "awp", "analysis_round": 1, "headshot": True, "noscope": False},
             {"attacker_steamid": "p0", "weapon": "ak47", "analysis_round": 2},
             {"attacker_steamid": "p1", "weapon": "awp", "analysis_round": 1}]
    openings = [{"attacker_steamid": "p0", "weapon": "awp"}, {"attacker_steamid": "p1", "weapon": "ak47"},
                {"attacker_steamid": "p0", "weapon": "ak47"}]
    block = sniper_block("p0", shots, kills, openings, 10)
    assert block["status"] == "available" and block["weapons"] == ["awp", "ssg08"]
    assert block["kills"] == 1 and block["shots_total"] == 3 and block["hits_total"] == 2
    assert block["accuracy"]["value"] == pytest.approx(2 / 3)
    assert block["kill_share"]["value"] == pytest.approx(0.5)      # 自己的 2 个击杀里 1 个用狙
    assert block["opening_kills"] == 1 and block["opening_share"]["value"] == pytest.approx(0.5)
    assert block["headshot_kills"] == 1 and block["rounds_total"] == 2
    assert block["round_share"]["value"] == pytest.approx(0.2)
    assert sniper_block("p0", [], [], openings, 10)["status"] == "no_sniper_use"


def test_sniper_accuracy_follows_unreliable_shot_matching():
    from cs2_coach.features import sniper_block

    shots = [{"weapon": "awp", "matched_enemy_hit": None, "round": 1}]
    block = sniper_block("p0", shots, [], [], 10, reliable=False)
    assert block["accuracy"]["value"] is None and block["accuracy"]["status"] == "unreliable_event_matching"


def test_build_features_ships_the_sniper_block():
    rounds, snapshots = setup_round()
    events = {"player_death": [event(10, victim="p5", weapon="awp")], "player_hurt": [], "weapon_fire": []}
    players = [{"steamid": "p0", "name": "Test", "status": "present"}]
    output = build_features(players, rounds, snapshots, events, [], {}, [])
    sniper = output["players"][0]["sniper"]
    assert sniper["kills"] == 1 and sniper["status"] == "available" and sniper["opening_kills"] == 1


def test_unmatched_rifle_hit_does_not_null_reliable_sniper_accuracy():
    rounds, snapshots = setup_round()
    shots = [
        {'steamid': 'p0', 'weapon': 'awp', 'matched_enemy_hit': True, 'round': 1,
         'first_shot_in_sequence': False, 'stop_candidate': False, 'low_speed_at_fire': None,
         'horizontal_speed': None},
        {'steamid': 'p0', 'weapon': 'ak47', 'matched_enemy_hit': None, 'round': 1,
         'first_shot_in_sequence': False, 'stop_candidate': False, 'low_speed_at_fire': None,
         'horizontal_speed': None},
    ]
    result = build_features([{'steamid': 'p0', 'name': 'Test', 'status': 'present'}], rounds, snapshots,
                            {'player_death': [], 'player_hurt': [], 'weapon_fire': []}, shots, {},
                            [{'steamid': 'p0', 'weapon': 'ak47'}])['players'][0]
    assert result['accuracy']['value'] is None
    assert result['accuracy_by_weapon']['ak47']['value'] is None
    assert result['accuracy_by_weapon']['awp']['value'] == 1
    assert result['sniper']['accuracy']['value'] == 1


def test_unknown_initial_health_excludes_round_without_crashing():
    rounds, snapshots = setup_round()
    snapshots[1]['p5']['health'] = None
    attempts, survival, excluded = build_clutches(rounds, snapshots, {'player_death': []})
    assert not attempts and not survival and excluded[0]['round'] == 1


def test_takeover_excludes_life_reconstruction_even_with_full_initial_lineup():
    rounds, snapshots = setup_round()
    events = {'player_death': [], 'bot_takeover': [event(20)]}
    attempts, survival, excluded = build_clutches(rounds, snapshots, events)
    assert not attempts and not survival
    assert excluded == [{'round': 1, 'reason': 'bot_takeover'}]


def test_trade_cannot_cross_opponent_bot_takeover_but_same_life_is_valid():
    evidence = {'tick': 20, 'health': 100}
    deaths = [event(10, actor='p5', victim='p0'), event(30, actor='p1', victim='p5', user_bot_takeover=evidence)]
    assert not build_trades(deaths)[0]
    deaths[0]['attacker_bot_takeover'] = evidence
    assert len(build_trades(deaths)[0]) == 1


def test_bot_fire_keeps_hit_evidence_but_never_uses_old_pawn_movement():
    fires = [event(100, victim='p0', kind='weapon_fire', weapon='ak47', user_bot_takeover={'tick':90})]
    shots, unmatched = build_shots({'weapon_fire':fires, 'player_hurt':[]}, {'p0'})
    assert len(shots) == 1 and shots[0]['bot_takeover'] == {'tick':90}
    states = [{'steamid':'p0','tick':tick,'X':0,'Y':0,'game_time':tick/64,'is_airborne':False}
              for tick in range(75,101)]
    add_movement(shots, states, [{'round':1,'freeze_end_tick':1}], 1/64)
    assert shots[0]['horizontal_speed'] is None
    assert shots[0]['low_speed_at_fire'] is None
    assert shots[0]['movement_status'] == 'controlled_bot_position_unavailable'


def variant_events(base='m4a1', item='m4a1_silencer'):
    fired = {**fire(), 'weapon': 'weapon_' + item, 'silenced': True,
             'user_entity_id': 1325, 'user_entity_serial': 4}
    hit = event(10, kind='player_hurt', weapon=base, enemy_damage=30, attacker_entity_id=1325,
                attacker_entity_serial=4, event_index=11)
    return {'weapon_fire': [fired], 'player_hurt': [hit]}


@pytest.mark.parametrize('base, item', [('m4a1', 'm4a1_silencer'), ('hkp2000', 'usp_silencer')])
def test_same_pawn_variant_links_hits_and_damage_without_changing_raw_events(base, item):
    from cs2_coach.weapon_usage import collect_usage
    from cs2_coach.weapons import derive_weapons

    e = variant_events(base, item)
    hurts = e['player_hurt']
    hurts.append({**hurts[0], 'event_index': 12, 'user_steamid': 'p6'})
    e['weapon_fire'].append({**fire(25), 'weapon': base, 'silenced': False})
    hurts.append({**hurts[0], 'tick': 25, 'event_index': 13, 'enemy_damage': 20})
    saved = deepcopy(e)
    shots, unmatched = build_shots(e, {'p0'})
    assert not unmatched
    assert shots[0]['enemy_damage'] == 60 and shots[0]['hurt_event_indices'] == [11, 12]
    assert shots[1]['weapon'] == base and shots[1]['enemy_damage'] == 20
    usage = collect_usage([], hurts, shots, {'p0'}, None, True)['p0']
    assert usage['damage'] == {item: 60, base: 20}
    assert usage['rounds'] == {item: {1}, base: {1}}
    rows = derive_weapons([], hurts, shots, {}, {'p0'})['players']['p0']['weapons']
    assert {r['key']: r['total_damage'] for r in rows} == {item: 60, base: 20}
    assert saved == e


@pytest.mark.parametrize('change', [
    {'user_entity_id': None}, {'user_entity_id': 1324}, {'user_entity_serial': 6},
    {'user_team_num': 2}, {'silenced': False}, {'user_bot_takeover': {'pawn_handle': 7, 'tick': 0}},
    {'tick': 11}, {'analysis_round': 2}, {'user_steamid': 'p1'}, {'weapon': 'weapon_usp_silencer'},
])
def test_variant_rejects_missing_ambiguous_or_conflicting_links(change):
    e = variant_events()
    e['weapon_fire'][0].update(change)
    shots, unmatched = build_shots(e, {'p0', 'p1'})
    assert len(unmatched) == 1 and not any(s['matched_enemy_hit'] for s in shots)


def test_alias_never_picks_one_of_two_distinct_items_fired_same_tick():
    e = variant_events()
    e['weapon_fire'].append(fire())
    shots, unmatched = build_shots(e, {'p0'})
    assert len(unmatched) == 1 and not any(s['matched_enemy_hit'] for s in shots)
