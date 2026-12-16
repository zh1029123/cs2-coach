import json
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import threading

import httpx
import pytest

from cs2_coach import cosmetics
from cs2_coach.cosmetics import public_assets, refresh_one_cosmetics
from cs2_coach.service import Service
from cs2_coach.steam_profiles import (COMMUNITY_IMAGES, EQUIPPED, MEDIA_TYPES, SUMMARIES, asset_url,
                                      download_asset, equipped_urls, steam_client, summary_avatar_urls)
from cs2_coach.storage import atomic_json

SID = '76561198000001001'
FRAME = 'https://shared.fastly.steamstatic.com/community_assets/images/items/2695270/c16abf65.png'
FRAME_STATIC = 'https://shared.fastly.steamstatic.com/community_assets/images/items/2695270/625df58d.png'
AVATAR = 'https://shared.fastly.steamstatic.com/community_assets/images/items/3186040/27ad3e07.gif'
AVATAR_STATIC = 'https://shared.fastly.steamstatic.com/community_assets/images/items/3186040/f7239a89.jpg'
WEBM = 'https://shared.fastly.steamstatic.com/community_assets/images/items/579720/4ccb0ad7.webm'
MP4 = 'https://shared.fastly.steamstatic.com/community_assets/images/items/579720/e7471198.mp4'

def test_asset_url_allowlist():
    assert asset_url(FRAME) == FRAME
    assert asset_url('http://shared.fastly.steamstatic.com/community_assets/images/items/1/a.png') is None
    assert asset_url('https://evil.example/community_assets/images/items/1/a.png') is None
    assert asset_url('https://shared.fastly.steamstatic.com/community_assets/images/items/1/a.exe') is None
    assert asset_url('https://shared.fastly.steamstatic.com/public/images/logo.png') is None


def test_download_asset_checks_type_and_size():
    def handler(request):
        if request.url.path.endswith('.gif'):
            return httpx.Response(200, content=b'GIF89a' + b'\x00' * 32)
        if request.url.path.endswith('.webm'):
            return httpx.Response(200, content=b'\x1a\x45\xdf\xa3' + b'\x00' * 32)
        return httpx.Response(200, content=b'not-an-image')

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        content, extension = download_asset(AVATAR, client)
        assert extension == 'gif' and content.startswith(b'GIF89a')
        assert download_asset(WEBM, client)[1] == 'webm'
        with pytest.raises(ValueError):
            download_asset(FRAME, client)
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b'GIF89a' + b'\x00' * (5 * 1024 * 1024)))) as client:
        with pytest.raises(ValueError):
            download_asset(AVATAR, client)


def test_steam_client_uses_only_the_configured_proxy(tmp_path, monkeypatch):
    for name in ('http_proxy', 'https_proxy', 'HTTP_PROXY', 'HTTPS_PROXY', 'all_proxy', 'ALL_PROXY'):
        monkeypatch.delenv(name, raising=False)
    with steam_client(tmp_path, 5) as client:
        assert not client._mounts                      # 没有配置也没有系统代理：直连
    (tmp_path / '.env').write_text('COACH_STEAM_PROXY=http://127.0.0.1:7890\n', encoding='utf-8')
    with steam_client(tmp_path, 5) as client:
        assert client._mounts                          # 只给 Steam 请求挂代理


def test_public_assets_reads_cache(tmp_path):
    folder = tmp_path / 'cosmetics' / SID
    folder.mkdir(parents=True)
    assert public_assets(tmp_path, SID) is None
    (folder / 'meta.json').write_text(json.dumps({'status': 'failed', 'assets': {}}), encoding='utf-8')
    assert public_assets(tmp_path, SID) is None
    (folder / 'meta.json').write_text(json.dumps({'status': 'complete', 'assets': {
        'avatar': {'extension': 'gif', 'mime': 'image/gif'}, 'nameplate': {'extension': 'webm', 'mime': 'video/webm'}}}), encoding='utf-8')
    (folder / 'avatar.gif').write_bytes(b'GIF89a')
    (folder / 'nameplate.webm').write_bytes(b'\x1a\x45\xdf\xa3')
    assert public_assets(tmp_path, SID) == {'avatar': f'/cosmetics/{SID}/avatar.gif',
                                            'nameplate': f'/cosmetics/{SID}/nameplate.webm'}


