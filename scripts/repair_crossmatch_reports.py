"""重跑旧输入或证据校验不合格的当前十局跨场报告；默认预览，--apply 才调用 AI。

旧窗口目录与原始请求记录保持不变；修正结果落在单独的窗口版本目录。
执行 --apply 前停止 worker；脚本持 worker.lock，并沿用每个跨场窗口的锁及请求日志。
"""

import argparse
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
import sys

PROJECT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT / "src"), str(PROJECT)]

from cs2_coach import blocks, crossmatch
from cs2_coach.ai_runtime import configured
from cs2_coach.reporting import MAX_ATTEMPTS, attempt_paths
from cs2_coach.service import Service, atomic_json, read
from cs2_coach.storage import file_lock
from scripts._selected_runs import locked_matches

REVISION = "crossmatch-input-repair-v5-improved"


def current_and_valid(path, report):
    if report.get("input_version") != crossmatch.INPUT_VERSION:
        return False
    input_path = path.with_name("input.json")
    if not input_path.exists():
        return False
    try:
        crossmatch.validate_report(report.get("report"), read(input_path).get("evidence") or {})
    except (ValueError, TypeError, KeyError, AttributeError):
        return False
    return True


def plan(service):
    root = service.data / "reports"
    for directory in sorted(root.glob("*/cross")):
        identity = directory.parent.name
        previous = {}
        for path in directory.glob("*/result.json"):
            report = read(path)
            if report.get("status") != "complete":
                continue
            members = tuple(report.get("match_ids") or ())
            if not members:
                continue
            key = (report.get("completed_at") or "", str(path))
            if members not in previous or key > previous[members][0]:
                previous[members] = (key, path, report)
        if not previous:
            continue
        pairs = blocks.collect_pairs(service, identity, include_features=False)
        for block, _ in blocks.ready_blocks(pairs, only_match_ids=previous.keys()):
            match_ids = tuple(block["match_ids"])
            latest = previous.get(match_ids)
            if latest is None:
                continue  # 旧的十局成员已变化，不把它当作当前完整十局再分析。
            _, old, old_report = latest
            if current_and_valid(old, old_report):
                continue
            window = crossmatch.window_id(identity, match_ids, prompt_version=REVISION)
            destination = crossmatch.result_path(service.data, identity, window)
            if destination.exists() and read(destination).get("status") == "complete":
                continue  # Each revision keeps its completed output and request history immutable.
            if len(attempt_paths(destination)) >= MAX_ATTEMPTS:
                continue
            yield {"identity": identity, "block_index": block["index"], "match_ids": match_ids,
                   "previous": old, "destination": destination, "window": window}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--apply", action="store_true", help="实际调用 AI，最多按既有规则重试两次")
    args = parser.parse_args(argv)
    if not (args.data_dir / "service/matches").is_dir() and not args.apply:
        print("当前十局块中需要修复的跨场报告：0 份")
        return 0
    service = Service(Path.cwd(), args.data_dir)
    journal = service.data / "archive" / ("crossmatch-repair-" +
              datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")) / "manifest.json"
    try:
        with file_lock(service.root / "worker.lock", blocking=False) if args.apply else nullcontext():
            rows = list(plan(service))
            print(f"当前十局块中需要修复的跨场报告：{len(rows)} 份", flush=True)
            if not args.apply or not rows:
                return 0
            config = service.analysis_configuration()
            if not configured(config):
                parser.error("尚未配置当前分析通道，未发送请求")
            record = {"revision": REVISION, "started_at": datetime.now(timezone.utc).isoformat(),
                      "targets": [{"identity": r["identity"], "block_index": r["block_index"],
                                   "old": str(r["previous"]), "new": str(r["destination"])} for r in rows],
                      "results": []}
            atomic_json(journal, record)
            for index, row in enumerate(rows, 1):
                with locked_matches(service.root, row["match_ids"]):
                    service.generate_cross_report(row["identity"], config, window_revision=REVISION,
                                                  only_match_ids={row["match_ids"]})
                result = read(row["destination"]) if row["destination"].exists() else {}
                record["results"].append({"window": row["window"], "status": result.get("status", "missing"),
                                          "attempt_count": result.get("attempt_count", 0)})
                atomic_json(journal, record)
                print(f"{index}/{len(rows)}：{row['identity']} 第 {row['block_index']} 块，"
                      f"{result.get('status', 'missing')}，请求 {result.get('attempt_count', 0)} 次", flush=True)
    except BlockingIOError:
        parser.error("worker 或比赛正在运行，请在空闲时重跑；不要删除锁文件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
