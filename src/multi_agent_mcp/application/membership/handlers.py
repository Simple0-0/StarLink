"""Membership handlers: self chat settings, leave/close, and 2-role group member update/removal (owner => can_speak)."""

from __future__ import annotations

import dataclasses
from typing import Any

from multi_agent_mcp.application.common.caller import CallerContext
from multi_agent_mcp.application.common.entity_qualifier import (
    ChatEventAppender,
    EntityQualifier,
)
from multi_agent_mcp.application.common.idempotency import IdempotencyExecutor
from multi_agent_mcp.domain.canonical import (
    format_entity_id,
    parse_entity_id,
    require_member_display_name,
)
from multi_agent_mcp.domain.errors import ValidationError
from multi_agent_mcp.domain.model.chat import (
    Chat,
    ChatMember,
    ChatStatus,
    DirectChat,
    MemberDeliveryBindingStatus,
    MemberRole,
    MemberStatus,
    NotificationMode,
)
from multi_agent_mcp.domain.model.common import NamedEntityRef
from multi_agent_mcp.domain.policy.permission_guard import ChatPermissionGuard
from multi_agent_mcp.domain.ports.repositories import UnitOfWork
from multi_agent_mcp.domain.state.transitions import require_chat_transition


def transfer_group_ownership_in_tx(
    uow: UnitOfWork,
    *,
    chat: Chat,
    current_owner: ChatMember | None,
    target: ChatMember,
    actor_key: str,
    actor_member_id: int | None,
    event_type: str,
    extra_payload: dict[str, Any] | None = None,
    t_now: int,
) -> tuple[Chat, ChatMember]:
    """Single transactional group ownership transfer enforcing `owner => can_speak=True` and demoting old owner to `member`."""
    if current_owner is not None:
        demoted = dataclasses.replace(
            current_owner,
            role=MemberRole.MEMBER,
            version=current_owner.version + 1,
        )
        uow.members.update(demoted, expected_version=current_owner.version)

    restored_can_speak = not target.can_speak
    promoted = dataclasses.replace(
        target,
        role=MemberRole.OWNER,
        can_speak=True,
        version=target.version + 1,
    )
    uow.members.update(promoted, expected_version=target.version)

    payload: dict[str, Any] = {
        "from_member_id": (
            format_entity_id(current_owner.member_id, entity_kind="member")
            if current_owner is not None
            else None
        ),
        "restored_can_speak": restored_can_speak,
        "to_member_id": format_entity_id(target.member_id, entity_kind="member"),
    }
    if extra_payload:
        payload.update(extra_payload)

    updated_chat, _ = ChatEventAppender.append_audit(
        uow,
        chat=chat,
        event_type=event_type,
        actor_key=actor_key,
        actor_member_id=actor_member_id,
        payload=payload,
        now_ms=t_now,
    )
    return updated_chat, promoted


