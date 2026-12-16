"""Local inputs; preserve identifiers and never replace original files."""

import csv
import hashlib
import io
import json
import math
import os
from pathlib import Path, PurePosixPath
import shutil
import tempfile
import zipfile

from .storage import durable_mkdir, sync_directory

class ValidationError(ValueError):
    """An input cannot safely support the requested analysis."""


class ExtractionConflict(ValidationError):
    """An existing local extraction differs from a verified ZIP member."""


def sha256(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write_json(path, value):
    with Path(path).open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")


def read_csv(path, required, raw=None):
    if raw is None:
        raw = Path(path).read_bytes()
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ValidationError(f"CSV 编码无法识别：{path}")
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames or not required <= set(reader.fieldnames):
        raise ValidationError(f"CSV 缺少列 {sorted(required)}：{path}")
    if len(reader.fieldnames) != len(set(reader.fieldnames)):
        raise ValidationError("CSV 存在重复列名")
    rows = list(reader)
    if any(None in row or any(v is None for v in row.values()) for row in rows):
        raise ValidationError("CSV 行的列数不一致")
    return rows


def steamid(value):
    text = str(value).strip()
    if not text.isascii() or not text.isdecimal() or len(text) != 17:
        raise ValidationError(f"SteamID64 必须是完整的 17 位十进制文本：{text!r}")
    number = int(text)
    if number >> 56 != 1 or (number >> 52) & 15 != 1 or (number >> 32) & 0xFFFFF != 1:
        raise ValidationError(f"不支持的 SteamID64：{text}")
    return text


def read_roster(path, *, raw=None):
    """分析名单：`steamid` 列可写 1~N 个账号，每场比赛只提取出现在其中的那些。"""
    rows = read_csv(path, {"steamid"}, raw)
    if not rows:
        raise ValidationError("名单 CSV 至少需要一行 SteamID")
    ids = [steamid(row["steamid"]) for row in rows]
    if len(set(ids)) != len(ids):
        raise ValidationError("名单 CSV 中存在重复的 SteamID")
    return ids


def effective_roster(data_dir, seed_csv=None):
    path = Path(seed_csv) if seed_csv else Path(data_dir) / "reference" / "steamid.csv"
    if seed_csv or path.is_file():
        return read_roster(path)
    saved = Path(data_dir) / "roster.json"
    if saved.is_file():
        roster = json.loads(saved.read_text(encoding="utf-8"))
        return [steamid(sid) for sid in (roster.get("known_steamids") or [roster["seed_steamid"]])]
    raise ValidationError("需要提供分析名单 SteamID CSV，以识别本场要提取的玩家")


def roster_csv(path, members):
    # Preserve additional CSV columns supplied by existing installations.
    previous = read_csv(path, {'steamid'}) if path.exists() else []
    rows = {steamid(row['steamid']): row for row in previous}
    if previous and list(rows) == members:
        return None
    stream = io.StringIO()
    writer = csv.DictWriter(stream, fieldnames=list(previous[0]) if previous else ['steamid'], lineterminator='\n')
    writer.writeheader()
    for sid in members:
        writer.writerow(rows.get(sid, {'steamid': sid}))
    return stream.getvalue()


def append_roster(path, sid):
    """把 SteamID 追加进名单 CSV；已在名单里则不改动。返回是否新增。"""
    path = Path(path)
    from .storage import file_lock, atomic_text
    with file_lock(path.with_suffix('.lock')):
        existing = read_roster(path) if path.exists() else []
        sid = steamid(sid)
        if sid in existing:
            return False
        atomic_text(path, roster_csv(path, [*existing, sid]))
        return True



def read_reference(path, *, raw=None):
    rows = read_csv(path, {"name", "rating", "k", "d", "a", "adr"}, raw)
    seen = set()
    for row in rows:
        row["name"] = row["name"].strip()
        if not row["name"] or row["name"] in seen:
            raise ValidationError("参考战绩昵称为空或重复，无法唯一匹配")
        seen.add(row["name"])
        if "steamid" in row:
            row["steamid"] = steamid(row["steamid"])
        for key in ("k", "d", "a", "adr", "rating"):
            try:
                number = float(row[key])
            except ValueError as exc:
                raise ValidationError(f"{row['name']} 的 {key} 不是数字") from exc
            if not math.isfinite(number) or number < 0:
                raise ValidationError(f"{row['name']} 的 {key} 无效")
            if key in ("k", "d", "a") and not number.is_integer():
                raise ValidationError("K/D/A 必须是非负整数")
            row[key] = int(number) if key in ("k", "d", "a") else number
    if not rows:
        raise ValidationError("参考战绩为空")
    return rows


def prepare_demo(source, data_dir):
    source = Path(source).resolve()
    source_hash = sha256(source)
    demo = source
    if source.suffix.lower() == ".zip":
        with zipfile.ZipFile(source) as archive:
            entries = archive.infolist()
            for entry in entries:
                path = PurePosixPath(entry.filename.replace("\\", "/"))
                if path.is_absolute() or ".." in path.parts or ":" in entry.filename:
                    raise ValidationError("ZIP 含不安全路径")
                if (entry.external_attr >> 16) & 0o170000 == 0o120000:
                    raise ValidationError("ZIP 不允许符号链接")
            candidates = [e for e in entries if not e.is_dir() and e.filename.lower().endswith(".dem")]
            if len(candidates) != 1:
                raise ValidationError("ZIP 必须包含且只包含一份 .dem")
            entry = candidates[0]
            if entry.flag_bits & 1 or entry.file_size > 4 * 1024**3:
                raise ValidationError("Demo 已加密或超过当前 4 GiB 解压上限")
            folder = Path(data_dir) / "demos" / "extracted" / source_hash
            durable_mkdir(folder)
            demo = folder / PurePosixPath(entry.filename.replace("\\", "/")).name
            # Read through ZipExtFile to validate CRC; publish only after a full read.
            with tempfile.NamedTemporaryFile(dir=folder, suffix=".partial") as temporary:
                with archive.open(entry) as incoming:
                    shutil.copyfileobj(incoming, temporary)
                temporary.flush()
                os.fsync(temporary.fileno())
                if demo.exists():
                    if sha256(demo) != sha256(temporary.name):
                        raise ExtractionConflict("已有解压文件与 ZIP 不一致，拒绝覆盖")
                else:
                    os.link(temporary.name, demo)
                sync_directory(folder)
    elif source.suffix.lower() != ".dem":
        raise ValidationError("输入必须是 .dem 或 .zip")
    with demo.open("rb") as stream:
        if stream.read(8) != b"PBDEMS2\0":
            raise ValidationError("文件不是支持的 CS2 Demo")
    return demo.resolve(), {"path": str(source), "sha256": source_hash, "demo_sha256": sha256(demo)}