@pytest.mark.parametrize('status', ['throttled', 'failed', 'partial'])
def test_public_assets_preserves_cached_media_after_refresh_failure(tmp_path, status):
    folder = tmp_path / 'cosmetics' / SID
    folder.mkdir(parents=True)
    assets = {'avatar': {'extension': 'gif'}, 'frame': {'extension': 'png'},
              'nameplate': {'extension': 'webm'}, 'avatar-static': {'extension': 'jpg'}}
    for name in ('avatar', 'frame', 'nameplate'):
        (folder / f'{name}.{assets[name]["extension"]}').write_bytes(b'cached')
    marker = folder / 'meta.json'
    marker.write_text(json.dumps({'status': status, 'assets': assets, 'reason': 'HTTP 429'}))
    original = marker.read_bytes()
    assert public_assets(tmp_path, SID) == {
        name: f'/cosmetics/{SID}/{name}.{assets[name]["extension"]}'
        for name in ('avatar', 'frame', 'nameplate')}
    assert marker.read_bytes() == original  # 展示缓存不清除限流状态、不提前重试


def test_cosmetics_route_serves_cache_and_rejects_other_paths(tmp_path):
    from fastapi.testclient import TestClient

    from cs2_coach.service import Service
    from cs2_coach.web import create_app

    service = Service(tmp_path)
    folder = service.data / 'cosmetics' / SID
    folder.mkdir(parents=True)
    (folder / 'frame.png').write_bytes(b'\x89PNG\r\n\x1a\n')
    (folder / 'secret.txt').write_bytes(b'private')
    with TestClient(create_app(tmp_path, worker=False, service=service)) as client:
        response = client.get(f'/cosmetics/{SID}/frame.png')
        assert response.status_code == 200 and response.headers['content-type'] == 'image/png'
        assert client.get(f'/cosmetics/{SID}/secret.txt').status_code == 404
        assert client.get(f'/cosmetics/{SID}/../avatars/x.jpg').status_code == 404
        assert client.get('/cosmetics/not-a-steamid/frame.png').status_code == 404
        assert client.get(f'/cosmetics/{SID}/frame.exe').status_code == 404


def test_media_types_cover_every_supported_suffix():
    supported = {'png', 'jpg', 'jpeg', 'gif', 'webp', 'webm', 'mp4'}
    assert set(MEDIA_TYPES) == supported


SECOND = '76561198000001002'
THIRD = '76561198000001003'
PLAIN = 'https://avatars.fastly.steamstatic.com/example_full.jpg'
PNG = b'\x89PNG\r\n\x1a\n'
JPEG = b'\xff\xd8\xfftest'
GIF = b'GIF89a-test'
VIDEO = b'\x1a\x45\xdf\xa3test'
EQUIPMENT = {
    'avatar_frame': {'image_small': FRAME.removeprefix(COMMUNITY_IMAGES),
                     'image_large': FRAME_STATIC.removeprefix(COMMUNITY_IMAGES)},
    'animated_avatar': {'image_small': AVATAR.removeprefix(COMMUNITY_IMAGES),
                        'image_large': AVATAR_STATIC.removeprefix(COMMUNITY_IMAGES)},
    'mini_profile_background': {'movie_webm': WEBM.removeprefix(COMMUNITY_IMAGES),
                                'movie_mp4': MP4.removeprefix(COMMUNITY_IMAGES)},
}
BODIES = {AVATAR: GIF, AVATAR_STATIC: JPEG, FRAME: PNG+b'acTL', FRAME_STATIC: PNG,
          WEBM: VIDEO, PLAIN: JPEG}


def _fixture(tmp_path, *ids):
    s = Service(tmp_path)
    key = 'b' * 64
    atomic_json(s.job_path(key), {'id': key, 'status': 'complete',
                                  'players': [{'steamid': i, 'status': 'complete'} for i in ids]})
    atomic_json(s.data / 'roster.json', {'known_steamids': list(ids)})
    return s


def _mock(monkeypatch, handler):
    def client(*args, **kwargs):
        return httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(cosmetics, 'steam_client', client)


def _marker(service, sid=SID):
    return service.data / 'cosmetics' / sid / 'meta.json'


def _metadata(service, sid=SID):
    return json.loads(_marker(service, sid).read_bytes())


@pytest.fixture
def clock(monkeypatch):
    class Clock(datetime):
        current = datetime(2026, 1, 5, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz=None):
            return cls.current
    monkeypatch.setattr(cosmetics, 'datetime', Clock)
    return Clock


