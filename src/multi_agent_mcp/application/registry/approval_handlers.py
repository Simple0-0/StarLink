"""Autonomous agent_request submission, cancellation, human one-click approval/rejection, draft probe, and TTL expiration."""

from __future__ import annotations

import dataclasses
import hmac
import uuid
from collections.abc import Callable, Mapping
from typing import Any

from multi_agent_mcp.application.common.caller import (
    CallerContext,
    ControlActor,
    LocalConsoleContext,
    OperatorContext,
)
from multi_agent_mcp.application.common.entity_qualifier import EntityQualifier
from multi_agent_mcp.application.common.idempotency import IdempotencyExecutor
from multi_agent_mcp.application.common.security_policy import ServerSecurityPolicy
from multi_agent_mcp.application.registry.handlers import (
    RegisterAgentHandler,
    UpdateAgentHandler,
    serialize_agent,
)
from multi_agent_mcp.application.registry.instantiation import ManagedAgentInstantiation
from multi_agent_mcp.application.registry.probe_handler import ProbeAgentRuntimeHandler
from multi_agent_mcp.application.registry.workspace_requests import (
    insert_workspace_request,
)
from multi_agent_mcp.domain.canonical import (
    now_ms,
    require_identity,
    require_non_empty_text,
    require_sha256,
)
from multi_agent_mcp.domain.errors import (
    ConflictError,
    DomainErrorCode,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)
from multi_agent_mcp.domain.model.agent import (
    AgentDriverKind,
    AgentSessionStatus,
    AgentStatus,
    AgentWakeupMode,
    RegisteredAgent,
    TransportKind,
    WorkspaceEntry,
    driver_env_config_from_dict,
    launch_spec_from_dict,
    mcp_callback_from_dict,
    transport_from_dict,
)
from multi_agent_mcp.domain.model.approval import (
    ApprovalKind,
    ApprovalRequest,
    ApprovalStatus,
    canonical_approval_dedup_key,
    compute_approval_payload_sha256,
    validate_add_workspace_final_payload,
    validate_add_workspace_original_payload,
    validate_register_agent_final_payload,
    validate_register_agent_original_payload,
)
from multi_agent_mcp.domain.model.common import DeliveryTiming, NamedEntityRef
from multi_agent_mcp.domain.model.delivery import (
    DeliveryKind,
    DeliveryStatus,
    DeliveryTask,
    DispatchPhase,
)
from multi_agent_mcp.domain.model.workspace_selection import SessionWorkspaces
from multi_agent_mcp.domain.ports.repositories import TransactionManager, UnitOfWork


def _require_control_actor(caller: ControlActor) -> None:
    if not isinstance(caller, (LocalConsoleContext, OperatorContext)):
        raise PermissionDeniedError(
            "Managing approval requests requires Control Plane local console or operator authorization."
        )


def _enqueue_approval_result_task_if_eligible(
    uow: UnitOfWork,
    *,
    req: ApprovalRequest,
    policy: ServerSecurityPolicy,
    t_now: int,
) -> bool:
    """Enqueue a single chatless APPROVAL_RESULT DeliveryTask for approved/rejected/expired managed or push requesters."""
    if req.status not in {
        ApprovalStatus.APPROVED,
        ApprovalStatus.REJECTED,
        ApprovalStatus.EXPIRED,
    }:
        return False
    sess = uow.sessions.get_by_id(req.requester_session_id)
    if sess is None or sess.status is not AgentSessionStatus.ACTIVE:
        return False
    agent = uow.agents.get_by_id(sess.agent_id)
    if (
        agent is None
        or agent.status is not AgentStatus.ACTIVE
        or agent.wakeup_mode
        not in {AgentWakeupMode.SDK_DRIVER, AgentWakeupMode.HTTP_PUSH}
    ):
        return False
    uow.delivery_tasks.insert(
        DeliveryTask(
            delivery_id=f"dlv_{uuid.uuid4().hex[:24]}",
            delivery_kind=DeliveryKind.APPROVAL_RESULT,
            delivery_timing=DeliveryTiming.LATER,
            chat_id=None,
            target_session_id=sess.session_id,
            target_member_id=None,
            joined_after_sequence=None,
            target_invitation_id=None,
            approval_request_id=req.request_id,
            from_sequence=None,
            through_sequence=None,
            status=DeliveryStatus.PENDING,
            claimed_by_worker_id=None,
            claimed_by_runtime_id=None,
            input_uuid=None,
            lease_expires_at_ms=None,
            dispatch_phase=DispatchPhase.NOT_STARTED,
            dispatch_started_at_ms=None,
            attempts=0,
            max_attempts=policy.delivery_max_attempts,
            available_at_ms=None,
            delivery_guarantee=None,
            ack_payload=None,
            last_error=None,
            version=0,
            created_at_ms=t_now,
            updated_at_ms=t_now,
        )
    )
    return True


