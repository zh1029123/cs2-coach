import json
import httpx
import pytest
from cs2_coach.presentation import match_time, sort_matches, download_avatar


def test_time_is_explicit_and_sorts_by_match_not_import(tmp_path):
    job={'id':'a','filename':'test.dem','imported_at':'2026-12-01'}
    assert match_time(tmp_path,job)['started_at'] is None
    (tmp_path/'reference').mkdir()
    path=tmp_path/'reference/match_times.json'
    path.write_text(json.dumps({'a':{'started_at':'2026-09-10T23:10:00+08:00'}}))
    result=match_time(tmp_path,job)
    assert result['started_at']=='2026-09-10T15:10:00+00:00'
    assert result['match_date']=='2026-09-10'
    path.write_text(json.dumps({'a':{'date':'2026-08-15'}}))
    partial=match_time(tmp_path,job)
    assert partial['started_at'] is None and partial['time_precision']=='date'
    items=[{'id':'a',**result},{'id':'b',**partial},{'id':'c','match_date':None}]
    assert [m['id'] for m in sort_matches(items[::-1])]==['a','b','c']
    path.write_text(json.dumps({'a':{'started_at':'2026-09-10T23:10:00'}}))
    assert match_time(tmp_path,job)['time_status']=='invalid'


def test_avatar_identity_host_and_content_checks():
    sid='76561198000001001'
    def handler(request):
        if request.url.host=='steamcommunity.com':
            return httpx.Response(200,text=f'<profile><steamID64>{sid}</steamID64><avatarFull>https://avatars.fastly.steamstatic.com/test.jpg</avatarFull></profile>')
        return httpx.Response(200,content=b'\xff\xd8\xfftest')
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert download_avatar(sid,client).startswith(b'\xff\xd8\xff')
    for xml in [f'<profile><steamID64>{sid}</steamID64><avatarFull>http://127.0.0.1/secret</avatarFull></profile>', '<profile><steamID64>wrong</steamID64></profile>']:
        with httpx.Client(transport=httpx.MockTransport(lambda r:httpx.Response(200,text=xml))) as client:
            with pytest.raises(ValueError): download_avatar(sid,client)


def test_sort_falls_back_to_import_time_without_changing_match_time():
    items = [
        {'id': 'known', 'match_date': '2026-09-10', 'started_at': None, 'imported_at': '2026-09-15T00:00:00Z'},
        {'id': 'fallback', 'match_date': None, 'started_at': None, 'imported_at': '2026-09-11T00:00:00Z'},
        {'id': 'old', 'match_date': '2026-08-15', 'started_at': None},
    ]
    assert [m['id'] for m in sort_matches(items)] == ['fallback', 'known', 'old']
    assert items[1]['started_at'] is None


@pytest.mark.parametrize('suffix', ['.dem', '.zip', '-1.ZIP'])
def test_5e_filename_time_uses_shanghai_date_even_after_midnight(tmp_path, suffix):
    job = {'id': 'a', 'filename': 'g161-20261115004641000000000_de_mirage' + suffix,
           'imported_at': '2026-11-15T09:00:00Z'}
    assert match_time(tmp_path, job) == {
        'started_at': '2026-11-14T16:46:41+00:00', 'match_date': '2026-11-15',
        'time_precision': 'second', 'time_status': 'available', 'time_source': '5e_filename',
    }


def test_manual_time_overrides_5e_filename(tmp_path):
    stem = 'g161-20261114213419000000000_de_mirage'
    job = {'id': 'a', 'filename': stem + '.zip'}
    (tmp_path / 'reference').mkdir()
    path = tmp_path / 'reference/match_times.json'
    path.write_text(json.dumps({'a': {'date': '2026-11-13'}, stem: {'date': '2026-11-12'}}))
    assert match_time(tmp_path, job)['match_date'] == '2026-11-13'
    assert match_time(tmp_path, job)['time_source'] == 'user_supplied'
    path.write_text(json.dumps({stem: {'date': '2026-11-12'}}))
    assert match_time(tmp_path, job)['match_date'] == '2026-11-12'


@pytest.mark.parametrize(('filename', 'status'), [
    ('g161-20261131213419000000000_de_mirage.dem', 'invalid'),
    ('g161-20261114213419000000000_de_mirage.rar', 'missing'),
    ('ordinary-20261114213419000000000_de_mirage.dem', 'missing'),
])
def test_5e_filename_time_requires_known_format_and_valid_date(tmp_path, filename, status):
    result = match_time(tmp_path, {'id': 'a', 'filename': filename})
    assert result['time_status'] == status and result['started_at'] is None
