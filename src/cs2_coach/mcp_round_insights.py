"""Round-level MCP queries over the active, authorized parse."""

from collections import defaultdict
from itertools import groupby
from math import dist
from pathlib import Path
import re
from typing import Any, Literal

from . import coordination, features
from .analysis import actor_life_key, score_credit
from .mcp_evidence import (
    DEATH_TIMING, _count, _lookup, _number, _object, _outcome, _participants, _project_event,
    _round_rows, _round_source, _rounds, _tracked_account,
)
from .mcp_stats import _map_key, _score_progression, match_summary, resolve_player, select_matches


BOMB_EVENTS = ("bomb_planted", "bomb_defused", "bomb_exploded")
EVIDENCE_ROUNDS_PER_PAGE = 8
EVENT_EXAMPLES_PER_ROUND = 4
OPENING_WINDOW = features.FEATURE_POLICY["trade_window_seconds"]
TRADE_RADIUS = coordination.POLICY["trade_radius_units"]
TRADE_WINDOW = coordination.POLICY["trade_window_seconds"]
TOPIC_RULES = {
    "trade": "队友被敌方击杀时本人仍存活，双方同一位置样本距事件至多 1.5 秒，直线距离不超过 800 单位。随后同回合五秒内击杀同一敌方生命为完成。",
    "opening": "本人取得首杀。按其后五秒内是否被敌方击杀分组。",
    "zero_damage_death": "在相同归档口径内，按本人阵亡时是否已造成对敌伤害分组。每条案例标明同一时刻事件如何计入。",
}


def _events(store: Any, parsed: Path, rounds: dict, kind: str) -> dict[int, list[dict]]:
    by_round = defaultdict(list)
    for row in store.parquet(parsed / "events" / f"{kind}.parquet"):
        if row.get("analysis_round") in rounds and type(row.get("tick")) is int:
            by_round[row["analysis_round"]].append(row)
    return {n: sorted(rows, key=lambda row: row["tick"]) for n, rows in by_round.items()}


def _rows_by_round(store: Any, parsed: Path, rounds: dict) -> dict[int, list[dict]]:
    output = defaultdict(list)
    for row in _round_rows(store, parsed, None):
        if row.get("round") in rounds:
            output[row["round"]].append(row)
    return output


def _score_arg(value: str, scores: list[tuple[int, int]]) -> int:
    match = re.fullmatch(r"\s*(\d{1,3})\s*[:：-]\s*(\d{1,3})\s*", value)
    if not match:
        raise ValueError("比分格式为 本方:对方，例如 3:7")
    target = tuple(map(int, match.groups()))
    if target not in scores:
        raise ValueError("该比分未出现在已校验的比分走势中")
    return scores.index(target)


def _score(ours: int, theirs: int) -> dict:
    return {"ours": ours, "theirs": theirs}


def _runs(scores: list[tuple[int, int]], start: int, end: int) -> list[dict]:
    output = []
    for won, rounds in groupby(range(start + 1, end + 1), key=lambda n: scores[n][0] > scores[n - 1][0]):
        numbers = list(rounds)
        output.append({"outcome": "胜" if won else "负", "rounds": len(numbers),
                       "first_round": numbers[0], "last_round": numbers[-1],
                       "start_score": _score(*scores[numbers[0] - 1]), "end_score": _score(*scores[numbers[-1]])})
    return output


def _visible_death(row: dict, team: dict) -> bool:
    return row.get("attacker_steamid") in team or row.get("user_steamid") in team


def _first_visible(deaths: list[dict], rows: list[dict], team: dict) -> dict | None:
    first = next(iter(features.first_kills_per_round(deaths)), None)
    if first is None:
        return None
    actors = {first.get("attacker_steamid"): "opening_kills", first.get("user_steamid"): "opening_deaths"}
    if any(r.get("steamid") in team and r.get(actors.get(r["steamid"])) == 1 for r in rows):
        return _project_event(first, "player_death", team)
    return None


def _trade_pairs(deaths: list[dict], team: dict) -> list[dict]:
    # Older events may lack an index. An index derived from the ordered list identifies each event
    # within this round and retains the existing same-tick ambiguity handling.
    indexed = [{**row, "event_index": index} for index, row in enumerate(deaths)
               if _number(row.get("game_time_seconds"))]
    pairs, _ = features.build_trades(indexed)
    return [{"trader": team[row["trader_steamid"]].get("name"),
             "teammate": team[row["traded_steamid"]].get("name"),
             "death_tick": row["death"]["tick"], "kill_tick": row["kill"]["tick"],
             "delay_seconds": row["delay_seconds"]}
            for row in pairs if row["trader_steamid"] in team and row["traded_steamid"] in team]


