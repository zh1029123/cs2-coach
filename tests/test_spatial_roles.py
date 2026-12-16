from cs2_coach.spatial_roles import derive_positions


def fixture(moving=False):
    rounds = [{'round': 1, 'freeze_end_tick': 0, 'end_tick': 40,
               'freeze_end_game_time': 100, 'end_game_time': 140}]
    rows = []
    for t in range(41):
        for sid, x in [('a', 1000 + t * 20 if moving else 1000), ('b', 0), ('c', 50)]:
            rows.append({'steamid': sid, 'tick': t, 'X': x, 'Y': 0, 'Z': 0,
                         'game_time': 100 + t, 'is_alive': True, 'is_connected': 0, 'team_num': 2})
    kill = {'attacker_steamid': 'a', 'user_steamid': 'enemy', 'attacker_team_num': 2, 'user_team_num': 3,
            'analysis_round': 1, 'tick': 30, 'game_time_seconds': 130, 'weapon': 'ak47', 'event_index': 4}
    return rounds, rows, kill


def test_moving_separated_kill_is_lurk_evidence_not_ambush():
    rounds, rows, kill = fixture(True)
    result = derive_positions(rows, rounds, [kill], [], {'a', 'b', 'c'})['players']['a']
    assert result['lurk_time']['numerator'] > 0
    assert result['lurk_kills']['numerator'] == 1
    assert result['ambush_kills']['numerator'] == 0
    assert result['lurk_kills']['evidence'][0]['event_tick'] == 30


def test_zero_game_time_is_valid_but_missing_time_is_not():
    rounds, rows, kill = fixture()
    rounds[0]['freeze_end_game_time'] = 0
    rounds[0]['end_game_time'] = 40
    for row in rows:
        row['game_time'] -= 100
    kill['game_time_seconds'] -= 100
    assert derive_positions(rows, rounds, [kill], [], {'a', 'b', 'c'})['players']['a']['ambush_kills']['numerator'] == 1
    rounds[0]['freeze_end_game_time'] = None
    assert derive_positions(rows, rounds, [kill], [], {'a', 'b', 'c'})['players']['a']['ambush_kills']['value'] is None


def test_stationary_separated_kill_has_ambush_evidence_and_excludes_snipers():
    rounds, rows, kill = fixture()
    result = derive_positions(rows, rounds, [kill], [], {'a', 'b', 'c'})['players']['a']
    assert result['ambush_kills']['numerator'] == 1
    assert result['lurk_kills']['numerator'] == 0
    kill['weapon'] = 'awp'
    assert derive_positions(rows, rounds, [kill], [], {'a', 'b', 'c'})['players']['a']['ambush_kills']['denominator'] == 0


def test_postplant_clutch_missing_windows_and_opponents_do_not_count():
    rounds, rows, kill = fixture()
    result = derive_positions(rows, rounds, [kill], [{'analysis_round': 1, 'tick': 25}], {'a', 'b', 'c'})
    assert result['players']['a']['ambush_kills']['denominator'] == 0
    for s in rows:
        if s['steamid'] == 'c':
            s['is_alive'] = False
    assert derive_positions(rows, rounds, [kill], [], {'a', 'b', 'c'})['players']['a']['ambush_kills']['denominator'] == 0
    rounds, rows, kill = fixture()
    rows = [r for r in rows if r['tick'] < 25 or r['tick'] > 28]
    result = derive_positions(rows, rounds, [kill], [], {'a', 'b', 'c'})
    assert result['players']['a']['ambush_kills']['denominator'] == 0
    assert set(result['players']) == {'a', 'b', 'c'}
