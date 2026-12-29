"""Control-Plane AgentEnrollmentToken management & runtime `/api/v1/agent-auth/*` session lease handlers."""

from __future__ import annotations

import dataclasses
import hmac
import uuid
from collections.abc import Callable
from typing import Any

from multi_agent_mcp.application.common.caller import (
    ControlActor,
    EnrollmentCallerContext,
    LocalConsoleContext,
    OperatorContext,
    extract_enroll_claim_secret_body,
    extract_resume_secret_body,
    mint_bearer_token,
    mint_enrollment_token,
    mint_resume_secret,
)
from multi_agent_mcp.application.common.entity_qualifier import EntityQualifier
from multi_agent_mcp.application.common.idempotency import IdempotencyExecutor
from multi_agent_mcp.application.common.security_policy import ServerSecurityPolicy
from multi_agent_mcp.application.registry.handlers import (
    serialize_session,
    serialize_ticket_metadata,
)
from multi_agent_mcp.application.registry.lease_stream_registry import (
    LeaseStreamRegistry,
)
from multi_agent_mcp.application.registry.native_identity import (
    NativeConversationIndex,
    enrollment_namespace,
    host_for_namespace,
)
from multi_agent_mcp.domain.canonical import (
    compute_enrollment_identity_key_sha256,
    compute_pending_enroll_claim_sha256,
    format_entity_id,
    normalize_workspace_path,
    now_ms,
    parse_entity_id,
    require_client_identity_key,
    require_host_namespace,
    require_identity,
    require_session_description,
    require_single_line_name,
    sha256_text,
)
from multi_agent_mcp.domain.errors import (
    AuthenticationError,
    ConflictError,
    DomainError,
    DomainErrorCode,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)
from multi_agent_mcp.domain.model.agent import (
    AgentSession,
    AgentSessionStatus,
    AgentStatus,
    AgentWakeupMode,
    EmptySessionRuntimeConfig,
    EnrollmentIdentityKind,
    ModelCatalogMatch,
    RegisteredAgent,
    SessionBindingStatus,
)
from multi_agent_mcp.domain.model.common import IdGeneratorPort, NamedEntityRef
from multi_agent_mcp.domain.model.ticket import (
    AccessTicket,
    AgentEnrollmentToken,
    EnrollmentTokenStatus,
    TicketOrigin,
    TicketStatus,
)
from multi_agent_mcp.domain.ports.repositories import TransactionManager, UnitOfWork

_ALLOWED_SESSION_MODES = frozenset(
    {"ephemeral", "conversation", "persistent", "workspace"}
)
_NON_EPHEMERAL_MODES = frozenset({"conversation", "persistent", "workspace"})
_PENDING_ENROLL_CLAIM_TTL_MS = 300_000


def _require_control_actor(caller: ControlActor) -> None:
    if not isinstance(caller, (LocalConsoleContext, OperatorContext)):
        raise PermissionDeniedError(
            "Managing enrollment tokens requires Control Plane local console or operator authorization."
        )


def serialize_enrollment_token_metadata(
    token: AgentEnrollmentToken,
    *,
    agent: RegisteredAgent | None = None,
    active_leases: int | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "agent_id": format_entity_id(token.agent_id, entity_kind="agent"),
        "created_at_ms": token.created_at_ms,
        "default_discoverable": token.default_discoverable,
        "enrollment_id": token.enrollment_id,
        "expires_at_ms": token.expires_at_ms,
        "issued_by_actor": token.issued_by_actor,
        "label": token.label,
        "last_used_at_ms": token.last_used_at_ms,
        "lease_ttl_seconds": token.lease_ttl_seconds,
        "status": token.status.value,
        "ticket_ttl_seconds": token.ticket_ttl_seconds,
        "updated_at_ms": token.updated_at_ms,
        "version": token.version,
    }
    if agent is not None:
        payload["agent"] = NamedEntityRef.of(
            agent.name, agent.agent_id, entity_kind="agent"
        ).to_dict()
        payload["max_live_sessions"] = agent.max_live_sessions
        payload["wakeup_mode"] = agent.wakeup_mode.value
    if active_leases is not None:
        payload["active_leases"] = active_leases
    return payload


def _mint_lease_bound_ticket(
    uow: UnitOfWork,
    *,
    enrollment: AgentEnrollmentToken,
    session: AgentSession,
    lease_id: str,
    t_now: int,
) -> tuple[AccessTicket, str]:
    ticket_id = f"tk_enr_{uuid.uuid4().hex[:20]}"
    bearer_token, secret_hash = mint_bearer_token(ticket_id)
    expires_at_ms = t_now + enrollment.ticket_ttl_seconds * 1000
    if enrollment.expires_at_ms is not None:
        expires_at_ms = min(expires_at_ms, enrollment.expires_at_ms)
    ticket = AccessTicket(
        ticket_id=ticket_id,
        status=TicketStatus.ACTIVE,
        secret_sha256=secret_hash,
        session_id=session.session_id,
        ticket_origin=TicketOrigin.ENROLLMENT_LEASE,
        issued_by_actor=f"enrollment:{enrollment.enrollment_id}",
        expires_at_ms=expires_at_ms,
        issued_by_enrollment_id=enrollment.enrollment_id,
        issued_by_lease_id=lease_id,
        issued_by_runtime_id=None,
        version=0,
        created_at_ms=t_now,
        updated_at_ms=t_now,
    )
    uow.tickets.insert(ticket)
    return ticket, bearer_token


def _check_agent_live_capacity(
    uow: UnitOfWork,
    *,
    agent: RegisteredAgent,
    now_ms_val: int,
    exclude_session_id: int | None = None,
) -> None:
    """Enforce RegisteredAgent.max_live_sessions across ALL enrollment tokens of this agent."""
    if agent.max_live_sessions is None:
        return
    live_leases = uow.sessions.count_live_leases_for_agent(
        agent_id=agent.agent_id,
        now_ms=now_ms_val,
        exclude_session_id=exclude_session_id,
    )
    if live_leases >= agent.max_live_sessions:
        raise ConflictError(
            f"Agent '{agent.name}' has reached max_live_sessions ({agent.max_live_sessions}).",
            code=DomainErrorCode.AGENT_LIVE_SESSIONS_FULL,
            details={
                "agent_id": format_entity_id(agent.agent_id, entity_kind="agent"),
                "live_sessions": live_leases,
                "max_live_sessions": agent.max_live_sessions,
            },
        )


class IssueEnrollmentTokenHandler:
    """Control-Plane issuance of RegisteredAgent enrollment tokens (`mae1.`), strictly forbidding `sdk_driver`."""

    def __init__(
        self,
        *,
        on_committed: Callable[[], None],
        idempotency: IdempotencyExecutor,
        qualifier: EntityQualifier,
        policy: ServerSecurityPolicy,
    ) -> None:
        self._on_committed = on_committed
        self._idempotency = idempotency
        self._qualifier = qualifier
        self._policy = policy

    def handle(
        self,
        *,
        caller: ControlActor,
        operation_id: str,
        agent_ref: NamedEntityRef,
        label: str,
        default_discoverable: bool = True,
        lease_ttl_seconds: int = 180,
        ticket_ttl_seconds: int = 1800,
        ttl_seconds: int | None = None,
    ) -> dict[str, Any]:
        _require_control_actor(caller)
        cleaned_label = require_single_line_name(
            label, field_name="enrollment.label", max_length=128
        )
        if ttl_seconds is not None:
            if type(ttl_seconds) is not int or ttl_seconds < 60:
                raise ValidationError(
                    "ttl_seconds must be an integer >= 60 (or omitted for no expiry)."
                )
            if ttl_seconds > self._policy.max_ticket_ttl_seconds:
                raise PermissionDeniedError(
                    f"ttl_seconds {ttl_seconds} exceeds max_ticket_ttl_seconds ({self._policy.max_ticket_ttl_seconds})."
                )

        fp_payload = {
            "agent": agent_ref.to_dict(),
            "default_discoverable": bool(default_discoverable),
            "label": cleaned_label,
            "lease_ttl_seconds": lease_ttl_seconds,
            "ticket_ttl_seconds": ticket_ttl_seconds,
            "ttl_seconds": ttl_seconds,
        }
        minted_once: list[str] = []

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            agent = self._qualifier.qualify_agent(uow, agent_ref, require_active=True)
            if agent.wakeup_mode is AgentWakeupMode.SDK_DRIVER:
                raise ValidationError(
                    "Managed sdk_driver agents receive runtime tickets automatically "
                    "and cannot use AgentEnrollmentTokens (mae1.)."
                )
            expires_at_ms = (
                t_now + ttl_seconds * 1000 if ttl_seconds is not None else None
            )
            enrollment_id = f"enr_{uuid.uuid4().hex[:20]}"
            raw_token, secret_hash = mint_enrollment_token(enrollment_id)
            minted_once.append(raw_token)
            token = AgentEnrollmentToken(
                enrollment_id=enrollment_id,
                agent_id=agent.agent_id,
                label=cleaned_label,
                status=EnrollmentTokenStatus.ACTIVE,
                secret_sha256=secret_hash,
                default_discoverable=bool(default_discoverable),
                lease_ttl_seconds=lease_ttl_seconds,
                ticket_ttl_seconds=ticket_ttl_seconds,
                issued_by_actor=caller.actor_key,
                expires_at_ms=expires_at_ms,
                last_used_at_ms=None,
                version=0,
                created_at_ms=t_now,
                updated_at_ms=t_now,
            )
            uow.enrollment_tokens.insert(token)
            active_leases = uow.sessions.count_live_leases_for_agent(
                agent_id=agent.agent_id, now_ms=t_now
            )
            return {
                "enrollment": serialize_enrollment_token_metadata(
                    token, agent=agent, active_leases=active_leases
                )
            }

        receipt, replayed = self._idempotency.execute(
            caller=caller,
            command_name="enrollment_token_issue",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
        )
        if not replayed:
            self._on_committed()
        if not replayed and minted_once:
            return {
                **receipt,
                "enrollment_token": minted_once[0],
                "replayed": False,
                "secret_retrievable": True,
            }
        return {
            **receipt,
            "enrollment_token": None,
            "recovery_hint": "Secret is never persisted and cannot be retrieved on replay; rotate or revoke this enrollment token.",
            "replayed": True,
            "secret_retrievable": False,
        }


