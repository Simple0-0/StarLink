"""GroupChat post-creation invitation handshake entity."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from multi_agent_mcp.domain.canonical import (
    require_member_display_name,
    require_non_negative_int,
    require_positive_int,
    require_prompt_text,
    require_single_line_name,
)
from multi_agent_mcp.domain.errors import ValidationError
from multi_agent_mcp.domain.model.chat import NotificationMode
from multi_agent_mcp.domain.model.common import Principal


class InvitationStatus(str, Enum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    CANCELLED = "cancelled"


def make_pending_target_key(chat_id: int, target: Principal) -> str:
    require_positive_int(chat_id, field_name="chat_id")
    if not isinstance(target, Principal):
        raise ValidationError("target must be a Principal.")
    return f"{chat_id}:{target.key}"


@dataclass(frozen=True)
class ChatInvitation:
    invitation_id: int
    chat_id: int
    inviter_member_id: int
    inviter_name: str
    target_principal: Principal
    proposed_display_name: str
    suggested_notification_mode: NotificationMode
    member_prompt: str
    invite_message: str
    status: InvitationStatus
    decision_reason: str | None
    result_member_id: int | None
    result_joined_after_sequence: int | None
    created_event_sequence: int
    settled_event_sequence: int | None
    version: int
    created_at_ms: int
    updated_at_ms: int

    def __post_init__(self) -> None:
        require_positive_int(self.invitation_id, field_name="invitation_id")
        require_positive_int(self.chat_id, field_name="chat_id")
        require_positive_int(self.inviter_member_id, field_name="inviter_member_id")
        require_single_line_name(
            self.inviter_name, field_name="inviter_name", max_length=128
        )
        if not isinstance(self.target_principal, Principal):
            raise ValidationError("target_principal must be a Principal.")
        require_member_display_name(
            self.proposed_display_name,
            field_name="proposed_display_name",
            max_length=128,
        )
        if not isinstance(self.suggested_notification_mode, NotificationMode):
            raise ValidationError(
                "suggested_notification_mode must be a NotificationMode."
            )
        require_prompt_text(self.member_prompt, field_name="member_prompt")
        require_prompt_text(self.invite_message, field_name="invite_message")
        if not isinstance(self.status, InvitationStatus):
            raise ValidationError("status must be an InvitationStatus.")
        require_positive_int(
            self.created_event_sequence, field_name="created_event_sequence"
        )
        require_non_negative_int(self.version, field_name="version")
        require_positive_int(self.created_at_ms, field_name="created_at_ms")
        require_positive_int(self.updated_at_ms, field_name="updated_at_ms")

        if self.status is InvitationStatus.PENDING:
            if (
                self.settled_event_sequence is not None
                or self.result_member_id is not None
                or self.result_joined_after_sequence is not None
                or self.decision_reason is not None
            ):
                raise ValidationError(
                    "pending invitation must not have settlement fields."
                )
        elif self.status is InvitationStatus.ACCEPTED:
            if (
                self.settled_event_sequence is None
                or self.result_member_id is None
                or self.result_joined_after_sequence is None
            ):
                raise ValidationError(
                    "accepted invitation requires settled_event_sequence, result_member_id, and result_joined_after_sequence."
                )
        else:  # REJECTED or CANCELLED
            if self.settled_event_sequence is None:
                raise ValidationError(
                    "rejected/cancelled invitation requires settled_event_sequence."
                )
            if (
                self.result_member_id is not None
                or self.result_joined_after_sequence is not None
            ):
                raise ValidationError(
                    "rejected/cancelled invitation must not have result member fields."
                )

    @property
    def pending_target_key(self) -> str | None:
        if self.status is InvitationStatus.PENDING:
            return make_pending_target_key(self.chat_id, self.target_principal)
        return None
