"""Regenerate README screenshots with the real frontend and local synthetic fixtures.

Run from the checkout with uv run --locked --with playwright python scripts/capture_readme.py.
No listening socket or running server is required. See docs/public-release.md for setup.
"""
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright

from cs2_coach import blocks, heatmap, scores
from cs2_coach.web import create_app

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / 'src/cs2_coach/static'
OUT = ROOT / 'docs/screenshots'
ROSTER = [f'7656119800000000{n}' for n in range(1, 6)]
SID = ROSTER[0]
# Map, score, Rating. These are display fixtures, not a scoring model.
GAMES = [
    ('mirage', 13, 9, 1.12), ('dust2', 8, 13, .87), ('ancient', 10, 13, .93),
    ('inferno', 13, 7, 1.26), ('nuke', 7, 13, .92), ('mirage', 13, 8, 1.05),
    ('anubis', 9, 13, .74), ('inferno', 12, 12, 1.11), ('mirage', 11, 13, 1.22),
    ('dust2', 13, 6, 1.03), ('ancient', 13, 11, 1.17), ('mirage', 9, 13, .89),
    ('nuke', 13, 10, 1.32), ('inferno', 13, 8, 1.41), ('ancient', 6, 13, .81),
    ('anubis', 13, 10, 1.04), ('dust2', 11, 13, 1.12), ('mirage', 13, 11, 1.27),
    ('inferno', 13, 6, 1.16), ('mirage', 9, 13, .97), ('ancient', 11, 13, 1.03),
    ('dust2', 13, 10, 1.14), ('mirage', 13, 7, 1.34), ('inferno', 10, 13, .96),
    ('anubis', 13, 11, 1.10), ('nuke', 9, 13, .83), ('ancient', 13, 9, 1.22),
    ('mirage', 13, 10, 1.43), ('inferno', 11, 13, 1.08), ('dust2', 13, 7, 1.31),
]
ORDER = 28
MVP_GAMES = {13, 14, 23, 28, 30}


