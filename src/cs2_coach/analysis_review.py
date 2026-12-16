"""Local evidence navigation and objective checks for newly generated reports.

This module does not diagnose ability or select a player's problems. Historical
reports remain readable; the stricter checks apply only to the new input contract.
"""

import json
import math
import re

INPUT_VERSION = "coach_input_v6"
CROSS_INPUT_VERSION = "crossmatch_input_v10"
READABLE_CROSS_INPUTS = frozenset(("crossmatch_input_v7", "crossmatch_input_v8", "crossmatch_input_v9", CROSS_INPUT_VERSION))
QUALITY_VERSION = "report_quality_v2"


def unique_rounds(rounds):
    """One personal record per round. Conflicting duplicates supply no evidence."""
    # The caller supplies one account. Conflicting rows cannot substantiate a case.
    unique = {}
    for row in rounds:
        n = row.get("round")
        if type(n) is int and n > 0:
            unique[n] = row if n not in unique or unique[n] == row else None
    return [row for row in unique.values() if row is not None]


def round_results(parsed, match, rounds, team_rounds=()):
    """Join round winners by the player's actual side, including swaps in overtime."""
    score = match.get("tracked_score")
    count = match.get("round_count")
    if not score or not rounds or type(count) is not int:
        return {}
    try:
        record = json.loads((parsed / "match.json").read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(record, dict) or any(record.get(k) != match.get(k) for k in ("map_name", "round_count", "teams")):
        return {}
    results = record.get("rounds")
    if not isinstance(results, list) or len(results) != count:
        return {}
    # A disconnected player may miss several rounds. Only the team's side is
    # needed to read the score. Never add a personal row for an absent round.
    sides = {}
    for row in team_rounds or rounds:
        n, side = row.get("round"), row.get("side")
        if type(n) is not int or not 1 <= n <= count or sides.setdefault(n, side) != side:
            return {}
    if any(sides.get(r["round"]) != r.get("side") for r in rounds):
        return {}
    context = {}
    ours = theirs = 0
    for n, row in enumerate(results, start=1):
        if (not isinstance(row, dict) or type(row.get("round")) is not int or row["round"] != n
                or row.get("winner") not in ("CT", "T") or sides.get(n) not in ("CT", "T")):
            return {}
        won = sides[n] == row["winner"]
        context[n] = {"score_before": [ours, theirs], "won": won}
        if won:
            ours += 1
        else:
            theirs += 1
    return context if score == {"ours": ours, "theirs": theirs} else {}


def round_patterns(rounds, results=None):
    rounds = unique_rounds(rounds)
    definitions = (
        ("multikill", "多杀回合", ("live_k",), lambda r: r["live_k"] >= 2,
         "交战期内本人计分击杀至少2人的回合/有交战期击杀记录的回合"),
        ("assist_without_kill", "有助攻但没有击杀", ("live_k", "live_a"),
         lambda r: r["live_k"] == 0 and r["live_a"] > 0,
         "交战期至少一次助攻且零击杀的回合/交战期助攻与击杀记录完整的回合"),
        ("flash_support", "拿到闪光助攻", ("live_flash_assists",), lambda r: r["live_flash_assists"] > 0,
         "交战期至少一次闪光助攻的回合/有交战期闪光助攻记录的回合"),
        ("opening_kills", "拿到首杀的回合", ("opening_kills",), lambda r: r["opening_kills"] > 0,
         "本人拿到首杀的回合/有首杀记录的回合"),
        ("opening_deaths", "首先阵亡的回合", ("opening_deaths",), lambda r: r["opening_deaths"] > 0,
         "本人首先阵亡的回合/有首死记录的回合；不说明接战是否合理"),
        ("damage_without_kill", "造成伤害但没有击杀", ("live_k", "live_damage"),
         lambda r: r["live_k"] == 0 and r["live_damage"] > 0,
         "交战期内有效伤害大于0且本人计分击杀为0的回合/同时有交战期击杀和有效伤害记录的回合"),
        ("damage_free_deaths", "零有效伤害阵亡", ("live_d", "live_damage"),
         lambda r: r["live_d"] > 0 and r["live_damage"] == 0,
         "交战期内本人计分死亡大于0且有效伤害为0的回合/同时有交战期死亡和有效伤害记录的回合"),
    )
    patterns = {}
    for key, label, fields, predicate, definition in definitions:
        sampled = [r for r in rounds if r.get("round") is not None
                   and all(type(r.get(f)) in (int, float) and math.isfinite(r[f]) and r[f] >= 0 for f in fields)]
        members = sorted({r["round"] for r in sampled if predicate(r)})
        patterns[key] = {"label": label, "numerator": len(members), "denominator": len(sampled),
                         "value": len(members) / len(sampled) if sampled else None,
                         "rounds": members, "definition": definition}
        if results:
            patterns[key]["won_rounds"] = [n for n in members if results[n]["won"]]
    return {"label": "逐回合表现概览", "unit": "group", "kind": "round_patterns",
            "scope": "本人的已保存正式回合统计，含控制BOT时经计分确认的动作；不评价原因",
            "data": patterns, "limitation": "缺字段的回合不进入对应分母；没有伤害不等于枪法差，造成伤害但没有击杀不等于错失击杀。"}


def review_topics(evidence):
    """A neutral index, so evidence order does not become the coaching priority."""
    domains = (
        ("整场贡献与逐回合起伏", ("local_rating", "rws", "base_", "round_patterns", "metric_kast", "playstyle_multikill_rate")),
        ("首杀与正面接战", ("metric_opening_duel", "playstyle_opening_", "playstyle_front_", "personal_process")),
        ("补枪与交换", ("playstyle_trade_", "metric_traded_", "trades_", "traded_deaths_")),
        ("道具效果与代价", ("utility_flash", "utility_damage", "playstyle_throws_")),
        ("存活与分级残局", ("metric_survival", "metric_clutch", "clutches_", "playstyle_late_clutch")),
        ("用枪与射击", ("sniper", "metric_headshot", "metric_accuracy", "movement_proxy", "moving_first_shot_")),
        ("与队友的距离和互动", ("playstyle_lurk_", "coord_mate_")),
        ("经济与装备背景", ("economy_by_round",)),
    )
    return [{"topic": label, "evidence_ids": sorted(k for k in evidence if k.startswith(prefixes))}
            for label, prefixes in domains]


def representative_events(items, limit=6):
    """One event per round, spread over the whole match; original indices retained."""
    by_round = {}
    for index, item in enumerate(items):
        if item.get("round") is not None:
            by_round.setdefault(item["round"], (index, item))
    rows = [by_round[n] for n in sorted(by_round)]
    if len(rows) <= limit:
        return rows
    return [rows[round(i * (len(rows) - 1) / (limit - 1))] for i in range(limit)]


def report_quality_issues(report, evidence):
    """Reject unambiguous copies and disconnected training, not subjective wording."""
    issues = []

    def normalized(text):
        return re.sub(r"[\W_]+", "", text).casefold()

    for section in ("strengths", "improvements", "cases", "training", "repeated", "improved", "stable_strengths", "declined", "changes", "next_window"):
        seen = set()
        for item in report.get(section) or []:
            text = item.get("detail") or item.get("observation") or item.get("exercise") or ""
            key = normalized(text)
            if key and key in seen:
                issues.append(f"{section} 有重复内容，请合并同一发现，不要换标题复述")
            seen.add(key)
    # A reference to the same evidence is not itself duplication: a benefit and a
    # cost may coexist, and an exercise should cite the finding it addresses.
    if "training" in report:
        findings = [*report.get("strengths", []), *report.get("improvements", []),
                    *((report.get("coordination") or {}).get("items") or [])]
        diagnosed = {ref for item in findings for ref in item.get("evidence_ids", [])}
        diagnosed.update(item["evidence_id"] for item in report.get("cases", []))

        def family(ref):
            return (evidence.get(ref) or {}).get("metric_evidence_id") or ref

        families = {family(ref) for ref in diagnosed}
        for item in report.get("training") or []:
            if not any(family(ref) in families for ref in item.get("evidence_ids", [])):
                issues.append("训练建议没有对应报告中的发现，请引用已讨论的直接证据并说明要练什么")
    return issues


def contract_issues(report, evidence):
    """Check explicit v3 links and literal claims; never claim to prove prose semantics."""
    issues = []
    findings = [*report.get("strengths", []), *report.get("improvements", []),
                *((report.get("coordination") or {}).get("items") or [])]
    by_id = {}
    for finding in findings:
        ident = finding.get("id")
        if not isinstance(ident, str) or not ident.strip() or ident in by_id:
            issues.append("发现 id 必须非空且全报告唯一")
        else:
            by_id[ident] = finding
        for field in ("observation", "interpretation", "applicability", "priority_reason"):
            if not isinstance(finding.get(field), str) or not finding[field].strip():
                issues.append(f"发现缺少 {field}，需区分观察、判断、适用条件与优先理由")
        if finding.get("confidence") not in ("supported", "tentative"):
            issues.append("发现必须说明 supported 或 tentative")
        issues.extend(claim_issues(finding, evidence))
    for case in report.get("cases", []):
        links = case.get("finding_ids") or []
        if not links or len(links) != len(set(links)) or any(ref not in by_id for ref in links):
            issues.append("案例 finding_ids 必须关联已存在的发现且不得重复")
    for training in report.get("training", []):
        links = training.get("finding_ids") or []
        if not links or len(links) != len(set(links)) or any(ref not in by_id for ref in links):
            issues.append("训练 finding_ids 必须关联已存在的发现且不得重复，不能只靠共用证据建立关联")
            continue
        if training.get("kind") not in ("next_match", "practice", "replay_check"):
            issues.append("训练必须区分下一场行动、专项训练或录像核查")
        if not isinstance(training.get("trigger"), str) or not training["trigger"].strip():
            issues.append("训练缺少具体触发场景 trigger")
        if any(by_id[ref].get("confidence") == "tentative" for ref in links) and training.get("kind") != "replay_check":
            issues.append("待核实的发现应先用 replay_check 核查，不能直接当作已确诊问题训练")
        def family(ref):
            return (evidence.get(ref) or {}).get("metric_evidence_id") or ref
        training_refs = {family(ref) for ref in training.get("evidence_ids", [])}
        for ref in links:
            if not training_refs.intersection(family(e) for e in by_id[ref].get("evidence_ids", [])):
                issues.append("训练直接证据应对应每个关联发现；关联本身不证明建议语义正确")
    return issues


def claim_issues(finding, evidence):
    """Paths start at an evidence entry (for example data.k or value), with list indices."""
    issues = []
    seen = set()
    for claim in finding.get("claims") or []:
        ref, path = claim.get("evidence_id"), claim.get("path")
        key = (ref, path)
        if key in seen:
            issues.append("同一发现的 claims 路径重复")
        seen.add(key)
        if ref not in finding.get("evidence_ids", []) or ref not in evidence:
            issues.append("claims 必须引用该发现已选取的直接证据")
            continue
        current = evidence[ref]
        try:
            for part in path.split("."):
                if isinstance(current, dict):
                    current = current[part]
                elif isinstance(current, list) and part.isdecimal():
                    current = current[int(part)]
                else:
                    raise KeyError(part)
        except (KeyError, IndexError, AttributeError):
            issues.append("claims 路径不存在，缺失字段不能当作 null")
            continue
        expected = claim.get("value")
        # bool is a subclass of int in Python, but true is not the fact 1.
        if (isinstance(current, (dict, list)) or
                isinstance(current, bool) != isinstance(expected, bool) or current != expected):
            issues.append("claims 值与实际证据不一致，必须逐字保留标量或 null")
    return issues


def model_input(payload):
    """Make a model-only copy: canonical facts live in evidence; journals keep identities."""
    cross = payload.get("input_version") in READABLE_CROSS_INPUTS
    if not cross and payload.get("input_version") not in ("coach_input_v3", "coach_input_v4", "coach_input_v5", INPUT_VERSION):
        return payload
    excluded = {"steamid", "steamids", "identity", "match_id", "match_ids", "source_hash",
                "sha256", "demo_sha256", "source_sha256", "parsed", "parsed_path", "source_path",
                "demo_path", "file_path", "source_demo_sha256", "parsed_run", "file", "run_id",
                "frozen_at", "honors", "mvp", "slump", "foe", "enemy_victims"}

    def clean(value):
        if isinstance(value, dict):
            return {key: clean(item) for key, item in value.items()
                    if key not in excluded and not key.endswith(("_steamid", "_steamids", "_sha256"))}
        if isinstance(value, list):
            return [clean(item) for item in value]
        return value

    omitted = {"matches", "totals", "splits", "names"} if cross else {"base", "guidance"}
    current = payload.get("input_version") in (INPUT_VERSION, CROSS_INPUT_VERSION)
    if current:
        omitted.add("review_topics")
    result = clean({key: value for key, value in payload.items() if key not in omitted})
    evidence = result.get("evidence") or {}
    for field in ("allowed_evidence_ids", "allowed_case_evidence_ids"):
        if field in result:
            result[field] = [ref for ref in result[field] if ref in evidence]
    if cross and isinstance(result.get("policy"), dict):
        # Keep definitions and scope; the prompt owns the report instructions.
        result["policy"].pop("limits", None)
        result["policy"].pop("inputs", None)
    if current:
        _compact_model_context(result, cross)
    return result


def _compact_model_context(result, cross):
    """Keep facts, sample sizes and event addresses. Raw supporting traces stay in the journal."""
    evidence = result.get("evidence") or {}
    if not cross:
        policy = result.get("policy") or {}
        # Numerical parameters and definitions needed to interpret the visible metrics.
        for key in ("trade_kill_rate", "bot_takeover", "utilities", "sniper", "nulls"):
            policy.pop(key, None)
        if "movement_proxy" not in evidence:
            policy.pop("movement", None)
    shared = {}
    for ref, entry in evidence.items():
        data = entry.get("data") or {}
        if ref.startswith("personal_process_event_"):
            data.pop("evidence", None)
            if entry.get("limitation") == evidence.get("personal_process", {}).get("limitation"):
                entry.pop("limitation", None)
        if ref.startswith(("coord_mate_", "playstyle_")) or entry.get("unit") == "round":
            # Frozen journals can have different dictionary orders. Keep one copy of
            # each distinct definition instead of relying on the first mate's name.
            for key in ("scope", "definitions", "limitation"):
                if key in entry:
                    values = shared.setdefault((entry.get("unit"), key), [])
                    if entry[key] in values:
                        del entry[key]
                    else:
                        values.append(entry[key])
        if ref.startswith("cross_match_"):
            metrics = data.get("metrics") or {}
            definitions = (result.get("policy") or {}).get("definitions") or {}
            for key, metric in metrics.items():
                if isinstance(metric, dict) and metric.get("definition") == definitions.get(key):
                    metric.pop("definition", None)
            utility = metrics.get("utility") or {}
        elif ref == "utility_flash":
            utility = entry
        elif ref == "utility":
            utility = data
        else:
            continue
        seconds = utility.get("enemy_blind_person_seconds")
        if isinstance(seconds, dict):
            seconds.pop("evidence", None)


def event_reference(value):
    """Only a locator into saved events; actors and positions are never needed here."""
    return {key: value[key] for key in ("event", "event_index", "tick", "round", "game_time_seconds")
            if key in value}


def attach_personal_process(evidence, context):
    """Expose personal process facts with full denominators and bounded event examples."""
    if not isinstance(context, dict):
        return
    limitation = (context.get("limitations") or "").replace("同 tick", "同一记录时刻")
    rows = context.get("events") or []
    known = [(index, row) for index, row in enumerate(rows)
             if row.get("kind") in ("death", "opening_kill") and row.get("round") is not None]
    selected = []
    for kind in ("death", "opening_kill"):
        group = [(index, row) for index, row in known if row["kind"] == kind]
        selected.extend(group[index] for index, _ in representative_events([row for _, row in group]))
    refs = []
    for index, row in sorted(selected):
        data = {key: row[key] for key in ("round", "kind", "firing_damage_state",
                "firearm_shots_before_death", "enemy_damage_before_death", "same_tick_enemy_damage",
                "same_tick_firearm_shots", "bomb_planted_before_tick",
                "died_within_5_seconds", "round_won") if key in row}
        living = row.get("living_before_tick")
        if isinstance(living, dict):
            data["living_before_tick"] = {key: living[key] for key in ("teammates_including_self", "opponents")
                                          if key in living}
        elif "living_before_tick" in row:
            data["living_before_tick"] = None
        data["timing_policy"] = context.get("version")
        data["event"] = event_reference(row.get("event") or {})
        data["evidence"] = [event_reference(item) for item in row.get("evidence") or []]
        ref = f"personal_process_event_{index}"
        refs.append(ref)
        evidence[ref] = {"label": "本人阵亡前的过程" if row["kind"] == "death" else "本人首杀后的结果",
                         "round": row["round"], "kind": "personal_process", "unit": "event", "data": data,
                         "scope": "仅本人的正式回合事件，人数为事件前的团队总数，不含对手个人记录",
                         "limitation": limitation}
    facts = context.get("death_facts") or {}
    evidence["personal_process"] = {
        "label": "本人阵亡与首杀的过程概览", "kind": "personal_process", "unit": "group",
        "data": {"death_facts": {key: facts[key] for key in ("numerator", "denominator", "value", "definition") if key in facts},
                 "event_counts": {kind: sum(row["kind"] == kind for _, row in known) for kind in ("death", "opening_kill")},
                 "case_evidence_ids": refs},
        "scope": "本人阵亡中能按归档时间口径判定开火和敌伤状态的样本",
        "limitation": limitation,
        "case_selection": "阵亡和首杀各按回合均匀选最多六条，保留原事件索引；案例数量不代表全部事件数量"}


def flash_person_seconds(value):
    """Keep union measure, denominator, coverage and event locators, without victim IDs."""
    if not isinstance(value, dict):
        return value
    result = {key: value[key] for key in ("version", "value", "numerator", "denominator", "unit", "status", "limitations")
              if key in value}
    coverage = value.get("coverage") or {}
    result["coverage"] = {key: coverage[key] for key in ("rounds", "total_rounds", "excluded", "event_available") if key in coverage}
    result["evidence"] = [event_reference(item) for item in value.get("evidence") or []]
    return result
