"""Persist account-wide cooldowns without consuming another model request."""
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
from pathlib import Path
import time

from .storage import atomic_json


class AnalysisPaused(RuntimeError):
    pass


def pause_path(config):
    if config.get('provider') not in ('codex', 'deepseek', 'openai') or not config.get('request_slots_dir'):
        return None
    if config['provider'] == 'codex':
        identity = str(Path(config.get('codex_home') or Path.home() / '.codex').resolve())
    else:
        identity = str(config.get('base_url') or 'https://api.deepseek.com') + '\0' + str(config.get('api_key') or '')
    account = config['provider'] + '-' + hashlib.sha256(identity.encode()).hexdigest()[:16]
    return Path(config['request_slots_dir']).parent / 'analysis-cooldowns' / (account + '.json')


def active_pause(config):
    path = pause_path(config)
    if path is None or not path.exists():
        return None
    try:
        saved = json.loads(path.read_text())
        return saved if float(saved['until']) > time.time() else None
    except (OSError, ValueError, TypeError, KeyError):
        return None


@contextmanager
def pause_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix('.lock').open('a+') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def record_pause(config, result):
    path = pause_path(config)
    reasons = set(result.get('failure_reasons') or [])
    if path is None or not reasons.intersection({'quota_or_rate_limit', 'authentication', 'model_unavailable'}):
        return
    code = result.get('error_code')
    label = 'Codex' if config['provider'] == 'codex' else 'GPT API' if config['provider'] == 'openai' else 'DeepSeek 通道'
    if 'authentication' in reasons:
        reason, delay, message = 'authentication', 600, 'Codex 登录暂不可用，分析已排队等待'
    elif 'model_unavailable' in reasons:
        reason, delay, message = 'model_unavailable', 600, 'Codex 模型暂不可用，分析已排队等待'
    elif code in ('codex_rate_limit', 'api_rate_limit'):
        reason, delay, message = 'rate_limit', 120, 'Codex 请求被限流，分析已排队等待冷却'
    elif code in ('codex_usage_limit', 'api_usage_limit'):
        reason, delay, message = 'usage_limit', 1800, 'Codex 额度暂不可用，分析已排队等待恢复'
    else:
        reason, delay, message = 'quota_or_rate_limit', 600, 'Codex 额度或限流限制，分析已排队等待'
    message = message.replace('Codex', label)
    until = time.time() + max(delay, result.get('retry_after_seconds') or 0)
    if reason == 'usage_limit' and config['provider'] == 'codex':
        try:
            from .codex_cli import read_quota
            quota = read_quota(timeout=10, config=config)
            for bucket in quota.get('buckets', {}).values():
                for window in (bucket.get('primary'), bucket.get('secondary')):
                    if window and window.get('usedPercent', 0) >= 100:
                        until = max(until, float(window.get('resetsAt') or 0) + 5)
        except (OSError, RuntimeError, ValueError, TypeError, TimeoutError):
            pass
    with pause_lock(path):
        old = active_pause(config)
        if old and old['until'] >= until:
            return
        atomic_json(path, {'reason': reason, 'until': until, 'message': message,
                           'recorded_at': datetime.now(timezone.utc).isoformat()})
