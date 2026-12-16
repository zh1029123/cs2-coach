"""Exercise both parse and archive paths from decoded synthetic events through persisted data."""

import json
from pathlib import Path

import pyarrow.parquet as pq
import pytest

from cs2_coach import pipeline
from cs2_coach.coach import evidence_input
from cs2_coach.parser import EVENTS
from cs2_coach.scores import player_totals, player_weapons
from cs2_coach.weapon_usage import death_key
from scripts.recover_archived_metrics import archive, compare, read_reparse
from tests.test_integration import assert_repeat_features


ACCOUNTS = [str(76561198000000000 + i) for i in range(1, 11)]
TEAM = set(ACCOUNTS[:5])
PLAYER, MATE, OPPONENT, OTHER = ACCOUNTS[0], ACCOUNTS[1], ACCOUNTS[5], ACCOUNTS[6]


class DecodedDemo:
    """Supply the decoder interface. All processing after decoding uses the normal pipeline."""

    def __init__(self, path):
        self.parser = self
        self.available_events = set(EVENTS)

    def parse_header(self):
        return {'map_name': 'de_nuke'}

    def events(self):
        result = {name: [] for name in EVENTS}

        def emit(name, tick, **fields):
            result[name].append(dict(event=name, event_index=len(result[name]), tick=tick,
                                     is_warmup_period=False, **fields))

        def shot(tick, attacker, victim, side, gun, damage, remaining):
            emit('weapon_fire', tick, user_steamid=attacker, weapon=gun)
            actors = dict(attacker_steamid=attacker, attacker_team_num=side, user_steamid=victim,
                          user_team_num=5-side, user_entity_id=100+ACCOUNTS.index(victim), user_entity_serial=1)
            emit('player_hurt', tick, weapon=gun, health=remaining, dmg_health=damage, **actors)
            if remaining == 0:
                # 5E may label only the death, leaving the shot and damage unprefixed.
                label = '5ExVITALITY_' + gun if attacker == PLAYER else gun
                emit('player_death', tick, weapon=label, assister_steamid=None, headshot=True, **actors)

        emit('round_start', 10, total_rounds_played=0)
        emit('round_announce_match_start', 20)
        emit('round_freeze_end', 20)
        shot(100, PLAYER, OPPONENT, 2, 'ak47', 120, 0)
        emit('round_end', 210, total_rounds_played=1, winner='T', reason='t_win')
        shot(220, PLAYER, OTHER, 2, 'ak47', 25, 75)
        emit('round_start', 250, total_rounds_played=1)
        emit('round_freeze_end', 260)
        shot(350, OPPONENT, PLAYER, 2, 'ak47', 100, 0)
        shot(410, MATE, OPPONENT, 3, 'm4a1', 100, 0)
        emit('round_end', 450, total_rounds_played=2, winner='CT', reason='ct_win')
        emit('cs_win_panel_match', 480)
        return result

    def times(self, ticks):
        return {tick: tick/64 for tick in ticks}

    def snapshots(self, ticks):
        rows = []
        for tick in sorted(set(ticks)):
            for index, account in enumerate(ACCOUNTS):
                initial = 2 if account in TEAM else 3
                rows.append(dict(steamid=account, name=f'Synthetic-{index}', tick=tick,
                                 total_rounds_played=int(tick >= 250)+int(tick >= 480),
                                 team_num=initial if tick < 250 else 5-initial,
                                 team_rounds_total=2 if account in TEAM else 0,
                                 health=100, is_alive=True, is_connected=True, inventory=['USP-S'],
                                 kills_total=int(account in (PLAYER, MATE, OPPONENT)),
                                 deaths_total=2 if account == OPPONENT else int(account == PLAYER), assists_total=0))
        return rows

    def shooting_states(self, ticks, ids):
        return [], {'status': 'synthetic_positions', 'tick_interval_seconds': 1/64}

    def spotted_masks(self, lookup):
        return []

    def death_active_weapons(self, deaths, ids):
        return {death_key(event): 'galilar' for event in deaths if event.get('user_steamid') in ids}

    def positions(self, requests):
        return [dict(steamid=sid, tick=tick, X=0, Y=0, Z=0) for sid, ticks in requests.items() for tick in ticks]

    def parse_ticks(self, props, *, players, ticks):
        return [dict(steamid=str(sid), tick=tick, X=0, Y=0, Z=0, game_time=tick/64,
                     team_num=2 if tick < 250 else 3, is_alive=True, is_connected=True)
                for sid in players for tick in ticks]


