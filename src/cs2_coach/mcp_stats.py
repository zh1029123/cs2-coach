"""Read-only match discovery and statistics for the MCP tools."""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from . import scores

MAX_MATCHES = 200
SOURCE_LIMIT = 20
SHANGHAI = ZoneInfo("Asia/Shanghai")
OUTCOMES = {"win", "loss", "draw"}
PLAYER_METRICS = (
    "matches", "results", "rounds", "kills", "deaths", "assists", "rating", "rws",
    "adr", "kd", "headshot_rate", "opening_kills", "win_rate", "clutch_rate",
)
FEATURE_RATES = ("kast", "opening_duel_win_rate", "trade_kill_rate", "traded_death_rate")
EXTRA_METRICS = (*FEATURE_RATES, "utility", "honors")
METRIC_ALLOWLIST = frozenset((*PLAYER_METRICS, *EXTRA_METRICS))
METRIC_RULES = {
    "aggregation": scores.TOTALS_RULE,
    "rating": scores.RATING_DEFINITION + "旧版按当时定义保留，可能计入失利存活。",
    "rws": scores.RWS_DEFINITION,
    "headshot_rate": "计分板爆头击杀数除以全部对敌击杀数，含判胜后计分击杀。旧版仅计交战期。",
    "win_rate": "胜场除以已确认胜负的参赛场数，平局计入分母。",
    "kast": "有击杀、有效助攻、回合判定时存活或死亡后五秒内被队友补枪的回合，占可重建的有效正式回合。",
    "opening_duel_win_rate": "本人的首杀次数除以本人首杀与首死次数之和。",
    "trade_kill_rate": "同一回合五秒内击杀杀死队友的敌人，占本人正式交战击杀的比例。",
    "traded_death_rate": "被队友在同一回合五秒内补枪的阵亡，占本人可判定补枪归属的交战期敌杀阵亡的比例。",
    "utility": "每项效果只对有值的比赛求场均。闪光人秒按投掷者、受害者与回合去重并截到回合判定。",
    "honors": "MVP 按获胜方本地 RWS 最高者（含并列）计数。失常标志只读取已冻结记录。",
}
SOURCE_RULE = "列出最近二十个有效来源。可按相同筛选条件用 find_matches 翻页，或缩小日期区间查其余场次。"


def _participants(job):
    return [
        player for player in job.get("players", [])
        if player.get("status") not in ("absent", "teammate")
        and player.get("tracked") is not False
    ]


def _identity(player):
    return player.get("canonical_steamid") or player["steamid"]


def _catalog(jobs):
    entries = {}
    for job in jobs:
        seen = set()
        for player in _participants(job):
            identity = _identity(player)
            row = entries.setdefault(identity, {
                "steamid": identity, "name": player.get("name"), "aliases": set(),
                "names": set(), "matches": 0,
            })
            if player["steamid"] != identity:
                row["aliases"].add(player["steamid"])
            if player.get("name"):
                row["names"].add(player["name"])
            if player.get("demo_name"):
                row["names"].add(player["demo_name"])
            if identity not in seen:
                row["matches"] += 1
                seen.add(identity)
    return entries


def _public_player(row):
    return {**row, "aliases": sorted(row["aliases"]), "names": sorted(row["names"])}


def _resolve_player(entries, player):
    term = player.strip().casefold()
    if term in entries:
        return term
    by_id = [sid for sid, row in entries.items() if term in row["aliases"]]
    by_name = [
        sid for sid, row in entries.items()
        if any(term == name.casefold() for name in row["names"])
    ]
    matches = by_id or by_name
    if len(matches) != 1:
        raise ValueError("玩家昵称有歧义，请使用 SteamID" if matches else "未找到已授权的参赛玩家")
    return matches[0]


def resolve_player(store, player: str) -> str:
    """Resolve an observed roster name or SteamID to a canonical SteamID."""
    return _resolve_player(_catalog(store.jobs()), player)


def find_players(store, query: str | None = None) -> dict:
    """Find observed roster players by nickname or SteamID."""
    term = (query or "").strip().casefold()
    entries = _catalog(store.jobs())
    rows = [
        _public_player(row) for sid, row in entries.items()
        if any(term in value.casefold() for value in (sid, *row["aliases"], *row["names"]))
    ]
    return {"players": rows}


