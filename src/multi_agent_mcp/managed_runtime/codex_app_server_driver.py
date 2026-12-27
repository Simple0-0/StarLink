"""Unified Codex CLI Driver (`codex app-server --stdio`): model/list, multi-alias disable_add isolation, 5 ServerRequests, turn/steer & batched clientId settlement."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import posixpath
import time
import tomllib
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from multi_agent_mcp.domain.canonical import (
    canonical_json_str,
    canonical_sha256,
    now_ms,
)
from multi_agent_mcp.domain.diagnostics import redact_secrets, sanitize_diagnostic_text
from multi_agent_mcp.domain.errors import (
    DeliveryOutcomeUnknownError,
    DomainError,
    DomainErrorCode,
    DriverExecutionError,
    RuntimeDispatchYieldedError,
    TransportFileNotFoundError,
)
from multi_agent_mcp.domain.model.agent import (
    AgentDriverKind,
    CodexEnvConfig,
    CodexSandboxMode,
    CodexSessionRuntimeConfig,
    McpCallbackMode,
    ModelCatalogProjection,
    ModelEntry,
    ProcessLaunchSpec,
    RegisteredAgent,
    TransportKind,
    canonical_native_id,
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
    PermissionGrantItem,
    PermissionOption,
    PermissionRequest,
    PermissionResponse,
    PermissionScope,
    PermissionScopeChoice,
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
from multi_agent_mcp.domain.model.ticket import ALL_MCP_TOOL_NAMES
from multi_agent_mcp.domain.ports.driver import (
    EphemeralWorkspaceDir,
    ExecutionTransportPort,
    InteractionHandle,
    ManagedProcessHandle,
    ManagedTunnelHandle,
    RuntimeEventCallbacks,
)
from multi_agent_mcp.managed_runtime.acp_protocol import (
    _ParsedElicitationForm,
    parse_acp_elicitation_form,
)
from multi_agent_mcp.managed_runtime.connected_input import (
    codex_input,
    codex_status,
    require_native_idle,
    submit_connected_input,
)
from multi_agent_mcp.managed_runtime.interaction_write import write_interaction_frame

logger = logging.getLogger("multi_agent_mcp.managed_runtime.codex")

_CODEX_CAPABILITIES = DriverCapabilities(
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

_PROBE_TIMEOUT_SECONDS = 25.0
_MAX_MODEL_LIST_PAGES = 20
_MANAGED_MCP_TOKEN_ENV = "MAM_RUNTIME_TOKEN"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class _CodexRpcError(Exception):
    def __init__(self, code: int | None, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _normalize_mcp_url_key(url: str) -> tuple[str, str, int, str] | None:
    try:
        p = urlparse(url.strip())
    except Exception:
        return None
    if p.scheme not in {"http", "https"} or not p.hostname:
        return None
    host = p.hostname.strip().lower()
    norm_host = "__loopback__" if host in _LOOPBACK_HOSTS else host
    port = p.port or (443 if p.scheme == "https" else 80)
    path = (p.path or "/").rstrip("/") or "/"
    return (p.scheme.lower(), norm_host, port, path)


def _find_conflicting_codex_mcp_servers(
    *,
    config_toml_text: str | None,
    managed_server_name: str,
    configured_server_name: str,
    effective_mcp_url: str | None,
) -> tuple[tuple[str, ...], str]:
    """Read-only scan of Codex `config.toml` returning `(conflicting_names_to_disable, safe_managed_name)`.

    Catches conflicting names, `stdio-bridge` entries, AND arbitrary aliases (e.g. `collab_backup`)
    pointing at the same MCP service endpoint, while leaving all unrelated user MCP servers intact.
    """
    if not config_toml_text or not config_toml_text.strip():
        return (), managed_server_name
    try:
        parsed = tomllib.loads(config_toml_text)
    except Exception as exc:
        raise DriverExecutionError(
            f"Failed to parse target CODEX_HOME/config.toml for MCP isolation: {exc}",
            stage="codex_config_isolation",
            retryable=False,
        ) from exc

    raw_servers = parsed.get("mcp_servers")
    if not isinstance(raw_servers, Mapping):
        return (), managed_server_name

    target_url_key = (
        _normalize_mcp_url_key(effective_mcp_url) if effective_mcp_url else None
    )
    conflict_names: list[str] = []

    for srv_name, srv_cfg in raw_servers.items():
        if not isinstance(srv_name, str) or not isinstance(srv_cfg, Mapping):
            continue
        if srv_cfg.get("enabled") is False:
            continue

        is_conflict = False
        if srv_name in {configured_server_name, "multi_agent_mcp"}:
            is_conflict = True
        cmd = str(srv_cfg.get("command") or "")
        args = srv_cfg.get("args")
        args_str = " ".join(str(a) for a in args) if isinstance(args, list) else ""
        cmd_blob = f"{cmd} {args_str}".lower()
        if "multi_agent_mcp" in cmd_blob or "stdio-bridge" in cmd_blob:
            is_conflict = True
        srv_url = srv_cfg.get("url")
        if isinstance(srv_url, str) and target_url_key is not None:
            if _normalize_mcp_url_key(srv_url) == target_url_key:
                is_conflict = True

        if is_conflict:
            conflict_names.append(srv_name)

    # CLI overrides merge tables. Never reuse an existing name, even if it is
    # disabled or conflicting: it may still contribute a stdio command.
    final_managed = managed_server_name
    index = 0
    while final_managed in raw_servers:
        index += 1
        final_managed = f"{managed_server_name}_{index}"
    return tuple(sorted(conflict_names)), final_managed


def _build_codex_sandbox_policy(
    sandbox_mode: CodexSandboxMode,
    additional_workspaces: tuple[str, ...],
) -> dict[str, Any]:
    """Build structured `turn/start` `sandboxPolicy` object (strictly distinct from `thread/start.sandbox` string)."""
    if sandbox_mode is CodexSandboxMode.READ_ONLY:
        return {"type": "readOnly"}
    if sandbox_mode is CodexSandboxMode.DANGER_FULL_ACCESS:
        return {"type": "dangerFullAccess"}
    policy: dict[str, Any] = {"type": "workspaceWrite"}
    if additional_workspaces:
        policy["writableRoots"] = list(additional_workspaces)
    return policy


def _toml_key_segment(name: str) -> str:
    if name.replace("_", "").replace("-", "").isalnum():
        return name
    return json.dumps(name)


@dataclass
class _PendingCodexServerRequest:
    key: NativeRequestKey
    raw_rpc_id: int | str
    method: str
    is_blocking: bool
    resolved_by_server: bool = False
    handle: InteractionHandle | None = None
    task: asyncio.Task[None] | None = None


@dataclass
class _CodexSessionRuntime:
    session_id: int
    agent_id: int
    runtime_instance_id: str
    agent_snapshot: RegisteredAgent
    transport: ExecutionTransportPort
    handle: ManagedProcessHandle
    ephemeral_dir: EphemeralWorkspaceDir | None
    tunnel_handle: ManagedTunnelHandle | None
    runtime_fingerprint: str
    external_session_id: str
    callbacks: RuntimeEventCallbacks
    secret_values_for_redaction: list[str]
    managed_mcp_server_name: str | None
    disabled_mcp_names: tuple[str, ...]
    active_interaction_kinds: frozenset[InteractionKind]
    # Keep input order and the native consumption fact together, through turn/completed.
    in_flight: dict[str, bool] = field(default_factory=dict)
    active_turn_id: str | None = None
    pending_rpcs: dict[tuple[str, str], asyncio.Future[dict[str, Any]]] = field(
        default_factory=dict
    )
    pending_server_reqs: dict[NativeRequestKey, _PendingCodexServerRequest] = field(
        default_factory=dict
    )
    blocking_req_keys: set[NativeRequestKey] = field(default_factory=set)
    item_cache: dict[str, dict[str, Any]] = field(default_factory=dict)
    turn_assistant_chunks: list[str] = field(default_factory=list)
    reserved_count: int = 0
    is_starting: bool = True
    turn_start_rpc: tuple[str, str] | None = None
    rpc_seq: int = 0
    last_activity_monotonic: float = field(default_factory=time.monotonic)
    reader_task: asyncio.Task[None] | None = None
    closed: bool = False

    def next_rpc_id(self) -> int:
        self.rpc_seq += 1
        return self.rpc_seq


class CodexAppServerDriver:
    """Unified `AgentDriverPort` for `driver_kind='codex'` (`model/list` + managed `app-server --stdio` execution)."""

    def __init__(
        self,
        *,
        transports: dict[TransportKind, ExecutionTransportPort],
        secret_references: Mapping[str, str] | None = None,
    ) -> None:
        self._transports = dict(transports)
        self._secrets = dict(secret_references or {})
        self._runtimes: dict[int, _CodexSessionRuntime] = {}
        self._session_locks: dict[int, asyncio.Lock] = {}

    @property
    def driver_kind(self) -> AgentDriverKind:
        return AgentDriverKind.CODEX

    @property
    def capabilities(self) -> DriverCapabilities:
        return _CODEX_CAPABILITIES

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

    def _can_steer_now(self, rt: _CodexSessionRuntime) -> bool:
        """Dynamic mid-turn projection: active turn with zero blocking interactions pending.

        Conservative `False` during blocking waits reflects current unverified-consumption-on-interrupt
        semantics (`late1`/`late2`), kept dynamic inside the driver rather than a permanent global ban.
        """
        return (
            not rt.closed
            and not rt.is_starting
            and rt.handle.is_running
            and not rt.handle.is_write_corrupted
            and bool(rt.external_session_id)
            and rt.active_turn_id is not None
            and not rt.blocking_req_keys
            and (len(rt.in_flight) + rt.reserved_count)
            < self.capabilities.max_in_flight_inputs
        )

    async def observe_execution(
        self, *, agent: RegisteredAgent, targets: tuple[NativeExecutionTarget, ...]
    ) -> dict[str, ExecutionStatus]:
        if len(targets) == 1 and targets[0].connection is not None:
            return {targets[0].external_session_id: await codex_status(targets[0])}
        transport = self._require_transport(agent)
        root = await self._codex_home(agent, transport)
        ids = tuple(t.external_session_id for t in targets)
        rows = await transport.native_execution_records(agent=agent, root=root, ids=ids)
        return {sid: self._execution_status(rows.get(sid, {})) for sid in ids}

    @staticmethod
    def _execution_status(row: dict[str, object]) -> ExecutionStatus:
        if (
            row.get("status") == "inProgress"
            and row.get("occupied") is True
            and row.get("ended") is False
        ):
            return ExecutionStatus.RUNNING
        if (
            row.get("status") in ("completed", "interrupted")
            and row.get("ended") is True
        ):
            return ExecutionStatus.IDLE
        return ExecutionStatus.UNKNOWN

    @staticmethod
    async def _codex_home(
        agent: RegisteredAgent, transport: ExecutionTransportPort
    ) -> str:
        assert agent.launch_spec is not None
        local = agent.transport_kind is TransportKind.LOCAL_PROCESS
        root = agent.launch_spec.env.get("CODEX_HOME") or (
            os.environ.get("CODEX_HOME") if local else None
        )
        if root:
            return root
        home = await transport.resolve_home_dir(agent=agent)
        return str(Path(home) / ".codex") if local else posixpath.join(home, ".codex")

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
        return ActiveRuntimeSnapshot(
            session_id=session_id,
            agent_id=rt.agent_id,
            runtime_instance_id=rt.runtime_instance_id,
            runtime_fingerprint=rt.runtime_fingerprint,
            external_session_id=rt.external_session_id or None,
            turn_active=rt.active_turn_id is not None or rt.turn_start_rpc is not None,
            tracked_input_ids=tuple(rt.in_flight.keys()),
            supports_mid_turn_now=self._can_steer_now(rt),
            last_activity_monotonic=rt.last_activity_monotonic,
            is_starting=rt.is_starting,
            has_pending_server_request=bool(rt.pending_server_reqs),
            active_interaction_kinds=rt.active_interaction_kinds,
            pending_interaction_count=len(rt.pending_server_reqs),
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
    def build_model_probe_argv(launch_spec: ProcessLaunchSpec) -> tuple[str, ...]:
        argv = list(launch_spec.command)
        if "app-server" not in argv:
            argv.append("app-server")
        if "--stdio" not in argv:
            argv.append("--stdio")
        return tuple(argv)

    @staticmethod
    def build_cli_argv(
        *,
        launch_spec: ProcessLaunchSpec,
        disabled_mcp_names: tuple[str, ...],
        managed_mcp_server_name: str | None,
        effective_mcp_url: str | None,
    ) -> tuple[str, ...]:
        argv = list(launch_spec.command)
        if "app-server" not in argv:
            argv.append("app-server")
        if "--stdio" not in argv:
            argv.append("--stdio")
        for name in disabled_mcp_names:
            seg = _toml_key_segment(name)
            argv.extend(["-c", f"mcp_servers.{seg}.enabled=false"])
        if managed_mcp_server_name and effective_mcp_url:
            seg = _toml_key_segment(managed_mcp_server_name)
            argv.extend(
                [
                    "-c",
                    f"mcp_servers.{seg}.url={json.dumps(effective_mcp_url)}",
                    "-c",
                    f"mcp_servers.{seg}.bearer_token_env_var={json.dumps(_MANAGED_MCP_TOKEN_ENV)}",
                ]
            )
        argv.extend(launch_spec.extra_args)
        return tuple(argv)

    @staticmethod
    def _parse_model_item(raw: Mapping[str, Any]) -> ModelEntry | None:
        if raw.get("hidden") is True:
            return None
        model_id = str(raw.get("model") or raw.get("id") or "").strip()
        if not model_id:
            return None
        display_name = str(raw.get("displayName") or model_id).strip() or model_id
        is_default = bool(raw.get("isDefault", False))
        raw_efforts = raw.get("supportedReasoningEfforts")
        efforts: list[str] = []
        if isinstance(raw_efforts, list):
            for entry in raw_efforts:
                if isinstance(entry, Mapping):
                    val = str(
                        entry.get("reasoningEffort")
                        or entry.get("effort")
                        or entry.get("value")
                        or ""
                    ).strip()
                elif isinstance(entry, str):
                    val = entry.strip()
                else:
                    val = ""
                if val and val not in efforts:
                    efforts.append(val)
        default_effort_raw = raw.get("defaultReasoningEffort")
        default_effort = (
            str(default_effort_raw).strip()
            if isinstance(default_effort_raw, str) and default_effort_raw.strip()
            else None
        )
        if efforts:
            effort_support = "known_set"
        elif raw_efforts is not None:
            effort_support = "unsupported"
        else:
            effort_support = "unknown"
        return ModelEntry(
            model_id=model_id,
            display_name=display_name,
            is_default=is_default,
            resolved_model=None,
            effort_support=effort_support,  # type: ignore[arg-type]
            supported_efforts=tuple(efforts),
            default_effort=default_effort,
        )

    @staticmethod
    async def _read_probe_rpc_response(
        handle: ManagedProcessHandle,
        *,
        expected_id: int,
        secret_values: list[str],
        stage: str,
    ) -> dict[str, Any]:
        while True:
            raw_line = await handle.read_line()
            if raw_line is None:
                stderr_tail = await handle.read_stderr_tail()
                raise DriverExecutionError(
                    sanitize_diagnostic_text(
                        f"codex app-server exited before replying to rpc id={expected_id}. stderr={stderr_tail}",
                        secret_values=secret_values,
                    ),
                    stage=stage,
                    retryable=True,
                )
            line = raw_line.strip()
            if not line:
                continue
            try:
                frame = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(frame, dict) or frame.get("id") != expected_id:
                continue
            if frame.get("error") is not None:
                err_obj = frame["error"]
                msg = (
                    str(err_obj.get("message") or err_obj)
                    if isinstance(err_obj, Mapping)
                    else str(err_obj)
                )
                raise DriverExecutionError(
                    sanitize_diagnostic_text(
                        f"codex app-server returned error: {msg}",
                        secret_values=secret_values,
                    ),
                    stage=stage,
                    retryable=False,
                )
            result = frame.get("result")
            return result if isinstance(result, dict) else {}

    async def list_models(self, *, agent: RegisteredAgent) -> ModelCatalogProjection:
        """Spawn `codex app-server --stdio` in a neutral ephemeral dir and page `model/list` (ZERO threads / ZERO LLM calls)."""
        if agent.launch_spec is None:
            raise DriverExecutionError(
                "CodexAppServerDriver requires launch_spec.",
                stage="codex_model_list",
                retryable=False,
            )
        transport = self._require_transport(agent)
        secret_env = self._resolve_secret_env(agent.launch_spec)
        secret_values = list(self._secrets.values())
        argv = self.build_model_probe_argv(agent.launch_spec)

        eph_dir: EphemeralWorkspaceDir | None = None
        handle: ManagedProcessHandle | None = None
        try:
            eph_dir = await transport.create_ephemeral_dir(
                agent=agent, prefix="mam_codex_probe_"
            )
            handle = await transport.spawn_process(
                agent=agent,
                argv=argv,
                cwd=eph_dir.dir_path,
                env_overrides=dict(agent.launch_spec.env),
                secret_env=secret_env,
                ephemeral_dir=eph_dir,
            )

            async def _run_protocol() -> tuple[list[ModelEntry], str]:
                assert handle is not None
                req_id = 1
                async with handle.acquire_write_slot(timeout=10.0) as writer:
                    await writer.write_line(
                        canonical_json_str(
                            {
                                "id": req_id,
                                "jsonrpc": "2.0",
                                "method": "initialize",
                                "params": {
                                    "capabilities": {"experimentalApi": False},
                                    "clientInfo": {
                                        "name": "multi-agent-mcp",
                                        "version": "0.1.0",
                                    },
                                },
                            }
                        ),
                        timeout=10.0,
                    )
                init_res = await self._read_probe_rpc_response(
                    handle,
                    expected_id=req_id,
                    secret_values=secret_values,
                    stage="codex_model_list",
                )
                user_agent = str(init_res.get("userAgent") or "").strip()
                proto_token = (
                    user_agent.split()[0] if user_agent else "codex_app_server_stdio_v1"
                )
                async with handle.acquire_write_slot(timeout=10.0) as writer:
                    await writer.write_line(
                        canonical_json_str(
                            {"jsonrpc": "2.0", "method": "initialized", "params": {}}
                        ),
                        timeout=10.0,
                    )

                collected: list[ModelEntry] = []
                seen_ids: set[str] = set()
                cursor: str | None = None
                for _page in range(_MAX_MODEL_LIST_PAGES):
                    req_id += 1
                    params: dict[str, Any] = {"limit": 100}
                    if cursor is not None:
                        params["cursor"] = cursor
                    async with handle.acquire_write_slot(timeout=10.0) as writer:
                        await writer.write_line(
                            canonical_json_str(
                                {
                                    "id": req_id,
                                    "jsonrpc": "2.0",
                                    "method": "model/list",
                                    "params": params,
                                }
                            ),
                            timeout=10.0,
                        )
                    res = await self._read_probe_rpc_response(
                        handle,
                        expected_id=req_id,
                        secret_values=secret_values,
                        stage="codex_model_list",
                    )
                    raw_data = res.get("data")
                    if isinstance(raw_data, list):
                        for item in raw_data:
                            if not isinstance(item, Mapping):
                                continue
                            entry = self._parse_model_item(item)
                            if entry is not None and entry.model_id not in seen_ids:
                                seen_ids.add(entry.model_id)
                                collected.append(entry)
                    next_cursor = res.get("nextCursor")
                    if isinstance(next_cursor, str) and next_cursor.strip():
                        cursor = next_cursor.strip()
                    else:
                        break
                return collected, proto_token

            models, proto_ver = await asyncio.wait_for(
                _run_protocol(), timeout=_PROBE_TIMEOUT_SECONDS
            )
            return ModelCatalogProjection(
                status="ok",
                completeness="authoritative",
                fetched_at_ms=now_ms(),
                probe_protocol_version=proto_ver[:64],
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

    async def _read_target_codex_config(
        self, *, agent: RegisteredAgent, transport: ExecutionTransportPort
    ) -> str | None:
        """Read-only fetch of effective target CODEX_HOME/config.toml (NEVER mutates user config)."""
        codex_home: str | None = None
        if agent.launch_spec is not None:
            for k, v in agent.launch_spec.env.items():
                if k.upper() == "CODEX_HOME" and v.strip():
                    codex_home = v.strip()
                    break
        if not codex_home and agent.transport_kind is TransportKind.LOCAL_PROCESS:
            codex_home = os.environ.get("CODEX_HOME") or None
        if codex_home is None:
            home_dir = await transport.resolve_home_dir(agent=agent)
            if agent.transport_kind is TransportKind.SSH_PROCESS:
                codex_home = posixpath.join(home_dir, ".codex")
            else:
                codex_home = str(Path(home_dir) / ".codex")
        cfg_path = (
            posixpath.join(codex_home, "config.toml")
            if agent.transport_kind is TransportKind.SSH_PROCESS
            else str(Path(codex_home) / "config.toml")
        )
        try:
            text = await transport.read_text_file(agent=agent, path=cfg_path)
        except TransportFileNotFoundError:
            return None
        if "\ufffd" in text:
            raise DriverExecutionError(
                "Unreadable Codex configuration encoding.",
                stage="codex_config_isolation",
                retryable=False,
            )
        return text

    async def _send_rpc(
        self,
        rt: _CodexSessionRuntime,
        *,
        method: str,
        params: Mapping[str, Any],
        stage: str,
        timeout: float | None = 30.0,
        post_dispatch: bool = False,
    ) -> dict[str, Any]:
        req_id = rt.next_rpc_id()
        key = ("int", str(req_id))
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        rt.pending_rpcs[key] = fut
        if method == "turn/start":
            rt.turn_start_rpc = key
        frame = {
            "id": req_id,
            "jsonrpc": "2.0",
            "method": method,
            "params": dict(params),
        }
        try:
            async with rt.handle.acquire_write_slot(timeout=15.0) as writer:
                await writer.write_line(canonical_json_str(frame), timeout=15.0)
        except DeliveryOutcomeUnknownError:
            rt.pending_rpcs.pop(key, None)
            raise
        except Exception as exc:
            rt.pending_rpcs.pop(key, None)
            if post_dispatch:
                raise DeliveryOutcomeUnknownError(
                    sanitize_diagnostic_text(
                        f"Codex RPC '{method}' failed after write-ahead commitment: {exc}",
                        secret_values=rt.secret_values_for_redaction,
                    ),
                    stage=stage,
                ) from exc
            raise DriverExecutionError(
                sanitize_diagnostic_text(
                    f"Codex RPC '{method}' write failed: {exc}",
                    secret_values=rt.secret_values_for_redaction,
                ),
                stage=stage,
                retryable=True,
            ) from exc

        try:
            if timeout is not None:
                return await asyncio.wait_for(fut, timeout=timeout)
            return await fut
        except TimeoutError as exc:
            rt.pending_rpcs.pop(key, None)
            if post_dispatch:
                raise DeliveryOutcomeUnknownError(
                    f"Codex RPC '{method}' timed out.", stage=stage
                ) from exc
            raise DriverExecutionError(
                f"Codex RPC '{method}' timed out.", stage=stage, retryable=True
            ) from exc

    async def _verify_mcp_isolation(
        self, rt: _CodexSessionRuntime, *, endpoint: str, server_identity: str
    ) -> None:
        """Only dispatch after the actual thread has one complete managed catalogue."""

        def error(message: str) -> DriverExecutionError:
            return DriverExecutionError(
                f"Codex MCP isolation failed: {message}",
                stage="codex_mcp_isolation_failed",
                retryable=False,
            )

        expected = _normalize_mcp_url_key(endpoint)
        if expected is None or not rt.external_session_id:
            raise error("missing target thread or endpoint")
        found = False
        params: dict[str, Any] = {"threadId": rt.external_session_id, "limit": 100}
        cursors: set[str] = set()
        while True:
            try:
                res = await self._send_rpc(
                    rt,
                    method="mcpServerStatus/list",
                    params=params,
                    stage="codex_mcp_isolation_verify",
                    timeout=15.0,
                )
            except _CodexRpcError as exc:
                raise error("could not read thread MCP inventory") from exc
            if not isinstance(res.get("data"), list):
                raise error("invalid inventory")
            for item in res["data"]:
                if (
                    not isinstance(item, Mapping)
                    or not isinstance(item.get("name"), str)
                    or not isinstance(item.get("tools"), Mapping)
                ):
                    raise error("invalid server record")
                name = item["name"]
                tools = set(item["tools"])
                url = item.get("httpUrl")
                origin = _normalize_mcp_url_key(url) if isinstance(url, str) else None
                if name == rt.managed_mcp_server_name:
                    if (
                        found
                        or tools != ALL_MCP_TOOL_NAMES
                        or item.get("toolsError")
                        or origin != expected
                    ):
                        raise error(
                            "managed server is duplicated, incomplete or bound to a different endpoint"
                        )
                    found = True
                    continue
                info = item.get("serverInfo")
                same_service = (
                    isinstance(info, Mapping) and info.get("name") == server_identity
                )
                if tools and (
                    name in rt.disabled_mcp_names
                    or origin == expected
                    or same_service
                    or ALL_MCP_TOOL_NAMES.issubset(tools)
                ):
                    raise error(f"conflicting server '{name}'")
            cursor = res.get("nextCursor")
            if cursor is None:
                break
            if (
                not isinstance(cursor, str)
                or not cursor
                or cursor in cursors
                or len(cursors) >= 100
            ):
                raise error("invalid inventory cursor")
            cursors.add(cursor)
            params["cursor"] = cursor
        if not found:
            raise error("managed server missing from thread")

    async def submit_input(
        self,
        submission: RuntimeInputSubmission,
        *,
        callbacks: RuntimeEventCallbacks,
    ) -> RuntimeSubmitAck:
        if submission.native_connection is not None:
            return await submit_connected_input(submission, callbacks, codex_input)
        env_cfg = submission.agent.driver_config
        if not isinstance(env_cfg, CodexEnvConfig):
            raise DriverExecutionError(
                "CodexAppServerDriver requires CodexEnvConfig.",
                stage="driver_config",
                retryable=False,
            )
        rt_cfg = submission.session.runtime_config
        if not isinstance(rt_cfg, CodexSessionRuntimeConfig):
            raise DriverExecutionError(
                "CodexAppServerDriver requires CodexSessionRuntimeConfig.",
                stage="driver_config",
                retryable=False,
            )
        if submission.agent.launch_spec is None:
            raise DriverExecutionError(
                "CodexAppServerDriver requires launch_spec.",
                stage="driver_config",
                retryable=False,
            )
        cwd = submission.session.workspace_root
        if cwd is None:
            raise DriverExecutionError(
                "CodexAppServerDriver requires AgentSession.workspace_root.",
                stage="driver_config",
                retryable=False,
            )

        session_id = submission.session.session_id
        transport = self._require_transport(submission.agent)
        secret_env = self._resolve_secret_env(submission.agent.launch_spec)
        secret_values = list(self._secrets.values())
        bearer_token_raw: str | None = None
        if submission.mcp_endpoint is not None:
            secret_values.extend(submission.mcp_endpoint.headers.values())
            auth_h = submission.mcp_endpoint.headers.get("Authorization", "")
            if auth_h.lower().startswith("bearer "):
                bearer_token_raw = auth_h[7:].strip()
                secret_values.append(bearer_token_raw)

        desired_fp = self.compute_runtime_fingerprint(submission=submission)

        async with self._get_session_lock(session_id):
            existing = self._runtimes.get(session_id)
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
                is_mid_turn = bool(rt.in_flight) or rt.active_turn_id is not None
                if is_mid_turn:
                    if submission.delivery_timing is DeliveryTiming.LATER:
                        raise DriverExecutionError(
                            "Cannot mid-turn steer a 'later' submission into a busy Codex turn.",
                            code=DomainErrorCode.RUNTIME_BUSY,
                            stage="runtime_busy",
                            retryable=True,
                        )
                    if not self._can_steer_now(rt):
                        # Yield unstarted claim cleanly rather than burning retries!
                        raise RuntimeDispatchYieldedError(
                            "Codex runtime is currently blocked on interaction or not steerable; yielding unstarted claim.",
                            stage="codex_steer_yielded",
                        )
                rt.reserved_count += 1
            else:
                if existing is not None and not existing.closed:
                    if existing.in_flight or existing.pending_server_reqs:
                        raise DriverExecutionError(
                            "Active Codex runtime has in-flight inputs or pending interactions; waiting for drain.",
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
                    root = await self._codex_home(submission.agent, transport)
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
                rt_new: _CodexSessionRuntime | None = None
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
                                    "SSH reverse tunnel requires tunnel_local_port.",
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

                    disabled_names: tuple[str, ...] = ()
                    managed_name: str | None = None
                    if submission.mcp_endpoint is not None and effective_url:
                        cfg_toml = await self._read_target_codex_config(
                            agent=submission.agent, transport=transport
                        )
                        disabled_names, managed_name = (
                            _find_conflicting_codex_mcp_servers(
                                config_toml_text=cfg_toml,
                                managed_server_name="mam_managed",
                                configured_server_name=submission.mcp_endpoint.server_name,
                                effective_mcp_url=effective_url,
                            )
                        )

                    spawn_secret_env = dict(secret_env)
                    if bearer_token_raw:
                        spawn_secret_env[_MANAGED_MCP_TOKEN_ENV] = bearer_token_raw

                    if (
                        submission.agent.transport_kind is TransportKind.SSH_PROCESS
                        and (
                            bool(submission.agent.launch_spec.env)
                            or bool(spawn_secret_env)
                        )
                    ):
                        eph_dir = await transport.create_ephemeral_dir(
                            agent=submission.agent, prefix="mam_codex_"
                        )

                    argv = self.build_cli_argv(
                        launch_spec=submission.agent.launch_spec,
                        disabled_mcp_names=disabled_names,
                        managed_mcp_server_name=managed_name,
                        effective_mcp_url=effective_url,
                    )
                    handle = await transport.spawn_process(
                        agent=submission.agent,
                        argv=argv,
                        cwd=cwd,
                        env_overrides=dict(submission.agent.launch_spec.env),
                        secret_env=spawn_secret_env,
                        ephemeral_dir=eph_dir,
                    )

                    # Handshake/mode-gated active interaction kinds: Default mode keeps USER_INPUT honest!
                    initial_active_kinds = frozenset({InteractionKind.PERMISSION})

                    rt_new = _CodexSessionRuntime(
                        session_id=session_id,
                        agent_id=submission.agent.agent_id,
                        runtime_instance_id=rt_id,
                        agent_snapshot=submission.agent,
                        transport=transport,
                        handle=handle,
                        ephemeral_dir=eph_dir,
                        tunnel_handle=tunnel_handle,
                        runtime_fingerprint=desired_fp,
                        external_session_id="",
                        callbacks=callbacks,
                        secret_values_for_redaction=secret_values,
                        managed_mcp_server_name=managed_name,
                        disabled_mcp_names=disabled_names,
                        active_interaction_kinds=initial_active_kinds,
                        reserved_count=1,
                        is_starting=True,
                    )
                    rt_new.reader_task = asyncio.create_task(self._reader_loop(rt_new))

                    # Step 1: initialize (experimentalApi=False) + initialized
                    try:
                        await self._send_rpc(
                            rt_new,
                            method="initialize",
                            params={
                                "capabilities": {"experimentalApi": False},
                                "clientInfo": {
                                    "name": "multi-agent-mcp",
                                    "version": "0.1.0",
                                },
                            },
                            stage="codex_initialize",
                        )
                    except _CodexRpcError as exc:
                        raise DriverExecutionError(
                            f"Codex initialize failed: {exc.message}",
                            stage="codex_initialize",
                            retryable=True,
                        ) from exc

                    async with handle.acquire_write_slot(timeout=10.0) as writer:
                        await writer.write_line(
                            canonical_json_str(
                                {
                                    "jsonrpc": "2.0",
                                    "method": "initialized",
                                    "params": {},
                                }
                            ),
                            timeout=10.0,
                        )

                    # Step 2: thread/resume (strict ID match!) or thread/start
                    # Native-default: omit approvalPolicy/sandbox unless explicitly specified!
                    thread_params: dict[str, Any] = {
                        "approvalsReviewer": "user",
                        "cwd": cwd,
                    }
                    if submission.session.model:
                        thread_params["model"] = submission.session.model
                    if rt_cfg.approval_policy is not None:
                        thread_params["approvalPolicy"] = rt_cfg.approval_policy.value
                    if rt_cfg.sandbox_mode is not None:
                        thread_params["sandbox"] = rt_cfg.sandbox_mode.value
                    if submission.session.additional_workspaces:
                        thread_params["config"] = {
                            "sandbox_workspace_write": {
                                "writable_roots": list(
                                    submission.session.additional_workspaces
                                )
                            }
                        }

                    if submission.session.external_session_id is not None:
                        thread_params["threadId"] = (
                            submission.session.external_session_id
                        )
                        try:
                            t_res = await self._send_rpc(
                                rt_new,
                                method="thread/resume",
                                params=thread_params,
                                stage="codex_thread_resume",
                            )
                        except _CodexRpcError as exc:
                            if "already has an active writer" in exc.message.lower():
                                raise RuntimeDispatchYieldedError(
                                    "Native thread has an active writer.",
                                    stage="external_owner",
                                ) from exc
                            raise DriverExecutionError(
                                f"Codex thread/resume failed: {exc.message}",
                                stage="codex_thread_resume",
                                retryable=True,
                            ) from exc
                        t_obj = t_res.get("thread")
                        returned_tid = (
                            str(t_obj.get("id") or "").strip()
                            if isinstance(t_obj, Mapping)
                            else ""
                        )
                        if returned_tid != submission.session.external_session_id:
                            raise DriverExecutionError(
                                f"Codex thread/resume returned mismatched threadId '{returned_tid}' "
                                f"(expected '{submission.session.external_session_id}').",
                                stage="codex_thread_resume_mismatch",
                                retryable=False,
                            )
                        rt_new.external_session_id = (
                            submission.session.external_session_id
                        )
                    else:
                        try:
                            t_res = await self._send_rpc(
                                rt_new,
                                method="thread/start",
                                params=thread_params,
                                stage="codex_thread_start",
                            )
                        except _CodexRpcError as exc:
                            raise DriverExecutionError(
                                f"Codex thread/start failed: {exc.message}",
                                stage="codex_thread_start",
                                retryable=True,
                            ) from exc
                        t_obj = t_res.get("thread")
                        tid = (
                            str(t_obj.get("id") or "").strip()
                            if isinstance(t_obj, Mapping)
                            else ""
                        )
                        if not tid:
                            raise DriverExecutionError(
                                "Codex thread/start returned an empty thread.id.",
                                stage="codex_thread_start",
                                retryable=False,
                            )
                        rt_new.external_session_id = tid
                    if submission.mcp_endpoint is not None:
                        assert effective_url is not None
                        await self._verify_mcp_isolation(
                            rt_new,
                            endpoint=effective_url,
                            server_identity=submission.mcp_endpoint.server_name,
                        )

                    if submission.session.external_session_id is None:
                        await callbacks.on_session_bound(
                            session_id=session_id,
                            runtime_instance_id=rt_id,
                            delivery_id=submission.delivery_id,
                            external_session_id=tid,
                        )
                        await callbacks.on_stream_event(
                            session_id=session_id,
                            runtime_instance_id=rt_id,
                            event=AgentStreamEvent(
                                kind=AgentDriverEventKind.SESSION_INIT,
                                external_session_id=tid,
                            ),
                        )
                except Exception:
                    if rt_new is not None:
                        rt_new.closed = True
                        if (
                            rt_new.reader_task is not None
                            and not rt_new.reader_task.done()
                        ):
                            rt_new.reader_task.cancel()
                    if handle is not None:
                        await handle.terminate()
                    if eph_dir is not None:
                        await transport.remove_ephemeral_dir(
                            agent=submission.agent, directory=eph_dir
                        )
                    if tunnel_handle is not None:
                        await tunnel_handle.close()
                    raise

                rt = rt_new
                self._runtimes[session_id] = rt
                is_mid_turn = False
                freshly_spawned = True

            # Dispatch: mid-turn `turn/steer` vs new `turn/start`
            try:
                if is_mid_turn:
                    # Re-check steerability inside exclusive write slot BEFORE Write-Ahead commitment!
                    async with rt.handle.acquire_write_slot(timeout=15.0) as writer:
                        if not self._can_steer_now(rt):
                            raise RuntimeDispatchYieldedError(
                                "Codex turn became non-steerable before dispatch; yielding unstarted claim.",
                                stage="codex_steer_yielded_in_slot",
                            )
                        dispatch_started_ms = await callbacks.before_external_dispatch(
                            session_id=session_id,
                            runtime_instance_id=rt.runtime_instance_id,
                            delivery_id=submission.delivery_id,
                            input_id=submission.input_id,
                        )
                        rt.in_flight[submission.input_id] = False
                        rt.last_activity_monotonic = time.monotonic()
                        req_id = rt.next_rpc_id()
                        key = ("int", str(req_id))
                        fut: asyncio.Future[dict[str, Any]] = (
                            asyncio.get_running_loop().create_future()
                        )
                        rt.pending_rpcs[key] = fut
                        steer_frame = {
                            "id": req_id,
                            "jsonrpc": "2.0",
                            "method": "turn/steer",
                            "params": {
                                "clientUserMessageId": submission.input_id,
                                "expectedTurnId": rt.active_turn_id,
                                "input": [
                                    {"text": submission.prompt_text, "type": "text"}
                                ],
                                "threadId": rt.external_session_id,
                            },
                        }
                        try:
                            await writer.write_line(
                                canonical_json_str(steer_frame), timeout=15.0
                            )
                        except Exception as exc:
                            rt.pending_rpcs.pop(key, None)
                            rt.in_flight.pop(submission.input_id, None)
                            raise DeliveryOutcomeUnknownError(
                                sanitize_diagnostic_text(
                                    f"Codex turn/steer write failed after write-ahead commitment: {exc}",
                                    secret_values=rt.secret_values_for_redaction,
                                ),
                                stage="codex_steer_write_failed",
                            ) from exc

                    try:
                        await asyncio.wait_for(fut, timeout=30.0)
                    except Exception as exc:
                        raise DeliveryOutcomeUnknownError(
                            sanitize_diagnostic_text(
                                f"Codex turn/steer RPC failed after dispatch: {exc}",
                                secret_values=rt.secret_values_for_redaction,
                            ),
                            stage="codex_steer_rpc_failed",
                        ) from exc

                    await callbacks.on_input_receipt(
                        RuntimeInputReceipt(
                            session_id,
                            rt.runtime_instance_id,
                            submission.input_id,
                            InputEvidence.ACCEPTED,
                        )
                    )
                    return RuntimeSubmitAck(
                        runtime_instance_id=rt.runtime_instance_id,
                        accepted_mid_turn=True,
                        dispatch_started_at_ms=dispatch_started_ms,
                        delivery_guarantee=self.capabilities.delivery_guarantee,
                        immediate_outcome=None,
                    )

                # New turn: `turn/start`
                dispatch_started_ms = await callbacks.before_external_dispatch(
                    session_id=session_id,
                    runtime_instance_id=rt.runtime_instance_id,
                    delivery_id=submission.delivery_id,
                    input_id=submission.input_id,
                )
                rt.in_flight[submission.input_id] = False
                rt.turn_assistant_chunks.clear()
                rt.is_starting = False
                rt.last_activity_monotonic = time.monotonic()

                turn_params: dict[str, Any] = {
                    "approvalsReviewer": "user",
                    "clientUserMessageId": submission.input_id,
                    "cwd": cwd,
                    "input": [{"text": submission.prompt_text, "type": "text"}],
                    "threadId": rt.external_session_id,
                }
                if submission.session.model:
                    turn_params["model"] = submission.session.model
                if rt_cfg.approval_policy is not None:
                    turn_params["approvalPolicy"] = rt_cfg.approval_policy.value
                if rt_cfg.sandbox_mode is not None:
                    turn_params["sandboxPolicy"] = _build_codex_sandbox_policy(
                        rt_cfg.sandbox_mode, submission.session.additional_workspaces
                    )
                if rt_cfg.effort is not None:
                    turn_params["effort"] = rt_cfg.effort

                try:
                    await self._send_rpc(
                        rt,
                        method="turn/start",
                        params=turn_params,
                        stage="codex_turn_start",
                        timeout=30.0,
                        post_dispatch=True,
                    )
                except Exception as exc:
                    rt.in_flight.pop(submission.input_id, None)
                    await self._close_runtime_locked(
                        session_id,
                        reason="codex_turn_start_failed",
                        callbacks=callbacks,
                        fail_in_flight_error=DeliveryOutcomeUnknownError(
                            sanitize_diagnostic_text(
                                f"Codex turn/start failed after write-ahead commitment: {exc}",
                                secret_values=rt.secret_values_for_redaction,
                            ),
                            stage="codex_turn_start_failed",
                        ),
                    )
                    raise DeliveryOutcomeUnknownError(
                        sanitize_diagnostic_text(
                            f"Codex turn/start failed after write-ahead commitment: {exc}",
                            secret_values=rt.secret_values_for_redaction,
                        ),
                        stage="codex_turn_start_failed",
                    ) from exc

                await callbacks.on_input_receipt(
                    RuntimeInputReceipt(
                        session_id,
                        rt.runtime_instance_id,
                        submission.input_id,
                        InputEvidence.ACCEPTED,
                    )
                )
                return RuntimeSubmitAck(
                    runtime_instance_id=rt.runtime_instance_id,
                    accepted_mid_turn=False,
                    dispatch_started_at_ms=dispatch_started_ms,
                    delivery_guarantee=self.capabilities.delivery_guarantee,
                    immediate_outcome=None,
                )
            except BaseException:
                if freshly_spawned and not rt.in_flight:
                    await self._close_runtime_locked(
                        session_id,
                        reason="pre_dispatch_aborted",
                        callbacks=callbacks,
                    )
                raise
            finally:
                rt.reserved_count = max(0, rt.reserved_count - 1)

    async def _reader_loop(self, rt: _CodexSessionRuntime) -> None:
        try:
            while not rt.closed:
                raw_line = await rt.handle.read_line()
                if raw_line is None:
                    stderr_tail = await rt.handle.read_stderr_tail()
                    redacted = sanitize_diagnostic_text(
                        f"codex app-server exited unexpectedly. stderr={stderr_tail}",
                        secret_values=rt.secret_values_for_redaction,
                    )
                    self._fail_all_pending_rpcs(
                        rt,
                        DeliveryOutcomeUnknownError(
                            redacted, stage="post_dispatch_connection_lost"
                        ),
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
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue

                rt.last_activity_monotonic = time.monotonic()

                # 1. Server -> Client Reverse Request (method + non-null id)
                if "method" in msg and "id" in msg and msg["id"] is not None:
                    self._dispatch_server_request(rt, msg)
                    continue

                # 2. Server -> Client Notification
                if "method" in msg and "id" not in msg:
                    await self._dispatch_notification(rt, msg)
                    continue

                # 3. Outbound RPC Response
                if "id" in msg and msg["id"] is not None:
                    rid = msg["id"]
                    if type(rid) is int:
                        key = ("int", str(rid))
                    elif isinstance(rid, str):
                        key = ("str", rid)
                    else:
                        continue
                    fut = rt.pending_rpcs.pop(key, None)
                    if fut is None or fut.done():
                        continue
                    err_obj = msg.get("error")
                    if err_obj is not None:
                        code = (
                            int(err_obj["code"])
                            if isinstance(err_obj, dict)
                            and isinstance(err_obj.get("code"), int)
                            else None
                        )
                        err_text = (
                            str(err_obj.get("message") or err_obj)
                            if isinstance(err_obj, dict)
                            else str(err_obj)
                        )
                        fut.set_exception(
                            _CodexRpcError(
                                code,
                                sanitize_diagnostic_text(
                                    err_text,
                                    secret_values=rt.secret_values_for_redaction,
                                ),
                            )
                        )
                    else:
                        res = msg.get("result")
                        if key == rt.turn_start_rpc:
                            # Bind before the reader can consume the next buffered frame.
                            # A fast completion must never be undone by the submitter.
                            rt.turn_start_rpc = None
                            turn = res.get("turn") if isinstance(res, dict) else None
                            tid = turn.get("id") if isinstance(turn, dict) else None
                            if not isinstance(tid, str) or not tid:
                                fut.set_exception(
                                    _CodexRpcError(None, "missing turn/start identity")
                                )
                                continue
                            rt.active_turn_id = tid
                            rt.item_cache.clear()
                        fut.set_result(res if isinstance(res, dict) else {})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception(
                "CodexAppServerDriver reader loop crashed for session_id=%s",
                rt.session_id,
            )
            self._fail_all_pending_rpcs(
                rt,
                DeliveryOutcomeUnknownError(
                    sanitize_diagnostic_text(
                        f"Codex reader loop error: {exc}",
                        secret_values=rt.secret_values_for_redaction,
                    ),
                    stage="reader_loop_error",
                ),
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
                                    f"Codex reader loop error: {exc}",
                                    secret_values=rt.secret_values_for_redaction,
                                ),
                                stage="reader_loop_error",
                            )
                            if rt.in_flight
                            else None
                        ),
                    )

    def _fail_all_pending_rpcs(self, rt: _CodexSessionRuntime, exc: Exception) -> None:
        for _k, fut in list(rt.pending_rpcs.items()):
            if not fut.done():
                fut.set_exception(exc)
        rt.pending_rpcs.clear()

    async def _dispatch_notification(
        self, rt: _CodexSessionRuntime, msg: Mapping[str, Any]
    ) -> None:
        method = str(msg.get("method") or "")
        params = msg.get("params") if isinstance(msg.get("params"), Mapping) else {}

        if (
            not rt.external_session_id
            or params.get("threadId") != rt.external_session_id
        ):
            return
        if method in {"item/started", "item/completed", "item/agentMessage/delta"}:
            if not rt.active_turn_id or params.get("turnId") != rt.active_turn_id:
                return

        if method == "item/started":
            item = params.get("item")
            if isinstance(item, Mapping):
                iid = str(item.get("id") or "").strip()
                if iid:
                    rt.item_cache[iid] = dict(item)
            return

        if method == "item/agentMessage/delta":
            delta = str(params.get("delta") or "")
            if delta:
                rt.turn_assistant_chunks.append(delta)
                await rt.callbacks.on_stream_event(
                    session_id=rt.session_id,
                    runtime_instance_id=rt.runtime_instance_id,
                    event=AgentStreamEvent(
                        kind=AgentDriverEventKind.TEXT_DELTA,
                        external_session_id=rt.external_session_id or None,
                        text=delta,
                    ),
                )
            return

        if method == "item/completed":
            item = params.get("item")
            if not isinstance(item, Mapping):
                return
            itype = str(item.get("type") or "")
            iid = str(item.get("id") or "").strip()
            if iid:
                rt.item_cache[iid] = dict(item)
            if itype == "userMessage":
                cid = item.get("clientId")
                if isinstance(cid, str) and cid in rt.in_flight:
                    rt.in_flight[cid] = True
                    await rt.callbacks.on_input_receipt(
                        RuntimeInputReceipt(
                            rt.session_id,
                            rt.runtime_instance_id,
                            cid,
                            InputEvidence.CODEX_USER_MESSAGE,
                        )
                    )
            elif itype == "agentMessage":
                txt = str(item.get("text") or "")
                if txt and not rt.turn_assistant_chunks:
                    rt.turn_assistant_chunks.append(txt)
            return

        if method == "serverRequest/resolved":
            raw_rid = params.get("requestId")
            if type(raw_rid) is int or (isinstance(raw_rid, str) and raw_rid):
                key = NativeRequestKey.from_rpc_id(
                    session_id=rt.session_id,
                    runtime_instance_id=rt.runtime_instance_id,
                    rpc_id=raw_rid,
                )
                pend = rt.pending_server_reqs.get(key)
                if pend is not None:
                    pend.resolved_by_server = True
                    rt.blocking_req_keys.discard(key)
                    if pend.handle is not None:
                        asyncio.create_task(
                            pend.handle.withdraw(
                                reason=InteractionEndReason.NATIVE_RESOLVED,
                                detail="codex_server_request_resolved",
                            )
                        )
            return

        if method == "turn/completed":
            await self._settle_turn_completed(rt, params)
            return

    async def _settle_turn_completed(
        self, rt: _CodexSessionRuntime, params: Mapping[str, Any]
    ) -> None:
        """Settle confirmed vs unconfirmed inputs in strict separate batches, evicting immediately."""
        turn = params.get("turn") if isinstance(params.get("turn"), Mapping) else {}
        turn_id = turn.get("id")
        if not rt.active_turn_id or turn_id != rt.active_turn_id:
            return
        status = str(turn.get("status") or "unknown").strip().lower()
        final_txt = "".join(rt.turn_assistant_chunks)
        rt.turn_assistant_chunks.clear()
        rt.active_turn_id = None

        if not rt.in_flight:
            return

        # A turn outcome only classifies inputs whose consumption was independently observed.
        confirmed = [iid for iid in rt.in_flight if rt.in_flight[iid]]
        unconfirmed = [iid for iid in rt.in_flight if not rt.in_flight[iid]]

        base_ack: dict[str, Any] = {
            "external_session_id": rt.external_session_id,
            "turn_id": turn_id,
            "turn_status": status,
        }

        # Batch 1: confirmed inputs
        if confirmed:
            if status == "completed":
                err1: DomainError | None = None
                await rt.callbacks.on_stream_event(
                    session_id=rt.session_id,
                    runtime_instance_id=rt.runtime_instance_id,
                    event=AgentStreamEvent(
                        kind=AgentDriverEventKind.TURN_COMPLETED,
                        external_session_id=rt.external_session_id,
                        text=final_txt,
                    ),
                )
            elif status == "interrupted":
                err1 = DomainError(
                    DomainErrorCode.TURN_CANCELLED,
                    "Codex turn ended with status='interrupted'.",
                )
            else:
                err_detail = str(turn.get("error") or status)
                err1 = DeliveryOutcomeUnknownError(
                    sanitize_diagnostic_text(
                        f"Codex turn finished with status='{status}': {err_detail}",
                        secret_values=rt.secret_values_for_redaction,
                    ),
                    stage="codex_turn_failed",
                )
            persisted1 = await rt.callbacks.on_execution_outcome(
                RuntimeExecutionOutcome(
                    session_id=rt.session_id,
                    runtime_instance_id=rt.runtime_instance_id,
                    settled_input_ids=tuple(confirmed),
                    delivery_guarantee=self.capabilities.delivery_guarantee,
                    external_session_id=rt.external_session_id,
                    ack_payload=base_ack,
                    assistant_text=final_txt if err1 is None else "",
                    error=err1,
                    fatal_runtime_closed=False,
                )
            )
            for iid in persisted1:
                rt.in_flight.pop(iid, None)

        # Batch 2: unconfirmed inputs (MUST NOT be marked delivered or TURN_CANCELLED!)
        if unconfirmed:
            err2 = DeliveryOutcomeUnknownError(
                f"Codex turn ended ({status}) without item/completed(userMessage) confirmation for submitted inputs.",
                stage="codex_input_unconfirmed",
            )
            persisted2 = await rt.callbacks.on_execution_outcome(
                RuntimeExecutionOutcome(
                    session_id=rt.session_id,
                    runtime_instance_id=rt.runtime_instance_id,
                    settled_input_ids=tuple(unconfirmed),
                    delivery_guarantee=self.capabilities.delivery_guarantee,
                    external_session_id=rt.external_session_id,
                    ack_payload={**base_ack, "unconfirmed_input": True},
                    assistant_text="",
                    error=err2,
                    fatal_runtime_closed=False,
                )
            )
            for iid in persisted2:
                rt.in_flight.pop(iid, None)

        rt.last_activity_monotonic = time.monotonic()

    def _dispatch_server_request(
        self, rt: _CodexSessionRuntime, msg: Mapping[str, Any]
    ) -> None:
        raw_id = msg["id"]
        if type(raw_id) is not int and not (isinstance(raw_id, str) and raw_id):
            return
        method = str(msg.get("method") or "")
        params = msg.get("params") if isinstance(msg.get("params"), Mapping) else {}

        supported_methods = {
            "item/commandExecution/requestApproval",
            "item/fileChange/requestApproval",
            "item/permissions/requestApproval",
            "item/tool/requestUserInput",
            "mcpServer/elicitation/request",
        }
        if method not in supported_methods or rt.active_turn_id is None:
            asyncio.create_task(
                self._write_rpc_error(
                    rt,
                    raw_rpc_id=raw_id,
                    code=-32601,
                    message=f"Codex ServerRequest '{method}' is not supported in current phase.",
                )
            )
            return

        tid = str(params.get("threadId") or "")
        if tid != rt.external_session_id or params.get("turnId") != rt.active_turn_id:
            asyncio.create_task(
                self._write_rpc_error(
                    rt,
                    raw_rpc_id=raw_id,
                    code=-32602,
                    message="Codex ServerRequest threadId or turnId mismatch.",
                )
            )
            return

        key = NativeRequestKey.from_rpc_id(
            session_id=rt.session_id,
            runtime_instance_id=rt.runtime_instance_id,
            rpc_id=raw_id,
        )
        if key in rt.pending_server_reqs:
            return
        is_blocking = (
            bool(params.get("isBlocking", True))
            if method == "item/tool/requestUserInput"
            else True
        )
        if method == "item/tool/requestUserInput":
            rt.active_interaction_kinds = rt.active_interaction_kinds | {
                InteractionKind.USER_INPUT
            }
        pend = _PendingCodexServerRequest(
            key=key,
            raw_rpc_id=raw_id,
            method=method,
            is_blocking=is_blocking,
        )
        rt.pending_server_reqs[key] = pend
        if is_blocking:
            rt.blocking_req_keys.add(key)
        pend.task = asyncio.create_task(
            self._handle_codex_server_request(rt, pend, dict(params))
        )

    async def _write_rpc_error(
        self,
        rt: _CodexSessionRuntime,
        *,
        raw_rpc_id: int | str,
        code: int,
        message: str,
    ) -> None:
        if rt.closed or not rt.handle.is_running or rt.handle.is_write_corrupted:
            return
        frame = {
            "error": {"code": code, "message": message},
            "id": raw_rpc_id,
            "jsonrpc": "2.0",
        }
        try:
            async with rt.handle.acquire_write_slot(timeout=5.0) as writer:
                await writer.write_line(canonical_json_str(frame), timeout=5.0)
        except Exception:
            pass

    @staticmethod
    def _build_cleanup_result(method: str) -> dict[str, Any]:
        if method in {
            "item/commandExecution/requestApproval",
            "item/fileChange/requestApproval",
        }:
            return {"decision": "cancel"}
        if method == "item/permissions/requestApproval":
            return {"permissions": {}, "scope": "turn"}
        if method == "item/tool/requestUserInput":
            return {"answers": {}}
        return {"action": "cancel"}

    async def _handle_codex_server_request(
        self,
        rt: _CodexSessionRuntime,
        pend: _PendingCodexServerRequest,
        params: dict[str, Any],
    ) -> None:
        try:
            built = self._translate_codex_server_request(rt, pend, params)
            if built is None:
                # Fail closed safely according to protocol
                if not pend.resolved_by_server and not rt.closed:
                    await self._write_codex_result_best_effort(
                        rt, pend.raw_rpc_id, self._build_cleanup_result(pend.method)
                    )
                return

            native_interaction, response_builder = built
            if pend.resolved_by_server or rt.closed:
                return

            try:
                ihandle = await rt.callbacks.interactions.open(native_interaction)
            except Exception:
                if not pend.resolved_by_server and not rt.closed:
                    await self._write_codex_result_best_effort(
                        rt, pend.raw_rpc_id, self._build_cleanup_result(pend.method)
                    )
                return

            pend.handle = ihandle
            if pend.resolved_by_server:
                await ihandle.withdraw(
                    reason=InteractionEndReason.NATIVE_RESOLVED,
                    detail="resolved_before_open_completed",
                )
                return

            wait_res = await ihandle.wait_response()
            if pend.resolved_by_server or rt.closed:
                return
            if isinstance(wait_res, InteractionEnd) and wait_res.reason in {
                InteractionEndReason.NATIVE_RESOLVED,
                InteractionEndReason.NATIVE_CANCELLED,
                InteractionEndReason.RUNTIME_CLOSED,
            }:
                return

            try:
                async with rt.handle.acquire_write_slot(timeout=15.0) as writer:
                    if pend.resolved_by_server or rt.closed:
                        return
                    permit = await ihandle.begin_write()
                    if isinstance(permit, WriteGranted):
                        result_obj = response_builder(permit.response)
                        frame = {
                            "id": pend.raw_rpc_id,
                            "jsonrpc": "2.0",
                            "result": result_obj,
                        }
                        await write_interaction_frame(
                            writer,
                            ihandle,
                            frame=frame,
                            purpose=WritePurpose.HUMAN_RESPONSE,
                        )
                    elif isinstance(permit, WriteDenied) and permit.cleanup_permitted:
                        if pend.resolved_by_server or rt.closed:
                            await ihandle.finish_write(
                                purpose=WritePurpose.PROTOCOL_CLEANUP,
                                result=WriteResult.NOT_WRITTEN,
                                detail="resolved_before_cleanup",
                            )
                            return
                        cleanup_frame = {
                            "id": pend.raw_rpc_id,
                            "jsonrpc": "2.0",
                            "result": self._build_cleanup_result(pend.method),
                        }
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
                "Codex ServerRequest handler failed for session_id=%s method=%s",
                rt.session_id,
                pend.method,
            )
        finally:
            rt.blocking_req_keys.discard(pend.key)
            if rt.pending_server_reqs.get(pend.key) is pend:
                rt.pending_server_reqs.pop(pend.key, None)

    async def _write_codex_result_best_effort(
        self,
        rt: _CodexSessionRuntime,
        raw_rpc_id: int | str,
        result_obj: dict[str, Any],
    ) -> None:
        if rt.closed or not rt.handle.is_running or rt.handle.is_write_corrupted:
            return
        frame = {"id": raw_rpc_id, "jsonrpc": "2.0", "result": result_obj}
        try:
            async with rt.handle.acquire_write_slot(timeout=5.0) as writer:
                await writer.write_line(canonical_json_str(frame), timeout=5.0)
        except Exception:
            pass

    def _translate_codex_server_request(
        self,
        rt: _CodexSessionRuntime,
        pend: _PendingCodexServerRequest,
        params: Mapping[str, Any],
    ) -> tuple[NativeInteraction, Any] | None:
        method = pend.method
        secrets = rt.secret_values_for_redaction
        turn_id = params["turnId"]
        item_id = str(params.get("itemId") or "") or None
        approval_id = str(params.get("approvalId") or "") or None
        blocking_scope = (
            BlockingScope(BlockingScopeKind.BLOCKED_RUNTIME)
            if pend.is_blocking
            else BlockingScope(BlockingScopeKind.NONBLOCKING)
        )

        # 1. Command Execution Approval
        if method == "item/commandExecution/requestApproval":
            cmd_text = str(params.get("command") or "")
            cwd_text = str(params.get("cwd") or "").strip()
            reason_text = str(params.get("reason") or "").strip()
            cached = rt.item_cache.get(item_id or "", {})
            if not cmd_text and isinstance(cached.get("command"), str):
                cmd_text = str(cached["command"])
            targets = (
                [cmd_text] if cmd_text.strip() else [canonical_json_str(dict(params))]
            )
            for field_name in ("additionalPermissions", "networkApprovalContext"):
                if params.get(field_name) is not None:
                    targets.append(
                        f"{field_name}={canonical_json_str(params[field_name])}"
                    )
            target = PermissionTarget.project("\n".join(targets), secret_values=secrets)
            visible_cwd = redact_secrets(cwd_text, secret_values=secrets)
            can_allow = (
                bool(cmd_text.strip()) and target.complete and visible_cwd == cwd_text
            )
            human_only = bool(
                params.get("requiredHumanApproval")
                or params.get("kind") == "humanCommand"
            )

            raw_decisions = params.get("availableDecisions")
            options: list[PermissionOption] = []
            wire_decision_map: dict[str, Any] = {}
            if isinstance(raw_decisions, list) and raw_decisions:
                for idx, dec_item in enumerate(raw_decisions, start=1):
                    okey = f"d_{idx}"
                    if dec_item == "accept":
                        if not can_allow:
                            continue
                        wire_decision_map[okey] = "accept"
                        options.append(
                            PermissionOption(
                                option_key=okey,
                                label="允许本次命令",
                                decision=PermissionDecision.ALLOW,
                                scope=PermissionScope.ONCE,
                                turn_effect=PermissionTurnEffect.CONTINUE_ALLOWED,
                                human_only=human_only,
                            )
                        )
                    elif dec_item == "acceptForSession":
                        if not can_allow or human_only:
                            continue
                        wire_decision_map[okey] = "acceptForSession"
                        options.append(
                            PermissionOption(
                                option_key=okey,
                                label="本会话内允许",
                                decision=PermissionDecision.ALLOW,
                                scope=PermissionScope.SESSION,
                                turn_effect=PermissionTurnEffect.CONTINUE_ALLOWED,
                            )
                        )
                    elif dec_item == "decline":
                        wire_decision_map[okey] = "decline"
                        options.append(
                            PermissionOption(
                                option_key=okey,
                                label="拒绝本次",
                                decision=PermissionDecision.DENY,
                                scope=PermissionScope.ONCE,
                                turn_effect=PermissionTurnEffect.CONTINUE_ALLOWED,
                            )
                        )
                    elif dec_item == "cancel":
                        wire_decision_map[okey] = "cancel"
                        options.append(
                            PermissionOption(
                                option_key=okey,
                                label="拒绝并中止本轮",
                                decision=PermissionDecision.CANCEL,
                                scope=PermissionScope.ONCE,
                                turn_effect=PermissionTurnEffect.ABORT_TURN,
                            )
                        )
                    elif isinstance(dec_item, Mapping):
                        if "acceptWithExecpolicyAmendment" in dec_item:
                            if not can_allow or human_only:
                                continue
                            amend_obj = dec_item["acceptWithExecpolicyAmendment"]
                            raw_rule = canonical_json_str(amend_obj)
                            rule_detail = redact_secrets(
                                raw_rule, secret_values=secrets
                            )
                            if rule_detail != raw_rule or len(rule_detail) > 4096:
                                continue
                            wire_decision_map[okey] = dict(dec_item)
                            options.append(
                                PermissionOption(
                                    option_key=okey,
                                    label="允许并添加永久命令规则",
                                    decision=PermissionDecision.ALLOW,
                                    scope=PermissionScope.PERSISTENT_RULE,
                                    turn_effect=PermissionTurnEffect.CONTINUE_ALLOWED,
                                    detail=rule_detail,
                                )
                            )
                        elif "applyNetworkPolicyAmendment" in dec_item:
                            net_wrap = dec_item["applyNetworkPolicyAmendment"]
                            net_amend = (
                                net_wrap.get("network_policy_amendment")
                                if isinstance(net_wrap, Mapping)
                                else None
                            )
                            if not isinstance(net_amend, Mapping):
                                continue
                            net_action = (
                                str(net_amend.get("action") or "").strip().lower()
                            )
                            net_host = redact_secrets(
                                str(net_amend.get("host") or "").strip(),
                                secret_values=secrets,
                            )
                            if (
                                not net_host
                                or len(net_host) > 2048
                                or net_host != str(net_amend.get("host") or "").strip()
                            ):
                                continue
                            if net_action == "allow":
                                if not can_allow or human_only:
                                    continue
                                dec_enum = PermissionDecision.ALLOW
                                lbl = f"添加永久网络允许规则 ({net_host})"
                            elif net_action == "deny":
                                dec_enum = PermissionDecision.DENY
                                lbl = f"添加永久网络拒绝规则 ({net_host})"
                            else:
                                continue
                            wire_decision_map[okey] = dict(dec_item)
                            options.append(
                                PermissionOption(
                                    option_key=okey,
                                    label=lbl[:256],
                                    decision=dec_enum,
                                    scope=PermissionScope.PERSISTENT_RULE,
                                    turn_effect=PermissionTurnEffect.CONTINUE_ALLOWED,
                                    detail=f"action={net_action}, host={net_host}",
                                )
                            )
            else:
                # Missing/null/empty availableDecisions MUST NOT fabricate allow/decline!
                can_allow = False
                wire_decision_map["cancel"] = "cancel"
                options.append(
                    PermissionOption(
                        option_key="cancel",
                        label="中止本次未列明选项的命令审批",
                        decision=PermissionDecision.CANCEL,
                        scope=PermissionScope.ONCE,
                        turn_effect=PermissionTurnEffect.ABORT_TURN,
                    )
                )

            if not options:
                return None

            details = [f"cwd={visible_cwd}"] if visible_cwd else []
            ni = NativeInteraction(
                key=pend.key,
                kind=InteractionKind.PERMISSION,
                native_method=method,
                external_session_id=rt.external_session_id or None,
                native_turn_id=turn_id,
                native_item_id=item_id,
                blocking_scope=blocking_scope,
                permission=PermissionRequest(
                    action="commandExecution",
                    target=target.text,
                    summary=redact_secrets(
                        f"执行命令: {cmd_text or '(未知命令)'}", secret_values=secrets
                    )[:MAX_INTERACTION_SUMMARY_CHARS],
                    reason=redact_secrets(reason_text, secret_values=secrets)[
                        :MAX_INTERACTION_SUMMARY_CHARS
                    ],
                    tool_name="commandExecution",
                    tool_call_id=item_id,
                    approval_id=approval_id,
                    human_only=human_only,
                    can_allow=can_allow,
                    truncated=target.truncated,
                    options=tuple(options),
                    target_details=tuple(details),
                ),
            )
            return ni, lambda resp: {"decision": wire_decision_map[resp.option_key]}

        # 2. File Change Approval
        if method == "item/fileChange/requestApproval":
            grant_root = str(params.get("grantRoot") or "").strip()
            reason_text = str(params.get("reason") or "").strip()
            cached = rt.item_cache.get(item_id or "", {})
            changes = cached.get("changes")
            files = changes if isinstance(changes, list) else []
            well_formed = all(
                isinstance(ch, Mapping)
                and isinstance(ch.get("path"), str)
                and ch["path"].strip()
                for ch in files
            )
            has_evidence = well_formed and bool(files or grant_root)
            change_lines = []
            if well_formed:
                for ch in files:
                    change_lines.append(f"{ch.get('kind', 'modify')}: {ch['path']}")
                    if ch.get("diff"):
                        change_lines.append(str(ch["diff"]))
            if grant_root:
                change_lines.append(f"grantRoot: {grant_root}")
            target = PermissionTarget.project(
                "\n".join(change_lines) if change_lines else "(未提供文件范围详情)",
                secret_values=secrets,
            )
            can_allow = has_evidence and target.complete
            opts: list[PermissionOption] = []
            if can_allow:
                opts.append(
                    PermissionOption(
                        option_key="accept",
                        label="允许本次文件变更",
                        decision=PermissionDecision.ALLOW,
                        scope=PermissionScope.ONCE,
                        turn_effect=PermissionTurnEffect.CONTINUE_ALLOWED,
                    )
                )
                opts.append(
                    PermissionOption(
                        option_key="acceptForSession",
                        label="本会话内允许",
                        decision=PermissionDecision.ALLOW,
                        scope=PermissionScope.SESSION,
                        turn_effect=PermissionTurnEffect.CONTINUE_ALLOWED,
                    )
                )
            opts.append(
                PermissionOption(
                    option_key="decline",
                    label="拒绝本次",
                    decision=PermissionDecision.DENY,
                    scope=PermissionScope.ONCE,
                    turn_effect=PermissionTurnEffect.CONTINUE_ALLOWED,
                )
            )
            opts.append(
                PermissionOption(
                    option_key="cancel",
                    label="拒绝并中止本轮",
                    decision=PermissionDecision.CANCEL,
                    scope=PermissionScope.ONCE,
                    turn_effect=PermissionTurnEffect.ABORT_TURN,
                )
            )
            ni = NativeInteraction(
                key=pend.key,
                kind=InteractionKind.PERMISSION,
                native_method=method,
                external_session_id=rt.external_session_id or None,
                native_turn_id=turn_id,
                native_item_id=item_id,
                blocking_scope=blocking_scope,
                permission=PermissionRequest(
                    action="fileChange",
                    target=target.text,
                    summary=redact_secrets(
                        f"文件变更审批 ({len(files)} 项)", secret_values=secrets
                    )[:MAX_INTERACTION_SUMMARY_CHARS],
                    reason=redact_secrets(reason_text, secret_values=secrets)[
                        :MAX_INTERACTION_SUMMARY_CHARS
                    ],
                    tool_name="fileChange",
                    tool_call_id=item_id,
                    can_allow=can_allow,
                    truncated=target.truncated,
                    options=tuple(opts),
                ),
            )
            return ni, lambda resp: {"decision": resp.option_key}

        # 3. Permission Subset Approval (`item/permissions/requestApproval`)
        if method == "item/permissions/requestApproval":
            req_perms = params.get("permissions")
            if not isinstance(req_perms, Mapping):
                return None
            reason_text = str(params.get("reason") or "").strip()
            grant_items: list[PermissionGrantItem] = []
            grant_specs: dict[str, tuple[str, Any]] = {}

            target = PermissionTarget.project(
                canonical_json_str(dict(req_perms)), secret_values=secrets
            )
            can_allow = target.complete
            fs_obj = req_perms.get("fileSystem")
            if isinstance(fs_obj, Mapping):
                for mode_k, cat_lbl in (
                    ("read", "文件系统读取"),
                    ("write", "文件系统写入"),
                ):
                    paths = fs_obj.get(mode_k)
                    if isinstance(paths, list):
                        for p_idx, p_val in enumerate(paths, start=1):
                            if (
                                not can_allow
                                or not isinstance(p_val, str)
                                or not p_val
                                or len(p_val) > 2048
                            ):
                                continue
                            gk = f"fs_{mode_k}_{p_idx}"
                            grant_specs[gk] = (f"fs_{mode_k}", p_val)
                            grant_items.append(
                                PermissionGrantItem(
                                    grant_key=gk,
                                    label=f"{cat_lbl}: {p_val}"[:256],
                                    category=f"fileSystem.{mode_k}",
                                    detail=p_val[:2048],
                                )
                            )
            net_obj = req_perms.get("network")
            if (
                can_allow
                and isinstance(net_obj, Mapping)
                and net_obj.get("enabled") is True
            ):
                gk = "network_enabled"
                grant_specs[gk] = ("network", True)
                grant_items.append(
                    PermissionGrantItem(
                        grant_key=gk,
                        label="启用网络访问",
                        category="network",
                        detail=canonical_json_str(dict(net_obj))[:2048],
                    )
                )

            scope_choices = (
                PermissionScopeChoice(scope_key="turn", label="仅本轮 (turn)"),
                PermissionScopeChoice(scope_key="session", label="本会话 (session)"),
            )
            ni = NativeInteraction(
                key=pend.key,
                kind=InteractionKind.PERMISSION,
                native_method=method,
                external_session_id=rt.external_session_id or None,
                native_turn_id=turn_id,
                native_item_id=item_id,
                blocking_scope=blocking_scope,
                permission=PermissionRequest(
                    action="requestPermissions",
                    target=target.text,
                    truncated=target.truncated,
                    summary=f"权限子集申请（{len(grant_items)} 项可选，空选表示拒绝）",
                    reason=redact_secrets(reason_text, secret_values=secrets)[
                        :MAX_INTERACTION_SUMMARY_CHARS
                    ],
                    tool_name="requestPermissions",
                    tool_call_id=item_id,
                    can_allow=can_allow,
                    grant_items=tuple(grant_items),
                    scope_choices=scope_choices,
                    allow_empty_grants=True,
                ),
            )

            def _build_subset_reply(resp: PermissionResponse) -> dict[str, Any]:
                assert resp.grant_keys is not None and resp.scope_key is not None
                fs_read: list[str] = []
                fs_write: list[str] = []
                net_granted = False
                for gk in resp.grant_keys:
                    spec = grant_specs.get(gk)
                    if spec is None:
                        continue
                    kind_tag, val = spec
                    if kind_tag == "fs_read":
                        fs_read.append(str(val))
                    elif kind_tag == "fs_write":
                        fs_write.append(str(val))
                    elif kind_tag == "network":
                        net_granted = True
                out_perms: dict[str, Any] = {}
                if fs_read or fs_write:
                    fs_res: dict[str, Any] = {}
                    if fs_read:
                        fs_res["read"] = fs_read
                    if fs_write:
                        fs_res["write"] = fs_write
                    out_perms["fileSystem"] = fs_res
                if net_granted:
                    out_perms["network"] = {"enabled": True}
                return {"permissions": out_perms, "scope": resp.scope_key}

            return ni, _build_subset_reply

        # 4. Structured User Input (`item/tool/requestUserInput`)
        if method == "item/tool/requestUserInput":
            raw_qs = params.get("questions")
            if not isinstance(raw_qs, list) or not raw_qs:
                return None
            questions: list[UserInputQuestion] = []
            q_opt_labels: dict[str, dict[str, str]] = {}
            for q_raw in raw_qs:
                if not isinstance(q_raw, Mapping):
                    return None
                if q_raw.get("isSecret") is True:
                    # Secret questions are rejected rather than degraded to plain text.
                    return None
                qid = str(q_raw.get("id") or "").strip()
                q_title = str(
                    q_raw.get("question") or q_raw.get("header") or ""
                ).strip()
                if not qid or not q_title:
                    return None
                q_desc = str(q_raw.get("header") or "").strip()
                is_other = bool(q_raw.get("isOther", False))
                raw_opts = q_raw.get("options")
                choices: list[UserInputChoice] = []
                lbl_map: dict[str, str] = {}
                if isinstance(raw_opts, list):
                    for o_idx, o_raw in enumerate(raw_opts, start=1):
                        if not isinstance(o_raw, Mapping):
                            continue
                        lbl = str(o_raw.get("label") or "").strip()
                        if not lbl:
                            continue
                        okey = f"o{o_idx}"
                        lbl_map[okey] = lbl
                        choices.append(
                            UserInputChoice(
                                option_key=okey,
                                label=redact_secrets(lbl, secret_values=secrets)[:512],
                                description=redact_secrets(
                                    str(o_raw.get("description") or "").strip(),
                                    secret_values=secrets,
                                )[:1024],
                            )
                        )
                q_opt_labels[qid] = lbl_map
                itype = (
                    UserInputType.SINGLE_SELECT if choices else UserInputType.FREE_TEXT
                )
                questions.append(
                    UserInputQuestion(
                        question_key=qid,
                        title=redact_secrets(q_title, secret_values=secrets)[:2048],
                        description=redact_secrets(q_desc, secret_values=secrets)[
                            :4096
                        ],
                        input_type=itype,
                        options=tuple(choices),
                        required=True,
                        allow_other=is_other,
                        is_secret=False,
                    )
                )

            ni = NativeInteraction(
                key=pend.key,
                kind=InteractionKind.USER_INPUT,
                native_method=method,
                external_session_id=rt.external_session_id or None,
                native_turn_id=turn_id,
                native_item_id=item_id,
                blocking_scope=blocking_scope,
                user_input=UserInputRequest(
                    title="Codex 请求用户输入",
                    summary=f"共 {len(questions)} 道问题",
                    tool_name="request_user_input",
                    tool_call_id=item_id,
                    questions=tuple(questions),
                    supports_decline=False,
                    supports_cancel=True,
                    allow_empty_submit=False,
                ),
            )

            def _build_user_input_reply(resp: InputResponse) -> dict[str, Any]:
                if resp.action is not UserInputAction.ACCEPT:
                    return {"answers": {}}
                out_answers: dict[str, dict[str, list[str]]] = {}
                for ans in resp.answers:
                    lbl_map = q_opt_labels.get(ans.question_key, {})
                    vals = [lbl_map[ok] for ok in ans.option_keys if ok in lbl_map]
                    if ans.text:
                        vals.append(ans.text)
                    out_answers[ans.question_key] = {"answers": vals}
                return {"answers": out_answers}

            return ni, _build_user_input_reply

        # 5. MCP Server Elicitation Request (`mcpServer/elicitation/request`)
        if method == "mcpServer/elicitation/request":
            meta = (
                params.get("_meta") if isinstance(params.get("_meta"), Mapping) else {}
            )
            approval_kind = str(meta.get("codex_approval_kind") or "")
            if approval_kind == "mcp_tool_call":
                server_name = str(
                    params.get("serverName") or meta.get("server_name") or ""
                ).strip()
                tool_name = str(
                    meta.get("tool_name") or meta.get("toolName") or ""
                ).strip()
                tool_args = meta.get("tool_params")
                target = PermissionTarget.project(
                    canonical_json_str(tool_args)
                    if isinstance(tool_args, Mapping)
                    else "(缺少工具参数)",
                    secret_values=secrets,
                )
                can_allow = (
                    bool(server_name and tool_name and isinstance(tool_args, Mapping))
                    and target.complete
                )
                opts = []
                if can_allow:
                    opts.append(
                        PermissionOption(
                            option_key="accept",
                            label="允许本次 MCP 工具调用",
                            decision=PermissionDecision.ALLOW,
                            scope=PermissionScope.ONCE,
                            turn_effect=PermissionTurnEffect.CONTINUE_ALLOWED,
                        )
                    )
                opts.append(
                    PermissionOption(
                        option_key="decline",
                        label="拒绝本次",
                        decision=PermissionDecision.DENY,
                        scope=PermissionScope.ONCE,
                        turn_effect=PermissionTurnEffect.CONTINUE_ALLOWED,
                    )
                )
                opts.append(
                    PermissionOption(
                        option_key="cancel",
                        label="取消本次调用",
                        decision=PermissionDecision.CANCEL,
                        scope=PermissionScope.ONCE,
                        # Codex MCP elicitation cancel allows the turn to continue.
                        turn_effect=PermissionTurnEffect.CONTINUE_ALLOWED,
                    )
                )
                ni = NativeInteraction(
                    key=pend.key,
                    kind=InteractionKind.PERMISSION,
                    native_method=f"{method}:mcp_tool_call",
                    external_session_id=rt.external_session_id or None,
                    native_turn_id=turn_id,
                    native_item_id=item_id,
                    blocking_scope=blocking_scope,
                    permission=PermissionRequest(
                        action=f"mcp:{server_name or 'server'}:{tool_name or 'tool'}",
                        target=target.text,
                        summary=redact_secrets(
                            str(
                                params.get("message")
                                or f"MCP 工具授权: {server_name}/{tool_name}"
                            ),
                            secret_values=secrets,
                        )[:MAX_INTERACTION_SUMMARY_CHARS],
                        tool_name=tool_name or None,
                        tool_call_id=item_id,
                        can_allow=can_allow,
                        truncated=target.truncated,
                        options=tuple(opts),
                        target_details=(
                            (f"server={server_name}",) if server_name else ()
                        ),
                    ),
                )
                return ni, lambda resp: {"action": resp.option_key}

            # Non-mcp_tool_call elicitation: support only lossless non-sensitive form
            parsed_form: _ParsedElicitationForm | None = parse_acp_elicitation_form(
                params=params, secret_values=secrets
            )
            if parsed_form is None:
                return None
            ni = NativeInteraction(
                key=pend.key,
                kind=InteractionKind.USER_INPUT,
                native_method=method,
                external_session_id=rt.external_session_id or None,
                native_turn_id=turn_id,
                native_item_id=item_id,
                blocking_scope=blocking_scope,
                user_input=parsed_form.request,
            )

            def _build_elicit_form_reply(resp: InputResponse) -> dict[str, Any]:
                if resp.action is UserInputAction.DECLINE:
                    return {"action": "decline"}
                if resp.action is UserInputAction.CANCEL:
                    return {"action": "cancel"}
                content_map: dict[str, Any] = {}
                for ans in resp.answers:
                    pt = parsed_form.prop_types.get(ans.question_key)
                    if pt == "single" and ans.option_keys:
                        content_map[ans.question_key] = ans.option_keys[0]
                    elif pt == "multi" and ans.option_keys:
                        content_map[ans.question_key] = list(ans.option_keys)
                    elif pt == "string" and ans.text is not None and ans.text != "":
                        content_map[ans.question_key] = ans.text
                return {"action": "accept", "content": content_map}

            return ni, _build_elicit_form_reply

        return None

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
        current = asyncio.current_task()

        # Best-effort turn/interrupt if a turn is active before terminating
        if (
            rt.active_turn_id
            and rt.external_session_id
            and rt.handle.is_running
            and not rt.handle.is_write_corrupted
        ):
            try:
                async with rt.handle.acquire_write_slot(timeout=3.0) as writer:
                    await writer.write_line(
                        canonical_json_str(
                            {
                                "id": rt.next_rpc_id(),
                                "jsonrpc": "2.0",
                                "method": "turn/interrupt",
                                "params": {
                                    "threadId": rt.external_session_id,
                                    "turnId": rt.active_turn_id,
                                },
                            }
                        ),
                        timeout=3.0,
                    )
            except Exception:
                pass

        pending_list = list(rt.pending_server_reqs.values())
        rt.pending_server_reqs.clear()
        rt.blocking_req_keys.clear()
        for pend in pending_list:
            pend.resolved_by_server = True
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
        self._fail_all_pending_rpcs(
            rt,
            DriverExecutionError(
                f"Codex runtime closed ({reason}).",
                stage="codex_closed",
                retryable=False,
            ),
        )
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
        if fail_in_flight_error is not None and rt.in_flight:
            remaining_ids = tuple(rt.in_flight.keys())
            outcome = RuntimeExecutionOutcome(
                session_id=rt.session_id,
                runtime_instance_id=rt.runtime_instance_id,
                settled_input_ids=remaining_ids,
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
                for iid in persisted:
                    rt.in_flight.pop(iid, None)
            except Exception:
                logger.exception(
                    "Failed to settle in-flight Codex inputs during close for session_id=%s",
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
                    or rt.in_flight
                    or rt.pending_server_reqs
                ):
                    continue
                if (now_mono - rt.last_activity_monotonic) >= idle_ttl_seconds:
                    await self._close_runtime_locked(
                        sid, reason="idle_ttl_expired", callbacks=callbacks
                    )
                    reaped += 1
        return reaped

    async def _run_ephemeral_rpc(
        self,
        *,
        agent: RegisteredAgent,
        method: str,
        params: Mapping[str, Any],
        stage: str,
    ) -> dict[str, Any]:
        if agent.launch_spec is None:
            raise DriverExecutionError(
                "CodexAppServerDriver requires launch_spec.",
                stage=stage,
                retryable=False,
            )
        transport = self._require_transport(agent)
        secret_env = self._resolve_secret_env(agent.launch_spec)
        secret_values = list(self._secrets.values())
        argv = self.build_model_probe_argv(agent.launch_spec)
        eph_dir: EphemeralWorkspaceDir | None = None
        handle: ManagedProcessHandle | None = None
        try:
            eph_dir = await transport.create_ephemeral_dir(
                agent=agent, prefix="mam_codex_inspect_"
            )
            handle = await transport.spawn_process(
                agent=agent,
                argv=argv,
                cwd=eph_dir.dir_path,
                env_overrides=dict(agent.launch_spec.env),
                secret_env=secret_env,
                ephemeral_dir=eph_dir,
            )
            async with handle.acquire_write_slot(timeout=10.0) as writer:
                await writer.write_line(
                    canonical_json_str(
                        {
                            "id": 1,
                            "jsonrpc": "2.0",
                            "method": "initialize",
                            "params": {
                                "capabilities": {"experimentalApi": False},
                                "clientInfo": {
                                    "name": "multi-agent-mcp",
                                    "version": "0.1.0",
                                },
                            },
                        }
                    ),
                    timeout=10.0,
                )
            await asyncio.wait_for(
                self._read_probe_rpc_response(
                    handle, expected_id=1, secret_values=secret_values, stage=stage
                ),
                timeout=15.0,
            )
            async with handle.acquire_write_slot(timeout=10.0) as writer:
                await writer.write_line(
                    canonical_json_str(
                        {"jsonrpc": "2.0", "method": "initialized", "params": {}}
                    ),
                    timeout=10.0,
                )
                await writer.write_line(
                    canonical_json_str(
                        {
                            "id": 2,
                            "jsonrpc": "2.0",
                            "method": method,
                            "params": dict(params),
                        }
                    ),
                    timeout=10.0,
                )
            return await asyncio.wait_for(
                self._read_probe_rpc_response(
                    handle, expected_id=2, secret_values=secret_values, stage=stage
                ),
                timeout=20.0,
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

    async def list_conversations(
        self,
        *,
        agent: RegisteredAgent,
        workspace_root: str | None = None,
    ) -> tuple[AgentConversationSummary, ...]:
        params: dict[str, Any] = {"limit": 50}
        if workspace_root:
            params["cwd"] = workspace_root
        raw_data = []
        cursors = set()
        while True:
            res = await self._run_ephemeral_rpc(
                agent=agent,
                method="thread/list",
                params=params,
                stage="codex_thread_list",
            )
            if not isinstance(res.get("data"), list):
                raise DriverExecutionError(
                    "Invalid Codex thread list.",
                    stage="codex_thread_list",
                    retryable=False,
                )
            raw_data.extend(res["data"])
            cursor = res.get("nextCursor")
            if cursor is None:
                break
            if not isinstance(cursor, str) or not cursor or cursor in cursors:
                raise DriverExecutionError(
                    "Invalid Codex thread cursor.",
                    stage="codex_thread_list",
                    retryable=False,
                )
            cursors.add(cursor)
            params = {**params, "cursor": cursor}
        summaries: list[AgentConversationSummary] = []
        for item in raw_data:
            if not isinstance(item, Mapping):
                continue
            tid = str(item.get("id") or "").strip()
            if not tid:
                continue
            title = str(item.get("preview") or item.get("title") or tid).strip() or tid
            upd = item.get("updatedAt") or item.get("createdAt") or 0
            upd_ms = (
                int(upd) * 1000
                if isinstance(upd, int) and upd < 10_000_000_000
                else int(upd or 0)
            )
            cwd_val = item.get("cwd")
            summaries.append(
                AgentConversationSummary(
                    external_session_id=tid,
                    title=title[:128],
                    updated_at_ms=upd_ms or now_ms(),
                    workspace=NativeWorkspaceResolution.from_paths(agent, [cwd_val]),
                )
            )
        return tuple(summaries)

    async def resolve_conversation_workspace(
        self, *, agent: RegisteredAgent, external_session_id: str
    ) -> AgentConversationSummary:
        result = await self._run_ephemeral_rpc(
            agent=agent,
            method="thread/read",
            params={"includeTurns": False, "threadId": external_session_id},
            stage="codex_workspace",
        )
        thread = result.get("thread")
        if not isinstance(thread, Mapping) or not isinstance(thread.get("id"), str):
            raise DriverExecutionError(
                "Invalid native thread metadata.",
                stage="codex_workspace",
                retryable=False,
            )
        row = AgentConversationSummary(
            external_session_id=thread["id"],
            title=str(thread.get("title") or thread.get("preview") or thread["id"])[
                :128
            ],
            updated_at_ms=int(thread.get("updatedAt") or 0) * 1000,
            workspace=NativeWorkspaceResolution.from_paths(agent, [thread.get("cwd")]),
        )
        found = AgentConversationSummary.exact(agent, external_session_id, [row])
        if found.workspace.root:
            return found
        # Consult the unfiltered directory only when the exact read did not supply a cwd.
        listed = await self.list_conversations(agent=agent)
        matches = [
            r
            for r in listed
            if canonical_native_id(
                agent.native_conversation_namespace(), r.external_session_id
            )
            == canonical_native_id(
                agent.native_conversation_namespace(), external_session_id
            )
        ]
        return (
            AgentConversationSummary.exact(agent, external_session_id, matches)
            if matches
            else found
        )

    async def read_private_history(
        self,
        *,
        agent: RegisteredAgent,
        external_session_id: str,
        workspace_root: str | None = None,
        limit: int = 100,
    ) -> tuple[AgentPrivateHistoryMessage, ...]:
        _ = workspace_root
        res = await self._run_ephemeral_rpc(
            agent=agent,
            method="thread/read",
            params={"includeTurns": True, "threadId": external_session_id},
            stage="codex_thread_read",
        )
        thread_obj = res.get("thread")
        turns = thread_obj.get("turns") if isinstance(thread_obj, Mapping) else None
        if not isinstance(turns, list):
            return ()
        messages: list[AgentPrivateHistoryMessage] = []
        for turn in turns:
            if not isinstance(turn, Mapping):
                continue
            items = turn.get("items")
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, Mapping):
                    continue
                itype = str(item.get("type") or "")
                iid = str(item.get("id") or f"item_{len(messages)}")
                if itype == "userMessage":
                    content = item.get("content")
                    texts: list[str] = []
                    if isinstance(content, list):
                        for c in content:
                            if isinstance(c, Mapping) and c.get("text"):
                                texts.append(str(c["text"]))
                    elif isinstance(content, str):
                        texts.append(content)
                    if texts:
                        messages.append(
                            AgentPrivateHistoryMessage(
                                message_id=iid,
                                role="user",
                                blocks=(
                                    AgentPrivateHistoryBlock(
                                        kind="text", content="\n".join(texts)
                                    ),
                                ),
                            )
                        )
                elif itype == "agentMessage":
                    txt = str(item.get("text") or "")
                    if txt:
                        messages.append(
                            AgentPrivateHistoryMessage(
                                message_id=iid,
                                role="assistant",
                                blocks=(
                                    AgentPrivateHistoryBlock(kind="text", content=txt),
                                ),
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
                    f"Codex runtime closed while inputs were in flight (reason={reason}).",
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
