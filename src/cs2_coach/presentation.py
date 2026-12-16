"""Display metadata, kept separate from immutable Demo statistics and AI reports."""
from datetime import date, datetime, timezone
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from .steam_profiles import download_asset, xml_avatar_url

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
    """Compatibility helper for a standalone, validated XML portrait lookup."""
    return download_asset(xml_avatar_url(sid, client), client)[0]
