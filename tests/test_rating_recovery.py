import json

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from cs2_coach import rating_recovery
from cs2_coach.scores import RATING_VERSION


PLAYER = '76561198000000001'
TEAMMATE = '76561198000000002'
OPPONENT = '76561198000000003'
MATCH = 'a' * 64


def _death(index, tick, attacker, victim, *, assist=None):
    side = {PLAYER: 2, TEAMMATE: 2, OPPONENT: 3}
    return {
        'event': 'player_death', 'event_index': index, 'tick': tick, 'analysis_round': 2,
        'pre_live': False, 'post_round': False, 'game_time_seconds': tick / 64,
        'attacker_steamid': attacker, 'user_steamid': victim, 'assister_steamid': assist,
        'attacker_team_num': side[attacker], 'user_team_num': side[victim], 'assister_team_num': side.get(assist),
    }


def _archive(tmp_path, deaths=(), *, recorded=None, ledger=None):
    path = tmp_path / MATCH / 'test-run'
    (path / 'events').mkdir(parents=True)
    roster = [{'steamid': PLAYER, 'tracked': False}, {'steamid': TEAMMATE, 'tracked': True}]
    if ledger is None:
        base = {'steamid': PLAYER, 'side': 'T', 'k': 0, 'd': 0, 'a': 0, 'damage': 0, 'live_damage': 0}
        ledger = [{**base, 'round': n} for n in (1, 2)]
    totals = {key: sum(row[key] for row in ledger) for key in ('k', 'd', 'a', 'damage', 'live_damage')}
    players = [{'steamid': PLAYER, **totals, 'status': 'present', 'rounds_played': len(ledger)},
               {'steamid': TEAMMATE, 'status': 'present', 'local_rating': {'value': .92}}]
    features = {
        'source_demo_sha256': MATCH, 'parsed_run': path.name,
        'coverage': {'missing_trade_event_times': False},
        'players': [
            {'steamid': PLAYER, 'kast_by_round': [
                {'round': 1, 'kill': False, 'assist': False, 'survived': True, 'traded': False, 'kast': True},
            ]},
            {'steamid': TEAMMATE},
        ],
    }
    manifest = {
        'source': {'demo_sha256': MATCH}, 'run_id': path.name, 'status': 'complete',
        'validation_status': 'no_unexplained_differences',
        'event_counts': {
            'player_death': {'saved': len(deaths), 'parsed': len(deaths) if recorded is None else recorded},
            'player_hurt': {'saved': 0, 'parsed': 0},
        },
    }
    files = {'coaching_features': features, 'roster': {'players': roster}, 'players': players,
             'match': {'rounds': [{'round': n, 'winner': 'T', 'freeze_end_tick': n * 100, 'end_tick': n * 100 + 40}
                                  for n in (1, 2)]}}
    for key, value in files.items():
        (path / f'{key}.json').write_text(json.dumps(value))
    if deaths:
        pq.write_table(pa.Table.from_pylist(deaths), path / 'events' / 'player_death.parquet')
    pq.write_table(pa.Table.from_pylist(ledger), path / 'player_rounds.parquet')
    return path, manifest


def _ledger(**second):
    base = {'steamid': PLAYER, 'side': 'T', 'k': 0, 'd': 0, 'a': 0, 'damage': 0, 'live_damage': 0}
    return [{**base, 'round': 1}, {**base, 'round': 2, **second}]


def test_archived_counted_assist_recovers_full_rating_for_teammate(tmp_path):
    death = _death(0, 230, TEAMMATE, OPPONENT, assist=PLAYER)
    path, manifest = _archive(tmp_path, [death], ledger=_ledger(a=1))
    result = rating_recovery.recover_ratings(path, manifest)
    assert set(result) == {PLAYER}
    rating = result[PLAYER]
    assert rating['version'] == RATING_VERSION
    assert rating['inputs'] == {'kills': 0, 'deaths': 0, 'assists': 1, 'rounds': 2, 'live_damage': 0,
                                'classic_kast_numerator': 2, 'kast_numerator': 2, 'kast_denominator': 2,
                                'multikill_rounds': 0}
    assert rating['recovery']['rounds'][1] == {
        'round': 2, 'kast': True, 'source': 'assist', 'events': [rating_recovery.ref(death)],
    }


def test_one_unknown_personal_round_leaves_rating_absent(tmp_path):
    path, manifest = _archive(tmp_path)
    assert rating_recovery.recover_ratings(path, manifest) == {}


