"""First run, existing private installations and concurrent roster edits."""

import base64
import io
import json
import threading
from unittest.mock import Mock

from fastapi.testclient import TestClient
from PIL import Image, PngImagePlugin
import pytest

from cs2_coach import identities, team
from cs2_coach.inputs import append_roster, effective_roster, read_csv
from cs2_coach.service import Service, read
from cs2_coach.storage import atomic_json
from cs2_coach.web import create_app


A, B = '76561198000000001', '76561198000000002'
URL = '/api/team/settings'
AUTH = {'X-Coach-Token': 't' * 64}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv('COACH_ADMIN_TOKEN', AUTH['X-Coach-Token'])
    monkeypatch.setenv('COACH_AUTO_ANALYSIS', '0')
    monkeypatch.setenv('COACH_ANALYSIS_PROVIDER', 'openai')
    monkeypatch.setenv('OPENAI_API_KEY', '')
    with TestClient(create_app(tmp_path, worker=False), headers=AUTH, client=('127.0.0.1', 50000)) as c:
        yield c


def form(state, ids=(A,), **kwargs):
    return {**{key: state[key] for key in team.DEFAULTS}, 'revision': state['revision'],
            'members': [{'steamid': sid} for sid in ids], **kwargs}


def test_first_run_and_protected_settings(client, monkeypatch):
    for method in ['get', 'put']:
        call = getattr(client, method)
        assert call(URL, headers={'X-Coach-Token': ''}).status_code == 401
        assert call(URL, headers={'X-Coach-Token': 'wrong'}).status_code == 401
        assert call(URL, headers={'host': 'coach.example.org'}).status_code == 403
    assert 'data-setup="needed"' in client.get('/').text
    assert client.get('/team-logo.png').status_code == 404
    assert not client.get('/api/upload/config').json()['roster_ready']
    result = client.get(URL)
    assert result.headers['cache-control'] == 'no-store'
    state = result.json()
    assert not state['members'] and not state['api_configured'] and not state['auto_analysis']
    assert AUTH['X-Coach-Token'] not in result.text
    assert client.put(URL, json=None).status_code == 400
    assert client.put(URL, content=b'x' * (team.MAX_REQUEST+1)).status_code == 413
    assert client.put(URL, json={**form(state), 'api_key': 'not-accepted'}).status_code == 400
    monkeypatch.setenv('COACH_ADMIN_TOKEN', '')
    assert client.put(URL, json=form(state)).status_code == 401


def test_settings_need_a_local_peer_and_local_host(client):
    with TestClient(client.app, headers=AUTH, client=('unknown', 50001)) as remote:
        assert remote.get(URL).status_code == 403
        assert 'data-local="no"' in remote.get('/').text


def test_header_is_escaped_and_roster_is_not_public(client):
    state = client.get(URL).json()
    proposal = form(state, name='Blue & <Sky>', caption='"><i>Hi</i>', accent='jade',
                    members=[{'steamid': A, 'display_name': '合成队员'}, {'steamid': B}])
    result = client.put(URL, json=proposal)
    assert result.status_code == 200
    assert result.headers['cache-control'] == 'no-store'
    changed = result.json()
    assert changed['members'][0]['display_name'] == '合成队员'
    data = client.app.state.service.data
    assert effective_roster(data) == [A, B]
    assert identities.display_names(data) == {A: '合成队员'}
    for path in ('/', '/static/index.html'):
        page = client.get(path).text
        assert 'Blue &amp; &lt;Sky&gt;' in page and '<i>Hi' not in page
        assert 'data-accent="jade"' in page and 'data-setup="ready"' in page
        assert all(secret not in page for secret in (A, B, '合成队员', AUTH['X-Coach-Token']))
    assert client.get('/api/upload/config').json()['roster_ready']
    assert not list(client.app.state.service.jobs())
    assert client.put(URL, json=proposal).status_code == 409
    assert client.put(URL, json=form(changed, [B])).status_code == 200
    assert effective_roster(data) == [B]
    assert identities.display_names(data) == {A: '合成队员'}


@pytest.mark.parametrize('change', [
    {'name': ' '}, {'name': 'a' * 33}, {'logo_fit': 'custom'}, {'caption': 'a\nb'},
    {'accent': 'red'}, {'members': []}, {'members': [{'steamid': int(A)}]},
    {'members': [{'steamid': A}, {'steamid': A}]}, {'members': [{'steamid': '1'*17}]},
    {'logo': base64.b64encode(b'<svg></svg>').decode()}, {'logo': 'data:image/png,abc'},
    {'logo': 'a'*1_500_000}, {'members': [{'steamid': A, 'display_name': []}]},
])
def test_invalid_configuration_does_not_write_any_files(client, change):
    state = client.get(URL).json()
    assert client.put(URL, json=form(state, **change)).status_code == 400
    assert client.get(URL).json() == state


