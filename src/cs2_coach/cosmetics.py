"""One worker refresh for a tracked player's public Steam images and mini-profile."""

from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
from pathlib import Path
import re
import xml.etree.ElementTree as ET

import httpx

from . import identities
from .inputs import effective_roster
from .steam_profiles import (MEDIA_TYPES, download_asset, equipped_urls, steam_client,
                             summary_avatar_urls, xml_avatar_url)
from .storage import atomic_bytes, atomic_json

MIN_SECONDS_BETWEEN_PLAYERS = 60
REFRESH_INTERVAL = 86400
ASSET_NAMES = {'avatar', 'avatar-static', 'frame', 'frame-static', 'nameplate'}
UPSTREAM_ERRORS = (httpx.HTTPError, ValueError, ET.ParseError)


def _read(path):
    try:
        value = json.loads(path.read_bytes())
        return value if isinstance(value, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def _assets(folder, meta):
    result = {}
    saved = meta.get('assets')
    if not isinstance(saved, dict):
        return result
    for name, asset in saved.items():
        ext = asset.get('extension') if isinstance(asset, dict) else None
        if name not in ASSET_NAMES or not isinstance(ext, str) or ext not in MEDIA_TYPES:
            continue
        path = folder / f'{name}.{ext}'
        if path.is_file() and not path.is_symlink():
            result[name] = asset
    return result


def public_assets(data, sid):
    """Read local files only, including caches written by older workers."""
    if not re.fullmatch(r'\d{17}', sid):
        return None
    folder = Path(data) / 'cosmetics' / sid
    saved = _assets(folder, _read(folder / 'meta.json'))
    return {k: f'/cosmetics/{sid}/{k}.{v["extension"]}' for k, v in saved.items()} or None


def _timestamp(value):
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo:
            return parsed
    except (TypeError, ValueError):
        pass
    return datetime.min.replace(tzinfo=timezone.utc)


def _due_players(service, now):
    """Only a rostered, participating main account can supply the displayed portrait."""
    data = service.data
    try:
        roster = set(effective_roster(data))
    except (ValueError, KeyError, TypeError):
        return []
    aliases = identities.load(data)
    wanted = {sid for sid in roster if identities.canonical(aliases, sid) == sid}
    due = []
    for sid in wanted:
        meta = _read(data / 'cosmetics' / sid / 'meta.json')
        last = _timestamp(meta.get('checked_at'))
        if not meta.get('provider'):
            # The previous worker had a separate daily avatar timer.
            previous = _read(data / 'avatars' / f'{sid}.json')
            last = max(last, _timestamp(previous.get('checked_at')))
        if (now - last).total_seconds() >= REFRESH_INTERVAL:
            due.append((last, sid))
    if not due:
        return []
    played = {p['steamid'] for job in service.jobs() for p in job.get('players', [])
              if p.get('status') not in ('teammate', 'absent') and p.get('steamid') in wanted}
    return [sid for _, sid in sorted(due) if sid in played]


def _avatar_source(service, due, client, key, now):
    sid = due[0]
    if not key:
        return xml_avatar_url(sid, client)
    # Only URLs are held in memory. Expire unused results, consume each ID once.
    batch = service.steam_avatar_batch
    if not batch or now >= batch[0] or sid not in batch[1]:
        ids = due[:100]
        urls = summary_avatar_urls(ids, client, key)
        batch = (now + timedelta(hours=2), {i: urls.get(i) for i in ids})
        service.steam_avatar_batch = batch
    url = batch[1].pop(sid)
    if not url:
        raise ValueError('Missing player summary')
    return url


def _reason(exc):
    return f'HTTP {exc.response.status_code}' if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__


def _cooldown(response, now, streak):
    delay = min(REFRESH_INTERVAL, 900 * 2 ** min(streak - 1, 7))
    value = response.headers.get('Retry-After', '').strip()
    if value:
        try:
            if value.isascii() and value.isdecimal():
                requested = now + timedelta(seconds=int(value))
            else:
                requested = parsedate_to_datetime(value).astimezone(timezone.utc)
            return max(now + timedelta(seconds=delay), requested)
        except (ValueError, TypeError, OverflowError):
            pass
    return now + timedelta(seconds=delay)


def _matches(folder, name, asset, url):
    # Steam CDN paths are content-addressed. Missing or truncated files need a fresh copy.
    if not asset or asset.get('source') != url:
        return False
    path = folder / f'{name}.{asset["extension"]}'
    return path.stat().st_size == asset.get('bytes')


def _rate_limited(exc):
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429


def _update_files(client, folder, assets, urls, skipped):
    downloaded = {}
    for name, url in urls.items():
        if _matches(folder, name, assets.get(name), url):
            continue
        if url not in downloaded:
            try:
                downloaded[url] = download_asset(url, client, frame=name == 'frame')
            except UPSTREAM_ERRORS as exc:
                if _rate_limited(exc):
                    raise
                skipped[name] = _reason(exc)
                downloaded[url] = None
        if not downloaded[url]:
            continue
        content, ext = downloaded[url]
        atomic_bytes(folder / f'{name}.{ext}', content)
        assets[name] = {'extension': ext, 'source': url, 'mime': MEDIA_TYPES[ext], 'bytes': len(content),
                        'animated': ext in ('gif', 'webm', 'mp4') or b'acTL' in content[:4096]
                        or (ext == 'webp' and b'ANIM' in content[:4096])}


def _refresh(service, due, client, key, now, meta):
    sid = due[0]
    folder = service.data / 'cosmetics' / sid
    assets = meta['assets']
    skipped = {}
    try:
        urls = equipped_urls(sid, client)
    except UPSTREAM_ERRORS as exc:
        # Never replace a cached animated portrait with an ordinary avatar on API errors.
        if _rate_limited(exc) or 'avatar' in assets:
            raise
        urls = {}
        skipped['equipment'] = _reason(exc)
    if 'avatar' not in urls:
        # A decorated avatar already includes its still image. Avoid a second profile request.
        try:
            source = _avatar_source(service, due, client, key, now)
            urls.update({'avatar': source, 'avatar-static': source})
        except UPSTREAM_ERRORS as exc:
            if _rate_limited(exc):
                raise
            skipped['avatar'] = _reason(exc)
    _update_files(client, folder, assets, urls, skipped)
    if skipped:
        meta.update(status='partial' if assets else 'failed', skipped=skipped)
    # Preserve the old /avatars/<sid>.jpg route without another request.
    still = assets.get('avatar-static')
    if still and still['extension'] in ('jpg', 'jpeg') and still.get('source') == urls.get('avatar-static'):
        jpg = service.data / 'avatars' / f'{sid}.jpg'
        source = folder / ('avatar-static.' + still['extension'])
        previous = _read(jpg.with_suffix('.json'))
        if (not jpg.is_file() or previous.get('source') != still['source']
                or jpg.stat().st_size != source.stat().st_size):
            atomic_bytes(jpg, source.read_bytes())
        atomic_json(jpg.with_suffix('.json'), {'status': 'complete', 'checked_at': now.isoformat(),
                                               'source': still['source']})


def refresh_one_cosmetics(service, stop=None, *, api_key=''):
    """Called under the service's worker lock. Never refresh in response to page views."""
    now = datetime.now(timezone.utc)
    if (stop and stop.is_set()) or (service.steam_next_check and now < service.steam_next_check):
        return
    state_file = service.data / 'cosmetics' / '.refresh.json'
    state = _read(state_file)
    next_request = _timestamp(state.get('next_request_at'))
    if now < next_request:
        service.steam_next_check = next_request
        return
    service.steam_next_check = now + timedelta(seconds=MIN_SECONDS_BETWEEN_PLAYERS)
    due = _due_players(service, now)
    if not due or (stop and stop.is_set()):
        return
    folder = service.data / 'cosmetics' / due[0]
    marker = folder / 'meta.json'
    meta = {'status': 'complete', 'checked_at': now.isoformat(), 'provider': 'steam_web_api',
            'assets': _assets(folder, _read(marker))}
    streak = 0
    try:
        with steam_client(service.project, 15) as client:
            _refresh(service, due, client, api_key, now, meta)
    except UPSTREAM_ERRORS as exc:
        meta.update(status='failed', reason=_reason(exc))
        if _rate_limited(exc):
            streak = int(state.get('consecutive_429') or 0) + 1
            service.steam_next_check = _cooldown(exc.response, datetime.now(timezone.utc), streak)
            meta.update(status='throttled', retry_at=max(service.steam_next_check, now + timedelta(days=1)).isoformat())
    atomic_json(state_file, {'next_request_at': service.steam_next_check.isoformat(), 'consecutive_429': streak})
    atomic_json(marker, meta)
