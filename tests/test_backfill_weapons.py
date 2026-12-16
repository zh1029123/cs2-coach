from pathlib import Path
from shutil import copytree
from unittest.mock import Mock

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from cs2_coach.inputs import sha256
from cs2_coach.service import read
from cs2_coach.storage import atomic_json
from cs2_coach.weapons import POLICY
from scripts import backfill_weapons, repair_review_data


def weapon_run(data):
    demo = data / 'sample.dem'
    demo.write_bytes(b'PBDEMS2\x00synthetic')
    key = sha256(demo)
    run = data / 'parsed' / key / 'selected'
    sid, foe = '76561198000000001', '76561198000000002'
    events = {
        'player_death': [
            {'event': 'player_death', 'event_index': 0, 'analysis_round': 1, 'tick': 672,
             'attacker_steamid': sid, 'user_steamid': foe, 'attacker_team_num': 2, 'user_team_num': 3,
             'weapon': 'usp_silencer', 'headshot': False, 'game_time_seconds': 10.5, 'round_elapsed_seconds': 4.0,
             'user_entity_id': 101, 'user_entity_serial': 1},
            {'event': 'player_death', 'event_index': 1, 'analysis_round': 1, 'tick': 800,
             'attacker_steamid': foe, 'user_steamid': sid, 'attacker_team_num': 3, 'user_team_num': 2,
             'weapon': 'ak47', 'headshot': False, 'game_time_seconds': 12.5, 'round_elapsed_seconds': 6.0,
             'user_entity_id': 100, 'user_entity_serial': 1},
        ],
        'player_hurt': [{'event': 'player_hurt', 'event_index': 0, 'analysis_round': 1, 'tick': 672,
                         'attacker_steamid': sid, 'user_steamid': foe, 'attacker_team_num': 2, 'user_team_num': 3,
                         'weapon': 'usp_silencer', 'enemy_damage': 25}],
        'weapon_fire': [{'event': 'weapon_fire', 'event_index': 0, 'analysis_round': 1, 'tick': 672,
                         'user_steamid': sid, 'weapon': 'usp_silencer'}],
    }
    atomic_json(data / 'service/matches' / f'{key}.json', {'id': key, 'parsed': str(run)})
    atomic_json(run / 'manifest.json', {
        'status': 'complete', 'validation_status': 'no_unexplained_differences',
        'source': {'demo_sha256': key}, 'demo_path': str(demo),
        'event_counts': {name: {'saved': len(rows)} for name, rows in events.items()},
    })
    atomic_json(run / 'players.json', [{'steamid': sid, 'status': 'present'}])
    atomic_json(run / 'match.json', {'map_name': 'de_dust2'})
    atomic_json(run / 'coaching_features.json', {'weapon_policy': {'version': 'weapon_stats_v7'}, 'players': [{
        'steamid': sid, 'weapon_policy_version': 'weapon_stats_v7', 'weapons': [{'key': 'ak47'}],
        'economy_by_round': [{'round': n, 'inventory': ['AK-47', 'USP-S']} for n in (1, 2)],
    }]})
    atomic_json(run / 'ai_input.json', {'untouched': True})
    (run / 'events').mkdir()
    for name, rows in events.items():
        pq.write_table(pa.Table.from_pylist(rows), run / 'events' / (name + '.parquet'))
    return run, demo, (sid, 800, 100, 1)


@pytest.mark.parametrize('mode', ['weapons', 'review'])
def test_backfill_publishes_observed_usage_and_consistent_versions(tmp_path, monkeypatch, mode):
    run, _, death = weapon_run(tmp_path)
    path = run / 'coaching_features.json'
    before = path.read_bytes()
    older = run.with_name('older')
    copytree(run, older)
    decoder = Mock()
    decoder.spotted_masks.return_value = []
    decoder.death_active_weapons.return_value = {death: 'usp_silencer'}
    monkeypatch.setattr(backfill_weapons, 'Decoder', Mock(return_value=decoder))
    monkeypatch.setattr(repair_review_data, 'utility_for_run', Mock(return_value=(None, '无可用道具')))

    if mode == 'weapons':
        (preview,), path_preview, skipped = backfill_weapons.backfill(tmp_path, False)
        assert preview['pending'] and not skipped and not path_preview.exists()
        (_,), archive, skipped = backfill_weapons.backfill(tmp_path, True)
        assert not skipped
    else:
        assert repair_review_data.repair(tmp_path)['changed'] == 1
        assert not (tmp_path / 'service/worker.lock').exists()
        result = repair_review_data.repair(tmp_path, True)
        assert result['changed'] == 1
        archive = Path(result['archive'])

    saved = read(path)
    player, = saved['players']
    assert saved['weapon_policy']['version'] == player['weapon_policy_version'] == POLICY['version']
    assert player['weapon_coverage']['actual_known_deaths'] == 1
    by_weapon = {row['key']: row for row in player['weapons']}
    assert by_weapon['usp_silencer']['usage']['adr'] == {'damage': 25, 'rounds': 1, 'value': 25}
    assert by_weapon['usp_silencer']['usage']['kd'] == {'kills': 1, 'deaths': 1, 'value': 1}
    assert by_weapon['ak47']['adr']['value'] is None and by_weapon['ak47']['kd']['deaths'] == 0
    assert by_weapon['usp_silencer']['accuracy']['numerator'] == 1
    assert read(run / 'ai_input.json') == {'untouched': True}
    assert (older / path.name).read_bytes() == before
    assert (archive / path.relative_to(tmp_path)).read_bytes() == before


@pytest.mark.parametrize('missing', ['fire', 'demo', 'holding'])
def test_backfill_preserves_old_policy_when_required_evidence_is_missing(tmp_path, monkeypatch, missing):
    run, demo, _ = weapon_run(tmp_path)
    path = run / 'coaching_features.json'
    before = path.read_bytes()
    decoder = Mock()
    decoder.spotted_masks.return_value = []
    decoder.death_active_weapons.return_value = {}
    monkeypatch.setattr(backfill_weapons, 'Decoder', Mock(return_value=decoder))
    if missing == 'fire':
        (run / 'events/weapon_fire.parquet').unlink()
    if missing == 'demo':
        demo.unlink()
    (result,), archive, skipped = backfill_weapons.backfill(tmp_path, True, force=True)
    assert not result['pending'] and len(skipped) == 1
    assert {'fire': '开火', 'demo': 'Demo', 'holding': '持枪'}[missing] in skipped[0][1]
    assert path.read_bytes() == before and not archive.exists()
