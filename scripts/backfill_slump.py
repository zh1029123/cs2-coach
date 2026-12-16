"""Backfill the frozen "slump" verdict into matches that predate the metric.

「蛆」在比赛完成时按当时的生涯数据算一次并保存在比赛记录里，之后不再随新比赛变化。
历史比赛从没算过，所以这个脚本按导入时间一把一把补算并冻结：

- `--mode hybrid`（默认，用户指定）：按导入时间顺序逐场推进。**前六把**用现在的全部
  生涯数据（留一法排除本场）——早期没有足够的历史，只有全部数据才能判；**第七把起**
  只用**比它更早导入**的比赛做基线，等价于"当时就判"。
- `--mode now`：全部场次都用现在的数据（留一法）。
- `--mode as-of`：全部场次都只用更早的比赛，包括最早那几把。

解析数据和 AI 报告都不改动，写入前会把原任务文件备份到 data/archive/。

Usage:
    uv run --locked python scripts/backfill_slump.py                       # 只报告
    uv run --locked python scripts/backfill_slump.py --apply               # 写入并备份
    uv run --locked python scripts/backfill_slump.py --force --apply       # 重算已冻结的
"""

import argparse
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
import sys

PROJECT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT / "src"), str(PROJECT)]

from cs2_coach.scores import SLUMP_VERSION, slump_map  # noqa: E402
from cs2_coach.service import Service, atomic_json  # noqa: E402
from cs2_coach.storage import backup_once, file_lock  # noqa: E402
from scripts._selected_runs import selected_run  # noqa: E402


def ordered_jobs(service):
    """按入库时间推进（同批次再按 id），模拟比赛一场一场完成的顺序。"""
    jobs = []
    for job in service.jobs():
        if (job["status"] not in ("queued", "parsing", "analyzing")
                and selected_run(service.data, service.job_path(job["id"])) is not None):
            jobs.append(job)
    return sorted(jobs, key=lambda job: (job.get("imported_at") or "", job["id"]))


EARLY_MATCHES = 6          # 前六把用现在的全部数据判


def verdicts_for(service, jobs, mode):
    """返回每场的判定与所用的历史场数。"""
    rows = [service.with_identities(row) for row in service.public_jobs(jobs, include_reports=False)]
    if mode == "now":
        table = slump_map(rows)
        return [table.get(job["id"]) for job in jobs], [len(rows) - 1] * len(jobs)
    history, verdicts, sizes = [], [], []
    full = slump_map(rows) if mode == "hybrid" else None
    for index, row in enumerate(rows):
        if mode == "hybrid" and index < EARLY_MATCHES:
            verdicts.append(full.get(row["id"]))
            sizes.append(len(rows) - 1)
        else:
            verdicts.append(slump_map([*history, row]).get(row["id"]))
            sizes.append(len(history))
        history.append(row)
    return verdicts, sizes


def backfill(project, data_dir, apply_changes, mode="hybrid", force=False):
    data = Path(data_dir).resolve() if data_dir else Path(project).resolve() / "data"
    archive = data / "archive" / f"slump-backfill-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}"
    if not (data / "service/matches").is_dir():
        return [], archive
    service = Service(project, data)

    def lock(path):
        return file_lock(path, blocking=False) if apply_changes else nullcontext()

    results = []
    with lock(service.root / "worker.lock"):
        jobs = ordered_jobs(service)
        verdicts, sizes = verdicts_for(service, jobs, mode)
        for job, verdict, size in zip(jobs, verdicts, sizes):
            path = service.job_path(job["id"])
            with lock(service.root / "locks" / f"{job['id']}.lock"):
                current = service.load_job(path) if apply_changes else job
                if (current is None or current.get("parsed") != job["parsed"]
                        or current["status"] in ("queued", "parsing", "analyzing", "blocked")):
                    continue
                if current.get("slump_computed_at") and not force:
                    results.append({"filename": current["filename"], "status": "already_frozen",
                                    "verdict": current.get("slump"), "history_matches": size})
                    continue
                results.append({"filename": current["filename"], "status": "computed",
                                "verdict": verdict, "history_matches": size})
                if apply_changes:
                    backup_once(path, archive / path.name)
                    current.update(slump=verdict, slump_rule_version=SLUMP_VERSION,
                                   slump_computed_at=datetime.now(timezone.utc).isoformat())
                    atomic_json(path, current)
    return results, archive


def main():
    parser = argparse.ArgumentParser(description="给历史比赛补算并冻结「蛆」判定")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--apply", action="store_true", help="写入（默认只预览）")
    parser.add_argument("--mode", choices=("hybrid", "now", "as-of"), default="hybrid",
                        help="hybrid（默认）：前六把用全部数据，第七把起只用更早的比赛；"
                             "now：全部用现在的数据；as-of：全部只用更早的比赛")
    parser.add_argument("--force", action="store_true",
                        help="已冻结的也重算（改过阈值后用，原记录先备份）")
    args = parser.parse_args()
    try:
        results, archive = backfill(Path.cwd(), args.data_dir, args.apply, args.mode, args.force)
    except BlockingIOError:
        parser.error("worker 或比赛正在运行，请先停止 worker 再回填；不要删除锁文件")
    for row in results:
        verdict = row["verdict"] or {}
        detail = f"{verdict.get('name')} S={verdict.get('score')}" if verdict else "无"
        print(f"{row['filename'][:34]:36s} {row['status']:14s} {detail}")
    flagged = [row for row in results if row["verdict"]]
    print(f"\n共 {len(results)} 场，命中 {len(flagged)} 场" + (f"，原文件已备份到 {archive}" if args.apply else "（预览，未写入）"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
