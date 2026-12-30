"""MCP Governance Middleware: uniform catalog projection, Bearer auth, and strict per-action parameter whitelists."""

from __future__ import annotations

import copy
import logging
from dataclasses import dataclass
from typing import Any

from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.types import CallToolResult, ListToolsResult, TextContent
from pydantic import BaseModel
from pydantic import ValidationError as InputValidationError

from multi_agent_mcp.application.common.caller import TicketAuthenticator
from multi_agent_mcp.domain.canonical import canonical_json_str
from multi_agent_mcp.domain.errors import DomainError, DomainErrorCode
from multi_agent_mcp.domain.model.ticket import (
    MCP_TOOL_ACTIONS,
    visible_tool_actions,
)
from multi_agent_mcp.interfaces.message_read import invalid_selection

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
            raise RuntimeError(f"Missing input schema for {tname}")
        projected.append(
            {
                "description": str(tool.get("description") or ""),
                "inputSchema": copy.deepcopy(raw_schema),
                "name": tname,
            }
        )
    return projected


@dataclass(frozen=True, slots=True)
class ActionFields:
    """Fields specific to one action, before the common tool parameters are added."""

    required: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ToolInputs:
    """One compiled schema for checking raw calls before SDK coercion."""

    required: frozenset[str]
    allowed: frozenset[str]
    model: type[BaseModel]

    def errors(self, arguments: dict[str, Any]) -> str:
        # The SDK pre-parses strings (including JSON objects) and coerces numbers.
        # Enforce the published wire types against the original JSON before dispatch.
        missing = self.required.difference(arguments)
        invalid = {
            name
            for name in self.allowed.intersection(arguments)
            if arguments[name] is None
        }
        try:
            self.model.model_validate(arguments, strict=True)
        except InputValidationError as exc:
            for error in exc.errors(include_url=False, include_input=False):
                loc = error["loc"]
                if loc and loc[0] in self.allowed and loc[0] not in missing:
                    invalid.add(".".join(map(str, loc)))
        return ". ".join(
            f"{label}: {', '.join(keys)}"
            for label, keys in (
                ("Missing required fields", sorted(missing)),
                ("Unexpected fields", sorted(arguments.keys() - self.allowed)),
                ("Invalid fields", sorted(invalid)),
            )
            if keys
        )


def compile_tool_inputs(
    name: str,
    schema: dict[str, Any],
    model: type[BaseModel],
    action_fields: dict[str, ActionFields],
) -> dict[str | None, ToolInputs]:
    props = schema["properties"]
    actions = MCP_TOOL_ACTIONS[name]
    common = frozenset(schema.get("required", ()))
    if (
        set(action_fields) != set(actions)
        or tuple(props.get("action", {}).get("enum", ())) != actions
        or bool(actions) != ("action" in common)
    ):
        raise RuntimeError(f"Action contract mismatch for {name}")
    if not actions:
        return {None: ToolInputs(common, frozenset(props), model)}

    compiled: dict[str | None, ToolInputs] = {}
    used = set(common)
    for action, fields in action_fields.items():
        extra = fields.required + fields.optional
        if len(set(extra)) != len(extra) or common.intersection(extra):
            raise RuntimeError(f"Duplicate fields for {name}:{action}")
        required = common.union(fields.required)
        allowed = required.union(fields.optional)
        used.update(allowed)
        compiled[action] = ToolInputs(required, allowed, model)
    if used != props.keys():
        raise RuntimeError(
            f"Field contract mismatch for {name}: {sorted(used ^ props.keys())}"
        )
    return compiled


class McpGovernanceMiddleware:
    """Layer-2 MCP middleware enforcing uniform authentication and strict per-action parameter whitelists."""

    def __init__(
        self,
        authenticator: TicketAuthenticator,
        inputs: dict[str, dict[str | None, ToolInputs]],
    ) -> None:
        self._authenticator = authenticator
        self._inputs = inputs

    async def __call__(
        self,
        ctx: ServerRequestContext[Any, Any],
        call_next: CallNext,
    ) -> HandlerResult:
        method = ctx.method
        req = ctx.request
        headers = req.headers if req is not None else {}
        auth_header = headers.get("authorization") or headers.get("Authorization")

        # Uniform `tools/list`: authenticated AgentSessions all see the same tool catalog.
        if method == "tools/list":
            try:
                await self._authenticator.authenticate_async(auth_header)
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
                caller = await self._authenticator.authenticate_async(auth_header)
            except DomainError as exc:
                logger.info(
                    "mcp.tools_call.auth_denied tool=%r code=%s",
                    tool_name,
                    exc.code.value,
                )
                rejected = _error_call_result(exc.code.value, str(exc))
                rejected.meta = {"starlink/pre_dispatch_error": exc.code.value}
                return rejected

            if not isinstance(tool_name, str) or tool_name not in self._inputs:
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

            variants = self._inputs[tool_name]
            action_key = args.get("action") if None not in variants else None
            if None not in variants and (
                not isinstance(action_key, str) or action_key not in variants
            ):
                return _error_call_result(
                    DomainErrorCode.INVALID_ARGUMENT.value,
                    f"{tool_name} requires an action from {', '.join(MCP_TOOL_ACTIONS[tool_name])}.",
                )
            errors = variants[action_key].errors(args)
            if not errors and tool_name == "message_read":
                errors = invalid_selection(action_key, set(args))
            if errors:
                return _error_call_result(
                    DomainErrorCode.INVALID_ARGUMENT.value, errors
                )

            req.state.starlink_caller = caller
            try:
                result = await call_next(ctx)
            finally:
                del req.state.starlink_caller
            logger.debug(
                "mcp.tools_call.completed principal=%s tool=%s action=%r",
                caller.principal.key,
                tool_name,
                action_key,
            )
            return result

        return await call_next(ctx)