def _time(job):
    # QueryStore attaches validated match-time metadata at the top level.
    if "time_status" in job:
        return job
    nested = job.get("match_time")
    return nested if isinstance(nested, dict) else job


def _date_arg(value):
    if value is None:
        return None
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() != value:
            raise ValueError
        return parsed
    except (ValueError, TypeError):
        raise ValueError("日期须使用 YYYY-MM-DD") from None


def _match_date(job):
    time = _time(job)
    try:
        if time.get("match_date"):
            return _date_arg(time["match_date"])
        if time.get("started_at"):
            stamp = datetime.fromisoformat(time["started_at"])
            if stamp.tzinfo is not None:
                return stamp.astimezone(SHANGHAI).date()
    except (ValueError, TypeError):
        pass
    return None


def _map_key(value):
    return (value or "").strip().casefold().removeprefix("de_")


def _team_score(job):
    # The scoped store computes this before removing other accounts from the roster.
    if "team_score" in job:
        return job["team_score"]
    return scores.tracked_score(job.get("match") or {})


def _selection(store, jobs, identities, map_name, after, before, outcome, five_stack, last_n):
    start, end = _date_arg(after), _date_arg(before)
    if start and end and start > end:
        raise ValueError("起始日期不能晚于结束日期")
    if outcome is not None and outcome not in OUTCOMES:
        raise ValueError("胜负须使用 win、loss 或 draw")
    limit = MAX_MATCHES if last_n is None else last_n
    if not 1 <= limit <= MAX_MATCHES:
        raise ValueError(f"last_n 须为 1 至 {MAX_MATCHES} 的整数")

    matches = []
    missing_dates = 0
    for job in jobs:
        match = job.get("match") or {}
        if map_name and _map_key(map_name) != _map_key(match.get("map_name")):
            continue
        if identities and not identities <= {_identity(row) for row in _participants(job)}:
            continue
        if (outcome is not None or five_stack is not None) and store.parsed(job) is None:
            continue
        if outcome is not None and outcome != scores.score_outcome(_team_score(job)):
            continue
        if five_stack is not None and five_stack != scores.is_five_stack(job):
            continue
        day = _match_date(job)
        if start or end:
            if day is None:
                missing_dates += 1
                continue
            if (start and day < start) or (end and day > end):
                continue
        matches.append(job)

    selected = matches[:limit]
    days = [day for job in selected if (day := _match_date(job)) is not None]
    scope = {
        "timezone": "Asia/Shanghai",
        "after": after, "before": before, "map_name": map_name, "outcome": outcome,
        "five_stack": five_stack, "player_steamids": sorted(identities),
        "match_limit": limit, "matched_before_limit": len(matches), "selected_matches": len(selected),
        "excluded_missing_dates": missing_dates, "selected_missing_dates": len(selected) - len(days),
        "first_match_date": min(days).isoformat() if days else None,
        "last_match_date": max(days).isoformat() if days else None,
    }
    return selected, scope


def _select_for_players(store, players, map_name, after, before, outcome, five_stack, last_n):
    jobs = store.jobs()
    entries = _catalog(jobs) if players else {}
    identities = list(dict.fromkeys(_resolve_player(entries, player) for player in (players or [])))
    selected, scope = _selection(
        store, jobs, set(identities), map_name, after, before, outcome, five_stack, last_n,
    )
    return selected, scope, entries, identities


def select_matches(
    store, players: list[str] | None = None, map_name: str | None = None,
    after: str | None = None, before: str | None = None, outcome: str | None = None,
    five_stack: bool | None = None, last_n: int | None = None,
) -> tuple[list[dict], int]:
    """Return selected matches and the number excluded for missing dates."""
    selected, scope, _, _ = _select_for_players(store, players, map_name, after, before, outcome, five_stack, last_n)
    return selected, scope["excluded_missing_dates"]


def match_summary(store, job: dict) -> dict:
    """Return a whitelisted match summary suitable for linking evidence."""
    match = job.get("match") or {}
    verified = store.parsed(job) is not None
    score = _team_score(job) if verified else None
    day = _match_date(job)
    return {
        "match_id": job["id"], "link": store.link(job["id"]), "status": job.get("status"),
        "map_name": match.get("map_name"), "match_date": day.isoformat() if day else None,
        "started_at": _time(job).get("started_at") if day else None,
        "data_available": verified, "score": score,
        "outcome": scores.score_outcome(score),
        "rounds": match.get("round_count") if verified else None,
        "five_stack": scores.is_five_stack(job) if verified else None,
    }


