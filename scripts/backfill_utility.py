"""给历史解析结果补算「地图热点 · 道具」边车（名单内玩家的高影响道具落点与飞行路径）。

读取已保存的 `events/*.parquet`、`match.json`、`players.json`、`manifest.json`，再用 Demo 读
道具逐 tick 轨迹（`parse_grenades`）与烟雾判定需要的玩家位置（只用于当场计算，不落盘坐标），
写出 `utility_v1.json`；不重新解析其它事件、不调用 AI。写入前把原有边车备份到 data/archive/。
Demo 已不在本机时该场跳过。

Usage:
    uv run --locked python scripts/backfill_utility.py            # 只报告
    uv run --locked python scripts/backfill_utility.py --apply    # 写入并备份
    uv run --locked python scripts/backfill_utility.py --apply --force
"""

import argparse
from datetime import datetime, timezone
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT / "src"), str(PROJECT)]

from cs2_coach.parser import Decoder  # noqa: E402
from cs2_coach.service import read  # noqa: E402
from cs2_coach.utility_traces import SIDECAR, derive_utility  # noqa: E402

from scripts._selected_runs import position_round_events, run_backfill, saved_event_rows, verified_demo  # noqa: E402

EVENT_TABLES = ("player_death", "player_blind", "player_hurt", "player_spawn",
                "smokegrenade_detonate", "smokegrenade_expired", "flashbang_detonate",
                "hegrenade_detonate", "inferno_startburn", "inferno_expire", "round_end")


def utility_for_run(run, manifest):
    demo, reason = verified_demo(run, manifest)
    if demo is None:
        return None, reason
    match = read(run / "match.json")
    players = [row for row in read(run / "players.json") if row.get("status") == "present"]
    ids = [row["steamid"] for row in players if row.get("tracked", True)]
    events = {name: saved_event_rows(run, manifest, name) for name in EVENT_TABLES}
    if any(rows is None for rows in events.values()):
        return None, "保存的事件不完整"
    decisions = {(row.get("analysis_round"), row["tick"]) for row in events["round_end"]}
    if not {(row["round"], row["end_tick"]) for row in match["rounds"]} <= decisions:
        return None, "缺少正式回合的结束事件"
    events, excluded = position_round_events(run, manifest, events, {row["steamid"] for row in players})
    if events is None:
        return None, "缺少 BOT 接管覆盖证据"
    data = derive_utility(Decoder(demo), events, match.get("map_name"), ids)
    data["coverage"]["excluded_bot_rounds"] = excluded
    data.update(source_demo_sha256=run.parent.name, parsed_run=run.name)
    return data, None


def plan_run(run, manifest, force=False):
    data, reason = utility_for_run(run, manifest)
    if data is None:
        return {"run": run, "skip": reason}, {}
    target = run / SIDECAR
    pending = force or not target.is_file() or read(target) != data
    result = {"run": run, "entries": data["coverage"]["shown"], "detonations": data["coverage"]["detonations"],
              "players": len(data["players"]), "pending": pending}
    return result, {SIDECAR: data} if pending else {}


def backfill(data_dir, apply_changes, force=False):
    data = Path(data_dir).resolve()
    archive = data / "archive" / f"utility-backfill-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}"
    results = run_backfill(data, apply_changes, archive, lambda run, manifest: plan_run(run, manifest, force))
    return [row for row in results if not row.get("skip")], archive, [row for row in results if row.get("skip")]


def main():
    parser = argparse.ArgumentParser(description="补算地图热点 · 道具边车")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--apply", action="store_true", help="写入（默认只预览）")
    parser.add_argument("--force", action="store_true", help="已存在也重算")
    args = parser.parse_args()
    try:
        results, archive, skipped = backfill(args.data_dir, args.apply, args.force)
    except BlockingIOError:
        parser.error("worker 或比赛正在运行，请先停止 worker 再回填；不要删除锁文件")
    pending = [row for row in results if row["pending"]]
    shown = sum(row["entries"] for row in pending)
    print(f"解析运行目录 {len(results)} 个，需要写入 {len(pending)} 个，"
          f"引爆道具 {sum(row['detonations'] for row in pending)} 个，展示 {shown} 个")
    for row in pending[:8]:
        print(f"  {row['run'].name}  {row['players']} 人 / {row['entries']} 条")
    if len(pending) > 8:
        print(f"  … 其余 {len(pending) - 8} 个")
    if skipped:
        print(f"跳过 {len(skipped)} 个：" + "、".join(row["skip"] for row in skipped[:5])
              + ("…" if len(skipped) > 5 else ""))
    print("已写入并备份到 " + str(archive) if args.apply and pending else "（预览，未写入）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
