"""Public Steam profile cosmetics for tracked players: avatar, avatar frame, mini-profile nameplate.

Only the Steam IDs that already appear in local matches are fetched, upstream HTML is
parsed defensively and every asset must come from an allowlisted Steam host with a known
image/video type. Nothing here touches login, private data or the AI pipeline.
"""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from dotenv import dotenv_values
import httpx

USER_AGENT = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/122 Safari/537.36'
ASSET_HOSTS = {'shared.fastly.steamstatic.com', 'community.fastly.steamstatic.com',
               'avatars.fastly.steamstatic.com', 'avatars.steamstatic.com', 'steamcdn-a.akamaihd.net'}
# 头像可能挂在 avatars.* CDN 的根路径上（例如 `/593fbe..._full.jpg`），不受 /community_assets/ 限制。
AVATAR_HOSTS = {'avatars.fastly.steamstatic.com', 'avatars.steamstatic.com', 'steamcdn-a.akamaihd.net'}
IMAGE_TYPES = {'png': 'image/png', 'jpg': 'image/jpeg', 'jpeg': 'image/jpeg', 'gif': 'image/gif', 'webp': 'image/webp'}
VIDEO_TYPES = {'webm': 'video/webm', 'mp4': 'video/mp4'}
MEDIA_TYPES = {**IMAGE_TYPES, **VIDEO_TYPES}
MAX_BYTES = {'image': 4 * 1024 * 1024, 'video': 12 * 1024 * 1024}
PROFILE_BYTES = 2 * 1024 * 1024
STEAM_ID64_BASE = 76561197960265728
# Steam 社区页面限流很敏感（实测约 50 次/分钟即 429），玩家之间强制间隔。
MIN_SECONDS_BETWEEN_PLAYERS = 20
# 每个玩家每天最多抓一次：成功缓存一天，被限流或失败也等到第二天再试，
# 不再反复去敲 Steam 社区页；迷你资料页背景拿不到就保留已有素材。
RETRY_SECONDS = {'complete': 86400, 'partial': 86400, 'throttled': 86400, 'failed': 86400}


def retry_delay(status):
    return RETRY_SECONDS.get(status, 86400)


def cached_assets(folder, marker):
    """已下载且文件仍然存在的素材：抓取失败时保留，避免一次限流把已有素材记录清空。"""
    try:
        saved = json.loads(Path(marker).read_text(encoding='utf-8')).get('assets') or {}
    except (OSError, json.JSONDecodeError):
        return {}
    folder = Path(folder)
    return {name: asset for name, asset in saved.items()
            if asset.get('extension') and (folder / f'{name}.{asset["extension"]}').is_file()}


def steam_client(project, timeout, follow_redirects=True):
    """Steam 社区页在国内网络通常直连超时，需要本地加速器/代理。

    只用于 Steam 请求：`.env` 里的 `COACH_STEAM_PROXY`（例如本地加速器的
    `http://127.0.0.1:15732`）优先；没配就按 httpx 默认走系统代理变量／直连。
    """
    values = {**dotenv_values(Path(project) / ".env"), **os.environ}
    proxy = (values.get("COACH_STEAM_PROXY") or "").strip()
    return httpx.Client(timeout=timeout, follow_redirects=follow_redirects, **({"proxy": proxy} if proxy else {}))


def account_id(sid):
    return int(sid) - STEAM_ID64_BASE


def asset_url(raw):
    """Accept only https Steam CDN asset URLs with a known extension."""
    if not raw:
        return None
    url = raw.strip().strip('\'"')
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or parsed.hostname not in ASSET_HOSTS or parsed.port not in (None, 443) or parsed.username:
        return None
    if not (parsed.path.startswith('/community_assets/') or '/avatars/' in parsed.path
            or parsed.hostname in AVATAR_HOSTS):
        return None
    if parsed.path.rsplit('.', 1)[-1].lower() not in MEDIA_TYPES:
        return None
    return url


def _pictures(block):
    return re.findall(r'<picture\b.*?</picture>', block, re.S)


def _picture_urls(block):
    """Return (default, static-fallback) URLs of one <picture> element."""
    dynamic = None
    static = None
    for source in re.finditer(r'<source\b([^>]*)>', block, re.S):
        attrs = source.group(1)
        url = asset_url(re.search(r'srcset="([^"]+)"', attrs).group(1) if re.search(r'srcset="([^"]+)"', attrs) else None)
        if not url:
            continue
        static = url if 'prefers-reduced-motion' in attrs else static
        if 'prefers-reduced-motion' not in attrs:
            dynamic = url
    if dynamic is None:
        image = re.search(r'<img\b([^>]*)>', block, re.S)
        if image:
            attrs = image.group(1)
            found = re.search(r'srcset="([^"]+)"', attrs) or re.search(r'src="([^"]+)"', attrs)
            dynamic = asset_url(found.group(1).split()[0] if found else None)
    return dynamic, static


