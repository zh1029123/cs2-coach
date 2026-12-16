import json
from pathlib import Path

import httpx
import pytest

from cs2_coach.cosmetics import (MEDIA_TYPES, account_id, asset_url, collect, download_asset,
                                 parse_miniprofile, parse_profile, public_assets, retry_delay, steam_client)

SID = '76561198000001001'
FRAME = 'https://shared.fastly.steamstatic.com/community_assets/images/items/2695270/c16abf65.png'
FRAME_STATIC = 'https://shared.fastly.steamstatic.com/community_assets/images/items/2695270/625df58d.png'
AVATAR = 'https://shared.fastly.steamstatic.com/community_assets/images/items/3186040/27ad3e07.gif'
AVATAR_STATIC = 'https://shared.fastly.steamstatic.com/community_assets/images/items/3186040/f7239a89.jpg'
WEBM = 'https://shared.fastly.steamstatic.com/community_assets/images/items/579720/4ccb0ad7.webm'
MP4 = 'https://shared.fastly.steamstatic.com/community_assets/images/items/579720/e7471198.mp4'

PROFILE = f'''<html><body><script>var g_rgProfileData = {{"steamid":"{SID}"}};</script>
<div class="playerAvatarAutoSizeInner">
  <div class="profile_avatar_frame"><picture>
    <source media="(prefers-reduced-motion: reduce)" srcset="{FRAME_STATIC}"></source>
    <source srcset="{FRAME}"></source>
    <img src="{FRAME}"></picture></div>
  <picture>
    <source media="(prefers-reduced-motion: reduce)" srcset="{AVATAR_STATIC}"></source>
    <img srcset="{AVATAR}"></picture>
</div></body></html>'''

MINIPROFILE = f'''<div class="miniprofile_container">
  <div class="miniprofile_nameplatecontainer">
    <video class="miniprofile_nameplate" playsinline autoplay muted loop>
      <source src="{WEBM}" type="video/webm"><source src="{MP4}" type="video/mp4"></video></div>
  <div class="playersection_avatar_frame"><img src="{FRAME}"></div>
  <div class="playersection_avatar border_color_offline"><img src="{AVATAR}"></div>
</div>'''


def test_account_id_conversion():
    assert account_id(SID) == 39735273


def test_parse_profile_and_miniprofile_keep_animated_sources():
    profile = parse_profile(PROFILE, SID)
    assert profile['avatar'] == (AVATAR, AVATAR_STATIC)
    assert profile['frame'] == (FRAME, FRAME_STATIC)
    mini = parse_miniprofile(MINIPROFILE)
    assert mini['nameplate'] == {'webm': WEBM, 'mp4': MP4}
    assert mini['frame'] == FRAME and mini['avatar'] == AVATAR


def test_parse_profile_rejects_other_identity():
    with pytest.raises(ValueError):
        parse_profile(PROFILE, '76561198000000000')
    with pytest.raises(ValueError):
        parse_profile('<html>no profile data</html>', SID)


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


def test_collect_downloads_every_available_asset():
    png = b'\x89PNG\r\n\x1a\n' + b'\x00' * 16
    jpg = b'\xff\xd8\xff' + b'\x00' * 16
    gif = b'GIF89a' + b'\x00' * 16
    webm = b'\x1a\x45\xdf\xa3' + b'\x00' * 16
    mp4 = b'\x00\x00\x00\x18ftypmp42' + b'\x00' * 16
    pages = {f'/profiles/{SID}': PROFILE, f'/miniprofile/{account_id(SID)}': MINIPROFILE}
    bodies = {FRAME: png, FRAME_STATIC: png, AVATAR: gif, AVATAR_STATIC: jpg, WEBM: webm, MP4: mp4}

    def handler(request):
        if request.url.path in pages:
            return httpx.Response(200, text=pages[request.url.path])
        return httpx.Response(200, content=bodies[str(request.url)])

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assets = collect(SID, client)
    assert set(assets) == {'avatar', 'avatar-static', 'frame', 'frame-static', 'nameplate'}
    assert assets['avatar']['mime'] == 'image/gif' and assets['avatar']['animated'] is True
    assert assets['frame']['bytes'] == len(png) and assets['nameplate']['extension'] == 'webm'


def test_collect_keeps_profile_assets_when_miniprofile_is_rate_limited():
    """迷你资料页被限流时（实测走加速器会 500/429），头像和头像框仍然要保存下来。"""
    png = b'\x89PNG\r\n\x1a\n' + b'\x00' * 16
    jpg = b'\xff\xd8\xff' + b'\x00' * 16
    gif = b'GIF89a' + b'\x00' * 16

    def handler(request):
        path = request.url.path
        if path == f'/profiles/{SID}':
            return httpx.Response(200, text=PROFILE)
        if path.startswith('/miniprofile/'):
            return httpx.Response(500, text='oops')
        return httpx.Response(200, content=gif if path.endswith('.gif') else jpg if path.endswith('.jpg') else png)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assets = collect(SID, client)
    assert set(assets) == {'avatar', 'avatar-static', 'frame', 'frame-static'}
    assert 'nameplate' not in assets


def test_every_player_is_refreshed_at_most_once_a_day():
    """被限流或失败都不再反复重试：统一等一天。"""
    assert retry_delay('complete') == 86400
    assert retry_delay('throttled') == 86400
    assert retry_delay('failed') == 86400
    assert retry_delay('partial') == 86400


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


def test_refresh_is_throttled_between_players(tmp_path, monkeypatch):
    import cs2_coach.cosmetics as cosmetics
    from cs2_coach.service import Service, atomic_json

    service = Service(tmp_path, data_dir=tmp_path)
    key = 'a' * 64
    atomic_json(service.job_path(key), {'id': key, 'status': 'complete',
                                       'players': [{'steamid': SID, 'status': 'complete'}]})

    calls = []

    def fake_collect(sid, client, report=None):
        calls.append(sid)
        raise RuntimeError('blocked in test')

    monkeypatch.setattr(cosmetics, 'collect', fake_collect)
    cosmetics.refresh_one_cosmetics(service)
    cosmetics.refresh_one_cosmetics(service)  # 20s 间隔内不再发起请求
    assert calls == [SID]
    marker = json.loads((tmp_path / 'cosmetics' / SID / 'meta.json').read_text(encoding='utf-8'))
    assert marker['status'] == 'failed' and marker['assets'] == {}


def test_refresh_skips_teammates_outside_the_roster(tmp_path, monkeypatch):
    import cs2_coach.cosmetics as cosmetics
    from cs2_coach.presentation import refresh_one_avatar
    from cs2_coach.service import Service, atomic_json

    service = Service(tmp_path, data_dir=tmp_path)
    key = 'a' * 64
    atomic_json(service.job_path(key), {'id': key, 'status': 'complete', 'players': [
        {'steamid': SID, 'status': 'complete'},
        {'steamid': '76561198000000009', 'status': 'teammate'},
        {'steamid': '76561198000000010', 'status': 'absent'}]})
    calls = []
    monkeypatch.setattr(cosmetics, 'collect', lambda sid, client, report=None: calls.append(('cosmetics', sid)) or {})
    monkeypatch.setattr('cs2_coach.presentation.download_avatar', lambda sid, client: calls.append(('avatar', sid)) or b'\xff\xd8\xff')

    cosmetics.refresh_one_cosmetics(service)
    refresh_one_avatar(service)
    assert [sid for _, sid in calls] == [SID, SID]   # 两个任务都只处理名单内玩家
