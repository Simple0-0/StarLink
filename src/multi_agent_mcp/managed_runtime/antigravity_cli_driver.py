"""Continuous warm Antigravity CLI Driver (`agy acp --stdio` ACP v1, Elicitation Form Ask + Approve, Native-Default Launch)."""

from __future__ import annotations

import asyncio
import json
import logging
import posixpath
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from multi_agent_mcp.domain.canonical import canonical_sha256, now_ms
from multi_agent_mcp.domain.diagnostics import sanitize_diagnostic_text
from multi_agent_mcp.domain.errors import (
    DeliveryOutcomeUnknownError,
    DomainError,
    DomainErrorCode,
    DriverExecutionError,
)
from multi_agent_mcp.domain.model.agent import (
    AgentDriverKind,
    AntigravityEnvConfig,
    AntigravityExecutionMode,
    AntigravitySessionRuntimeConfig,
    McpCallbackMode,
    ModelCatalogProjection,
    ModelEntry,
    ProcessLaunchSpec,
    RegisteredAgent,
    TransportKind,
)
from multi_agent_mcp.domain.model.delivery import (
    ActiveRuntimeSnapshot,
    AgentConversationSummary,
    AgentDriverEventKind,
    AgentPrivateHistoryBlock,
    AgentPrivateHistoryMessage,
    AgentStreamEvent,
    DeliveryGuarantee,
    DriverCapabilities,
    ExecutionStatus,
    NativeExecutionTarget,
    NativeWorkspaceResolution,
    RuntimeExecutionOutcome,
    RuntimeInputSubmission,
    RuntimeSubmitAck,
)
from multi_agent_mcp.domain.model.runtime_interaction import InteractionKind
from multi_agent_mcp.domain.ports.driver import (
    EphemeralWorkspaceDir,
    ExecutionTransportPort,
    ManagedProcessHandle,
    ManagedTunnelHandle,
    RuntimeEventCallbacks,
)
from multi_agent_mcp.managed_runtime.acp_protocol import (
    ACP_METHOD_NOT_FOUND,
    ACP_PROTOCOL_VERSION,
    AcpJsonRpcError,
    AcpStdioConnection,
    flatten_config_option_choices,
    match_choice_value,
)
from multi_agent_mcp.managed_runtime.connected_input import require_native_idle

logger = logging.getLogger("multi_agent_mcp.managed_runtime.antigravity_cli")

_ACP_CAPABILITIES = DriverCapabilities(
    supports_mid_turn_input=False,
    supports_warm_process=True,
    max_in_flight_inputs=1,
    supports_concurrent_executors=False,
    delivery_guarantee=DeliveryGuarantee.PROCESS_STDIN_DISPATCHED,
    supports_model_listing=True,
    supports_managed_execution=True,
    interaction_kinds=frozenset(
        {InteractionKind.PERMISSION, InteractionKind.USER_INPUT}
    ),
)

_MODE_ALIASES: dict[str, tuple[str, ...]] = {
    "default": ("default", "ask"),
    "accept-edits": ("accept-edits", "accept_edits", "auto_edit", "auto-edit", "code"),
    "auto": ("auto", "always_proceed", "always-proceed", "yolo"),
    "plan": ("plan", "architect", "read_only", "read-only"),
}


def _parse_iso_timestamp_ms(raw: Any) -> int | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return int(dt.timestamp() * 1000)


def _validate_conversation_path_segment(external_session_id: str) -> str:
    if (
        not isinstance(external_session_id, str)
        or not external_session_id.strip()
        or "/" in external_session_id
        or "\\" in external_session_id
        or ".." in external_session_id
        or "\x00" in external_session_id
    ):
        raise DriverExecutionError(
            f"Invalid Antigravity conversation ID '{external_session_id}'.",
            stage="read_private_history",
            retryable=False,
        )
    return external_session_id.strip()


@dataclass
class _AntigravitySessionRuntime:
    session_id: int
    agent_id: int
    runtime_instance_id: str
    agent_snapshot: RegisteredAgent
    transport: ExecutionTransportPort
    handle: ManagedProcessHandle
    conn: AcpStdioConnection
    ephemeral_dir: EphemeralWorkspaceDir | None
    tunnel_handle: ManagedTunnelHandle | None
    runtime_fingerprint: str
    external_session_id: str
    callbacks: RuntimeEventCallbacks
    secret_values_for_redaction: list[str]
    in_flight_input_id: str | None = None
    reserved_count: int = 0
    is_starting: bool = True
    last_activity_monotonic: float = field(default_factory=time.monotonic)
    prompt_task: asyncio.Task[None] | None = None
    closed: bool = False


