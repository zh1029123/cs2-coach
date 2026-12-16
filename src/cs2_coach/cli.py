"""Command line entry point for local parsing only."""

import argparse
import json
from pathlib import Path
import signal
import socket
import sys
import threading
import zipfile

from .inputs import ValidationError
from .pipeline import run


def dual_stack_sockets(port):
    """Bind IPv4 and IPv6 on the same port.

    uvicorn/anyio marks an IPv6 listener as v6only, so ``--host ::`` alone would drop
    IPv4 (and with it the frp mapping). Two explicit sockets keep both families working.
    """
    ipv4 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    ipv4.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    ipv4.bind(("0.0.0.0", port))
    ipv4.set_inheritable(True)
    ipv4.listen(2048)
    bound = ipv4.getsockname()[1]
    ipv6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    ipv6.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    ipv6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
    ipv6.bind(("::", bound))
    ipv6.set_inheritable(True)
    ipv6.listen(2048)
    return [ipv4, ipv6]


def main(argv=None):
    parser = argparse.ArgumentParser(description="CS2 Demo 本地解析与五人统计校验")
    commands = parser.add_subparsers(dest="command", required=True)
    parse = commands.add_parser("parse", help="解析 .dem 或单 Demo ZIP")
    parse.add_argument("source", type=Path)
    parse.add_argument("--steamid-csv", type=Path, help="首次建名单的目标 SteamID CSV")
    parse.add_argument("--reference-csv", type=Path, help="同场完美战绩 CSV，可选")
    parse.add_argument("--data-dir", type=Path, default=Path("data"))
    serve = commands.add_parser("serve", help="启动局域网页面并自动处理上传的 Demo")
    serve.add_argument("--host", default="0.0.0.0", help="监听地址；填 :: 表示同时监听 IPv4 与 IPv6")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--data-dir", type=Path, default=Path("data"))
    serve.add_argument("--no-worker", action="store_true", help="只查看已有结果，不进行解析或 AI 调用")
    worker = commands.add_parser("worker", help="后台解析与分析（不监听端口，供 systemd 使用）")
    worker.add_argument("--data-dir", type=Path, default=Path("data"))
    pull = commands.add_parser("pull", help="从云端中转拉取已上传的 Demo 并清理云端副本")
    pull.add_argument("--data-dir", type=Path, default=Path("data"))
    pull.add_argument("--once", action="store_true", help="只跑一轮，用于排查和测试")
    pull.add_argument("--interval", type=float, default=None, help="轮询间隔秒数，默认 20")
    analyze = commands.add_parser("analyze", help="显式试跑指定分析方式，后台通道由正式配置决定")
    analyze.add_argument("--provider", choices=("openai", "codex", "deepseek"), required=True)
    selection = analyze.add_mutually_exclusive_group(required=True)
    selection.add_argument("--match", dest="match_ids", action="append", help="完整比赛 ID，可重复指定")
    selection.add_argument("--match-file", type=Path, help="固定比赛清单，每行一个完整 ID；与 --match 互斥")
    analyze.add_argument("--run-id", required=True, help="独立试跑编号；重用同一编号可恢复且不会重复成功请求")
    analyze.add_argument("--player", dest="players", action="append",
                         help="只试跑这些 SteamID（可重复指定）；默认本场全部名单玩家")
    analyze.add_argument("--concurrency", type=int, default=1,
                         help="试跑并发度 1~8，默认 1；后台与试跑共享请求总上限")
    analyze.add_argument("--retry-unknown", action="store_true",
                         help="显式授权本Codex批次重试未知结果，可能重复消耗额度；每份含历史最多3次，授权随批次保存")
    analyze.add_argument("--publish", action="store_true", help="全部报告成功后切换这些比赛的展示")
    analyze.add_argument("--data-dir", type=Path, default=Path("data"))
    restore = commands.add_parser("restore-analysis", help="恢复试跑前的报告展示，保留全部新旧报告")
    restore.add_argument("--run-id", required=True)
    restore.add_argument("--data-dir", type=Path, default=Path("data"))
    args = parser.parse_args(argv)
    if args.command in ("analyze", "restore-analysis"):
        from .experiments import run_experiment, restore_experiment
        try:
            if args.command == "restore-analysis":
                result = restore_experiment(Path.cwd(), args.data_dir, args.run_id)
            else:
                match_ids = args.match_ids if args.match_ids is not None else [line.strip() for line in
                    args.match_file.read_text(encoding="utf-8").splitlines() if line.strip()]
                result = run_experiment(Path.cwd(), args.data_dir, match_ids, args.provider,
                                        args.run_id, args.publish, steamids=args.players,
                                        progress=lambda text: print(text, flush=True),
                                        concurrency=args.concurrency, retry_unknown=args.retry_unknown)
        except (ValueError, OSError, RuntimeError) as exc:
            print(f"分析操作未完成：{exc}", file=sys.stderr)
            return 1
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        return 0 if result["status"] in ("ready", "published", "restored") else 2
    if args.command == "worker":
        from .service import Service
        service = Service(Path.cwd(), args.data_dir)
        service.acquire()
        stop = threading.Event()
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
        signal.signal(signal.SIGINT, lambda *_: stop.set())
        try:
            service.loop(stop)
        finally:
            service.release()
        return 0
    if args.command == "pull":
        from .inbox import main as pull_main
        return pull_main(Path.cwd(), args.data_dir, once=args.once, interval=args.interval)
    if args.command == "serve":
        import uvicorn
        from .web import create_app
        app = create_app(Path.cwd(), args.data_dir, worker=not args.no_worker)
        if args.host == "::":
            server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=args.port, access_log=False,
                                                   proxy_headers=False))
            server.run(sockets=dual_stack_sockets(args.port))
        else:
            uvicorn.run(app, host=args.host, port=args.port, access_log=False, proxy_headers=False)
        return 0
    try:
        result = run(args.source, args.steamid_csv, args.reference_csv, args.data_dir)
    except (ValidationError, OSError, zipfile.BadZipFile, json.JSONDecodeError) as exc:
        print(f"解析未完成：{exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    return 2 if result["validation_status"] == "differences" else 0


if __name__ == "__main__":
    raise SystemExit(main())