def inspect_match_turning_points(
    store: Any, match_id: str, start_score: str | None = None, end_score: str | None = None,
    limit: int = 3, evidence_cursor: int = 0,
) -> dict:
    """查看已校验的单场比分走势。双方比分用 本方:对方，如 3:7。可指定起止比分（含打到结束比分的回合），
    省略两者时按连续同胜负的回合数选最长转折片段，limit 为 1 至 10。每页最多八个证据回合，
    用 next_evidence_cursor 继续查询，或用回合引用调用 get_round 展开事件。
    """
    if not 1 <= limit <= 10:
        raise ValueError("limit 须为 1 至 10")
    if evidence_cursor < 0:
        raise ValueError("evidence_cursor 须为非负整数")
    job = _lookup(store, match_id)
    view = match_summary(store, job)
    parsed = store.parsed(job)
    progress = _score_progression(store, job, view["score"]) if view["score"] is not None else None
    if parsed is None or progress is None:
        return {"match": view, "score_progression": None, "streaks": [], "segments": [],
                "evidence_rounds_total": 0, "next_evidence_cursor": None,
                "coverage": "缺少能逐回合核对到终场的本方比分证据"}
    scores = [(0, 0), *(entry[:2] for entry in progress)]
    runs = _runs(scores, 0, len(progress))
    if start_score is not None or end_score is not None:
        start = _score_arg(start_score, scores) if start_score is not None else 0
        end = _score_arg(end_score, scores) if end_score is not None else len(progress)
        if start >= end:
            raise ValueError("结束比分必须晚于起始比分")
        segments = [{"first_round": start + 1, "last_round": end, "start_score": _score(*scores[start]),
                     "end_score": _score(*scores[end]), "streaks": _runs(scores, start, end)}]
    else:
        segments = sorted(runs, key=lambda row: (-row["rounds"], row["first_round"]))[:limit]
    team = {sid: {**row, "name": row["name"][:48] if isinstance(row.get("name"), str) else None}
            for sid, row in _participants(job).items()}
    rounds = _rounds(store, parsed)
    rows = _rows_by_round(store, parsed, rounds)
    deaths = _events(store, parsed, rounds, "player_death")
    bombs = {kind: _events(store, parsed, rounds, kind) for kind in BOMB_EVENTS}
    trajectory = [{"round": n, "score": _score(ours, theirs), "side": side,
                   "outcome": "胜" if ours > scores[n - 1][0] else "负"}
                  for n, (ours, theirs, side) in enumerate(progress, 1)]
    selected_rounds = [n for segment in segments for n in range(segment["first_round"], segment["last_round"] + 1)]
    stop = evidence_cursor + EVIDENCE_ROUNDS_PER_PAGE
    page = set(selected_rounds[evidence_cursor:stop])
    detailed = []
    for segment in segments:
        entries = []
        for n in range(segment["first_round"], segment["last_round"] + 1):
            if n not in page:
                continue
            live_deaths = [row for row in deaths.get(n, []) if features.live(row)]
            kills = [row for row in live_deaths if features.enemy(row)]
            objectives = sorted((_project_event(row, kind, team) for kind, grouped in bombs.items()
                                 for row in grouped.get(n, []) if features.live(row)), key=lambda e: e["tick"])
            events = [_project_event(row, "player_death", team) for row in live_deaths if _visible_death(row, team)]
            trades = _trade_pairs(kills, team)
            entries.append({**trajectory[n - 1], **_round_source(store, job, parsed, n),
                            "opening": _first_visible(kills, rows.get(n, []), team),
                            "trades": trades[:EVENT_EXAMPLES_PER_ROUND], "trades_total": len(trades),
                            "objectives": objectives[:EVENT_EXAMPLES_PER_ROUND], "objectives_total": len(objectives),
                            "key_events": sorted([*events, *objectives], key=lambda e: e["tick"])[:EVENT_EXAMPLES_PER_ROUND],
                            "key_events_total": len(events) + len(objectives)})
        detailed.append({**segment, "round_evidence": entries})
    return {"match": view, "score_progression": trajectory, "streaks": runs, "segments": detailed,
            "evidence_rounds_total": len(selected_rounds),
            "next_evidence_cursor": stop if stop < len(selected_rounds) else None,
            "coverage": "比分与终场相符。事件来自保存且可展示的记录；首杀须有逐回合统计核对。",
            "selection_rule": "指定比分时从起始比分后的回合开始，包含达到结束比分的回合。自动按连续同胜负回合数排序，同长度优先更早的片段。"}