def find_matches(
    store, players: list[str] | None = None, map_name: str | None = None,
    after: str | None = None, before: str | None = None, outcome: str | None = None,
    five_stack: bool | None = None, last_n: int | None = None,
    limit: int = 20, cursor: int = 0,
) -> dict:
    """Find matches with inclusive local date filters and offset pagination."""
    if not 1 <= limit <= 50 or not 0 <= cursor <= MAX_MATCHES:
        raise ValueError("limit 须为 1 至 50，cursor 须为有效分页偏移")
    jobs, scope, _, _ = _select_for_players(store, players, map_name, after, before, outcome, five_stack, last_n)
    page = jobs[cursor:cursor + limit]
    return {
        "scope": scope, "matches": [match_summary(store, job) for job in page],
        "next_cursor": cursor + limit if cursor + limit < len(jobs) else None,
    }


def _rating(stats):
    rating = stats.get("local_rating") or {}
    value = rating.get("value")
    return {
        "value": value if scores.finite_number(value) else None,
        "version": scores.rating_version(stats) if rating else None,
    }


def _match_player(store, job, player, stats):
    sid = player["steamid"]
    is_teammate = player.get("status") == "teammate" or player.get("tracked") is False
    rws = (stats.get("rws") or {}).get("value")
    return {
        "steamid": sid, "canonical_steamid": _identity(player) if not is_teammate else None,
        "name": player.get("name"), "status": "队友 · 不做 AI 分析" if is_teammate else player.get("status"),
        "link": store.link(job["id"], sid) if not is_teammate else None,
        "kills": stats.get("k"), "deaths": stats.get("d"), "assists": stats.get("a"),
        "rounds": stats.get("rounds_played"), "adr": stats.get("adr"),
        "rating": _rating(stats), "rws": rws if scores.finite_number(rws) else None,
        "rws_version": scores.score_version(stats, "rws") if stats.get("rws") else None,
    }


def get_match(store, match_id: str, player: str | None = None) -> dict:
    """Get authorized match details and the same-side scoreboard."""
    jobs = store.jobs()
    job = next((job for job in jobs if job["id"] == match_id), None)
    if job is None:
        raise ValueError("未找到已授权的比赛")
    members = [member for member in job.get("players", []) if member.get("status") != "absent"]
    if player is not None:
        identity = _resolve_player(_catalog(jobs), player)
        members = [member for member in _participants(job) if _identity(member) == identity]
        if not members:
            raise ValueError("所选玩家未在该比赛上场")
    summary = match_summary(store, job)
    if not summary["data_available"]:
        return {**summary, "players": [], "mvp_steamids": [], "slump": None}
    base = {row["steamid"]: row for row in store.player_rows(job)}
    players = [
        _match_player(store, job, member, base.get(member["steamid"], {}))
        for member in members
    ]
    sids = {player["steamid"] for player in players}
    tracked = {player["steamid"] for player in _participants(job)}
    slump = job.get("slump") or {}
    slump_view = None
    if slump.get("steamid") in tracked & sids:
        slump_view = {"steamid": slump["steamid"], "rule": scores.SLUMP_RULE}
    return {
        **summary, "players": players,
        "mvp_steamids": sorted(sids.intersection(job.get("mvp_steamids") or [])) if summary["outcome"] == "win" else [],
        "slump": slump_view, "metric_rules": METRIC_RULES,
    }


def _account(job, identity, base):
    for player in _participants(job):
        sid = player["steamid"]
        row = base.get(sid)
        if (
            _identity(player) == identity and row
            and row.get("status") != "absent"
            and scores.valid_number(row.get("rounds_played"), integer=True)
            and row["rounds_played"] > 0
        ):
            return sid, row
    return None


