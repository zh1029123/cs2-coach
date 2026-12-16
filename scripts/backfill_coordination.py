"""补算历史队友配合证据：默认预览，--apply 才写入，--apply --force 先备份再重算。

只读已保存的同队位置和事件，不重新解析 Demo、不调用 AI。
"""
import argparse
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
import shutil
import sys
import time

PROJECT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT / 'src'), str(PROJECT)]

import pyarrow.parquet as pq
from cs2_coach.coordination import SIDECAR, derive_coordination
from cs2_coach.service import read
from cs2_coach.storage import atomic_json, file_lock
from scripts._selected_runs import complete_event_stream, read_parse_document, selected_run

EVENTS = ('player_death', 'player_hurt', 'player_blind', 'bomb_planted')


def load_run(run):
    document = read_parse_document(run, 'coaching_features.json')
    if document is None:
        raise ValueError('选手特征与所选解析归属不一致')
    positions = pq.read_table(run / 'role_positions_v2.parquet').to_pylist()
    rounds = read(run / 'match.json')['rounds']
    events = {}
    for name in EVENTS:
        path = run / 'events' / f'{name}.parquet'
        events[name] = pq.read_table(path).to_pylist() if path.exists() else []
    ids = [row['steamid'] for row in read(run / 'players.json') if row.get('status') == 'present']
    return positions, rounds, events, document['players'], ids


def backfill(data_dir, apply_changes=False, *, force=False, limit=None):
    data = Path(data_dir).resolve()
    archive = data / 'archive' / ('coordination-backfill-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ'))
    done = skipped = failed = 0
    with file_lock(data / 'service/worker.lock', blocking=False) if apply_changes else nullcontext():
        for path in sorted((data / 'service/matches').glob('*.json')):
            try:
                with file_lock(data / 'service/locks' / f'{path.stem}.lock', blocking=False) if apply_changes else nullcontext():
                    job = read(path)
                    selected = selected_run(data, path)
                    if selected is None:
                        continue
                    run, manifest = selected
                    target = run / SIDECAR
                    if target.exists() and not force:
                        skipped += 1
                        continue
                    if not (run / 'role_positions_v2.parquet').exists():
                        skipped += 1
                        print(f"跳过（无位置数据）：{job.get('filename', path.stem)}")
                        continue
                    started = time.monotonic()
                    if not complete_event_stream(manifest, 'bomb_planted'):
                        skipped += 1
                        print('跳过（缺少完整下包事件）')
                        continue
                    if apply_changes:
                        positions, rounds, events, features, ids = load_run(run)
                        if not complete_event_stream(manifest, 'bomb_planted', len(events['bomb_planted'])):
                            skipped += 1
                            print('跳过（保存的下包事件数量与清单不一致）')
                            continue
                        complete_deaths = complete_event_stream(manifest, 'player_death', len(events['player_death']))
                        result = derive_coordination(positions, rounds, events['player_hurt'], events['player_death'],
                            events['player_blind'], events['bomb_planted'], features, ids, complete_deaths=complete_deaths)
                        result.update(source_demo_sha256=job['id'], parsed_run=run.name)
                        if target.exists():
                            backup = archive / target.relative_to(data)
                            backup.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(target, backup)
                        atomic_json(target, result)
                    done += 1
                    print(f"{'完成' if apply_changes else '预览'} {job.get('filename', path.stem)} {time.monotonic() - started:5.1f}s")
            except BlockingIOError:
                raise
            except Exception as exc:
                failed += 1
                print(f'失败 {path.stem}: {type(exc).__name__}: {exc}')
            if limit is not None and done >= limit:
                break
    print(f"\n{'完成' if apply_changes else '计划'} {done} 场，跳过 {skipped} 场，失败 {failed} 场")
    return 0 if not failed else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path, default=Path('data'))
    parser.add_argument('--limit', type=int)
    parser.add_argument('--force', action='store_true', help='已有侧车也重算；写入仍需 --apply')
    parser.add_argument('--apply', action='store_true', help='写入；默认只预览')
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error('--limit 必须大于 0')
    try:
        return backfill(args.data_dir, args.apply, force=args.force, limit=args.limit)
    except BlockingIOError:
        parser.error('worker 或比赛正在运行，请先停止 worker 再回填；不要删除锁文件')


if __name__ == '__main__':
    raise SystemExit(main())
