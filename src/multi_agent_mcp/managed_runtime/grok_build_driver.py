"""Grok Build CLI over ACP. The configured command may be a native proxy executable."""

from __future__ import annotations

import asyncio
import json
import posixpath
import re
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from multi_agent_mcp.domain.canonical import now_ms, workspace_path_compare_key
from multi_agent_mcp.domain.errors import (
    DriverExecutionError,
    TransportFileNotFoundError,
)
from multi_agent_mcp.domain.model.agent import (
    AgentDriverKind,
    GrokBuildEnvConfig,
    GrokBuildSessionRuntimeConfig,
    ModelCatalogProjection,
    ModelEntry,
    ProcessLaunchSpec,
    RegisteredAgent,
    TransportKind,
)
from multi_agent_mcp.domain.model.delivery import (
    AgentConversationSummary,
    AgentPrivateHistoryBlock,
    AgentPrivateHistoryMessage,
    ExecutionStatus,
    NativeExecutionTarget,
    NativeWorkspaceResolution,
    RuntimeInputSubmission,
    RuntimeSubmitAck,
)
from multi_agent_mcp.domain.ports.driver import (
    ExecutionTransportPort,
    RuntimeEventCallbacks,
)
from multi_agent_mcp.managed_runtime.acp_protocol import (
    AcpJsonRpcError,
    AcpStdioConnection,
    flatten_config_option_choices,
)
from multi_agent_mcp.managed_runtime.connected_input import require_native_idle
from multi_agent_mcp.managed_runtime.serial_acp_driver import SerialAcpDriver


