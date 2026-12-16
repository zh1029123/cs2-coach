"""给历史解析结果补算阵营与手枪局分项。

只读取已保存的 `player_rounds.parquet`（逐回合统计，含 side）与 `match.json` 的回合胜方，
用与解析流程相同的规则补出 `splits` 块：不重新解析 Demo、不动 AI 报告，
写入前把原 `coaching_features.json` 与 `ai_input.json` 备份到 data/archive/。

Usage:
    uv run --locked python scripts/backfill_splits.py            # 只报告
    uv run --locked python scripts/backfill_splits.py --apply    # 写入并备份
    uv run --locked python scripts/backfill_splits.py --apply --force   # 已有 splits 也重算
"""

import argparse
from datetime import datetime, timezone
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT / "src"), str(PROJECT)]

import pyarrow.parquet as pq  # noqa: E402

from cs2_coach.scores import valid_number  # noqa: E402
from cs2_coach.service import read  # noqa: E402
from cs2_coach.splits import LIVE_KDA_FIELDS, derive_splits  # noqa: E402
from scripts._selected_runs import read_parse_document, run_backfill  # noqa: E402


def splits_for_run(run):
    round_path = run / "player_rounds.parquet"
    if not round_path.is_file() or not set(LIVE_KDA_FIELDS) <= set(pq.read_schema(round_path).names):
        return None
    per_round = pq.read_table(round_path).to_pylist()
    if not per_round or not all(valid_number(row.get(key), integer=True) for row in per_round for key in LIVE_KDA_FIELDS):
        return None
    rounds = read(run / "match.json")["rounds"]
    ids = [row["steamid"] for row in read(run / "players.json") if row.get("status") == "present"]
    return derive_splits(per_round, rounds, ids)


def plan_run(run, force=False):
    result = {"run": run, "updated": 0, "pistol_rounds": [], "skip": None}
    if not all((run / name).is_file() for name in ("match.json", "players.json", "coaching_features.json")):
        return {**result, "skip": "缺少解析文件"}, {}
    blocks = splits_for_run(run)
    if blocks is None:
        return {**result, "skip": "没有完整交战期逐回合击杀、死亡和助攻"}, {}
    features = read_parse_document(run, "coaching_features.json")
    ai_path = run / "ai_input.json"
    ai_input = read_parse_document(run, "ai_input.json") if ai_path.is_file() else {}
    if features is None or ai_input is None:
        return {**result, "skip": "选手特征或分析输入与所选解析归属不一致"}, {}
    ai_rows = {row["steamid"]: row for row in (ai_input or {}).get("features", {}).get("players", [])}
    updates, changed = {}, set()
    for row in features["players"]:
        sid = row["steamid"]
        if sid in blocks and (force or "splits" not in row):
            row["splits"] = blocks[sid]
            changed.add(sid)
            updates["coaching_features.json"] = features
        if sid in blocks and sid in ai_rows and (force or "splits" not in ai_rows[sid]):
            ai_rows[sid]["splits"] = blocks[sid]
            changed.add(sid)
            updates["ai_input.json"] = ai_input
    return {**result, "updated": len(changed),
            "pistol_rounds": sorted({n for block in blocks.values() for n in block["pistol_rounds"]})}, updates


def backfill(data_dir, apply_changes, force=False):
    data = Path(data_dir).resolve()
    archive = data / "archive" / f"splits-backfill-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}"
    return run_backfill(data, apply_changes, archive, lambda run, _manifest: plan_run(run, force)), archive


def main():
    parser = argparse.ArgumentParser(description="给历史解析结果补算阵营与手枪局分项")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--apply", action="store_true", help="写入（默认只预览）")
    parser.add_argument("--force", action="store_true", help="已有 splits 也重算")
    args = parser.parse_args()
    try:
        results, archive = backfill(args.data_dir, args.apply, args.force)
    except BlockingIOError:
        parser.error("worker 或比赛正在运行，请先停止 worker 再回填；不要删除锁文件")
    pending = [row for row in results if row["updated"]]
    skipped = sum(bool(row['skip']) for row in results)
    print(f"已选解析 {len(results)} 个，需要补算 {len(pending)} 个，缺少证据跳过 {skipped} 个")
    for row in pending[:10]:
        print(f"  {row['run'].name}  {row['updated']} 人  手枪局 {row['pistol_rounds']}")
    if len(pending) > 10:
        print(f"  … 其余 {len(pending) - 10} 个")
    print("已写入并备份到 " + str(archive) if args.apply and pending else "（预览，未写入）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
