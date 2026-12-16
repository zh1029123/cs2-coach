"""补写（或重建）十局块的冻结记录。

只读取已保存的比赛记录、个人统计与特征，不重新解析 Demo、不调用 AI。
不传参数时只补写还没落盘的完整块；--force 会按当前数据重写全部块记录。

Usage:
    uv run --locked python scripts/backfill_blocks.py
    uv run --locked python scripts/backfill_blocks.py --force
"""

import argparse
from datetime import datetime, timezone
from pathlib import Path
import re
import sys
import shutil

PROJECT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT / "src"), str(PROJECT)]

from cs2_coach import blocks, identities  # noqa: E402
from cs2_coach.inputs import read_roster  # noqa: E402
from cs2_coach.service import Service  # noqa: E402
from cs2_coach.storage import file_lock  # noqa: E402
from scripts._selected_runs import locked_matches  # noqa: E402


def tracked_identities(service, jobs):
    """所有出现过的名单内身份：比赛记录里的在册玩家 + 当前名单 CSV。"""
    aliases = identities.load(service.data)
    targets = set()
    for job in jobs:
        for player in job.get("players", []):
            if player["status"] not in ("absent", "teammate"):
                targets.add(identities.canonical(aliases, player["steamid"]))
    roster = service.data / "reference" / "steamid.csv"
    if roster.exists():
        targets.update(identities.canonical(aliases, sid) for sid in read_roster(roster))
    return aliases, targets


def main(argv=None):
    parser = argparse.ArgumentParser(description="补写十局块的冻结记录")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--force", action="store_true", help="按当前数据重写全部块记录")
    args = parser.parse_args(argv)

    service = Service(Path.cwd(), args.data_dir)
    try:
        match_ids = (path.stem for path in (service.root / "matches").glob("*.json")
                     if re.fullmatch(r"[0-9a-f]{64}", path.stem))
        with file_lock(service.root / "worker.lock", blocking=False), locked_matches(service.root, match_ids) as locked_ids:
            jobs = [job for job in service.jobs() if job["id"] in locked_ids]
            aliases, targets = tracked_identities(service, jobs)
            names = identities.names_by_identity([service.with_identities(row, aliases)
                                                  for row in service.public_jobs(jobs, include_reports=False)], aliases)
            now = datetime.now(timezone.utc)
            archive = service.data / "archive" / ("blocks-" + now.strftime("%Y%m%dT%H%M%S%fZ"))
            created = 0
            for identity in sorted(targets):
                pairs = blocks.local_block_pairs(service, identity, jobs)
                complete = [block for block, _ in blocks.ready_blocks(pairs)]
                progress = len(pairs) % blocks.BLOCK_SIZE
                if args.force and complete:
                    directory = blocks.snapshot_dir(service, identity)
                    if directory.exists():
                        shutil.copytree(directory, archive / identity)
                written = blocks.freeze(service, identity, complete, now.isoformat(), force=args.force) if complete else []
                created += len(written)
                name = names.get(identity, identity)
                print(f"{identity} {name}: {len(pairs)} 场，完整块 {len(complete)}，进行中 {progress}/10，新写 {written}")
            print(f"\n完成 {created} 个块记录（检查 {len(targets)} 个身份）")
    except BlockingIOError:
        parser.error("worker 或比赛正在运行，请在空闲时回填；不要删除锁文件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
