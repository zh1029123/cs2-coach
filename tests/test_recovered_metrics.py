import concurrent.futures as cf
import json
from pathlib import Path
import runpy
import sys

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from cs2_coach.recovered_metrics import load_recovery, recovered_players, use_player_rating, use_rating, use_weapons
from cs2_coach import pipeline, storage
from cs2_coach.inputs import sha256
from cs2_coach.scores import player_weapons
from cs2_coach.storage import atomic_json
from cs2_coach.weapons import POLICY
from scripts import recover_archived_metrics

def test_display_recovery_only_applies_to_exact_selected_parse_without_mutation():
    sid="76561198000000001"
    rating={"version":"local_linear_v3","value":1.22}
    recovery={"example":{"run":"validated","players":{sid:{"rating":rating}}}}
    assert recovered_players(recovery,"example","path/older")=={}
    original={"statistics_eligible":True,"players":[{"steamid":sid,"stats":{"local_rating":{"value":1.12}}}]}
    result=use_rating(original,recovered_players(recovery,"example","path/validated"))
    assert result["players"][0]["stats"]["local_rating"]==rating
    assert use_player_rating(original["players"][0]["stats"], {"rating": rating}) == result["players"][0]["stats"]
    assert original["players"][0]["stats"]["local_rating"]["value"]==1.12
    assert use_rating({**original,"statistics_eligible":False},recovery)["players"]==original["players"]

def test_restored_accuracy_and_adr_do_not_relabel_freeze_end_kd_or_double_count():
    base={"key":"ak47","name":"AK-47","class":"rifle","icon":"ak47.webp","kills":15,"headshot_kills":7,
          "accuracy":{"numerator":10,"denominator":100},"adr":{"damage":600,"rounds":10},"kd":{"kills":15,"deaths":20}}
    old={"weapon_policy_version":"weapon_stats_v7","weapons":[base]}
    adr={"damage":450,"rounds":5}
    kd={"kills":9,"deaths":6}
    exact=use_weapons(old,{"ak47":{"accuracy":{"numerator":15,"denominator":50},"adr":adr,"kd":kd}})
    native={"weapon_policy_version":POLICY["version"],"weapons":[{**base,"matching_reliable":True,"usage":{"adr":adr,"kd":kd}}]}
    recovered_native=use_weapons(native,{"ak47":{"accuracy":{"numerator":15,"denominator":50},"adr":adr,"kd":kd}})
    partial=use_weapons(old,{"ak47":{"accuracy":{"numerator":20,"denominator":50},"adr":adr}})
    result=player_weapons([{"features":r} for r in (exact,recovered_native,partial)],weapon="ak47")["weapons"][0]
    assert result["kills"]==45
    assert result["accuracy"]=={"numerator":50,"denominator":150,"value":0.3333}
    assert result["adr"]=={"damage":1350,"rounds":15,"value":90.0}
    assert result["coverage"]["kd_matches"]==2
    assert result["kd"]["value"]==1.5
    assert result["historical_v7"]["kd"]["value"]==0.75
    assert "recovered_metrics" not in base


def test_recovered_credited_kills_replace_once_and_never_supply_a_missing_usage_kd():
    base = {"key": "ak47", "kills": 1, "headshot_kills": 0, "name": "AK-47", "class": "rifle", "icon": None}
    old = {"weapon_policy_version": "weapon_stats_v7", "weapons": [base]}
    metrics = {"ak47": {"event_counts": {"kills": 6, "headshot_kills": 3}, "kd": {"kills": 5, "deaths": 2}},
               "galilar": {"event_counts": {"kills": 2, "headshot_kills": 1}}}
    result = use_weapons(old, metrics)
    assert result == use_weapons(result, metrics)
    assert base["kills"] == 1 and "recovered_metrics" not in base
    ak, = player_weapons([{"features": result}], weapon="ak47")["weapons"]
    assert (ak["kills"], ak["headshot_kills"], ak["kd"]["value"]) == (6, 3, 2.5)
    added, = player_weapons([{"features": result}], weapon="galilar")["weapons"]
    assert added["kills"] == 2 and added["kd"]["value"] is None
    for invalid in ({"kills": 5}, {"kills": True, "headshot_kills": 0}, {"kills": 2, "headshot_kills": 3}):
        row = use_weapons(old, {"ak47": {"event_counts": invalid}, "galilar": {"event_counts": invalid}})
        assert [w["kills"] for w in row["weapons"]] == [1]


