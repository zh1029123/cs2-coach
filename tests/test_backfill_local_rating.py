import importlib.util
import json
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from cs2_coach.storage import atomic_json, file_lock
from scripts import _selected_runs


def load_script():
    path = Path(__file__).resolve().parents[1] / "scripts" / "backfill_local_rating.py"
    spec = importlib.util.spec_from_file_location("backfill_local_rating", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("round_source", ["ai_input", "parquet", "aggregate"])
def test_backfill_fills_missing_rating_and_keeps_existing(tmp_path, round_source):
    module = load_script()
    run = tmp_path / "parsed" / ("a" * 64) / "run"
    run.mkdir(parents=True)
    keep = {"steamid": "1", "local_rating": {"value": 9.9, "status": "available"}}
    fresh = {"steamid": "2", "k": 16, "d": 15, "a": 10, "rounds_played": 23, "live_damage": 1702}
    if round_source == "aggregate":
        fresh.update(live_k=15, live_d=14, live_a=9)
    (run / "players.json").write_text(json.dumps([keep, fresh]), encoding="utf-8")
    (run / "coaching_features.json").write_text(json.dumps({"players": [
        {"steamid": "1", "kast": {"value": .5}}, {"steamid": "2", "kast": {"numerator": 17, "denominator": 23, "value": 17 / 23}}]}), encoding="utf-8")
    rounds = [{"steamid": "2", "round": n, "live_k": int(n <= 15), "live_d": int(n <= 14),
               "live_a": int(n <= 9), "live_damage": 74} for n in range(1, 24)]
    if round_source == "parquet":
        pq.write_table(pa.Table.from_pylist(rounds), run / "player_rounds.parquet")
    atomic_json(run / "ai_input.json", {"base_players": [dict(keep), dict(fresh)],
                                        "player_rounds": rounds if round_source == "ai_input" else []})
    atomic_json(run / "manifest.json", {"status": "complete", "validation_status": "no_unexplained_differences",
                                        "source": {"demo_sha256": run.parent.name}})
    job = tmp_path / "service" / "matches" / (run.parent.name + ".json")
    atomic_json(job, {"id": run.parent.name, "status": "complete", "parsed": str(run)})
    other_run = run.with_name("older-run")
    atomic_json(other_run / "players.json", [fresh])
    untouched = (other_run / "players.json").read_bytes()

    previews, _ = module.backfill(tmp_path, False)
    assert len(previews) == 1
    preview = previews[0]
    assert preview["updated"] == 1 and preview["status"] == "planned"
    assert "local_rating" not in json.loads((run / "players.json").read_text())[1]

    assert not (tmp_path / "archive").exists()
    worker = tmp_path / "service" / "worker.lock"
    match = tmp_path / "service" / "locks" / (job.stem + ".lock")
    for path in (worker, match):
        with file_lock(path), pytest.raises(BlockingIOError):
            module.backfill(tmp_path, True)
    results, archive = module.backfill(tmp_path, True)
    result = results[0]
    assert result["status"] == "updated" and result["available"] == 1
    players = json.loads((run / "players.json").read_text())
    assert players[0]["local_rating"] == {"value": 9.9, "status": "available"}
    assert players[1]["local_rating"]["status"] == "available"
    kpr, dpr, apr, adr = 15 / 23, 14 / 23, 9 / 23, 1702 / 23
    impact = 2.13 * kpr + 0.42 * apr - 0.41
    expected = round(0.0073 * (17 / 23 * 100) + 0.3591 * kpr - 0.5329 * dpr + 0.2372 * impact + 0.0032 * adr + 0.1587, 3)
    assert players[1]["local_rating"]["value"] == expected
    assert json.loads((run / "ai_input.json").read_text())["base_players"][1]["local_rating"]["value"] == expected
    backed_up = archive / run.relative_to(tmp_path) / "players.json"
    assert json.loads(backed_up.read_text()) == [keep, fresh]
    assert (other_run / "players.json").read_bytes() == untouched
    assert module.backfill(tmp_path, True)[0][0]["status"] == "up_to_date"

    # Never infer formal-round data from an older aggregate scoreboard alone.
    fresh = {key: value for key, value in fresh.items() if key not in ("live_k", "live_d", "live_a")}
    (run / "player_rounds.parquet").unlink(missing_ok=True)
    atomic_json(run / "players.json", [keep, fresh])
    atomic_json(run / "ai_input.json", {"base_players": [keep, fresh]})
    results, _ = module.backfill(tmp_path, True)
    assert results[0]["available"] == 0
    assert json.loads((run / "players.json").read_text())[1]["local_rating"]["value"] is None


def test_backfill_resumes_after_first_write_without_replacing_archive(tmp_path, monkeypatch):
    module = load_script()
    key = "b" * 64
    run = tmp_path / "parsed" / key / "run"
    player = {"steamid": "2", "rounds_played": 1, "live_k": 0, "live_d": 0, "live_a": 0, "live_damage": 0}
    atomic_json(tmp_path / "service/matches" / (key + ".json"), {"id": key, "parsed": str(run)})
    atomic_json(run / "manifest.json", {"status": "complete", "validation_status": "no_unexplained_differences"})
    atomic_json(run / "players.json", [player])
    atomic_json(run / "coaching_features.json", {
        "players": [{"steamid": "2", "kast": {"value": 1, "numerator": 1, "denominator": 1}}],
    })
    atomic_json(run / "ai_input.json", {"base_players": [player]})
    before = {name: (run / name).read_bytes() for name in ("players.json", "ai_input.json")}

    def interrupt(path, value):
        if path.name == "ai_input.json":
            raise OSError("simulated write interruption")
        atomic_json(path, value)

    with monkeypatch.context() as context:
        context.setattr(_selected_runs, "atomic_json", interrupt)
        with pytest.raises(OSError, match="interruption"):
            module.backfill(tmp_path, True)

    archive, = (tmp_path / "archive").iterdir()
    (result,), _ = module.backfill(tmp_path, True)
    saved = json.loads((run / "players.json").read_text())[0]["local_rating"]
    assert result["updated"] == 1 and saved["status"] == "available"
    assert json.loads((run / "ai_input.json").read_text())["base_players"][0]["local_rating"] == saved
    for name, original in before.items():
        assert (archive / run.relative_to(tmp_path) / name).read_bytes() == original
