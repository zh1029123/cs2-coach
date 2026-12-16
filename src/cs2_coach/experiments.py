"""Explicit, resumable runs, separate from automatic production report selection."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
import re
from threading import Event, Lock

from . import identities
from .coach import PROMPT_VERSION, call_deepseek, evidence_input, validate_report
from .ai_runtime import configuration, report_configuration
from .analysis_review import INPUT_VERSION
from .openai_api import call_openai, preflight_openai
from .codex_cli import call_codex, preflight_codex, quota_snapshot, quota_delta
from .inputs import sha256
from .recovered_metrics import load_recovery, recovered_players
from .reporting import run_report, attempt_paths, recoverable_unknown
from .service import Service, atomic_json, now, read


ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,100}")
MAX_TRIAL_CONCURRENCY = 8  # 与后台 DeepSeek 的报告并发上限一致


class BatchFailureGuard:
    """Observe newly requested reports under the scheduler lock; never retry a report."""

    def __init__(self, retry_unknown=False):
        self.transport_failures = 0
        self.retry_unknown = retry_unknown

    def should_stop(self, result):
        if self.retry_unknown and recoverable_unknown(result):
            return False  # Exhausted reports stay failed; other players can still finish.
        if result.get("status") == "complete":
            self.transport_failures = 0
            return False
        if (result.get("error_code") == "codex_execution_unknown"
                and set(result.get("failure_reasons") or []) == {"transport"}):
            self.transport_failures += 1
            return self.transport_failures >= 3
        return result.get("retryable") is False or result.get("error_code") == "interrupted_unknown"


def trial_concurrency(value):
    """试跑并发度：默认 1（完全串行）；并发只改变调度，额度总量与报告格式不变。"""
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValueError("并发度必须是整数")
    if not 1 <= number <= MAX_TRIAL_CONCURRENCY:
        raise ValueError(f"并发度只接受 1 到 {MAX_TRIAL_CONCURRENCY} 之间的整数")
    return number


def experiment_config(project, provider):
    config = configuration(project, provider)
    if provider in ("deepseek", "openai") and not config["api_key"]:
        raise ValueError("分析API密钥尚未配置")
    return config


def analysis_payload(job, player, *, display_names=None, data=None):
    parsed, sid = Path(job["parsed"]), player["steamid"]
    recovered = recovered_players(load_recovery(data), job["id"], parsed).get(sid) if data is not None else None
    return evidence_input(parsed, sid, display_names=display_names, recovered_player=recovered,
                          include_platform_rating=False)


def eligible_players(job):
    parsed = Path(job["parsed"])
    manifest = read(parsed / "manifest.json")
    if manifest.get("status") != "complete" or manifest.get("validation_status") != "no_unexplained_differences":
        raise ValueError("比赛解析或统计校验未通过，不能试跑")
    if manifest.get("source", {}).get("demo_sha256") != job["id"]:
        raise ValueError("解析结果与比赛不匹配")
    base = read(parsed / "players.json")
    tracked = {p["steamid"] for p in base if p.get("tracked", True) and p["status"] == "present"}
    players = [p for p in job["players"] if p["steamid"] in tracked and p["status"] not in ("teammate", "absent")]
    if not players:
        raise ValueError("本场没有可分析的名单玩家")
    return players


def summary(service, trial):
    reports = []
    usage = {}
    attempts = 0
    for entry in trial["matches"]:
        job = {"id": entry["id"], "analysis_id": trial["analysis_id"]}
        for sid in entry["steamids"]:
            path = service.report_path(job, sid)
            result = read(path) if path.exists() else {}
            reports.append({"match_id": entry["id"], "steamid": sid, "status": result.get("status", "pending"),
                            "attempt_count": result.get("attempt_count", 0)})
            for attempt in attempt_paths(path):
                record = read(attempt)
                attempts += 1
                for key, value in record.get("usage", {}).items():
                    if isinstance(value, int):
                        usage[key] = usage.get(key, 0) + value
    return {"reports": reports, "report_count": len(reports), "complete": sum(r["status"] == "complete" for r in reports),
            "attempts": attempts, "usage": usage}


def publish_trial(service, trial, root):
    """Caller holds every match lock. Validate everything before switching any visible report."""
    updates = []
    for entry in trial["matches"]:
        current = read(service.job_path(entry["id"]))
        original = read(root / "originals" / f"{entry['id']}.json")
        published_path = root / "published" / f"{entry['id']}.json"
        if published_path.exists() and current == read(published_path):
            continue
        if current != original:
            raise ValueError("比赛在试跑后发生变化，拒绝覆盖；请检查当前记录")
        updated = deepcopy(current)
        updated["analysis_mode"] = "analyze"
        updated["analysis_provider"] = trial["provider"]
        updated["analysis_experiment"] = trial["id"]
        updated["analysis_published_at"] = now()
        # 只让这次试跑真正覆盖到的玩家换报告来源；没覆盖的人继续用他们自己的那份，
        # 否则部分玩家的试跑发布会让其他人变成"报告生成中"（整场 analysis_id 被切走）。
        covered = {player["steamid"] for player in updated["players"]} & set(entry["steamids"])
        everyone = {player["steamid"] for player in updated["players"] if player.get("status") not in ("teammate", "absent")}
        if covered == everyone and everyone:
            updated["analysis_id"] = trial["analysis_id"]
        for player in updated["players"]:
            if player["steamid"] not in entry["steamids"]:
                continue
            player["analysis_id"] = trial["analysis_id"]
            report = read(service.report_path(updated, player["steamid"]))
            if (report["status"] != "complete" or report["parsed_run"] != Path(current["parsed"]).name
                    or report["provider"] != trial["provider"]):
                raise ValueError("报告尚未完成或来源不匹配，未发布")
            validate_report(report["report"], report["evidence"], quality=report.get("quality_version", False))
            player.update(status="complete", attempt_count=report["attempt_count"], completed_at=report["completed_at"])
            player.pop("error", None)
            player.pop("retry_blocked", None)
        updated["status"] = "complete"
        updated.pop("error", None)
        updates.append(updated)
    for job in updates:
        # Persist the intended state before switching, making publication resumable after a crash.
        atomic_json(root / "published" / f"{job['id']}.json", job)
        atomic_json(service.job_path(job["id"]), job)
    trial.update(status="published", published_at=now())
    atomic_json(root / "experiment.json", trial)


def analyze_units(service, trial, root, config, caller, run_id, progress, concurrency, manifest_path):
    """Analyze the players of this trial, several at once when asked; each report keeps its own journal."""
    units = []
    for entry in trial["matches"]:
        original = read(root / "originals" / f"{entry['id']}.json")
        # 试跑只写自己的目录：这里必须去掉「每人各自的报告来源」这类发布态覆盖，
        # 否则上一条试跑发布过的玩家会被写回旧编号的目录，新试跑永远汇总不完、无法发布。
        candidate = {**original, "analysis_id": trial["analysis_id"],
                     "players": [{key: value for key, value in player.items() if key != "analysis_id"}
                                 for player in original.get("players") or []]}
        for player in original["players"]:
            if player["steamid"] not in entry["steamids"]:
                continue
            units.append({"entry": entry, "original": original, "player": player,
                          "destination": service.report_path(candidate, player["steamid"])})
    if not units:
        return
    lock = Lock()
    stop = Event()
    failures = BatchFailureGuard(config.get("retry_unknown", False))

    def analyze(unit):
        if stop.is_set():
            # 批次熔断后不再发新请求；未生成报告可用同一编号续跑。
            return None
        entry, player = unit["entry"], unit["player"]
        if progress:
            with lock:
                progress(f"{entry['filename']} / {player['name']}：开始或复用报告")
        prepared = root / "inputs" / entry["id"] / (player["steamid"] + ".json")
        payload = read(prepared) if prepared.exists() else analysis_payload(unit["original"], player, data=service.data)
        metadata = {"schema_version": 1, "steamid": player["steamid"], "name": payload["target_name"],
                    "match_id": entry["id"], "model_requested": config["model"], "provider": trial["provider"],
                    "parsed_run": Path(entry["parsed"]).name, "experiment_id": run_id,
                    "reasoning_effort": config.get("reasoning_effort"),
                    "billing": "chatgpt_quota" if trial["provider"] == "codex" else "api_usage"}
        prior_attempts = len(attempt_paths(unit["destination"]))
        selected = report_configuration(service.project, config, unit["destination"])
        result = run_report(unit["destination"], payload, metadata,
                            selected, caller, atomic_json, stop)
        with lock:
            trial["summary"] = summary(service, trial)
            atomic_json(manifest_path, trial)
            if progress:
                progress(f"{player['name']}：{result['status']}，请求次数 {result.get('attempt_count', 0)}")
            new_request = len(attempt_paths(unit["destination"])) > prior_attempts
            if new_request and failures.should_stop(result):
                stop.set()
        return result

    if concurrency == 1:
        # 串行与并行使用同一熔断规则，单份断流不阻塞其他玩家。
        for unit in units:
            analyze(unit)
            if stop.is_set():
                break
        return
    with ThreadPoolExecutor(max_workers=min(concurrency, len(units)), thread_name_prefix="trial") as pool:
        futures = [pool.submit(analyze, unit) for unit in units]
        for future in futures:
            future.result()


def run_experiment(project, data_dir, match_ids, provider, run_id, publish=False, *, steamids=None,
                   caller=None, quota_reader=quota_snapshot, progress=None, concurrency=1, retry_unknown=False):
    if not ID_PATTERN.fullmatch(run_id):
        raise ValueError("试跑编号仅接受字母、数字、下划线和短横线，最多101字符")
    if not match_ids or len(set(match_ids)) != len(match_ids) or any(not re.fullmatch(r"[a-f0-9]{64}", x) for x in match_ids):
        raise ValueError("请提供不重复的完整比赛 ID")
    concurrency = trial_concurrency(concurrency)
    if retry_unknown and provider != "codex":
        raise ValueError("未知结果重试授权仅适用于Codex批次")
    wanted = None if not steamids else list(dict.fromkeys(steamids))
    if wanted and any(not re.fullmatch(r"\d{17}", x) for x in wanted):
        raise ValueError("试跑玩家只接受 17 位 SteamID")
    config = experiment_config(project, provider)
    service = Service(project, data_dir)
    config["request_slots_dir"] = str(service.root / "analysis-slots")
    root = service.data / "experiments" / run_id
    manifest_path = root / "experiment.json"
    needs_preflight = caller is None
    caller = caller or (call_openai if provider == "openai" else call_codex if provider == "codex" else call_deepseek)
    with ExitStack() as locks:
        # A run lock prevents the same ID being reused concurrently for disjoint matches.
        for key in ["experiment-" + run_id, *sorted(match_ids)]:
            lock = service.job_lock(key)
            if lock is None:
                raise RuntimeError("比赛或试跑正在处理，未发出分析请求")
            locks.enter_context(lock)
        if manifest_path.exists():
            trial = read(manifest_path)
            if trial["provider"] != provider or [m["id"] for m in trial["matches"]] != match_ids:
                raise ValueError("同一试跑编号不能更换比赛或分析方式")
            if trial["model"] != config["model"] or trial.get("reasoning_effort") != config.get("reasoning_effort"):
                raise ValueError("试跑配置已变化，请使用原配置继续")
            if provider in ("openai", "deepseek"):
                original_base = trial.get("api_base_url") or ("https://api.openai.com/v1" if provider == "openai" else "https://api.deepseek.com")
                if original_base.rstrip("/") != config["base_url"].rstrip("/"):
                    raise ValueError("试跑API端点已变化，请使用原通道或新编号")
            recorded = [sid for entry in trial["matches"] for sid in entry["steamids"]]
            if wanted is not None and sorted(recorded) != sorted(wanted):
                raise ValueError("同一试跑编号不能更换玩家名单，请使用新编号")
            if trial["status"] in ("published", "restored"):
                return trial
        else:
            jobs = [read(service.job_path(key)) for key in match_ids]
            if any(j["status"] not in ("complete", "partial_failure", "failed", "parsed_only") or not j.get("parsed") for j in jobs):
                raise ValueError("只接受已经结束且解析完成的比赛")
            entries = []
            prepared_inputs = {}
            for job in jobs:
                players = eligible_players(job)
                if wanted is not None:
                    available = {p["steamid"]: p for p in players}
                    missing = [sid for sid in wanted if sid not in available]
                    if missing:
                        raise ValueError("指定的玩家不在本场可分析的名单内：" + "、".join(missing))
                    players = [available[sid] for sid in wanted]
                # Validate all input payloads before spending quota on any report.
                display_names = identities.account_display_names(service.data, (p["steamid"] for p in job["players"]))
                for player in players:
                    prepared_inputs[job["id"], player["steamid"]] = analysis_payload(
                        job, player, display_names=display_names, data=service.data)
                entries.append({"id": job["id"], "filename": job["filename"], "parsed": job["parsed"],
                                "previous_analysis_id": job["analysis_id"], "steamids": [p["steamid"] for p in players],
                                "input_sha256": sha256(Path(job["parsed"]) / "ai_input.json")})
            if root.exists():
                raise ValueError("试跑目录已存在但缺少清单，请检查，不能覆盖")
            root.mkdir(parents=True, mode=0o700)
            for job in jobs:
                atomic_json(root / "originals" / f"{job['id']}.json", job)
            for entry in entries:
                entry["player_input_sha256"] = {}
                for sid in entry["steamids"]:
                    path = root / "inputs" / entry["id"] / (sid + ".json")
                    atomic_json(path, prepared_inputs[entry["id"], sid])
                    entry["player_input_sha256"][sid] = sha256(path)
            trial = {"schema_version": 1, "id": run_id, "analysis_id": "experiment-" + run_id,
                     "prompt_version": PROMPT_VERSION, "input_version": INPUT_VERSION,
                     "provider": provider, "model": config["model"], "reasoning_effort": config.get("reasoning_effort"),
                     **({"api_base_url": config["base_url"]} if provider in ("openai", "deepseek") else {}),
                     "created_at": now(), "status": "prepared", "matches": entries, "segments": [],
                     "quota_note": "账户级整数百分比差值；可能含同期其他会话消耗或统计延迟，不能视为精确独占用量。"}
            atomic_json(manifest_path, trial)
        for entry in trial["matches"]:
            original = read(root / "originals" / f"{entry['id']}.json")
            current = read(service.job_path(entry["id"]))
            intended = root / "published" / f"{entry['id']}.json"
            if current != original and (not intended.exists() or current != read(intended)):
                raise ValueError("比赛已变化，不能继续原试跑")
            if sha256(Path(entry["parsed"]) / "ai_input.json") != entry["input_sha256"]:
                raise ValueError("解析输入已变化，不能继续原试跑")
            for sid, digest in entry.get("player_input_sha256", {}).items():
                path = root / "inputs" / entry["id"] / (sid + ".json")
                if not path.exists() or sha256(path) != digest:
                    raise ValueError("已冻结的个人分析输入变化，不能继续原试跑")
        if retry_unknown and not trial.get("unknown_retry_authorized_at"):
            trial["unknown_retry_authorized_at"] = now()
            atomic_json(manifest_path, trial)
        config["retry_unknown"] = bool(trial.get("unknown_retry_authorized_at"))
        existing = summary(service, trial)
        trial["summary"] = existing
        if existing["complete"] != existing["report_count"]:
            if trial.get("prompt_version") != PROMPT_VERSION or trial.get("input_version") != INPUT_VERSION:
                raise ValueError("试跑提示词或输入版本已变化，请使用新 run-id，避免混用报告规则")
            if needs_preflight and provider == "openai":
                preflight_openai(config)
            elif needs_preflight and provider == "codex":
                preflight_codex(config)
            segment = {"started_at": now(), "before": quota_reader() if provider == "codex" else None}
            trial["segments"].append(segment)
            trial["status"] = "running"
            atomic_json(manifest_path, trial)
            try:
                analyze_units(service, trial, root, config, caller, run_id, progress, concurrency,
                              manifest_path)
            finally:
                segment["after"] = quota_reader() if provider == "codex" else None
                segment["ended_at"] = now()
                segment["delta"] = quota_delta(segment["before"], segment["after"]) if provider == "codex" else []
                trial["summary"] = summary(service, trial)
                trial["status"] = "ready" if trial["summary"]["complete"] == trial["summary"]["report_count"] else "incomplete"
                atomic_json(manifest_path, trial)
        if publish and trial["summary"]["complete"] == trial["summary"]["report_count"]:
            publish_trial(service, trial, root)
        return trial


def restore_experiment(project, data_dir, run_id):
    """Switch back to the archived report selection without deleting any experiment results."""
    if not ID_PATTERN.fullmatch(run_id):
        raise ValueError("试跑编号不合法")
    service = Service(project, data_dir)
    root = service.data / "experiments" / run_id
    trial = read(root / "experiment.json")
    with ExitStack() as locks:
        for key in ["experiment-" + run_id, *sorted(m["id"] for m in trial["matches"])]:
            lock = service.job_lock(key)
            if lock is None:
                raise RuntimeError("比赛正在处理，未恢复")
            locks.enter_context(lock)
        trial = read(root / "experiment.json")
        if trial["status"] == "restored":
            return trial
        if trial["status"] != "published":
            raise ValueError("试跑尚未发布")
        originals = []
        for entry in trial["matches"]:
            original = read(root / "originals" / f"{entry['id']}.json")
            current = read(service.job_path(entry["id"]))
            if current not in (original, read(root / "published" / f"{entry['id']}.json")):
                raise ValueError("比赛发布后已发生变化，拒绝覆盖")
            originals.append(original)
        for job in originals:
            atomic_json(service.job_path(job["id"]), job)
        trial.update(status="restored", restored_at=now())
        atomic_json(root / "experiment.json", trial)
        return trial
