"""Read-only execution projection shared by the control plane and peer directory."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from time import monotonic

from multi_agent_mcp.application.common.caller import (
    CallerContext,
    ControlActor,
    OperatorContext,
    revalidate_live_operator,
    revalidate_live_ticket_and_lease,
)
from multi_agent_mcp.application.runtime_interaction import RuntimeInteractionService
from multi_agent_mcp.domain.canonical import now_ms
from multi_agent_mcp.domain.errors import PermissionDeniedError
from multi_agent_mcp.domain.model.agent import (
    AgentDriverKind,
    AgentSession,
    AgentSessionStatus,
    AgentStatus,
    AgentWakeupMode,
    RegisteredAgent,
    TransportKind,
    canonical_native_id,
)
from multi_agent_mcp.domain.model.delivery import (
    ActiveRuntimeSnapshot,
    ExecutionStatus,
    NativeConnection,
    NativeExecutionTarget,
    RuntimeLeaseState,
    SessionRuntimeLease,
)
from multi_agent_mcp.domain.model.project import ControlProject, ProjectScope
from multi_agent_mcp.domain.model.runtime_interaction import InteractionKind
from multi_agent_mcp.domain.ports.driver import AgentDriverRegistry
from multi_agent_mcp.domain.ports.repositories import TransactionManager, UnitOfWork

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ActivitySubject:
    session: AgentSession
    agent: RegisteredAgent
    lease: SessionRuntimeLease | None
    projects: tuple[ControlProject, ...]


@dataclass(frozen=True)
class ObservedSession:
    session: AgentSession
    agent: RegisteredAgent
    lease: SessionRuntimeLease | None
    snapshot: ActiveRuntimeSnapshot | None
    pending_count: int
    execution_status: ExecutionStatus
    projects: tuple[ControlProject, ...]


@dataclass(frozen=True, slots=True)
class ObservedPage:
    items: tuple[ObservedSession, ...]
    has_more: bool


@dataclass(frozen=True)
class _ProbeKey:
    session_id: int
    version: int
    agent_id: int
    agent_version: int
    namespace: str
    native_id: str
    lease_id: str | None
    connection_id: int | None
    connection_expires_at_ms: int | None


class ExecutionStatusService:
    """Runs on the server loop. Only external, independently owned observations are coalesced."""

    def __init__(
        self,
        *,
        tx: TransactionManager,
        drivers: AgentDriverRegistry,
        interactions: RuntimeInteractionService,
        connection: Callable[[int], NativeConnection | None],
    ):
        self._tx = tx
        self._drivers = drivers
        self._interactions = interactions
        self._connection = connection
        self._cache: dict[_ProbeKey, tuple[float, ExecutionStatus]] = {}
        self._pending: dict[
            _ProbeKey, asyncio.Task[dict[_ProbeKey, ExecutionStatus]]
        ] = {}
        self._slots = asyncio.Semaphore(6)
        self._closed = False

        self._owner_loop: asyncio.AbstractEventLoop | None = None

    def bind_event_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._owner_loop = loop

    @staticmethod
    def direct_peer(
        uow: UnitOfWork, chat_id: int, reader_id: int
    ) -> ActivitySubject | None:
        """Build an authorized direct-peer snapshot in the same read transaction."""
        members = uow.members.list_by_chat(chat_id=chat_id, active_only=True)
        if len(members) != 2 or not any(m.session_id == reader_id for m in members):
            return None
        peer_id = next(m.session_id for m in members if m.session_id != reader_id)
        session = uow.sessions.get_by_id(peer_id)
        if (
            session is None
            or not session.discoverable
            or session.status is not AgentSessionStatus.ACTIVE
        ):
            return None
        agent = uow.agents.get_by_id(session.agent_id)
        if agent is None or agent.status is not AgentStatus.ACTIVE:
            return None
        return ActivitySubject(
            session, agent, uow.runtime_leases.get_by_session(peer_id), ()
        )

    def peek(self, subject: ActivitySubject) -> ExecutionStatus | None:
        """No external probes, no loop crossing and no synthetic activity on a miss."""
        if self._closed or self._owner_loop is not asyncio.get_running_loop():
            return None
        snapshot, source = self._source(subject)
        if isinstance(source, NativeExecutionTarget):
            cached = self._cache.get(self._key(subject, source))
            if not cached or cached[0] <= monotonic():
                return None
            source = cached[1]
        elif snapshot is None:
            return None
        return None if source is ExecutionStatus.UNKNOWN else source

    async def aclose(self) -> None:
        self._closed = True
        tasks = set(self._pending.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._cache.clear()
        self._pending.clear()

    async def page(
        self,
        *,
        caller: CallerContext | ControlActor,
        keyword: str | None = None,
        after_id: int = 0,
        limit: int = 50,
        agent_id: int | None = None,
        enrollment_id: str | None = None,
        discoverable_only: bool = False,
        active_only: bool = True,
        project_scope: ProjectScope | None = None,
        recent: bool = False,
    ) -> ObservedPage:
        peer = isinstance(caller, CallerContext)
        if recent and (not peer or after_id):
            raise PermissionDeniedError(
                "Recent contacts require a collaborating caller and no cursor."
            )
        if peer and project_scope is not None and project_scope.mode != "project":
            raise PermissionDeniedError(
                "Agent discovery can filter by one public project only."
            )

        def load() -> tuple[list[ActivitySubject], bool]:
            with self._tx.read() as uow:
                if isinstance(caller, CallerContext):
                    revalidate_live_ticket_and_lease(
                        uow,
                        ticket_id=caller.ticket.ticket_id,
                        required_tool="collab_query:agents",
                        current_ms=now_ms(),
                    )
                elif isinstance(caller, OperatorContext):
                    revalidate_live_operator(
                        uow, credential_id=caller.credential.credential_id
                    )
                if project_scope is not None and project_scope.project_id is not None:
                    uow.projects.require(project_scope.project_id)
                rows = uow.sessions.list_sessions(
                    project_scope=project_scope,
                    agent_id=agent_id,
                    enrollment_id=enrollment_id,
                    discoverable_only=peer or discoverable_only,
                    active_only=peer or active_only,
                    keyword=keyword,
                    after_id=after_id,
                    recent_for=caller.principal
                    if recent and isinstance(caller, CallerContext)
                    else None,
                    limit=limit if recent else limit + 1,
                )
                more = len(rows) > limit
                rows = rows[:limit]
                affiliations = (
                    uow.projects.affiliations(
                        "session", tuple(s.session_id for s in rows)
                    )
                    if project_scope is not None and not peer
                    else None
                )
                entries = []
                agents = uow.agents.by_ids(tuple({s.agent_id for s in rows}))
                leases = uow.runtime_leases.by_session_ids(
                    tuple(s.session_id for s in rows)
                )
                for row in rows:
                    entries.append(
                        ActivitySubject(
                            row,
                            agents[row.agent_id],
                            leases.get(row.session_id),
                            tuple(affiliations[row.session_id])
                            if affiliations is not None
                            else (),
                        )
                    )
                return entries, more

        entries, more = await self._tx.run(load)
        targets = {}
        for entry in entries:
            _, source = self._source(entry)
            if isinstance(source, NativeExecutionTarget):
                targets[self._key(entry, source)] = (entry.agent, source)
        results = {}
        if targets:
            results, waited = await self._observe(targets)
            if waited:
                # Reapply visibility, ranking and binding after any suspension.
                entries, more = await self._tx.run(load)
        observed = []
        for entry in entries:
            snapshot, source = self._source(entry)
            status = (
                source
                if isinstance(source, ExecutionStatus)
                else results.get(self._key(entry, source), ExecutionStatus.UNKNOWN)
            )
            observed.append(
                ObservedSession(
                    entry.session,
                    entry.agent,
                    entry.lease,
                    snapshot,
                    self._interactions.pending_count_for_session(
                        entry.session.session_id
                    ),
                    status,
                    entry.projects,
                )
            )
        return ObservedPage(tuple(observed), more)

    @staticmethod
    def _key(entry: ActivitySubject, target: NativeExecutionTarget) -> _ProbeKey:
        s, ag = entry.session, entry.agent
        return _ProbeKey(
            s.session_id,
            s.version,
            ag.agent_id,
            ag.version,
            ag.native_conversation_namespace(),
            target.external_session_id,
            s.active_lease_id,
            id(target.connection) if target.connection else None,
            s.active_lease_expires_at_ms if target.connection else None,
        )

    def _source(
        self, entry: ActivitySubject
    ) -> tuple[ActiveRuntimeSnapshot | None, ExecutionStatus | NativeExecutionTarget]:
        s, ag, lease = entry.session, entry.agent, entry.lease
        unknown = (None, ExecutionStatus.UNKNOWN)
        if (
            s.status is not AgentSessionStatus.ACTIVE
            or ag.status is not AgentStatus.ACTIVE
            or ag.wakeup_mode is not AgentWakeupMode.SDK_DRIVER
        ):
            return unknown
        driver = self._drivers.get(ag.driver_kind)
        if driver is None:
            return unknown
        t = now_ms()
        snap = driver.get_active_runtime_state(session_id=s.session_id)
        if snap is not None:
            if (
                not lease
                or lease.lease_expires_at_ms <= t
                or lease.state is RuntimeLeaseState.CLOSING
                or snap.runtime_instance_id != lease.runtime_instance_id
                or snap.runtime_fingerprint != lease.runtime_fingerprint
                or snap.agent_id != ag.agent_id
                or snap.session_id != s.session_id
                or (
                    s.external_session_id
                    and snap.external_session_id
                    and s.external_session_id != snap.external_session_id
                )
            ):
                return unknown
            pending = self._interactions.pending_blocking_kinds(
                s.session_id, snap.runtime_instance_id, t
            )
            if pending:
                return snap, ExecutionStatus.waiting(
                    approval=InteractionKind.PERMISSION in pending,
                    user_input=InteractionKind.USER_INPUT in pending,
                )
            if snap.busy:
                return snap, ExecutionStatus.RUNNING
            if snap.tracked_input_ids:
                return snap, ExecutionStatus.UNKNOWN
            return snap, ExecutionStatus.IDLE
        if lease and lease.lease_expires_at_ms > t:
            return unknown
        if not s.external_session_id:
            # No native target exists before first launch, unless a client owns it.
            if s.active_lease_id and (s.active_lease_expires_at_ms or 0) > t:
                return unknown
            return None, ExecutionStatus.IDLE
        link = self._connection(s.session_id)
        if link is not None and (
            ag.driver_kind not in (AgentDriverKind.CODEX, AgentDriverKind.OPENCODE)
            or ag.transport_kind is not TransportKind.LOCAL_PROCESS
            or link.lease_id != s.active_lease_id
            or (s.active_lease_expires_at_ms or 0) <= t
            or link.external_session_id != s.external_session_id
        ):
            return unknown
        native_id = canonical_native_id(
            ag.native_conversation_namespace(), s.external_session_id
        )
        return None, NativeExecutionTarget(native_id, s.workspace_root, link)

    async def _observe(
        self, targets: dict[_ProbeKey, tuple[RegisteredAgent, NativeExecutionTarget]]
    ) -> tuple[dict[_ProbeKey, ExecutionStatus], bool]:
        if self._closed:
            return {}, False
        now = monotonic()
        self._cache = {key: item for key, item in self._cache.items() if item[0] > now}
        results = {}
        tasks = set()
        batches: dict[
            tuple[int, int | None], dict[_ProbeKey, NativeExecutionTarget]
        ] = {}
        for key, (_, target) in targets.items():
            if key in self._cache:
                results[key] = self._cache[key][1]
            elif key in self._pending:
                tasks.add(self._pending[key])
            else:
                # Connected services are authenticated separately for every native session.
                batches.setdefault((key.agent_id, key.connection_id), {})[key] = target
        for batch in batches.values():
            ag = targets[next(iter(batch))][0]
            task = asyncio.create_task(self._probe(ag, batch))
            tasks.add(task)
            for key in batch:
                self._pending[key] = task
        if tasks:
            # Waiting callers do not own (and cannot cancel) a shared probe.
            done, _ = await asyncio.wait(tasks, timeout=5)
            for task in done:
                if not task.cancelled():
                    results.update(task.result())
        return results, bool(tasks)

    async def _probe(
        self, agent: RegisteredAgent, batch: dict[_ProbeKey, NativeExecutionTarget]
    ) -> dict[_ProbeKey, ExecutionStatus]:
        connected = next(iter(batch)).connection_id is not None
        try:
            async with asyncio.timeout(2 if connected else 5), self._slots:
                if connected:
                    key, target = next(iter(batch.items()))
                    if (
                        self._connection(key.session_id) is not target.connection
                        or (key.connection_expires_at_ms or 0) <= now_ms()
                    ):
                        return {key: ExecutionStatus.UNKNOWN}
                driver = self._drivers.require(agent.driver_kind)
                raw = await driver.observe_execution(
                    agent=agent, targets=tuple(batch.values())
                )
                results = {
                    key: ExecutionStatus(
                        raw.get(key.native_id, ExecutionStatus.UNKNOWN)
                    )
                    for key in batch
                }
        except Exception as exc:
            logger.debug(
                "Execution observation unavailable for %s (%s)",
                agent.driver_kind.value,
                type(exc).__name__,
            )
            results = {key: ExecutionStatus.UNKNOWN for key in batch}
        finally:
            for key in batch:
                self._pending.pop(key, None)
        if not connected and not self._closed:
            for key, status in results.items():
                self._cache[key] = (monotonic() + 2.0, status)
        return results