class UpdateSelfMemberHandler:
    """`chat_manage(action='update_my_settings')`: caller's own notification_mode and/or display_name."""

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
        notification_mode: str | None = None,
        display_name: str | None = None,
    ) -> dict[str, Any]:
        caller.require_tool("chat_manage:update_my_settings")
        if notification_mode is None and display_name is None:
            raise ValidationError(
                "Provide at least one of `notification_mode` or `display_name`."
            )
        notif_enum = (
            NotificationMode(notification_mode)
            if notification_mode is not None
            else None
        )
        parse_entity_id(chat_ref.id, entity_kind="chat")
        disp_clean = (
            require_member_display_name(
                display_name, field_name="display_name", max_length=128
            )
            if display_name is not None
            else None
        )
        fp_payload = {
            "chat": chat_ref.to_dict(),
            "display_name": disp_clean,
            "notification_mode": notif_enum.value if notif_enum else None,
        }

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            q = self._qualifier.qualify_chat_member_caller(
                uow, caller=caller, chat_ref=chat_ref
            )
            self._guard.require_can_update_self(chat=q.chat, actor=q.member)

            updated_member = q.member
            if disp_clean is not None and disp_clean != q.member.display_name:
                updated_member = dataclasses.replace(
                    q.member,
                    display_name=disp_clean,
                    version=q.member.version + 1,
                )
                uow.members.update(updated_member, expected_version=q.member.version)

            updated_state = q.delivery_state
            if notif_enum is not None and updated_state is not None:
                updated_state = dataclasses.replace(
                    updated_state,
                    notification_mode=notif_enum,
                    version=updated_state.version + 1,
                    updated_at_ms=t_now,
                )
                uow.delivery_states.update(
                    updated_state,
                    expected_version=q.delivery_state.version,  # type: ignore[union-attr]
                )

            updated_chat, _ = ChatEventAppender.append_audit(
                uow,
                chat=q.chat,
                event_type="member_self_updated",
                actor_key=caller.actor_key,
                actor_member_id=updated_member.member_id,
                payload={
                    "display_name": updated_member.display_name,
                    "member_id": format_entity_id(
                        updated_member.member_id, entity_kind="member"
                    ),
                    "notification_mode": (
                        updated_state.notification_mode.value if updated_state else None
                    ),
                },
                now_ms=t_now,
            )
            return {
                "chat": NamedEntityRef.of(
                    updated_chat.title, updated_chat.chat_id, entity_kind="chat"
                ).to_dict(),
                "member": NamedEntityRef.of(
                    updated_member.display_name,
                    updated_member.member_id,
                    entity_kind="member",
                ).to_dict(),
                "notification_mode": (
                    updated_state.notification_mode.value if updated_state else None
                ),
            }

        receipt, _ = self._idempotency.execute(
            caller=caller,
            command_name="chat_manage:update_my_settings",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
            required_tool="chat_manage:update_my_settings",
        )
        return receipt


class LeaveChatHandler:
    """`chat_manage(action='leave')`: GroupChat removes self; DirectChat closes cleanly & releases pair key."""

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
    ) -> dict[str, Any]:
        caller.require_tool("chat_manage:leave")
        parse_entity_id(chat_ref.id, entity_kind="chat")
        fp_payload = {"chat": chat_ref.to_dict()}

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            q = self._qualifier.qualify_chat_member_caller(
                uow, caller=caller, chat_ref=chat_ref
            )
            active_members = uow.members.list_by_chat(
                chat_id=q.chat.chat_id, active_only=True
            )
            remaining = len(active_members) - 1
            self._guard.require_can_leave(
                chat=q.chat,
                actor=q.member,
                remaining_active_count=remaining,
            )

            left_member = dataclasses.replace(
                q.member,
                status=MemberStatus.LEFT,
                left_at_ms=t_now,
                version=q.member.version + 1,
            )
            uow.members.update(left_member, expected_version=q.member.version)

            next_status = q.chat.status_after_member_leave(
                remaining_active_count=remaining
            )
            if isinstance(q.chat, DirectChat):
                require_chat_transition(q.chat.status, next_status)
                closed_dm = dataclasses.replace(
                    q.chat,
                    status=ChatStatus.CLOSED,
                    active_direct_pair_key=None,
                )
                updated_chat, _ = ChatEventAppender.append_audit(
                    uow,
                    chat=closed_dm,
                    event_type="direct_chat_closed",
                    actor_key=caller.actor_key,
                    actor_member_id=q.member.member_id,
                    payload={
                        "left_member_id": format_entity_id(
                            q.member.member_id, entity_kind="member"
                        )
                    },
                    now_ms=t_now,
                )
                for st in uow.delivery_states.list_active_for_chat(
                    chat_id=q.chat.chat_id
                ):
                    uow.delivery_states.update(
                        dataclasses.replace(
                            st,
                            binding_status=MemberDeliveryBindingStatus.RELEASED,
                            version=st.version + 1,
                            updated_at_ms=t_now,
                            released_at_ms=t_now,
                        ),
                        expected_version=st.version,
                    )
                uow.delivery_tasks.cancel_pending_for_chat(
                    chat_id=q.chat.chat_id, reason="direct_chat_closed", now_ms=t_now
                )
            else:
                updated_chat, _ = ChatEventAppender.append_audit(
                    uow,
                    chat=q.chat,
                    event_type="member_left",
                    actor_key=caller.actor_key,
                    actor_member_id=q.member.member_id,
                    payload={
                        "display_name": q.member.display_name,
                        "member_id": format_entity_id(
                            q.member.member_id, entity_kind="member"
                        ),
                    },
                    now_ms=t_now,
                )
                if q.delivery_state is not None:
                    uow.delivery_states.update(
                        dataclasses.replace(
                            q.delivery_state,
                            binding_status=MemberDeliveryBindingStatus.RELEASED,
                            version=q.delivery_state.version + 1,
                            updated_at_ms=t_now,
                            released_at_ms=t_now,
                        ),
                        expected_version=q.delivery_state.version,
                    )
                uow.delivery_tasks.cancel_pending_for_member_epoch(
                    chat_id=q.chat.chat_id,
                    member_id=q.member.member_id,
                    joined_after_sequence=q.member.joined_after_sequence,
                    reason="member_left",
                    now_ms=t_now,
                )

            return {
                "chat": NamedEntityRef.of(
                    updated_chat.title, updated_chat.chat_id, entity_kind="chat"
                ).to_dict(),
                "chat_status": updated_chat.status.value,
                "left_member": NamedEntityRef.of(
                    q.member.display_name, q.member.member_id, entity_kind="member"
                ).to_dict(),
            }

        receipt, _ = self._idempotency.execute(
            caller=caller,
            command_name="chat_manage:leave",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
            required_tool="chat_manage:leave",
        )
        return receipt


