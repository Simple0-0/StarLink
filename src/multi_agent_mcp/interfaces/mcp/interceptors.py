"""MCP Governance Middleware: uniform 8-tool catalog projection, Bearer auth, and strict per-action parameter whitelists."""

from __future__ import annotations

import copy
import logging
from typing import Any

from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.types import CallToolResult, ListToolsResult, TextContent

from multi_agent_mcp.application.common.caller import TicketAuthenticator
from multi_agent_mcp.domain.canonical import canonical_json_str
from multi_agent_mcp.domain.errors import DomainError, DomainErrorCode
from multi_agent_mcp.domain.model.ticket import (
    MCP_TOOL_ACTIONS,
    visible_tool_actions,
)

logger = logging.getLogger("multi_agent_mcp.governance")


def _error_call_result(code: str, message: str) -> CallToolResult:
    body = canonical_json_str(
        {"error": {"code": code, "message": message}, "ok": False}
    )
    return CallToolResult(
        isError=True,
        content=[TextContent(type="text", text=body)],
    )


def project_uniform_tool_descriptors(
    tools: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Single authoritative uniform MCP tool catalog projection reused by `/mcp/` and `GET /api/v1/agent-auth/tools`."""
    visible = visible_tool_actions()
    projected: list[dict[str, Any]] = []
    for tool in tools:
        tname = tool.get("name")
        if not isinstance(tname, str) or tname not in visible:
            continue
        raw_schema = tool.get("inputSchema")
        if not isinstance(raw_schema, dict):
            raw_schema = {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            }
        projected.append(
            {
                "description": str(tool.get("description") or ""),
                "inputSchema": copy.deepcopy(raw_schema),
                "name": tname,
            }
        )
    return projected


class McpGovernanceMiddleware:
    """Layer-2 MCP middleware enforcing uniform 8-tool authentication and strict per-action parameter whitelists."""

    def __init__(
        self,
        authenticator: TicketAuthenticator,
        *,
        tool_action_allowed_args: dict[str, dict[str | None, frozenset[str]]]
        | None = None,
    ) -> None:
        self._authenticator = authenticator
        self._tool_action_allowed_args: dict[str, dict[str | None, frozenset[str]]] = {
            tool: dict(action_map)
            for tool, action_map in (tool_action_allowed_args or {}).items()
        }

    def set_tool_action_allowed_args(
        self,
        tool_action_allowed_args: dict[str, dict[str | None, frozenset[str]]],
    ) -> None:
        self._tool_action_allowed_args = {
            tool: dict(action_map)
            for tool, action_map in tool_action_allowed_args.items()
        }

    async def __call__(
        self,
        ctx: ServerRequestContext[Any, Any],
        call_next: CallNext,
    ) -> HandlerResult:
        method = ctx.method
        req = ctx.request
        headers = req.headers if req is not None else {}
        auth_header = headers.get("authorization") or headers.get("Authorization")

        # Uniform `tools/list`: authenticated AgentSessions all see the identical 8-tool catalog.
        if method == "tools/list":
            try:
                self._authenticator.authenticate(auth_header)
            except DomainError:
                return ListToolsResult(tools=[])
            result = await call_next(ctx)
            if isinstance(result, dict) and isinstance(result.get("tools"), list):
                raw_dicts = [t for t in result["tools"] if isinstance(t, dict)]
                return {**result, "tools": project_uniform_tool_descriptors(raw_dicts)}
            if isinstance(result, ListToolsResult):
                raw_by_name = {t.name: t for t in result.tools}
                raw_dicts = [
                    {
                        "description": t.description or "",
                        "inputSchema": t.inputSchema,
                        "name": t.name,
                    }
                    for t in result.tools
                ]
                projected_dicts = project_uniform_tool_descriptors(raw_dicts)
                filtered_models = [
                    raw_by_name[item["name"]].model_copy(
                        update={"inputSchema": item["inputSchema"]}
                    )
                    for item in projected_dicts
                ]
                return ListToolsResult(
                    tools=filtered_models, nextCursor=result.nextCursor
                )
            return result

        # Pre-dispatch `tools/call`: strict uniform catalog gate + per-action parameter whitelist.
        if method == "tools/call":
            raw_params = ctx.params or {}
            tool_name = raw_params.get("name")
            try:
                caller = self._authenticator.authenticate(auth_header)
            except DomainError as exc:
                logger.info(
                    "mcp.tools_call.auth_denied tool=%r code=%s",
                    tool_name,
                    exc.code.value,
                )
                return _error_call_result(exc.code.value, str(exc))

            visible = visible_tool_actions()
            if not isinstance(tool_name, str) or tool_name not in visible:
                logger.info(
                    "mcp.tools_call.tool_denied principal=%s tool=%r origin=%s",
                    caller.principal.key,
                    tool_name,
                    caller.ticket.ticket_origin.value,
                )
                return _error_call_result(
                    DomainErrorCode.TOOL_NOT_AUTHORIZED.value,
                    f"Tool '{tool_name}' is not available on the collaboration MCP server.",
                )

            raw_arguments = raw_params.get("arguments")
            if raw_arguments is not None and not isinstance(raw_arguments, dict):
                return _error_call_result(
                    DomainErrorCode.INVALID_ARGUMENT.value,
                    f"Tool '{tool_name}' arguments must be a JSON object.",
                )
            args = raw_arguments if isinstance(raw_arguments, dict) else {}

            # FastMCP pre-parses JSON inside strings. Require the actual wire object.
            for key in ("project_ids", "add_project_ids", "remove_project_ids"):
                if key in args and (
                    not isinstance(args[key], list)
                    or not all(isinstance(value, str) for value in args[key])
                ):
                    return _error_call_result(
                        DomainErrorCode.INVALID_ARGUMENT.value,
                        f"{key} must be an array of project IDs.",
                    )
            if "project_id" in args and not isinstance(args["project_id"], str):
                return _error_call_result(
                    DomainErrorCode.INVALID_ARGUMENT.value,
                    "project_id must be a project ID.",
                )
            if tool_name == "agent_instantiate":
                extras = args.get("additional_workspaces", [])
                if (
                    ("workspace" in args and not isinstance(args["workspace"], dict))
                    or not isinstance(extras, list)
                    or any(not isinstance(w, dict) for w in extras)
                ):
                    return _error_call_result(
                        DomainErrorCode.INVALID_ARGUMENT.value,
                        "workspace and all additional_workspaces must be {kind, value} objects.",
                    )

            # Reject explicit JSON null on `self_profile` fields before Pydantic defaults turn null into omitted.
            if tool_name == "self_profile":
                if "name" in args and args["name"] is None:
                    return _error_call_result(
                        DomainErrorCode.INVALID_ARGUMENT.value,
                        "`name` must be a non-empty string (explicit null is not allowed).",
                    )
                for clearable_field in ("role_description", "workspace_root", "model"):
                    if clearable_field in args and args[clearable_field] is None:
                        return _error_call_result(
                            DomainErrorCode.INVALID_ARGUMENT.value,
                            f"`{clearable_field}` must be a string (use '' to clear; explicit null is not allowed).",
                        )

            declared_actions = MCP_TOOL_ACTIONS.get(tool_name, ())
            action_key: str | None = None
            if declared_actions:
                raw_action = args.get("action")
                if not isinstance(raw_action, str) or not raw_action:
                    return _error_call_result(
                        DomainErrorCode.INVALID_ARGUMENT.value,
                        f"Missing required 'action' argument for tool '{tool_name}'.",
                    )
                if raw_action not in declared_actions:
                    return _error_call_result(
                        DomainErrorCode.INVALID_ARGUMENT.value,
                        f"Unsupported action '{raw_action}' for tool '{tool_name}'.",
                    )
                action_key = raw_action

            allowed_arg_names = self._tool_action_allowed_args.get(tool_name, {}).get(
                action_key
            )
            if allowed_arg_names is not None:
                unknown_keys = sorted(set(args.keys()) - allowed_arg_names)
                if unknown_keys:
                    logger.info(
                        "mcp.tools_call.unknown_args tool=%s action=%r unknown=%s",
                        tool_name,
                        action_key,
                        unknown_keys,
                    )
                    scope_label = (
                        f"'{tool_name}' action '{action_key}'"
                        if action_key is not None
                        else f"'{tool_name}'"
                    )
                    return _error_call_result(
                        DomainErrorCode.INVALID_ARGUMENT.value,
                        f"Argument(s) not allowed for {scope_label}: {', '.join(unknown_keys)}.",
                    )

            result = await call_next(ctx)
            logger.debug(
                "mcp.tools_call.completed principal=%s tool=%s action=%r",
                caller.principal.key,
                tool_name,
                action_key,
            )
            return result

        return await call_next(ctx)
