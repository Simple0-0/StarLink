"""NamedEntityRef ({name, id}) qualification, anti-oracle message lookup, and decoupled sequence/audit event appender."""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from typing import Any

from multi_agent_mcp.application.common.caller import (
    CallerContext,
    ControlActor,
    LocalConsoleContext,
    OperatorContext,
)
from multi_agent_mcp.application.common.security_policy import ServerSecurityPolicy
from multi_agent_mcp.domain.canonical import (
    canonical_sha256,
    format_entity_id,
    parse_entity_id,
)
from multi_agent_mcp.domain.errors import (
    NameIdMismatchError,
    NotFoundError,
    PermissionDeniedError,
    SessionNotDiscoverableError,
)
from multi_agent_mcp.domain.model.agent import (
    AgentSession,
    AgentSessionStatus,
    AgentStatus,
    RegisteredAgent,
)
from multi_agent_mcp.domain.model.chat import (
    Chat,
    ChatMember,
    ChatStatus,
    MemberDeliveryState,
    MemberStatus,
)
from multi_agent_mcp.domain.model.common import NamedEntityRef
from multi_agent_mcp.domain.model.message import ChatEvent, ChatMessage
from multi_agent_mcp.domain.policy.history_visibility_policy import (
    HistoryVisibilityPolicy,
)
from multi_agent_mcp.domain.ports.repositories import UnitOfWork


@dataclass(frozen=True)
class QualifiedChatMember:
    chat: Chat
    member: ChatMember
    delivery_state: MemberDeliveryState | None


@dataclass(frozen=True)
class QualifiedMessageAccess:
    chat: Chat
    member: ChatMember
    delivery_state: MemberDeliveryState | None
    message: ChatMessage
    min_visible_sequence: int


def member_identity(member: ChatMember, name: str | None) -> dict[str, str | None]:
    """A missing session is a tombstone with its original member ID, never a synthetic collaborator."""
    return {
        "id": format_entity_id(member.member_id, entity_kind="member"),
        "name": name,
    }


def current_member_name(uow: UnitOfWork, member: ChatMember) -> str:
    session = uow.sessions.get_by_id(member.session_id)
    if session is None:
        raise NotFoundError("Member identity no longer exists.")
    return session.name


