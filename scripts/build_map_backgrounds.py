"""生成地图热点卡片用的地形底图（用本机已解析比赛里本队玩家的走位覆盖绘制）。

我们拿不到可再分发的官方雷达纹理，所以底图由本地数据生成：按官方 overview 的 pos_x/pos_y/scale
把每场正式回合里本队玩家的位置换算到 1024×1024 雷达画布，累积成密度图后做模糊与阈值，
输出成浅色地形轮廓。每张图都是本地比赛的覆盖结果，不含对手位置，也不是官方雷达图。

Usage:
    uv run --locked python scripts/build_map_backgrounds.py            # 只报告
    uv run --locked --with pillow python scripts/build_map_backgrounds.py --apply
"""

import argparse
from collections import Counter
from importlib.util import find_spec
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT / "src"), str(PROJECT)]

from cs2_coach.heatmap import MAP_DATA, RADAR_SIZE, radar_xy  # noqa: E402
from cs2_coach.parser import Decoder  # noqa: E402
from cs2_coach.service import read  # noqa: E402
from scripts._selected_runs import selected_run, verified_demo  # noqa: E402

SAMPLE_STEP_TICKS = 32          # 0.5 秒一个采样点
FILL = (231, 238, 245)          # 走过但不多的地方（浅填充）
CORE = (205, 219, 232)          # 反复经过的主干区域
EDGE = (166, 189, 209)          # 轮廓
CORE_COUNT = 4                  # 一个像素被采样到多少次算主干


def collect(data_dir, decoders=None):
    density = {}
    stats = Counter()
    data_dir = Path(data_dir).resolve()
    for job in sorted((data_dir / "service/matches").glob("*.json")):
        selected = selected_run(data_dir, job)
        if selected is None:
            continue
        run, manifest = selected
        match = read(run / "match.json") or {}
        map_name = match.get("map_name")
        if map_name not in MAP_DATA:
            stats[f"skip:{map_name or 'unknown'}"] += 1
            continue
        players = read(run / "players.json")
        ids = {row["steamid"] for row in players if row.get("status") == "present"}
        ticks = {tick for row in match.get("rounds", [])
                 for tick in range(row["freeze_end_tick"], row["end_tick"], SAMPLE_STEP_TICKS)}
        demo, _ = verified_demo(run, manifest)
        if not ids or not ticks or demo is None:
            stats[f"skip:{map_name}"] += 1
            continue
        decoder = decoders.get(demo) if decoders is not None else None
        if decoder is None:
            decoder = Decoder(demo)
            if decoders is not None:
                decoders[demo] = decoder
        rows = decoder.positions({steamid: ticks for steamid in ids})
        grid = density.setdefault(map_name, Counter())
        for row in rows:
            if row.get("steamid") not in ids or row.get("tick") not in ticks:
                continue
            xy = radar_xy(map_name, row.get("X"), row.get("Y"))
            if xy is None:
                continue
            pixel = tuple(min(RADAR_SIZE - 1, int(value * RADAR_SIZE)) for value in xy)
            grid[pixel] += 1
        stats[f"match:{map_name}"] += 1
    return density, stats


def render(grid, path):
    """按采样密度画地形轮廓：不模糊，直接按覆盖与主干两档上色，再描一圈边。"""
    from PIL import Image, ImageFilter

    walk = Image.new("L", (RADAR_SIZE, RADAR_SIZE), 0)
    core = Image.new("L", (RADAR_SIZE, RADAR_SIZE), 0)
    walk_px, core_px = walk.load(), core.load()
    for (x, y), count in grid.items():
        for dx in (0, 1):
            for dy in (0, 1):
                if x + dx < RADAR_SIZE and y + dy < RADAR_SIZE:
                    walk_px[x + dx, y + dy] = 255
                    if count >= CORE_COUNT:
                        core_px[x + dx, y + dy] = 255
    # 先膨胀再腐蚀（形态学闭运算）：把室内采样稀疏造成的空洞补上，同时保持地图外轮廓。
    walk = walk.filter(ImageFilter.MaxFilter(9)).filter(ImageFilter.MinFilter(7))
    core = core.filter(ImageFilter.MaxFilter(7)).filter(ImageFilter.MinFilter(5))
    walk = drop_small_blobs(walk, min_pixels=400)
    image = Image.new("RGBA", (RADAR_SIZE, RADAR_SIZE), (0, 0, 0, 0))
    out = image.load()
    w, c = walk.load(), core.load()
    for y in range(RADAR_SIZE):
        for x in range(RADAR_SIZE):
            if not w[x, y]:
                continue
            border = any(not w[x + dx, y + dy]
                         for dx in (-1, 0, 1) for dy in (-1, 0, 1)
                         if 0 <= x + dx < RADAR_SIZE and 0 <= y + dy < RADAR_SIZE)
            if border:
                out[x, y] = (*EDGE, 255)
            elif c[x, y]:
                out[x, y] = (*CORE, 255)
            else:
                out[x, y] = (*FILL, 255)
    image.save(path, "WEBP", quality=90, method=6)


def drop_small_blobs(mask, min_pixels=400):
    """去掉离群采样造成的碎块，只留真正连通的地形区域。"""
    pixels = mask.load()
    seen = bytearray(RADAR_SIZE * RADAR_SIZE)
    for y in range(RADAR_SIZE):
        for x in range(RADAR_SIZE):
            if seen[y * RADAR_SIZE + x] or not pixels[x, y]:
                continue
            stack, component = [(x, y)], []
            seen[y * RADAR_SIZE + x] = 1
            while stack:
                cx, cy = stack.pop()
                component.append((cx, cy))
                for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    nx, ny = cx + dx, cy + dy
                    if 0 <= nx < RADAR_SIZE and 0 <= ny < RADAR_SIZE and not seen[ny * RADAR_SIZE + nx] and pixels[nx, ny]:
                        seen[ny * RADAR_SIZE + nx] = 1
                        stack.append((nx, ny))
            if len(component) < min_pixels:
                for cx, cy in component:
                    pixels[cx, cy] = 0
    return mask


def main():
    parser = argparse.ArgumentParser(description="生成本地地形底图")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--out-dir", type=Path, default=Path("src/cs2_coach/static/maps/heat"))
    parser.add_argument("--apply", action="store_true", help="写出 webp（默认只报告）")
    args = parser.parse_args()
    if args.apply and find_spec("PIL") is None:
        parser.error("写出 WebP 需要 Pillow，请在 uv run --locked 命令中添加 --with pillow")
    density, stats = collect(args.data_dir)
    print("覆盖统计：" + ", ".join(f"{k}={v}" for k, v in sorted(stats.items())))
    for map_name, grid in sorted(density.items()):
        print(f"  {map_name}: {sum(grid.values())} 个采样点，覆盖 {len(grid)} 格")
    if not args.apply:
        print("（预览，未写出）")
        return 0
    args.out_dir.mkdir(parents=True, exist_ok=True)
    for map_name, grid in density.items():
        render(grid, args.out_dir / f"{map_name}.webp")
    print("已写出 " + str(args.out_dir))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
