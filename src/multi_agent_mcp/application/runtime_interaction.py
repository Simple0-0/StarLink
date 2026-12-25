"""Authoritative in-memory RuntimeInteractionService for native Ask & Approve lifecycles (zero DB schema change)."""

from __future__ import annotations

import asyncio
import uuid
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from multi_agent_mcp.application.common.caller import (
    ControlActor,
    LocalConsoleContext,
    OperatorContext,
    revalidate_live_operator,
)
from multi_agent_mcp.application.common.security_policy import ServerSecurityPolicy
from multi_agent_mcp.domain.canonical import canonical_sha256, format_entity_id, now_ms
from multi_agent_mcp.domain.errors import (
    CommandConflictError,
    ConflictError,
    DomainErrorCode,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)
from multi_agent_mcp.domain.model.agent import (
    AgentSessionStatus,
    AgentStatus,
)
from multi_agent_mcp.domain.model.runtime_interaction import (
    TERMINAL_INTERACTION_STATUSES,
    BlockingScope,
    BlockingScopeKind,
    InputResponse,
    InteractionEnd,
    InteractionEndReason,
    InteractionKind,
    InteractionResponseValue,
    InteractionStatus,
    NativeInteraction,
    NativeRequestKey,
    PermissionResponse,
    UserInputAction,
    UserInputAnswer,
    WriteDenied,
    WriteGranted,
    WritePermit,
    WritePurpose,
    WriteResult,
)
from multi_agent_mcp.domain.model.ticket import TicketOrigin, TicketStatus
from multi_agent_mcp.domain.ports.repositories import TransactionManager


@dataclass(frozen=True)
class RuntimeInteractionContext:
    """Trusted server-side context registered for one active managed runtime instance."""

    session_id: int
    session_name: str
    agent_id: int
    agent_name: str
    driver_kind: str
    host_label: str
    workspace_root: str | None
    additional_workspaces: tuple[str, ...]
    environment_fingerprint: str
    runtime_instance_id: str
    ticket_id: str
    owner_worker_id: str
    hard_expires_at_ms: int
    supported_kinds: frozenset[InteractionKind]


@dataclass
class _BlockingInterval:
    interaction_id: str
    scope: BlockingScope
    start_ms: int
    end_ms: int | None = None


@dataclass(frozen=True)
class _IdempotentReceipt:
    payload_sha256: str
    receipt: dict[str, Any]
    created_at_ms: int


@dataclass
class _InteractionRecord:
    interaction_id: str
    request: NativeInteraction
    context: RuntimeInteractionContext
    created_at_ms: int
    expires_at_ms: int
    status: InteractionStatus = InteractionStatus.PENDING
    version: int = 1
    end_reason: InteractionEndReason | None = None
    end_detail: str = ""
    accepted_by_actor_key: str | None = None
    accepted_operator_credential_id: str | None = None
    accepted_is_local_console: bool = False
    accepted_response: InteractionResponseValue | None = None
    write_started: bool = False
    cleanup_granted: bool = False
    cleanup_reported: bool = False
    wait_future: (
        asyncio.Future[PermissionResponse | InputResponse | InteractionEnd] | None
    ) = field(default_factory=lambda: asyncio.get_running_loop().create_future())
    timer_handle: asyncio.TimerHandle | None = None
    finished_at_ms: int | None = None


class _RuntimeInteractionHandle:
    """Unique driver-owned InteractionHandle bound to one _InteractionRecord."""

    def __init__(
        self,
        service: RuntimeInteractionService,
        record: _InteractionRecord,
    ) -> None:
        self._service = service
        self._record = record
        self._begin_write_called = False
        self._finish_write_purposes: dict[WritePurpose, WriteResult] = {}

    @property
    def interaction_id(self) -> str:
        return self._record.interaction_id

    async def wait_response(
        self,
    ) -> PermissionResponse | InputResponse | InteractionEnd:
        return await self._service._wait_response(self._record)

    async def withdraw(self, *, reason: InteractionEndReason, detail: str = "") -> None:
        await self._service._withdraw_record(self._record, reason=reason, detail=detail)

    async def begin_write(self) -> WritePermit:
        if self._begin_write_called:
            return WriteDenied(
                interaction_id=self._record.interaction_id,
                reason=self._record.end_reason or InteractionEndReason.SUPERSEDED,
                cleanup_permitted=False,
            )
        self._begin_write_called = True
        return await self._service._begin_write(self._record)

    async def finish_write(
        self,
        *,
        purpose: WritePurpose,
        result: WriteResult,
        detail: str = "",
    ) -> None:
        prev = self._finish_write_purposes.get(purpose)
        if prev is not None:
            if prev is result:
                return
            raise ConflictError(
                f"Conflicting finish_write for interaction '{self._record.interaction_id}' purpose='{purpose.value}'."
            )
        self._finish_write_purposes[purpose] = result
        await self._service._finish_write(
            self._record, purpose=purpose, result=result, detail=detail
        )


