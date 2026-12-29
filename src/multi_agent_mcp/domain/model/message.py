"""Messages, ordered message-owned attachments, audit events, and command ledger entries."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any

from multi_agent_mcp.domain.canonical import (
    format_entity_id,
    parse_entity_id,
    require_identity,
    require_message_text,
    require_mime_type,
    require_non_empty_text,
    require_non_negative_int,
    require_positive_int,
    require_sha256,
    require_single_line_name,
)
from multi_agent_mcp.domain.errors import ValidationError
from multi_agent_mcp.domain.model.common import (
    DeliveryTiming,
    NamedEntityRef,
    Principal,
)


class AttachmentStatus(str, Enum):
    PUBLISHED = "published"
    DELETED = "deleted"


@dataclass(frozen=True, slots=True)
class MessageReference:
    """Visible-reference lookup needs only immutable author and position fields."""

    message_id: int
    event_sequence: int
    sender_member_id: int
    sender_name: str


@dataclass(frozen=True)
class ChatAttachment:
    """Message-owned ordered attachment (`UNIQUE(message_id, ordinal)`)."""

    attachment_id: int
    chat_id: int
    message_id: int
    ordinal: int
    uploader_member_id: int
    uploader_joined_after_sequence: int
    uploader_session_id: int | None
    filename: str
    mime_type: str
    byte_size: int
    content_sha256: str
    blob_locator: str
    status: AttachmentStatus
    version: int
    created_at_ms: int
    updated_at_ms: int

    def __post_init__(self) -> None:
        require_positive_int(self.attachment_id, field_name="attachment_id")
        require_positive_int(self.chat_id, field_name="chat_id")
        require_positive_int(self.message_id, field_name="message_id")
        require_non_negative_int(self.ordinal, field_name="ordinal")
        require_positive_int(self.uploader_member_id, field_name="uploader_member_id")
        require_positive_int(
            self.uploader_joined_after_sequence,
            field_name="uploader_joined_after_sequence",
        )
        if self.uploader_session_id is not None:
            require_positive_int(
                self.uploader_session_id, field_name="uploader_session_id"
            )
        require_single_line_name(self.filename, field_name="filename", max_length=255)
        require_mime_type(self.mime_type, field_name="mime_type", max_length=128)
        require_non_negative_int(self.byte_size, field_name="byte_size")
        require_sha256(self.content_sha256, field_name="content_sha256")
        require_non_empty_text(
            self.blob_locator, field_name="blob_locator", max_length=512
        )
        if not isinstance(self.status, AttachmentStatus):
            raise ValidationError("attachment.status must be an AttachmentStatus.")
        require_non_negative_int(self.version, field_name="version")
        require_positive_int(self.created_at_ms, field_name="created_at_ms")
        require_positive_int(self.updated_at_ms, field_name="updated_at_ms")

    def to_ref(self) -> MessageAttachmentRef:
        return MessageAttachmentRef(
            attachment_id=self.attachment_id,
            ordinal=self.ordinal,
            filename=self.filename,
            mime_type=self.mime_type,
            byte_size=self.byte_size,
            content_sha256=self.content_sha256,
        )


@dataclass(frozen=True)
class MessageAttachmentRef:
    attachment_id: int
    filename: str
    mime_type: str
    byte_size: int
    content_sha256: str
    ordinal: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "attachment_id": format_entity_id(
                self.attachment_id, entity_kind="attachment"
            ),
            "byte_size": self.byte_size,
            "content_sha256": self.content_sha256,
            "filename": self.filename,
            "mime_type": self.mime_type,
        }

    @classmethod
    def from_dict(
        cls, raw: dict[str, Any], *, ordinal: int = 0
    ) -> MessageAttachmentRef:
        return cls(
            attachment_id=parse_entity_id(
                raw["attachment_id"], entity_kind="attachment"
            ),
            ordinal=ordinal,
            filename=str(raw["filename"]),
            mime_type=str(raw["mime_type"]),
            byte_size=int(raw["byte_size"]),
            content_sha256=str(raw["content_sha256"]),
        )


@dataclass(frozen=True)
class ChatMessage:
    message_id: int
    chat_id: int
    event_sequence: int
    sender_member_id: int
    sender_session_id: int | None
    sender_name: str
    content_text: str
    attachments: tuple[MessageAttachmentRef, ...]
    mentions: tuple[NamedEntityRef, ...]
    mention_all: bool
    reply_to_message_id: int | None
    sent_at_ms: int
    delivery_timing: DeliveryTiming = DeliveryTiming.NEXT

    def __post_init__(self) -> None:
        require_positive_int(self.message_id, field_name="message_id")
        require_positive_int(self.chat_id, field_name="chat_id")
        require_positive_int(self.event_sequence, field_name="event_sequence")
        require_positive_int(self.sender_member_id, field_name="sender_member_id")
        if self.sender_session_id is not None:
            require_positive_int(self.sender_session_id, field_name="sender_session_id")
        require_single_line_name(
            self.sender_name, field_name="sender_name", max_length=128
        )
        if self.content_text == "" and len(self.attachments) > 0:
            pass
        else:
            require_message_text(
                self.content_text, field_name="content_text", max_length=65536
            )
        if type(self.mention_all) is not bool:
            raise ValidationError("mention_all must be a bool.")
        if self.reply_to_message_id is not None:
            require_positive_int(
                self.reply_to_message_id, field_name="reply_to_message_id"
            )
        if not isinstance(self.delivery_timing, DeliveryTiming):
            raise ValidationError("message.delivery_timing must be a DeliveryTiming.")
        require_positive_int(self.sent_at_ms, field_name="sent_at_ms")

    @property
    def sender_principal(self) -> Principal | None:
        if self.sender_session_id is None:
            return None
        return Principal.agent_session(self.sender_session_id)

    @property
    def mention_member_ids(self) -> frozenset[int]:
        return frozenset(
            parse_entity_id(m.id, entity_kind="member") for m in self.mentions
        )


@dataclass(frozen=True)
class ChatEvent:
    """Audit event for chat governance and lifecycle changes (not per-message summaries)."""

    chat_id: int
    event_sequence: int
    event_type: str
    actor_key: str
    actor_member_id: int | None
    payload: dict[str, Any]
    payload_sha256: str
    created_at_ms: int

    def __post_init__(self) -> None:
        require_positive_int(self.chat_id, field_name="chat_id")
        require_positive_int(self.event_sequence, field_name="event_sequence")
        require_identity(self.event_type, field_name="event_type", max_length=64)
        require_identity(self.actor_key, field_name="actor_key", max_length=128)
        if self.actor_member_id is not None:
            require_positive_int(self.actor_member_id, field_name="actor_member_id")
        require_sha256(self.payload_sha256, field_name="payload_sha256")
        require_positive_int(self.created_at_ms, field_name="created_at_ms")


@dataclass(frozen=True)
class BlobCleanupEntry:
    cleanup_id: int
    blob_locator: str
    reason: str
    attempts: int
    created_at_ms: int
    last_error: str | None


@dataclass(frozen=True)
class CommandLedgerEntry:
    command_identity_sha256: str
    actor_principal_key: str
    command_name: str
    operation_id: str
    request_fingerprint: str
    status: str
    receipt: dict[str, Any]
    created_at_ms: int

    def __post_init__(self) -> None:
        require_sha256(
            self.command_identity_sha256, field_name="command_identity_sha256"
        )
        require_identity(self.actor_principal_key, field_name="actor_principal_key")
        require_identity(self.command_name, field_name="command_name")
        require_identity(self.operation_id, field_name="operation_id")
        require_sha256(self.request_fingerprint, field_name="request_fingerprint")
        if self.status not in {"committed", "rejected"}:
            raise ValidationError(
                "command ledger status must be committed or rejected."
            )
        require_positive_int(self.created_at_ms, field_name="created_at_ms")
