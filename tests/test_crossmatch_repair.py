"""历史跨场纠偏只选择当前十局与旧输入报告，旧记录保持完整。"""
from pathlib import Path

import pytest

from cs2_coach import blocks, crossmatch
from cs2_coach.service import Service, atomic_json, read
from cs2_coach.storage import file_lock
from scripts import backfill_crossmatch, repair_crossmatch_reports
from scripts.repair_crossmatch_reports import REVISION, plan
from tests.test_crossmatch import row


def test_plan_selects_only_current_legacy_window(tmp_path, monkeypatch):
    service = Service(tmp_path)
    identity = '76561198000000001'
    first = [f'{n:064x}' for n in range(1, 11)]
    obsolete = [f'{n:064x}' for n in range(21, 31)]
    old_root = service.data / 'reports' / identity / 'cross'
    for key, members in [('old-current', first), ('old-obsolete', obsolete)]:
        atomic_json(old_root / key / 'result.json', {'status': 'complete', 'match_ids': members})
    monkeypatch.setattr(blocks, 'collect_pairs', lambda *_, **__: [({'id': key}, row(n)) for n, key in enumerate(first, 1)])
    selected = list(plan(service))
    assert len(selected) == 1 and selected[0]['previous'] == old_root / 'old-current/result.json'
    assert selected[0]['window'] == crossmatch.window_id(identity, first, prompt_version=REVISION)
    assert not selected[0]['destination'].exists()
    atomic_json(selected[0]['destination'], {'status': 'complete', 'input_version': crossmatch.INPUT_VERSION})
    assert list(plan(service)) == []
    assert read(old_root / 'old-current/result.json')['status'] == 'complete'
    assert read(old_root / 'old-obsolete/result.json')['status'] == 'complete'


def test_plan_selects_current_input_with_unsupported_improvement(tmp_path, monkeypatch):
    from tests.test_crossmatch import good_report

    service = Service(tmp_path)
    identity = '76561198000000001'
    members = [f'{n:064x}' for n in range(1, 11)]
    root = service.data / 'reports' / identity / 'cross' / 'current'
    evidence = {'cross_match_1': {'data': {'match_id': members[0]}},
                'cross_match_2': {'data': {'match_id': members[1]}}}
    report = good_report()
    report['improved'][0]['evidence_ids'] = ['cross_match_2']
    atomic_json(root / 'input.json', {'evidence': evidence})
    atomic_json(root / 'result.json', {'status': 'complete', 'match_ids': members,
                                      'input_version': crossmatch.INPUT_VERSION,
                                      'completed_at': '2026-09-24T01:00:00+00:00', 'report': report})
    monkeypatch.setattr(blocks, 'collect_pairs', lambda *_, **__: [({'id': key}, row(n)) for n, key in enumerate(members, 1)])
    selected = list(plan(service))
    assert len(selected) == 1 and selected[0]['previous'] == root / 'result.json'
    report['improved'][0]['evidence_ids'] = ['cross_match_1', 'cross_match_2']
    atomic_json(root / 'result.json', {**read(root / 'result.json'), 'report': report})
    assert list(plan(service)) == []


@pytest.mark.parametrize('module', [backfill_crossmatch, repair_crossmatch_reports])
def test_crossmatch_maintenance_neither_plans_nor_sends_work_while_worker_is_locked(tmp_path, monkeypatch, module):
    service = Service(tmp_path)
    plan_name = 'pending_windows' if module is backfill_crossmatch else 'plan'
    monkeypatch.setattr(module, plan_name, lambda _: pytest.fail('planned without worker lock'))
    monkeypatch.setattr(Service, 'generate_cross_report', lambda *_, **__: pytest.fail('dispatched while locked'))
    with file_lock(service.root / 'worker.lock'):
        with pytest.raises(SystemExit) as exc:
            module.main(['--data-dir', str(service.data), '--apply'])
    assert exc.value.code == 2
    assert not (service.data / 'archive').exists()


def test_backfill_applies_only_members_of_listed_window_with_active_channel(tmp_path, monkeypatch):
    service = Service(tmp_path)
    sid = '76561198000000001'
    members = [f'{n:064x}' for n in range(10)]
    config = {'provider': 'openai', 'api_key': 'synthetic-key'}
    monkeypatch.setattr(backfill_crossmatch, 'pending_windows', lambda _: [(sid, {'index': 2, 'match_ids': members}, 'example', 0)])
    monkeypatch.setattr(Service, 'analysis_configuration', lambda _: config)
    calls = []

    def generate(self, identity, selected, *, only_match_ids):
        for member in members:
            with pytest.raises(BlockingIOError):
                with file_lock(self.root / 'locks' / (member + '.lock'), blocking=False):
                    pytest.fail('dispatched without a member lock')
        calls.append((identity, selected['provider'], only_match_ids))
        return []

    monkeypatch.setattr(Service, 'generate_cross_report', generate)
    options = ['--data-dir', str(service.data)]
    assert backfill_crossmatch.main(options) == 0
    assert calls == [] and not (service.root / 'worker.lock').exists()
    assert backfill_crossmatch.main([*options, '--apply']) == 0
    assert calls == [(sid, 'openai', {tuple(members)})]


@pytest.mark.parametrize('module', [backfill_crossmatch, repair_crossmatch_reports])
def test_crossmatch_maintenance_does_not_charge_while_any_member_is_locked(tmp_path, monkeypatch, module):
    service = Service(tmp_path)
    sid = '76561198000000001'
    members = tuple(f'{n:064x}' for n in range(10))
    destination = service.data / 'reports' / sid / 'cross' / 'next/result.json'
    if module is backfill_crossmatch:
        monkeypatch.setattr(module, 'pending_windows', lambda _: [(sid, {'index': 1, 'match_ids': members}, 'next', 0)])
    else:
        monkeypatch.setattr(module, 'plan', lambda _: [dict(identity=sid, block_index=1, match_ids=members,
                                                            window='next', previous='old', destination=destination)])
    monkeypatch.setattr(Service, 'analysis_configuration', lambda _: {'provider': 'openai', 'api_key': 'synthetic-key'})
    monkeypatch.setattr(Service, 'generate_cross_report', lambda *_, **__: pytest.fail('dispatched while member locked'))
    with file_lock(service.root / 'locks' / (members[-1] + '.lock')):
        with pytest.raises(SystemExit) as exc:
            module.main(['--data-dir', str(service.data), '--apply'])
    assert exc.value.code == 2 and not destination.exists()


def test_preview_and_repair_share_feature_ready_window_members(tmp_path):
    from tests.test_blocks import archived_windows

    service, sid, ids, files = archived_windows(tmp_path)
    files[4].unlink()
    atomic_json(files[14], {'players': []})
    expected = tuple(ids[20:])
    assert [tuple(block['match_ids']) for _, block, _, _ in backfill_crossmatch.pending_windows(service)] == [expected]

    for start in (0, 10, 20):
        destination = service.data / 'reports' / sid / 'cross' / f'legacy-{start}' / 'result.json'
        atomic_json(destination, {'status': 'complete', 'match_ids': ids[start:start+10]})
    assert [candidate['match_ids'] for candidate in plan(service)] == [expected]