def parse_control_response_payload(
    *,
    kind: InteractionKind,
    payload: dict[str, Any],
) -> PermissionResponse | InputResponse:
    """Strictly parse and validate REST response body into typed PermissionResponse or InputResponse."""
    if not isinstance(payload, dict):
        raise ValidationError("response payload must be an object.")
    resp_kind = payload.get("kind")
    if kind is InteractionKind.PERMISSION:
        if resp_kind != "permission":
            raise ValidationError(
                "Permission interaction requires response.kind='permission'."
            )
        allowed_keys = {"kind", "option_key", "grant_keys", "scope_key"}
        unknown = set(payload.keys()) - allowed_keys
        if unknown:
            raise ValidationError(
                f"Unknown fields in permission response: {sorted(unknown)}."
            )
        option_key = payload.get("option_key")
        grant_keys_raw = payload.get("grant_keys")
        scope_key = payload.get("scope_key")
        if option_key is not None:
            if grant_keys_raw is not None or scope_key is not None:
                raise ValidationError(
                    "Provide either option_key OR (grant_keys + scope_key), not both."
                )
            if not isinstance(option_key, str):
                raise ValidationError("option_key must be a string.")
            return PermissionResponse(option_key=option_key)
        if not isinstance(grant_keys_raw, list) or not all(
            isinstance(x, str) for x in grant_keys_raw
        ):
            raise ValidationError("grant_keys must be a list of strings.")
        if not isinstance(scope_key, str):
            raise ValidationError("scope_key must be a string.")
        return PermissionResponse(
            grant_keys=tuple(grant_keys_raw),
            scope_key=scope_key,
        )

    # USER_INPUT
    if resp_kind == "decline":
        unknown = set(payload.keys()) - {"kind"}
        if unknown:
            raise ValidationError(
                f"Unknown fields in decline response: {sorted(unknown)}."
            )
        return InputResponse(action=UserInputAction.DECLINE)
    if resp_kind == "cancel":
        unknown = set(payload.keys()) - {"kind"}
        if unknown:
            raise ValidationError(
                f"Unknown fields in cancel response: {sorted(unknown)}."
            )
        return InputResponse(action=UserInputAction.CANCEL)
    if resp_kind != "user_input":
        raise ValidationError(
            "User input interaction requires response.kind in {'user_input', 'decline', 'cancel'}."
        )
    unknown = set(payload.keys()) - {"kind", "answers"}
    if unknown:
        raise ValidationError(
            f"Unknown fields in user_input response: {sorted(unknown)}."
        )
    raw_answers = payload.get("answers")
    if not isinstance(raw_answers, list):
        raise ValidationError("answers must be a list.")
    parsed_answers: list[UserInputAnswer] = []
    for item in raw_answers:
        if not isinstance(item, dict):
            raise ValidationError("Each answer must be an object.")
        item_unknown = set(item.keys()) - {"question_key", "option_keys", "text"}
        if item_unknown:
            raise ValidationError(
                f"Unknown fields in answer item: {sorted(item_unknown)}."
            )
        qk = item.get("question_key")
        if not isinstance(qk, str):
            raise ValidationError("answer.question_key must be a string.")
        ok_raw = item.get("option_keys")
        if ok_raw is None:
            opt_keys: tuple[str, ...] = ()
        elif isinstance(ok_raw, list) and all(isinstance(v, str) for v in ok_raw):
            opt_keys = tuple(ok_raw)
        else:
            raise ValidationError("answer.option_keys must be a list of strings.")
        txt = item.get("text")
        if txt is not None and not isinstance(txt, str):
            raise ValidationError("answer.text must be a string or null.")
        parsed_answers.append(
            UserInputAnswer(question_key=qk, option_keys=opt_keys, text=txt)
        )
    return InputResponse(action=UserInputAction.ACCEPT, answers=tuple(parsed_answers))


