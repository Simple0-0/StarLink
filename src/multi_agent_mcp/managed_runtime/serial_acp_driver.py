"""Serial ACP sessions with one in-flight prompt, native permission requests and warm reuse."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Generic, TypeVar

from multi_agent_mcp.domain.canonical import canonical_sha256
from multi_agent_mcp.domain.diagnostics import sanitize_diagnostic_text
from multi_agent_mcp.domain.errors import (
    DeliveryOutcomeUnknownError,
    DomainError,
    DomainErrorCode,
    DriverExecutionError,
)
from multi_agent_mcp.domain.model.agent import (
    AgentDriverKind,
    McpCallbackMode,
    ProcessLaunchSpec,
    RegisteredAgent,
    TransportKind,
)
from multi_agent_mcp.domain.model.delivery import (
    ActiveRuntimeSnapshot,
    AgentDriverEventKind,
    AgentStreamEvent,
    DeliveryGuarantee,
    DriverCapabilities,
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
)
from multi_agent_mcp.managed_runtime.connected_input import (
    require_native_idle,
)

logger = logging.getLogger(__name__)

_SERIAL_CAPABILITIES = DriverCapabilities(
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
class _SerialAcpSession:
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


_Config = TypeVar("_Config")


class SerialAcpDriver(ABC, Generic[_Config]):
    """Own the one-writer ACP lifecycle. The host owns launch, discovery and native configuration."""

    driver_kind: AgentDriverKind
    driver_label: str
    capabilities = _SERIAL_CAPABILITIES

    @staticmethod
    @abstractmethod
    def build_cli_argv(
        *, launch_spec: ProcessLaunchSpec, cwd: str
    ) -> tuple[str, ...]: ...

    @abstractmethod
    async def _apply_session_configuration(
        self,
        *,
        conn: AcpStdioConnection,
        session_resp: Mapping[str, Any],
        config: _Config,
        model: str | None,
        force_reapply: bool,
    ) -> None: ...

    def _session_identity(
        self, response: Mapping[str, Any], *, bound: str | None, cwd: str
    ) -> str:
        sid = str(response.get("sessionId") or "").strip()
        if bound and sid and sid != bound:
            raise DriverExecutionError(
                f"{self.driver_label} ACP session/load returned mismatched sessionId '{sid}' (expected '{bound}').",
                stage=f"{self.driver_kind.value}_session_load_mismatch",
                retryable=False,
            )
        if not sid and not bound:
            raise DriverExecutionError(
                f"{self.driver_label} ACP session/new returned an empty sessionId.",
                stage=f"{self.driver_kind.value}_session_new",
                retryable=False,
            )
        return bound or sid

    async def _require_available(
        self,
        transport: ExecutionTransportPort,
        agent: RegisteredAgent,
        cwd: str,
        sid: str,
    ) -> None:
        await require_native_idle(transport, agent, cwd, sid)

    def _session_params(
        self, cwd: str, servers: list[dict[str, Any]]
    ) -> dict[str, Any]:
        return {"cwd": cwd, "mcpServers": servers}

    def __init__(
        self,
        *,
        transports: dict[TransportKind, ExecutionTransportPort],
        secret_references: Mapping[str, str] | None = None,
    ) -> None:
        self._transports = dict(transports)
        self._secrets = dict(secret_references or {})
        self._runtimes: dict[int, _SerialAcpSession] = {}
        self._session_locks: dict[int, asyncio.Lock] = {}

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
            supports_mid_turn_now=False,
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

    async def _submit_serial(
        self,
        submission: RuntimeInputSubmission,
        *,
        callbacks: RuntimeEventCallbacks,
        rt_cfg: _Config,
    ) -> RuntimeSubmitAck:
        if submission.agent.launch_spec is None:
            raise DriverExecutionError(
                f"{self.driver_label} requires launch_spec.",
                stage="driver_config",
                retryable=False,
            )
        cwd = submission.session.workspace_root
        if cwd is None:
            raise DriverExecutionError(
                f"{self.driver_label} requires AgentSession.workspace_root.",
                stage="driver_config",
                retryable=False,
            )
        if submission.session.additional_workspaces:
            raise DriverExecutionError(
                f"{self.driver_label} ACP driver does not support additional_workspaces.",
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
                        f"{self.driver_label} ACP runtime is currently executing a prompt or awaiting permission.",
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
                    await self._require_available(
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
                            agent=submission.agent,
                            prefix=f"mam_{self.driver_kind.value}_",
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
                        driver_label=self.driver_label,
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
                            stage=f"{self.driver_kind.value}_initialize",
                        )
                    except AcpJsonRpcError as exc:
                        raise DriverExecutionError(
                            f"{self.driver_label} ACP initialize failed: {exc.message}",
                            stage=f"{self.driver_kind.value}_initialize",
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
                                f"{self.driver_label} ACP server does not advertise loadSession capability for bound external_session_id.",
                                stage=f"{self.driver_kind.value}_session_load",
                                retryable=False,
                            )
                        try:
                            session_resp = await conn.send_rpc(
                                method="session/load",
                                params={
                                    **self._session_params(cwd, mcp_servers),
                                    "sessionId": submission.session.external_session_id,
                                },
                                stage=f"{self.driver_kind.value}_session_load",
                            )
                        except AcpJsonRpcError as exc:
                            raise DriverExecutionError(
                                f"{self.driver_label} ACP session/load failed: {exc.message}",
                                stage=f"{self.driver_kind.value}_session_load",
                                retryable=True,
                            ) from exc
                        was_cold_load = True
                    else:
                        try:
                            session_resp = await conn.send_rpc(
                                method="session/new",
                                params=self._session_params(cwd, mcp_servers),
                                stage=f"{self.driver_kind.value}_session_new",
                            )
                        except AcpJsonRpcError as exc:
                            raise DriverExecutionError(
                                f"{self.driver_label} ACP session/new failed: {exc.message}",
                                stage=f"{self.driver_kind.value}_session_new",
                                retryable=True,
                            ) from exc
                    acp_sid = self._session_identity(
                        session_resp,
                        bound=submission.session.external_session_id,
                        cwd=cwd,
                    )
                    if not was_cold_load:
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
                except BaseException:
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

                rt = _SerialAcpSession(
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
        rt: _SerialAcpSession,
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
                stage=f"{self.driver_kind.value}_session_prompt",
                timeout=None,
                post_dispatch=True,
            )
        except asyncio.CancelledError:
            raise
        except AcpJsonRpcError as exc:
            err = DeliveryOutcomeUnknownError(
                f"{self.driver_label} ACP session/prompt failed: {exc.message}",
                stage=f"{self.driver_kind.value}_prompt_error",
            )
            async with self._get_session_lock(rt.session_id):
                if self._runtimes.get(rt.session_id) is rt and not rt.closed:
                    await self._close_runtime_locked(
                        rt.session_id,
                        reason=f"{self.driver_kind.value}_prompt_error",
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
                    f"Unexpected {self.driver_label} ACP prompt failure: {exc}",
                    secret_values=rt.secret_values_for_redaction,
                ),
                stage=f"{self.driver_kind.value}_prompt_error",
            )
            async with self._get_session_lock(rt.session_id):
                if self._runtimes.get(rt.session_id) is rt and not rt.closed:
                    await self._close_runtime_locked(
                        rt.session_id,
                        reason=f"{self.driver_kind.value}_prompt_error",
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
                    f"{self.driver_label} ACP turn finished with stopReason='cancelled'.",
                ),
                fatal_runtime_closed=False,
            )
        else:
            err = DeliveryOutcomeUnknownError(
                f"{self.driver_label} ACP turn finished with error/unknown stopReason={raw_stop!r}.",
                stage=f"{self.driver_kind.value}_prompt_error",
            )
            async with self._get_session_lock(rt.session_id):
                if self._runtimes.get(rt.session_id) is rt and not rt.closed:
                    await self._close_runtime_locked(
                        rt.session_id,
                        reason=f"{self.driver_kind.value}_prompt_error",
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
                    "Failed to settle in-flight ACP input during close for session_id=%s",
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
                    f"{self.driver_label} ACP runtime closed while prompt was in flight (reason={reason}).",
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
