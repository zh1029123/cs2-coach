import pytest
from fastapi.testclient import TestClient

from cs2_coach import blocks, crossmatch
from cs2_coach.analysis_backpressure import AnalysisPaused
from cs2_coach.mcp_store import QueryStore, Scope
from cs2_coach.service import atomic_json, read
from cs2_coach.web import create_app
from tests.test_blocks import archived_windows


@pytest.mark.parametrize("status", ["queued", "analyzing"])
def test_verified_score_keeps_its_window_during_personal_retry(tmp_path, status):
    service, account, ids, _ = archived_windows(tmp_path)
    first, second, third = [ids[n:n+10] for n in (0, 10, 20)]
    saved = service.data / "reports" / account / "cross" / "earlier" / "result.json"
    atomic_json(saved, {"status": "complete", "report": {"summary": "原十局"},
                        "input_version": crossmatch.INPUT_VERSION, "match_ids": second})
    job_path = service.job_path(ids[3])
    original = read(job_path)
    atomic_json(job_path, {**original, "status": status,
                           "players": [{**original["players"][0], "status": status}]})
    store = QueryStore(service.data, Scope(player_ids=[account]))
    assert store.block_match_ids(account) == {tuple(first): 1, tuple(second): 2, tuple(third): 3}
    with TestClient(create_app(service=service, worker=False)) as client:
        profile = client.get(f"/api/players/{account}").json()
        assert [block["match_ids"] for block in profile["blocks"]] == [first, second, third]
        assert profile["crossmatch"]["report"]["summary"] == "原十局"
        assert client.get(profile["crossmatch"]["url"]).status_code == 200

    with pytest.raises(AnalysisPaused):
        service.generate_cross_report(account, {}, trigger_match_id=first[0])
    assert service.generate_cross_report(account, {}, trigger_match_id=second[0]) == []
    assert list(saved.parents[1].glob("*/result.json")) == [saved]
    pairs = blocks.collect_pairs(service, account, include_features=False)
    assert [block["match_ids"] for block, _ in blocks.ready_blocks(pairs)] == [second, third]
    assert blocks.freeze_for_identities(service, [account]) == {account: [2, 3]}
    atomic_json(job_path, original)
    assert blocks.freeze_for_identities(service, [account]) == {account: [1]}
    assert read(saved)["match_ids"] == second