class RuntimeInteractionService:
    """Single-instance in-memory owner of active runtime Ask/Approve state, receipts, and blocking clocks."""

    def __init__(
        self,
        *,
        tx: TransactionManager,
        policy: ServerSecurityPolicy,
        local_console_enabled: bool,
    ) -> None:
        self._tx = tx
        self._policy = policy
        self._local_console_enabled = bool(local_console_enabled)
        self._instance_id = f"srv_{uuid.uuid4().hex[:16]}"
        self._revision = 0
        self._shutting_down = False

        self._runtimes: dict[str, RuntimeInteractionContext] = {}
        self._records: dict[str, _InteractionRecord] = {}
        self._active_by_key: dict[NativeRequestKey, str] = {}
        self._terminal_order: OrderedDict[str, int] = OrderedDict()
        self._receipts: OrderedDict[tuple[str, str, str], _IdempotentReceipt] = (
            OrderedDict()
        )
        self._blocking_intervals: dict[str, list[_BlockingInterval]] = {}

        self._on_signal_changed: Callable[[], None] | None = None
        self._on_orchestrator_wakeup: Callable[[], None] | None = None

    @property
    def instance_id(self) -> str:
        return self._instance_id

    @property
    def revision(self) -> int:
        return self._revision

    def bind_notifiers(
        self,
        *,
        on_signal_changed: Callable[[], None] | None = None,
        on_orchestrator_wakeup: Callable[[], None] | None = None,
    ) -> None:
        if on_signal_changed is not None:
            self._on_signal_changed = on_signal_changed
        if on_orchestrator_wakeup is not None:
            self._on_orchestrator_wakeup = on_orchestrator_wakeup

    def _notify(self, *, wake_orchestrator: bool = True) -> None:
        self._revision += 1
        if self._on_signal_changed is not None:
            try:
                self._on_signal_changed()
            except Exception:
                pass
        if wake_orchestrator and self._on_orchestrator_wakeup is not None:
            try:
                self._on_orchestrator_wakeup()
            except Exception:
                pass

    def is_channel_available(self) -> bool:
        if self._shutting_down:
            return False
        return bool(
            self._local_console_enabled
            or self._policy.allow_remote_operator_runtime_interactions
        )

    def can_actor_respond(self, actor: ControlActor) -> bool:
        if isinstance(actor, LocalConsoleContext):
            return True
        if isinstance(actor, OperatorContext):
            return bool(self._policy.allow_remote_operator_runtime_interactions)
        return False

    def register_runtime(self, ctx: RuntimeInteractionContext) -> None:
        self._runtimes[ctx.runtime_instance_id] = ctx
        self._blocking_intervals.setdefault(ctx.runtime_instance_id, [])

    async def close_runtime(
        self,
        runtime_instance_id: str,
        *,
        reason: InteractionEndReason = InteractionEndReason.RUNTIME_CLOSED,
    ) -> None:
        """Terminate all non-terminal interactions for this EXACT runtime_instance_id only."""
        self._runtimes.pop(runtime_instance_id, None)
        matching = [
            rec
            for rec in list(self._records.values())
            if rec.context.runtime_instance_id == runtime_instance_id
            and rec.status not in TERMINAL_INTERACTION_STATUSES
        ]
        for rec in matching:
            if rec.status is InteractionStatus.WRITING:
                # The writer disappeared without a receipt. Never replay a possibly sent decision.
                self._end_without_write_receipt(
                    rec,
                    status=InteractionStatus.UNKNOWN,
                    reason=reason,
                    detail="runtime_closed_during_write",
                )
            else:
                await self._withdraw_record(rec, reason=reason, detail="runtime_closed")
        self._blocking_intervals.pop(runtime_instance_id, None)

    async def shutdown(self) -> None:
        self._shutting_down = True
        for rt_id in list(self._runtimes.keys()):
            await self.close_runtime(rt_id, reason=InteractionEndReason.RUNTIME_CLOSED)

    # --- RuntimeInteractionPort implementation ---

    async def open(self, request: NativeInteraction) -> _RuntimeInteractionHandle:
        self._prune_expired_receipts()
        if not self.is_channel_available():
            raise ConflictError(
                "No authorized human runtime interaction channel is available.",
                code=DomainErrorCode.INTERACTION_CHANNEL_UNAVAILABLE,
            )
        ctx = self._runtimes.get(request.key.runtime_instance_id)
        if ctx is None or ctx.session_id != request.key.session_id:
            raise ConflictError(
                f"Unknown or closed runtime_instance_id '{request.key.runtime_instance_id}'.",
                code=DomainErrorCode.CONFLICT,
            )
        if request.kind not in ctx.supported_kinds:
            raise ValidationError(
                f"Runtime '{ctx.driver_kind}' does not declare support for interaction kind '{request.kind.value}'."
            )
        if request.key in self._active_by_key:
            raise ConflictError(
                f"Duplicate active native interaction key for runtime '{request.key.runtime_instance_id}'.",
                code=DomainErrorCode.CONFLICT,
            )

        active_for_rt = sum(
            1
            for rec in self._records.values()
            if rec.context.runtime_instance_id == ctx.runtime_instance_id
            and rec.status not in TERMINAL_INTERACTION_STATUSES
        )
        if active_for_rt >= self._policy.max_pending_interactions_per_runtime:
            raise ConflictError(
                f"Pending interaction limit ({self._policy.max_pending_interactions_per_runtime}) reached for runtime.",
                code=DomainErrorCode.INTERACTION_CAPACITY_EXCEEDED,
            )

        t_now = now_ms()
        wait_ms = self._policy.runtime_interaction_wait_timeout_seconds * 1000
        deadlines = [t_now + wait_ms, ctx.hard_expires_at_ms]
        if request.native_deadline_ms is not None:
            deadlines.append(request.native_deadline_ms)
        expires_at_ms = min(deadlines)
        if expires_at_ms <= t_now:
            raise ConflictError(
                "Runtime interaction deadline already expired.",
                code=DomainErrorCode.INTERACTION_EXPIRED,
            )

        interaction_id = f"int_{uuid.uuid4().hex[:20]}"
        record = _InteractionRecord(
            interaction_id=interaction_id,
            request=request,
            context=ctx,
            created_at_ms=t_now,
            expires_at_ms=expires_at_ms,
        )
        self._records[interaction_id] = record
        self._active_by_key[request.key] = interaction_id

        if request.blocking_scope.kind is not BlockingScopeKind.NONBLOCKING:
            self._blocking_intervals.setdefault(ctx.runtime_instance_id, []).append(
                _BlockingInterval(
                    interaction_id=interaction_id,
                    scope=request.blocking_scope,
                    start_ms=t_now,
                )
            )

        delay_sec = max(0.01, (expires_at_ms - t_now) / 1000.0)
        loop = asyncio.get_running_loop()
        record.timer_handle = loop.call_later(
            delay_sec, lambda r=record: self._on_expiry_timer(r)
        )
        self._notify(wake_orchestrator=True)
        return _RuntimeInteractionHandle(self, record)

    def _on_expiry_timer(self, record: _InteractionRecord) -> None:
        record.timer_handle = None
        if record.status is not InteractionStatus.PENDING:
            return
        self._end_without_write_receipt(
            record,
            status=InteractionStatus.EXPIRED,
            reason=InteractionEndReason.EXPIRED,
            detail="interaction_wait_timeout",
        )

    def _close_blocking_interval(
        self, record: _InteractionRecord, *, t_now: int
    ) -> None:
        intervals = self._blocking_intervals.get(record.context.runtime_instance_id)
        if not intervals:
            return
        for iv in intervals:
            if iv.interaction_id == record.interaction_id and iv.end_ms is None:
                iv.end_ms = max(iv.start_ms, t_now)

    def _cancel_timer(self, record: _InteractionRecord) -> None:
        if record.timer_handle is not None:
            record.timer_handle.cancel()
            record.timer_handle = None

    def _mark_terminal_bookkeeping(
        self, record: _InteractionRecord, *, t_now: int
    ) -> None:
        self._cancel_timer(record)
        self._close_blocking_interval(record, t_now=t_now)
        if self._active_by_key.get(record.request.key) == record.interaction_id:
            self._active_by_key.pop(record.request.key, None)
        # Immediately erase answer content once terminal!
        record.accepted_response = None
        # A completed Future retains its result. Terminal receipts must not retain answers.
        waiter, record.wait_future = record.wait_future, None
        if waiter is not None and not waiter.done():
            waiter.set_result(
                InteractionEnd(
                    reason=record.end_reason or InteractionEndReason.SUPERSEDED,
                    detail=record.end_detail,
                )
            )
        record.finished_at_ms = t_now
        self._terminal_order[record.interaction_id] = t_now
        self._terminal_order.move_to_end(record.interaction_id)
        self._prune_expired_receipts()

    def _end_without_write_receipt(
        self,
        record: _InteractionRecord,
        *,
        status: InteractionStatus,
        reason: InteractionEndReason,
        detail: str,
    ) -> None:
        if record.status in TERMINAL_INTERACTION_STATUSES:
            return
        t_now = now_ms()
        record.status = status
        record.version += 1
        record.end_reason = reason
        record.end_detail = detail
        self._mark_terminal_bookkeeping(record, t_now=t_now)
        self._notify(wake_orchestrator=True)

    async def _wait_response(
        self, record: _InteractionRecord
    ) -> PermissionResponse | InputResponse | InteractionEnd:
        if record.wait_future is None:
            return InteractionEnd(
                reason=record.end_reason or InteractionEndReason.SUPERSEDED,
                detail=record.end_detail,
            )
        return await record.wait_future

    async def _withdraw_record(
        self,
        record: _InteractionRecord,
        *,
        reason: InteractionEndReason,
        detail: str = "",
    ) -> None:
        if record.status in TERMINAL_INTERACTION_STATUSES:
            return
        if record.status is InteractionStatus.WRITING:
            # Already writing to pipe; record native resolution metadata without overwriting write result
            record.end_reason = reason
            record.end_detail = detail
            return
        next_status = (
            InteractionStatus.UNAVAILABLE
            if reason
            in {
                InteractionEndReason.RUNTIME_CLOSED,
                InteractionEndReason.CHANNEL_UNAVAILABLE,
                InteractionEndReason.AUTHORITY_REVOKED,
                InteractionEndReason.UNSUPPORTED,
            }
            else InteractionStatus.WITHDRAWN
        )
        self._end_without_write_receipt(
            record,
            status=next_status,
            reason=reason,
            detail=detail,
        )

    def _verify_live_authority_sync(self, record: _InteractionRecord) -> str | None:
        """Synchronous SQLite check run in worker thread right before granting stdin write."""
        ctx = record.context
        with self._tx.read() as uow:
            if not record.accepted_is_local_console:
                if not self._policy.allow_remote_operator_runtime_interactions:
                    return "remote_operator_interactions_disabled"
                if record.accepted_operator_credential_id is None:
                    return "operator_credential_missing"
                try:
                    revalidate_live_operator(
                        uow, credential_id=record.accepted_operator_credential_id
                    )
                except Exception:
                    return "operator_revoked"
            sess = uow.sessions.get_by_id(ctx.session_id)
            if sess is None or sess.status is not AgentSessionStatus.ACTIVE:
                return "session_inactive"
            ag = uow.agents.get_by_id(ctx.agent_id)
            if ag is None or ag.status is not AgentStatus.ACTIVE:
                return "agent_inactive"
            if (
                sess.agent_id != ctx.agent_id
                or ag.runtime_environment_fingerprint() != ctx.environment_fingerprint
            ):
                return "runtime_environment_changed"
            # A native approval can cover arbitrary commands. Its scope is the original
            # process grant, not a path inferred from a command string.
            if sess.workspace_root != ctx.workspace_root or not set(
                ctx.additional_workspaces
            ).issubset(sess.additional_workspaces):
                return "workspace_authority_revoked"
            tk = uow.tickets.get_by_id(ctx.ticket_id)
            t_now = now_ms()
            if (
                tk is None
                or tk.status is not TicketStatus.ACTIVE
                or tk.ticket_origin is not TicketOrigin.MANAGED_RUNTIME
                or tk.session_id != ctx.session_id
                or tk.issued_by_runtime_id != ctx.runtime_instance_id
                or (tk.expires_at_ms is not None and tk.expires_at_ms <= t_now)
            ):
                return "runtime_ticket_invalid"
            lease = uow.runtime_leases.get_by_session(ctx.session_id)
            if (
                lease is None
                or lease.runtime_instance_id != ctx.runtime_instance_id
                or lease.owner_worker_id != ctx.owner_worker_id
                or lease.lease_expires_at_ms <= t_now
            ):
                return "runtime_lease_lost"
        return None

    async def _begin_write(self, record: _InteractionRecord) -> WritePermit:
        t_now = now_ms()
        # Case 1: Human response accepted -> verify live authority right before writing
        if record.status is InteractionStatus.ACCEPTED:
            if (
                t_now >= record.expires_at_ms
                or t_now >= record.context.hard_expires_at_ms
            ):
                self._end_without_write_receipt(
                    record,
                    status=InteractionStatus.EXPIRED,
                    reason=InteractionEndReason.EXPIRED,
                    detail="expired_before_write",
                )
                return self._grant_single_cleanup_if_eligible(record)

            if record.context.runtime_instance_id not in self._runtimes:
                self._end_without_write_receipt(
                    record,
                    status=InteractionStatus.UNAVAILABLE,
                    reason=InteractionEndReason.RUNTIME_CLOSED,
                    detail="runtime_closed_before_write",
                )
                return WriteDenied(
                    interaction_id=record.interaction_id,
                    reason=InteractionEndReason.RUNTIME_CLOSED,
                    cleanup_permitted=False,
                )

            try:
                failure = await asyncio.to_thread(
                    self._verify_live_authority_sync, record
                )
            except Exception:
                failure = "runtime_authority_unavailable"
            # Re-check record status after thread hop (could have been withdrawn/resolved while checking DB!)
            if record.status is not InteractionStatus.ACCEPTED:
                return self._grant_single_cleanup_if_eligible(record)

            if now_ms() >= record.expires_at_ms:
                self._end_without_write_receipt(
                    record,
                    status=InteractionStatus.EXPIRED,
                    reason=InteractionEndReason.EXPIRED,
                    detail="expired_during_recheck",
                )
                return self._grant_single_cleanup_if_eligible(record)
            if failure is not None:
                self._end_without_write_receipt(
                    record,
                    status=InteractionStatus.UNAVAILABLE,
                    reason=InteractionEndReason.AUTHORITY_REVOKED,
                    detail=failure,
                )
                return self._grant_single_cleanup_if_eligible(record)

            resp = record.accepted_response
            if resp is None:
                return WriteDenied(
                    interaction_id=record.interaction_id,
                    reason=InteractionEndReason.UNSUPPORTED,
                    cleanup_permitted=False,
                )
            record.status = InteractionStatus.WRITING
            record.write_started = True
            record.version += 1
            self._cancel_timer(record)
            self._notify(wake_orchestrator=False)
            return WriteGranted(interaction_id=record.interaction_id, response=resp)

        # Case 2: Already non-accepted (expired / revoked / withdrawn / closed)
        return self._grant_single_cleanup_if_eligible(record)

    def _grant_single_cleanup_if_eligible(
        self, record: _InteractionRecord
    ) -> WriteDenied:
        reason = record.end_reason or InteractionEndReason.UNSUPPORTED
        eligible = (
            not record.write_started
            and not record.cleanup_granted
            and record.context.runtime_instance_id in self._runtimes
            and reason
            in {
                InteractionEndReason.EXPIRED,
                InteractionEndReason.AUTHORITY_REVOKED,
                InteractionEndReason.USER_CANCELLED,
            }
        )
        if eligible:
            record.cleanup_granted = True
        return WriteDenied(
            interaction_id=record.interaction_id,
            reason=reason,
            cleanup_permitted=eligible,
        )

    async def _finish_write(
        self,
        record: _InteractionRecord,
        *,
        purpose: WritePurpose,
        result: WriteResult,
        detail: str = "",
    ) -> None:
        t_now = now_ms()
        if purpose is WritePurpose.HUMAN_RESPONSE:
            if record.status in TERMINAL_INTERACTION_STATUSES:
                return
            if result is WriteResult.WRITTEN:
                record.status = InteractionStatus.WRITTEN
            elif result is WriteResult.NOT_WRITTEN:
                record.status = InteractionStatus.NOT_WRITTEN
            else:
                record.status = InteractionStatus.UNKNOWN
            record.version += 1
            if detail:
                record.end_detail = detail
            self._mark_terminal_bookkeeping(record, t_now=t_now)
            self._notify(wake_orchestrator=True)
            return

        # PROTOCOL_CLEANUP: never overwrites original expiry/revocation end_reason!
        record.cleanup_reported = True
        if result is WriteResult.UNKNOWN:
            record.status = InteractionStatus.UNKNOWN
            record.version += 1
        if detail:
            record.end_detail = (
                f"{record.end_detail};cleanup={detail}" if record.end_detail else detail
            )
        self._mark_terminal_bookkeeping(record, t_now=t_now)
        self._notify(wake_orchestrator=True)

    # --- Control Plane REST APIs ---

    async def submit_response(
        self,
        *,
        actor: ControlActor,
        interaction_id: str,
        operation_id: str,
        expected_version: int,
        response_payload: dict[str, Any],
    ) -> dict[str, Any]:
        if not self.can_actor_respond(actor):
            raise PermissionDeniedError(
                "Current control actor is not authorized to respond to runtime interactions."
            )
        if isinstance(actor, OperatorContext):

            def _check_op() -> None:
                with self._tx.read() as uow:
                    revalidate_live_operator(
                        uow, credential_id=actor.credential.credential_id
                    )

            await asyncio.to_thread(_check_op)

        if (
            not isinstance(operation_id, str)
            or not operation_id.strip()
            or len(operation_id) > 128
        ):
            raise ValidationError(
                "operation_id must be a non-empty string <= 128 chars."
            )
        if type(expected_version) is not int or expected_version < 1:
            raise ValidationError("expected_version must be a positive integer.")

        self._prune_expired_receipts()
        payload_digest = canonical_sha256(
            {
                "expected_version": expected_version,
                "interaction_id": interaction_id,
                "response": response_payload,
            }
        )
        idem_key = (actor.actor_key, interaction_id, operation_id.strip())
        cached = self._receipts.get(idem_key)
        if cached is not None:
            if cached.payload_sha256 != payload_digest:
                raise CommandConflictError(
                    "operation_id was already used with a different runtime interaction payload."
                )
            return dict(cached.receipt)

        record = self._records.get(interaction_id)
        if record is None:
            raise NotFoundError(
                f"Runtime interaction '{interaction_id}' is no longer available.",
                code=DomainErrorCode.INTERACTION_EXPIRED,
            )

        t_now = now_ms()
        if record.status is InteractionStatus.PENDING and t_now >= record.expires_at_ms:
            self._end_without_write_receipt(
                record,
                status=InteractionStatus.EXPIRED,
                reason=InteractionEndReason.EXPIRED,
                detail="expired_on_submit",
            )

        if record.status in TERMINAL_INTERACTION_STATUSES:
            raise NotFoundError(
                f"Runtime interaction '{interaction_id}' already ended ({record.status.value}).",
                code=DomainErrorCode.INTERACTION_EXPIRED,
            )
        if record.status is not InteractionStatus.PENDING:
            raise ConflictError(
                f"Runtime interaction '{interaction_id}' is already {record.status.value}.",
                code=DomainErrorCode.INTERACTION_NOT_PENDING,
            )
        if record.version != expected_version:
            raise ConflictError(
                f"Version mismatch for runtime interaction '{interaction_id}' "
                f"(expected {expected_version}, actual {record.version}).",
                code=DomainErrorCode.CONFLICT,
            )

        typed_resp = parse_control_response_payload(
            kind=record.request.kind,
            payload=response_payload,
        )
        if record.request.kind is InteractionKind.PERMISSION:
            assert record.request.permission is not None
            assert isinstance(typed_resp, PermissionResponse)
            record.request.permission.validate_response(typed_resp)
        else:
            assert record.request.user_input is not None
            assert isinstance(typed_resp, InputResponse)
            record.request.user_input.validate_response(typed_resp)

        record.status = InteractionStatus.ACCEPTED
        record.version += 1
        record.accepted_by_actor_key = actor.actor_key
        record.accepted_is_local_console = actor.is_local_console
        record.accepted_operator_credential_id = actor.credential_id
        record.accepted_response = typed_resp
        self._cancel_timer(record)
        if record.wait_future is not None and not record.wait_future.done():
            record.wait_future.set_result(typed_resp)

        receipt = {
            "accepted": True,
            "interaction_id": record.interaction_id,
            "ok": True,
            "status": record.status.value,
            "version": record.version,
        }
        self._receipts[idem_key] = _IdempotentReceipt(
            payload_sha256=payload_digest,
            receipt=receipt,
            created_at_ms=t_now,
        )
        self._receipts.move_to_end(idem_key)
        self._prune_expired_receipts()
        self._notify(wake_orchestrator=False)
        return dict(receipt)

    def list_interactions(
        self,
        *,
        actor: ControlActor,
        session_id: int | None = None,
        kind: InteractionKind | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        if not self.can_actor_respond(actor):
            raise PermissionDeniedError(
                "Current control actor is not authorized to view runtime interactions."
            )
        if type(limit) is not int or not (1 <= limit <= 200):
            raise ValidationError("limit must be between 1 and 200.")

        t_now = now_ms()
        self._expire_overdue_pending(t_now)

        # Validate cursor bound to (instance_id, revision)
        start_offset = 0
        if cursor is not None:
            parts = cursor.split(":", 2)
            if len(parts) != 3 or parts[0] != self._instance_id:
                raise ConflictError(
                    "Runtime interaction cursor expired (service restarted); refresh list.",
                    code=DomainErrorCode.CONFLICT,
                )
            try:
                cur_rev = int(parts[1])
                start_offset = int(parts[2])
            except ValueError as exc:
                raise ValidationError("Malformed runtime interaction cursor.") from exc
            if cur_rev != self._revision or start_offset < 0:
                raise ConflictError(
                    "Runtime interaction list changed during pagination; refresh list.",
                    code=DomainErrorCode.CONFLICT,
                )

        active_all = [
            rec
            for rec in self._records.values()
            if rec.status not in TERMINAL_INTERACTION_STATUSES
        ]
        pending_count = sum(
            1 for rec in active_all if rec.status is InteractionStatus.PENDING
        )

        filtered = [
            rec
            for rec in active_all
            if (session_id is None or rec.context.session_id == session_id)
            and (kind is None or rec.request.kind is kind)
        ]
        filtered.sort(key=lambda r: (r.created_at_ms, r.interaction_id))
        page = filtered[start_offset : start_offset + limit]
        next_cursor = (
            f"{self._instance_id}:{self._revision}:{start_offset + limit}"
            if (start_offset + limit) < len(filtered)
            else None
        )

        return {
            "can_respond": self.can_actor_respond(actor),
            "channel_available": self.is_channel_available(),
            "instance_id": self._instance_id,
            "interactions": [self._serialize_summary(rec, t_now) for rec in page],
            "next_cursor": next_cursor,
            "pending_count": pending_count,
            "revision": self._revision,
        }

    def get_interaction_detail(
        self,
        *,
        actor: ControlActor,
        interaction_id: str,
    ) -> dict[str, Any]:
        if not self.can_actor_respond(actor):
            raise PermissionDeniedError(
                "Current control actor is not authorized to view runtime interactions."
            )
        t_now = now_ms()
        record = self._records.get(interaction_id)
        if record is None:
            raise NotFoundError(
                f"Runtime interaction '{interaction_id}' was not found."
            )
        if record.status is InteractionStatus.PENDING and t_now >= record.expires_at_ms:
            self._end_without_write_receipt(
                record,
                status=InteractionStatus.EXPIRED,
                reason=InteractionEndReason.EXPIRED,
                detail="expired_on_read",
            )
        base = self._serialize_summary(record, t_now)
        if record.status in TERMINAL_INTERACTION_STATUSES:
            # Terminal records NEVER expose raw command/question/answer body!
            return {
                **base,
                "end_detail": record.end_detail,
                "end_reason": (
                    record.end_reason.value if record.end_reason is not None else None
                ),
                "permission": None,
                "user_input": None,
            }
        return {
            **base,
            "blocking_scope": record.request.blocking_scope.to_dict(),
            "external_session_id": record.request.external_session_id,
            "native_method": record.request.native_method,
            "permission": (
                record.request.permission.to_dict()
                if record.request.permission is not None
                else None
            ),
            "user_input": (
                record.request.user_input.to_dict()
                if record.request.user_input is not None
                else None
            ),
            "workspace_root": record.context.workspace_root,
        }

    def _serialize_summary(
        self, record: _InteractionRecord, t_now: int
    ) -> dict[str, Any]:
        """Lightweight summary containing NO raw command, question body, or answer text."""
        ctx = record.context
        remaining_ms = max(0, record.expires_at_ms - t_now)
        return {
            "agent_id": format_entity_id(ctx.agent_id, entity_kind="agent"),
            "agent_name": ctx.agent_name,
            "can_respond": record.status is InteractionStatus.PENDING,
            "created_at_ms": record.created_at_ms,
            "driver_kind": ctx.driver_kind,
            "expires_at_ms": record.expires_at_ms,
            "host_label": ctx.host_label,
            "interaction_id": record.interaction_id,
            "kind": record.request.kind.value,
            "remaining_ms": remaining_ms,
            "runtime_instance_id": ctx.runtime_instance_id,
            "session_id": format_entity_id(ctx.session_id, entity_kind="session"),
            "session_name": ctx.session_name,
            "status": record.status.value,
            "version": record.version,
        }

    # --- Orchestrator & Session Read-Only Projections ---

    def has_pending_for_runtime(self, runtime_instance_id: str) -> bool:
        return any(
            rec.context.runtime_instance_id == runtime_instance_id
            and rec.status not in TERMINAL_INTERACTION_STATUSES
            for rec in self._records.values()
        )

    def pending_count_for_session(self, session_id: int) -> int:
        return sum(
            1
            for rec in self._records.values()
            if rec.context.session_id == session_id
            and rec.status is InteractionStatus.PENDING
        )

    def active_count_for_runtime(self, runtime_instance_id: str) -> int:
        return sum(
            1
            for rec in self._records.values()
            if rec.context.runtime_instance_id == runtime_instance_id
            and rec.status not in TERMINAL_INTERACTION_STATUSES
        )

    def compute_blocked_ms_for_input(
        self,
        *,
        runtime_instance_id: str,
        input_id: str,
        since_ms: int,
        now_ms_val: int,
    ) -> int:
        """Compute exact union duration of human-blocking intervals intersecting [since_ms, now_ms_val]."""
        intervals = self._blocking_intervals.get(runtime_instance_id)
        if not intervals or now_ms_val <= since_ms:
            return 0
        clipped: list[tuple[int, int]] = []
        for iv in intervals:
            if iv.scope.kind is BlockingScopeKind.NONBLOCKING:
                continue
            if (
                iv.scope.kind is BlockingScopeKind.BLOCKED_INPUTS
                and input_id not in iv.scope.input_ids
            ):
                continue
            s = max(since_ms, iv.start_ms)
            e = min(now_ms_val, iv.end_ms if iv.end_ms is not None else now_ms_val)
            if e > s:
                clipped.append((s, e))
        if not clipped:
            return 0
        clipped.sort()
        total = 0
        cur_s, cur_e = clipped[0]
        for s, e in clipped[1:]:
            if s <= cur_e:
                cur_e = max(cur_e, e)
            else:
                total += cur_e - cur_s
                cur_s, cur_e = s, e
        total += cur_e - cur_s
        cap_ms = self._policy.runtime_interaction_wait_timeout_seconds * 1000
        return min(total, cap_ms)

    def _expire_overdue_pending(self, t_now: int) -> None:
        for rec in list(self._records.values()):
            if rec.status is InteractionStatus.PENDING and t_now >= rec.expires_at_ms:
                self._end_without_write_receipt(
                    rec,
                    status=InteractionStatus.EXPIRED,
                    reason=InteractionEndReason.EXPIRED,
                    detail="interaction_wait_timeout",
                )

    def _prune_expired_receipts(self) -> None:
        t_now = now_ms()
        ttl_ms = self._policy.runtime_interaction_receipt_ttl_seconds * 1000
        max_receipts = self._policy.max_runtime_interaction_receipts

        # Evict expired terminal records (NEVER active records!)
        while self._terminal_order:
            oldest_id, fin_ms = next(iter(self._terminal_order.items()))
            if (t_now - fin_ms) > ttl_ms or len(self._terminal_order) > max_receipts:
                self._terminal_order.popitem(last=False)
                rec = self._records.get(oldest_id)
                if rec is not None and rec.status in TERMINAL_INTERACTION_STATUSES:
                    self._records.pop(oldest_id, None)
            else:
                break

        while self._receipts:
            oldest_key, r_obj = next(iter(self._receipts.items()))
            if (t_now - r_obj.created_at_ms) > ttl_ms or len(
                self._receipts
            ) > max_receipts:
                self._receipts.popitem(last=False)
            else:
                break