def test_recovered_loss_with_only_survival_does_not_inflate_rating(tmp_path):
    path, manifest = _archive(tmp_path)
    _start_snapshot(path, manifest)
    match = json.loads((path / 'match.json').read_bytes())
    match['rounds'][1]['winner'] = 'CT'
    (path / 'match.json').write_text(json.dumps(match))
    rating = rating_recovery.recover_ratings(path, manifest)[PLAYER]
    assert rating['recovery']['rounds'][1]['survived'] is True
    assert rating['inputs']['classic_kast_numerator'] == 2
    assert rating['inputs']['kast_numerator'] == 1
    assert rating['coverage']['lost_survival_rounds'] == [2]


def _start_snapshot(path, manifest, **overrides):
    state = dict(steamid=PLAYER, tick=200, total_rounds_played=1, health=100, is_alive=True,
                 is_connected=0, team_num=2, is_controlling_bot=False)
    pq.write_table(pa.Table.from_pylist([{**state, **overrides}]), path / 'player_snapshots.parquet')
    for name in ('player_spawn', 'player_disconnect', 'bot_takeover'):
        manifest['event_counts'][name] = {'parsed': 0, 'saved': 0}


@pytest.mark.parametrize('life_event', ['player_spawn', 'player_disconnect', 'bot_takeover'])
def test_archived_life_requires_verified_start_and_uninterrupted_presence(tmp_path, life_event):
    path, manifest = _archive(tmp_path)
    _start_snapshot(path, manifest, health=0)
    assert rating_recovery.recover_ratings(path, manifest) == {}
    _start_snapshot(path, manifest)
    rating = rating_recovery.recover_ratings(path, manifest)[PLAYER]
    assert rating['inputs']['kast_numerator'] == 2
    assert rating['recovery']['rounds'][1]['source'] == 'archived_life'
    event = {**_death(0, 215, OPPONENT, PLAYER), 'event': life_event}
    pq.write_table(pa.Table.from_pylist([event]), path / 'events' / (life_event + '.parquet'))
    manifest['event_counts'][life_event] = {'parsed': 1, 'saved': 1}
    assert rating_recovery.recover_ratings(path, manifest) == {}


def test_archived_life_only_proves_untraded_death_if_no_later_gap(tmp_path):
    death = _death(1, 210, OPPONENT, PLAYER)
    path, manifest = _archive(tmp_path, [death], recorded=2, ledger=_ledger(d=1))
    _start_snapshot(path, manifest)
    recovered = rating_recovery.recover_ratings(path, manifest)[PLAYER]
    assert recovered['inputs']['kast_numerator'] == 1
    assert recovered['recovery']['rounds'][1]['survived'] is False
    manifest['event_counts']['player_death']['parsed'] = 3
    assert rating_recovery.recover_ratings(path, manifest) == {}


def test_trade_is_final_before_later_gap_but_not_when_gap_can_change_assignment(tmp_path):
    deaths = [_death(0, 210, OPPONENT, PLAYER), _death(1, 220, TEAMMATE, OPPONENT),
              _death(2, 230, OPPONENT, TEAMMATE)]
    path, manifest = _archive(tmp_path, deaths, recorded=4, ledger=_ledger(d=1))
    _start_snapshot(path, manifest)
    recovered = rating_recovery.recover_ratings(path, manifest)[PLAYER]
    assert recovered['recovery']['rounds'][1]['source'] == 'trade'
    deaths[1]['event_index'], deaths[2]['event_index'] = 2, 3
    pq.write_table(pa.Table.from_pylist(deaths), path / 'events/player_death.parquet')
    assert rating_recovery.recover_ratings(path, manifest) == {}


def test_trade_recovery_requires_the_complete_round_death_stream(tmp_path):
    deaths = [_death(0, 210, OPPONENT, PLAYER), _death(1, 230, TEAMMATE, OPPONENT)]
    path, manifest = _archive(tmp_path, deaths, ledger=_ledger(d=1))
    result = rating_recovery.recover_ratings(path, manifest)
    assert result[PLAYER]['recovery']['rounds'][1]['source'] == 'trade'
    manifest['event_counts']['player_death']['parsed'] = 3
    assert rating_recovery.recover_ratings(path, manifest) == {}


