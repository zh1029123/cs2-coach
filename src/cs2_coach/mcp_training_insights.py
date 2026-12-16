"""Read-only follow-up on saved coaching reports and formal round evidence."""

from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Literal

from .features import FEATURE_POLICY
from .mcp_evidence import (
    CASE_DENOMINATORS, CASES, _add_version_sample, _case_rows, _object, _round_source, _rounds,
    read_report, search_reports,
)
from .mcp_stats import (
    METRIC_RULES, SHANGHAI, _count_ratio, _identity, _map_key, _match_date,
    _participants, _time, resolve_player,
)
from .mcp_store import QueryStore

Metric = Literal["zero_damage_death", "opening_death_5s", "trade_kill_rate"]
METRICS = ("zero_damage_death", "opening_death_5s", "trade_kill_rate")
LABELS = {**CASES, "trade_kill_rate": "补枪击杀占比"}
TRADE = "trade_kill_rate"
# Archived 1.4 aggregates counted only trades with a uniquely attributable victim.
TRADE_POLICIES = {
    FEATURE_POLICY["version"]: (FEATURE_POLICY[TRADE], "trade_assignment_v2"),
    "1.5.1": (FEATURE_POLICY[TRADE], "trade_assignment_v2"),
    "1.5.0": (FEATURE_POLICY[TRADE], "trade_assignment_v2"),
    "1.4.0": ("Trade kills / live enemy kills. Re-kill the killer of a teammate within 5 s in the same round; "
              "nearest eligible earlier death matched one-to-one. Not opportunity conversion or positioning quality.",
              "legacy_unspecified"),
}
CASE_ACTIONS = {
    "zero_damage_death": "从第一次接触回看到阵亡，核对阵亡前是否开火、交战前是否有可用掩体。",
    "opening_death_5s": "从本人拿到首杀开始回看五秒，标记何时离开原交战位置，以及阵亡时是否仍暴露在原角度。",
    "trade_kill_rate": "回看队友阵亡与本人补枪之间的时间和站位，标记自己何时获得射击机会。",
}


def _check_last_n(last_n: int) -> None:
    if not 1 <= last_n <= 20:
        raise ValueError("last_n 须为 1 至 20")


def _time_range(job: dict) -> tuple[datetime, datetime] | None:
    day = _match_date(job)
    if day is None:
        return None
    metadata = _time(job)
    if metadata.get("time_status") not in (None, "available"):
        return None
    stamp = metadata.get("started_at")
    if stamp and metadata.get("time_precision") != "date":
        try:
            parsed = datetime.fromisoformat(stamp)
            start = parsed.astimezone(SHANGHAI) if parsed.tzinfo is not None else None
        except (ValueError, TypeError):
            start = None
        if start and start.date() == day:
            if metadata.get("time_precision") == "minute":
                start = start.replace(second=0, microsecond=0)
                return start, start + timedelta(seconds=59, microseconds=999999)
            return start, start
    return datetime.combine(day, time.min, SHANGHAI), datetime.combine(day, time.max, SHANGHAI)


def _player_jobs(store: QueryStore, identity: str, map_name: str | None) -> list[tuple[dict, str]]:
    rows = []
    for job in store.jobs():
        if map_name and _map_key(map_name) != _map_key(_object(job.get("match")).get("map_name")):
            continue
        account = next((row["steamid"] for row in _participants(job) if _identity(row) == identity), None)
        if account:
            rows.append((job, account))
    return rows


def _trade_sample(
    store: QueryStore, job: dict, parsed: Path, account: str, rounds: dict,
) -> tuple[int, int, list[dict], str] | None:
    data = _object(store.json(parsed / "coaching_features.json"))
    policy = _object(data.get("policy"))
    saved = TRADE_POLICIES.get(policy.get("version"))
    if not saved or policy.get(TRADE) != saved[0] or policy.get("trade_window_seconds") != FEATURE_POLICY["trade_window_seconds"]:
        return None
    feature = next((row for row in store.feature_rows(job) if row.get("steamid") == account), {})
    ratio = _count_ratio(_object(feature.get(TRADE)))
    if ratio is None or (ratio.get("version") and ratio["version"] != saved[1]):
        return None
    examples = []
    for trade in _object(feature.get("evidence")).get("trades") or []:
        if not isinstance(trade, dict) or trade.get("trader_steamid") != account:
            continue
        number = trade.get("round")
        if type(number) is int and number in rounds:
            examples.append({"round": number, "label": LABELS[TRADE]})
    return ratio["numerator"], ratio["denominator"], examples, saved[1]