def test_equipped_web_api_prefers_moving_images_and_mini_profile_video():
    def handler(request):
        assert str(request.url) == EQUIPPED + '?steamid=' + SID
        assert 'x-webapi-key' not in request.headers
        return httpx.Response(200, json={'response': {**EQUIPMENT, 'profile_background': {'image_large': 'unused'}}})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert equipped_urls(SID, client) == {'avatar': AVATAR, 'avatar-static': AVATAR_STATIC,
                                               'frame': FRAME, 'frame-static': FRAME_STATIC, 'nameplate': WEBM}
    alternate = {'response': {'animated_avatar': {}, 'avatar_frame': {},
                               'mini_profile_background': {'movie_mp4': MP4.removeprefix(COMMUNITY_IMAGES)}}}
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=alternate))) as client:
        assert equipped_urls(SID, client) == {'nameplate': MP4}


@pytest.mark.parametrize('body', [
    {}, {'response': []}, {'response': {'error': 'unavailable'}},
    {'response': {'animated_avatar': {'image_large': 'items/1/no-original.jpg'}}},
    {'response': {'avatar_frame': {'image_small': 'https://example.org/image.png'}}},
    {'response': {'mini_profile_background': {'movie_mp4': 'items/1/../invalid.mp4'}}},
])
def test_unusable_equipment_cannot_be_mistaken_for_an_empty_profile(body):
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=body))) as client:
        with pytest.raises(ValueError):
            equipped_urls(SID, client)


def test_large_animated_frames_get_a_separate_bounded_allowance():
    def load(payload, frame):
        with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, content=payload))) as client:
            return download_asset(FRAME, client, frame=frame)
    size = 5 * 1024 * 1024
    animated = PNG + b'acTL' + bytes(size)
    assert load(animated, True)[0] == animated
    for body, frame in [(animated, False), (PNG + bytes(size), True), (PNG + b'acTL' + bytes(13*1024*1024), True)]:
        with pytest.raises(ValueError):
            load(body, frame)


def test_unchanged_urls_skip_downloads_but_a_truncated_asset_is_repaired(tmp_path, monkeypatch, clock):
    service = _fixture(tmp_path, SID)
    requests = []

    def handler(r):
        assert 'x-webapi-key' not in r.headers
        requests.append(str(r.url).split('?')[0])
        if r.url.host == 'api.steampowered.com':
            return httpx.Response(200, json={'response': EQUIPMENT})
        return httpx.Response(200, content=BODIES[str(r.url)])

    _mock(monkeypatch, handler)
    refresh_one_cosmetics(service, api_key='test')
    assert len(requests) == 6 and set(requests) == {EQUIPPED, AVATAR, AVATAR_STATIC, FRAME, FRAME_STATIC, WEBM}
    meta = _metadata(service)
    assert meta['status'] == 'complete'
    assert {k for k, v in meta['assets'].items() if v['animated']} == {'avatar', 'frame', 'nameplate'}
    assert (service.data / 'avatars' / f'{SID}.jpg').read_bytes() == JPEG
    requests.clear()
    clock.current += timedelta(hours=23)
    refresh_one_cosmetics(service)
    assert not requests
    clock.current += timedelta(hours=1)
    refresh_one_cosmetics(service)
    assert requests == [EQUIPPED]
    (_marker(service).parent / 'nameplate.webm').write_bytes(b'')
    clock.current += timedelta(days=1)
    refresh_one_cosmetics(service)
    assert requests == [EQUIPPED, EQUIPPED, WEBM]
    assert (_marker(service).parent / 'nameplate.webm').read_bytes() == VIDEO


def test_xml_compatibility_avoids_html_and_duplicate_image_requests(tmp_path, monkeypatch):
    service = _fixture(tmp_path, SID)
    calls = []

    def handler(r):
        calls.append(str(r.url))
        if r.url.host == 'api.steampowered.com':
            return httpx.Response(200, json={'response': {'avatar_frame': {}, 'animated_avatar': {}}})
        if r.url.host == 'steamcommunity.com':
            return httpx.Response(200, text=f'<profile><steamID64>{SID}</steamID64><avatarFull>{PLAIN}</avatarFull></profile>')
        return httpx.Response(200, content=JPEG)
    _mock(monkeypatch, handler)
    refresh_one_cosmetics(service)
    assert calls == [EQUIPPED + '?steamid=' + SID, f'https://steamcommunity.com/profiles/{SID}/?xml=1', PLAIN]
    assert (service.data / 'avatars' / f'{SID}.jpg').read_bytes() == JPEG
    assert _metadata(service)['status'] == 'complete'


