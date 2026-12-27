"""Continuous single-executor Claude Code Driver (stream-json UUID/priority mid-turn input, strict user_message_uuids settlement, Persist-First callbacks, Idle TTL)."""

from __future__ import annotations

import asyncio
import json
import logging
import posixpath
import re
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from multi_agent_mcp.domain.canonical import (
    canonical_json_str,
    canonical_sha256,
    now_ms,
)
from multi_agent_mcp.domain.diagnostics import redact_secrets, sanitize_diagnostic_text
from multi_agent_mcp.domain.errors import (
    DeliveryOutcomeUnknownError,
    DomainErrorCode,
    DriverExecutionError,
)
from multi_agent_mcp.domain.model.agent import (
    AgentDriverKind,
    ClaudeCodeEnvConfig,
    ClaudeSessionRuntimeConfig,
    McpCallbackMode,
    ModelCatalogProjection,
    ModelEntry,
    ProcessLaunchSpec,
    RegisteredAgent,
    TransportKind,
)
from multi_agent_mcp.domain.model.common import DeliveryTiming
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
    InputEvidence,
    NativeExecutionTarget,
    NativeWorkspaceResolution,
    RuntimeExecutionOutcome,
    RuntimeInputReceipt,
    RuntimeInputSubmission,
    RuntimeSubmitAck,
)
from multi_agent_mcp.domain.model.runtime_interaction import (
    MAX_INTERACTION_SUMMARY_CHARS,
    BlockingScope,
    BlockingScopeKind,
    InputResponse,
    InteractionEnd,
    InteractionEndReason,
    InteractionKind,
    NativeInteraction,
    NativeRequestKey,
    PermissionDecision,
    PermissionOption,
    PermissionRequest,
    PermissionResponse,
    PermissionScope,
    PermissionTarget,
    PermissionTurnEffect,
    UserInputAction,
    UserInputChoice,
    UserInputQuestion,
    UserInputRequest,
    UserInputType,
    WriteDenied,
    WriteGranted,
    WritePurpose,
    WriteResult,
)
from multi_agent_mcp.domain.ports.driver import (
    EphemeralWorkspaceDir,
    ExecutionTransportPort,
    InteractionHandle,
    ManagedProcessHandle,
    ManagedTunnelHandle,
    RuntimeEventCallbacks,
)
from multi_agent_mcp.managed_runtime.connected_input import require_native_idle
from multi_agent_mcp.managed_runtime.interaction_write import write_interaction_frame

logger = logging.getLogger("multi_agent_mcp.managed_runtime.claude_code")
_CLAUDE_CWD_ENCODE_RE = re.compile(r"[^A-Za-z0-9-]")

_CLAUDE_CAPABILITIES = DriverCapabilities(
    supports_mid_turn_input=True,
    supports_warm_process=True,
    max_in_flight_inputs=16,
    supports_concurrent_executors=False,
    delivery_guarantee=DeliveryGuarantee.PROCESS_STDIN_DISPATCHED,
    supports_model_listing=True,
    supports_managed_execution=True,
    interaction_kinds=frozenset(
        {InteractionKind.PERMISSION, InteractionKind.USER_INPUT}
    ),
)


def encode_claude_project_dirname(workspace_root: str) -> str:
    return _CLAUDE_CWD_ENCODE_RE.sub("-", workspace_root)


@dataclass
class _PendingClaudeControl:
    key: NativeRequestKey
    raw_request_id: str
    cancelled: bool = False
    handle: InteractionHandle | None = None
    task: asyncio.Task[None] | None = None


@dataclass
class _ClaudeSessionRuntime:
    session_id: int
    agent_id: int
    runtime_instance_id: str
    agent_snapshot: RegisteredAgent
    transport: ExecutionTransportPort
    handle: ManagedProcessHandle
    ephemeral_dir: EphemeralWorkspaceDir | None
    tunnel_handle: ManagedTunnelHandle | None
    runtime_fingerprint: str
    external_session_id: str | None
    bootstrap_delivery_id: str
    callbacks: RuntimeEventCallbacks
    secret_values_for_redaction: list[str]
    in_flight: dict[str, InputEvidence] = field(default_factory=dict)
    pending_controls: dict[NativeRequestKey, _PendingClaudeControl] = field(
        default_factory=dict
    )
    reserved_count: int = 0
    is_starting: bool = True
    last_activity_monotonic: float = field(default_factory=time.monotonic)
    reader_task: asyncio.Task[None] | None = None
    closed: bool = False

    @property
    def active_input_ids(self) -> tuple[str, ...]:
        return tuple(
            uid
            for uid, evidence in self.in_flight.items()
            if evidence is not InputEvidence.AWAITING_CONFIRMATION
        )

    @property
    def turn_active(self) -> bool:
        return bool(self.active_input_ids)


