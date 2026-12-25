"""Three-tier notification routing policy (`all_messages | mentions_only | manual_only`)."""

from __future__ import annotations

from multi_agent_mcp.domain.model.chat import (
    MemberDeliveryState,
    NotificationMode,
)
from multi_agent_mcp.domain.model.message import ChatMessage


class NotificationRoutingPolicy:
    """Determines whether a committed message triggers a delivery task for a target member."""

    @staticmethod
    def should_notify(
        *,
        delivery_state: MemberDeliveryState,
        message: ChatMessage,
        replied_sender_member_id: int | None = None,
    ) -> bool:
        member_id = delivery_state.member_id
        if message.sender_member_id == member_id:
            return False
        mode = delivery_state.notification_mode
        if mode is NotificationMode.MANUAL_ONLY:
            return False
        if mode is NotificationMode.ALL_MESSAGES:
            return True
        return (
            member_id in message.mention_member_ids
            or message.mention_all
            or replied_sender_member_id == member_id
        )
