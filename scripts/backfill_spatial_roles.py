"""补算同队位置证据：默认预览，--apply 才读取 Demo 并写入，不调用 AI。"""
import argparse
from contextlib import nullcontext
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import sys
import tempfile

PROJECT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT / 'src'), str(PROJECT)]

import pyarrow as pa
import pyarrow.parquet as pq
from cs2_coach.inputs import sha256
from cs2_coach.parser import Decoder
from cs2_coach.service import read
from cs2_coach.storage import atomic_json, file_lock
from cs2_coach.spatial_roles import SIDECAR, extract_positions
from scripts._selected_runs import complete_event_stream, selected_run


def backfill(project, limit=None, *, data_dir=None, apply_changes=False):
    data = Path(data_dir).resolve() if data_dir is not None else Path(project).resolve() / 'data'
    archive = data / 'archive' / ('spatial-backfill-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ'))
    processed = 0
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
                    print(json.dumps({'status': 'skipped', 'reason': '缺少完整下包事件'}, ensure_ascii=False), flush=True)
                    continue
                if apply_changes:
                    saved_demo = manifest.get('demo_path')
                    if not saved_demo or not Path(saved_demo).is_file():
                        print(json.dumps({'status': 'skipped', 'reason': '本机没有该场原始 Demo'}, ensure_ascii=False),
                              flush=True)
                        continue
                    demo = Path(saved_demo)
                    if sha256(demo) != match_id:
                        raise ValueError('原始 Demo 哈希与比赛不符')
                    match, roster = (read(run / f'{key}.json') for key in ('match', 'roster'))
                    ids = {p['steamid'] for p in roster['players']}
                    def rows(name):
                        file = run / name
                        return pq.read_table(file).to_pylist() if file.exists() else []
                    plants = rows('events/bomb_planted.parquet')
                    if not complete_event_stream(manifest, 'bomb_planted', len(plants)):
                        print(json.dumps({'status': 'skipped', 'reason': '保存的下包事件数量与清单不一致'}, ensure_ascii=False), flush=True)
                        continue
                    result, positions = extract_positions(Decoder(demo), match['rounds'],
                        rows('events/player_death.parquet'), plants, ids)
                    result.update(source_demo_sha256=match_id, parsed_run=run.name)
                    raw = run / 'role_positions_v2.parquet'
                    if raw.exists():
                        backup = archive / raw.relative_to(data)
                        backup.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(raw, backup)
                    with tempfile.NamedTemporaryFile(dir=run, suffix='.parquet.tmp', delete=False) as stream:
                        temporary = Path(stream.name)
                    try:
                        pq.write_table(pa.Table.from_pylist(positions), temporary)
                        temporary.replace(raw)
                    finally:
                        temporary.unlink(missing_ok=True)
                    atomic_json(run / SIDECAR, result)
                processed += 1
                print(json.dumps({'match': match_id, 'status': 'complete' if apply_changes else 'planned'}), flush=True)
                if limit is not None and processed >= limit:
                    break
    return processed


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', type=Path, default=Path.cwd())
    parser.add_argument('--data-dir', type=Path)
    parser.add_argument('--limit', type=int)
    parser.add_argument('--apply', action='store_true', help='写入；默认只预览')
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error('--limit 必须大于 0')
    try:
        backfill(args.project, args.limit, data_dir=args.data_dir, apply_changes=args.apply)
    except BlockingIOError:
        parser.error('worker 或比赛正在运行，请先停止 worker 再回填；不要删除锁文件')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
