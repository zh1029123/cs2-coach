"""Reparse only verified retained demos into an independent recovery workspace."""

import argparse
import concurrent.futures as cf
import json
from pathlib import Path
import sys

PROJECT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT / 'src'), str(PROJECT)]

from cs2_coach.inputs import sha256
from cs2_coach.pipeline import run
from cs2_coach.storage import atomic_text
from scripts._selected_runs import selected_run
from scripts.recover_archived_metrics import load, recovery_roster, verify_reparse


def failed(match_id, error):
    return {'key': match_id, 'valid': False, 'error': str(error)[:250]}


def task(job_path, data, workspace):
    match_id = job_path.stem
    try:
        selected = selected_run(data, job_path)
        if selected is None:
            raise ValueError('当前选用解析未通过校验或不归属该比赛')
        archived, manifest = selected
        if ((manifest.get('source') or {}).get('demo_sha256') != match_id
                or manifest.get('run_id', archived.name) != archived.name):
            raise ValueError('当前选用解析的 Demo 摘要或运行不一致')
        source = Path(load(job_path)['demo_path'])
        if (not source.is_relative_to(data / 'demos') or source.resolve() != source
                or source.suffix.lower() != '.dem' or sha256(source) != match_id):
            raise ValueError('保留 Demo 与当前选用解析的来源摘要不一致')
        _, _, known = recovery_roster(archived, manifest, match_id)
        output_data = workspace / 'data'
        seeds = workspace / 'seeds'
        destinations = (seeds, output_data / 'parsed' / match_id, output_data / 'reports' / match_id)
        if any(path.resolve() != path for path in destinations):
            raise ValueError('重解析输出目录须留在独立工作目录内')
        seed = seeds / f'{match_id}.csv'
        atomic_text(seed, 'steamid\n' + '\n'.join(known) + '\n')
        parsed = run(source, seed_csv=seed, data_dir=output_data)
        output = Path(parsed['output'])
        verify_reparse(output, archived, match_id, workspace)
        return {'key': match_id, 'valid': True, 'out': str(output), 'elapsed': parsed['elapsed_seconds']}
    except Exception as exc:
        return failed(match_id, exc)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', type=Path, required=True)
    parser.add_argument('--workspace', type=Path, required=True)
    args = parser.parse_args(argv)
    project, workspace = args.project.resolve(), args.workspace.resolve()
    if project == workspace or project in workspace.parents or workspace in project.parents:
        parser.error('恢复工作目录须与线上项目分离')
    data = project / 'data'
    jobs = []
    for path in (data / 'service/matches').glob('*.json'):
        try:
            job = load(path)
            if job.get('demo_path') and job.get('parsed') and Path(job['demo_path']).is_file():
                imported_at = job.get('imported_at')
                jobs.append((imported_at if isinstance(imported_at, str) else '', path))
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            print(json.dumps(failed(path.stem, exc), ensure_ascii=False), flush=True)
    jobs.sort(reverse=True)
    with cf.ProcessPoolExecutor(max_workers=2) as pool:
        futures = {pool.submit(task, path, data, workspace): path.stem for _, path in jobs}
        for future in cf.as_completed(futures):
            try:
                result = future.result()
            except Exception as exc:
                result = failed(futures[future], exc)
            print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
