"""Read-only LAN UI/API. The worker alone can trigger model requests."""

from contextlib import asynccontextmanager
import asyncio
import base64
from datetime import datetime, timezone
import hashlib
import ipaddress
import os
from pathlib import Path
import re
import secrets
from string import Template
import threading
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response, HTMLResponse
import html
import json
from .cross_catalog import catalog as cross_catalog, member_window_id
from .analysis_review import READABLE_CROSS_INPUTS
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware
from starlette.concurrency import run_in_threadpool
from .read_cache import DataRevision

from .coach import admin_token
from .ai_runtime import public_status
from .analysis_backpressure import active_pause
from . import blocks as block_stats, crossmatch
from .cosmetics import MEDIA_TYPES, public_assets
from .roles import career_roles, assign_roster_roles
from .recovered_metrics import (load_recovery, recovered_players, use_feature_policy, use_features,
                                verified_smokes)
from .scores import apply_sniper_role_tones
from .features import parse_document_matches, stored_feature_rows
from .spatial_roles import SIDECAR
from .engagement_roles import SIDECAR as ENGAGEMENT_SIDECAR
from .heatmap import MAP_DATA, SIDECAR as HEAT_SIDECAR
from .heatmap import available_radars, radar_crops
from .utility_traces import SIDECAR as UTILITY_SIDECAR
from .utility_traces import light_entries, utility_index
from . import identities, inbox, team
from .inputs import ValidationError, append_roster, steamid, read_roster
from .heatmap import player_heat
from .scores import player_totals, player_weapons, team_totals, tracked_outcome, trend_series
from .service import RetryUnavailable, Service, atomic_json, read
from .presentation import avatar_url, sort_matches


def utility_sidecar(job, *, include_tracks=False, recovery=None):
    """Read the selected run's utility evidence for participants allowed on the map."""
    run = Path(job["parsed"])
    try:
        with (run / UTILITY_SIDECAR).open('rb') as stream:
            stamp = os.fstat(stream.fileno())
            raw = stream.read()
            sidecar = json.loads(raw)
    except (OSError, ValueError):
        return None
    if (not isinstance(sidecar, dict) or sidecar.get("source_demo_sha256") != job["id"]
            or sidecar.get("parsed_run") != run.name or not isinstance(sidecar.get("players"), dict)):
        return None
    saved = (recovery or {}).get(job['id']) or {}
    patch = saved.get('map_utility') if saved.get('run') == run.name else None
    if not isinstance(patch, dict) or patch.get('sha256') != hashlib.sha256(raw).hexdigest():
        patch = {}
    names = {p["steamid"]: p.get("name") for p in job["players"] if p["status"] not in ("teammate", "absent")}
    players = {}
    for sid in names:
        entries = patch.get('players', sidecar['players']).get(sid)
        if isinstance(entries, list):
            same_thrower = [entry for entry in entries if isinstance(entry, dict) and entry.get("thrower", sid) == sid]
            if patch.get('decisions'):
                same_thrower = list(verified_smokes(same_thrower, patch['decisions']))
            if same_thrower:
                players[sid] = same_thrower if include_tracks else light_entries(
                    same_thrower, thrower=sid, policy_version=patch.get('version') or (sidecar.get("policy") or {}).get("version"))
    revision = hashlib.sha256(json.dumps(patch, sort_keys=True).encode()).digest() if patch else None
    stamp = (run.name, stamp.st_ino, stamp.st_size, stamp.st_mtime_ns, tuple(sorted(names.items())), revision)
    return {"map_name": sidecar.get("map_name"), "players": players, "names": names,
            "revision": hashlib.sha256(repr(stamp).encode()).hexdigest()[:24]}


def map_utility_index(matches, radar_maps, crops):
    """Include team map availability in the personal index without sending team entries."""
    rows, squads, versions = [], set(), {}
    for match_id, sidecar, account in matches:
        if not sidecar or not sidecar["players"] or sidecar.get("map_name") not in MAP_DATA:
            continue
        map_name = sidecar["map_name"]
        squads.add(map_name)
        versions[match_id] = sidecar["revision"]
        points = []
        for sid, entries in sidecar["players"].items():
            if account is None:
                points.extend({**entry, "n": sidecar["names"][sid]} for entry in entries)
            elif sid == account:
                points.extend(entries)
        if points:
            rows.append((match_id, map_name, points))
    return {**utility_index(rows, radar_maps, crops), "squad_maps": sorted(squads), "match_revisions": versions}


class SelectiveGZipMiddleware(GZipMiddleware):
    """Compress text/JSON, but never touch already-compressed media (keeps range requests working)."""

    SKIP_PREFIXES = ('/cosmetics/', '/avatars/', '/static/maps/', '/static/fonts/', '/static/weapons/')

    async def __call__(self, scope, receive, send):
        if scope.get('type') == 'http' and scope.get('path', '').startswith(self.SKIP_PREFIXES):
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


