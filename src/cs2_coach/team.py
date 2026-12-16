"""Instance branding and local roster editor. No match or report writes."""

import base64
import binascii
import hashlib
import io
import json
from pathlib import Path

from . import identities
from .inputs import ValidationError, effective_roster, roster_csv, steamid
from .storage import atomic_bytes, atomic_text, backup_once, file_lock

DEFAULTS = {'name': '我的战队', 'caption': '战队比赛记录', 'accent': 'blue',
            'slump_label': '失常', 'logo_fit': 'contain'}
ACCENTS = ('blue', 'jade', 'violet', 'amber')
MAX_LOGO = 1024 * 1024
MAX_REQUEST = 2 * 1024 * 1024


class Changed(ValueError):
    """Another editor, a merge or the existing add-player action won the race."""


def _text(value, label, limit, *, required=False):
    if (not isinstance(value, str) or len(value.strip()) > limit
            or not value.strip().isprintable() or (required and not value.strip())):
        raise ValidationError(f'{label}请填写{"1" if required else "0"} 至 {limit} 个可见字符')
    return value.strip()


def _fields(source):
    if source.get('accent') not in ACCENTS or source.get('logo_fit') not in ('contain', 'cover'):
        raise ValidationError('请选择可用的主题色和队标显示方式')
    return {'name': _text(source.get('name'), '队名', 32, required=True),
            'caption': _text(source.get('caption'), '页头说明', 16),
            'slump_label': _text(source.get('slump_label'), '失常标记', 4, required=True),
            'accent': source['accent'], 'logo_fit': source['logo_fit']}


def _config(path):
    try:
        obj = json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}
    if not isinstance(obj, dict):
        raise ValidationError('请检查本机配置文件的格式')
    return obj


def branding(data):
    obj = {**DEFAULTS, **_config(Path(data) / 'reference' / 'team.json')}
    return {**_fields(obj), 'logo': obj.get('logo') or ''}


def logo_url(brand):
    if not brand['logo']:
        return ''
    rev = hashlib.sha256(brand['logo'].encode()).hexdigest()[:16]
    return f'/team-logo.png?v={rev}'


def _logo(encoded):
    """Only publish decoded pixels. Drop metadata, profiles and additional frames."""
    from PIL import Image, ImageOps
    if not isinstance(encoded, str) or len(encoded) > (MAX_LOGO + 2) // 3 * 4:
        raise ValidationError('队标大小请控制在 1 MB 以内')
    try:
        raw = base64.b64decode(encoded, validate=True)
        if len(raw) > MAX_LOGO:
            raise ValidationError('队标大小请控制在 1 MB 以内')
        with Image.open(io.BytesIO(raw), formats=['PNG', 'JPEG', 'WEBP']) as im:
            if max(im.size) > 4096 or im.width * im.height > 8_000_000 or getattr(im, 'is_animated', False):
                raise ValidationError('请使用静态队标，最长边不超过 4096 像素，总计不超过 800 万像素')
            im.thumbnail((640, 320))
            pixels = ImageOps.exif_transpose(im).convert('RGBA')
            pixels.info.clear()
            buf = io.BytesIO()
            pixels.save(buf, format='PNG')
    except ValidationError:
        raise
    except (Image.DecompressionBombError, OSError, SyntaxError, ValueError, binascii.Error) as exc:
        raise ValidationError('请选择完整的 PNG、JPEG 或 WebP 队标') from exc
    return base64.b64encode(buf.getvalue()).decode('ascii')


def roster_ready(data):
    folder = Path(data)
    if not (folder / 'reference' / 'steamid.csv').exists() and not (folder / 'roster.json').exists():
        return False
    try:
        return bool(effective_roster(folder))
    except (ValueError, KeyError, TypeError, OSError):
        return False


