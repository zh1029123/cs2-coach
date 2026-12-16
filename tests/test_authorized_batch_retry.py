"""Explicit batch authorization never changes the production default or resets budgets."""
from unittest.mock import Mock
from threading import Event
import fcntl

import pytest

from cs2_coach import reporting
from cs2_coach.reporting import run_report
from cs2_coach.service import atomic_json, read
from tests.test_codex_analysis import fixture_match, trial, quota, success

UNKNOWN = {'status': 'failed', 'retryable': False, 'error_code': 'codex_execution_unknown',
           'failure_reasons': ['transport']}
CONFIG = {'provider': 'codex', 'model': 'test', 'retry_unknown': True}


def test_resume_existing_unknown_preserves_journal_and_three_request_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(reporting, 'wait_unknown_retry', lambda *_: True)
    dest = tmp_path / 'result.json'
    caller = Mock(return_value=UNKNOWN)
    original = run_report(dest, {'evidence': {}}, {}, {'provider': 'codex'}, caller, atomic_json)
    first = (tmp_path / 'attempts/1.json').read_bytes()
    assert caller.call_count == 1
    atomic_json(tmp_path / 'manual_retry.json', {'count': 1})
    result = run_report(dest, {'evidence': {}}, {}, CONFIG, caller, atomic_json)
    assert result['attempt_count'] == 3 and caller.call_count == 3
    assert (tmp_path / 'attempts/1.json').read_bytes() == first
    assert read(tmp_path / 'attempts/3.json')['unknown_retry_authorized'] is True
    run_report(dest, {'evidence': {}}, {}, CONFIG, caller, atomic_json)
    assert caller.call_count == 3
    assert original['attempt_count'] == 1


def test_retry_wait_releases_shared_slot_and_stop_does_not_add_attempt(tmp_path, monkeypatch):
    stop = Event()
    slots = tmp_path / 'slots'
    def wait(*_):
        with (slots / '0.lock').open('a+') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stop.set()
        return False
    monkeypatch.setattr(reporting, 'wait_unknown_retry', wait)
    caller = Mock(return_value=UNKNOWN)
    result = run_report(tmp_path / 'result.json', {'evidence': {}}, {},
                        {**CONFIG, 'request_slots_dir': str(slots), 'max_concurrency': 1}, caller, atomic_json, stop)
    assert result['status'] == 'queued' and caller.call_count == 1
    assert not (tmp_path / 'attempts/2.json').exists()


def test_restart_of_requesting_attempt_needs_authorization(tmp_path, monkeypatch):
    monkeypatch.setattr(reporting, 'wait_unknown_retry', lambda *_: True)
    dest = tmp_path / 'result.json'
    atomic_json(tmp_path / 'attempts/1.json', {'status': 'requesting', 'attempt': 1, 'attempt_limit': 2})
    caller = Mock(return_value={'status': 'complete', 'report': {}})
    result = run_report(dest, {'evidence': {}}, {}, {'provider': 'codex'}, caller, atomic_json)
    assert result['status'] == 'failed' and caller.call_count == 0
    result = run_report(dest, {'evidence': {}}, {}, CONFIG, caller, atomic_json)
    assert result['status'] == 'complete' and caller.call_count == 1
    assert read(tmp_path / 'attempts/1.json')['status'] == 'requesting'


@pytest.mark.parametrize('reasons', [['authentication'], ['quota_or_rate_limit'], ['model_unavailable'], ['transport', 'authentication']])
def test_global_failures_are_not_replayed(tmp_path, reasons):
    caller = Mock(return_value={**UNKNOWN, 'failure_reasons': reasons})
    run_report(tmp_path / 'result.json', {'evidence': {}}, {}, CONFIG, caller, atomic_json)
    assert caller.call_count == 1


def test_batch_continues_after_exhaustion_and_persists_authorization(tmp_path, monkeypatch):
    monkeypatch.setattr(reporting, 'wait_unknown_retry', lambda *_: True)
    service, job = fixture_match(tmp_path)
    target = job['players'][0]['steamid']
    caller = Mock(side_effect=lambda config, payload: UNKNOWN if payload['base']['steamid'] == target else success(config, payload))
    result = trial(tmp_path, job, publish=True, caller=caller, quota_reader=quota, retry_unknown=True)
    assert caller.call_count == 4 and result['summary']['complete'] == 1
    assert result['status'] == 'incomplete' and result['unknown_retry_authorized_at']
    assert read(service.job_path(job['id'])) == job
    trial(tmp_path, job, caller=caller, quota_reader=quota)
    assert caller.call_count == 4


def test_retry_backoff_is_bounded_and_interruptible(monkeypatch):
    monkeypatch.setattr(reporting.random, 'uniform', lambda *_: 0)
    stop = Mock()
    stop.wait.return_value = False
    assert reporting.wait_unknown_retry({}, 2, stop)
    stop.wait.assert_called_with(30)
    stop.wait.return_value = True
    assert not reporting.wait_unknown_retry({}, 3, stop)
    stop.wait.assert_called_with(60)


def test_cross_report_uses_same_authorized_budget(tmp_path, monkeypatch):
    from cs2_coach.crossmatch import run_report as cross_report
    monkeypatch.setattr(reporting, 'wait_unknown_retry', lambda *_: True)
    caller = Mock(side_effect=[UNKNOWN, {'status': 'complete', 'report': {}}])
    result = cross_report(tmp_path / 'result.json', {'evidence': {}}, {}, CONFIG, caller, atomic_json)
    assert result['status'] == 'complete' and result['attempt_count'] == 2
    assert read(tmp_path / 'attempts/1.json')['status'] == 'failed'


def test_batch_authorization_survives_interrupted_process(tmp_path, monkeypatch):
    monkeypatch.setattr(reporting, 'wait_unknown_retry', lambda *_: True)
    service, job = fixture_match(tmp_path)
    with pytest.raises(KeyboardInterrupt):
        trial(tmp_path, job, caller=Mock(side_effect=KeyboardInterrupt), quota_reader=quota, retry_unknown=True)
    first = service.report_path({**job, 'analysis_id': 'experiment-trial'}, job['players'][0]['steamid']).parent / 'attempts/1.json'
    original = first.read_bytes()
    caller = Mock(side_effect=success)
    result = trial(tmp_path, job, caller=caller, quota_reader=quota)
    assert result['status'] == 'ready' and caller.call_count == 2
    assert first.read_bytes() == original
