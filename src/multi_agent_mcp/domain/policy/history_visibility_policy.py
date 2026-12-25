"""History visibility window policy (`all` vs `since_join`)."""

from __future__ import annotations

from multi_agent_mcp.domain.model.chat import Chat, ChatMember, HistoryVisibility


class HistoryVisibilityPolicy:
    """Computes the authoritative minimum visible event sequence for a member."""

    @staticmethod
    def min_visible_sequence(*, chat: Chat, member: ChatMember) -> int:
        if chat.history_visibility is HistoryVisibility.ALL:
            return 1
        return member.joined_after_sequence + 1

    def can_view_sequence(
        self,
        *,
        chat: Chat,
        member: ChatMember,
        event_sequence: int,
    ) -> bool:
        return event_sequence >= self.min_visible_sequence(chat=chat, member=member)
