"""Read-only session summaries, personal comparisons and Bot card data."""

from datetime import datetime, timedelta

from pydantic import BaseModel, ConfigDict

from . import scores
from .mcp_evidence import _digest, _lookup, get_round
from .mcp_stats import (
    METRIC_RULES, SHANGHAI, _date_arg, _results_summary, _select_for_players,
    _team_rounds, get_match, match_summary, query_stats, resolve_player,
)
from .mcp_store import MATCH_ID


PERIOD_METRICS = ("adr", "rating", "rws", "kast", "opening_duel_win_rate", "trade_kill_rate", "win_rate")


def _results(views):
    counts = dict.fromkeys(("win", "loss", "draw"), 0)
    for view in views:
        if view["outcome"] in counts:
            counts[view["outcome"]] += 1
    return _results_summary(counts)


def _start_time(view):
    try:
        start = datetime.fromisoformat(view["started_at"])
    except (TypeError, ValueError):
        return None
    return start.astimezone(SHANGHAI) if start.tzinfo is not None else None


def _time_groups(timed, gap_minutes):
    groups = []
    previous = None
    for start, view in sorted(timed, key=lambda pair: (pair[0], pair[1]["match_id"])):
        if previous is None or start - previous >= timedelta(minutes=gap_minutes):
            groups.append([])
        groups[-1].append((start, view))
        previous = start
    return [
        {"first_start": group[0][0].isoformat(), "last_start": group[-1][0].isoformat(),
         **_results([view for _, view in group]), "match_ids": [view["match_id"] for _, view in group]}
        for group in groups
    ]


def summarize_session(
    store, after: str, before: str | None = None, players: list[str] | None = None,
    map_name: str | None = None, five_stack: bool | None = None, last_n: int = 30,
    gap_minutes: int = 120,
) -> dict:
    """按上海日期总结一晚或一段时间的战绩、地图、领先后输和翻盘。有确切开赛时间时按开赛间隔分组。"""
    if not 1 <= last_n <= 50 or not 15 <= gap_minutes <= 1440:
        raise ValueError("last_n 须为 1 至 50，gap_minutes 须为 15 至 1440")
    jobs, scope, _, _ = _select_for_players(
        store, players, map_name, after, after if before is None else before, None, five_stack, last_n,
    )
    pairs = [(job, match_summary(store, job)) for job in jobs]
    views = [view for _, view in pairs]
    scored = [(job, view) for job, view in pairs if view["outcome"] is not None]
    maps = {}
    for _, view in scored:
        maps.setdefault(view["map_name"] or "未知地图", []).append(view)
    timed = [(start, view) for view in views if (start := _start_time(view)) is not None]
    return {
        "scope": scope, **_results(views), "excluded_without_score": len(views) - len(scored),
        "maps": [{"map_name": name, **_results(rows)} for name, rows in sorted(maps.items())],
        "round_results": _team_rounds(store, scored), "matches_selected": views,
        "match_ids": [view["match_id"] for view in views],
        "time_groups": _time_groups(timed, gap_minutes),
        "gap_minutes": gap_minutes, "without_start_time": len(views) - len(timed),
        "time_group_rule": "仅使用有确切开赛时间的比赛。相邻开赛时间相差达到阈值即分组，间隔不代表休息时长。",
    }


def _period_change(metric, before, after, min_matches):
    result = {"baseline": before, "current": after, "delta": None}
    if before.get("versions") or after.get("versions"):
        first = set(before.get("versions", {"legacy_unspecified": None}))
        last = set(after.get("versions", {"legacy_unspecified": None}))
        if first and last and (len(first) != 1 or first != last):
            return {**result, "status": f"{metric}_versions_differ"}
    if before["value"] is None or after["value"] is None:
        return {**result, "status": "missing_data"}
    sample_key = "denominator" if metric == "win_rate" else "matches"
    if min(before[sample_key], after[sample_key]) < min_matches:
        return {**result, "status": "small_sample"}
    return {**result, "status": "comparable", "delta": round(after["value"] - before["value"], 6)}