def query_weapon_stats(
    store, weapon: str, player: str | None = None, map_name: str | None = None,
    after: str | None = None, before: str | None = None, five_stack: bool | None = None,
    last_n: int | None = None,
) -> dict:
    """比较已入库队员使用指定枪械的表现。USP-S/usp、AK-47、AWP 等可用显示名或事件键。
    省略 player 一次返回全队。提供击杀、爆头率、命中率、持枪回合和样本覆盖。
    查询谁最擅长某把枪优先用本工具。范围可按近期场次、地图、日期或五排筛选。
    """
    from .weapons import CATALOG, MIN_KILLS_FOR_HEADSHOT, MIN_SHOTS_FOR_ACCURACY, POLICY, normalize

    term = weapon.strip().casefold()
    key = normalize(term) or next((k for k, (name, _) in CATALOG.items() if term == name.casefold()), None)
    if term == "usp":
        key = "usp_silencer"
    if key is None:
        raise ValueError("未识别到枪械，请使用游戏显示名或事件键，如 USP-S、AK-47、AWP")

    jobs, scope, known_players, _ = _select_for_players(
        store, [player] if player is not None else None, map_name, after, before, None, five_stack, last_n,
    )
    catalog = known_players if player is not None else _catalog(jobs)
    identities = scope["player_steamids"] or list(catalog)
    matches_played = dict.fromkeys(identities, 0)
    entries = {identity: [] for identity in identities}
    sources = []
    for job in jobs:
        if store.parsed(job) is None:
            continue
        base = {row["steamid"]: row for row in store.player_rows(job)}
        features = {row["steamid"]: row for row in store.feature_rows(job)}
        covered = False
        for identity in identities:
            account = _account(job, identity, base)
            if account is None:
                continue
            matches_played[identity] += 1
            feature = features.get(account[0], {})
            if isinstance(feature.get("weapons"), list):
                entries[identity].append({"features": feature})
                covered = True
        if covered and len(sources) < 5:
            played_on = _match_date(job)
            sources.append({"match_id": job["id"], "url": store.link(job["id"]),
                            "date": played_on.isoformat() if played_on else None})

    players = []
    for identity, rows in entries.items():
        aggregate = scores.player_weapons(rows, weapon=key)
        weapon_rows = aggregate["weapons"]
        weapon_stats = weapon_rows[0] if weapon_rows else {}
        players.append({
            "player": identity, "name": catalog.get(identity, {}).get("name"),
            "matches_played": matches_played[identity], "matches_with_weapon_data": len(rows),
            "kills": weapon_stats.get("kills", 0) if rows else None,
            "headshot_kills": weapon_stats.get("headshot_kills", 0) if rows else None,
            "headshot_rate": weapon_stats.get("headshot_rate", scores.ratio(0, 0)) if rows else None,
            "accuracy": weapon_stats.get("accuracy", scores.ratio(0, 0)) if rows else None,
            "adr": weapon_stats.get("adr"), "kd": weapon_stats.get("kd"),
            "historical_v7": weapon_stats.get("historical_v7"), "coverage": weapon_stats.get("coverage"),
            "versions": aggregate["versions"], "total_damage": weapon_stats.get("total_damage"),
            "shots": weapon_stats.get("shots", 0) if rows else None, "hits": weapon_stats.get("hits", 0) if rows else None,
        })
    players.sort(key=lambda row: (-(row["kills"] if row["kills"] is not None else -1), row["player"]))
    return {
        "weapon": {"key": key, "name": CATALOG[key][0]}, "scope": scope, "players": players, "sources": sources,
        "rules": {
            "kills": POLICY["definitions"]["kills"], "headshot_rate": POLICY["definitions"]["headshot_rate"],
            "accuracy": POLICY["definitions"]["accuracy"], "adr": POLICY["definitions"]["adr"],
            "kd": POLICY["definitions"]["kd"], "min_headshot_kills": MIN_KILLS_FOR_HEADSHOT,
            "min_accuracy_shots": MIN_SHOTS_FOR_ACCURACY,
            "coverage": "总击杀含历史计数。实际持枪 K/D 只汇总在手证据齐全的场次；旧开局估计仅作历史记录，不可混用。命中率只合并可核验的开火，低样本比率为空。",
        },
    }


def _sum_known(entries, key):
    values = [row["stats"].get(key) for row in entries]
    valid = [value for value in values if scores.valid_number(value)]
    return (sum(valid) if valid else None), len(valid)


