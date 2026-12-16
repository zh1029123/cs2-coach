"""给历史解析结果补算地图热点边车（本人击杀/死亡点位）。

读取已保存的 `events/player_death.parquet`、`match.json`、`players.json`，再按击杀/死亡那几帧
从 Demo 读 `X/Y/Z` 与站位名 `m_szLastPlaceName`（每场几十个 tick，很便宜），写出 `heatmap_v1.json`；
不重新解析其它事件、不调用 AI。写入前把原有边车备份到 data/archive/。Demo 已不在本机时该场跳过。

Usage:
    uv run --locked python scripts/backfill_heatmap.py            # 只报告
    uv run --locked python scripts/backfill_heatmap.py --apply    # 写入并备份
    uv run --locked python scripts/backfill_heatmap.py --apply --force
"""

import argparse
from datetime import datetime, timezone
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT / "src"), str(PROJECT)]

from cs2_coach.heatmap import (POLICY, SIDECAR, attach_positions, heat_points,  # noqa: E402
                               position_request)
from cs2_coach.parser import Decoder  # noqa: E402
from cs2_coach.service import read  # noqa: E402
from scripts._selected_runs import run_backfill, saved_event_rows, verified_demo  # noqa: E402


def heat_for_run(run, manifest):
    deaths = saved_event_rows(run, manifest, "player_death")
    if deaths is None:
        return None, "保存的死亡事件不完整"
    match = read(run / "match.json")
    players = read(run / "players.json")
    ids = [row["steamid"] for row in players if row.get("status") == "present"]
    points = heat_points(deaths, ids)
    positions = []
    if points:
        demo, reason = verified_demo(run, manifest)
        if demo is None:
            return None, reason
        positions = Decoder(demo).positions(position_request(points))
    located = attach_positions(points, positions, match.get("map_name"))
    by_player = {}
    for point in located:
        by_player.setdefault(point["steamid"], []).append(point)
    return {
        "schema_version": 1,
        "source_demo_sha256": run.parent.name,
        "parsed_run": run.name, "map_name": (match or {}).get("map_name"), "policy": POLICY,
        "players": by_player,
        "coverage": {"events": len(points), "with_position": len(located)},
    }, None


def plan_run(run, manifest, force=False):
    data, reason = heat_for_run(run, manifest)
    if data is None:
        return {"run": run, "skip": reason}, {}
    target = run / SIDECAR
    pending = force or not target.is_file() or read(target) != data
    return {"run": run, "points": data["coverage"]["with_position"], "players": len(data["players"]),
            "pending": pending}, {SIDECAR: data} if pending else {}


def backfill(data_dir, apply_changes, force=False):
    data = Path(data_dir).resolve()
    archive = data / "archive" / f"heatmap-backfill-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}"
    results = run_backfill(data, apply_changes, archive, lambda run, manifest: plan_run(run, manifest, force))
    return [row for row in results if not row.get("skip")], archive, [row for row in results if row.get("skip")]


def main():
    parser = argparse.ArgumentParser(description="补算地图热点边车")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--apply", action="store_true", help="写入（默认只预览）")
    parser.add_argument("--force", action="store_true", help="已存在也重算")
    args = parser.parse_args()
    try:
        results, archive, skipped = backfill(args.data_dir, args.apply, args.force)
    except BlockingIOError:
        parser.error("worker 或比赛正在运行，请先停止 worker 再回填；不要删除锁文件")
    pending = [row for row in results if row["pending"]]
    print(f"解析运行目录 {len(results)} 个，需要写入 {len(pending)} 个，"
          f"点位合计 {sum(row['points'] for row in pending)} 个")
    for row in pending[:8]:
        print(f"  {row['run'].name}  {row['players']} 人 / {row['points']} 点")
    if len(pending) > 8:
        print(f"  … 其余 {len(pending) - 8} 个")
    if skipped:
        print(f"跳过 {len(skipped)} 个：" + "、".join(row["skip"] for row in skipped[:5])
              + ("…" if len(skipped) > 5 else ""))
    print("已写入并备份到 " + str(archive) if args.apply and pending else "（预览，未写入）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