def fixtures():
    """One fictional season. Use the site's aggregation and formatting across all views."""
    matches, rows = [], []
    for i, (name, ours, theirs, rating) in enumerate(GAMES, 1):
        rounds = ours + theirs
        teams = [{'tracked_steamids': ROSTER, 'score': ours}, {'score': theirs}]
        game = {'map_name': 'de_' + name, 'round_count': rounds, 'teams': teams}
        start = datetime(2026, 5, 8, 20, 15) + timedelta(days=(i - 1) // 3 * 2, minutes=(i - 1) % 3 * 52 + i % 7)
        match = {'match': game, 'id': f'{i:064x}', 'started_at': start.isoformat() + '+08:00',
                 'account_steamid': SID, 'status': 'complete', 'mvp_steamids': [SID] if i in MVP_GAMES else []}
        k, d = round(rounds * rating * .67), round(rounds * (1.06 - rating * .37))
        adr, rws = 23 + 53 * rating, 10 * rating + (1 if ours > theirs else -1)
        if i == ORDER:
            k, d, adr, rws = 23, 14, 96.2, 15.32
        damage = round(rounds * adr)
        stats = {'k': k, 'd': d, 'a': 6, 'adr': damage / rounds, 'rounds_played': rounds, 'damage': damage,
                 'local_rating': {'value': rating}, 'rws': {'value': rws}}
        match['players'] = [{'steamid': SID, 'name': '小满', 'status': 'complete', 'stats': stats}]
        feature = {'headshot_rate': scores.ratio(round(k * (.50 - i / 400)), k),
                   'opening_duel_win_rate': scores.ratio(i % 4 + int(i > 10), 5),
                   'clutches_by_size': {'1v1': scores.ratio(int(i % 3 == 1), 1),
                                        '1v2': scores.ratio(int(i % 7 == 0), int(i % 2 == 0 or i % 7 == 0))}}
        rows.append({'match_id': match['id'], 'stats': stats, 'outcome': scores.tracked_outcome(game),
                     'features': feature})
        matches.append(match)
    segments = blocks.build_blocks(list(zip(matches, rows)))
    summary = scores.team_totals(matches)
    profile = {'name': '小满', 'steamid': SID, 'matches': matches[::-1], 'totals': scores.player_totals(rows),
               'mvp_count': sum(b['honors']['mvp'] for b in segments), 'blocks': segments,
               'trends': scores.trend_series(rows), 'heat': example_map(matches, summary)}
    chosen = matches[ORDER - 1]
    player = chosen['players'][0]
    report = {
        'summary': '赢下这场你拿了 23 杀，但有一分更值得回看。第 18 回合，你没拿击杀，靠两次助攻帮队伍追平。',
        'strengths': [{'title': '一起拿下追平的一分', 'detail': '第 18 回合你拿了两次助攻。'}],
        'improvements': [{'title': '开局的两次脱节', 'detail': '第 7 和第 11 回合你都是本队第一个出局的人。'}],
        'coordination': {'summary': '第 18 回合两次助攻，比分回到 9 比 9。'},
        'cases': [{'title': '两次助攻，比分扳平', 'evidence_id': 'r18',
                   'observation': '你打了 84 点伤害，两次都是队友收尾。拿下这一分，比分追到 9 比 9。'}],
        'training': [{'title': '回看配合', 'exercise': '和队友一起回看第 18 回合。'}],
    }
    evidence = {'r18': {'round': 18, 'label': '第 18 回合', 'unit': 'round', 'score_before': [8, 9], 'won': True,
                        'data': {'k': 0, 'd': 0, 'a': 2, 'live_damage': 84}}}
    single = {'match': chosen, 'player': player, 'stats': player['stats'], 'features': rows[ORDER - 1]['features'],
              'analysis': {'status': 'complete', 'report': report, 'evidence': evidence}}
    return {'/api/matches': matches[::-1], '/api/summary': summary,
            f'/api/players/{SID}': profile, f"/api/matches/{chosen['id']}/players/{SID}": single}


def example_map(matches, summary):
    rand = Random(20)
    areas = [('BombsiteA', .535, .752), ('BombsiteB', .223, .285), ('Middle', .566, .457),
             ('Connector', .5, .563), ('Apartments', .335, .184), ('ARamp', .69, .639),
             ('CTSpawn', .316, .684), ('TopofMid', .683, .465), ('PalaceInterior', .742, .774),
             ('Arch', .386, .278), ('Middle', .467, .445), ('BombsiteB', .199, .375),
             ('BombsiteA', .58, .681), ('Underpass', .451, .351)]
    points = []
    for match in matches:
        if match['match']['map_name'] != 'de_mirage':
            continue
        for kind, field in [('kill', 'k'), ('death', 'd')]:
            for _ in range(match['players'][0]['stats'][field]):
                place, x, y = rand.choices(areas, weights=[14, 10, 8, 8, 9, 12, 4, 6, 3, 6, 5, 4, 4, 5])[0]
                points.append({'kind': kind, 'place': place, 'layer': 'all', 'side': rand.choice(['ct', 't']),
                               'x': rand.gauss(x, .017), 'y': rand.gauss(y, .014)})
    heat = heatmap.player_heat([{'heat': {'map_name': 'de_mirage', 'points': points}}],
                               heatmap.available_radars(STATIC), heatmap.radar_crops(STATIC))
    # Other tabs only need the map names. Never load a private movement-derived background.
    heat['maps'].extend({'map_name': m['map_name']} for m in summary['maps']
                        if m['map_name'] != 'de_mirage')
    return heat


COVER = '''<!doctype html><meta charset="UTF-8">
<style>
body{margin:0;overflow:hidden;background:#0c2133;display:flex;height:100vh;align-items:center;justify-content:center;gap:38px}
body:before,body:after{content:"";position:absolute;inset:0;z-index:-1}
body:before{background:#102b42 url("http://testserver/static/maps/radar/de_mirage.webp") 50% 50%/115% auto no-repeat;
            opacity:.38;filter:grayscale(1) brightness(1.6);mix-blend-mode:luminosity}
body:after{background:linear-gradient(113deg,#06152496,transparent 46%,#1f6d8b50),
            linear-gradient(90deg,#90bbcf17 1px,transparent 1px) 50% 50% /48px 48px,
            linear-gradient(#90bbcf17 1px,transparent 1px) 50% 50% /48px 48px}
iframe{border:1px solid #8295a6;border-radius:16px;box-shadow:0 22px 42px #061a2c66}
iframe+iframe{border:7px solid #0b1921;border-radius:34px;outline:1px solid #95a5b2}
</style>
<iframe width="974" height="808" src="http://testserver/#/matches"></iframe>
<iframe width="390" height="875" src="http://testserver/#/players/$player"></iframe>'''


def capture(folder, browser):
    data = folder / 'data'
    (data / 'reference').mkdir(parents=True)
    (data / 'roster.json').write_text(json.dumps({'known_steamids': ROSTER}))
    (data / 'reference/team.json').write_text(json.dumps({'name': 'CS2 Coach', 'caption': '固定队比赛记录'}))
    payload, errors, images = fixtures(), [], {}

    def respond(route):
        req = route.request
        url = urlsplit(req.url)
        if req.method == 'GET' and url.netloc == 'testserver':
            if url.path in payload:
                return route.fulfill(json=payload[url.path])
            if url.path == '/' or (url.path.startswith('/static/') and not url.path.startswith('/static/maps/heat/')):
                response = client.get(url.path)
                if response.status_code == 200:
                    return route.fulfill(body=response.content, content_type=response.headers['content-type'])
        errors.append(req.url)
        route.abort()

    def page_at(width, height, scale=1):
        page = browser.new_page(viewport={'width': width, 'height': height}, locale='zh-CN',
                                reduced_motion='reduce', device_scale_factor=scale, service_workers='block')
        page.set_default_timeout(6000)
        page.route('**/*', respond)
        page.on('pageerror', lambda e: errors.append(str(e)))
        return page

    def ready(frame):
        frame.evaluate('document.fonts.ready')
        # The map strip can clip lazy thumbnails inside the phone viewport.
        frame.evaluate('''Promise.all([...document.images].map(img => {
            img.loading = 'eager';
            return img.decode();
        }))''')

    with TestClient(create_app(folder, worker=False)) as client:
        cover = page_at(1512, 972)
        cover.set_content(COVER.replace('$player', SID))
        home, phone = cover.frames[1:]
        home.locator('.match-card').first.wait_for()
        phone.locator('[data-heat-kind=all]').click()
        phone.locator('#heat-card').evaluate('e => window.scrollTo(0, e.offsetTop - 20)')
        for frame in (home, phone):
            ready(frame)
        images['overview'] = cover.screenshot(animations='disabled')
        cover.close()

        page = page_at(390, 782, 1.5)
        page.goto('http://testserver/#/matches')
        page.locator('.match-card').first.wait_for()
        ready(page)
        images['matches-mobile'] = page.screenshot(animations='disabled')

        page.set_viewport_size({'width': 974, 'height': 1170})
        page.goto('http://testserver/#/players/' + SID)
        page.locator('[data-heat-kind=all]').click()
        page.locator('.heat-details summary').click()
        page.locator('[data-heat-spot="0"]').click()
        page.mouse.move(0, 0)
        ready(page)
        images['mirage'] = page.locator('#heat-card').screenshot(animations='disabled')

        page.set_viewport_size({'width': 880, 'height': 920})
        chart = page.locator('#trend-card [role=slider]')
        chart.press('End')
        for _ in range(len(GAMES) - ORDER):
            chart.press('ArrowLeft')
        chart.blur()
        assert f'第 {ORDER} 场' in page.locator('#trend-reading').inner_text()
        images['trend'] = page.locator('#trend-card').screenshot(animations='disabled')

        page.set_viewport_size({'width': 390, 'height': 806})
        page.locator('#trend-card').evaluate('e => e.scrollIntoView({block: "center"})')
        images['trend-mobile'] = page.locator('#trend-card').screenshot(animations='disabled')
        page.locator('[data-compare]').click()
        page.locator('[data-pick-slot="0"]').click()
        page.locator('.block-pill[data-index="1"]').click()
        page.locator('#block-section').evaluate('e => window.scrollTo(0, e.offsetTop - 12)')
        page.mouse.move(0, 0)
        images['comparison'] = page.screenshot(animations='disabled')
        page.locator('#trend-match-report').click()
        page.locator('[data-report-target=cases]').click()
        page.locator('.case summary').first.click()
        page.mouse.move(0, 0)
        page.locator('.review-hero').evaluate('e => window.scrollTo(0, e.offsetTop - 18)')
        assert '第 18 回合' in page.locator('.case[open] .evidence-box').inner_text()
        images['review'] = page.screenshot(animations='disabled')
        page.close()
    if errors:
        raise RuntimeError(errors)
    OUT.mkdir(parents=True, exist_ok=True)
    for name, content in images.items():
        (OUT / f'{name}.png').write_bytes(content)
        print(f'{name}.png  {len(content):,} bytes')


if __name__ == '__main__':
    with TemporaryDirectory() as folder, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv('CHROMIUM'))
        capture(Path(folder), browser)
        browser.close()
