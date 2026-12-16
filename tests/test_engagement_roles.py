from cs2_coach.engagement_roles import derive_engagements


def fixture():
    rounds = [{'round': 1, 'freeze_end_tick': 0, 'end_tick': 100}]
    rows = [{'steamid': sid, 'tick': t * 10, 'game_time': t,
             'X': x + t * 20, 'Y': 0, 'Z': 0, 'team_num': 2,
             'is_alive': True, 'is_connected': 0}
            for t in range(10) for sid, x in [('a', 0), ('b', 100), ('c', 200)]]
    return rows, rounds


def event(attacker='a', victim='enemy', tick=45):
    return {'analysis_round': 1, 'tick': tick, 'game_time_seconds': tick / 10,
            'attacker_steamid': attacker, 'user_steamid': victim,
            'attacker_team_num': 3 if attacker == 'enemy' else 2,
            'user_team_num': 3 if victim == 'enemy' else 2,
            'weapon': 'ak47', 'enemy_damage': 30, 'event_index': tick}


def run(rows, rounds, hurts, kills, plants=()):
    return derive_engagements(rows, rounds, hurts, kills, plants, {'a', 'b', 'c'})['players']


def test_first_contact_win_and_loss_both_count_attempts():
    rows, rounds = fixture()
    for e, success in [(event(), 1), (event('enemy', 'a'), 0)]:
        p = run(rows, rounds, [e], [e])['a']
        assert p['front_attempts']['value'] == 1
        assert p['opening_attempts_clean']['value'] == 1
        assert p['opening_success_clean']['numerator'] == success
        assert p['opening_success_clean']['denominator'] == 1


def test_followup_first_kill_and_isolated_first_kill_are_not_entry():
    rows, rounds = fixture()
    p = run(rows, rounds, [event('b', tick=44), event()], [event()])['a']
    assert p['front_attempts']['numerator'] == 0
    assert p['opening_attempts_clean']['numerator'] == 0
    for row in rows:
        if row['steamid'] == 'a':
            row['X'] += 2000
    p = run(rows, rounds, [event()], [event()])['a']
    assert p['opening_attempts_clean']['numerator'] == 0


def test_damage_attempt_without_kill_and_trade_attempt_without_success():
    rows, rounds = fixture()
    p = run(rows, rounds, [event()], [])['a']
    assert p['front_attempts']['value'] == 1
    assert p['opening_success_clean']['value'] is None
    death = event('enemy', 'b')
    result = run(rows, rounds, [death, event(tick=55)], [death])
    assert result['a']['trade_attempts']['value'] == 1
    assert result['c']['trade_attempts']['value'] == 0
    assert result['a']['front_attempts']['value'] == 0


def test_missing_positions_stationary_or_postplant_do_not_create_front_contact():
    rows, rounds = fixture()
    assert run([], rounds, [event()], [event()])['a']['front_attempts']['value'] is None
    incomplete = [r for r in rows if r['tick'] != 20]
    assert run(incomplete, rounds, [event()], [event()])['a']['front_attempts']['numerator'] == 0
    assert run(rows, rounds, [event()], [event()], [{'analysis_round': 1, 'tick': 40}])['a']['front_attempts']['numerator'] == 0
    for row in rows:
        row['X'] = 0
    assert run(rows, rounds, [event()], [event()])['a']['front_attempts']['numerator'] == 0


def test_simultaneous_opening_deaths_are_not_given_an_arbitrary_winner():
    rows, rounds = fixture()
    p = run(rows, rounds, [event()], [event(), event('enemy', 'b')])['a']
    assert p['opening_success_clean']['value'] is None