def _scope(
    store: Any, player: str, map_name: str | None, after: str | None, before: str | None,
    last_n: int, limit: int,
) -> tuple[str, list[dict], dict]:
    if not 1 <= last_n <= 50 or not 1 <= limit <= 10:
        raise ValueError("last_n 须为 1 至 50，limit 须为 1 至 10")
    identity = resolve_player(store, player)
    jobs, excluded = select_matches(store, [player], map_name, after, before, last_n=last_n)
    return identity, jobs, {"map_name": map_name, "after": after, "before": before, "last_n": last_n,
                            "matches_selected": len(jobs), "excluded_unknown_date": excluded}


def _context(store: Any, job: dict, account: str) -> list[dict] | None:
    row = next((row for row in store.feature_rows(job) if row.get("steamid") == account), {})
    value = _object(row.get("personal_round_context"))
    version = value.get("version")
    if version in DEATH_TIMING and isinstance(value.get("events"), list):
        return [{**case, "timing_policy": version} for case in value["events"]]
    return None


def _case_source(
    store: Any, job: dict, parsed: Path, number: int, summary: dict, rows: list[dict],
    team: dict, account: str,
) -> dict:
    side = next((r.get("side") for r in rows if r.get("steamid") == account), None)
    return {**_round_source(store, job, parsed, number),
            "map_name": (job.get("match") or {}).get("map_name"),
            "side": side if side in {"T", "CT"} else None, "outcome": _outcome(summary, rows, team)}


def _openings(
    store: Any, job: dict, parsed: Path, account: str, rounds: dict, rows: dict,
    context: list[dict] | None,
) -> list[dict]:
    deaths = _events(store, parsed, rounds, "player_death")
    contextual = {e.get("round"): e for e in (context or []) if e.get("kind") == "opening_kill"}
    team = _participants(job)
    output = []
    for number, summary in rounds.items():
        round_rows = rows.get(number, [])
        personal = next((r for r in round_rows if r.get("steamid") == account), {})
        case = contextual.get(number, {})
        if personal.get("opening_kills") != 1 and not case:
            continue
        expected_tick = _object(case.get("event")).get("tick")
        kills = [e for e in deaths.get(number, []) if features.enemy(e)]
        first = next(iter(features.first_kills_per_round([e for e in kills if features.live(e)])), {})
        if first.get("attacker_steamid") == account and score_credit(first, "attacker"):
            if type(expected_tick) is not int or first["tick"] == expected_tick:
                expected_tick = first["tick"]
        credited = [e for e in kills if e.get("attacker_steamid") == account and score_credit(e, "attacker")]
        later_count = None
        if (type(expected_tick) is int and _count(personal.get("k")) and len(credited) == personal["k"]
                and any(e["tick"] == expected_tick and features.live(e) for e in credited)):
            later_count = sum(e["tick"] > expected_tick and features.live(e) for e in credited)
        timed = case.get("died_within_5_seconds")
        source = _case_source(store, job, parsed, number, summary, round_rows, team, account)
        if source["outcome"] is None and type(case.get("round_won")) is bool:
            source["outcome"] = "胜" if case["round_won"] else "负"
        output.append({**source, "tick": expected_tick if type(expected_tick) is int else None,
                       "died_within_5_seconds": timed if type(timed) is bool else None,
                       "later_kills": later_count})
    return output


def _rate(rows: list[dict], field: str, positive: Any, definition: str, limit: int) -> dict:
    known = [row for row in rows if row.get(field) is not None]
    yes = [row for row in known if row[field] == positive]
    no = [row for row in known if row[field] != positive]
    return {"definition": definition, "numerator": len(yes) if known else None,
            "denominator": len(known), "unknown_samples": len(rows) - len(known),
            "value": len(yes) / len(known) if known else None,
            "positive_examples": yes[:limit], "other_examples": no[:limit]}


