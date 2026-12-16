"""Local stdio entry point for the CS2-Coach query tools."""

import argparse
import inspect
import json
import logging
from pathlib import Path
from typing import Any, get_type_hints

import anyio
from pydantic import BaseModel, ConfigDict, ValidationError, create_model

from .mcp_store import MATCH_ID, QueryStore, Scope, tracked

MAX_RESULT_BYTES = 64 * 1024
LOGGER = logging.getLogger(__name__)


class QueryResult(BaseModel):
    schema_version: int = 1
    data: dict[str, Any]


class ToolArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


def _match_status(store, match_id, identity):
    if not MATCH_ID.fullmatch(match_id):
        raise ValueError("比赛编号格式错误")
    job = next((job for job in store.jobs() if job["id"] == match_id), None)
    if not job:
        raise ValueError("此范围内找不到该比赛")
    parsed = store.parsed(job)
    result = {"match_id": match_id, "url": store.link(match_id), "job_status": job["status"],
              "statistics_ready": parsed is not None, "reports": []}
    if job.get("status") in {"failed", "blocked"} and not parsed:
        result["reason"] = "解析失败" if job["status"] == "failed" else "基础数据校验未通过"
    stats = {row["steamid"]: row for row in store.player_rows(job)}
    for player in job["players"]:
        if not tracked(player) or (identity and player["canonical_steamid"] != identity):
            continue
        saved = store.report(job, player["steamid"])
        status = player["status"]
        if saved and saved.get("status") == "complete":
            status = "complete" if parsed and saved.get("parsed_run") == parsed.name else "outdated"
        elif not job["team_scope_complete"]:
            status = "restricted"
        elif status == "complete":
            status = "unavailable"
        rating = (stats.get(player["steamid"], {}).get("local_rating") or {})
        result["reports"].append({"player": player["canonical_steamid"], "name": player.get("name"),
                                  "status": status, "rating_status": rating.get("status"),
                                  "rating_reason": rating.get("reason")})
    if store.scope.diagnostics:
        failure = job.get("parse_failure") or {}
        compatibility = job.get("parse_compatibility") or {}
        result["diagnostics"] = {"failure_code": failure.get("code"), "stage": failure.get("stage"),
                                 "compatibility_rules": compatibility.get("applied_rules", {})}
    return result


def get_data_status(store, match_id: str | None = None, player: str | None = None,
                    limit: int = 10) -> dict:
    """查一场比赛的解析、校验和报告状态，或查指定玩家最近至多 20 场的状态。"""
    from .mcp_stats import resolve_player, select_matches

    if not 1 <= limit <= 20 or not (match_id or player):
        raise ValueError("请指定比赛或队员，limit 须为 1 至 20")
    identity = resolve_player(store, player) if player else None
    if match_id:
        return _match_status(store, match_id, identity)
    jobs, _ = select_matches(store, [player], last_n=limit)
    return {"matches": [_match_status(store, job["id"], identity) for job in jobs]}


def tool_functions():
    from . import mcp_evidence, mcp_round_insights, mcp_session_insights, mcp_stats, mcp_training_insights

    return (mcp_stats.find_players, mcp_stats.find_matches, mcp_stats.get_match,
            mcp_stats.query_stats, mcp_stats.compare_stats, mcp_stats.query_team, mcp_stats.query_weapon_stats,
            mcp_evidence.find_round_events, mcp_evidence.get_round, mcp_evidence.query_partnership,
            mcp_evidence.search_reports, mcp_evidence.read_report, get_data_status,
            mcp_round_insights.inspect_match_turning_points, mcp_round_insights.compare_round_examples,
            mcp_round_insights.query_opening_conversion, mcp_training_insights.track_report_advice,
            mcp_training_insights.build_review_plan, mcp_session_insights.summarize_session,
            mcp_session_insights.compare_player_periods, mcp_session_insights.build_match_cards,
            mcp_session_insights.explain_data_change)


def create_server(data, scope):
    from mcp import types
    from mcp.server import Server

    server = Server("cs2-coach", version="1.0.0")
    registry = {}
    definitions = []
    limiter = anyio.CapacityLimiter(1)
    for function in tool_functions():
        name = function.__name__
        hints = get_type_hints(function)
        fields = {}
        for parameter in list(inspect.signature(function).parameters.values())[1:]:
            default = ... if parameter.default is inspect.Parameter.empty else parameter.default
            fields[parameter.name] = (hints[parameter.name], default)
        arguments = create_model(name + "_arguments", __base__=ToolArguments, **fields)
        registry[name] = function, arguments
        definitions.append(types.Tool(
            name=name, description=inspect.getdoc(function) or name,
            inputSchema=arguments.model_json_schema(), outputSchema=QueryResult.model_json_schema(),
            annotations=types.ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                              idempotentHint=True, openWorldHint=False)))

    @server.list_tools()
    async def list_tools():
        return definitions

    def run_query(name, raw):
        if name not in registry:
            raise ValueError("未知查询工具")
        function, model = registry[name]
        try:
            arguments = dict(model.model_validate(raw))
        except ValidationError:
            raise ValueError("参数类型或字段不符合工具定义") from None
        result = QueryResult(data=function(QueryStore(data, scope), **arguments)).model_dump()
        if len(json.dumps(result, ensure_ascii=False, allow_nan=False).encode()) > MAX_RESULT_BYTES:
            raise ValueError("结果太大，请缩小范围或分批查询")
        return result

    @server.call_tool(validate_input=False)
    async def call_tool(name, arguments):
        try:
            return await anyio.to_thread.run_sync(run_query, name, arguments, limiter=limiter)
        except ValueError as exc:
            # Query modules emit user-facing validation errors. Third-party errors
            # may include private filenames or row contents.
            if type(exc) is ValueError:
                message = str(exc)
            else:
                message = "当前数据无法读取，请稍后再试"
            return types.CallToolResult(isError=True, content=[types.TextContent(type="text", text=message)])
        except Exception as exc:
            LOGGER.warning("CS2 MCP query failed: %s", type(exc).__name__)
            return types.CallToolResult(isError=True, content=[
                types.TextContent(type="text", text="当前数据无法读取，请稍后再试")])

    return server


async def serve(data, scope):
    from mcp.server.stdio import stdio_server

    server = create_server(data, scope)
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


def main():
    parser = argparse.ArgumentParser(description="CS2-Coach 本地只读 MCP")
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--scope", type=Path, required=True, help="Bot 运维配置指定的授权范围 JSON")
    args = parser.parse_args()
    try:
        if args.scope.stat().st_size > 65536 or not args.data.is_dir():
            raise ValueError
        scope = Scope.model_validate_json(args.scope.read_bytes())
    except (OSError, ValueError):
        parser.error("数据目录或授权配置无效")
    anyio.run(serve, args.data, scope)


if __name__ == "__main__":
    main()
