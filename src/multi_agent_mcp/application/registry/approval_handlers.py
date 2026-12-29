"""Autonomous approval submission, cancellation, human one-click approval/rejection, draft probe, and TTL expiration."""

from __future__ import annotations

import copy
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
from multi_agent_mcp.application.registry.native_identity import NativeConversationIndex
from multi_agent_mcp.application.registry.native_import import (
    ImportConversationHandler,
    VerifiedConversation,
)
from multi_agent_mcp.application.registry.probe_handler import ProbeAgentRuntimeHandler
from multi_agent_mcp.application.registry.project_handlers import (
    apply_projects,
    require_projects,
)
from multi_agent_mcp.application.registry.targeted_requests import (
    insert_targeted_request,
)
from multi_agent_mcp.domain.canonical import (
    canonical_sha256,
    format_entity_id,
    now_ms,
    require_identity,
    require_non_empty_text,
    require_sha256,
    require_single_line_name,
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
    canonical_native_id,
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
from multi_agent_mcp.domain.model.project import (
    parse_project_ids,
    project_ids_field,
    public_project_ids,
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


def _pending_submission(receipt: dict[str, Any]) -> dict[str, Any]:
    """Expose the same top-level request ID for fresh and replayed submissions.

    Keep the committed request snapshot and command key stable in the ledger.
    Current approval progress is read separately via my_requests.
    """
    return {**receipt["request"], "status": "pending_approval"}


class SubmitApprovalRequestHandler:
    """Receive requests for an environment, a workspace or an existing native conversation."""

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
        caller.require_tool("environment_request:register")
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
            required_tool="environment_request:register",
        )
        if not replayed and created_id and self._on_approval_updated is not None:
            self._on_approval_updated(created_id[0])
        return _pending_submission(receipt)

    def submit_add_workspace(
        self,
        *,
        caller: CallerContext,
        operation_id: str,
        target_agent_ref: NamedEntityRef,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        caller.require_tool("environment_request:add_workspace")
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
            req = insert_targeted_request(
                uow,
                kind=ApprovalKind.ADD_WORKSPACE,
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
            required_tool="environment_request:add_workspace",
        )
        if not replayed and created_id and self._on_approval_updated is not None:
            self._on_approval_updated(created_id[0])
        return _pending_submission(receipt)

    def submit_import_conversation(
        self,
        *,
        caller: CallerContext,
        operation_id: str,
        target_agent_ref: NamedEntityRef,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Resolve an exact, public managed binding or queue a private review. Never run a driver here."""
        action = "agent_add:import"
        caller.require_tool(action)
        if set(payload) - {"name", "external_session_id", "reason", "project_ids"}:
            raise ValidationError(
                "Provide external_session_id, name, reason and optional project_ids."
            )
        projects = parse_project_ids(payload.get("project_ids", ()))
        raw = require_identity(
            payload.get("external_session_id"), field_name="external_session_id"
        )
        if (
            raw in {".", ".."}
            or any(ch in raw for ch in "/\\=")
            or raw.startswith(("agt_", "env_", "cht_"))
        ):
            raise ValidationError(
                "Pass the native conversation ID only, without a path, prefix or conversation=."
            )
        suggested = require_single_line_name(
            payload.get("name"), field_name="name", max_length=128
        )
        reason = require_non_empty_text(
            payload.get("reason"), field_name="reason", max_length=2000
        )
        command = dict(
            caller=caller,
            operation_id=operation_id,
            command_name="agent_request:import_conversation",
            fingerprint_payload={
                **project_ids_field(projects),
                "environment": target_agent_ref.to_dict(),
                "external_session_id": raw,
                "name": suggested,
                "reason": reason,
            },
        )
        prepared = self._idempotency.prepare(**command, required_tool=action)
        if isinstance(prepared, dict):
            return prepared
        with self._tx.read() as uow:
            env = EntityQualifier.qualify_agent(uow, target_agent_ref)
        if env.wakeup_mode is not AgentWakeupMode.SDK_DRIVER:
            raise ValidationError(
                "Choose a managed environment from collab_query(environments)."
            )
        ns = env.native_conversation_namespace()
        key = canonical_native_id(ns, raw)
        dedup = canonical_sha256([ns, key])
        kind = ApprovalKind.IMPORT_CONVERSATION
        self._expire_stale_duplicate_if_needed(
            requester_session_id=caller.session.session_id,
            kind=kind,
            dedup_key=dedup,
            target_agent_id=env.agent_id,
        )
        created: list[str] = []

        def submit(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            target = EntityQualifier.qualify_agent(uow, target_agent_ref)
            if target.version != env.version:
                raise ConflictError(
                    "Environment changed. Refresh environments before requesting import."
                )
            require_projects(uow, projects)
            index = NativeConversationIndex(uow, ns, external_id=key)
            state, owner = index.binding(key)
            if (
                state == "managed"
                and owner is not None
                and owner.discoverable
                and owner.agent_id == target.agent_id
            ):
                if projects:
                    raise ConflictError(
                        "This conversation already belongs to an Agent. Omit project_ids to retrieve it."
                    )
                return {
                    "status": "existing",
                    "agent": NamedEntityRef.of(
                        owner.name, owner.session_id, entity_kind="agent"
                    ).to_dict(),
                }
            duplicate = uow.approvals.find_pending_duplicate(
                requester_session_id=caller.session.session_id,
                kind=kind,
                dedup_key=dedup,
                target_agent_id=target.agent_id,
            )
            if duplicate:
                if duplicate.requested_project_ids != projects:
                    raise ConflictError(
                        "Pending import has different projects. Cancel it before resubmitting."
                    )
                return {
                    "status": "pending_approval",
                    "request_id": duplicate.request_id,
                    "requested_project_ids": public_project_ids(
                        duplicate.requested_project_ids
                    ),
                }
            req = insert_targeted_request(
                uow,
                caller=caller,
                kind=kind,
                target_agent=target,
                display_name=suggested,
                dedup_key=dedup,
                canon={
                    **project_ids_field(projects),
                    "external_session_id": key,
                    "name": suggested,
                    "reason": reason,
                    "binding": index.review(key),
                },
                t_now=t_now,
                ttl_ms=self._policy.approval_request_ttl_ms,
            )
            created.append(req.request_id)
            return {
                "status": "pending_approval",
                "request_id": req.request_id,
                "requested_project_ids": public_project_ids(req.requested_project_ids),
            }

        receipt, replayed = self._idempotency.commit(prepared, action=submit)
        if not replayed and created and self._on_approval_updated is not None:
            self._on_approval_updated(created[0])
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
    """`my_requests(action='cancel')`: requester cancels own pending request (ZERO APPROVAL_RESULT delivery)."""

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
        caller.require_tool("my_requests:cancel")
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
            required_tool="my_requests:cancel",
        )
        if not replayed and self._on_approval_updated is not None:
            self._on_approval_updated(clean_id)
        return receipt


class MyApprovalRequestsHandler:
    """Only the requester can read a sanitized request or list their own submissions."""

    def __init__(self, *, tx: TransactionManager) -> None:
        self._tx = tx

    def get(self, *, caller: CallerContext, request_id: str) -> dict[str, Any]:
        caller.require_tool("my_requests:get")
        clean_id = require_identity(request_id, field_name="request_id", max_length=64)
        with self._tx.read() as uow:
            req = uow.approvals.get_by_id(clean_id)
            if req is None or req.requester_session_id != caller.session.session_id:
                raise NotFoundError(f"ApprovalRequest '{clean_id}' was not found.")
            return {"request": req.to_requester_dict()}

    def list_requests(
        self,
        *,
        caller: CallerContext,
        status: str | None = None,
        after_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        caller.require_tool("my_requests:list")
        if type(limit) is not int or not (1 <= limit <= 200):
            raise ValidationError("limit must be between 1 and 200.")
        status_enum = ApprovalStatus(status) if status is not None else None
        after_key = after_id.strip() if after_id else ""
        with self._tx.read() as uow:
            rows = uow.approvals.list_requests(
                requester_session_id=caller.session.session_id,
                status=status_enum,
                after_id=after_key,
                limit=limit + 1,
            )
        return {
            "next_after_id": rows[limit - 1].request_id if len(rows) > limit else None,
            "requests": [r.to_requester_dict() for r in rows[:limit]],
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
            requested_projects = []
            for pid in req.requested_project_ids:
                try:
                    requested_projects.append(uow.projects.require(pid).reference())
                except NotFoundError:
                    requested_projects.append(
                        {
                            "id": format_entity_id(pid, entity_kind="project"),
                            "name": None,
                        }
                    )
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
            "requested_projects": requested_projects,
            "approval": req.to_operator_dict(requester_status=req_status),
            "available_secret_refs": sorted(self._secrets.keys()),
            "scope_notice": "导入后协作者将公开可见，可被其他协作者邀请或私聊。不会公开原生对话记录。已有隐藏身份不会因申请而公开。"
            if req.kind is ApprovalKind.IMPORT_CONVERSATION
            else "Approved environments and workspaces become shared resources across this instance (requester receives no exclusive privilege).",
            "target_agent": target_agent_detail,
            "target_agent_version_drifted": target_version_drifted,
        }


def _validate_import_review(
    req: ApprovalRequest, final_payload: Mapping[str, Any]
) -> None:
    if set(final_payload) - {
        "name",
        "workspace_root",
        "workspace_revision",
        "adopt_session_id",
        "discoverable",
        "runtime_config",
        "model",
    }:
        raise ValidationError(
            "Import review cannot change the environment or native ID."
        )
    if final_payload.get("discoverable") is not True:
        raise ValidationError(
            "Confirm that the collaborator may be discovered before approval."
        )
    require_single_line_name(
        final_payload.get("name"), field_name="name", max_length=128
    )
    require_sha256(
        final_payload.get("workspace_revision"), field_name="workspace_revision"
    )
    require_non_empty_text(
        final_payload.get("workspace_root"),
        field_name="workspace_root",
        max_length=4096,
    )
    expected = req.original_payload["binding"]["session"]
    if expected and req.requested_project_ids:
        raise ConflictError("已有身份不能经导入申请修改项目，请拒绝后重新申请。")
    if final_payload.get("adopt_session_id") != (
        expected["id"] if expected else None
    ) or (expected and final_payload["name"] != expected["name"]):
        raise ConflictError(
            "Explicitly confirm the exact enrolled identity. Its name cannot be changed."
        )
    if final_payload.get("runtime_config") is not None and not isinstance(
        final_payload["runtime_config"], dict
    ):
        raise ValidationError("runtime_config must be an object.")
    if final_payload.get("model") is not None:
        require_identity(final_payload["model"], field_name="model")


def _require_active_requester(uow: UnitOfWork, req: ApprovalRequest) -> None:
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


def _import_environment(
    uow: UnitOfWork, req: ApprovalRequest, t_now: int
) -> RegisteredAgent:
    if req.status is not ApprovalStatus.PENDING or req.expires_at_ms <= t_now:
        raise ConflictError("Only live import requests can be reviewed.")
    if (
        compute_approval_payload_sha256(req.original_payload)
        != req.original_payload_sha256
    ):
        raise ConflictError(
            "Import request changed.", code=DomainErrorCode.APPROVAL_DIGEST_MISMATCH
        )
    env = (
        uow.agents.get_by_id(req.target_agent_id)
        if req.target_agent_id is not None
        else None
    )
    if (
        env is None
        or env.status is not AgentStatus.ACTIVE
        or env.wakeup_mode is not AgentWakeupMode.SDK_DRIVER
        or env.version != req.target_agent_version_at_submit
    ):
        raise ConflictError(
            "Import environment changed. Resubmit the request.",
            code=DomainErrorCode.TARGET_AGENT_VERSION_CONFLICT,
        )
    key = req.original_payload["external_session_id"]
    index = NativeConversationIndex(
        uow, env.native_conversation_namespace(), external_id=key
    )
    state, owner = index.binding(key)
    if (
        state not in ("new", "enrolled")
        or index.review(key) != req.original_payload["binding"]
    ):
        raise ConflictError(
            "原生对话已绑定、存在冲突或身份发生变化，请核实并重新申请。"
        )
    if owner is not None:
        parent = uow.agents.get_by_id(owner.agent_id)
        if (
            not owner.discoverable
            or parent is None
            or parent.status is not AgentStatus.ACTIVE
            or parent.wakeup_mode is not AgentWakeupMode.PULL_ONLY
        ):
            raise ConflictError(
                "已有身份未公开或不允许托管，无法通过此申请更改其可见性。"
            )
    return env


class ProbeApprovalDraftHandler:
    """Operator-initiated read-only connectivity/directory probe of an unpersisted approval draft."""

    def __init__(
        self,
        *,
        tx: TransactionManager,
        policy: ServerSecurityPolicy,
        probe: ProbeAgentRuntimeHandler,
        native_import: ImportConversationHandler,
    ) -> None:
        self._tx = tx
        self._policy = policy
        self._probe = probe
        self._native_import = native_import

    async def handle(
        self,
        *,
        caller: ControlActor,
        request_id: str,
        draft_payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        _require_control_actor(caller)
        clean_id = require_identity(request_id, field_name="request_id", max_length=64)

        def load_draft():
            with self._tx.read() as uow:
                req = uow.approvals.get_by_id(clean_id)
                if req is None:
                    raise NotFoundError(f"ApprovalRequest '{clean_id}' was not found.")
                if req.kind is ApprovalKind.IMPORT_CONVERSATION:
                    target_agent = _import_environment(uow, req, now_ms())
                else:
                    target_agent = (
                        uow.agents.get_by_id(req.target_agent_id)
                        if req.target_agent_id is not None
                        else None
                    )
            return req, target_agent

        req, target_agent = await self._tx.run(load_draft)

        if req.kind is ApprovalKind.IMPORT_CONVERSATION:
            assert target_agent is not None
            if draft_payload:
                raise ValidationError(
                    "Import lookup uses the immutable requested conversation ID only."
                )
            item = await self._native_import.inspect_target(
                caller=caller,
                env=target_agent,
                key=req.original_payload["external_session_id"],
            )
            return {
                "draft_sha256": item["workspace_revision"],
                "request_id": clean_id,
                "probe": {
                    "reachable": True,
                    "summary": "已核实原生对话记录。批准时会复核目录及当前身份。",
                    "conversation": item,
                },
            }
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
        on_committed: Callable[[], None],
        idempotency: IdempotencyExecutor,
        policy: ServerSecurityPolicy,
        register_agent: RegisterAgentHandler,
        update_agent: UpdateAgentHandler,
        instantiation: ManagedAgentInstantiation,
        native_import: ImportConversationHandler,
        on_approval_updated: Callable[[str], None] | None = None,
        on_outbox_enqueued: Callable[[], None] | None = None,
        on_post_approve_model_refresh: Callable[[int], None] | None = None,
    ) -> None:
        self._tx = tx
        self._on_committed = on_committed
        self._idempotency = idempotency
        self._policy = policy
        self._register_agent = register_agent
        self._update_agent = update_agent
        self._instantiation = instantiation
        self._native_import = native_import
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

    async def handle(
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
        final_payload = copy.deepcopy(dict(final_payload))
        raw_final_sha = compute_approval_payload_sha256(final_payload)
        reason_clean = (
            decision_reason.strip()
            if isinstance(decision_reason, str) and decision_reason.strip()
            else None
        )

        fp_payload = {
            "decision_reason": reason_clean,
            "expected_final_sha256": exp_final,
            "expected_original_sha256": exp_orig,
            "expected_target_agent_version": expected_target_agent_version,
            "final_payload_sha256": raw_final_sha,
            "refresh_models_after_approve": bool(refresh_models_after_approve),
            "request_id": clean_id,
        }
        command = dict(
            caller=caller,
            command_name="control_approval_approve",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
        )
        prepared = await self._tx.run(lambda: self._idempotency.prepare(**command))
        if isinstance(prepared, dict):
            return prepared

        # Pre-flight inline expiration in its own dedicated short tx.
        t_check = now_ms()

        def read_and_expire():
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
            return pre

        pre = await self._tx.run(read_and_expire)

        verified: VerifiedConversation | None = None
        if (
            pre is not None
            and pre.kind is ApprovalKind.IMPORT_CONVERSATION
            and pre.status is ApprovalStatus.PENDING
            and pre.expires_at_ms > t_check
        ):
            if pre.original_payload_sha256 != exp_orig or exp_final != raw_final_sha:
                raise ConflictError(
                    "Import request or review digest mismatch.",
                    code=DomainErrorCode.APPROVAL_DIGEST_MISMATCH,
                )
            if refresh_models_after_approve:
                raise ValidationError("Imports cannot refresh model catalogues.")
            _validate_import_review(pre, final_payload)
            if expected_target_agent_version != pre.target_agent_version_at_submit:
                raise ConflictError(
                    "Confirm the submitted environment version.",
                    code=DomainErrorCode.TARGET_AGENT_VERSION_CONFLICT,
                )

            def load_environment():
                with self._tx.read() as uow:
                    env = _import_environment(uow, pre, t_check)
                return env

            env = await self._tx.run(load_environment)
            verified = await self._native_import.verify(
                caller=caller,
                env=env,
                external_session_id=pre.original_payload["external_session_id"],
                workspace_root=final_payload["workspace_root"],
                workspace_revision=final_payload["workspace_revision"],
            )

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
            session = None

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
            elif req.kind is ApprovalKind.IMPORT_CONVERSATION:
                if (
                    verified is None
                    or pre is None
                    or pre.version != req.version
                    or verified.external_session_id
                    != req.original_payload["external_session_id"]
                ):
                    raise ConflictError("Import request changed. Review again.")
                resulting_agent = _import_environment(uow, req, t_now)
                _require_active_requester(uow, req)
                canon_final = dict(final_payload)
                canon_final_sha = raw_final_sha
                requested = req.requested_project_ids
                session, _ = self._native_import.commit(
                    uow,
                    projects=requested,
                    from_approval=True,
                    t_now=t_now,
                    agent=resulting_agent,
                    verified=verified,
                    name=canon_final["name"],
                    discoverable=True,
                    adopt_session_id=canon_final.get("adopt_session_id"),
                    model=canon_final.get("model"),
                    runtime_config=canon_final.get("runtime_config"),
                )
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
                    _require_active_requester(uow, req)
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
                    apply_projects(
                        uow,
                        "session",
                        session.session_id,
                        add=req.requested_project_ids,
                        approval=True,
                    )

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
                resulting_session_id=session.session_id if session else None,
                resulting_session_name_snapshot=session.name if session else None,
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

        def commit_decision():
            receipt, replayed = self._idempotency.commit(
                prepared,
                action=_exec,
            )
            if not replayed:
                if self._on_approval_updated is not None:
                    self._on_approval_updated(clean_id)
                self._on_committed()
                if enqueued_delivery and self._on_outbox_enqueued is not None:
                    self._on_outbox_enqueued()
                if (
                    refresh_agent_ids
                    and self._on_post_approve_model_refresh is not None
                ):
                    self._on_post_approve_model_refresh(refresh_agent_ids[0])
            return receipt

        receipt = await self._tx.run(commit_decision)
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
