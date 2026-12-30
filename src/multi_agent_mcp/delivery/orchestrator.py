"""Continuous Outbox DeliveryOrchestrator: 3-way delivery (chat_messages/group_invitation/approval_result), atomic max_live_sessions reservation + outside-lock LRU idle eviction, fingerprint/config_version rotation, Write-Ahead dispatch_phase, and Persist-First settlement."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from functools import partial
from typing import Any

from multi_agent_mcp.application.common.caller import mint_bearer_token
from multi_agent_mcp.application.common.introduction import AgentIntroduction
from multi_agent_mcp.application.common.security_policy import ServerSecurityPolicy
from multi_agent_mcp.application.messaging.projector import (
    VisibleMessageProjector,
)
from multi_agent_mcp.application.registry.handlers import BindExternalSessionHandler
from multi_agent_mcp.application.runtime_interaction import (
    RuntimeInteractionContext,
    RuntimeInteractionService,
)
from multi_agent_mcp.delivery.envelope_builder import DeliveryEnvelopeBuilder
from multi_agent_mcp.delivery.message_page import (
    FrozenPage,
    MessagePagePlanner,
    page_floor,
    reconcile_read_page,
)
from multi_agent_mcp.delivery.settlement import record_input, record_outcome
from multi_agent_mcp.domain.canonical import canonical_json_str, now_ms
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
    ChatStatus,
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
    DriverCapabilities,
    McpHttpEndpointSpec,
    NativeConnection,
    RuntimeExecutionOutcome,
    RuntimeInputReceipt,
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


@dataclass(frozen=True)
class _ManagedRuntimeTicket:
    runtime_instance_id: str
    ticket_id: str
    bearer_token: str
    session_id: int
    agent_id: int


@dataclass(frozen=True)
class _RuntimeLaunchContext:
    """Immutable launch-time snapshot used for `on_session_bound` validation."""

    session_id: int
    agent_id: int
    expected_agent_env_fingerprint: str
    expected_workspace_root: str | None
    owner_worker_id: str
    native_connection: NativeConnection | None = None


@dataclass(frozen=True, slots=True)
class _ClaimPlan:
    cursor: tuple[int, int]
    task: DeliveryTask
    session: AgentSession | None
    agent: RegisteredAgent | None
    chat: Chat | None
    floor: int | None = None
    page: FrozenPage | None = None
    member_version: int | None = None


@dataclass(frozen=True, slots=True)
class _RuntimeOffer:
    capabilities: DriverCapabilities | None
    connection: NativeConnection | None = None
    snapshot: ActiveRuntimeSnapshot | None = None
    busy: bool = False
    warm_ticket: _ManagedRuntimeTicket | None = None
    proposed_ticket: _ManagedRuntimeTicket | None = None
    secret_hash: str | None = None
    fingerprint: str | None = None


@dataclass(frozen=True, slots=True)
class _ClaimResult:
    tasks: tuple[DeliveryTask, ...]
    reservations: tuple[tuple[_ManagedRuntimeTicket, _RuntimeLaunchContext], ...]
    evictions: frozenset[int]
    cursor: tuple[int, int]


class _CancelledBeforeDispatch(Exception):
    """Cancellation was committed by the ownership check; no external write permitted."""

    def __init__(self, chat_id: int | None, reason: str):
        self.chat_id = chat_id
        super().__init__(reason)


class _OrchestratorCallbacks:
    """Implements RuntimeEventCallbacks delegating back into DeliveryOrchestrator."""

    def __init__(
        self,
        orchestrator: DeliveryOrchestrator,
        introduction: AgentIntroduction | None = None,
    ) -> None:
        self._orch = orchestrator
        self._introduction = introduction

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
            introduction=self._introduction,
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

    async def on_input_receipt(self, receipt: RuntimeInputReceipt) -> bool:
        return await self._orch._on_input_receipt(receipt)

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
        self._drained = False
        self._closed = False
        self._cursor = (0, 0)
        self._claim_lock = asyncio.Lock()
        self._pages = MessagePagePlanner(policy, visibility)

        # Authoritative in-memory runtime metadata (plaintext Bearer NEVER persisted to SQLite!)
        self._runtime_tickets: dict[str, _ManagedRuntimeTicket] = {}
        self._connections: dict[int, NativeConnection] = {}
        self._launch_contexts: dict[str, _RuntimeLaunchContext] = {}
        self._http_launch_contexts: dict[str, _RuntimeLaunchContext] = {}
        self._draining_runtimes: set[str] = set()
        self._session_dispatch_locks: dict[int, asyncio.Lock] = {}
        self._delivery_signal_listener: Callable[[int | None], None] | None = None
        self._receipt_listener: Callable[[int], None] | None = None

    def _get_session_dispatch_lock(self, session_id: int) -> asyncio.Lock:
        lock = self._session_dispatch_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._session_dispatch_locks[session_id] = lock
        return lock

    def bind_mcp_only_port_resolver(self, resolver: Callable[[], int | None]) -> None:
        self._resolve_mcp_only_port = resolver

    def bind_receipt_listener(self, listener: Callable[[int], None]) -> None:
        self._receipt_listener = listener

    def bind_delivery_signal_listener(
        self, listener: Callable[[int | None], None]
    ) -> None:
        self._delivery_signal_listener = listener

    async def _emit_delivery_signal(self, chat_id: int | None) -> None:
        if chat_id is not None and self._receipt_listener is not None:
            self._receipt_listener(chat_id)
        if self._delivery_signal_listener is not None:
            try:
                await self._tx.run(partial(self._delivery_signal_listener, chat_id))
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

    async def connect_native(self, session_id: int, *, port: int, secret: str) -> None:
        """Control plane only. The client owns the server and all its approvals."""
        from multi_agent_mcp.domain.model.agent import AgentDriverKind, TransportKind

        def authorize() -> NativeConnection:
            with self._tx.read() as uow:
                row = uow.sessions.get_by_id(session_id)
                if not row or row.status is not AgentSessionStatus.ACTIVE:
                    raise ConflictError("Select an active conversation.")
                agent = uow.agents.get_by_id(row.agent_id)
                if (
                    not agent
                    or agent.status is not AgentStatus.ACTIVE
                    or agent.transport_kind is not TransportKind.LOCAL_PROCESS
                    or agent.driver_kind
                    not in (AgentDriverKind.CODEX, AgentDriverKind.OPENCODE)
                    or not row.external_session_id
                    or not row.active_lease_id
                    or (row.active_lease_expires_at_ms or 0) <= now_ms()
                ):
                    raise ConflictError(
                        "An enrolled, online local Codex or OpenCode conversation is required."
                    )
                if uow.runtime_leases.get_by_session(session_id):
                    raise ConflictError("Cannot replace an in-flight connection.")
                return NativeConnection(
                    row.active_lease_id, row.external_session_id, port, secret
                )

        self._connections[session_id] = await self._tx.run(authorize)
        self.notify_new_work()

    def native_connection_for(self, session_id: int) -> NativeConnection | None:
        return self._connections.get(session_id)

    def disconnect_native(self, session_id: int) -> None:
        self._connections.pop(session_id, None)

    def notify_session_closed(self, session_id: int) -> None:
        """Close runtime & revoke managed runtime tickets for a closed/deleted AgentSession."""
        if self._loop is not None and not self._loop.is_closed():

            def _schedule() -> None:
                self.disconnect_native(session_id)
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
        self._drained = False
        self._loop = asyncio.get_running_loop()
        self._wakeup_event = asyncio.Event()
        self._settlement_event = asyncio.Event()
        self._runner_task = asyncio.create_task(self._poll_loop())
        self._monitor_task = asyncio.create_task(self._monitor_loop())

    def begin_shutdown(self) -> None:
        self._closed = True
        if (
            self._loop is not None
            and not self._loop.is_closed()
            and self._wakeup_event is not None
        ):
            self._loop.call_soon_threadsafe(self._wakeup_event.set)

    async def aclose(self) -> None:
        if self._drained:
            return
        self.begin_shutdown()
        for bg in (self._runner_task, self._monitor_task):
            if bg is not None:
                if bg is self._monitor_task:
                    bg.cancel()
                try:
                    await bg
                except asyncio.CancelledError:
                    pass
        self._runner_task = None
        self._monitor_task = None
        if self._inflight:
            await asyncio.gather(*list(self._inflight), return_exceptions=True)

        def unstarted():
            with self._tx.read() as uow:
                return uow.delivery_tasks.unstarted_for_worker(self.worker_id)

        async with self._claim_lock:
            outstanding = await self._tx.run(unstarted)
            await self._return_unstarted(list(outstanding))
        self._connections.clear()
        for rt_id in list(self._runtime_tickets.keys()):
            entry = self._runtime_tickets.get(rt_id)
            if entry is not None:
                await self._drivers.close_session_runtime(
                    session_id=entry.session_id,
                    reason="orchestrator_shutdown",
                    callbacks=self._callbacks,
                )

        self._drained = True

    async def _poll_loop(self) -> None:
        assert self._wakeup_event is not None
        while not self._closed:
            self._wakeup_event.clear()
            try:
                claimed = await self.run_dispatch_cycle(limit=20)
                if self._closed:
                    await self._return_unstarted(claimed)
                    break
                for task in claimed:
                    coro_task = asyncio.create_task(self.execute_claimed_task(task))
                    self._inflight.add(coro_task)
                    coro_task.add_done_callback(self._inflight.discard)
            except Exception:
                logger.exception("DeliveryOrchestrator poll cycle failed")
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

    def _authorized_runtime_ticket(
        self, uow: UnitOfWork, runtime: _ManagedRuntimeTicket, now: int
    ) -> AccessTicket | None:
        ticket = uow.tickets.get_by_id(runtime.ticket_id)
        if (
            ticket is None
            or ticket.status is not TicketStatus.ACTIVE
            or ticket.ticket_origin is not TicketOrigin.MANAGED_RUNTIME
            or ticket.session_id != runtime.session_id
            or ticket.issued_by_runtime_id != runtime.runtime_instance_id
            or ticket.issued_by_actor != self.worker_id
            or ticket.expires_at_ms is None
            or ticket.expires_at_ms <= now
        ):
            return None
        return ticket

    def _extend_active_ticket(
        self, uow: UnitOfWork, ticket: AccessTicket, now: int
    ) -> bool:
        """The caller owns the validated, live runtime lease in this same transaction."""
        assert ticket.expires_at_ms is not None
        if (
            ticket.expires_at_ms - now
            > self._policy.runtime_ticket_refresh_margin_seconds * 1000
        ):
            return True
        return uow.tickets.extend_managed_runtime_ticket_expiry(
            ticket_id=ticket.ticket_id,
            expected_version=ticket.version,
            new_expires_at_ms=now + self._policy.runtime_ticket_ttl_seconds * 1000,
            now_ms=now,
        )

    def _read_owner(self, sid: int):
        with self._tx.read() as uow:
            session = uow.sessions.get_by_id(sid)
            return session, uow.agents.get_by_id(session.agent_id) if session else None

    def _heartbeat_runtime(
        self,
        snap: ActiveRuntimeSnapshot,
        runtime: _ManagedRuntimeTicket,
        busy: bool,
        expected: tuple[AgentSession, RegisteredAgent] | None,
    ) -> tuple[bool, bool]:
        """Fence one instance and claims. Returns (owns lease, needs draining)."""
        with self._tx.write() as uow:
            now = now_ms()
            until = now + max(200, self._policy.delivery_lease_ms)
            rt_id = runtime.runtime_instance_id
            lease = uow.runtime_leases.get_by_session(runtime.session_id)
            if (
                lease is None
                or lease.state is RuntimeLeaseState.CLOSING
                or lease.runtime_fingerprint != snap.runtime_fingerprint
                or snap.session_id != runtime.session_id
                or snap.agent_id != runtime.agent_id
                or not uow.runtime_leases.update_state_and_renew(
                    session_id=runtime.session_id,
                    runtime_instance_id=rt_id,
                    owner_worker_id=self.worker_id,
                    state=RuntimeLeaseState.ACTIVE if busy else RuntimeLeaseState.IDLE,
                    lease_expires_at_ms=until,
                    now_ms=now,
                    update_last_activity=busy,
                )
            ):
                return False, False
            for uid in snap.tracked_input_ids:
                task = uow.delivery_tasks.get_by_input_uuid(uid)
                if (
                    task
                    and task.status is DeliveryStatus.CLAIMED
                    and task.target_session_id == runtime.session_id
                    and task.claimed_by_runtime_id == rt_id
                    and task.claimed_by_worker_id == self.worker_id
                ):
                    uow.delivery_tasks.renew_lease(
                        delivery_id=task.delivery_id,
                        worker_id=self.worker_id,
                        expected_version=task.version,
                        new_lease_expires_at_ms=until,
                        now_ms=now,
                    )

            if not busy:
                return True, False
            if expected is None:
                return True, True
            session, agent = expected
            current = uow.sessions.get_by_id(session.session_id)
            env = uow.agents.get_by_id(agent.agent_id)
            if (
                not current
                or current.config_version != session.config_version
                or current.status is not AgentSessionStatus.ACTIVE
                or current.agent_id != agent.agent_id
                or not env
                or env.version != agent.version
                or env.status is not AgentStatus.ACTIVE
            ):
                return True, True
            active = self._authorized_runtime_ticket(uow, runtime, now)
            return True, active is None or not self._extend_active_ticket(
                uow, active, now
            )

    async def run_maintenance_tick(self) -> None:
        links = dict(self._connections)
        tickets = tuple(self._runtime_tickets.values())
        ids = tuple(set(links) | {tk.session_id for tk in tickets})

        def owners():
            with self._tx.read() as uow:
                sessions = uow.sessions.by_ids(ids)
                return sessions, uow.agents.by_ids(
                    tuple({s.agent_id for s in sessions.values()})
                )

        if ids:
            sessions, agents = await self._tx.run(owners)
            for sid, link in links.items():
                row = sessions.get(sid)
                if (
                    not row
                    or row.active_lease_id != link.lease_id
                    or (row.active_lease_expires_at_ms or 0) <= now_ms()
                ) and self._connections.get(sid) is link:
                    self.disconnect_native(sid)
        for rt_tk in tickets:
            rt_id = rt_tk.runtime_instance_id
            driver = self._find_driver_for_session(rt_tk.session_id)
            snap = (
                driver.get_active_runtime_state(session_id=rt_tk.session_id)
                if driver is not None
                else None
            )
            if snap is None or snap.runtime_instance_id != rt_id:
                continue

            is_busy = snap.busy or self._interactions.has_pending_for_runtime(rt_id)
            if rt_id in self._draining_runtimes and not is_busy:
                assert driver is not None
                await driver.close_session_runtime(
                    session_id=rt_tk.session_id,
                    reason="drain_rotation",
                    callbacks=self._callbacks,
                )
                continue

            assert driver is not None

            expected = None
            session = sessions.get(rt_tk.session_id)
            agent = agents.get(rt_tk.agent_id)
            if (
                is_busy
                and rt_id not in self._draining_runtimes
                and session
                and agent
                and session.agent_id == rt_tk.agent_id
                and self._fingerprint_for(driver, agent, session, rt_tk)
                == snap.runtime_fingerprint
            ):
                expected = (session, agent)
            keep, drain = await self._tx.run(
                partial(self._heartbeat_runtime, snap, rt_tk, is_busy, expected)
            )
            if self._runtime_tickets.get(rt_id) is not rt_tk:
                continue
            if drain:
                self._draining_runtimes.add(rt_id)
            if not keep:
                await driver.close_session_runtime(
                    session_id=rt_tk.session_id,
                    reason="lease_lost",
                    callbacks=self._callbacks,
                )

        # 2. Idle runtime reaping across all drivers
        for driver in self._drivers.list_drivers():
            await driver.reap_idle_runtimes(
                idle_ttl_seconds=float(self._policy.runtime_idle_ttl_seconds),
                callbacks=self._callbacks,
            )

        await self._tx.run(self._reclaim_expired)

    def _reclaim_expired(self) -> None:
        with self._tx.read() as uow:
            now = now_ms()
            expired = uow.delivery_tasks.has_expired_claims(now)
            orphaned = bool(uow.tickets.orphaned_runtime_ids(now))
        if expired:
            self._reap_expired_claimed_tasks()
        if orphaned:
            with self._tx.write() as uow:
                uow.tickets.revoke_orphaned_managed_runtime_tickets(now_ms=now_ms())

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
        lease_ms = max(200, self._policy.delivery_lease_ms)

        for agent_id in sorted(agent_ids):
            candidates: list[tuple[ActiveRuntimeSnapshot, AgentDriverPort]] = []
            for driver in self._drivers.list_drivers():
                for snap in driver.list_active_runtime_snapshots(agent_id=agent_id):
                    if (
                        snap.session_id in excluded
                        or snap.busy
                        or self._interactions.has_pending_for_runtime(
                            snap.runtime_instance_id
                        )
                    ):
                        continue
                    candidates.append((snap, driver))
            if not candidates:
                continue
            candidates.sort(key=lambda pair: pair[0].last_activity_monotonic)

            for snap, drv in candidates:
                if await self._tx.run(partial(self._reserve_eviction, snap, lease_ms)):
                    await drv.close_session_runtime(
                        session_id=snap.session_id,
                        reason="capacity_idle_lru_eviction",
                        callbacks=self._callbacks,
                    )
                    evicted_total += 1
                    break

        return evicted_total

    def _reserve_eviction(self, snap: ActiveRuntimeSnapshot, lease_ms: int) -> bool:
        with self._tx.write() as uow:
            now = now_ms()
            if uow.delivery_tasks.count_active_claimed_for_session(
                session_id=snap.session_id, now_ms=now
            ):
                return False
            return uow.runtime_leases.update_state_and_renew(
                session_id=snap.session_id,
                runtime_instance_id=snap.runtime_instance_id,
                owner_worker_id=self.worker_id,
                state=RuntimeLeaseState.CLOSING,
                lease_expires_at_ms=now + lease_ms,
                now_ms=now,
                update_last_activity=False,
            )

    async def run_dispatch_cycle(self, *, limit: int = 20) -> list[DeliveryTask]:
        """Claim available tasks; if any agent hit `max_live_sessions`, evict one idle LRU runtime outside DB lock and retry claim."""
        async with self._claim_lock:
            claimed, eviction_agents = await self._claim_available_tasks_with_evictions(
                limit=limit
            )
            if eviction_agents:
                evicted = await self._try_evict_idle_runtimes_for_agents(
                    eviction_agents,
                    exclude_session_ids={t.target_session_id for t in claimed},
                )
                if evicted > 0 and len(claimed) < limit:
                    more, _ = await self._claim_available_tasks_with_evictions(
                        limit=limit - len(claimed)
                    )
                    claimed.extend(more)
            return claimed

    def _has_pending_dispatch(self) -> bool:
        with self._tx.read() as uow:
            return uow.delivery_tasks.has_pending_dispatch(self.worker_id)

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

            has_local_inflight = (
                self._claim_lock.locked()
                or bool(self._inflight)
                or any(
                    (snap := d.get_active_runtime_state(session_id=rt_tk.session_id))
                    is not None
                    and snap.busy
                    for rt_tk in list(self._runtime_tickets.values())
                    for d in self._drivers.list_drivers()
                )
            )
            if not has_local_inflight:
                # A closing driver removes the process snapshot before settling its last
                # external input. The durable claim still belongs to this worker.
                if not await self._tx.run(self._has_pending_dispatch):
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

    def _reap_expired_claimed_tasks(self) -> int:
        handled = 0
        with self._tx.write() as uow:
            t_now = now_ms()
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

    def _reserve_cold_runtime_in_tx(
        self,
        uow: UnitOfWork,
        *,
        offer: _RuntimeOffer,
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

        proposed = offer.proposed_ticket
        if proposed is None or not offer.fingerprint or not offer.secret_hash:
            return None, None, None, False
        desired_fp = offer.fingerprint
        new_rt_id = proposed.runtime_instance_id
        ticket_id = proposed.ticket_id
        secret_hash = offer.secret_hash
        lease_ms = max(200, self._policy.delivery_lease_ms)
        ttl_ms = self._policy.runtime_ticket_ttl_seconds * 1000
        expires_at = t_now + ttl_ms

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

        rt_tk = proposed
        launch_ctx = _RuntimeLaunchContext(
            session_id=session.session_id,
            agent_id=agent.agent_id,
            expected_agent_env_fingerprint=agent.runtime_environment_fingerprint(),
            expected_workspace_root=session.workspace_root,
            owner_worker_id=self.worker_id,
            native_connection=offer.connection,
        )
        return new_rt_id, rt_tk, launch_ctx, False

    def _ready(
        self, after: tuple[int, int], unavailable: tuple[int, ...]
    ) -> tuple[tuple[int, DeliveryTask], ...]:
        with self._tx.read() as uow:
            expired = uow.delivery_tasks.has_expired_claims(now_ms())
        if expired:
            self._reap_expired_claimed_tasks()
        with self._tx.read() as uow:
            return uow.delivery_tasks.ready_heads(
                now_ms=now_ms(),
                after=after,
                limit=500,
                worker_id=self.worker_id,
                unavailable=unavailable,
            )

    def _unavailable_sessions(self) -> tuple[int, ...]:
        blocked = set()
        for runtime in self._runtime_tickets.values():
            driver = self._find_driver_for_session(runtime.session_id)
            if not driver:
                continue
            snap = driver.get_active_runtime_state(session_id=runtime.session_id)
            if (
                snap
                and snap.runtime_instance_id == runtime.runtime_instance_id
                and (
                    snap.busy
                    or self._interactions.has_pending_for_runtime(
                        runtime.runtime_instance_id
                    )
                )
                and not (
                    driver.capabilities.supports_mid_turn_input
                    and snap.supports_mid_turn_now
                )
            ):
                blocked.add(runtime.session_id)
        return tuple(blocked)

    def _plan_claims(
        self, heads: tuple[tuple[int, DeliveryTask], ...]
    ) -> list[_ClaimPlan]:
        plans = []
        with self._tx.read() as uow:
            sessions = uow.sessions.by_ids(
                tuple({task.target_session_id for _, task in heads})
            )
            agents = uow.agents.by_ids(tuple({s.agent_id for s in sessions.values()}))
            chats = uow.chats.by_ids(
                tuple({t.chat_id for _, t in heads if t.chat_id is not None})
            )
            epochs = tuple(
                {
                    (t.target_member_id, t.joined_after_sequence)
                    for _, t in heads
                    if t.target_member_id is not None
                    and t.joined_after_sequence is not None
                    and t.frozen_message_ids is None
                }
            )
            members = uow.members.by_ids(tuple(mid for mid, _ in epochs))
            states = uow.delivery_states.for_epochs(epochs)
            for priority, task in heads:
                cursor = (priority, task.target_session_id)
                session = sessions.get(task.target_session_id)
                agent = agents.get(session.agent_id) if session else None
                chat = chats.get(task.chat_id) if task.chat_id is not None else None
                floor = None
                member_version = None
                page = None
                if (
                    session
                    and agent
                    and chat
                    and task.delivery_kind is DeliveryKind.CHAT_MESSAGES
                    and task.frozen_message_ids is None
                ):
                    assert (
                        task.target_member_id is not None
                        and task.joined_after_sequence is not None
                    )
                    member = members.get(task.target_member_id)
                    state = states.get(
                        (task.target_member_id, task.joined_after_sequence)
                    )
                    if (
                        member
                        and state
                        and member.chat_id == chat.chat_id == state.chat_id
                        and member.session_id
                        == task.target_session_id
                        == state.session_id
                        and member.joined_after_sequence == task.joined_after_sequence
                        and member.status is MemberStatus.ACTIVE
                        and chat.status is ChatStatus.ACTIVE
                    ):
                        member_version = member.version
                        floor = page_floor(uow, task, member, state)
                        page = self._pages.prepare(
                            uow,
                            cand=task,
                            chat=chat,
                            member=member,
                            session=session,
                            agent=agent,
                            after_floor=floor,
                            t_now=now_ms(),
                        )
                plans.append(
                    _ClaimPlan(
                        cursor, task, session, agent, chat, floor, page, member_version
                    )
                )
        return plans

    def _runtime_offer(self, plan: _ClaimPlan) -> _RuntimeOffer:
        """All live driver state and secret-dependent fingerprints stay on the owning loop."""
        agent, session = plan.agent, plan.session
        if agent is None or session is None:
            return _RuntimeOffer(None)
        driver = self._drivers.get(agent.driver_kind)
        if driver is None:
            return _RuntimeOffer(None)
        caps = driver.capabilities
        if agent.wakeup_mode is not AgentWakeupMode.SDK_DRIVER:
            return _RuntimeOffer(caps)
        sid = session.session_id
        connection = self._connections.get(sid)
        if connection and (
            connection.lease_id != session.active_lease_id
            or (session.active_lease_expires_at_ms or 0) <= now_ms()
        ):
            self.disconnect_native(sid)
            connection = None
        snap = driver.get_active_runtime_state(session_id=sid)
        busy = bool(
            snap
            and (
                snap.busy
                or self._interactions.has_pending_for_runtime(snap.runtime_instance_id)
            )
        )
        warm = None
        if snap:
            ticket = self._runtime_tickets.get(snap.runtime_instance_id)
            if ticket and snap.runtime_instance_id not in self._draining_runtimes:
                desired = self._fingerprint_for(driver, agent, session, ticket)
                if desired == snap.runtime_fingerprint:
                    warm = ticket
                else:
                    self._draining_runtimes.add(snap.runtime_instance_id)
            if busy:
                return _RuntimeOffer(caps, connection, snap, True, warm_ticket=warm)
        tk_id = f"tk_rt_{uuid.uuid4().hex[:20]}"
        bearer, secret_hash = mint_bearer_token(tk_id)
        proposed = _ManagedRuntimeTicket(
            f"rt_{uuid.uuid4().hex[:20]}", tk_id, bearer, sid, agent.agent_id
        )
        return _RuntimeOffer(
            caps,
            connection,
            snap,
            warm_ticket=warm,
            proposed_ticket=proposed,
            secret_hash=secret_hash,
            fingerprint=self._fingerprint_for(driver, agent, session, proposed),
        )

    def _fingerprint_for(
        self,
        driver: AgentDriverPort,
        agent: RegisteredAgent,
        session: AgentSession,
        ticket: _ManagedRuntimeTicket,
    ) -> str | None:
        try:
            return self._compute_probe_fingerprint(
                driver=driver,
                agent=agent,
                session=session,
                mcp_spec=self._build_mcp_endpoint_spec(
                    agent=agent, bearer_token=ticket.bearer_token
                ),
                runtime_instance_id=ticket.runtime_instance_id,
            )
        except Exception:
            return None

    async def claim_available_tasks(self, *, limit: int = 20) -> list[DeliveryTask]:
        async with self._claim_lock:
            claimed, _ = await self._claim_available_tasks_with_evictions(limit=limit)
            return claimed

    async def _claim_available_tasks_with_evictions(
        self, *, limit: int
    ) -> tuple[list[DeliveryTask], set[int]]:
        if limit <= 0:
            raise ValueError("Claim limit must be positive.")
        if self._closed:
            return [], set()
        heads = await self._tx.run(
            partial(self._ready, self._cursor, self._unavailable_sessions())
        )
        claimed = []
        evictions = set()
        try:
            start = 0
            # Plan only the open slots. Grow the scan when blocked recipients
            # would otherwise cause a write transaction per rejected head.
            width = min(32, limit)
            while start < len(heads):
                if self._closed:
                    await self._return_unstarted(claimed)
                    return [], set()
                if len(claimed) >= limit:
                    break
                batch = heads[start : start + width]
                start += len(batch)
                plans = await self._tx.run(partial(self._plan_claims, batch))
                offers = {}
                for plan in plans:
                    if plan.task.target_session_id not in offers:
                        offers[plan.task.target_session_id] = self._runtime_offer(plan)
                commit = asyncio.create_task(
                    self._tx.run(
                        partial(self._claim_plans, plans, offers, limit - len(claimed))
                    )
                )
                interrupted = False
                while not commit.done():
                    try:
                        await asyncio.shield(commit)
                    except asyncio.CancelledError:
                        interrupted = True
                result = commit.result()
                self._cursor = result.cursor
                evictions.update(result.evictions)
                for ticket, ctx in result.reservations:
                    self._runtime_tickets[ticket.runtime_instance_id] = ticket
                    self._launch_contexts[ticket.runtime_instance_id] = ctx
                claimed.extend(result.tasks)
                remaining = limit - len(claimed)
                width = min(
                    32, remaining if result.tasks else max(remaining, width * 2)
                )
                if interrupted:
                    raise asyncio.CancelledError
                if self._closed:
                    await self._return_unstarted(claimed)
                    return [], set()
        except BaseException:
            # A later page must not strand the already committed earlier pages.
            if claimed:
                cleanup = asyncio.create_task(self._return_unstarted(claimed))
                while not cleanup.done():
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        continue
                cleanup.result()
            raise
        if len(heads) < 500 and len(claimed) < limit:
            self._cursor = (0, 0)
        return claimed, evictions

    async def _return_unstarted(self, tasks: list[DeliveryTask]) -> None:
        for task in tasks:
            await self._yield_unstarted_claimed_task(task)
            await self._release_if_reserved_and_unstarted(task)

    def _claim_plans(
        self, plans: list[_ClaimPlan], offers: dict[int, _RuntimeOffer], limit: int
    ) -> _ClaimResult:
        claimed_list: list[DeliveryTask] = []
        eviction_agents: set[int] = set()
        reserved_in_tx = []
        cursor = plans[0].cursor
        with self._tx.write() as uow:
            sessions = uow.sessions.by_ids(tuple(offers))
            agents = uow.agents.by_ids(tuple({s.agent_id for s in sessions.values()}))
            chats = uow.chats.by_ids(
                tuple({p.task.chat_id for p in plans if p.task.chat_id is not None})
            )
            for plan in plans:
                if len(claimed_list) >= limit:
                    break
                cursor = plan.cursor
                cand = plan.task
                t_now = now_ms()
                current = uow.delivery_tasks.get_by_id(cand.delivery_id)
                if (
                    current is None
                    or current.version != cand.version
                    or current.status
                    not in (DeliveryStatus.PENDING, DeliveryStatus.RETRY_WAIT)
                    or (current.available_at_ms or 0) > t_now
                ):
                    continue
                session = sessions.get(cand.target_session_id)
                offer = offers[cand.target_session_id]
                if session is None or session.status is not AgentSessionStatus.ACTIVE:
                    uow.delivery_tasks.mark_cancelled(
                        delivery_id=cand.delivery_id,
                        reason="session_inactive",
                        expected_version=cand.version,
                        now_ms=t_now,
                    )
                    continue
                agent = agents.get(session.agent_id)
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
                    chat = chats.get(cand.chat_id)
                    if chat is None or chat.status is not ChatStatus.ACTIVE:
                        uow.delivery_tasks.mark_cancelled(
                            delivery_id=cand.delivery_id,
                            reason="chat_not_active",
                            expected_version=cand.version,
                            now_ms=t_now,
                        )
                        continue

                if (
                    not plan.agent
                    or not plan.session
                    or agent.version != plan.agent.version
                    or session.version != plan.session.version
                ):
                    continue
                caps = offer.capabilities
                if caps is None or (
                    agent.wakeup_mode is AgentWakeupMode.SDK_DRIVER
                    and not caps.supports_managed_execution
                ):
                    uow.delivery_tasks.mark_cancelled(
                        delivery_id=cand.delivery_id,
                        reason="driver_unavailable",
                        expected_version=cand.version,
                        now_ms=t_now,
                    )
                    continue
                if agent.wakeup_mode is AgentWakeupMode.SDK_DRIVER:
                    connection = offer.connection
                    if (
                        session.active_lease_id
                        and (session.active_lease_expires_at_ms or 0) > t_now
                        and not connection
                    ):
                        continue
                    lease = uow.runtime_leases.get_by_session(session.session_id)
                    if lease is not None and lease.lease_expires_at_ms > t_now:
                        if lease.owner_worker_id != self.worker_id:
                            continue
                        if lease.state is RuntimeLeaseState.CLOSING:
                            continue

                rt_snap = offer.snapshot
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
                    is_busy = db_active_claimed > 0 or offer.busy
                    rt_healthy = bool(
                        offer.warm_ticket
                        and lease
                        and lease.lease_expires_at_ms > t_now
                        and lease.runtime_instance_id
                        == offer.warm_ticket.runtime_instance_id
                        and self._authorized_runtime_ticket(
                            uow, offer.warm_ticket, t_now
                        )
                    )
                    if is_busy:
                        if not (
                            caps.supports_mid_turn_input
                            and rt_snap is not None
                            and rt_healthy
                            and rt_snap.supports_mid_turn_now
                            and cand.delivery_kind is DeliveryKind.CHAT_MESSAGES
                            and cand.delivery_timing is DeliveryTiming.NEXT
                        ):
                            continue
                        in_flight_cap = min(
                            caps.max_in_flight_inputs,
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
                        if session.external_session_id:
                            from multi_agent_mcp.application.registry.native_identity import (
                                NativeConversationIndex,
                            )

                            claims = NativeConversationIndex(
                                uow,
                                agent.native_conversation_namespace(),
                                external_id=session.external_session_id,
                            ).matches(session.external_session_id)
                            if (
                                len(claims) != 1
                                or claims[0].session_id != session.session_id
                            ):
                                # A pre-existing split identity may not acquire a second writer.
                                continue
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

                    cand = reconcile_read_page(uow, cand, member, t_now)
                    if cand is None:
                        continue
                    if cand.frozen_message_ids is None:
                        if (
                            plan.chat is None
                            or member.version != plan.member_version
                            or plan.chat.title != chat.title
                            or plan.chat.history_visibility != chat.history_visibility
                            or page_floor(uow, cand, member, d_state) != plan.floor
                        ):
                            continue
                        if plan.page is None:
                            uow.delivery_tasks.mark_cancelled(
                                delivery_id=cand.delivery_id,
                                reason="already_delivered_or_read",
                                expected_version=cand.version,
                                now_ms=t_now,
                            )
                            continue
                        if (
                            allow_mid_turn_append
                            and plan.page.timing is DeliveryTiming.LATER
                        ):
                            if cand.delivery_timing is not DeliveryTiming.LATER:
                                uow.delivery_tasks.update_pending_timing(
                                    delivery_id=cand.delivery_id,
                                    delivery_timing=DeliveryTiming.LATER,
                                    expected_version=cand.version,
                                    now_ms=t_now,
                                )
                            continue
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

                rt_id = warm_reuse_rt_id
                pair = None
                if needs_cold_reservation:
                    rt_id, ticket, launch, full = self._reserve_cold_runtime_in_tx(
                        uow, offer=offer, agent=agent, session=session, t_now=t_now
                    )
                    if full:
                        eviction_agents.add(agent.agent_id)
                        continue
                    if ticket and launch:
                        pair = (ticket, launch)
                page = plan.page
                uid = (
                    cand.input_uuid
                    if agent.wakeup_mode is AgentWakeupMode.HTTP_PUSH
                    else None
                )
                claimed = uow.delivery_tasks.claim_task(
                    delivery_id=cand.delivery_id,
                    worker_id=self.worker_id,
                    claimed_by_runtime_id=rt_id,
                    input_uuid=uid or f"in_{uuid.uuid4().hex[:24]}",
                    lease_expires_at_ms=t_now + self._policy.delivery_lease_ms,
                    expected_version=cand.version,
                    now_ms=t_now,
                    delivery_timing=page.timing if page else cand.delivery_timing,
                    batch_origin_sequence=page.origin if page else None,
                    batch_end_sequence=page.end if page else None,
                    frozen_end_sequence=page.frozen_end if page else None,
                    frozen_page_index=page.index if page else None,
                    frozen_total_pages=page.total if page else None,
                    frozen_has_more_pages=page.more if page else False,
                    frozen_message_ids=page.ids if page else None,
                    continuation_task=page.continuation if page else None,
                )
                if claimed is None:
                    raise ConflictError("Claim was modified during reservation.")
                if pair:
                    reserved_in_tx.append(pair)
                claimed_list.append(claimed)
        return _ClaimResult(
            tuple(claimed_list),
            tuple(reserved_in_tx),
            frozenset(eviction_agents),
            cursor,
        )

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
        await self._interactions.close_runtime(runtime_instance_id)
        self._runtime_tickets.pop(runtime_instance_id, None)
        self._launch_contexts.pop(runtime_instance_id, None)
        self._draining_runtimes.discard(runtime_instance_id)
        await self._tx.run(
            partial(self._release_runtime, session_id, runtime_instance_id)
        )

    def _release_runtime(self, session_id: int, runtime_instance_id: str) -> None:
        with self._tx.write() as uow:
            uow.tickets.revoke_for_runtime(
                runtime_instance_id=runtime_instance_id, now_ms=now_ms()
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

        def load_page():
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
                    return None
                frozen_ids = task.frozen_message_ids or ()
                page_msgs = uow.messages.get_by_ids(
                    chat_id=chat.chat_id, message_ids=frozen_ids
                )
                if (
                    not page_msgs
                    or member.session_id != task.target_session_id
                    or d_state.session_id != task.target_session_id
                    or any(m.sender_member_id == member.member_id for m in page_msgs)
                    or tuple(m.message_id for m in page_msgs) != frozen_ids
                ):
                    return None
                min_vis = self._visibility.min_visible_sequence(
                    chat=chat, member=member
                )
                views = VisibleMessageProjector.project_many(
                    uow, messages=page_msgs, min_visible_sequence=min_vis
                )
                return chat, session, agent, views

        page = await self._tx.run(load_page)
        if page is None:
            await self._cancel_claimed_task_and_release_reserved(
                task, reason="session_agent_or_epoch_inactive"
            )
            return
        chat, session, agent, views = page
        webhook_payload = DeliveryEnvelopeBuilder.build_chat_messages_webhook_payload(
            delivery_id=task.delivery_id,
            chat=chat,
            views=views,
            page_index=task.frozen_page_index,
            total_pages=task.frozen_total_pages,
            has_more_pages=task.frozen_has_more_pages,
        )
        prompt_text = DeliveryEnvelopeBuilder.render_chat_messages_prompt(
            chat=chat,
            views=views,
            page_index=task.frozen_page_index,
            total_pages=task.frozen_total_pages,
            has_more_pages=task.frozen_has_more_pages,
        )

        if len(prompt_text) > _SINGLE_MESSAGE_HARD_MAX_CHARS:
            err = DomainError(
                DomainErrorCode.ENVELOPE_BUDGET_EXCEEDED,
                f"Rendered delivery prompt length ({len(prompt_text)} chars) exceeds hard limit ({_SINGLE_MESSAGE_HARD_MAX_CHARS}).",
            )
            await self._release_if_reserved_and_unstarted(task)
            await self._handle_submit_failure(task, agent=agent, exc=err)
            self.notify_new_work()
            return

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

        def load_invitation():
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
                    return None
                return chat, inv, session, agent

        selected = await self._tx.run(load_invitation)
        if selected is None:
            await self._cancel_claimed_task_and_release_reserved(
                task, reason="invitation_or_session_unavailable"
            )
            return
        chat, inv, session, agent = selected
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
            await self._handle_submit_failure(task, agent=agent, exc=err)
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

        def load_approval():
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
                    return None
                return req, session, agent

        selected = await self._tx.run(load_approval)
        if selected is None:
            await self._cancel_claimed_task_and_release_reserved(
                task, reason="approval_or_session_unavailable"
            )
            return
        req, session, agent = selected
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
        await self._cancel_claimed_task(task, reason=reason)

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
        introduction = None
        if task.delivery_kind in (
            DeliveryKind.CHAT_MESSAGES,
            DeliveryKind.GROUP_INVITATION,
        ):
            introduction = AgentIntroduction.for_delivery(
                session, agent, task.introduction_json
            )
            if introduction:
                context = introduction.content(session)
                webhook_payload = {**webhook_payload, "agent_context": context}
                prompt_text = (
                    DeliveryEnvelopeBuilder.render_introduction(context) + prompt_text
                )
                if len(prompt_text) > _SINGLE_MESSAGE_HARD_MAX_CHARS:
                    await self._release_if_reserved_and_unstarted(task)
                    await self._handle_submit_failure(
                        task,
                        agent=agent,
                        exc=DomainError(
                            DomainErrorCode.ENVELOPE_BUDGET_EXCEEDED,
                            "Introduction and message exceed delivery size limit.",
                        ),
                    )
                    return
        callbacks = _OrchestratorCallbacks(self, introduction)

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
                        and not existing_snap.tracked_input_ids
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
                            supported_kinds=driver.capabilities.interaction_kinds,
                        )
                    )
                except Exception as exc:
                    await self._release_if_reserved_and_unstarted(task)
                    await self._handle_submit_failure(task, agent=agent, exc=exc)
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
                    native_connection=self._launch_contexts[rt_id].native_connection,
                    runtime_instance_id=rt_id,
                )

                try:
                    ack = await driver.submit_input(submission, callbacks=callbacks)
                except _CancelledBeforeDispatch:
                    await self._release_if_reserved_and_unstarted(task)
                    return
                except RuntimeDispatchYieldedError as yielded:
                    snap_after = driver.get_active_runtime_state(
                        session_id=session.session_id
                    )
                    if snap_after is None or snap_after.runtime_instance_id != rt_id:
                        await self._release_unstarted_runtime_credentials(
                            session_id=session.session_id,
                            runtime_instance_id=rt_id,
                        )
                    await self._yield_unstarted_claimed_task(
                        task, external_owner=yielded.stage == "external_owner"
                    )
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
                    await self._handle_submit_failure(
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
                    persisted = await self._on_execution_outcome(ack.immediate_outcome)
                    if (
                        submission.native_connection
                        and submission.input_id in persisted
                    ):
                        await self._on_runtime_closed(
                            session_id=session.session_id,
                            runtime_instance_id=rt_id,
                            reason="native_queue_accepted",
                        )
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
            ack = await driver.submit_input(submission, callbacks=callbacks)
        except _CancelledBeforeDispatch:
            self._http_launch_contexts.pop(task.delivery_id, None)
            return
        except RuntimeDispatchYieldedError:
            self._http_launch_contexts.pop(task.delivery_id, None)
            await self._yield_unstarted_claimed_task(task)
            return
        except Exception as exc:
            self._http_launch_contexts.pop(task.delivery_id, None)
            await self._handle_submit_failure(task, agent=agent, exc=exc)
            return

        if ack.immediate_outcome is not None:
            self._http_launch_contexts.pop(task.delivery_id, None)
            await self._on_execution_outcome(ack.immediate_outcome)

    async def _on_before_external_dispatch(
        self,
        *,
        introduction: AgentIntroduction | None,
        session_id: int,
        runtime_instance_id: str | None,
        delivery_id: str,
        input_id: str,
    ) -> int:
        """Write-Ahead commitment inside BEGIN IMMEDIATE BEFORE any stdin write or HTTP POST."""
        if self._closed:
            raise RuntimeDispatchYieldedError(
                "Shutting down before dispatch.", stage="shutdown"
            )
        rt_tk = (
            self._runtime_tickets.get(runtime_instance_id)
            if runtime_instance_id
            else None
        )
        launch = (
            self._launch_contexts.get(runtime_instance_id)
            if runtime_instance_id
            else None
        )
        expected = None
        desired_fingerprint = None
        if rt_tk:
            session, agent = await self._tx.run(partial(self._read_owner, session_id))
            if session and agent:
                expected = (session, agent)
                desired_fingerprint = self._fingerprint_for(
                    self._drivers.require(agent.driver_kind), agent, session, rt_tk
                )
        draining = runtime_instance_id in self._draining_runtimes
        connection = self._connections.get(session_id)

        def check_and_record() -> int | _CancelledBeforeDispatch:

            lease_ms = max(200, self._policy.delivery_lease_ms)
            with self._tx.write() as uow:
                t_now = now_ms()
                task = uow.delivery_tasks.get_by_id(delivery_id)
                if (
                    task is None
                    or task.target_session_id != session_id
                    or task.claimed_by_runtime_id != runtime_instance_id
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
                    uow.agents.get_by_id(session.agent_id)
                    if session is not None
                    else None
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
                    return _CancelledBeforeDispatch(
                        task.chat_id, "target_inactive_before_dispatch"
                    )

                if task.delivery_kind is DeliveryKind.APPROVAL_RESULT:
                    assert task.approval_request_id is not None
                    req = uow.approvals.get_by_id(task.approval_request_id)
                    if (
                        req is None
                        or req.status not in _TERMINAL_NOTIFY_APPROVAL_STATUSES
                    ):
                        uow.delivery_tasks.mark_cancelled(
                            delivery_id=task.delivery_id,
                            reason="approval_not_terminal",
                            expected_version=task.version,
                            now_ms=t_now,
                        )
                        return _CancelledBeforeDispatch(
                            task.chat_id, "approval_not_terminal"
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
                        return _CancelledBeforeDispatch(
                            task.chat_id, "target_inactive_before_dispatch"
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
                            or member.joined_after_sequence
                            != task.joined_after_sequence
                        ):
                            uow.delivery_tasks.mark_cancelled(
                                delivery_id=task.delivery_id,
                                reason="participation_epoch_expired",
                                expected_version=task.version,
                                now_ms=t_now,
                            )
                            return _CancelledBeforeDispatch(
                                task.chat_id, "participation_epoch_expired"
                            )
                        if reconcile_read_page(uow, task, member, t_now) is not task:
                            return _CancelledBeforeDispatch(
                                task.chat_id, "read_before_dispatch"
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
                            return _CancelledBeforeDispatch(
                                task.chat_id, "invitation_not_pending"
                            )

                if runtime_instance_id is not None:
                    if draining:
                        raise DriverExecutionError(
                            "Managed runtime is draining before dispatch.",
                            code=DomainErrorCode.RUNTIME_BUSY,
                            stage="runtime_draining",
                            retryable=True,
                        )
                    if rt_tk is None:
                        raise DriverExecutionError(
                            "Managed runtime ticket metadata missing before dispatch.",
                            code=DomainErrorCode.RUNTIME_BUSY,
                            stage="runtime_ticket_missing",
                            retryable=True,
                        )
                    live_tk = self._authorized_runtime_ticket(uow, rt_tk, t_now)
                    if live_tk is None:
                        raise DriverExecutionError(
                            "Managed runtime ticket revoked or expired before dispatch.",
                            code=DomainErrorCode.RUNTIME_BUSY,
                            stage="runtime_ticket_invalidated",
                            retryable=True,
                        )
                    link = launch.native_connection if launch else None
                    if link:
                        if (
                            connection is not link
                            or session.active_lease_id != link.lease_id
                            or (session.active_lease_expires_at_ms or 0) <= t_now
                            or session.external_session_id != link.external_session_id
                        ):
                            raise RuntimeDispatchYieldedError(
                                "Native owner changed.", stage="external_owner"
                            )
                    elif (
                        session.active_lease_id
                        and (session.active_lease_expires_at_ms or 0) > t_now
                    ):
                        raise RuntimeDispatchYieldedError(
                            "Conversation owned externally.", stage="external_owner"
                        )
                    # Config-at-dispatch-boundary check: abort pre-dispatch if session/agent config changed!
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
                    if (
                        expected is None
                        or session.config_version != expected[0].config_version
                        or agent.version != expected[1].version
                        or live_lease.runtime_fingerprint != desired_fingerprint
                    ):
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
                    if not ok_lease or not self._extend_active_ticket(
                        uow, live_tk, t_now
                    ):
                        raise DriverExecutionError(
                            "Session runtime lease ownership lost before dispatch.",
                            code=DomainErrorCode.RUNTIME_BUSY,
                            stage="runtime_lease_lost",
                            retryable=True,
                        )

                snapshot = task.introduction_json
                if snapshot is None and task.delivery_kind in (
                    DeliveryKind.CHAT_MESSAGES,
                    DeliveryKind.GROUP_INVITATION,
                ):
                    if introduction != AgentIntroduction.pending(session, agent):
                        raise RuntimeDispatchYieldedError(
                            "Identity changed before dispatch.",
                            stage="identity_changed",
                        )
                    if introduction:
                        uow.sessions.record_identity(
                            session, introduction.identity.digest
                        )
                    if agent.wakeup_mode is AgentWakeupMode.HTTP_PUSH:
                        snapshot = introduction.snapshot() if introduction else "null"
                updated = uow.delivery_tasks.mark_dispatching(
                    introduction_json=snapshot,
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

        try:
            result = await self._tx.run(check_and_record)
        except DriverExecutionError as exc:
            if runtime_instance_id and exc.stage in (
                "runtime_ticket_invalidated",
                "runtime_config_changed_pre_dispatch",
            ):
                self._draining_runtimes.add(runtime_instance_id)
            raise
        if isinstance(result, _CancelledBeforeDispatch):
            await self._emit_delivery_signal(result.chat_id)
            self._signal_settlement()
            self.notify_new_work()
            raise result
        if (
            launch
            and launch.native_connection
            and self._connections.get(session_id) is not connection
        ):
            raise DriverExecutionError(
                "External owner changed at dispatch.",
                stage="external_owner",
                retryable=False,
            )
        return result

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
        await self._tx.run(
            partial(
                self._bind_session.bind,
                session_id=session_id,
                external_session_id=external_session_id,
                delivery_id=delivery_id,
                worker_id=ctx.owner_worker_id,
                expected_agent_env_fingerprint=ctx.expected_agent_env_fingerprint,
                expected_workspace_root=ctx.expected_workspace_root,
            )
        )
        self._signal_settlement()
        self.notify_new_work()

    async def _on_input_receipt(self, receipt: RuntimeInputReceipt) -> bool:
        def persist():
            with self._tx.write() as uow:
                task = uow.delivery_tasks.get_by_input_uuid(receipt.input_id)
                if task and record_input(uow, task, self.worker_id, receipt, now_ms()):
                    return task
                return None

        try:
            task = await self._tx.run(persist)
            if task is None:
                return False
        except Exception:
            logger.exception(
                "Could not persist input evidence for %s", receipt.input_id
            )
            return False
        await self._emit_delivery_signal(task.chat_id)
        self.notify_new_work()
        return True

    async def _on_execution_outcome(
        self,
        outcome: RuntimeExecutionOutcome,
    ) -> frozenset[str]:
        """Persist-First per-input independent TX settlement (3-way DeliveryKind)."""
        persisted: set[str] = set()
        affected_chats: set[int] = set()
        for input_id in outcome.settled_input_ids:
            try:

                def settle(uid: str = input_id):
                    with self._tx.write() as uow:
                        return record_outcome(
                            uow,
                            self.worker_id,
                            outcome,
                            uid,
                            now_ms(),
                            self._secret_references.values(),
                        )

                chat_id = await self._tx.run(settle)
                if chat_id is not None:
                    affected_chats.add(chat_id)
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
                set(snap.tracked_input_ids) - persisted if snap is not None else set()
            )
            if (
                snap is not None
                and snap.runtime_instance_id == outcome.runtime_instance_id
                and not remaining_local
                and not snap.has_pending_server_request
                and not self._interactions.has_pending_for_runtime(
                    outcome.runtime_instance_id
                )
            ):

                def mark_idle():
                    with self._tx.write() as uow:
                        t_idle = now_ms()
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

                await self._tx.run(mark_idle)

        for cid in affected_chats:
            await self._emit_delivery_signal(cid)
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
        await self._interactions.close_runtime(runtime_instance_id)
        self._runtime_tickets.pop(runtime_instance_id, None)
        self._launch_contexts.pop(runtime_instance_id, None)
        self._draining_runtimes.discard(runtime_instance_id)
        try:
            await self._tx.run(
                partial(self._release_runtime, session_id, runtime_instance_id)
            )
        except Exception:
            logger.exception(
                "Failed to release runtime lease / revoke ticket on close for runtime_id=%s",
                runtime_instance_id,
            )
        self._signal_settlement()
        self.notify_new_work()

    async def _yield_unstarted_claimed_task(
        self, task: DeliveryTask, *, external_owner: bool = False
    ) -> None:
        """Atomically release a `claimed + not_started` task when appendability closes pre-dispatch."""
        assert task.input_uuid is not None

        def apply_transition():
            with self._tx.write() as uow:
                live = uow.delivery_tasks.get_by_id(task.delivery_id)
                if (
                    live is None
                    or live.status is not DeliveryStatus.CLAIMED
                    or live.input_uuid != task.input_uuid
                    or live.claimed_by_worker_id != self.worker_id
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
                    available_at_ms=now_ms() + 5000 if external_owner else None,
                )

        await self._tx.run(apply_transition)
        await self._emit_delivery_signal(task.chat_id)
        self._signal_settlement()

    async def _cancel_claimed_task(self, task: DeliveryTask, *, reason: str) -> None:
        def apply_transition():
            with self._tx.write() as uow:
                live = uow.delivery_tasks.get_by_id(task.delivery_id)
                if (
                    live is None
                    or live.status is not DeliveryStatus.CLAIMED
                    or live.input_uuid != task.input_uuid
                    or live.claimed_by_worker_id != self.worker_id
                ):
                    return
                uow.delivery_tasks.mark_cancelled(
                    delivery_id=live.delivery_id,
                    reason=reason,
                    expected_version=live.version,
                    now_ms=now_ms(),
                )

        await self._tx.run(apply_transition)
        await self._emit_delivery_signal(task.chat_id)

    async def _handle_submit_failure(
        self,
        task: DeliveryTask,
        *,
        agent: RegisteredAgent,
        exc: Exception,
        extra_secrets: Any = (),
    ) -> None:
        is_http = agent.wakeup_mode is AgentWakeupMode.HTTP_PUSH
        unknown = isinstance(exc, DeliveryOutcomeUnknownError)
        retry_allowed = (
            not unknown
            and (
                not isinstance(exc, DomainError)
                or isinstance(exc, DriverExecutionError)
            )
            and getattr(exc, "retryable", True) is True
        )
        secrets = (*self._secret_references.values(), *extra_secrets)

        def apply_transition() -> bool:
            diag = sanitize_diagnostic_error(
                str(exc),
                secret_values=secrets,
                stage=str(getattr(exc, "stage", "delivery")),
                code=exc.code.value
                if isinstance(exc, DomainError)
                else "delivery_error",
                retryable=retry_allowed,
            )
            with self._tx.write() as uow:
                live = uow.delivery_tasks.get_by_id(task.delivery_id)
                t_now = now_ms()
                if (
                    live is None
                    or live.status is not DeliveryStatus.CLAIMED
                    or live.input_uuid != task.input_uuid
                    or live.claimed_by_worker_id != self.worker_id
                    or live.claimed_by_runtime_id != task.claimed_by_runtime_id
                    or live.attempts != task.attempts
                    or (live.lease_expires_at_ms or 0) <= t_now
                ):
                    return False
                ambiguous = (
                    not is_http and live.dispatch_phase is DispatchPhase.DISPATCHING
                )
                retry = (
                    retry_allowed
                    and not ambiguous
                    and live.attempts < live.max_attempts
                )
                summary = replace(
                    diag,
                    code=DomainErrorCode.DELIVERY_OUTCOME_UNKNOWN.value
                    if ambiguous
                    else diag.code,
                    retryable=retry,
                )
                due = (
                    (
                        t_now
                        + min(
                            30_000,
                            self._retry_base_delay_ms
                            * (2 ** max(0, live.attempts - 1)),
                        )
                    )
                    if retry
                    else None
                )
                uow.delivery_tasks.mark_retry_or_dead_letter(
                    delivery_id=live.delivery_id,
                    next_status=DeliveryStatus.RETRY_WAIT
                    if retry
                    else DeliveryStatus.DEAD_LETTER,
                    available_at_ms=due,
                    last_error=canonical_json_str(summary.to_dict()),
                    expected_version=live.version,
                    now_ms=t_now,
                    delivery_guarantee=DeliveryGuarantee.PROCESS_STDIN_DISPATCHED
                    if ambiguous or unknown
                    else None,
                )
                return True

        if not await self._tx.run(apply_transition):
            return
        await self._emit_delivery_signal(task.chat_id)
        self._signal_settlement()
        self.notify_new_work()
