"""Durable single-worker import/analysis jobs. Files are local and never served raw."""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import nullcontext
from datetime import datetime, timezone
from importlib.metadata import version
import fcntl
import json
import os
from pathlib import Path
import threading
import time
from zipfile import BadZipFile
from zlib import error as ZlibError

import httpx

from . import blocks, crossmatch, identities
from .analysis import scoreboard_index, validated_manifest
from .coach import call_deepseek, evidence_input, deepseek_endpoint
from .ai_runtime import (IncompatibleReportProvider, configuration, concurrency as configured_concurrency,
                         settings as ai_settings, report_configuration)
from .codex_cli import call_codex, preflight_codex
from .openai_api import call_openai, endpoint as openai_endpoint
from .parser_diagnostics import failure_diagnostics
from .analysis_backpressure import active_pause, AnalysisPaused
from .cosmetics import refresh_one_cosmetics
from .reporting import (MANUAL_RETRY_FILE, attempt_paths, interrupted_result, publish_result, revalidate_attempt,
                        run_report)
from .analysis import POLICY
from .inputs import ExtractionConflict, ValidationError, effective_roster, prepare_demo, sha256
from .features import FEATURE_POLICY
from .storage import atomic_json, backup_once, durable_mkdir
from .pipeline import run
from .perfectworld import settings, fetch_scores, PlatformError
from .presentation import match_time, match_time_from_records, read_match_times
from .recovered_metrics import load_recovery, recovered_players, use_rating
from .scores import SLUMP_VERSION, match_mvp, slump_map

REPORT_CONCURRENCY = 5  # Default shared report concurrency.
MAX_REPORT_CONCURRENCY = 8


def report_concurrency(environ=None):
    """The paid calls wait on the network, so threads overlap them without extra CPU load."""
    return configured_concurrency(os.environ if environ is None else environ)


class RetryUnavailable(Exception):
    """这次「再次尝试」还不能开始：任务正在跑，或者这份东西本来就已经好了。"""


class MissingWindowEvidence(Exception):
    """A complete window can continue once its archived player features are restored."""


def now():
    return datetime.now(timezone.utc).isoformat()


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def record_component(value):
    return (isinstance(value, str) and bool(value) and value not in (".", "..")
            and Path(value).name == value and "\x00" not in value and "\\" not in value)