def _expire_pending_request_in_separate_tx(
    tx: TransactionManager,
    *,
    request_id: str,
    policy: ServerSecurityPolicy,
    t_now: int,
) -> tuple[bool, bool]:
    """Commit TTL expiration in its OWN short write transaction BEFORE caller raises conflict/retries.

    Returns `(expired_now, enqueued_delivery)` so callers never fall into the rollback trap.
    """
    with tx.write() as uow:
        req = uow.approvals.get_by_id(request_id)
        if (
            req is None
            or req.status is not ApprovalStatus.PENDING
            or req.expires_at_ms > t_now
        ):
            return False, False
        expired = dataclasses.replace(
            req,
            status=ApprovalStatus.EXPIRED,
            decision_reason="approval_ttl_expired",
            decided_by_actor="system:ttl_expiration",
            decided_at_ms=t_now,
            version=req.version + 1,
            updated_at_ms=t_now,
        )
        uow.approvals.update(expired, expected_version=req.version)
        enqueued = _enqueue_approval_result_task_if_eligible(
            uow, req=expired, policy=policy, t_now=t_now
        )
        return True, enqueued


def _build_ephemeral_agent_from_payload(
    canon: Mapping[str, Any], *, t_now: int
) -> RegisteredAgent:
    ws_entries = tuple(
        WorkspaceEntry(
            name=str(w["name"]),
            path=str(w["path"]),
            description=str(w.get("description", "")),
        )
        for w in (canon.get("workspaces") or ())
        if w.get("path")
    )
    return RegisteredAgent(
        agent_id=1,
        name=str(canon["name"]),
        description=str(canon.get("description", "")),
        status=AgentStatus.ACTIVE,
        wakeup_mode=AgentWakeupMode.SDK_DRIVER,
        transport=transport_from_dict(canon["transport"]),
        driver_config=driver_env_config_from_dict(canon["driver_config"]),
        launch_spec=launch_spec_from_dict(canon["launch_spec"]),
        mcp_callback=mcp_callback_from_dict(canon["mcp_callback"]),
        workspaces=ws_entries,
        workspaces_version=0,
        allowed_permission_modes=frozenset(canon.get("allowed_permission_modes") or ()),
        default_model=canon.get("default_model"),
        max_live_sessions=int(canon["max_live_sessions"]),
        version=0,
        created_at_ms=t_now,
        updated_at_ms=t_now,
    )


