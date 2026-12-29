"""GroupChat post-creation invitation handlers (invite -> accept | reject | cancel)."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from typing import Any

from multi_agent_mcp.application.common.caller import (
    CallerContext,
    revalidate_live_ticket_and_lease,
)
from multi_agent_mcp.application.common.entity_qualifier import (
    ChatEventAppender,
    EntityQualifier,
    current_member_name,
)
from multi_agent_mcp.application.common.idempotency import IdempotencyExecutor
from multi_agent_mcp.application.common.introduction import (
    AgentIntroduction,
    present_to_reader,
)
from multi_agent_mcp.application.common.security_policy import ServerSecurityPolicy
from multi_agent_mcp.application.invitation.invitation_service import (
    create_pending_invitation_in_tx,
)
from multi_agent_mcp.domain.canonical import (
    format_entity_id,
    now_ms,
    parse_entity_id,
    parse_optional_after_id,
    require_prompt_text,
)
from multi_agent_mcp.domain.errors import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)
from multi_agent_mcp.domain.model.agent import AgentWakeupMode
from multi_agent_mcp.domain.model.chat import (
    ChatMember,
    ChatStatus,
    MemberDeliveryBindingStatus,
    MemberDeliveryState,
    MemberRole,
    MemberStatus,
    NotificationMode,
)
from multi_agent_mcp.domain.model.common import (
    IdGeneratorPort,
    NamedEntityRef,
)
from multi_agent_mcp.domain.model.invitation import ChatInvitation, InvitationStatus
from multi_agent_mcp.domain.policy.permission_guard import ChatPermissionGuard
from multi_agent_mcp.domain.ports.repositories import TransactionManager, UnitOfWork
from multi_agent_mcp.domain.state.transitions import require_invitation_transition


def serialize_invitation(
    uow: UnitOfWork,
    inv: ChatInvitation,
    *,
    chat_title: str,
) -> dict[str, Any]:
    target_agent_ref: dict[str, str] | None = None
    sess = uow.sessions.get_by_id(inv.target_principal.session_id_int)
    if sess is not None:
        target_agent_ref = NamedEntityRef.of(
            sess.name, sess.session_id, entity_kind="agent"
        ).to_dict()
    payload: dict[str, Any] = {
        "chat": NamedEntityRef.of(
            chat_title, inv.chat_id, entity_kind="chat"
        ).to_dict(),
        "invitation_id": format_entity_id(inv.invitation_id, entity_kind="invitation"),
        "inviter": NamedEntityRef.of(
            inv.inviter_name, inv.inviter_member_id, entity_kind="member"
        ).to_dict(),
        "status": inv.status.value,
        "suggested_notification_mode": inv.suggested_notification_mode.value,
    }
    if inv.invite_message:
        payload["invite_message"] = inv.invite_message
    if inv.member_prompt and inv.status is InvitationStatus.PENDING:
        payload["member_prompt"] = inv.member_prompt
    if inv.decision_reason is not None:
        payload["decision_reason"] = inv.decision_reason
    if inv.result_member_id is not None:
        payload["result_member_id"] = format_entity_id(
            inv.result_member_id, entity_kind="member"
        )
    if target_agent_ref is not None:
        payload["target_agent"] = target_agent_ref
    return payload


class SendInvitationHandler:
    """`group_membership(action='invite')`: GroupChat-only invitation with atomic DeliveryTask outbox write."""

    def __init__(
        self,
        *,
        ids: IdGeneratorPort,
        on_committed: Callable[[ChatInvitation], None],
        idempotency: IdempotencyExecutor,
        qualifier: EntityQualifier,
        guard: ChatPermissionGuard,
        policy: ServerSecurityPolicy,
        on_outbox_enqueued: Callable[[], None] | None = None,
    ) -> None:
        self._ids = ids
        self._on_committed = on_committed
        self._idempotency = idempotency
        self._qualifier = qualifier
        self._guard = guard
        self._policy = policy
        self._on_outbox_enqueued = on_outbox_enqueued

    def bind_outbox_notifier(self, callback: Callable[[], None] | None) -> None:
        self._on_outbox_enqueued = callback

    def handle(
        self,
        *,
        caller: CallerContext,
        operation_id: str,
        chat_ref: NamedEntityRef,
        target_session_ref: NamedEntityRef,
        suggested_notification_mode: str = "mentions_only",
        member_prompt: str = "",
        invite_message: str = "",
    ) -> dict[str, Any]:
        caller.require_tool("group_membership:invite")
        parse_entity_id(chat_ref.id, entity_kind="chat")
        notif_enum = NotificationMode(suggested_notification_mode)
        require_prompt_text(member_prompt, field_name="member_prompt")
        require_prompt_text(invite_message, field_name="invite_message")

        fp_payload = {
            "chat": chat_ref.to_dict(),
            "invite_message": invite_message,
            "member_prompt": member_prompt,
            "suggested_notification_mode": notif_enum.value,
            "target_session": target_session_ref.to_dict(),
        }
        enqueued_delivery = False

        changed: ChatInvitation | None = None

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            nonlocal changed
            nonlocal enqueued_delivery
            q = self._qualifier.qualify_chat_member_caller(
                uow, caller=caller, chat_ref=chat_ref
            )
            self._guard.require_can_invite(chat=q.chat, actor=q.member)
            created = create_pending_invitation_in_tx(
                uow,
                ids=self._ids,
                qualifier=self._qualifier,
                policy=self._policy,
                caller=caller,
                chat=q.chat,
                inviter=q.member,
                target_session_ref=target_session_ref,
                suggested_notification_mode=notif_enum,
                member_prompt=member_prompt,
                invite_message=invite_message,
                t_now=t_now,
            )
            changed = created.invitation
            if created.enqueued_delivery:
                enqueued_delivery = True
            return {
                "invitation": serialize_invitation(
                    uow,
                    created.invitation,
                    chat_title=created.chat.title,
                ),
            }

        receipt, replayed = self._idempotency.execute(
            caller=caller,
            command_name="group_membership:invite",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
            required_tool="group_membership:invite",
        )
        if not replayed and enqueued_delivery and self._on_outbox_enqueued is not None:
            self._on_outbox_enqueued()
        if not replayed and changed is not None:
            self._on_committed(changed)
        return receipt


class ListInvitationsHandler:
    """`collab_query:invitations`: lists invitations targeted to caller, or all invitations in a chat for group owner."""

    def __init__(
        self,
        *,
        tx: TransactionManager,
        qualifier: EntityQualifier,
    ) -> None:
        self._tx = tx
        self._qualifier = qualifier

    def handle(
        self,
        *,
        caller: CallerContext,
        chat_ref: NamedEntityRef | None = None,
        status: str | None = None,
        after_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        caller.require_tool("collab_query:invitations")
        status_enum = InvitationStatus(status) if status is not None else None
        if limit < 1 or limit > 200:
            raise ValidationError("limit must be between 1 and 200.")
        after_int = parse_optional_after_id(after_id, entity_kind="invitation")

        pull = caller.agent.wakeup_mode is AgentWakeupMode.PULL_ONLY
        for committing, transaction in ((False, self._tx.read), (True, self._tx.write)):
            with transaction() as uow:
                _, reader, env = revalidate_live_ticket_and_lease(
                    uow,
                    ticket_id=caller.ticket.ticket_id,
                    required_tool="collab_query:invitations",
                    current_ms=now_ms(),
                )
                scoped_chat = None
                target = caller.principal
                if chat_ref is not None:
                    q = self._qualifier.qualify_chat_member_caller(
                        uow, caller=caller, chat_ref=chat_ref
                    )
                    scoped_chat = q.chat
                    if q.member.role is MemberRole.OWNER:
                        target = None

                rows = uow.invitations.list_invitations(
                    chat_id=scoped_chat.chat_id if scoped_chat else None,
                    target_principal=target,
                    status=status_enum,
                    after_id=after_int,
                    limit=limit + 1,
                )
                invs = rows[:limit]
                items = []
                for inv in invs:
                    ch = scoped_chat or uow.chats.get_by_id(inv.chat_id)
                    title = (
                        ch.title
                        if ch
                        else format_entity_id(inv.chat_id, entity_kind="chat")
                    )
                    items.append(serialize_invitation(uow, inv, chat_title=title))
                context = {}
                if (
                    scoped_chat is None
                    and pull
                    and any(inv.status is InvitationStatus.PENDING for inv in invs)
                    and AgentIntroduction.pending(reader, env)
                ):
                    if not committing:
                        continue
                    context = present_to_reader(uow, reader, env)
                return {
                    "invitations": items,
                    "next_after_id": items[-1]["invitation_id"]
                    if len(rows) > limit
                    else None,
                    **context,
                }


class RespondInvitationHandler:
    """`group_membership(action='accept_invite' | 'reject_invite')`: atomic accept or reject."""

    def __init__(
        self,
        *,
        ids: IdGeneratorPort,
        on_committed: Callable[[ChatInvitation], None],
        idempotency: IdempotencyExecutor,
        qualifier: EntityQualifier,
    ) -> None:
        self._ids = ids
        self._on_committed = on_committed
        self._idempotency = idempotency
        self._qualifier = qualifier

    def handle(
        self,
        *,
        caller: CallerContext,
        operation_id: str,
        chat_ref: NamedEntityRef,
        invitation_id: str,
        decision: str,
        notification_mode: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        if decision not in {"accept", "reject"}:
            raise ValidationError("decision must be 'accept' or 'reject'.")
        required_cap = (
            "group_membership:accept_invite"
            if decision == "accept"
            else "group_membership:reject_invite"
        )
        caller.require_tool(required_cap)
        inv_int_id = parse_entity_id(invitation_id, entity_kind="invitation")
        notif_override = (
            NotificationMode(notification_mode)
            if notification_mode is not None
            else None
        )
        parse_entity_id(chat_ref.id, entity_kind="chat")
        fp_payload = {
            "chat": chat_ref.to_dict(),
            "decision": decision,
            "invitation_id": format_entity_id(inv_int_id, entity_kind="invitation"),
            "notification_mode": notif_override.value if notif_override else None,
            "reason": reason,
        }

        changed: ChatInvitation | None = None

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            nonlocal changed
            chat = self._qualifier.qualify_chat(uow, chat_ref, allow_closed=False)
            inv = uow.invitations.get_by_id(inv_int_id)
            if inv is None or inv.chat_id != chat.chat_id:
                raise NotFoundError(
                    f"Invitation id '{inv_int_id}' was not found in chat '{chat.title}'."
                )
            if inv.target_principal != caller.principal:
                raise PermissionDeniedError(
                    "Only the invited session may respond to this invitation."
                )

            if decision == "reject":
                require_invitation_transition(inv.status, InvitationStatus.REJECTED)
                reason_text = (reason or "").strip() or "declined"
                updated_chat, seq = ChatEventAppender.append_audit(
                    uow,
                    chat=chat,
                    event_type="invitation_rejected",
                    actor_key=caller.actor_key,
                    actor_member_id=None,
                    payload={
                        "invitation_id": format_entity_id(
                            inv.invitation_id, entity_kind="invitation"
                        ),
                        "reason": reason_text,
                        "target_principal": inv.target_principal.key,
                    },
                    now_ms=t_now,
                )
                rejected = dataclasses.replace(
                    inv,
                    status=InvitationStatus.REJECTED,
                    decision_reason=reason_text,
                    settled_event_sequence=seq,
                    version=inv.version + 1,
                    updated_at_ms=t_now,
                )
                changed = rejected
                uow.invitations.update(rejected, expected_version=inv.version)
                return {
                    "invitation": serialize_invitation(
                        uow, rejected, chat_title=updated_chat.title
                    ),
                }

            require_invitation_transition(inv.status, InvitationStatus.ACCEPTED)
            if chat.status is not ChatStatus.ACTIVE:
                raise PermissionDeniedError("Chat is no longer active.")

            final_notif = notif_override or inv.suggested_notification_mode
            existing_member = uow.members.get_by_principal(
                chat_id=chat.chat_id, principal=caller.principal
            )
            if (
                existing_member is not None
                and existing_member.status is MemberStatus.ACTIVE
            ):
                raise ConflictError("Caller is already an active member of this chat.")

            event_type = (
                "member_rejoined" if existing_member is not None else "member_joined"
            )
            member_id = (
                existing_member.member_id
                if existing_member is not None
                else self._ids.next_id()
            )
            updated_chat, seq = ChatEventAppender.append_audit(
                uow,
                chat=chat,
                event_type=event_type,
                actor_key=caller.actor_key,
                actor_member_id=member_id,
                payload={
                    "invitation_id": format_entity_id(
                        inv.invitation_id, entity_kind="invitation"
                    ),
                    "member_id": format_entity_id(member_id, entity_kind="member"),
                    "principal": caller.principal.key,
                },
                now_ms=t_now,
            )

            if existing_member is None:
                member = ChatMember(
                    member_id=member_id,
                    chat_id=chat.chat_id,
                    principal=caller.principal,
                    role=MemberRole.MEMBER,
                    can_speak=True,
                    status=MemberStatus.ACTIVE,
                    joined_after_sequence=seq,
                    read_through_sequence=seq,
                    joined_at_ms=t_now,
                    left_at_ms=None,
                    version=0,
                )
                uow.members.insert(member)
            else:
                member = ChatMember(
                    member_id=existing_member.member_id,
                    chat_id=chat.chat_id,
                    principal=caller.principal,
                    role=MemberRole.MEMBER,
                    can_speak=True,
                    status=MemberStatus.ACTIVE,
                    joined_after_sequence=seq,
                    read_through_sequence=seq,
                    joined_at_ms=t_now,
                    left_at_ms=None,
                    version=existing_member.version + 1,
                )
                uow.members.update(member, expected_version=existing_member.version)

            uow.delivery_states.insert(
                MemberDeliveryState(
                    member_id=member.member_id,
                    joined_after_sequence=seq,
                    chat_id=chat.chat_id,
                    session_id=caller.session.session_id,
                    binding_status=MemberDeliveryBindingStatus.ACTIVE,
                    notification_mode=final_notif,
                    delivered_through_sequence=seq,
                    version=0,
                    created_at_ms=t_now,
                    updated_at_ms=t_now,
                    released_at_ms=None,
                )
            )

            accepted = dataclasses.replace(
                inv,
                status=InvitationStatus.ACCEPTED,
                result_member_id=member.member_id,
                result_joined_after_sequence=seq,
                settled_event_sequence=seq,
                version=inv.version + 1,
                updated_at_ms=t_now,
            )
            changed = accepted
            uow.invitations.update(accepted, expected_version=inv.version)

            return {
                "invitation": serialize_invitation(
                    uow, accepted, chat_title=updated_chat.title
                ),
                "member": NamedEntityRef.of(
                    current_member_name(uow, member),
                    member.member_id,
                    entity_kind="member",
                ).to_dict(),
                "notification_mode": final_notif.value,
            }

        receipt, replayed = self._idempotency.execute(
            caller=caller,
            command_name=required_cap,
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
            required_tool=required_cap,
        )
        if not replayed and changed is not None:
            self._on_committed(changed)
        return receipt


class CancelInvitationHandler:
    """`group_membership(action='cancel_invite')`: inviter or group owner cancels a pending invitation."""

    def __init__(
        self,
        *,
        on_committed: Callable[[ChatInvitation], None],
        idempotency: IdempotencyExecutor,
        qualifier: EntityQualifier,
        guard: ChatPermissionGuard,
    ) -> None:
        self._on_committed = on_committed
        self._idempotency = idempotency
        self._qualifier = qualifier
        self._guard = guard

    def handle(
        self,
        *,
        caller: CallerContext,
        operation_id: str,
        chat_ref: NamedEntityRef,
        invitation_id: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        caller.require_tool("group_membership:cancel_invite")
        parse_entity_id(chat_ref.id, entity_kind="chat")
        inv_int_id = parse_entity_id(invitation_id, entity_kind="invitation")
        fp_payload = {
            "chat": chat_ref.to_dict(),
            "invitation_id": format_entity_id(inv_int_id, entity_kind="invitation"),
            "reason": reason,
        }

        changed: ChatInvitation | None = None

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            nonlocal changed
            q = self._qualifier.qualify_chat_member_caller(
                uow, caller=caller, chat_ref=chat_ref
            )
            inv = uow.invitations.get_by_id(inv_int_id)
            if inv is None or inv.chat_id != q.chat.chat_id:
                raise NotFoundError(
                    f"Invitation id '{inv_int_id}' was not found in chat '{q.chat.title}'."
                )
            self._guard.require_can_cancel_invitation(
                chat=q.chat,
                actor=q.member,
                inviter_member_id=inv.inviter_member_id,
            )
            require_invitation_transition(inv.status, InvitationStatus.CANCELLED)
            reason_text = (reason or "").strip() or "cancelled"
            updated_chat, seq = ChatEventAppender.append_audit(
                uow,
                chat=q.chat,
                event_type="invitation_cancelled",
                actor_key=caller.actor_key,
                actor_member_id=q.member.member_id,
                payload={
                    "invitation_id": format_entity_id(
                        inv.invitation_id, entity_kind="invitation"
                    ),
                    "reason": reason_text,
                },
                now_ms=t_now,
            )
            cancelled = dataclasses.replace(
                inv,
                status=InvitationStatus.CANCELLED,
                decision_reason=reason_text,
                settled_event_sequence=seq,
                version=inv.version + 1,
                updated_at_ms=t_now,
            )
            changed = cancelled
            uow.invitations.update(cancelled, expected_version=inv.version)
            return {
                "invitation": serialize_invitation(
                    uow, cancelled, chat_title=updated_chat.title
                ),
            }

        receipt, replayed = self._idempotency.execute(
            caller=caller,
            command_name="group_membership:cancel_invite",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
            required_tool="group_membership:cancel_invite",
        )
        if not replayed and changed is not None:
            self._on_committed(changed)
        return receipt
