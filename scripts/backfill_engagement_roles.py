"""补算接战证据：默认预览，--apply 才写入，不调用 AI。"""
import argparse
from contextlib import nullcontext
import json
from pathlib import Path
import sys

PROJECT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT / 'src'), str(PROJECT)]

import pyarrow.parquet as pq
from cs2_coach.engagement_roles import SIDECAR, derive_engagements
from cs2_coach.service import read
from cs2_coach.storage import atomic_json, file_lock
from scripts._selected_runs import complete_event_stream, selected_run


def backfill(data_dir, apply_changes=False):
    data = Path(data_dir).resolve()
    completed = 0
    with file_lock(data / 'service/worker.lock', blocking=False) if apply_changes else nullcontext():
        for path in sorted((data / 'service/matches').glob('*.json')):
            with file_lock(data / 'service/locks' / f'{path.stem}.lock', blocking=False) if apply_changes else nullcontext():
                selected = selected_run(data, path)
                if selected is None:
                    continue
                run, manifest = selected
                match_id = path.stem
                if (run / SIDECAR).exists():
                    continue
                if not complete_event_stream(manifest, 'bomb_planted'):
                    print(json.dumps({'match': match_id, 'status': 'missing_complete_plant_events'}))
                    continue
                if not apply_changes:
                    print(json.dumps({'match': match_id, 'status': 'planned'}))
                    continue
                # 空事件表不会生成 Parquet；没有伤害/死亡事件不是解析失败。
                positions = pq.read_table(run / 'role_positions_v2.parquet').to_pylist()
                def rows(name):
                    file = run / name
                    return pq.read_table(file).to_pylist() if file.exists() else []
                ids = {p['steamid'] for p in read(run / 'roster.json')['players']}
                plants = rows('events/bomb_planted.parquet')
                if not complete_event_stream(manifest, 'bomb_planted', len(plants)):
                    print(json.dumps({'match': match_id, 'status': 'incomplete_saved_plant_events'}))
                    continue
                result = derive_engagements(positions, read(run / 'match.json')['rounds'],
                    rows('events/player_hurt.parquet'), rows('events/player_death.parquet'),
                    plants, ids)
                result.update(source_demo_sha256=match_id, parsed_run=run.name)
                atomic_json(run / SIDECAR, result)
                completed += 1
                print(json.dumps({'match': match_id, 'status': 'complete'}), flush=True)
    return completed


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path, default=Path('data'))
    parser.add_argument('--apply', action='store_true', help='写入；默认只预览')
    args = parser.parse_args(argv)
    try:
        backfill(args.data_dir, args.apply)
    except BlockingIOError:
        parser.error('worker 或比赛正在运行，请先停止 worker 再回填；不要删除锁文件')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
