"""Backfill the local Rating into parse runs that predate the metric.

Only the current validated parse for each match is eligible. Read its saved
live-round statistics and KAST. Archive changed files before replacing them.

Usage:
    uv run --locked python scripts/backfill_local_rating.py            # 只报告
    uv run --locked python scripts/backfill_local_rating.py --apply    # 写入并备份
"""

import argparse
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
import sys

PROJECT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT / "src"), str(PROJECT)]

import pyarrow.parquet as pq  # noqa: E402

from cs2_coach.service import read  # noqa: E402
from cs2_coach.scores import local_rating  # noqa: E402
from scripts._selected_runs import read_parse_document, run_backfill  # noqa: E402

ROUND_COLUMNS = ("steamid", "round", "live_k", "live_d", "live_a", "live_damage")


def live_rounds(run, source):
    path = run / "player_rounds.parquet"
    columns = set(ROUND_COLUMNS)
    available = set(pq.read_schema(path).names) if path.exists() else set()
    if columns <= available:
        rows = pq.read_table(path, columns=sorted(columns | (available & {"side", "opening_kills", "opening_deaths"}))).to_pylist()
    else:
        rows = source.get("player_rounds") or []
        if not any(columns <= row.keys() for row in rows):
            return None
    by_player = defaultdict(list)
    for row in rows:
        by_player[row["steamid"]].append(row)
    return by_player


def plan_run(run, _manifest):
    if not all((run / name).is_file() for name in ("players.json", "coaching_features.json")):
        return None, {}
    players = read(run / "players.json")
    ai_path = run / "ai_input.json"
    source = read_parse_document(run, "ai_input.json") if ai_path.is_file() else {}
    if source is None:
        return None, {}
    ai_rows = {p["steamid"]: p for p in source.get("base_players", [])}
    missing = [(p, ai_rows.get(p["steamid"])) for p in players
               if not p.get("local_rating") or p["steamid"] in ai_rows and not ai_rows[p["steamid"]].get("local_rating")]
    stats = {"run": str(run), "players": len(players), "updated": len(missing),
             "available": 0, "null_reasons": []}
    if not missing:
        return stats, {}
    document = read_parse_document(run, "coaching_features.json")
    if document is None:
        return None, {}
    features = {f["steamid"]: f for f in document["players"]}
    rounds = live_rounds(run, source) if any(not p.get("local_rating") and not (ai or {}).get("local_rating")
                                              for p, ai in missing) else None
    match = read(run / "match.json") if (run / "match.json").is_file() else source.get("match") or {}
    updates = {}
    reasons = set()
    for player, ai in missing:
        sid = player["steamid"]
        rating = player.get("local_rating") or (ai or {}).get("local_rating")
        if not rating:
            rows = None if rounds is None else rounds[sid]
            feature = features.get(sid) or {}
            match_rounds = match.get("rounds") if rows and "kast_by_round" in feature else None
            rating = local_rating(player, feature, round_rows=rows, match_rounds=match_rounds)
        if rating.get("value") is None:
            reasons.add(rating.get("status") or "unavailable")
        else:
            stats["available"] += 1
        if not player.get("local_rating"):
            player["local_rating"] = rating
            updates["players.json"] = players
        if ai is not None and not ai.get("local_rating"):
            ai["local_rating"] = rating
            updates["ai_input.json"] = source
    stats["null_reasons"] = sorted(reasons)
    return stats, updates


def backfill(data_dir, apply_changes):
    data = Path(data_dir).resolve()
    archive = data / "archive" / f"rating-backfill-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}"
    results = run_backfill(data, apply_changes, archive, plan_run)
    for item in results:
        item["status"] = ("updated" if apply_changes else "planned") if item["updated"] else "up_to_date"
    return results, archive


def main(argv=None):
    parser = argparse.ArgumentParser(description="补录本地 Rating 到已有解析结果")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--apply", action="store_true", help="写入文件；默认只报告")
    args = parser.parse_args(argv)
    try:
        results, archive = backfill(args.data_dir, args.apply)
    except BlockingIOError:
        parser.error("worker 或比赛正在运行，请先停止 worker 再回填；不要删除锁文件")
    for item in results:
        detail = f" 可计算 {item['available']} 不可计算原因 {item['null_reasons']}" if item["updated"] else ""
        print(f"{item['status']:10} {item['run']} 玩家 {item['players']} 更新 {item['updated']}{detail}")
    total = sum(item["updated"] for item in results)
    print(f"\n运行数 {len(results)}，待更新玩家 {total}，模式 {'写入' if args.apply else '预览'}")
    if args.apply and total:
        print(f"原文件备份在 {archive}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
