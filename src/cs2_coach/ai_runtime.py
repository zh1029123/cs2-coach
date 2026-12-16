"""Provider selection and a shared, process-safe limit for AI requests."""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import shutil
import time

from dotenv import dotenv_values

from .coach import configuration as deepseek_configuration
from .codex_cli import EFFORT, MODEL


def settings(project):
    return {**dotenv_values(Path(project) / ".env"), **os.environ}


def concurrency(environ):
    try:
        value = int(environ.get("CS2_COACH_REPORT_CONCURRENCY") or 5)
    except (ValueError, TypeError):
        value = 5
    return max(1, min(value, 8))


def configuration(project, provider=None, *, data_dir=None):
    env = settings(project)
    provider = provider or env.get("COACH_ANALYSIS_PROVIDER") or "openai"
    if provider == "codex":
        config = {"provider": provider, "model": MODEL,
                  "reasoning_effort": env.get("COACH_CODEX_REASONING_EFFORT") or EFFORT,
                  "billing": "chatgpt_quota", "codex_bin": env.get("COACH_CODEX_BIN") or "codex",
                  "codex_home": env.get("COACH_CODEX_HOME") or env.get("CODEX_HOME"),
                  "codex_proxy": env.get("COACH_CODEX_PROXY"), "timeout": 600}
    elif provider == "openai":
        from .openai_api import MODEL as API_MODEL, EFFORT as API_EFFORT
        config = {"provider": provider, "model": env.get("COACH_OPENAI_MODEL") or API_MODEL,
                  "reasoning_effort": env.get("COACH_OPENAI_REASONING_EFFORT") or API_EFFORT,
                  "billing": "api_usage", "api_key": env.get("OPENAI_API_KEY"),
                  "base_url": env.get("COACH_OPENAI_BASE_URL") or "https://api.openai.com/v1",
                  "timeout": 300, "max_output_tokens": 12000}
    elif provider == "deepseek":
        config = {**deepseek_configuration(project), "provider": provider, "billing": "api_usage"}
    else:
        raise ValueError("COACH_ANALYSIS_PROVIDER 只接受 openai、deepseek 或 codex")
    config.update(request_slots_dir=str(Path(data_dir or Path(project) / "data") / "service" / "analysis-slots"),
                  max_concurrency=concurrency(env))
    return config


def configured(config):
    if config["provider"] in ("deepseek", "openai"):
        return bool(config.get("api_key"))
    home = Path(config.get("codex_home") or Path.home() / ".codex")
    return bool(shutil.which(config["codex_bin"]) and (home / "auth.json").is_file())


def public_status(config):
    return {"api_configured": configured(config), "provider": config["provider"],
            "model": config["model"], "reasoning_effort": config.get("reasoning_effort"),
            "billing": config["billing"], "report_concurrency": config["max_concurrency"]}


class IncompatibleReportProvider(ValueError):
    """This saved report must use a separate version with the current provider."""


def report_configuration(project, config, destination):
    """Keep the provider/model of a started report, including legacy DeepSeek attempts."""
    attempts = [p for p in (destination.parent / "attempts").glob("*.json") if p.stem.isdecimal()]
    if attempts:
        saved = json.loads(min(attempts, key=lambda p: int(p.stem)).read_text())
    elif destination.exists():
        saved = json.loads(destination.read_text())
        if not any(key in saved for key in ("raw_content", "response_id", "provider")):
            return config  # Input-only failures have not selected a provider yet.
    else:
        return config
    provider = saved.get("provider") or "deepseek"
    if config["provider"] == "openai" and provider != "openai":
        raise IncompatibleReportProvider("此报告绑定旧分析通道。当前仅使用GPT API，需新建独立版本生成。")
    result = config if provider == config["provider"] else {
        **configuration(project, provider), "request_slots_dir": config["request_slots_dir"],
        "max_concurrency": config["max_concurrency"]}
    if provider == "openai":
        old_base = saved.get("api_base_url") or "https://api.openai.com/v1"
        if old_base.rstrip("/") != result["base_url"].rstrip("/"):
            raise ValueError("此报告的原OpenAI通道已变更，未向其他通道发送密钥")
    if provider == "deepseek":
        old_base = saved.get("api_base_url") or "https://api.deepseek.com"
        if old_base.rstrip("/") != (result.get("base_url") or "https://api.deepseek.com").rstrip("/"):
            old_key = settings(project).get("DEEPSEEK_LEGACY_API_KEY")
            if old_base not in ("https://api.deepseek.com", "https://api.deepseek.com/v1") or not old_key:
                raise ValueError("此报告的原DeepSeek通道已变更，需要保留原通道配置后继续")
            result = {**result, "base_url": old_base, "api_key": old_key}
        result = {**result, "reasoning_effort": saved.get("reasoning_effort")}
    return {**result, "model": saved.get("model_requested") or result["model"],
            **({"reasoning_effort": saved["reasoning_effort"]} if saved.get("reasoning_effort") else {})}


@contextmanager
def request_slot(config, stop=None):
    """Acquire before journaling a request. Lock files are permanent; never unlink them."""
    if not config.get("request_slots_dir"):
        yield not (stop and stop.is_set())
        return
    root = Path(config["request_slots_dir"])
    root.mkdir(parents=True, exist_ok=True)
    handle = None
    try:
        while handle is None:
            if stop and stop.is_set():
                yield False
                return
            for number in range(config["max_concurrency"]):
                candidate = (root / f"{number}.lock").open("a+")
                try:
                    fcntl.flock(candidate, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    candidate.close()
                else:
                    handle = candidate
                    break
            if handle is None:
                time.sleep(0.1)
        yield not (stop and stop.is_set())
    finally:
        if handle is not None:
            handle.close()
