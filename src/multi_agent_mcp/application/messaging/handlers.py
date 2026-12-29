"""Messaging handlers: bounded history with automatic contiguous unread cursor advancement, and atomic inline-attachment message_send."""

from __future__ import annotations

import base64
import dataclasses
import mimetypes
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from typing import Any

from multi_agent_mcp.application.common.caller import (
    CallerContext,
    revalidate_live_ticket_and_lease,
)
from multi_agent_mcp.application.common.entity_qualifier import (
    ChatEventAppender,
    EntityQualifier,
)
from multi_agent_mcp.application.common.idempotency import IdempotencyExecutor
from multi_agent_mcp.application.common.introduction import (
    AgentIntroduction,
    present_to_reader,
)
from multi_agent_mcp.application.common.security_policy import ServerSecurityPolicy
from multi_agent_mcp.application.messaging.incoming import IncomingRead, MessageWaiters
from multi_agent_mcp.application.messaging.projector import VisibleMessageProjector
from multi_agent_mcp.domain.canonical import (
    format_entity_id,
    format_iso_timestamp,
    now_ms,
    parse_entity_id,
    require_message_text,
    require_mime_type,
    require_single_line_name,
    sha256_bytes,
)
from multi_agent_mcp.domain.errors import ConflictError, NotFoundError, ValidationError
from multi_agent_mcp.domain.mention_parser import parse_inline_mentions
from multi_agent_mcp.domain.model.agent import (
    AgentWakeupMode,
)
from multi_agent_mcp.domain.model.chat import (
    Chat,
    ChatKind,
    ChatMember,
    ChatStatus,
    MemberStatus,
)
from multi_agent_mcp.domain.model.common import (
    DeliveryTiming,
    IdGeneratorPort,
    NamedEntityRef,
)
from multi_agent_mcp.domain.model.delivery import (
    ChatWakeupState,
    DeliveryKind,
    DeliveryStatus,
    DeliveryTask,
    DispatchPhase,
)
from multi_agent_mcp.domain.model.message import (
    AttachmentStatus,
    ChatAttachment,
    ChatMessage,
    MessageAttachmentRef,
)
from multi_agent_mcp.domain.policy.history_visibility_policy import (
    HistoryVisibilityPolicy,
)
from multi_agent_mcp.domain.policy.notification_policy import (
    NotificationRoutingPolicy,
)
from multi_agent_mcp.domain.policy.permission_guard import ChatPermissionGuard
from multi_agent_mcp.domain.ports.repositories import TransactionManager, UnitOfWork
from multi_agent_mcp.domain.ports.storage import BlobStorePort


@dataclass(frozen=True)
class InlineAttachmentInput:
    """Single inline attachment uploaded atomically with `message_send`."""

    filename: str
    mime_type: str | None = None
    content_text: str | None = None
    content_base64: str | None = None


@dataclass(frozen=True)
class _PreparedInlineAttachment:
    filename: str
    mime_type: str
    raw_bytes: bytes
    content_sha256: str


