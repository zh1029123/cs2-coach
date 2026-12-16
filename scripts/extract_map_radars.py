"""从 CS2 的 pak01_*.vpk 里导出地图雷达图与官方坐标表。

雷达图在游戏文件里的位置是 `panorama/images/overheadmaps/<地图>_radar_psd.vtex_c`
（分层地图另有 `<地图>_lower_radar_psd`）；`resource/overviews/de_*.txt` 里有与之配套的
pos_x / pos_y / scale 变换。
本脚本用 ValveResourceFormat 的 Source2Viewer-CLI 读取 VPK：只导出这两类文件，
把雷达图按地图名重命名（de_dust2_v2.png → de_dust2.png）放进 `data/exchange/radars/`，
不碰游戏目录里的其它内容。需要和 pak01_dir.vpk 放在同一目录的 pak01_00N.vpk 分块。

Usage:
    uv run --locked python scripts/extract_map_radars.py --vpk-dir /path/to/game/csgo                 # 只检查、列清单
    uv run --locked --with pillow python scripts/extract_map_radars.py --vpk-dir /path/to/game/csgo --apply
    uv run --locked python scripts/extract_map_radars.py --vpk-dir /path/to/game/csgo --download-cli  # 先下载 Source2Viewer-CLI
"""

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cs2_coach.heatmap import MAP_DATA  # noqa: E402

CLI_RELEASE = "https://github.com/ValveResourceFormat/ValveResourceFormat/releases/download/20.0/cli-linux-x64.zip"
DEFAULT_CLI = Path("data/exchange/tools/vrf/Source2Viewer-CLI")
DEFAULT_OUT = Path("data/exchange/radars")
RADAR_SIZE = 1024
RADAR_FOLDER = "panorama/images/overheadmaps/"
OVERVIEW_FOLDER = "resource/overviews/"
RADAR_SUFFIX = "_radar_psd"


def ensure_cli(path, download):
    if path.exists():
        return path
    if not download:
        raise SystemExit(f"找不到 Source2Viewer-CLI：{path}\n加 --download-cli 可以让脚本自己下载。"
                         f"（{CLI_RELEASE}）")
    target = path.parent
    target.mkdir(parents=True, exist_ok=True)
    archive = target / "vrf-cli.zip"
    print(f"下载 {CLI_RELEASE}")
    with urllib.request.urlopen(CLI_RELEASE, timeout=600) as response, archive.open("wb") as stream:
        shutil.copyfileobj(response, stream)
    with zipfile.ZipFile(archive) as zipped:
        zipped.extractall(target)
    path.chmod(0o755)
    print(f"已解压到 {target}")
    return path


def run_cli(cli, args, timeout=3600):
    result = subprocess.run([str(cli), *args], capture_output=True, text=True, timeout=timeout)
    if result.returncode != 0:
        raise SystemExit(f"Source2Viewer-CLI 失败：{' '.join(args)}\n{result.stdout[-2000:]}\n{result.stderr[-2000:]}")
    return result.stdout


def list_entries(cli, vpk, folder):
    output = run_cli(cli, ["-i", str(vpk), "-l", "-f", folder])
    entries = []
    for line in output.splitlines():
        line = line.strip()
        if folder in line:
            entries.append(line)
    return entries


def parse_overview(path):
    """读 resource/overviews/<map>.txt 里的 material 与坐标变换。"""
    text = path.read_text(encoding="utf-8", errors="replace")
    def value(key, numeric=True):
        match = re.search(rf'"{key}"\s*"([^"]+)"', text)
        if not match:
            return None
        raw = match.group(1)
        if not numeric:
            return raw
        found = re.search(r"[-0-9.]+", raw)
        return found.group(0) if found else raw

    material = value("material", numeric=False)
    if not material:
        return None
    return {"map_name": path.stem, "material": material,
            "pos_x": float(value("pos_x")), "pos_y": float(value("pos_y")), "scale": float(value("scale"))}