def parse_profile(html, sid):
    """Avatar and avatar frame from the profile page. Raises when the page is not that profile."""
    found = re.search(r'"steamid":"(\d{17})"', html)
    if not found or found.group(1) != sid:
        raise ValueError('Profile identity mismatch')
    header = html.find('playerAvatarAutoSizeInner')
    if header < 0:
        raise ValueError('Profile markup changed: avatar block missing')
    block = html[header:header + 6000]
    pictures = _pictures(block)
    if not pictures:
        raise ValueError('Profile markup changed: no avatar picture')
    avatar_dynamic, avatar_static = _picture_urls(pictures[0] if len(pictures) == 1 else pictures[1])
    result = {'avatar': (avatar_dynamic or avatar_static, avatar_static if avatar_dynamic else None)}
    if len(pictures) > 1:
        frame_dynamic, frame_static = _picture_urls(pictures[0])
        result['frame'] = (frame_dynamic or frame_static, frame_static if frame_dynamic else None)
    else:
        result['frame'] = (None, None)
    return result


def parse_miniprofile(html):
    """Nameplate video, avatar frame and avatar from the mini-profile endpoint."""
    video = re.search(r'<video\b[^>]*class="miniprofile_nameplate".*?</video>', html, re.S)
    nameplate = {}
    if video:
        for source in re.finditer(r'<source\b[^>]*src="([^"]+)"[^>]*type="video/(webm|mp4)"', video.group(0), re.S):
            url = asset_url(source.group(1))
            if url:
                nameplate[source.group(2)] = url
    frame = re.search(r'<div class="playersection_avatar_frame">\s*<img src="([^"]+)"', html)
    avatar = re.search(r'<div class="playersection_avatar(?:\s[^"]*)?">\s*<img src="([^"]+)"', html)
    return {'nameplate': nameplate, 'frame': asset_url(frame.group(1)) if frame else None,
            'avatar': asset_url(avatar.group(1)) if avatar else None}


def _extension(url):
    return url.rsplit('.', 1)[-1].lower()


def _valid_content(kind, extension, content):
    if extension == 'png':
        return content.startswith(b'\x89PNG\r\n\x1a\n')
    if extension in ('jpg', 'jpeg'):
        return content.startswith(b'\xff\xd8\xff')
    if extension == 'gif':
        return content.startswith(b'GIF8')
    if extension == 'webp':
        return content[:4] == b'RIFF' and content[8:12] == b'WEBP'
    if extension == 'webm':
        return content.startswith(b'\x1a\x45\xdf\xa3')
    if extension == 'mp4':
        return content[4:8] == b'ftyp'
    return False


def download_asset(url, client):
    """Download one cosmetic asset with size and content-type checks."""
    if not asset_url(url):
        raise ValueError('Unexpected asset URL')
    extension = _extension(url)
    limit = MAX_BYTES['video' if extension in VIDEO_TYPES else 'image']
    with client.stream('GET', url, headers={'User-Agent': USER_AGENT}) as response:
        response.raise_for_status()
        chunks = bytearray()
        for chunk in response.iter_bytes():
            chunks.extend(chunk)
            if len(chunks) > limit:
                raise ValueError('Oversized cosmetic asset')
    content = bytes(chunks)
    if not _valid_content(None, extension, content):
        raise ValueError('Unexpected cosmetic asset format')
    return content, extension


def _page(client, url):
    # 经本地加速器访问时，Steam 的 miniprofile 对 gzip/br 协商会直接返回 500；
    # 页面本身只有几百 KB，明确要 identity 最稳。
    response = client.get(url, headers={'User-Agent': USER_AGENT, 'Accept-Encoding': 'identity'}, follow_redirects=True)
    response.raise_for_status()
    if len(response.content) > PROFILE_BYTES:
        raise ValueError('Profile page too large')
    return response.text


def collect(sid, client, report=None):
    """Fetch and download every available cosmetic for one SteamID.

    ``report``（可选）会收到细节：迷你资料页失败时写 ``miniprofile_error``，
    调用方据此把这次抓取标记为“部分完成”，稍后再补齐迷你资料页背景。
    """
    if not re.fullmatch(r'\d{17}', sid):
        raise ValueError('Invalid SteamID')
    profile = parse_profile(_page(client, f'https://steamcommunity.com/profiles/{sid}'), sid)
    try:
        mini = parse_miniprofile(_page(client, f'https://steamcommunity.com/miniprofile/{account_id(sid)}'))
    except Exception as exc:
        mini = {}                       # 迷你资料页会被限流：先保住头像和头像框
        if report is not None:
            report['miniprofile_error'] = type(exc).__name__
    wanted = {
        'avatar': profile['avatar'][0],
        'avatar-static': profile['avatar'][1],
        'frame': profile['frame'][0] or mini.get('frame'),
        'frame-static': profile['frame'][1],
        'nameplate': (mini.get('nameplate') or {}).get('webm') or (mini.get('nameplate') or {}).get('mp4'),
    }
    assets = {}
    skipped = {}
    for name, url in wanted.items():
        if not url:
            continue
        try:
            content, extension = download_asset(url, client)
        except Exception as exc:
            # 单个素材太大或格式不对不该拖垮整次抓取：跳过它，保留其余素材。
            reason = f'HTTP {exc.response.status_code}' if isinstance(exc, httpx.HTTPStatusError) else str(exc)
            skipped[name] = reason
            if not isinstance(exc, ValueError) and report is not None:
                report['transient_error'] = name            # 网络原因，稍后可以再补
            continue
        assets[name] = {'content': content, 'extension': extension, 'source': url,
                        'mime': MEDIA_TYPES[extension], 'bytes': len(content),
                        'animated': extension in {'gif', 'webm', 'mp4'} or b'acTL' in content[:4096]}
    if report is not None and skipped:
        report['skipped'] = skipped
    if not assets:
        raise ValueError('No cosmetics found for this profile')
    return assets