class ReadHistoryHandler:
    """`message_read(action='history' | 'message')`: paginated history & point lookup.

    Automatically advances caller's `read_through_sequence` ONLY during contiguous
    sequential unread consumption (`unread_only=True` with no keyword/sender/before filters
    and no forward gap skip). Filtered searches, historical scroll-back, and single-message
    point lookups NEVER mutate read progress.
    """

    def __init__(
        self,
        *,
        tx: TransactionManager,
        qualifier: EntityQualifier,
        guard: ChatPermissionGuard,
        visibility: HistoryVisibilityPolicy,
        on_read: Callable[[ChatKind, int], None],
    ) -> None:
        self.waiters = MessageWaiters()
        self._on_read = on_read
        self._tx = tx
        self._qualifier = qualifier
        self._guard = guard
        self._visibility = visibility

    async def history(
        self,
        *,
        caller: CallerContext,
        chat_ref: NamedEntityRef,
        limit: int = 20,
        unread_only: bool = False,
        before_message_id: str | None = None,
        after_message_id: str | None = None,
        through_message_id: str | None = None,
        sender_name: str | None = None,
        keyword: str | None = None,
        wait: bool = False,
        timeout_ms: int | None = None,
        disconnected: Callable[[], Awaitable[bool]] | None = None,
    ) -> dict[str, Any]:
        if type(wait) is not bool:
            raise ValidationError("wait must be a boolean.")
        if timeout_ms is not None and (
            not wait or type(timeout_ms) is not int or timeout_ms <= 0
        ):
            raise ValidationError(
                "timeout_ms requires wait=true and a positive, exact JSON integer."
            )
        if wait and (
            unread_only
            or before_message_id is not None
            or through_message_id is not None
        ):
            raise ValidationError(
                "Waiting cannot consume unread or use before/through bounds."
            )
        query = partial(
            self._read,
            caller=caller,
            chat_ref=chat_ref,
            limit=limit,
            unread_only=unread_only,
            before_message_id=before_message_id,
            after_message_id=after_message_id,
            through_message_id=through_message_id,
            sender_name=sender_name,
            keyword=keyword,
        )
        if not wait:
            result = await self._tx.run(query)
            assert result is not None
            return result
        return await self.waiters.receive(
            ticket_id=caller.ticket.ticket_id,
            timeout_ms=timeout_ms,
            query=lambda incoming: self._tx.run(partial(query, incoming=incoming)),
            disconnected=disconnected,
        )

    def handle(
        self,
        *,
        caller: CallerContext,
        chat_ref: NamedEntityRef | None = None,
        limit: int = 20,
        unread_only: bool = False,
        before_message_id: str | None = None,
        after_message_id: str | None = None,
        through_message_id: str | None = None,
        sender_name: str | None = None,
        keyword: str | None = None,
        message_id: str | None = None,
    ) -> dict[str, Any]:
        result = self._read(
            caller=caller,
            chat_ref=chat_ref,
            limit=limit,
            unread_only=unread_only,
            before_message_id=before_message_id,
            after_message_id=after_message_id,
            through_message_id=through_message_id,
            sender_name=sender_name,
            keyword=keyword,
            message_id=message_id,
        )
        assert result is not None
        return result

    def _read(
        self,
        *,
        caller: CallerContext,
        chat_ref: NamedEntityRef | None = None,
        limit: int = 20,
        unread_only: bool = False,
        before_message_id: str | None = None,
        after_message_id: str | None = None,
        through_message_id: str | None = None,
        sender_name: str | None = None,
        keyword: str | None = None,
        message_id: str | None = None,
        incoming: IncomingRead | None = None,
    ) -> dict[str, Any] | None:
        pull = caller.agent.wakeup_mode is AgentWakeupMode.PULL_ONLY
        if message_id is not None:
            caller.require_tool("message_read:message")
            if (
                unread_only
                or before_message_id is not None
                or after_message_id is not None
                or through_message_id is not None
                or sender_name is not None
                or keyword is not None
            ):
                raise ValidationError(
                    "`message_id` point lookup cannot be combined with list pagination or filter parameters."
                )
            for committing, transaction in (
                (False, self._tx.read),
                (True, self._tx.write),
            ):
                with transaction() as uow:
                    _, reader, environment = revalidate_live_ticket_and_lease(
                        uow,
                        ticket_id=caller.ticket.ticket_id,
                        required_tool="message_read:message",
                        current_ms=now_ms(),
                    )
                    access = self._qualifier.qualify_message_access(
                        uow,
                        caller=caller,
                        message_id=message_id,
                        visibility=self._visibility,
                        chat_ref=chat_ref,
                        allow_closed=True,
                    )
                    self._guard.require_can_read_chat(
                        chat=access.chat, actor=access.member
                    )
                    context = {}
                    if (
                        pull
                        and access.message.sender_member_id != access.member.member_id
                        and AgentIntroduction.pending(reader, environment)
                    ):
                        if not committing:
                            continue
                        context = present_to_reader(uow, reader, environment)
                    view = VisibleMessageProjector.project_one(
                        uow,
                        msg=access.message,
                        min_visible_sequence=access.min_visible_sequence,
                    )
                    return {
                        "chat": NamedEntityRef.of(
                            access.chat.title, access.chat.chat_id, entity_kind="chat"
                        ).to_dict(),
                        **context,
                        "messages": [view.to_mcp_dict(include_resolved_mentions=True)],
                    }

        caller.require_tool("message_read:history")
        if type(limit) is not int or not (1 <= limit <= 100):
            raise ValidationError("limit must be an integer between 1 and 100.")
        if type(unread_only) is not bool:
            raise ValidationError("unread_only must be a boolean.")
        if chat_ref is None:
            raise ValidationError(
                "`chat` is required unless performing a single-message lookup with `message_id`."
            )

        may_auto_advance = (
            unread_only
            and before_message_id is None
            and sender_name is None
            and keyword is None
        )
        for _ in range(4):
            with self._tx.read() as uow:
                ticket, reader, environment = revalidate_live_ticket_and_lease(
                    uow,
                    ticket_id=caller.ticket.ticket_id,
                    required_tool="message_read:history",
                    current_ms=now_ms(),
                )
                q = self._qualifier.qualify_chat_member_caller(
                    uow, caller=caller, chat_ref=chat_ref, allow_closed=True
                )
                self._guard.require_can_read_chat(chat=q.chat, actor=q.member)
                min_seq = self._visibility.min_visible_sequence(
                    chat=q.chat, member=q.member
                )

                # An older wait must fail on rejoin even if its anchor has
                # become invisible under the new membership.
                recipient = q.member if incoming is not None else None
                if incoming is not None:
                    incoming.bind(q.member.participation_epoch)
                    incoming.closed = q.chat.status is ChatStatus.CLOSED
                    incoming.expires_at_ms = ticket.expires_at_ms
                anchors = tuple(
                    parse_entity_id(raw, entity_kind="message")
                    if raw is not None
                    else None
                    for raw in (before_message_id, after_message_id, through_message_id)
                )
                refs = uow.messages.references(
                    chat_id=q.chat.chat_id,
                    message_ids=tuple(
                        dict.fromkeys(i for i in anchors if i is not None)
                    ),
                )
                if any(
                    i is not None
                    and (i not in refs or refs[i].event_sequence < min_seq)
                    for i in anchors
                ):
                    raise NotFoundError("Message not found or not accessible.")
                before_seq, after_seq, through_seq = (
                    refs[i].event_sequence if i is not None else None for i in anchors
                )

                if incoming is not None:
                    if (
                        not incoming.final
                        and not incoming.closed
                        and not uow.messages.has_incoming(
                            member=q.member,
                            min_sequence=min_seq,
                            after_sequence=after_seq,
                            sender_name=sender_name,
                            keyword=keyword,
                        )
                    ):
                        return None

                unread = (
                    uow.messages.unread_selection(q.member) if unread_only else None
                )
                scope_min_seq = (
                    max(min_seq, q.member.read_through_sequence + 1)
                    if unread_only
                    else min_seq
                )
                effective_after = after_seq
                if unread_only:
                    read_floor = q.member.read_through_sequence
                    effective_after = (
                        max(effective_after, read_floor)
                        if effective_after is not None
                        else read_floor
                    )

                inverted = (
                    before_seq is not None
                    and effective_after is not None
                    and effective_after >= before_seq
                ) or (
                    through_seq is not None
                    and effective_after is not None
                    and effective_after >= through_seq
                )

                if inverted:
                    msgs: tuple[ChatMessage, ...] = ()
                    has_older = False
                    has_newer = False
                else:
                    msgs, has_older, has_newer = uow.messages.query_window(
                        chat_id=q.chat.chat_id,
                        min_sequence=scope_min_seq,
                        unread=unread,
                        incoming_for=recipient,
                        max_sequence=through_seq,
                        before_sequence=before_seq,
                        after_sequence=effective_after,
                        sender_name=sender_name,
                        keyword=keyword,
                        limit=limit,
                    )

                views = VisibleMessageProjector.project_many(
                    uow, messages=msgs, min_visible_sequence=min_seq
                )

                consume = (
                    may_auto_advance
                    and bool(msgs)
                    and (
                        after_seq is None or after_seq <= q.member.read_through_sequence
                    )
                )
                introduce = (
                    pull
                    and any(m.sender_member_id != q.member.member_id for m in msgs)
                    and AgentIntroduction.pending(reader, environment) is not None
                )
                if consume:
                    target = uow.messages.read_prefix(
                        q.member, after=msgs[-1].event_sequence
                    )

                result: dict[str, Any] = {
                    "chat": NamedEntityRef.of(
                        q.chat.title, q.chat.chat_id, entity_kind="chat"
                    ).to_dict(),
                    "messages": [v.to_mcp_dict() for v in views],
                }
                if msgs and has_newer:
                    result["next_after_message_id"] = format_entity_id(
                        msgs[-1].message_id, entity_kind="message"
                    )
                if incoming is None:
                    if msgs and has_older:
                        result["next_before_message_id"] = format_entity_id(
                            msgs[0].message_id, entity_kind="message"
                        )
                    # Cursors navigate the visible selection. Only through fixes its upper bound.
                    count = partial(
                        uow.messages.count_matching,
                        chat_id=q.chat.chat_id,
                        min_sequence=scope_min_seq,
                        unread=unread,
                        max_sequence=through_seq,
                        sender_name=sender_name,
                        keyword=keyword,
                    )
                    total = count()
                    result["total_matching"] = total
                    if not unread_only and msgs and total > limit:
                        # Pack pages from the newest end. An arbitrary cursor window
                        # can straddle two pages and then has no single page number.
                        newer = (
                            count(after_sequence=msgs[-1].event_sequence)
                            if has_newer
                            else 0
                        )
                        if newer % limit == 0 and len(msgs) == min(
                            limit, total - newer
                        ):
                            pages = (total + limit - 1) // limit
                            result["page"] = f"{pages - newer // limit}/{pages}"

            if not (consume or introduce):
                return result
            # Commit only a new introduction or a contiguous, unfiltered unread page.
            # A concurrent delivery updates the epoch version even when D cannot move.
            with self._tx.write() as uow:
                _, live, env = revalidate_live_ticket_and_lease(
                    uow,
                    ticket_id=caller.ticket.ticket_id,
                    required_tool="message_read:history",
                    current_ms=now_ms(),
                )
                current = self._qualifier.qualify_chat_member_caller(
                    uow, caller=caller, chat_ref=chat_ref, allow_closed=True
                )
                self._guard.require_can_read_chat(
                    chat=current.chat, actor=current.member
                )
                if incoming is not None:
                    incoming.bind(current.member.participation_epoch)
                if (
                    current.member != q.member
                    or current.delivery_state != q.delivery_state
                    or current.chat.status != q.chat.status
                    or current.chat.history_visibility != q.chat.history_visibility
                ):
                    continue
                if consume:
                    if target > current.chat.event_sequence:
                        raise ConflictError("Invalid unread prefix.")
                    uow.members.update(
                        dataclasses.replace(
                            current.member,
                            read_through_sequence=target,
                            version=current.member.version + 1,
                        ),
                        expected_version=current.member.version,
                    )
                if introduce:
                    result.update(present_to_reader(uow, live, env))
            if consume:
                self._on_read(q.chat.chat_kind, q.chat.chat_id)
            return result
        raise ConflictError("Read position changed concurrently. Retry the same read.")


