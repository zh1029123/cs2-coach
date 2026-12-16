"""Isolated Codex CLI reports and read-only ChatGPT quota snapshots."""

from datetime import datetime, timezone
import json
import os
import re
from pathlib import Path
import selectors
import signal
import subprocess
import tempfile
import time

from .coach import CoachReport, SYSTEM_PROMPT, decode_report
from .analysis_review import model_input

MODEL = "gpt-6.1-sol"
EFFORT = "high"


def cli_environment(config=None):
    # Reuse CLI login, never forward the project's API keys or administrative token.
    allowed = {"PATH", "HOME", "CODEX_HOME", "LANG", "LC_ALL", "SSL_CERT_FILE", "SSL_CERT_DIR",
               "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY",
               "https_proxy", "http_proxy", "all_proxy", "no_proxy"}
    env = {key: value for key, value in os.environ.items() if key in allowed}
    if config:
        if config.get("codex_home"):
            env["CODEX_HOME"] = config["codex_home"]
        if config.get("codex_proxy"):
            for key in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
                env[key] = config["codex_proxy"]
        binary = Path(config.get("codex_bin", "codex"))
        if binary.is_absolute():
            # npm's CLI uses /usr/bin/env node; systemd does not inherit the login PATH.
            env["PATH"] = str(binary.parent) + os.pathsep + env.get("PATH", os.defpath)
    return env


from .report_schema import strict_schema


def prompt_text(payload, system_prompt=SYSTEM_PROMPT):
    return ("Do not use tools, inspect files, browse, or delegate. Analyze only the supplied JSON.\n"
            + system_prompt + "\n输入数据：\n"
            + json.dumps(model_input(payload), ensure_ascii=False, separators=(",", ":")))


def command(config, root):
    args = [config.get("codex_bin", "codex"), "exec", "--ignore-user-config", "--ignore-rules",
            "--ephemeral", "--sandbox", "read-only", "--skip-git-repo-check", "--color", "never",
            "--model", config["model"], "--cd", str(root), "--json",
            "--output-schema", str(root / "schema.json"),
            "--output-last-message", str(root / "output.json")]
    # Built-in provider IDs cannot be overridden in CLI 0.155+. A named profile uses
    # the same OpenAI auth/default endpoint, with transport retries explicitly disabled.
    overrides = {"model_provider": "coach-openai", "model_reasoning_effort": config.get("reasoning_effort", EFFORT),
                 "approval_policy": "never", "web_search": "disabled", "project_doc_max_bytes": 0,
                 "model_providers.coach-openai.name": "OpenAI",
                 "model_providers.coach-openai.requires_openai_auth": True,
                 "model_providers.coach-openai.wire_api": "responses",
                 "model_providers.coach-openai.request_max_retries": 0,
                 "model_providers.coach-openai.stream_max_retries": 0,
                 "model_providers.coach-openai.supports_websockets": False}
    for key, value in overrides.items():
        args.extend(["-c", f"{key}={json.dumps(value)}"])
    for feature in ("shell_tool", "unified_exec", "multi_agent", "apps", "plugins", "hooks",
                    "browser_use", "computer_use", "image_generation", "skill_search",
                    "unbounded_connection_retries"):
        args.extend(["--disable", feature])
    return [*args, "-"]


def failure_reason(text):
    """Classify diagnostics without persisting stderr, auth details or arbitrary server text."""
    value = text.lower()
    if any(term in value for term in ("usage limit", "usage_limit", "quota exceeded", "rate limit", "rate_limit")) or re.search(r"\b429\b", value):
        return "quota_or_rate_limit"
    if any(term in value for term in ("token refresh", "refresh token", "refresh_token", "unauthorized")) or re.search(r"\b401\b", value):
        return "authentication"
    if any(term in value for term in ("model is not supported", "model_not_found", "unsupported model")):
        return "model_unavailable"
    if any(term in value for term in ("stream disconnected", "connection", "timed out", "error sending request")) or re.search(r"\b50[234]\b", value):
        return "transport"
    return "execution_unknown"


def rejection_details(stdout, stderr, metrics):
    """Keep only allowlisted codes; never retain arbitrary diagnostics or credentials."""
    details = set()
    activity = False
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if str(event.get("type", "")).startswith("item."):
            activity = True
        if event.get("type") in ("error", "turn.failed"):
            value = json.dumps(event).lower()
            if any(term in value for term in ("usage limit", "usage_limit", "quota exceeded", "insufficient_quota")):
                details.add("usage_limit")
            elif any(term in value for term in ("rate limit", "rate_limit")) or re.search(r"\b429\b", value):
                details.add("rate_limit")
    # A rejection is safe to defer only with explicit error events and no streamed work.
    diagnostics = (stdout + "\n" + stderr).lower()
    uncertain = any(term in diagnostics for term in (
        "stream disconnected", "connection reset", "connection closed", "timed out", "broken pipe",
        "unauthorized", "refresh token", "refresh_token"))
    rejected = (bool(details) and not uncertain and not activity and not metrics["completed_turns"] and not metrics["tool_items"]
                and set(metrics["failure_reasons"]) <= {"quota_or_rate_limit"})
    return {"rejection_codes": sorted(details), "request_rejected": rejected}


