from copy import deepcopy

import pytest

from cs2_coach.analysis import annotate, build_rounds, calculate, compare, discover_roster
from cs2_coach.inputs import ValidationError

IDS = [str(76561198000000001 + i) for i in range(10)]


def sample():
    events = {
        "round_announce_match_start": [{"tick": 10}], "cs_win_panel_match": [{"tick": 190}],
        "round_start": [{"tick": 0, "total_rounds_played": 0, "is_warmup_period": False},
                        {"tick": 100, "total_rounds_played": 1, "is_warmup_period": False}],
        "round_freeze_end": [{"tick": 10}, {"tick": 110}],
        "round_end": [{"tick": 80, "total_rounds_played": 1, "is_warmup_period": False, "winner": "CT", "reason": "t_killed"},
                      {"tick": 180, "total_rounds_played": 2, "is_warmup_period": False, "winner": "T", "reason": "ct_killed"}],
        "player_hurt": [], "player_death": [],
    }
    rounds = build_rounds(events)
    snapshots = {tick: {sid: {"name": f"P{i}", "health": 100, "team_num": (3 if i < 5 else 2) if tick == 10 else (2 if i < 5 else 3)}
                       for i, sid in enumerate(IDS)} for tick in (10, 110)}
    roster = discover_roster(IDS[:5], rounds, snapshots, "hash")
    return events, rounds, snapshots, roster


def hurt(tick, attacker, victim, raw, after, **extra):
    return {"tick": tick, "event_index": tick, "attacker_steamid": IDS[attacker], "user_steamid": IDS[victim],
            "attacker_team_num": 3 if attacker < 5 else 2, "user_team_num": 3 if victim < 5 else 2,
            "dmg_health": raw, "health": after, "is_warmup_period": False, **extra}


def death(tick, attacker, victim, **extra):
    return {"tick": tick, "event_index": tick, "attacker_steamid": IDS[attacker], "user_steamid": IDS[victim],
            "attacker_team_num": 3 if attacker < 5 else 2, "user_team_num": 3 if victim < 5 else 2,
            "assister_steamid": None, "is_warmup_period": False, **extra}


def test_roster_extracts_the_whole_team_but_marks_list_members():
    _, rounds, snapshots, roster = sample()
    assert {p["steamid"] for p in roster["players"]} == set(IDS[:5])   # 同队整队提取
    assert all(p["tracked"] for p in roster["players"])                # 全部在名单里
    assert roster["analyzed_steamids"] == IDS[:5]
    # 对面队伍永远不提取，哪怕里面有名单玩家
    assert not {p["steamid"] for p in roster["players"]} & set(IDS[5:])
    # 只有两名名单玩家命中时，队友照样提取，但只有这两人标为需要分析
    partial = discover_roster([IDS[0], IDS[1]], rounds, snapshots, "hash")
    assert {p["steamid"] for p in partial["players"]} == set(IDS[:5])
    assert [p["steamid"] for p in partial["players"] if p["tracked"]] == [IDS[0], IDS[1]]
    assert partial["analyzed_steamids"] == [IDS[0], IDS[1]]
    with pytest.raises(ValidationError):
        discover_roster(["76561198000001004"], rounds, snapshots, "hash")


@pytest.mark.parametrize("fault", ["restart", "truncated", "missing_freeze", "counter_reset"])
def test_ambiguous_rounds_fail_explicitly(fault):
    events, _, _, _ = sample()
    if fault == "restart": events["round_announce_match_start"].append({"tick": 110})
    if fault == "truncated": events["cs_win_panel_match"] = []
    if fault == "missing_freeze": events["round_freeze_end"].pop()
    if fault == "counter_reset": events["round_start"][1]["total_rounds_played"] = 0
    with pytest.raises(ValidationError):
        build_rounds(events)


