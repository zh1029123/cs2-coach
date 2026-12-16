"""Read public Steam profile metadata and immutable CDN assets. No HTML or login."""

import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

from dotenv import dotenv_values
import httpx

from .inputs import steamid

EQUIPPED = 'https://api.steampowered.com/IPlayerService/GetProfileItemsEquipped/v1/'
SUMMARIES = 'https://api.steampowered.com/ISteamUser/GetPlayerSummaries/v2/'
COMMUNITY_IMAGES = 'https://shared.fastly.steamstatic.com/community_assets/images/'
AVATAR_HOSTS = {'avatars.fastly.steamstatic.com', 'avatars.steamstatic.com',
                'avatars.akamai.steamstatic.com', 'steamcdn-a.akamaihd.net'}
ASSET_HOSTS = AVATAR_HOSTS | {'shared.fastly.steamstatic.com', 'community.fastly.steamstatic.com'}
IMAGE_TYPES = {'png': 'image/png', 'jpg': 'image/jpeg', 'jpeg': 'image/jpeg', 'gif': 'image/gif', 'webp': 'image/webp'}
VIDEO_TYPES = {'webm': 'video/webm', 'mp4': 'video/mp4'}
MEDIA_TYPES = {**IMAGE_TYPES, **VIDEO_TYPES}
MAX_IMAGE = 4 * 1024 * 1024
MAX_VIDEO = 12 * 1024 * 1024


def steam_client(project, timeout, follow_redirects=False):
    values = {**dotenv_values(Path(project) / '.env'), **os.environ}
    proxy = (values.get('COACH_STEAM_PROXY') or '').strip()
    return httpx.Client(timeout=timeout, follow_redirects=follow_redirects, **({'proxy': proxy} if proxy else {}))


def _get(client, url, limit, **kwargs):
    # Keep authentication on the one Web API request that requires it, never a CDN or redirect.
    with client.stream('GET', url, follow_redirects=False, **kwargs) as response:
        response.raise_for_status()
        if response.headers.get('x-eresult', '1') != '1':
            raise ValueError('Steam did not return a successful result')
        body = bytearray()
        for chunk in response.iter_bytes():
            if len(body) + len(chunk) > limit:
                raise ValueError('Oversized Steam response')
            body.extend(chunk)
    return bytes(body)


def _api(client, endpoint, params, headers=None):
    result = json.loads(_get(client, endpoint, 512_000, params=params, headers=headers))
    if not isinstance(result, dict) or not isinstance(result.get('response'), dict) or 'error' in result['response']:
        raise ValueError('Invalid Steam response')
    return result['response']


def extension(url):
    return urlsplit(url).path.rsplit('.', 1)[-1].lower()


def asset_url(raw):
    if not isinstance(raw, str) or not raw:
        return None
    parsed = urlsplit(raw)
    if (parsed.scheme != 'https' or parsed.hostname not in ASSET_HOSTS or parsed.port not in (None, 443)
            or parsed.username is not None or parsed.fragment or '..' in parsed.path.split('/')):
        return None
    if not (parsed.path.startswith('/community_assets/') or '/avatars/' in parsed.path
            or parsed.hostname in AVATAR_HOSTS):
        return None
    return raw if extension(raw) in MEDIA_TYPES else None


def _item_url(path, types):
    if not isinstance(path, str) or not re.fullmatch(r'items/\d+/[a-zA-Z0-9_.-]+', path) or extension(path) not in types:
        raise ValueError('Unexpected Steam item path')
    return COMMUNITY_IMAGES + path


def equipped_urls(sid, client):
    return parse_equipped(_api(client, EQUIPPED, {'steamid': steamid(sid)}))


def parse_equipped(response):
    """The Web API returns both originals (image_small) and stills (image_large)."""
    result = {}
    for field, name in (('animated_avatar', 'avatar'), ('avatar_frame', 'frame')):
        item = response.get(field)
        if item is None or item == {}:  # Steam sends empty objects for unequipped slots.
            continue
        if not isinstance(item, dict) or not item.get('image_small'):
            raise ValueError('Missing original Steam image')
        result[name] = _item_url(item['image_small'], IMAGE_TYPES)
        if item.get('image_large'):
            result[name + '-static'] = _item_url(item['image_large'], IMAGE_TYPES)

    mini = response.get('mini_profile_background', {})
    if not isinstance(mini, dict):
        raise ValueError('Invalid Steam mini-profile')
    movie = mini.get('movie_webm') or mini.get('movie_mp4')
    if movie:
        result['nameplate'] = _item_url(movie, VIDEO_TYPES)
    return result


def _avatar_url(raw):
    url = asset_url(raw)
    if not url or urlsplit(url).hostname not in AVATAR_HOSTS or extension(url) not in ('jpg', 'jpeg'):
        raise ValueError('Unexpected Steam avatar')
    return url


def xml_avatar_url(sid, client):
    """Documented legacy lookup for installations without a Web API user key."""
    raw = _get(client, f'https://steamcommunity.com/profiles/{steamid(sid)}/?xml=1', 512_000)
    if b'<!DOCTYPE' in raw.upper():
        raise ValueError('Invalid profile XML')
    profile = ET.fromstring(raw)
    if profile.findtext('steamID64') != sid:
        raise ValueError('Profile identity mismatch')
    return _avatar_url(profile.findtext('avatarFull'))


def summary_avatar_urls(sids, client, key):
    if not key or not 1 <= len(sids) <= 100:
        raise ValueError('Expected a Web API key and 1–100 Steam IDs')
    requested = {steamid(sid) for sid in sids}
    response = _api(client, SUMMARIES, {'steamids': ','.join(sorted(requested))}, {'x-webapi-key': key})
    if not isinstance(response.get('players'), list):
        raise ValueError('Invalid Steam player summaries')
    urls = {}
    for player in response['players']:
        if not isinstance(player, dict) or player.get('steamid') not in requested:
            continue
        try:
            urls[player['steamid']] = _avatar_url(player.get('avatarfull'))
        except ValueError:
            continue
    return urls


def _valid_content(ext, content):
    if ext == 'png':
        return content.startswith(b'\x89PNG\r\n\x1a\n')
    if ext in ('jpg', 'jpeg'):
        return content.startswith(b'\xff\xd8\xff')
    if ext == 'gif':
        return content.startswith(b'GIF8')
    if ext == 'webp':
        return content[:4] == b'RIFF' and content[8:12] == b'WEBP'
    if ext == 'webm':
        return content.startswith(b'\x1a\x45\xdf\xa3')
    if ext == 'mp4':
        return content[4:8] == b'ftyp'
    return False


def download_asset(url, client, *, frame=False):
    if not asset_url(url):
        raise ValueError('Unexpected asset URL')
    ext = extension(url)
    # Some Steam APNG frames exceed 4 MiB. Keep the regular limit for stills and avatars.
    allow_apng = frame and ext == 'png'
    limit = MAX_VIDEO if ext in VIDEO_TYPES or allow_apng else MAX_IMAGE
    content = _get(client, url, limit)
    if not _valid_content(ext, content):
        raise ValueError('Unexpected cosmetic asset format')
    if allow_apng and len(content) > MAX_IMAGE and b'acTL' not in content[:4096]:
        raise ValueError('Oversized still image')
    return content, ext
