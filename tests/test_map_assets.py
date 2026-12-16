import json
from pathlib import Path
import subprocess
import sys

import pyarrow as pa
import pyarrow.parquet as pq

from cs2_coach.inputs import sha256
from cs2_coach.storage import atomic_json
from scripts import extract_map_radars


def test_official_extraction_uses_overview_name_and_keeps_layers(tmp_path, monkeypatch):
    vpk, cli = tmp_path / 'pak01_dir.vpk', tmp_path / 'mock-source2viewer'
    vpk.touch()
    cli.touch()
    out, static = tmp_path / 'png', tmp_path / 'webp'
    calls = []

    def run_cli(executable, args):
        assert executable == cli
        assert args[:2] == ['-i', str(vpk)]
        folder = args[-1]
        calls.append(('-l' in args, folder))
        if '-l' in args:
            return folder + 'example'
        exported = Path(args[args.index('-o') + 1])
        exported.mkdir()
        if folder == extract_map_radars.RADAR_FOLDER:
            for name, contents in [('de_nuke_radar_psd.png', b'old art'),
                                   ('de_nuke_v2_radar_psd.png', b'new art'),
                                   ('de_nuke_v2_lower_radar_psd.png', b'lower art')]:
                (exported / name).write_bytes(contents)
        else:
            (exported / 'de_nuke.txt').write_text('"material" "overviews/de_nuke_v2_radar"\n'
                                                  '"pos_x" "-3453"\n"pos_y" "2887"\n"scale" "7.0"\n')

    monkeypatch.setattr(extract_map_radars, 'run_cli', run_cli)
    converted = []
    monkeypatch.setattr(extract_map_radars, 'convert', lambda images, target: converted.append((images, target)))
    args = ['extract_map_radars', '--vpk-dir', str(tmp_path), '--cli', str(cli), '--out-dir', str(out),
            '--static-dir', str(static)]
    monkeypatch.setattr(sys, 'argv', args)
    assert extract_map_radars.main() == 0
    assert not out.exists() and not static.exists()
    assert all(listing for listing, _ in calls)

    monkeypatch.setattr(sys, 'argv', [*args, '--apply'])
    assert extract_map_radars.main() == 0
    assert (out / 'de_nuke.png').read_bytes() == b'new art'
    assert (out / 'de_nuke_lower.png').read_bytes() == b'lower art'
    coordinates = json.loads((out / 'overview_transforms.json').read_bytes())
    assert coordinates['de_nuke'] == {'material': 'overviews/de_nuke_v2_radar',
                                     'pos_x': -3453.0, 'pos_y': 2887.0, 'scale': 7.0}
    assert converted == [(out, static)]


def test_local_background_preview_does_not_require_pillow(tmp_path):
    script = Path(__file__).resolve().parents[1] / 'scripts/build_map_backgrounds.py'
    driver = ('import runpy, sys\n'
              'sys.modules["PIL"] = None\n'
              'sys.argv = sys.argv[1:]\n'
              'runpy.run_path(sys.argv[0], run_name="__main__")\n')
    result = subprocess.run([sys.executable, '-c', driver, str(script), '--data-dir', str(tmp_path),
                             '--out-dir', str(tmp_path / 'out')], capture_output=True, text=True, check=True)
    assert '预览，未写出' in result.stdout
    assert not (tmp_path / 'out').exists()


def test_local_background_uses_selected_verified_team_run(tmp_path, monkeypatch):
    from scripts import build_map_backgrounds

    sid, opponent = '76561198000000001', '76561198000000002'
    demo = tmp_path / 'one.dem'
    demo.write_bytes(b'PBDEMS2\0synthetic')
    match_id = sha256(demo)
    selected = tmp_path / 'parsed' / match_id / '001-selected'
    wrong = selected.with_name('002-unselected')
    for run, map_name in ((selected, 'de_dust2'), (wrong, 'de_nuke')):
        atomic_json(run / 'manifest.json', {'status': 'complete', 'source': {'demo_sha256': match_id},
                    'validation_status': 'no_unexplained_differences', 'demo_path': str(demo)})
        atomic_json(run / 'match.json', {'map_name': map_name,
                                         'rounds': [{'round': 1, 'freeze_end_tick': 64, 'end_tick': 128}]})
        atomic_json(run / 'players.json', [{'steamid': sid, 'status': 'present'}])
        atomic_json(run / 'coaching_features.json', {'players': [{'steamid': sid}]})
        (run / 'events').mkdir()
        for name, tick in [('round_freeze_end', 64), ('round_end', 128)]:
            pq.write_table(pa.Table.from_pylist([{'analysis_round': 1, 'tick': tick}]),
                           run / 'events' / f'{name}.parquet')
    atomic_json(tmp_path / 'service/matches' / f'{match_id}.json', {'id': match_id, 'parsed': str(selected)})

    origin = build_map_backgrounds.MAP_DATA['de_dust2']
    far_edge = origin['scale'] * build_map_backgrounds.RADAR_SIZE

    class Decoder:
        def __init__(self, _):
            pass

        def positions(self, requests):
            assert requests == {sid: {64, 96}}
            return [{'steamid': sid, 'tick': 64, 'X': 0, 'Y': 0},
                    {'steamid': sid, 'tick': 96, 'X': origin['pos_x'] + far_edge,
                     'Y': origin['pos_y'] - far_edge},
                    {'steamid': opponent, 'tick': 64, 'X': 0, 'Y': 0}]

    monkeypatch.setattr(build_map_backgrounds, 'Decoder', Decoder)
    density, stats = build_map_backgrounds.collect(tmp_path, {})
    assert set(density) == {'de_dust2'}
    assert sum(density['de_dust2'].values()) == 2
    assert density['de_dust2'][(1023, 1023)] == 1
    assert stats == {'match:de_dust2': 1}


def test_default_map_preview_releases_previous_match_decoders(tmp_path, monkeypatch):
    from weakref import WeakSet
    from scripts import build_map_backgrounds

    sid = '76561198000000001'
    for n in range(4):
        demo = tmp_path / f'demo-{n}.dem'
        demo.write_bytes(f'synthetic demo {n}'.encode())
        key = sha256(demo)
        run = tmp_path / 'parsed' / key / 'selected'
        atomic_json(tmp_path / 'service/matches' / f'{key}.json', {'id': key, 'parsed': str(run)})
        atomic_json(run / 'manifest.json', {'status': 'complete', 'source': {'demo_sha256': key},
                    'validation_status': 'no_unexplained_differences', 'demo_path': str(demo)})
        atomic_json(run / 'match.json', {'map_name': 'de_nuke', 'rounds': [{'freeze_end_tick': 64, 'end_tick': 96}]})
        atomic_json(run / 'players.json', [{'steamid': sid, 'status': 'present'}])
    opened, alive = [], WeakSet()

    class Decoder:
        def __init__(self, _):
            alive.add(self)

        def positions(self, requests):
            opened.append(len(alive))
            return []

    monkeypatch.setattr(build_map_backgrounds, 'Decoder', Decoder)
    monkeypatch.setattr(sys, 'argv', ['build_map_backgrounds.py', '--data-dir', str(tmp_path)])
    assert build_map_backgrounds.main() == 0
    assert opened == [1, 1, 1, 1]
