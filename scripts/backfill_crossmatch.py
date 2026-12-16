"""给已经打满十局、但还没有跨场汇总的窗口补生成一次。

自动生成只发生在比赛完成时；这个脚本用于补跑历史窗口（本地运行，不开放手动生成入口）。
失败最多三次、结果未知不重发；已经生成完成的窗口直接跳过。

Usage:
    uv run --locked python scripts/backfill_crossmatch.py            # 只列出待生成的窗口
    uv run --locked python scripts/backfill_crossmatch.py --apply    # 实际生成（会产生 API 费用）
"""

import argparse
from contextlib import nullcontext
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT / "src"), str(PROJECT)]

from cs2_coach import blocks, crossmatch, identities  # noqa: E402
from cs2_coach.ai_runtime import configured  # noqa: E402
from cs2_coach.reporting import MAX_ATTEMPTS, attempt_paths  # noqa: E402
from cs2_coach.service import Service, read  # noqa: E402
from cs2_coach.storage import file_lock  # noqa: E402
from scripts._selected_runs import locked_matches  # noqa: E402


def pending_windows(service):
    aliases = identities.load(service.data)
    targets = set()
    jobs = list(service.jobs())
    for job in jobs:
        for player in job.get("players", []):
            if player.get("status") not in ("absent", "teammate"):
                targets.add(identities.canonical(aliases, player["steamid"]))
    for identity in sorted(targets):
        completed = set()
        for path in (service.data / "reports" / identity / "cross").glob("*/result.json"):
            saved = read(path)
            if saved.get("status") == "complete":
                completed.add(tuple(saved.get("match_ids") or []))
        pairs = blocks.collect_pairs(service, identity, jobs, include_features=False)
        for block, _ in blocks.ready_blocks(pairs):
            if tuple(block["match_ids"]) in completed:
                continue
            window = crossmatch.window_id(identity, block["match_ids"])
            destination = crossmatch.result_path(service.data, identity, window)
            if destination.exists() and read(destination).get("status") == "complete":
                continue
            attempts = len(attempt_paths(destination))
            if attempts >= MAX_ATTEMPTS:
                continue
            yield identity, block, window, attempts


def main(argv=None):
    parser = argparse.ArgumentParser(description="补生成历史十局窗口的跨场汇总")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--apply", action="store_true", help="实际调用 API（默认只列出）")
    parser.add_argument("--steamid", action="append", default=None,
                        help="只处理指定身份（可重复）；默认全部")
    args = parser.parse_args(argv)

    if not args.apply and not (args.data_dir / "service/matches").is_dir():
        print("待生成窗口 0 个")
        print("（预览，未调用 API）")
        return 0
    service = Service(Path.cwd(), args.data_dir)
    selected = set(args.steamid or [])
    try:
        with file_lock(service.root / "worker.lock", blocking=False) if args.apply else nullcontext():
            rows = [item for item in pending_windows(service) if not selected or item[0] in selected]
            print(f"待生成窗口 {len(rows)} 个")
            for identity, block, window, attempts in rows:
                print(f"  {identity} 第 {block['index']} 块（{len(block['match_ids'])} 场，已尝试 {attempts} 次）→ {window}")
            if not args.apply:
                print("（预览，未调用 API）")
                return 0
            if not rows:
                return 0
            config = service.analysis_configuration()
            if not configured(config):
                parser.error("尚未配置当前分析通道，未发送请求")
            for identity, block, window, _ in rows:
                members = tuple(block["match_ids"])
                with locked_matches(service.root, members):
                    generated = service.generate_cross_report(identity, config, only_match_ids={members})
                destination = crossmatch.result_path(service.data, identity, window)
                saved = read(destination) if destination.exists() else {}
                print(f"  {identity} 第 {block['index']} 块 → {saved.get('status', '未生成')}"
                      f"（请求 {saved.get('attempt_count', 0)} 次；本次处理窗口 {generated}）")
    except BlockingIOError:
        parser.error("worker 或比赛正在运行，请在空闲时回填；不要删除锁文件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