def _aggregate_rates(entries, key):
    rows = [entry["features"][key] for entry in entries if key in entry["features"]]
    def pooled(samples):
        return {**scores.ratio(sum(r["numerator"] for r in samples), sum(r["denominator"] for r in samples)),
                "matches": sum(r["denominator"] > 0 for r in samples)}

    if not any(r.get("version") for r in rows):
        return pooled(rows)
    grouped = {}
    for row in rows:
        if row["denominator"]:
            grouped.setdefault(row.get("version") or "legacy_unspecified", []).append(row)
    versions = {v: pooled(samples) for v, samples in grouped.items()}
    if len(versions) > 1:
        return {"numerator": None, "denominator": None, "value": None,
                "matches": sum(v["matches"] for v in versions.values()),
                "status": "mixed_versions", "versions": versions}
    return {**pooled(rows), "versions": versions}


def _utility_metrics(entries):
    result = {}
    for key in ("enemy_damage", "enemy_blind_events", "enemy_blind_person_seconds", "flash_assists"):
        values = [entry["utility"][key] for entry in entries if key in entry["utility"]]
        result[key] = scores.ratio(sum(values), len(values))
    return result


def _honor_metrics(entries):
    return {
        "mvp": sum(row["honors"]["mvp"] for row in entries),
        "slump": sum(row["honors"]["slump"] for row in entries),
        "matches": len(entries),
        "slump_frozen_matches": sum(row["honors"]["slump_frozen"] for row in entries),
    }


def _player_totals(entries, selected_metrics):
    totals = scores.player_totals(entries)
    metrics = {key: totals[key] for key in PLAYER_METRICS}
    coverage = {}
    for key, source in (("kills", "k"), ("deaths", "d"), ("assists", "a"), ("rounds", "rounds_played")):
        metrics[key], coverage[key] = _sum_known(entries, source)
    metrics["adr"] = {**totals["adr"], "matches": totals["sample_matches"]["adr"]}
    kd = totals["kd"]
    metrics["kd"] = {**kd, "numerator": kd["kills"], "denominator": kd["deaths"],
                     "matches": totals["sample_matches"]["kd"]}
    metrics.update({key: _aggregate_rates(entries, key) for key in FEATURE_RATES if key in selected_metrics})
    if "utility" in selected_metrics:
        metrics["utility"] = _utility_metrics(entries)
    if "honors" in selected_metrics:
        metrics["honors"] = _honor_metrics(entries)
    result = {key: metrics[key] for key in selected_metrics}
    if matching_coverage := {key: coverage[key] for key in selected_metrics if key in coverage}:
        result["totals_sample_matches"] = matching_coverage
    return result


def _safe_totals_entry(stats, features, outcome):
    base = {key: value for key in ("k", "d", "a", "damage", "rounds_played")
            if scores.valid_number(value := stats.get(key), integer=key != "damage")}
    rws = stats.get("rws") or {}
    rws_value = rws.get("value")
    if scores.valid_number(rws_value):
        base["rws"] = {"value": rws_value, "version": scores.score_version(stats, "rws"), "rounds": rws.get("rounds") or []}
    base["local_rating"] = _rating(stats)
    filtered = {
        key: row for key in ("headshot_rate", *FEATURE_RATES)
        if (row := _count_ratio(features.get(key)))
    }
    filtered["clutches_by_size"] = {
        key: row for key, raw in (features.get("clutches_by_size") or {}).items()
        if (row := _count_ratio(raw))
    }
    utility = features.get("utility") or {}
    person_seconds = utility.get("enemy_blind_person_seconds") or {}
    effects = {
        "enemy_damage": utility.get("enemy_damage"),
        "enemy_blind_events": utility.get("enemy_blind_events"),
        "enemy_blind_person_seconds": person_seconds.get("value") if person_seconds.get("status") == "available" else None,
        "flash_assists": stats.get("flash_assists"),
    }
    return {
        "stats": base, "features": filtered, "outcome": outcome,
        "utility": {key: value for key, value in effects.items() if scores.valid_number(value)},
    }


def _count_ratio(row):
    row = row or {}
    numerator, denominator = row.get("numerator"), row.get("denominator")
    if (not (denominator and "value" in row and row["value"] is None)
            and scores.valid_number(numerator, integer=True) and scores.valid_number(denominator, integer=True)
            and numerator <= denominator):
        return {"numerator": numerator, "denominator": denominator, **({"version": row["version"]} if row.get("version") else {})}
    return None


