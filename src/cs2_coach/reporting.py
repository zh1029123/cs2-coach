"""Persist every paid attempt; allow at most three requests per player/report."""

from datetime import datetime, timezone
import json
from pathlib import Path
import random
import time
import math
from email.utils import parsedate_to_datetime

import httpx

from .coach import PROMPT_VERSION, decode_report
from .inputs import sha256
from .ai_runtime import request_slot
from .analysis_backpressure import active_pause, record_pause
from .openai_api import TRANSIENT_TRANSPORT_ERRORS


def read(path):
    return json.loads(Path(path).read_text())


def attempt_paths(destination):
    return sorted((p for p in (destination.parent / "attempts").glob("*.json") if p.stem.isascii() and p.stem.isdecimal() and int(p.stem) > 0), key=lambda p: int(p.stem))


# 用户已授权：首次失败后最多再重试两次（每人每份报告最多三次 API 请求）。
MAX_ATTEMPTS = 3


def recoverable_unknown(result):
    """Only explicitly authorized batch runs may replay these uncertain outcomes."""
    if result.get("tool_items"):
        return False
    reasons = set(result.get("failure_reasons") or [])
    return (result.get("error_code") in {"codex_execution_unknown", "interrupted_unknown", "request_error"}
            and reasons <= {"transport", "execution_unknown"})


def openai_transport_failure(result):
    """Recognize recorded transport failures, including the former transport-only message."""
    if (result.get("provider") != "openai" or result.get("status") != "failed"
            or result.get("error_code") != "api_execution_unknown" or result.get("http_status")
            or result.get("response_id")):
        return False
    kind = result.get("transport_error")
    if kind is not None:
        return kind in TRANSIENT_TRANSPORT_ERRORS
    return result.get("error") == "OpenAI连接或超时，结果及费用未知；未自动重发"


def wait_unknown_retry(last, number, stop):
    # Back off outside the shared request slot; honor elapsed time across restarts.
    delay = min(120, 30 * 2 ** max(0, number - 2)) + random.uniform(0, 10)
    timestamp = last.get("completed_at") or last.get("started_at")
    if timestamp:
        try:
            delay -= max(0, (datetime.now(timezone.utc) - datetime.fromisoformat(timestamp)).total_seconds())
        except (ValueError, TypeError):
            pass
    if stop:
        return not stop.wait(max(0, delay))
    time.sleep(max(0, delay))
    return True

# 页面上点一次「再次尝试」就在报告目录里记一笔，用它把这一份的上限往后挪。
MANUAL_RETRY_FILE = "manual_retry.json"


def manual_retry_limit(destination):
    """这份报告被手动点过几次「再次尝试」。

    只影响被点名的这一份报告：自动重试的三次上限、其它报告的请求数都不变。
    """
    path = destination.parent / MANUAL_RETRY_FILE
    if not path.exists():
        return 0
    try:
        return max(0, int(read(path).get("count") or 0))
    except (AttributeError, OSError, TypeError, ValueError):
        return 0


def invalid_evidence_ids(attempt):
    """上一次回答里引用了、但输入证据里并不存在的编号；用来在重试时点名纠正。"""
    try:
        report = json.loads(attempt.get("raw_content") or "")
    except (ValueError, TypeError):
        return []
    if not isinstance(report, dict):
        return []
    cited = set()
    for key in ("strengths", "improvements", "training", "repeated", "improved", "next_window"):
        for item in report.get(key) or []:
            if isinstance(item, dict):
                cited.update(x for x in (item.get("evidence_ids") or []) if isinstance(x, str))
    for item in (report.get("coordination") or {}).get("items") or []:
        if isinstance(item, dict):
            cited.update(x for x in (item.get("evidence_ids") or []) if isinstance(x, str))
    for case in report.get("cases") or []:
        if isinstance(case, dict) and isinstance(case.get("evidence_id"), str):
            cited.add(case["evidence_id"])
    return sorted(cited - set(attempt.get("evidence") or {}))


def retry_hint(paths):
    """带上前一次失败的具体原因，避免同样的编造编号再犯一次。"""
    if not paths:
        return None
    last = read(paths[-1])
    if last.get("error_code") == "invalid_evidence":
        wrong = invalid_evidence_ids(last)
        if wrong:
            return ("上一次回答引用了不存在的证据 ID（" + ', '.join(wrong) +
                    "）。这次所有 evidence_ids 与 case 的 evidence_id 只能逐字取自 allowed_evidence_ids 或 "
                    "allowed_case_evidence_ids，不要自己拼接字段名。")
        return "上一次证据校验失败：" + str(last.get("error") or "引用不符合要求")[:250] + "。请修正该项，保留其他有证据的内容。"
    if last.get("error_code") == "invalid_schema":
        return "上一次回答的字段不符合 JSON Schema：" + str(last.get("error") or "字段格式错误")[:250] + "。请按 Schema 修正并输出完整 JSON。"
    if last.get("error_code") == "invalid_quality":
        return "上一次报告内容校验失败：" + str(last.get("error") or "内容重复或训练脱节")[:300] + "。修正具体问题，不删掉其他独立发现。"
    return "上一次请求失败：" + str(last.get("error") or last.get("error_code") or "未得到合格报告")[:200] + "。请修正后输出完整 JSON。"


