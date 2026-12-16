"""Display metadata, kept separate from immutable Demo statistics and AI reports."""
from datetime import date, datetime, timezone
import json
from pathlib import Path
import re
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

import httpx

from .cosmetics import retry_delay, steam_client

SHANGHAI = ZoneInfo('Asia/Shanghai')
FIVE_E_FILENAME = re.compile(r'g[0-9]+-([0-9]{14})[0-9]{9}_[^/]+\.(?:dem|zip)', re.IGNORECASE)


def read_match_times(data):
    """Read one snapshot of the time table, shared within a request or history scan."""
    path = Path(data) / 'reference' / 'match_times.json'
    try:
        records = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except ValueError:
        return None
    return records if isinstance(records, dict) else None


def match_time(data, job):
    return match_time_from_records(job, read_match_times(data))


def match_time_from_records(job, records):
    """Prefer explicit records, then the recognized 5E filename format."""
    missing = {'started_at': None, 'match_date': None, 'time_precision': None, 'time_status': 'missing', 'time_source': None}
    if records is None:
        return {**missing, 'time_status': 'invalid'}
    try:
        filename = Path(job.get('filename') or '')
        record = records.get(job['id']) or records.get(filename.stem)
        if record:
            if record.get('date'):
                value = date.fromisoformat(record['date'])
                return {**missing, 'match_date': value.isoformat(), 'time_precision': 'date',
                        'time_status': 'available', 'time_source': 'user_supplied'}
            dt = datetime.fromisoformat(record['started_at'].replace('Z', '+00:00'))
            if dt.tzinfo is None:
                raise ValueError('Timezone required')
            precision, source = 'minute', 'user_supplied'
        else:
            match = FIVE_E_FILENAME.fullmatch(filename.name)
            if match is None:
                return missing
            dt = datetime.strptime(match[1], '%Y%m%d%H%M%S')
            if dt.strftime('%Y%m%d%H%M%S') != match[1]:
                raise ValueError('Invalid 5E timestamp')
            dt = dt.replace(tzinfo=SHANGHAI)
            precision, source = 'second', '5e_filename'
        return {'started_at': dt.astimezone(timezone.utc).isoformat(),
                'match_date': dt.astimezone(SHANGHAI).date().isoformat(), 'time_precision': precision,
                'time_status': 'available', 'time_source': source}
    except (ValueError, TypeError, KeyError, AttributeError):
        return {**missing, 'time_status': 'invalid'}


def order_key(match):
    """比赛的时间排序键：真实比赛时间优先，缺失回退导入时间；日期缺失排在最前。"""
    value = match.get('started_at')
    if not value and match.get('match_date'):
        return (match['match_date'], '', match['id'])
    value = value or match.get('imported_at')
    try:
        dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if dt.tzinfo is None:
            raise ValueError('Timezone required')
        local = dt.astimezone(SHANGHAI)
        return (local.date().isoformat(), local.time().isoformat(), match['id'])
    except (ValueError, AttributeError):
        return ('', '', match['id'])


def sort_matches(matches):
    return sorted(matches, key=order_key, reverse=True)


def avatar_url(data, sid):
    if re.fullmatch(r'\d{17}', sid) and (Path(data) / 'avatars' / (sid + '.jpg')).is_file():
        return f'/avatars/{sid}.jpg'
    return None


def download_avatar(sid, client):
    if not re.fullmatch(r'\d{17}', sid):
        raise ValueError('Invalid SteamID')
    response = client.get(f'https://steamcommunity.com/profiles/{sid}/?xml=1')
    response.raise_for_status()
    if len(response.content) > 512_000 or b'<!DOCTYPE' in response.content.upper():
        raise ValueError('Invalid profile XML')
    profile = ET.fromstring(response.content)
    if profile.findtext('steamID64') != sid:
        raise ValueError('Profile identity mismatch')
    url = profile.findtext('avatarFull') or ''
    if not url:
        raise ValueError('Steam profile did not provide an avatar')
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or parsed.hostname not in {'avatars.steamstatic.com', 'avatars.fastly.steamstatic.com', 'avatars.akamai.steamstatic.com', 'steamcdn-a.akamaihd.net'} or parsed.port not in (None, 443) or parsed.username:
        raise ValueError('Unexpected avatar host')
    with client.stream('GET', url) as response:
        response.raise_for_status()
        chunks = bytearray()
        for chunk in response.iter_bytes():
            chunks.extend(chunk)
            if len(chunks) > 2_000_000:
                raise ValueError('Oversized avatar')
    if not chunks.startswith(b'\xff\xd8\xff'):
        raise ValueError('Expected JPEG avatar')
    return bytes(chunks)


def refresh_one_avatar(service, stop=None):
    """One profile per worker iteration; visitors cannot initiate upstream requests."""
    from .service import read, atomic_json, now
    root = service.data / 'avatars'
    root.mkdir(parents=True, exist_ok=True)
    # 只抓分析名单内玩家：名单外队友仅展示名称与数据，不获取任何 Steam 素材。
    ids = {p['steamid'] for job in service.jobs() for p in job['players'] if p.get('status') not in ('teammate', 'absent')}
    current = datetime.now(timezone.utc)
    for sid in sorted(ids):
        if stop is not None and stop.is_set():
            return                                     # 关机/重启时不再发起新的上游请求
        if not re.fullmatch(r'\d{17}', sid):
            continue
        marker = root / (sid + '.json')
        if marker.exists():
            saved = read(marker)
            delay = retry_delay(saved['status'])
            if (current - datetime.fromisoformat(saved['checked_at'])).total_seconds() < delay:
                continue
        status, reason = 'failed', None
        try:
            with steam_client(service.project, 10, follow_redirects=False) as client:
                content = download_avatar(sid, client)
            temp = root / (sid + '.tmp')
            temp.write_bytes(content)
            temp.replace(root / (sid + '.jpg'))
            status = 'complete'
        except httpx.HTTPStatusError as exc:
            status = 'throttled' if exc.response.status_code == 429 else 'failed'
            reason = f'HTTP {exc.response.status_code}'
        except Exception as exc:
            reason = type(exc).__name__  # Keep cached avatar or initials; never expose upstream bodies.
        atomic_json(marker, {'status': status, 'checked_at': now(), **({'reason': reason} if reason else {})})
        return