def _requested_metrics(metrics):
    if metrics is None:
        return PLAYER_METRICS
    if not metrics or not set(metrics) <= METRIC_ALLOWLIST:
        raise ValueError("metrics 须从以下指标中选取：" + "、".join(sorted(METRIC_ALLOWLIST)))
    return tuple(dict.fromkeys(metrics))


def _grouped_totals(entries, selected_metrics, group_by):
    groups = {}
    for entry in entries:
        groups.setdefault(entry[group_by], []).append(entry)
    return [
        {group_by: key, "sample_matches": len(group), "metrics": _player_totals(group, selected_metrics)}
        for key, group in groups.items()
    ]


def _stats_for_matches(store, jobs, entries, identities, selected_metrics, group_by=None):
    by_player = {identity: [] for identity in identities}
    sources = {identity: [] for identity in identities}
    for job in jobs:
        if store.parsed(job) is None:
            continue
        base = {row["steamid"]: row for row in store.player_rows(job)}
        accounts = [_account(job, identity, base) for identity in identities]
        if any(account is None for account in accounts):
            continue
        features = {row["steamid"]: row for row in store.feature_rows(job)}
        outcome = scores.score_outcome(_team_score(job))
        day = _match_date(job)
        for identity, (sid, stats) in zip(identities, accounts, strict=True):
            row = _safe_totals_entry(stats, features.get(sid, {}), outcome)
            row["honors"] = {
                "mvp": outcome == "win" and sid in (job.get("mvp_steamids") or []),
                "slump": (job.get("slump") or {}).get("steamid") == sid,
                "slump_frozen": bool(job.get("slump_computed_at") or job.get("slump")),
            }
            row["map"] = (job.get("match") or {}).get("map_name")
            row["week"] = (day - timedelta(days=day.weekday())).isoformat() if day else None
            by_player[identity].append(row)
            sources[identity].append({
                "match_id": job["id"], "steamid": sid, "link": store.link(job["id"], sid),
                "match_date": day.isoformat() if day else None,
            })
    return [
        {"player": _public_player(entries[identity]), "metrics": _player_totals(by_player[identity], selected_metrics),
         "sources": sources[identity][:SOURCE_LIMIT],
         "sources_total": len(sources[identity]),
         "sources_omitted": max(0, len(sources[identity]) - SOURCE_LIMIT),
         **({"groups": _grouped_totals(by_player[identity], selected_metrics, group_by)} if group_by else {}),
         "excluded_without_stats": len(jobs) - len(by_player[identity])}
        for identity in identities
    ]


def query_stats(
    store, player: str, map_name: str | None = None, after: str | None = None,
    before: str | None = None, outcome: str | None = None, five_stack: bool | None = None,
    last_n: int | None = None, metrics: list[str] | None = None, group_by: str | None = None,
) -> dict:
    """Aggregate one player's stats. Group by map or Shanghai week. Optional metrics includes kast, opening_duel_win_rate, trade_kill_rate, traded_death_rate, utility and honors."""
    if group_by not in (None, "map", "week"):
        raise ValueError("group_by 须使用 map 或 week")
    selected_metrics = _requested_metrics(metrics)
    jobs, scope, entries, identities = _select_for_players(store, [player], map_name, after, before, outcome, five_stack, last_n)
    result, = _stats_for_matches(store, jobs, entries, identities, selected_metrics, group_by)
    return {**result, "scope": scope, "metric_rules": METRIC_RULES, "source_rule": SOURCE_RULE,
            **({"group_by": group_by} if group_by else {})}


def _rank_metrics(rows, metrics):
    rankings = {}
    for key in metrics:
        if key in {"matches", "rounds", "results", "utility", "honors"}:
            continue
        values = [row["metrics"].get(key) for row in rows]
        if key in ("rating", "rws") or any(isinstance(v, dict) and 'versions' in v for v in values):
            versions = [tuple((value or {}).get("versions", {"legacy_unspecified": None})) for value in values]
            if not versions or len(versions[0]) != 1 or any(v != versions[0] for v in versions):
                continue
        numbers = [value.get("value") if isinstance(value, dict) else value for value in values]
        if not all(scores.finite_number(value) for value in numbers):
            continue
        pairs = sorted(zip((row["player"]["steamid"] for row in rows), numbers, strict=True),
                       key=lambda pair: (-pair[1], pair[0]))
        ranked = []
        previous = None
        for index, (sid, value) in enumerate(pairs, 1):
            if previous is None or abs(previous - value) > 1e-9:
                previous, rank = value, index
            ranked.append({"steamid": sid, "rank": rank, "value": value})
        rankings[key] = {"rows": ranked}
        if len(numbers) == 2:
            rankings[key]["first_minus_second"] = numbers[0] - numbers[1]
    return rankings