def test_recovered_death_only_weapon_contributes_without_creating_legacy_samples():
    old = {"weapon_policy_version": "weapon_stats_v7", "weapons": []}
    restored = use_weapons(old, {"galilar": {"kd": {"kills": 0, "deaths": 1, "value": 0.0}}})
    assert old["weapons"] == []
    historical = player_weapons([{"features": restored}], weapon="galilar")["weapons"][0]
    assert historical["kd"]["deaths"] == 1
    assert historical["historical_v7"] is None
    assert player_weapons([{"features": restored}])["weapons"] == []

    current = {"weapon_policy_version": POLICY["version"], "weapons": [
        {"key": "galilar", "name": "Galil AR", "class": "rifle", "icon": "galilar.webp", "kills": 5,
         "headshot_kills": 2, "usage": {"kd": {"kills": 5, "deaths": 2}}},
    ]}
    no_exposure = {"weapon_policy_version": POLICY["version"], "weapons": [
        {**current["weapons"][0], "kills": 0, "headshot_kills": 0,
         "usage": {"kd": {"kills": 0, "deaths": 0}, "adr": {"damage": 0, "rounds": 0}}},
    ]}
    result = player_weapons([{"features": row} for row in (restored, current, no_exposure)])["weapons"][0]
    assert result["kd"] == {"kills": 5, "deaths": 3, "value": 1.667, "deaths_by_weapon": None}
    assert result["coverage"]["kd_matches"] == 2
    assert result["coverage"]["adr_matches"] == 0


def test_non_mapping_recovery_files_treated_as_unavailable(tmp_path):
    path = tmp_path / "reference" / "historical_metric_recovery.json"
    path.parent.mkdir()
    path.write_text('{"version":1,"matches":[]}')
    assert load_recovery(tmp_path) == {}
    assert recovered_players({"a": {"run": "r1", "players": ["fixture"]}}, "a", "r1") == {}


@pytest.mark.parametrize('mismatch', [None, 'legacy', 'source', 'score', 'roster', 'run', 'accounts',
                                      'missing_player', 'duplicate_player', 'player_tracked', 'player_status',
                                      'roster_source', 'roster_hash', 'feature_players'])
def test_recovery_assembly_rechecks_reparse_before_binding_to_selected_run(tmp_path, monkeypatch, mismatch):
    project, workspace = tmp_path / 'project', tmp_path / 'workspace'
    match_id, sid, teammate = 'a' * 64, '76561198000000001', '76561198000000004'
    selected = project / 'data/parsed' / match_id / 'selected'
    reparsed = workspace / 'data/parsed' / match_id / 'new'
    team_scores = [{'initial_side': 'T', 'score': 13}, {'initial_side': 'CT', 'score': 1}]
    rating = {'version': 'local_linear_v3', 'value': 1.23}
    for run in (selected, reparsed):
        changed = mismatch if run == reparsed else None
        manifest = {
            'status': 'complete', 'run_id': 'different-run' if changed == 'run' else run.name,
            'source': {'demo_sha256': 'b' * 64 if changed == 'source' else match_id},
            'validation_status': 'no_unexplained_differences', 'event_counts': {'player_death': {'saved': 0}},
        }
        teams = [{**team, 'score': 7} for team in team_scores] if changed == 'score' else team_scores
        atomic_json(run / 'match.json', {'map_name': 'de_nuke', 'round_count': 14, 'teams': teams})
        member = '76561198000000002' if changed == 'roster' else sid
        analyzed = [member, teammate] if mismatch == 'legacy' else [member]
        roster = {'schema_version': 3, 'source_demo_sha256': 'b' * 64 if changed == 'roster_source' else match_id,
                  'known_steamids': analyzed, 'analyzed_steamids': analyzed,
                  'players': [{'steamid': account, 'tracked': account in analyzed} for account in (member, teammate)]}
        if mismatch == 'legacy' and run == selected:
            roster = {'schema_version': 1, 'seed_steamid': sid, 'source_demo_sha256': match_id,
                      'players': [{'steamid': account} for account in (member, teammate)]}
        atomic_json(run / 'roster.json', roster)
        manifest['roster_sha256'] = 'c' * 64 if changed == 'roster_hash' else sha256(run / 'roster.json')
        atomic_json(run / 'manifest.json', manifest)
        account = '76561198000000003' if changed == 'accounts' else sid
        stats = [{'steamid': account, 'status': 'present', 'local_rating': rating, 'rounds_played': 1, 'tracked': True},
                 {'steamid': teammate, 'status': 'present', 'local_rating': rating, 'rounds_played': 1,
                  'tracked': mismatch == 'legacy' or changed == 'player_tracked'}]
        if changed == 'missing_player':
            stats.pop()
        elif changed == 'duplicate_player':
            stats.append(dict(stats[0]))
        elif changed == 'player_status':
            stats[-1].update(status='absent', rounds_played=0, local_rating={'value': None})
        if mismatch == 'legacy' and run == selected:
            for player in stats:
                player.pop('tracked')
        atomic_json(run / 'players.json', stats)
        feature_players = stats[:1] if changed == 'feature_players' else stats
        atomic_json(run / 'coaching_features.json', {'players': [{'steamid': player['steamid'], 'kast_by_round': [
            {'round': 1, 'kill': False, 'assist': False, 'survived': True, 'traded': False, 'kast': True},
        ] if player['status'] == 'present' else []} for player in feature_players]})
    pq.write_table(pa.Table.from_pylist([{'steamid': account, 'round': 1, 'k': 0, 'd': 0, 'a': 0, 'live_damage': 0}
                                       for account in (sid, teammate)]),
                   selected / 'player_rounds.parquet')
    atomic_json(project / 'data/service/matches' / f'{match_id}.json', {'id': match_id, 'parsed': str(selected)})
    (workspace / 'reparse.jsonl').write_text(json.dumps({'valid': True, 'key': match_id, 'out': str(reparsed)}) + '\n')
    monkeypatch.setattr(sys, 'argv', ['recover_archived_metrics', '--project', str(project), '--workspace', str(workspace)])

    recover_archived_metrics.main()

    result = json.loads((workspace / 'assembled.json').read_text())['matches']
    recovered = recovered_players(result, match_id, selected)
    assert set(recovered) == {sid, teammate}
    valid = mismatch in (None, 'legacy')
    assert recovered[sid]['rating']['value'] == (1.23 if valid else 0.791)
    assert result[match_id]['source'] == ('demo' if valid else 'archive')