def interrupted_result(attempt):
    return {**attempt, "status": "failed", "error_code": "interrupted_unknown", "retryable": False,
            "error": "上次请求中断，结果未知，未自动重发"}


def revalidate_attempt(attempt, decoder=decode_report, prompt_version=PROMPT_VERSION):
    if not attempt.get("raw_content") or attempt.get("finish_reason") != "stop":
        return attempt
    recovered = decoder(attempt["raw_content"], attempt.get("evidence", {}),
                        quality=attempt.get("quality_version", False))
    if recovered["status"] != "complete":
        return attempt
    result = {**attempt, **recovered, "revalidated_with": prompt_version}
    result.pop("error", None)
    result.pop("error_code", None)
    return result


def publish_result(destination, result, save):
    attempts = [read(path) for path in attempt_paths(destination)]
    costs = [attempt.get("cost_estimate") for attempt in attempts]
    result = {**result, "attempt_count": len(attempts),
              "unknown_cost_requests": sum(not cost and not attempt.get("request_rejected")
                                           and attempt.get("billing") != "chatgpt_quota"
                                           for attempt, cost in zip(attempts, costs))}
    if any(costs):
        currencies = {cost.get("currency", "CNY") for cost in costs if cost}
        if len(currencies) == 1:
            currency = currencies.pop()
            keys = ("input", "output", "total") if currency == "USD" else ("off_peak", "peak")
            result["cost_estimate"] = {"currency": currency, "scope": "all_attempts",
                                       **{key: round(sum(c.get(key, 0) for c in costs if c), 8) for key in keys}}
        else:
            result["cost_estimate"] = None  # Never sum unlike currencies.
            result["costs_by_currency"] = {
                currency: sum(c.get("total", c.get("peak", 0)) for c in costs
                              if c and c.get("currency", "CNY") == currency) for currency in currencies}
    save(destination, result)
    return result