def create_app(project=None, data_dir=None, worker=True, service=None):
    service = service or Service(project or Path.cwd(), data_dir)
    revision = DataRevision(service.data)
    local_uploads = inbox.LocalUploads(service.project, service.data)
    static = Path(__file__).parent / "static"
    # 上传页要直接对云中转发起分片上传，CSP 只放行这一个来源（其余仍限本站）。
    inbox_url = inbox.settings(service.project)["url"]
    parsed_inbox = urlparse(inbox_url)
    upload_origin = f"{parsed_inbox.scheme}://{parsed_inbox.netloc}" if parsed_inbox.netloc else ""
    content_security_policy = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                               f"connect-src 'self'{' ' + upload_origin if upload_origin else ''}; "
                               "frame-ancestors 'none'")

    @asynccontextmanager
    async def lifespan(app):
        stop = threading.Event()
        thread = None
        if worker:
            service.acquire()
            thread = threading.Thread(target=service.loop, args=(stop,), daemon=True)
            thread.start()
        try:
            yield
        finally:
            stop.set()
            if thread:
                thread.join()
                service.release()
            revision.close()

    app = FastAPI(title="CS2 Coach", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.service = service

    @app.middleware("http")
    async def headers(request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = content_security_policy
        # API 响应允许缓存后复验（no-cache + ETag → 未变化时返回 304），静态资源同样是复验式缓存。
        if request.url.path.startswith(("/api/upload", "/api/team/")):
            response.headers["Cache-Control"] = "no-store"
        else:
            response.headers.setdefault("Cache-Control", "no-cache")
        return response

    response_cache = {}

    @app.middleware("http")
    async def etag(request, call_next):
        """聚合未变时复用结果，304 也不再读取全部解析文件与重算统计。"""
        cache_key = request.url.path if request.method == 'GET' and not request.url.query else None
        cacheable = cache_key is not None and (
            cache_key in ('/api/players', '/api/players/index', '/api/matches', '/api/summary')
            or re.fullmatch(r"/api/players/[0-9]{17}", cache_key) is not None
        )
        signature = await run_in_threadpool(revision.signature) if cacheable else None
        cached = response_cache.get(cache_key) if cacheable else None
        if cached and cached[0] == signature:
            _, body, cached_headers, tag = cached
            if request.headers.get('if-none-match') == tag:
                return Response(status_code=304, headers=cached_headers)
            return Response(content=body, headers=cached_headers)
        response = await call_next(request)
        if (request.method != "GET" or not request.url.path.startswith("/api/")
                or request.url.path.startswith(("/api/upload", "/api/team/")) or response.status_code != 200):
            return response
        body = b"".join([chunk async for chunk in response.body_iterator])
        tag = '"' + hashlib.md5(body).hexdigest() + '"'
        headers = {k: v for k, v in response.headers.items() if k.lower() not in ("content-length", "etag")}
        if cacheable and signature == await run_in_threadpool(revision.signature):
            if cache_key not in response_cache and len(response_cache) >= 32:
                response_cache.pop(next(iter(response_cache)))
            response_cache[cache_key] = (signature, body, {**headers, 'ETag': tag}, tag)
        if request.headers.get("if-none-match") == tag:
            return Response(status_code=304, headers={**headers, "ETag": tag})
        return Response(content=body, status_code=response.status_code, headers={**headers, "ETag": tag})

    app.add_middleware(SelectiveGZipMiddleware, minimum_size=1024)

    def visible_job(job):
        return job is not None and (job["status"] != "failed" or
                                    bool(job.get("parsed") and job.get("match") and job.get("players")))

    def job_or_404(key):
        if not re.fullmatch(r"[a-f0-9]{64}", key):
            raise HTTPException(404)
        path = service.job_path(key)
        job = service.load_job(path)
        if not visible_job(job):
            raise HTTPException(404)
        return job

    def require_admin(request):
        expected = admin_token(service.project)
        supplied = request.headers.get("x-coach-token", "")
        if not expected or not secrets.compare_digest(supplied.encode(), expected.encode()):
            raise HTTPException(401, detail="管理口令不正确")

    def local_address(address):
        return (address.is_private or address.is_loopback or address.is_link_local
                or (address.version == 4 and address in ipaddress.ip_network("100.64.0.0/10")))

    def lan_request(request):
        """局域网直传只对本机/内网来源开放：公网访问必须继续走云中转。"""
        host = (request.url.hostname or "").strip("[]%").lower()
        if not host:
            return False
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            return host.endswith(".local") or ("." not in host and ":" not in host)
        return local_address(address)

    def local_settings(request):
        if not request.client or not lan_request(request):
            return False
        try:
            return local_address(ipaddress.ip_address(request.client.host))
        except ValueError:
            return False

    @app.get("/api/team/settings")
    @app.put("/api/team/settings")
    async def team_settings(request: Request):
        require_admin(request)
        if not local_settings(request):
            raise HTTPException(403, detail="请在本机或局域网内设置战队")
        changes = None
        if request.method == "PUT":
            raw = bytearray()
            async for chunk in request.stream():
                if len(raw) + len(chunk) > team.MAX_REQUEST:
                    raise HTTPException(413, detail="设置内容过大，请缩小队标或精简名单")
                raw.extend(chunk)
            try:
                changes = json.loads(raw)
                if not isinstance(changes, dict):
                    raise ValueError
            except (ValueError, RecursionError):
                raise HTTPException(400, detail="请提交有效的战队设置") from None
        try:
            state = await run_in_threadpool(team.settings, service.data, changes)
        except team.Changed as exc:
            raise HTTPException(409, detail=str(exc)) from None
        except ValidationError as exc:
            raise HTTPException(400, detail=str(exc)) from None
        except (OSError, ValueError, KeyError, TypeError):
            raise HTTPException(409, detail="请检查本机战队、名单和身份文件的格式及读写权限") from None
        return {**state, "auto_analysis": service.auto_analysis(),
                "api_configured": public_status(service.analysis_configuration())['api_configured']}

    @app.get("/team-logo.png")
    def team_logo():
        logo = team.branding(service.data)['logo']
        if not logo:
            raise HTTPException(404)
        return Response(base64.b64decode(logo, validate=True), media_type="image/png")

    @app.get("/api/status")
    def status():
        config = service.analysis_configuration()
        pause = active_pause(config)
        try:
            heartbeat = read(service.root / "worker-heartbeat.json")
            age = heartbeat_age(heartbeat)
            state = "invalid" if age is None else "fresh" if age < 180 else "stale"
        except FileNotFoundError:
            heartbeat, age, state = {}, None, "missing"
        except (OSError, ValueError):
            heartbeat, age, state = {}, None, "invalid"
        return {**public_status(config),
                "analysis_pause": {"reason": pause["reason"], "retry_at": pause["until"], "message": pause["message"]} if pause else None,
                "worker_enabled": worker, "worker_status": state, "worker_heartbeat_age_seconds": age,
                "error": (pause["message"] if pause else None) or service.last_error or
                         (heartbeat.get("error") if isinstance(heartbeat, dict) else None),
                "uploads": []}  # 兼容旧客户端，上传记录由口令保护的 /api/uploads 返回。

    def match_jobs():
        return (job for job in service.jobs() if visible_job(job))

    def all_matches(jobs):
        # 「蛆」在每场比赛完成时算一次并写进比赛记录（service.freeze_slump），这里只读取。
        return apply_identities(sort_matches(list(service.public_jobs(jobs, include_reports=False))))

    def slim_match(match):
        """列表页只需要地图、比分、状态和玩家状态，完整统计留给单场接口。"""
        return {"id": match["id"], "status": match["status"], "filename": match.get("filename"),
                "started_at": match.get("started_at"), "match_date": match.get("match_date"),
                "imported_at": match.get("imported_at"), "match": match.get("match") or {},
                "analysis_mode": match.get("analysis_mode", "analyze"),
                "statistics_eligible": match["statistics_eligible"],
                "roster_players": match.get("roster_players"),
                "slump": match.get("slump"),
                "mvp_steamids": match.get("mvp_steamids") or [],
                "players": [{"steamid": p["steamid"], "name": p.get("name"), "status": p["status"],
                             "canonical_steamid": p.get("canonical_steamid"), "merged": p.get("merged")}
                            for p in match["players"]]}

    def slim_player_match(match, sid):
        """选手页的每场比赛卡：只带该玩家自己的 RWS 与 Rating。"""
        player = next((p for p in match["players"] if p["steamid"] == sid), None) or {}
        stats = player.get("stats") or {}
        slim = slim_match(match)
        slim["account_steamid"] = sid
        slim["players"] = [{"steamid": sid, "name": player.get("name"), "status": player.get("status"),
                            "stats": {"rws": stats.get("rws"), "local_rating": stats.get("local_rating"),
                                      "adr": stats.get("adr")}}]
        return slim

    def cross_report(identity, blocks):
        """选择仍属于当前完整十局块的最新一块报告，再取该块最近完成的版本。"""
        windows = {tuple(block["match_ids"]): block["index"] for block in blocks if block["complete"]}
        if not windows:
            return None
        root = service.data / "reports" / identity / "cross"
        if not root.exists():
            return None
        candidates = []
        for path in sorted(root.glob("*/result.json")):
            saved = read(path)
            index = windows.get(tuple(saved.get("match_ids") or []))
            if saved.get("status") != "complete" or index is None or not saved.get("report"):
                continue
            version = saved.get("input_version")
            rank = (index, version == crossmatch.INPUT_VERSION, version in READABLE_CROSS_INPUTS,
                    saved.get("completed_at") or "", path.parent.name)
            candidates.append((rank, saved))
        if not candidates:
            return None
        (index, current, readable, _, window), saved = max(candidates, key=lambda row: row[0])
        evidence = saved.get("evidence") or {}
        phases = crossmatch.phase_orders(evidence)
        report = saved["report"]
        sources = {key: [crossmatch.finding_evidence(item, evidence, phases) if isinstance(item, dict) else {}
                         for item in items]
                   for key, items in report.items() if isinstance(items, list) and key != "limitations"}
        return {"window": window, "match_ids": saved["match_ids"],
                "url": f'/reports/cross/{identity}/{member_window_id(saved["match_ids"])}' if readable else None,
                "data_notice": None if current else "此为旧版输入生成的历史汇总，请以当前比赛数据为准。",
                "matches": len(saved["match_ids"]), "match_index": saved.get("matches") or [], "block_index": index,
                "phase_orders": phases, "finding_evidence": sources, "report": report,
                "completed_at": saved.get("completed_at"), "prompt_version": saved.get("prompt_version"),
                "attempt_count": saved.get("attempt_count"), "cost_estimate": saved.get("cost_estimate"),
                "model_requested": saved.get("model_requested")}

    overview_lock = threading.Lock()
    overview = None

    def match_overview():
        """The homepage requests both projections in parallel. Read each job once per revision."""
        nonlocal overview
        with overview_lock:
            stamp = revision.signature()
            if overview is not None and overview[0] == stamp:
                return overview[1]
            matches = [slim_match(match) for match in all_matches(match_jobs())]
            result = matches, team_totals(match for match in matches if match["statistics_eligible"])
            if stamp == revision.signature():
                overview = stamp, result
            return result

    @app.get("/api/matches")
    def matches():
        return match_overview()[0]

    def apply_identities(all_matches):
        """Map every player onto the identity that represents them; raw SteamIDs stay in the data."""
        aliases = identities.load(service.data)
        names = identities.names_by_identity(all_matches, aliases)
        fixed_names = identities.display_names(service.data)
        for match in all_matches:
            for player in match["players"]:
                identity = identities.canonical(aliases, player["steamid"])
                player["canonical_steamid"] = identity
                if identity in fixed_names:
                    player["name"] = fixed_names[identity]
                elif identity != player["steamid"]:
                    player["name"] = names.get(identity, player["name"])
                if identity != player["steamid"]:
                    player["merged"] = True
        return all_matches

    @app.get("/api/summary")
    def summary():
        return match_overview()[1]

    @app.get("/api/matches/{key}")
    def match(key: str):
        return apply_identities([service.scored_job(job_or_404(key))])[0]

    @app.get("/api/matches/{key}/utility")
    def match_utility(key: str):
        """单场道具的飞行路径与被影响敌人：点到某个道具时按需取一次，列表接口里不带这两样。"""
        job = job_or_404(key)
        sidecar = (utility_sidecar(job, include_tracks=True, recovery=load_recovery(service.data))
                   if service.public_job(job, include_reports=False)["statistics_eligible"] else None)
        if sidecar is None:
            raise HTTPException(404, detail="这场比赛还没有道具轨迹")
        pairs = [(f"{sid}:{entry.get('id')}", entry) for sid, entries in sidecar["players"].items() for entry in entries]
        return {"map_name": sidecar.get("map_name"), "revision": sidecar["revision"],
                "paths": {key_of: entry.get("path") or [] for key_of, entry in pairs},
                # 被影响的敌人：单帧位置点（闪光被致盲、爆炸与燃烧吃伤害、烟里被挡视线的人）
                "affected": {key_of: entry.get("affected") or [] for key_of, entry in pairs}}

    def selected_features(parsed, match_id):
        try:
            document = read(parsed / "coaching_features.json")
        except (OSError, ValueError):
            return {}
        return document if parse_document_matches(document, match_id, parsed.name) else {}

    @app.get("/api/matches/{key}/players/{sid}")
    def player_report(key: str, sid: str):
        job = job_or_404(key)
        player = next((p for p in job["players"] if p["steamid"] == sid), None)
        if player is None:
            raise HTTPException(404)
        match = apply_identities([service.scored_job(job)])[0]
        projected = next(p for p in match["players"] if p["steamid"] == sid)
        identity = projected["canonical_steamid"]
        result = {"match": match, "player": {**player, "name": projected["name"], "canonical_steamid": identity}}
        result["slump"] = job.get("slump")
        if job.get("parsed"):
            parsed = Path(job["parsed"])
            result["stats"] = projected.get("stats")
            result["cosmetics"] = public_assets(service.data, identity)
            features = selected_features(parsed, key) if projected.get("stats") else {}
            row = next((p for p in stored_feature_rows(features) if p["steamid"] == sid), None)
            restored = recovered_players(load_recovery(service.data), key, parsed)
            result["features"] = use_features(row, restored.get(sid))
            result["feature_policy"] = use_feature_policy(features.get("policy"), restored.get(sid))
        report = service.report_path(job, sid) if player.get("analysis_id") or job.get("analysis_id") else None
        if report and report.exists():
            saved = read(report)
            result["analysis_outdated"] = (not match["statistics_eligible"]
                                           or saved.get("parsed_run") != Path(job["parsed"]).name)
            result["analysis"] = {k: saved[k] for k in ("status", "report", "evidence", "model_requested", "returned_model",
                                  "completed_at", "usage", "cost_estimate", "error", "prompt_version") if k in saved}
        return result

    @app.get("/api/players/{sid}/utility")
    def player_utility(sid: str):
        """「名单内全部」：该身份打过的比赛里，所有名单内玩家投出的达标道具（不含飞行路径）。

        页面默认只看自己（随 /api/players 一起下发）；切到「全队」时才取这一份，前端取到后自己缓存。
        路径仍然按单场取，避免首屏背上整场比赛的轨迹。
        """
        radar_maps, crops = available_radars(static), radar_crops(static)
        aliases = identities.load(service.data)
        identity = identities.canonical(aliases, sid)
        candidates = (job for job in match_jobs() if any(
            p["status"] not in ("absent", "teammate") and identities.canonical(aliases, p["steamid"]) == identity
            for p in job["players"]))
        recovery = load_recovery(service.data)
        matches = ((job["id"], utility_sidecar(job, recovery=recovery), None) for job in candidates
                   if service.public_job(job, include_reports=False)["statistics_eligible"])
        return map_utility_index(matches, radar_maps, crops)

    def player_roster(match_list):
        roster = {}
        for match in match_list:
            seen = set()
            for player in match["players"]:
                if player["status"] in ("absent", "teammate"):
                    continue
                identity = player.get("canonical_steamid") or player["steamid"]
                entry = roster.setdefault(identity, {"steamid": identity, "name": player["name"], "aliases": [], "matches": []})
                if player["steamid"] != identity and player["steamid"] not in entry["aliases"]:
                    entry["aliases"].append(player["steamid"])
                if identity not in seen:
                    seen.add(identity)
                    entry["matches"].append(slim_player_match(match, player["steamid"]))
        return roster

    def player_profile(entry):
        sid = entry["steamid"]
        cosmetics = public_assets(service.data, sid)
        avatar = (cosmetics or {}).get("avatar-static") or (cosmetics or {}).get("avatar")
        avatar = avatar or avatar_url(service.data, sid)
        eligible = [match for match in entry["matches"] if match["statistics_eligible"]]
        return {
            "avatar_url": avatar, "cosmetics": cosmetics,
            "mvp_count": sum(match["account_steamid"] in match["mvp_steamids"] for match in eligible),
            "slump_count": sum((match.get("slump") or {}).get("steamid") == match["account_steamid"]
                               for match in eligible),
        }

    @app.get("/api/players/index")
    def players_index():
        return [
            {**{key: entry[key] for key in ("steamid", "name", "aliases")}, **player_profile(entry),
             "match_count": sum(match["statistics_eligible"] for match in entry["matches"]),
             "pending": any(match["status"] in (*Service.FOREGROUND, "parsing", "analyzing", "awaiting_analysis")
                            for match in entry["matches"])}
            for entry in player_roster(all_matches(match_jobs())).values()
        ]

    def player_details(selected_sid=None):
        radar_maps = available_radars(Path(__file__).parent / "static")
        crops = radar_crops(Path(__file__).parent / "static")
        jobs = list(match_jobs())
        jobs_by_id = {job["id"]: job for job in jobs}
        match_list = all_matches(jobs)
        full_by_id = {match["id"]: match for match in match_list}
        parsed_paths = {job["id"]: Path(job["parsed"]) for job in jobs if job.get("parsed")}
        feature_cache = {}
        utility_cache = {}
        recovery = load_recovery(service.data)
        roster = player_roster(match_list)
        selected = next((entry for entry in roster.values()
                         if selected_sid == entry["steamid"] or selected_sid in entry["aliases"]), None)
        if selected_sid is not None and selected is None:
            raise HTTPException(404)
        map_matches = {match["id"] for match in selected["matches"]} if selected else parsed_paths.keys()

        def player_utility_matches(matches):
            for match in matches:
                match_id = match["id"]
                if match_id not in utility_cache:
                    utility_cache[match_id] = utility_sidecar(jobs_by_id[match_id], recovery=recovery)
                yield match_id, utility_cache[match_id], match["account_steamid"]

        def feature_row(match_id, sid):
            if match_id not in feature_cache:
                root = parsed_paths.get(match_id)
                rows = stored_feature_rows(selected_features(root, match_id)) if root else []
                if not rows:
                    # Independently verified sidecars can still be displayed for the saved players.
                    rows = [{"steamid": player["steamid"]} for player in full_by_id[match_id]["players"]
                            if player.get("stats")]
                spatial = read(root / SIDECAR) if root and (root / SIDECAR).exists() else {}
                if spatial.get('source_demo_sha256') == match_id and spatial.get('parsed_run') == root.name:
                    for row in rows:
                        row['spatial_version'] = (spatial.get('policy') or {}).get('version')
                        row['spatial_roles'] = (spatial.get('players') or {}).get(row['steamid'])
                engagement = read(root / ENGAGEMENT_SIDECAR) if root and (root / ENGAGEMENT_SIDECAR).exists() else {}
                if engagement.get('source_demo_sha256') == match_id and engagement.get('parsed_run') == root.name:
                    for row in rows:
                        row['engagement_version'] = (engagement.get('policy') or {}).get('version')
                        row['engagement_roles'] = (engagement.get('players') or {}).get(row['steamid'])
                heat = read(root / HEAT_SIDECAR) if match_id in map_matches and root and (root / HEAT_SIDECAR).exists() else {}
                restored = recovered_players(recovery, match_id, root)
                if heat.get('source_demo_sha256') == match_id and heat.get('parsed_run') == root.name:
                    for row in rows:
                        excluded = (restored.get(row['steamid']) or {}).get('excluded_heat') or []
                        points = (heat.get('players') or {}).get(row['steamid']) or []
                        row['heat'] = {'map_name': heat.get('map_name'),
                                       'policy_version': (heat.get('policy') or {}).get('version'),
                                       'points': [p for p in points if p not in excluded] if excluded else points}
                feature_cache[match_id] = {row["steamid"]: use_features(row, restored.get(row["steamid"]))
                                           for row in rows}
            return feature_cache[match_id].get(sid)

        result = []
        for entry in roster.values():
            rows = []
            eligible = [match for match in entry["matches"] if match["statistics_eligible"]]
            for match in eligible:
                sid = match["account_steamid"]
                source = full_by_id[match["id"]]
                player = next((q for q in source["players"] if q["steamid"] == sid), None)
                rows.append({"match_id": match['id'], "stats": (player or {}).get("stats"), "features": feature_row(match["id"], sid),
                             "outcome": tracked_outcome(match.get("match") or {})})
            roles = career_roles(rows)
            if selected is not None and entry is not selected:
                result.append({"steamid": entry["steamid"], "roles": roles})
                continue
            # 十局战绩：纯本地分块，只有打满 10 场的块给页面；进行中的块只在进度里体现。
            blocks = block_stats.annotate(service, entry["steamid"], block_stats.build_blocks(list(zip(eligible, rows))))
            result.append({**entry, **player_profile(entry),
                           "totals": player_totals(rows), "roles": roles,
                           "crossmatch": cross_report(entry["steamid"], blocks),
                           # 趋势按时间升序（entry["matches"] 是新到旧），序号从 1 开始
                           "trends": trend_series(list(reversed(rows))),
                           "weapons": player_weapons(rows),
                           "heat": player_heat(rows, radar_maps, crops),
                           "utility": map_utility_index(player_utility_matches(eligible), radar_maps, crops),
                           "blocks": [block for block in blocks if block["complete"]],
                           "block_progress": {"blocks": sum(1 for block in blocks if block["complete"]),
                                              "in_progress": blocks[-1]["matches"] if blocks and not blocks[-1]["complete"] else 0}})
        roster_path = service.data / 'reference' / 'steamid.csv'
        aliases = identities.load(service.data)
        current_ids = {identities.canonical(aliases, sid) for sid in read_roster(roster_path)} if roster_path.exists() else set()
        assign_roster_roles(result, current_ids)
        if selected is not None:
            result = [p for p in result if p["steamid"] == selected["steamid"]]
        for player in result:
            apply_sniper_role_tones(player['totals'], player['roles'])
        return result

    @app.get("/api/players")
    def players():
        return player_details()

    @app.get("/api/players/{sid}")
    def player_history(sid: str):
        if not re.fullmatch(r"[0-9]{17}", sid):
            raise HTTPException(404)
        return player_details(sid)[0]

    def heartbeat_age(record):
        try:
            stamp = datetime.fromisoformat(record["at"])
            age = (datetime.now(timezone.utc) - stamp).total_seconds()
        except (KeyError, TypeError, ValueError, OverflowError):
            return None
        return age if age >= 0 else None

    catalog_lock = threading.Lock()
    catalog_cache = {}
    members_revision = None
    member_jobs = {}

    def current_cross_catalog(sid):
        nonlocal members_revision, member_jobs
        if not re.fullmatch(r"[0-9]{17}", sid):
            raise HTTPException(404)
        with catalog_lock:
            signature = revision.signature()
            cached = catalog_cache.get(sid)
            if cached and cached[0] == signature:
                return cached[1]
            stamp = revision.signature(members_only=True)
            if members_revision != stamp:
                aliases = identities.load(service.data)
                by_identity = {}
                for job in match_jobs():
                    participants = {identities.canonical(aliases, p["steamid"]) for p in job["players"]
                                    if p["status"] not in ("absent", "teammate")}
                    for identity in participants:
                        by_identity.setdefault(identity, []).append(job)
                member_jobs, members_revision = by_identity, stamp
            if sid not in member_jobs:
                raise HTTPException(404)
            pairs = block_stats.collect_pairs(service, sid, member_jobs[sid], strict=False)
            blocks = block_stats.annotate(service, sid, block_stats.build_blocks(pairs))
            rows = cross_catalog(service.data, sid, blocks)
            if revision.signature() == signature:
                if len(catalog_cache) >= 32 and sid not in catalog_cache:
                    catalog_cache.pop(next(iter(catalog_cache)))
                catalog_cache[sid] = signature, rows
            return rows

    @app.get("/api/players/{sid}/cross-reports")
    def cross_reports(sid: str, cursor: int = 0, limit: int = 20):
        if cursor < 0 or not 1 <= limit <= 50:
            raise HTTPException(422)
        rows = current_cross_catalog(sid)
        return {'items': rows[cursor:cursor+limit],
                'next_cursor': cursor+limit if cursor+limit < len(rows) else None}

    @app.get("/reports/cross/{sid}/{window_id}", response_class=HTMLResponse)
    def cross_report_page(sid: str, window_id: str):
        if not re.fullmatch(r"[0-9a-f]{64}", window_id):
            raise HTTPException(404)
        report = next((r for r in current_cross_catalog(sid) if r['window_id'] == window_id), None)
        if not report:
            raise HTTPException(404)
        sections = {'summary': '总结', 'stable_strengths': '稳定的优势', 'repeated': '反复问题',
                    'improved': '改善迹象', 'declined': '退步迹象', 'changes': '观察到的变化',
                    'next_window': '下一阶段训练'}
        fields = {'suggestion': '建议', 'exercise': '练习', 'next_match_check': '下场观察'}
        directions = {'improved': '改善', 'declined': '退步', 'uncertain': '尚不确定'}
        evidence = report.get('evidence') or {}
        phase_orders = crossmatch.phase_orders(evidence)
        aliases = identities.load(service.data)
        sources = {}
        for order, key in enumerate(report['match_ids'], 1):
            if not re.fullmatch(r'[a-f0-9]{64}', key):
                continue
            job = service.load_job(service.job_path(key))
            if not visible_job(job):
                continue
            account = next((p['steamid'] for p in job['players'] if p['status'] not in ('absent', 'teammate')
                            and identities.canonical(aliases, p['steamid']) == sid), None)
            if account:
                map_name = (job.get('match') or {}).get('map_name') or ''
                label = f'第 {order} 场' + (' · ' + map_name.removeprefix('de_').upper() if map_name else '')
                sources[order] = f'<a href="/#/match/{key}/player/{account}">{html.escape(label)}</a>'

        def observation(item):
            if isinstance(item, str):
                return '<p>' + html.escape(item) + '</p>'
            if not isinstance(item, dict):
                return ''
            parts = []
            if isinstance(item.get('title'), str):
                parts.append('<h3>' + html.escape(item['title']) + '</h3>')
            if item.get('direction') in directions:
                parts.append('<p>' + directions[item['direction']] + '</p>')
            detail = item.get('detail')
            prose = [detail] if isinstance(detail, str) and detail.strip() else [
                item.get(key) for key in ('observation', 'interpretation', 'priority_reason')]
            for text in dict.fromkeys(p for p in prose if isinstance(p, str) and p):
                parts.append('<p>' + html.escape(text) + '</p>')
            for key, label in fields.items():
                if isinstance(item.get(key), str) and item[key]:
                    parts.append(f'<p><b>{label}</b> ' + html.escape(item[key]) + '</p>')
            view = crossmatch.finding_evidence(item, evidence, phase_orders)
            parts.extend('<p>' + html.escape(fact) + '</p>' for fact in view['facts'])
            links = ''.join(sources[n] for n in view['orders'] if n in sources)
            if links:
                parts.append(f'<nav class="cross-sources" aria-label="相关比赛">{links}</nav>')
            return '<article class="cross-finding">' + ''.join(parts) + '</article>'

        body = []
        for key, title in sections.items():
            items = report['report'].get(key)
            if items:
                content = ''.join(observation(item) for item in items) if isinstance(items, list) else observation(items)
                body.append(f'<section class="cross-section cross-section-{key}"><h2>{title}</h2>{content}</section>')
        title = f'第 {report["block_index"]} 组十局复盘'
        return ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width,initial-scale=1">'
                f'<title>{title} · {html.escape(team.branding(service.data)["name"])}</title><link rel="stylesheet" href="/static/cross-report.css?v=20261212-v3">'
                f'</head><body><main class="cross-report-page"><header class="cross-title">'
                f'<a href="/#/players/{sid}"><span aria-hidden="true">←</span> 返回个人战绩</a><h1>{title}</h1></header>'
                + ''.join(body) + '</main></body></html>')

    @app.get("/api/upload/config")
    def upload_config(request: Request):
        """上传目标、限制与已入库 Demo 清单，供页面提示同名同大小的文件。"""
        require_admin(request)
        config = inbox.settings(service.project)
        known = {}
        for path in (service.root / "uploads").glob("*.json"):
            receipt = read(path)
            if receipt.get("status") == "registered" and receipt.get("filename"):
                known[receipt["filename"], receipt.get("size")] = {
                    "filename": receipt["filename"], "size": receipt.get("size"), "match_id": receipt.get("match_id")}
        return {"endpoint": config["url"], "enabled": config["enabled"],
                "roster_ready": team.roster_ready(service.data), "auto_analysis": service.auto_analysis(),
                "local": lan_request(request), "local_chunk_bytes": inbox.DEFAULT_CHUNK,
                "chunk_bytes": inbox.DEFAULT_CHUNK, "file_concurrency": 3,
                "max_file_bytes": 4 * 1024 ** 3, "token_header": "X-Coach-Token",
                "demos": sorted(known.values(), key=lambda row: row["filename"])}

    @app.post("/api/upload/init")
    async def local_upload_init(request: Request):
        """局域网直传：分片直接落到本机，成功后再交付给解析流程，不经过云主机。"""
        require_admin(request)
        if not lan_request(request):
            raise HTTPException(403, detail="公网访问请走云中转上传")
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(400, detail="请求格式无效") from None
        if not isinstance(body, dict):
            raise HTTPException(400, detail="请求格式无效")
        filename = str(body.get("filename") or "").strip()
        try:
            size = int(body.get("size") or 0)
        except (TypeError, ValueError, OverflowError):
            raise HTTPException(400, detail="文件大小无效") from None
        client_key = str(body.get("client_key") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9._\- \u4e00-\u9fff]{1,120}", filename) or not filename.lower().endswith((".zip", ".dem")):
            raise HTTPException(400, detail="文件名无效，只接受 .zip / .dem")
        if not 0 < size <= 4 * 1024 ** 3:
            raise HTTPException(400, detail="文件大小超出限制")
        if not client_key or len(client_key) > 200 or any(ord(char) < 32 for char in client_key):
            raise HTTPException(400, detail="缺少上传标识")
        return await run_in_threadpool(local_uploads.init, filename, size, client_key, str(body.get("mode") or "analyze"))

    @app.put("/api/upload/{upload_id}/chunk/{index}")
    async def local_upload_chunk(upload_id: str, index: int, request: Request):
        require_admin(request)
        if not lan_request(request):
            raise HTTPException(403, detail="公网访问请走云中转上传")
        if not re.fullmatch(r"[a-f0-9]{32}", upload_id) or not 0 <= index < 100000:
            raise HTTPException(404)
        payload = bytearray()
        async for block in request.stream():
            if len(payload) + len(block) > 32 * 1024 ** 2:
                raise HTTPException(400, detail="分片大小无效")
            payload.extend(block)
        if not payload:
            raise HTTPException(400, detail="分片大小无效")
        try:
            received = await run_in_threadpool(local_uploads.put_chunk, upload_id, index, payload)
        except KeyError:
            raise HTTPException(404, detail="上传任务不存在") from None
        except ValueError as exc:
            raise HTTPException(409, detail=str(exc)) from None
        return {"received": received}

    @app.post("/api/upload/{upload_id}/complete")
    def local_upload_complete(upload_id: str, request: Request):
        require_admin(request)
        if not lan_request(request):
            raise HTTPException(403, detail="公网访问请走云中转上传")
        if not re.fullmatch(r"[a-f0-9]{32}", upload_id):
            raise HTTPException(404)
        try:
            return local_uploads.complete(upload_id)
        except KeyError:
            raise HTTPException(404, detail="上传任务不存在") from None
        except ValueError as exc:
            raise HTTPException(400, detail=str(exc)) from None
        except OSError:
            raise HTTPException(507, detail="本机保存失败，请检查磁盘空间") from None

    @app.get("/api/uploads")
    def uploads(request: Request):
        """上传进度：云中转 → 本机同步 → 解析与分析，供上传页展示第二段进度。"""
        require_admin(request)
        rows = []
        for path in (service.root / "incoming").glob("*.json"):
            state = read(path)
            digest = state.get("sha256")
            receipt = service.root / "uploads" / f"{digest}.json" if digest else None
            if receipt and receipt.exists():
                saved = read(receipt)
                state["import_status"] = saved.get("status")
                state["match_id"] = state.get("match_id") or saved.get("match_id")
                if saved.get("error"):
                    state["error"] = saved["error"]
            job = None
            if state.get("match_id"):
                job_path = service.job_path(state["match_id"])
                if job_path.exists():
                    record = read(job_path)
                    tracked = [p for p in record.get("players", []) if p["status"] not in ("absent", "teammate")]
                    job = {"id": record["id"], "status": record["status"], "error": record.get("error"),
                           "viewable": visible_job(record),
                           "analysis_mode": record.get("analysis_mode", "analyze"),
                           "done": len([p for p in tracked if p["status"] == "complete"]), "total": len(tracked)}
            state["job"] = job
            rows.append(state)
        rows.sort(key=lambda row: row.get("updated_at") or "", reverse=True)
        heartbeat_path = service.root / "incoming" / ".heartbeat"
        heartbeat = read(heartbeat_path) if heartbeat_path.exists() else {}
        age = heartbeat_age(heartbeat)
        pending = [row for row in rows if row.get('state') in ('pending', 'downloading')]
        remaining = sum(max(0, int(row.get('size') or 0) - int(row.get('bytes') or 0)) for row in pending)
        speed = sum(row.get('speed_bps') or 0 for row in pending if row.get('state') == 'downloading')
        return {"uploads": rows, "puller": heartbeat,
                "pending_bytes": remaining, "speed_bps": speed,
                "estimated_wait_seconds": remaining / speed if speed > 0 else None,
                "puller_online": age is not None and age < 180}

    @app.post("/api/roster/players")
    async def add_roster_player(request: Request):
        """口令保护：把本场队友加入常驻名单，并为这一场补一份 AI 报告。"""
        require_admin(request)
        try:
            payload = await request.json()
        except Exception:
            raise HTTPException(400, detail="请求格式无效") from None
        if not isinstance(payload, dict):
            raise HTTPException(400, detail="请求格式无效")
        try:
            sid = steamid(str(payload.get("steamid") or ""))
        except ValidationError as exc:
            raise HTTPException(400, detail=str(exc)) from exc
        match_id = str(payload.get("match_id") or "")
        if not re.fullmatch(r"[a-f0-9]{64}", match_id):
            raise HTTPException(404)
        path = service.job_path(match_id)
        if not path.exists():
            raise HTTPException(404)
        handle = service.job_lock(match_id)
        if handle is None:
            raise HTTPException(409, detail="这场比赛正在处理中，等它跑完再试")
        try:
            job = read(path)
            player = next((p for p in job.get("players", []) if p["steamid"] == sid), None)
            if player is None:
                raise HTTPException(404, detail="本场没有这名玩家")
            if player["status"] == "absent":
                raise HTTPException(409, detail="本场未参赛，无法加入")
            if player["status"] not in ("teammate", "awaiting_analysis"):
                return {"status": job["status"], "added": False, "steamid": sid, "match_id": match_id,
                        "message": "本场已有该玩家的处理记录"}
            added = append_roster(service.data / "reference" / "steamid.csv", sid)
            if not service.auto_analysis():
                return {"status": job["status"], "added": added, "steamid": sid, "match_id": match_id,
                        "message": "将在之后导入的比赛中生效"}
            player["status"] = "queued"
            job["analysis_mode"] = "analyze"
            job["status"] = "queued"
            atomic_json(path, job)
        finally:
            handle.close()
        return {"status": "queued", "added": added, "steamid": sid, "match_id": match_id,
                "message": "已加入常驻名单，正在为本场生成报告"}

    @app.post("/api/roster/merge")
    async def merge_players(request: Request):
        require_admin(request)
        try:
            payload = await request.json()
            if not isinstance(payload, dict) or not all(isinstance(payload.get(key), str) for key in ("source", "target")):
                raise ValueError
            source, target = steamid(payload["source"]), steamid(payload["target"])
        except (ValueError, ValidationError):
            raise HTTPException(400, detail="请选择两个有效的 Steam 账号") from None
        if source == target:
            raise HTTPException(400, detail="请选择另一个玩家作为主账号")

        def apply_merge():
            roster = player_roster(all_matches(match_jobs()))
            entry = roster.get(target)
            if not entry or (source not in roster and source not in entry["aliases"]):
                raise HTTPException(404, detail="找不到可合并的玩家，请刷新后重试")
            try:
                changed = identities.merge(service.data, source, target, entry["name"])
            except ValueError as exc:
                raise HTTPException(409, detail=str(exc)) from exc
            return {"steamid": target, "merged": changed}

        return await run_in_threadpool(apply_merge)

    def retry_or_error(key, sid=None):
        if not re.fullmatch(r"[a-f0-9]{64}", key):
            raise HTTPException(404)
        try:
            return service.grant_retry(key, sid)
        except KeyError:
            raise HTTPException(404) from None
        except RetryUnavailable as exc:
            raise HTTPException(409, detail=str(exc)) from exc

    @app.post("/api/matches/{key}/retry")
    def retry_match(request: Request, key: str):
        """口令保护：整场解析没成功时重新排队解析（不调用 AI）。"""
        require_admin(request)
        return {**retry_or_error(key), "message": "已重新排队，正在重新解析这个 Demo"}

    @app.post("/api/matches/{key}/players/{sid}/retry")
    def retry_player(request: Request, key: str, sid: str):
        """口令保护：个人报告失败后再试一次（会再调用一次 API，产生一次费用）。"""
        require_admin(request)
        return {**retry_or_error(key, sid), "message": "已重新排队，正在重新生成这份报告"}

    @app.get('/cosmetics/{sid}/{filename}')
    def cosmetic(sid: str, filename: str):
        if not re.fullmatch(r'\d{17}', sid) or not re.fullmatch(
                r'(avatar|avatar-static|frame|frame-static|nameplate)\.(png|jpg|jpeg|gif|webp|webm|mp4)', filename):
            raise HTTPException(404)
        path = service.data / 'cosmetics' / sid / filename
        if not path.is_file() or path.is_symlink():
            raise HTTPException(404)
        media = MEDIA_TYPES.get(filename.rsplit('.', 1)[-1].lower(), 'application/octet-stream')
        return FileResponse(path, media_type=media, headers={'Cache-Control': 'public, max-age=3600'})

    @app.get('/avatars/{filename}')
    def avatar(filename: str):
        if not re.fullmatch(r'\d{17}\.jpg', filename):
            raise HTTPException(404)
        path = service.data / 'avatars' / filename
        if not path.is_file() or path.is_symlink():
            raise HTTPException(404)
        return FileResponse(path, media_type='image/jpeg', headers={'Cache-Control': 'public, max-age=3600'})

    template = Template((static / "index.html").read_text(encoding='utf-8'))
    artwork = (static / "cs2-logo.svg").is_file()
    map_icons = ' '.join(sorted(p.stem for p in (static / 'maps').glob('de_*.png')))
    weapon_icons = ' '.join(sorted(p.name for p in (static / 'weapons').glob('*.webp')))
    heat_images = ' '.join(sorted('/static/' + str(p.relative_to(static))
                                 for p in (static / 'maps').glob('*/*.webp')))

    @app.get("/")
    @app.get("/static/index.html")
    def index(request: Request):
        brand = team.branding(service.data)
        name = html.escape(brand['name'])
        logo = team.logo_url(brand)
        label = (f'<img class="team-logo" src="{logo}" alt="{name}" width="128" height="62">'
                 if logo else f'<strong class="team-name">{name}</strong>')
        mark = ('<img class="brand-logo" src="/static/cs2-logo.svg" alt="Counter-Strike 2">'
                if artwork else '<span class="game-wordmark">CS2</span>')
        icon = logo or ('/static/cs2-logo.svg' if artwork else 'data:,')
        return HTMLResponse(template.substitute(
            name=name, caption=html.escape(brand['caption']), logo_fit=brand['logo_fit'], accent=brand['accent'],
            slump_label=html.escape(brand['slump_label']), team_label=label, game_mark=mark, icon=icon,
            map_icons=html.escape(map_icons), weapon_icons=html.escape(weapon_icons), heat_images=html.escape(heat_images),
            setup='ready' if team.roster_ready(service.data) else 'needed',
            local='yes' if local_settings(request) else 'no', analysis='yes' if service.auto_analysis() else 'no'))

    app.mount("/static", StaticFiles(directory=static), name="static")
    return app