def parse_events(stdout):
    usage = {}
    thread_id = None
    completed = 0
    tools = []
    errors = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "thread.started":
            thread_id = event.get("thread_id")
        elif event.get("type") == "turn.completed":
            completed += 1
            for key, value in (event.get("usage") or {}).items():
                if isinstance(value, int):
                    usage[key] = usage.get(key, 0) + value
        elif event.get("type") == "item.completed":
            kind = event.get("item", {}).get("type")
            if kind not in ("agent_message", "reasoning", "plan"):
                tools.append(kind)
        elif event.get("type") in ("error", "turn.failed"):
            errors.append(failure_reason(json.dumps(event)))
    return {"usage": usage, "response_id": thread_id, "completed_turns": completed,
            "tool_items": tools, "failure_reasons": sorted(set(errors))}


def preflight_codex(config):
    """Validate the installed CLI/config without submitting any model prompt."""
    with tempfile.TemporaryDirectory(prefix="cs2-codex-check-") as temporary:
        root = Path(temporary)
        (root / "schema.json").write_text(json.dumps(strict_schema()), encoding="utf-8")
        checked = subprocess.run(command(config, root), input="", capture_output=True, text=True,
                                 env=cli_environment(config), cwd=root, timeout=30)
        if checked.returncode != 1 or checked.stderr.strip() != "No prompt provided via stdin.":
            raise RuntimeError("Codex CLI 无请求启动检查失败，请核对版本和配置；未发送模型请求")
        login = subprocess.run([config.get("codex_bin", "codex"), "login", "status"],
                               capture_output=True, text=True, env=cli_environment(config), cwd=root, timeout=30)
        if login.returncode or "Logged in using ChatGPT" not in login.stdout + login.stderr:
            raise RuntimeError("Codex 分析要求 CLI 登录 ChatGPT；未发送模型请求")


def call_codex(config, payload):
    """One isolated CLI invocation. Unknown outcomes never permit automatic retries."""
    artifacts = Path(config["request_dir"])
    artifacts.mkdir(parents=True, exist_ok=False, mode=0o700)
    report_model, system_prompt, decoder = CoachReport, SYSTEM_PROMPT, decode_report
    if config.get("report_kind") == "crossmatch":
        from .crossmatch import CrossReport, SYSTEM_PROMPT as cross_prompt, decode_report as cross_decode
        report_model, system_prompt, decoder = CrossReport, cross_prompt, cross_decode
    prompt = prompt_text(payload, system_prompt)
    (artifacts / "prompt.txt").write_text(prompt, encoding="utf-8")
    (artifacts / "schema.json").write_text(json.dumps(strict_schema(report_model), ensure_ascii=False), encoding="utf-8")
    started = time.monotonic()
    # A fresh working directory prevents repo instructions, plugins, and historical reports entering the prompt.
    with tempfile.TemporaryDirectory(prefix="cs2-codex-") as temporary:
        root = Path(temporary)
        (root / "schema.json").write_bytes((artifacts / "schema.json").read_bytes())
        args = command(config, root)
        (artifacts / "invocation.json").write_text(json.dumps({"argv": args, "model": config["model"],
            "reasoning_effort": config.get("reasoning_effort", EFFORT)}, indent=2), encoding="utf-8")
        try:
            process = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, text=True, cwd=root,
                                       env=cli_environment(config), start_new_session=True)
        except OSError:
            return {"status": "failed", "error_code": "codex_unavailable", "retryable": False,
                    "error": "Codex CLI 无法启动，请检查安装与登录状态"}
        try:
            stdout, stderr = process.communicate(prompt, timeout=config.get("timeout", 600))
        except BaseException as exc:
            os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
            if not isinstance(exc, subprocess.TimeoutExpired):
                raise
            return {"status": "failed", "error_code": "interrupted_unknown", "retryable": False,
                    "error": "Codex 请求超时，结果及额度消耗未知，未自动重发"}
        metrics = parse_events(stdout)
        if process.returncode and not metrics["failure_reasons"]:
            metrics["failure_reasons"] = [failure_reason(stderr)]
        metrics.update(rejection_details(stdout, stderr, metrics))
        metrics.update(exit_code=process.returncode, elapsed_seconds=round(time.monotonic() - started, 3))
        (artifacts / "execution.json").write_text(json.dumps(metrics, indent=2), encoding="utf-8")
        content = (root / "output.json").read_text(encoding="utf-8") if (root / "output.json").exists() else None
        envelope = {**metrics, "provider": "codex", "billing": "chatgpt_quota", "cost_estimate": None,
                    "model_requested": config["model"], "returned_model": None,
                    "reasoning_effort": config.get("reasoning_effort", EFFORT),
                    "finish_reason": "stop" if metrics["completed_turns"] == 1 and process.returncode == 0 else None}
        if metrics["completed_turns"] != 1 or process.returncode != 0 or not content or metrics["tool_items"]:
            if metrics["request_rejected"]:
                exhausted = "usage_limit" in metrics["rejection_codes"]
                return {**envelope, "status": "failed", "error_code": "codex_usage_limit" if exhausted else "codex_rate_limit",
                        "retryable": True, "deferred": True,
                        "error": "Codex 额度暂不可用，等待恢复后继续" if exhausted else "Codex 请求被限流，等待冷却后继续"}
            descriptions = {"quota_or_rate_limit": "Codex 额度不足或请求被限流", "authentication": "Codex 登录验证失败",
                            "model_unavailable": "Codex 模型不可用", "transport": "Codex 连接或响应流中断"}
            reason = next((descriptions[item] for item in metrics["failure_reasons"] if item in descriptions),
                          "Codex 未按单次无工具请求完整结束")
            return {**envelope, "status": "failed", "error_code": "codex_execution_unknown", "retryable": False,
                    "error": reason + "，结果未知；保留执行记录，未自动重发"}
        return {**envelope, **decoder(content, payload["evidence"],
                                          quality=payload.get("quality_version", False))}