class AntigravityCliDriver:
    """Drives Antigravity CLI via ACP v1 (`agy acp --stdio`) with native-default launch, Ask + Approve, and unanswered-prompt isolation."""

    def __init__(
        self,
        *,
        transports: dict[TransportKind, ExecutionTransportPort],
        secret_references: Mapping[str, str] | None = None,
        antigravity_data_dir: Path | None = None,
    ) -> None:
        self._transports = dict(transports)
        self._secrets = dict(secret_references or {})
        self._local_data_dir_override = antigravity_data_dir
        self._runtimes: dict[int, _AntigravitySessionRuntime] = {}
        self._session_locks: dict[int, asyncio.Lock] = {}

    @property
    def driver_kind(self) -> AgentDriverKind:
        return AgentDriverKind.ANTIGRAVITY_CLI

    @property
    def capabilities(self) -> DriverCapabilities:
        return _ACP_CAPABILITIES

    def _get_session_lock(self, session_id: int) -> asyncio.Lock:
        lock = self._session_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._session_locks[session_id] = lock
        return lock

    def _require_transport(self, agent: RegisteredAgent) -> ExecutionTransportPort:
        transport = self._transports.get(agent.transport_kind)
        if transport is None:
            raise DriverExecutionError(
                f"No ExecutionTransport registered for '{agent.transport_kind.value}'.",
                stage="transport_lookup",
                retryable=False,
            )
        return transport

    def _resolve_secret_env(self, launch_spec: ProcessLaunchSpec) -> dict[str, str]:
        resolved: dict[str, str] = {}
        for env_key, ref_name in launch_spec.env_secret_refs.items():
            val = self._secrets.get(ref_name)
            if not val:
                raise DriverExecutionError(
                    f"Missing secret reference '{ref_name}' for launch_spec.env_secret_refs['{env_key}'] (MAM_SECRET_{ref_name}).",
                    stage="launch_env",
                    retryable=False,
                )
            resolved[env_key] = val
        return resolved

    def compute_runtime_fingerprint(
        self,
        *,
        submission: RuntimeInputSubmission,
    ) -> str:
        secret_env = (
            self._resolve_secret_env(submission.agent.launch_spec)
            if submission.agent.launch_spec is not None
            else {}
        )
        mcp_part: dict[str, object] | None = None
        if submission.mcp_endpoint is not None:
            mcp_part = {
                "headers_sha256": canonical_sha256(
                    dict(submission.mcp_endpoint.headers)
                ),
                "mcp_path": submission.mcp_endpoint.mcp_path,
                "server_name": submission.mcp_endpoint.server_name,
                "tunnel_local_port": submission.mcp_endpoint.tunnel_local_port,
                "url": submission.mcp_endpoint.url,
            }
        return canonical_sha256(
            {
                "additional_workspaces": list(submission.session.additional_workspaces),
                "config_version": submission.session.config_version,
                "driver_config": submission.agent.driver_config.to_dict(),
                "launch_spec": (
                    submission.agent.launch_spec.to_dict()
                    if submission.agent.launch_spec is not None
                    else None
                ),
                "mcp_callback": (
                    submission.agent.mcp_callback.to_dict()
                    if submission.agent.mcp_callback is not None
                    else None
                ),
                "mcp_endpoint": mcp_part,
                "model": submission.session.model,
                "resolved_secret_env_sha256": canonical_sha256(dict(secret_env)),
                "runtime_config": submission.session.runtime_config.to_dict(),
                "transport": submission.agent.transport.to_dict(),
                "workspace_root": submission.session.workspace_root,
            }
        )

    async def observe_execution(
        self, *, agent: RegisteredAgent, targets: tuple[NativeExecutionTarget, ...]
    ) -> dict[str, ExecutionStatus]:
        transport, root = await self._resolve_data_dir(agent=agent)
        ids = tuple(t.external_session_id for t in targets)
        rows = await transport.native_execution_records(agent=agent, root=root, ids=ids)
        return {sid: self._execution_status(rows.get(sid, {})) for sid in ids}

    @staticmethod
    def _execution_status(row: dict[str, object]) -> ExecutionStatus:
        if row.get("killed") is not False:
            return ExecutionStatus.UNKNOWN
        if (
            row.get("status") == "CASCADE_RUN_STATUS_IDLE"
            and row.get("not_fully_idle") is False
            and row.get("has_waiting_steps") is False
        ):
            return ExecutionStatus.IDLE
        if (
            row.get("status") == "CASCADE_RUN_STATUS_RUNNING"
            and row.get("occupied") is True
        ):
            return (
                ExecutionStatus.WAITING_INTERACTION
                if row["has_waiting_steps"]
                else ExecutionStatus.RUNNING
            )
        return ExecutionStatus.UNKNOWN

    def get_active_runtime_state(
        self, *, session_id: int
    ) -> ActiveRuntimeSnapshot | None:
        rt = self._runtimes.get(session_id)
        if rt is None or rt.closed or rt.conn.tainted_unanswered_ask:
            return None
        if not rt.handle.is_running or (
            rt.tunnel_handle is not None and not rt.tunnel_handle.is_alive
        ):
            return None
        in_flight = (
            (rt.in_flight_input_id,) if rt.in_flight_input_id is not None else ()
        )
        return ActiveRuntimeSnapshot(
            session_id=session_id,
            agent_id=rt.agent_id,
            runtime_instance_id=rt.runtime_instance_id,
            runtime_fingerprint=rt.runtime_fingerprint,
            external_session_id=rt.external_session_id or None,
            turn_active=rt.prompt_task is not None and not rt.prompt_task.done(),
            tracked_input_ids=in_flight,
            supports_mid_turn_now=False,  # ACP v1 rejects mid-turn prompt during turn/waits (-32603)
            last_activity_monotonic=max(
                rt.last_activity_monotonic, rt.conn.last_activity_monotonic
            ),
            is_starting=rt.is_starting,
            has_pending_server_request=rt.conn.has_pending_interactions,
            active_interaction_kinds=self.capabilities.interaction_kinds,
            pending_interaction_count=rt.conn.pending_interaction_count,
        )

    def list_active_runtime_snapshots(
        self, *, agent_id: int | None = None
    ) -> tuple[ActiveRuntimeSnapshot, ...]:
        snaps: list[ActiveRuntimeSnapshot] = []
        for sid in list(self._runtimes.keys()):
            snap = self.get_active_runtime_state(session_id=sid)
            if snap is None:
                continue
            if agent_id is not None and snap.agent_id != agent_id:
                continue
            snaps.append(snap)
        return tuple(snaps)

    @staticmethod
    def _parse_models_output(raw_output: str) -> list[ModelEntry]:
        text = raw_output.strip()
        if not text:
            return []
        entries: list[ModelEntry] = []
        seen: set[str] = set()
        if text[0] in "{[":
            try:
                parsed = json.loads(text)
                items = (
                    parsed
                    if isinstance(parsed, list)
                    else (
                        parsed.get("models") or parsed.get("data") or []
                        if isinstance(parsed, dict)
                        else []
                    )
                )
                for item in items:
                    if isinstance(item, Mapping):
                        mid = str(
                            item.get("model_id")
                            or item.get("id")
                            or item.get("model")
                            or ""
                        ).strip()
                        dname = (
                            str(
                                item.get("displayName") or item.get("name") or mid
                            ).strip()
                            or mid
                        )
                        is_def = bool(
                            item.get("isDefault", item.get("is_default", False))
                        )
                    elif isinstance(item, str):
                        mid = item.strip()
                        dname = mid
                        is_def = False
                    else:
                        continue
                    if mid and mid not in seen:
                        seen.add(mid)
                        entries.append(
                            ModelEntry(
                                model_id=mid,
                                display_name=dname,
                                is_default=is_def,
                                effort_support="unknown",
                            )
                        )
                return entries
            except json.JSONDecodeError:
                pass

        # Parse `agy --no-server models` preserving real display_name (tab-delimited or two-column)
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if (
                not line
                or line.startswith(("#", "-", "="))
                or line.lower().startswith(("available ", "model", "name ", "usage:"))
            ):
                continue
            is_default = "(default)" in line.lower() or line.startswith("*")
            cleaned = line.lstrip("*-• ").strip()
            if "\t" in cleaned:
                cols = [c.strip() for c in cleaned.split("\t") if c.strip()]
                mid = cols[0].strip(",:")
                dname = cols[1] if len(cols) > 1 else mid
            else:
                parts = cleaned.split(None, 1)
                if not parts:
                    continue
                mid = parts[0].strip(",:")
                dname = parts[1].strip() if len(parts) > 1 else mid
            if not mid or mid in seen or len(mid) > 128 or " " in mid:
                continue
            seen.add(mid)
            entries.append(
                ModelEntry(
                    model_id=mid,
                    display_name=dname or mid,
                    is_default=is_default,
                    effort_support="unknown",
                )
            )
        return entries

    async def list_models(self, *, agent: RegisteredAgent) -> ModelCatalogProjection:
        if agent.launch_spec is None:
            raise DriverExecutionError(
                "AntigravityCliDriver requires launch_spec.",
                stage="agy_model_list",
                retryable=False,
            )
        transport = self._require_transport(agent)
        secret_env = self._resolve_secret_env(agent.launch_spec)
        secret_values = list(self._secrets.values())
        argv = (*agent.launch_spec.command, "--no-server", "models")

        eph_dir: EphemeralWorkspaceDir | None = None
        handle: ManagedProcessHandle | None = None
        try:
            eph_dir = await transport.create_ephemeral_dir(
                agent=agent, prefix="mam_agy_models_"
            )
            handle = await transport.spawn_process(
                agent=agent,
                argv=argv,
                cwd=eph_dir.dir_path,
                env_overrides=dict(agent.launch_spec.env),
                secret_env=secret_env,
                ephemeral_dir=eph_dir,
            )
            await handle.close_stdin()

            async def _collect_all() -> str:
                assert handle is not None
                lines: list[str] = []
                while True:
                    chunk = await handle.read_line()
                    if chunk is None:
                        break
                    lines.append(chunk)
                return "".join(lines)

            output = await asyncio.wait_for(_collect_all(), timeout=20.0)
            models = self._parse_models_output(output)
            if not models:
                stderr_tail = await handle.read_stderr_tail()
                raise DriverExecutionError(
                    sanitize_diagnostic_text(
                        f"agy --no-server models returned no parseable models. stderr={stderr_tail}",
                        secret_values=secret_values,
                    ),
                    stage="agy_model_list",
                    retryable=True,
                )
            return ModelCatalogProjection(
                status="ok",
                completeness="hint",
                fetched_at_ms=now_ms(),
                probe_protocol_version="agy_cli_models_v1",
                models=tuple(models),
                error=None,
            )
        finally:
            if handle is not None:
                try:
                    await handle.terminate()
                except Exception:
                    pass
            if eph_dir is not None:
                try:
                    await transport.remove_ephemeral_dir(agent=agent, directory=eph_dir)
                except Exception:
                    pass

    @staticmethod
    def build_cli_argv(
        *,
        launch_spec: ProcessLaunchSpec,
        config: AntigravitySessionRuntimeConfig,
        additional_workspaces: tuple[str, ...] = (),
    ) -> tuple[str, ...]:
        """Native-default launch: inject ONLY `acp --stdio`, `--add-dir`, and explicitly configured flags."""
        argv: list[str] = list(launch_spec.command)
        if not argv or argv[-1] != "acp":
            argv.append("acp")
        argv.append("--stdio")
        for extra_dir in additional_workspaces:
            argv.extend(["--add-dir", extra_dir])
        if config.mode is AntigravityExecutionMode.BYPASS_PERMISSIONS:
            argv.append("--dangerously-skip-permissions")
        if config.sandbox is True:
            argv.append("--sandbox")
        if config.agent_name:
            argv.extend(["--agent", config.agent_name])
        argv.extend(launch_spec.extra_args)
        return tuple(argv)

    @staticmethod
    def _build_acp_mcp_servers(
        submission: RuntimeInputSubmission,
        effective_url: str | None,
    ) -> list[dict[str, Any]]:
        if submission.mcp_endpoint is None or not effective_url:
            return []
        headers = [
            {"name": str(k), "value": str(v)}
            for k, v in submission.mcp_endpoint.headers.items()
        ]
        return [
            {
                "headers": headers,
                "name": submission.mcp_endpoint.server_name,
                "type": "http",
                "url": effective_url,
            }
        ]

    async def _apply_session_configuration(
        self,
        *,
        conn: AcpStdioConnection,
        session_resp: Mapping[str, Any],
        config: AntigravitySessionRuntimeConfig,
        model: str | None,
    ) -> None:
        """Apply ONLY explicitly specified mode/model/effort, refreshing configOptions after every change.

        When `config.mode is None`, no mode change is sent so native defaults & `~/.gemini/antigravity-cli/settings.json` govern.
        When `config.mode` IS explicit (including explicit `DEFAULT`), it MUST be applied strictly (never skipped or downgraded).
        """
        raw_cfgs = session_resp.get("configOptions")
        config_options: list[dict[str, Any]] = (
            [c for c in raw_cfgs if isinstance(c, dict)]
            if isinstance(raw_cfgs, list)
            else []
        )
        modes_state = (
            session_resp.get("modes")
            if isinstance(session_resp.get("modes"), dict)
            else {}
        )
        models_state = (
            session_resp.get("models")
            if isinstance(session_resp.get("models"), dict)
            else {}
        )

        def _refresh_from_response(resp: Mapping[str, Any]) -> None:
            nonlocal config_options
            updated = resp.get("configOptions")
            if isinstance(updated, list):
                config_options = [c for c in updated if isinstance(c, dict)]

        def _find_config_option(
            *, ids: tuple[str, ...], categories: tuple[str, ...]
        ) -> dict[str, Any] | None:
            for cfg in config_options:
                cid = str(cfg.get("id") or "").lower()
                cat = str(cfg.get("category") or "").lower()
                if cid in ids or cat in categories:
                    return cfg
            return None

        # 1. Explicit Execution Mode (None = follow native default; explicit DEFAULT IS applied!)
        if (
            config.mode is not None
            and config.mode is not AntigravityExecutionMode.BYPASS_PERMISSIONS
        ):
            desired_mode = config.mode.value
            aliases = _MODE_ALIASES.get(desired_mode, ())
            mode_cfg = _find_config_option(ids=("mode",), categories=("mode",))
            if mode_cfg is not None:
                choices = flatten_config_option_choices(mode_cfg)
                resolved_mode = (
                    match_choice_value(desired_mode, choices, aliases=aliases)
                    or desired_mode
                )
                if str(mode_cfg.get("currentValue") or "") != resolved_mode:
                    try:
                        res = await conn.send_rpc(
                            method="session/set_config_option",
                            params={
                                "configId": str(mode_cfg.get("id") or "mode"),
                                "sessionId": conn.external_session_id,
                                "value": resolved_mode,
                            },
                            stage="acp_set_mode",
                        )
                        _refresh_from_response(res)
                    except AcpJsonRpcError as exc:
                        raise DriverExecutionError(
                            f"Antigravity ACP rejected explicit mode '{resolved_mode}': {exc.message}",
                            stage="acp_set_mode",
                            retryable=False,
                        ) from exc
            else:
                avail_modes = modes_state.get("availableModes")
                mode_choices: list[tuple[str, str]] = []
                if isinstance(avail_modes, list):
                    for m in avail_modes:
                        if isinstance(m, dict) and m.get("id"):
                            mid = str(m["id"])
                            mode_choices.append((mid, str(m.get("name") or mid)))
                resolved_mode = (
                    match_choice_value(desired_mode, mode_choices, aliases=aliases)
                    or desired_mode
                )
                cur_mode = str(modes_state.get("currentModeId") or "")
                if cur_mode != resolved_mode:
                    try:
                        res = await conn.send_rpc(
                            method="session/set_mode",
                            params={
                                "modeId": resolved_mode,
                                "sessionId": conn.external_session_id,
                            },
                            stage="acp_set_mode",
                        )
                        _refresh_from_response(res)
                    except AcpJsonRpcError as exc:
                        raise DriverExecutionError(
                            f"Antigravity ACP rejected explicit mode '{resolved_mode}': {exc.message}",
                            stage="acp_set_mode",
                            retryable=False,
                        ) from exc

        # 2. Explicit Model selection
        if model is not None:
            model_cfg = _find_config_option(ids=("model",), categories=("model",))
            if model_cfg is not None:
                choices = flatten_config_option_choices(model_cfg)
                resolved_model = match_choice_value(model, choices) or model
                if str(model_cfg.get("currentValue") or "") != resolved_model:
                    try:
                        res = await conn.send_rpc(
                            method="session/set_config_option",
                            params={
                                "configId": str(model_cfg.get("id") or "model"),
                                "sessionId": conn.external_session_id,
                                "value": resolved_model,
                            },
                            stage="acp_set_model",
                        )
                        _refresh_from_response(res)
                    except AcpJsonRpcError as exc:
                        raise DriverExecutionError(
                            f"Antigravity ACP rejected model '{resolved_model}': {exc.message}",
                            stage="acp_set_model",
                            retryable=False,
                        ) from exc
            else:
                avail_models = models_state.get("availableModels")
                model_choices: list[tuple[str, str]] = []
                if isinstance(avail_models, list):
                    for m in avail_models:
                        if isinstance(m, dict):
                            mid = str(m.get("modelId") or m.get("id") or "")
                            if mid:
                                model_choices.append((mid, str(m.get("name") or mid)))
                resolved_model = match_choice_value(model, model_choices) or model
                cur_model = str(models_state.get("currentModelId") or "")
                if cur_model != resolved_model:
                    try:
                        method = (
                            "session/set_model"
                            if models_state
                            else "session/set_config_option"
                        )
                        params = (
                            {
                                "modelId": resolved_model,
                                "sessionId": conn.external_session_id,
                            }
                            if models_state
                            else {
                                "configId": "model",
                                "sessionId": conn.external_session_id,
                                "value": resolved_model,
                            }
                        )
                        res = await conn.send_rpc(
                            method=method, params=params, stage="acp_set_model"
                        )
                        _refresh_from_response(res)
                    except AcpJsonRpcError as exc:
                        if not models_state and exc.code == ACP_METHOD_NOT_FOUND:
                            try:
                                res2 = await conn.send_rpc(
                                    method="session/set_model",
                                    params={
                                        "modelId": resolved_model,
                                        "sessionId": conn.external_session_id,
                                    },
                                    stage="acp_set_model",
                                )
                                _refresh_from_response(res2)
                            except AcpJsonRpcError as exc2:
                                raise DriverExecutionError(
                                    f"Antigravity ACP rejected model '{resolved_model}': {exc2.message}",
                                    stage="acp_set_model",
                                    retryable=False,
                                ) from exc2
                        else:
                            raise DriverExecutionError(
                                f"Antigravity ACP rejected model '{resolved_model}': {exc.message}",
                                stage="acp_set_model",
                                retryable=False,
                            ) from exc

        # 3. Explicit Reasoning effort / thought level (checked against FRESH configOptions!)
        if config.effort is not None:
            effort_cfg = _find_config_option(
                ids=("thought_level", "effort", "reasoning_effort"),
                categories=("thought_level", "effort"),
            )
            if effort_cfg is None:
                raise DriverExecutionError(
                    f"Explicit effort '{config.effort}' was requested, but Antigravity ACP did not expose an effort/thought_level option.",
                    stage="acp_set_effort",
                    retryable=False,
                )
            choices = flatten_config_option_choices(effort_cfg)
            matched = match_choice_value(config.effort, choices)
            if choices and matched is None:
                raise DriverExecutionError(
                    f"Antigravity ACP does not support effort '{config.effort}' (available: {[c[0] for c in choices]}).",
                    stage="acp_set_effort",
                    retryable=False,
                )
            resolved_eff = matched or config.effort
            if str(effort_cfg.get("currentValue") or "") != resolved_eff:
                try:
                    res = await conn.send_rpc(
                        method="session/set_config_option",
                        params={
                            "configId": str(effort_cfg.get("id") or "thought_level"),
                            "sessionId": conn.external_session_id,
                            "value": resolved_eff,
                        },
                        stage="acp_set_effort",
                    )
                    _refresh_from_response(res)
                except AcpJsonRpcError as exc:
                    raise DriverExecutionError(
                        f"Antigravity ACP rejected effort '{resolved_eff}': {exc.message}",
                        stage="acp_set_effort",
                        retryable=False,
                    ) from exc

    async def submit_input(
        self,
        submission: RuntimeInputSubmission,
        *,
        callbacks: RuntimeEventCallbacks,
    ) -> RuntimeSubmitAck:
        env_cfg = submission.agent.driver_config
        if not isinstance(env_cfg, AntigravityEnvConfig):
            raise DriverExecutionError(
                "AntigravityCliDriver requires AntigravityEnvConfig.",
                stage="driver_config",
                retryable=False,
            )
        rt_cfg = submission.session.runtime_config
        if not isinstance(rt_cfg, AntigravitySessionRuntimeConfig):
            raise DriverExecutionError(
                "AntigravityCliDriver requires AntigravitySessionRuntimeConfig.",
                stage="driver_config",
                retryable=False,
            )
        if submission.agent.launch_spec is None:
            raise DriverExecutionError(
                "AntigravityCliDriver requires launch_spec.",
                stage="driver_config",
                retryable=False,
            )
        cwd = submission.session.workspace_root
        if cwd is None:
            raise DriverExecutionError(
                "AntigravityCliDriver requires AgentSession.workspace_root.",
                stage="driver_config",
                retryable=False,
            )

        session_id = submission.session.session_id
        transport = self._require_transport(submission.agent)
        secret_env = self._resolve_secret_env(submission.agent.launch_spec)
        secret_values = list(self._secrets.values())
        if submission.mcp_endpoint is not None:
            secret_values.extend(submission.mcp_endpoint.headers.values())

        desired_fp = self.compute_runtime_fingerprint(submission=submission)

        async with self._get_session_lock(session_id):
            existing = self._runtimes.get(session_id)
            if existing is not None and not existing.closed:
                if (
                    existing.in_flight_input_id is not None
                    or existing.conn.has_pending_interactions
                    or (
                        existing.prompt_task is not None
                        and not existing.prompt_task.done()
                    )
                ):
                    raise DriverExecutionError(
                        "Antigravity ACP v1 runtime is currently executing a prompt or awaiting interaction.",
                        code=DomainErrorCode.RUNTIME_BUSY,
                        stage="runtime_busy",
                        retryable=True,
                    )

            can_reuse = (
                existing is not None
                and not existing.closed
                and not existing.conn.tainted_unanswered_ask
                and existing.handle.is_running
                and not existing.handle.is_write_corrupted
                and existing.runtime_fingerprint == desired_fp
                and (existing.tunnel_handle is None or existing.tunnel_handle.is_alive)
                and (
                    submission.session.external_session_id is None
                    or existing.external_session_id
                    == submission.session.external_session_id
                )
                and (
                    submission.runtime_instance_id is None
                    or existing.runtime_instance_id == submission.runtime_instance_id
                )
            )

            freshly_spawned = False
            if can_reuse:
                assert existing is not None
                rt = existing
                rt.callbacks = callbacks
                rt.conn.callbacks = callbacks
                rt.reserved_count += 1
            else:
                if existing is not None and not existing.closed:
                    await self._close_runtime_locked(
                        session_id,
                        reason="fingerprint_rotated",
                        callbacks=existing.callbacks,
                    )

                if submission.session.external_session_id:
                    _, root = await self._resolve_data_dir(agent=submission.agent)
                    await require_native_idle(
                        transport,
                        submission.agent,
                        root,
                        submission.session.external_session_id,
                    )
                rt_id = submission.runtime_instance_id or f"rt_{uuid.uuid4().hex[:20]}"
                eph_dir: EphemeralWorkspaceDir | None = None
                tunnel_handle: ManagedTunnelHandle | None = None
                handle: ManagedProcessHandle | None = None
                conn: AcpStdioConnection | None = None
                try:
                    effective_url: str | None = None
                    if submission.mcp_endpoint is not None:
                        if (
                            submission.agent.mcp_callback is not None
                            and submission.agent.mcp_callback.mode
                            is McpCallbackMode.SSH_REVERSE_TUNNEL
                        ):
                            if submission.mcp_endpoint.tunnel_local_port is None:
                                raise DriverExecutionError(
                                    "SSH reverse tunnel requires tunnel_local_port on McpHttpEndpointSpec.",
                                    stage="ssh_reverse_tunnel",
                                    retryable=False,
                                )
                            tunnel_handle = await transport.open_reverse_tunnel(
                                agent=submission.agent,
                                local_port=submission.mcp_endpoint.tunnel_local_port,
                                mcp_path=submission.mcp_endpoint.mcp_path,
                            )
                            effective_url = tunnel_handle.endpoint.remote_mcp_url
                        else:
                            effective_url = submission.mcp_endpoint.url

                    if (
                        submission.agent.transport_kind is TransportKind.SSH_PROCESS
                        and (bool(submission.agent.launch_spec.env) or bool(secret_env))
                    ):
                        eph_dir = await transport.create_ephemeral_dir(
                            agent=submission.agent, prefix="mam_agy_"
                        )

                    argv = self.build_cli_argv(
                        launch_spec=submission.agent.launch_spec,
                        config=rt_cfg,
                        additional_workspaces=submission.session.additional_workspaces,
                    )
                    handle = await transport.spawn_process(
                        agent=submission.agent,
                        argv=argv,
                        cwd=cwd,
                        env_overrides=dict(submission.agent.launch_spec.env),
                        secret_env=secret_env,
                        ephemeral_dir=eph_dir,
                    )
                    conn = AcpStdioConnection(
                        session_id=session_id,
                        runtime_instance_id=rt_id,
                        handle=handle,
                        callbacks=callbacks,
                        secret_values=secret_values,
                        supports_elicitation_form=True,
                        driver_label="Antigravity",
                    )
                    conn.start_reader()

                    # Step 1: ACP initialize explicitly advertising elicitation.form capability
                    try:
                        init_res = await conn.send_rpc(
                            method="initialize",
                            params={
                                "clientCapabilities": {"elicitation": {"form": {}}},
                                "clientInfo": {
                                    "name": "multi-agent-mcp",
                                    "version": "0.1.0",
                                },
                                "protocolVersion": ACP_PROTOCOL_VERSION,
                            },
                            stage="acp_initialize",
                        )
                    except AcpJsonRpcError as exc:
                        raise DriverExecutionError(
                            f"Antigravity ACP initialize failed: {exc.message}",
                            stage="acp_initialize",
                            retryable=True,
                        ) from exc

                    agent_caps = init_res.get("agentCapabilities")
                    load_supported = bool(
                        isinstance(agent_caps, dict) and agent_caps.get("loadSession")
                    )
                    mcp_servers = self._build_acp_mcp_servers(submission, effective_url)

                    # Step 2: ACP session/load (strict ID match!) or session/new
                    if submission.session.external_session_id is not None:
                        if not load_supported:
                            raise DriverExecutionError(
                                "Antigravity ACP server does not advertise loadSession capability for bound external_session_id.",
                                stage="acp_session_load",
                                retryable=False,
                            )
                        try:
                            session_resp = await conn.send_rpc(
                                method="session/load",
                                params={
                                    "cwd": cwd,
                                    "mcpServers": mcp_servers,
                                    "sessionId": submission.session.external_session_id,
                                },
                                stage="acp_session_load",
                            )
                        except AcpJsonRpcError as exc:
                            raise DriverExecutionError(
                                f"Antigravity ACP session/load failed: {exc.message}",
                                stage="acp_session_load",
                                retryable=True,
                            ) from exc
                        returned_sid = str(session_resp.get("sessionId") or "").strip()
                        if (
                            returned_sid
                            and returned_sid != submission.session.external_session_id
                        ):
                            raise DriverExecutionError(
                                f"Antigravity ACP session/load returned mismatched sessionId '{returned_sid}' "
                                f"(expected '{submission.session.external_session_id}').",
                                stage="acp_session_load_mismatch",
                                retryable=False,
                            )
                        acp_sid = submission.session.external_session_id
                    else:
                        try:
                            session_resp = await conn.send_rpc(
                                method="session/new",
                                params={
                                    "cwd": cwd,
                                    "mcpServers": mcp_servers,
                                },
                                stage="acp_session_new",
                            )
                        except AcpJsonRpcError as exc:
                            raise DriverExecutionError(
                                f"Antigravity ACP session/new failed: {exc.message}",
                                stage="acp_session_new",
                                retryable=True,
                            ) from exc
                        acp_sid = str(session_resp.get("sessionId") or "").strip()
                        if not acp_sid:
                            raise DriverExecutionError(
                                "Antigravity ACP session/new returned an empty sessionId.",
                                stage="acp_session_new",
                                retryable=False,
                            )
                        await callbacks.on_session_bound(
                            session_id=session_id,
                            runtime_instance_id=rt_id,
                            delivery_id=submission.delivery_id,
                            external_session_id=acp_sid,
                        )
                        await callbacks.on_stream_event(
                            session_id=session_id,
                            runtime_instance_id=rt_id,
                            event=AgentStreamEvent(
                                kind=AgentDriverEventKind.SESSION_INIT,
                                external_session_id=acp_sid,
                            ),
                        )

                    conn.external_session_id = acp_sid

                    # Step 3: Apply ONLY explicitly configured mode / model / effort
                    await self._apply_session_configuration(
                        conn=conn,
                        session_resp=session_resp,
                        config=rt_cfg,
                        model=submission.session.model,
                    )
                except Exception:
                    if conn is not None:
                        await conn.aclose(send_cancel=False, reason="startup_failed")
                    if handle is not None:
                        await handle.terminate()
                    if eph_dir is not None:
                        await transport.remove_ephemeral_dir(
                            agent=submission.agent, directory=eph_dir
                        )
                    if tunnel_handle is not None:
                        await tunnel_handle.close()
                    raise

                rt = _AntigravitySessionRuntime(
                    session_id=session_id,
                    agent_id=submission.agent.agent_id,
                    runtime_instance_id=rt_id,
                    agent_snapshot=submission.agent,
                    transport=transport,
                    handle=handle,
                    conn=conn,
                    ephemeral_dir=eph_dir,
                    tunnel_handle=tunnel_handle,
                    runtime_fingerprint=desired_fp,
                    external_session_id=acp_sid,
                    callbacks=callbacks,
                    secret_values_for_redaction=secret_values,
                    reserved_count=1,
                    is_starting=True,
                )
                self._runtimes[session_id] = rt
                freshly_spawned = True

            # Write-Ahead Commitment Point
            try:
                dispatch_started_ms = await callbacks.before_external_dispatch(
                    session_id=session_id,
                    runtime_instance_id=rt.runtime_instance_id,
                    delivery_id=submission.delivery_id,
                    input_id=submission.input_id,
                )
            except BaseException:
                rt.reserved_count = max(0, rt.reserved_count - 1)
                if freshly_spawned and rt.in_flight_input_id is None:
                    await self._close_runtime_locked(
                        session_id,
                        reason="pre_dispatch_aborted",
                        callbacks=callbacks,
                    )
                raise

            rt.in_flight_input_id = submission.input_id
            rt.is_starting = False
            rt.last_activity_monotonic = time.monotonic()
            rt.conn.begin_turn_collection(submission.input_id)
            rt.reserved_count = max(0, rt.reserved_count - 1)

            rt.prompt_task = asyncio.create_task(
                self._run_prompt_turn(
                    rt=rt,
                    submission=submission,
                    callbacks=callbacks,
                )
            )
            return RuntimeSubmitAck(
                runtime_instance_id=rt.runtime_instance_id,
                accepted_mid_turn=False,
                dispatch_started_at_ms=dispatch_started_ms,
                delivery_guarantee=self.capabilities.delivery_guarantee,
                immediate_outcome=None,
            )

    async def _run_prompt_turn(
        self,
        *,
        rt: _AntigravitySessionRuntime,
        submission: RuntimeInputSubmission,
        callbacks: RuntimeEventCallbacks,
    ) -> None:
        try:
            prompt_res = await rt.conn.send_rpc(
                method="session/prompt",
                params={
                    "prompt": [{"text": submission.prompt_text, "type": "text"}],
                    "sessionId": rt.external_session_id,
                },
                stage="acp_session_prompt",
                timeout=None,  # Turn duration is owned by the native session.
                post_dispatch=True,
            )
        except asyncio.CancelledError:
            raise
        except AcpJsonRpcError as exc:
            err = DeliveryOutcomeUnknownError(
                f"Antigravity ACP session/prompt failed: {exc.message}",
                stage="acp_prompt_error",
            )
            async with self._get_session_lock(rt.session_id):
                if self._runtimes.get(rt.session_id) is rt and not rt.closed:
                    await self._close_runtime_locked(
                        rt.session_id,
                        reason="acp_prompt_error",
                        callbacks=callbacks,
                        fail_in_flight_error=err,
                    )
            return
        except DeliveryOutcomeUnknownError as exc:
            async with self._get_session_lock(rt.session_id):
                if self._runtimes.get(rt.session_id) is rt and not rt.closed:
                    await self._close_runtime_locked(
                        rt.session_id,
                        reason=exc.stage,
                        callbacks=callbacks,
                        fail_in_flight_error=exc,
                    )
            return
        except Exception as exc:
            err = DeliveryOutcomeUnknownError(
                sanitize_diagnostic_text(
                    f"Unexpected Antigravity ACP prompt failure: {exc}",
                    secret_values=rt.secret_values_for_redaction,
                ),
                stage="acp_prompt_error",
            )
            async with self._get_session_lock(rt.session_id):
                if self._runtimes.get(rt.session_id) is rt and not rt.closed:
                    await self._close_runtime_locked(
                        rt.session_id,
                        reason="acp_prompt_error",
                        callbacks=callbacks,
                        fail_in_flight_error=err,
                    )
            return

        final_txt, dangling_ask = rt.conn.finish_turn_collection()
        raw_stop = prompt_res.get("stopReason")
        stop_reason = raw_stop if isinstance(raw_stop, str) else "invalid"
        base_ack: dict[str, Any] = {
            "delivery_id": submission.delivery_id,
            "external_session_id": rt.external_session_id,
            "stop_reason": stop_reason,
        }

        if stop_reason == "end_turn":
            outcome = RuntimeExecutionOutcome(
                session_id=rt.session_id,
                runtime_instance_id=rt.runtime_instance_id,
                settled_input_ids=(submission.input_id,),
                delivery_guarantee=self.capabilities.delivery_guarantee,
                external_session_id=rt.external_session_id,
                ack_payload=base_ack,
                assistant_text=final_txt,
            )
        elif stop_reason in ("max_tokens", "max_turn_requests"):
            outcome = RuntimeExecutionOutcome(
                session_id=rt.session_id,
                runtime_instance_id=rt.runtime_instance_id,
                settled_input_ids=(submission.input_id,),
                delivery_guarantee=self.capabilities.delivery_guarantee,
                external_session_id=rt.external_session_id,
                ack_payload={**base_ack, "turn_incomplete": True},
                assistant_text=final_txt,
            )
        elif stop_reason == "refusal":
            outcome = RuntimeExecutionOutcome(
                session_id=rt.session_id,
                runtime_instance_id=rt.runtime_instance_id,
                settled_input_ids=(submission.input_id,),
                delivery_guarantee=self.capabilities.delivery_guarantee,
                external_session_id=rt.external_session_id,
                ack_payload={**base_ack, "agent_refused": True},
                assistant_text=final_txt,
            )
        elif stop_reason == "cancelled":
            outcome = RuntimeExecutionOutcome(
                session_id=rt.session_id,
                runtime_instance_id=rt.runtime_instance_id,
                settled_input_ids=(submission.input_id,),
                delivery_guarantee=self.capabilities.delivery_guarantee,
                external_session_id=rt.external_session_id,
                ack_payload=base_ack,
                assistant_text=final_txt,
                error=DomainError(
                    DomainErrorCode.TURN_CANCELLED,
                    "Antigravity ACP turn finished with stopReason='cancelled'.",
                ),
                fatal_runtime_closed=False,
            )
        else:
            err = DeliveryOutcomeUnknownError(
                f"Antigravity ACP turn finished with error/unknown stopReason={raw_stop!r}.",
                stage="acp_prompt_error",
            )
            async with self._get_session_lock(rt.session_id):
                if self._runtimes.get(rt.session_id) is rt and not rt.closed:
                    await self._close_runtime_locked(
                        rt.session_id,
                        reason="acp_prompt_error",
                        callbacks=callbacks,
                        fail_in_flight_error=err,
                    )
            return

        if outcome.error is None:
            await callbacks.on_stream_event(
                session_id=rt.session_id,
                runtime_instance_id=rt.runtime_instance_id,
                event=AgentStreamEvent(
                    kind=AgentDriverEventKind.TURN_COMPLETED,
                    external_session_id=rt.external_session_id,
                    text=final_txt,
                ),
            )
        persisted = await callbacks.on_execution_outcome(outcome)
        if (
            submission.input_id in persisted
            and rt.in_flight_input_id == submission.input_id
        ):
            rt.in_flight_input_id = None
        rt.last_activity_monotonic = time.monotonic()

        # Anomaly guard: if end_turn returned while ask_question stayed pending without elicitation/create,
        # tear down the tainted warm process so the next message cold-reloads cleanly instead of answering the question!
        if dangling_ask:
            async with self._get_session_lock(rt.session_id):
                if self._runtimes.get(rt.session_id) is rt and not rt.closed:
                    await self._close_runtime_locked(
                        rt.session_id,
                        reason="dangling_ask_question_guard",
                        callbacks=callbacks,
                    )

    async def _close_runtime_locked(
        self,
        session_id: int,
        *,
        reason: str,
        callbacks: RuntimeEventCallbacks | None,
        fail_in_flight_error: DeliveryOutcomeUnknownError | None = None,
    ) -> None:
        rt = self._runtimes.pop(session_id, None)
        if rt is None or rt.closed:
            return
        rt.closed = True
        send_cancel = (
            rt.in_flight_input_id is not None or rt.conn.has_pending_interactions
        )
        await rt.conn.aclose(send_cancel=send_cancel, reason=reason)
        ptask = rt.prompt_task
        current = asyncio.current_task()
        if ptask is not None and ptask is not current and not ptask.done():
            ptask.cancel()
        try:
            await rt.handle.terminate()
        finally:
            if rt.ephemeral_dir is not None:
                await rt.transport.remove_ephemeral_dir(
                    agent=rt.agent_snapshot, directory=rt.ephemeral_dir
                )
            if rt.tunnel_handle is not None:
                await rt.tunnel_handle.close()
        if ptask is not None and ptask is not current:
            try:
                await ptask
            except BaseException:
                pass

        effective_cb = callbacks or rt.callbacks
        if fail_in_flight_error is not None and rt.in_flight_input_id is not None:
            pending_id = rt.in_flight_input_id
            outcome = RuntimeExecutionOutcome(
                session_id=rt.session_id,
                runtime_instance_id=rt.runtime_instance_id,
                settled_input_ids=(pending_id,),
                delivery_guarantee=self.capabilities.delivery_guarantee,
                external_session_id=rt.external_session_id or None,
                ack_payload={
                    "external_session_id": rt.external_session_id or None,
                    "reason": reason,
                },
                error=fail_in_flight_error,
                fatal_runtime_closed=True,
            )
            try:
                persisted = await effective_cb.on_execution_outcome(outcome)
                if pending_id in persisted:
                    rt.in_flight_input_id = None
            except Exception:
                logger.exception(
                    "Failed to settle in-flight Antigravity input during close for session_id=%s",
                    session_id,
                )

        if effective_cb is not None:
            try:
                await effective_cb.on_runtime_closed(
                    session_id=rt.session_id,
                    runtime_instance_id=rt.runtime_instance_id,
                    reason=reason,
                )
            except Exception:
                logger.exception(
                    "on_runtime_closed callback failed for session_id=%s", session_id
                )

    async def reap_idle_runtimes(
        self,
        *,
        idle_ttl_seconds: float,
        callbacks: RuntimeEventCallbacks,
    ) -> int:
        reaped = 0
        now_mono = time.monotonic()
        for sid in list(self._runtimes.keys()):
            async with self._get_session_lock(sid):
                rt = self._runtimes.get(sid)
                if (
                    rt is None
                    or rt.closed
                    or rt.is_starting
                    or rt.reserved_count > 0
                    or rt.in_flight_input_id is not None
                    or rt.conn.has_pending_interactions
                    or (rt.prompt_task is not None and not rt.prompt_task.done())
                ):
                    continue
                if (
                    now_mono
                    - max(rt.last_activity_monotonic, rt.conn.last_activity_monotonic)
                ) >= idle_ttl_seconds:
                    await self._close_runtime_locked(
                        sid, reason="idle_ttl_expired", callbacks=callbacks
                    )
                    reaped += 1
        return reaped

    async def _resolve_data_dir(
        self, *, agent: RegisteredAgent
    ) -> tuple[ExecutionTransportPort, str]:
        transport = self._require_transport(agent)
        if (
            agent.transport_kind is TransportKind.LOCAL_PROCESS
            and self._local_data_dir_override is not None
        ):
            return transport, str(self._local_data_dir_override)
        home_dir = await transport.resolve_home_dir(agent=agent)
        if agent.transport_kind is TransportKind.SSH_PROCESS:
            return transport, posixpath.join(home_dir, ".gemini", "antigravity-cli")
        return transport, str(Path(home_dir) / ".gemini" / "antigravity-cli")

    async def _native_records(
        self, agent: RegisteredAgent, external_session_id: str | None
    ) -> tuple[AgentConversationSummary, ...]:
        transport, root = await self._resolve_data_dir(agent=agent)
        records = await transport.native_workspace_records(
            agent=agent, root=root, external_session_id=external_session_id
        )
        summaries = []
        for row in records:
            paths = list(row["declared"])
            if row["live"]:
                paths.append(row["live"])
            # Dynamic workspaces can contain additional directories. They never override an identified root.
            if not paths:
                paths.extend(row["dynamic"])
            summaries.append(
                AgentConversationSummary(
                    external_session_id=row["id"],
                    title=(row["title"] or row["id"])[:128],
                    updated_at_ms=row["updated_at_ms"],
                    workspace=NativeWorkspaceResolution.from_paths(agent, paths),
                )
            )
        return tuple(sorted(summaries, key=lambda r: r.updated_at_ms, reverse=True))

    async def list_conversations(
        self, *, agent: RegisteredAgent, workspace_root: str | None = None
    ) -> tuple[AgentConversationSummary, ...]:
        items = await self._native_records(agent, None)
        return tuple(
            item
            for item in items
            if item.workspace.matches_filter(agent, workspace_root)
        )

    async def resolve_conversation_workspace(
        self, *, agent: RegisteredAgent, external_session_id: str
    ) -> AgentConversationSummary:
        records = await self._native_records(agent, external_session_id)
        return AgentConversationSummary.exact(agent, external_session_id, records)

    async def read_private_history(
        self,
        *,
        agent: RegisteredAgent,
        external_session_id: str,
        workspace_root: str | None = None,
        limit: int = 100,
    ) -> tuple[AgentPrivateHistoryMessage, ...]:
        _ = workspace_root
        safe_sid = _validate_conversation_path_segment(external_session_id)
        transport, data_dir = await self._resolve_data_dir(agent=agent)
        if agent.transport_kind is TransportKind.SSH_PROCESS:
            transcript_path = posixpath.join(
                data_dir,
                "brain",
                safe_sid,
                ".system_generated",
                "logs",
                "transcript.jsonl",
            )
        else:
            transcript_path = str(
                Path(data_dir)
                / "brain"
                / safe_sid
                / ".system_generated"
                / "logs"
                / "transcript.jsonl"
            )
        raw_text = await transport.read_text_file(agent=agent, path=transcript_path)
        messages: list[AgentPrivateHistoryMessage] = []
        for idx, raw_line in enumerate(raw_text.splitlines()):
            line = raw_line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            rec_type = str(rec.get("type") or "")
            source = str(rec.get("source") or "")
            blocks: list[AgentPrivateHistoryBlock] = []
            role: str | None = None
            if rec_type == "USER_INPUT" or source == "USER_EXPLICIT":
                role = "user"
                content = str(rec.get("content") or "")
                if content:
                    blocks.append(
                        AgentPrivateHistoryBlock(kind="text", content=content)
                    )
            elif rec_type == "PLANNER_RESPONSE":
                role = "assistant"
                thinking = str(rec.get("thinking") or "")
                if thinking:
                    blocks.append(
                        AgentPrivateHistoryBlock(kind="thinking", content=thinking)
                    )
                content = str(rec.get("content") or "")
                if content:
                    blocks.append(
                        AgentPrivateHistoryBlock(kind="text", content=content)
                    )
            elif rec_type == "GENERIC" and source == "MODEL":
                role = "assistant"
                content = str(rec.get("content") or "")
                if content:
                    blocks.append(
                        AgentPrivateHistoryBlock(kind="tool_result", content=content)
                    )
            if role is None or not blocks:
                continue
            step_idx = rec.get("step_index")
            msg_id = f"step-{step_idx}" if isinstance(step_idx, int) else f"line-{idx}"
            messages.append(
                AgentPrivateHistoryMessage(
                    message_id=msg_id,
                    role=role,
                    blocks=tuple(blocks),
                    created_at_ms=_parse_iso_timestamp_ms(rec.get("created_at")),
                )
            )
        return tuple(messages[-limit:])

    async def close_session_runtime(
        self,
        *,
        session_id: int,
        reason: str = "closed",
        callbacks: RuntimeEventCallbacks | None = None,
    ) -> None:
        async with self._get_session_lock(session_id):
            rt = self._runtimes.get(session_id)
            err = (
                DeliveryOutcomeUnknownError(
                    f"Antigravity ACP runtime closed while prompt was in flight (reason={reason}).",
                    stage=reason,
                )
                if (rt is not None and rt.in_flight_input_id is not None)
                else None
            )
            await self._close_runtime_locked(
                session_id,
                reason=reason,
                callbacks=callbacks,
                fail_in_flight_error=err,
            )

    async def close_agent_runtimes(
        self,
        *,
        agent_id: int,
        reason: str = "agent_disabled",
        callbacks: RuntimeEventCallbacks | None = None,
    ) -> None:
        matching = [
            sid
            for sid, slot in list(self._runtimes.items())
            if slot.agent_id == agent_id
        ]
        for sid in matching:
            await self.close_session_runtime(
                session_id=sid, reason=reason, callbacks=callbacks
            )

    async def aclose(self) -> None:
        for sid in list(self._runtimes.keys()):
            await self.close_session_runtime(session_id=sid, reason="driver_shutdown")