def _state(data):
    ref = data / 'reference'
    roster, ids, brand = ref / 'steamid.csv', ref / 'identities.json', ref / 'team.json'
    legacy = data / 'roster.json'
    paths = (brand, ids, roster if roster.is_file() else legacy)
    digest = hashlib.sha256()
    for path in paths:
        digest.update(path.name.encode())
        if path.is_file():
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    members = effective_roster(data) if roster.exists() or legacy.exists() else []
    config = _config(ids)
    if any(not isinstance(config.get(k, {}), dict) for k in ('aliases', 'display_names')):
        raise ValidationError('身份配置格式无效')
    aliases = identities.load(data)
    names = identities.display_names(data)
    public = branding(data)
    return {'revision': digest.hexdigest(), 'logo_url': logo_url(public),
            **{k: public[k] for k in DEFAULTS},
            'members': [{'steamid': sid, 'display_name': names.get(main, ''), 'identity': main}
                        for sid in members for main in (identities.canonical(aliases, sid),)]}


def _replace(data, files, revision):
    originals = {}
    for path in files:
        if path.exists():
            dest = data / 'archive' / 'team' / revision / path.name
            backup_once(path, dest)
            originals[path] = dest
    written = []
    try:
        for path, text in files.items():
            # A directory fsync may fail after the replacement is already visible.
            written.append(path)
            atomic_text(path, text)
    except OSError:
        for path in reversed(written):
            if path in originals:
                # Restore original encodings as well as optional columns.
                atomic_bytes(path, originals[path].read_bytes())
            else:
                path.unlink(missing_ok=True)
        raise


def settings(data, changes=None):
    """Share locks with roster addition and identity merge. Detect stale editor tabs."""
    data = Path(data)
    ref = data / 'reference'
    roster = ref / 'steamid.csv'
    with file_lock(roster.with_suffix('.lock')), file_lock(data / 'service' / 'identities.lock'):
        state = _state(data)
        if changes is None:
            return state
        if not isinstance(changes, dict) or changes.keys() - (DEFAULTS.keys() | {'revision', 'logo', 'members'}):
            raise ValidationError('设置格式无效')
        if state['revision'] != changes.get('revision'):
            raise Changed('名单或战队设置已更新，请重新载入后再保存')
        brand = {**_config(ref / 'team.json'), **_fields(changes)}
        if 'logo' in changes:
            if changes['logo'] is None:
                brand.pop('logo', None)
            else:
                brand['logo'] = _logo(changes['logo'])
        rows = changes.get('members')
        if not isinstance(rows, list) or not rows:
            raise ValidationError('请至少保留一个 SteamID64，用它识别本队')
        aliases = identities.load(data)
        members, names = {}, {}
        for index, row in enumerate(rows, 1):
            if (not isinstance(row, dict) or not isinstance(row.get('steamid'), str)
                    or row.keys() - {'steamid', 'display_name'}):
                raise ValidationError(f'第 {index} 行请填写 SteamID64 文本和昵称')
            try:
                sid = steamid(row['steamid'])
            except ValidationError as exc:
                raise ValidationError(f'第 {index} 行需要有效的 17 位 SteamID64') from exc
            if sid in members:
                raise ValidationError(f'第 {index} 行与第 {members[sid]} 行的账号重复')
            members[sid] = index
            main = identities.canonical(aliases, sid)
            name = _text(row.get('display_name', ''), f'第 {index} 行昵称', 48)
            if main in names and names[main] != name:
                raise ValidationError(f'第 {index} 行已合并到其他账号，请使用同一个昵称')
            names[main] = name

        id_file = ref / 'identities.json'
        config = _config(id_file)
        original = dict(config.get('display_names', {}))
        updated = dict(original)
        for main, name in names.items():
            if name:
                updated[main] = name
            else:
                updated.pop(main, None)
        files = {}
        if updated != original:
            files[id_file] = json.dumps({**config, 'display_names': updated}, ensure_ascii=False, indent=2)
        if brand != _config(ref / 'team.json'):
            files[ref / 'team.json'] = json.dumps(brand, ensure_ascii=False, indent=2)
        roster_text = roster_csv(roster, list(members))
        if roster_text is not None:
            files[roster] = roster_text
        _replace(data, files, state['revision'])
        return _state(data)