def read_quota(codex_bin="codex", timeout=30, *, config=None):
    """Official app-server read API; does not start a model turn or access auth files."""
    captured = datetime.now(timezone.utc).isoformat()
    with tempfile.TemporaryDirectory(prefix="cs2-quota-") as root:
        process = subprocess.Popen([(config or {}).get("codex_bin", codex_bin), "app-server", "--stdio"], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=root,
                                   env=cli_environment(config), text=True)
        selector = selectors.DefaultSelector()
        selector.register(process.stdout, selectors.EVENT_READ)

        def rpc(identifier, method, params):
            process.stdin.write(json.dumps({"id": identifier, "method": method, "params": params}) + "\n")
            process.stdin.flush()
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if not selector.select(min(1, max(0, deadline - time.monotonic()))):
                    continue
                line = process.stdout.readline()
                if not line:
                    raise RuntimeError("Codex quota reader exited")
                response = json.loads(line)
                if response.get("id") == identifier:
                    if "error" in response:
                        raise RuntimeError("Codex quota read failed")
                    return response["result"]
            raise TimeoutError("Codex quota read timed out")

        try:
            rpc(1, "initialize", {"clientInfo": {"name": "cs2_coach_quota", "version": "1"}})
            process.stdin.write('{"method":"initialized"}\n')
            process.stdin.flush()
            data = rpc(2, "account/rateLimits/read", {"excludeResetCreditDetails": True})
            buckets = data.get("rateLimitsByLimitId") or {"codex": data.get("rateLimits") or {}}
            # Account IDs, auth details and reset credits are unnecessary for the experiment.
            return {"captured_at": captured, "status": "available", "buckets": {
                key: {field: value.get(field) for field in ("limitId", "primary", "secondary")}
                for key, value in buckets.items()}}
        finally:
            selector.close()
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            process.stdin.close()
            process.stdout.close()


def quota_snapshot():
    try:
        return read_quota()
    except (OSError, RuntimeError, ValueError, TimeoutError):
        return {"captured_at": datetime.now(timezone.utc).isoformat(), "status": "unavailable",
                "reason": "Codex 额度暂不可读，不能由 token 数推算周额度"}


def quota_delta(before, after):
    result = []
    for key, bucket in before.get("buckets", {}).items():
        for window in ("primary", "secondary"):
            first = bucket.get(window)
            last = after.get("buckets", {}).get(key, {}).get(window)
            if not first or not last:
                continue
            comparable = (first.get("resetsAt") == last.get("resetsAt")
                          and first.get("windowDurationMins") == last.get("windowDurationMins")
                          and last["usedPercent"] >= first["usedPercent"])
            result.append({"bucket": key, "window": window, "window_minutes": first.get("windowDurationMins"),
                           "before_used_percent": first["usedPercent"], "after_used_percent": last["usedPercent"],
                           "delta_percentage_points": last["usedPercent"] - first["usedPercent"] if comparable else None,
                           "resets_at": first.get("resetsAt"), "comparable": comparable})
    return result