class SendMessageHandler:
    """`message_send`: append-only publish with atomic inline attachments, inline @mentions, and Outbox enqueue."""

    def __init__(
        self,
        *,
        tx: TransactionManager,
        ids: IdGeneratorPort,
        on_committed: Callable[[Chat], None],
        idempotency: IdempotencyExecutor,
        qualifier: EntityQualifier,
        guard: ChatPermissionGuard,
        visibility: HistoryVisibilityPolicy,
        notification_policy: NotificationRoutingPolicy,
        policy: ServerSecurityPolicy,
        blobs: BlobStorePort,
        on_outbox_enqueued: Callable[[], None] | None = None,
    ) -> None:
        self._tx = tx
        self._ids = ids
        self._on_committed = on_committed
        self._idempotency = idempotency
        self._qualifier = qualifier
        self._guard = guard
        self._visibility = visibility
        self._notification_policy = notification_policy
        self._policy = policy
        self._blobs = blobs
        self._on_outbox_enqueued = on_outbox_enqueued

    def bind_outbox_notifier(self, callback: Callable[[], None] | None) -> None:
        self._on_outbox_enqueued = callback

    def _prepare_inline_attachments(
        self,
        attachments: list[InlineAttachmentInput] | None,
    ) -> list[_PreparedInlineAttachment]:
        if not attachments:
            return []
        if len(attachments) > self._policy.max_attachments_per_message:
            raise ValidationError(
                f"At most {self._policy.max_attachments_per_message} attachments may be sent per message."
            )
        prepared: list[_PreparedInlineAttachment] = []
        total_bytes = 0
        for item in attachments:
            if (item.content_text is None) == (item.content_base64 is None):
                raise ValidationError(
                    "Each attachment must specify exactly one of `content_text` or `content_base64`."
                )
            clean_name = require_single_line_name(
                item.filename, field_name="attachments.filename", max_length=255
            )
            if "/" in clean_name or "\\" in clean_name or ".." in clean_name:
                raise ValidationError(
                    "Attachment filename must be a basename without path separators."
                )
            if item.content_text is not None:
                raw_bytes = item.content_text.encode("utf-8")
                default_mime = mimetypes.guess_type(clean_name)[0] or "text/plain"
            else:
                assert item.content_base64 is not None
                try:
                    raw_bytes = base64.b64decode(item.content_base64, validate=True)
                except Exception as exc:
                    raise ValidationError(
                        "Attachment content_base64 is not valid base64."
                    ) from exc
                default_mime = (
                    mimetypes.guess_type(clean_name)[0] or "application/octet-stream"
                )
            resolved_mime = require_mime_type(
                item.mime_type if item.mime_type is not None else default_mime,
                field_name="attachments.mime_type",
                max_length=128,
            )
            self._policy.validate_attachment_size(len(raw_bytes))
            total_bytes += len(raw_bytes)
            if total_bytes > self._policy.max_total_attachment_bytes_per_message:
                raise ValidationError(
                    f"Total attachment size exceeds limit ({self._policy.max_total_attachment_bytes_per_message} bytes)."
                )
            prepared.append(
                _PreparedInlineAttachment(
                    filename=clean_name,
                    mime_type=resolved_mime,
                    raw_bytes=raw_bytes,
                    content_sha256=sha256_bytes(raw_bytes),
                )
            )
        return prepared

    def _cleanup_unused_blobs(self, candidates: dict[int, str], *, reason: str) -> None:
        if not candidates:
            return
        # A COMMIT can succeed before an acknowledgement is lost. Never remove a
        # published attachment. If this read fails, leave the files for inspection.
        with self._tx.read() as uow:
            unbound = [
                locator
                for aid, locator in candidates.items()
                if uow.attachments.get_by_id(aid) is None
            ]
        for locator in unbound:
            try:
                self._blobs.delete(locator)
            except Exception:
                with self._tx.write() as uow:
                    uow.attachments.enqueue_blob_cleanup(
                        cleanup_id=self._ids.next_id(),
                        blob_locator=locator,
                        reason=reason,
                        now_ms=now_ms(),
                    )

    def handle(
        self,
        *,
        caller: CallerContext,
        operation_id: str,
        chat_ref: NamedEntityRef,
        text: str | None = None,
        reply_to_message_id: str | None = None,
        attachments: list[InlineAttachmentInput] | None = None,
        delivery_timing: str = "next",
    ) -> dict[str, Any]:
        caller.require_tool("message_send")
        prepared_atts = self._prepare_inline_attachments(attachments)
        if text is None or text == "":
            if not prepared_atts:
                raise ValidationError(
                    "Provide non-empty `text` or at least one attachment in `attachments`."
                )
            raw_text = ""
        else:
            raw_text = require_message_text(text, field_name="text", max_length=65536)

        parse_entity_id(chat_ref.id, entity_kind="chat")
        try:
            timing_enum = DeliveryTiming(delivery_timing)
        except ValueError as exc:
            raise ValidationError("delivery_timing must be 'next' or 'later'.") from exc
        reply_int_id = (
            parse_entity_id(reply_to_message_id, entity_kind="message")
            if reply_to_message_id is not None
            else None
        )
        fp_payload = {
            "attachments": [
                {
                    "byte_size": p.raw_bytes.__len__(),
                    "content_sha256": p.content_sha256,
                    "filename": p.filename,
                    "mime_type": p.mime_type,
                }
                for p in prepared_atts
            ],
            "chat": chat_ref.to_dict(),
            "delivery_timing": timing_enum.value,
            "reply_to_message_id": (
                format_entity_id(reply_int_id, entity_kind="message")
                if reply_int_id
                else None
            ),
            "text": raw_text,
        }

        # Step 1: fast-path ledger check BEFORE touching blob storage
        command = self._idempotency.prepare(
            caller=caller,
            command_name="message_send",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
        )
        if isinstance(command, dict):
            return command

        # Step 2: write physically isolated per-attachment blobs before acquiring DB write lock
        created_blobs: dict[int, str] = {}
        written_blobs: list[tuple[int, _PreparedInlineAttachment, str]] = []
        try:
            for item in prepared_atts:
                new_att_id = self._ids.next_id()
                blob_write = self._blobs.write_for_attachment(
                    attachment_id=new_att_id, data=item.raw_bytes
                )
                if blob_write.created:
                    created_blobs[new_att_id] = blob_write.blob_locator
                written_blobs.append((new_att_id, item, blob_write.blob_locator))
        except Exception:
            self._cleanup_unused_blobs(created_blobs, reason="inline_blob_write_failed")
            raise

        enqueued_any = False

        changed: Chat | None = None

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            nonlocal changed
            nonlocal enqueued_any
            q = self._qualifier.qualify_chat_member_caller(
                uow, caller=caller, chat_ref=chat_ref
            )
            changed = q.chat
            self._guard.require_can_send_message(
                chat=q.chat, actor=q.member, mention_all=False
            )
            active_members = uow.members.list_by_chat(
                chat_id=q.chat.chat_id, active_only=True
            )
            names = uow.members.current_names(chat_id=q.chat.chat_id)
            parsed = parse_inline_mentions(raw_text, member_names=names)
            if parsed.mention_all:
                self._guard.require_can_send_message(
                    chat=q.chat, actor=q.member, mention_all=True
                )

            min_seq = self._visibility.min_visible_sequence(
                chat=q.chat, member=q.member
            )

            replied_sender_member_id: int | None = None
            if reply_int_id is not None:
                reply_msg = uow.messages.references(
                    chat_id=q.chat.chat_id, message_ids=(reply_int_id,)
                ).get(reply_int_id)
                if reply_msg is None or reply_msg.event_sequence < min_seq:
                    raise NotFoundError("Message not found or not accessible.")
                replied_sender_member_id = reply_msg.sender_member_id

            # Write ChatMessage FIRST (advancing chat.event_sequence without writing per-message chat_event),
            # then persist message-owned ordered ChatAttachment rows in the SAME transaction.
            message_id = self._ids.next_id()
            updated_chat, seq = ChatEventAppender.advance_sequence(
                uow,
                chat=q.chat,
                now_ms=t_now,
            )

            att_refs: list[MessageAttachmentRef] = []
            for ordinal, (att_id, item, _) in enumerate(written_blobs):
                att_refs.append(
                    MessageAttachmentRef(
                        attachment_id=att_id,
                        ordinal=ordinal,
                        filename=item.filename,
                        mime_type=item.mime_type,
                        byte_size=len(item.raw_bytes),
                        content_sha256=item.content_sha256,
                    )
                )

            msg = ChatMessage(
                message_id=message_id,
                chat_id=updated_chat.chat_id,
                event_sequence=seq,
                sender_member_id=q.member.member_id,
                sender_session_id=caller.session.session_id,
                sender_name=names[q.member.member_id],
                content_text=raw_text,
                attachments=tuple(att_refs),
                mentions=parsed.mentions,
                mention_all=parsed.mention_all,
                reply_to_message_id=reply_int_id,
                delivery_timing=timing_enum,
                sent_at_ms=t_now,
            )
            uow.messages.insert(msg)

            for ordinal, (att_id, item, locator) in enumerate(written_blobs):
                att = ChatAttachment(
                    attachment_id=att_id,
                    chat_id=q.chat.chat_id,
                    message_id=message_id,
                    ordinal=ordinal,
                    uploader_member_id=q.member.member_id,
                    uploader_joined_after_sequence=q.member.joined_after_sequence,
                    uploader_session_id=caller.session.session_id,
                    filename=item.filename,
                    mime_type=item.mime_type,
                    byte_size=len(item.raw_bytes),
                    content_sha256=item.content_sha256,
                    blob_locator=locator,
                    status=AttachmentStatus.PUBLISHED,
                    version=0,
                    created_at_ms=t_now,
                    updated_at_ms=t_now,
                )
                uow.attachments.insert(att)

            # Update persistent sliding-window wakeup guard state in the SAME atomic TX
            prev_ws = uow.wakeup_states.get(updated_chat.chat_id)
            defer_until_ms: int | None = None
            if not self._policy.wakeup_guard_enabled:
                next_ws = ChatWakeupState(
                    chat_id=updated_chat.chat_id,
                    window_started_at_ms=t_now,
                    window_agent_messages=0,
                    cooldown_until_ms=None,
                    circuit_breaker_tripped=False,
                    updated_at_ms=t_now,
                )
            else:
                window_ms = self._policy.wakeup_window_seconds * 1000
                cooldown_ms = self._policy.wakeup_cooldown_seconds * 1000
                in_active_cooldown = (
                    prev_ws is not None
                    and prev_ws.cooldown_until_ms is not None
                    and prev_ws.cooldown_until_ms > t_now
                )
                if in_active_cooldown:
                    assert prev_ws is not None
                    assert prev_ws.cooldown_until_ms is not None
                    defer_until_ms = prev_ws.cooldown_until_ms
                    next_ws = ChatWakeupState(
                        chat_id=updated_chat.chat_id,
                        window_started_at_ms=prev_ws.window_started_at_ms,
                        window_agent_messages=prev_ws.window_agent_messages + 1,
                        cooldown_until_ms=prev_ws.cooldown_until_ms,
                        circuit_breaker_tripped=True,
                        updated_at_ms=t_now,
                    )
                else:
                    window_expired = (
                        prev_ws is None
                        or prev_ws.cooldown_until_ms is not None
                        or prev_ws.window_started_at_ms <= 0
                        or (t_now - prev_ws.window_started_at_ms) >= window_ms
                    )
                    if window_expired:
                        win_start = t_now
                        win_cnt = 1
                    else:
                        assert prev_ws is not None
                        win_start = prev_ws.window_started_at_ms
                        win_cnt = prev_ws.window_agent_messages + 1
                    if win_cnt > self._policy.max_agent_wakeups_per_window:
                        cooldown_until = t_now + cooldown_ms
                        defer_until_ms = cooldown_until
                        next_ws = ChatWakeupState(
                            chat_id=updated_chat.chat_id,
                            window_started_at_ms=win_start,
                            window_agent_messages=win_cnt,
                            cooldown_until_ms=cooldown_until,
                            circuit_breaker_tripped=True,
                            updated_at_ms=t_now,
                        )
                    else:
                        next_ws = ChatWakeupState(
                            chat_id=updated_chat.chat_id,
                            window_started_at_ms=win_start,
                            window_agent_messages=win_cnt,
                            cooldown_until_ms=None,
                            circuit_breaker_tripped=False,
                            updated_at_ms=t_now,
                        )
            uow.wakeup_states.upsert(next_ws)

            # Evaluate NotificationRoutingPolicy & enqueue persistent Outbox DeliveryTasks
            active_states = uow.delivery_states.list_active_for_chat(
                chat_id=updated_chat.chat_id
            )
            members_by_id: dict[int, ChatMember] = {
                m.member_id: m for m in active_members
            }
            targets = []
            for st in active_states:
                if st.member_id == q.member.member_id:
                    continue
                target_member = members_by_id.get(st.member_id)
                if (
                    target_member is None
                    or target_member.status is not MemberStatus.ACTIVE
                    or target_member.joined_after_sequence != st.joined_after_sequence
                ):
                    continue
                if st.session_id is None:
                    continue
                if not self._notification_policy.should_notify(
                    delivery_state=st,
                    message=msg,
                    replied_sender_member_id=replied_sender_member_id,
                ):
                    continue
                if st.session_id != target_member.session_id:
                    raise ConflictError("Recipient binding changed.")
                targets.append((st, target_member))
            eligible = uow.sessions.pushable_session_ids(
                tuple(m.session_id for _, m in targets)
            )
            for st, target_member in targets:
                if target_member.session_id not in eligible:
                    continue
                coalesced, tail_through = (
                    uow.delivery_tasks.coalesce_pending_chat_message_task(
                        chat_id=updated_chat.chat_id,
                        member_id=target_member.member_id,
                        joined_after_sequence=target_member.joined_after_sequence,
                        through_sequence=seq,
                        delivery_timing=timing_enum,
                        now_ms=t_now,
                        defer_until_ms=defer_until_ms,
                    )
                )
                if not coalesced:
                    max_frozen = uow.delivery_tasks.max_frozen_end_sequence(
                        chat_id=updated_chat.chat_id,
                        member_id=target_member.member_id,
                        joined_after_sequence=target_member.joined_after_sequence,
                    )
                    floor_seq = max(
                        target_member.read_through_sequence,
                        st.delivered_through_sequence,
                        max_frozen,
                        tail_through or 0,
                    )
                    from_seq = min(seq, floor_seq + 1)
                    uow.delivery_tasks.insert(
                        DeliveryTask(
                            delivery_id=f"dlv_{uuid.uuid4().hex[:24]}",
                            delivery_kind=DeliveryKind.CHAT_MESSAGES,
                            delivery_timing=timing_enum,
                            chat_id=updated_chat.chat_id,
                            target_session_id=target_member.session_id,
                            target_member_id=target_member.member_id,
                            joined_after_sequence=target_member.joined_after_sequence,
                            target_invitation_id=None,
                            approval_request_id=None,
                            from_sequence=from_seq,
                            through_sequence=seq,
                            status=DeliveryStatus.PENDING,
                            claimed_by_worker_id=None,
                            claimed_by_runtime_id=None,
                            input_uuid=None,
                            lease_expires_at_ms=None,
                            dispatch_phase=DispatchPhase.NOT_STARTED,
                            dispatch_started_at_ms=None,
                            attempts=0,
                            max_attempts=self._policy.delivery_max_attempts,
                            available_at_ms=defer_until_ms,
                            delivery_guarantee=None,
                            ack_payload=None,
                            last_error=None,
                            version=0,
                            created_at_ms=t_now,
                            updated_at_ms=t_now,
                        )
                    )
                enqueued_any = True

            receipt: dict[str, Any] = {
                "chat": NamedEntityRef.of(
                    updated_chat.title, updated_chat.chat_id, entity_kind="chat"
                ).to_dict(),
                "message_id": format_entity_id(message_id, entity_kind="message"),
                "sent_at": format_iso_timestamp(t_now),
            }
            if att_refs:
                receipt["attachments"] = [
                    {
                        "attachment_id": format_entity_id(
                            a.attachment_id, entity_kind="attachment"
                        ),
                        "byte_size": a.byte_size,
                        "filename": a.filename,
                        "mime_type": a.mime_type,
                    }
                    for a in att_refs
                ]
            if parsed.mentions:
                receipt["resolved_mentions"] = [m.to_dict() for m in parsed.mentions]
            if parsed.mention_all:
                receipt["mention_all"] = True
            return receipt

        try:
            receipt, replayed = self._idempotency.commit(command, action=_exec)
        except Exception:
            if written_blobs:
                self._cleanup_unused_blobs(
                    created_blobs,
                    reason="message_send_tx_failed",
                )
            raise

        if replayed and written_blobs:
            self._cleanup_unused_blobs(
                created_blobs,
                reason="message_send_concurrent_replay_lost",
            )

        if not replayed and enqueued_any and self._on_outbox_enqueued is not None:
            self._on_outbox_enqueued()
        if not replayed and changed is not None:
            self._on_committed(changed)
        return receipt