def compare_player_periods(
    store, players: list[str], after: str, before: str, baseline_after: str, baseline_before: str,
    map_name: str | None = None, five_stack: bool | None = None, metrics: list[str] | None = None,
    min_matches: int = 3,
) -> dict:
    """用两个不重叠的日期区间比较每位玩家和自己的基线，返回分母、来源与同口径变化。"""
    if not 1 <= len(players) <= 5 or not 1 <= min_matches <= 50:
        raise ValueError("请指定 1 至 5 名玩家，min_matches 须为 1 至 50")
    selected = list(dict.fromkeys(PERIOD_METRICS if metrics is None else metrics))
    if not selected or not set(selected) <= set(PERIOD_METRICS):
        raise ValueError("可比较指标为 " + "、".join(PERIOD_METRICS))
    if not _date_arg(baseline_after) <= _date_arg(baseline_before) < _date_arg(after) <= _date_arg(before):
        raise ValueError("基线与当前日期区间须有效且基线在当前之前")
    identities = dict.fromkeys(resolve_player(store, player) for player in players)
    rows = []
    for identity in identities:
        baseline = query_stats(store, identity, map_name, baseline_after, baseline_before,
                               five_stack=five_stack, metrics=selected)
        current = query_stats(store, identity, map_name, after, before, five_stack=five_stack, metrics=selected)
        changes = {key: _period_change(key, baseline["metrics"][key], current["metrics"][key], min_matches)
                   for key in selected}
        periods = {name: {"scope": result["scope"], "sources": result["sources"][:3],
                          "matches_with_stats": result["sources_total"],
                          "excluded_without_stats": result["excluded_without_stats"]}
                   for name, result in (("baseline", baseline), ("current", current))}
        rows.append({"player": current["player"], "periods": periods, "changes": changes})
    rankings = {}
    for metric in selected:
        comparable = [{"player": row["player"]["steamid"], "delta": row["changes"][metric]["delta"]}
                      for row in rows if row["changes"][metric]["status"] == "comparable"]
        versions = {version for row in rows if row["changes"][metric]["status"] == "comparable"
                    for version in row["changes"][metric]["current"].get("versions", {"legacy_unspecified": None})}
        if len(versions) > 1:
            continue
        rankings[metric] = sorted(comparable, key=lambda row: -abs(row["delta"]))
    return {"players": rows, "changes_by_absolute_size": rankings, "min_matches": min_matches,
            "metric_rules": {key: METRIC_RULES[key] for key in selected if key in METRIC_RULES},
            "rule": "每人各自取样。差值为当前减基线，比例差乘 100 得百分点。地图和对手等条件会影响差值。"}


class RoundCardInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    match_id: str
    round_number: int
    reference: str | None = None


def _selected_jobs(store, match_ids, limit):
    if not 1 <= len(match_ids) <= limit or any(not MATCH_ID.fullmatch(key) for key in match_ids):
        raise ValueError(f"请提供 1 至 {limit} 个有效比赛编号")
    return [_lookup(store, key) for key in dict.fromkeys(match_ids)]


def _revision(store, job):
    parsed = store.parsed(job)
    return _digest(["public_stats_v2", job["id"], parsed.name]) if parsed is not None else None


def build_match_cards(
    store, match_ids: list[str], player: str | None = None, rounds: list[RoundCardInput] | None = None,
) -> dict:
    """生成至多 10 场比赛和 5 个回合的结构化卡片，包含网页链接、授权统计和可复用的比赛版本。"""
    jobs = _selected_jobs(store, match_ids, 10)
    if rounds and (len(rounds) > 5 or any(row.match_id not in match_ids for row in rounds)):
        raise ValueError("回合卡片最多 5 张，须属于所选比赛")
    cards = [get_match(store, job["id"], player) for job in jobs]
    round_cards = []
    for row in rounds or []:
        detail = get_round(store, row.match_id, row.round_number, row.reference, limit=5)
        round_cards.append({key: detail[key] for key in ("match_id", "round", "reference", "link", "outcome", "events")})
    return {"matches": cards, "rounds": round_cards,
            "revisions": {job["id"]: _revision(store, job) for job in jobs}}


def explain_data_change(
    store, match_ids: list[str], previous_revisions: dict[str, str | None] | None = None,
    player: str | None = None, block_index: int | None = None,
    previous_report_status_counts: dict[str, int] | None = None,
) -> dict:
    """复核所选比赛的统计和报告状态。可对比旧解析版本、同范围旧报告状态计数或十局块成员。"""
    from .mcp_server import _match_status

    jobs = _selected_jobs(store, match_ids, 50)
    previous = previous_revisions or {}
    if previous.keys() - set(match_ids) or any(
        value is not None and not MATCH_ID.fullmatch(value) for value in previous.values()
    ):
        raise ValueError("previous_revisions 只能使用所选比赛的卡片版本")
    if block_index is not None and (player is None or block_index < 1 or len(jobs) != 10):
        raise ValueError("对比十局块须指定玩家、正整数块编号和十场历史成员")
    if previous_report_status_counts is not None and (
        len(previous_report_status_counts) > 20
        or any(value < 0 or len(key) > 40 for key, value in previous_report_status_counts.items())
    ):
        raise ValueError("请传入同一查询范围的历史报告状态计数")
    identity = resolve_player(store, player) if player is not None else None
    rows = []
    for job in jobs:
        key = job["id"]
        revision = _revision(store, job)
        rows.append({**_match_status(store, key, identity), "revision": revision,
                     "revision_changed": (revision != previous[key]) if key in previous else None})
    counts = _report_status_counts(rows)
    result = {"matches": rows, "statistics_ready": sum(row["statistics_ready"] for row in rows),
              "report_status_counts": counts}
    if previous_report_status_counts is not None:
        result["report_status_deltas"] = {
            key: counts.get(key, 0) - previous_report_status_counts.get(key, 0)
            for key in sorted(counts.keys() | previous_report_status_counts.keys())
        }
    if block_index is not None:
        members = next((keys for keys, index in store.block_match_ids(identity).items() if index == block_index), None)
        result["block"] = {"index": block_index, "current_match_ids": list(members) if members else None,
                           "added": [key for key in members if key not in match_ids] if members else None,
                           "removed": [key for key in dict.fromkeys(match_ids) if key not in members] if members else None,
                           "status": "available" if members else "unavailable"}
    return result


def _report_status_counts(rows):
    counts = {}
    for row in rows:
        for report in row["reports"]:
            status = report["status"]
            counts[status] = counts.get(status, 0) + 1
    return counts
