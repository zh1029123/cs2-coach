"""Read-only projections of validated local round evidence and saved reports."""

from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
import re
from typing import Any, Literal

from . import coach, coordination, crossmatch
from .analysis_review import READABLE_CROSS_INPUTS
from .mcp_stats import resolve_player, select_matches


EVENTS = {
    "player_death": "击杀或阵亡", "player_hurt": "伤害", "weapon_fire": "开火",
    "player_blind": "致盲", "bomb_planted": "下包", "bomb_defused": "拆包",
    "bomb_exploded": "炸弹爆炸", "flashbang_detonate": "闪光弹爆开",
    "hegrenade_detonate": "高爆手雷爆开", "smokegrenade_detonate": "烟雾弹爆开",
    "inferno_startburn": "开始燃烧",
}
CASES = {
    "opening_death_5s": "拿到首杀后五秒内被敌方击杀",
    "zero_damage_death": "本回合截至阵亡未造成敌方伤害",
    "multi_kill_round_loss": "本人至少两次击杀且本方输掉该回合",
}
CASE_DENOMINATORS = {
    "opening_death_5s": "可核对首杀到本人阵亡时间的首杀次数",
    "zero_damage_death": "按各归档版本的时间边界能判定开火和对敌伤害的本人阵亡次数",
    "multi_kill_round_loss": "有本人击杀计数且可确定本方胜负的回合数",
}
DEATH_TIMING = {
    "personal_round_context_v1": "截至阵亡所在时刻末，包含同一时刻事件",
    "personal_round_context_v2": "严格早于阵亡，同一时刻的事件另列",
}
ROUND_FIELDS = ("k", "d", "a", "live_damage", "opening_kills", "opening_deaths")
ACTORS = {"attacker": "攻击者", "user": "事件参与者", "assister": "助攻者"}