def query_opening_conversion(
    store: Any, player: str, map_name: str | None = None, after: str | None = None,
    before: str | None = None, last_n: int = 20, limit: int = 3,
) -> dict:
    """统计本人首杀后的本方回合胜负、五秒内被敌方击杀及本人后续正式击杀，各项单列可核对分母。
    可指定地图、上海日期（含边界）及最近场数（默认 20，最多 50）。limit 为每类代表例数量（最多 10）。
    """
    identity, jobs, scope = _scope(store, player, map_name, after, before, last_n, limit)
    samples = []
    examined = missing_context = 0
    for job in jobs:
        parsed, account = store.parsed(job), _tracked_account(job, identity)
        if parsed is None or account is None or not (rounds := _rounds(store, parsed)):
            continue
        rows = _rows_by_round(store, parsed, rounds)
        context = _context(store, job, account)
        examined += 1
        missing_context += context is None
        samples.extend(_openings(store, job, parsed, account, rounds, rows, context))
    for sample in samples:
        count = sample["later_kills"]
        sample["has_later_kill"] = count > 0 if count is not None else None
    return {"player": identity, "scope": scope, "matches_examined": examined, "opening_rounds": len(samples),
            "matches_missing_context": missing_context,
            "round_win": _rate(samples, "outcome", "胜", "本方获胜 / 能确定本方胜负的本人首杀回合", limit),
            "death_within_5_seconds": _rate(samples, "died_within_5_seconds", True,
                                          "五秒内被敌方击杀 / 具备五秒阵亡证据的本人首杀回合", limit),
            "later_kill": _rate(samples, "has_later_kill", True,
                                "本人随后再次取得正式击杀 / 可判断后续击杀的本人首杀回合", limit),
            "limitation": "三项只描述首杀之后发生的事件，分别按证据覆盖计数。五秒项只统计被敌方击杀。"}


def _trade_cases(
    store: Any, job: dict, parsed: Path, account: str, rounds: dict, rows: dict,
) -> tuple[list[tuple[bool, dict]], int]:
    team = _participants(job)
    positions = coordination.Positions([
        row for row in store.parquet(parsed / "role_positions_v2.parquet", filters=[("steamid", "in", list(team))])
        if row.get("steamid") in team and type(row.get("tick")) is int
    ])
    takeovers = _events(store, parsed, rounds, "bot_takeover")
    deaths = _events(store, parsed, rounds, "player_death")
    cases = []
    unknown = 0
    for number, round_deaths in deaths.items():
        live_deaths = [e for e in round_deaths if features.live(e)]
        own_deaths = [e["tick"] for e in live_deaths if e.get("user_steamid") == account]
        kills = [e for e in live_deaths if features.enemy(e)]
        personal = next((row for row in rows.get(number, []) if row.get("steamid") == account), {})
        credited = [e for e in round_deaths if features.enemy(e) and e.get("attacker_steamid") == account
                    and score_credit(e, "attacker")]
        kills_complete = _count(personal.get("k")) and len(credited) == personal["k"]
        candidates = [e for e in kills if e.get("user_steamid") in team and e.get("user_steamid") != account]
        if takeovers.get(number) or any(e.get("user_bot_takeover") or e.get("attacker_bot_takeover") for e in live_deaths):
            unknown += len(candidates)
            continue
        summary = rounds[number]
        for death in candidates:
            tick, mate = death["tick"], death["user_steamid"]
            if any(own_tick < tick for own_tick in own_deaths):
                continue
            mine, theirs = positions.at(account, tick - 1), positions.at(mate, tick - 1)
            clock = death.get("game_time_seconds")
            if (tick in own_deaths or not _number(clock) or not mine or not theirs
                    or mine["tick"] != theirs["tick"] or mine["tick"] < summary.get("freeze_end_tick", tick)
                    or mine.get("team_num") != death["user_team_num"] or theirs.get("team_num") != death["user_team_num"]
                    or not _number(mine.get("game_time")) or not _number(theirs.get("game_time"))
                    or not all(0 <= clock - pos["game_time"] <= 1.5 for pos in (mine, theirs))
                    or not all(_number(pos.get(axis)) for pos in (mine, theirs) for axis in ("X", "Y", "Z"))):
                unknown += 1
                continue
            if not coordination._alive(mine) or not coordination._alive(theirs):
                unknown += 1
                continue
            distance = dist(tuple(mine[axis] for axis in ("X", "Y", "Z")),
                            tuple(theirs[axis] for axis in ("X", "Y", "Z")))
            if distance > TRADE_RADIUS:
                continue
            enemy_life = actor_life_key(death, "attacker")
            later = [e for e in kills if e.get("attacker_steamid") == account and score_credit(e, "attacker")
                     and e["tick"] > tick and actor_life_key(e, "user") == enemy_life]
            completed = next((e for e in later if _number(e.get("game_time_seconds"))
                              and 0 < e["game_time_seconds"] - clock <= TRADE_WINDOW), None)
            if completed is None and (not kills_complete
                                      or any(not _number(e.get("game_time_seconds")) for e in later)):
                unknown += 1
                continue
            cases.append((completed is not None, {
                **_case_source(store, job, parsed, number, summary, rows.get(number, []), team, account),
                "tick": tick, "teammate": team[mate].get("name"), "sample_tick": mine["tick"],
                "distance_units": round(distance, 1), "kill_tick": completed["tick"] if completed else None,
            }))
    return cases, unknown