def compare_stats(
    store, players: list[str], map_name: str | None = None, after: str | None = None,
    before: str | None = None, outcome: str | None = None, five_stack: bool | None = None,
    last_n: int | None = None, metrics: list[str] | None = None, common_matches: bool = True,
) -> dict:
    """比较 2 至 5 名玩家。默认取共同参赛场次；common_matches=false 时各自应用筛选和 last_n。"""
    if not 2 <= len(players) <= 5:
        raise ValueError("请选择 2 至 5 名名单内玩家")
    selected_metrics = _requested_metrics(metrics)
    entries = _catalog(store.jobs())
    identities = [_resolve_player(entries, player) for player in players]
    if len(set(identities)) != len(players):
        raise ValueError("同一个玩家的多个账号不能互相比较")
    filters = (map_name, after, before, outcome, five_stack, last_n)
    if common_matches:
        jobs, scope = _selection(store, store.jobs(), set(identities), *filters)
        rows = _stats_for_matches(store, jobs, entries, identities, selected_metrics)
        comparison_rule = "只统计所选玩家均上场且均有基础数据的比赛；每项指标在这些比赛中按各自有效样本计算。"
    else:
        rows = []
        scope = {"by_player": {}}
        for sid in identities:
            jobs, player_scope = _selection(store, store.jobs(), {sid}, *filters)
            rows.extend(_stats_for_matches(store, jobs, entries, [sid], selected_metrics))
            scope["by_player"][sid] = player_scope
        comparison_rule = "筛选条件分别应用到每名玩家，各自统计的场次和分母可能不同。"
    return {
        "scope": scope, "players": rows, "rankings": _rank_metrics(rows, selected_metrics),
        "common_matches": common_matches,
        "ranking_rule": "各人均有值且口径可比的数值从大到小排序，同值并列。样本以各项所列场次和分母为准。",
        "metric_rules": METRIC_RULES, "source_rule": SOURCE_RULE, "comparison_rule": comparison_rule,
    }


def _results_summary(results):
    played = sum(results.values())
    return {"matches": played, "results": results, "win_rate": scores.ratio(results["win"], played)}


def _streaks(outcomes):
    longest = {"win": 0, "loss": 0}
    current = {"outcome": None, "matches": 0}
    for outcome in reversed(outcomes):
        if outcome not in longest:
            current = {"outcome": None, "matches": 0}
        elif outcome == current["outcome"]:
            current["matches"] += 1
        else:
            current = {"outcome": outcome, "matches": 1}
        if outcome in longest:
            longest[outcome] = max(longest[outcome], current["matches"])
    return {
        "longest_win": longest["win"], "longest_loss": longest["loss"],
        "latest": current,
        "rule": "按查询范围内的比赛顺序计数。平局或比分缺失中断连续场次；缺比赛日期时排序使用导入顺序。",
    }


def _score_progression(store, job, expected):
    parsed = store.parsed(job)
    match = store.json(parsed / "match.json") if parsed is not None else None
    rounds = (match or {}).get("rounds") or []
    if not rounds or len(rounds) != expected["ours"] + expected["theirs"]:
        return None
    sids = [player["steamid"] for player in _participants(job)]
    if not sids:
        return None
    sides = {}
    try:
        rows = store.parquet(parsed / "player_rounds.parquet", columns=["round", "side"], filters=[("steamid", "in", sids)])
    except (OSError, ValueError):
        return None
    for row in rows:
        sides.setdefault(row["round"], set()).add(row["side"])
    our_score = their_score = 0
    progress = []
    for number, row in enumerate(rounds, start=1):
        round_sides = sides.get(number, set())
        winner = row.get("winner")
        if row.get("round") != number or len(round_sides) != 1 or winner not in ("T", "CT"):
            return None
        side = next(iter(round_sides))
        if side not in ("T", "CT"):
            return None
        our_score += winner == side
        their_score += winner != side
        progress.append((our_score, their_score, side))
    if (our_score, their_score) != (expected["ours"], expected["theirs"]):
        return None
    return progress


