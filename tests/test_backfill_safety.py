"""维护脚本只读默认值、跨进程锁、历史备份与空事件兼容。"""
from contextlib import contextmanager
from importlib import import_module
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from cs2_coach.inputs import sha256
from cs2_coach.storage import atomic_json, file_lock

NAMES = ('backfill_spatial_roles', 'backfill_engagement_roles', 'backfill_coordination')
MAP_SCRIPTS = ('backfill_heatmap', 'backfill_utility', 'backfill_suspicious')


def files(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob('*') if p.is_file()}


def job_fixture(data, key='a' * 64):
    run = data / 'parsed' / key / 'old'
    job = data / 'service/matches' / (key + '.json')
    atomic_json(job, {'id': key, 'parsed': str(run)})
    run.mkdir(parents=True)
    (run / 'role_positions_v2.parquet').write_bytes(b'untouched old positions')
    return run, job


def save_manifest(run, *, plants=(0, 0), deaths=(0, 0), **fields):
    counts = {'bomb_planted': plants, 'player_death': deaths}
    atomic_json(run / 'manifest.json', {'status': 'complete', 'validation_status': 'no_unexplained_differences',
                'event_counts': {name: {'parsed': n, 'saved': saved} for name, (n, saved) in counts.items()}, **fields})


@pytest.mark.parametrize('name', NAMES)
def test_help_and_default_preview_never_write_or_read_demo(tmp_path, name):
    module = import_module('scripts.' + name)
    data = tmp_path / 'data'
    job_fixture(data)
    before = files(tmp_path)
    path = Path(__file__).resolve().parents[1] / 'scripts' / (name + '.py')
    result = subprocess.run([sys.executable, str(path), '--help'], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0 and '--apply' in result.stdout
    assert module.main(['--data-dir', str(data)]) == 0
    assert files(tmp_path) == before
    missing = tmp_path / 'missing'
    assert module.main(['--data-dir', str(missing)]) == 0
    assert not missing.exists()


@pytest.mark.parametrize('name', NAMES)
@pytest.mark.parametrize('lock_name', ['worker.lock', 'locks/' + 'a' * 64 + '.lock'])
def test_apply_refuses_worker_or_match_lock_without_writing(tmp_path, name, lock_name):
    module = import_module('scripts.' + name)
    run, _ = job_fixture(tmp_path)
    with file_lock(tmp_path / 'service' / lock_name):
        before = files(run)
        with pytest.raises(SystemExit) as exc:
            module.main(['--data-dir', str(tmp_path), '--apply'])
        assert exc.value.code == 2
        assert files(run) == before
    assert (tmp_path / 'service' / lock_name).exists()


@pytest.mark.parametrize('name', NAMES)
def test_apply_reads_selected_parse_after_taking_match_lock(tmp_path, monkeypatch, name):
    module = import_module('scripts.' + name)
    old, path = job_fixture(tmp_path)
    new = old.with_name('new')
    atomic_json(new / module.SIDECAR, {'keep': 'new already complete'})
    original = files(old)

    @contextmanager
    def switch_selection(lock_path, **kwargs):
        with file_lock(lock_path, **kwargs):
            if Path(lock_path).parent.name == 'locks':
                atomic_json(path, {'id': 'a' * 64, 'parsed': str(new)})
            yield

    monkeypatch.setattr(module, 'file_lock', switch_selection)
    assert module.main(['--data-dir', str(tmp_path), '--apply']) == 0
    assert files(old) == original
    assert (new / module.SIDECAR).read_text().find('new already complete') >= 0


def test_force_coordination_preserves_original_before_replacement(tmp_path, monkeypatch):
    module = import_module('scripts.backfill_coordination')
    run, _ = job_fixture(tmp_path)
    target = run / module.SIDECAR
    target.write_text('{"old": "historic evidence"}\n')
    original = target.read_bytes()
    save_manifest(run, deaths=(3, 0))
    monkeypatch.setattr(module, 'load_run', lambda _: ([], [], dict.fromkeys(module.EVENTS, []), [], []))
    derive = Mock(return_value={'players': {}})
    monkeypatch.setattr(module, 'derive_coordination', derive)
    assert module.main(['--data-dir', str(tmp_path), '--force']) == 0
    assert target.read_bytes() == original and not (tmp_path / 'archive').exists()
    assert module.main(['--data-dir', str(tmp_path), '--force', '--apply']) == 0
    assert derive.call_args.kwargs['complete_deaths'] is False
    backups = list((tmp_path / 'archive').rglob(module.SIDECAR))
    assert len(backups) == 1 and backups[0].read_bytes() == original
    assert target.read_bytes() != original
    assert module.main(['--data-dir', str(tmp_path), '--apply']) == 0
    assert len(list((tmp_path / 'archive').rglob(module.SIDECAR))) == 1


def test_spatial_preserves_partial_positions_before_retry(tmp_path, monkeypatch):
    module = import_module('scripts.backfill_spatial_roles')
    demo = tmp_path / 'source.dem'
    demo.write_bytes(b'test demo')
    run, _ = job_fixture(tmp_path, key=sha256(demo))
    raw = run / 'role_positions_v2.parquet'
    original = raw.read_bytes()
    save_manifest(run, demo_path=str(demo))
    atomic_json(run / 'match.json', {'rounds': []})
    atomic_json(run / 'roster.json', {'players': []})
    monkeypatch.setattr(module, 'Decoder', Mock())
    monkeypatch.setattr(module, 'extract_positions', lambda *_: ({'players': {}}, [{'steamid': 'me', 'X': 1}]))
    assert module.main(['--data-dir', str(tmp_path), '--apply']) == 0
    backups = list((tmp_path / 'archive').rglob('role_positions_v2.parquet'))
    assert len(backups) == 1 and backups[0].read_bytes() == original
    assert pq.read_table(raw).to_pylist() == [{'steamid': 'me', 'X': 1}]
    assert not list(run.glob('*.tmp')) and demo.read_bytes() == b'test demo'


def test_engagement_accepts_missing_empty_event_tables(tmp_path, monkeypatch):
    module = import_module('scripts.backfill_engagement_roles')
    run, _ = job_fixture(tmp_path)
    pq.write_table(pa.Table.from_pylist([{'steamid': 'me', 'X': 1}]), run / 'role_positions_v2.parquet')
    save_manifest(run)
    atomic_json(run / 'match.json', {'rounds': []})
    atomic_json(run / 'roster.json', {'players': [{'steamid': 'me'}]})
    derive = Mock(return_value={'players': {}})
    monkeypatch.setattr(module, 'derive_engagements', derive)
    assert module.main(['--data-dir', str(tmp_path), '--apply']) == 0
    assert derive.call_args.args[2:5] == ([], [], [])
    assert (run / module.SIDECAR).exists()


@pytest.mark.parametrize('name', NAMES)
def test_backfill_cannot_assume_opponents_never_planted(tmp_path, monkeypatch, name):
    module = import_module('scripts.' + name)
    run, _ = job_fixture(tmp_path)
    save_manifest(run, plants=(2, 0))
    derive_name = {'backfill_engagement_roles': 'derive_engagements', 'backfill_coordination': 'derive_coordination',
                   'backfill_spatial_roles': 'extract_positions'}[name]
    derive = Mock()
    monkeypatch.setattr(module, derive_name, derive)
    assert module.main(['--data-dir', str(tmp_path), '--apply']) == 0
    derive.assert_not_called()
    assert not (run / module.SIDECAR).exists()


def test_splits_backfill_preserves_legacy_totals_without_explicit_live_kda(tmp_path):
    module = import_module('scripts.backfill_splits')
    run, _ = job_fixture(tmp_path)
    save_manifest(run)
    sid = '76561198000000001'
    pq.write_table(pa.Table.from_pylist([{'steamid': sid, 'round': 1, 'k': 2, 'd': 1, 'a': 0}]),
                   run / 'player_rounds.parquet')
    atomic_json(run / 'players.json', [{'steamid': sid, 'status': 'present'}])
    atomic_json(run / 'match.json', {'rounds': [{'round': 1, 'winner': 'CT'}]})
    features = {'players': [{'steamid': sid, 'splits': {'policy': {'version': 'splits_v2'}}}]}
    atomic_json(run / 'coaching_features.json', features)

    result, archive = module.backfill(tmp_path, apply_changes=True, force=True)
    assert result[0]['updated'] == 0 and result[0]['skip']
    assert not archive.exists()
    assert module.read(run / 'coaching_features.json') == features


@pytest.mark.parametrize('name', MAP_SCRIPTS)
def test_map_backfill_checks_current_run_locks_and_backs_up_only_its_sidecar(tmp_path, monkeypatch, name):
    module = import_module('scripts.' + name)
    old, job = job_fixture(tmp_path)
    new = old.with_name('selected')
    atomic_json(job, {'id': old.parent.name, 'parsed': str(new)})
    for run in (old, new):
        save_manifest(run)
        atomic_json(run / module.SIDECAR, {'original': run.name})
    before = (new / module.SIDECAR).read_bytes()
    monkeypatch.setattr(module, 'plan_run', lambda run, manifest, force: ({'run': run}, {module.SIDECAR: {'new': True}}))
    with file_lock(tmp_path / 'service/locks' / (old.parent.name + '.lock')):
        with pytest.raises(BlockingIOError):
            module.backfill(tmp_path, True, force=True)
    assert (new / module.SIDECAR).read_bytes() == before
    assert not (tmp_path / 'archive').exists()
    assert module.backfill(tmp_path, False, force=True)[0] == [{'run': new}]
    assert (new / module.SIDECAR).read_bytes() == before
    _, archive, _ = module.backfill(tmp_path, True, force=True)
    assert module.read(old / module.SIDECAR) == {'original': old.name}
    assert module.read(new / module.SIDECAR) == {'new': True}
    assert (archive / new.relative_to(tmp_path) / module.SIDECAR).read_bytes() == before


def test_utility_backfill_uses_round_end_and_excludes_team_bot_rounds(tmp_path, monkeypatch):
    module = import_module('scripts.backfill_utility')
    demo = tmp_path / 'sample.dem'
    demo.write_bytes(b'synthetic demo')
    run, _ = job_fixture(tmp_path, key=sha256(demo))
    sid, mate, foe = '76561198000000001', '76561198000000002', '76561198000000003'
    atomic_json(run / 'players.json', [{'steamid': sid, 'status': 'present', 'tracked': True},
                                      {'steamid': mate, 'status': 'present', 'tracked': False}])
    atomic_json(run / 'match.json', {'map_name': 'de_nuke', 'rounds': [{'round': 1, 'end_tick': 100},
                                                                      {'round': 2, 'end_tick': 200}]})
    rows = {name: [] for name in module.EVENT_TABLES}
    rows['round_end'] = [{'analysis_round': 1, 'tick': 100}, {'analysis_round': 2, 'tick': 200}]
    rows['bot_takeover'] = [{'analysis_round': 1, 'user_steamid': mate},
                            {'analysis_round': 2, 'user_steamid': foe}]
    manifest = {'demo_path': str(demo), 'event_counts': {name: {'saved': len(data)} for name, data in rows.items()}}
    (run / 'events').mkdir()
    for name, data in rows.items():
        if data:
            pq.write_table(pa.Table.from_pylist(data), run / 'events' / (name + '.parquet'))
    monkeypatch.setattr(module, 'Decoder', Mock())
    derive = Mock(return_value={'coverage': {}, 'players': {}})
    monkeypatch.setattr(module, 'derive_utility', derive)
    result, error = module.utility_for_run(run, manifest)
    assert error is None and result['coverage']['excluded_bot_rounds'] == [1]
    assert derive.call_args.args[1]['round_end'] == [{'analysis_round': 2, 'tick': 200}]
    assert derive.call_args.args[3] == [sid]
    (run / 'events/round_end.parquet').unlink()
    result, error = module.utility_for_run(run, manifest)
    assert result is None and error
    derive.assert_called_once()


def test_blocks_backfill_uses_verified_runs_and_force_archives_prior_snapshot(tmp_path, monkeypatch):
    from scripts import backfill_blocks as module
    from tests.test_backfill_slump import make_jobs

    service = make_jobs(tmp_path, 2)
    invalid = service.job_path(f'{1:064x}')
    archive = service.data / 'archive'
    atomic_json(invalid, {**service.load_job(invalid), 'status': 'blocked'})
    sid = '76561198000000001'
    prior = module.blocks.snapshot_dir(service, sid) / 'block-001.json'
    atomic_json(prior, {'frozen': 'historic'})
    original = prior.read_bytes()
    seen = []
    collect_pairs = module.blocks.collect_pairs

    def collect(_service, identity, jobs, *, include_features):
        pairs = collect_pairs(_service, identity, jobs, include_features=include_features)
        seen.append((identity, [match['id'] for match, _ in pairs], include_features))
        return pairs

    monkeypatch.setattr(module.blocks, 'collect_pairs', collect)
    monkeypatch.setattr(module.blocks, 'ready_blocks', lambda _: [({
        'complete': True, 'index': 1, 'matches': 10, 'match_ids': [f'{n:064x}' for n in range(10)],
        'period': {}, 'honors': {}, 'totals': {}, 'detail': []}, [])])
    options = ['--data-dir', str(service.data)]
    assert module.main(options) == 0
    assert not archive.exists() and prior.read_bytes() == original
    with file_lock(service.root / 'worker.lock'):
        with pytest.raises(SystemExit):
            module.main([*options, '--force'])
        assert not archive.exists()
    with file_lock(service.root / 'locks' / f'{0:064x}.lock'):
        with pytest.raises(SystemExit):
            module.main([*options, '--force'])
        assert not archive.exists() and prior.read_bytes() == original
    assert module.main([*options, '--force']) == 0
    assert prior.read_bytes() != original
    assert [p.read_bytes() for p in archive.rglob(prior.name)] == [original]
    assert seen == [(sid, [f'{0:064x}'], False)] * 2


def test_blocks_backfill_reads_selected_run_again_under_match_lock(tmp_path, monkeypatch):
    import shutil

    from scripts import _selected_runs, backfill_blocks as module
    from tests.test_backfill_slump import make_jobs

    service = make_jobs(tmp_path, 1)
    key = f'{0:064x}'
    path = service.job_path(key)
    old_job = service.load_job(path)
    old_run = Path(old_job['parsed'])
    new_run = old_run.with_name('updated')
    shutil.copytree(old_run, new_run)
    chosen = []

    @contextmanager
    def switch_run(lock_path, **kwargs):
        with file_lock(lock_path, **kwargs):
            if lock_path.name == f'{key}.lock':
                atomic_json(path, {**old_job, 'parsed': str(new_run)})
            yield

    def collect(_service, _identity, jobs, **_options):
        chosen.extend(job['parsed'] for job in jobs)
        return []

    monkeypatch.setattr(_selected_runs, 'file_lock', switch_run)
    monkeypatch.setattr(module.blocks, 'collect_pairs', collect)
    assert module.main(['--data-dir', str(service.data)]) == 0
    assert chosen == [str(new_run)]