def test_round_windows_exclude_warmup_and_new_freeze_but_keep_post_round():
    events, rounds, _, _ = sample()
    events["player_hurt"] = [hurt(t, 0, 5, 1, 99, is_warmup_period=warm) for t, warm in
                             [(5, False), (20, True), (80, False), (81, False), (100, False), (110, False), (191, False)]]
    rows = annotate(events, rounds, {10: 1.0, 80: 2.1})["player_hurt"]
    assert [r["analysis_round"] for r in rows] == [None, None, 1, 1, None, 2, None]
    assert [r["post_round"] for r in rows] == [False, False, False, True, False, False, False]
    assert rows[2]["round_elapsed_seconds"] == pytest.approx(1.1)


def test_damage_caps_overkill_preserves_rounding_team_and_post_round():
    events, rounds, snapshots, roster = sample()
    events["player_hurt"] = [hurt(20, 1, 5, 13, 87), hurt(30, 1, 5, 13, 73),
                             hurt(40, 0, 5, 135, 0), hurt(50, 0, 1, 10, 90), hurt(90, 0, 6, 20, 80)]
    annotated = annotate(events, rounds, {})
    players, _, _ = calculate(rounds, annotated, snapshots, roster)
    p = players[0]
    assert (p["damage"], p["live_damage"], p["post_round_damage"], p["team_damage"]) == (93, 73, 20, 10)
    assert p["adr"] == 46.5
    assert annotated["player_hurt"][1]["health_delta"] == 14
    assert annotated["player_hurt"][1]["effective_damage"] == 13
    assert annotated["player_hurt"][2]["overkill_damage"] == 62


def test_freeze_time_death_is_scored_but_warmup_and_live_metrics_are_excluded():
    from cs2_coach.features import live

    events, rounds, snapshots, roster = sample()
    events["player_death"] = [death(5, 0, 0), death(6, 0, 0, is_warmup_period=True)]
    annotated = annotate(events, rounds, {})
    players, _, _ = calculate(rounds, annotated, snapshots, roster)
    assert players[0]["d"] == players[0]["suicides"] == 1
    assert players[0]["opening_deaths"] == 0
    assert annotated["player_death"][0]["analysis_round"] == 1
    assert annotated["player_death"][0]["pre_live"]
    assert all(not live(e) for e in annotated["player_death"])


@pytest.mark.parametrize("after,expected", [(1, 1), (0, 0), (2, None)])
def test_freeze_death_uses_score_retained_after_reconnect(after, expected):
    from cs2_coach.analysis import reconcile_freeze_deaths

    events, rounds, snapshots, roster = sample()
    snapshots[0] = {IDS[0]: {"deaths_total": 0}}
    snapshots[10][IDS[0]]["deaths_total"] = after
    events["player_death"] = [death(5, 0, 0)]
    events = annotate(events, rounds, {})
    if expected is None:
        with pytest.raises(ValidationError, match="无法唯一核实"):
            reconcile_freeze_deaths(rounds, events, snapshots, roster)
        return
    reconcile_freeze_deaths(rounds, events, snapshots, roster)
    players, _, _ = calculate(rounds, events, snapshots, roster)
    assert players[0]["d"] == expected
    assert events["player_death"][0]["freeze_death_check"]["freeze_end_deaths"] == after


def test_kda_uses_event_assister_and_separates_teamkills_and_suicides():
    events, rounds, snapshots, roster = sample()
    events["player_death"] = [death(20, 0, 5, assister_steamid=IDS[1], assister_team_num=3, assistedflash=True),
                              death(30, 0, 2), death(40, 0, 0), death(50, 6, 1)]
    players, _, _ = calculate(rounds, annotate(events, rounds, {}), snapshots, roster)
    assert (players[0]["k"], players[0]["d"], players[0]["teamkills"], players[0]["suicides"]) == (1, 1, 1, 1)
    assert (players[1]["a"], players[1]["flash_assists"], players[1]["d"]) == (1, 1, 1)
    assert players[0]["opening_kills"] == 1


def test_same_tick_openings_are_not_guessed():
    events, rounds, snapshots, roster = sample()
    events["player_death"] = [death(20, 0, 5), death(20, 1, 6)]
    players, _, warnings = calculate(rounds, annotate(events, rounds, {}), snapshots, roster)
    assert sum(p["opening_kills"] for p in players) == 0
    assert warnings