def _session_uuid(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise DriverExecutionError(
            "Invalid Grok Build session UUID.", stage="grok_identity", retryable=False
        ) from exc


def _catalog(output: str, cache: Mapping[str, Any]) -> tuple[ModelEntry, ...]:
    """Only the current CLI list grants a model entry. Cache metadata can describe it."""
    details = {
        row["name"]: row
        for row in cache.values()
        if isinstance(row, dict) and isinstance(row.get("name"), str)
    }
    entries = {}
    for line in output.partition("Available models:")[2].splitlines():
        match = re.fullmatch(r"\s*([-*])\s+(\S+)(?:\s+\(default\))?\s*", line)
        if not match:
            continue
        marker, model = match.groups()
        row = details.get(model, {})
        efforts = ()
        for option in row.get("parameterDefinitions") or ():
            match option:
                case {
                    "id": "reasoning_effort",
                    "parameterType": {"enumParameter": {"values": list(values)}},
                }:
                    efforts = tuple(
                        v["value"]
                        for v in values
                        if isinstance(v, dict)
                        and isinstance(v.get("value"), str)
                        and v["value"]
                    )
                    break
        entries[model] = ModelEntry(
            model_id=model,
            display_name=row.get("clientDisplayName") or model,
            is_default=marker == "*",
            effort_support="known_set" if efforts else "unknown",
            supported_efforts=efforts,
        )
    if not entries:
        raise DriverExecutionError(
            "Grok Build did not return an available model list.", stage="grok_models"
        )
    return tuple(entries.values())


def _exported_messages(
    sid: str, text: str, limit: int
) -> tuple[AgentPrivateHistoryMessage, ...]:
    """Project the native Markdown export for display only. Neither identity nor delivery uses these labels."""
    if not text.strip() or limit <= 0:
        return ()
    roles = {
        "## User": "user",
        "## Assistant": "assistant",
        "## Tools": "tool",
        "## System": "system",
    }
    sections = []
    lines = []
    role = None
    fence = None
    for line in text.splitlines():
        if fence is not None:
            if line.strip().startswith(fence):
                fence = None
        elif line.startswith(("```", "~~~")):
            fence = line[:3]
        elif line in roles:
            if role and lines:
                sections.append((role, "\n".join(lines).strip()))
            role = roles[line]
            lines = []
            continue
        lines.append(line)
    if role and lines:
        sections.append((role, "\n".join(lines).strip()))
    if not sections:
        raise DriverExecutionError(
            "Unrecognized Grok Build export.", stage="grok_history", retryable=False
        )
    start = max(0, len(sections) - limit)
    return tuple(
        AgentPrivateHistoryMessage(
            message_id=f"{sid}:{i}",
            role=role,
            blocks=(AgentPrivateHistoryBlock(kind="text", content=body),),
        )
        for i, (role, body) in enumerate(sections[start:], start=start)
    )


class GrokBuildDriver(SerialAcpDriver[GrokBuildSessionRuntimeConfig]):
    driver_kind = AgentDriverKind.GROK_BUILD
    driver_label = "Grok Build"

    @staticmethod
    def build_cli_argv(*, launch_spec: ProcessLaunchSpec, cwd: str) -> tuple[str, ...]:
        return (
            *launch_spec.command,
            "agent",
            "--no-leader",
            *launch_spec.extra_args,
            "stdio",
        )

    async def _root(self, agent: RegisteredAgent) -> str:
        configured = (
            agent.launch_spec.env.get("GROK_HOME") if agent.launch_spec else None
        )
        home = configured or await self._require_transport(agent).resolve_home_dir(
            agent=agent
        )
        segments = ("agent-host",) if configured else (".grok", "agent-host")
        if agent.transport_kind is TransportKind.SSH_PROCESS:
            return posixpath.join(home, *segments)
        return str(Path(home, *segments))

    async def _run_read(self, agent: RegisteredAgent, *args: str) -> str:
        spec = agent.launch_spec
        if not spec:
            raise DriverExecutionError(
                "Missing Grok Build launch command.",
                stage="grok_config",
                retryable=False,
            )
        transport = self._require_transport(agent)
        directory = await transport.create_ephemeral_dir(
            agent=agent, prefix="mam_grok_"
        )
        try:
            handle = await transport.spawn_process(
                agent=agent,
                argv=(*spec.command, *args),
                cwd=directory.dir_path,
                env_overrides=dict(spec.env),
                secret_env=self._resolve_secret_env(spec),
                ephemeral_dir=directory,
            )
            try:
                await handle.close_stdin()
                lines = []
                async with asyncio.timeout(35):
                    while (line := await handle.read_line()) is not None:
                        lines.append(line)
                if not lines:
                    error = await handle.read_stderr_tail()
                    if (
                        args[0] == "export"
                        and "has no conversation content to export" in error
                    ):
                        return ""
                    raise DriverExecutionError(
                        "Grok Build returned no data.", stage="grok_read"
                    )
                return "".join(lines)
            finally:
                await handle.terminate()
        finally:
            await transport.remove_ephemeral_dir(agent=agent, directory=directory)

    async def list_models(self, *, agent: RegisteredAgent) -> ModelCatalogProjection:
        output = await self._run_read(agent, "models")
        root = await self._root(agent)
        try:
            raw = await self._require_transport(agent).read_text_file(
                agent=agent, path=root + "/models_cache.json"
            )
            parsed = json.loads(raw)
            meta = parsed.get("models") if isinstance(parsed, dict) else None
        except (TransportFileNotFoundError, json.JSONDecodeError):
            meta = None
        return ModelCatalogProjection(
            status="ok",
            completeness="authoritative",
            fetched_at_ms=now_ms(),
            probe_protocol_version="grok_build_models_v1",
            models=_catalog(output, meta if isinstance(meta, dict) else {}),
            error=None,
        )

    def _session_params(
        self, cwd: str, servers: list[dict[str, Any]]
    ) -> dict[str, Any]:
        return {
            "cwd": cwd,
            "mcpServers": servers,
            "_meta": {"yoloMode": False, "autoMode": False},
        }

    def _session_identity(
        self, response: Mapping[str, Any], *, bound: str | None, cwd: str
    ) -> str:
        sid = _session_uuid(super()._session_identity(response, bound=bound, cwd=cwd))
        meta = response.get("_meta")
        detail = meta.get("x.ai/sessionDetail") if isinstance(meta, Mapping) else None
        actual = detail.get("cwd") if isinstance(detail, Mapping) else None
        if (
            not isinstance(detail, Mapping)
            or detail.get("sessionId") != sid
            or not isinstance(actual, str)
            or workspace_path_compare_key(actual, is_posix=cwd.startswith("/"))
            != workspace_path_compare_key(cwd, is_posix=cwd.startswith("/"))
        ):
            raise DriverExecutionError(
                "Grok Build returned a different session or working directory.",
                stage="grok_identity",
                retryable=False,
            )
        return sid

    async def _require_available(
        self,
        transport: ExecutionTransportPort,
        agent: RegisteredAgent,
        cwd: str,
        sid: str,
    ) -> None:
        record = await self.resolve_conversation_workspace(
            agent=agent, external_session_id=sid
        )
        if not record.workspace.root or not record.workspace.matches_filter(agent, cwd):
            raise DriverExecutionError(
                "Cannot verify the Grok Build workspace.",
                stage="grok_workspace",
                retryable=False,
            )
        await require_native_idle(transport, agent, await self._root(agent), sid)

    async def _apply_session_configuration(
        self,
        *,
        conn: AcpStdioConnection,
        session_resp: Mapping[str, Any],
        config: GrokBuildSessionRuntimeConfig,
        model: str | None,
        force_reapply: bool,
    ) -> None:
        sid = conn.external_session_id
        stage = "grok_config"
        try:
            if config.mode is not None:
                mode = config.mode.value
                modes = session_resp.get("modes") or {}
                if mode not in {m["id"] for m in modes.get("availableModes", ())}:
                    raise DriverExecutionError(
                        "Grok Build mode unavailable.", stage=stage, retryable=False
                    )
                if force_reapply or modes.get("currentModeId") != mode:
                    await conn.send_rpc(
                        method="session/set_mode",
                        params={"sessionId": sid, "modeId": mode},
                        stage=stage,
                    )
            options = session_resp.get("configOptions", ())
            for key, value in (("model", model), ("reasoning_effort", config.effort)):
                if value is None:
                    continue
                option = next((o for o in options if o.get("id") == key), {})
                if value not in {v for v, _ in flatten_config_option_choices(option)}:
                    raise DriverExecutionError(
                        f"Grok Build does not offer {key}={value}.",
                        stage=stage,
                        retryable=False,
                    )
                if not force_reapply and option.get("currentValue") == value:
                    continue
                resp = await conn.send_rpc(
                    method="session/set_config_option",
                    params={"sessionId": sid, "configId": key, "value": value},
                    stage=stage,
                )
                options = resp.get("configOptions", ())
                if not any(
                    o.get("id") == key and o.get("currentValue") == value
                    for o in options
                ):
                    raise DriverExecutionError(
                        f"Grok Build did not confirm {key}.",
                        stage=stage,
                        retryable=False,
                    )
        except AcpJsonRpcError as exc:
            raise DriverExecutionError(
                f"Grok Build rejected session configuration: {exc.message}",
                stage=stage,
                retryable=False,
            ) from exc

    async def submit_input(
        self, submission: RuntimeInputSubmission, *, callbacks: RuntimeEventCallbacks
    ) -> RuntimeSubmitAck:
        config = submission.session.runtime_config
        if (
            submission.native_connection is not None
            or not isinstance(submission.agent.driver_config, GrokBuildEnvConfig)
            or not isinstance(config, GrokBuildSessionRuntimeConfig)
        ):
            raise DriverExecutionError(
                "Expected a managed Grok Build session.",
                stage="grok_config",
                retryable=False,
            )
        return await self._submit_serial(submission, callbacks=callbacks, rt_cfg=config)

    async def observe_execution(
        self, *, agent: RegisteredAgent, targets: tuple[NativeExecutionTarget, ...]
    ) -> dict[str, ExecutionStatus]:
        rows = await self._require_transport(agent).native_execution_records(
            agent=agent,
            root=await self._root(agent),
            ids=tuple(t.external_session_id for t in targets),
        )
        # A lock alone cannot distinguish an open terminal from a running turn.
        return {
            t.external_session_id: ExecutionStatus.IDLE
            if rows.get(t.external_session_id, {}).get("occupied") is False
            else ExecutionStatus.UNKNOWN
            for t in targets
        }

    async def _records(
        self, agent: RegisteredAgent, sid: str | None
    ) -> tuple[AgentConversationSummary, ...]:
        rows = await self._require_transport(agent).native_workspace_records(
            agent=agent,
            root=await self._root(agent),
            external_session_id=_session_uuid(sid) if sid else None,
        )
        return tuple(
            AgentConversationSummary(
                external_session_id=row["id"],
                title=row["title"] or row["id"],
                updated_at_ms=row["updated_at_ms"],
                workspace=NativeWorkspaceResolution.from_paths(agent, row["declared"]),
            )
            for row in rows
        )

    async def list_conversations(
        self, *, agent: RegisteredAgent, workspace_root: str | None = None
    ) -> tuple[AgentConversationSummary, ...]:
        rows = await self._records(agent, None)
        return tuple(
            sorted(
                (r for r in rows if r.workspace.matches_filter(agent, workspace_root)),
                key=lambda r: r.updated_at_ms,
                reverse=True,
            )
        )

    async def resolve_conversation_workspace(
        self, *, agent: RegisteredAgent, external_session_id: str
    ) -> AgentConversationSummary:
        return AgentConversationSummary.exact(
            agent, external_session_id, await self._records(agent, external_session_id)
        )

    async def read_private_history(
        self,
        *,
        agent: RegisteredAgent,
        external_session_id: str,
        workspace_root: str | None = None,
        limit: int = 100,
    ) -> tuple[AgentPrivateHistoryMessage, ...]:
        row = await self.resolve_conversation_workspace(
            agent=agent, external_session_id=external_session_id
        )
        if not row.workspace.matches_filter(agent, workspace_root):
            raise DriverExecutionError(
                "Grok Build history workspace mismatch.",
                stage="grok_history",
                retryable=False,
            )
        text = await self._run_read(agent, "export", row.external_session_id)
        return _exported_messages(row.external_session_id, text, limit)
