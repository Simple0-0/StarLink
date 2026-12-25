"""Unified Chat inheritance hierarchy (Chat -> DirectChat | GroupChat), ChatMember (2 group roles + owner can_speak invariant), and MemberDeliveryState."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum

from multi_agent_mcp.domain.canonical import (
    require_member_display_name,
    require_non_empty_text,
    require_non_negative_int,
    require_positive_int,
    require_prompt_text,
    require_sha256,
    require_single_line_name,
)
from multi_agent_mcp.domain.errors import (
    DirectChatOperationNotAllowedError,
    InvalidStateTransitionError,
    ValidationError,
)
from multi_agent_mcp.domain.model.common import ParticipationEpoch, Principal


class ChatKind(str, Enum):
    DIRECT = "direct"
    GROUP = "group"


class ChatStatus(str, Enum):
    ACTIVE = "active"
    CLOSED = "closed"
    DELETING = "deleting"
    DELETED = "deleted"


class HistoryVisibility(str, Enum):
    ALL = "all"
    SINCE_JOIN = "since_join"


class MemberRole(str, Enum):
    OWNER = "owner"
    MEMBER = "member"
    PEER = "peer"


class MemberStatus(str, Enum):
    ACTIVE = "active"
    LEFT = "left"
    REMOVED = "removed"


class NotificationMode(str, Enum):
    ALL_MESSAGES = "all_messages"
    MENTIONS_ONLY = "mentions_only"
    MANUAL_ONLY = "manual_only"


class MemberDeliveryBindingStatus(str, Enum):
    ACTIVE = "active"
    RELEASED = "released"


def make_pair_participants_key(first: Principal, second: Principal) -> str:
    """Canonical order-independent key for a pair of distinct Principals."""
    if not isinstance(first, Principal) or not isinstance(second, Principal):
        raise ValidationError("DirectChat peers must be Principal instances.")
    if first == second:
        raise ValidationError("DirectChat requires two distinct participants.")
    ordered = sorted((first.key, second.key))
    return f"{ordered[0]}|{ordered[1]}"


@dataclass(frozen=True)
class Chat(ABC):
    """Abstract base aggregate unifying DirectChat and GroupChat."""

    chat_id: int
    title: str
    description: str
    status: ChatStatus
    history_visibility: HistoryVisibility
    event_sequence: int
    version: int
    created_at_ms: int
    updated_at_ms: int

    def __post_init__(self) -> None:
        require_positive_int(self.chat_id, field_name="chat_id")
        require_single_line_name(self.title, field_name="chat.title", max_length=255)
        if not isinstance(self.description, str) or "\x00" in self.description:
            raise ValidationError("chat.description must be a valid string.")
        if not isinstance(self.status, ChatStatus):
            raise ValidationError("chat.status must be a ChatStatus.")
        if not isinstance(self.history_visibility, HistoryVisibility):
            raise ValidationError(
                "chat.history_visibility must be a HistoryVisibility."
            )
        require_non_negative_int(self.event_sequence, field_name="event_sequence")
        require_non_negative_int(self.version, field_name="version")
        require_positive_int(self.created_at_ms, field_name="created_at_ms")
        require_positive_int(self.updated_at_ms, field_name="updated_at_ms")
        if self.updated_at_ms < self.created_at_ms:
            raise ValidationError("updated_at_ms must be >= created_at_ms.")

    @property
    @abstractmethod
    def chat_kind(self) -> ChatKind: ...

    @abstractmethod
    def default_notification_mode(self) -> NotificationMode: ...

    @abstractmethod
    def initial_member_role(self, *, is_creator: bool) -> MemberRole: ...

    @abstractmethod
    def require_group_operation(self, operation_name: str) -> None: ...

    @abstractmethod
    def status_after_member_leave(
        self, *, remaining_active_count: int
    ) -> ChatStatus: ...

    def require_active(self) -> None:
        if self.status is not ChatStatus.ACTIVE:
            raise InvalidStateTransitionError(
                f"Chat '{self.title}' (id='{self.chat_id}') is not active (status='{self.status.value}')."
            )


@dataclass(frozen=True)
class DirectChat(Chat):
    """1-on-1 peer-to-peer direct collaboration channel (strictly 2 peers, direct admission)."""

    EXACT_MEMBERS = 2

    pair_participants_key: str
    active_direct_pair_key: str | None

    def __post_init__(self) -> None:
        super().__post_init__()
        require_non_empty_text(
            self.pair_participants_key,
            field_name="pair_participants_key",
            max_length=512,
        )
        if self.history_visibility is not HistoryVisibility.ALL:
            raise ValidationError("DirectChat history_visibility must be 'all'.")
        if self.status is ChatStatus.ACTIVE:
            if self.active_direct_pair_key != self.pair_participants_key:
                raise ValidationError(
                    "Active DirectChat must set active_direct_pair_key == pair_participants_key."
                )
        else:
            if self.active_direct_pair_key is not None:
                raise ValidationError(
                    "Non-active DirectChat must clear active_direct_pair_key."
                )

    @property
    def chat_kind(self) -> ChatKind:
        return ChatKind.DIRECT

    def default_notification_mode(self) -> NotificationMode:
        return NotificationMode.ALL_MESSAGES

    def initial_member_role(self, *, is_creator: bool) -> MemberRole:
        return MemberRole.PEER

    def require_group_operation(self, operation_name: str) -> None:
        raise DirectChatOperationNotAllowedError(
            f"Operation '{operation_name}' is only allowed in a GroupChat, not a DirectChat."
        )

    def status_after_member_leave(self, *, remaining_active_count: int) -> ChatStatus:
        return ChatStatus.CLOSED


@dataclass(frozen=True)
class GroupChat(Chat):
    """Multi-participant collaboration group (owner-initialized, invitation-driven admission, 2-role hierarchy)."""

    allow_member_invites: bool
    allow_member_mention_all: bool

    def __post_init__(self) -> None:
        super().__post_init__()
        if type(self.allow_member_invites) is not bool:
            raise ValidationError("allow_member_invites must be a bool.")
        if type(self.allow_member_mention_all) is not bool:
            raise ValidationError("allow_member_mention_all must be a bool.")

    @property
    def chat_kind(self) -> ChatKind:
        return ChatKind.GROUP

    def default_notification_mode(self) -> NotificationMode:
        return NotificationMode.MENTIONS_ONLY

    def initial_member_role(self, *, is_creator: bool) -> MemberRole:
        return MemberRole.OWNER if is_creator else MemberRole.MEMBER

    def require_group_operation(self, operation_name: str) -> None:
        return None

    def status_after_member_leave(self, *, remaining_active_count: int) -> ChatStatus:
        return ChatStatus.ACTIVE


class ChatFactory:
    """Polymorphic factory enforcing DirectChat (==2) vs GroupChat (>=1) construction invariants."""

    @staticmethod
    def create_new(
        *,
        chat_id: int,
        chat_kind: ChatKind,
        title: str,
        description: str,
        participants: tuple[Principal, ...],
        history_visibility: HistoryVisibility | None,
        allow_member_invites: bool,
        allow_member_mention_all: bool,
        now_ms: int,
    ) -> Chat:
        distinct = {p.key for p in participants}
        if len(distinct) != len(participants):
            raise ValidationError("Initial chat participants must be distinct.")

        if chat_kind is ChatKind.DIRECT:
            if len(participants) != DirectChat.EXACT_MEMBERS:
                raise ValidationError(
                    f"DirectChat requires exactly {DirectChat.EXACT_MEMBERS} distinct participants (got {len(participants)})."
                )
            if (
                history_visibility is not None
                and history_visibility is not HistoryVisibility.ALL
            ):
                raise ValidationError(
                    "DirectChat only supports history_visibility='all'."
                )
            pair_key = make_pair_participants_key(participants[0], participants[1])
            return DirectChat(
                chat_id=chat_id,
                title=title,
                description=description,
                status=ChatStatus.ACTIVE,
                history_visibility=HistoryVisibility.ALL,
                event_sequence=1,
                version=0,
                created_at_ms=now_ms,
                updated_at_ms=now_ms,
                pair_participants_key=pair_key,
                active_direct_pair_key=pair_key,
            )

        if chat_kind is ChatKind.GROUP:
            if len(participants) < 1:
                raise ValidationError(
                    "GroupChat requires at least the creator (owner) participant."
                )
            return GroupChat(
                chat_id=chat_id,
                title=title,
                description=description,
                status=ChatStatus.ACTIVE,
                history_visibility=history_visibility or HistoryVisibility.SINCE_JOIN,
                event_sequence=1,
                version=0,
                created_at_ms=now_ms,
                updated_at_ms=now_ms,
                allow_member_invites=allow_member_invites,
                allow_member_mention_all=allow_member_mention_all,
            )

        raise ValidationError(f"Unsupported chat_kind '{chat_kind}'.")


@dataclass(frozen=True)
class ChatMember:
    """Authoritative membership fact within a Chat (enforces owner => can_speak invariant)."""

    member_id: int
    chat_id: int
    principal: Principal
    display_name: str
    role: MemberRole
    can_speak: bool
    status: MemberStatus
    joined_after_sequence: int
    read_through_sequence: int
    joined_at_ms: int
    left_at_ms: int | None
    version: int

    def __post_init__(self) -> None:
        require_positive_int(self.member_id, field_name="member_id")
        require_positive_int(self.chat_id, field_name="chat_id")
        if not isinstance(self.principal, Principal):
            raise ValidationError("member.principal must be a Principal.")
        require_member_display_name(
            self.display_name, field_name="member.display_name", max_length=128
        )
        if not isinstance(self.role, MemberRole):
            raise ValidationError("member.role must be a MemberRole.")
        if type(self.can_speak) is not bool:
            raise ValidationError("member.can_speak must be a bool.")
        if self.role is MemberRole.OWNER and not self.can_speak:
            raise ValidationError("Group owner must always have can_speak=True.")
        if not isinstance(self.status, MemberStatus):
            raise ValidationError("member.status must be a MemberStatus.")
        require_positive_int(
            self.joined_after_sequence, field_name="joined_after_sequence"
        )
        require_positive_int(
            self.read_through_sequence, field_name="read_through_sequence"
        )
        if self.read_through_sequence < self.joined_after_sequence:
            raise ValidationError(
                "read_through_sequence must be >= joined_after_sequence."
            )
        require_positive_int(self.joined_at_ms, field_name="joined_at_ms")
        if self.left_at_ms is not None:
            require_positive_int(self.left_at_ms, field_name="left_at_ms")
        require_non_negative_int(self.version, field_name="version")

    @property
    def session_id(self) -> int:
        return self.principal.session_id_int

    @property
    def participation_epoch(self) -> ParticipationEpoch:
        return ParticipationEpoch(
            chat_id=self.chat_id,
            member_id=self.member_id,
            joined_after_sequence=self.joined_after_sequence,
        )

    @property
    def active_display_name(self) -> str | None:
        return self.display_name if self.status is MemberStatus.ACTIVE else None


@dataclass(frozen=True)
class MemberDeliveryState:
    """Per-participation-epoch notification preferences and delivery watermarks."""

    member_id: int
    joined_after_sequence: int
    chat_id: int
    session_id: int | None
    binding_status: MemberDeliveryBindingStatus
    notification_mode: NotificationMode
    member_prompt: str
    delivered_through_sequence: int
    notified_scan_sequence: int
    version: int
    created_at_ms: int
    updated_at_ms: int
    released_at_ms: int | None
    last_delivered_prompt_sha256: str | None = None

    def __post_init__(self) -> None:
        require_positive_int(self.member_id, field_name="member_id")
        require_positive_int(
            self.joined_after_sequence, field_name="joined_after_sequence"
        )
        require_positive_int(self.chat_id, field_name="chat_id")
        if self.session_id is not None:
            require_positive_int(self.session_id, field_name="session_id")
        elif self.binding_status is MemberDeliveryBindingStatus.ACTIVE:
            raise ValidationError("active delivery state requires session_id.")
        if not isinstance(self.binding_status, MemberDeliveryBindingStatus):
            raise ValidationError(
                "binding_status must be a MemberDeliveryBindingStatus."
            )
        if not isinstance(self.notification_mode, NotificationMode):
            raise ValidationError("notification_mode must be a NotificationMode.")
        require_prompt_text(self.member_prompt, field_name="member_prompt")
        require_positive_int(
            self.delivered_through_sequence, field_name="delivered_through_sequence"
        )
        require_positive_int(
            self.notified_scan_sequence, field_name="notified_scan_sequence"
        )
        if self.delivered_through_sequence < self.joined_after_sequence:
            raise ValidationError(
                "delivered_through_sequence must be >= joined_after_sequence."
            )
        if self.notified_scan_sequence < self.joined_after_sequence:
            raise ValidationError(
                "notified_scan_sequence must be >= joined_after_sequence."
            )
        require_non_negative_int(self.version, field_name="version")
        require_positive_int(self.created_at_ms, field_name="created_at_ms")
        require_positive_int(self.updated_at_ms, field_name="updated_at_ms")
        if self.last_delivered_prompt_sha256 is not None:
            require_sha256(
                self.last_delivered_prompt_sha256,
                field_name="last_delivered_prompt_sha256",
            )
        if self.binding_status is MemberDeliveryBindingStatus.RELEASED:
            if self.released_at_ms is None:
                raise ValidationError(
                    "released delivery state requires released_at_ms."
                )
            require_positive_int(self.released_at_ms, field_name="released_at_ms")
        elif self.released_at_ms is not None:
            raise ValidationError(
                "active delivery state must have released_at_ms=None."
            )