@pytest.mark.parametrize("attacker", [6, 5])
def test_game_credited_assist_when_enemy_dies_to_friendly_fire_or_suicide(attacker):
    events, rounds, snapshots, roster = sample()
    events["player_death"] = [death(20, attacker, 5, assister_steamid=IDS[0], assister_team_num=3)]
    players, _, _ = calculate(rounds, annotate(events, rounds, {}), snapshots, roster)
    assert players[0]["a"] == 1
    assert players[0]["k"] == 0


def test_assist_against_own_teammate_is_not_enemy_assist():
    events, rounds, snapshots, roster = sample()
    events["player_death"] = [death(20, 6, 1, assister_steamid=IDS[0], assister_team_num=3)]
    players, _, _ = calculate(rounds, annotate(events, rounds, {}), snapshots, roster)
    assert players[0]["a"] == 0


def test_absent_roster_player_is_not_replaced():
    events, rounds, snapshots, roster = sample()
    for snap in snapshots.values(): del snap[IDS[4]]
    players, _, _ = calculate(rounds, annotate(events, rounds, {}), snapshots, roster)
    assert len(players) == 5
    assert players[4]["status"] == "absent" and players[4]["adr"] is None
    assert {p["steamid"] for p in players} == set(IDS[:5])


def test_missing_health_history_is_rejected():
    events, rounds, snapshots, roster = sample()
    events["player_hurt"] = [hurt(20, 0, 5, 10, 50)]
    with pytest.raises(ValidationError, match="血量不连续"):
        calculate(rounds, annotate(events, rounds, {}), snapshots, roster)


def test_reference_floor_is_not_reported_as_exact_or_rating_computed():
    player = {"steamid": IDS[0], "name": "P0", "demo_names": ["P0"], "status": "present", "k": 1, "d": 2, "a": 3, "adr": 96.5}
    reference = {"name": "P0", "k": 1, "d": 2, "a": 3, "adr": 96, "rating": 1.5}
    result = compare([player], [reference])["players"][0]["metrics"]
    assert result["adr"]["status"] == "integer_floor_consistent"
    assert result["rating"]["actual"] is None
    reference["adr"] = 97
    assert compare([player], [reference])["players"][0]["metrics"]["adr"]["status"] == "mismatch"


def test_duplicate_demo_names_need_steamid_reference():
    player = {"steamid": IDS[0], "name": "P0", "demo_names": ["P0"], "status": "present", "k": 1, "d": 2, "a": 3, "adr": 96.5}
    second = {**deepcopy(player), "steamid": IDS[1]}
    reference = {"name": "P0", "k": 1, "d": 2, "a": 3, "adr": 96, "rating": 1.5}
    with pytest.raises(ValidationError, match="无法唯一"):
        compare([player, second], [reference])


def test_roster_keeps_strangers_as_teammates_without_tracking():
    _, rounds, snapshots, old = sample()
    newcomer = '76561198000001004'
    for states in snapshots.values():
        states[newcomer] = states.pop(IDS[4])
        states[newcomer]['name'] = '新人'
    new = discover_roster(IDS[:5], rounds, snapshots, 'another_match')
    assert newcomer in {p['steamid'] for p in new['players']}          # 同队路人照常提取
    assert not next(p for p in new['players'] if p['steamid'] == newcomer)['tracked']
    assert IDS[4] not in {p['steamid'] for p in new['players']}        # 本场没来的人不出现
    assert IDS[4] in {p['steamid'] for p in old['players']}


