"""给历史解析结果补算「可疑行为」边车（单场里值得人工回看 Demo 的少数行为线索）。

读取已保存的 `events/*.parquet`、`match.json`、`players.json`、`manifest.json`，再用 Demo 读
玩家逐 tick 位置与朝向、以及 `spotted` 掩码（只用于当场判断“本方看没看到”，不落盘对手身份与坐标），
写出 `suspicious_v1.json`；不重新解析其它事件、不调用 AI。写入前把原有边车备份到 data/archive/。
Demo 已不在本机时该场跳过。

Usage:
    uv run --locked python scripts/backfill_suspicious.py            # 只报告
    uv run --locked python scripts/backfill_suspicious.py --apply    # 写入并备份
    uv run --locked python scripts/backfill_suspicious.py --apply --force
"""

import argparse
from datetime import datetime, timezone
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT / "src"), str(PROJECT)]

from cs2_coach.parser import Decoder  # noqa: E402
from cs2_coach.service import read  # noqa: E402
from cs2_coach.suspicious import SIDECAR, derive_suspicious  # noqa: E402

from scripts._selected_runs import position_round_events, run_backfill, saved_event_rows, verified_demo  # noqa: E402

EVENT_TABLES = ("player_death", "player_hurt", "player_blind", "player_spawn")


def suspicious_for_run(run, manifest):
    demo, reason = verified_demo(run, manifest)
    if demo is None:
        return None, reason
    match = read(run / "match.json")
    players = [row for row in read(run / "players.json") if row.get("status") == "present"]
    ids = [row["steamid"] for row in players if row.get("tracked", True)]
    events = {name: saved_event_rows(run, manifest, name) for name in EVENT_TABLES}
    if any(rows is None for rows in events.values()):
        return None, "保存的事件不完整"
    events, excluded = position_round_events(run, manifest, events, {row["steamid"] for row in players})
    if events is None:
        return None, "缺少 BOT 接管覆盖证据"
    scope = {**match, "rounds": [row for row in match["rounds"] if row["round"] not in excluded]}
    data = derive_suspicious(Decoder(demo), events, scope, ids)
    data["coverage"]["excluded_bot_rounds"] = excluded
    data.update(source_demo_sha256=run.parent.name, parsed_run=run.name)
    return data, None


def plan_run(run, manifest, force=False):
    data, reason = suspicious_for_run(run, manifest)
    if data is None:
        return {"run": run, "skip": reason}, {}
    target = run / SIDECAR
    pending = force or not target.is_file() or read(target) != data
    result = {"run": run, "entries": sum(len(rows) for rows in data["players"].values()), "signals": data["coverage"]["signals"],
              "players": len(data["players"]), "pending": pending}
    return result, {SIDECAR: data} if pending else {}


def backfill(data_dir, apply_changes, force=False):
    data = Path(data_dir).resolve()
    archive = data / "archive" / f"suspicious-backfill-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}"
    results = run_backfill(data, apply_changes, archive, lambda run, manifest: plan_run(run, manifest, force))
    return [row for row in results if not row.get("skip")], archive, [row for row in results if row.get("skip")]


def main():
    parser = argparse.ArgumentParser(description="补算单场可疑行为边车")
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
          f"线索 {sum(row['entries'] for row in pending)} 条，涉及 {sum(row['players'] for row in pending)} 人次")
    for row in pending[:8]:
        print(f"  {row['run'].name}  {row['players']} 人 / {row['entries']} 条 {row['signals']}")
    if len(pending) > 8:
        print(f"  … 其余 {len(pending) - 8} 个")
    if skipped:
        print(f"跳过 {len(skipped)} 个：" + "、".join(row["skip"] for row in skipped[:5])
              + ("…" if len(skipped) > 5 else ""))
    print("已写入并备份到 " + str(archive) if args.apply and pending else "（预览，未写入）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