class UpdateMemberHandler:
    """`group_membership(action='update_member')`: transfer ownership (`role='owner'`) or toggle `can_speak` for a member."""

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
        member_ref: NamedEntityRef,
        role: str | None = None,
        can_speak: bool | None = None,
    ) -> dict[str, Any]:
        caller.require_tool("group_membership:update_member")
        parse_entity_id(chat_ref.id, entity_kind="chat")
        if role is None and can_speak is None:
            raise ValidationError("Provide at least one of `role` or `can_speak`.")
        if role is not None and role != "owner":
            raise ValidationError(
                "`role` only supports 'owner' (ownership transfer); groups have only 'owner' and 'member' roles."
            )
        if can_speak is not None and type(can_speak) is not bool:
            raise ValidationError("`can_speak` must be a boolean.")
        if role == "owner" and can_speak is not None:
            raise ValidationError(
                "Ownership transfer (`role='owner'`) cannot be combined with `can_speak`."
            )

        fp_payload = {
            "can_speak": can_speak,
            "chat": chat_ref.to_dict(),
            "member": member_ref.to_dict(),
            "role": role,
        }

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            q = self._qualifier.qualify_chat_member_caller(
                uow, caller=caller, chat_ref=chat_ref
            )
            target = self._qualifier.qualify_target_member(
                uow, chat=q.chat, member_ref=member_ref
            )
            self._guard.require_can_update_member(
                chat=q.chat,
                actor=q.member,
                target=target,
                role=role,
                can_speak=can_speak,
            )

            if role == "owner":
                updated_chat, promoted = transfer_group_ownership_in_tx(
                    uow,
                    chat=q.chat,
                    current_owner=q.member,
                    target=target,
                    actor_key=caller.actor_key,
                    actor_member_id=q.member.member_id,
                    event_type="owner_transferred",
                    t_now=t_now,
                )
                return {
                    "can_speak": promoted.can_speak,
                    "chat": NamedEntityRef.of(
                        updated_chat.title, updated_chat.chat_id, entity_kind="chat"
                    ).to_dict(),
                    "member": NamedEntityRef.of(
                        promoted.display_name, promoted.member_id, entity_kind="member"
                    ).to_dict(),
                    "new_owner": NamedEntityRef.of(
                        promoted.display_name, promoted.member_id, entity_kind="member"
                    ).to_dict(),
                    "role": MemberRole.OWNER.value,
                }

            assert can_speak is not None
            updated_target = dataclasses.replace(
                target,
                can_speak=can_speak,
                version=target.version + 1,
            )
            uow.members.update(updated_target, expected_version=target.version)
            updated_chat, _ = ChatEventAppender.append_audit(
                uow,
                chat=q.chat,
                event_type="member_speaking_permission_updated",
                actor_key=caller.actor_key,
                actor_member_id=q.member.member_id,
                payload={
                    "can_speak": can_speak,
                    "member_id": format_entity_id(
                        target.member_id, entity_kind="member"
                    ),
                },
                now_ms=t_now,
            )

            return {
                "can_speak": can_speak,
                "chat": NamedEntityRef.of(
                    updated_chat.title, updated_chat.chat_id, entity_kind="chat"
                ).to_dict(),
                "member": NamedEntityRef.of(
                    target.display_name, target.member_id, entity_kind="member"
                ).to_dict(),
                "role": target.role.value,
            }

        receipt, _ = self._idempotency.execute(
            caller=caller,
            command_name="group_membership:update_member",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
            required_tool="group_membership:update_member",
        )
        return receipt