def takeover_sample():
    events, rounds, snapshots, roster = sample()
    events['player_hurt'] = [hurt(20, 0, 5, 120, 0), hurt(40, 0, 5, 20, 50), hurt(50, 0, 5, 150, 0)]
    events['player_death'] = [death(20, 0, 5), death(50, 0, 5)]
    events['bot_takeover'] = [{'event': 'bot_takeover', 'event_index': 0, 'tick': 30,
                              'user_steamid': IDS[5], 'user_team_num': 2, 'botid': 9,
                              'is_warmup_period': False}]
    states = [{'tick': t, 'steamid': IDS[5], 'health': 0, 'team_num': 2,
               'is_controlling_bot': t == 30, 'CCSPlayerController.m_iPawnHealth': 70 if t == 30 else 0,
               'CCSPlayerController.m_hPawn': 4000 if t == 30 else 3000,
               'CCSPlayerController.m_hPlayerPawn': 2000} for t in (29, 30)]
    return annotate(events, rounds, {}), rounds, snapshots, roster, states


def test_verified_opponent_takeover_uses_actual_bot_health_and_preserves_evidence(tmp_path):
    import pyarrow.parquet as pq
    from cs2_coach.analysis import reconcile_bot_takeovers
    from cs2_coach.pipeline import retained_events, save_table

    events, rounds, snapshots, roster, states = takeover_sample()
    reconcile_bot_takeovers(events, states, roster)
    players, _, warnings = calculate(rounds, events, snapshots, roster)
    assert players[0]['damage'] == 170  # Human 100 + BOT 70, never assume full HP.
    assert players[0]['k'] == 2
    assert events['player_hurt'][1]['health_before'] == 70
    assert events['player_hurt'][2]['overkill_damage'] == 100
    assert events['player_hurt'][1]['user_steamid'] == IDS[5]
    assert warnings
    rows = [e for name, e in retained_events(events, set(IDS[:5])) if name == 'player_hurt']
    save_table(tmp_path / 'hurt.parquet', rows)
    saved = pq.read_table(tmp_path / 'hurt.parquet').to_pylist()
    assert saved[0]['user_bot_takeover'] is None
    assert saved[1]['user_bot_takeover']['health'] == 70


@pytest.mark.parametrize('fault', ['missing_state', 'no_control', 'same_pawn', 'no_death',
                                   'same_tick_damage', 'unknown_health', 'repeat'])
def test_takeover_does_not_relax_validation_for_ambiguous_cases(fault):
    from cs2_coach.analysis import reconcile_bot_takeovers

    events, _, _, roster, states = takeover_sample()
    if fault == 'missing_state': states.pop(0)
    if fault == 'no_control': states[1]['is_controlling_bot'] = False
    if fault == 'same_pawn': states[1]['CCSPlayerController.m_hPawn'] = 2000
    if fault == 'no_death': events['player_death'].pop(0)
    if fault == 'same_tick_damage': events['player_hurt'][1]['tick'] = 30
    if fault == 'unknown_health': states[1]['CCSPlayerController.m_iPawnHealth'] = None
    if fault == 'repeat': events['bot_takeover'].append(dict(events['bot_takeover'][0]))
    with pytest.raises(ValidationError, match='BOT'):
        reconcile_bot_takeovers(events, states, roster)


def test_increasing_health_without_verified_takeover_still_fails():
    events, rounds, snapshots, roster, _ = takeover_sample()
    events['bot_takeover'] = []
    with pytest.raises(ValidationError, match='血量不连续'):
        calculate(rounds, events, snapshots, roster)


def test_target_bot_death_follows_controller_score_not_the_second_life(tmp_path):
    from cs2_coach.analysis import reconcile_bot_takeovers, reconcile_bot_scoreboard
    from cs2_coach.pipeline import save_table
    import pyarrow.parquet as pq
    events, rounds, snapshots, roster, states = takeover_sample()
    roster['players'].append({'steamid': IDS[5], 'name': 'controlled teammate'})
    reconcile_bot_takeovers(events, states, roster)
    counters = [{'tick': tick, 'steamid': IDS[5], 'deaths_total': 1} for tick in (49, 50)]
    reconcile_bot_scoreboard(events, counters, roster)
    players, _, _ = calculate(rounds, events, snapshots, roster)
    controlled = next(p for p in players if p['steamid'] == IDS[5])
    assert controlled['d'] == 1
    assert events['player_death'][1]['user_steamid'] == IDS[5]
    assert events['player_hurt'][2]['enemy_damage'] == 50
    save_table(tmp_path / 'deaths.parquet', events['player_death'])
    saved = pq.read_table(tmp_path / 'deaths.parquet').to_pylist()
    assert saved[0]['bot_score_credit'] is None
    assert saved[1]['bot_score_credit']['user'] is False


