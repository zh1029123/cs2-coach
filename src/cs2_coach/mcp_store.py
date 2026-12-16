"""Read one request's view of the active CS2-Coach data, scoped by launch config."""

from functools import cached_property, lru_cache
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

import pyarrow.parquet as pq
from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import identities
from .analysis import scoreboard_index, validated_manifest
from .blocks import BLOCK_SIZE
from .presentation import match_time_from_records, read_match_times, sort_matches
from .recovered_metrics import load_recovery, recovered_players, use_features, use_player_rating
from .scores import match_mvp, tracked_score

MATCH_ID = re.compile(r"[a-f0-9]{64}")
RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
PARSED_FILES = {"match.json", "coaching_features.json", "coordination_v1.json",
                "manifest.json", "players.json", "parser_compatibility.json"}
NO_SELECTED_SCORE = {"blocked", "parsing"}


class Scope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    player_ids: list[str] = Field(min_length=1)
    match_ids: list[str] | None = None
    base_url: str = ""
    diagnostics: bool = False

    @field_validator("player_ids", "match_ids")
    @classmethod
    def identifiers(cls, values, info):
        pattern = identities.STEAM_ID if info.field_name == "player_ids" else MATCH_ID
        if values is not None and any(not pattern.fullmatch(value) for value in values):
            raise ValueError("名单或比赛编号格式错误")
        return values

    @field_validator("base_url")
    @classmethod
    def website(cls, value):
        if value:
            parts = urlsplit(value)
            if (parts.scheme not in ("http", "https") or not parts.hostname
                    or parts.username or parts.password or parts.query or parts.fragment):
                raise ValueError("base_url 须为网站 HTTP(S) 地址")
        return value.rstrip("/")


def tracked(player):
    return player.get("status") not in ("absent", "teammate") and player.get("tracked", True)


