"""Shared transactional GroupChat invitation creation service reused by `chat_manage:create` and `group_membership:invite`."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from multi_agent_mcp.application.common.caller import CallerContext
from multi_agent_mcp.application.common.entity_qualifier import (
    ChatEventAppender,
    EntityQualifier,
)
from multi_agent_mcp.application.common.security_policy import ServerSecurityPolicy
from multi_agent_mcp.domain.canonical import format_entity_id
from multi_agent_mcp.domain.errors import ConflictError
from multi_agent_mcp.domain.model.agent import AgentWakeupMode
from multi_agent_mcp.domain.model.chat import (
    Chat,
    ChatMember,
    MemberStatus,
    NotificationMode,
)
from multi_agent_mcp.domain.model.common import (
    DeliveryTiming,
    IdGeneratorPort,
    NamedEntityRef,
)
from multi_agent_mcp.domain.model.delivery import (
    DeliveryKind,
    DeliveryStatus,
    DeliveryTask,
    DispatchPhase,
)
from multi_agent_mcp.domain.model.invitation import ChatInvitation, InvitationStatus
from multi_agent_mcp.domain.ports.repositories import UnitOfWork


@dataclass(frozen=True)
class InvitationCreationResult:
    invitation: ChatInvitation
    chat: Chat
    enqueued_delivery: bool


def create_pending_invitation_in_tx(
    uow: UnitOfWork,
    *,
    ids: IdGeneratorPort,
    qualifier: EntityQualifier,
    policy: ServerSecurityPolicy,
    caller: CallerContext,
    chat: Chat,
    inviter: ChatMember,
    target_session_ref: NamedEntityRef,
    proposed_display_name: str,
    suggested_notification_mode: NotificationMode,
    member_prompt: str,
    invite_message: str,
    t_now: int,
) -> InvitationCreationResult:
    """Create a pending GroupChat invitation + atomic Outbox DeliveryTask (fixed LATER) inside an active write UoW."""
    target_session, target_agent = qualifier.qualify_session(
        uow,
        target_session_ref,
        caller=caller,
        require_active=True,
        require_discoverable_for_caller=True,
    )
    target_principal = target_session.principal

    existing_member = uow.members.get_by_principal(
        chat_id=chat.chat_id, principal=target_principal
    )
    if existing_member is not None and existing_member.status is MemberStatus.ACTIVE:
        raise ConflictError(
            "Target participant is already an active member of this chat."
        )

    inv_id = ids.next_id()
    updated_chat, seq = ChatEventAppender.append_audit(
        uow,
        chat=chat,
        event_type="invitation_created",
        actor_key=caller.actor_key,
        actor_member_id=inviter.member_id,
        payload={
            "invitation_id": format_entity_id(inv_id, entity_kind="invitation"),
            "proposed_display_name": proposed_display_name,
            "target_principal": target_principal.key,
        },
        now_ms=t_now,
    )
    inv = ChatInvitation(
        invitation_id=inv_id,
        chat_id=updated_chat.chat_id,
        inviter_member_id=inviter.member_id,
        inviter_name=inviter.display_name,
        target_principal=target_principal,
        proposed_display_name=proposed_display_name,
        suggested_notification_mode=suggested_notification_mode,
        member_prompt=member_prompt,
        invite_message=invite_message,
        status=InvitationStatus.PENDING,
        decision_reason=None,
        result_member_id=None,
        result_joined_after_sequence=None,
        created_event_sequence=seq,
        settled_event_sequence=None,
        version=0,
        created_at_ms=t_now,
        updated_at_ms=t_now,
    )
    uow.invitations.insert(inv)

    enqueued_delivery = False
    if target_agent.wakeup_mode in {
        AgentWakeupMode.SDK_DRIVER,
        AgentWakeupMode.HTTP_PUSH,
    }:
        uow.delivery_tasks.insert(
            DeliveryTask(
                delivery_id=f"dlv_{uuid.uuid4().hex[:24]}",
                delivery_kind=DeliveryKind.GROUP_INVITATION,
                delivery_timing=DeliveryTiming.LATER,
                chat_id=updated_chat.chat_id,
                target_session_id=target_session.session_id,
                target_member_id=None,
                joined_after_sequence=None,
                target_invitation_id=inv_id,
                approval_request_id=None,
                from_sequence=seq,
                through_sequence=seq,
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
        enqueued_delivery = True

    return InvitationCreationResult(
        invitation=inv,
        chat=updated_chat,
        enqueued_delivery=enqueued_delivery,
    )