class SubmitApprovalRequestHandler:
    """`agent_request(action='register' | 'add_workspace')`: submits pending human-approval requests."""

    def __init__(
        self,
        *,
        tx: TransactionManager,
        idempotency: IdempotencyExecutor,
        policy: ServerSecurityPolicy,
        on_approval_updated: Callable[[str], None] | None = None,
        on_outbox_enqueued: Callable[[], None] | None = None,
    ) -> None:
        self._tx = tx
        self._idempotency = idempotency
        self._policy = policy
        self._on_approval_updated = on_approval_updated
        self._on_outbox_enqueued = on_outbox_enqueued

    def bind_notifiers(
        self,
        *,
        on_approval_updated: Callable[[str], None] | None = None,
        on_outbox_enqueued: Callable[[], None] | None = None,
    ) -> None:
        self._on_approval_updated = on_approval_updated
        self._on_outbox_enqueued = on_outbox_enqueued

    def submit_register_agent(
        self,
        *,
        caller: CallerContext,
        operation_id: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        caller.require_tool("agent_request:register")
        canon = validate_register_agent_original_payload(payload)
        t_check = now_ms()
        # Enforce instance outer-frame allowlists immediately at submission time!
        ephemeral = _build_ephemeral_agent_from_payload(canon, t_now=t_check)
        self._policy.validate_agent_registration_constraints(ephemeral)

        dedup_key = canonical_approval_dedup_key(canon["name"])
        orig_sha = compute_approval_payload_sha256(canon)
        fp_payload = {"kind": ApprovalKind.REGISTER_AGENT.value, "payload": canon}

        # Pre-flight inline expiration so an expired duplicate never blocks a fresh submission.
        self._expire_stale_duplicate_if_needed(
            requester_session_id=caller.session.session_id,
            kind=ApprovalKind.REGISTER_AGENT,
            dedup_key=dedup_key,
            target_agent_id=None,
        )

        created_id: list[str] = []

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            dup = uow.approvals.find_pending_duplicate(
                requester_session_id=caller.session.session_id,
                kind=ApprovalKind.REGISTER_AGENT,
                dedup_key=dedup_key,
                target_agent_id=None,
            )
            if dup is not None:
                raise ConflictError(
                    f"You already have a pending register_agent request for '{canon['name']}' (request_id='{dup.request_id}').",
                    code=DomainErrorCode.DUPLICATE_PENDING_APPROVAL,
                    details={"existing_request_id": dup.request_id},
                )
            live_sess = uow.sessions.get_by_id(caller.session.session_id)
            live_ag = (
                uow.agents.get_by_id(live_sess.agent_id)
                if live_sess is not None
                else None
            )
            if live_sess is None or live_ag is None:
                raise PermissionDeniedError("Caller session or agent is unavailable.")

            req_id = f"apr_{uuid.uuid4().hex[:20]}"
            req = ApprovalRequest(
                request_id=req_id,
                kind=ApprovalKind.REGISTER_AGENT,
                requester_session_id=live_sess.session_id,
                requester_session_name_snapshot=live_sess.name,
                requester_agent_id=live_ag.agent_id,
                requester_agent_name_snapshot=live_ag.name,
                target_agent_id=None,
                target_agent_version_at_submit=None,
                dedup_key=dedup_key,
                display_name=canon["name"],
                original_payload=canon,
                original_payload_sha256=orig_sha,
                status=ApprovalStatus.PENDING,
                final_payload=None,
                final_payload_sha256=None,
                decision_reason=None,
                decided_by_actor=None,
                resulting_agent_id=None,
                resulting_agent_name_snapshot=None,
                resulting_workspace_name=None,
                version=0,
                created_at_ms=t_now,
                expires_at_ms=t_now + self._policy.approval_request_ttl_ms,
                decided_at_ms=None,
                updated_at_ms=t_now,
            )
            uow.approvals.insert(req)
            created_id.append(req_id)
            return {"request": req.to_requester_dict()}

        receipt, replayed = self._idempotency.execute(
            caller=caller,
            command_name="agent_request:register",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
            required_tool="agent_request:register",
        )
        if not replayed and created_id and self._on_approval_updated is not None:
            self._on_approval_updated(created_id[0])
        return receipt

    def submit_add_workspace(
        self,
        *,
        caller: CallerContext,
        operation_id: str,
        target_agent_ref: NamedEntityRef,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        caller.require_tool("agent_request:add_workspace")
        with self._tx.read() as uow:
            pre_agent = EntityQualifier.qualify_agent(
                uow, target_agent_ref, require_active=True
            )
        if pre_agent.wakeup_mode is not AgentWakeupMode.SDK_DRIVER:
            raise ValidationError(
                "add_workspace requests are only valid for managed sdk_driver execution environments."
            )
        is_posix = pre_agent.transport_kind is TransportKind.SSH_PROCESS
        canon = validate_add_workspace_original_payload(payload, is_posix=is_posix)
        if canon["workspace_path"] is not None:
            self._policy.validate_workspace_path_allowed(
                canon["workspace_path"],
                is_posix=is_posix,
                field_name="workspace_path",
            )

        dedup_key = canonical_approval_dedup_key(canon["workspace_name"])
        fp_payload = {
            "agent": target_agent_ref.to_dict(),
            "kind": ApprovalKind.ADD_WORKSPACE.value,
            "payload": canon,
        }

        self._expire_stale_duplicate_if_needed(
            requester_session_id=caller.session.session_id,
            kind=ApprovalKind.ADD_WORKSPACE,
            dedup_key=dedup_key,
            target_agent_id=pre_agent.agent_id,
        )

        created_id: list[str] = []

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            target_agent = EntityQualifier.qualify_agent(
                uow, target_agent_ref, require_active=True
            )
            if target_agent.wakeup_mode is not AgentWakeupMode.SDK_DRIVER:
                raise ValidationError(
                    "add_workspace requests are only valid for managed sdk_driver execution environments."
                )
            if target_agent.find_workspace(canon["workspace_name"]) is not None:
                raise ConflictError(
                    f"Workspace '{canon['workspace_name']}' is already registered on agent '{target_agent.name}'."
                )
            dup = uow.approvals.find_pending_duplicate(
                requester_session_id=caller.session.session_id,
                kind=ApprovalKind.ADD_WORKSPACE,
                dedup_key=dedup_key,
                target_agent_id=target_agent.agent_id,
            )
            if dup is not None:
                raise ConflictError(
                    f"You already have a pending add_workspace request for '{canon['workspace_name']}' on '{target_agent.name}' (request_id='{dup.request_id}').",
                    code=DomainErrorCode.DUPLICATE_PENDING_APPROVAL,
                    details={"existing_request_id": dup.request_id},
                )
            req = insert_workspace_request(
                uow,
                caller=caller,
                target_agent=target_agent,
                display_name=canon["workspace_name"],
                dedup_key=dedup_key,
                canon=canon,
                t_now=t_now,
                ttl_ms=self._policy.approval_request_ttl_ms,
            )
            created_id.append(req.request_id)
            return {"request": req.to_requester_dict()}

        receipt, replayed = self._idempotency.execute(
            caller=caller,
            command_name="agent_request:add_workspace",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
            required_tool="agent_request:add_workspace",
        )
        if not replayed and created_id and self._on_approval_updated is not None:
            self._on_approval_updated(created_id[0])
        return receipt

    def _expire_stale_duplicate_if_needed(
        self,
        *,
        requester_session_id: int,
        kind: ApprovalKind,
        dedup_key: str,
        target_agent_id: int | None,
    ) -> None:
        t_now = now_ms()
        with self._tx.read() as uow:
            dup = uow.approvals.find_pending_duplicate(
                requester_session_id=requester_session_id,
                kind=kind,
                dedup_key=dedup_key,
                target_agent_id=target_agent_id,
            )
        if dup is not None and dup.expires_at_ms <= t_now:
            expired_now, enqueued = _expire_pending_request_in_separate_tx(
                self._tx, request_id=dup.request_id, policy=self._policy, t_now=t_now
            )
            if expired_now:
                if self._on_approval_updated is not None:
                    self._on_approval_updated(dup.request_id)
                if enqueued and self._on_outbox_enqueued is not None:
                    self._on_outbox_enqueued()


class CancelApprovalRequestHandler:
    """`agent_request(action='cancel')`: requester cancels own pending request (ZERO APPROVAL_RESULT delivery)."""

    def __init__(
        self,
        *,
        tx: TransactionManager,
        idempotency: IdempotencyExecutor,
        policy: ServerSecurityPolicy,
        on_approval_updated: Callable[[str], None] | None = None,
        on_outbox_enqueued: Callable[[], None] | None = None,
    ) -> None:
        self._tx = tx
        self._idempotency = idempotency
        self._policy = policy
        self._on_approval_updated = on_approval_updated
        self._on_outbox_enqueued = on_outbox_enqueued

    def bind_notifiers(
        self,
        *,
        on_approval_updated: Callable[[str], None] | None = None,
        on_outbox_enqueued: Callable[[], None] | None = None,
    ) -> None:
        self._on_approval_updated = on_approval_updated
        self._on_outbox_enqueued = on_outbox_enqueued

    def handle(
        self,
        *,
        caller: CallerContext,
        operation_id: str,
        request_id: str,
    ) -> dict[str, Any]:
        caller.require_tool("agent_request:cancel")
        clean_id = require_identity(request_id, field_name="request_id", max_length=64)
        fp_payload = {"request_id": clean_id}

        # Pre-flight inline expiration in its own committed tx.
        t_check = now_ms()
        with self._tx.read() as uow:
            pre = uow.approvals.get_by_id(clean_id)
        if (
            pre is not None
            and pre.requester_session_id == caller.session.session_id
            and pre.status is ApprovalStatus.PENDING
            and pre.expires_at_ms <= t_check
        ):
            expired_now, enqueued = _expire_pending_request_in_separate_tx(
                self._tx, request_id=clean_id, policy=self._policy, t_now=t_check
            )
            if expired_now:
                if self._on_approval_updated is not None:
                    self._on_approval_updated(clean_id)
                if enqueued and self._on_outbox_enqueued is not None:
                    self._on_outbox_enqueued()

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            req = uow.approvals.get_by_id(clean_id)
            if req is None or req.requester_session_id != caller.session.session_id:
                raise NotFoundError(f"ApprovalRequest '{clean_id}' was not found.")
            if req.status is ApprovalStatus.EXPIRED:
                raise ConflictError(
                    f"ApprovalRequest '{clean_id}' has already expired.",
                    code=DomainErrorCode.APPROVAL_EXPIRED,
                )
            if req.status is not ApprovalStatus.PENDING:
                raise ConflictError(
                    f"ApprovalRequest '{clean_id}' is already in terminal status '{req.status.value}'.",
                    code=DomainErrorCode.APPROVAL_NOT_PENDING,
                )
            cancelled = dataclasses.replace(
                req,
                status=ApprovalStatus.CANCELLED,
                decision_reason="cancelled_by_requester",
                decided_by_actor=caller.actor_key,
                decided_at_ms=t_now,
                version=req.version + 1,
                updated_at_ms=t_now,
            )
            uow.approvals.update(cancelled, expected_version=req.version)
            # Active requester cancel emits NO APPROVAL_RESULT delivery task!
            return {"request": cancelled.to_requester_dict()}

        receipt, replayed = self._idempotency.execute(
            caller=caller,
            command_name="agent_request:cancel",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
            required_tool="agent_request:cancel",
        )
        if not replayed and self._on_approval_updated is not None:
            self._on_approval_updated(clean_id)
        return receipt


class ListMyApprovalRequestsHandler:
    """`collab_query(action='requests')`: requester-only sanitized listing or point lookup."""

    def __init__(self, *, tx: TransactionManager) -> None:
        self._tx = tx

    def handle(
        self,
        *,
        caller: CallerContext,
        request_id: str | None = None,
        status: str | None = None,
        after_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        caller.require_tool("collab_query:requests")
        if request_id is not None:
            clean_id = require_identity(
                request_id, field_name="request_id", max_length=64
            )
            with self._tx.read() as uow:
                req = uow.approvals.get_by_id(clean_id)
                if req is None or req.requester_session_id != caller.session.session_id:
                    raise NotFoundError(f"ApprovalRequest '{clean_id}' was not found.")
                return {"requests": [req.to_requester_dict()]}

        if type(limit) is not int or not (1 <= limit <= 200):
            raise ValidationError("limit must be between 1 and 200.")
        status_enum = ApprovalStatus(status) if status is not None else None
        after_key = after_id.strip() if after_id else ""
        with self._tx.read() as uow:
            rows = uow.approvals.list_requests(
                requester_session_id=caller.session.session_id,
                status=status_enum,
                after_id=after_key,
                limit=limit,
            )
        return {
            "next_after_id": (rows[-1].request_id if len(rows) == limit else None),
            "requests": [r.to_requester_dict() for r in rows],
        }


class ListControlApprovalsHandler:
    """Control Plane listing of approval requests with authoritative `pending_count`."""

    def __init__(self, *, tx: TransactionManager) -> None:
        self._tx = tx

    def handle(
        self,
        *,
        caller: ControlActor,
        status: str | None = None,
        kind: str | None = None,
        after_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        _require_control_actor(caller)
        if type(limit) is not int or not (1 <= limit <= 200):
            raise ValidationError("limit must be between 1 and 200.")
        status_enum = ApprovalStatus(status) if status is not None else None
        kind_enum = ApprovalKind(kind) if kind is not None else None
        after_key = after_id.strip() if after_id else ""
        with self._tx.read() as uow:
            rows = uow.approvals.list_requests(
                status=status_enum,
                kind=kind_enum,
                after_id=after_key,
                limit=limit,
            )
            pending_count = uow.approvals.count_pending()
            items: list[dict[str, Any]] = []
            for r in rows:
                sess = uow.sessions.get_by_id(r.requester_session_id)
                req_status = sess.status.value if sess is not None else "deleted"
                items.append(r.to_operator_dict(requester_status=req_status))
        return {
            "approvals": items,
            "next_after_id": (rows[-1].request_id if len(rows) == limit else None),
            "pending_count": pending_count,
        }


class GetControlApprovalDetailHandler:
    """Control Plane full detail view for review dialog (plus live target_agent & available secret ref names)."""

    def __init__(
        self,
        *,
        tx: TransactionManager,
        secret_references: Mapping[str, str] | None = None,
    ) -> None:
        self._tx = tx
        self._secrets: Mapping[str, str] = secret_references or {}

    def handle(
        self,
        *,
        caller: ControlActor,
        request_id: str,
    ) -> dict[str, Any]:
        _require_control_actor(caller)
        clean_id = require_identity(request_id, field_name="request_id", max_length=64)
        with self._tx.read() as uow:
            req = uow.approvals.get_by_id(clean_id)
            if req is None:
                raise NotFoundError(f"ApprovalRequest '{clean_id}' was not found.")
            sess = uow.sessions.get_by_id(req.requester_session_id)
            req_status = sess.status.value if sess is not None else "deleted"
            target_agent_detail: dict[str, Any] | None = None
            target_version_drifted = False
            if req.target_agent_id is not None:
                ag = uow.agents.get_by_id(req.target_agent_id)
                if ag is not None:
                    target_agent_detail = serialize_agent(ag)
                    if (
                        req.target_agent_version_at_submit is not None
                        and ag.version != req.target_agent_version_at_submit
                    ):
                        target_version_drifted = True
        return {
            "approval": req.to_operator_dict(requester_status=req_status),
            "available_secret_refs": sorted(self._secrets.keys()),
            "scope_notice": "Approved environments and workspaces become shared resources across this instance (requester receives no exclusive privilege).",
            "target_agent": target_agent_detail,
            "target_agent_version_drifted": target_version_drifted,
        }


class ProbeApprovalDraftHandler:
    """Operator-initiated read-only connectivity/directory probe of an unpersisted approval draft."""

    def __init__(
        self,
        *,
        tx: TransactionManager,
        policy: ServerSecurityPolicy,
        probe: ProbeAgentRuntimeHandler,
    ) -> None:
        self._tx = tx
        self._policy = policy
        self._probe = probe

    async def handle(
        self,
        *,
        caller: ControlActor,
        request_id: str,
        draft_payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        _require_control_actor(caller)
        clean_id = require_identity(request_id, field_name="request_id", max_length=64)
        with self._tx.read() as uow:
            req = uow.approvals.get_by_id(clean_id)
            if req is None:
                raise NotFoundError(f"ApprovalRequest '{clean_id}' was not found.")
            target_agent = (
                uow.agents.get_by_id(req.target_agent_id)
                if req.target_agent_id is not None
                else None
            )

        if req.kind is ApprovalKind.REGISTER_AGENT:
            canon = validate_register_agent_final_payload(draft_payload)
            ephemeral = _build_ephemeral_agent_from_payload(canon, t_now=now_ms())
            self._policy.validate_agent_registration_constraints(ephemeral)
            draft_sha = compute_approval_payload_sha256(canon)
            probe_result = await self._probe.probe_agent_object(
                ephemeral,
                include_agent_ref=False,
                probe_registered_workspaces=True,
            )
            return {
                "draft_sha256": draft_sha,
                "probe": probe_result,
                "request_id": clean_id,
            }

        if target_agent is None:
            raise NotFoundError("Target RegisteredAgent no longer exists.")
        is_posix = target_agent.transport_kind is TransportKind.SSH_PROCESS
        if req.session_creation is not None:
            if (
                req.status is not ApprovalStatus.PENDING
                or target_agent.status is not AgentStatus.ACTIVE
                or req.expires_at_ms <= now_ms()
            ):
                raise ConflictError("Only live session requests can be probed.")
            if target_agent.version != req.target_agent_version_at_submit:
                raise ConflictError(
                    "Target changed since submission. Resubmit before probing."
                )
            draft_sha = compute_approval_payload_sha256(draft_payload)
            if draft_sha != req.original_payload_sha256:
                raise ValidationError("Cannot modify a session creation request.")
            directories = tuple(
                e["path"] for e in draft_payload["session_creation"]["workspaces"]
            )
        else:
            canon_ws = validate_add_workspace_final_payload(
                draft_payload, is_posix=is_posix
            )
            directories = (canon_ws["workspace_path"],)
            draft_sha = compute_approval_payload_sha256(canon_ws)
        for path in directories:
            self._policy.validate_workspace_path_allowed(
                path, is_posix=is_posix, field_name="workspace_path"
            )
        probe_result = await self._probe.probe_directories_for_agent(
            agent=target_agent, directories=directories
        )
        return {
            "draft_sha256": draft_sha,
            "probe": probe_result,
            "request_id": clean_id,
        }


class ApproveRequestHandler:
    """Single-TX atomic operator approval with dual-SHA256 verification, version guard, and post-commit hooks."""

    def __init__(
        self,
        *,
        tx: TransactionManager,
        idempotency: IdempotencyExecutor,
        policy: ServerSecurityPolicy,
        register_agent: RegisterAgentHandler,
        update_agent: UpdateAgentHandler,
        instantiation: ManagedAgentInstantiation,
        on_approval_updated: Callable[[str], None] | None = None,
        on_outbox_enqueued: Callable[[], None] | None = None,
        on_post_approve_model_refresh: Callable[[int], None] | None = None,
    ) -> None:
        self._tx = tx
        self._idempotency = idempotency
        self._policy = policy
        self._register_agent = register_agent
        self._update_agent = update_agent
        self._instantiation = instantiation
        self._on_approval_updated = on_approval_updated
        self._on_outbox_enqueued = on_outbox_enqueued
        self._on_post_approve_model_refresh = on_post_approve_model_refresh

    def bind_notifiers(
        self,
        *,
        on_approval_updated: Callable[[str], None] | None = None,
        on_outbox_enqueued: Callable[[], None] | None = None,
        on_post_approve_model_refresh: Callable[[int], None] | None = None,
    ) -> None:
        self._on_approval_updated = on_approval_updated
        self._on_outbox_enqueued = on_outbox_enqueued
        self._on_post_approve_model_refresh = on_post_approve_model_refresh

    def handle(
        self,
        *,
        caller: ControlActor,
        operation_id: str,
        request_id: str,
        expected_original_sha256: str,
        final_payload: Mapping[str, Any],
        expected_final_sha256: str,
        expected_target_agent_version: int | None = None,
        decision_reason: str | None = None,
        refresh_models_after_approve: bool = False,
    ) -> dict[str, Any]:
        _require_control_actor(caller)
        clean_id = require_identity(request_id, field_name="request_id", max_length=64)
        exp_orig = require_sha256(
            expected_original_sha256, field_name="expected_original_sha256"
        )
        exp_final = require_sha256(
            expected_final_sha256, field_name="expected_final_sha256"
        )
        if not isinstance(final_payload, Mapping):
            raise ValidationError("final_payload must be an object.")
        raw_final_sha = compute_approval_payload_sha256(final_payload)
        reason_clean = (
            decision_reason.strip()
            if isinstance(decision_reason, str) and decision_reason.strip()
            else None
        )

        # Pre-flight inline expiration in its own dedicated short tx.
        t_check = now_ms()
        with self._tx.read() as uow:
            pre = uow.approvals.get_by_id(clean_id)
        if (
            pre is not None
            and pre.status is ApprovalStatus.PENDING
            and pre.expires_at_ms <= t_check
        ):
            expired_now, enqueued_exp = _expire_pending_request_in_separate_tx(
                self._tx, request_id=clean_id, policy=self._policy, t_now=t_check
            )
            if expired_now:
                if self._on_approval_updated is not None:
                    self._on_approval_updated(clean_id)
                if enqueued_exp and self._on_outbox_enqueued is not None:
                    self._on_outbox_enqueued()

        fp_payload = {
            "decision_reason": reason_clean,
            "expected_final_sha256": exp_final,
            "expected_original_sha256": exp_orig,
            "expected_target_agent_version": expected_target_agent_version,
            "final_payload_sha256": raw_final_sha,
            "refresh_models_after_approve": bool(refresh_models_after_approve),
            "request_id": clean_id,
        }
        enqueued_delivery = False
        refresh_agent_ids: list[int] = []

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            nonlocal enqueued_delivery
            req = uow.approvals.get_by_id(clean_id)
            if req is None:
                raise NotFoundError(f"ApprovalRequest '{clean_id}' was not found.")
            if req.status is ApprovalStatus.EXPIRED:
                raise ConflictError(
                    f"ApprovalRequest '{clean_id}' has expired and cannot be approved.",
                    code=DomainErrorCode.APPROVAL_EXPIRED,
                )
            if req.status is not ApprovalStatus.PENDING:
                raise ConflictError(
                    f"ApprovalRequest '{clean_id}' is already in terminal status '{req.status.value}'.",
                    code=DomainErrorCode.APPROVAL_NOT_PENDING,
                )
            if req.expires_at_ms <= t_now:
                raise ConflictError(
                    "Approval expired while waiting for the write lock.",
                    code=DomainErrorCode.APPROVAL_EXPIRED,
                )
            if not hmac.compare_digest(exp_orig, req.original_payload_sha256):
                raise ConflictError(
                    "expected_original_sha256 does not match the stored original request; refresh and review again.",
                    code=DomainErrorCode.APPROVAL_DIGEST_MISMATCH,
                )

            resulting_agent: RegisteredAgent
            resulting_ws_name: str | None = None

            if req.kind is ApprovalKind.REGISTER_AGENT:
                canon_final = validate_register_agent_final_payload(final_payload)
                canon_final_sha = compute_approval_payload_sha256(canon_final)
                if not (
                    hmac.compare_digest(exp_final, raw_final_sha)
                    or hmac.compare_digest(exp_final, canon_final_sha)
                ):
                    raise ConflictError(
                        "expected_final_sha256 does not match final_payload; approval rejected to prevent tampering.",
                        code=DomainErrorCode.APPROVAL_DIGEST_MISMATCH,
                    )
                resulting_agent = self._register_agent.insert_agent_in_transaction(
                    uow,
                    name=canon_final["name"],
                    description=canon_final["description"],
                    wakeup_mode=AgentWakeupMode.SDK_DRIVER,
                    transport=canon_final["transport"],
                    driver_kind=AgentDriverKind(canon_final["driver_kind"]),
                    driver_config=canon_final["driver_config"],
                    launch_spec=canon_final["launch_spec"],
                    mcp_callback=canon_final["mcp_callback"],
                    workspaces=canon_final["workspaces"],
                    allowed_permission_modes=canon_final["allowed_permission_modes"],
                    default_model=canon_final["default_model"],
                    max_live_sessions=canon_final["max_live_sessions"],
                    t_now=t_now,
                )
                if refresh_models_after_approve:
                    refresh_agent_ids.append(resulting_agent.agent_id)
            else:
                if req.target_agent_id is None:
                    raise ConflictError(
                        "add_workspace approval is missing target_agent_id."
                    )
                target_agent = uow.agents.get_by_id(req.target_agent_id)
                if target_agent is None:
                    raise NotFoundError("Target RegisteredAgent no longer exists.")
                if target_agent.status is not AgentStatus.ACTIVE:
                    raise ConflictError(
                        f"Target RegisteredAgent '{target_agent.name}' is disabled."
                    )
                required_ver = (
                    expected_target_agent_version
                    if expected_target_agent_version is not None
                    else req.target_agent_version_at_submit
                )
                if required_ver is not None and target_agent.version != required_ver:
                    raise ConflictError(
                        f"Target RegisteredAgent '{target_agent.name}' changed since review "
                        f"(expected version {required_ver}, actual {target_agent.version}); refresh and re-approve.",
                        code=DomainErrorCode.TARGET_AGENT_VERSION_CONFLICT,
                    )
                intent = req.session_creation
                if intent is not None:
                    # Only the original intent is executable. A freshly signed edited draft is not sufficient.
                    canon_final = req.original_payload
                    canon_final_sha = compute_approval_payload_sha256(canon_final)
                    if not (
                        raw_final_sha
                        == exp_final
                        == req.original_payload_sha256
                        == canon_final_sha
                    ):
                        raise ConflictError(
                            "Session creation must be approved unchanged.",
                            code=DomainErrorCode.APPROVAL_DIGEST_MISMATCH,
                        )
                    requester = uow.sessions.get_by_id(req.requester_session_id)
                    source = uow.agents.get_by_id(req.requester_agent_id)
                    if (
                        requester is None
                        or requester.status is not AgentSessionStatus.ACTIVE
                        or requester.agent_id != req.requester_agent_id
                        or source is None
                        or source.status is not AgentStatus.ACTIVE
                    ):
                        raise ConflictError(
                            "The requesting session or environment is no longer active."
                        )
                    session = self._instantiation.prepare_approved_session(
                        target_agent, intent, t_now=t_now
                    )
                    additions = SessionWorkspaces.reviewed_additions(
                        target_agent, intent["workspaces"]
                    )
                else:
                    canon_final = validate_add_workspace_final_payload(
                        final_payload,
                        is_posix=target_agent.transport_kind
                        is TransportKind.SSH_PROCESS,
                    )
                    canon_final_sha = compute_approval_payload_sha256(canon_final)
                    if not (
                        hmac.compare_digest(exp_final, raw_final_sha)
                        or hmac.compare_digest(exp_final, canon_final_sha)
                    ):
                        raise ConflictError(
                            "expected_final_sha256 does not match final_payload; approval rejected to prevent tampering.",
                            code=DomainErrorCode.APPROVAL_DIGEST_MISMATCH,
                        )
                    ws_entry = WorkspaceEntry(
                        name=canon_final["workspace_name"],
                        path=canon_final["workspace_path"],
                        description=canon_final["workspace_description"],
                    )
                    additions = (ws_entry,)
                    resulting_ws_name = ws_entry.name
                resulting_agent = self._update_agent.append_workspaces_in_transaction(
                    uow,
                    existing=target_agent,
                    workspaces=additions,
                    t_now=t_now,
                )
                if intent is not None:
                    uow.sessions.insert(session)

            approved = dataclasses.replace(
                req,
                status=ApprovalStatus.APPROVED,
                final_payload=canon_final,
                final_payload_sha256=canon_final_sha,
                decision_reason=reason_clean,
                decided_by_actor=caller.actor_key,
                resulting_agent_id=resulting_agent.agent_id,
                resulting_agent_name_snapshot=resulting_agent.name,
                resulting_workspace_name=resulting_ws_name,
                decided_at_ms=t_now,
                version=req.version + 1,
                updated_at_ms=t_now,
            )
            uow.approvals.update(approved, expected_version=req.version)
            if _enqueue_approval_result_task_if_eligible(
                uow, req=approved, policy=self._policy, t_now=t_now
            ):
                enqueued_delivery = True

            sess = uow.sessions.get_by_id(approved.requester_session_id)
            req_status = sess.status.value if sess is not None else "deleted"
            return {
                "agent_detail": serialize_agent(resulting_agent),
                "approval": approved.to_operator_dict(requester_status=req_status),
            }

        receipt, replayed = self._idempotency.execute(
            caller=caller,
            command_name="control_approval_approve",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
        )
        if not replayed:
            if self._on_approval_updated is not None:
                self._on_approval_updated(clean_id)
            if enqueued_delivery and self._on_outbox_enqueued is not None:
                self._on_outbox_enqueued()
            if refresh_agent_ids and self._on_post_approve_model_refresh is not None:
                self._on_post_approve_model_refresh(refresh_agent_ids[0])
        return receipt


class RejectRequestHandler:
    """Operator rejection requiring an explicit reason, enqueuing APPROVAL_RESULT when eligible."""

    def __init__(
        self,
        *,
        tx: TransactionManager,
        idempotency: IdempotencyExecutor,
        policy: ServerSecurityPolicy,
        on_approval_updated: Callable[[str], None] | None = None,
        on_outbox_enqueued: Callable[[], None] | None = None,
    ) -> None:
        self._tx = tx
        self._idempotency = idempotency
        self._policy = policy
        self._on_approval_updated = on_approval_updated
        self._on_outbox_enqueued = on_outbox_enqueued

    def bind_notifiers(
        self,
        *,
        on_approval_updated: Callable[[str], None] | None = None,
        on_outbox_enqueued: Callable[[], None] | None = None,
    ) -> None:
        self._on_approval_updated = on_approval_updated
        self._on_outbox_enqueued = on_outbox_enqueued

    def handle(
        self,
        *,
        caller: ControlActor,
        operation_id: str,
        request_id: str,
        reason: str,
    ) -> dict[str, Any]:
        _require_control_actor(caller)
        clean_id = require_identity(request_id, field_name="request_id", max_length=64)
        clean_reason = require_non_empty_text(
            reason, field_name="reason", max_length=2000
        )

        # Pre-flight inline expiration in its own committed tx.
        t_check = now_ms()
        with self._tx.read() as uow:
            pre = uow.approvals.get_by_id(clean_id)
        if (
            pre is not None
            and pre.status is ApprovalStatus.PENDING
            and pre.expires_at_ms <= t_check
        ):
            expired_now, enqueued_exp = _expire_pending_request_in_separate_tx(
                self._tx, request_id=clean_id, policy=self._policy, t_now=t_check
            )
            if expired_now:
                if self._on_approval_updated is not None:
                    self._on_approval_updated(clean_id)
                if enqueued_exp and self._on_outbox_enqueued is not None:
                    self._on_outbox_enqueued()

        fp_payload = {"reason": clean_reason, "request_id": clean_id}
        enqueued_delivery = False

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            nonlocal enqueued_delivery
            req = uow.approvals.get_by_id(clean_id)
            if req is None:
                raise NotFoundError(f"ApprovalRequest '{clean_id}' was not found.")
            if req.status is ApprovalStatus.EXPIRED:
                raise ConflictError(
                    f"ApprovalRequest '{clean_id}' has already expired.",
                    code=DomainErrorCode.APPROVAL_EXPIRED,
                )
            if req.status is not ApprovalStatus.PENDING:
                raise ConflictError(
                    f"ApprovalRequest '{clean_id}' is already in terminal status '{req.status.value}'.",
                    code=DomainErrorCode.APPROVAL_NOT_PENDING,
                )
            rejected = dataclasses.replace(
                req,
                status=ApprovalStatus.REJECTED,
                decision_reason=clean_reason,
                decided_by_actor=caller.actor_key,
                decided_at_ms=t_now,
                version=req.version + 1,
                updated_at_ms=t_now,
            )
            uow.approvals.update(rejected, expected_version=req.version)
            if _enqueue_approval_result_task_if_eligible(
                uow, req=rejected, policy=self._policy, t_now=t_now
            ):
                enqueued_delivery = True
            sess = uow.sessions.get_by_id(rejected.requester_session_id)
            req_status = sess.status.value if sess is not None else "deleted"
            return {"approval": rejected.to_operator_dict(requester_status=req_status)}

        receipt, replayed = self._idempotency.execute(
            caller=caller,
            command_name="control_approval_reject",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
        )
        if not replayed:
            if self._on_approval_updated is not None:
                self._on_approval_updated(clean_id)
            if enqueued_delivery and self._on_outbox_enqueued is not None:
                self._on_outbox_enqueued()
        return receipt


class ApprovalExpirationSweeper:
    """Background lifespan sweeper transitioning expired pending approval requests in ALL server modes."""

    def __init__(
        self,
        *,
        tx: TransactionManager,
        policy: ServerSecurityPolicy,
        on_approval_updated: Callable[[str], None] | None = None,
        on_outbox_enqueued: Callable[[], None] | None = None,
    ) -> None:
        self._tx = tx
        self._policy = policy
        self._on_approval_updated = on_approval_updated
        self._on_outbox_enqueued = on_outbox_enqueued

    def bind_notifiers(
        self,
        *,
        on_approval_updated: Callable[[str], None] | None = None,
        on_outbox_enqueued: Callable[[], None] | None = None,
    ) -> None:
        self._on_approval_updated = on_approval_updated
        self._on_outbox_enqueued = on_outbox_enqueued

    def sweep_once(self, *, current_ms: int | None = None) -> int:
        t_now = current_ms if current_ms is not None else now_ms()
        with self._tx.read() as uow:
            candidates = uow.approvals.list_expired_pending(now_ms=t_now, limit=100)
        expired_ids: list[str] = []
        enqueued_any = False
        for req in candidates:
            expired_now, enqueued = _expire_pending_request_in_separate_tx(
                self._tx,
                request_id=req.request_id,
                policy=self._policy,
                t_now=t_now,
            )
            if expired_now:
                expired_ids.append(req.request_id)
                if enqueued:
                    enqueued_any = True
        if expired_ids and self._on_approval_updated is not None:
            for rid in expired_ids:
                self._on_approval_updated(rid)
        if enqueued_any and self._on_outbox_enqueued is not None:
            self._on_outbox_enqueued()
        return len(expired_ids)