def run_report(destination, payload, metadata, config, caller, save, stop=None, *,
               decoder=decode_report, prompt_version=PROMPT_VERSION, allow_manual=True, on_request=None):
    destination = Path(destination)
    paths = attempt_paths(destination)
    # 手动重试（页面上点「再次尝试」）在自动三次之外单独给机会，次数记在该报告目录里。
    grants = manual_retry_limit(destination) if allow_manual else 0
    provider = config.get("provider", "deepseek")
    retry_unknown = provider == "codex" and config.get("retry_unknown") is True
    limit = MAX_ATTEMPTS if retry_unknown else MAX_ATTEMPTS + grants
    previous = read(destination) if destination.exists() else None
    if previous and previous["status"] == "complete":
        return previous
    manual_only = bool(previous and previous.get("request_state") == "not_sent" and not paths)
    if paths:
        manual_only = bool(read(paths[-1]).get("manual_only"))

    def auto_retry_transport(result, next_number):
        return (provider == "openai" and not manual_only and not metadata.get("experiment_id")
                and next_number <= MAX_ATTEMPTS and openai_transport_failure(result))

    def waiting(pause):
        return {"status": "queued", "error": pause["message"], "deferred": True,
                "attempt_count": len(paths), "retry_at": pause["until"]}

    pause = active_pause(config)
    if pause:
        return waiting(pause)
    # Preserve old one-request reports before adopting them into the attempt journal.
    if previous and not paths and previous.get("request_state") == "not_sent":
        if not grants:
            return previous
        # Earlier manual runs that failed while preparing input cannot accumulate paid calls.
        limit = 1
    elif previous and not paths:
        if "raw_content" not in previous and "response_id" not in previous:
            return previous  # An interrupted/unknown legacy request must not be resent.
        path = destination.parent / "attempts/1.json"
        save(path, {**previous, "attempt": 1})
        old_input = destination.parent / "input.json"
        if old_input.exists():
            save(path.with_name("1-input.json"), read(old_input))
        paths = [path]

    if paths:
        last = read(paths[-1])
        last_number = int(paths[-1].stem)
        consumed = last.get("manual_retry_count", max(0, last_number - MAX_ATTEMPTS))
        retry_transport = auto_retry_transport(last, last_number + 1)
        if retry_transport:
            limit = MAX_ATTEMPTS
        elif not retry_unknown and grants > consumed:
            extra = 1 if manual_only else grants - consumed
            limit = min(limit, last_number + extra)
        elif not retry_unknown and last.get("attempt_limit"):
            limit = last["attempt_limit"]
        if last["status"] == "requesting":
            last = interrupted_result(last)
        if last["status"] == "complete":
            return publish_result(destination, last, save)
        recovered = revalidate_attempt(last, decoder, prompt_version)
        if recovered["status"] == "complete":
            return publish_result(destination, recovered, save)
        if last.get("retryable") is False and not (retry_transport or (retry_unknown and recoverable_unknown(last))):
            extra = grants - consumed
            if extra <= 0:
                return publish_result(destination, last, save)
            # Explicit grants allow only that many new calls, even after an early unknown outcome.
            limit = min(limit, last_number + extra)
        if last_number >= limit:
            return publish_result(destination, last, save)

    for number in range((int(paths[-1].stem) if paths else 0) + 1, limit + 1):
        if stop and stop.is_set():
            return {"status": "queued"}
        retry_state = read(paths[-1]) if paths else {}
        if retry_state.get("status") == "requesting":
            retry_state = {**retry_state, "error_code": "interrupted_unknown"}
        retry_transport = auto_retry_transport(retry_state, number)
        if paths and (retry_transport or (retry_unknown and recoverable_unknown(retry_state))):
            if not wait_unknown_retry(retry_state, number, stop):
                return {"status": "queued"}
        with request_slot(config, stop) as acquired:
            if not acquired:
                return {"status": "queued"}
            pause = active_pause(config)
            if pause:
                return waiting(pause)
            hint = retry_hint(paths) if number > 1 else None
            request_payload = {**payload, **({"retry_hint": hint} if hint else {})}
            path = destination.parent / "attempts" / f"{number}.json"
            input_path = path.with_name(f"{number}-input.json")
            save(input_path, request_payload)
            if not (destination.parent / "input.json").exists():
                save(destination.parent / "input.json", request_payload)
            envelope = {**metadata, "attempt": number, "prompt_version": prompt_version,
                        "provider": config.get("provider", "deepseek"),
                        "billing": config.get("billing") or metadata.get("billing") or
                                   ("chatgpt_quota" if config.get("provider") == "codex" else "api_usage"),
                        "reasoning_effort": config.get("reasoning_effort"), "manual_retry_count": grants,
                        "attempt_limit": limit,
                        **({"manual_only": True} if manual_only else {}),
                        **({"api_base_url": config.get("base_url") or ("https://api.openai.com/v1" if config.get("provider") == "openai" else "https://api.deepseek.com")}
                           if config.get("provider") in ("deepseek", "openai") else {}),
                        **({"unknown_retry_authorized": True} if retry_unknown else {}),
                        **({"transport_retry_authorized": True} if retry_transport else {}),
                        "input_version": request_payload.get("input_version"),
                        "quality_version": request_payload.get("quality_version"),
                        "input_sha256": sha256(input_path), "evidence": request_payload["evidence"],
                        "request_mode": ("openai_" + config.get("reasoning_effort", "medium")
                                         if config.get("provider") == "openai" else "codex_" + config.get("reasoning_effort", "high")
                                         if config.get("provider") == "codex" else
                                         "thinking_retry" if number > 1 and config.get("reasoning_effort") else
                                         "non_thinking_retry" if number > 1 else "thinking"),
                        "started_at": datetime.now(timezone.utc).isoformat(), "status": "requesting"}
            save(path, envelope)  # Durable before any network request, including the retry.
            if on_request:
                on_request()
            try:
                response = caller({**config, "retry": number > 1,
                                   "request_dir": str(path.parent / f"{number}-{config.get('provider', 'deepseek')}")}, request_payload)
            except httpx.HTTPStatusError as exc:
                response = {"status": "failed", "error_code": "http_error", "error": f"API 返回 HTTP {exc.response.status_code}"}
                if exc.response.status_code == 429:
                    response.update(error_code="api_rate_limit", failure_reasons=["quota_or_rate_limit"],
                                    request_rejected=True, deferred=True, retryable=True,
                                    error="分析通道请求被限流，等待冷却后继续")
                    try:
                        header = exc.response.headers.get("Retry-After", "0")
                        try:
                            delay = float(header)
                        except ValueError:
                            delay = (parsedate_to_datetime(header) - datetime.now(timezone.utc)).total_seconds()
                        if math.isfinite(delay):
                            response["retry_after_seconds"] = max(0, delay)
                    except (ValueError, TypeError, OverflowError):
                        pass
                elif exc.response.status_code in (401, 403):
                    response.update(failure_reasons=["authentication"], retryable=False,
                                    error="分析通道认证或访问权限异常，请检查配置")
                elif exc.response.status_code >= 500:
                    response.update(retryable=False, error="分析通道服务异常，执行及费用状态未知；未自动重发")
            except Exception:
                response = {"status": "failed", "error_code": "request_error",
                            "retryable": False, "error": "API 连接、超时或响应处理失败；结果及费用未知，未自动重发"}
                if config.get("provider") == "codex":
                    response.update(retryable=False, error="Codex 执行结果未知，未自动重发")
            result = {**envelope, **response, "completed_at": datetime.now(timezone.utc).isoformat()}
            save(path, result)
            # Commit the account cooldown before handing this request slot to another process.
            record_pause(config, result)
        paths.append(path)
        if result.get("request_rejected") and result.get("deferred") and number < limit:
            # Explicit rejection is known, unlike a dropped stream. Resume after the shared cooldown.
            return publish_result(destination, {**result, "status": "queued"}, save)
        if (result["status"] == "complete" or number == limit
                or (result.get("retryable") is False and not (
                    auto_retry_transport(result, number + 1) or (retry_unknown and recoverable_unknown(result))
                ))):
            return publish_result(destination, result, save)
    raise RuntimeError("Unexpected attempt state")