def test_decoded_events_agree_across_pipeline_archives_and_player_aggregates(tmp_path, monkeypatch):
    clip, roster = tmp_path / 'synthetic.dem', tmp_path / 'steamid.csv'
    clip.write_bytes(b'PBDEMS2\x00fixture')
    roster.write_text(f'steamid\n{PLAYER}\n')
    monkeypatch.setattr(pipeline, 'Decoder', DecodedDemo)
    workspace = tmp_path / 'independent'
    selected = Path(pipeline.run(clip, roster, data_dir=tmp_path / 'data')['output'])
    repeated = Path(pipeline.run(clip, roster, data_dir=workspace / 'data')['output'])

    def saved(name):
        return json.loads((selected / name).read_bytes())

    key = selected.parent.name
    manifest = saved('manifest.json')
    assert manifest['validation_status'] == 'no_unexplained_differences'
    scores = saved('validation.json')['scoreboard']
    assert len(scores) == 5 and all(score['matches'] for score in scores)
    players = {p['steamid']: p for p in saved('players.json')}
    assert set(players) == TEAM and players[PLAYER]['tracked'] and not players[MATE]['tracked']
    rows = pq.read_table(selected / 'player_rounds.parquet').to_pylist()
    assert {r['steamid'] for r in rows} == TEAM
    for sid, stats in players.items():
        for field in ('k', 'd', 'a', 'damage', 'live_damage'):
            assert sum(row[field] for row in rows if row['steamid'] == sid) == stats[field]
    assert (players[PLAYER]['damage'], players[PLAYER]['live_damage']) == (125, 100)
    assert players[PLAYER]['rws']['value'] == players[MATE]['rws']['value'] == 50
    assert players[PLAYER]['local_rating']['inputs']['live_damage'] == 100

    exact = read_reparse(repeated, selected, key, workspace)
    historical = archive(selected, manifest)
    comparison = compare(exact, historical)
    assert [comparison[k] for k in ('rating_overlap', 'adr_overlap', 'accuracy_overlap')] == [5, 2, 2]
    assert not any(v for name, v in comparison.items() if name.endswith('_different'))
    assert exact[PLAYER]['weapons']['galilar']['kd'] == {'kills': 0, 'deaths': 1, 'value': 0.0}
    assert exact[PLAYER]['weapons']['ak47']['event_counts'] == {'kills': 1, 'headshot_kills': 1}
    assert historical[PLAYER]['weapons']['ak47']['event_counts'] == {'kills': 1, 'headshot_kills': 1}
    assert exact[PLAYER]['weapons']['ak47']['kd']['kills'] == 1
    assert historical[PLAYER]['weapons']['ak47']['adr'] == {'damage': 100, 'rounds': 1, 'value': 100.0}
    first_features = saved('coaching_features.json')
    repeated_features = json.loads((repeated / 'coaching_features.json').read_bytes())
    assert_repeat_features(first_features, selected, repeated_features, repeated)
    for bad_field in ({'parsed_run': selected.name}, {'source_demo_sha256': '0' * 64}, {'players': []}):
        with pytest.raises(AssertionError):
            assert_repeat_features(first_features, selected, {**repeated_features, **bad_field}, repeated)
    features = next(row for row in first_features['players'] if row['steamid'] == PLAYER)
    entry = {'stats': players[PLAYER], 'features': features, 'outcome': 'win'}
    assert player_totals([entry])['adr']['value'] == 62.5
    ak, = player_weapons([entry], weapon='ak47')['weapons']
    assert ak['adr']['value'] == 100 and ak['accuracy']['denominator'] == 1
    assert ak['kills'] == ak['headshot_kills'] == ak['kd']['kills'] == 1
    for name in ('spatial_roles_v2', 'engagement_roles_v1', 'coordination_v1', 'heatmap_v1', 'utility_v1'):
        sidecar = saved(name + '.json')
        assert sidecar['source_demo_sha256'] == key and sidecar['parsed_run'] == selected.name
        assert set(sidecar['players']) <= TEAM

    assert evidence_input(selected, PLAYER)['base']['steamid'] == PLAYER
    assert saved('ai_input.json')['parsed_run'] == selected.name != repeated.name
    (selected / 'ai_input.json').write_bytes((repeated / 'ai_input.json').read_bytes())
    with pytest.raises(ValueError, match='解析运行'):
        evidence_input(selected, PLAYER)


def test_new_demo_fills_individual_ratings_without_changing_clutch_coverage(tmp_path, monkeypatch):
    class OpponentSpawn(DecodedDemo):
        def events(self):
            events = super().events()
            events['player_spawn'] = [dict(event='player_spawn', event_index=0, tick=140,
                                           user_steamid=OPPONENT, is_warmup_period=False)]
            return events

        def snapshots(self, ticks):
            rows = super().snapshots(ticks)
            for row in rows:
                if row['tick'] == 210:
                    row.update(total_rounds_played=1, is_connected=0, is_controlling_bot=False)
            return rows

    clip, roster = tmp_path / 'sample.dem', tmp_path / 'roster.csv'
    clip.write_bytes(b'PBDEMS2\x00fixture')
    roster.write_text(f'steamid\n{PLAYER}\n')
    monkeypatch.setattr(pipeline, 'Decoder', OpponentSpawn)
    run = pipeline.run(clip, roster, data_dir=tmp_path / 'data')
    output = Path(run['output'])
    features = json.loads((output / 'coaching_features.json').read_bytes())
    stats = {row['steamid']: row for row in run['players']}
    assert features['coverage']['clutch_kast_excluded_rounds'][0]['round'] == 1
    for row in features['players']:
        assert row['kast']['denominator'] == 1
        assert row['rating_evidence']['rounds'][0]['source'] == (
            'kill' if row['steamid'] == PLAYER else 'decision_snapshot')
        rating = stats[row['steamid']]['local_rating']
        assert rating['value'] is not None and rating['inputs']['kast_denominator'] == 2
    assert b'rating_evidence' not in (output / 'ai_input.json').read_bytes()
    assert b'personal_round_evidence_v1' not in (output / 'ai_input.json').read_bytes()
    assert pipeline.run(clip, data_dir=tmp_path / 'data')['players'] == run['players']