def main():
    parser = argparse.ArgumentParser(description="从 pak01 VPK 导出地图雷达图")
    parser.add_argument("--vpk-dir", type=Path, required=True, help="包含 pak01_dir.vpk 的 CS2 游戏目录")
    parser.add_argument("--cli", type=Path, default=DEFAULT_CLI)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--download-cli", action="store_true")
    parser.add_argument("--apply", action="store_true", help="导出文件（默认只列清单）")
    parser.add_argument("--static-dir", type=Path, default=Path("src/cs2_coach/static/maps/radar"),
                        help="转成 webp 的目标目录")
    args = parser.parse_args()

    index = args.vpk_dir / "pak01_dir.vpk"
    chunks = sorted(args.vpk_dir.glob("pak01_[0-9][0-9][0-9].vpk"))
    print(f"VPK 目录：{args.vpk_dir}（分块 {len(chunks)} 个）")
    if not index.exists():
        print(f"还没有 {index.name}：它是 VPK 索引，必须等它上传完才能解析（分块单独存在时读不了）。")
        return 1
    cli = ensure_cli(args.cli, args.download_cli)

    radar_entries = list_entries(cli, index, RADAR_FOLDER)
    txt_entries = list_entries(cli, index, OVERVIEW_FOLDER)
    print(f"{RADAR_FOLDER} 共 {len(radar_entries)} 条，{OVERVIEW_FOLDER} 共 {len(txt_entries)} 条")
    for line in radar_entries:
        print("  " + line)
    if not args.apply:
        print("（预览，未导出；加 --apply 导出到 " + str(args.out_dir) + "）")
        return 0

    args.out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="cs2-overviews-") as temp:
        temp_path = Path(temp)
        print(f"导出 {RADAR_FOLDER} …")
        run_cli(cli, ["-i", str(index), "-o", str(temp_path / "overheadmaps"), "-d", "-f", RADAR_FOLDER])
        print(f"导出 {OVERVIEW_FOLDER} …")
        run_cli(cli, ["-i", str(index), "-o", str(temp_path / "resource"), "-d", "-f", OVERVIEW_FOLDER])

        # 官方 txt → material / 坐标，用来自动把 de_dust2_v2.png 改名成 de_dust2.png
        tables = {}
        for txt in (temp_path / "resource").rglob("*.txt"):
            parsed = parse_overview(txt)
            if parsed:
                tables[parsed["material"].split("/")[-1]] = parsed
        if not tables:
            print("警告：没读到 resource/overviews/*.txt，退化为按文件名直接改名。")

        images = {}
        for image in (temp_path / "overheadmaps").rglob("*"):
            if image.suffix.lower() in (".png", ".tga", ".jpg", ".webp"):
                images[image.stem] = image
        # Materials select the current texture for each map. Keep layers as separate images.
        names_by_texture = {key.removesuffix("_radar"): table["map_name"] for key, table in tables.items()}
        candidates = {}
        for stem, source in sorted(images.items()):
            if stem.endswith(RADAR_SUFFIX):
                texture = stem.removesuffix(RADAR_SUFFIX)
            elif stem.endswith("_radar_tga"):
                texture = stem.removesuffix("_radar_tga")
            else:
                continue
            if texture.startswith("workshop_preview"):
                continue
            base = texture.removesuffix("_lower")
            canonical = names_by_texture.get(texture)
            if canonical is None and base != texture and base in names_by_texture:
                canonical = names_by_texture[base] + "_lower"
            name = canonical or texture
            priority = (canonical is not None, stem.endswith(RADAR_SUFFIX))
            if name not in candidates or priority > candidates[name][0]:
                candidates[name] = (priority, stem, source)

        exported = []
        for name, (_, stem, source) in sorted(candidates.items()):
            target = args.out_dir / f"{name}.png"
            shutil.copy2(source, target)
            exported.append((name, stem, target.stat().st_size))
        wanted = ("de_nuke", "de_dust2", "de_inferno", "de_mirage", "de_ancient",
                  "de_anubis", "de_overpass", "de_train", "de_vertigo")
        have = {row[0].removesuffix("_lower") for row in exported}
        missing = [name for name in wanted if name not in have]

        coordinates = {table["map_name"]: {"pos_x": table["pos_x"], "pos_y": table["pos_y"],
                                           "scale": table["scale"], "material": table["material"]}
                       for table in tables.values()}
        (args.out_dir / "overview_transforms.json").write_text(
            json.dumps(coordinates, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")

    print(f"导出 {len(exported)} 张雷达图到 {args.out_dir}：")
    for map_name, material_key, size in exported:
        known = "已知坐标" if map_name.removesuffix("_lower") in MAP_DATA else "坐标待补"
        print(f"  {map_name:14} ← {material_key:28} {size/1024:.0f} KB  ({known})")
    if missing:
        print("没找到对应图片：" + "、".join(sorted(set(missing))))
    print(f"坐标表写在 {args.out_dir / 'overview_transforms.json'}")
    convert(args.out_dir, args.static_dir)
    return 0


def convert(png_dir, static_dir):
    """把导出的 PNG 转成带透明的 webp，并按地图实际范围算出裁切框。

    雷达画布是 1024×1024，但地图本体只占中间一块；裁切框交给前端当 SVG viewBox，
    这样默认 1× 就能看清地图，点位坐标不用改（仍然按整张画布归一化）。
    """
    try:
        from PIL import Image
    except ImportError:
        print("提示：没装 pillow，跳过 webp 转换（uv run --locked --with pillow 再跑一次）。")
        return
    static_dir.mkdir(parents=True, exist_ok=True)
    crops, count = {}, 0
    for png in sorted(png_dir.glob("*.png")):
        if png.stem.startswith("workshop_preview"):
            continue
        image = Image.open(png).convert("RGBA")
        if image.size != (RADAR_SIZE, RADAR_SIZE):
            image = image.resize((RADAR_SIZE, RADAR_SIZE), Image.LANCZOS)
        if png.stem.endswith("_lower"):        # 下层贴图本来是给叠加用的，单独看太淡
            red, green, blue, alpha = image.split()
            image = Image.merge("RGBA", (red, green, blue, alpha.point(lambda v: min(255, int(v * 1.9)))))
        # 原始贴图有极淡的压缩噪点与下层虚影，按 alpha≥128 取边界，否则会算成整张画布；
        # 下层图本身的实心部分很少，直接沿用同一张地图的主图裁切框，避免把左半边裁掉。
        key = png.stem
        base_key = key[: -len("_lower")] if key.endswith("_lower") else key
        if key.endswith("_lower") and base_key in crops:
            crops[key] = list(crops[base_key])
            box = None
        else:
            box = image.getchannel("A").point(lambda v: 255 if v >= 128 else 0).getbbox()
        if box:
            pad = 0.02 * max(box[2] - box[0], box[3] - box[1])
            x0 = max(0, (box[0] - pad) / RADAR_SIZE)
            y0 = max(0, (box[1] - pad) / RADAR_SIZE)
            x1 = min(1, (box[2] + pad) / RADAR_SIZE)
            y1 = min(1, (box[3] + pad) / RADAR_SIZE)
            crops[key] = [round(x0, 4), round(y0, 4), round(x1, 4), round(y1, 4)]
        image.save(static_dir / f"{png.stem}.webp", "WEBP", quality=90, method=6)
        count += 1
    (static_dir / "crops.json").write_text(json.dumps(crops, indent=1, sort_keys=True), encoding="utf-8")
    print(f"已转 {count} 张 webp 到 {static_dir}，裁切框写在 crops.json（默认 1× 就不会有大片留白）")


if __name__ == "__main__":
    raise SystemExit(main())