class QueryStore:
    def __init__(self, data, scope):
        self.data = Path(data).resolve()
        self.scope = scope
        self.aliases = identities.load(self.data)
        self.allowed_ids = frozenset(identities.canonical(self.aliases, sid) for sid in scope.player_ids)
        self.match_ids = None if scope.match_ids is None else frozenset(scope.match_ids)
        # Cache only within this call. The next tool observes atomic job/report updates.
        self._read = lru_cache(maxsize=512)(self._read_json)
        self._parsed = lru_cache(maxsize=512)(self._active_run)

    def _file(self, path, byte_limit):
        path = Path(path)
        try:
            return (path.is_relative_to(self.data) and path.resolve() == path
                    and path.is_file() and path.stat().st_size <= byte_limit)
        except OSError:
            return False

    def _read_json(self, path):
        if not self._file(path, 32 * 1024 * 1024):
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            return None

    @cached_property
    def _all_jobs(self):
        result = []
        times = read_match_times(self.data)
        for path in sorted((self.data / "service/matches").glob("*.json")):
            if not MATCH_ID.fullmatch(path.stem):
                continue
            job = self._read(path)
            if isinstance(job, dict) and job.get("id") == path.stem:
                result.append({**job, **match_time_from_records(job, times)})
        return sort_matches(result)

    @cached_property
    def _visible_jobs(self):
        result = []
        fixed_names = identities.display_names(self.data)
        for job in self._all_jobs:
            key = job["id"]
            if self.match_ids is not None and key not in self.match_ids:
                continue
            players = [{**p, "canonical_steamid": identities.canonical(self.aliases, p["steamid"])}
                       for p in job.get("players", []) if identities.STEAM_ID.fullmatch(p.get("steamid") or "")]
            participants = {p["canonical_steamid"] for p in players if tracked(p)}
            if not participants & self.allowed_ids and not (not participants and self.match_ids is not None):
                continue
            whole_team = bool(participants) and participants <= self.allowed_ids
            visible = [p for p in players if p["canonical_steamid"] in self.allowed_ids
                       or (whole_team and p.get("status") == "teammate")]
            for player in visible:
                if tracked(player) and (name := fixed_names.get(player["canonical_steamid"])):
                    player.update(demo_name=player.get("name"), name=name)
            allowed_accounts = {p["steamid"] for p in visible}
            match = job.get("match") or {}
            teams = [{k: team.get(k) for k in ("initial_side", "score")} |
                     {"tracked_steamids": [sid for sid in team.get("tracked_steamids", []) if sid in allowed_accounts]}
                     for team in match.get("teams", [])]
            slump = job.get("slump") or {}
            base = self._rows(self._parsed(key, job.get("parsed")), "players.json") if job.get("status") not in NO_SELECTED_SCORE else []
            scored = [{"steamid": p["steamid"], "stats": p} for p in base]
            result.append({**job, "players": visible,
                           "team_scope_complete": whole_team, "team_score": tracked_score(match) if base else None,
                           "match": {k: match[k] for k in ("map_name", "round_count") if k in match} | {"teams": teams},
                           # A teammate added after this match may now have a report. The five-stack
                           # classification still describes the roster at parse time, as on the match page.
                           "roster_players": sum(row.get("tracked", True) and row.get("status") == "present"
                                                 for row in base),
                           "slump": {"steamid": slump["steamid"]} if slump.get("steamid") in allowed_accounts else None,
                           "mvp_steamids": [sid for sid in match_mvp(match, scored) if sid in allowed_accounts]})
        return result

    def jobs(self):
        return self._visible_jobs

    @cached_property
    def _job_by_id(self):
        return {job["id"]: job for job in self._all_jobs}

    def _active_run(self, key, value):
        if not isinstance(value, str):
            return None
        path = Path(value)
        if path.parent != self.data / "parsed" / key or not RUN_ID.fullmatch(path.name):
            return None
        manifest = self._read(path / "manifest.json")
        try:
            if not validated_manifest(manifest, key) or key not in self._job_by_id:
                return None
            scoreboard_index(self._read(path / "players.json"), self._job_by_id[key]["players"])
            return path
        except ValueError:
            return None

    def parsed(self, job):
        if job not in self.jobs() or job.get("status") in NO_SELECTED_SCORE:
            return None
        return self._parsed(job["id"], job.get("parsed"))

    @cached_property
    def _active_dirs(self):
        return frozenset(path for job in self.jobs() if (path := self.parsed(job)))

    def json(self, path):
        path = Path(path)
        if path.parent in self._active_dirs and path.name in PARSED_FILES:
            return self._feature_document(path) if path.name == "coaching_features.json" else self._read(path)
        if path.name == "result.json" and path in self.cross_paths(path.parent.parent.parent.name):
            return self._read(path)
        return None

    def _rows(self, parsed, filename):
        if parsed is None:
            return []
        path = parsed / filename
        data = self._feature_document(path) if filename == "coaching_features.json" else self._read(path)
        if isinstance(data, dict):
            if filename == "coaching_features.json":
                from .features import stored_feature_rows
                return stored_feature_rows(data)
            data = data.get("players")
        return data if isinstance(data, list) else []

    def _feature_document(self, path):
        from .features import parse_document_matches

        data = self._read(path)
        if isinstance(data, dict) and not parse_document_matches(data, path.parent.parent.name, path.parent.name):
            return None
        return data

    @cached_property
    def _recovery(self):
        path = self.data / "reference" / "historical_metric_recovery.json"
        return load_recovery(self.data) if self._file(path, 32 * 1024 * 1024) else {}

    def _visible_rows(self, job, filename):
        parsed = self.parsed(job)
        if parsed is None:
            return []
        accounts = {p["steamid"] for p in job["players"]}
        restored = recovered_players(self._recovery, job["id"], parsed)
        rows = []
        for row in self._rows(parsed, filename):
            sid = row.get("steamid")
            if sid in accounts:
                recovered = restored.get(sid) or {}
                if filename == "players.json":
                    rows.append(use_player_rating(row, recovered))
                else:
                    rows.append(use_features(row, recovered))
        return rows

    def player_rows(self, job):
        return self._visible_rows(job, "players.json")

    def feature_rows(self, job):
        return self._visible_rows(job, "coaching_features.json")

    def report(self, job, sid):
        if self.parsed(job) is None or not job["team_scope_complete"]:
            return None
        player = next((p for p in job["players"] if p["steamid"] == sid and tracked(p)), None)
        if not player or player["canonical_steamid"] not in self.allowed_ids:
            return None
        run = player.get("analysis_id") or job.get("analysis_id")
        if not isinstance(run, str) or not RUN_ID.fullmatch(run):
            return None
        return self._read(self.data / "reports" / job["id"] / "ai" / run / sid / "result.json")

    def cross_paths(self, sid):
        if sid not in self.allowed_ids:
            return []
        return sorted((self.data / "reports" / sid / "cross").glob("*/result.json"))

    def block_match_ids(self, sid):
        if sid not in self.allowed_ids:
            return {}
        history = []
        for job in reversed(self._all_jobs):
            if job["status"] in NO_SELECTED_SCORE:
                continue
            account = next((p["steamid"] for p in job.get("players", []) if tracked(p)
                            and identities.canonical(self.aliases, p["steamid"]) == sid), None)
            if account and any(p.get("steamid") == account for p in self._rows(
                    self._parsed(job["id"], job.get("parsed")), "players.json")):
                history.append(job["id"])
        visible = {job["id"] for job in self.jobs() if job["team_scope_complete"] and self.parsed(job)}
        return {tuple(history[i:i + BLOCK_SIZE]): i // BLOCK_SIZE + 1
                for i in range(0, len(history) - BLOCK_SIZE + 1, BLOCK_SIZE)
                if set(history[i:i + BLOCK_SIZE]) <= visible}

    def parquet(self, path, columns=None, filters=None):
        path = Path(path)
        run = path.parent.parent if path.parent.name == "events" else path.parent
        if run not in self._active_dirs or path.suffix != ".parquet" or not self._file(path, 128 * 1024 * 1024):
            return []
        table = pq.read_table(path, columns=columns, filters=filters)
        if table.num_rows > 100_000:
            raise ValueError("事件记录过多，请缩小查询范围")
        return table.to_pylist()

    def link(self, match_id, sid=None):
        if match_id is None:
            return f"{self.scope.base_url}/#/players/{sid}" if sid else f"{self.scope.base_url}/#/players"
        base = f"{self.scope.base_url}/#/match/{match_id}"
        return f"{base}/player/{sid}" if sid else base

    def cross_link(self, sid, window_id):
        return f"{self.scope.base_url}/reports/cross/{sid}/{window_id}"
