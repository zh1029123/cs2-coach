"""Single-player reports with explicit evidence and bounded report validation."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from dotenv import dotenv_values
import httpx
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr

from .analysis_prompts import SINGLE_MATCH_PROMPT as SYSTEM_PROMPT
from .report_schema import generation_schema
from .analysis_review import (INPUT_VERSION, QUALITY_VERSION, attach_personal_process, contract_issues,
                              flash_person_seconds, model_input, report_quality_issues, review_topics,
                              round_patterns, round_results, unique_rounds)

PROMPT_VERSION = "1.17.0"
# 逐回合证据的显示名：模型看到的证据名必须是玩家能看懂的词，不能用内部字段名。
ROUND_EVIDENCE_LABELS = {
    "trades": "补枪击杀事件",
    "traded_deaths": "死亡被队友补枪的事件",
    "clutches": "残局事件",
    "unmatched_firearm_hurts": "无法唯一匹配开火的枪械伤害",
    "moving_first_shot_examples": "移动中开火的首次射击",
}
# 证据的读法：unit 决定页面怎么显示（比例乘 100、次数保持整数、秒数带单位），
# kind 只说"这是什么事件"，避免页面把内部字段名摊给玩家看。
# ratio=比例；count=次数；damage=伤害；seconds=秒；per_round=每回合次数；value=单个数值；round=回合统计；event=一次性事件；group=一组汇总；coord=配合。
ROUND_EVIDENCE_KINDS = {
    "trades": "trade_kill",
    "traded_deaths": "traded_death",
    "clutches": "clutch",
    "unmatched_firearm_hurts": "unmatched_hurt",
    "moving_first_shot_examples": "moving_first_shot",
}


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)


class EvidenceClaim(StrictModel):
    evidence_id: str
    path: str = Field(min_length=1, max_length=250)
    value: StrictBool | StrictInt | StrictFloat | StrictStr | None


class Observation(StrictModel):
    id: str | None = None
    observation: str | None = None
    interpretation: str | None = None
    applicability: str | None = None
    priority_reason: str | None = None
    claims: list[EvidenceClaim] = Field(default_factory=list)


class Finding(Observation):
    # 分类只用于我们自己的整理；模型偶尔会省略或给出别的写法，不因此判整份报告失败。
    category: Literal["aim", "movement", "utility", "trading", "survival", "decision", "coordination"] | None = None
    title: str = Field(min_length=1, max_length=60)
    detail: str = Field(min_length=1, max_length=600)
    evidence_ids: list[str] = Field(min_length=1, max_length=2)
    confidence: Literal["supported", "tentative"]


class Case(StrictModel):
    title: str = Field(min_length=1, max_length=60)
    observation: str = Field(min_length=1, max_length=600)
    suggestion: str = Field(min_length=1, max_length=600)
    evidence_id: str
    finding_ids: list[str] = Field(default_factory=list)


class Training(StrictModel):
    kind: Literal["next_match", "practice", "replay_check"] | None = None
    finding_ids: list[str] = Field(default_factory=list)
    trigger: str | None = None
    title: str = Field(min_length=1, max_length=60)
    exercise: str = Field(min_length=1, max_length=600)
    next_match_check: str = Field(min_length=1, max_length=400)
    evidence_ids: list[str] = Field(min_length=1, max_length=2)


class CoordinationItem(Observation):
    """与队友的可观测配合：只写这一场发生了什么，以及下次可执行的做法。"""

    confidence: Literal["supported", "tentative"] | None = None
    title: str = Field(min_length=1, max_length=40)
    detail: str = Field(min_length=1, max_length=500)
    suggestion: str = Field(min_length=1, max_length=500)
    evidence_ids: list[str] = Field(min_length=1, max_length=2)


class Coordination(StrictModel):
    summary: str = Field(min_length=1, max_length=400)
    items: list[CoordinationItem] = Field(max_length=3)


class CoachReport(StrictModel):
    summary: str = Field(min_length=1, max_length=600)
    strengths: list[Finding] = Field(max_length=6)
    improvements: list[Finding] = Field(max_length=6)
    cases: list[Case] = Field(max_length=4)
    training: list[Training] = Field(max_length=6)
    limitations: list[str] = Field(max_length=8)
    coordination: Coordination | None = None


def configuration(project):
    values = {**dotenv_values(Path(project) / ".env"), **os.environ}
    return {"api_key": values.get("DEEPSEEK_API_KEY", ""), "model": values.get("DEEPSEEK_MODEL", "deepseek-flash"),
            "base_url": values.get("DEEPSEEK_BASE_URL") or "https://api.deepseek.com",
            "reasoning_effort": values.get("DEEPSEEK_REASONING_EFFORT") or None}


def deepseek_endpoint(config):
    base = (config.get("base_url") or "https://api.deepseek.com").rstrip("/")
    url = urlsplit(base)
    if url.scheme != "https" or not url.netloc or url.username or url.password or url.query or url.fragment:
        raise ValueError("DeepSeek 通道地址必须是无凭据、查询参数的 HTTPS Base URL")
    return base + "/chat/completions"


def deepseek_thinking(body, config):
    effort = config.get("reasoning_effort")
    if effort and effort not in {"low", "medium", "high", "max"}:
        raise ValueError("DeepSeek 思考强度配置无效")
    if effort:
        body["reasoning_effort"] = effort
    elif config.get("retry"):
        body["thinking"] = {"type": "disabled"}
        body.pop("reasoning_effort", None)
        body["max_tokens"] = 8000


def deepseek_cost(config, usage):
    if (config.get("base_url") or "https://api.deepseek.com").rstrip("/") not in {
            "https://api.deepseek.com", "https://api.deepseek.com/v1"}:
        return None  # A gateway's billing is not the official DeepSeek tariff.
    return estimate_cost(usage, config["model"])


def admin_token(project):
    """本地管理口令（.env 的 COACH_ADMIN_TOKEN）；为空表示关闭管理操作。"""
    values = {**dotenv_values(Path(project) / ".env"), **os.environ}
    return values.get("COACH_ADMIN_TOKEN", "") or ""


BASIC_LABELS = {"k": "击杀", "d": "死亡", "a": "助攻", "adr": "ADR（每回合有效对敌伤害，含回合结束后伤害）",
                "post_round_damage": "回合结束后伤害", "team_damage": "队伤"}
FEATURE_LABELS = {"headshot_rate": "爆头击杀率", "accuracy": "枪械开火命中率",
                  "traded_death_rate": "死亡被补枪率", "clutch_success_rate": "残局成功率", "kast": "KAST",
                  "survival_rate": "回合结束时存活率", "opening_duel_win_rate": "首杀对枪胜率"}


def evidence_input(parsed, sid, *, display_names=None, recovered_player=None, include_platform_rating=True):
    parsed = Path(parsed)
    source = json.loads((parsed / "ai_input.json").read_text())
    if (("source_demo_sha256" in source or "parsed_run" in source)
            and source.get("source_demo_sha256") != parsed.parent.name):
        raise ValueError("分析输入与本场 Demo 不匹配")
    if "parsed_run" in source and source["parsed_run"] != parsed.name:
        raise ValueError("分析输入与本次解析运行不匹配")
    if display_names:
        source["base_players"] = [
            {**player, "name": display_names.get(player["steamid"], player["name"])}
            for player in source["base_players"]
        ]
    from .ai_features import player_features
    from .features import HEADSHOT_VERSION, stored_feature_rows
    from .recovered_metrics import use_feature_policy, use_features, use_player_rating, use_rounds
    from .scores import score_outcome, tracked_score
    base = next(p for p in source["base_players"] if p["steamid"] == sid)
    base = _current_scores(use_player_rating(base, recovered_player))
    feature = next(p for p in stored_feature_rows(source["features"]) if p["steamid"] == sid)
    feature = player_features(use_features(feature, recovered_player))
    match = source["match"]
    score = tracked_score(match)
    match = {**match, "tracked_score": score, "outcome": score_outcome(score)}
    rounds = unique_rounds(r for r in source["player_rounds"] if r["steamid"] == sid)
    rounds = use_rounds(rounds, recovered_player)
    rounds = [{**row, "name": base["name"]} if "name" in row else row for row in rounds]
    evidence = {}
    for key, label in BASIC_LABELS.items():
        evidence[f"base_{key}"] = {"label": label, "value": base[key],
                                   "scope": "计分统计可含回合结算后事件" if key in ("k", "d", "a") else "整场基础统计",
                                   "unit": "damage" if key == "adr" or key.endswith("damage") else "count"}
    evidence["base_adr"].update(numerator=base.get("damage"), denominator=base.get("rounds_played"))
    for key, label in FEATURE_LABELS.items():
        evidence[f"metric_{key}"] = {"label": label, **feature[key], "scope": "正式回合内", "unit": "ratio"}
    if feature["headshot_rate"].get("version") == HEADSHOT_VERSION:
        evidence["metric_headshot_rate"]["scope"] = "计分板爆头击杀占全部对敌击杀的比例，含判胜后计分击杀"
    evidence["metric_kast"].update(
        scope="本次解析可判定的正式回合",
        limitation="独立 KAST 含失利存活，不可判定回合排除。评分内的 KAST 以该评分保存的定义和样本为准。",
        total_rounds=base.get("rounds_played"),
    )
    evidence["movement_proxy"] = {"label": "步枪移动后停稳再开火比例（按开火时速度估算）",
                                  **feature["rifle_first_shot_movement"]["moving_start_low_speed_rate"],
                                  "limitation": "速度阈值 80/120 单位每秒，只是估算；不能证明是否按了反向键或武器精度已经恢复",
                                  "unit": "ratio"}
    if isinstance(feature.get("utility"), dict) and "enemy_blind_person_seconds" in feature["utility"]:
        feature["utility"] = {**feature["utility"], "enemy_blind_person_seconds":
                              flash_person_seconds(feature["utility"]["enemy_blind_person_seconds"])}
    evidence["utility"] = {"label": "道具使用与效果", "data": feature["utility"], "unit": "group", "kind": "utility"}
    splits = feature.get("splits")
    if splits:
        evidence["splits"] = {"label": "CT / T 与手枪局数据", "unit": "group", "kind": "splits",
                              "data": splits.get("buckets"), "pistol_rounds": splits.get("pistol_rounds"),
                              "policy_version": (splits.get("policy") or {}).get("version"),
                              "definition": (splits.get("policy") or {}).get("definitions"),
                              "limitation": (splits.get("policy") or {}).get("limitations"),
                              "scope": (splits.get("policy") or {}).get("scope")}
    sniper = feature.get("sniper")
    if sniper:
        evidence["sniper"] = {"label": "狙击枪（AWP / SSG08）本场表现", "scope": "正式回合内",
                              "unit": "group", "kind": "sniper",
                              "kills": sniper.get("kills"), "kill_share": sniper.get("kill_share"),
                              "opening_kills": sniper.get("opening_kills"),
                              "accuracy": sniper.get("accuracy"), "round_share": sniper.get("round_share"),
                              "headshot_kills": sniper.get("headshot_kills"), "noscope_kills": sniper.get("noscope_kills"),
                              "status": sniper.get("status"), "known_enemy_damage": sniper.get("known_enemy_damage"),
                              "limitation": "按武器统计的用法数据：命中 = 同一次开枪至少打中一名敌人，不等于击杀或架点质量；没有用狙时不出这项数据"}
    if "utility" in feature:
        evidence["utility_flash"] = {"label": "道具·闪光效果", "scope": "正式回合内",
                                     "unit": "group", "kind": "utility_flash",
                                     "throws": ((feature["utility"] or {}).get("throws")
                                                if (feature["utility"] or {}).get("throws_status", "available") == "available" else None),
                                     "enemy_blind_events": (feature["utility"] or {}).get("enemy_blind_events"),
                                     "enemy_blind_person_seconds": (feature["utility"] or {}).get("enemy_blind_person_seconds"),
                                     "enemy_blind_seconds_sum": (feature["utility"] or {}).get("enemy_blind_seconds_sum"),
                                     "friendly_or_self_blind_events": (feature["utility"] or {}).get("friendly_or_self_blind_events"),
                                     "friendly_or_self_blind_seconds_sum": (feature["utility"] or {}).get("friendly_or_self_blind_seconds_sum"),
                                     "flash_assists": base.get("live_flash_assists"),
                                     "limitation": "旧致盲时长是未去重累加；去重致盲人秒按同一投掷者、受害者和回合合并重叠并截到回合判定，不跨投掷者相加；缺覆盖为未知，不是战术价值或净收益；闪到自己和队友只作代价参考"}
        evidence["utility_damage"] = {"label": "道具·伤害", "scope": "正式回合内",
                                      "unit": "group", "kind": "utility_damage",
                                      "enemy_damage": (feature["utility"] or {}).get("enemy_damage"),
                                      "total_damage": base.get("live_damage"), "total_damage_scope": "live",
                                      "limitation": "只统计 HE / 燃烧类对敌伤害，不含闪光与烟雾的战术价值"}
    if "economy_by_round" in feature:
        evidence["economy_by_round"] = {"label": "逐回合经济与装备", "data": feature["economy_by_round"],
                                        "unit": "group", "kind": "economy"}
    from .scores import RATING_LABEL, RATING_PRO_LABEL, RWS_LABEL
    # 数据名统一用 scores 里的当前叫法：老解析结果里存的是当时的叫法，不能在重新分析时把旧词带回来。
    for key, current in (("rating_pro", RATING_PRO_LABEL), ("rws", RWS_LABEL)):
        if key in base and (key != "rating_pro" or include_platform_rating):
            evidence[key] = {"label": current, "value": base[key]["value"], "unit": "value",
                             "definition": base[key].get("definition"), "status": base[key].get("status"), "version": base[key].get("version")}
    if "rws" in evidence:
        evidence["rws"].update({key: base["rws"][key] for key in ("numerator", "denominator") if key in base["rws"]})
    rating = base.get("local_rating")
    if rating:
        evidence["local_rating"] = {"label": RATING_LABEL, "value": rating["value"], "status": rating.get("status"), "version": rating.get("version"),
                                    "coverage": rating.get("coverage"), "inputs": rating.get("inputs"), "formula": rating.get("formula"),
                                    "unit": "value",
                                    "definition": rating.get("definition"), "limitations": rating.get("limitations"),
                                    "components": rating.get("components"), "scope": "本项目本地计算，不是完美 Rating Pro，也不是 HLTV 官方值"}
    if rating and "profile" in rating:
        evidence["local_rating"]["profile"] = rating["profile"]
    results = round_results(parsed, match, rounds, source["player_rounds"])
    for r in rounds:
        evidence[f"round_{r['round']}"] = {"label": f"第 {r['round']} 回合统计", "round": r["round"], "data": r,
                                           "scope": "计分统计可能含结算后事件；交战期统计只在有相应记录时提供。",
                                           "unit": "round", **results.get(r["round"], {})}
    evidence["round_patterns"] = round_patterns(rounds, results)
    attach_personal_process(evidence, feature.get("personal_round_context"))
    for key, items in feature["evidence"].items():
        if isinstance(items, list):
            for i, item in enumerate(items):
                n = item.get("round")
                if n is not None:
                    evidence[f"{key}_{i}"] = {"label": ROUND_EVIDENCE_LABELS.get(key, key), "round": n, "data": item,
                                              "unit": "event", "kind": ROUND_EVIDENCE_KINDS.get(key, "unknown")}
    from .playstyle_input import attach_playstyle
    attach_playstyle(parsed, source, feature, base, evidence)
    from .coordination import attach_coordination
    coordination = attach_coordination(parsed, source, base, evidence)
    for key, item in evidence.items():
        if key.startswith("coord_mate_"):
            item["policy_version"] = coordination["policy_version"]
            if not item.get("mate_name"):
                item["label"] = "与同队队友的配合"
    if "coordination" in evidence:
        evidence["coordination"]["unit"] = "group"
    # 明细已在 evidence 中保存并可引用，不在 features 再重复发送同一批事件和逐回合表。
    model_features = {key: value for key, value in feature.items()
                      if key not in ("evidence", "economy_by_round", "kast_by_round", "coordination")}
    if "playstyle" in model_features:
        model_features["playstyle"] = {key: value for key, value in feature["playstyle"].items()
                                       if key in ("coverage", "limitations")}
    # 输入里不提供会诱发错误诊断的孤立比率。全部原始数据仍保存在解析结果中。
    model_features.pop("trade_kill_rate", None)  # 分母是总击杀，不是补枪机会。
    moving = evidence.get("movement_proxy") or {}
    candidate_shots = moving.get("denominator") or 0
    missed_moving_rounds = {item.get("round") for key, item in evidence.items()
                           if key.startswith("moving_first_shot_examples_")
                           and (item.get("data") or {}).get("matched_enemy_hit") is False}
    missed_moving_rounds.discard(None)
    moving_shots = max(0, candidate_shots - (moving.get("numerator") or 0))
    if candidate_shots < 10 or moving_shots < max(3, (candidate_shots + 4) // 5) or len(missed_moving_rounds) < 3:
        evidence.pop("movement_proxy", None)
        for key in list(evidence):
            if key.startswith("moving_first_shot_examples_"):
                del evidence[key]
        model_features.pop("rifle_first_shot_movement", None)
    splits = ((feature.get("splits") or {}).get("buckets") or {})
    t_rounds = (splits.get("t") or {}).get("rounds") or 0
    if t_rounds < 5 and (evidence.get("playstyle_opening_attempts_clean") or {}).get("numerator") == 0:
        for key in list(evidence):
            if key.startswith("playstyle_opening_") or key.startswith("playstyle_front_attempts"):
                del evidence[key]
    if feature.get("clutches_by_size") is not None:
        evidence["clutches_by_size"] = {"label": "按难度记录的残局", "unit": "group", "kind": "clutches_by_size",
                                       "data": feature["clutches_by_size"], "scope": "本人的已保存正式回合统计"}
    if feature.get("mean_trade_delay_seconds") is not None:
        trade_count = len(feature["evidence"].get("trades") or [])
        evidence["mean_trade_delay_seconds"] = {
            "label": "补枪事件平均延迟", "unit": "seconds", "value": feature["mean_trade_delay_seconds"],
            "denominator": trade_count, "scope": "本人正式回合中已唯一归属的补枪事件",
        }
    # 分项仍作为 AI 背景输入，但页面不展示分项证据，因此报告不能引用它作独立结论。
    allowed = sorted(key for key in evidence if key != "splits")
    from .pipeline import ANALYSIS_GUIDANCE
    policy = use_feature_policy(source["features"]["policy"], recovered_player)
    return {"input_version": INPUT_VERSION, "quality_version": QUALITY_VERSION,
            "target_name": base["name"], "match": match,
            "base": {k: base[k] for k in ("steamid", "name", "status", "rounds_played") if k in base},
            "features": {k: v for k, v in model_features.items() if k == "playstyle"},
            "policy": policy, "coverage": source["features"]["coverage"],
            "evidence": evidence, "allowed_evidence_ids": allowed,
            "allowed_case_evidence_ids": sorted(k for k, v in evidence.items() if v.get("round") and k != "splits"),
            "review_topics": review_topics({k: evidence[k] for k in allowed}),
            "guidance": list(ANALYSIS_GUIDANCE)}


def _current_scores(base):
    """统一评分展示名称，数值、定义、版本和覆盖沿用原件。

    只在发给模型的副本上改，`players.json` 与 `ai_input.json` 里的原文保持不动：
    否则模型会在 base 里看到「RWS（本地经典口径）」这类旧名并抄进正文。
    """
    from .scores import RATING_LABEL, RATING_PRO_LABEL, RWS_LABEL
    out = {key: value for key, value in base.items() if key not in ("rating_pro", "rws", "local_rating")}
    if base.get("rating_pro") is not None:
        out["rating_pro"] = {**base["rating_pro"], "label": RATING_PRO_LABEL}
    if base.get("rws") is not None:
        out["rws"] = {**base["rws"], "label": RWS_LABEL}
    if base.get("local_rating") is not None:
        out["local_rating"] = {**base["local_rating"], "label": RATING_LABEL}
    return out


def validate_report(value, evidence, *, quality=False):
    report = CoachReport.model_validate(value)
    for finding in [*report.strengths, *report.improvements, *report.training]:
        if any(ref not in evidence or ref == "splits" for ref in finding.evidence_ids):
            raise ValueError("报告引用了不可展示或不存在的数据证据")
    for case in report.cases:
        if case.evidence_id not in evidence or not evidence[case.evidence_id].get("round"):
            raise ValueError("报告案例缺少有效回合证据")
    has_coordination = any(key.startswith("coord_mate_") for key in evidence)
    if report.coordination:
        for item in report.coordination.items:
            if any(ref not in evidence or ref == "splits" for ref in item.evidence_ids):
                raise ValueError("配合分析引用了不可展示或不存在的数据证据")
            if not any(ref.startswith("coord_mate_") for ref in item.evidence_ids):
                raise ValueError("配合分析必须引用队友配合证据（coord_mate_*）")
    elif has_coordination:
        raise ValueError("本场有队友配合证据，报告缺少 coordination 配合分析")
    def prose(value):
        if isinstance(value, dict):
            return ' '.join(prose(item) for key, item in value.items() if key not in ('evidence_id', 'evidence_ids', 'category', 'confidence', 'id', 'finding_ids', 'claims', 'kind'))
        if isinstance(value, list):
            return ' '.join(prose(item) for item in value)
        return value if isinstance(value, str) else ''
    saved = report.model_dump()
    text = prose(saved)
    if any(token in text for token in ('metric_', 'coord_mate_', 'round_', 'playstyle_', 'local_rating', 'movement_proxy')):
        raise ValueError('报告正文出现内部字段名，请改用中文指标名与回合描述')
    if quality and (issues := report_quality_issues(saved, evidence) +
                    (contract_issues(saved, evidence) if quality == QUALITY_VERSION else [])):
        raise ReportQualityError('；'.join(issues[:2]))
    return saved


class ReportQualityError(ValueError):
    """Complete output with objective content defects, eligible for bounded repair."""



def estimate_cost(usage, model):
    """CNY bounds: off-peak through peak; official pricing as of 2026-09-13."""
    if not usage or model not in ("deepseek-flash", "deepseek-v4-pro"):
        return None
    rates = (0.02, 1.0, 4.0) if model == "deepseek-flash" else (0.15, 4.5, 13.5)
    total_input = usage.get("prompt_tokens", 0)
    hits = usage.get("prompt_cache_hit_tokens", 0)
    misses = usage.get("prompt_cache_miss_tokens", total_input - hits)
    output = usage.get("completion_tokens", 0)
    cost = (hits * rates[0] + misses * rates[1] + output * rates[2]) / 1_000_000
    return {"currency": "CNY", "off_peak": round(cost, 6), "peak": round(cost * 2, 6),
            "pricing_date": "2026-09-13", "note": "估算区间，含思考输出；实际账单以服务商为准"}


def call_deepseek(config, payload, client=None):
    """One HTTP request only. Do not log bodies, credentials, or reasoning text."""
    body = {"model": config["model"], "messages": [
        {"role": "system", "content": SYSTEM_PROMPT + "\nJSON Schema:\n" + json.dumps(generation_schema(CoachReport), ensure_ascii=False)},
        {"role": "user", "content": json.dumps(model_input(payload), ensure_ascii=False, separators=(",", ":"))}],
        "thinking": {"type": "enabled"}, "reasoning_effort": "high", "max_tokens": 16000,
        "response_format": {"type": "json_object"}, "stream": False}
    return _request_deepseek(config, body, payload, decode_report, client)


def _request_deepseek(config, body, payload, decoder, client):
    deepseek_thinking(body, config)
    owned = client is None
    client = client or httpx.Client(timeout=httpx.Timeout(300, connect=20), follow_redirects=False)
    try:
        response = client.post(deepseek_endpoint(config), json=body,
                               headers={"Authorization": "Bearer " + config["api_key"], "User-Agent": "cs2-coach/1.0"})
        response.raise_for_status()
        data = response.json()
        choice = data["choices"][0]
        content = choice["message"].get("content")
        usage = data.get("usage", {})
        envelope = {"response_id": data.get("id"), "returned_model": data.get("model"), "usage": usage,
                    "cost_estimate": deepseek_cost(config, usage), "finish_reason": choice.get("finish_reason"),
                    "received_at": datetime.now(timezone.utc).isoformat()}
        return {**envelope, **decoder(content, payload["evidence"], choice.get("finish_reason"),
                                     quality=payload.get("quality_version", False))}
    finally:
        if owned:
            client.close()


def decode_report(content, evidence, finish_reason="stop", *, quality=False):
    return _decode_report(content, evidence, finish_reason, quality, validate_report, "模型报告")


def _decode_report(content, evidence, finish_reason, quality, validator, schema_label):
    from pydantic import ValidationError

    failure = {"status": "failed", "raw_content": content}
    if finish_reason != "stop":
        return {**failure, "error_code": "output_incomplete", "error": "模型输出达到长度限制或未完整结束"}
    try:
        value = json.loads(content)
    except (ValueError, TypeError):
        return {**failure, "error_code": "invalid_json", "error": "模型返回的 JSON 格式损坏"}
    try:
        result = validator(value, evidence, quality=quality)
    except ValidationError as exc:
        fields = sorted({".".join(map(str, e["loc"])) for e in exc.errors()})
        return {**failure, "error_code": "invalid_schema",
                "error": schema_label + "字段不符合要求：" + "、".join(fields)[:160]}
    except ReportQualityError as exc:
        return {**failure, "error_code": "invalid_quality", "error": str(exc)[:300]}
    except (ValueError, TypeError) as exc:
        return {**failure, "error_code": "invalid_evidence", "error": str(exc)[:180]}
    return {"status": "complete", "report": result, "raw_content": content}
