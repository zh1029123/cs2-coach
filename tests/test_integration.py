import json
from pathlib import Path

import pyarrow.parquet as pq
import pytest

from cs2_coach.inputs import sha256
from cs2_coach.pipeline import run


def assert_repeat_features(first, first_run, second, second_run):
    assert first["parsed_run"] == first_run.name
    assert second["parsed_run"] == second_run.name
    assert first["parsed_run"] != second["parsed_run"]
    assert first["source_demo_sha256"] == second["source_demo_sha256"] == first_run.parent.name == second_run.parent.name
    assert {k: v for k, v in first.items() if k != "parsed_run"} == {
        k: v for k, v in second.items() if k != "parsed_run"
    }


def test_private_demo_roundtrip_and_immutable_rerun(request, tmp_path):
    demo = request.config.getoption("--demo")
    seed = request.config.getoption("--seed-csv")
    reference = request.config.getoption("--reference-csv")
    if not all((demo, seed, reference)):
        pytest.skip("Supply --demo, --seed-csv and --reference-csv for private integration test")
    original = sha256(demo)
    result = run(demo, seed, reference, tmp_path)
    assert sha256(demo) == original
    assert result["validation_status"] == "no_unexplained_differences"
    assert len(result["players"]) == 5
    assert result["status_counts"]["exact"] >= 15
    roster = Path(result["roster"])
    roster_hash = sha256(roster)
    output = Path(result["output"])
    validation = json.loads((output / "validation.json").read_text())
    assert all(c["matches"] for c in validation["scoreboard"])
    features = json.loads((output / "coaching_features.json").read_text())
    ai_input = json.loads((output / "ai_input.json").read_text())
    from cs2_coach.ai_features import document
    assert ai_input["features"] == document(features)
    assert not features["coverage"]["missing_trade_event_times"]
    shots = pq.read_table(output / "shots.parquet").to_pylist()
    movement = pq.read_table(output / "shooting_movement.parquet").to_pylist()
    tracked = {p["steamid"] for p in result["players"]}
    assert {s["steamid"] for s in shots} <= tracked
    assert {s["steamid"] for s in movement} <= tracked
    for p in features["players"]:
        assert p["accuracy"]["status"] in ("available", "no_shots")
        for metric in ("headshot_rate", "accuracy", "trade_kill_rate", "traded_death_rate", "clutch_success_rate", "kast"):
            m = p[metric]
            assert 0 <= m["numerator"] <= m["denominator"]
            assert m["value"] is None if m["denominator"] == 0 else 0 <= m["value"] <= 1
        first = p["rifle_first_shot_movement"]
        assert first["moving_start_low_speed_rate"]["denominator"] <= first["measured_first_shots"] <= first["first_shots"]
        assert len(p["economy_by_round"]) > 0
    table = pq.read_table(output / "player_rounds.parquet").to_pylist()
    assert {r["steamid"] for r in table} == {p["steamid"] for p in result["players"]}
    for p in result["players"]:
        personal = [r for r in table if r["steamid"] == p["steamid"]]
        for metric in ("k", "d", "a", "damage"):
            assert sum(r[metric] for r in personal) == p[metric]
    hashes = {p: sha256(p) for p in output.rglob("*") if p.is_file()}
    # Subsequent runs need no seed CSV and retain the original fixed roster.
    again = run(demo, reference_csv=reference, data_dir=tmp_path)
    assert again["output"] != result["output"]
    assert again["players"] == result["players"]
    repeated_run = Path(again["output"])
    repeated_features = json.loads((repeated_run / "coaching_features.json").read_text())
    assert_repeat_features(features, output, repeated_features, repeated_run)
    assert sha256(roster) == roster_hash
    assert all(sha256(p) == digest for p, digest in hashes.items())
