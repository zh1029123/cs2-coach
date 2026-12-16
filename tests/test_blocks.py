"""十局块：分块、排序、荣誉计数与冻结记录。"""

from pathlib import Path

import pytest

from cs2_coach import blocks
from cs2_coach.storage import atomic_json


def match(match_id, when, mvp=False, slump=False):
    return {'id': match_id, 'imported_at': f'2026-09-{when:02d}T10:00:00+00:00',
            'match': {'map_name': 'de_mirage'}, 'mvp_steamids': ['me'] if mvp else [],
            'slump': {'steamid': 'me'} if slump else None, 'account_steamid': 'me'}


def row(match_id, rating=1.1, outcome='win'):
    return {'match_id': match_id, 'outcome': outcome, 'features': {},
            'stats': {'local_rating': {'value': rating}, 'rws': {'value': 10.0}, 'adr': 80.0,
                      'rounds_played': 20, 'k': 20, 'd': 15, 'a': 5, 'damage': 1600.0}}


def build(count):
    pairs = [(match(f'm{i:02d}', i + 1), row(f'm{i:02d}')) for i in range(count)]
    return pairs


def test_only_full_blocks_and_chronological_order():
    pairs = build(23)
    pairs.reverse()                                   # 输入顺序打乱也不能改变分块
    result = blocks.build_blocks(pairs)
    assert [block['index'] for block in result] == [1, 2, 3]
    assert [block['complete'] for block in result] == [True, True, False]
    assert [block['matches'] for block in result] == [10, 10, 3]
    assert result[0]['match_ids'] == [f'm{i:02d}' for i in range(10)]
    assert result[2]['match_ids'] == ['m20', 'm21', 'm22']


def test_empty_history_has_no_blocks():
    assert blocks.build_blocks([]) == []


def test_matches_without_stats_do_not_fill_a_block():
    pairs = build(10)
    pairs.append((match('m99', 99), {'match_id': 'm99', 'stats': None, 'outcome': None, 'features': {}}))
    result = blocks.build_blocks(pairs)
    assert len(result) == 1 and result[0]['matches'] == 10


def test_totals_and_honors_are_summed_inside_the_block():
    pairs = [(match(f'm{i:02d}', i + 1, mvp=(i == 0), slump=(i == 1)), row(f'm{i:02d}', outcome='loss' if i % 2 else 'win'))
             for i in range(10)]
    block = blocks.build_blocks(pairs)[0]
    assert block['honors'] == {'mvp': 1, 'slump': 1}
    totals = block['totals']
    assert totals['matches'] == 10
    assert totals['results'] == {'win': 5, 'loss': 5, 'draw': 0}
    assert totals['rating']['value'] == 1.1
    assert totals['adr'] == {'numerator': 16000.0, 'denominator': 200, 'value': 80.0}
    assert block['detail'][0]['kd'] == round(20 / 15, 3)
    assert block['detail'][0]['mvp'] is True and block['detail'][1]['slump'] is True


def test_freeze_is_idempotent_and_annotate_marks_matching_blocks(tmp_path):
    service = type('S', (), {'data': tmp_path})()
    pairs = build(20)
    built = blocks.build_blocks(pairs)
    assert blocks.freeze(service, 'me', built) == [1, 2]
    assert blocks.freeze(service, 'me', built) == []          # 已冻结的块不重写
    saved = (tmp_path / 'blocks' / 'me' / 'block-001.json').read_text(encoding='utf-8')
    assert blocks.annotate(service, 'me', blocks.build_blocks(pairs))[0]['frozen'] is True
    # 块内比赛变了（例如补算了新纪录）就不再算冻结命中，避免拿旧结论当现在。
    changed = blocks.build_blocks([*pairs, (match('m20', 21), row('m20'))])
    assert blocks.annotate(service, 'me', changed)[0]['frozen'] is True
    moved = blocks.build_blocks(pairs[1:] + [(match('m20', 21), row('m20'))])
    assert blocks.annotate(service, 'me', moved)[0]['frozen'] is False
    assert saved.strip().startswith('{')


def test_period_is_null_without_confirmed_match_time():
    pairs = [(match(f'm{i:02d}', i + 1), row(f'm{i:02d}')) for i in range(10)]
    block = blocks.build_blocks(pairs)[0]
    assert block['period']['time_status'] == 'missing'
    assert block['period']['start'] is None


