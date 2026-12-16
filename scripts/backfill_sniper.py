"""Backfill the sniper (AWP / SSG08) block into parse runs that predate the metric.

只补当前选用且通过校验的解析结果。用保存的事件和覆盖证据补出 `sniper`，保留已有
统计和口径版本。缺少可靠开火记录时保留击杀，开火、命中率及使用回合为 null。

Usage:
    uv run --locked python scripts/backfill_sniper.py            # 只报告
    uv run --locked python scripts/backfill_sniper.py --apply    # 写入并备份
    uv run --locked python scripts/backfill_sniper.py --apply --force   # 已有 sniper 也重算
"""

import argparse
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
import sys

PROJECT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT / "src"), str(PROJECT)]

import pyarrow.parquet as pq  # noqa: E402

from cs2_coach.analysis import enemy_event  # noqa: E402
from cs2_coach.features import SNIPERS, first_kills_per_round, live, sniper_block, weapon_name  # noqa: E402
from cs2_coach.scores import valid_number  # noqa: E402
from cs2_coach.service import read  # noqa: E402
from scripts._selected_runs import read_parse_document, run_backfill  # noqa: E402


def sniper_blocks(run, manifest, features, pending):
    death_counts = (manifest.get("event_counts") or {}).get("player_death") or {}
    deaths_path = run / "events/player_death.parquet"
    if deaths_path.is_file():
        deaths = pq.read_table(deaths_path).to_pylist()
    elif death_counts.get("saved") == 0:
        deaths = []
    else:
        return {}
    if "saved" in death_counts and death_counts["saved"] != len(deaths):
        return {}

    players = {row["steamid"]: row for row in read(run / "players.json")}
    shots_path = run / "shots.parquet"
    shots_by_player = defaultdict(list)
    incomplete_shots = set()
    shots_saved = shots_path.is_file()
    if shots_saved:
        for shot in pq.read_table(shots_path).to_pylist():
            sid = shot["steamid"]
            n = shot.get("round")
            weapon = weapon_name(shot.get("weapon"))
            if not valid_number(n, integer=True) or n == 0 or not weapon:
                incomplete_shots.add(sid)
                continue
            shots_by_player[sid].append({**shot, "weapon": weapon, "matched_enemy_hit": shot.get("matched_enemy_hit")})
    missing_fire = any((source or {}).get("weapon_fire_event_available") is False
                       for source in (features.get("coverage"), manifest.get("feature_coverage")))
    kills = [event for event in deaths if live(event) and enemy_event(event)]
    openings = first_kills_per_round(kills)
    full_deaths = death_counts.get("parsed") == len(deaths)
    blocks = {}
    for row in pending:
        sid = row["steamid"]
        player = players.get(sid)
        if player is None:
            continue
        shots = shots_by_player[sid]
        accuracy = row.get("accuracy") or {}
        status = accuracy.get("status")
        expected = accuracy.get("denominator")
        fire_available = (not missing_fire and sid not in incomplete_shots and status != "missing_weapon_fire_events"
                          and (row.get("utility") or {}).get("throws_status") != "missing_weapon_fire_events"
                          and (shots_saved or status == "no_shots" and expected == 0)
                          and (not valid_number(expected, integer=True) or expected == len(shots)))
        reliable = (status != "unreliable_event_matching"
                    and not any(s.get("matched_enemy_hit") is None for s in shots if s["weapon"] in SNIPERS)
                    and not any(weapon_name(e.get("weapon")) in SNIPERS
                                for e in (row.get("evidence") or {}).get("unmatched_firearm_hurts", [])))
        block = sniper_block(sid, shots if fire_available else [], kills, openings, player.get("rounds_played") or 0,
                             reliable=reliable, fire_available=fire_available)
        expected_openings = (row.get("opening_duel_win_rate") or {}).get("numerator", player.get("opening_kills"))
        if not full_deaths and expected_openings != block["opening_share"]["denominator"]:
            block.update(opening_kills=None, opening_share={"value": None, "numerator": None, "denominator": None})
        blocks[sid] = block
    return blocks


def plan_run(run, manifest, force):
    if not all((run / name).is_file() for name in ("players.json", "coaching_features.json")):
        return None, {}
    features = read_parse_document(run, "coaching_features.json")
    ai_path = run / "ai_input.json"
    ai_input = read_parse_document(run, "ai_input.json") if ai_path.is_file() else {}
    if features is None or ai_input is None:
        return None, {}
    ai_rows = {row["steamid"]: row for row in (ai_input.get("features") or {}).get("players", [])}
    pending = [row for row in features["players"] if force or not (row.get("sniper")
                                                                   or ai_rows.get(row["steamid"], {}).get("sniper"))]
    blocks = sniper_blocks(run, manifest, features, pending) if pending else {}
    result = {"run": str(run), "players": len(features["players"]), "updated": 0, "kills": 0}
    updates = {}
    for row in features["players"]:
        sid = row["steamid"]
        ai = ai_rows.get(sid)
        block = blocks.get(sid) or row.get("sniper") or (ai or {}).get("sniper")
        if not block:
            continue
        changed = False
        if (force or not row.get("sniper")) and row.get("sniper") != block:
            row["sniper"] = block
            updates["coaching_features.json"] = features
            changed = True
        if ai is not None and (force or not ai.get("sniper")) and ai.get("sniper") != block:
            ai["sniper"] = block
            updates["ai_input.json"] = ai_input
            changed = True
        if changed:
            result["updated"] += 1
            result["kills"] += block.get("kills") or 0
    return result, updates


def backfill(data_dir, apply_changes, force=False):
    data = Path(data_dir).resolve()
    archive = data / "archive" / f"sniper-backfill-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}"
    return run_backfill(data, apply_changes, archive, lambda run, manifest: plan_run(run, manifest, force)), archive


def main(argv=None):
    parser = argparse.ArgumentParser(description="给历史解析结果补算狙击枪数据")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--apply", action="store_true", help="写入（默认只预览）")
    parser.add_argument("--force", action="store_true", help="已有 sniper 也重算")
    args = parser.parse_args(argv)
    try:
        results, archive = backfill(args.data_dir, args.apply, args.force)
    except BlockingIOError:
        parser.error("worker 或比赛正在运行，请先停止 worker 再回填；不要删除锁文件")
    runs = [row for row in results if row["updated"]]
    print(f"解析运行目录 {len(results)} 个，需要补算 {len(runs)} 个，涉及狙击击杀 {sum(r['kills'] for r in runs)} 次")
    for row in runs[:10]:
        print(f"  {Path(row['run']).parent.name[:10]}…  {row['updated']} 人  狙击击杀 {row['kills']}")
    if len(runs) > 10:
        print(f"  … 其余 {len(runs) - 10} 个")
    print("已写入并备份到 " + str(archive) if args.apply and runs else "（预览，未写入）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