def test_logo_is_reencoded_resized_and_can_be_removed(client):
    buffer = io.BytesIO()
    info = PngImagePlugin.PngInfo()
    info.add_text('Comment', 'private metadata')
    Image.new('RGB', (800, 400), 'blue').save(buffer, format='PNG', pnginfo=info)
    state = client.get(URL).json()
    result = client.put(URL, json=form(state, logo=base64.b64encode(buffer.getvalue()).decode()))
    brand = result.json()
    assert 'logo' not in brand and brand['logo_url'] in client.get('/').text
    response = client.get(brand['logo_url'])
    assert response.headers['content-type'] == 'image/png'
    assert b'private metadata' not in response.content
    assert Image.open(io.BytesIO(response.content)).size == (640, 320)
    assert client.put(URL, json=form(brand, logo=None)).status_code == 200
    assert client.get('/team-logo.png').status_code == 404


def test_preserve_csv_columns_legacy_aliases_and_unrelated_names(client):
    data = client.app.state.service.data
    ref = data / 'reference'
    ref.mkdir(exist_ok=True)
    seed, config = ref / 'steamid.csv', ref / 'identities.json'
    seed.write_bytes(('steamid,note\r\n' + A + ',old\r\n').encode('utf-8-sig'))
    atomic_json(config, {'aliases': {A: B}, 'display_names': {B: '原名'}, 'extension': 5})
    original = seed.read_bytes()
    state = client.get(URL).json()
    assert state['members'] == [{'steamid': A, 'identity': B, 'display_name': '原名'}]
    new_names = [{'steamid': A, 'display_name': '名字'}]
    saved = client.put(URL, json=form(state, members=new_names)).json()
    assert seed.read_bytes() == original
    assert read(config) == {'aliases': {A: B}, 'display_names': {B: '名字'}, 'extension': 5}
    assert client.put(URL, json=form(saved, members=new_names + [{'steamid': B}])).status_code == 400
    update = form(saved, members=new_names + [{'steamid': B, 'display_name': '名字'}])
    assert client.put(URL, json=update).status_code == 200
    assert read_csv(seed, {'steamid'}) == [{'steamid': A, 'note': 'old'}, {'steamid': B, 'note': ''}]
    assert (data / 'archive/team' / saved['revision'] / seed.name).read_bytes() == original


def test_concurrent_add_and_merge_invalidate_open_form(client):
    data = client.app.state.service.data
    state = client.get(URL).json()
    append_roster(data / 'reference/steamid.csv', A)
    assert client.put(URL, json=form(state, [B])).status_code == 409
    current = client.get(URL).json()
    identities.merge(data, A, B, '队员乙')
    assert client.put(URL, json=form(current)).status_code == 409
    assert effective_roster(data) == [A] and identities.load(data) == {A: B}


@pytest.mark.parametrize('after_replace', [False, True])
def test_preserve_legacy_list_and_rollback_when_roster_write_fails(client, monkeypatch, after_replace):
    data = client.app.state.service.data
    atomic_json(data / 'roster.json', {'known_steamids': [A]})
    state = client.get(URL).json()
    assert state['members'][0]['steamid'] == A
    first = client.put(URL, json=form(state)).json()
    previous = team.atomic_text

    def fail_last_write(path, text):
        if path.name == 'steamid.csv':
            if after_replace:
                previous(path, text)
            raise OSError('full')
        previous(path, text)
    monkeypatch.setattr(team, 'atomic_text', fail_last_write)
    changes = form(first, name='Test', members=[{'steamid': B, 'display_name': '名字'}])
    assert client.put(URL, json=changes).status_code == 409
    assert client.get(URL).json() == first
    assert read(data / 'roster.json') == {'known_steamids': [A]}


def test_new_instance_does_not_request_ai_or_steam_and_keeps_early_upload(tmp_path, monkeypatch):
    for key in ('COACH_AUTO_ANALYSIS', 'COACH_STEAM_ASSETS'):
        monkeypatch.delenv(key, raising=False)
    service = Service(tmp_path, quiet_seconds=0)
    assert service.auto_analysis()  # Compatibility with existing installations.
    (tmp_path / '.env').write_text('COACH_AUTO_ANALYSIS=0\nCOACH_STEAM_ASSETS=0\n')
    demo = service.data / 'demos' / 'test.dem'
    demo.write_bytes(b'PBDEMS2\0fixture')
    service.prepare_jobs()
    service.prepare_jobs()
    assert not list(service.jobs())
    append_roster(service.data / 'reference/steamid.csv', A)
    monkeypatch.setattr(service, 'process', Mock())
    service.prepare_jobs()
    service.prepare_jobs()
    job, = service.jobs()
    assert job['analysis_mode'] == 'parse_only'
    avatar = Mock()
    monkeypatch.setattr('cs2_coach.service.refresh_one_avatar', avatar)
    monkeypatch.setattr('cs2_coach.service.refresh_one_cosmetics', avatar)
    service.analysis_cycle(threading.Event())
    avatar.assert_not_called()
    (tmp_path / '.env').write_text('COACH_AUTO_ANALYSIS=1\n')
    other = demo.with_name('next.dem')
    other.write_bytes(b'PBDEMS2\0next')
    service.ingest(other)
    assert {item['filename']: item['analysis_mode'] for item in service.jobs()} == {
        'test.dem': 'parse_only', 'next.dem': 'analyze'}