def _object(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _digest(value: Any) -> str:
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _number(value: Any) -> bool:
    return type(value) in (int, float) and isfinite(value)


def _participants(job: dict) -> dict:
    return {p["steamid"]: p for p in job.get("players", []) if p.get("status") != "absent"}


def _tracked_account(job: dict, identity: str) -> str | None:
    return next((sid for sid, p in _participants(job).items()
                 if p.get("canonical_steamid") == identity and p.get("status") != "teammate"), None)


def _lookup(store: Any, match_id: str) -> dict:
    for job in store.jobs():
        if job["id"] == match_id:
            return job
    raise ValueError("比赛不存在或不可访问")


def _page(items: list, cursor: int, limit: int) -> dict:
    _check_page(cursor, limit)
    stop = cursor + limit
    return {"items": items[cursor:stop], "total": len(items),
            "next_cursor": stop if stop < len(items) else None}


def _check_page(cursor: int, limit: int) -> None:
    if cursor < 0 or not 1 <= limit <= 50:
        raise ValueError("cursor 必须为非负整数，limit 必须在 1 到 50 之间")


def _round_source(store: Any, job: dict, parsed: Path, number: int) -> dict:
    return {"match_id": job["id"], "round": number,
            "reference": f"round:{job['id']}:{number}:{_digest(parsed.name)}", "link": store.link(job["id"])}


def _rounds(store: Any, parsed: Path) -> dict:
    match = _object(store.json(parsed / "match.json"))
    return {r["round"]: r for r in match.get("rounds", []) if type(r.get("round")) is int}


def _round_rows(store: Any, parsed: Path, number: int | None) -> list:
    filters = [("round", "=", number)] if number is not None else None
    return store.parquet(parsed / "player_rounds.parquet", filters=filters)


def _outcome(summary: dict, rows: list, team: dict) -> str | None:
    sides = {r.get("side") for r in rows if r.get("steamid") in team}
    if len(sides) != 1 or not sides <= {"CT", "T"} or summary.get("winner") not in ("CT", "T"):
        return None
    return "胜" if summary["winner"] in sides else "负"


def _project_event(event: dict, event_type: str, team: dict) -> dict:
    actors = {}
    for prefix, role in ACTORS.items():
        account = event.get(f"{prefix}_steamid")
        if account in team:
            player = team[account]
            actors[role] = {"team": "本方", "name": player.get("name"), "steamid": account}
        elif account is not None or event.get(f"{prefix}_team_num") in (2, 3):
            actors[role] = {"team": "非本方或身份未知"}
    result = {"kind": event_type, "label": EVENTS[event_type], "tick": event["tick"], "actors": actors}
    elapsed = event.get("round_elapsed_seconds")
    if _number(elapsed):
        result["elapsed_seconds"] = elapsed
    if event.get("post_round") is True:
        result["phase"] = "回合结束后"
    elif event.get("pre_live") is True:
        result["phase"] = "冻结期"
    weapon = event.get("weapon")
    if isinstance(weapon, str) and re.fullmatch(r"[a-zA-Z0-9_]{1,48}", weapon):
        result["weapon"] = weapon
    for source, name in (("effective_damage", "damage"), ("blind_duration", "blind_seconds")):
        value = event.get(source)
        if _number(value):
            result[name] = value
    if type(event.get("headshot")) is bool:
        result["headshot"] = event["headshot"]
    return result


def _timeline(store: Any, parsed: Path, team: dict, rounds: dict, number: int | None,
              account: str | None, event_type: str | None) -> list:
    filters = [("analysis_round", "=", number)] if number is not None else None
    result = []
    for kind in [event_type] if event_type else EVENTS:
        for event in store.parquet(parsed / "events" / f"{kind}.parquet", filters=filters):
            n, tick = event.get("analysis_round"), event.get("tick")
            if n not in rounds or type(tick) is not int or (number is not None and n != number):
                continue
            actors = {event.get(f"{p}_steamid") for p in ACTORS}
            if account and account not in actors:
                continue
            if not actors.intersection(team) and kind not in {"bomb_planted", "bomb_defused", "bomb_exploded"}:
                continue
            result.append({"round": n, **_project_event(event, kind, team)})
    return sorted(result, key=lambda row: (row["round"], row["tick"], row["kind"]))


def _add_version_sample(groups, version, numerator, denominator):
    if version and denominator:
        group = groups.setdefault(version, {"numerator": 0, "denominator": 0, "matches": 0})
        group["numerator"] += numerator
        group["denominator"] += denominator
        group["matches"] += 1
        group["value"] = group["numerator"] / group["denominator"]


def _case_rows(store: Any, job: dict, parsed: Path, account: str, rounds: dict,
               number: int | None, case_type: str) -> tuple[list, int, int, bool, str | None]:
    output = []
    version = None
    covered = unknown = 0
    if case_type == "multi_kill_round_loss":
        team = _participants(job)
        rows_by_round: dict[int, list] = {}
        for row in _round_rows(store, parsed, number):
            if row.get("round") in rounds:
                rows_by_round.setdefault(row["round"], []).append(row)
        for n, rows in rows_by_round.items():
            player = next((r for r in rows if r.get("steamid") == account), {})
            if not player:
                continue
            outcome = _outcome(rounds[n], rows, team)
            if not _count(player.get("k")) or outcome is None:
                unknown += 1
                continue
            covered += 1
            if player["k"] >= 2 and outcome == "负":
                output.append({"round": n, "kills": player["k"], "outcome": "负"})
    else:
        feature = next((r for r in store.feature_rows(job) if r.get("steamid") == account), {})
        context = _object(feature.get("personal_round_context"))
        if context.get("version") not in DEATH_TIMING:
            return [], 0, 0, True, None
        if case_type == "zero_damage_death":
            version = context["version"]
        for case in context.get("events", []):
            n = case.get("round")
            if n not in rounds or (number is not None and n != number):
                continue
            result = {"round": n}
            if case_type == "opening_death_5s":
                if case.get("kind") != "opening_kill":
                    continue
                timed = case.get("died_within_5_seconds")
                if type(timed) is not bool:
                    unknown += 1
                    continue
                covered += 1
                if not timed:
                    continue
                result["death_ticks"] = [e["tick"] for e in case.get("evidence", []) if type(e.get("tick")) is int][:5]
            else:
                if case.get("kind") != "death":
                    continue
                state, damage = case.get("firing_damage_state"), case.get("enemy_damage_before_death")
                if state not in {"dealt_damage", "fired_no_damage", "no_fire_no_damage"} or not _count(damage):
                    unknown += 1
                    continue
                covered += 1
                if damage != 0 or state == "dealt_damage":
                    continue
                result.update(enemy_damage_before_death=0, timing_policy=version, timing_scope=DEATH_TIMING[version])
                shots = case.get("firearm_shots_before_death")
                if type(shots) is int:
                    result["firearm_shots_before_death"] = shots
            tick = _object(case.get("event")).get("tick")
            if type(tick) is int:
                result["tick"] = tick
            output.append(result)
    rows = [{"kind": case_type, "label": CASES[case_type], **item}
            for item in sorted(output, key=lambda row: (row["round"], row.get("tick", 0)))]
    return rows, covered, unknown, False, version


def find_round_events(store: Any, match_id: str | None = None, round_number: int | None = None,
                      player: str | None = None, event_type: str | None = None,
                      map_name: str | None = None, after: str | None = None, before: str | None = None,
                      last_n: int | None = None, cursor: int = 0, limit: int = 50) -> dict:
    """找单场或近期正式回合的本方事件。event_type 支持 player_death、player_hurt、weapon_fire、
    player_blind、炸弹和主要道具事件，以及 opening_death_5s、zero_damage_death、multi_kill_round_loss。
    查跨场或特殊案例时须指定玩家，默认近 20 场、最多 50 场。after/before 为上海日期（含边界）。
    每页最多 50 条。用返回的比赛 ID、回合号、reference 调用 get_round 回看。
    """
    _check_page(cursor, limit)
    if round_number is not None and round_number < 1:
        raise ValueError("回合号必须从 1 开始")
    if event_type and event_type not in EVENTS and event_type not in CASES:
        raise ValueError("未知事件类型")
    if (not match_id or event_type in CASES) and not player:
        raise ValueError("跨场事件和指定案例需要玩家")
    if last_n is not None and not 1 <= last_n <= 50:
        raise ValueError("last_n 必须在 1 到 50 之间")
    identity = resolve_player(store, player) if player else None
    if match_id and not (map_name or after or before):
        jobs, excluded = [_lookup(store, match_id)], 0
    else:
        if match_id:
            _lookup(store, match_id)
        jobs, excluded = select_matches(store, [player] if player else None, map_name, after, before,
                                        last_n=(last_n or 20) if not match_id else None)
        if match_id:
            jobs = [job for job in jobs if job["id"] == match_id]
    items = []
    total = 0
    examined = covered = unknown = missing_matches = 0
    versions = {}
    for job in jobs:
        parsed = store.parsed(job)
        account = _tracked_account(job, identity) if identity else None
        if parsed is None or (identity and account is None):
            continue
        rounds = _rounds(store, parsed)
        if not rounds or (round_number is not None and round_number not in rounds):
            continue
        examined += 1
        if event_type in CASES:
            rows, n_covered, n_unknown, missing, version = _case_rows(store, job, parsed, account, rounds, round_number, event_type)
            _add_version_sample(versions, version, len(rows), n_covered)
            covered += n_covered
            unknown += n_unknown
            missing_matches += missing
        else:
            rows = _timeline(store, parsed, _participants(job), rounds, round_number, account, event_type)
        start, stop = max(cursor - total, 0), max(cursor + limit - total, 0)
        items.extend({**row, **_round_source(store, job, parsed, row["round"])} for row in rows[start:stop])
        total += len(rows)
    result = {"items": items, "total": total, "next_cursor": cursor + limit if cursor + limit < total else None,
              "matches_selected": len(jobs), "matches_examined": examined,
              "excluded_unknown_date": excluded,
              "limitation": "只查询当前已校验的正式回合；特殊案例使用已有逐回合证据，旧解析可能缺少个人过程样本。"
                            "首杀后五秒内被敌人击杀只记录事件顺序和时间。"}
    if event_type in CASES:
        result["coverage"] = {"definition": CASE_DENOMINATORS[event_type], "numerator": total if covered else None,
                              "denominator": covered, "unknown_samples": unknown, "matches_missing_context": missing_matches,
                              "value": total / covered if covered else None}
        if versions:
            result["coverage"]["versions"] = versions
        if len(versions) > 1:
            result["coverage"].update(numerator=None, denominator=None, value=None, status="mixed_versions")
    return result


def get_round(store: Any, match_id: str, round_number: int, reference: str | None = None,
              cursor: int = 0, limit: int = 50) -> dict:
    """读取指定回合的本方统计和事件时间线，每页最多 50 条。reference 可核对原查询的解析版本。"""
    _check_page(cursor, limit)
    job = _lookup(store, match_id)
    parsed = store.parsed(job)
    if parsed is None:
        raise ValueError("比赛没有当前已校验的解析结果")
    source = _round_source(store, job, parsed, round_number)
    if reference is not None and reference != source["reference"]:
        raise ValueError("回合引用已过期或与所选回合不符")
    rounds = _rounds(store, parsed)
    if round_number not in rounds:
        raise ValueError("正式回合不存在")
    summary = rounds[round_number]
    team = _participants(job)
    rows = [row for row in _round_rows(store, parsed, round_number) if row.get("round") == round_number]
    players = [{"steamid": row["steamid"], "name": team[row["steamid"]].get("name"),
                **{field: row[field] for field in ROUND_FIELDS if _number(row.get(field))}}
               for row in rows if row.get("steamid") in team]
    events = _timeline(store, parsed, team, rounds, round_number, None, None)
    return {**source, "outcome": _outcome(summary, rows, team), "players": players,
            "start_tick": summary.get("start_tick"), "live_tick": summary.get("freeze_end_tick"),
            "end_tick": summary.get("end_tick"), "events": _page(events, cursor, limit)}


# Use only additive statistics. Medians of per-match medians would not describe the pooled sample.
PAIR_RATES = {
    "trade_given": ("trade", "mate_died_i_traded", "successes", "opportunities", "我为队友完成补枪"),
    "trade_received": ("trade", "i_died_mate_traded", "successes", "opportunities", "队友为我完成补枪"),
    "two_v_n": ("two_v_n", None, "wins", "entries", "只剩这两名队友时的回合胜率"),
    "entry_follow_up": ("entry", None, "mate_followed_up", "paired_first_contacts", "成对进场后队友跟进"),
}
PAIR_COUNTS = {
    "flash_given": ("flash", "i_flashed_for_mate_kill", "我丢闪、队友拿到击杀"),
    "flash_received": ("flash", "mate_flashed_for_my_kill", "队友丢闪、我拿到击杀"),
    "flash_follow_up": ("flash", "follow_up_kills_after_mate_flash", "队友闪到敌人后三秒内我击杀该敌人"),
    "shared_kills": ("shared_kills", "total", "一人打伤敌人、另一人同回合击杀"),
    "focus_fire": ("space", "focus_fire_events", "三秒内先后打中同一名敌人"),
    "retaliations": ("space", "mate_retaliations", "获附近队友三秒内回应的受击事件数"),
    "synchronized_advances": ("space", "synchronized_advances", "起始近距且同窗双人移动"),
    "utility_received": ("utility", "mate_utility_then_my_kill", "队友道具生效后三秒内我击杀该敌人"),
    "utility_given": ("utility", "my_utility_then_mate_kill", "我道具生效后三秒内队友击杀该敌人"),
}
PAIR_DEFINITIONS = {
    "trade_given": coordination.POLICY["definitions"]["trade_mate_died_i_traded"],
    "trade_received": coordination.POLICY["definitions"]["trade_i_died_mate_traded"],
    "two_v_n": coordination.POLICY["definitions"]["two_v_n"],
    "entry_follow_up": coordination.POLICY["definitions"]["entry"],
}


def _count(value: Any) -> bool:
    return type(value) is int and value >= 0


def query_partnership(store: Any, player: str, teammate: str, map_name: str | None = None,
                      after: str | None = None, before: str | None = None, last_n: int | None = None) -> dict:
    """汇总两名名单内玩家同队上场时已保存的配合事实和分母。可指定地图、上海日期范围或最近场数。"""
    first, second = resolve_player(store, player), resolve_player(store, teammate)
    if first == second:
        raise ValueError("请选择两名不同的队友")
    jobs, excluded = select_matches(store, [player, teammate], map_name, after, before, last_n=last_n)
    rate_samples: dict[str, list[tuple[int, int]]] = {key: [] for key in PAIR_RATES}
    count_samples: dict[str, list[int]] = {key: [] for key in PAIR_COUNTS}
    coverage_rounds = 0
    sources = []
    groups = {}
    for job in jobs:
        parsed = store.parsed(job)
        if parsed is None:
            continue
        sidecar = _object(store.json(parsed / coordination.SIDECAR))
        if sidecar.get("source_demo_sha256") != job["id"] or sidecar.get("parsed_run") != parsed.name:
            continue
        row = _object(_object(sidecar.get("players")).get(_tracked_account(job, first)))
        pair = _object(_object(row.get("pairs")).get(_tracked_account(job, second)))
        if not pair:
            continue
        version = _object(sidecar.get("policy")).get("version")
        groups.setdefault(version, []).append((job, pair, _object(row.get("coverage")).get("rounds")))
    version = coordination.preferred_pair_version(groups)
    for job, pair, rounds in groups.get(version, []) if version else []:
        if _count(rounds):
            coverage_rounds += rounds
        sources.append({"match_id": job["id"], "link": store.link(job["id"]), "rounds_examined": rounds if _count(rounds) else None})
        for key, (group, subgroup, num, den, _) in PAIR_RATES.items():
            values = _object(pair.get(group))
            if subgroup:
                values = _object(values.get(subgroup))
            n, d = values.get(num), values.get(den)
            if _count(n) and _count(d) and n <= d:
                rate_samples[key].append((n, d))
        for key, (group, field, _) in PAIR_COUNTS.items():
            value = _object(pair.get(group)).get(field)
            if _count(value):
                count_samples[key].append(value)
    metrics = {}
    for key, samples in rate_samples.items():
        numerator = sum(n for n, _ in samples) if samples else None
        denominator = sum(d for _, d in samples) if samples else None
        metrics[key] = {"label": PAIR_RATES[key][-1], "definition": PAIR_DEFINITIONS[key], "unit": "ratio",
                        "numerator": numerator, "denominator": denominator,
                        "value": numerator / denominator if denominator else None, "matches_covered": len(samples)}
    for key, samples in count_samples.items():
        metrics[key] = {"label": PAIR_COUNTS[key][-1], "unit": "count",
                        "value": sum(samples) if samples else None, "matches_covered": len(samples)}
    return {"player": first, "teammate": second, "policy_version": version, "matches_selected": len(jobs),
            "matches_covered": len(sources), "rounds_examined": coverage_rounds if any(s["rounds_examined"] is not None for s in sources) else None,
            "excluded_unknown_date": excluded, "metrics": metrics, "sources": sources,
            "scope": "两人同队上场且当前解析保存了配合证据的正式回合",
            "limitations": coordination.POLICY["limitations"]}


REPORT_SECTIONS = {
    "match": ("strengths", "improvements", "cases", "training"),
    "cross": ("stable_strengths", "repeated", "improved", "declined", "changes", "next_window"),
}
REPORT_TEXT_FIELDS = ("title", "detail", "observation", "interpretation", "applicability", "priority_reason",
                      "suggestion", "trigger", "exercise", "next_match_check")
SAFE_EVIDENCE = {
    **{"base_" + k: label for k, label in coach.BASIC_LABELS.items()},
    **{"metric_" + k: label for k, label in coach.FEATURE_LABELS.items()},
    "personal_process": "本人回合过程", "clutches_by_size": "分级残局",
    "mean_trade_delay_seconds": "平均补枪间隔", "economy_by_round": "逐回合装备",
    "coordination": "队友配合",
    "local_rating": "本地评分", "rws": "经典 RWS", "utility": "道具使用与效果",
    "utility_flash": "闪光效果", "utility_damage": "道具伤害", "sniper": "狙击枪使用",
    "movement_proxy": "步枪移动后停稳再开火估算", "round_patterns": "回合模式",
    "cross_window": "十场合计", "cross_phase_early": "前五场", "cross_phase_late": "后五场",
}
INTERNAL_TEXT = re.compile(r"(?:metric_[a-zA-Z0-9_]+|coord_mate_[a-zA-Z0-9_]+|round_[a-zA-Z0-9_]+|"
                           r"cross_[a-zA-Z0-9_]+|splits|local_rating|(?<!\d)\d{17}(?!\d))")


def _body_text(value: Any, size: int = 600) -> str | None:
    if not isinstance(value, str):
        return None
    text = INTERNAL_TEXT.sub("〔本地证据〕", value.strip()[:size])
    return text or None


def _report_source(store: Any, record: dict, ref: str, job_by_id: dict) -> dict | None:
    evidence = _object(_object(record["saved"].get("evidence")).get(ref))
    if not evidence or ref in {"splits", "cross_splits"} or evidence.get("kind") == "splits":
        return None
    if record["kind"] == "match":
        job, parsed = record["job"], record["parsed"]
        if record["status"] != "outdated":
            number = evidence.get("round")
            if type(number) is int and number in record["rounds"]:
                return {"label": f"第 {number} 回合", **_round_source(store, job, parsed, number)}
        label = SAFE_EVIDENCE.get(ref)
        if ref.startswith("playstyle_"):
            from .playstyle_input import LABELS
            label = LABELS.get(ref.removeprefix("playstyle_")) or {
                "playstyle_late_clutch": "残局进入率", "playstyle_multikill_rate": "多杀回合占比",
                "playstyle_throws_per_round": "每回合投掷数"}.get(ref)
        if re.fullmatch(r"coord_mate_\d+", ref):
            label = "与队友的配合"
        if label:
            return {"label": label, "match_id": job["id"], "link": record["link"]}
    else:
        slot = re.fullmatch(r"cross_match_([1-9]|10)", ref)
        if slot:
            order = int(slot[1])
            match_id = record["members"][order - 1]
            if match_id in job_by_id and _object(evidence.get("data")).get("match_id") == match_id:
                return {"label": f"第 {order} 场比赛", "match_id": match_id, "link": store.link(match_id)}
        if ref in SAFE_EVIDENCE:
            return {"label": SAFE_EVIDENCE[ref], "link": record["link"]}
    return None


def _body(store: Any, record: dict, job_by_id: dict) -> dict:
    report = record["saved"]["report"]

    def item(row: dict) -> dict:
        result = {field: text for field in REPORT_TEXT_FIELDS if (text := _body_text(row.get(field)))}
        for field, values in (("confidence", ("supported", "tentative")),
                              ("kind", ("next_match", "practice", "replay_check")),
                              ("direction", ("improved", "declined", "uncertain"))):
            if row.get(field) in values:
                result[field] = row[field]
        refs = row.get("evidence_ids")
        refs = refs[:4] if isinstance(refs, list) else [row.get("evidence_id")]
        evidence = [_report_source(store, record, ref, job_by_id) for ref in refs if isinstance(ref, str)]
        if any(evidence):
            result["evidence"] = [value for value in evidence if value]
        return result

    def items(rows: Any) -> list:
        return [value for row in rows[:8] if isinstance(row, dict) and (value := item(row))] if isinstance(rows, list) else []

    limitations = report.get("limitations")
    result = {"summary": _body_text(report.get("summary")),
              "limitations": [text for entry in limitations[:8] if (text := _body_text(entry))]
              if isinstance(limitations, list) else []}
    for section in REPORT_SECTIONS[record["kind"]]:
        if section in report:
            result[section] = items(report[section])
    if record["kind"] == "match" and isinstance(report.get("coordination"), dict):
        section = report["coordination"]
        result["coordination"] = {"summary": _body_text(section.get("summary")), "items": items(section.get("items"))}
    return result


def _complete(saved: Any) -> bool:
    return isinstance(saved, dict) and saved.get("status") == "complete" and bool(_object(saved.get("report")))


def _single_record(store: Any, job: dict, identity: str) -> dict | None:
    account = _tracked_account(job, identity)
    if account is None:
        return None
    parsed = store.parsed(job)
    if parsed is None:
        return None
    saved = store.report(job, account)
    if not _complete(saved) or saved.get("match_id") != job["id"] or saved.get("steamid") != account:
        return None
    if saved.get("parsed_run") != parsed.name:
        status = "outdated"
    elif saved.get("prompt_version") != coach.PROMPT_VERSION or saved.get("input_version") != coach.INPUT_VERSION:
        status = "historical"
    else:
        status = "current"
    return {"kind": "match", "status": status, "job": job, "parsed": parsed, "saved": saved,
            "rounds": _rounds(store, parsed), "link": store.link(job["id"], account),
            "reference": f"match:{job['id']}:{identity}:{_digest([parsed.name, saved])}"}


def _cross_records(store: Any, identity: str, job_by_id: dict) -> list:
    blocks = store.block_match_ids(identity)
    if not blocks:
        return []
    chosen = {}
    for path in store.cross_paths(identity):
        saved = store.json(path)
        if not _complete(saved) or saved.get("steamid") != identity:
            continue
        members = saved.get("match_ids")
        if not isinstance(members, list) or len(members) != 10 or any(not isinstance(mid, str) for mid in members):
            continue
        members = tuple(members)
        index = blocks.get(members)
        if index is None or not all(mid in job_by_id and _tracked_account(job_by_id[mid], identity) for mid in members):
            continue
        if saved.get("block_index") not in (None, index):
            continue
        window_id = _digest(members)
        current = saved.get("input_version") == crossmatch.INPUT_VERSION
        order = (current, str(saved.get("completed_at") or ""), path.parent.name)
        if members in chosen and chosen[members][0] >= order:
            continue
        link = (store.cross_link(identity, window_id) if saved.get("input_version") in READABLE_CROSS_INPUTS
                else store.link(None, identity))
        chosen[members] = (order, {"kind": "cross", "status": "current" if current else "historical",
                                   "members": members, "block_index": index, "link": link, "saved": saved,
                                   "reference": f"cross:{identity}:{window_id}:{_digest(saved)}"})
    return [record for _, record in chosen.values()]


def _report_result(record: dict) -> dict:
    status = record["status"]
    output = {"reference": record["reference"], "kind": record["kind"], "status": status, "link": record["link"],
              "completed_at": record["saved"].get("completed_at")}
    if record["kind"] == "match":
        job = record["job"]
        output.update(match_id=job["id"], map_name=_object(job.get("match")).get("map_name"))
    else:
        output.update(block_index=record["block_index"], match_ids=list(record["members"]))
    return output


def search_reports(store: Any, player: str, query: str | None = None, kind: Literal["match", "cross"] | None = None,
                   map_name: str | None = None, after: str | None = None, before: str | None = None,
                   cursor: int = 0, limit: int = 20) -> dict:
    """按玩家及可选主题检索已保存的单场与十局复盘，返回可交给 read_report 的版本绑定引用。
    检索词最多 200 字符，每页最多 50 条。地图和日期筛选十局报告时，只需窗口中至少一场符合条件。
    """
    _check_page(cursor, limit)
    if query is not None and len(query) > 200:
        raise ValueError("检索词最多 200 字符")
    identity = resolve_player(store, player)
    all_jobs = {job["id"]: job for job in store.jobs()}
    if map_name or after or before:
        selected, excluded = select_matches(store, [player], map_name, after, before)
    else:
        selected, excluded = list(all_jobs.values()), 0
    records = []
    if kind in (None, "match"):
        records.extend(record for job in selected if (record := _single_record(store, job, identity)))
    if kind in (None, "cross"):
        selected_ids = {job["id"] for job in selected}
        records.extend(record for record in _cross_records(store, identity, all_jobs)
                       if selected_ids.intersection(record["members"]))
    records.sort(key=lambda r: (str(r["saved"].get("completed_at") or ""), r["reference"]), reverse=True)
    keyword = (query or "").strip().casefold()
    items = []
    for record in records:
        if record["status"] == "outdated":
            if not keyword:
                items.append(_report_result(record))
            continue
        if not keyword:
            items.append({**_report_result(record), "summary": _body_text(record["saved"]["report"].get("summary"))})
            continue
        body = _body(store, record, all_jobs)
        sections = [section for section, value in body.items() if keyword in json.dumps(value, ensure_ascii=False).casefold()]
        if sections:
            items.append({**_report_result(record), "summary": body["summary"], "matched_sections": sections})
    return {**_page(items, cursor, limit), "excluded_unknown_date": excluded}


def read_report(store: Any, reference: str, section: str | None = None) -> dict:
    """用 search_reports 的引用读取复盘正文与证据链接。section 可指定返回的 sections 中的一节。"""
    parts = reference.split(":")
    if len(parts) != 4 or parts[0] not in ("match", "cross") or not re.fullmatch(r"[0-9a-f]{64}", parts[3]):
        raise ValueError("无效的报告引用")
    kind, first, second, _ = parts
    if kind == "match":
        identity = resolve_player(store, second)
        record = _single_record(store, _lookup(store, first), identity)
    else:
        identity = resolve_player(store, first)
        record = None
    job_by_id = {job["id"]: job for job in store.jobs()}
    if kind == "cross":
        record = next((entry for entry in _cross_records(store, identity, job_by_id) if entry["reference"] == reference), None)
    if record is None or record["reference"] != reference:
        raise ValueError("报告引用已过期或不可访问")
    result = _report_result(record)
    if record["status"] == "outdated":
        return {**result, "sections": [], "report": None, "limitation": "该复盘使用旧解析结果，当前解析无法核对其证据"}
    body = _body(store, record, job_by_id)
    if section is not None and section not in body:
        raise ValueError("报告没有该章节")
    return {**result, "sections": list(body), "report": {section: body[section]} if section is not None else body}