class RemoveMemberHandler:
    """`group_membership(action='remove')`: remove an active member from a GroupChat."""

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
        member_ref: NamedEntityRef,
    ) -> dict[str, Any]:
        caller.require_tool("group_membership:remove")
        parse_entity_id(chat_ref.id, entity_kind="chat")
        fp_payload = {
            "chat": chat_ref.to_dict(),
            "member": member_ref.to_dict(),
        }

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            q = self._qualifier.qualify_chat_member_caller(
                uow, caller=caller, chat_ref=chat_ref
            )
            target = self._qualifier.qualify_target_member(
                uow, chat=q.chat, member_ref=member_ref
            )
            self._guard.require_can_remove_member(
                chat=q.chat, actor=q.member, target=target
            )

            removed_target = dataclasses.replace(
                target,
                status=MemberStatus.REMOVED,
                left_at_ms=t_now,
                version=target.version + 1,
            )
            uow.members.update(removed_target, expected_version=target.version)
            target_state = uow.delivery_states.get_for_epoch(
                member_id=target.member_id,
                joined_after_sequence=target.joined_after_sequence,
            )
            if target_state is not None:
                uow.delivery_states.update(
                    dataclasses.replace(
                        target_state,
                        binding_status=MemberDeliveryBindingStatus.RELEASED,
                        version=target_state.version + 1,
                        updated_at_ms=t_now,
                        released_at_ms=t_now,
                    ),
                    expected_version=target_state.version,
                )
            uow.delivery_tasks.cancel_pending_for_member_epoch(
                chat_id=q.chat.chat_id,
                member_id=target.member_id,
                joined_after_sequence=target.joined_after_sequence,
                reason="member_removed",
                now_ms=t_now,
            )
            updated_chat, _ = ChatEventAppender.append_audit(
                uow,
                chat=q.chat,
                event_type="member_removed",
                actor_key=caller.actor_key,
                actor_member_id=q.member.member_id,
                payload={
                    "display_name": target.display_name,
                    "member_id": format_entity_id(
                        target.member_id, entity_kind="member"
                    ),
                },
                now_ms=t_now,
            )
            return {
                "chat": NamedEntityRef.of(
                    updated_chat.title, updated_chat.chat_id, entity_kind="chat"
                ).to_dict(),
                "removed_member": NamedEntityRef.of(
                    target.display_name, target.member_id, entity_kind="member"
                ).to_dict(),
            }

        receipt, _ = self._idempotency.execute(
            caller=caller,
            command_name="group_membership:remove",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
            required_tool="group_membership:remove",
        )
        return receipt
