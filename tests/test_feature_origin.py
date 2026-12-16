from pathlib import Path
from unittest.mock import Mock

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastapi.testclient import TestClient

from cs2_coach import blocks, crossmatch
from cs2_coach.coach import evidence_input
from cs2_coach.heatmap import POLICY as HEAT_POLICY, SIDECAR as HEAT_SIDECAR
from cs2_coach.mcp_store import QueryStore, Scope
from cs2_coach.service import read
from cs2_coach.storage import atomic_json
from cs2_coach.web import create_app
from scripts import backfill_local_rating, backfill_sniper, recover_archived_metrics
from tests.test_backfill_slump import make_jobs
from tests.test_coach_web import fixture_job


ACCOUNT = '76561198000000001'
FEATURE_FILE = 'coaching_features.json'


def swap_features(run, document, *, same_demo=True):
    other_run = run.with_name('alternate')
    atomic_json(other_run / FEATURE_FILE, {**document, 'parsed_run': other_run.name,
                'source_demo_sha256': run.parent.name if same_demo else 'f' * 64})
    (run / FEATURE_FILE).write_bytes((other_run / FEATURE_FILE).read_bytes())


@pytest.fixture
def window(tmp_path):
    service = make_jobs(tmp_path, 10)
    jobs = list(service.jobs())
    for index, job in enumerate(jobs):
        run = Path(job['parsed'])
        # Real legacy documents lack the run field. They still contribute.
        origin = {} if index == 0 else {'parsed_run': run.name, 'source_demo_sha256': job['id']}
        atomic_json(run / FEATURE_FILE, {**origin, 'players': [
            {'steamid': ACCOUNT, 'utility': {'throws': {'flashbang': 4}}},
        ]})
    return service, jobs


@pytest.mark.parametrize('same_demo', [True, False])
def test_web_omits_misplaced_features_without_losing_scores_blocks_or_bound_map(window, same_demo):
    service, jobs = window
    job = jobs[-1]
    run = Path(job['parsed'])
    saved_report = service.report_path(job, ACCOUNT)
    atomic_json(saved_report, {'status': 'complete', 'parsed_run': run.name, 'report': {'summary': '历史报告'}})
    before = saved_report.read_bytes()
    atomic_json(run / HEAT_SIDECAR, {
        'source_demo_sha256': job['id'], 'parsed_run': run.name, 'map_name': 'de_nuke', 'policy': HEAT_POLICY,
        'players': {ACCOUNT: [{'kind': 'kill', 'side': 't', 'layer': 'upper', 'x': .4, 'y': .5}] * 8},
    })
    with TestClient(create_app(service=service, worker=False)) as client:
        career = client.get(f'/api/players/{ACCOUNT}').json()
        assert career['totals']['utility']['throws']['total'] == 40
        if same_demo:
            assert blocks.freeze_for_identities(service, [ACCOUNT]) == {ACCOUNT: [1]}
        swap_features(run, {'policy': {'version': 'other'}, 'players': [
            {'steamid': ACCOUNT, 'utility': {'throws': {'flashbang': 20}}, 'rounds_played': 10},
        ]}, same_demo=same_demo)
        response = client.get(f'/api/matches/{job["id"]}/players/{ACCOUNT}')
        assert response.status_code == 200
        assert response.json()['stats']['rounds_played'] == 24
        assert response.json()['features'] is None and response.json()['feature_policy'] is None
        assert response.json()['analysis']['report']['summary'] == '历史报告'
        assert response.json()['analysis_outdated'] is False
        career = client.get(f'/api/players/{ACCOUNT}').json()
        assert career['totals']['matches'] == 10
        assert career['totals']['utility']['throws']['total'] == 36
        assert career['blocks'][0]['match_ids'] == [job['id'] for job in jobs]
        assert career['blocks'][0]['totals']['utility']['throws']['total'] == (40 if same_demo else 36)
        assert career['blocks'][0]['frozen'] is same_demo
        assert career['heat']['maps'][0]['kills'] == 8
        assert client.get(f'/api/players/{ACCOUNT}/cross-reports').status_code == 200
    assert saved_report.read_bytes() == before


def test_mcp_uses_legacy_features_and_rejects_same_demo_other_run(window):
    service, jobs = window
    job = jobs[-1]
    run = Path(job['parsed'])
    store = QueryStore(service.data, Scope(player_ids=[ACCOUNT]))
    legacy = next(row for row in store.jobs() if row['id'] == jobs[0]['id'])
    assert store.feature_rows(legacy)[0]['utility']['throws'] == {'flashbang': 4}
    swap_features(run, {'players': [{'steamid': ACCOUNT, 'utility': {'throws': {'flashbang': 20}}}]})

    store = QueryStore(service.data, Scope(player_ids=[ACCOUNT]))
    visible = next(row for row in store.jobs() if row['id'] == job['id'])
    assert store.player_rows(visible)[0]['rounds_played'] == 24
    assert store.feature_rows(visible) == []
    assert store.json(run / FEATURE_FILE) is None