def public_assets(data, sid):
    """Local URLs for the cached cosmetics of one player."""
    meta = Path(data) / 'cosmetics' / sid / 'meta.json'
    if not meta.is_file():
        return None
    try:
        saved = json.loads(meta.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return None
    # 最近刷新失败/限流不影响已缓存素材的可用性；只检查缓存文件本身。
    result = {}
    for name, asset in (saved.get('assets') or {}).items():
        extension = asset.get('extension')
        if name not in {'avatar', 'avatar-static', 'frame', 'frame-static', 'nameplate'} or extension not in MEDIA_TYPES:
            continue
        path = meta.parent / f'{name}.{extension}'
        if path.is_file() and not path.is_symlink():
            result[name] = f'/cosmetics/{sid}/{name}.{extension}'
    return result or None


def refresh_one_cosmetics(service, stop=None):
    """One tracked player per worker iteration; cached like avatars, never triggered by requests."""
    from .service import read, atomic_json, now
    root = service.data / 'cosmetics'
    root.mkdir(parents=True, exist_ok=True)
    throttle = root / '.last_run'
    current = datetime.now(timezone.utc)
    if throttle.exists():
        try:
            if (current - datetime.fromisoformat(throttle.read_text(encoding='utf-8').strip())).total_seconds() < MIN_SECONDS_BETWEEN_PLAYERS:
                return
        except (OSError, ValueError):
            pass
    throttle.write_text(current.isoformat(), encoding='utf-8')
    # 同上：名单外队友不抓头像框/迷你资料页背景。
    ids = {p['steamid'] for job in service.jobs() for p in job['players'] if p.get('status') not in ('teammate', 'absent')}
    for sid in sorted(ids):
        if stop is not None and stop.is_set():
            return                                     # 关机/重启时不再发起新的上游请求
        if not re.fullmatch(r'\d{17}', sid):
            continue
        folder = root / sid
        marker = folder / 'meta.json'
        if marker.exists():
            try:
                saved = json.loads(marker.read_text(encoding='utf-8'))
                status = saved.get('status')
                # Steam 对社区页面限流很敏感：成功后缓存一天，限流 15 分钟后再试。
                delay = retry_delay(status)
                if (current - datetime.fromisoformat(saved['checked_at'])).total_seconds() < delay:
                    continue
            except (OSError, json.JSONDecodeError, KeyError, ValueError):
                pass
        try:
            with steam_client(service.project, 20) as client:
                details = {}
                assets = collect(sid, client, details)
            folder.mkdir(parents=True, exist_ok=True)
            for name, asset in assets.items():
                temp = folder / f'{name}.{asset["extension"]}.tmp'
                temp.write_bytes(asset['content'])
                temp.replace(folder / f'{name}.{asset["extension"]}')
            # 迷你资料页失败时只拿到部分素材：保留上一次已存下的，不整块丢掉。
            merged = {**cached_assets(folder, marker),
                      **{name: {k: v for k, v in asset.items() if k != 'content'} for name, asset in assets.items()}}
            missing = details.get('miniprofile_error') or details.get('transient_error')
            status = 'partial' if missing else 'complete'
            atomic_json(marker, {'status': status, 'checked_at': now(), 'profile': f'https://steamcommunity.com/profiles/{sid}',
                                 'assets': merged, 'skipped': details.get('skipped') or {},
                                 **({'reason': missing} if status == 'partial' else {})})
        except httpx.HTTPStatusError as exc:
            status = 'throttled' if exc.response.status_code == 429 else 'failed'
            atomic_json(marker, {'status': status, 'checked_at': now(), 'assets': cached_assets(folder, marker),
                                 'reason': f'HTTP {exc.response.status_code}'})
        except Exception as exc:
            atomic_json(marker, {'status': 'failed', 'checked_at': now(), 'assets': cached_assets(folder, marker),
                                 'reason': type(exc).__name__})
        return
