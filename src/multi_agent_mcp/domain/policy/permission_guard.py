"""Single authoritative L3 Chat domain permission guard (2 group roles: owner/member + owner=>can_speak invariant)."""

from __future__ import annotations

from multi_agent_mcp.domain.errors import (
    ConflictError,
    PermissionDeniedError,
    SpeakingRevokedError,
    ValidationError,
)
from multi_agent_mcp.domain.model.chat import (
    Chat,
    ChatMember,
    GroupChat,
    MemberRole,
    MemberStatus,
)


class ChatPermissionGuard:
    """Single source of truth for Layer-3 Chat business permissions."""

    @staticmethod
    def require_active_member(member: ChatMember) -> None:
        if member.status is not MemberStatus.ACTIVE:
            raise PermissionDeniedError("Caller is not an active member of this chat.")

    def require_can_read_chat(self, *, chat: Chat, actor: ChatMember) -> None:
        self.require_active_member(actor)
        if chat.status.value == "deleted":
            raise PermissionDeniedError("Deleted chat cannot be read.")

    def require_can_send_message(
        self,
        *,
        chat: Chat,
        actor: ChatMember,
        mention_all: bool,
    ) -> None:
        chat.require_active()
        self.require_active_member(actor)
        if not actor.can_speak:
            raise SpeakingRevokedError(
                "Speaking permission has been revoked for this member in the chat."
            )
        if mention_all:
            chat.require_group_operation("mention_all")
            assert isinstance(chat, GroupChat)
            if actor.role is not MemberRole.OWNER and not chat.allow_member_mention_all:
                raise PermissionDeniedError(
                    "Only the group owner may use mention_all in this group."
                )

    def require_can_update_projects(self, *, chat: Chat, actor: ChatMember) -> None:
        """Both direct peers may organize the shared conversation; only the active owner may organize a group."""
        chat.require_active()
        self.require_active_member(actor)
        required = MemberRole.OWNER if isinstance(chat, GroupChat) else MemberRole.PEER
        if actor.chat_id != chat.chat_id or actor.role is not required:
            raise PermissionDeniedError(
                "Only a current direct peer or the current group owner can change chat projects."
            )

    def require_can_update_chat(self, *, chat: Chat, actor: ChatMember) -> None:
        chat.require_active()
        self.require_active_member(actor)
        chat.require_group_operation("chat_manage:update")
        if actor.role is not MemberRole.OWNER:
            raise PermissionDeniedError(
                "Only the group owner may update group profile or settings."
            )

    def require_can_delete_chat(self, *, chat: Chat, actor: ChatMember) -> None:
        chat.require_active()
        self.require_active_member(actor)
        chat.require_group_operation("chat_manage:delete")
        if actor.role is not MemberRole.OWNER:
            raise PermissionDeniedError("Only the group owner may delete the group.")

    def require_can_invite(self, *, chat: Chat, actor: ChatMember) -> None:
        chat.require_active()
        self.require_active_member(actor)
        chat.require_group_operation("group_membership:invite")
        assert isinstance(chat, GroupChat)
        if actor.role is not MemberRole.OWNER and not chat.allow_member_invites:
            raise PermissionDeniedError("Only the group owner may invite new members.")

    def require_can_cancel_invitation(
        self,
        *,
        chat: Chat,
        actor: ChatMember,
        inviter_member_id: int,
    ) -> None:
        chat.require_active()
        self.require_active_member(actor)
        chat.require_group_operation("group_membership:cancel_invite")
        if actor.member_id == inviter_member_id or actor.role is MemberRole.OWNER:
            return
        raise PermissionDeniedError(
            "Only the inviter or group owner may cancel an invitation."
        )

    def require_can_update_self(self, *, chat: Chat, actor: ChatMember) -> None:
        chat.require_active()
        self.require_active_member(actor)

    def require_can_leave(
        self,
        *,
        chat: Chat,
        actor: ChatMember,
        remaining_active_count: int,
    ) -> None:
        chat.require_active()
        self.require_active_member(actor)
        if isinstance(chat, GroupChat) and actor.role is MemberRole.OWNER:
            if remaining_active_count > 0:
                raise ConflictError(
                    "Group owner must transfer ownership before leaving while other active members remain."
                )
            raise ConflictError(
                "Sole group owner cannot leave; use chat_manage(action='delete') to dissolve the group."
            )

    def require_can_update_member(
        self,
        *,
        chat: Chat,
        actor: ChatMember,
        target: ChatMember,
        role: str | None,
        can_speak: bool | None,
    ) -> None:
        chat.require_active()
        self.require_active_member(actor)
        chat.require_group_operation("group_membership:update_member")
        if target.status is not MemberStatus.ACTIVE:
            raise PermissionDeniedError("Target member is not active in this group.")
        if role is None and can_speak is None:
            raise ValidationError("Provide at least one of `role` or `can_speak`.")

        if role is not None:
            if role != "owner":
                raise ValidationError(
                    "`role` only supports 'owner' (ownership transfer); groups have only 'owner' and 'member' roles."
                )
            if can_speak is not None:
                raise ValidationError(
                    "Ownership transfer (`role='owner'`) cannot be combined with `can_speak`."
                )
            if actor.role is not MemberRole.OWNER:
                raise PermissionDeniedError(
                    "Only the group owner may transfer ownership."
                )
            if actor.member_id == target.member_id:
                raise ConflictError("Owner is already the target member.")
            return

        if can_speak is not None:
            if actor.role is not MemberRole.OWNER:
                raise PermissionDeniedError(
                    "Only the group owner may update member speaking permission."
                )
            if actor.member_id == target.member_id or target.role is MemberRole.OWNER:
                raise PermissionDeniedError(
                    "Group owner always has speaking permission and cannot be muted."
                )

    def require_can_remove_member(
        self,
        *,
        chat: Chat,
        actor: ChatMember,
        target: ChatMember,
    ) -> None:
        chat.require_active()
        self.require_active_member(actor)
        chat.require_group_operation("group_membership:remove")
        if target.status is not MemberStatus.ACTIVE:
            raise PermissionDeniedError("Target member is not active in this group.")
        if actor.role is not MemberRole.OWNER:
            raise PermissionDeniedError("Only the group owner may remove members.")
        if actor.member_id == target.member_id:
            raise PermissionDeniedError(
                "Cannot remove yourself; use chat_manage(action='leave')."
            )
        if target.role is MemberRole.OWNER:
            raise PermissionDeniedError("Cannot remove the group owner.")