class Service:
    def __init__(self, project, data_dir=None, caller=None, quiet_seconds=20, concurrency=None):
        self.project = Path(project).resolve()
        self.data = Path(data_dir).resolve() if data_dir else self.project / "data"
        self.root = self.data / "service"
        for directory in (self.root / "matches", self.root / "uploads", self.data / "demos"):
            durable_mkdir(directory)
        self.caller = caller
        self.quiet_seconds = quiet_seconds
        self.concurrency = concurrency or report_concurrency(ai_settings(self.project))
        self.observed = {}
        self.lock = None
        self.last_error = None
        self.codex_checked = None
        self.analysis_check_lock = threading.Lock()
        self.conclusions_lock = threading.Lock()
        self.recovery_failures = set()
        self.steam_next_check = None
        self.steam_avatar_batch = None

    def analysis_configuration(self):
        return configuration(self.project, data_dir=self.data)

    def auto_analysis(self):
        """Older installations retain automatic reports. New installers opt in explicitly."""
        return ai_settings(self.project).get('COACH_AUTO_ANALYSIS', '1') == '1'

    def check_analysis(self, config):
        pause = active_pause(config)
        if pause:
            raise AnalysisPaused(pause["message"])
        if not self.caller and config["provider"] == "codex":
            key = (config["codex_bin"], config.get("codex_home"), config["model"])
            with self.analysis_check_lock:
                if self.codex_checked != key:
                    preflight_codex(config)
                    self.codex_checked = key
        elif config["provider"] == "openai":
            if not config.get("api_key"):
                raise RuntimeError("OpenAI API尚未配置，未发送模型请求")
            openai_endpoint(config)
        elif config["provider"] == "deepseek":
            if not config.get("api_key"):
                raise RuntimeError("DeepSeek API 尚未配置，未发送模型请求")
            deepseek_endpoint(config)

    def acquire(self):
        self.lock = (self.root / "worker.lock").open("a+")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.lock.close()
            self.lock = None
            raise RuntimeError("已有服务正在处理此数据目录，请勿启动多个 worker")
        self.recovery_failures.clear()
        for path in (self.root / "matches").glob("*.json"):
            handle = self.job_lock(path.stem)
            if handle is None:
                continue
            try:
                job = self.load_job(path, quarantine=True)
                if job is None:
                    continue
                changed = False
                for p in job.get("players", []):
                    if p["status"] == "analyzing":
                        changed = True
                        self.recover_player_report(job, p)
                if job["status"] in ("parsing", "analyzing"):
                    changed = True
                    job["status"] = "queued" if job.get("parsed") else "failed"
                    if not job.get("parsed"):
                        job["error"] = "解析任务中断，未自动重试"
                if changed:
                    atomic_json(path, job)
            except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
                self.recovery_failures.add(path.stem)
                self.mark_quarantine(path, exc, "recovery")
            finally:
                handle.close()

    def recover_player_report(self, job, player):
        destination = self.report_path(job, player["steamid"])
        try:
            saved = read(destination)
            if not isinstance(saved, dict) or saved.get("status") not in ("complete", "failed", "queued"):
                raise ValueError("个人报告结果结构无效")
        except FileNotFoundError:
            saved = None
        except (ValueError, RecursionError):
            saved = self.restore_damaged_result(job, player, destination)

        if saved and (saved["status"] == "complete" or saved.get("recovered_from_attempt")):
            player["status"] = saved["status"]
            if saved.get("recovered_from_attempt"):
                player["attempt_count"] = saved["attempt_count"]
                if saved.get("error"):
                    player["error"] = saved["error"]
                else:
                    player.pop("error", None)
            return
        attempts = attempt_paths(destination)
        if attempts:
            last = read(attempts[-1])
            if last["status"] == "requesting":
                outcome = publish_result(destination, interrupted_result(last), atomic_json)
                player.update(status="failed", error=outcome["error"], attempt_count=outcome["attempt_count"])
            else:
                player["status"] = "queued"  # Reconcile the journaled response through the usual worker path.
        elif saved:
            player["status"] = saved["status"]
        else:
            player.update(status="failed", error="上次请求中断，结果未知；为避免重复费用，不自动重试")

    def restore_damaged_result(self, job, player, destination):
        attempts = attempt_paths(destination)
        if not attempts:
            raise ValueError("个人报告结果已损坏，且没有可恢复的请求记录")
        last = read(attempts[-1])
        scope = {"match_id": job["id"], "steamid": player["steamid"],
                 "attempt": int(attempts[-1].stem)}
        if job.get("parsed"):
            scope["parsed_run"] = Path(job["parsed"]).name
        if (not isinstance(last, dict) or last.get("status") not in ("requesting", "failed", "complete")
                or any(last.get(key, value) != value for key, value in scope.items())
                or (last["status"] == "complete" and not isinstance(last.get("report"), dict))):
            raise ValueError("个人报告请求记录无效或归属不一致")
        parent = destination.parent.relative_to(self.data / "reports")
        backup_once(destination, self.root / "quarantine" / "reports" / parent / f"{sha256(destination)}.json")
        outcome = last
        if last["status"] == "requesting":
            outcome = interrupted_result(last)
        elif last["status"] == "failed":
            outcome = revalidate_attempt(last)
        return publish_result(destination, {**outcome, "recovered_from_attempt": True}, atomic_json)

    def release(self):
        if self.lock:
            self.lock.close()
            self.lock = None

    def job_path(self, key):
        return self.root / "matches" / f"{key}.json"

    def mark_quarantine(self, path, error, stage):
        """Keep the original bytes in place. Each distinct bad revision gets one private marker."""
        self.last_error = "有任务记录已隔离，请检查本机隔离标记"
        try:
            digest = sha256(path)
            marker = self.root / "quarantine" / "matches" / path.name / f"{digest}-{stage}.json"
            if not marker.exists():
                atomic_json(marker, {"record": path.name, "sha256": digest, "status": "quarantined",
                                     "stage": stage, "reason": type(error).__name__, "at": now()})
        except OSError:
            self.last_error = "有任务记录无法读取或写入隔离标记，请检查本机存储"

    def load_job(self, path, *, quarantine=False):
        if path.stem in self.recovery_failures:
            return None
        try:
            job = read(path)
            if (not isinstance(job, dict) or job.get("id") != path.stem or not isinstance(job.get("status"), str)
                    or not record_component(path.stem)
                    or any(job.get(key) is not None and not isinstance(job[key], str) for key in
                           ("parsed", "source_path", "demo_path", "filename", "imported_at", "platform_scores"))
                    or job.get("match") is not None and not isinstance(job["match"], dict)
                    or job.get("analysis_id") is not None and not record_component(job["analysis_id"])
                    or not isinstance(job.get("players"), list)
                    or any(not isinstance(p, dict) or not record_component(p.get("steamid"))
                           or p.get("analysis_id") is not None and not record_component(p["analysis_id"])
                           or not isinstance(p.get("status"), str) for p in job["players"])):
                raise ValueError("任务记录结构不完整")
            return job
        except FileNotFoundError:
            return None
        except (OSError, ValueError, TypeError, RecursionError) as exc:
            if quarantine:
                self.mark_quarantine(path, exc, "job")
            return None

    def intent(self, source_hash):
        """上传时选择的处理方式（解析+分析 / 仅解析），由云端中转拉取器写入。"""
        path = self.root / "intent" / f"{source_hash}.json"
        return read(path) if path.exists() else {}

    def job_lock(self, key):
        """Worker execution and administrative updates share this match lock."""
        folder = self.root / "locks"
        folder.mkdir(parents=True, exist_ok=True)
        handle = (folder / f"{key}.lock").open("a+")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            return None
        return handle

    def report_path(self, job, sid):
        # 每个人可以有自己的报告来源：试跑只覆盖部分玩家时，其他人继续用原来的那份报告。
        analysis_id = next((p.get("analysis_id") for p in job.get("players") or []
                            if p["steamid"] == sid and p.get("analysis_id")), None) or job["analysis_id"]
        return self.data / "reports" / job["id"] / "ai" / analysis_id / sid / "result.json"

    def selected_manifest(self, parsed, digest):
        if parsed.resolve() != parsed or parsed.parent != self.data / "parsed" / digest:
            raise ValidationError("解析目录与比赛不一致")
        manifest = read(parsed / "manifest.json")
        try:
            validated_manifest(manifest, digest)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        return manifest

    def parse_manifest(self, parsed, digest):
        manifest = self.selected_manifest(parsed, digest)
        if ("source" not in manifest or any(not (parsed / name).is_file() for name in
                                             ("match.json", "players.json", "coaching_features.json", "ai_input.json"))):
            raise ValidationError("解析清单、文件或 Demo 摘要不完整")
        return manifest

    def matches_parse_inputs(self, parsed, manifest, digest, reference, players):
        if (manifest.get("roster_policy") != "known_roster_v3"
                or manifest["versions"]["demoparser2"] != version("demoparser2")
                or manifest["policy"]["version"] != POLICY["version"]
                or manifest["feature_policy"]["version"] != FEATURE_POLICY["version"]
                or manifest["reference_sha256"] != (sha256(reference) if reference else None)
                or manifest["roster_sha256"] != sha256(parsed / "roster.json")):
            return False
        roster = read(parsed / "roster.json")
        known = set(effective_roster(self.data))
        return (set(roster["known_steamids"]) == known and roster["source_demo_sha256"] == digest
                and {p["steamid"] for p in players} == {p["steamid"] for p in roster["players"]}
                and all(p["tracked"] == (p["steamid"] in known) for p in players))

    def cached(self, digest, reference=None):
        for manifest in sorted((self.data / "parsed" / digest).glob("*/manifest.json"), reverse=True):
            parsed = manifest.parent
            try:
                data = self.parse_manifest(parsed, digest)
                players = read(parsed / "players.json")
                if self.matches_parse_inputs(parsed, data, digest, reference, players):
                    return parsed
            except (OSError, ValueError, KeyError, AttributeError, TypeError):
                continue  # Keep incomplete or unprovable old runs in the archive.
        return None

    def ingest(self, path):
        path = Path(path)
        before = (path.stat().st_size, path.stat().st_mtime_ns)
        source_hash = sha256(path)
        receipt = self.root / "uploads" / f"{source_hash}.json"
        attempt = 1
        if receipt.exists():
            previous = read(receipt)
            if previous.get("status") != "failed" or previous.get("failure_kind") == "invalid_input":
                return previous
            attempt = previous.get("attempt", 1) + 1
            archive = self.root / "upload-failures" / source_hash / f"{attempt - 1}.json"
            if not archive.exists():
                atomic_json(archive, previous)
        upload = {"filename": path.name, "size": path.stat().st_size, "source_sha256": source_hash,
                  "imported_at": now(), "status": "checking", "attempt": attempt}
        try:
            demo, info = prepare_demo(path, self.data)
            if before != (path.stat().st_size, path.stat().st_mtime_ns):
                return {**upload, "status": "uploading"}
            digest = info["demo_sha256"]
            if not self.job_path(digest).exists():
                intent = self.intent(source_hash)
                job = {"id": digest, "filename": path.name, "imported_at": now(), "source_path": str(path.resolve()),
                       "demo_path": str(demo), "analysis_id": datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ"),
                       "analysis_mode": "analyze" if self.auto_analysis() and intent.get("mode") != "parse_only" else "parse_only",
                       "status": "queued", "players": [], "parsed": None}
                atomic_json(self.job_path(digest), job)
            upload.update(status="registered", match_id=digest, source_path=str(path.resolve()), demo_path=str(demo))
        except Exception as exc:
            if path.exists() and before != (path.stat().st_size, path.stat().st_mtime_ns):
                return {**upload, "status": "uploading"}
            if isinstance(exc, (BadZipFile, ZlibError)):
                upload.update(status="failed", failure_kind="invalid_input",
                              error="ZIP 压缩包不完整或已损坏，请重新下载或导出，也可以直接上传原始 .dem。")
            elif isinstance(exc, (ValidationError, NotImplementedError)) and not isinstance(exc, ExtractionConflict):
                upload.update(status="failed", failure_kind="invalid_input",
                              error="文件格式、ZIP 完整性或 Demo 文件头检查失败；请检查上传文件")
            else:
                upload.update(status="failed", failure_kind="local_error", retryable=True,
                              error="本机暂时无法完成入库，保留原件等待重试")
        atomic_json(receipt, upload)
        return upload

    def scan(self):
        for path in sorted((self.data / "demos").iterdir()):
            if path.is_symlink() or not path.is_file() or path.suffix.lower() not in (".zip", ".dem"):
                continue
            signature = (path.stat().st_size, path.stat().st_mtime_ns)
            previous = self.observed.get(path)
            if previous is None or previous[0] != signature:
                self.observed[path] = (signature, time.monotonic(), False)
                continue
            if previous[2] or time.monotonic() - previous[1] < self.quiet_seconds:
                continue
            try:
                result = self.ingest(path)
            except OSError:
                self.last_error = "部分上传暂时无法读取或登记，保留原件等待重试"
                self.observed[path] = (signature, time.monotonic(), False)
                continue
            if result.get("retryable"):
                self.observed[path] = (signature, time.monotonic(), False)
            elif result["status"] != "uploading":
                self.observed[path] = (signature, previous[1], True)

    def process(self, job, stop=None, *, prepare_only=False, should_yield=None, report_pool=None):
        """Run one job, but never twice at the same time.

        Queued jobs are reloaded under the same lock used by administrative writes;
        the file lock keeps that from paying for the same reports twice.
        """
        handle = self.job_lock(job["id"])
        if handle is None:
            return
        try:
            path = self.job_path(job["id"])
            if path.exists():
                current = self.load_job(path, quarantine=True)
                if current is None:
                    return
                job.clear()
                job.update(current)
            if prepare_only:
                if self.needs_preparation(job):
                    self.process_job(job, stop, prepare_only=True)
            elif should_yield is None:
                if report_pool is None:
                    self.process_job(job, stop)
                elif job["status"] in self.FOREGROUND and not self.needs_preparation(job):
                    self.process_job(job, stop, report_pool=report_pool)
            elif job.get("cross_analysis_pending") and job["status"] not in self.FOREGROUND:
                previous = job.get("cross_analysis")
                if self.generate_cross_reports(job, stop=stop, should_yield=should_yield, report_pool=report_pool):
                    job.pop("cross_analysis_pending", None)
                    atomic_json(path, job)
                elif job.get("cross_analysis") != previous:
                    atomic_json(path, job)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
            # A settled record can also refer to an unreadable persisted input or ledger.
            # Preserve the evidence and let other matches finish before any recovery.
            self.recovery_failures.add(job["id"])
            self.mark_quarantine(self.job_path(job["id"]), exc, "processing")
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
            handle.close()

    def process_job(self, job, stop=None, *, prepare_only=False, report_pool=None):
        path = self.job_path(job["id"])
        if not job.get("parsed") or (job.get("source_path") and not job.get("match") and not job["players"]):
            if job.get("parsed"):
                job["previous_parse_candidate"], job["parsed"] = job["parsed"], None
            job["status"] = "parsing"
            atomic_json(path, job)
            try:
                if sha256(job["demo_path"]) != job["id"]:
                    raise ValueError("Demo 在入队后发生变化")
                source = Path(job["source_path"])
                reference_path = self.data / "reference" / (source.stem + ".csv")
                reference = reference_path if reference_path.is_file() else None
                candidate = self.cached(job["id"], reference)
                if candidate is None:
                    seed = self.data / "reference" / "steamid.csv"
                    result = run(job["demo_path"],
                                 seed_csv=seed if seed.is_file() else None,
                                 reference_csv=reference, data_dir=self.data)
                    candidate = Path(result["output"])
                manifest = self.parse_manifest(candidate, job["id"])
                base = read(candidate / "players.json")
                match = read(candidate / "match.json")
                if (not isinstance(base, list) or not base or
                        any(not {"steamid", "name", "status"} <= p.keys() for p in base)
                        or not {"map_name", "round_count", "teams"} <= match.keys()
                        or not self.matches_parse_inputs(candidate, manifest, job["id"],
                                                         reference_path if reference_path.is_file() else None, base)
                        or sha256(job["demo_path"]) != job["id"]):
                    raise ValidationError("Demo 或解析结果在处理时发生变化")
                job["parsed"] = str(candidate)
            except ValidationError as exc:
                job.update(status="failed", error=f"Demo 数据校验失败：{str(exc)[:300]}（未调用 AI）",
                           parse_failure=failure_diagnostics(exc, "pipeline"))
                atomic_json(path, job)
                return
            except Exception:
                job.update(status="failed", error="Demo 解析或关键数据校验失败，未调用 AI；请查看本地解析记录")
                atomic_json(path, job)
                return
        else:
            parsed = Path(job["parsed"])
            try:
                manifest = self.selected_manifest(parsed, job["id"])
                base = read(parsed / "players.json")
                scoreboard_index(base, job["players"])
            except OSError:
                job.update(status="blocked", error="本场解析清单或选手数据无法读取")
                atomic_json(path, job)
                return
            except ValueError as exc:
                job.update(status="blocked", error=str(exc))
                atomic_json(path, job)
                return
            match = read(parsed / "match.json")
        parsed = Path(job["parsed"])
        job.pop("parse_failure", None)
        if manifest.get("compatibility"):
            job["parse_compatibility"] = manifest["compatibility"]
        if not job["players"]:
            # 同队成员全部提取，但只有分析名单内的玩家进入 AI 队列；名单外队友标 teammate。
            job["players"] = [{"steamid": p["steamid"], "name": p["name"],
                               "status": ("queued" if p["status"] == "present" and p.get("tracked", True)
                                          else "teammate" if p["status"] == "present" else "absent")} for p in base]
        job["match"] = {k: match[k] for k in ("map_name", "round_count", "teams")}
        if manifest["validation_status"] == "differences":
            job.update(status="blocked", error="关键基础统计存在未解释差异，已停止 AI 分析")
            self.freeze_conclusions(job)
            atomic_json(path, job)
            return
        if job.get("analysis_mode") == "parse_only":
            # 按入库时记录的模式保留本地统计，不进入付费分析。
            for player in job["players"]:
                if player["status"] == "queued":
                    player["status"] = "awaiting_analysis"
            job.update(status="parsed_only")
            job.pop("error", None)
            self.freeze_conclusions(job)
            atomic_json(path, job)
            return
        if prepare_only:
            job["status"] = "queued"
            job.pop("error", None)
            atomic_json(path, job)
            return
        platform = settings(self.project)
        if platform['enabled'] and not job.get('platform_scores'):
            if not platform['token'] or not platform['steamid']:
                job.update(status='awaiting_platform', error='等待本地完美平台登录授权')
                atomic_json(path, job)
                return
            try:
                platform_scores = fetch_scores(platform, job['filename'], base, match)
            except PlatformError as exc:
                job.update(status='platform_failed', error=str(exc))
                atomic_json(path, job)
                return
            except Exception:
                job.update(status='platform_failed', error='完美评分处理失败，未调用 AI')
                atomic_json(path, job)
                return
            saved = self.data / 'platform' / job['id'] / (job['analysis_id'] + '.json')
            atomic_json(saved, {'match_id': job['id'], 'fetched_at': now(), 'scores': platform_scores})
            job['platform_scores'] = str(saved)
            job.pop('error', None)
            atomic_json(path, job)
        config = self.analysis_configuration()
        try:
            self.check_analysis(config)
        except AnalysisPaused as exc:
            job.update(status="queued", error=str(exc))
            atomic_json(path, job)
            return
        except Exception:
            job["status"] = "awaiting_configuration"
            job["error"] = "分析方式未就绪，请检查配置与登录；未发送模型请求"
            self.last_error = job["error"]
            atomic_json(path, job)
            return
        job.pop("error", None)
        pending = [player for player in job["players"] if player["status"] == "queued"]
        self.analyze(job, path, parsed, config, platform, stop, report_pool=report_pool)
        # 名单外队友和未参赛的人不算进度：2/2 完成时不能报成"部分失败"。
        states = [p["status"] for p in job["players"] if p["status"] not in ("absent", "teammate")]
        job["status"] = ("queued" if "queued" in states else "complete" if all(s == "complete" for s in states)
                         else "partial_failure" if "complete" in states else "failed")
        self.freeze_conclusions(job, schedule_cross=not pending or any(not p.get("retry_blocked") for p in pending))
        if job["status"] == "queued" and read(path) != job:
            atomic_json(path, job)

    def with_identities(self, row, aliases=None):
        """给一行的玩家标上合并后的身份，保证「蛆」的历史按同一个人的账号聚合。"""
        aliases = aliases if aliases is not None else identities.load(self.data)
        for player in row["players"]:
            player["canonical_steamid"] = identities.canonical(aliases, player["steamid"])
        return row

    def slump_history(self, exclude=None):
        """按当前已有的比赛构建「蛆」判定需要的行；exclude 排除本场。"""
        aliases = identities.load(self.data)
        jobs = (job for job in self.jobs() if job["id"] != exclude and self.statistics_eligible(job))
        return [self.with_identities(row, aliases) for row in self.public_jobs(jobs, include_reports=False)]

    def freeze_slump(self, job):
        """上传/解析完成时算一次「蛆」并写进比赛记录：之后再新增比赛也不改写这一场的结论。"""
        if job.get("slump_computed_at") or not self.statistics_eligible(job):
            return job.get("slump")
        target = self.with_identities(self.scored_job(job, include_reports=False))
        verdict = slump_map([*self.slump_history(exclude=job["id"]), target]).get(job["id"])
        job["slump"] = verdict
        job["slump_rule_version"] = SLUMP_VERSION
        job["slump_computed_at"] = now()
        atomic_json(self.job_path(job["id"]), job)
        return verdict

    def freeze_conclusions(self, job, *, schedule_cross=True):
        """Persist follow-up work and freeze the local conclusions before releasing the match."""
        if job.get("status") in ("blocked", "queued", "parsing", "analyzing"):
            return
        if schedule_cross and job.get("analysis_mode") != "parse_only":
            job["cross_analysis_pending"] = True
        with self.conclusions_lock:
            atomic_json(self.job_path(job["id"]), job)
            self.freeze_slump(job)
            self.freeze_blocks(job)

    def freeze_blocks(self, job):
        """补齐刚刚打满 10 场的十局块；已冻结的块不重写。失败只记录，不影响报告。"""
        if not job.get("parsed"):
            return
        aliases = identities.load(self.data)
        targets = {identities.canonical(aliases, player["steamid"]) for player in job.get("players", [])
                   if player["status"] not in ("absent", "teammate")}
        if not targets:
            return
        try:
            blocks.freeze_for_identities(self, targets)
        except Exception:
            self.last_error = "十局块冻结失败，页面仍按当前数据实时计算；详情见本地日志"

    def generate_cross_reports(self, job, stop=None, *, should_yield=None, report_pool=None):
        """某身份刚打满第 10 场时自动生成一次跨场汇总；不开放手动生成。

        同一窗口最多三次自动请求，结果未知不重发；分析配置未就绪或服务正在停止时跳过。
        """
        if not job.get("parsed") or (stop and stop.is_set()):
            return False
        try:
            config = self.analysis_configuration()
            self.check_analysis(config)
        except Exception:
            job["cross_analysis"] = {"status": "waiting", "reason": "configuration_or_cooldown"}
            return False
        aliases = identities.load(self.data)
        targets = {identities.canonical(aliases, player["steamid"]) for player in job.get("players", [])
                   if player["status"] not in ("absent", "teammate")}
        deferred = threading.Event()

        def interrupted():
            if deferred.is_set() or (stop and stop.is_set()):
                return True
            if should_yield and should_yield():
                deferred.set()  # Foreground may finish before the other cross reports settle.
                return True
            return False

        def generate(identity):
            if interrupted():
                return {"status": "waiting", "reason": "interrupted"}
            try:
                generated = self.generate_cross_report(identity, config, stop=stop, should_yield=interrupted,
                                                       trigger_match_id=job["id"])
                for window in generated or ():
                    result = read(crossmatch.result_path(self.data, identity, window))
                    if result["status"] == "failed":
                        return {"status": "terminal", "window": window,
                                "reason": result.get("error_code") or "report_failed"}
            except MissingWindowEvidence:
                return {"status": "waiting", "reason": "missing_features"}
            except AnalysisPaused:
                return {"status": "waiting", "reason": "paused"}
            except IncompatibleReportProvider:
                return {"status": "terminal", "reason": "incompatible_provider"}
            except Exception:
                self.last_error = "跨场汇总生成失败，单场报告与页面不受影响；已保存的输入与次数不会重发"
                return {"status": "waiting", "reason": "processing_error"}
            return {"status": "complete"}

        if report_pool is None:
            results = {identity: generate(identity) for identity in sorted(targets)}
        else:
            futures = {identity: report_pool.submit(generate, identity) for identity in sorted(targets)}
            results = {identity: future.result() for identity, future in futures.items()}
        states = {result["status"] for result in results.values()}
        waiting = interrupted() or "waiting" in states
        job["cross_analysis"] = {"status": "waiting" if waiting else "terminal" if "terminal" in states else "complete",
                                 "identities": results}
        return not waiting

    def generate_cross_report(self, identity, config, *, window_revision=None, only_match_ids=None, stop=None,
                              should_yield=None, trigger_match_id=None):
        """Generate eligible complete windows. Automatic work is scoped to the triggering match."""
        pairs = blocks.collect_pairs(self, identity, include_features=False)
        missing, waiting = set(), set()
        complete = list(blocks.ready_blocks(pairs, trigger_match_id=trigger_match_id, only_match_ids=only_match_ids,
                                            missing_features=missing if trigger_match_id else None,
                                            waiting_members=waiting if trigger_match_id else None))
        names = self.identity_names() if complete else {}
        generated = []
        # 每个身份只扫描一次历史；不按十局块重复读取所有已保存报告。
        completed_windows = set()
        if (complete or missing or waiting) and window_revision is None:
            for path in (self.data / "reports" / identity / "cross").glob("*/result.json"):
                saved = read(path)
                if saved.get("status") == "complete":
                    completed_windows.add(tuple(saved.get("match_ids") or []))
        if waiting - completed_windows:
            raise AnalysisPaused("等待十局窗口内的比赛处理完成")
        if missing - completed_windows:
            raise MissingWindowEvidence("完整十局缺少参赛选手特征")
        for block, member_pairs in complete:
            if stop and stop.is_set():
                break
            frozen = crossmatch.freeze_snapshot(self, identity, block, member_pairs)
            # 已完成窗口保持冻结；提示词升级不得在下一场完成时自动重新收费。
            if tuple(frozen["match_ids"]) in completed_windows:
                continue
            window = crossmatch.window_id(identity, frozen["match_ids"],
                                          prompt_version=window_revision or crossmatch.WINDOW_VERSION)
            destination = crossmatch.result_path(self.data, identity, window)
            if destination.exists() and read(destination).get("status") == "complete":
                continue
            handle = self.job_lock("cross-" + window)
            if handle is None:
                raise AnalysisPaused("十局窗口正在处理，稍后复核已有记录")
            try:
                if should_yield and should_yield():
                    break
                selected = report_configuration(self.project, config, destination) if config.get("provider") else config
                member_rows = crossmatch.rows_of(member_pairs)
                payload = crossmatch.build_input(member_rows, frozen, names=names, data=self.data)
                crossmatch.attach_coordination(payload, crossmatch.summarize_coordination(self, member_rows, identity, names))
                metadata = {"schema_version": 1, "steamid": identity, "window": window,
                            "match_ids": frozen["match_ids"], "model_requested": selected["model"],
                            "block_index": payload["window"].get("block_index"),
                            # 页面要把 evidence 里的第 N 场映射回具体比赛与账号
                            "matches": [{"order": row["order"], "match_id": row["match_id"], "map": row["map"],
                                         "outcome": row["outcome"]} for row in payload["matches"]]}
                if selected.get("provider"):
                    self.check_analysis(selected)
                if should_yield and should_yield():
                    break
                result = crossmatch.run_report(destination, payload, metadata, {**selected, "report_kind": "crossmatch"},
                                               call_openai if selected.get("provider") == "openai" else call_codex if selected.get("provider") == "codex" else crossmatch.call_deepseek,
                                               atomic_json, stop)
                if result.get("status") == "queued":
                    raise AnalysisPaused(result.get("error") or "跨场分析等待后续执行")
                generated.append(window)
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)
                handle.close()
        return generated

    def identity_names(self):
        """身份 → 展示名：跨场汇总里要用队友的名字说人话。"""
        aliases = identities.load(self.data)
        names = {}
        for job in self.jobs():
            for player in job["players"]:
                if player.get("name"):
                    names.setdefault(identities.canonical(aliases, player["steamid"]), player["name"])
        return {**names, **identities.display_names(self.data)}

    def analyze(self, job, path, parsed, config, platform, stop=None, *, report_pool=None):
        """Submit each queued player while retaining the match lock through settlement."""
        pending = [p for p in job["players"] if p["status"] == "queued"]
        if not pending or (stop and stop.is_set()):
            return
        # Every writer goes through this lock so the shared job state keeps all player updates.
        lock = threading.Lock()
        executor = nullcontext(report_pool) if report_pool is not None else ThreadPoolExecutor(
            max_workers=min(self.concurrency, len(pending)), thread_name_prefix="report")
        with executor as pool:
            futures = [pool.submit(self.analyze_player, job, path, parsed, config, platform, player, lock, stop)
                       for player in pending]
            wait(futures)
            for future in futures:
                future.result()

    def player_report_input(self, job, parsed, sid, *, include_platform_rating):
        account_names = identities.account_display_names(self.data, (p["steamid"] for p in job["players"]))
        recovered = recovered_players(load_recovery(self.data), job['id'], parsed).get(sid)
        payload = evidence_input(parsed, sid, display_names=account_names, recovered_player=recovered,
                                 include_platform_rating=include_platform_rating)
        if include_platform_rating and job.get('platform_scores'):
            score = read(job['platform_scores'])['scores'][sid]
            payload['base']['rating_pro'] = score
            payload['evidence']['rating_pro'] = {**score, 'unit': 'value', 'scope': '本场平台评分'}
            if 'rating_pro' not in payload['allowed_evidence_ids']:
                payload['allowed_evidence_ids'] = sorted([*payload['allowed_evidence_ids'], 'rating_pro'])
        return payload

    def analyze_player(self, job, path, parsed, config, platform, player, lock, stop=None):
        sid = player["steamid"]
        destination = self.report_path(job, sid)
        with lock:
            if destination.exists() and read(destination)["status"] == "complete":
                player["status"] = "complete"
                atomic_json(path, job)
                return
        try:
            payload = self.player_report_input(job, parsed, sid, include_platform_rating=platform['enabled'])
        except Exception:
            with lock:
                player.update(status="failed", error="个人分析输入不完整，未调用 AI", completed_at=now())
                if not destination.exists() and not attempt_paths(destination):
                    atomic_json(destination, {"status": "failed", "steamid": sid, "name": player["name"],
                                             "match_id": job["id"], "error": player["error"], "completed_at": now(),
                                             "request_state": "not_sent", "attempt_count": 0, "unknown_cost_requests": 0})
                atomic_json(path, job)
            return
        try:
            config = report_configuration(self.project, config, destination)
            self.check_analysis(config)
        except IncompatibleReportProvider as exc:
            with lock:
                player.update(status="failed", error=str(exc), retry_blocked="incompatible_provider")
                atomic_json(path, job)
            return
        except Exception as exc:
            error = str(exc) if isinstance(exc, AnalysisPaused) else "此报告原分析方式未就绪，等待配置与登录"
            with lock:
                if player.get("status") != "queued" or player.get("error") != error:
                    player.update(status="queued", error=error)
                    atomic_json(path, job)
            return

        def on_request():
            with lock:
                job["status"] = "analyzing"
                player.update(status="analyzing", started_at=now())
                atomic_json(path, job)
        metadata = {"schema_version": 1, "steamid": sid, "name": payload["target_name"], "match_id": job["id"],
                    "model_requested": config["model"], "parsed_run": parsed.name}
        caller = self.caller or (call_openai if config["provider"] == "openai" else call_codex if config["provider"] == "codex" else call_deepseek)
        response = run_report(destination, payload, metadata, config, caller, atomic_json, stop, on_request=on_request)
        with lock:
            player.update(status=response["status"], attempt_count=response.get("attempt_count", 0))
            player.pop("error", None)
            if response["status"] != "queued":
                player["completed_at"] = now()
            if response.get("error"):
                player["error"] = response["error"] + ("（已重试一次）" if response.get("attempt_count") == 2 else "")
            atomic_json(path, job)

    FOREGROUND = frozenset(("queued", "awaiting_configuration", "awaiting_platform"))

    def jobs(self, *, quarantine=False):
        for path in sorted((self.root / "matches").glob("*.json")):
            job = self.load_job(path, quarantine=quarantine)
            if job is not None:
                yield job

    def statistics_eligible(self, job, *, strict=False):
        if not job.get("parsed") or job.get("status") == "blocked":
            return False
        try:
            manifest = self.selected_manifest(Path(job["parsed"]), job["id"])
            return manifest["validation_status"] == "no_unexplained_differences"
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            if strict:
                raise
            return False

    @staticmethod
    def needs_preparation(job):
        return job["status"] == "queued" and (not job.get("parsed") or "match" not in job)

    def prepare_jobs(self, stop=None):
        if stop and stop.is_set():
            return
        # Do not register a watched file before the team can be identified.
        if (self.data / 'reference' / 'steamid.csv').exists() or (self.data / 'roster.json').exists():
            self.scan()
        for job in self.jobs(quarantine=True):
            if stop and stop.is_set():
                return
            if self.needs_preparation(job):
                self.process(job, stop, prepare_only=True)

    def tick(self, stop=None, *, prepare=True):
        if prepare:
            self.prepare_jobs(stop)
        processed, cross_checked = set(), set()
        foreground = set()
        cross = None

        def foreground_arrived(jobs=None):
            return bool(foreground) or any(job["id"] not in processed and
                                           job["status"] in (*self.FOREGROUND, "parsing")
                                           for job in (self.jobs() if jobs is None else jobs))

        # Coordinators hold match locks. One distinct pool runs reports across all matches.
        with (ThreadPoolExecutor(max_workers=self.concurrency, thread_name_prefix="report") as reports,
              ThreadPoolExecutor(max_workers=self.concurrency, thread_name_prefix="match") as matches):
            while not (stop and stop.is_set()):
                jobs = list(self.jobs(quarantine=True))
                available = self.concurrency - len(foreground) - (cross is not None)
                for job in jobs:
                    if not available or (stop and stop.is_set()):
                        break
                    key = job["id"]
                    if (key in processed or job["status"] not in self.FOREGROUND
                            or self.needs_preparation(job)):
                        continue
                    foreground.add(matches.submit(self.process, job, stop, report_pool=reports))
                    processed.add(key)
                    available -= 1

                if cross is None and not (stop and stop.is_set()) and not foreground_arrived(jobs):
                    for job in jobs:
                        if (job["id"] in cross_checked or job["status"] in (*self.FOREGROUND, "parsing", "analyzing")
                                or not job.get("cross_analysis_pending")):
                            continue
                        cross_checked.add(job["id"])
                        cross = matches.submit(self.process, job, stop, should_yield=foreground_arrived, report_pool=reports)
                        break

                active = foreground | ({cross} if cross is not None else set())
                if not active:
                    return
                finished, _ = wait(active, timeout=1, return_when=FIRST_COMPLETED)
                foreground.difference_update(finished)
                if cross in finished:
                    cross = None
                for future in finished:
                    future.result()

    def retry_marker(self, job, sid):
        return self.report_path(job, sid).parent / MANUAL_RETRY_FILE

    def grant_retry(self, key, sid=None):
        """页面上点「再次尝试」：把没成功的那一份重新排进队列，具体执行交给 worker。

        只手动点名的那一份多一次机会：次数写进这份报告的目录，`run_report` 用它
        把三次上限往后挪一次；不点就不加，也不影响其它报告和自动重试。
        """
        handle = self.job_lock(key)
        if handle is None:
            raise RetryUnavailable("这场比赛正在处理中，等它跑完再试")
        try:
            path = self.job_path(key)
            if not path.exists():
                raise KeyError(key)
            job = self.load_job(path)
            if job is None:
                raise KeyError(key)
            if sid is None:
                # 整场级别只有解析没成功时才有意义：解析完成后的重试要按人来点。
                if job.get("parsed"):
                    if job.get("status") != "failed" or job.get("match") or job.get("players"):
                        raise RetryUnavailable("这场比赛已经解析完成，请在具体选手下面重试")
                    # Older workers published this pointer before populating the job.
                    job["rejected_parsed"], job["parsed"] = job["parsed"], None
                job["status"] = "queued"
                job["analysis_mode"] = "parse_only"
                job.pop("error", None)
                atomic_json(path, job)
                return {"status": "queued", "match_id": key}
            player = next((p for p in job.get("players") or [] if p["steamid"] == sid), None)
            if player is None:
                raise KeyError(sid)
            if player["status"] == "complete":
                raise RetryUnavailable("这份报告已经生成成功，不需要重试")
            if player["status"] != "failed":
                raise RetryUnavailable("这份报告正在生成中，等它跑完再试")
            try:
                report_configuration(self.project, self.analysis_configuration(), self.report_path(job, sid))
            except IncompatibleReportProvider as exc:
                raise RetryUnavailable(str(exc)) from exc
            except (OSError, ValueError):
                pass  # A recoverable configuration issue can wait for the normal worker checks.
            marker = self.retry_marker(job, sid)
            granted = (int(read(marker).get("count") or 0) if marker.exists() else 0) + 1
            atomic_json(marker, {"count": granted, "steamid": sid, "match_id": key, "requested_at": now()})
            player.update(status="queued", manual_retries=granted)
            player.pop("error", None)
            player.pop("completed_at", None)
            player.pop("retry_blocked", None)
            job["status"] = "queued"
            job.pop("error", None)
            atomic_json(path, job)
            return {"status": "queued", "match_id": key, "steamid": sid, "manual_retries": granted}
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
            handle.close()

    def analysis_cycle(self, stop):
        self.last_error = None
        try:
            self.tick(stop, prepare=False)
            if not stop.is_set():
                config = ai_settings(self.project)
                if config.get('COACH_STEAM_ASSETS', '1') == '1':
                    refresh_one_cosmetics(self, stop, api_key=(config.get('COACH_STEAM_WEB_API_KEY') or '').strip())
        except Exception:
            self.last_error = "后台任务出现异常，请查看任务状态；未自动重发 AI 请求"

    def loop(self, stop):
        # One parser and one report scheduler share the existing per-match locks.
        # Shutdown joins the scheduler before the caller releases worker.lock.
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="analysis") as executor:
            analysis = None
            while not stop.is_set():
                error = None
                try:
                    self.prepare_jobs(stop)
                except Exception:
                    error = "上传扫描或解析任务出现异常，请查看任务状态"
                atomic_json(self.root / "worker-heartbeat.json", {"at": now(), "error": error or self.last_error})
                if not stop.is_set() and (analysis is None or analysis.done()):
                    analysis = executor.submit(self.analysis_cycle, stop)
                stop.wait(3)

    def scored_job(self, job, *, include_reports=True, timing=None, recovery=None):
        """Project the selected scores for the website and new personal baselines."""
        if recovery is None:
            recovery = load_recovery(self.data)
        raw = self.public_job(job, timing=timing, include_reports=include_reports)
        return use_rating(raw, recovered_players(recovery, job['id'], job.get('parsed')))

    def public_jobs(self, jobs, *, include_reports=True):
        times = read_match_times(self.data)
        recovery = load_recovery(self.data)
        for job in jobs:
            yield self.scored_job(job, timing=match_time_from_records(job, times), include_reports=include_reports,
                                  recovery=recovery)

    def public_job(self, job, *, timing=None, include_reports=True):
        result = {k: job[k] for k in ("id", "filename", "imported_at", "status", "players", "match", "error",
                                      "analysis_mode", "slump", "slump_computed_at", "slump_rule_version") if k in job}
        result.update(match_time(self.data, job) if timing is None else timing)
        result["statistics_eligible"] = False
        result["cost_estimate"] = {"off_peak": 0, "peak": 0, "unknown_requests": 0}
        parsed_run = None
        result["players"] = [p.copy() for p in job["players"]]
        if job.get("parsed"):
            parsed = Path(job["parsed"])
            try:
                manifest = self.selected_manifest(parsed, job["id"])
                result["statistics_eligible"] = (job.get("status") != "blocked"
                                                 and manifest["validation_status"] == "no_unexplained_differences")
                base = read(parsed / "players.json")
                stats_by_id = scoreboard_index(base, job["players"])
            except (OSError, ValueError):
                # 投影不修写历史。单场统计缺失不能阻断其他比赛，也不能计入全队汇总。
                result.update(status="blocked", statistics_eligible=False,
                              error="本场选手数据暂不可用，未计入统计。")
            else:
                parsed_run = parsed.name
                result["players"] = [{**p, "stats": stats_by_id.get(p["steamid"])} for p in job["players"]]
                # 五排判定只看分析名单里的账号：同队路人（tracked=False）不算人。
                result["roster_players"] = sum(1 for b in base if b.get("tracked", True) and b.get("status") == "present")
        if job.get('platform_scores'):
            try:
                platform_scores = read(job['platform_scores'])['scores']
                if not isinstance(platform_scores, dict):
                    raise ValueError("invalid platform scores")
            except (OSError, ValueError, KeyError, TypeError):
                platform_scores = {}
                result['platform_scores_status'] = 'unavailable'
            for p in result['players']:
                if p.get('stats') and p['steamid'] in platform_scores:
                    p['stats']['rating_pro'] = platform_scores[p['steamid']]
        result["mvp_steamids"] = match_mvp(job.get("match") or {}, result["players"]) if result["statistics_eligible"] else []
        if not include_reports:
            return result
        for p in result["players"]:
            if not (p.get("analysis_id") or job.get("analysis_id")):
                continue
            saved = self.report_path(job, p["steamid"])
            if saved.exists():
                report = read(saved)
                p["summary"] = ((report.get("report") or {}).get("summary")
                                if parsed_run and report.get("parsed_run") == parsed_run else None)
                cost = report.get("cost_estimate")
                if cost:
                    for key in ("off_peak", "peak"):
                        result["cost_estimate"][key] += cost.get(key, 0)
                    if cost.get("currency") == "USD":
                        result["cost_estimate"]["usd_total"] = result["cost_estimate"].get("usd_total", 0) + cost.get("total", 0)
                if "unknown_cost_requests" in report:
                    result["cost_estimate"]["unknown_requests"] += report["unknown_cost_requests"]
                elif not cost and p["status"] == "failed":
                    result["cost_estimate"]["unknown_requests"] += 1
        return result