def test_cross_report_rejects_misplaced_features_before_request(window, monkeypatch):
    service, jobs = window
    job = jobs[-1]
    run = Path(job['parsed'])
    swap_features(run, {'players': [{'steamid': ACCOUNT, 'utility': {'throws': {'flashbang': 20}}}]})
    submit = Mock(return_value={'status': 'complete'})
    monkeypatch.setattr(crossmatch, 'run_report', submit)

    with pytest.raises(ValueError, match='归属'):
        service.generate_cross_report(ACCOUNT, {'model': 'fixture-only'}, trigger_match_id=job['id'])
    submit.assert_not_called()
    pairs = blocks.collect_pairs(service, ACCOUNT, strict=False)
    assert pairs[-1][1]['features'] is None
    assert len(pairs) == 10


def test_misplaced_main_features_alone_do_not_change_single_match_model_input(tmp_path):
    _, job = fixture_job(tmp_path)
    run = Path(job['parsed'])
    source = read(run / 'ai_input.json')
    account = source['base_players'][0]['steamid']
    before = evidence_input(run, account)
    swap_features(run, {'players': [{'steamid': account, 'utility': {'throws': {'flashbang': 20}}}]})
    assert evidence_input(run, account) == before


@pytest.mark.parametrize('script', [backfill_local_rating, backfill_sniper])
@pytest.mark.parametrize('origin', ['other_features', 'other_input', 'selected', 'legacy'])
def test_maintenance_checks_both_document_origins_and_preserves_metadata(tmp_path, script, origin):
    service = make_jobs(tmp_path, 1)
    job, = service.jobs()
    run = Path(job['parsed'])
    player = {'steamid': ACCOUNT, 'rounds_played': 1, 'live_k': 0, 'live_d': 0, 'live_a': 0, 'live_damage': 0}
    stats, ai_input = run / 'players.json', run / 'ai_input.json'
    atomic_json(stats, [player])
    source = {} if origin == 'legacy' else {'parsed_run': run.name, 'source_demo_sha256': job['id']}
    input_origin = {**source, 'parsed_run': 'alternate'} if origin == 'other_input' else source
    atomic_json(ai_input, {**input_origin, 'base_players': [player], 'features': {'players': [{'steamid': ACCOUNT}]}})
    features = {'players': [{'steamid': ACCOUNT, 'kast': {'value': 1, 'numerator': 1, 'denominator': 1},
                              'sniper': {'kills': 12}}]}
    if origin == 'other_features':
        swap_features(run, features)
    else:
        atomic_json(run / FEATURE_FILE, {**source, **features})
    originals = {path: path.read_bytes() for path in (stats, ai_input, run / FEATURE_FILE)}
    script.backfill(service.data, True)
    if origin.startswith('other_'):
        assert {path: path.read_bytes() for path in originals} == originals
    else:
        saved = read(ai_input)
        assert {key: saved[key] for key in ('parsed_run', 'source_demo_sha256') if key in saved} == source
        assert (run / FEATURE_FILE).read_bytes() == originals[run / FEATURE_FILE]
        if script is backfill_local_rating:
            assert saved['base_players'][0]['local_rating']['value'] == .791
        else:
            assert saved['features']['players'][0]['sniper'] == {'kills': 12}


def test_sniper_backfill_preserves_primary_features_origin_when_writing(tmp_path):
    service = make_jobs(tmp_path, 1)
    job, = service.jobs()
    run = Path(job['parsed'])
    origin = {'parsed_run': run.name, 'source_demo_sha256': job['id']}
    atomic_json(run / FEATURE_FILE, {**origin, 'players': [{'steamid': ACCOUNT}]})
    atomic_json(run / 'ai_input.json', {**origin, 'features': {'players': [
        {'steamid': ACCOUNT, 'sniper': {'kills': 12}},
    ]}})

    plans, backup = backfill_sniper.backfill(service.data, True)

    assert plans[0]['updated'] == 1
    assert read(run / FEATURE_FILE) == {**origin, 'players': [{'steamid': ACCOUNT, 'sniper': {'kills': 12}}]}
    assert read(backup / run.relative_to(service.data) / FEATURE_FILE) == {
        **origin, 'players': [{'steamid': ACCOUNT}],
    }


def test_archived_rating_recovery_rejects_misplaced_primary_features(tmp_path):
    run = tmp_path / ('a' * 64) / 'selected'
    atomic_json(run / 'players.json', [{'steamid': ACCOUNT, 'status': 'present', 'rounds_played': 1}])
    pq.write_table(pa.Table.from_pylist([{'steamid': ACCOUNT, 'round': 1, 'k': 0, 'd': 0, 'a': 0, 'live_damage': 0}]),
                   run / 'player_rounds.parquet')
    manifest = {'event_counts': {'player_death': {'saved': 0}}}
    features = {'players': [{'steamid': ACCOUNT, 'kast_by_round': [
        {'round': 1, 'kill': False, 'assist': False, 'traded': False, 'survived': True, 'kast': True},
    ]}]}
    atomic_json(run / FEATURE_FILE, features)
    assert recover_archived_metrics.archive(run, manifest)[ACCOUNT]['rating']['value'] == .791
    swap_features(run, features)

    with pytest.raises(ValueError, match='归属'):
        recover_archived_metrics.archive(run, manifest)
