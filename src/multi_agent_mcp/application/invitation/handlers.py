"""GroupChat post-creation invitation handlers (invite -> accept | reject | cancel)."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from typing import Any

from multi_agent_mcp.application.common.caller import CallerContext
from multi_agent_mcp.application.common.entity_qualifier import (
    ChatEventAppender,
    EntityQualifier,
)
from multi_agent_mcp.application.common.idempotency import IdempotencyExecutor
from multi_agent_mcp.application.common.security_policy import ServerSecurityPolicy
from multi_agent_mcp.application.invitation.invitation_service import (
    create_pending_invitation_in_tx,
)
from multi_agent_mcp.domain.canonical import (
    derive_member_display_name,
    format_entity_id,
    parse_entity_id,
    parse_optional_after_id,
    require_member_display_name,
    require_prompt_text,
)
from multi_agent_mcp.domain.errors import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)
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
    target_session_ref: dict[str, str] | None = None
    sess = uow.sessions.get_by_id(inv.target_principal.session_id_int)
    if sess is not None:
        target_session_ref = NamedEntityRef.of(
            sess.name, sess.session_id, entity_kind="session"
        ).to_dict()
    payload: dict[str, Any] = {
        "chat": NamedEntityRef.of(
            chat_title, inv.chat_id, entity_kind="chat"
        ).to_dict(),
        "invitation_id": format_entity_id(inv.invitation_id, entity_kind="invitation"),
        "inviter": NamedEntityRef.of(
            inv.inviter_name, inv.inviter_member_id, entity_kind="member"
        ).to_dict(),
        "proposed_display_name": inv.proposed_display_name,
        "status": inv.status.value,
        "suggested_notification_mode": inv.suggested_notification_mode.value,
        "target_principal": inv.target_principal.key,
    }
    if inv.invite_message:
        payload["invite_message"] = inv.invite_message
    if inv.member_prompt:
        payload["member_prompt"] = inv.member_prompt
    if inv.decision_reason is not None:
        payload["decision_reason"] = inv.decision_reason
    if inv.result_member_id is not None:
        payload["result_member_id"] = format_entity_id(
            inv.result_member_id, entity_kind="member"
        )
    if target_session_ref is not None:
        payload["target_session"] = target_session_ref
    return payload


class SendInvitationHandler:
    """`group_membership(action='invite')`: GroupChat-only invitation with atomic DeliveryTask outbox write."""

    def __init__(
        self,
        *,
        ids: IdGeneratorPort,
        idempotency: IdempotencyExecutor,
        qualifier: EntityQualifier,
        guard: ChatPermissionGuard,
        policy: ServerSecurityPolicy,
        on_outbox_enqueued: Callable[[], None] | None = None,
    ) -> None:
        self._ids = ids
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
        proposed_display_name: str | None = None,
        suggested_notification_mode: str = "mentions_only",
        member_prompt: str = "",
        invite_message: str = "",
    ) -> dict[str, Any]:
        caller.require_tool("group_membership:invite")
        parse_entity_id(chat_ref.id, entity_kind="chat")
        explicit_disp = (
            require_member_display_name(
                proposed_display_name,
                field_name="proposed_display_name",
                max_length=128,
            )
            if proposed_display_name is not None
            else None
        )
        notif_enum = NotificationMode(suggested_notification_mode)
        require_prompt_text(member_prompt, field_name="member_prompt")
        require_prompt_text(invite_message, field_name="invite_message")

        fp_payload = {
            "chat": chat_ref.to_dict(),
            "invite_message": invite_message,
            "member_prompt": member_prompt,
            "proposed_display_name": explicit_disp,
            "suggested_notification_mode": notif_enum.value,
            "target_session": target_session_ref.to_dict(),
        }
        enqueued_delivery = False

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            nonlocal enqueued_delivery
            q = self._qualifier.qualify_chat_member_caller(
                uow, caller=caller, chat_ref=chat_ref
            )
            self._guard.require_can_invite(chat=q.chat, actor=q.member)
            if explicit_disp is not None:
                resolved_disp = explicit_disp
            else:
                target_sess, _ = self._qualifier.qualify_session(
                    uow,
                    target_session_ref,
                    caller=caller,
                    require_active=True,
                    require_discoverable_for_caller=True,
                )
                resolved_disp = derive_member_display_name(
                    target_sess.name,
                    field_name="proposed_display_name",
                    fallback_prefix="session",
                    fallback_id=str(target_sess.session_id),
                    max_length=128,
                )
            created = create_pending_invitation_in_tx(
                uow,
                ids=self._ids,
                qualifier=self._qualifier,
                policy=self._policy,
                caller=caller,
                chat=q.chat,
                inviter=q.member,
                target_session_ref=target_session_ref,
                proposed_display_name=resolved_disp,
                suggested_notification_mode=notif_enum,
                member_prompt=member_prompt,
                invite_message=invite_message,
                t_now=t_now,
            )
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

        with self._tx.read() as uow:
            if chat_ref is not None:
                q = self._qualifier.qualify_chat_member_caller(
                    uow, caller=caller, chat_ref=chat_ref
                )
                if q.member.role is not MemberRole.OWNER:
                    invs = uow.invitations.list_invitations(
                        chat_id=q.chat.chat_id,
                        target_principal=caller.principal,
                        status=status_enum,
                        after_id=after_int,
                        limit=limit,
                    )
                else:
                    invs = uow.invitations.list_invitations(
                        chat_id=q.chat.chat_id,
                        status=status_enum,
                        after_id=after_int,
                        limit=limit,
                    )
                return {
                    "invitations": [
                        serialize_invitation(uow, inv, chat_title=q.chat.title)
                        for inv in invs
                    ]
                }

            invs = uow.invitations.list_invitations(
                target_principal=caller.principal,
                status=status_enum,
                after_id=after_int,
                limit=limit,
            )
            items: list[dict[str, Any]] = []
            for inv in invs:
                ch = uow.chats.get_by_id(inv.chat_id)
                items.append(
                    serialize_invitation(
                        uow,
                        inv,
                        chat_title=(
                            ch.title
                            if ch
                            else format_entity_id(inv.chat_id, entity_kind="chat")
                        ),
                    )
                )
            return {"invitations": items}


class RespondInvitationHandler:
    """`group_membership(action='accept_invite' | 'reject_invite')`: atomic accept or reject."""

    def __init__(
        self,
        *,
        ids: IdGeneratorPort,
        idempotency: IdempotencyExecutor,
        qualifier: EntityQualifier,
    ) -> None:
        self._ids = ids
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
        display_name: str | None = None,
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
        disp_override = (
            require_member_display_name(
                display_name, field_name="display_name", max_length=128
            )
            if display_name is not None
            else None
        )
        fp_payload = {
            "chat": chat_ref.to_dict(),
            "decision": decision,
            "display_name": disp_override,
            "invitation_id": format_entity_id(inv_int_id, entity_kind="invitation"),
            "notification_mode": notif_override.value if notif_override else None,
            "reason": reason,
        }

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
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
                uow.invitations.update(rejected, expected_version=inv.version)
                return {
                    "invitation": serialize_invitation(
                        uow, rejected, chat_title=updated_chat.title
                    ),
                }

            require_invitation_transition(inv.status, InvitationStatus.ACCEPTED)
            if chat.status is not ChatStatus.ACTIVE:
                raise PermissionDeniedError("Chat is no longer active.")

            final_disp = disp_override or inv.proposed_display_name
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
                    "display_name": final_disp,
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
                    display_name=final_disp,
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
                    display_name=final_disp,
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
                    member_prompt=inv.member_prompt,
                    delivered_through_sequence=seq,
                    notified_scan_sequence=seq,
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
            uow.invitations.update(accepted, expected_version=inv.version)

            return {
                "invitation": serialize_invitation(
                    uow, accepted, chat_title=updated_chat.title
                ),
                "member": NamedEntityRef.of(
                    member.display_name, member.member_id, entity_kind="member"
                ).to_dict(),
                "notification_mode": final_notif.value,
            }

        receipt, _ = self._idempotency.execute(
            caller=caller,
            command_name=required_cap,
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
            required_tool=required_cap,
        )
        return receipt


class CancelInvitationHandler:
    """`group_membership(action='cancel_invite')`: inviter or group owner cancels a pending invitation."""

    def __init__(
        self,
        *,
        idempotency: IdempotencyExecutor,
        qualifier: EntityQualifier,
        guard: ChatPermissionGuard,
    ) -> None:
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

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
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
            uow.invitations.update(cancelled, expected_version=inv.version)
            return {
                "invitation": serialize_invitation(
                    uow, cancelled, chat_title=updated_chat.title
                ),
            }

        receipt, _ = self._idempotency.execute(
            caller=caller,
            command_name="group_membership:cancel_invite",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
            required_tool="group_membership:cancel_invite",
        )
        return receipt