def test_with_key_worker_batches_only_due_participants_and_never_sends_key_to_cdn(tmp_path, monkeypatch, clock):
    service = _fixture(tmp_path, SID, SECOND, THIRD)
    atomic_json(service.data / 'reference/identities.json', {'aliases': {THIRD: SID}})
    monkeypatch.setenv('COACH_STEAM_WEB_API_KEY', 'synthetic-test')
    monkeypatch.setenv('COACH_STEAM_ASSETS', '1')
    monkeypatch.setattr(service, 'tick', lambda *args, **kwargs: None)
    calls = []

    def handler(r):
        url = str(r.url)
        calls.append(url.split('?')[0])
        assert 'synthetic-test' not in url and THIRD not in url
        if url.startswith(SUMMARIES):
            assert r.headers['x-webapi-key'] == 'synthetic-test'
            assert r.url.params['steamids'] == SID + ',' + SECOND
            return httpx.Response(200, json={'response': {'players': [
                {'steamid': i, 'avatarfull': PLAIN} for i in (SECOND, SID, THIRD)]}})
        assert 'x-webapi-key' not in r.headers
        if url.startswith(EQUIPPED):
            return httpx.Response(200, json={'response': {}})
        assert url == PLAIN
        return httpx.Response(200, content=JPEG)

    _mock(monkeypatch, handler)
    service.analysis_cycle(threading.Event())
    service.analysis_cycle(threading.Event())
    assert len(calls) == 3
    clock.current += timedelta(seconds=61)
    service.analysis_cycle(threading.Event())
    assert calls == [EQUIPPED, SUMMARIES, PLAIN, EQUIPPED, PLAIN]
    assert not _marker(service, THIRD).exists()
    for sid in (SID, SECOND):
        assert _metadata(service, sid)['status'] == 'complete'
        assert b'synthetic-test' not in _marker(service, sid).read_bytes()


def test_web_key_does_not_follow_redirect_or_fall_back_on_permission_error():
    requests = []
    def redirect(r):
        requests.append(r.url.host)
        return httpx.Response(302, headers={'Location': 'https://example.org/'})
    with httpx.Client(transport=httpx.MockTransport(redirect), follow_redirects=True) as client:
        with pytest.raises(httpx.HTTPStatusError):
            summary_avatar_urls([SID], client, 'synthetic')
    assert requests == ['api.steampowered.com']


def test_worker_eligibility_and_legacy_daily_limit(tmp_path, monkeypatch, clock):
    service = _fixture(tmp_path, SID, SECOND, THIRD)
    absent = '76561198000001004'
    key = 'b' * 64
    atomic_json(service.job_path(key), {'id': key, 'status': 'complete', 'players': [
        {'steamid': SID, 'status': 'complete'}, {'steamid': SECOND, 'status': 'teammate'},
        {'steamid': THIRD, 'status': 'complete'}, {'steamid': absent, 'status': 'absent'}]})
    atomic_json(service.data / 'roster.json', {'known_steamids': [SID, SECOND, absent]})
    earlier = clock.current - timedelta(hours=15)
    atomic_json(service.data / 'avatars' / f'{SID}.json', {'checked_at': earlier.isoformat(), 'status': 'failed'})
    assert cosmetics._due_players(service, clock.current) == []
    clock.current += timedelta(hours=9)
    assert cosmetics._due_players(service, clock.current) == [SID]


@pytest.mark.parametrize('source', ['equipment', 'cdn', 'xml', 'summary'])
def test_any_429_stops_the_whole_refresh_and_survives_restart(tmp_path, monkeypatch, clock, source):
    service = _fixture(tmp_path, SID, SECOND)
    calls = []
    old = _marker(service)
    atomic_json(old, {'assets': {'nameplate': {'extension': 'webm'}}})
    (old.parent / 'nameplate.webm').write_bytes(VIDEO)
    def handler(r):
        calls.append(r.url.host)
        if str(r.url).startswith(EQUIPPED) and source != 'equipment':
            return httpx.Response(200, json={'response': EQUIPMENT if source == 'cdn' else {}})
        return httpx.Response(429, headers={'Retry-After': '3600'})
    _mock(monkeypatch, handler)
    refresh_one_cosmetics(service, api_key='synthetic' if source == 'summary' else '')
    assert _metadata(service)['status'] == 'throttled'
    assert public_assets(service.data, SID) == {'nameplate': f'/cosmetics/{SID}/nameplate.webm'}
    assert len(calls) == (1 if source == 'equipment' else 2)
    calls.clear()
    clock.current += timedelta(minutes=59)
    restarted = Service(tmp_path)
    refresh_one_cosmetics(restarted)
    assert not calls
    clock.current += timedelta(minutes=1)
    refresh_one_cosmetics(restarted, api_key='synthetic' if source == 'summary' else '')
    assert len(calls) == (1 if source == 'equipment' else 2)
    assert _metadata(service, SECOND)['status'] == 'throttled'
    assert cosmetics._due_players(restarted, clock.current) == []