def _samples(store: QueryStore, entries: list[tuple[dict, str]], metrics: tuple[str, ...]) -> dict:
    result = {
        key: {"numerator": None, "denominator": 0, "value": None, "matches_covered": 0,
              "matches_without_sample": 0, "unknown_samples": 0, "representative_rounds": []}
        for key in metrics
    }
    seen = {key: set() for key in metrics}
    for job, account in entries:
        parsed = store.parsed(job)
        rounds = _rounds(store, parsed) if parsed is not None else {}
        for key, pooled in result.items():
            if not rounds:
                pooled["matches_without_sample"] += 1
                continue
            if key == TRADE:
                sample = _trade_sample(store, job, parsed, account, rounds)
                if sample is None:
                    pooled["matches_without_sample"] += 1
                    continue
                count, covered, examples, version = sample
                unknown = 0
            else:
                examples, covered, unknown, _, version = _case_rows(store, job, parsed, account, rounds, None, key)
                count = len(examples)
            pooled["unknown_samples"] += unknown
            if not covered:
                pooled["matches_without_sample"] += 1
                continue
            if version:
                _add_version_sample(pooled.setdefault("versions", {}), version, count, covered)
            pooled["numerator"] = (pooled["numerator"] or 0) + count
            pooled["denominator"] += covered
            pooled["matches_covered"] += 1
            for example in examples:
                number = example["round"]
                marker = (job["id"], number)
                if marker not in seen[key] and len(pooled["representative_rounds"]) < 3:
                    seen[key].add(marker)
                    pooled["representative_rounds"].append({
                        **example, **_round_source(store, job, parsed, number),
                    })
    for pooled in result.values():
        if len(pooled.get("versions", {})) > 1:
            pooled.update(numerator=None, denominator=None, status="mixed_versions")
        elif pooled["denominator"]:
            pooled["value"] = pooled["numerator"] / pooled["denominator"]
    return result


def _report_source(report: dict) -> dict:
    return {key: report[key] for key in ("kind", "status", "reference", "link")}


def _suggestions(report: dict) -> list[dict]:
    body = report["report"]
    fields = (("training", "exercise"), ("cases", "suggestion")) if report["kind"] == "match" else (
        ("next_window", "detail"),
    )
    return [
        {"title": item.get("title"), "action": item[field], "check": item.get("next_match_check"),
         "trigger": item.get("trigger"), "evidence": item.get("evidence", [])}
        for section, field in fields for item in body.get(section, []) if item.get(field)
    ]


def track_report_advice(
    store: QueryStore, reference: str, metrics: list[Metric] | None = None,
    map_name: str | None = None, last_n: int = 10,
) -> dict:
    """用 search_reports 的版本绑定引用追踪复盘前后的可核实指标。
    metrics 可指定 zero_damage_death（无伤阵亡）、opening_death_5s（首杀后五秒内被敌人击杀）、
    trade_kill_rate（补枪击杀占比）。map_name 可限定前后使用同一地图，last_n 限每侧最多 1 至 20 场。
    单场以该比赛为界，十局在窗口首场前取前样本、末场后取后样本。输出比例变化和回合来源，不判定建议是否执行或奏效。
    """
    _check_last_n(last_n)
    if metrics is not None and (not metrics or not set(metrics) <= set(METRICS)):
        raise ValueError("请选择已支持的追踪指标")
    keys = tuple(dict.fromkeys(metrics)) if metrics is not None else METRICS
    report = read_report(store, reference)
    result = {"report": _report_source(report), "map_name": map_name, "match_limit_per_side": last_n}
    if report["report"] is None:
        return {**result, "status": "outdated", "limitations": [report["limitation"]], "metrics": {}}
    parts = report["reference"].split(":")
    identity = parts[2] if report["kind"] == "match" else parts[1]
    members = report["match_ids"] if report["kind"] == "cross" else [report["match_id"]]
    jobs = {job["id"]: job for job in store.jobs()}
    anchors = {mid: _time_range(jobs[mid]) for mid in members}
    missing = [mid for mid, bounds in anchors.items() if bounds is None]
    result["anchor_match_ids"] = members
    result["advice"] = _suggestions(report)[:5]
    if missing:
        return {**result, "status": "missing_anchor_dates", "missing_anchor_dates": missing, "metrics": {},
                "limitations": ["报告涉及的比赛缺少可信时间，无法确定追踪窗口。"]}
    start = min(bounds[0] for bounds in anchors.values())
    end = max(bounds[1] for bounds in anchors.values())
    before = []
    after = []
    excluded = {"missing_dates": 0, "overlapping_window": 0}
    for job, account in _player_jobs(store, identity, map_name):
        if job["id"] in anchors:
            continue
        bounds = _time_range(job)
        if bounds is None:
            excluded["missing_dates"] += 1
        elif bounds[1] < start:
            before.append((bounds[1], job, account))
        elif bounds[0] > end:
            after.append((bounds[0], job, account))
        else:
            excluded["overlapping_window"] += 1

    def sample_side(rows: list, reverse: bool) -> tuple[list, dict]:
        ordered = sorted(rows, key=lambda row: (row[0], row[1]["id"]), reverse=reverse)[:last_n]
        selected = [(job, account) for _, job, account in ordered]
        return [job["id"] for job, _ in selected], _samples(store, selected, keys)

    before_ids, before_stats = sample_side(before, True)
    after_ids, after_stats = sample_side(after, False)
    comparisons = {}
    for key in keys:
        early, late = before_stats[key], after_stats[key]
        first, second = early["value"], late["value"]
        versions = set(early.get("versions", {})) | set(late.get("versions", {}))
        comparable = first is not None and second is not None and len(versions) <= 1
        comparisons[key] = {
            "label": LABELS[key], "definition": METRIC_RULES[TRADE] if key == TRADE else CASE_DENOMINATORS[key],
            "unit": "ratio", "before": early, "after": late,
            "difference": second - first if comparable else None,
            "status": "mixed_versions" if len(versions) > 1 else "observed_change" if comparable else "insufficient_samples",
        }
    return {
        **result, "status": "available", "metrics": comparisons, "before_match_ids": before_ids,
        "after_match_ids": after_ids, "excluded_matches": excluded,
        "anchor_period": {"from": start.isoformat(), "through": end.isoformat(), "timezone": "Asia/Shanghai"},
        "limitations": [
            "按可信比赛时间排序，前后各取最靠近报告窗口的比赛，报告所属比赛和时间重叠的场次不计入。",
            "旧解析或事件不全的样本可能缺失。两侧分别合计分子和分母，样本量与对局条件可不同。",
            "建议为原报告摘录，指标为独立观察。比例变化不能证明建议已执行或产生效果。",
            "首杀后五秒内被敌人击杀只反映事件顺序。补枪占比以本人正式交战击杀为分母。",
            *([] if map_name else ["未限定地图，前后样本可能来自不同地图。"]),
        ],
    }