class ClaudeCodeDriver:
    """Drives Claude Code via Stream-JSON CLI (local or SSH) with continuous single-executor mid-turn input & strict UUID settlement."""

    def __init__(
        self,
        *,
        transports: dict[TransportKind, ExecutionTransportPort],
        secret_references: Mapping[str, str] | None = None,
        claude_projects_dir: Path | None = None,
    ) -> None:
        self._transports = dict(transports)
        self._secrets = dict(secret_references or {})
        self._local_projects_dir_override = claude_projects_dir
        self._runtimes: dict[int, _ClaudeSessionRuntime] = {}
        self._session_locks: dict[int, asyncio.Lock] = {}

    @property
    def driver_kind(self) -> AgentDriverKind:
        return AgentDriverKind.CLAUDE_CODE

    @property
    def capabilities(self) -> DriverCapabilities:
        return _CLAUDE_CAPABILITIES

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
        """Authoritative warm-process fingerprint covering environment config, session runtime_config, and config_version."""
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
        transport, projects = await self._resolve_projects_root(agent=agent)
        root = (
            posixpath.dirname(projects)
            if agent.transport_kind is TransportKind.SSH_PROCESS
            else str(Path(projects).parent)
        )
        ids = tuple(t.external_session_id for t in targets)
        rows = await transport.native_execution_records(agent=agent, root=root, ids=ids)
        return {sid: self._execution_status(rows.get(sid, {})) for sid in ids}

    @staticmethod
    def _execution_status(row: dict[str, object]) -> ExecutionStatus:
        state = row.get("status")
        if row.get("absent") is True or state == "idle":
            return ExecutionStatus.IDLE
        if state == "busy":
            return ExecutionStatus.RUNNING
        if state == "waiting":
            reason = row.get("waitingFor")
            return ExecutionStatus.waiting(
                approval=reason == "permission prompt",
                user_input=reason == "input needed",
            )
        return ExecutionStatus.UNKNOWN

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
        in_flight_ids = tuple(rt.in_flight.keys())
        supports_mid_turn = (
            not rt.is_starting
            and rt.external_session_id is not None
            and (len(rt.active_input_ids) + rt.reserved_count)
            < self.capabilities.max_in_flight_inputs
        )
        return ActiveRuntimeSnapshot(
            session_id=session_id,
            agent_id=rt.agent_id,
            runtime_instance_id=rt.runtime_instance_id,
            runtime_fingerprint=rt.runtime_fingerprint,
            external_session_id=rt.external_session_id,
            turn_active=rt.turn_active,
            tracked_input_ids=in_flight_ids,
            supports_mid_turn_now=supports_mid_turn,
            last_activity_monotonic=rt.last_activity_monotonic,
            is_starting=rt.is_starting,
            has_pending_server_request=bool(rt.pending_controls),
            active_interaction_kinds=self.capabilities.interaction_kinds,
            pending_interaction_count=len(rt.pending_controls),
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
    def _parse_claude_model_entry(item: Mapping[str, object]) -> ModelEntry | None:
        model_id = str(
            item.get("value") or item.get("id") or item.get("model_id") or ""
        ).strip()
        if not model_id:
            return None
        display_name = (
            str(item.get("displayName") or item.get("name") or model_id).strip()
            or model_id
        )
        resolved = item.get("resolvedModel") or item.get("resolved_model")
        resolved_str = (
            str(resolved).strip()
            if isinstance(resolved, str) and resolved.strip()
            else None
        )
        is_default = bool(item.get("isDefault", False))
        raw_efforts = item.get("supportedEffortLevels") or item.get("supported_efforts")
        efforts: list[str] = []
        if isinstance(raw_efforts, list):
            for e in raw_efforts:
                s = str(e).strip()
                if s and s not in efforts:
                    efforts.append(s)
        if efforts:
            effort_support = "known_set"
        elif item.get("supportsEffort") is False:
            effort_support = "unsupported"
        else:
            effort_support = "unknown"
        def_eff = item.get("defaultEffort") or item.get("default_effort")
        def_eff_str = (
            str(def_eff).strip()
            if isinstance(def_eff, str) and def_eff.strip()
            else None
        )
        return ModelEntry(
            model_id=model_id,
            display_name=display_name,
            is_default=is_default,
            resolved_model=resolved_str,
            effort_support=effort_support,  # type: ignore[arg-type]
            supported_efforts=tuple(efforts),
            default_effort=def_eff_str,
        )

    async def list_models(self, *, agent: RegisteredAgent) -> ModelCatalogProjection:
        """Probe Claude Code CLI model catalog via stream-json `initialize` control frame (ZERO inference cost)."""
        if agent.launch_spec is None:
            raise DriverExecutionError(
                "ClaudeCodeDriver requires launch_spec.",
                stage="claude_model_list",
                retryable=False,
            )
        transport = self._require_transport(agent)
        secret_env = self._resolve_secret_env(agent.launch_spec)
        secret_values = list(self._secrets.values())
        argv = (
            *agent.launch_spec.command,
            "-p",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--verbose",
            *agent.launch_spec.extra_args,
        )

        eph_dir: EphemeralWorkspaceDir | None = None
        handle: ManagedProcessHandle | None = None
        try:
            eph_dir = await transport.create_ephemeral_dir(
                agent=agent, prefix="mam_claude_models_"
            )
            handle = await transport.spawn_process(
                agent=agent,
                argv=argv,
                cwd=eph_dir.dir_path,
                env_overrides=dict(agent.launch_spec.env),
                secret_env=secret_env,
                ephemeral_dir=eph_dir,
            )

            req_id = f"init_{uuid.uuid4().hex[:12]}"
            init_ctrl = {
                "request": {"subtype": "initialize"},
                "request_id": req_id,
                "type": "control_request",
            }
            async with handle.acquire_write_slot(timeout=10.0) as writer:
                await writer.write_line(canonical_json_str(init_ctrl), timeout=10.0)

            async def _read_until_models() -> tuple[list[ModelEntry], str]:
                assert handle is not None
                hint_models: list[ModelEntry] = []
                while True:
                    raw_line = await handle.read_line()
                    if raw_line is None:
                        if hint_models:
                            return hint_models, "hint"
                        stderr_tail = await handle.read_stderr_tail()
                        raise DriverExecutionError(
                            sanitize_diagnostic_text(
                                f"Claude CLI exited before returning initialize model catalog. stderr={stderr_tail}",
                                secret_values=secret_values,
                            ),
                            stage="claude_model_list",
                            retryable=True,
                        )
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        frame = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(frame, dict):
                        continue
                    ftype = frame.get("type")
                    if ftype == "control_response":
                        resp = frame.get("response")
                        if not isinstance(resp, dict):
                            continue
                        if resp.get("request_id") and resp.get("request_id") != req_id:
                            continue
                        if resp.get("subtype") == "error":
                            raise DriverExecutionError(
                                sanitize_diagnostic_text(
                                    str(
                                        resp.get("error")
                                        or "Claude initialize control_request failed."
                                    ),
                                    secret_values=secret_values,
                                ),
                                stage="claude_model_list",
                                retryable=False,
                            )
                        inner = resp.get("response")
                        raw_models = (
                            inner.get("models")
                            if isinstance(inner, dict)
                            else resp.get("models")
                        )
                        if isinstance(raw_models, list):
                            parsed: list[ModelEntry] = []
                            seen: set[str] = set()
                            for m in raw_models:
                                if not isinstance(m, Mapping):
                                    continue
                                entry = self._parse_claude_model_entry(m)
                                if entry is not None and entry.model_id not in seen:
                                    seen.add(entry.model_id)
                                    parsed.append(entry)
                            if parsed:
                                return parsed, "authoritative"
                    elif ftype == "system" and frame.get("subtype") == "init":
                        raw_models = frame.get("models")
                        if isinstance(raw_models, list):
                            parsed = []
                            seen = set()
                            for m in raw_models:
                                if isinstance(m, Mapping):
                                    entry = self._parse_claude_model_entry(m)
                                elif isinstance(m, str) and m.strip():
                                    entry = ModelEntry(
                                        model_id=m.strip(),
                                        display_name=m.strip(),
                                        effort_support="unknown",
                                    )
                                else:
                                    entry = None
                                if entry is not None and entry.model_id not in seen:
                                    seen.add(entry.model_id)
                                    parsed.append(entry)
                            if parsed:
                                return parsed, "authoritative"
                        single_model = frame.get("model")
                        if isinstance(single_model, str) and single_model.strip():
                            hint_models = [
                                ModelEntry(
                                    model_id=single_model.strip(),
                                    display_name=single_model.strip(),
                                    is_default=True,
                                    effort_support="unknown",
                                )
                            ]

            models, completeness = await asyncio.wait_for(
                _read_until_models(), timeout=20.0
            )
            return ModelCatalogProjection(
                status="ok",
                completeness=completeness,  # type: ignore[arg-type]
                fetched_at_ms=now_ms(),
                probe_protocol_version="claude_stream_json_init_v1",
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
        config: ClaudeSessionRuntimeConfig,
        model: str | None,
        external_session_id: str | None,
        mcp_config_path: str | None,
        additional_workspaces: tuple[str, ...] = (),
    ) -> tuple[str, ...]:
        argv: list[str] = [
            *launch_spec.command,
            "-p",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--permission-prompt-tool",
            "stdio",
            "--verbose",
        ]
        # Place repeatable `--add-dir` STRICTLY BEFORE optional `--permission-mode` / flags so
        # Commander.js variadic `<directories...>` parsing never swallows subsequent flags.
        for extra_dir in additional_workspaces:
            argv.extend(["--add-dir", extra_dir])
        if config.permission_mode is not None:
            argv.extend(["--permission-mode", config.permission_mode.value])
        if external_session_id:
            argv.extend(["--resume", external_session_id])
        if model:
            argv.extend(["--model", model])
        if config.effort:
            argv.extend(["--effort", config.effort])
        if mcp_config_path is not None:
            argv.extend(["--mcp-config", mcp_config_path, "--strict-mcp-config"])
        argv.extend(launch_spec.extra_args)
        return tuple(argv)

    async def submit_input(
        self,
        submission: RuntimeInputSubmission,
        *,
        callbacks: RuntimeEventCallbacks,
    ) -> RuntimeSubmitAck:
        env_cfg = submission.agent.driver_config
        if not isinstance(env_cfg, ClaudeCodeEnvConfig):
            raise DriverExecutionError(
                "ClaudeCodeDriver requires ClaudeCodeEnvConfig.",
                stage="driver_config",
                retryable=False,
            )
        rt_cfg = submission.session.runtime_config
        if not isinstance(rt_cfg, ClaudeSessionRuntimeConfig):
            raise DriverExecutionError(
                "ClaudeCodeDriver requires ClaudeSessionRuntimeConfig.",
                stage="driver_config",
                retryable=False,
            )
        if submission.agent.launch_spec is None:
            raise DriverExecutionError(
                "ClaudeCodeDriver requires launch_spec.",
                stage="driver_config",
                retryable=False,
            )
        if env_cfg.backend == "claude_agent_sdk":
            raise DriverExecutionError(
                "Use backend='cli_stream_json' for local/SSH subprocess transport.",
                stage="driver_config",
                retryable=False,
            )
        cwd = submission.session.workspace_root
        if cwd is None:
            raise DriverExecutionError(
                "ClaudeCodeDriver requires AgentSession.workspace_root.",
                stage="driver_config",
                retryable=False,
            )

        session_id = submission.session.session_id
        transport = self._require_transport(submission.agent)
        secret_env = self._resolve_secret_env(submission.agent.launch_spec)
        secret_values_for_redaction = list(self._secrets.values())
        if submission.mcp_endpoint is not None:
            secret_values_for_redaction.extend(submission.mcp_endpoint.headers.values())

        desired_fp = self.compute_runtime_fingerprint(submission=submission)

        async with self._get_session_lock(session_id):
            existing = self._runtimes.get(session_id)
            can_reuse = (
                existing is not None
                and not existing.closed
                and existing.handle.is_running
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
                if rt.turn_active:
                    if submission.delivery_timing is DeliveryTiming.LATER:
                        raise DriverExecutionError(
                            "Cannot mid-turn append a 'later' submission into a busy runtime.",
                            code=DomainErrorCode.RUNTIME_BUSY,
                            stage="runtime_busy",
                            retryable=True,
                        )
                    if rt.external_session_id is None:
                        raise DriverExecutionError(
                            "Cannot mid-turn append before cold-start SESSION_INIT binds external_session_id.",
                            code=DomainErrorCode.RUNTIME_BUSY,
                            stage="runtime_unbound",
                            retryable=True,
                        )
                    if (
                        len(rt.active_input_ids)
                        >= self.capabilities.max_in_flight_inputs
                    ):
                        raise DriverExecutionError(
                            "Runtime in-flight input capacity reached.",
                            code=DomainErrorCode.RUNTIME_BUSY,
                            stage="runtime_capacity",
                            retryable=True,
                        )
                accepted_mid_turn = rt.turn_active
                rt.reserved_count += 1
            else:
                if existing is not None and not existing.closed:
                    if existing.turn_active:
                        raise DriverExecutionError(
                            "Active runtime has in-flight inputs with stale fingerprint; waiting for drain before rotation.",
                            code=DomainErrorCode.RUNTIME_BUSY,
                            stage="runtime_draining",
                            retryable=True,
                        )
                    await self._close_runtime_locked(
                        session_id,
                        reason="fingerprint_rotated",
                        callbacks=existing.callbacks,
                    )

                if submission.session.external_session_id:
                    _, projects = await self._resolve_projects_root(
                        agent=submission.agent
                    )
                    root = (
                        posixpath.dirname(projects)
                        if submission.agent.transport_kind is TransportKind.SSH_PROCESS
                        else str(Path(projects).parent)
                    )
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

                    mcp_cfg_path: str | None = None
                    needs_eph = submission.mcp_endpoint is not None or (
                        submission.agent.transport_kind is TransportKind.SSH_PROCESS
                        and (bool(submission.agent.launch_spec.env) or bool(secret_env))
                    )
                    if needs_eph:
                        eph_dir = await transport.create_ephemeral_dir(
                            agent=submission.agent, prefix="mam_claude_"
                        )
                    if (
                        submission.mcp_endpoint is not None
                        and effective_url is not None
                    ):
                        assert eph_dir is not None
                        doc = {
                            "mcpServers": {
                                submission.mcp_endpoint.server_name: {
                                    "headers": dict(submission.mcp_endpoint.headers),
                                    "type": "http",
                                    "url": effective_url,
                                }
                            }
                        }
                        mcp_cfg_path = await transport.write_ephemeral_file(
                            agent=submission.agent,
                            directory=eph_dir,
                            filename="mcp_config.json",
                            content=canonical_json_str(doc),
                        )

                    argv = self.build_cli_argv(
                        launch_spec=submission.agent.launch_spec,
                        config=rt_cfg,
                        model=submission.session.model,
                        external_session_id=submission.session.external_session_id,
                        mcp_config_path=mcp_cfg_path,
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
                except Exception:
                    if handle is not None:
                        await handle.terminate()
                    if eph_dir is not None:
                        await transport.remove_ephemeral_dir(
                            agent=submission.agent, directory=eph_dir
                        )
                    if tunnel_handle is not None:
                        await tunnel_handle.close()
                    raise

                rt = _ClaudeSessionRuntime(
                    session_id=session_id,
                    agent_id=submission.agent.agent_id,
                    runtime_instance_id=rt_id,
                    agent_snapshot=submission.agent,
                    transport=transport,
                    handle=handle,
                    ephemeral_dir=eph_dir,
                    tunnel_handle=tunnel_handle,
                    runtime_fingerprint=desired_fp,
                    external_session_id=submission.session.external_session_id,
                    bootstrap_delivery_id=submission.delivery_id,
                    callbacks=callbacks,
                    secret_values_for_redaction=secret_values_for_redaction,
                    reserved_count=1,
                    is_starting=True,
                )
                self._runtimes[session_id] = rt
                rt.reader_task = asyncio.create_task(self._reader_loop(rt))
                accepted_mid_turn = False
                freshly_spawned = True

            # Write-Ahead Commitment Point: persist dispatch_phase='dispatching' BEFORE writing stdin.
            try:
                dispatch_started_ms = await callbacks.before_external_dispatch(
                    session_id=session_id,
                    runtime_instance_id=rt.runtime_instance_id,
                    delivery_id=submission.delivery_id,
                    input_id=submission.input_id,
                )
            except BaseException:
                rt.reserved_count = max(0, rt.reserved_count - 1)
                if freshly_spawned and not rt.in_flight:
                    await self._close_runtime_locked(
                        session_id,
                        reason="pre_dispatch_aborted",
                        callbacks=callbacks,
                    )
                raise

            # Register in-flight BEFORE write_line so ultra-fast stdout responses NEVER race ahead of registration.
            rt.in_flight[submission.input_id] = InputEvidence.WRITTEN
            rt.is_starting = False
            rt.last_activity_monotonic = time.monotonic()

            user_frame = {
                "message": {"content": submission.prompt_text, "role": "user"},
                "priority": submission.delivery_timing.value,
                "type": "user",
                "uuid": submission.input_id,
            }
            try:
                async with rt.handle.acquire_write_slot(timeout=15.0) as writer:
                    await writer.write_line(
                        canonical_json_str(user_frame), timeout=15.0
                    )
            except Exception as exc:
                # dispatch_phase='dispatching' is ALREADY persisted: treat post-commitment write/drain failure
                # honestly as DeliveryOutcomeUnknownError and tear down broken runtime.
                rt.in_flight.pop(submission.input_id, None)
                await self._close_runtime_locked(
                    session_id,
                    reason="stdin_write_failed",
                    callbacks=callbacks,
                    fail_in_flight_error=DeliveryOutcomeUnknownError(
                        sanitize_diagnostic_text(
                            f"Claude CLI stdin write failed while sibling inputs were in flight: {exc}",
                            secret_values=rt.secret_values_for_redaction,
                        ),
                        stage="process_stdin_write_failed",
                    ),
                )
                raise DeliveryOutcomeUnknownError(
                    sanitize_diagnostic_text(
                        f"Failed to dispatch input to Claude CLI stdin after write-ahead commitment: {exc}",
                        secret_values=rt.secret_values_for_redaction,
                    ),
                    stage="process_stdin_write_failed",
                ) from exc
            finally:
                rt.reserved_count = max(0, rt.reserved_count - 1)

            await callbacks.on_input_receipt(
                RuntimeInputReceipt(
                    session_id,
                    rt.runtime_instance_id,
                    submission.input_id,
                    InputEvidence.WRITTEN,
                )
            )
            return RuntimeSubmitAck(
                runtime_instance_id=rt.runtime_instance_id,
                accepted_mid_turn=accepted_mid_turn,
                dispatch_started_at_ms=dispatch_started_ms,
                delivery_guarantee=self.capabilities.delivery_guarantee,
                immediate_outcome=None,
            )

    async def _record_evidence(
        self, rt: _ClaudeSessionRuntime, uid: str, evidence: InputEvidence
    ) -> None:
        entry = rt.in_flight.get(uid)
        if entry is None or entry == evidence or entry.confirms_delivery:
            return
        if await rt.callbacks.on_input_receipt(
            RuntimeInputReceipt(rt.session_id, rt.runtime_instance_id, uid, evidence)
        ):
            rt.in_flight[uid] = evidence

    async def _note_result_gaps(
        self, rt: _ClaudeSessionRuntime, uuids: list[str], zero_turn: bool
    ) -> None:
        # Results can be out of order. Only the omitted prefix is in question,
        # never later inputs which may still be queued. A started command stays
        # protected until its own end signal. No cancellation or retry here.
        ids = tuple(rt.in_flight)
        reported = set(uuids)
        last = max((i for i, uid in enumerate(ids) if uid in reported), default=-1)
        if (reported and last < 0) or (not reported and len(ids) != 1):
            # An unaddressed frame cannot identify which parallel input it concerns.
            return
        for index, uid in enumerate(ids):
            entry = rt.in_flight.get(uid)
            if entry is None or entry.confirms_delivery:
                continue
            if zero_turn and uid in reported:
                await self._record_evidence(
                    rt, uid, InputEvidence.AWAITING_CONFIRMATION
                )
            elif (
                not reported or (index < last and uid not in reported)
            ) and entry is InputEvidence.WRITTEN:
                await self._record_evidence(
                    rt, uid, InputEvidence.AWAITING_CONFIRMATION
                )

    async def _reader_loop(self, rt: _ClaudeSessionRuntime) -> None:
        assistant_chunks: list[str] = []
        try:
            while not rt.closed:
                raw_line = await rt.handle.read_line()
                if raw_line is None:
                    stderr_tail = await rt.handle.read_stderr_tail()
                    redacted = sanitize_diagnostic_text(
                        f"Claude CLI process exited unexpectedly. stderr={stderr_tail}",
                        secret_values=rt.secret_values_for_redaction,
                    )
                    async with self._get_session_lock(rt.session_id):
                        if self._runtimes.get(rt.session_id) is rt and not rt.closed:
                            err = (
                                DeliveryOutcomeUnknownError(
                                    redacted, stage="post_dispatch_connection_lost"
                                )
                                if rt.in_flight
                                else None
                            )
                            await self._close_runtime_locked(
                                rt.session_id,
                                reason="process_eof",
                                callbacks=rt.callbacks,
                                fail_in_flight_error=err,
                            )
                    return

                line = raw_line.strip()
                if not line:
                    continue
                try:
                    frame = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(frame, dict):
                    continue

                rt.last_activity_monotonic = time.monotonic()
                frame_type = frame.get("type")
                frame_sid = frame.get("session_id")
                if isinstance(frame_sid, str) and frame_sid.strip():
                    if rt.external_session_id is None:
                        bound_sid = frame_sid.strip()
                        try:
                            await rt.callbacks.on_session_bound(
                                session_id=rt.session_id,
                                runtime_instance_id=rt.runtime_instance_id,
                                delivery_id=rt.bootstrap_delivery_id,
                                external_session_id=bound_sid,
                            )
                        except Exception as exc:
                            logger.warning(
                                "Claude external_session_id binding rejected for session_id=%s: %s",
                                rt.session_id,
                                exc,
                            )
                            async with self._get_session_lock(rt.session_id):
                                if (
                                    self._runtimes.get(rt.session_id) is rt
                                    and not rt.closed
                                ):
                                    await self._close_runtime_locked(
                                        rt.session_id,
                                        reason="session_bind_failed",
                                        callbacks=rt.callbacks,
                                        fail_in_flight_error=DeliveryOutcomeUnknownError(
                                            f"External session binding failed: {exc}",
                                            stage="session_bind_failed",
                                        ),
                                    )
                            return
                        rt.external_session_id = bound_sid
                        await rt.callbacks.on_stream_event(
                            session_id=rt.session_id,
                            runtime_instance_id=rt.runtime_instance_id,
                            event=AgentStreamEvent(
                                kind=AgentDriverEventKind.SESSION_INIT,
                                external_session_id=bound_sid,
                            ),
                        )

                if frame_sid and frame_sid != rt.external_session_id:
                    continue
                if frame_type == "command_lifecycle":
                    uid = frame.get("command_uuid")
                    if isinstance(uid, str) and uid in rt.in_flight:
                        if frame.get("state") in ("queued", "started"):
                            await self._record_evidence(rt, uid, InputEvidence.ACCEPTED)
                        elif frame.get("state") == "completed":
                            # A zero-turn hook may finish without a consumption receipt.
                            await self._record_evidence(
                                rt, uid, InputEvidence.AWAITING_CONFIRMATION
                            )
                    continue
                if frame_type == "control_request":
                    self._handle_control_request(rt, frame)
                    continue
                if frame_type == "control_cancel_request":
                    self._handle_control_cancel_request(rt, frame)
                    continue

                if frame_type == "assistant":
                    source_ids = frame.get("user_message_uuids")
                    if (
                        frame_sid
                        and isinstance(source_ids, list)
                        and not frame.get("error")
                    ):
                        for source_id in source_ids:
                            if isinstance(source_id, str):
                                await self._record_evidence(
                                    rt, source_id, InputEvidence.CLAUDE_ASSISTANT
                                )
                    msg_obj = frame.get("message") or {}
                    for block in msg_obj.get("content") or []:
                        if not isinstance(block, dict):
                            continue
                        b_type = block.get("type")
                        if b_type == "text":
                            txt = str(block.get("text", ""))
                            assistant_chunks.append(txt)
                            await rt.callbacks.on_stream_event(
                                session_id=rt.session_id,
                                runtime_instance_id=rt.runtime_instance_id,
                                event=AgentStreamEvent(
                                    kind=AgentDriverEventKind.TEXT_DELTA,
                                    external_session_id=rt.external_session_id,
                                    text=txt,
                                ),
                            )
                        elif b_type == "tool_use":
                            await rt.callbacks.on_stream_event(
                                session_id=rt.session_id,
                                runtime_instance_id=rt.runtime_instance_id,
                                event=AgentStreamEvent(
                                    kind=AgentDriverEventKind.TOOL_USE,
                                    external_session_id=rt.external_session_id,
                                    tool_name=str(block.get("name", "")),
                                    tool_call_id=str(block.get("id", "")),
                                ),
                            )
                elif frame_type == "result":
                    final_txt = "".join(assistant_chunks) or str(
                        frame.get("result") or ""
                    )
                    assistant_chunks.clear()

                    raw_uuids = frame.get("user_message_uuids")
                    uuids_valid = isinstance(raw_uuids, list) and all(
                        isinstance(u, str) for u in raw_uuids
                    )
                    is_err = bool(frame.get("is_error", False))

                    if not uuids_valid:
                        # Zero single-input fallback: missing user_message_uuids is a fatal protocol violation.
                        err = DeliveryOutcomeUnknownError(
                            "Claude CLI result frame omitted required user_message_uuids correlation list.",
                            stage="protocol_missing_input_correlation",
                        )
                        async with self._get_session_lock(rt.session_id):
                            if (
                                self._runtimes.get(rt.session_id) is rt
                                and not rt.closed
                            ):
                                await self._close_runtime_locked(
                                    rt.session_id,
                                    reason="protocol_missing_input_correlation",
                                    callbacks=rt.callbacks,
                                    fail_in_flight_error=err if rt.in_flight else None,
                                )
                        return

                    zero_turn = frame.get("num_turns") == 0
                    if not is_err:
                        await self._note_result_gaps(rt, raw_uuids, zero_turn)
                        if zero_turn:
                            continue

                    # Match ONLY genuine currently in-flight UUIDs (empty list or duplicates settle nothing)
                    matched_ids: list[str] = []
                    seen_ids: set[str] = set()
                    for uid in raw_uuids:
                        if uid in rt.in_flight and uid not in seen_ids:
                            matched_ids.append(uid)
                            seen_ids.add(uid)

                    if not matched_ids:
                        continue

                    await rt.callbacks.on_stream_event(
                        session_id=rt.session_id,
                        runtime_instance_id=rt.runtime_instance_id,
                        event=AgentStreamEvent(
                            kind=AgentDriverEventKind.ERROR
                            if is_err
                            else AgentDriverEventKind.TURN_COMPLETED,
                            external_session_id=rt.external_session_id,
                            text="" if is_err else final_txt,
                        ),
                    )
                    outcome = RuntimeExecutionOutcome(
                        session_id=rt.session_id,
                        runtime_instance_id=rt.runtime_instance_id,
                        settled_input_ids=tuple(matched_ids),
                        delivery_guarantee=self.capabilities.delivery_guarantee,
                        external_session_id=rt.external_session_id,
                        ack_payload={
                            "external_session_id": rt.external_session_id,
                            "subtype": frame.get("subtype"),
                            "user_message_uuids": list(raw_uuids),
                        },
                        assistant_text=final_txt if not is_err else "",
                        error=DeliveryOutcomeUnknownError(
                            sanitize_diagnostic_text(
                                str(
                                    frame.get("result")
                                    or "Claude CLI returned error result."
                                ),
                                secret_values=rt.secret_values_for_redaction,
                            ),
                            stage="cli_result_error",
                        )
                        if is_err
                        else None,
                    )
                    # Persist-First: only evict from rt.in_flight the exact IDs confirmed persisted.
                    persisted = await rt.callbacks.on_execution_outcome(outcome)
                    for uid in persisted:
                        rt.in_flight.pop(uid, None)
                    rt.last_activity_monotonic = time.monotonic()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception(
                "ClaudeCodeDriver reader loop crashed for session_id=%s", rt.session_id
            )
            async with self._get_session_lock(rt.session_id):
                if self._runtimes.get(rt.session_id) is rt and not rt.closed:
                    await self._close_runtime_locked(
                        rt.session_id,
                        reason="reader_loop_error",
                        callbacks=rt.callbacks,
                        fail_in_flight_error=(
                            DeliveryOutcomeUnknownError(
                                sanitize_diagnostic_text(
                                    f"Claude reader loop error: {exc}",
                                    secret_values=rt.secret_values_for_redaction,
                                ),
                                stage="reader_loop_error",
                            )
                            if rt.in_flight
                            else None
                        ),
                    )

    @staticmethod
    def _build_claude_control_response(
        *, request_id: str, inner_response: dict[str, object]
    ) -> dict[str, object]:
        return {
            "response": {
                "request_id": request_id,
                "response": inner_response,
                "subtype": "success",
            },
            "type": "control_response",
        }

    async def _send_claude_control_deny(
        self,
        rt: _ClaudeSessionRuntime,
        *,
        request_id: str,
        message: str,
        tool_use_id: str | None = None,
        interrupt: bool = False,
    ) -> WriteResult:
        if rt.closed or not rt.handle.is_running or rt.handle.is_write_corrupted:
            return WriteResult.NOT_WRITTEN
        inner: dict[str, object] = {
            "behavior": "deny",
            "interrupt": interrupt,
            "message": message,
        }
        if tool_use_id:
            inner["toolUseID"] = tool_use_id
        frame = self._build_claude_control_response(
            request_id=request_id, inner_response=inner
        )
        try:
            async with rt.handle.acquire_write_slot(timeout=10.0) as writer:
                await writer.write_line(canonical_json_str(frame), timeout=10.0)
            return WriteResult.WRITTEN
        except DeliveryOutcomeUnknownError:
            return WriteResult.UNKNOWN
        except Exception:
            return WriteResult.NOT_WRITTEN

    def _handle_control_cancel_request(
        self, rt: _ClaudeSessionRuntime, frame: Mapping[str, object]
    ) -> None:
        raw_rid = frame.get("request_id")
        if not isinstance(raw_rid, str) or not raw_rid:
            return
        key = NativeRequestKey.from_rpc_id(
            session_id=rt.session_id,
            runtime_instance_id=rt.runtime_instance_id,
            rpc_id=raw_rid,
        )
        pending = rt.pending_controls.get(key)
        if pending is None:
            return
        pending.cancelled = True
        if pending.handle is not None:
            asyncio.create_task(
                pending.handle.withdraw(
                    reason=InteractionEndReason.NATIVE_CANCELLED,
                    detail="claude_control_cancel_request",
                )
            )

    def _handle_control_request(
        self, rt: _ClaudeSessionRuntime, frame: Mapping[str, object]
    ) -> None:
        raw_rid = frame.get("request_id")
        req_obj = frame.get("request")
        if (
            not isinstance(raw_rid, str)
            or not raw_rid
            or not isinstance(req_obj, Mapping)
        ):
            return
        subtype = str(req_obj.get("subtype") or "")
        if subtype != "can_use_tool":
            # Non-can_use_tool control requests (e.g. unsupported hooks) fail closed immediately.
            asyncio.create_task(
                self._send_claude_control_deny(
                    rt,
                    request_id=raw_rid,
                    message=f"Unsupported Claude control_request subtype '{subtype}'.",
                )
            )
            return

        if rt.is_starting or not rt.turn_active:
            asyncio.create_task(
                self._send_claude_control_deny(
                    rt,
                    request_id=raw_rid,
                    message="Control requests during unstarted/idle phase are not permitted.",
                )
            )
            return

        key = NativeRequestKey.from_rpc_id(
            session_id=rt.session_id,
            runtime_instance_id=rt.runtime_instance_id,
            rpc_id=raw_rid,
        )
        if key in rt.pending_controls:
            return

        pending = _PendingClaudeControl(key=key, raw_request_id=raw_rid)
        rt.pending_controls[key] = pending
        pending.task = asyncio.create_task(
            self._process_can_use_tool_control(rt, pending, dict(req_obj))
        )

    async def _process_can_use_tool_control(
        self,
        rt: _ClaudeSessionRuntime,
        pending: _PendingClaudeControl,
        req_obj: dict[str, object],
    ) -> None:
        tool_name = str(req_obj.get("tool_name") or "").strip()
        raw_input = req_obj.get("input")
        tool_input: dict[str, object] = (
            dict(raw_input) if isinstance(raw_input, Mapping) else {}
        )
        raw_tuid = req_obj.get("tool_use_id")
        tool_use_id = (
            str(raw_tuid).strip()
            if isinstance(raw_tuid, str) and raw_tuid.strip()
            else None
        )
        raw_suggestions = req_obj.get("permission_suggestions")
        suggestions: list[object] = (
            list(raw_suggestions) if isinstance(raw_suggestions, list) else []
        )
        blocked_path = req_obj.get("blocked_path")
        decision_reason = str(req_obj.get("decision_reason") or "").strip()

        try:
            native_interaction: NativeInteraction
            question_key_to_text: dict[str, str] = {}
            question_option_labels: dict[str, dict[str, str]] = {}
            suggestion_by_opt_key: dict[str, object] = {}

            if tool_name == "AskUserQuestion":
                raw_qs = tool_input.get("questions")
                if not isinstance(raw_qs, list) or not raw_qs:
                    await self._send_claude_control_deny(
                        rt,
                        request_id=pending.raw_request_id,
                        message="AskUserQuestion missing valid questions array.",
                        tool_use_id=tool_use_id,
                    )
                    return
                questions: list[UserInputQuestion] = []
                seen_q_texts: set[str] = set()
                for idx, q_raw in enumerate(raw_qs, start=1):
                    if not isinstance(q_raw, Mapping):
                        await self._send_claude_control_deny(
                            rt,
                            request_id=pending.raw_request_id,
                            message="Malformed AskUserQuestion entry.",
                            tool_use_id=tool_use_id,
                        )
                        return
                    q_text = str(q_raw.get("question") or "").strip()
                    if not q_text or q_text in seen_q_texts:
                        await self._send_claude_control_deny(
                            rt,
                            request_id=pending.raw_request_id,
                            message="Duplicate or empty question text in AskUserQuestion cannot be mapped losslessly.",
                            tool_use_id=tool_use_id,
                        )
                        return
                    seen_q_texts.add(q_text)
                    q_key = f"q{idx}"
                    question_key_to_text[q_key] = q_text
                    header = str(q_raw.get("header") or "").strip()
                    is_multi = bool(q_raw.get("multiSelect", False))
                    raw_opts = q_raw.get("options")
                    choices: list[UserInputChoice] = []
                    opt_labels: dict[str, str] = {}
                    seen_labels: set[str] = set()
                    if isinstance(raw_opts, list):
                        for o_idx, o_raw in enumerate(raw_opts, start=1):
                            if not isinstance(o_raw, Mapping):
                                continue
                            lbl = str(o_raw.get("label") or "").strip()
                            if not lbl or lbl in seen_labels:
                                await self._send_claude_control_deny(
                                    rt,
                                    request_id=pending.raw_request_id,
                                    message="Ambiguous or duplicate option label in AskUserQuestion.",
                                    tool_use_id=tool_use_id,
                                )
                                return
                            seen_labels.add(lbl)
                            okey = f"o{o_idx}"
                            opt_labels[okey] = lbl
                            choices.append(
                                UserInputChoice(
                                    option_key=okey,
                                    label=lbl,
                                    description=str(
                                        o_raw.get("description") or ""
                                    ).strip()[:1024],
                                )
                            )
                    question_option_labels[q_key] = opt_labels
                    input_type = (
                        UserInputType.MULTI_SELECT
                        if is_multi
                        else (
                            UserInputType.SINGLE_SELECT
                            if choices
                            else UserInputType.FREE_TEXT
                        )
                    )
                    questions.append(
                        UserInputQuestion(
                            question_key=q_key,
                            title=q_text[:2048],
                            description=header[:4096],
                            input_type=input_type,
                            options=tuple(choices),
                            required=True,
                            allow_other=True,
                            is_secret=False,
                        )
                    )

                native_interaction = NativeInteraction(
                    key=pending.key,
                    kind=InteractionKind.USER_INPUT,
                    native_method="control_request:can_use_tool:AskUserQuestion",
                    external_session_id=rt.external_session_id,
                    native_item_id=tool_use_id,
                    blocking_scope=BlockingScope(
                        kind=BlockingScopeKind.BLOCKED_INPUTS,
                        input_ids=rt.active_input_ids,
                    )
                    if rt.turn_active
                    else BlockingScope(BlockingScopeKind.BLOCKED_RUNTIME),
                    user_input=UserInputRequest(
                        title="Claude Code 请求用户输入",
                        summary=f"共 {len(questions)} 道问题",
                        tool_name=tool_name,
                        tool_call_id=tool_use_id,
                        questions=tuple(questions),
                        supports_decline=True,
                        supports_cancel=True,
                        allow_empty_submit=False,
                    ),
                )
            else:
                target = PermissionTarget.project(
                    canonical_json_str(tool_input),
                    secret_values=rt.secret_values_for_redaction,
                )
                target_text = target.text
                cmd_preview = ""
                if isinstance(tool_input.get("command"), str):
                    cmd_preview = str(tool_input["command"])
                elif isinstance(tool_input.get("file_path"), str):
                    cmd_preview = str(tool_input["file_path"])
                elif isinstance(blocked_path, str):
                    cmd_preview = blocked_path
                summary_raw = redact_secrets(
                    f"{tool_name or 'Tool'}: {cmd_preview or target_text}",
                    secret_values=rt.secret_values_for_redaction,
                )
                summary = summary_raw[:MAX_INTERACTION_SUMMARY_CHARS]
                can_allow = (
                    bool(tool_name and isinstance(raw_input, Mapping))
                    and target.complete
                )
                details: list[str] = []
                if isinstance(blocked_path, str) and blocked_path:
                    path = PermissionTarget.project(
                        blocked_path, secret_values=rt.secret_values_for_redaction
                    )
                    details.append(f"blocked_path={path.text}")
                    can_allow = can_allow and path.complete
                opts: list[PermissionOption] = []
                if can_allow:
                    opts.append(
                        PermissionOption(
                            option_key="allow_once",
                            label="允许本次",
                            decision=PermissionDecision.ALLOW,
                            scope=PermissionScope.ONCE,
                            turn_effect=PermissionTurnEffect.CONTINUE_ALLOWED,
                        )
                    )
                    for s_idx, sugg in enumerate(suggestions, start=1):
                        raw_rule = canonical_json_str(sugg)
                        s_detail = redact_secrets(
                            raw_rule, secret_values=rt.secret_values_for_redaction
                        )
                        if s_detail != raw_rule or len(s_detail) > 4096:
                            continue
                        s_key = f"allow_suggestion_{s_idx}"
                        suggestion_by_opt_key[s_key] = sugg
                        dest = (
                            str(sugg.get("destination") or "session")
                            if isinstance(sugg, Mapping)
                            else "session"
                        )
                        scope = (
                            PermissionScope.PERSISTENT_RULE
                            if dest
                            in {"userSettings", "projectSettings", "localSettings"}
                            else PermissionScope.SESSION
                        )
                        opts.append(
                            PermissionOption(
                                option_key=s_key,
                                label=f"允许并应用建议规则 ({dest})",
                                decision=PermissionDecision.ALLOW,
                                scope=scope,
                                turn_effect=PermissionTurnEffect.CONTINUE_ALLOWED,
                                detail=s_detail,
                            )
                        )
                opts.append(
                    PermissionOption(
                        option_key="deny_once",
                        label="拒绝本次",
                        decision=PermissionDecision.DENY,
                        scope=PermissionScope.ONCE,
                        turn_effect=PermissionTurnEffect.CONTINUE_ALLOWED,
                    )
                )
                opts.append(
                    PermissionOption(
                        option_key="deny_abort",
                        label="拒绝并中止本轮",
                        decision=PermissionDecision.CANCEL,
                        scope=PermissionScope.ONCE,
                        turn_effect=PermissionTurnEffect.ABORT_TURN,
                    )
                )
                native_interaction = NativeInteraction(
                    key=pending.key,
                    kind=InteractionKind.PERMISSION,
                    native_method="control_request:can_use_tool",
                    external_session_id=rt.external_session_id,
                    native_item_id=tool_use_id,
                    blocking_scope=BlockingScope(
                        kind=BlockingScopeKind.BLOCKED_INPUTS,
                        input_ids=rt.active_input_ids,
                    )
                    if rt.turn_active
                    else BlockingScope(BlockingScopeKind.BLOCKED_RUNTIME),
                    permission=PermissionRequest(
                        action=tool_name or "tool_execution",
                        target=target_text,
                        summary=summary,
                        reason=redact_secrets(
                            decision_reason,
                            secret_values=rt.secret_values_for_redaction,
                        )[:MAX_INTERACTION_SUMMARY_CHARS],
                        tool_name=tool_name or None,
                        tool_call_id=tool_use_id,
                        can_allow=can_allow,
                        truncated=target.truncated,
                        options=tuple(opts),
                        target_details=tuple(details),
                    ),
                )

            if pending.cancelled or rt.closed:
                return

            try:
                ihandle = await rt.callbacks.interactions.open(native_interaction)
            except Exception as exc:
                if not pending.cancelled and not rt.closed:
                    await self._send_claude_control_deny(
                        rt,
                        request_id=pending.raw_request_id,
                        message=f"Runtime interaction unavailable: {exc}",
                        tool_use_id=tool_use_id,
                    )
                return

            pending.handle = ihandle
            if pending.cancelled:
                await ihandle.withdraw(
                    reason=InteractionEndReason.NATIVE_CANCELLED,
                    detail="cancelled_before_open_completed",
                )
                return

            wait_res = await ihandle.wait_response()
            if pending.cancelled or rt.closed:
                return
            if isinstance(wait_res, InteractionEnd) and wait_res.reason in {
                InteractionEndReason.NATIVE_CANCELLED,
                InteractionEndReason.NATIVE_RESOLVED,
                InteractionEndReason.RUNTIME_CLOSED,
            }:
                return

            # Acquire exclusive write slot BEFORE final begin_write() authority verification!
            try:
                async with rt.handle.acquire_write_slot(timeout=15.0) as writer:
                    if pending.cancelled or rt.closed:
                        return
                    permit = await ihandle.begin_write()
                    if isinstance(permit, WriteGranted):
                        inner_resp: dict[str, object]
                        if isinstance(permit.response, InputResponse):
                            if permit.response.action is UserInputAction.ACCEPT:
                                answers_map: dict[str, str] = {}
                                for ans in permit.response.answers:
                                    q_text = question_key_to_text.get(ans.question_key)
                                    if q_text is None:
                                        continue
                                    lbl_map = question_option_labels.get(
                                        ans.question_key, {}
                                    )
                                    parts = [
                                        lbl_map[ok]
                                        for ok in ans.option_keys
                                        if ok in lbl_map
                                    ]
                                    if ans.text:
                                        parts.append(ans.text)
                                    answers_map[q_text] = ", ".join(parts)
                                updated_inp = dict(tool_input)
                                updated_inp["answers"] = answers_map
                                inner_resp = {
                                    "behavior": "allow",
                                    "updatedInput": updated_inp,
                                }
                            else:
                                inner_resp = {
                                    "behavior": "deny",
                                    "interrupt": False,
                                    "message": "User declined or cancelled the question.",
                                }
                        else:
                            assert isinstance(permit.response, PermissionResponse)
                            okey = permit.response.option_key
                            if okey == "allow_once":
                                inner_resp = {
                                    "behavior": "allow",
                                    "updatedInput": tool_input,
                                }
                            elif okey in suggestion_by_opt_key:
                                inner_resp = {
                                    "behavior": "allow",
                                    "updatedInput": tool_input,
                                    "updatedPermissions": [suggestion_by_opt_key[okey]],
                                }
                            elif okey == "deny_abort":
                                inner_resp = {
                                    "behavior": "deny",
                                    "interrupt": True,
                                    "message": "Denied and interrupted by user.",
                                }
                            else:
                                inner_resp = {
                                    "behavior": "deny",
                                    "interrupt": False,
                                    "message": "Denied by user.",
                                }
                        if tool_use_id:
                            inner_resp["toolUseID"] = tool_use_id
                        out_frame = self._build_claude_control_response(
                            request_id=pending.raw_request_id,
                            inner_response=inner_resp,
                        )
                        await write_interaction_frame(
                            writer,
                            ihandle,
                            frame=out_frame,
                            purpose=WritePurpose.HUMAN_RESPONSE,
                        )
                    elif isinstance(permit, WriteDenied) and permit.cleanup_permitted:
                        if pending.cancelled or rt.closed:
                            await ihandle.finish_write(
                                purpose=WritePurpose.PROTOCOL_CLEANUP,
                                result=WriteResult.NOT_WRITTEN,
                                detail="cancelled_before_cleanup",
                            )
                            return
                        cleanup_inner: dict[str, object] = {
                            "behavior": "deny",
                            "interrupt": False,
                            "message": f"Interaction ended before response ({permit.reason.value}).",
                        }
                        if tool_use_id:
                            cleanup_inner["toolUseID"] = tool_use_id
                        cleanup_frame = self._build_claude_control_response(
                            request_id=pending.raw_request_id,
                            inner_response=cleanup_inner,
                        )
                        await write_interaction_frame(
                            writer,
                            ihandle,
                            frame=cleanup_frame,
                            purpose=WritePurpose.PROTOCOL_CLEANUP,
                        )
            except DriverExecutionError:
                await ihandle.finish_write(
                    purpose=WritePurpose.HUMAN_RESPONSE,
                    result=WriteResult.NOT_WRITTEN,
                    detail="write_slot_unavailable",
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "Claude control_request handler failed for session_id=%s request_id=%s",
                rt.session_id,
                pending.raw_request_id,
            )
        finally:
            if rt.pending_controls.get(pending.key) is pending:
                rt.pending_controls.pop(pending.key, None)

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
        pending_list = list(rt.pending_controls.values())
        rt.pending_controls.clear()
        current = asyncio.current_task()
        for pend in pending_list:
            pend.cancelled = True
            if pend.handle is not None:
                try:
                    await pend.handle.withdraw(
                        reason=InteractionEndReason.RUNTIME_CLOSED,
                        detail=reason,
                    )
                except Exception:
                    pass
            if (
                pend.task is not None
                and pend.task is not current
                and not pend.task.done()
            ):
                pend.task.cancel()
        reader = rt.reader_task
        if reader is not None and reader is not current and not reader.done():
            reader.cancel()
        try:
            await rt.handle.terminate()
        finally:
            if rt.ephemeral_dir is not None:
                await rt.transport.remove_ephemeral_dir(
                    agent=rt.agent_snapshot, directory=rt.ephemeral_dir
                )
            if rt.tunnel_handle is not None:
                await rt.tunnel_handle.close()
        for pend in pending_list:
            if pend.task is not None and pend.task is not current:
                try:
                    await pend.task
                except BaseException:
                    pass
        if reader is not None and reader is not current:
            try:
                await reader
            except BaseException:
                pass

        effective_cb = callbacks or rt.callbacks
        if rt.in_flight and fail_in_flight_error is None:
            fail_in_flight_error = DeliveryOutcomeUnknownError(
                "Claude runtime closed without final input evidence.",
                stage="claude_input_unconfirmed",
            )
        if fail_in_flight_error is not None and rt.in_flight:
            remaining_ids = tuple(rt.in_flight.keys())
            outcome = RuntimeExecutionOutcome(
                session_id=rt.session_id,
                runtime_instance_id=rt.runtime_instance_id,
                settled_input_ids=remaining_ids,
                delivery_guarantee=self.capabilities.delivery_guarantee,
                external_session_id=rt.external_session_id,
                ack_payload={
                    "external_session_id": rt.external_session_id,
                    "reason": reason,
                },
                error=fail_in_flight_error,
                fatal_runtime_closed=True,
            )
            try:
                persisted = await effective_cb.on_execution_outcome(outcome)
                for uid in persisted:
                    rt.in_flight.pop(uid, None)
            except Exception:
                logger.exception(
                    "Failed to settle in-flight Claude inputs during close for session_id=%s",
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
                    or rt.turn_active
                    or rt.pending_controls
                ):
                    continue
                if (now_mono - rt.last_activity_monotonic) >= idle_ttl_seconds:
                    await self._close_runtime_locked(
                        sid, reason="idle_ttl_expired", callbacks=callbacks
                    )
                    reaped += 1
        return reaped

    async def _resolve_projects_root(
        self, *, agent: RegisteredAgent
    ) -> tuple[ExecutionTransportPort, str]:
        transport = self._require_transport(agent)
        if (
            agent.transport_kind is TransportKind.LOCAL_PROCESS
            and self._local_projects_dir_override is not None
        ):
            return transport, str(self._local_projects_dir_override)
        home_dir = await transport.resolve_home_dir(agent=agent)
        config_dir = (
            agent.launch_spec.env.get("CLAUDE_CONFIG_DIR")
            if agent.launch_spec
            else None
        )
        if config_dir:
            return transport, (
                posixpath.join(config_dir, "projects")
                if agent.transport_kind is TransportKind.SSH_PROCESS
                else str(Path(config_dir) / "projects")
            )
        if agent.transport_kind is TransportKind.SSH_PROCESS:
            return transport, posixpath.join(home_dir, ".claude", "projects")
        return transport, str(Path(home_dir) / ".claude" / "projects")

    async def _resolve_project_dir(
        self, *, agent: RegisteredAgent, cwd: str
    ) -> tuple[ExecutionTransportPort, str]:
        transport, projects_root = await self._resolve_projects_root(agent=agent)
        encoded = encode_claude_project_dirname(cwd)
        if agent.transport_kind is TransportKind.SSH_PROCESS:
            return transport, posixpath.join(projects_root, encoded)
        return transport, str(Path(projects_root) / encoded)

    async def _native_records(
        self, agent: RegisteredAgent, external_session_id: str | None
    ) -> tuple[AgentConversationSummary, ...]:
        transport, root = await self._resolve_projects_root(agent=agent)
        records = await transport.native_workspace_records(
            agent=agent, root=root, external_session_id=external_session_id
        )
        summaries = []
        for row in records:
            paths = list(row["declared"])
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
        """On-demand zero-copy JSONL parser (never persisted into MCP SQLite)."""
        cwd = workspace_root
        if not cwd:
            return ()
        transport, project_dir = await self._resolve_project_dir(agent=agent, cwd=cwd)
        if agent.transport_kind is TransportKind.SSH_PROCESS:
            jsonl_path = posixpath.join(project_dir, f"{external_session_id}.jsonl")
        else:
            jsonl_path = str(Path(project_dir) / f"{external_session_id}.jsonl")
        raw_text = await transport.read_text_file(agent=agent, path=jsonl_path)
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
            if rec.get("isSidechain") is True:
                continue
            rec_type = rec.get("type")
            if rec_type not in {"user", "assistant"}:
                continue
            msg_obj = rec.get("message")
            if not isinstance(msg_obj, dict):
                continue
            content = msg_obj.get("content")
            blocks: list[AgentPrivateHistoryBlock] = []
            if isinstance(content, str):
                blocks.append(AgentPrivateHistoryBlock(kind="text", content=content))
            elif isinstance(content, list):
                for item in content:
                    if not isinstance(item, dict):
                        continue
                    itype = item.get("type")
                    if itype == "text":
                        blocks.append(
                            AgentPrivateHistoryBlock(
                                kind="text", content=str(item.get("text", ""))
                            )
                        )
                    elif itype == "thinking":
                        blocks.append(
                            AgentPrivateHistoryBlock(
                                kind="thinking", content=str(item.get("thinking", ""))
                            )
                        )
                    elif itype == "tool_use":
                        blocks.append(
                            AgentPrivateHistoryBlock(
                                kind="tool_use",
                                content=canonical_json_str(item.get("input", {})),
                                tool_name=str(item.get("name", "")),
                                tool_call_id=str(item.get("id", "")),
                            )
                        )
                    elif itype == "tool_result":
                        blocks.append(
                            AgentPrivateHistoryBlock(
                                kind="tool_result",
                                content=str(item.get("content", "")),
                                tool_call_id=str(item.get("tool_use_id", "")),
                            )
                        )
            if not blocks:
                continue
            messages.append(
                AgentPrivateHistoryMessage(
                    message_id=str(rec.get("uuid") or f"line-{idx}"),
                    role=rec_type,
                    blocks=tuple(blocks),
                    created_at_ms=None,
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
                    f"Claude runtime closed while inputs were in flight (reason={reason}).",
                    stage=reason,
                )
                if (rt is not None and rt.in_flight)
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