def test_recovery_assembly_keeps_previous_export_if_atomic_publication_fails(tmp_path, monkeypatch):
    project, workspace = tmp_path / 'project', tmp_path / 'workspace'
    result_path = workspace / 'assembled.json'
    atomic_json(result_path, {'previous_export': True})
    before = result_path.read_bytes()
    replace = storage.os.replace

    def refuse_publish(source, destination):
        if destination == result_path:
            raise OSError('synthetic interrupted publication')
        return replace(source, destination)

    monkeypatch.setattr(storage.os, 'replace', refuse_publish)
    monkeypatch.setattr(sys, 'argv', ['recover_archived_metrics', '--project', str(project), '--workspace', str(workspace)])
    with pytest.raises(OSError, match='interrupted publication'):
        recover_archived_metrics.main()
    assert result_path.read_bytes() == before
    assert list(workspace.iterdir()) == [result_path]


def test_reparse_cli_continues_when_jobs_have_missing_roster_or_wrong_source(tmp_path, monkeypatch, capsys):
    project, workspace = tmp_path / 'project', tmp_path / 'workspace'
    data = project / 'data'
    sid = '76561198000000001'
    sources = {}
    for label in ('valid', 'missing roster', 'wrong demo', 'wrong run source'):
        source = data / 'demos' / f'{label}.dem'
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(b'PBDEMS2\0' + label.encode())
        key = sha256(source)
        sources[label] = (source, key)
        selected = data / 'parsed' / key / 'selected'
        atomic_json(selected / 'players.json', [{'steamid': sid, 'status': 'present', 'tracked': True}])
        atomic_json(selected / 'coaching_features.json', {'players': [{'steamid': sid}]})
        atomic_json(selected / 'match.json', {'map_name': 'de_nuke', 'round_count': 14, 'teams': [
            {'initial_side': 'T', 'score': 13}, {'initial_side': 'CT', 'score': 1},
        ]})
        roster = selected / 'roster.json'
        if label != 'missing roster':
            atomic_json(roster, {'schema_version': 3, 'source_demo_sha256': key,
                                 'known_steamids': [sid], 'analyzed_steamids': [sid],
                                 'players': [{'steamid': sid, 'tracked': True}]})
        atomic_json(selected / 'manifest.json', {'status': 'complete', 'run_id': selected.name,
                    'source': {'demo_sha256': 'f' * 64 if label == 'wrong run source' else key},
                    'validation_status': 'no_unexplained_differences',
                    'roster_sha256': sha256(roster) if roster.exists() else 'f' * 64})
        atomic_json(data / 'service/matches' / f'{key}.json', {'id': key, 'parsed': str(selected),
                    'demo_path': str(source)})
        if label == 'wrong demo':
            source.write_bytes(b'PBDEMS2\0other')
    archive_files = {path: path.read_bytes() for path in data.rglob('*') if path.is_file()}
    calls = []

    def synthetic_parse(source, seed_csv, data_dir):
        calls.append(source)
        assert seed_csv.read_text() == f'steamid\n{sid}\n'
        key = sha256(source)
        selected = data / 'parsed' / key / 'selected'
        output = data_dir / 'parsed' / key / 'new'
        output.mkdir(parents=True)
        for name in ('players.json', 'coaching_features.json', 'match.json', 'roster.json', 'manifest.json'):
            (output / name).write_bytes((selected / name).read_bytes())
        manifest = json.loads((output / 'manifest.json').read_bytes())
        atomic_json(output / 'manifest.json', {**manifest, 'run_id': output.name})
        return {'output': str(output), 'elapsed_seconds': 1, 'validation_status': 'no_unexplained_differences'}

    monkeypatch.setattr(cf, 'ProcessPoolExecutor', cf.ThreadPoolExecutor)
    monkeypatch.setattr(pipeline, 'run', synthetic_parse)
    script = Path(__file__).resolve().parents[1] / 'scripts/reparse_recovery_demos.py'
    monkeypatch.setattr(sys, 'argv', [str(script), '--project', str(project), '--workspace', str(workspace)])
    runpy.run_path(str(script), run_name='__main__')

    results = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert {row['key']: row['valid'] for row in results} == {
        key: label == 'valid' for label, (_, key) in sources.items()
    }
    source, key = sources['valid']
    assert calls == [source]
    assert [path.name for path in (workspace / 'seeds').iterdir()] == [key + '.csv']
    assert {path: path.read_bytes() for path in data.rglob('*') if path.is_file()} == archive_files