class EntityQualifier:
    """Authoritative {name, id} resolution and membership validation."""

    def __init__(self, policy: ServerSecurityPolicy) -> None:
        self._policy = policy

    @staticmethod
    def qualify_agent(
        uow: UnitOfWork,
        agent_ref: NamedEntityRef,
        *,
        require_active: bool = True,
    ) -> RegisteredAgent:
        agent_id = parse_entity_id(agent_ref.id, entity_kind="agent")
        agent = uow.agents.get_by_id(agent_id)
        if agent is None:
            raise NotFoundError("The requested environment was not found.")
        if agent_ref.name.strip() != agent.name.strip():
            raise NameIdMismatchError(
                f"Environment name does not match the supplied ID (current name: '{agent.name}')."
            )
        if require_active and agent.status is not AgentStatus.ACTIVE:
            raise PermissionDeniedError(f"Environment '{agent.name}' is disabled.")
        return agent

    @staticmethod
    def qualify_session(
        uow: UnitOfWork,
        session_ref: NamedEntityRef,
        *,
        caller: CallerContext | ControlActor | None = None,
        require_active: bool = True,
        require_discoverable_for_caller: bool = False,
    ) -> tuple[AgentSession, RegisteredAgent]:
        session_id = parse_entity_id(session_ref.id, entity_kind="session")
        session = uow.sessions.get_by_id(session_id)
        if session is None:
            raise NotFoundError("The requested collaborator was not found.")
        # Enforce visibility BEFORE revealing authoritative name or closed status.
        if require_discoverable_for_caller and not session.discoverable:
            is_self = (
                isinstance(caller, CallerContext)
                and caller.session.session_id == session.session_id
            )
            is_control = isinstance(caller, (LocalConsoleContext, OperatorContext))
            if not is_self and not is_control:
                if session_ref.name.strip() != session.name.strip():
                    raise NotFoundError("The requested collaborator was not found.")
                raise SessionNotDiscoverableError(
                    "This collaborator is not published for discovery."
                )
        if session_ref.name.strip() != session.name.strip():
            raise NameIdMismatchError(
                f"Collaborator name does not match the supplied ID (current name: '{session.name}')."
            )
        if require_active and session.status is not AgentSessionStatus.ACTIVE:
            raise PermissionDeniedError(f"Collaborator '{session.name}' is closed.")
        agent = uow.agents.get_by_id(session.agent_id)
        if agent is None:
            raise NotFoundError("The collaborator is unavailable.")
        if require_active and agent.status is not AgentStatus.ACTIVE:
            raise PermissionDeniedError("The collaborator is disabled.")
        return session, agent

    @staticmethod
    def qualify_chat(
        uow: UnitOfWork,
        chat_ref: NamedEntityRef,
        *,
        allow_closed: bool = False,
    ) -> Chat:
        chat_id = parse_entity_id(chat_ref.id, entity_kind="chat")
        chat = uow.chats.get_by_id(chat_id)
        if chat is None or chat.status is ChatStatus.DELETED:
            raise NotFoundError(f"Chat id '{chat_ref.id}' was not found.")
        if chat_ref.name.strip() != chat.title.strip():
            raise NameIdMismatchError(
                f"Chat name '{chat_ref.name}' does not match id '{chat_ref.id}' (authoritative name: '{chat.title}')."
            )
        if chat.status is ChatStatus.DELETING:
            raise PermissionDeniedError(f"Chat '{chat.title}' is being deleted.")
        if chat.status is ChatStatus.CLOSED and not allow_closed:
            raise PermissionDeniedError(f"Chat '{chat.title}' is closed.")
        return chat

    @staticmethod
    def qualify_target_member(
        uow: UnitOfWork,
        *,
        chat: Chat,
        member_ref: NamedEntityRef,
    ) -> ChatMember:
        member_id = parse_entity_id(member_ref.id, entity_kind="member")
        member = uow.members.get_by_id(chat_id=chat.chat_id, member_id=member_id)
        if member is None or member.status is not MemberStatus.ACTIVE:
            raise NotFoundError(
                f"Active member id '{member_ref.id}' was not found in chat '{chat.title}'."
            )
        name = current_member_name(uow, member)
        if member_ref.name.strip() != name.strip():
            raise NameIdMismatchError(
                f"Member name '{member_ref.name}' does not match id '{member_ref.id}' (authoritative name: '{name}')."
            )
        return member

    def qualify_chat_member_caller(
        self,
        uow: UnitOfWork,
        *,
        caller: CallerContext,
        chat_ref: NamedEntityRef,
        allow_closed: bool = False,
    ) -> QualifiedChatMember:
        chat_id = parse_entity_id(chat_ref.id, entity_kind="chat")

        chat = uow.chats.get_by_id(chat_id)
        if chat is None or chat.status is ChatStatus.DELETED:
            raise NotFoundError(f"Chat id '{chat_ref.id}' was not found.")

        # Prove caller membership BEFORE exposing authoritative chat title via NameIdMismatchError.
        member = uow.members.get_by_principal(
            chat_id=chat.chat_id,
            principal=caller.principal,
        )
        if member is None or member.status is not MemberStatus.ACTIVE:
            raise PermissionDeniedError("Caller is not an active member of this chat.")

        if chat_ref.name.strip() != chat.title.strip():
            raise NameIdMismatchError(
                f"Chat name '{chat_ref.name}' does not match id '{chat_ref.id}' (authoritative name: '{chat.title}')."
            )
        if chat.status is ChatStatus.DELETING:
            raise PermissionDeniedError(f"Chat '{chat.title}' is being deleted.")
        if chat.status is ChatStatus.CLOSED and not allow_closed:
            raise PermissionDeniedError(f"Chat '{chat.title}' is closed.")

        delivery_state = uow.delivery_states.get_for_epoch(
            member_id=member.member_id,
            joined_after_sequence=member.joined_after_sequence,
        )
        return QualifiedChatMember(
            chat=chat,
            member=member,
            delivery_state=delivery_state,
        )

    def qualify_message_access(
        self,
        uow: UnitOfWork,
        *,
        caller: CallerContext,
        message_id: str,
        visibility: HistoryVisibilityPolicy,
        chat_ref: NamedEntityRef | None = None,
        allow_closed: bool = True,
    ) -> QualifiedMessageAccess:
        """Anti-oracle global message resolution: all target failures return NotFoundError."""
        msg_int_id = parse_entity_id(message_id, entity_kind="message")
        expected_chat_id = (
            parse_entity_id(chat_ref.id, entity_kind="chat")
            if chat_ref is not None
            else None
        )

        msg = uow.messages.get_by_global_id(msg_int_id)
        if msg is None:
            raise NotFoundError("Message not found or not accessible.")
        if expected_chat_id is not None and msg.chat_id != expected_chat_id:
            raise NotFoundError("Message not found or not accessible.")

        chat = uow.chats.get_by_id(msg.chat_id)
        if chat is None or chat.status in {ChatStatus.DELETED, ChatStatus.DELETING}:
            raise NotFoundError("Message not found or not accessible.")
        if chat.status is ChatStatus.CLOSED and not allow_closed:
            raise NotFoundError("Message not found or not accessible.")

        member = uow.members.get_by_principal(
            chat_id=chat.chat_id,
            principal=caller.principal,
        )
        if member is None or member.status is not MemberStatus.ACTIVE:
            raise NotFoundError("Message not found or not accessible.")
        if chat_ref is not None and chat_ref.name.strip() != chat.title.strip():
            raise NotFoundError("Message not found or not accessible.")

        min_seq = visibility.min_visible_sequence(chat=chat, member=member)
        if msg.event_sequence < min_seq:
            raise NotFoundError("Message not found or not accessible.")

        delivery_state = uow.delivery_states.get_for_epoch(
            member_id=member.member_id,
            joined_after_sequence=member.joined_after_sequence,
        )
        return QualifiedMessageAccess(
            chat=chat,
            member=member,
            delivery_state=delivery_state,
            message=msg,
            min_visible_sequence=min_seq,
        )


