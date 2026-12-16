"""回填当前选用解析的武器统计与道具边车；默认预览，--apply 备份后写入。

不改 AI 输入、原报告、原始 Demo、蛆或十局快照。执行前停止 worker。
"""
import argparse
from datetime import datetime, timezone
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from scripts._selected_runs import run_backfill
from scripts.backfill_weapons import plan_run as plan_weapons
from scripts._selected_runs import verified_demo
from scripts.backfill_utility import EVENT_TABLES, utility_for_run
from cs2_coach.service import atomic_json, read
from cs2_coach.utility_traces import SIDECAR
from cs2_coach.weapons import POLICY


def plan_run(run, manifest):
    demo_evidence = verified_demo(run, manifest)
    result, replacements = plan_weapons(run, manifest, demo_evidence=demo_evidence)
    skipped = [(run / 'coaching_features.json', result['skip'])] if result['skip'] else []
    demo, reason = demo_evidence
    target = run / SIDECAR
    counts = manifest.get('event_counts') or {}
    if demo is None:
        skipped.append((target, reason))
    elif not all((run / name).is_file() for name in ('match.json', 'players.json')) or any(
            counts.get(name, {}).get('saved', 0) > 0 and not (run / 'events' / f'{name}.parquet').is_file()
            for name in EVENT_TABLES):
        skipped.append((target, '缺少道具计算所需的已保存解析证据'))
    else:
        utility, reason = utility_for_run(run, {})
        if utility is None:
            skipped.append((target, reason))
        elif not target.is_file() or read(target) != utility:
            replacements[SIDECAR] = utility
    return {'changed': [run / name for name in replacements], 'skipped': skipped}, replacements


def repair(data, apply=False):
    data = Path(data).resolve()
    archive = data / 'archive' / ('review-repair-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ'))
    results = run_backfill(data, apply, archive, plan_run)
    changed = [str(path.relative_to(data)) for row in results for path in row['changed']]
    skipped = [f'{path.relative_to(data)}：{reason}' for row in results for path, reason in row['skipped']]
    if apply and changed:
        atomic_json(archive / 'manifest.json', {'changed': changed, 'skipped': skipped, 'policy': POLICY['version']})
    return {'changed': len(changed), 'skipped': skipped, 'archive': str(archive) if apply and changed else None}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path, default=Path('data'))
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    try:
        print(repair(args.data_dir, args.apply))
    except BlockingIOError:
        parser.error('worker 或比赛正在运行，请先停止 worker 再回填；不要删除锁文件')