def _team_rounds(store, scored):
    comebacks, blown_leads, overtimes = [], [], []
    covered = ever_led = 0
    for job, view in scored:
        progress = _score_progression(store, job, view["score"])
        if progress is None:
            continue
        covered += 1
        ever_led += any(ours > theirs for ours, theirs, _ in progress)
        source = {key: view[key] for key in ("match_id", "link", "match_date")}
        if view["outcome"] == "win":
            furthest = max(range(len(progress)), key=lambda index: progress[index][1] - progress[index][0])
            ours, theirs, _ = progress[furthest]
            if theirs > ours:
                comebacks.append({
                    **source, "round": furthest + 1, "score": {"ours": ours, "theirs": theirs},
                    "deficit": theirs - ours,
                })
        elif view["outcome"] == "loss":
            furthest = max(range(len(progress)), key=lambda index: progress[index][0] - progress[index][1])
            ours, theirs, _ = progress[furthest]
            if ours > theirs:
                blown_leads.append({
                    **source, "round": furthest + 1, "score": {"ours": ours, "theirs": theirs},
                    "lead": ours - theirs,
                })
        if len(progress) > 24 and progress[23][:2] == (12, 12):
            first_half = {side for _, _, side in progress[:12]}
            second_half = {side for _, _, side in progress[12:24]}
            if len(first_half) == len(second_half) == 1 and first_half != second_half:
                overtimes.append({**source, "round": 24, "score": {"ours": 12, "theirs": 12}})
    return {
        "covered_matches": covered, "unknown_matches": len(scored) - covered,
        "comebacks": comebacks[:SOURCE_LIMIT], "comebacks_total": len(comebacks),
        "blown_leads": blown_leads[:SOURCE_LIMIT], "blown_leads_total": len(blown_leads),
        "ever_led_matches": ever_led, "lead_to_loss_rate": scores.ratio(len(blown_leads), ever_led),
        "overtimes": overtimes[:SOURCE_LIMIT], "overtimes_total": len(overtimes),
        "rule": "翻盘指曾落后且最终获胜。领先后输指曾领先但最终落败。加时仅确认前两半各十二回合、换边且 12:12 后继续进行的比赛。",
    }


def query_team(
    store, players: list[str] | None = None, map_name: str | None = None,
    after: str | None = None, before: str | None = None, outcome: str | None = None,
    five_stack: bool | None = True, last_n: int | None = None,
) -> dict:
    """Summarize the roster side's confirmed results and results by map."""
    jobs, scope, _, _ = _select_for_players(store, players, map_name, after, before, outcome, five_stack, last_n)
    results = dict.fromkeys(("win", "loss", "draw"), 0)
    maps = {}
    scored = []
    outcomes = []
    for job in jobs:
        view = match_summary(store, job)
        result = view["outcome"]
        outcomes.append(result)
        if result is None:
            continue
        results[result] += 1
        name = view["map_name"] or "未知地图"
        maps.setdefault(name, dict.fromkeys(results, 0))[result] += 1
        scored.append((job, view))
    rows = [{"map_name": name, **_results_summary(counts)} for name, counts in maps.items()]
    return {
        "scope": scope, **_results_summary(results),
        "rule": scores.TEAM_TOTALS_RULE if five_stack is True else "胜负按名单所在一方的比分判定，平局单列并计入胜率分母。",
        "excluded_without_score": len(jobs) - len(scored),
        "maps": sorted(rows, key=lambda row: (-row["matches"], row["map_name"])),
        "average_score": {
            key: scores.ratio(sum(view["score"][key] for _, view in scored), len(scored))
            for key in ("ours", "theirs")
        },
        "streaks": _streaks(outcomes), "round_results": _team_rounds(store, scored),
        "sources": [view for _, view in scored[:SOURCE_LIMIT]], "sources_total": len(scored),
        "sources_omitted": max(0, len(scored) - SOURCE_LIMIT), "source_rule": SOURCE_RULE,
    }