class ChatEventAppender:
    """Decouples monotonic Chat.event_sequence allocation from governance audit ChatEvent persistence."""

    @staticmethod
    def advance_sequence(
        uow: UnitOfWork,
        *,
        chat: Chat,
        now_ms: int,
    ) -> tuple[Chat, int]:
        """Advance monotonic chat.event_sequence without writing a per-message chat_event row."""
        next_seq = chat.event_sequence + 1
        updated_chat = dataclasses.replace(
            chat,
            event_sequence=next_seq,
            version=chat.version + 1,
            updated_at_ms=now_ms,
        )
        uow.chats.update(updated_chat, expected_version=chat.version)
        return updated_chat, next_seq

    @staticmethod
    def append_audit(
        uow: UnitOfWork,
        *,
        chat: Chat,
        event_type: str,
        actor_key: str,
        actor_member_id: int | None,
        payload: dict[str, Any],
        now_ms: int,
    ) -> tuple[Chat, int]:
        """Advance monotonic chat.event_sequence AND record an immutable governance audit event."""
        updated_chat, next_seq = ChatEventAppender.advance_sequence(
            uow, chat=chat, now_ms=now_ms
        )
        uow.events.append(
            ChatEvent(
                chat_id=chat.chat_id,
                event_sequence=next_seq,
                event_type=event_type,
                actor_key=actor_key,
                actor_member_id=actor_member_id,
                payload=payload,
                payload_sha256=canonical_sha256(payload),
                created_at_ms=now_ms,
            )
        )
        return updated_chat, next_seq