def test_frozen_block_shows_the_stored_values_not_the_live_recalculation(tmp_path):
    service = type('S', (), {'data': tmp_path})()
    pairs = build(10)
    blocks.freeze(service, 'me', blocks.build_blocks(pairs))
    recalculated = [(item, row(item['id'], rating=1.9)) for item, _ in pairs]
    block = blocks.annotate(service, 'me', blocks.build_blocks(recalculated))[0]
    assert block['frozen'] is True
    # 页面展示冻结值，实时重算值只在没有冻结记录时才用
    assert block['totals']['rating']['value'] == 1.1
    assert block['detail'][0]['rating'] == 1.1


def test_stats_version_change_makes_an_old_snapshot_stop_matching(tmp_path, monkeypatch):
    service = type('S', (), {'data': tmp_path})()
    pairs = build(10)
    blocks.freeze(service, 'me', blocks.build_blocks(pairs))
    monkeypatch.setattr(blocks, 'STATS_VERSION', blocks.STATS_VERSION + '-next')
    block = blocks.annotate(service, 'me', blocks.build_blocks(pairs))[0]
    assert block['frozen'] is False
    assert block['stats_version'] == blocks.STATS_VERSION


@pytest.mark.parametrize('version', ['blocks_stats_v3', 'blocks_stats_v4', 'blocks_stats_v5', 'blocks_stats_v6', 'blocks_stats_v7', 'blocks_stats_v8'])
def test_preserves_authentic_legacy_freezes_without_relabelling_or_overwriting(tmp_path, version):
    import json
    service = type('S', (), {'data': tmp_path})()
    pairs = build(10)
    built = blocks.build_blocks(pairs)
    blocks.freeze(service, 'me', built)
    path = tmp_path / 'blocks/me/block-001.json'
    saved = json.loads(path.read_text())
    saved.update(stats_version=version, rule='historical frozen definition',
                 fingerprint=blocks.fingerprint(built[0],stats_version=version))
    saved['totals']['rating']['value'] = .71
    path.write_text(json.dumps(saved))
    before = path.read_bytes()
    shown = blocks.annotate(service,'me',blocks.build_blocks(pairs))[0]
    assert shown['frozen'] and shown['frozen_legacy']
    assert shown['stats_version']==version and shown['totals']['rating']['value']==.71
    assert shown['rule']=='historical frozen definition'
    assert blocks.freeze(service,'me',blocks.build_blocks(pairs))==[]
    assert path.read_bytes()==before
    changed=blocks.build_blocks(pairs[1:]+[(match('other',25),row('other'))])
    assert blocks.annotate(service,'me',changed)[0]['frozen'] is False


def archived_windows(tmp_path):
    from tests.test_backfill_slump import make_jobs

    service = make_jobs(tmp_path, 30)
    account = '76561198000000001'
    ids = [f'{n:064x}' for n in range(30)]
    files = [Path(job['parsed']) / 'coaching_features.json' for job in service.jobs()]
    for path in files:
        atomic_json(path, {'players': [{'steamid': account}]})
    return service, account, ids, files


def test_missing_features_keep_three_fixed_windows_and_only_block_their_own(tmp_path, monkeypatch):
    service, account, ids, files = archived_windows(tmp_path)
    files[4].unlink()
    atomic_json(files[14], {'players': [{'steamid': '76561198000000002'}]})
    pairs = blocks.collect_pairs(service, account, include_features=False)
    assert [match['id'] for match, _ in pairs] == ids

    read_features = blocks.feature_rows
    read_ids = []

    def capture(root, match_id, cache):
        read_ids.append(match_id)
        return read_features(root, match_id, cache)

    monkeypatch.setattr(blocks, 'feature_rows', capture)
    ready = list(blocks.ready_blocks(pairs, trigger_match_id=ids[25]))
    assert [(block['index'], block['match_ids']) for block, _ in ready] == [(3, ids[20:])]
    assert read_ids == ids[20:]
    assert list(blocks.ready_blocks(pairs, only_match_ids={tuple(ids[:10])})) == []
    assert list(blocks.ready_blocks(pairs, only_match_ids={tuple(ids[10:20])})) == []
    assert blocks.freeze_for_identities(service, [account]) == {account: [3]}
    assert sorted(p.name for p in blocks.snapshot_dir(service, account).glob('*.json')) == ['block-003.json']

    atomic_json(files[4], {'players': [{'steamid': account}]})
    atomic_json(files[14], {'players': [{'steamid': account}]})
    ready = list(blocks.ready_blocks(pairs))
    assert [(block['index'], block['match_ids']) for block, _ in ready] == [
        (1, ids[:10]), (2, ids[10:20]), (3, ids[20:]),
    ]
    assert blocks.freeze_for_identities(service, [account]) == {account: [1, 2]}


