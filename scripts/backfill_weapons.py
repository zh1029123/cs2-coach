"""给历史解析结果补算常用武器数据。

只回填当前选用的已校验解析。用保存的交火事件及原 Demo 中的阵亡前武器和视野证据重建，
原有文件先写入备份。缺少重建所需证据时保留现有统计。

Usage:
    uv run --locked python scripts/backfill_weapons.py            # 只报告
    uv run --locked python scripts/backfill_weapons.py --apply    # 写入并备份
    uv run --locked python scripts/backfill_weapons.py --apply --force
"""

import argparse
from datetime import datetime, timezone
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT / "src"), str(PROJECT)]

import pyarrow.parquet as pq  # noqa: E402

from cs2_coach.analysis import score_credit  # noqa: E402
from cs2_coach.features import build_shots  # noqa: E402
from cs2_coach.inputs import ValidationError  # noqa: E402
from cs2_coach.parser import Decoder  # noqa: E402
from cs2_coach.service import read  # noqa: E402
from cs2_coach.weapon_usage import attach_usage, death_key  # noqa: E402
from cs2_coach.weapons import POLICY, derive_weapons, live, sightings, spotted_requests, ttk_windows  # noqa: E402
from scripts._selected_runs import read_parse_document, run_backfill, verified_demo  # noqa: E402


def saved_events(run, manifest, name):
    saved = (manifest.get("event_counts") or {}).get(name, {}).get("saved")
    path = run / "events" / f"{name}.parquet"
    if not path.is_file():
        return [] if saved == 0 else None
    rows = pq.read_table(path).to_pylist()
    return rows if saved is None or saved == len(rows) else None


def weapons_for_run(run, manifest, features, demo_evidence=None):
    ids = {row["steamid"] for row in read(run / "players.json") if row.get("status") == "present"}
    events = {name: saved_events(run, manifest, name) for name in ("player_death", "player_hurt", "weapon_fire")}
    if any(rows is None for rows in events.values()):
        return None, "保存的击杀、伤害或开火事件不完整"
    coverage = [(source or {}).get("weapon_fire_event_available")
                for source in (features.get("coverage"), manifest.get("feature_coverage"))]
    if any(value is False for value in coverage) or (not events["weapon_fire"] and not any(
            value is True for value in coverage)):
        return None, "缺少可靠的开火事件覆盖"
    deaths, hurts = events["player_death"], events["player_hurt"]
    shots, unmatched = build_shots(events, ids)
    economy = {row["steamid"]: row.get("economy_by_round") for row in features["players"]}
    windows = ttk_windows(deaths, ids)
    own_deaths = [event for event in deaths if live(event) and event.get("user_steamid") in ids
                  and score_credit(event, "user") and not event.get("user_bot_takeover")]
    sightings_by_kill = {}
    states = {}
    if windows or own_deaths:
        demo, reason = verified_demo(run, manifest) if demo_evidence is None else demo_evidence
        if demo is None:
            return None, reason
        decoder = Decoder(demo)
        if windows:
            sightings_by_kill = sightings(windows, decoder.spotted_masks(spotted_requests(windows)))
        if own_deaths:
            states = decoder.death_active_weapons(own_deaths, ids)
            if any(states.get(death_key(event)) is None for event in own_deaths):
                return None, "阵亡前实际持枪记录不完整"
    try:
        payload = derive_weapons(deaths, hurts, shots, economy, ids, sightings_by_kill=sightings_by_kill,
                                 unmatched_hits=unmatched)
    except ValidationError as exc:
        return None, str(exc)
    return attach_usage(payload, deaths, hurts, shots, ids, states, True), None


def plan_run(run, manifest, force=False, *, demo_evidence=None):
    result = {"run": run, "updated": 0, "weapons": 0, "skip": None, "pending": False}
    features_path = run / "coaching_features.json"
    if not (features_path.is_file() and (run / "players.json").is_file()):
        return {**result, "skip": "解析玩家或特征文件缺失"}, {}
    features = read_parse_document(run, "coaching_features.json")
    if features is None:
        return {**result, "skip": "选手特征与所选解析归属不一致"}, {}
    data, reason = weapons_for_run(run, manifest, features, demo_evidence)
    if data is None:
        return {**result, "skip": reason}, {}
    for row in features["players"]:
        calculated = data["players"].get(row["steamid"])
        if calculated is None:
            continue
        updates = {"weapons": calculated["weapons"], "weapon_policy_version": POLICY["version"],
                   "weapon_coverage": calculated["coverage"]}
        if force or any(row.get(key) != value for key, value in updates.items()):
            row.update(updates)
            result["updated"] += 1
            result["weapons"] += len(updates["weapons"])
    if result["updated"] or features.get("weapon_policy") != POLICY and data["players"]:
        features["weapon_policy"] = POLICY
        result["pending"] = True
        return result, {"coaching_features.json": features}
    return result, {}


def backfill(data_dir, apply_changes, force=False):
    data = Path(data_dir).resolve()
    archive = data / "archive" / f"weapons-backfill-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}"
    results = run_backfill(data, apply_changes, archive, lambda run, manifest: plan_run(run, manifest, force))
    return results, archive, [(row["run"], row["skip"]) for row in results if row["skip"]]


def main(argv=None):
    parser = argparse.ArgumentParser(description="给历史解析结果补算常用武器数据")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--apply", action="store_true", help="写入（默认只预览）")
    parser.add_argument("--force", action="store_true", help="已有数据也重算")
    args = parser.parse_args(argv)
    try:
        results, archive, skipped = backfill(args.data_dir, args.apply, args.force)
    except BlockingIOError:
        parser.error("worker 或比赛正在运行，请先停止 worker 再回填；不要删除锁文件")
    pending = [row for row in results if row["pending"]]
    print(f"解析运行目录 {len(results)} 个，需要补算 {len(pending)} 个，覆盖 {sum(r['weapons'] for r in pending)} 条武器记录")
    if skipped:
        print(f"跳过 {len(skipped)} 个：" + "、".join(f"{run.name}（{reason}）" for run, reason in skipped[:5])
              + ("…" if len(skipped) > 5 else ""))
    for row in pending[:8]:
        print(f"  {row['run'].name}  {row['updated']} 人 / {row['weapons']} 条")
    if len(pending) > 8:
        print(f"  … 其余 {len(pending) - 8} 个")
    print("已写入并备份到 " + str(archive) if args.apply and pending else "（预览，未写入）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
