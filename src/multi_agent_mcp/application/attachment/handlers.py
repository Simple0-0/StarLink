"""Read-only message attachment handler with uniform anti-oracle message_id lookup."""

from __future__ import annotations

import base64
from typing import Any

from multi_agent_mcp.application.common.caller import CallerContext
from multi_agent_mcp.application.common.entity_qualifier import EntityQualifier
from multi_agent_mcp.domain.canonical import format_entity_id, parse_entity_id
from multi_agent_mcp.domain.errors import NotFoundError, ValidationError
from multi_agent_mcp.domain.model.common import NamedEntityRef
from multi_agent_mcp.domain.model.message import AttachmentStatus
from multi_agent_mcp.domain.policy.history_visibility_policy import (
    HistoryVisibilityPolicy,
)
from multi_agent_mcp.domain.policy.permission_guard import ChatPermissionGuard
from multi_agent_mcp.domain.ports.repositories import TransactionManager
from multi_agent_mcp.domain.ports.storage import BlobStorePort


class ReadAttachmentHandler:
    """`message_read(action='attachment')`: anti-oracle message_id-driven attachment reading."""

    def __init__(
        self,
        *,
        tx: TransactionManager,
        qualifier: EntityQualifier,
        guard: ChatPermissionGuard,
        visibility: HistoryVisibilityPolicy,
        blobs: BlobStorePort,
    ) -> None:
        self._tx = tx
        self._qualifier = qualifier
        self._guard = guard
        self._visibility = visibility
        self._blobs = blobs

    def handle(
        self,
        *,
        caller: CallerContext,
        message_id: str,
        attachment_id: str,
        chat_ref: NamedEntityRef | None = None,
        mode: str = "auto",
    ) -> dict[str, Any]:
        caller.require_tool("message_read:attachment")
        if mode not in {"auto", "text", "base64", "metadata_only"}:
            raise ValidationError(
                "mode must be one of 'auto', 'text', 'base64', or 'metadata_only'."
            )
        att_int_id = parse_entity_id(attachment_id, entity_kind="attachment")

        with self._tx.read() as uow:
            access = self._qualifier.qualify_message_access(
                uow,
                caller=caller,
                message_id=message_id,
                visibility=self._visibility,
                chat_ref=chat_ref,
                allow_closed=True,
            )
            self._guard.require_can_read_chat(chat=access.chat, actor=access.member)
            msg_int_id = access.message.message_id
            att = uow.attachments.get_by_id(att_int_id)
            if (
                att is None
                or att.chat_id != access.chat.chat_id
                or att.message_id != msg_int_id
                or att.status is not AttachmentStatus.PUBLISHED
            ):
                raise NotFoundError("Attachment not found or not accessible.")

        base_meta: dict[str, Any] = {
            "attachment_id": format_entity_id(
                att.attachment_id, entity_kind="attachment"
            ),
            "byte_size": att.byte_size,
            "chat": NamedEntityRef.of(
                access.chat.title, access.chat.chat_id, entity_kind="chat"
            ).to_dict(),
            "filename": att.filename,
            "message_id": format_entity_id(msg_int_id, entity_kind="message"),
            "mime_type": att.mime_type,
        }
        if mode == "metadata_only":
            return base_meta

        raw = self._blobs.read_verified(
            blob_locator=att.blob_locator,
            expected_sha256=att.content_sha256,
        )
        if mode == "base64":
            return {
                **base_meta,
                "content_base64": base64.b64encode(raw).decode("ascii"),
                "encoding": "base64",
            }
        if mode == "text":
            try:
                decoded = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValidationError(
                    "Attachment contains binary data and cannot be decoded as UTF-8 text; use mode='base64'."
                ) from exc
            return {**base_meta, "content_text": decoded, "encoding": "utf-8"}

        # mode == "auto"
        try:
            decoded = raw.decode("utf-8")
            return {**base_meta, "content_text": decoded, "encoding": "utf-8"}
        except UnicodeDecodeError:
            return {
                **base_meta,
                "content_base64": base64.b64encode(raw).decode("ascii"),
                "encoding": "base64",
            }