def test_ready_window_rejects_explicitly_mismatched_feature_source(tmp_path):
    service, account, ids, files = archived_windows(tmp_path)
    atomic_json(files[1], {'source_demo_sha256': ids[0], 'players': [{'steamid': account}]})
    pairs = blocks.collect_pairs(service, account, include_features=False)
    with pytest.raises(ValueError, match='归属'):
        list(blocks.ready_blocks(pairs, trigger_match_id=ids[0]))
    assert list(blocks.ready_blocks(pairs, trigger_match_id=ids[25]))[0][0]['index'] == 3


@pytest.mark.parametrize('maintenance', [False, True])
def test_new_local_freeze_uses_same_selected_run_recovery_as_career(tmp_path, maintenance):
    from scripts import backfill_blocks
    from tests.test_backfill_slump import make_jobs
    from cs2_coach.scores import player_totals
    from cs2_coach.recovered_metrics import load_recovery, recovered_players, use_rating
    from cs2_coach.service import read

    service = make_jobs(tmp_path, 11)
    account = '76561198000000001'
    jobs = list(service.jobs())
    for job in jobs:
        atomic_json(Path(job['parsed']) / 'coaching_features.json', {'players': [{'steamid': account}]})
    for job in jobs[:2]:
        scores_path = Path(job['parsed']) / 'players.json'
        base = read(scores_path)
        base[0]['tracked'] = False
        atomic_json(scores_path, base)
    jobs[0]['players'][0]['status'] = 'teammate'
    atomic_json(service.job_path(jobs[0]['id']), jobs[0])
    before = {path: path.read_bytes() for job in jobs for path in
              (service.job_path(job['id']), Path(job['parsed']) / 'players.json')}
    rating = {'version': 'local_linear_v3', 'value': 1.5}
    atomic_json(service.data / 'reference/historical_metric_recovery.json', {'version': 1, 'matches': {
        job['id']: {'run': 'outdated' if index == 10 else Path(job['parsed']).name,
                    'players': {account: {'rating': rating}}}
        for index, job in enumerate(jobs)
    }})
    recovery = load_recovery(service.data)
    career_entries = [use_rating(service.public_job(job, include_reports=False),
                                 recovered_players(recovery, job['id'], job['parsed']))['players'][0] for job in jobs[1:]]
    career = player_totals(career_entries)['rating']

    if maintenance:
        assert backfill_blocks.main(['--data-dir', str(service.data)]) == 0
    else:
        assert blocks.freeze_for_identities(service, [account]) == {account: [1]}
    frozen = blocks.load_snapshots(service, account)[1]
    assert frozen['totals']['rating'] == career
    assert frozen['match_ids'] == [job['id'] for job in jobs[1:]]
    assert frozen['detail'][0]['account_steamid'] == account
    assert sum(entry['rating'] == 1.5 for entry in frozen['detail']) == 9
    report_pairs = blocks.collect_pairs(service, account, include_features=False)
    assert all(row['stats']['local_rating']['value'] == 1.0 for _, row in report_pairs)
    assert all(path.read_bytes() == expected for path, expected in before.items())
    assert blocks.freeze_for_identities(service, [account]) == {}
    assert blocks.load_snapshots(service, account)[1] == frozen

def test_frozen_api_keeps_slots_and_original_values_for_display_projection(tmp_path):
    import json
    from types import SimpleNamespace

    service = SimpleNamespace(data=tmp_path)
    pairs = build(10)
    blocks.freeze(service, 'me', blocks.build_blocks(pairs))
    path = tmp_path / 'blocks/me/block-001.json'
    saved = json.loads(path.read_text())
    saved['detail'][0]['rating'] = None
    saved['detail'][1].update(rating=None, account_steamid='other')
    saved['detail'][2]['rating'] = .8
    atomic_json(path, saved)
    before = path.read_bytes()
    projected, = blocks.annotate(service, 'me', blocks.build_blocks(pairs))
    assert [row['rating'] for row in projected['detail'][:3]] == [None, None, .8]
    assert projected['totals'] == saved['totals'] and path.read_bytes() == before