def build_review_plan(
    store: QueryStore, player: str, map_name: str | None = None, last_n: int = 10, limit: int = 5,
) -> dict:
    """按玩家和可选地图整理复盘训练清单，最近 1 至 20 场，最多 1 至 5 项。
    优先收录带当前正式回合引用的已保存报告建议，并用可核对回合补充观察任务。
    每项附比赛与回合来源，证据不足时可少于请求条数。
    """
    _check_last_n(last_n)
    if not 1 <= limit <= 5:
        raise ValueError("limit 须为 1 至 5")
    identity = resolve_player(store, player)
    selected = _player_jobs(store, identity, map_name)[:last_n]
    match_ids = {job["id"] for job, _ in selected}
    actions = []
    seen_text = set()
    seen_rounds = set()
    # Search in the authorized report view, then resolve references before exposing any recommendation.
    cursor = 0
    while match_ids and len(actions) < limit:
        page = search_reports(store, identity, kind="match", map_name=map_name, cursor=cursor, limit=50)
        for result in page["items"]:
            mid = result["match_id"]
            if mid not in match_ids:
                continue
            match_ids.remove(mid)
            if result["status"] == "outdated":
                continue
            report = read_report(store, result["reference"])
            for item in _suggestions(report):
                evidence = [row for row in item["evidence"] if row.get("reference", "").startswith("round:")
                            and row.get("match_id") == mid]
                if not evidence or item["action"] in seen_text:
                    continue
                seen_text.add(item["action"])
                seen_rounds.update((row["match_id"], row["round"]) for row in evidence)
                actions.append({**item, "evidence": evidence, "source": "已保存复盘建议", "report": _report_source(report)})
                if len(actions) >= limit:
                    break
            if len(actions) >= limit:
                break
        if page["next_cursor"] is None:
            break
        cursor = page["next_cursor"]
    if len(actions) < limit:
        metrics = _samples(store, selected, METRICS)
        for key, metric in metrics.items():
            example = next((row for row in metric["representative_rounds"]
                            if (row["match_id"], row["round"]) not in seen_rounds), None)
            if example is None:
                continue
            seen_rounds.add((example["match_id"], example["round"]))
            actions.append({"title": LABELS[key], "action": CASE_ACTIONS[key],
                            "source": "当前正式回合观察", "evidence": [example]})
            if len(actions) >= limit:
                break
    return {
        "player": identity, "map_name": map_name, "matches_selected": len(selected), "items": actions,
        "matches_missing_date": sum(_time_range(job) is None for job, _ in selected),
        "limitations": [
            "报告建议为原文摘录，回合观察用于核查。只列有可定位回合的项目，缺少证据时返回较短清单。",
            "比赛时间缺失时近期场次沿用入库列表排序。",
        ],
    }