def _death_cases(
    store: Any, job: dict, parsed: Path, account: str, rounds: dict, rows: dict, context: list[dict] | None,
) -> tuple[list[tuple[bool, dict]], int]:
    team = _participants(job)
    cases = []
    unknown = 0
    for case in context or []:
        number = case.get("round")
        if number not in rounds or case.get("kind") != "death":
            continue
        state = case.get("firing_damage_state")
        damage = case.get("enemy_damage_before_death")
        if not _count(damage) or (state != "dealt_damage" if damage else state not in {"fired_no_damage", "no_fire_no_damage"}):
            unknown += 1
            continue
        tick = _object(case.get("event")).get("tick")
        shots = case.get("firearm_shots_before_death")
        cases.append((damage > 0, {
            **_case_source(store, job, parsed, number, rounds[number], rows.get(number, []), team, account),
            "tick": tick if type(tick) is int else None, "enemy_damage_before_death": damage,
            "firearm_shots_before_death": shots if _count(shots) else None,
            "timing_policy": case["timing_policy"], "timing_scope": DEATH_TIMING[case["timing_policy"]],
        }))
    return cases, unknown


def _paired_cases(cases: list[tuple[bool, dict]], limit: int) -> tuple[list[dict], int]:
    groups = defaultdict(lambda: {True: [], False: []})
    for positive, case in cases:
        if case["map_name"] and case["side"]:
            groups[_map_key(case["map_name"]), case["side"], case.get("timing_policy")][positive].append(case)
    pairs = []
    for group in groups.values():
        pairs.extend({"positive": positive, "contrast": contrast}
                     for positive, contrast in zip(group[True], group[False]))
    return pairs[:limit], len(pairs)


def compare_round_examples(
    store: Any, player: str, topic: Literal["trade", "opening", "zero_damage_death"],
    map_name: str | None = None, after: str | None = None, before: str | None = None,
    last_n: int = 20, limit: int = 3,
) -> dict:
    """按同地图和阵营配对同类正反例。trade 为可核对的补枪机会，opening 为首杀后五秒内是否被敌人击杀的对照，
    zero_damage_death 为阵亡前有伤害与无伤害的对照。可指定地图、上海日期（含边界）、最近场数（最多 50）。
    limit 为最多返回的配对数（1 至 10）。样本带当前解析引用。
    """
    if topic not in TOPIC_RULES:
        raise ValueError("topic 须为 trade、opening 或 zero_damage_death")
    identity, jobs, scope = _scope(store, player, map_name, after, before, last_n, limit)
    cases = []
    examined = unknown = missing_context = 0
    for job in jobs:
        parsed, account = store.parsed(job), _tracked_account(job, identity)
        if parsed is None or account is None or not (rounds := _rounds(store, parsed)):
            continue
        rows = _rows_by_round(store, parsed, rounds)
        examined += 1
        context = _context(store, job, account) if topic != "trade" else None
        if topic == "trade":
            local, unavailable = _trade_cases(store, job, parsed, account, rounds, rows)
        elif topic == "zero_damage_death":
            missing_context += context is None
            local, unavailable = _death_cases(store, job, parsed, account, rounds, rows, context)
        else:
            missing_context += context is None
            openings = _openings(store, job, parsed, account, rounds, rows, context)
            local = [(not row["died_within_5_seconds"], row) for row in openings
                     if row["died_within_5_seconds"] is not None]
            unavailable = len(openings) - len(local)
        cases.extend(local)
        unknown += unavailable
    pairs, pair_count = _paired_cases(cases, limit)
    positive = sum(result for result, _ in cases)
    return {"player": identity, "topic": topic, "scope": scope, "matches_examined": examined,
            "definition": TOPIC_RULES[topic], "matching_rule": "在同地图和同阵营内各取一个案例。",
            "coverage": {"positive_samples": positive, "contrast_samples": len(cases) - positive,
                         "unknown_samples": unknown, "matches_missing_context": missing_context,
                         "matched_pairs": pair_count},
            "pairs": pairs,
            "limitation": "补枪机会使用逐秒位置估算同队距离，视线、路线及敌方位置未知。五秒未完成和无伤阵亡均为观察结果。"}
