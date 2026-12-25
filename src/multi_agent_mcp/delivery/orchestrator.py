"""Continuous Outbox DeliveryOrchestrator: 3-way delivery (chat_messages/group_invitation/approval_result), atomic max_live_sessions reservation + outside-lock LRU idle eviction, fingerprint/config_version rotation, Write-Ahead dispatch_phase, and Persist-First settlement."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from multi_agent_mcp.application.common.caller import mint_bearer_token
from multi_agent_mcp.application.common.security_policy import ServerSecurityPolicy
from multi_agent_mcp.application.messaging.projector import (
    VisibleMessageProjector,
    VisibleMessageView,
)
from multi_agent_mcp.application.registry.handlers import BindExternalSessionHandler
from multi_agent_mcp.application.runtime_interaction import (
    RuntimeInteractionContext,
    RuntimeInteractionService,
)
from multi_agent_mcp.delivery.envelope_builder import DeliveryEnvelopeBuilder
from multi_agent_mcp.domain.canonical import canonical_json_str, now_ms, sha256_text
from multi_agent_mcp.domain.diagnostics import sanitize_diagnostic_error
from multi_agent_mcp.domain.errors import (
    ConflictError,
    DeliveryOutcomeUnknownError,
    DomainError,
    DomainErrorCode,
    DriverExecutionError,
    PermissionDeniedError,
    RuntimeDispatchYieldedError,
)
from multi_agent_mcp.domain.model.agent import (
    AgentSession,
    AgentSessionStatus,
    AgentStatus,
    AgentWakeupMode,
    McpCallbackMode,
    RegisteredAgent,
    SshProcessTransport,
)
from multi_agent_mcp.domain.model.approval import ApprovalStatus
from multi_agent_mcp.domain.model.chat import (
    Chat,
    ChatMember,
    ChatStatus,
    GroupChat,
    MemberDeliveryState,
    MemberStatus,
)
from multi_agent_mcp.domain.model.common import DeliveryTiming
from multi_agent_mcp.domain.model.delivery import (
    ActiveRuntimeSnapshot,
    AgentStreamEvent,
    DeliveryGuarantee,
    DeliveryKind,
    DeliveryStatus,
    DeliveryTask,
    DispatchPhase,
    McpHttpEndpointSpec,
    RuntimeExecutionOutcome,
    RuntimeInputSubmission,
    RuntimeLeaseState,
)
from multi_agent_mcp.domain.model.invitation import InvitationStatus
from multi_agent_mcp.domain.model.ticket import (
    AccessTicket,
    TicketOrigin,
    TicketStatus,
)
from multi_agent_mcp.domain.policy.history_visibility_policy import (
    HistoryVisibilityPolicy,
)
from multi_agent_mcp.domain.ports.driver import (
    AgentDriverPort,
    AgentDriverRegistry,
    RuntimeInteractionPort,
)
from multi_agent_mcp.domain.ports.repositories import TransactionManager, UnitOfWork

logger = logging.getLogger("multi_agent_mcp.delivery")

_SINGLE_MESSAGE_HARD_MAX_CHARS = 262_144
_TERMINAL_NOTIFY_APPROVAL_STATUSES = frozenset(
    {ApprovalStatus.APPROVED, ApprovalStatus.REJECTED, ApprovalStatus.EXPIRED}
)


@dataclass
class _ManagedRuntimeTicket:
    runtime_instance_id: str
    ticket_id: str
    bearer_token: str
    session_id: int
    agent_id: int
    created_at_ms: int
    expires_at_ms: int
    hard_expires_at_ms: int
    ticket_version: int


@dataclass(frozen=True)
class _RuntimeLaunchContext:
    """Immutable launch-time snapshot used for `on_session_bound` validation."""

    session_id: int
    agent_id: int
    expected_agent_env_fingerprint: str
    expected_workspace_root: str | None
    owner_worker_id: str


class _OrchestratorCallbacks:
    """Implements RuntimeEventCallbacks delegating back into DeliveryOrchestrator."""

    def __init__(self, orchestrator: DeliveryOrchestrator) -> None:
        self._orch = orchestrator

    @property
    def interactions(self) -> RuntimeInteractionPort:
        return self._orch._interactions

    async def before_external_dispatch(
        self,
        *,
        session_id: int,
        runtime_instance_id: str | None,
        delivery_id: str,
        input_id: str,
    ) -> int:
        return await self._orch._on_before_external_dispatch(
            session_id=session_id,
            runtime_instance_id=runtime_instance_id,
            delivery_id=delivery_id,
            input_id=input_id,
        )

    async def on_session_bound(
        self,
        *,
        session_id: int,
        runtime_instance_id: str | None,
        delivery_id: str,
        external_session_id: str,
    ) -> None:
        await self._orch._on_session_bound(
            session_id=session_id,
            runtime_instance_id=runtime_instance_id,
            delivery_id=delivery_id,
            external_session_id=external_session_id,
        )

    async def on_stream_event(
        self,
        *,
        session_id: int,
        runtime_instance_id: str | None,
        event: AgentStreamEvent,
    ) -> None:
        _ = session_id, runtime_instance_id, event

    async def on_execution_outcome(
        self,
        outcome: RuntimeExecutionOutcome,
    ) -> frozenset[str]:
        return await self._orch._on_execution_outcome(outcome)

    async def on_runtime_closed(
        self,
        *,
        session_id: int,
        runtime_instance_id: str,
        reason: str,
    ) -> None:
        await self._orch._on_runtime_closed(
            session_id=session_id,
            runtime_instance_id=runtime_instance_id,
            reason=reason,
        )


class DeliveryOrchestrator:
    """Coordinates durable Outbox claiming, continuous single-executor runtimes, capacity reservations, and Persist-First settlement."""

    def __init__(
        self,
        *,
        tx: TransactionManager,
        drivers: AgentDriverRegistry,
        bind_session: BindExternalSessionHandler,
        visibility: HistoryVisibilityPolicy,
        policy: ServerSecurityPolicy,
        mcp_url: str,
        mcp_server_name: str = "multi_agent_mcp",
        mcp_path: str = "/mcp/",
        resolve_mcp_only_port: Callable[[], int | None] | None = None,
        secret_references: Mapping[str, str] | None = None,
        worker_id: str | None = None,
        poll_interval_seconds: float = 0.25,
        retry_base_delay_ms: int = 200,
        runtime_interactions: RuntimeInteractionService | None = None,
    ) -> None:
        self._tx = tx
        self._drivers = drivers
        self._bind_session = bind_session
        self._visibility = visibility
        self._policy = policy
        self._mcp_url = mcp_url
        self._mcp_server_name = mcp_server_name
        self._mcp_path = mcp_path
        self._resolve_mcp_only_port = resolve_mcp_only_port
        self._secret_references: Mapping[str, str] = secret_references or {}
        self.worker_id = worker_id or f"worker_{uuid.uuid4().hex[:12]}"
        self._poll_interval = poll_interval_seconds
        self._retry_base_delay_ms = retry_base_delay_ms
        self._interactions = runtime_interactions or RuntimeInteractionService(
            tx=tx,
            policy=policy,
            local_console_enabled=True,
        )
        self._interactions.bind_notifiers(on_orchestrator_wakeup=self.notify_new_work)

        self._callbacks = _OrchestratorCallbacks(self)
        self._wakeup_event: asyncio.Event | None = None
        self._settlement_event: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._runner_task: asyncio.Task[None] | None = None
        self._monitor_task: asyncio.Task[None] | None = None
        self._inflight: set[asyncio.Task[Any]] = set()
        self._closed = False

        # Authoritative in-memory runtime metadata (plaintext Bearer NEVER persisted to SQLite!)
        self._runtime_tickets: dict[str, _ManagedRuntimeTicket] = {}
        self._launch_contexts: dict[str, _RuntimeLaunchContext] = {}
        self._http_launch_contexts: dict[str, _RuntimeLaunchContext] = {}
        self._pending_prompt_hashes: dict[str, tuple[str | None, bool]] = {}
        self._draining_runtimes: set[str] = set()
        self._session_dispatch_locks: dict[int, asyncio.Lock] = {}
        self._delivery_signal_listener: Callable[[int | None], None] | None = None

    def _get_session_dispatch_lock(self, session_id: int) -> asyncio.Lock:
        lock = self._session_dispatch_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._session_dispatch_locks[session_id] = lock
        return lock

    def bind_mcp_only_port_resolver(self, resolver: Callable[[], int | None]) -> None:
        self._resolve_mcp_only_port = resolver

    def bind_delivery_signal_listener(
        self, listener: Callable[[int | None], None]
    ) -> None:
        self._delivery_signal_listener = listener

    def _emit_delivery_signal(self, chat_id: int | None) -> None:
        if self._delivery_signal_listener is not None:
            try:
                self._delivery_signal_listener(chat_id)
            except Exception:
                pass

    def _signal_settlement(self) -> None:
        if self._settlement_event is not None:
            self._settlement_event.set()

    def notify_new_work(self) -> None:
        """Thread-safe signal from AnyIO worker threads when a new Outbox task commits."""
        if self._closed or self._loop is None or self._wakeup_event is None:
            return
        if not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._wakeup_event.set)

    def notify_session_closed(self, session_id: int) -> None:
        """Close runtime & revoke managed runtime tickets for a closed/deleted AgentSession."""
        if self._loop is not None and not self._loop.is_closed():

            def _schedule() -> None:
                t = asyncio.create_task(
                    self._drivers.close_session_runtime(
                        session_id=session_id,
                        reason="session_closed",
                        callbacks=self._callbacks,
                    )
                )
                self._inflight.add(t)
                t.add_done_callback(self._inflight.discard)

            self._loop.call_soon_threadsafe(_schedule)

    def notify_agent_disabled(self, agent_id: int) -> None:
        """Close all runtimes belonging to a disabled/deleted RegisteredAgent."""
        if self._loop is not None and not self._loop.is_closed():

            def _schedule() -> None:
                t = asyncio.create_task(
                    self._drivers.close_agent_runtimes(
                        agent_id=agent_id,
                        reason="agent_disabled",
                        callbacks=self._callbacks,
                    )
                )
                self._inflight.add(t)
                t.add_done_callback(self._inflight.discard)

            self._loop.call_soon_threadsafe(_schedule)

    async def start(self) -> None:
        if self._runner_task is not None and not self._runner_task.done():
            return
        self._closed = False
        self._loop = asyncio.get_running_loop()
        self._wakeup_event = asyncio.Event()
        self._settlement_event = asyncio.Event()
        self._runner_task = asyncio.create_task(self._poll_loop())
        self._monitor_task = asyncio.create_task(self._monitor_loop())

    async def aclose(self) -> None:
        self._closed = True
        if self._wakeup_event is not None:
            self._wakeup_event.set()
        for bg in (self._runner_task, self._monitor_task):
            if bg is not None:
                bg.cancel()
                try:
                    await bg
                except asyncio.CancelledError:
                    pass
        self._runner_task = None
        self._monitor_task = None
        if self._inflight:
            await asyncio.gather(*list(self._inflight), return_exceptions=True)
        for rt_id in list(self._runtime_tickets.keys()):
            entry = self._runtime_tickets.get(rt_id)
            if entry is not None:
                await self._drivers.close_session_runtime(
                    session_id=entry.session_id,
                    reason="orchestrator_shutdown",
                    callbacks=self._callbacks,
                )

    async def _poll_loop(self) -> None:
        assert self._wakeup_event is not None
        while not self._closed:
            try:
                claimed = await self.run_dispatch_cycle(limit=20)
                for task in claimed:
                    coro_task = asyncio.create_task(self.execute_claimed_task(task))
                    self._inflight.add(coro_task)
                    coro_task.add_done_callback(self._inflight.discard)
            except Exception:
                logger.exception("DeliveryOrchestrator poll cycle failed")
            self._wakeup_event.clear()
            try:
                await asyncio.wait_for(
                    self._wakeup_event.wait(), timeout=self._poll_interval
                )
            except TimeoutError:
                continue

    async def _monitor_loop(self) -> None:
        interval = self._policy.runtime_monitor_interval_seconds
        while not self._closed:
            try:
                await asyncio.sleep(interval)
                await self.run_maintenance_tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("DeliveryOrchestrator monitor tick failed")

    async def run_maintenance_tick(self) -> None:
        """Deterministic maintenance sweep: lease heartbeats, active ticket renewal, per-input timeouts, idle reaper, orphan cleanup."""
        t_now = now_ms()
        lease_ms = max(200, self._policy.delivery_lease_ms)
        ttl_ms = self._policy.runtime_ticket_ttl_seconds * 1000
        margin_ms = self._policy.runtime_ticket_refresh_margin_seconds * 1000
        stop_buf_ms = self._policy.stop_accept_buffer_seconds * 1000
        exec_timeout_ms = self._policy.delivery_execution_timeout_seconds * 1000

        # 1. Inspect every active/idle local managed runtime
        for rt_id, rt_tk in list(self._runtime_tickets.items()):
            driver = self._find_driver_for_session(rt_tk.session_id)
            snap = (
                driver.get_active_runtime_state(session_id=rt_tk.session_id)
                if driver is not None
                else None
            )
            if snap is None or snap.runtime_instance_id != rt_id:
                continue

            is_busy = (
                bool(snap.in_flight_input_ids)
                or snap.is_starting
                or snap.has_pending_server_request
                or self._interactions.has_pending_for_runtime(rt_id)
            )
            desired_state = (
                RuntimeLeaseState.ACTIVE if is_busy else RuntimeLeaseState.IDLE
            )
            if rt_id in self._draining_runtimes and not is_busy:
                assert driver is not None
                await driver.close_session_runtime(
                    session_id=rt_tk.session_id,
                    reason="drain_rotation",
                    callbacks=self._callbacks,
                )
                continue

            with self._tx.write() as uow:
                renewed = uow.runtime_leases.update_state_and_renew(
                    session_id=rt_tk.session_id,
                    runtime_instance_id=rt_id,
                    owner_worker_id=self.worker_id,
                    state=desired_state,
                    lease_expires_at_ms=t_now + lease_ms,
                    now_ms=t_now,
                    update_last_activity=is_busy,
                )
            if not renewed:
                logger.warning(
                    "Lost session_runtime_lease for session_id=%s runtime_id=%s; closing local runtime",
                    rt_tk.session_id,
                    rt_id,
                )
                assert driver is not None
                await driver.close_session_runtime(
                    session_id=rt_tk.session_id,
                    reason="lease_lost",
                    callbacks=self._callbacks,
                )
                continue

            timed_out = False
            if snap.in_flight_input_ids:
                with self._tx.write() as uow:
                    for uid in snap.in_flight_input_ids:
                        dt = uow.delivery_tasks.get_by_input_uuid(uid)
                        if (
                            dt is None
                            or dt.status is not DeliveryStatus.CLAIMED
                            or dt.claimed_by_worker_id != self.worker_id
                        ):
                            continue
                        if (
                            dt.dispatch_phase is DispatchPhase.DISPATCHING
                            and dt.dispatch_started_at_ms is not None
                        ):
                            blocked_ms = (
                                self._interactions.compute_blocked_ms_for_input(
                                    runtime_instance_id=rt_id,
                                    input_id=uid,
                                    since_ms=dt.dispatch_started_at_ms,
                                    now_ms_val=t_now,
                                )
                            )
                            effective_elapsed = max(
                                0, (t_now - dt.dispatch_started_at_ms) - blocked_ms
                            )
                            if effective_elapsed >= exec_timeout_ms:
                                timed_out = True
                                break
                        uow.delivery_tasks.renew_lease(
                            delivery_id=dt.delivery_id,
                            worker_id=self.worker_id,
                            expected_version=dt.version,
                            new_lease_expires_at_ms=t_now + lease_ms,
                            now_ms=t_now,
                        )
            if timed_out:
                assert driver is not None
                await driver.close_session_runtime(
                    session_id=rt_tk.session_id,
                    reason="input_correlation_timeout",
                    callbacks=self._callbacks,
                )
                continue

            if t_now >= rt_tk.hard_expires_at_ms:
                assert driver is not None
                await driver.close_session_runtime(
                    session_id=rt_tk.session_id,
                    reason="runtime_ticket_max_lifetime_exceeded",
                    callbacks=self._callbacks,
                )
                continue
            if t_now >= (rt_tk.hard_expires_at_ms - stop_buf_ms):
                self._draining_runtimes.add(rt_id)
                if not is_busy:
                    assert driver is not None
                    await driver.close_session_runtime(
                        session_id=rt_tk.session_id,
                        reason="runtime_ticket_hard_expiry_rotation",
                        callbacks=self._callbacks,
                    )
                continue

            if is_busy and (rt_tk.expires_at_ms - t_now) <= margin_ms:
                new_exp = min(t_now + ttl_ms, rt_tk.hard_expires_at_ms)
                if new_exp > rt_tk.expires_at_ms:
                    with self._tx.write() as uow:
                        live_tk = uow.tickets.get_by_id(rt_tk.ticket_id)
                        live_sess = uow.sessions.get_by_id(rt_tk.session_id)
                        live_ag = (
                            uow.agents.get_by_id(live_sess.agent_id)
                            if live_sess is not None
                            else None
                        )
                        if (
                            live_tk is not None
                            and live_tk.status is TicketStatus.ACTIVE
                            and (
                                live_tk.expires_at_ms is None
                                or live_tk.expires_at_ms > t_now
                            )
                            and live_sess is not None
                            and live_sess.status is AgentSessionStatus.ACTIVE
                            and live_ag is not None
                            and live_ag.status is AgentStatus.ACTIVE
                        ):
                            ok = uow.tickets.extend_managed_runtime_ticket_expiry(
                                ticket_id=live_tk.ticket_id,
                                expected_version=live_tk.version,
                                new_expires_at_ms=new_exp,
                                now_ms=t_now,
                            )
                            if ok:
                                rt_tk.expires_at_ms = new_exp
                                rt_tk.ticket_version = live_tk.version + 1

        # 2. Idle runtime reaping across all drivers
        for driver in self._drivers.list_drivers():
            await driver.reap_idle_runtimes(
                idle_ttl_seconds=float(self._policy.runtime_idle_ttl_seconds),
                callbacks=self._callbacks,
            )

        # 3. Reap expired claimed tasks & revoke orphaned managed_runtime tickets
        self._reap_expired_claimed_tasks(t_now=t_now)
        with self._tx.write() as uow:
            uow.tickets.revoke_orphaned_managed_runtime_tickets(now_ms=t_now)

    def _find_driver_for_session(self, session_id: int) -> AgentDriverPort | None:
        for driver in self._drivers.list_drivers():
            if driver.get_active_runtime_state(session_id=session_id) is not None:
                return driver
        return None

    async def _try_evict_idle_runtimes_for_agents(
        self,
        agent_ids: set[int],
        *,
        exclude_session_ids: set[int] | None = None,
    ) -> int:
        """Outside-DB-lock LRU eviction of provably idle managed runtimes to free `max_live_sessions` capacity."""
        if not agent_ids:
            return 0
        excluded = exclude_session_ids or set()
        evicted_total = 0
        t_now = now_ms()
        lease_ms = max(200, self._policy.delivery_lease_ms)

        for agent_id in sorted(agent_ids):
            candidates: list[tuple[ActiveRuntimeSnapshot, AgentDriverPort]] = []
            for driver in self._drivers.list_drivers():
                for snap in driver.list_active_runtime_snapshots(agent_id=agent_id):
                    if (
                        snap.session_id in excluded
                        or snap.is_starting
                        or snap.in_flight_input_ids
                        or snap.has_pending_server_request
                        or self._interactions.has_pending_for_runtime(
                            snap.runtime_instance_id
                        )
                    ):
                        continue
                    candidates.append((snap, driver))
            if not candidates:
                continue
            candidates.sort(key=lambda pair: pair[0].last_activity_monotonic)

            victim: tuple[ActiveRuntimeSnapshot, AgentDriverPort] | None = None
            with self._tx.write() as uow:
                for snap, drv in candidates:
                    if (
                        uow.delivery_tasks.count_active_claimed_for_session(
                            session_id=snap.session_id, now_ms=t_now
                        )
                        > 0
                    ):
                        continue
                    marked = uow.runtime_leases.update_state_and_renew(
                        session_id=snap.session_id,
                        runtime_instance_id=snap.runtime_instance_id,
                        owner_worker_id=self.worker_id,
                        state=RuntimeLeaseState.CLOSING,
                        lease_expires_at_ms=t_now + lease_ms,
                        now_ms=t_now,
                        update_last_activity=False,
                    )
                    if marked:
                        victim = (snap, drv)
                        break

            if victim is not None:
                snap, drv = victim
                await drv.close_session_runtime(
                    session_id=snap.session_id,
                    reason="capacity_idle_lru_eviction",
                    callbacks=self._callbacks,
                )
                evicted_total += 1

        return evicted_total

    async def run_dispatch_cycle(self, *, limit: int = 20) -> list[DeliveryTask]:
        """Claim available tasks; if any agent hit `max_live_sessions`, evict one idle LRU runtime outside DB lock and retry claim."""
        claimed, eviction_agents = self._claim_available_tasks_with_evictions(
            limit=limit
        )
        if eviction_agents:
            evicted = await self._try_evict_idle_runtimes_for_agents(
                eviction_agents,
                exclude_session_ids={t.target_session_id for t in claimed},
            )
            if evicted > 0 and len(claimed) < limit:
                more, _ = self._claim_available_tasks_with_evictions(
                    limit=limit - len(claimed)
                )
                claimed.extend(more)
        return claimed

    async def drain_until_idle(
        self, *, max_cycles: int = 50, wait_timeout_seconds: float = 10.0
    ) -> int:
        """Deterministically claim, evict idle LRU if needed, dispatch, and wait for all async in-flight deliveries to settle."""
        if self._settlement_event is None:
            self._settlement_event = asyncio.Event()
        total_processed = 0
        deadline = time.monotonic() + wait_timeout_seconds
        for _ in range(max_cycles):
            claimed = await self.run_dispatch_cycle(limit=20)
            if claimed:
                await asyncio.gather(*(self.execute_claimed_task(t) for t in claimed))
                total_processed += len(claimed)
                continue

            has_local_inflight = any(
                (snap := d.get_active_runtime_state(session_id=rt_tk.session_id))
                is not None
                and bool(snap.in_flight_input_ids)
                for rt_tk in list(self._runtime_tickets.values())
                for d in self._drivers.list_drivers()
            )
            if not has_local_inflight:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self._settlement_event.clear()
            try:
                await asyncio.wait_for(
                    self._settlement_event.wait(), timeout=min(0.05, remaining)
                )
            except TimeoutError:
                continue
        return total_processed

    def _build_mcp_endpoint_spec(
        self, *, agent: RegisteredAgent, bearer_token: str
    ) -> McpHttpEndpointSpec:
        headers = {"Authorization": f"Bearer {bearer_token}"}
        cb = agent.mcp_callback
        if cb is None or cb.mode is McpCallbackMode.SERVICE_DEFAULT:
            return McpHttpEndpointSpec(
                server_name=self._mcp_server_name,
                url=self._mcp_url,
                headers=headers,
                mcp_path=self._mcp_path,
            )
        if cb.mode is McpCallbackMode.DIRECT_URL:
            assert cb.direct_url is not None
            return McpHttpEndpointSpec(
                server_name=self._mcp_server_name,
                url=cb.direct_url,
                headers=headers,
                mcp_path=self._mcp_path,
            )
        mcp_only_port = (
            self._resolve_mcp_only_port()
            if self._resolve_mcp_only_port is not None
            else None
        )
        if mcp_only_port is None:
            raise DriverExecutionError(
                "Dedicated MCP-only local tunnel listener port is not available for ssh_reverse_tunnel.",
                stage="ssh_reverse_tunnel",
                retryable=False,
            )
        return McpHttpEndpointSpec(
            server_name=self._mcp_server_name,
            tunnel_local_port=mcp_only_port,
            mcp_path=self._mcp_path,
            headers=headers,
        )

    def _compute_probe_fingerprint(
        self,
        *,
        driver: AgentDriverPort,
        agent: RegisteredAgent,
        session: AgentSession,
        mcp_spec: McpHttpEndpointSpec,
        runtime_instance_id: str,
    ) -> str:
        probe_sub = RuntimeInputSubmission(
            input_id="probe_fp",
            delivery_id="probe_dlv",
            chat_id=1,
            delivery_timing=DeliveryTiming.NEXT,
            agent=agent,
            session=session,
            prompt_envelope={},
            prompt_text="probe",
            delivery_kind=DeliveryKind.CHAT_MESSAGES,
            approval_request_id=None,
            mcp_endpoint=mcp_spec,
            runtime_instance_id=runtime_instance_id,
        )
        return driver.compute_runtime_fingerprint(submission=probe_sub)

    def _is_local_runtime_healthy_and_matching(
        self,
        uow: UnitOfWork,
        *,
        driver: AgentDriverPort,
        rt_snap: ActiveRuntimeSnapshot,
        agent: RegisteredAgent,
        session: AgentSession,
        t_now: int,
    ) -> bool:
        rt_id = rt_snap.runtime_instance_id
        if rt_id in self._draining_runtimes:
            return False
        rt_tk = self._runtime_tickets.get(rt_id)
        if rt_tk is None:
            return False
        stop_buf_ms = self._policy.stop_accept_buffer_seconds * 1000
        if t_now >= (rt_tk.hard_expires_at_ms - stop_buf_ms):
            self._draining_runtimes.add(rt_id)
            return False
        live_tk = uow.tickets.get_by_id(rt_tk.ticket_id)
        if (
            live_tk is None
            or live_tk.status is not TicketStatus.ACTIVE
            or (live_tk.expires_at_ms is not None and live_tk.expires_at_ms <= t_now)
        ):
            self._draining_runtimes.add(rt_id)
            return False
        try:
            mcp_spec = self._build_mcp_endpoint_spec(
                agent=agent, bearer_token=rt_tk.bearer_token
            )
            desired_fp = self._compute_probe_fingerprint(
                driver=driver,
                agent=agent,
                session=session,
                mcp_spec=mcp_spec,
                runtime_instance_id=rt_id,
            )
        except Exception:
            self._draining_runtimes.add(rt_id)
            return False
        if desired_fp != rt_snap.runtime_fingerprint:
            self._draining_runtimes.add(rt_id)
            return False
        return True

    def _reap_expired_claimed_tasks(self, *, t_now: int) -> int:
        """Recover expired claimed tasks strictly according to Write-Ahead `dispatch_phase`."""
        handled = 0
        with self._tx.write() as uow:
            expired = uow.delivery_tasks.list_expired_claimed_tasks(
                now_ms=t_now, limit=50
            )
            for task in expired:
                session = uow.sessions.get_by_id(task.target_session_id)
                agent = (
                    uow.agents.get_by_id(session.agent_id)
                    if session is not None
                    else None
                )
                is_http = (
                    agent is not None and agent.wakeup_mode is AgentWakeupMode.HTTP_PUSH
                )
                if task.dispatch_phase is DispatchPhase.NOT_STARTED:
                    if task.attempts < task.max_attempts:
                        diag = sanitize_diagnostic_error(
                            "Worker lease expired before external dispatch started; requeued safely.",
                            stage="worker_lease_expired_pre_dispatch",
                            code="lease_expired",
                            retryable=True,
                        )
                        uow.delivery_tasks.mark_retry_or_dead_letter(
                            delivery_id=task.delivery_id,
                            next_status=DeliveryStatus.RETRY_WAIT,
                            available_at_ms=t_now,
                            last_error=canonical_json_str(diag.to_dict()),
                            expected_version=task.version,
                            now_ms=t_now,
                        )
                    else:
                        diag = sanitize_diagnostic_error(
                            "Worker lease expired before external dispatch and max_attempts exhausted.",
                            stage="worker_lease_expired_pre_dispatch",
                            code="lease_expired",
                            retryable=False,
                        )
                        uow.delivery_tasks.mark_retry_or_dead_letter(
                            delivery_id=task.delivery_id,
                            next_status=DeliveryStatus.DEAD_LETTER,
                            available_at_ms=None,
                            last_error=canonical_json_str(diag.to_dict()),
                            expected_version=task.version,
                            now_ms=t_now,
                        )
                    handled += 1
                elif task.dispatch_phase is DispatchPhase.DISPATCHING:
                    if is_http and task.attempts < task.max_attempts:
                        diag = sanitize_diagnostic_error(
                            "HTTP push worker lease expired while awaiting ACK; safe to retry with same delivery_id.",
                            stage="http_push_lease_expired",
                            code="lease_expired",
                            retryable=True,
                        )
                        uow.delivery_tasks.mark_retry_or_dead_letter(
                            delivery_id=task.delivery_id,
                            next_status=DeliveryStatus.RETRY_WAIT,
                            available_at_ms=t_now,
                            last_error=canonical_json_str(diag.to_dict()),
                            expected_version=task.version,
                            now_ms=t_now,
                        )
                    else:
                        diag = sanitize_diagnostic_error(
                            "Worker lease expired after Write-Ahead dispatch commitment; external execution outcome is unknown.",
                            stage="worker_lease_expired_post_dispatch",
                            code=DomainErrorCode.DELIVERY_OUTCOME_UNKNOWN.value,
                            retryable=False,
                        )
                        uow.delivery_tasks.mark_retry_or_dead_letter(
                            delivery_id=task.delivery_id,
                            next_status=DeliveryStatus.DEAD_LETTER,
                            available_at_ms=None,
                            last_error=canonical_json_str(diag.to_dict()),
                            expected_version=task.version,
                            now_ms=t_now,
                        )
                    handled += 1
        return handled

    @staticmethod
    def _compute_prompt_delta(
        chat: Chat, d_state: MemberDeliveryState
    ) -> tuple[str | None, bool, str | None, bool]:
        if not isinstance(chat, GroupChat):
            return None, False, d_state.last_delivered_prompt_sha256, False
        cur_prompt = d_state.member_prompt
        cur_hash = sha256_text(cur_prompt) if cur_prompt else None
        if cur_prompt and cur_hash != d_state.last_delivered_prompt_sha256:
            return cur_prompt, False, cur_hash, True
        if not cur_prompt and d_state.last_delivered_prompt_sha256 is not None:
            return None, True, None, True
        return None, False, d_state.last_delivered_prompt_sha256, False

    def _slice_page_by_char_budget(
        self,
        *,
        chat: Chat,
        views: tuple[VisibleMessageView, ...],
        page_index: int,
        prompt_update: str | None,
        prompt_cleared: bool,
    ) -> int:
        if len(views) <= 1:
            return len(views)
        budget = self._policy.delivery_page_max_chars
        selected = 1
        for count in range(2, len(views) + 1):
            rendered = DeliveryEnvelopeBuilder.render_chat_messages_prompt(
                chat=chat,
                views=views[:count],
                page_index=page_index,
                total_pages=None,
                has_more_pages=True,
                member_prompt_update=prompt_update,
                member_prompt_cleared=prompt_cleared,
            )
            if len(rendered) <= budget:
                selected = count
            else:
                break
        return selected

    def _count_exact_pages_within_window(
        self,
        *,
        chat: Chat,
        views: tuple[VisibleMessageView, ...],
        first_page_count: int,
        page_index: int,
        prompt_update: str | None,
        prompt_cleared: bool,
    ) -> int:
        pages = page_index
        idx = first_page_count
        while idx < len(views):
            pages += 1
            step = self._slice_page_by_char_budget(
                chat=chat,
                views=views[idx:],
                page_index=pages,
                prompt_update=None,
                prompt_cleared=False,
            )
            idx += max(1, step)
        return pages

    def _reserve_cold_runtime_in_tx(
        self,
        uow: UnitOfWork,
        *,
        driver: AgentDriverPort,
        agent: RegisteredAgent,
        session: AgentSession,
        t_now: int,
    ) -> tuple[
        str | None, _ManagedRuntimeTicket | None, _RuntimeLaunchContext | None, bool
    ]:
        """Atomically reserve `STARTING` runtime lease + managed_runtime ticket inside claim TX.

        Returns `(runtime_id, ticket_entry, launch_ctx, capacity_full)`.
        When `capacity_full=True`, caller MUST skip claiming so `attempts` does not increment!
        """
        cap = agent.max_live_sessions
        if cap is not None:
            live_others = uow.runtime_leases.count_live_for_agent(
                agent_id=agent.agent_id,
                now_ms=t_now,
                exclude_session_id=session.session_id,
            )
            if live_others >= cap:
                return None, None, None, True

        new_rt_id = f"rt_{uuid.uuid4().hex[:20]}"
        ticket_id = f"tk_rt_{uuid.uuid4().hex[:20]}"
        bearer_token, secret_hash = mint_bearer_token(ticket_id)
        try:
            mcp_spec = self._build_mcp_endpoint_spec(
                agent=agent, bearer_token=bearer_token
            )
            desired_fp = self._compute_probe_fingerprint(
                driver=driver,
                agent=agent,
                session=session,
                mcp_spec=mcp_spec,
                runtime_instance_id=new_rt_id,
            )
        except Exception:
            # Let _dispatch_submission surface config/secret diagnostics cleanly on this single task.
            return None, None, None, False

        lease_ms = max(200, self._policy.delivery_lease_ms)
        ttl_ms = self._policy.runtime_ticket_ttl_seconds * 1000
        hard_ms = self._policy.runtime_ticket_max_lifetime_seconds * 1000
        expires_at = t_now + ttl_ms
        hard_expires_at = t_now + hard_ms

        lease, replaced_rt_id = uow.runtime_leases.acquire_or_takeover(
            session_id=session.session_id,
            runtime_instance_id=new_rt_id,
            owner_worker_id=self.worker_id,
            runtime_fingerprint=desired_fp,
            lease_expires_at_ms=t_now + lease_ms,
            now_ms=t_now,
        )
        if lease is None:
            # Another worker concurrently grabbed this session's lease; do not claim or increment attempts.
            return None, None, None, True

        if replaced_rt_id is not None:
            uow.tickets.revoke_for_runtime(
                runtime_instance_id=replaced_rt_id, now_ms=t_now
            )
            diag = sanitize_diagnostic_error(
                "Session runtime lease was taken over after previous worker expired.",
                stage="runtime_lease_takeover",
                code=DomainErrorCode.DELIVERY_OUTCOME_UNKNOWN.value,
                retryable=False,
            )
            uow.delivery_tasks.mark_runtime_dispatching_dead_letter(
                runtime_instance_id=replaced_rt_id,
                last_error=canonical_json_str(diag.to_dict()),
                now_ms=t_now,
            )

        ticket = AccessTicket(
            ticket_id=ticket_id,
            status=TicketStatus.ACTIVE,
            secret_sha256=secret_hash,
            session_id=session.session_id,
            ticket_origin=TicketOrigin.MANAGED_RUNTIME,
            issued_by_actor=self.worker_id,
            expires_at_ms=expires_at,
            issued_by_enrollment_id=None,
            issued_by_lease_id=None,
            issued_by_runtime_id=new_rt_id,
            version=0,
            created_at_ms=t_now,
            updated_at_ms=t_now,
        )
        uow.tickets.insert(ticket)

        rt_tk = _ManagedRuntimeTicket(
            runtime_instance_id=new_rt_id,
            ticket_id=ticket_id,
            bearer_token=bearer_token,
            session_id=session.session_id,
            agent_id=agent.agent_id,
            created_at_ms=t_now,
            expires_at_ms=expires_at,
            hard_expires_at_ms=hard_expires_at,
            ticket_version=0,
        )
        launch_ctx = _RuntimeLaunchContext(
            session_id=session.session_id,
            agent_id=agent.agent_id,
            expected_agent_env_fingerprint=agent.runtime_environment_fingerprint(),
            expected_workspace_root=session.workspace_root,
            owner_worker_id=self.worker_id,
        )
        return new_rt_id, rt_tk, launch_ctx, False

    def claim_available_tasks(self, *, limit: int = 20) -> list[DeliveryTask]:
        claimed, _ = self._claim_available_tasks_with_evictions(limit=limit)
        return claimed

    def _claim_available_tasks_with_evictions(
        self, *, limit: int = 20
    ) -> tuple[list[DeliveryTask], set[int]]:
        """Atomically claim & freeze 3-way tasks with transactional `max_live_sessions` capacity reservation."""
        t_now = now_ms()
        self._reap_expired_claimed_tasks(t_now=t_now)

        claimed_list: list[DeliveryTask] = []
        eviction_agents: set[int] = set()
        reserved_in_tx: list[tuple[_ManagedRuntimeTicket, _RuntimeLaunchContext]] = []

        with self._tx.write() as uow:
            candidates = uow.delivery_tasks.list_claimable_candidates(
                now_ms=t_now, limit=max(limit * 5, 100)
            )
            for cand in candidates:
                if len(claimed_list) >= limit:
                    break
                session = uow.sessions.get_by_id(cand.target_session_id)
                if session is None or session.status is not AgentSessionStatus.ACTIVE:
                    uow.delivery_tasks.mark_cancelled(
                        delivery_id=cand.delivery_id,
                        reason="session_inactive",
                        expected_version=cand.version,
                        now_ms=t_now,
                    )
                    continue
                agent = uow.agents.get_by_id(session.agent_id)
                if (
                    agent is None
                    or agent.status is not AgentStatus.ACTIVE
                    or agent.wakeup_mode is AgentWakeupMode.PULL_ONLY
                ):
                    uow.delivery_tasks.mark_cancelled(
                        delivery_id=cand.delivery_id,
                        reason="agent_not_push_enabled",
                        expected_version=cand.version,
                        now_ms=t_now,
                    )
                    continue

                chat: Chat | None = None
                if cand.delivery_kind is not DeliveryKind.APPROVAL_RESULT:
                    assert cand.chat_id is not None
                    chat = uow.chats.get_by_id(cand.chat_id)
                    if chat is None or chat.status is not ChatStatus.ACTIVE:
                        uow.delivery_tasks.mark_cancelled(
                            delivery_id=cand.delivery_id,
                            reason="chat_not_active",
                            expected_version=cand.version,
                            now_ms=t_now,
                        )
                        continue

                driver = self._drivers.get(agent.driver_kind)
                if driver is None:
                    uow.delivery_tasks.mark_cancelled(
                        delivery_id=cand.delivery_id,
                        reason=f"driver_unregistered:{agent.driver_kind.value}",
                        expected_version=cand.version,
                        now_ms=t_now,
                    )
                    continue
                if (
                    agent.wakeup_mode is AgentWakeupMode.SDK_DRIVER
                    and not driver.capabilities.supports_managed_execution
                ):
                    uow.delivery_tasks.mark_cancelled(
                        delivery_id=cand.delivery_id,
                        reason=f"managed_execution_not_available:{agent.driver_kind.value}",
                        expected_version=cand.version,
                        now_ms=t_now,
                    )
                    continue

                # Cross-worker session_runtime_lease ownership check
                if agent.wakeup_mode is AgentWakeupMode.SDK_DRIVER:
                    lease = uow.runtime_leases.get_by_session(session.session_id)
                    if lease is not None and lease.lease_expires_at_ms > t_now:
                        if lease.owner_worker_id != self.worker_id:
                            continue
                        if lease.state is RuntimeLeaseState.CLOSING:
                            continue

                rt_snap = (
                    driver.get_active_runtime_state(session_id=session.session_id)
                    if agent.wakeup_mode is AgentWakeupMode.SDK_DRIVER
                    else None
                )
                db_active_claimed = uow.delivery_tasks.count_active_claimed_for_session(
                    session_id=session.session_id, now_ms=t_now
                )

                allow_mid_turn_append = False
                warm_reuse_rt_id: str | None = None
                needs_cold_reservation = False

                if agent.wakeup_mode is AgentWakeupMode.HTTP_PUSH:
                    # HTTP Push fixed per-session serial concurrency = 1
                    if db_active_claimed >= 1:
                        continue
                else:
                    is_busy = db_active_claimed > 0 or (
                        rt_snap is not None
                        and (
                            bool(rt_snap.in_flight_input_ids)
                            or rt_snap.is_starting
                            or rt_snap.has_pending_server_request
                            or self._interactions.has_pending_for_runtime(
                                rt_snap.runtime_instance_id
                            )
                        )
                    )
                    rt_healthy = (
                        self._is_local_runtime_healthy_and_matching(
                            uow,
                            driver=driver,
                            rt_snap=rt_snap,
                            agent=agent,
                            session=session,
                            t_now=t_now,
                        )
                        if rt_snap is not None
                        else False
                    )
                    if is_busy:
                        if not (
                            driver.capabilities.supports_mid_turn_input
                            and rt_snap is not None
                            and rt_healthy
                            and rt_snap.supports_mid_turn_now
                            and cand.delivery_kind is DeliveryKind.CHAT_MESSAGES
                            and cand.delivery_timing is DeliveryTiming.NEXT
                        ):
                            continue
                        in_flight_cap = min(
                            driver.capabilities.max_in_flight_inputs,
                            self._policy.max_in_flight_inputs_per_session,
                        )
                        if db_active_claimed >= in_flight_cap:
                            continue
                        if uow.delivery_tasks.has_ready_later_task_for_session(
                            session_id=session.session_id,
                            exclude_delivery_id=cand.delivery_id,
                            now_ms=t_now,
                            before_or_at_created_ms=cand.created_at_ms,
                        ):
                            continue
                        allow_mid_turn_append = True
                        warm_reuse_rt_id = rt_snap.runtime_instance_id
                    elif rt_snap is not None and rt_healthy:
                        # Idle healthy warm runtime -> reuses existing slot (consumes 0 new slots!)
                        warm_reuse_rt_id = rt_snap.runtime_instance_id
                    else:
                        needs_cold_reservation = True

                # === Branch 1: CHAT_MESSAGES ===
                if cand.delivery_kind is DeliveryKind.CHAT_MESSAGES:
                    assert chat is not None
                    assert cand.target_member_id is not None
                    assert cand.joined_after_sequence is not None
                    assert cand.from_sequence is not None
                    assert cand.through_sequence is not None
                    member = uow.members.get_by_id(
                        chat_id=chat.chat_id, member_id=cand.target_member_id
                    )
                    d_state = uow.delivery_states.get_for_epoch(
                        member_id=cand.target_member_id,
                        joined_after_sequence=cand.joined_after_sequence,
                    )
                    if (
                        member is None
                        or member.status is not MemberStatus.ACTIVE
                        or member.joined_after_sequence != cand.joined_after_sequence
                        or d_state is None
                    ):
                        uow.delivery_tasks.mark_cancelled(
                            delivery_id=cand.delivery_id,
                            reason="participation_epoch_expired",
                            expected_version=cand.version,
                            now_ms=t_now,
                        )
                        continue

                    if uow.delivery_tasks.has_blocking_task_for_participation(
                        candidate=cand,
                        allow_mid_turn_append=allow_mid_turn_append,
                    ):
                        continue

                    effective_timing = cand.delivery_timing
                    batch_origin: int | None = cand.batch_origin_sequence
                    batch_end: int | None = cand.batch_end_sequence
                    frozen_end: int | None = cand.frozen_end_sequence
                    page_index: int | None = cand.frozen_page_index
                    total_pages: int | None = cand.frozen_total_pages
                    has_more_pages: bool = cand.frozen_has_more_pages
                    frozen_ids: tuple[int, ...] | None = cand.frozen_message_ids
                    continuation_task: DeliveryTask | None = None

                    if frozen_ids is None:
                        min_vis = self._visibility.min_visible_sequence(
                            chat=chat, member=member
                        )
                        if batch_end is None:
                            batch_end = cand.through_sequence
                            max_frozen = uow.delivery_tasks.max_frozen_end_sequence(
                                chat_id=chat.chat_id,
                                member_id=member.member_id,
                                joined_after_sequence=member.joined_after_sequence,
                            )
                            seen_floor = max(
                                member.read_through_sequence,
                                d_state.delivered_through_sequence,
                                max_frozen,
                            )
                            if batch_end <= seen_floor:
                                uow.delivery_tasks.mark_cancelled(
                                    delivery_id=cand.delivery_id,
                                    reason="already_delivered_or_read",
                                    expected_version=cand.version,
                                    now_ms=t_now,
                                )
                                continue
                            after_floor = seen_floor
                        else:
                            after_floor = max(
                                cand.from_sequence - 1,
                                d_state.delivered_through_sequence,
                            )

                        raw_msgs, _, _ = uow.messages.query_window(
                            chat_id=chat.chat_id,
                            min_sequence=min_vis,
                            max_sequence=batch_end,
                            before_sequence=None,
                            after_sequence=after_floor,
                            sender_name=None,
                            keyword=None,
                            limit=self._policy.delivery_page_limit + 1,
                        )
                        if not raw_msgs:
                            uow.delivery_tasks.mark_cancelled(
                                delivery_id=cand.delivery_id,
                                reason="already_delivered_or_read",
                                expected_version=cand.version,
                                now_ms=t_now,
                            )
                            continue

                        has_more_beyond_window = (
                            len(raw_msgs) > self._policy.delivery_page_limit
                        )
                        window_msgs = raw_msgs[: self._policy.delivery_page_limit]

                        if any(
                            m.delivery_timing is DeliveryTiming.LATER
                            for m in window_msgs
                        ):
                            effective_timing = DeliveryTiming.LATER
                            if allow_mid_turn_append:
                                if cand.delivery_timing is not DeliveryTiming.LATER:
                                    uow.delivery_tasks.update_pending_timing(
                                        delivery_id=cand.delivery_id,
                                        delivery_timing=DeliveryTiming.LATER,
                                        expected_version=cand.version,
                                        now_ms=t_now,
                                    )
                                continue

                        page_index = page_index or 1
                        prompt_upd, prompt_clr, _, _ = self._compute_prompt_delta(
                            chat, d_state
                        )
                        views = VisibleMessageProjector.project_many(
                            uow, messages=window_msgs, min_visible_sequence=min_vis
                        )
                        count = self._slice_page_by_char_budget(
                            chat=chat,
                            views=views,
                            page_index=page_index,
                            prompt_update=prompt_upd if page_index == 1 else None,
                            prompt_cleared=prompt_clr if page_index == 1 else False,
                        )
                        selected_msgs = window_msgs[:count]
                        frozen_ids = tuple(m.message_id for m in selected_msgs)
                        frozen_end = selected_msgs[-1].event_sequence
                        batch_origin = batch_origin or selected_msgs[0].event_sequence
                        has_more_pages = (
                            count < len(window_msgs)
                        ) or has_more_beyond_window

                        if total_pages is not None:
                            total_pages = max(page_index, total_pages)
                        elif not has_more_beyond_window:
                            total_pages = self._count_exact_pages_within_window(
                                chat=chat,
                                views=views,
                                first_page_count=count,
                                page_index=page_index,
                                prompt_update=prompt_upd if page_index == 1 else None,
                                prompt_cleared=prompt_clr if page_index == 1 else False,
                            )
                        else:
                            total_pages = None

                        if has_more_pages:
                            continuation_task = DeliveryTask(
                                delivery_id=f"dlv_{uuid.uuid4().hex[:24]}",
                                delivery_kind=DeliveryKind.CHAT_MESSAGES,
                                delivery_timing=effective_timing,
                                chat_id=chat.chat_id,
                                target_session_id=session.session_id,
                                target_member_id=member.member_id,
                                joined_after_sequence=member.joined_after_sequence,
                                target_invitation_id=None,
                                approval_request_id=None,
                                from_sequence=frozen_end + 1,
                                through_sequence=batch_end,
                                batch_origin_sequence=batch_origin,
                                batch_end_sequence=batch_end,
                                frozen_end_sequence=None,
                                frozen_page_index=page_index + 1,
                                frozen_total_pages=total_pages,
                                frozen_has_more_pages=False,
                                frozen_message_ids=None,
                                status=DeliveryStatus.PENDING,
                                claimed_by_worker_id=None,
                                claimed_by_runtime_id=None,
                                input_uuid=None,
                                lease_expires_at_ms=None,
                                dispatch_phase=DispatchPhase.NOT_STARTED,
                                dispatch_started_at_ms=None,
                                attempts=0,
                                max_attempts=self._policy.delivery_max_attempts,
                                available_at_ms=None,
                                delivery_guarantee=None,
                                ack_payload=None,
                                last_error=None,
                                version=0,
                                created_at_ms=t_now,
                                updated_at_ms=t_now,
                            )

                    # Atomic capacity reservation BEFORE claim_task increments attempts.
                    claimed_rt_id: str | None = warm_reuse_rt_id
                    reserved_pair: (
                        tuple[_ManagedRuntimeTicket, _RuntimeLaunchContext] | None
                    ) = None
                    if needs_cold_reservation:
                        r_id, r_tk, r_ctx, cap_full = self._reserve_cold_runtime_in_tx(
                            uow,
                            driver=driver,
                            agent=agent,
                            session=session,
                            t_now=t_now,
                        )
                        if cap_full:
                            eviction_agents.add(agent.agent_id)
                            continue
                        claimed_rt_id = r_id
                        if r_tk is not None and r_ctx is not None:
                            reserved_pair = (r_tk, r_ctx)

                    input_uuid = (
                        (cand.input_uuid or f"in_{uuid.uuid4().hex[:24]}")
                        if agent.wakeup_mode is AgentWakeupMode.HTTP_PUSH
                        else f"in_{uuid.uuid4().hex[:24]}"
                    )
                    claimed = uow.delivery_tasks.claim_task(
                        delivery_id=cand.delivery_id,
                        worker_id=self.worker_id,
                        claimed_by_runtime_id=claimed_rt_id,
                        input_uuid=input_uuid,
                        lease_expires_at_ms=t_now + self._policy.delivery_lease_ms,
                        expected_version=cand.version,
                        now_ms=t_now,
                        delivery_timing=effective_timing,
                        batch_origin_sequence=batch_origin,
                        batch_end_sequence=batch_end,
                        frozen_end_sequence=frozen_end,
                        frozen_page_index=page_index,
                        frozen_total_pages=total_pages,
                        frozen_has_more_pages=has_more_pages,
                        frozen_message_ids=frozen_ids,
                        continuation_task=continuation_task,
                    )
                    if claimed is not None:
                        if reserved_pair is not None:
                            reserved_in_tx.append(reserved_pair)
                        claimed_list.append(claimed)
                    elif reserved_pair is not None:
                        uow.tickets.revoke_for_runtime(
                            runtime_instance_id=reserved_pair[0].runtime_instance_id,
                            now_ms=t_now,
                        )
                        uow.runtime_leases.release(
                            session_id=session.session_id,
                            runtime_instance_id=reserved_pair[0].runtime_instance_id,
                            owner_worker_id=self.worker_id,
                        )

                # === Branch 2: GROUP_INVITATION ===
                elif cand.delivery_kind is DeliveryKind.GROUP_INVITATION:
                    assert cand.target_invitation_id is not None
                    inv = uow.invitations.get_by_id(cand.target_invitation_id)
                    if inv is None or inv.status is not InvitationStatus.PENDING:
                        uow.delivery_tasks.mark_cancelled(
                            delivery_id=cand.delivery_id,
                            reason="invitation_not_pending",
                            expected_version=cand.version,
                            now_ms=t_now,
                        )
                        continue

                    claimed_rt_id = warm_reuse_rt_id
                    reserved_pair = None
                    if needs_cold_reservation:
                        r_id, r_tk, r_ctx, cap_full = self._reserve_cold_runtime_in_tx(
                            uow,
                            driver=driver,
                            agent=agent,
                            session=session,
                            t_now=t_now,
                        )
                        if cap_full:
                            eviction_agents.add(agent.agent_id)
                            continue
                        claimed_rt_id = r_id
                        if r_tk is not None and r_ctx is not None:
                            reserved_pair = (r_tk, r_ctx)

                    input_uuid = (
                        (cand.input_uuid or f"in_{uuid.uuid4().hex[:24]}")
                        if agent.wakeup_mode is AgentWakeupMode.HTTP_PUSH
                        else f"in_{uuid.uuid4().hex[:24]}"
                    )
                    claimed = uow.delivery_tasks.claim_task(
                        delivery_id=cand.delivery_id,
                        worker_id=self.worker_id,
                        claimed_by_runtime_id=claimed_rt_id,
                        input_uuid=input_uuid,
                        lease_expires_at_ms=t_now + self._policy.delivery_lease_ms,
                        expected_version=cand.version,
                        now_ms=t_now,
                    )
                    if claimed is not None:
                        if reserved_pair is not None:
                            reserved_in_tx.append(reserved_pair)
                        claimed_list.append(claimed)
                    elif reserved_pair is not None:
                        uow.tickets.revoke_for_runtime(
                            runtime_instance_id=reserved_pair[0].runtime_instance_id,
                            now_ms=t_now,
                        )
                        uow.runtime_leases.release(
                            session_id=session.session_id,
                            runtime_instance_id=reserved_pair[0].runtime_instance_id,
                            owner_worker_id=self.worker_id,
                        )

                # === Branch 3: APPROVAL_RESULT (chatless!) ===
                else:
                    assert cand.approval_request_id is not None
                    req = uow.approvals.get_by_id(cand.approval_request_id)
                    if (
                        req is None
                        or req.status not in _TERMINAL_NOTIFY_APPROVAL_STATUSES
                    ):
                        uow.delivery_tasks.mark_cancelled(
                            delivery_id=cand.delivery_id,
                            reason="approval_not_terminal",
                            expected_version=cand.version,
                            now_ms=t_now,
                        )
                        continue

                    claimed_rt_id = warm_reuse_rt_id
                    reserved_pair = None
                    if needs_cold_reservation:
                        r_id, r_tk, r_ctx, cap_full = self._reserve_cold_runtime_in_tx(
                            uow,
                            driver=driver,
                            agent=agent,
                            session=session,
                            t_now=t_now,
                        )
                        if cap_full:
                            eviction_agents.add(agent.agent_id)
                            continue
                        claimed_rt_id = r_id
                        if r_tk is not None and r_ctx is not None:
                            reserved_pair = (r_tk, r_ctx)

                    input_uuid = (
                        (cand.input_uuid or f"in_{uuid.uuid4().hex[:24]}")
                        if agent.wakeup_mode is AgentWakeupMode.HTTP_PUSH
                        else f"in_{uuid.uuid4().hex[:24]}"
                    )
                    claimed = uow.delivery_tasks.claim_task(
                        delivery_id=cand.delivery_id,
                        worker_id=self.worker_id,
                        claimed_by_runtime_id=claimed_rt_id,
                        input_uuid=input_uuid,
                        lease_expires_at_ms=t_now + self._policy.delivery_lease_ms,
                        expected_version=cand.version,
                        now_ms=t_now,
                    )
                    if claimed is not None:
                        if reserved_pair is not None:
                            reserved_in_tx.append(reserved_pair)
                        claimed_list.append(claimed)
                    elif reserved_pair is not None:
                        uow.tickets.revoke_for_runtime(
                            runtime_instance_id=reserved_pair[0].runtime_instance_id,
                            now_ms=t_now,
                        )
                        uow.runtime_leases.release(
                            session_id=session.session_id,
                            runtime_instance_id=reserved_pair[0].runtime_instance_id,
                            owner_worker_id=self.worker_id,
                        )

        # Register reserved runtime credentials ONLY after SQLite TX committed cleanly!
        for r_tk, r_ctx in reserved_in_tx:
            self._runtime_tickets[r_tk.runtime_instance_id] = r_tk
            self._launch_contexts[r_tk.runtime_instance_id] = r_ctx

        return claimed_list, eviction_agents

    async def execute_claimed_task(self, task: DeliveryTask) -> None:
        if task.delivery_kind is DeliveryKind.CHAT_MESSAGES:
            await self._execute_chat_messages_task(task)
        elif task.delivery_kind is DeliveryKind.GROUP_INVITATION:
            await self._execute_invitation_task(task)
        else:
            await self._execute_approval_result_task(task)

    async def _release_unstarted_runtime_credentials(
        self, *, session_id: int, runtime_instance_id: str
    ) -> None:
        t_now = now_ms()
        await self._interactions.close_runtime(runtime_instance_id)
        self._runtime_tickets.pop(runtime_instance_id, None)
        self._launch_contexts.pop(runtime_instance_id, None)
        self._draining_runtimes.discard(runtime_instance_id)
        with self._tx.write() as uow:
            uow.tickets.revoke_for_runtime(
                runtime_instance_id=runtime_instance_id, now_ms=t_now
            )
            uow.runtime_leases.release(
                session_id=session_id,
                runtime_instance_id=runtime_instance_id,
                owner_worker_id=self.worker_id,
            )

    def _validate_cold_start_policy(
        self, *, agent: RegisteredAgent, session: AgentSession
    ) -> None:
        """Re-enforce tightened instance outer-frame and allowed_permission_modes before cold launch."""
        self._policy.validate_agent_registration_constraints(agent)
        self._policy.validate_session_workspaces(
            agent=agent,
            workspace_root=session.workspace_root,
            additional_workspaces=session.additional_workspaces,
        )
        pm = session.runtime_config.permission_mode_value
        if pm is None:
            if agent.permission_mode_required():
                raise PermissionDeniedError(
                    f"Session '{session.name}' omits permission_mode, which is no longer permitted by agent '{agent.name}' "
                    f"(allowed: {sorted(agent.allowed_permission_modes)}); launch blocked."
                )
        elif (
            agent.allowed_permission_modes and pm not in agent.allowed_permission_modes
        ):
            raise PermissionDeniedError(
                f"Session '{session.name}' permission mode '{pm}' is no longer permitted by agent '{agent.name}' "
                f"(allowed: {sorted(agent.allowed_permission_modes)}); launch blocked."
            )

    async def _execute_chat_messages_task(self, task: DeliveryTask) -> None:
        assert task.chat_id is not None
        assert task.target_member_id is not None
        assert task.joined_after_sequence is not None
        assert task.input_uuid is not None

        with self._tx.read() as uow:
            chat = uow.chats.get_by_id(task.chat_id)
            member = uow.members.get_by_id(
                chat_id=task.chat_id, member_id=task.target_member_id
            )
            session = uow.sessions.get_by_id(task.target_session_id)
            agent = uow.agents.get_by_id(session.agent_id) if session else None
            d_state = uow.delivery_states.get_for_epoch(
                member_id=task.target_member_id,
                joined_after_sequence=task.joined_after_sequence,
            )
            if (
                chat is None
                or chat.status is not ChatStatus.ACTIVE
                or member is None
                or member.status is not MemberStatus.ACTIVE
                or member.joined_after_sequence != task.joined_after_sequence
                or d_state is None
                or session is None
                or session.status is not AgentSessionStatus.ACTIVE
                or agent is None
                or agent.status is not AgentStatus.ACTIVE
                or agent.wakeup_mode is AgentWakeupMode.PULL_ONLY
            ):
                await self._cancel_claimed_task_and_release_reserved(
                    task, reason="session_agent_or_epoch_inactive"
                )
                return

            frozen_ids = task.frozen_message_ids or ()
            page_msgs = uow.messages.get_by_ids(
                chat_id=chat.chat_id, message_ids=frozen_ids
            )
            if not page_msgs:
                await self._cancel_claimed_task_and_release_reserved(
                    task, reason="no_frozen_messages"
                )
                return

            min_vis = self._visibility.min_visible_sequence(chat=chat, member=member)
            views = VisibleMessageProjector.project_many(
                uow, messages=page_msgs, min_visible_sequence=min_vis
            )
            prompt_update, prompt_cleared, target_prompt_hash, prompt_changed = (
                self._compute_prompt_delta(chat, d_state)
            )

        webhook_payload = DeliveryEnvelopeBuilder.build_chat_messages_webhook_payload(
            delivery_id=task.delivery_id,
            chat=chat,
            views=views,
            page_index=task.frozen_page_index,
            total_pages=task.frozen_total_pages,
            has_more_pages=task.frozen_has_more_pages,
            member_prompt_update=prompt_update,
            member_prompt_cleared=prompt_cleared,
        )
        prompt_text = DeliveryEnvelopeBuilder.render_chat_messages_prompt(
            chat=chat,
            views=views,
            page_index=task.frozen_page_index,
            total_pages=task.frozen_total_pages,
            has_more_pages=task.frozen_has_more_pages,
            member_prompt_update=prompt_update,
            member_prompt_cleared=prompt_cleared,
        )

        if len(prompt_text) > _SINGLE_MESSAGE_HARD_MAX_CHARS:
            err = DomainError(
                DomainErrorCode.ENVELOPE_BUDGET_EXCEEDED,
                f"Rendered delivery prompt length ({len(prompt_text)} chars) exceeds hard limit ({_SINGLE_MESSAGE_HARD_MAX_CHARS}).",
            )
            await self._release_if_reserved_and_unstarted(task)
            self._handle_submit_failure(task, agent=agent, exc=err)
            self.notify_new_work()
            return

        self._pending_prompt_hashes[task.delivery_id] = (
            target_prompt_hash,
            prompt_changed,
        )
        await self._dispatch_submission(
            task=task,
            agent=agent,
            session=session,
            webhook_payload=webhook_payload,
            prompt_text=prompt_text,
        )

    async def _execute_invitation_task(self, task: DeliveryTask) -> None:
        assert task.chat_id is not None
        assert task.target_invitation_id is not None
        assert task.input_uuid is not None

        with self._tx.read() as uow:
            chat = uow.chats.get_by_id(task.chat_id)
            inv = uow.invitations.get_by_id(task.target_invitation_id)
            session = uow.sessions.get_by_id(task.target_session_id)
            agent = uow.agents.get_by_id(session.agent_id) if session else None
            if (
                chat is None
                or chat.status is not ChatStatus.ACTIVE
                or inv is None
                or inv.status is not InvitationStatus.PENDING
                or session is None
                or session.status is not AgentSessionStatus.ACTIVE
                or agent is None
                or agent.status is not AgentStatus.ACTIVE
                or agent.wakeup_mode is AgentWakeupMode.PULL_ONLY
            ):
                await self._cancel_claimed_task_and_release_reserved(
                    task, reason="invitation_or_session_unavailable"
                )
                return

        webhook_payload = DeliveryEnvelopeBuilder.build_invitation_webhook_payload(
            delivery_id=task.delivery_id,
            chat=chat,
            invitation=inv,
        )
        prompt_text = DeliveryEnvelopeBuilder.render_invitation_prompt(
            chat=chat,
            invitation=inv,
        )
        if len(prompt_text) > _SINGLE_MESSAGE_HARD_MAX_CHARS:
            err = DomainError(
                DomainErrorCode.ENVELOPE_BUDGET_EXCEEDED,
                f"Rendered invitation prompt length ({len(prompt_text)} chars) exceeds hard limit ({_SINGLE_MESSAGE_HARD_MAX_CHARS}).",
            )
            await self._release_if_reserved_and_unstarted(task)
            self._handle_submit_failure(task, agent=agent, exc=err)
            return

        await self._dispatch_submission(
            task=task,
            agent=agent,
            session=session,
            webhook_payload=webhook_payload,
            prompt_text=prompt_text,
        )

    async def _execute_approval_result_task(self, task: DeliveryTask) -> None:
        """Chatless APPROVAL_RESULT dispatch with zero chat/member/watermark dependencies."""
        assert task.approval_request_id is not None
        assert task.input_uuid is not None

        with self._tx.read() as uow:
            req = uow.approvals.get_by_id(task.approval_request_id)
            session = uow.sessions.get_by_id(task.target_session_id)
            agent = uow.agents.get_by_id(session.agent_id) if session else None
            if (
                req is None
                or req.status not in _TERMINAL_NOTIFY_APPROVAL_STATUSES
                or session is None
                or session.status is not AgentSessionStatus.ACTIVE
                or agent is None
                or agent.status is not AgentStatus.ACTIVE
                or agent.wakeup_mode is AgentWakeupMode.PULL_ONLY
            ):
                await self._cancel_claimed_task_and_release_reserved(
                    task, reason="approval_or_session_unavailable"
                )
                return

        webhook_payload = DeliveryEnvelopeBuilder.build_approval_result_webhook_payload(
            delivery_id=task.delivery_id,
            approval=req,
        )
        prompt_text = DeliveryEnvelopeBuilder.render_approval_result_prompt(
            approval=req,
        )
        await self._dispatch_submission(
            task=task,
            agent=agent,
            session=session,
            webhook_payload=webhook_payload,
            prompt_text=prompt_text,
        )

    async def _release_if_reserved_and_unstarted(self, task: DeliveryTask) -> None:
        rt_id = task.claimed_by_runtime_id
        if rt_id is None:
            return
        driver = self._find_driver_for_session(task.target_session_id)
        snap = (
            driver.get_active_runtime_state(session_id=task.target_session_id)
            if driver is not None
            else None
        )
        if snap is None or snap.runtime_instance_id != rt_id:
            await self._release_unstarted_runtime_credentials(
                session_id=task.target_session_id,
                runtime_instance_id=rt_id,
            )

    async def _cancel_claimed_task_and_release_reserved(
        self, task: DeliveryTask, *, reason: str
    ) -> None:
        await self._release_if_reserved_and_unstarted(task)
        self._cancel_claimed_task(task, reason=reason)

    async def _dispatch_submission(
        self,
        *,
        task: DeliveryTask,
        agent: RegisteredAgent,
        session: AgentSession,
        webhook_payload: dict[str, Any],
        prompt_text: str,
    ) -> None:
        assert task.input_uuid is not None
        driver = self._drivers.require(agent.driver_kind)
        mcp_spec: McpHttpEndpointSpec | None = None
        rt_id: str | None = task.claimed_by_runtime_id

        if agent.wakeup_mode is AgentWakeupMode.SDK_DRIVER:
            async with self._get_session_dispatch_lock(session.session_id):
                try:
                    self._validate_cold_start_policy(agent=agent, session=session)
                    if rt_id is None or rt_id not in self._runtime_tickets:
                        raise DriverExecutionError(
                            "Managed runtime reservation or secret/MCP endpoint configuration is invalid.",
                            stage="runtime_reservation",
                            retryable=False,
                        )
                    rt_tk = self._runtime_tickets[rt_id]
                    mcp_spec = self._build_mcp_endpoint_spec(
                        agent=agent, bearer_token=rt_tk.bearer_token
                    )
                    # Close any stale idle local runtime with a DIFFERENT runtime_instance_id BEFORE spawning new one
                    existing_snap = driver.get_active_runtime_state(
                        session_id=session.session_id
                    )
                    if (
                        existing_snap is not None
                        and existing_snap.runtime_instance_id != rt_id
                        and not existing_snap.in_flight_input_ids
                        and not existing_snap.has_pending_server_request
                        and not self._interactions.has_pending_for_runtime(
                            existing_snap.runtime_instance_id
                        )
                    ):
                        await driver.close_session_runtime(
                            session_id=session.session_id,
                            reason="stale_runtime_rotation",
                            callbacks=self._callbacks,
                        )
                    host_label = (
                        f"ssh://{agent.transport.username}@{agent.transport.host}:{agent.transport.port}"
                        if isinstance(agent.transport, SshProcessTransport)
                        else "local"
                    )
                    self._interactions.register_runtime(
                        RuntimeInteractionContext(
                            session_id=session.session_id,
                            session_name=session.name,
                            agent_id=agent.agent_id,
                            agent_name=agent.name,
                            driver_kind=agent.driver_kind.value,
                            host_label=host_label,
                            workspace_root=session.workspace_root,
                            additional_workspaces=session.additional_workspaces,
                            environment_fingerprint=agent.runtime_environment_fingerprint(),
                            runtime_instance_id=rt_id,
                            ticket_id=rt_tk.ticket_id,
                            owner_worker_id=self.worker_id,
                            hard_expires_at_ms=rt_tk.hard_expires_at_ms,
                            supported_kinds=driver.capabilities.interaction_kinds,
                        )
                    )
                except Exception as exc:
                    await self._release_if_reserved_and_unstarted(task)
                    self._pending_prompt_hashes.pop(task.delivery_id, None)
                    self._handle_submit_failure(task, agent=agent, exc=exc)
                    return

                submission = RuntimeInputSubmission(
                    input_id=task.input_uuid,
                    delivery_id=task.delivery_id,
                    chat_id=task.chat_id,
                    delivery_timing=task.delivery_timing,
                    agent=agent,
                    session=session,
                    prompt_envelope=webhook_payload,
                    prompt_text=prompt_text,
                    delivery_kind=task.delivery_kind,
                    approval_request_id=task.approval_request_id,
                    mcp_endpoint=mcp_spec,
                    runtime_instance_id=rt_id,
                )

                try:
                    ack = await driver.submit_input(
                        submission, callbacks=self._callbacks
                    )
                except RuntimeDispatchYieldedError:
                    snap_after = driver.get_active_runtime_state(
                        session_id=session.session_id
                    )
                    if snap_after is None or snap_after.runtime_instance_id != rt_id:
                        await self._release_unstarted_runtime_credentials(
                            session_id=session.session_id,
                            runtime_instance_id=rt_id,
                        )
                    self._pending_prompt_hashes.pop(task.delivery_id, None)
                    self._yield_unstarted_claimed_task(task)
                    return
                except Exception as exc:
                    snap_after = driver.get_active_runtime_state(
                        session_id=session.session_id
                    )
                    if snap_after is None or snap_after.runtime_instance_id != rt_id:
                        await self._release_unstarted_runtime_credentials(
                            session_id=session.session_id,
                            runtime_instance_id=rt_id,
                        )
                    self._pending_prompt_hashes.pop(task.delivery_id, None)
                    self._handle_submit_failure(
                        task,
                        agent=agent,
                        exc=exc,
                        extra_secrets=(
                            list(mcp_spec.headers.values())
                            if mcp_spec is not None
                            else ()
                        ),
                    )
                    return

                if ack.immediate_outcome is not None:
                    await self._on_execution_outcome(ack.immediate_outcome)
            return

        # HTTP Push: stateless serial per-session dispatch
        self._http_launch_contexts[task.delivery_id] = _RuntimeLaunchContext(
            session_id=session.session_id,
            agent_id=agent.agent_id,
            expected_agent_env_fingerprint=agent.runtime_environment_fingerprint(),
            expected_workspace_root=session.workspace_root,
            owner_worker_id=self.worker_id,
        )
        submission = RuntimeInputSubmission(
            input_id=task.input_uuid,
            delivery_id=task.delivery_id,
            chat_id=task.chat_id,
            delivery_timing=task.delivery_timing,
            agent=agent,
            session=session,
            prompt_envelope=webhook_payload,
            prompt_text=prompt_text,
            delivery_kind=task.delivery_kind,
            approval_request_id=task.approval_request_id,
            mcp_endpoint=None,
            runtime_instance_id=None,
        )
        try:
            ack = await driver.submit_input(submission, callbacks=self._callbacks)
        except Exception as exc:
            self._pending_prompt_hashes.pop(task.delivery_id, None)
            self._http_launch_contexts.pop(task.delivery_id, None)
            self._handle_submit_failure(task, agent=agent, exc=exc)
            return

        if ack.immediate_outcome is not None:
            self._http_launch_contexts.pop(task.delivery_id, None)
            await self._on_execution_outcome(ack.immediate_outcome)

    async def _on_before_external_dispatch(
        self,
        *,
        session_id: int,
        runtime_instance_id: str | None,
        delivery_id: str,
        input_id: str,
    ) -> int:
        """Write-Ahead commitment inside BEGIN IMMEDIATE BEFORE any stdin write or HTTP POST."""
        t_now = now_ms()
        lease_ms = max(200, self._policy.delivery_lease_ms)
        with self._tx.write() as uow:
            task = uow.delivery_tasks.get_by_id(delivery_id)
            if (
                task is None
                or task.status is not DeliveryStatus.CLAIMED
                or task.claimed_by_worker_id != self.worker_id
                or task.input_uuid != input_id
                or task.dispatch_phase is not DispatchPhase.NOT_STARTED
                or task.lease_expires_at_ms is None
                or task.lease_expires_at_ms <= t_now
            ):
                raise DriverExecutionError(
                    f"Delivery task '{delivery_id}' is no longer eligible for dispatch.",
                    code=DomainErrorCode.RUNTIME_BUSY,
                    stage="pre_dispatch_recheck",
                    retryable=True,
                )

            session = uow.sessions.get_by_id(session_id)
            agent = (
                uow.agents.get_by_id(session.agent_id) if session is not None else None
            )
            if (
                session is None
                or session.status is not AgentSessionStatus.ACTIVE
                or agent is None
                or agent.status is not AgentStatus.ACTIVE
            ):
                uow.delivery_tasks.mark_cancelled(
                    delivery_id=task.delivery_id,
                    reason="target_inactive_before_dispatch",
                    expected_version=task.version,
                    now_ms=t_now,
                )
                raise DomainError(
                    DomainErrorCode.CONFLICT,
                    "Target session or agent became inactive before dispatch.",
                )

            if task.delivery_kind is DeliveryKind.APPROVAL_RESULT:
                assert task.approval_request_id is not None
                req = uow.approvals.get_by_id(task.approval_request_id)
                if req is None or req.status not in _TERMINAL_NOTIFY_APPROVAL_STATUSES:
                    uow.delivery_tasks.mark_cancelled(
                        delivery_id=task.delivery_id,
                        reason="approval_not_terminal",
                        expected_version=task.version,
                        now_ms=t_now,
                    )
                    raise DomainError(
                        DomainErrorCode.CONFLICT,
                        "Approval request is not in a notifiable terminal state before dispatch.",
                    )
            else:
                assert task.chat_id is not None
                chat = uow.chats.get_by_id(task.chat_id)
                if chat is None or chat.status is not ChatStatus.ACTIVE:
                    uow.delivery_tasks.mark_cancelled(
                        delivery_id=task.delivery_id,
                        reason="target_inactive_before_dispatch",
                        expected_version=task.version,
                        now_ms=t_now,
                    )
                    raise DomainError(
                        DomainErrorCode.CONFLICT,
                        "Target chat became inactive before dispatch.",
                    )
                if task.delivery_kind is DeliveryKind.CHAT_MESSAGES:
                    assert task.target_member_id is not None
                    assert task.joined_after_sequence is not None
                    member = uow.members.get_by_id(
                        chat_id=task.chat_id, member_id=task.target_member_id
                    )
                    if (
                        member is None
                        or member.status is not MemberStatus.ACTIVE
                        or member.joined_after_sequence != task.joined_after_sequence
                    ):
                        uow.delivery_tasks.mark_cancelled(
                            delivery_id=task.delivery_id,
                            reason="participation_epoch_expired",
                            expected_version=task.version,
                            now_ms=t_now,
                        )
                        raise DomainError(
                            DomainErrorCode.CONFLICT,
                            "Participation epoch expired before dispatch.",
                        )
                else:
                    assert task.target_invitation_id is not None
                    inv = uow.invitations.get_by_id(task.target_invitation_id)
                    if inv is None or inv.status is not InvitationStatus.PENDING:
                        uow.delivery_tasks.mark_cancelled(
                            delivery_id=task.delivery_id,
                            reason="invitation_not_pending",
                            expected_version=task.version,
                            now_ms=t_now,
                        )
                        raise DomainError(
                            DomainErrorCode.CONFLICT,
                            "Invitation is no longer pending before dispatch.",
                        )

            if runtime_instance_id is not None:
                if runtime_instance_id in self._draining_runtimes:
                    raise DriverExecutionError(
                        "Managed runtime entered drain window before dispatch.",
                        code=DomainErrorCode.RUNTIME_BUSY,
                        stage="runtime_draining",
                        retryable=True,
                    )
                rt_tk = self._runtime_tickets.get(runtime_instance_id)
                if rt_tk is None:
                    raise DriverExecutionError(
                        "Managed runtime ticket metadata missing before dispatch.",
                        code=DomainErrorCode.RUNTIME_BUSY,
                        stage="runtime_ticket_missing",
                        retryable=True,
                    )
                stop_buf_ms = self._policy.stop_accept_buffer_seconds * 1000
                if t_now >= (rt_tk.hard_expires_at_ms - stop_buf_ms):
                    self._draining_runtimes.add(runtime_instance_id)
                    raise DriverExecutionError(
                        "Managed runtime ticket entered hard-expiry drain window before dispatch.",
                        code=DomainErrorCode.RUNTIME_BUSY,
                        stage="runtime_ticket_draining",
                        retryable=True,
                    )
                live_tk = uow.tickets.get_by_id(rt_tk.ticket_id)
                if (
                    live_tk is None
                    or live_tk.status is not TicketStatus.ACTIVE
                    or (
                        live_tk.expires_at_ms is not None
                        and live_tk.expires_at_ms <= t_now
                    )
                ):
                    self._draining_runtimes.add(runtime_instance_id)
                    raise DriverExecutionError(
                        "Managed runtime ticket revoked or expired before dispatch.",
                        code=DomainErrorCode.RUNTIME_BUSY,
                        stage="runtime_ticket_invalidated",
                        retryable=True,
                    )
                # Config-at-dispatch-boundary check: abort pre-dispatch if session/agent config changed.
                live_lease = uow.runtime_leases.get_by_session(session_id)
                if (
                    live_lease is None
                    or live_lease.runtime_instance_id != runtime_instance_id
                    or live_lease.owner_worker_id != self.worker_id
                ):
                    raise DriverExecutionError(
                        "Session runtime lease ownership lost before dispatch.",
                        code=DomainErrorCode.RUNTIME_BUSY,
                        stage="runtime_lease_lost",
                        retryable=True,
                    )
                driver = self._drivers.require(agent.driver_kind)
                mcp_spec = self._build_mcp_endpoint_spec(
                    agent=agent, bearer_token=rt_tk.bearer_token
                )
                live_fp = self._compute_probe_fingerprint(
                    driver=driver,
                    agent=agent,
                    session=session,
                    mcp_spec=mcp_spec,
                    runtime_instance_id=runtime_instance_id,
                )
                if live_fp != live_lease.runtime_fingerprint:
                    self._draining_runtimes.add(runtime_instance_id)
                    raise DriverExecutionError(
                        "Session or agent configuration changed before external dispatch; rotating runtime.",
                        code=DomainErrorCode.RUNTIME_BUSY,
                        stage="runtime_config_changed_pre_dispatch",
                        retryable=True,
                    )

                ok_lease = uow.runtime_leases.update_state_and_renew(
                    session_id=session_id,
                    runtime_instance_id=runtime_instance_id,
                    owner_worker_id=self.worker_id,
                    state=RuntimeLeaseState.ACTIVE,
                    lease_expires_at_ms=t_now + lease_ms,
                    now_ms=t_now,
                    update_last_activity=True,
                )
                if not ok_lease:
                    raise DriverExecutionError(
                        "Session runtime lease ownership lost before dispatch.",
                        code=DomainErrorCode.RUNTIME_BUSY,
                        stage="runtime_lease_lost",
                        retryable=True,
                    )

            updated = uow.delivery_tasks.mark_dispatching(
                delivery_id=task.delivery_id,
                worker_id=self.worker_id,
                claimed_by_runtime_id=runtime_instance_id,
                expected_version=task.version,
                now_ms=t_now,
            )
            if updated is None:
                raise DriverExecutionError(
                    f"Concurrent state change blocked dispatch commitment for '{delivery_id}'.",
                    code=DomainErrorCode.RUNTIME_BUSY,
                    stage="pre_dispatch_conflict",
                    retryable=True,
                )
        return t_now

    async def _on_session_bound(
        self,
        *,
        session_id: int,
        runtime_instance_id: str | None,
        delivery_id: str,
        external_session_id: str,
    ) -> None:
        ctx = (
            self._launch_contexts.get(runtime_instance_id)
            if runtime_instance_id is not None
            else self._http_launch_contexts.get(delivery_id)
        )
        if ctx is None:
            raise ConflictError(
                f"Immutable launch context missing for session_id={session_id} delivery_id={delivery_id}."
            )
        self._bind_session.bind(
            session_id=session_id,
            external_session_id=external_session_id,
            delivery_id=delivery_id,
            worker_id=ctx.owner_worker_id,
            expected_agent_env_fingerprint=ctx.expected_agent_env_fingerprint,
            expected_workspace_root=ctx.expected_workspace_root,
        )
        self._signal_settlement()
        self.notify_new_work()

    @staticmethod
    def _compute_contiguous_delivered_watermark(
        uow: UnitOfWork,
        *,
        chat_id: int,
        member: ChatMember,
        d_state: MemberDeliveryState,
    ) -> int:
        cursor = max(d_state.delivered_through_sequence, member.joined_after_sequence)
        frozen_tasks = uow.delivery_tasks.list_frozen_tasks_after_sequence(
            chat_id=chat_id,
            member_id=member.member_id,
            joined_after_sequence=member.joined_after_sequence,
            after_sequence=cursor,
        )
        for ft in frozen_tasks:
            assert ft.frozen_end_sequence is not None
            assert ft.from_sequence is not None
            if ft.frozen_page_index in (None, 1):
                task_start = max(
                    ft.from_sequence, ft.batch_origin_sequence or ft.from_sequence
                )
            else:
                task_start = ft.from_sequence
            if task_start > cursor + 1:
                uncovered_after = max(cursor, member.read_through_sequence)
                if uncovered_after < task_start - 1:
                    gap_msgs = uow.messages.count_in_range(
                        chat_id=chat_id,
                        after_sequence=uncovered_after,
                        through_sequence=task_start - 1,
                    )
                    if gap_msgs > 0:
                        break
            if ft.status is DeliveryStatus.DELIVERED:
                cursor = max(cursor, ft.frozen_end_sequence)
            else:
                break
        return cursor

    async def _on_execution_outcome(
        self,
        outcome: RuntimeExecutionOutcome,
    ) -> frozenset[str]:
        """Persist-First per-input independent TX settlement (3-way DeliveryKind)."""
        persisted: set[str] = set()
        affected_chats: set[int] = set()
        t_commit = now_ms()

        for input_id in outcome.settled_input_ids:
            try:
                with self._tx.write() as uow:
                    task = uow.delivery_tasks.get_by_input_uuid(input_id)
                    if task is None:
                        persisted.add(input_id)
                        continue
                    if task.status is not DeliveryStatus.CLAIMED:
                        persisted.add(input_id)
                        continue
                    if (
                        outcome.runtime_instance_id is not None
                        and task.claimed_by_runtime_id is not None
                        and task.claimed_by_runtime_id != outcome.runtime_instance_id
                    ):
                        persisted.add(input_id)
                        continue

                    if outcome.error is not None:
                        stage = str(
                            getattr(outcome.error, "stage", outcome.error.code.value)
                        )
                        diag = sanitize_diagnostic_error(
                            str(outcome.error),
                            secret_values=self._secret_references.values(),
                            stage=stage,
                            code=outcome.error.code.value,
                            retryable=False,
                        )
                        uow.delivery_tasks.mark_retry_or_dead_letter(
                            delivery_id=task.delivery_id,
                            next_status=DeliveryStatus.DEAD_LETTER,
                            available_at_ms=None,
                            last_error=canonical_json_str(diag.to_dict()),
                            expected_version=task.version,
                            now_ms=t_commit,
                            delivery_guarantee=outcome.delivery_guarantee,
                            ack_payload=(
                                dict(outcome.ack_payload)
                                if outcome.ack_payload
                                else None
                            ),
                        )
                        self._pending_prompt_hashes.pop(task.delivery_id, None)
                        persisted.add(input_id)
                        if task.chat_id is not None:
                            affected_chats.add(task.chat_id)
                        continue

                    if task.delivery_kind is DeliveryKind.CHAT_MESSAGES:
                        assert task.chat_id is not None
                        assert task.target_member_id is not None
                        assert task.joined_after_sequence is not None
                        live_member = uow.members.get_by_id(
                            chat_id=task.chat_id, member_id=task.target_member_id
                        )
                        live_state = uow.delivery_states.get_for_epoch(
                            member_id=task.target_member_id,
                            joined_after_sequence=task.joined_after_sequence,
                        )
                        live_session = uow.sessions.get_by_id(task.target_session_id)
                        if (
                            live_member is None
                            or live_member.status is not MemberStatus.ACTIVE
                            or live_member.joined_after_sequence
                            != task.joined_after_sequence
                            or live_state is None
                            or live_session is None
                            or live_session.status is not AgentSessionStatus.ACTIVE
                        ):
                            uow.delivery_tasks.mark_cancelled(
                                delivery_id=task.delivery_id,
                                reason="participation_or_session_expired_during_delivery",
                                expected_version=task.version,
                                now_ms=t_commit,
                            )
                            self._pending_prompt_hashes.pop(task.delivery_id, None)
                            persisted.add(input_id)
                            affected_chats.add(task.chat_id)
                            continue

                        uow.delivery_tasks.mark_delivered(
                            delivery_id=task.delivery_id,
                            delivery_guarantee=outcome.delivery_guarantee,
                            ack_payload={
                                **outcome.ack_payload,
                                "frozen_end_sequence": task.frozen_end_sequence,
                                "input_id": input_id,
                                "page_count": len(task.frozen_message_ids or ()),
                            },
                            expected_version=task.version,
                            now_ms=t_commit,
                        )
                        new_delivered = self._compute_contiguous_delivered_watermark(
                            uow,
                            chat_id=task.chat_id,
                            member=live_member,
                            d_state=live_state,
                        )

                        prompt_info = self._pending_prompt_hashes.pop(
                            task.delivery_id, None
                        )
                        new_prompt_hash = live_state.last_delivered_prompt_sha256
                        if prompt_info is not None and prompt_info[1]:
                            delivered_hash = prompt_info[0]
                            live_prompt_hash = (
                                sha256_text(live_state.member_prompt)
                                if live_state.member_prompt
                                else None
                            )
                            if delivered_hash == live_prompt_hash:
                                new_prompt_hash = delivered_hash

                        if (
                            new_delivered > live_state.delivered_through_sequence
                            or new_prompt_hash
                            != live_state.last_delivered_prompt_sha256
                        ):
                            uow.delivery_states.update(
                                dataclasses.replace(
                                    live_state,
                                    delivered_through_sequence=new_delivered,
                                    last_delivered_prompt_sha256=new_prompt_hash,
                                    version=live_state.version + 1,
                                    updated_at_ms=t_commit,
                                ),
                                expected_version=live_state.version,
                            )
                        if new_delivered > live_member.read_through_sequence:
                            uow.members.update(
                                dataclasses.replace(
                                    live_member,
                                    read_through_sequence=new_delivered,
                                    version=live_member.version + 1,
                                ),
                                expected_version=live_member.version,
                            )
                        affected_chats.add(task.chat_id)

                    elif task.delivery_kind is DeliveryKind.GROUP_INVITATION:
                        assert task.chat_id is not None
                        assert task.target_invitation_id is not None
                        settled = uow.invitations.get_by_id(task.target_invitation_id)
                        uow.delivery_tasks.mark_delivered(
                            delivery_id=task.delivery_id,
                            delivery_guarantee=DeliveryGuarantee.INVITATION_DISPATCHED,
                            ack_payload={
                                **outcome.ack_payload,
                                "input_id": input_id,
                                "invitation_status": (
                                    settled.status.value if settled else "unknown"
                                ),
                            },
                            expected_version=task.version,
                            now_ms=t_commit,
                        )
                        affected_chats.add(task.chat_id)

                    else:
                        # APPROVAL_RESULT: zero chat/member/watermark side effects!
                        assert task.approval_request_id is not None
                        settled_req = uow.approvals.get_by_id(task.approval_request_id)
                        uow.delivery_tasks.mark_delivered(
                            delivery_id=task.delivery_id,
                            delivery_guarantee=DeliveryGuarantee.APPROVAL_RESULT_DISPATCHED,
                            ack_payload={
                                **outcome.ack_payload,
                                "approval_request_id": task.approval_request_id,
                                "approval_status": (
                                    settled_req.status.value
                                    if settled_req is not None
                                    else "unknown"
                                ),
                                "input_id": input_id,
                            },
                            expected_version=task.version,
                            now_ms=t_commit,
                        )

                    persisted.add(input_id)
            except Exception:
                logger.exception(
                    "Persist-First settlement failed for input_id=%s (session_id=%s)",
                    input_id,
                    outcome.session_id,
                )

        if (
            outcome.runtime_instance_id is not None
            and not outcome.fatal_runtime_closed
            and persisted
        ):
            driver = self._find_driver_for_session(outcome.session_id)
            snap = (
                driver.get_active_runtime_state(session_id=outcome.session_id)
                if driver is not None
                else None
            )
            remaining_local = (
                set(snap.in_flight_input_ids) - persisted if snap is not None else set()
            )
            if (
                snap is not None
                and not remaining_local
                and not snap.has_pending_server_request
                and not self._interactions.has_pending_for_runtime(
                    outcome.runtime_instance_id
                )
            ):
                t_idle = now_ms()
                with self._tx.write() as uow:
                    uow.runtime_leases.update_state_and_renew(
                        session_id=outcome.session_id,
                        runtime_instance_id=outcome.runtime_instance_id,
                        owner_worker_id=self.worker_id,
                        state=RuntimeLeaseState.IDLE,
                        lease_expires_at_ms=t_idle
                        + max(200, self._policy.delivery_lease_ms),
                        now_ms=t_idle,
                        update_last_activity=True,
                    )

        for cid in affected_chats:
            self._emit_delivery_signal(cid)
        self._signal_settlement()
        self.notify_new_work()
        return frozenset(persisted)

    async def _on_runtime_closed(
        self,
        *,
        session_id: int,
        runtime_instance_id: str,
        reason: str,
    ) -> None:
        _ = reason
        t_now = now_ms()
        await self._interactions.close_runtime(runtime_instance_id)
        self._runtime_tickets.pop(runtime_instance_id, None)
        self._launch_contexts.pop(runtime_instance_id, None)
        self._draining_runtimes.discard(runtime_instance_id)
        try:
            with self._tx.write() as uow:
                uow.tickets.revoke_for_runtime(
                    runtime_instance_id=runtime_instance_id, now_ms=t_now
                )
                uow.runtime_leases.release(
                    session_id=session_id,
                    runtime_instance_id=runtime_instance_id,
                    owner_worker_id=self.worker_id,
                )
        except Exception:
            logger.exception(
                "Failed to release runtime lease / revoke ticket on close for runtime_id=%s",
                runtime_instance_id,
            )
        self._signal_settlement()
        self.notify_new_work()

    def _yield_unstarted_claimed_task(self, task: DeliveryTask) -> None:
        """Atomically release a `claimed + not_started` task when appendability closes pre-dispatch."""
        assert task.input_uuid is not None
        with self._tx.write() as uow:
            live = uow.delivery_tasks.get_by_id(task.delivery_id)
            if (
                live is None
                or live.status is not DeliveryStatus.CLAIMED
                or live.dispatch_phase is not DispatchPhase.NOT_STARTED
            ):
                return
            uow.delivery_tasks.yield_unstarted_claim(
                delivery_id=live.delivery_id,
                worker_id=self.worker_id,
                claimed_by_runtime_id=live.claimed_by_runtime_id,
                input_uuid=task.input_uuid,
                expected_version=live.version,
                now_ms=now_ms(),
            )
        self._emit_delivery_signal(task.chat_id)
        self._signal_settlement()

    def _cancel_claimed_task(self, task: DeliveryTask, *, reason: str) -> None:
        with self._tx.write() as uow:
            live = uow.delivery_tasks.get_by_id(task.delivery_id)
            if live is None or live.status is not DeliveryStatus.CLAIMED:
                return
            uow.delivery_tasks.mark_cancelled(
                delivery_id=live.delivery_id,
                reason=reason,
                expected_version=live.version,
                now_ms=now_ms(),
            )
        self._emit_delivery_signal(task.chat_id)

    def _handle_submit_failure(
        self,
        task: DeliveryTask,
        *,
        agent: RegisteredAgent,
        exc: Exception,
        extra_secrets: Any = (),
    ) -> None:
        t_now = now_ms()
        with self._tx.read() as uow:
            live = uow.delivery_tasks.get_by_id(task.delivery_id)
        if live is None or live.status is not DeliveryStatus.CLAIMED:
            return

        is_http = agent.wakeup_mode is AgentWakeupMode.HTTP_PUSH
        post_dispatch = live.dispatch_phase is DispatchPhase.DISPATCHING
        is_outcome_unknown = isinstance(exc, DeliveryOutcomeUnknownError)
        is_non_driver_domain_error = isinstance(exc, DomainError) and not isinstance(
            exc, DriverExecutionError
        )

        if post_dispatch and not is_http:
            is_retryable = False
        else:
            is_retryable = (
                not is_outcome_unknown
                and not is_non_driver_domain_error
                and getattr(exc, "retryable", True) is True
                and live.attempts < live.max_attempts
            )

        stage = str(getattr(exc, "stage", "delivery"))
        err_code = (
            DomainErrorCode.DELIVERY_OUTCOME_UNKNOWN.value
            if (post_dispatch and not is_http)
            else (exc.code.value if isinstance(exc, DomainError) else "delivery_error")
        )
        secrets = [*self._secret_references.values(), *list(extra_secrets)]
        diag = sanitize_diagnostic_error(
            str(exc),
            secret_values=secrets,
            stage=stage,
            code=err_code,
            retryable=is_retryable,
        )
        sanitized_json = canonical_json_str(diag.to_dict())

        if not is_retryable:
            next_status = DeliveryStatus.DEAD_LETTER
            available_at = None
        else:
            backoff = min(
                30_000, self._retry_base_delay_ms * (2 ** max(0, live.attempts - 1))
            )
            next_status = DeliveryStatus.RETRY_WAIT
            available_at = t_now + backoff

        try:
            with self._tx.write() as uow:
                uow.delivery_tasks.mark_retry_or_dead_letter(
                    delivery_id=live.delivery_id,
                    next_status=next_status,
                    available_at_ms=available_at,
                    last_error=sanitized_json,
                    expected_version=live.version,
                    now_ms=t_now,
                    delivery_guarantee=(
                        DeliveryGuarantee.PROCESS_STDIN_DISPATCHED
                        if (post_dispatch and not is_http) or is_outcome_unknown
                        else None
                    ),
                )
        except ConflictError:
            logger.warning(
                "DeliveryOrchestrator skipped failure update due to lease/version conflict for delivery_id=%s",
                task.delivery_id,
            )
            return
        self._emit_delivery_signal(task.chat_id)
        self._signal_settlement()
        self.notify_new_work()
