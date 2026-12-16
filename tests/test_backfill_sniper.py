"""狙击补算脚本：只读已保存的解析产物，把 sniper 块写回解析结果与 AI 输入。"""

import importlib.util
import json
from pathlib import Path
from shutil import copytree

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from cs2_coach.service import atomic_json
from cs2_coach.storage import file_lock


def load_script():
    path = Path(__file__).resolve().parents[1] / "scripts" / "backfill_sniper.py"
    spec = importlib.util.spec_from_file_location("backfill_sniper", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_run(tmp_path):
    run = tmp_path / "data" / "parsed" / ("a" * 64) / "run-one"
    (run / "events").mkdir(parents=True)
    atomic_json(run / "players.json", [{"steamid": "p0", "name": "P0", "status": "present", "rounds_played": 20, "flash_assists": 2}])
    atomic_json(run / "coaching_features.json", {
        "schema_version": 1, "policy": {"version": "1.1.0"},
        "players": [{"steamid": "p0", "name": "P0", "status": "present", "accuracy": {"status": "available"},
                     "utility": {"throws": {"flashbang": 3}, "enemy_damage": 40, "enemy_blind_events": 2,
                                 "enemy_blind_seconds_sum": 3.0, "friendly_or_self_blind_events": 1,
                                 "friendly_or_self_blind_seconds_sum": 1.0}}]})
    atomic_json(run / "ai_input.json", {
        "base_players": [{"steamid": "p0"}],
        "features": {"players": [{"steamid": "p0", "accuracy": {"status": "available"}}], "policy": {"version": "1.1.0"}},
        "player_rounds": [], "match": {}, "analysis_guidance": []})
    pq.write_table(pa.Table.from_pylist([
        {"steamid": "p0", "weapon": "awp", "matched_enemy_hit": True, "round": 1},
        {"steamid": "p0", "weapon": "awp", "matched_enemy_hit": False, "round": 2},
        {"steamid": "p1", "weapon": "awp", "matched_enemy_hit": True, "round": 2}]), run / "shots.parquet")
    death = {"analysis_round": 1, "pre_live": False, "post_round": False, "attacker_steamid": "p0", "user_steamid": "p9",
             "attacker_team_num": 3, "user_team_num": 2, "weapon": "awp", "headshot": True, "noscope": False, "tick": 10}
    other = {"analysis_round": 2, "pre_live": False, "post_round": False, "attacker_steamid": "p1", "user_steamid": "p9",
             "attacker_team_num": 2, "user_team_num": 3, "weapon": "ak47", "headshot": False, "noscope": False, "tick": 20}
    pq.write_table(pa.Table.from_pylist([death, other]), run / "events" / "player_death.parquet")
    atomic_json(run / "manifest.json", {"status": "complete", "validation_status": "no_unexplained_differences",
                                       "source": {"demo_sha256": run.parent.name},
                                       "event_counts": {"player_death": {"parsed": 2, "saved": 2}}})
    atomic_json(tmp_path / "data" / "service" / "matches" / (run.parent.name + ".json"),
                {"id": run.parent.name, "parsed": str(run), "status": "complete"})
    return run


def test_backfill_writes_sniper_into_features_and_ai_input(tmp_path):
    module = load_script()
    run = make_run(tmp_path)
    results, archive = module.backfill(tmp_path / "data", False)
    assert results[0]["updated"] == 1 and not (archive.exists())
    assert "sniper" not in json.loads((run / "coaching_features.json").read_text())["players"][0]

    results, archive = module.backfill(tmp_path / "data", True)
    features = json.loads((run / "coaching_features.json").read_text())
    ai_input = json.loads((run / "ai_input.json").read_text())
    block = features["players"][0]["sniper"]
    assert block["kills"] == 1 and block["shots_total"] == 2 and block["accuracy"]["value"] == 0.5
    assert block["opening_kills"] == 1 and block["round_share"]["value"] == pytest.approx(0.1)
    assert ai_input["features"]["players"][0]["sniper"] == block        # AI 输入同步更新
    assert features["policy"]["version"] == "1.1.0"
    assert ai_input["features"]["policy"]["version"] == "1.1.0"
    assert archive.exists() and any(archive.iterdir())

    # 已经写过的不会再算一遍
    results, _ = module.backfill(tmp_path / "data", True)
    assert results[0]["updated"] == 0


@pytest.mark.parametrize("missing", ["shots_table", "fire_stream"])
def test_backfill_keeps_kills_when_fire_is_unavailable(tmp_path, missing):
    module = load_script()
    run = make_run(tmp_path)
    if missing == "shots_table":
        (run / "shots.parquet").unlink()
    else:
        doc = json.loads((run / "coaching_features.json").read_text())
        doc["coverage"] = {"weapon_fire_event_available": False}
        atomic_json(run / "coaching_features.json", doc)
    module.backfill(tmp_path / "data", True)
    saved = json.loads((run / "coaching_features.json").read_text())["players"][0]["sniper"]
    assert saved["kills"] == saved["opening_kills"] == 1
    assert saved["known_use_rounds"] == [1]
    assert saved["shots_total"] is saved["hits_total"] is saved["rounds_total"] is None
    assert saved["accuracy"]["status"] == "missing_weapon_fire_events"
    assert saved["accuracy"]["value"] is saved["round_share"]["value"] is None


def test_backfill_repairs_only_missing_players_or_copies_on_the_selected_run(tmp_path):
    module = load_script()
    run = make_run(tmp_path)
    data = tmp_path / "data"
    older = run.with_name("older")
    copytree(run, older)
    older_before = (older / "coaching_features.json").read_bytes()
    old = {"kills": 7, "status": "historical"}
    players = json.loads((run / "players.json").read_text())
    players.append({"steamid": "p1", "rounds_played": 20, "status": "present"})
    atomic_json(run / "players.json", players)
    doc = json.loads((run / "coaching_features.json").read_text())
    doc["policy"]["version"] = "1.5.0"
    doc["players"][0]["sniper"] = old
    doc["players"].append({"steamid": "p1"})
    atomic_json(run / "coaching_features.json", doc)
    ai = json.loads((run / "ai_input.json").read_text())
    ai["features"]["players"].append({"steamid": "p1"})
    atomic_json(run / "ai_input.json", ai)
    before = (run / "coaching_features.json").read_bytes()

    match = data / "service/locks" / (run.parent.name + ".lock")
    with file_lock(match), pytest.raises(BlockingIOError):
        module.backfill(data, True)
    assert (run / "coaching_features.json").read_bytes() == before
    (result,), archive = module.backfill(data, True)
    assert result["updated"] == 2
    features = json.loads((run / "coaching_features.json").read_text())
    ai = json.loads((run / "ai_input.json").read_text())["features"]
    assert features["policy"]["version"] == "1.5.0" and ai["policy"]["version"] == "1.1.0"
    assert features["players"][0]["sniper"] == ai["players"][0]["sniper"] == old
    p1 = features["players"][1]["sniper"]
    assert p1["kills"] == 0 and p1["shots_total"] == 1 and ai["players"][1]["sniper"] == p1
    assert (older / "coaching_features.json").read_bytes() == older_before
    assert (archive / run.relative_to(data) / "coaching_features.json").read_bytes() == before