def test_retry_after_supports_http_dates_and_expanding_global_cooldown(clock):
    now = clock.current
    for value, count, sec in [('broken', 1, 900), ('0', 2, 1800), ('5', 12, 86400),
                              (format_datetime(now + timedelta(hours=30)), 1, 108000)]:
        r = httpx.Response(429, headers={'Retry-After': value})
        assert cosmetics._cooldown(r, now, count) == now + timedelta(seconds=sec)


def test_partial_asset_failures_keep_previous_video_and_still_install_the_frame(tmp_path, monkeypatch):
    service = _fixture(tmp_path, SID)
    old = _marker(service)
    atomic_json(old, {'assets': {'nameplate': {'extension': 'webm'}}})
    (old.parent / 'nameplate.webm').write_bytes(VIDEO)
    def handler(r):
        if str(r.url).startswith(EQUIPPED):
            return httpx.Response(200, json={'response': EQUIPMENT})
        if str(r.url) == WEBM:
            return httpx.Response(503)
        return httpx.Response(200, content=BODIES[str(r.url)])
    _mock(monkeypatch, handler)
    refresh_one_cosmetics(service)
    meta = _metadata(service)
    assert meta['status'] == 'partial'
    assert meta['assets']['frame']['animated']
    assert (old.parent / 'nameplate.webm').read_bytes() == VIDEO


def test_bad_web_key_does_not_trigger_xml_or_expose_secrets(tmp_path, monkeypatch):
    service = _fixture(tmp_path, SID)
    key = 'synthetic-test'
    calls = []
    def handler(r):
        calls.append(str(r.url).split('?')[0])
        if str(r.url).startswith(EQUIPPED):
            return httpx.Response(200, json={'response': {}})
        return httpx.Response(403, text='not authorized ' + key)
    _mock(monkeypatch, handler)
    refresh_one_cosmetics(service, api_key=key)
    assert calls == [EQUIPPED, SUMMARIES]
    assert _metadata(service)['skipped'] == {'avatar': 'HTTP 403'}
    assert key not in _marker(service).read_text()


def test_stale_or_other_player_summary_cannot_be_used_as_this_players_avatar():
    response = {'response': {'players': [{'steamid': THIRD, 'avatarfull': PLAIN},
                                         {'steamid': SID, 'avatarfull': 'https://example.com/avatar.jpg'}]}}
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=response))) as client:
        assert summary_avatar_urls([SID], client, 'synthetic') == {}
        with pytest.raises(ValueError):
            summary_avatar_urls([SID]*101, client, 'synthetic')


def test_unavailable_equipment_preserves_existing_media_and_checks_once_a_day(tmp_path, monkeypatch, clock):
    service = _fixture(tmp_path, SID)
    folder = _marker(service).parent
    atomic_json(_marker(service), {'assets': {'avatar': {'extension': 'gif', 'animated': True}}})
    (folder / 'avatar.gif').write_bytes(GIF)
    calls = []
    def handler(r):
        calls.append(str(r.url))
        return httpx.Response(503)
    _mock(monkeypatch, handler)
    refresh_one_cosmetics(service)
    clock.current += timedelta(hours=23)
    refresh_one_cosmetics(Service(tmp_path))
    assert len(calls) == 1 and _metadata(service)['status'] == 'failed'
    assert public_assets(service.data, SID)['avatar'].endswith('avatar.gif')
    assert (folder / 'avatar.gif').read_bytes() == GIF
    clock.current += timedelta(hours=1)
    refresh_one_cosmetics(service)
    assert len(calls) == 2


def test_unavailable_equipment_can_still_supply_first_plain_avatar(tmp_path, monkeypatch):
    service = _fixture(tmp_path, SID)

    def handler(r):
        if str(r.url).startswith(EQUIPPED):
            return httpx.Response(503)
        if str(r.url) == f'https://steamcommunity.com/profiles/{SID}/?xml=1':
            return httpx.Response(200, text=f'<profile><steamID64>{SID}</steamID64><avatarFull>{PLAIN}</avatarFull></profile>')
        assert str(r.url) == PLAIN
        return httpx.Response(200, content=JPEG)

    _mock(monkeypatch, handler)
    refresh_one_cosmetics(service)
    assert _metadata(service)['status'] == 'partial'
    assert _metadata(service)['skipped'] == {'equipment': 'HTTP 503'}
    assert (service.data / 'avatars' / f'{SID}.jpg').read_bytes() == JPEG
