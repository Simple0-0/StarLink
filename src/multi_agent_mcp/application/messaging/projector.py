"""Single authoritative visibility-aware message projection shared by MCP history, HTTP push, and Agent prompt renderers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from multi_agent_mcp.domain.canonical import (
    format_entity_id,
    format_iso_timestamp,
)
from multi_agent_mcp.domain.model.common import NamedEntityRef
from multi_agent_mcp.domain.model.message import ChatMessage, MessageReference
from multi_agent_mcp.domain.ports.repositories import UnitOfWork


@dataclass(frozen=True)
class VisibleReplyRef:
    message_id: str
    readable: bool
    sender: NamedEntityRef | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "message_id": self.message_id,
            "readable": self.readable,
        }
        if self.sender is not None:
            payload["sender"] = self.sender.to_dict()
        return payload


@dataclass(frozen=True)
class VisibleAttachmentRef:
    attachment_id: str
    filename: str
    mime_type: str
    byte_size: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "attachment_id": self.attachment_id,
            "byte_size": self.byte_size,
            "filename": self.filename,
            "mime_type": self.mime_type,
        }


@dataclass(frozen=True)
class VisibleMessageView:
    """Consumer-neutral projected message free of internal sequence/sha256/chat duplication."""

    message_id: str
    sender: NamedEntityRef
    sent_at_ms: int
    sent_at: str
    content: str
    reply_to: VisibleReplyRef | None = None
    attachments: tuple[VisibleAttachmentRef, ...] = ()
    resolved_mentions: tuple[NamedEntityRef, ...] = ()
    mention_all: bool = False

    def to_mcp_dict(self, *, include_resolved_mentions: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "content": self.content,
            "message_id": self.message_id,
            "sender": self.sender.to_dict(),
            "sent_at": self.sent_at,
        }
        if self.reply_to is not None:
            payload["reply_to"] = self.reply_to.to_dict()
        if self.attachments:
            payload["attachments"] = [a.to_dict() for a in self.attachments]
        if include_resolved_mentions:
            if self.resolved_mentions:
                payload["resolved_mentions"] = [
                    m.to_dict() for m in self.resolved_mentions
                ]
            if self.mention_all:
                payload["mention_all"] = True
        return payload


class VisibleMessageProjector:
    """Projects persisted ChatMessage rows into viewer-authorized VisibleMessageView instances."""

    @staticmethod
    def _project(
        refs: dict[int, ChatMessage | MessageReference],
        *,
        msg: ChatMessage,
        min_visible_sequence: int,
    ) -> VisibleMessageView:
        reply_ref: VisibleReplyRef | None = None
        if msg.reply_to_message_id is not None:
            target = refs.get(msg.reply_to_message_id)
            if target is None or target.event_sequence < min_visible_sequence:
                reply_ref = VisibleReplyRef(
                    message_id=format_entity_id(
                        msg.reply_to_message_id, entity_kind="message"
                    ),
                    readable=False,
                    sender=None,
                )
            else:
                reply_ref = VisibleReplyRef(
                    message_id=format_entity_id(
                        target.message_id, entity_kind="message"
                    ),
                    readable=True,
                    sender=NamedEntityRef.of(
                        target.sender_name,
                        target.sender_member_id,
                        entity_kind="member",
                    ),
                )

        att_refs = tuple(
            VisibleAttachmentRef(
                attachment_id=format_entity_id(
                    a.attachment_id, entity_kind="attachment"
                ),
                filename=a.filename,
                mime_type=a.mime_type,
                byte_size=a.byte_size,
            )
            for a in msg.attachments
        )

        return VisibleMessageView(
            message_id=format_entity_id(msg.message_id, entity_kind="message"),
            sender=NamedEntityRef.of(
                msg.sender_name, msg.sender_member_id, entity_kind="member"
            ),
            sent_at_ms=msg.sent_at_ms,
            sent_at=format_iso_timestamp(msg.sent_at_ms),
            content=msg.content_text,
            reply_to=reply_ref,
            attachments=att_refs,
            resolved_mentions=msg.mentions,
            mention_all=msg.mention_all,
        )

    @classmethod
    def project_many(
        cls,
        uow: UnitOfWork,
        *,
        messages: tuple[ChatMessage, ...],
        min_visible_sequence: int,
    ) -> tuple[VisibleMessageView, ...]:
        if not messages:
            return ()
        chat_id = messages[0].chat_id
        if any(m.chat_id != chat_id for m in messages):
            raise ValueError("Message page spans multiple chats.")
        refs: dict[int, ChatMessage | MessageReference] = {
            m.message_id: m for m in messages
        }
        missing = tuple(
            dict.fromkeys(
                m.reply_to_message_id
                for m in messages
                if m.reply_to_message_id is not None
                and m.reply_to_message_id not in refs
            )
        )
        if missing:
            refs.update(uow.messages.references(chat_id=chat_id, message_ids=missing))
        return tuple(
            cls._project(refs, msg=m, min_visible_sequence=min_visible_sequence)
            for m in messages
        )

    @classmethod
    def project_one(
        cls, uow: UnitOfWork, *, msg: ChatMessage, min_visible_sequence: int
    ) -> VisibleMessageView:
        return cls.project_many(
            uow, messages=(msg,), min_visible_sequence=min_visible_sequence
        )[0]
