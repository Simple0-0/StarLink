"""OpenCode ACP stdio Driver (`opencode acp` + `opencode models --verbose`, Native-Default Launch, Permission-Only)."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from multi_agent_mcp.domain.canonical import canonical_sha256, now_ms
from multi_agent_mcp.domain.diagnostics import sanitize_diagnostic_text
from multi_agent_mcp.domain.errors import (
    DeliveryOutcomeUnknownError,
    DomainError,
    DomainErrorCode,
    DriverExecutionError,
    NotFoundError,
)
from multi_agent_mcp.domain.model.agent import (
    AgentDriverKind,
    McpCallbackMode,
    ModelCatalogProjection,
    ModelEntry,
    OpenCodeEnvConfig,
    OpenCodeSessionRuntimeConfig,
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
    ACP_PROTOCOL_VERSION,
    AcpJsonRpcError,
    AcpStdioConnection,
    flatten_config_option_choices,
    match_choice_value,
)
from multi_agent_mcp.managed_runtime.connected_input import (
    opencode_input,
    opencode_status,
    require_native_idle,
    submit_connected_input,
)

logger = logging.getLogger("multi_agent_mcp.managed_runtime.opencode")

# OpenCode 1.19.5 ACP removes built-in `question`; honestly declare PERMISSION only!
_OPENCODE_CAPABILITIES = DriverCapabilities(
    supports_mid_turn_input=False,
    supports_warm_process=True,
    max_in_flight_inputs=1,
    supports_concurrent_executors=False,
    delivery_guarantee=DeliveryGuarantee.PROCESS_STDIN_DISPATCHED,
    supports_model_listing=True,
    supports_managed_execution=True,
    interaction_kinds=frozenset({InteractionKind.PERMISSION}),
)


@dataclass
class _OpenCodeSessionRuntime:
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


class OpenCodeDriver:
    """Drives OpenCode via ACP v1 stdio (`opencode acp --cwd`) and zero-session `opencode models --verbose`."""

    def __init__(
        self,
        *,
        transports: dict[TransportKind, ExecutionTransportPort],
        secret_references: Mapping[str, str] | None = None,
    ) -> None:
        self._transports = dict(transports)
        self._secrets = dict(secret_references or {})
        self._runtimes: dict[int, _OpenCodeSessionRuntime] = {}
        self._session_locks: dict[int, asyncio.Lock] = {}

    @property
    def driver_kind(self) -> AgentDriverKind:
        return AgentDriverKind.OPENCODE

    @property
    def capabilities(self) -> DriverCapabilities:
        return _OPENCODE_CAPABILITIES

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
        if len(targets) == 1 and targets[0].connection is not None:
            return {targets[0].external_session_id: await opencode_status(targets[0])}
        return {t.external_session_id: ExecutionStatus.UNKNOWN for t in targets}

    def get_active_runtime_state(
        self, *, session_id: int
    ) -> ActiveRuntimeSnapshot | None:
        rt = self._runtimes.get(session_id)
        if rt is None or rt.closed:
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
            supports_mid_turn_now=False,  # Queued during turns & permission waits per op6/op7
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
    def _parse_models_verbose_output(raw_output: str) -> list[ModelEntry]:
        """Parse `opencode models --verbose` (alternating `provider/model` header + JSON metadata block)."""
        entries: list[ModelEntry] = []
        seen: set[str] = set()
        text = raw_output.strip()
        if not text:
            return []

        # Support pure JSON array/object output too (for test stubs or future CLI JSON flag)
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
                    if not isinstance(item, Mapping):
                        continue
                    mid = str(
                        item.get("model_id")
                        or item.get("id")
                        or item.get("model")
                        or ""
                    ).strip()
                    if not mid or mid in seen:
                        continue
                    seen.add(mid)
                    dname = (
                        str(item.get("name") or item.get("displayName") or mid).strip()
                        or mid
                    )
                    entries.append(
                        ModelEntry(
                            model_id=mid,
                            display_name=dname,
                            is_default=bool(item.get("isDefault", False)),
                            effort_support="unknown",
                        )
                    )
                if entries:
                    return entries
            except json.JSONDecodeError:
                pass

        lines = text.splitlines()
        idx = 0
        while idx < len(lines):
            header = lines[idx].strip()
            idx += 1
            if not header or header.startswith("{") or header.startswith("}"):
                continue
            # Check if next non-empty line starts a JSON block
            meta: dict[str, Any] = {}
            while idx < len(lines) and not lines[idx].strip():
                idx += 1
            if idx < len(lines) and lines[idx].lstrip().startswith("{"):
                buf: list[str] = []
                depth = 0
                while idx < len(lines):
                    chunk = lines[idx]
                    idx += 1
                    buf.append(chunk)
                    depth += chunk.count("{") - chunk.count("}")
                    if depth <= 0:
                        break
                try:
                    loaded = json.loads("\n".join(buf))
                    if isinstance(loaded, dict):
                        meta = loaded
                except json.JSONDecodeError:
                    meta = {}

            mid = header.split()[0].strip()
            if not mid or "/" not in mid or mid in seen or len(mid) > 128:
                continue
            seen.add(mid)
            dname = str(meta.get("name") or mid).strip() or mid
            caps = meta.get("capabilities")
            reasoning = bool(isinstance(caps, Mapping) and caps.get("reasoning"))
            variants = meta.get("variants")
            efforts: list[str] = []
            if isinstance(variants, Mapping):
                for vname, vobj in variants.items():
                    if isinstance(vobj, Mapping):
                        eff = str(vobj.get("reasoningEffort") or vname).strip()
                    else:
                        eff = str(vname).strip()
                    if eff and eff not in efforts:
                        efforts.append(eff)
            if efforts:
                effort_support = "known_set"
            elif caps is not None and not reasoning:
                effort_support = "unsupported"
            else:
                effort_support = "unknown"
            entries.append(
                ModelEntry(
                    model_id=mid,
                    display_name=dname,
                    is_default=False,
                    effort_support=effort_support,  # type: ignore[arg-type]
                    supported_efforts=tuple(efforts),
                    default_effort=None,
                )
            )
        return entries

    async def list_models(self, *, agent: RegisteredAgent) -> ModelCatalogProjection:
        """Probe OpenCode models via `opencode models --verbose` in neutral ephemeral dir (ZERO session/LLM cost)."""
        if agent.launch_spec is None:
            raise DriverExecutionError(
                "OpenCodeDriver requires launch_spec.",
                stage="opencode_model_list",
                retryable=False,
            )
        transport = self._require_transport(agent)
        secret_env = self._resolve_secret_env(agent.launch_spec)
        secret_values = list(self._secrets.values())
        argv = (*agent.launch_spec.command, "models", "--verbose")

        eph_dir: EphemeralWorkspaceDir | None = None
        handle: ManagedProcessHandle | None = None
        try:
            eph_dir = await transport.create_ephemeral_dir(
                agent=agent, prefix="mam_opencode_models_"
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

            output = await asyncio.wait_for(_collect_all(), timeout=25.0)
            models = self._parse_models_verbose_output(output)
            if not models:
                stderr_tail = await handle.read_stderr_tail()
                raise DriverExecutionError(
                    sanitize_diagnostic_text(
                        f"opencode models --verbose returned no parseable models. stderr={stderr_tail}",
                        secret_values=secret_values,
                    ),
                    stage="opencode_model_list",
                    retryable=True,
                )
            return ModelCatalogProjection(
                status="ok",
                completeness="authoritative",
                fetched_at_ms=now_ms(),
                probe_protocol_version="opencode_models_verbose_v1",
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
        cwd: str,
    ) -> tuple[str, ...]:
        argv: list[str] = list(launch_spec.command)
        if not argv or argv[-1] != "acp":
            argv.append("acp")
        argv.extend(["--cwd", cwd])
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
        config: OpenCodeSessionRuntimeConfig,
        model: str | None,
        force_reapply: bool = False,
    ) -> None:
        """Apply ONLY explicitly specified model / mode / effort; always reapply on cold `session/load`."""
        raw_cfgs = session_resp.get("configOptions")
        config_options: list[dict[str, Any]] = (
            [c for c in raw_cfgs if isinstance(c, dict)]
            if isinstance(raw_cfgs, list)
            else []
        )

        def _refresh(resp: Mapping[str, Any]) -> None:
            nonlocal config_options
            upd = resp.get("configOptions")
            if isinstance(upd, list):
                config_options = [c for c in upd if isinstance(c, dict)]

        def _find(
            *, ids: tuple[str, ...], categories: tuple[str, ...]
        ) -> dict[str, Any] | None:
            for cfg in config_options:
                if (
                    str(cfg.get("id") or "").lower() in ids
                    or str(cfg.get("category") or "").lower() in categories
                ):
                    return cfg
            return None

        if config.mode is not None:
            desired_mode = config.mode.value
            mode_cfg = _find(ids=("mode",), categories=("mode",))
            if mode_cfg is not None:
                choices = flatten_config_option_choices(mode_cfg)
                resolved_mode = (
                    match_choice_value(desired_mode, choices) or desired_mode
                )
                if (
                    force_reapply
                    or str(mode_cfg.get("currentValue") or "") != resolved_mode
                ):
                    try:
                        res = await conn.send_rpc(
                            method="session/set_config_option",
                            params={
                                "configId": str(mode_cfg.get("id") or "mode"),
                                "sessionId": conn.external_session_id,
                                "value": resolved_mode,
                            },
                            stage="opencode_set_mode",
                        )
                        _refresh(res)
                    except AcpJsonRpcError as exc:
                        raise DriverExecutionError(
                            f"OpenCode ACP rejected mode '{resolved_mode}': {exc.message}",
                            stage="opencode_set_mode",
                            retryable=False,
                        ) from exc
            else:
                try:
                    res = await conn.send_rpc(
                        method="session/set_mode",
                        params={
                            "modeId": desired_mode,
                            "sessionId": conn.external_session_id,
                        },
                        stage="opencode_set_mode",
                    )
                    _refresh(res)
                except AcpJsonRpcError as exc:
                    raise DriverExecutionError(
                        f"OpenCode ACP rejected mode '{desired_mode}': {exc.message}",
                        stage="opencode_set_mode",
                        retryable=False,
                    ) from exc

        if model is not None:
            model_cfg = _find(ids=("model",), categories=("model",))
            if model_cfg is not None:
                choices = flatten_config_option_choices(model_cfg)
                resolved_model = match_choice_value(model, choices) or model
                if (
                    force_reapply
                    or str(model_cfg.get("currentValue") or "") != resolved_model
                ):
                    try:
                        res = await conn.send_rpc(
                            method="session/set_config_option",
                            params={
                                "configId": str(model_cfg.get("id") or "model"),
                                "sessionId": conn.external_session_id,
                                "value": resolved_model,
                            },
                            stage="opencode_set_model",
                        )
                        _refresh(res)
                    except AcpJsonRpcError as exc:
                        raise DriverExecutionError(
                            f"OpenCode ACP rejected model '{resolved_model}': {exc.message}",
                            stage="opencode_set_model",
                            retryable=False,
                        ) from exc
            else:
                try:
                    res = await conn.send_rpc(
                        method="session/set_model",
                        params={
                            "modelId": model,
                            "sessionId": conn.external_session_id,
                        },
                        stage="opencode_set_model",
                    )
                    _refresh(res)
                except AcpJsonRpcError as exc:
                    raise DriverExecutionError(
                        f"OpenCode ACP rejected model '{model}': {exc.message}",
                        stage="opencode_set_model",
                        retryable=False,
                    ) from exc

        if config.effort is not None:
            eff_cfg = _find(
                ids=("effort", "thought_level", "reasoning_effort"),
                categories=("thought_level", "effort"),
            )
            if eff_cfg is None:
                raise DriverExecutionError(
                    f"Explicit effort '{config.effort}' was requested, but OpenCode ACP did not expose an effort option.",
                    stage="opencode_set_effort",
                    retryable=False,
                )
            choices = flatten_config_option_choices(eff_cfg)
            matched = match_choice_value(config.effort, choices)
            if choices and matched is None:
                raise DriverExecutionError(
                    f"OpenCode ACP does not support effort '{config.effort}' (available: {[c[0] for c in choices]}).",
                    stage="opencode_set_effort",
                    retryable=False,
                )
            resolved_eff = matched or config.effort
            if force_reapply or str(eff_cfg.get("currentValue") or "") != resolved_eff:
                try:
                    res = await conn.send_rpc(
                        method="session/set_config_option",
                        params={
                            "configId": str(eff_cfg.get("id") or "effort"),
                            "sessionId": conn.external_session_id,
                            "value": resolved_eff,
                        },
                        stage="opencode_set_effort",
                    )
                    _refresh(res)
                except AcpJsonRpcError as exc:
                    raise DriverExecutionError(
                        f"OpenCode ACP rejected effort '{resolved_eff}': {exc.message}",
                        stage="opencode_set_effort",
                        retryable=False,
                    ) from exc

    async def submit_input(
        self,
        submission: RuntimeInputSubmission,
        *,
        callbacks: RuntimeEventCallbacks,
    ) -> RuntimeSubmitAck:
        if submission.native_connection is not None:
            return await submit_connected_input(submission, callbacks, opencode_input)
        env_cfg = submission.agent.driver_config
        if not isinstance(env_cfg, OpenCodeEnvConfig):
            raise DriverExecutionError(
                "OpenCodeDriver requires OpenCodeEnvConfig.",
                stage="driver_config",
                retryable=False,
            )
        rt_cfg = submission.session.runtime_config
        if not isinstance(rt_cfg, OpenCodeSessionRuntimeConfig):
            raise DriverExecutionError(
                "OpenCodeDriver requires OpenCodeSessionRuntimeConfig.",
                stage="driver_config",
                retryable=False,
            )
        if submission.agent.launch_spec is None:
            raise DriverExecutionError(
                "OpenCodeDriver requires launch_spec.",
                stage="driver_config",
                retryable=False,
            )
        cwd = submission.session.workspace_root
        if cwd is None:
            raise DriverExecutionError(
                "OpenCodeDriver requires AgentSession.workspace_root.",
                stage="driver_config",
                retryable=False,
            )
        if submission.session.additional_workspaces:
            raise DriverExecutionError(
                "OpenCode ACP driver does not support additional_workspaces.",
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
                        "OpenCode ACP runtime is currently executing a prompt or awaiting permission.",
                        code=DomainErrorCode.RUNTIME_BUSY,
                        stage="runtime_busy",
                        retryable=True,
                    )

            can_reuse = (
                existing is not None
                and not existing.closed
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
                    await require_native_idle(
                        transport,
                        submission.agent,
                        cwd,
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
                            agent=submission.agent, prefix="mam_opencode_"
                        )

                    argv = self.build_cli_argv(
                        launch_spec=submission.agent.launch_spec, cwd=cwd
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
                        supports_elicitation_form=False,
                        driver_label="OpenCode",
                    )
                    conn.start_reader()

                    try:
                        init_res = await conn.send_rpc(
                            method="initialize",
                            params={
                                "clientCapabilities": {},
                                "clientInfo": {
                                    "name": "multi-agent-mcp",
                                    "version": "0.1.0",
                                },
                                "protocolVersion": ACP_PROTOCOL_VERSION,
                            },
                            stage="opencode_initialize",
                        )
                    except AcpJsonRpcError as exc:
                        raise DriverExecutionError(
                            f"OpenCode ACP initialize failed: {exc.message}",
                            stage="opencode_initialize",
                            retryable=True,
                        ) from exc

                    agent_caps = init_res.get("agentCapabilities")
                    load_supported = bool(
                        isinstance(agent_caps, dict) and agent_caps.get("loadSession")
                    )
                    mcp_servers = self._build_acp_mcp_servers(submission, effective_url)

                    was_cold_load = False
                    if submission.session.external_session_id is not None:
                        if not load_supported:
                            raise DriverExecutionError(
                                "OpenCode ACP server does not advertise loadSession capability for bound external_session_id.",
                                stage="opencode_session_load",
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
                                stage="opencode_session_load",
                            )
                        except AcpJsonRpcError as exc:
                            raise DriverExecutionError(
                                f"OpenCode ACP session/load failed: {exc.message}",
                                stage="opencode_session_load",
                                retryable=True,
                            ) from exc
                        returned_sid = str(session_resp.get("sessionId") or "").strip()
                        if (
                            returned_sid
                            and returned_sid != submission.session.external_session_id
                        ):
                            raise DriverExecutionError(
                                f"OpenCode ACP session/load returned mismatched sessionId '{returned_sid}' "
                                f"(expected '{submission.session.external_session_id}').",
                                stage="opencode_session_load_mismatch",
                                retryable=False,
                            )
                        acp_sid = submission.session.external_session_id
                        was_cold_load = True
                    else:
                        try:
                            session_resp = await conn.send_rpc(
                                method="session/new",
                                params={
                                    "cwd": cwd,
                                    "mcpServers": mcp_servers,
                                },
                                stage="opencode_session_new",
                            )
                        except AcpJsonRpcError as exc:
                            raise DriverExecutionError(
                                f"OpenCode ACP session/new failed: {exc.message}",
                                stage="opencode_session_new",
                                retryable=True,
                            ) from exc
                        acp_sid = str(session_resp.get("sessionId") or "").strip()
                        if not acp_sid:
                            raise DriverExecutionError(
                                "OpenCode ACP session/new returned an empty sessionId.",
                                stage="opencode_session_new",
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
                    # Reapply explicit model/mode/effort on BOTH session/new and cold session/load!
                    await self._apply_session_configuration(
                        conn=conn,
                        session_resp=session_resp,
                        config=rt_cfg,
                        model=submission.session.model,
                        force_reapply=was_cold_load,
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

                rt = _OpenCodeSessionRuntime(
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
        rt: _OpenCodeSessionRuntime,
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
                stage="opencode_session_prompt",
                timeout=None,
                post_dispatch=True,
            )
        except asyncio.CancelledError:
            raise
        except AcpJsonRpcError as exc:
            err = DeliveryOutcomeUnknownError(
                f"OpenCode ACP session/prompt failed: {exc.message}",
                stage="opencode_prompt_error",
            )
            async with self._get_session_lock(rt.session_id):
                if self._runtimes.get(rt.session_id) is rt and not rt.closed:
                    await self._close_runtime_locked(
                        rt.session_id,
                        reason="opencode_prompt_error",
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
                    f"Unexpected OpenCode ACP prompt failure: {exc}",
                    secret_values=rt.secret_values_for_redaction,
                ),
                stage="opencode_prompt_error",
            )
            async with self._get_session_lock(rt.session_id):
                if self._runtimes.get(rt.session_id) is rt and not rt.closed:
                    await self._close_runtime_locked(
                        rt.session_id,
                        reason="opencode_prompt_error",
                        callbacks=callbacks,
                        fail_in_flight_error=err,
                    )
            return

        final_txt, _ = rt.conn.finish_turn_collection()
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
                    "OpenCode ACP turn finished with stopReason='cancelled'.",
                ),
                fatal_runtime_closed=False,
            )
        else:
            err = DeliveryOutcomeUnknownError(
                f"OpenCode ACP turn finished with error/unknown stopReason={raw_stop!r}.",
                stage="opencode_prompt_error",
            )
            async with self._get_session_lock(rt.session_id):
                if self._runtimes.get(rt.session_id) is rt and not rt.closed:
                    await self._close_runtime_locked(
                        rt.session_id,
                        reason="opencode_prompt_error",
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
                    "Failed to settle in-flight OpenCode input during close for session_id=%s",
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

    async def _inspect_json(self, agent: RegisteredAgent, *args: str) -> Any:
        import json

        spec = agent.launch_spec
        if spec is None:
            raise DriverExecutionError(
                "Missing OpenCode launch command.", stage="opencode_inspect"
            )
        transport = self._require_transport(agent)
        folder = await transport.create_ephemeral_dir(
            agent=agent, prefix="mam_oc_read_"
        )
        handle = None
        try:
            handle = await transport.spawn_process(
                agent=agent,
                argv=(*spec.command, *args),
                cwd=folder.dir_path,
                env_overrides=dict(spec.env),
                secret_env=self._resolve_secret_env(spec),
                ephemeral_dir=folder,
            )
            await handle.close_stdin()
            lines = []
            async with asyncio.timeout(35):
                while (line := await handle.read_line()) is not None:
                    lines.append(line)
            return json.loads("".join(lines))
        except (ValueError, TimeoutError) as exc:
            raise DriverExecutionError(
                "Could not read OpenCode native data.",
                stage="opencode_inspect",
                retryable=False,
            ) from exc
        finally:
            try:
                if handle is not None:
                    await handle.terminate()
            finally:
                await transport.remove_ephemeral_dir(agent=agent, directory=folder)

    def _same_directory(
        self, agent: RegisteredAgent, root: str | None, actual: str | None
    ) -> bool:
        from multi_agent_mcp.domain.canonical import workspace_path_compare_key

        posix = agent.transport_kind is TransportKind.SSH_PROCESS
        return not root or bool(
            actual
            and workspace_path_compare_key(actual, is_posix=posix)
            == workspace_path_compare_key(root, is_posix=posix)
        )

    async def list_conversations(
        self,
        *,
        agent: RegisteredAgent,
        workspace_root: str | None = None,
    ) -> tuple[AgentConversationSummary, ...]:
        rows = await self._inspect_json(agent, "session", "list", "--format", "json")
        if not isinstance(rows, list):
            raise DriverExecutionError(
                "Invalid OpenCode session list.",
                stage="opencode_inspect",
                retryable=False,
            )
        return tuple(
            AgentConversationSummary(
                external_session_id=row["id"],
                title=(row.get("title") or row["id"])[:128],
                updated_at_ms=int(row.get("updated") or row.get("created") or 0),
                workspace=NativeWorkspaceResolution.from_paths(
                    agent, [row.get("directory")]
                ),
            )
            for row in rows
            if self._same_directory(agent, workspace_root, row.get("directory"))
        )

    async def resolve_conversation_workspace(
        self, *, agent: RegisteredAgent, external_session_id: str
    ) -> AgentConversationSummary:
        import re

        if not re.fullmatch(r"ses_[A-Za-z0-9_-]+", external_session_id):
            raise DriverExecutionError(
                "Invalid OpenCode session ID.",
                stage="opencode_inspect",
                retryable=False,
            )
        rows = await self.list_conversations(agent=agent)
        matches = [
            row for row in rows if row.external_session_id == external_session_id
        ]
        paths = [p for item in matches for p in item.workspace.candidates]
        if not matches:
            raise NotFoundError("OpenCode session not found.")
        if not paths:
            data = await self._inspect_json(agent, "export", external_session_id)
            info = data.get("info") if isinstance(data, dict) else None
            if not isinstance(info, dict) or info.get("id") != external_session_id:
                raise DriverExecutionError(
                    "OpenCode export does not match the selected session.",
                    stage="opencode_inspect",
                    retryable=False,
                )
            paths.append(info.get("directory"))
        first = matches[0]
        return AgentConversationSummary(
            external_session_id=first.external_session_id,
            title=first.title,
            updated_at_ms=first.updated_at_ms,
            workspace=NativeWorkspaceResolution.from_paths(agent, paths),
        )

    async def read_private_history(
        self,
        *,
        agent: RegisteredAgent,
        external_session_id: str,
        workspace_root: str | None = None,
        limit: int = 100,
    ) -> tuple[AgentPrivateHistoryMessage, ...]:
        import re

        if not re.fullmatch(r"ses_[A-Za-z0-9_-]+", external_session_id):
            raise DriverExecutionError(
                "Invalid OpenCode session ID.",
                stage="opencode_inspect",
                retryable=False,
            )
        data = await self._inspect_json(agent, "export", external_session_id)
        info = data["info"]
        if info["id"] != external_session_id or not self._same_directory(
            agent, workspace_root, info.get("directory")
        ):
            raise DriverExecutionError(
                "OpenCode history does not match the binding.",
                stage="opencode_inspect",
                retryable=False,
            )
        messages = []
        for item in data["messages"]:
            m = item["info"]
            if m["sessionID"] != external_session_id:
                raise DriverExecutionError(
                    "Mismatched OpenCode message owner.",
                    stage="opencode_inspect",
                    retryable=False,
                )
            blocks = []
            for part in item["parts"]:
                if part.get("type") == "text" and part.get("text"):
                    blocks.append(
                        AgentPrivateHistoryBlock(kind="text", content=part["text"])
                    )
                elif part.get("type") == "tool":
                    blocks.append(
                        AgentPrivateHistoryBlock(
                            kind="tool_use",
                            tool_name=part.get("tool"),
                            tool_call_id=part.get("callID"),
                            content=str(part.get("state", {}).get("status", "")),
                        )
                    )
            if blocks:
                messages.append(
                    AgentPrivateHistoryMessage(
                        message_id=m["id"],
                        role=m["role"],
                        blocks=tuple(blocks),
                        created_at_ms=m.get("time", {}).get("created"),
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
                    f"OpenCode ACP runtime closed while prompt was in flight (reason={reason}).",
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