@pytest.mark.parametrize('credit', [False, True])
def test_active_bot_kill_and_assist_credit_is_verified(credit):
    from cs2_coach.analysis import reconcile_bot_takeovers, reconcile_bot_scoreboard, score_credit, credited_assist
    events, _, _, roster, states = takeover_sample()
    roster['players'].append({'steamid': IDS[5], 'name': 'controller'})
    kill = dict(events['player_death'][0], tick=45, attacker_steamid=IDS[5], user_steamid=IDS[0],
                attacker_team_num=2, user_team_num=3, event_index=2)
    assist = dict(kill, tick=46, attacker_steamid=IDS[6], assister_steamid=IDS[5],
                  assister_team_num=2, event_index=3)
    events['player_death'].extend([kill, assist])
    reconcile_bot_takeovers(events, states, roster)
    counters = [{'tick': tick, 'steamid': IDS[5], 'kills_total': kills, 'assists_total': assists, 'deaths_total': 1}
                for tick, kills, assists in [(44,0,0),(45,int(credit),0),(46,int(credit),int(credit)),(49,int(credit),int(credit)),(50,int(credit),int(credit))]]
    reconcile_bot_scoreboard(events, counters, roster)
    assert score_credit(kill, 'attacker') is credit
    assert credited_assist(assist, IDS[5]) is credit
    assert score_credit(events['player_death'][1], 'user') is False


@pytest.mark.parametrize('counters', [[], [{'tick':49,'steamid':IDS[5],'deaths_total':1},
                                        {'tick':50,'steamid':IDS[5],'deaths_total':3}]])
def test_bot_scoreboard_missing_or_conflicting_still_blocks(counters):
    from cs2_coach.analysis import reconcile_bot_takeovers, reconcile_bot_scoreboard
    events, _, _, roster, states = takeover_sample()
    roster['players'].append({'steamid':IDS[5]})
    reconcile_bot_takeovers(events, states, roster)
    with pytest.raises(ValidationError, match='计分归属'):
        reconcile_bot_scoreboard(events, counters, roster)


def test_repeated_takeover_requires_an_intervening_death_and_new_pawn():
    from cs2_coach.analysis import reconcile_bot_takeovers
    events, rounds, snapshots, roster, states = takeover_sample()
    second = dict(events['bot_takeover'][0], tick=60, event_index=1)
    events['bot_takeover'].append(second)
    before = dict(states[1], tick=59, **{'CCSPlayerController.m_iPawnHealth':0})
    after = dict(before, tick=60, **{'CCSPlayerController.m_iPawnHealth':40,'CCSPlayerController.m_hPawn':5000})
    states.extend([before,after])
    events['player_hurt'].extend(annotate({'player_hurt':[hurt(70,0,5,20,20),hurt(75,0,5,30,0)]},rounds,{})['player_hurt'])
    events['player_death'].extend(annotate({'player_death':[death(75,0,5)]},rounds,{})['player_death'])
    reconcile_bot_takeovers(events, states, roster)
    players, _, _ = calculate(rounds, events, snapshots, roster)
    assert players[0]['damage'] == 210
    assert events['player_hurt'][-1]['user_bot_takeover']['tick'] == 60
    assert events['player_hurt'][1]['user_bot_takeover']['tick'] == 30


def test_known_world_death_can_close_a_life_without_a_hurt_event():
    from cs2_coach.analysis import reconcile_bot_takeovers
    events, rounds, snapshots, roster, states = takeover_sample()
    events['player_hurt'].pop(0)
    # The explicit death plus controller transition proves that the original life ended.
    reconcile_bot_takeovers(events, states, roster)
    players, _, _ = calculate(rounds, events, snapshots, roster)
    assert players[0]['damage'] == 70