def test_unverified_bot_score_cannot_fill_own_kast(tmp_path):
    death = _death(0, 230, PLAYER, OPPONENT)
    death['attacker_bot_takeover'] = {'pawn_handle': 7, 'tick': 220}
    path, manifest = _archive(tmp_path, [death], ledger=_ledger(k=1))
    assert rating_recovery.recover_ratings(path, manifest) == {}


def test_demo_decision_snapshot_proves_a_zero_kast_round(tmp_path, monkeypatch):
    death = _death(0, 210, OPPONENT, PLAYER)
    path, manifest = _archive(tmp_path, [death], ledger=_ledger(d=1))

    def decision(demo, digest, rounds, roster, ids, unresolved):
        assert unresolved == {2}
        return [death], [], {(2, PLAYER): {'tick': 240, 'health': 0, 'survived': False}}

    monkeypatch.setattr(rating_recovery, '_demo_evidence', decision)
    result = rating_recovery.recover_ratings(path, manifest, demo=tmp_path / 'game.dem')
    rating = result[PLAYER]
    assert (rating['inputs']['kast_numerator'], rating['inputs']['kast_denominator']) == (1, 2)
    assert rating['recovery']['rounds'][1]['source'] == 'death_and_decision_snapshot'
    assert rating['recovery']['source'] == 'demo'


def test_demo_digest_checked_before_decoding(tmp_path):
    path, manifest = _archive(tmp_path)
    demo = tmp_path / 'different.dem'
    demo.write_bytes(b'synthetic demo with different digest')
    with pytest.raises(rating_recovery.ValidationError, match='摘要'):
        rating_recovery.recover_ratings(path, manifest, demo=demo)


def test_decision_snapshot_rejects_personal_life_transition():
    rounds = [{'round': 1, 'freeze_end_tick': 10, 'end_tick': 30}]
    initial = {sid: {'team_num': 2} for sid in (PLAYER, TEAMMATE)}
    alive = {'team_num': 2, 'health': 30, 'is_alive': True, 'is_connected': 0,
             'is_controlling_bot': False, 'total_rounds_played': 1}
    end = {sid: alive for sid in (PLAYER, TEAMMATE)}
    events = {
        'bot_takeover': [{'analysis_round': 1, 'tick': 20, 'user_steamid': TEAMMATE,
                          'pre_live': False, 'post_round': False}],
    }
    result = rating_recovery.decision_snapshots(rounds, events, {10: initial, 30: end}, {PLAYER, TEAMMATE}, {1})
    assert result == {(1, PLAYER): {'tick': 30, 'health': 30, 'survived': True}}


def test_counted_freeze_death_requires_two_dead_snapshots_and_no_return_to_play():
    rounds = [{'round': 2, 'winner': 'CT', 'freeze_end_tick': 200, 'end_tick': 240}]
    death = {**_death(0, 190, PLAYER, PLAYER), 'pre_live': True,
             'freeze_death_check': {'status': 'counted', 'freeze_end_tick': 200, 'freeze_end_deaths': 1}}
    start = dict(team_num=2, is_alive=False, health=0, is_connected=8, deaths_total=1,
                 total_rounds_played=1, is_controlling_bot=False)
    end = dict(start, total_rounds_played=2, is_connected=0)
    states = {200: {PLAYER: start}, 240: {PLAYER: end}}
    events = {'player_death': [death]}
    player = {'status': 'present', 'rounds_played': 1, 'k': 0, 'd': 1, 'a': 0, 'damage': 0, 'live_damage': 0}

    def decisions():
        return rating_recovery.decision_snapshots(rounds, events, states, {PLAYER}, {2})

    result = rating_recovery.recover_personal_ratings(
        {PLAYER: player}, {PLAYER: {}}, [{'round': 1, 'freeze_end_tick': 10, 'end_tick': 80}, *rounds],
        [death], [], 1, decisions(), {}, _ledger(d=1)[1:], source='demo')
    assert result[PLAYER]['inputs']['deaths'] == 0
    assert result[PLAYER]['inputs']['kast_numerator'] == 0
    assert result[PLAYER]['recovery']['rounds'][0]['source'] == 'counted_freeze_death'
    death['freeze_death_check']['status'] = 'not_retained_on_scoreboard'
    assert 'freeze_death' not in decisions()[2, PLAYER]
    death['freeze_death_check']['status'] = 'counted'
    events['player_spawn'] = [{'user_steamid': PLAYER, 'analysis_round': 2, 'tick': 215}]
    assert not decisions()