class ListEnrollmentTokensHandler:
    def __init__(self, *, tx: TransactionManager) -> None:
        self._tx = tx

    def handle(
        self,
        *,
        caller: ControlActor,
        agent_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        _require_control_actor(caller)
        if limit < 1 or limit > 200:
            raise ValidationError("limit must be between 1 and 200.")
        agent_int = (
            parse_entity_id(agent_id, entity_kind="agent")
            if agent_id is not None
            else None
        )
        status_enum = EnrollmentTokenStatus(status) if status is not None else None
        t_now = now_ms()
        with self._tx.read() as uow:
            tokens = uow.enrollment_tokens.list_tokens(
                agent_id=agent_int, status=status_enum, limit=limit
            )
            items: list[dict[str, Any]] = []
            for tk in tokens:
                agent = uow.agents.get_by_id(tk.agent_id)
                active_leases = uow.sessions.count_live_leases_for_agent(
                    agent_id=tk.agent_id, now_ms=t_now
                )
                items.append(
                    serialize_enrollment_token_metadata(
                        tk,
                        agent=agent,
                        active_leases=active_leases,
                    )
                )
        return {"enrollment_tokens": items}


class UpdateEnrollmentTokenHandler:
    """Control-Plane metadata & TTL update for an active `AgentEnrollmentToken`."""

    def __init__(
        self, *, on_committed: Callable[[], None], idempotency: IdempotencyExecutor
    ) -> None:
        self._on_committed = on_committed
        self._idempotency = idempotency

    def handle(
        self,
        *,
        caller: ControlActor,
        operation_id: str,
        enrollment_id: str,
        label: str | None = None,
        default_discoverable: bool | None = None,
        lease_ttl_seconds: int | None = None,
        ticket_ttl_seconds: int | None = None,
    ) -> dict[str, Any]:
        _require_control_actor(caller)
        require_identity(enrollment_id, field_name="enrollment_id", max_length=64)
        cleaned_label = (
            require_single_line_name(
                label, field_name="enrollment.label", max_length=128
            )
            if label is not None
            else None
        )
        fp_payload = {
            "default_discoverable": default_discoverable,
            "enrollment_id": enrollment_id,
            "label": cleaned_label,
            "lease_ttl_seconds": lease_ttl_seconds,
            "ticket_ttl_seconds": ticket_ttl_seconds,
        }

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            existing = uow.enrollment_tokens.get_by_id(enrollment_id)
            if existing is None:
                raise NotFoundError(
                    f"AgentEnrollmentToken '{enrollment_id}' was not found."
                )
            if existing.status is not EnrollmentTokenStatus.ACTIVE:
                raise ConflictError(
                    "Revoked AgentEnrollmentToken cannot be updated; issue a new token instead."
                )
            agent = uow.agents.get_by_id(existing.agent_id)
            updated = AgentEnrollmentToken(
                enrollment_id=existing.enrollment_id,
                agent_id=existing.agent_id,
                label=cleaned_label if cleaned_label is not None else existing.label,
                status=existing.status,
                secret_sha256=existing.secret_sha256,
                default_discoverable=(
                    bool(default_discoverable)
                    if default_discoverable is not None
                    else existing.default_discoverable
                ),
                lease_ttl_seconds=(
                    lease_ttl_seconds
                    if lease_ttl_seconds is not None
                    else existing.lease_ttl_seconds
                ),
                ticket_ttl_seconds=(
                    ticket_ttl_seconds
                    if ticket_ttl_seconds is not None
                    else existing.ticket_ttl_seconds
                ),
                issued_by_actor=existing.issued_by_actor,
                expires_at_ms=existing.expires_at_ms,
                last_used_at_ms=existing.last_used_at_ms,
                version=existing.version + 1,
                created_at_ms=existing.created_at_ms,
                updated_at_ms=t_now,
            )
            uow.enrollment_tokens.update(updated, expected_version=existing.version)
            active_leases = uow.sessions.count_live_leases_for_agent(
                agent_id=updated.agent_id, now_ms=t_now
            )
            return {
                "enrollment": serialize_enrollment_token_metadata(
                    updated, agent=agent, active_leases=active_leases
                ),
            }

        receipt, replayed = self._idempotency.execute(
            caller=caller,
            command_name="enrollment_token_update",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
        )
        if not replayed:
            self._on_committed()
        return receipt


class RotateEnrollmentTokenHandler:
    """Rotates the secret of an active `AgentEnrollmentToken` while keeping the SAME `enrollment_id`."""

    def __init__(
        self,
        *,
        on_committed: Callable[[tuple[str, ...]], None],
        idempotency: IdempotencyExecutor,
    ) -> None:
        self._on_committed = on_committed
        self._idempotency = idempotency

    def handle(
        self,
        *,
        caller: ControlActor,
        operation_id: str,
        enrollment_id: str,
        revoke_active_tickets: bool = True,
    ) -> dict[str, Any]:
        _require_control_actor(caller)
        require_identity(enrollment_id, field_name="enrollment_id", max_length=64)
        fp_payload = {
            "enrollment_id": enrollment_id,
            "revoke_active_tickets": bool(revoke_active_tickets),
        }
        minted_once: list[str] = []
        fresh_evicted_leases: list[str] = []

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            existing = uow.enrollment_tokens.get_by_id(enrollment_id)
            if existing is None:
                raise NotFoundError(
                    f"AgentEnrollmentToken '{enrollment_id}' was not found."
                )
            if existing.status is not EnrollmentTokenStatus.ACTIVE:
                raise ConflictError(
                    "Revoked AgentEnrollmentToken cannot be rotated; issue a new token instead."
                )
            agent = uow.agents.get_by_id(existing.agent_id)
            raw_token, secret_hash = mint_enrollment_token(existing.enrollment_id)
            minted_once.append(raw_token)
            updated = dataclasses.replace(
                existing,
                secret_sha256=secret_hash,
                version=existing.version + 1,
                updated_at_ms=t_now,
            )
            uow.enrollment_tokens.update(updated, expected_version=existing.version)
            revoked_ticket_ids: list[str] = []
            if revoke_active_tickets:
                revoked_ticket_ids = list(
                    uow.tickets.revoke_for_enrollment(
                        enrollment_id=existing.enrollment_id, now_ms=t_now
                    )
                )
                fresh_evicted_leases.extend(
                    uow.sessions.clear_leases_for_enrollment(
                        enrollment_id=existing.enrollment_id, now_ms=t_now
                    )
                )
            active_leases = uow.sessions.count_live_leases_for_agent(
                agent_id=updated.agent_id, now_ms=t_now
            )
            return {
                "enrollment": serialize_enrollment_token_metadata(
                    updated, agent=agent, active_leases=active_leases
                ),
                "revoked_ticket_ids": revoked_ticket_ids,
            }

        receipt, replayed = self._idempotency.execute(
            caller=caller,
            command_name="enrollment_token_rotate",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
        )
        if not replayed:
            self._on_committed(tuple(receipt["revoked_ticket_ids"]))
        if not replayed and minted_once:
            return {
                **receipt,
                "enrollment_token": minted_once[0],
                "evicted_lease_ids": list(fresh_evicted_leases),
                "replayed": False,
                "secret_retrievable": True,
            }
        return {
            **receipt,
            "enrollment_token": None,
            "evicted_lease_ids": [],
            "replayed": True,
            "secret_retrievable": False,
        }


class RevokeEnrollmentTokenHandler:
    """Revokes an `AgentEnrollmentToken` and cascades revocation to all derived `mam1.` tickets & active leases."""

    def __init__(
        self,
        *,
        on_committed: Callable[[tuple[str, ...]], None],
        idempotency: IdempotencyExecutor,
    ) -> None:
        self._on_committed = on_committed
        self._idempotency = idempotency

    def handle(
        self,
        *,
        caller: ControlActor,
        operation_id: str,
        enrollment_id: str,
    ) -> dict[str, Any]:
        _require_control_actor(caller)
        require_identity(enrollment_id, field_name="enrollment_id", max_length=64)
        fp_payload = {"enrollment_id": enrollment_id}
        fresh_evicted_leases: list[str] = []

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            existing = uow.enrollment_tokens.get_by_id(enrollment_id)
            if existing is None:
                raise NotFoundError(
                    f"AgentEnrollmentToken '{enrollment_id}' was not found."
                )
            agent = uow.agents.get_by_id(existing.agent_id)
            if existing.status is not EnrollmentTokenStatus.REVOKED:
                updated = dataclasses.replace(
                    existing,
                    status=EnrollmentTokenStatus.REVOKED,
                    version=existing.version + 1,
                    updated_at_ms=t_now,
                )
                uow.enrollment_tokens.update(updated, expected_version=existing.version)
            else:
                updated = existing
            revoked_ticket_ids = list(
                uow.tickets.revoke_for_enrollment(
                    enrollment_id=existing.enrollment_id, now_ms=t_now
                )
            )
            fresh_evicted_leases.extend(
                uow.sessions.clear_leases_for_enrollment(
                    enrollment_id=existing.enrollment_id, now_ms=t_now
                )
            )
            return {
                "enrollment": serialize_enrollment_token_metadata(
                    updated, agent=agent, active_leases=0
                ),
                "revoked_ticket_ids": revoked_ticket_ids,
            }

        receipt, replayed = self._idempotency.execute(
            caller=caller,
            command_name="enrollment_token_revoke",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
        )
        if not replayed:
            self._on_committed(tuple(receipt["revoked_ticket_ids"]))
        if not replayed and fresh_evicted_leases:
            return {**receipt, "evicted_lease_ids": list(fresh_evicted_leases)}
        return {**receipt, "evicted_lease_ids": []}


class DeleteEnrollmentTokenHandler:
    """Permanently deletes an already-revoked `AgentEnrollmentToken`."""

    def __init__(
        self,
        *,
        on_committed: Callable[[tuple[str, ...]], None],
        idempotency: IdempotencyExecutor,
    ) -> None:
        self._on_committed = on_committed
        self._idempotency = idempotency

    def handle(
        self,
        *,
        caller: ControlActor,
        operation_id: str,
        enrollment_id: str,
    ) -> dict[str, Any]:
        _require_control_actor(caller)
        require_identity(enrollment_id, field_name="enrollment_id", max_length=64)
        fp_payload = {"enrollment_id": enrollment_id}
        fresh_evicted_leases: list[str] = []

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            existing = uow.enrollment_tokens.get_by_id(enrollment_id)
            if existing is None:
                raise NotFoundError(
                    f"AgentEnrollmentToken '{enrollment_id}' was not found."
                )
            if existing.status is EnrollmentTokenStatus.ACTIVE:
                raise ConflictError(
                    "无法删除仍处于 active 状态的 Agent 接入凭证；请先吊销后再删除。"
                )
            revoked_ticket_ids = list(
                uow.tickets.revoke_for_enrollment(
                    enrollment_id=existing.enrollment_id, now_ms=t_now
                )
            )
            fresh_evicted_leases.extend(
                uow.sessions.clear_leases_for_enrollment(
                    enrollment_id=existing.enrollment_id, now_ms=t_now
                )
            )
            uow.enrollment_tokens.delete(existing.enrollment_id)
            return {
                "deleted_enrollment_id": existing.enrollment_id,
                "revoked_ticket_ids": revoked_ticket_ids,
            }

        receipt, replayed = self._idempotency.execute(
            caller=caller,
            command_name="enrollment_token_delete",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
        )
        if not replayed:
            self._on_committed(tuple(receipt["revoked_ticket_ids"]))
        if not replayed and fresh_evicted_leases:
            return {**receipt, "evicted_lease_ids": list(fresh_evicted_leases)}
        return {**receipt, "evicted_lease_ids": []}


def release_lease_if_current(
    uow: UnitOfWork,
    *,
    session_id: int,
    lease_id: str,
    now_ms: int,
    burn_pending_claim: bool,
) -> dict[str, Any]:
    """Single authoritative conditional atomic lease release (preserves ephemeral disconnect close/hide)."""
    existing = uow.sessions.get_by_id(session_id)
    if existing is None or existing.active_lease_id != lease_id:
        return {
            "enrollment_id": existing.enrollment_id if existing is not None else None,
            "identity_key_sha256": (
                existing.enrollment_conversation_key_sha256
                if existing is not None
                else None
            ),
            "reason": "lease_not_current",
            "released": False,
            "revoked_ticket_ids": [],
            "session_closed": False,
            "session_id_int": session_id,
        }

    revoked_ids = list(
        uow.tickets.revoke_for_session_lease(
            session_id=existing.session_id,
            lease_id=lease_id,
            now_ms=now_ms,
        )
    )

    close_session = False
    next_status = existing.status
    next_binding = existing.binding_status
    next_discoverable = existing.discoverable
    is_ephemeral = existing.enrollment_identity_kind is EnrollmentIdentityKind.EPHEMERAL
    if is_ephemeral and existing.status is AgentSessionStatus.ACTIVE:
        active_chats = uow.members.count_active_chats_for_principal(existing.principal)
        owned_groups = uow.members.list_owned_active_groups_for_principal(
            existing.principal
        )
        if active_chats == 0 and not owned_groups:
            close_session = True
            next_status = AgentSessionStatus.CLOSED
            next_binding = SessionBindingStatus.CLOSED
            next_discoverable = False
        else:
            next_discoverable = False

    keep_claim = (
        not burn_pending_claim
        and not close_session
        and existing.pending_enroll_claim_sha256 is not None
        and existing.pending_enroll_claim_expires_at_ms is not None
        and existing.pending_enroll_claim_expires_at_ms > now_ms
    )
    next_req_id = existing.last_enroll_request_id if keep_claim else None
    next_claim_sha = existing.pending_enroll_claim_sha256 if keep_claim else None
    next_claim_exp = existing.pending_enroll_claim_expires_at_ms if keep_claim else None

    updated = dataclasses.replace(
        existing,
        discoverable=next_discoverable,
        status=next_status,
        binding_status=next_binding,
        active_lease_id=None,
        active_lease_expires_at_ms=None,
        active_bridge_instance_id=None,
        last_enroll_request_id=next_req_id,
        pending_enroll_claim_sha256=next_claim_sha,
        pending_enroll_claim_expires_at_ms=next_claim_exp,
        version=existing.version + 1,
        updated_at_ms=now_ms,
    )
    uow.sessions.update(updated, expected_version=existing.version)
    return {
        "discoverable": updated.discoverable,
        "enrollment_id": updated.enrollment_id,
        "identity_key_sha256": updated.enrollment_conversation_key_sha256,
        "released": True,
        "revoked_ticket_ids": revoked_ids,
        "session_closed": close_session,
        "session_id_int": updated.session_id,
    }


class ReclaimOrphanedEnrollmentLeasesHandler:
    """Single-instance startup reclaim clearing orphaned enrollment leases from a dead prior server process."""

    def __init__(self, *, tx: TransactionManager) -> None:
        self._tx = tx

    def handle(self) -> dict[str, Any]:
        reclaimed_sessions: list[str] = []
        revoked_tickets: list[str] = []
        with self._tx.write() as uow:
            t_now = now_ms()
            last_sid = 0
            while True:
                batch = uow.sessions.list_sessions_with_active_lease(
                    after_id=last_sid, limit=200
                )
                if not batch:
                    break
                for sess in batch:
                    last_sid = sess.session_id
                    if sess.enrollment_id is None or sess.active_lease_id is None:
                        continue
                    res = release_lease_if_current(
                        uow,
                        session_id=sess.session_id,
                        lease_id=sess.active_lease_id,
                        now_ms=t_now,
                        burn_pending_claim=False,
                    )
                    if res["released"]:
                        reclaimed_sessions.append(
                            format_entity_id(sess.session_id, entity_kind="session")
                        )
                        revoked_tickets.extend(res["revoked_ticket_ids"])
        return {
            "reclaimed_session_ids": reclaimed_sessions,
            "revoked_ticket_ids": revoked_tickets,
        }


def _enrolled_environment(
    uow: UnitOfWork, session: AgentSession, t_now: int
) -> RegisteredAgent:
    agent = uow.agents.get_by_id(session.agent_id)
    if agent is None or agent.status is not AgentStatus.ACTIVE:
        raise PermissionDeniedError("The session environment is not active.")
    lease = uow.runtime_leases.get_by_session(session.session_id)
    if lease and lease.lease_expires_at_ms > t_now:
        raise ConflictError(
            "Managed runtime owns this conversation.",
            code=DomainErrorCode.SESSION_LEASE_ACTIVE,
        )
    return agent


class EnrollAgentSessionHandler:
    """Authoritative enrollment transaction backing `POST /api/v1/agent-auth/lease-stream`."""

    def __init__(self, *, tx: TransactionManager, ids: IdGeneratorPort) -> None:
        self._tx = tx
        self._ids = ids

    def handle(
        self,
        *,
        caller: EnrollmentCallerContext,
        request_id: str,
        bridge_instance_id: str,
        session_mode: str,
        host_namespace: str | None = None,
        client_identity_key: str | None = None,
        session_name: str | None = None,
        description: str = "",
        initial_prompt: str = "",
        workspace_root: str | None = None,
        model: str | None = None,
        resume_session_id: str | None = None,
        resume_secret: str | None = None,
        enroll_claim_secret: str | None = None,
    ) -> dict[str, Any]:
        req_id = require_identity(request_id, field_name="request_id", max_length=128)
        bridge_id = require_identity(
            bridge_instance_id, field_name="bridge_instance_id", max_length=128
        )
        if session_mode not in _ALLOWED_SESSION_MODES:
            raise ValidationError(
                f"session_mode must be one of {sorted(_ALLOWED_SESSION_MODES)}."
            )
        identity_kind = EnrollmentIdentityKind(session_mode)
        cleaned_desc = require_session_description(
            description, field_name="description", max_length=512
        )
        display_ws: str | None = None
        if workspace_root is not None and workspace_root.strip():
            display_ws = normalize_workspace_path(
                workspace_root, field_name="workspace_root", require_posix=False
            )
        display_model: str | None = None
        if model is not None and model.strip():
            display_model = require_identity(
                model.strip(), field_name="model", max_length=128
            )

        expected_key_sha256: str | None = None
        if identity_kind is EnrollmentIdentityKind.EPHEMERAL:
            if client_identity_key is not None:
                raise ValidationError(
                    "client_identity_key must be omitted when session_mode='ephemeral'."
                )
            if host_namespace is not None:
                require_host_namespace(host_namespace)
        else:
            if host_namespace is None:
                raise ValidationError(
                    f"host_namespace is required when session_mode='{session_mode}'."
                )
            if client_identity_key is None:
                raise ValidationError(
                    f"client_identity_key is required when session_mode='{session_mode}'."
                )
            norm_ns = require_host_namespace(host_namespace)
            norm_key = require_client_identity_key(client_identity_key)
            expected_key_sha256 = compute_enrollment_identity_key_sha256(
                enrollment_id=caller.enrollment.enrollment_id,
                session_mode=session_mode,
                host_namespace=norm_ns,
                client_identity_key=norm_key,
            )

        if (resume_session_id is None) != (resume_secret is None):
            raise ValidationError(
                "resume_session_id and resume_secret must either both be provided or both omitted."
            )

        claim_hash_presented: str | None = None
        if (
            enroll_claim_secret is not None
            and identity_kind is not EnrollmentIdentityKind.EPHEMERAL
        ):
            claim_hash_presented = compute_pending_enroll_claim_sha256(
                enrollment_id=caller.enrollment.enrollment_id,
                request_id=req_id,
                bridge_instance_id=bridge_id,
                session_mode=session_mode,
                identity_key_sha256=expected_key_sha256,
                enroll_claim_secret_body=extract_enroll_claim_secret_body(
                    enroll_claim_secret
                ),
            )

        with self._tx.write() as uow:
            t_now = now_ms()
            enr = uow.enrollment_tokens.get_by_id(caller.enrollment.enrollment_id)
            if enr is None or enr.status is not EnrollmentTokenStatus.ACTIVE:
                raise AuthenticationError(
                    "Agent enrollment token is revoked or unavailable.",
                    code=DomainErrorCode.ENROLLMENT_TOKEN_INVALID,
                )
            if enr.expires_at_ms is not None and enr.expires_at_ms <= t_now:
                raise AuthenticationError(
                    "Agent enrollment token has expired.",
                    code=DomainErrorCode.TICKET_EXPIRED,
                )
            agent = uow.agents.get_by_id(enr.agent_id)
            if agent is None or agent.status is not AgentStatus.ACTIVE:
                raise NotFoundError("Parent RegisteredAgent was not found or disabled.")

            lease_ttl_ms = enr.lease_ttl_seconds * 1000
            lease_expires_at = t_now + lease_ttl_ms
            lease_id = f"lse_{uuid.uuid4().hex[:20]}"

            # Branch A: Resume an existing enrollment-owned session with mar1. proof
            if resume_session_id is not None:
                assert resume_secret is not None
                sess_int_id = parse_entity_id(resume_session_id, entity_kind="session")
                existing = uow.sessions.get_by_id(sess_int_id)
                if (
                    existing is None
                    or existing.enrollment_id != enr.enrollment_id
                    or existing.resume_secret_sha256 is None
                ):
                    raise PermissionDeniedError(
                        "Target AgentSession does not belong to this enrollment token or cannot be resumed."
                    )
                agent = _enrolled_environment(uow, existing, t_now)
                presented_hash = sha256_text(extract_resume_secret_body(resume_secret))
                if not hmac.compare_digest(
                    presented_hash, existing.resume_secret_sha256
                ):
                    raise PermissionDeniedError(
                        "Session resume secret verification failed."
                    )
                if existing.status is not AgentSessionStatus.ACTIVE:
                    raise ConflictError(
                        "Target AgentSession is closed and cannot be resumed."
                    )
                if (
                    existing.enrollment_identity_kind is not identity_kind
                    or existing.enrollment_conversation_key_sha256
                    != expected_key_sha256
                ):
                    raise ConflictError(
                        "Resume credential does not match the presented session_mode, host_namespace, or client_identity_key.",
                        code=DomainErrorCode.CONVERSATION_BINDING_MISMATCH,
                    )

                # Same-session active lease conflict takes strict priority over agent capacity!
                lease_live = (
                    existing.active_lease_id is not None
                    and existing.active_lease_expires_at_ms is not None
                    and existing.active_lease_expires_at_ms > t_now
                )
                if lease_live:
                    assert existing.active_lease_expires_at_ms is not None
                    raise ConflictError(
                        "Target AgentSession currently has an active lease.",
                        code=DomainErrorCode.SESSION_LEASE_ACTIVE,
                        details={
                            "lease_expires_at_ms": existing.active_lease_expires_at_ms,
                            "retry_after_ms": max(
                                1, existing.active_lease_expires_at_ms - t_now
                            ),
                        },
                    )

                _check_agent_live_capacity(
                    uow,
                    agent=agent,
                    now_ms_val=t_now,
                    exclude_session_id=existing.session_id,
                )

                revoked_old = list(
                    uow.tickets.revoke_enrollment_tickets_for_session(
                        session_id=existing.session_id, now_ms=t_now
                    )
                )
                updated_sess = dataclasses.replace(
                    existing,
                    workspace_root=(
                        display_ws
                        if display_ws is not None
                        and agent.wakeup_mode is AgentWakeupMode.PULL_ONLY
                        else existing.workspace_root
                    ),
                    model=(
                        display_model
                        if display_model is not None
                        and agent.wakeup_mode is AgentWakeupMode.PULL_ONLY
                        else existing.model
                    ),
                    active_lease_id=lease_id,
                    active_lease_expires_at_ms=lease_expires_at,
                    active_bridge_instance_id=bridge_id,
                    last_enroll_request_id=req_id,
                    pending_enroll_claim_sha256=None,
                    pending_enroll_claim_expires_at_ms=None,
                    version=existing.version + 1,
                    updated_at_ms=t_now,
                )
                uow.sessions.update(updated_sess, expected_version=existing.version)
                ticket, bearer_token = _mint_lease_bound_ticket(
                    uow,
                    enrollment=enr,
                    session=updated_sess,
                    lease_id=lease_id,
                    t_now=t_now,
                )
                uow.enrollment_tokens.update(
                    dataclasses.replace(
                        enr,
                        last_used_at_ms=t_now,
                        version=enr.version + 1,
                        updated_at_ms=t_now,
                    ),
                    expected_version=enr.version,
                )
                return {
                    "bearer_token": bearer_token,
                    "enrollment_id": enr.enrollment_id,
                    "identity_key_sha256": updated_sess.enrollment_conversation_key_sha256,
                    "lease_expires_at_ms": lease_expires_at,
                    "lease_id": lease_id,
                    "lease_ttl_seconds": enr.lease_ttl_seconds,
                    "replayed": False,
                    "resume_secret": None,
                    "resumed": True,
                    "revoked_ticket_ids": revoked_old,
                    "session": serialize_session(
                        updated_sess, agent=agent, include_runtime_details=True
                    ),
                    "session_id_int": updated_sess.session_id,
                    "ticket": serialize_ticket_metadata(ticket),
                }

            # Branch 1: Recover unacknowledged first-enroll via 6-dim cryptographic claim
            existing_by_req = uow.sessions.find_by_enrollment_request(
                enrollment_id=enr.enrollment_id, request_id=req_id
            )
            if existing_by_req is not None:
                claim_valid = (
                    existing_by_req.status is AgentSessionStatus.ACTIVE
                    and existing_by_req.enrollment_identity_kind is identity_kind
                    and existing_by_req.enrollment_conversation_key_sha256
                    == expected_key_sha256
                    and existing_by_req.pending_enroll_claim_sha256 is not None
                    and existing_by_req.pending_enroll_claim_expires_at_ms is not None
                    and existing_by_req.pending_enroll_claim_expires_at_ms > t_now
                    and claim_hash_presented is not None
                    and hmac.compare_digest(
                        claim_hash_presented,
                        existing_by_req.pending_enroll_claim_sha256,
                    )
                )
                if not claim_valid:
                    if (
                        expected_key_sha256 is not None
                        and existing_by_req.status is AgentSessionStatus.ACTIVE
                        and existing_by_req.enrollment_conversation_key_sha256
                        == expected_key_sha256
                    ):
                        raise ConflictError(
                            "An active AgentSession already exists for this native identity, "
                            "but no valid resume credential (mar1.) or active pre-flight claim was provided.",
                            code=DomainErrorCode.RESUME_CREDENTIAL_REQUIRED,
                            details={
                                "recovery_action": "reset_resume_secret_or_close_session"
                            },
                        )
                    raise ConflictError(
                        "Enroll request_id cannot be replayed without a valid pending enroll claim.",
                        code=DomainErrorCode.SESSION_LEASE_ACTIVE,
                    )

                req_lease_live = (
                    existing_by_req.active_lease_id is not None
                    and existing_by_req.active_lease_expires_at_ms is not None
                    and existing_by_req.active_lease_expires_at_ms > t_now
                )
                if req_lease_live:
                    assert existing_by_req.active_lease_expires_at_ms is not None
                    raise ConflictError(
                        "Unacknowledged AgentSession still holds an active lease stream.",
                        code=DomainErrorCode.SESSION_LEASE_ACTIVE,
                        details={
                            "lease_expires_at_ms": existing_by_req.active_lease_expires_at_ms,
                            "retry_after_ms": max(
                                1, existing_by_req.active_lease_expires_at_ms - t_now
                            ),
                        },
                    )

                agent = _enrolled_environment(uow, existing_by_req, t_now)
                _check_agent_live_capacity(
                    uow,
                    agent=agent,
                    now_ms_val=t_now,
                    exclude_session_id=existing_by_req.session_id,
                )

                fresh_resume_secret, fresh_resume_hash = mint_resume_secret()
                revoked_old = list(
                    uow.tickets.revoke_enrollment_tickets_for_session(
                        session_id=existing_by_req.session_id, now_ms=t_now
                    )
                )
                recovered = dataclasses.replace(
                    existing_by_req,
                    resume_secret_sha256=fresh_resume_hash,
                    active_lease_id=lease_id,
                    active_lease_expires_at_ms=lease_expires_at,
                    active_bridge_instance_id=bridge_id,
                    version=existing_by_req.version + 1,
                    updated_at_ms=t_now,
                )
                uow.sessions.update(recovered, expected_version=existing_by_req.version)
                ticket, bearer_token = _mint_lease_bound_ticket(
                    uow,
                    enrollment=enr,
                    session=recovered,
                    lease_id=lease_id,
                    t_now=t_now,
                )
                uow.enrollment_tokens.update(
                    dataclasses.replace(
                        enr,
                        last_used_at_ms=t_now,
                        version=enr.version + 1,
                        updated_at_ms=t_now,
                    ),
                    expected_version=enr.version,
                )
                return {
                    "bearer_token": bearer_token,
                    "enrollment_id": enr.enrollment_id,
                    "identity_key_sha256": recovered.enrollment_conversation_key_sha256,
                    "lease_expires_at_ms": lease_expires_at,
                    "lease_id": lease_id,
                    "lease_ttl_seconds": enr.lease_ttl_seconds,
                    "replayed": True,
                    "resume_secret": fresh_resume_secret,
                    "resumed": False,
                    "revoked_ticket_ids": revoked_old,
                    "session": serialize_session(
                        recovered, agent=agent, include_runtime_details=True
                    ),
                    "session_id_int": recovered.session_id,
                    "ticket": serialize_ticket_metadata(ticket),
                }

            # Branch 2: Already-bound active identity missing mar1. -> targeted recovery hint
            if expected_key_sha256 is not None:
                existing_by_key = uow.sessions.find_active_by_enrollment_identity_key(
                    enrollment_id=enr.enrollment_id,
                    key_sha256=expected_key_sha256,
                )
                if existing_by_key is not None:
                    raise ConflictError(
                        "An active AgentSession already exists for this native identity, "
                        "but no resume credential (mar1.) was provided. Restore local resume state, "
                        "or ask an authorized Control Plane operator to reset its resume secret or close the previous session.",
                        code=DomainErrorCode.RESUME_CREDENTIAL_REQUIRED,
                        details={
                            "recovery_action": "reset_resume_secret_or_close_session"
                        },
                    )

            if identity_kind is EnrollmentIdentityKind.CONVERSATION:
                namespace = enrollment_namespace(uow, norm_ns)
                if namespace and NativeConversationIndex(
                    uow, namespace, external_id=norm_key
                ).owner(norm_key):
                    raise ConflictError(
                        "Native conversation already registered. Use its authorized resume credential.",
                        code=DomainErrorCode.RESUME_CREDENTIAL_REQUIRED,
                    )
            # Check recovery claims before asking an unregistered conversation to declare its identity.
            if session_name is None or not session_name.strip():
                raise DomainError(
                    DomainErrorCode.SESSION_NAME_REQUIRED,
                    "First registration needs a name. Call self_profile with operation_id and name, then retry. A role-based name is helpful.",
                )
            resolved_name = require_single_line_name(
                session_name, field_name="session_name", max_length=128
            )
            _check_agent_live_capacity(uow, agent=agent, now_ms_val=t_now)
            resolved_discoverable = enr.default_discoverable
            resume_secret_raw, resume_hash = mint_resume_secret()
            pending_claim_exp = (
                t_now + _PENDING_ENROLL_CLAIM_TTL_MS
                if claim_hash_presented is not None
                else None
            )
            new_sess = AgentSession(
                session_id=self._ids.next_id(),
                agent_id=agent.agent_id,
                name=resolved_name,
                description=cleaned_desc,
                initial_prompt=initial_prompt,
                discoverable=resolved_discoverable,
                status=AgentSessionStatus.ACTIVE,
                binding_status=SessionBindingStatus.UNBOUND,
                external_session_id=None,
                workspace_root=(
                    display_ws
                    if agent.wakeup_mode is AgentWakeupMode.PULL_ONLY
                    else None
                ),
                additional_workspaces=(),
                model=(
                    display_model
                    if agent.wakeup_mode is AgentWakeupMode.PULL_ONLY
                    else None
                ),
                model_catalog_match=ModelCatalogMatch.NOT_APPLICABLE,
                model_verified_refresh_id=None,
                runtime_config=EmptySessionRuntimeConfig(),
                config_version=0,
                version=0,
                created_at_ms=t_now,
                updated_at_ms=t_now,
                enrollment_id=enr.enrollment_id,
                resume_secret_sha256=resume_hash,
                active_lease_id=lease_id,
                active_lease_expires_at_ms=lease_expires_at,
                active_bridge_instance_id=bridge_id,
                last_enroll_request_id=req_id,
                enrollment_identity_kind=identity_kind,
                enrollment_conversation_key_sha256=expected_key_sha256,
                pending_enroll_claim_sha256=claim_hash_presented,
                pending_enroll_claim_expires_at_ms=pending_claim_exp,
            )
            uow.sessions.insert(new_sess)
            ticket, bearer_token = _mint_lease_bound_ticket(
                uow,
                enrollment=enr,
                session=new_sess,
                lease_id=lease_id,
                t_now=t_now,
            )
            uow.enrollment_tokens.update(
                dataclasses.replace(
                    enr,
                    last_used_at_ms=t_now,
                    version=enr.version + 1,
                    updated_at_ms=t_now,
                ),
                expected_version=enr.version,
            )
            return {
                "bearer_token": bearer_token,
                "enrollment_id": enr.enrollment_id,
                "identity_key_sha256": new_sess.enrollment_conversation_key_sha256,
                "lease_expires_at_ms": lease_expires_at,
                "lease_id": lease_id,
                "lease_ttl_seconds": enr.lease_ttl_seconds,
                "replayed": False,
                "resume_secret": resume_secret_raw,
                "resumed": False,
                "revoked_ticket_ids": [],
                "session": serialize_session(
                    new_sess, agent=agent, include_runtime_details=True
                ),
                "session_id_int": new_sess.session_id,
                "ticket": serialize_ticket_metadata(ticket),
            }


class AckAgentEnrollHandler:
    """Runtime `POST /api/v1/agent-auth/ack-enroll`: burns the pre-flight enroll claim after local durable persistence."""

    def __init__(self, *, tx: TransactionManager) -> None:
        self._tx = tx

    def handle(
        self,
        *,
        caller: EnrollmentCallerContext,
        session_id: str,
        lease_id: str,
        resume_secret: str,
    ) -> dict[str, Any]:
        sess_int_id = parse_entity_id(session_id, entity_kind="session")
        cleaned_lease = require_identity(lease_id, field_name="lease_id", max_length=64)
        presented_hash = sha256_text(extract_resume_secret_body(resume_secret))

        with self._tx.write() as uow:
            t_now = now_ms()
            enr = uow.enrollment_tokens.get_by_id(caller.enrollment.enrollment_id)
            if enr is None or enr.status is not EnrollmentTokenStatus.ACTIVE:
                raise AuthenticationError(
                    "Agent enrollment token is revoked or unavailable.",
                    code=DomainErrorCode.ENROLLMENT_TOKEN_INVALID,
                )
            if enr.expires_at_ms is not None and enr.expires_at_ms <= t_now:
                raise AuthenticationError(
                    "Agent enrollment token has expired.",
                    code=DomainErrorCode.TICKET_EXPIRED,
                )
            existing = uow.sessions.get_by_id(sess_int_id)
            if (
                existing is None
                or existing.enrollment_id != enr.enrollment_id
                or existing.resume_secret_sha256 is None
                or not hmac.compare_digest(
                    presented_hash, existing.resume_secret_sha256
                )
            ):
                raise PermissionDeniedError(
                    "Session does not match this enrollment token or resume secret."
                )
            if existing.status is not AgentSessionStatus.ACTIVE:
                raise ConflictError("AgentSession is closed.")
            if existing.active_lease_id != cleaned_lease:
                raise ConflictError(
                    "Lease is expired or no longer owned by this client.",
                    code=DomainErrorCode.SESSION_LEASE_ACTIVE,
                )
            if (
                existing.pending_enroll_claim_sha256 is not None
                or existing.last_enroll_request_id is not None
            ):
                updated = dataclasses.replace(
                    existing,
                    last_enroll_request_id=None,
                    pending_enroll_claim_sha256=None,
                    pending_enroll_claim_expires_at_ms=None,
                    version=existing.version + 1,
                    updated_at_ms=t_now,
                )
                uow.sessions.update(updated, expected_version=existing.version)
            return {"acknowledged": True, "session_id": session_id}


class RenewAgentSessionLeaseHandler:
    """Runtime `POST /api/v1/agent-auth/renew`: stream-challenge-bound lease extension (never double-counts capacity)."""

    def __init__(
        self,
        *,
        tx: TransactionManager,
        lease_stream_registry: LeaseStreamRegistry | None = None,
    ) -> None:
        self._tx = tx
        self._registry = lease_stream_registry

    def handle(
        self,
        *,
        caller: EnrollmentCallerContext,
        session_id: str,
        lease_id: str,
        resume_secret: str,
        lease_seq: int,
        lease_challenge: str,
        rotate_ticket: bool = False,
    ) -> dict[str, Any]:
        sess_int_id = parse_entity_id(session_id, entity_kind="session")
        cleaned_lease = require_identity(lease_id, field_name="lease_id", max_length=64)
        cleaned_challenge = require_identity(
            lease_challenge, field_name="lease_challenge", max_length=128
        )
        if type(lease_seq) is not int or lease_seq < 0:
            raise ValidationError("lease_seq must be a non-negative integer.")
        presented_hash = sha256_text(extract_resume_secret_body(resume_secret))

        if self._registry is None:
            raise ConflictError(
                "Lease stream registry is unavailable; renewal requires an active lease stream.",
                code=DomainErrorCode.LEASE_STREAM_REQUIRED,
            )

        stream = self._registry.get(cleaned_lease)
        if stream is None:
            raise ConflictError(
                "Lease stream is closed.", code=DomainErrorCode.LEASE_STREAM_REQUIRED
            )
        # The durable commit and the stream's exact replay receipt form one renewal.
        # Do not serialize unrelated leases or hold the registry lock across I/O.
        with stream.renewal_lock:
            return self._renew(
                caller=caller,
                sess_int_id=sess_int_id,
                cleaned_lease=cleaned_lease,
                lease_seq=lease_seq,
                cleaned_challenge=cleaned_challenge,
                rotate_ticket=rotate_ticket,
                presented_hash=presented_hash,
            )

    def _renew(
        self,
        *,
        caller: EnrollmentCallerContext,
        sess_int_id: int,
        cleaned_lease: str,
        lease_seq: int,
        cleaned_challenge: str,
        rotate_ticket: bool,
        presented_hash: str,
    ) -> dict[str, Any]:
        assert self._registry is not None

        def challenge():
            result = self._registry.check_renew_challenge(
                lease_id=cleaned_lease,
                lease_seq=lease_seq,
                lease_challenge=cleaned_challenge,
                rotate_ticket=rotate_ticket,
            )
            if result[0] == "invalid":
                raise ConflictError(
                    "Lease stream is not active or the monotonic lease challenge is invalid/already consumed.",
                    code=DomainErrorCode.LEASE_STREAM_REQUIRED,
                )
            return result

        status, cached = challenge()
        if status == "replay" and cached is not None:
            with self._tx.read() as uow:
                existing = uow.sessions.get_by_id(sess_int_id)
                if (
                    existing is None
                    or existing.status is not AgentSessionStatus.ACTIVE
                    or (existing.active_lease_expires_at_ms or 0) <= now_ms()
                    or existing.enrollment_id != caller.enrollment.enrollment_id
                    or existing.resume_secret_sha256 is None
                    or not hmac.compare_digest(
                        presented_hash, existing.resume_secret_sha256
                    )
                    or existing.active_lease_id != cleaned_lease
                ):
                    raise PermissionDeniedError(
                        "Session does not match this enrollment token, resume secret, or active lease."
                    )
            return {**cached, "replayed": True}

        with self._tx.write() as uow:
            # The stream can close or rotate while admission is queued.
            challenge()
            t_now = now_ms()
            enr = uow.enrollment_tokens.get_by_id(caller.enrollment.enrollment_id)
            if enr is None or enr.status is not EnrollmentTokenStatus.ACTIVE:
                raise AuthenticationError(
                    "Agent enrollment token is revoked or unavailable.",
                    code=DomainErrorCode.ENROLLMENT_TOKEN_INVALID,
                )
            if enr.expires_at_ms is not None and enr.expires_at_ms <= t_now:
                raise AuthenticationError(
                    "Agent enrollment token has expired.",
                    code=DomainErrorCode.TICKET_EXPIRED,
                )
            existing = uow.sessions.get_by_id(sess_int_id)
            if (
                existing is None
                or existing.enrollment_id != enr.enrollment_id
                or existing.resume_secret_sha256 is None
                or not hmac.compare_digest(
                    presented_hash, existing.resume_secret_sha256
                )
            ):
                raise PermissionDeniedError(
                    "Session does not match this enrollment token or resume secret."
                )
            if existing.status is not AgentSessionStatus.ACTIVE:
                raise ConflictError("AgentSession is closed.")
            if (
                existing.active_lease_id != cleaned_lease
                or existing.active_lease_expires_at_ms is None
                or existing.active_lease_expires_at_ms <= t_now
            ):
                raise ConflictError(
                    "Lease is expired or no longer owned by this client; open a fresh lease stream.",
                    code=DomainErrorCode.SESSION_LEASE_ACTIVE,
                )

            next_lease_expires = t_now + enr.lease_ttl_seconds * 1000
            updated = dataclasses.replace(
                existing,
                active_lease_expires_at_ms=next_lease_expires,
                last_enroll_request_id=None,
                pending_enroll_claim_sha256=None,
                pending_enroll_claim_expires_at_ms=None,
                version=existing.version + 1,
                updated_at_ms=t_now,
            )
            uow.sessions.update(updated, expected_version=existing.version)

            bearer_token: str | None = None
            ticket_meta: dict[str, Any] | None = None
            revoked_old: list[str] = []
            if rotate_ticket:
                revoked_old = list(
                    uow.tickets.revoke_for_session_lease(
                        session_id=existing.session_id,
                        lease_id=cleaned_lease,
                        now_ms=t_now,
                    )
                )
                ticket, bearer_token = _mint_lease_bound_ticket(
                    uow,
                    enrollment=enr,
                    session=updated,
                    lease_id=cleaned_lease,
                    t_now=t_now,
                )
                ticket_meta = serialize_ticket_metadata(ticket)

            uow.enrollment_tokens.update(
                dataclasses.replace(
                    enr,
                    last_used_at_ms=t_now,
                    version=enr.version + 1,
                    updated_at_ms=t_now,
                ),
                expected_version=enr.version,
            )
            receipt = {
                "bearer_token": bearer_token,
                "lease_expires_at_ms": next_lease_expires,
                "lease_id": cleaned_lease,
                "lease_seq": lease_seq,
                "lease_ttl_seconds": enr.lease_ttl_seconds,
                "replayed": False,
                "revoked_ticket_ids": revoked_old,
                "ticket": ticket_meta,
            }

        self._registry.record_renew_success(
            lease_id=cleaned_lease,
            lease_seq=lease_seq,
            rotate_ticket=bool(rotate_ticket),
            new_lease_expires_at_ms=next_lease_expires,
            receipt=receipt,
        )
        return receipt


class ReleaseAgentSessionLeaseHandler:
    """Runtime `POST /api/v1/agent-auth/release`: exact conditional atomic release (zero side effects on mismatch)."""

    def __init__(self, *, tx: TransactionManager) -> None:
        self._tx = tx

    def handle(
        self,
        *,
        caller: EnrollmentCallerContext,
        session_id: str,
        lease_id: str,
        resume_secret: str,
    ) -> dict[str, Any]:
        sess_int_id = parse_entity_id(session_id, entity_kind="session")
        cleaned_lease = require_identity(lease_id, field_name="lease_id", max_length=64)
        presented_hash = sha256_text(extract_resume_secret_body(resume_secret))

        with self._tx.write() as uow:
            t_now = now_ms()
            existing = uow.sessions.get_by_id(sess_int_id)
            if (
                existing is None
                or existing.enrollment_id != caller.enrollment.enrollment_id
                or existing.resume_secret_sha256 is None
                or not hmac.compare_digest(
                    presented_hash, existing.resume_secret_sha256
                )
            ):
                raise PermissionDeniedError(
                    "Session does not match this enrollment token or resume secret."
                )
            return release_lease_if_current(
                uow,
                session_id=existing.session_id,
                lease_id=cleaned_lease,
                now_ms=t_now,
                burn_pending_claim=True,
            )


class VerifySessionResumeHandler:
    """Read-only, zero-side-effect verification of a `(session_id, mar1., mode, ns, key)` binding."""

    def __init__(self, *, tx: TransactionManager) -> None:
        self._tx = tx

    def _verify_core(
        self,
        *,
        expected_enrollment_id: str | None,
        session_id: str,
        resume_secret: str,
        session_mode: str,
        host_namespace: str,
        client_identity_key: str,
    ) -> dict[str, Any]:
        if session_mode not in _NON_EPHEMERAL_MODES:
            raise ValidationError(
                f"session_mode must be one of {sorted(_NON_EPHEMERAL_MODES)}."
            )
        sess_int_id = parse_entity_id(session_id, entity_kind="session")
        norm_ns = require_host_namespace(host_namespace)
        norm_key = require_client_identity_key(client_identity_key)
        target_kind = EnrollmentIdentityKind(session_mode)
        presented_hash = sha256_text(extract_resume_secret_body(resume_secret))

        with self._tx.read() as uow:
            t_now = now_ms()
            existing = uow.sessions.get_by_id(sess_int_id)
            if (
                existing is None
                or existing.enrollment_id is None
                or existing.resume_secret_sha256 is None
            ):
                raise PermissionDeniedError(
                    "Target AgentSession does not exist or is not enrollment-owned."
                )
            if (
                expected_enrollment_id is not None
                and existing.enrollment_id != expected_enrollment_id
            ):
                raise PermissionDeniedError(
                    "Target AgentSession does not belong to this enrollment token."
                )
            enr = uow.enrollment_tokens.get_by_id(existing.enrollment_id)
            if enr is None or enr.status is not EnrollmentTokenStatus.ACTIVE:
                raise AuthenticationError(
                    "Parent AgentEnrollmentToken is revoked or unavailable.",
                    code=DomainErrorCode.ENROLLMENT_TOKEN_INVALID,
                )
            if enr.expires_at_ms is not None and enr.expires_at_ms <= t_now:
                raise AuthenticationError(
                    "Parent AgentEnrollmentToken has expired.",
                    code=DomainErrorCode.TICKET_EXPIRED,
                )
            if not hmac.compare_digest(presented_hash, existing.resume_secret_sha256):
                raise PermissionDeniedError(
                    "Session resume secret verification failed."
                )
            if existing.status is not AgentSessionStatus.ACTIVE:
                raise ConflictError("Target AgentSession is closed.")
            expected_sha = compute_enrollment_identity_key_sha256(
                enrollment_id=existing.enrollment_id,
                session_mode=session_mode,
                host_namespace=norm_ns,
                client_identity_key=norm_key,
            )
            if (
                existing.enrollment_identity_kind is not target_kind
                or existing.enrollment_conversation_key_sha256 != expected_sha
            ):
                raise ConflictError(
                    "Target (session_mode, host_namespace, client_identity_key) does not match this AgentSession's bound identity.",
                    code=DomainErrorCode.CONVERSATION_BINDING_MISMATCH,
                )
            return {
                "enrollment_id": existing.enrollment_id,
                "host_namespace": norm_ns,
                "session_id": format_entity_id(
                    existing.session_id, entity_kind="session"
                ),
                "session_mode": target_kind.value,
                "verified": True,
            }

    def verify_for_enrollment(
        self,
        *,
        caller: EnrollmentCallerContext,
        session_id: str,
        resume_secret: str,
        session_mode: str,
        host_namespace: str,
        client_identity_key: str,
    ) -> dict[str, Any]:
        return self._verify_core(
            expected_enrollment_id=caller.enrollment.enrollment_id,
            session_id=session_id,
            resume_secret=resume_secret,
            session_mode=session_mode,
            host_namespace=host_namespace,
            client_identity_key=client_identity_key,
        )

    def verify_for_control(
        self,
        *,
        caller: ControlActor,
        session_id: str,
        resume_secret: str,
        session_mode: str,
        host_namespace: str,
        client_identity_key: str,
    ) -> dict[str, Any]:
        _require_control_actor(caller)
        return self._verify_core(
            expected_enrollment_id=None,
            session_id=session_id,
            resume_secret=resume_secret,
            session_mode=session_mode,
            host_namespace=host_namespace,
            client_identity_key=client_identity_key,
        )


class ResetSessionResumeSecretHandler:
    """Control Plane recovery (`POST /api/v1/sessions/{session_id}/reset-resume-secret`)."""

    def __init__(
        self,
        *,
        on_committed: Callable[[tuple[str, ...]], None],
        idempotency: IdempotencyExecutor,
    ) -> None:
        self._on_committed = on_committed
        self._idempotency = idempotency

    def handle(
        self,
        *,
        caller: ControlActor,
        operation_id: str,
        session_id: str,
        link_enrollment_id: str | None = None,
        verify_host_namespace: str | None = None,
        verify_client_identity_key: str | None = None,
    ) -> dict[str, Any]:
        _require_control_actor(caller)
        sess_int_id = parse_entity_id(session_id, entity_kind="session")
        verify_fields = (verify_host_namespace, verify_client_identity_key)
        any_verify = any(x is not None for x in verify_fields)
        all_verify = all(x is not None for x in verify_fields)
        if any_verify and not all_verify:
            raise ValidationError(
                "verify_host_namespace and verify_client_identity_key must both be provided together."
            )

        norm_verify_ns: str | None = None
        norm_verify_key: str | None = None
        if all_verify:
            assert verify_host_namespace is not None
            assert verify_client_identity_key is not None
            norm_verify_ns = require_host_namespace(verify_host_namespace)
            norm_verify_key = require_client_identity_key(verify_client_identity_key)

        fp_payload: dict[str, Any] = {"session_id": session_id}
        if link_enrollment_id is not None:
            fp_payload["link_enrollment_id"] = link_enrollment_id
        if all_verify:
            fp_payload["verify_host_namespace"] = norm_verify_ns
            fp_payload["verify_client_identity_key"] = norm_verify_key

        minted_once: list[str] = []
        fresh_evicted_leases: list[str] = []

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            existing = uow.sessions.get_by_id(sess_int_id)
            if existing is None:
                raise NotFoundError(f"AgentSession '{session_id}' was not found.")
            if existing.status is not AgentSessionStatus.ACTIVE:
                raise ConflictError(
                    "Cannot reset resume secret for a closed AgentSession."
                )
            agent = uow.agents.get_by_id(existing.agent_id)
            if agent is None or agent.status is not AgentStatus.ACTIVE:
                raise ConflictError("Execution environment unavailable.")
            if link_enrollment_id is not None:
                if (
                    existing.enrollment_id
                    or agent.wakeup_mode is not AgentWakeupMode.SDK_DRIVER
                    or not existing.external_session_id
                ):
                    raise ConflictError(
                        "Only an unpaired managed native conversation can be linked."
                    )
                ns = agent.native_conversation_namespace()
                if (
                    norm_verify_ns != host_for_namespace(ns)
                    or norm_verify_key != existing.external_session_id
                ):
                    raise ConflictError(
                        "Confirm the exact native host and conversation before linking."
                    )
                owner = NativeConversationIndex(
                    uow, ns, external_id=norm_verify_key
                ).owner(norm_verify_key)
                if owner is None or owner.session_id != existing.session_id:
                    raise ConflictError("Native owner changed.")
                digest = compute_enrollment_identity_key_sha256(
                    enrollment_id=link_enrollment_id,
                    session_mode="conversation",
                    host_namespace=norm_verify_ns,
                    client_identity_key=norm_verify_key,
                )
                existing = dataclasses.replace(
                    existing,
                    enrollment_id=link_enrollment_id,
                    enrollment_identity_kind=EnrollmentIdentityKind.CONVERSATION,
                    enrollment_conversation_key_sha256=digest,
                )
            if existing.enrollment_id is None:
                raise ValidationError(
                    "Select the authorized enrollment ID to link first."
                )
            enr = uow.enrollment_tokens.get_by_id(existing.enrollment_id)
            if enr is None or enr.status is not EnrollmentTokenStatus.ACTIVE:
                raise ConflictError(
                    "Parent AgentEnrollmentToken is revoked or missing; rotate or issue a new enrollment token first."
                )
            origin = uow.agents.get_by_id(enr.agent_id)
            if (
                origin is None
                or origin.status is not AgentStatus.ACTIVE
                or (enr.expires_at_ms and enr.expires_at_ms <= t_now)
            ):
                raise ConflictError("Enrollment is inactive.")
            if (
                link_enrollment_id
                and origin.wakeup_mode is not AgentWakeupMode.PULL_ONLY
            ):
                raise ValidationError(
                    "Only a pull-only credential can access a managed native conversation."
                )
            if existing.enrollment_identity_kind is EnrollmentIdentityKind.EPHEMERAL:
                raise ValidationError(
                    "Ephemeral sessions cannot be recovered via reset-resume-secret."
                )

            if norm_verify_ns is not None and norm_verify_key is not None:
                assert existing.enrollment_identity_kind is not None
                expected_sha = compute_enrollment_identity_key_sha256(
                    enrollment_id=existing.enrollment_id,
                    session_mode=existing.enrollment_identity_kind.value,
                    host_namespace=norm_verify_ns,
                    client_identity_key=norm_verify_key,
                )
                if existing.enrollment_conversation_key_sha256 != expected_sha:
                    raise ConflictError(
                        "Provided verify_host_namespace / verify_client_identity_key does not match "
                        "this AgentSession's bound identity; reset aborted with zero state changes.",
                        code=DomainErrorCode.CONVERSATION_BINDING_MISMATCH,
                    )

            fresh_raw, fresh_hash = mint_resume_secret()
            minted_once.append(fresh_raw)
            if existing.active_lease_id:
                fresh_evicted_leases.append(existing.active_lease_id)
            revoked_ids = list(
                uow.tickets.revoke_enrollment_tickets_for_session(
                    session_id=existing.session_id, now_ms=t_now
                )
            )
            updated = dataclasses.replace(
                existing,
                resume_secret_sha256=fresh_hash,
                active_lease_id=None,
                active_lease_expires_at_ms=None,
                active_bridge_instance_id=None,
                last_enroll_request_id=None,
                pending_enroll_claim_sha256=None,
                pending_enroll_claim_expires_at_ms=None,
                version=existing.version + 1,
                updated_at_ms=t_now,
            )
            uow.sessions.update(updated, expected_version=existing.version)
            return {
                "enrollment_id": existing.enrollment_id,
                "revoked_ticket_ids": revoked_ids,
                "session": serialize_session(
                    updated, agent=agent, include_runtime_details=True
                ),
            }

        receipt, replayed = self._idempotency.execute(
            caller=caller,
            command_name="session_resume_secret_reset",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
        )
        if not replayed:
            self._on_committed(tuple(receipt["revoked_ticket_ids"]))
        if not replayed and minted_once:
            return {
                **receipt,
                "evicted_lease_ids": list(fresh_evicted_leases),
                "replayed": False,
                "resume_secret": minted_once[0],
                "secret_retrievable": True,
            }
        return {
            **receipt,
            "evicted_lease_ids": [],
            "recovery_hint": "Resume secret is never persisted in command ledger; invoke reset-resume-secret with a new operation_id if the initial response was lost.",
            "replayed": True,
            "resume_secret": None,
            "secret_retrievable": False,
        }
