"""Messaging handlers: timeline and exact reads, and atomic inline-attachment message_send."""

from __future__ import annotations

import base64
import mimetypes
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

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
from multi_agent_mcp.domain.model.chat import (
    Chat,
    ChatKind,
    ChatMember,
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
from multi_agent_mcp.domain.ports.repositories import (
    TransactionManager,
    UnitOfWork,
    UnreadSelection,
)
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
    """Read a timeline or one exact message. Only materialized incoming IDs become read."""

    def __init__(
        self,
        *,
        tx: TransactionManager,
        qualifier: EntityQualifier,
        guard: ChatPermissionGuard,
        visibility: HistoryVisibilityPolicy,
        on_read: Callable[[ChatKind, int], None],
    ) -> None:
        self._tx = tx
        self._qualifier = qualifier
        self._guard = guard
        self._visibility = visibility
        self._on_read = on_read

    def handle(
        self,
        *,
        caller: CallerContext,
        chat_ref: NamedEntityRef | None = None,
        limit: int | None = None,
        scope: Literal["all", "unread"] | None = None,
        before_message_id: str | None = None,
        after_message_id: str | None = None,
        through_message_id: str | None = None,
        sender_name: str | None = None,
        keyword: str | None = None,
        message_id: str | None = None,
    ) -> dict[str, Any]:
        tool = "message_read:history"
        caller.require_tool(tool)
        if message_id is not None and any(
            v is not None
            for v in (
                scope,
                limit,
                before_message_id,
                after_message_id,
                through_message_id,
                sender_name,
                keyword,
            )
        ):
            raise ValidationError(
                "Exact message_id cannot be combined with timeline options."
            )
        if message_id is None and not chat_ref:
            raise ValidationError(
                "Supply chat for a timeline or message_id for one message."
            )
        if scope not in (None, "all", "unread"):
            raise ValidationError("Expected scope all or unread.")
        if limit is None:
            limit = 20
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValidationError("limit must be an integer from 1 to 100.")
        if any(v is not None and not v.strip() for v in (sender_name, keyword)):
            raise ValidationError("Message filters cannot be blank.")
        original = None
        for _ in range(4):
            with self._tx.read() as uow:
                _, reader, env = revalidate_live_ticket_and_lease(
                    uow,
                    ticket_id=caller.ticket.ticket_id,
                    required_tool=tool,
                    current_ms=now_ms(),
                )
                if message_id is not None:
                    access = self._qualifier.qualify_message_access(
                        uow,
                        caller=caller,
                        message_id=message_id,
                        visibility=self._visibility,
                        chat_ref=chat_ref,
                        allow_closed=True,
                    )
                    chat, member = access.chat, access.member
                    self._guard.require_can_read_chat(chat=chat, actor=member)
                    msgs = (access.message,)
                    page = {}
                else:
                    assert chat_ref is not None
                    q = self._qualifier.qualify_chat_member_caller(
                        uow, caller=caller, chat_ref=chat_ref, allow_closed=True
                    )
                    chat, member = q.chat, q.member
                    self._guard.require_can_read_chat(chat=chat, actor=member)
                    msgs, page = self._timeline(
                        uow,
                        chat,
                        member,
                        limit,
                        scope == "unread",
                        before_message_id,
                        after_message_id,
                        through_message_id,
                        sender_name,
                        keyword,
                    )
                if original is not None and original != member.participation_epoch:
                    raise ConflictError("Chat participation changed during the read.")
                original = member.participation_epoch
                views = VisibleMessageProjector.project_many(
                    uow,
                    messages=msgs,
                    min_visible_sequence=self._visibility.min_visible_sequence(
                        chat=chat, member=member
                    ),
                )
                result = {
                    "chat": NamedEntityRef.of(
                        chat.title, chat.chat_id, entity_kind="chat"
                    ).to_dict(),
                    "messages": [
                        v.to_mcp_dict(include_resolved_mentions=message_id is not None)
                        for v in views
                    ],
                    **page,
                }
                incoming = tuple(
                    m for m in msgs if m.sender_member_id != member.member_id
                )
                if not incoming:
                    return result
                needs_intro = AgentIntroduction.for_reader(reader, env) is not None
                ids = tuple(
                    m.message_id
                    for m in incoming
                    if m.event_sequence > member.read_through_sequence
                )
                if not needs_intro and not uow.messages.unread_ids(member, ids):
                    return result
            with self._tx.write() as uow:
                _, live, env = revalidate_live_ticket_and_lease(
                    uow,
                    ticket_id=caller.ticket.ticket_id,
                    required_tool=tool,
                    current_ms=now_ms(),
                )
                current = uow.members.get_by_id(
                    chat_id=chat.chat_id, member_id=member.member_id
                )
                current_chat = uow.chats.get_by_id(chat.chat_id)
                if (
                    current != member
                    or current_chat is None
                    or current_chat.status != chat.status
                    or current_chat.history_visibility != chat.history_visibility
                    or current_chat.title != chat.title
                ):
                    continue
                updated = uow.messages.record_read(member, ids)
                result.update(present_to_reader(uow, live, env))
            if updated != member:
                self._on_read(chat.chat_kind, chat.chat_id)
            return result
        raise ConflictError("Chat changed concurrently. Retry the read.")

    def _timeline(
        self,
        uow: UnitOfWork,
        chat: Chat,
        member: ChatMember,
        limit: int,
        unread: bool,
        before: str | None,
        after: str | None,
        through: str | None,
        sender_name: str | None,
        keyword: str | None,
    ) -> tuple[tuple[ChatMessage, ...], dict[str, Any]]:
        minimum = self._visibility.min_visible_sequence(chat=chat, member=member)
        anchors = tuple(
            parse_entity_id(raw, entity_kind="message") if raw is not None else None
            for raw in (before, after, through)
        )
        refs = uow.messages.references(
            chat_id=chat.chat_id,
            message_ids=tuple(dict.fromkeys(i for i in anchors if i is not None)),
        )
        if any(
            i is not None and (i not in refs or refs[i].event_sequence < minimum)
            for i in anchors
        ):
            raise NotFoundError("Message not found or not accessible.")
        before_seq, after_seq, upper = (
            refs[i].event_sequence if i is not None else None for i in anchors
        )
        if unread:
            after_seq = max(after_seq or 0, member.read_through_sequence)
        window = dict(
            chat_id=chat.chat_id,
            min_sequence=minimum,
            unread=UnreadSelection(member) if unread else None,
            max_sequence=upper,
            sender_name=sender_name,
            keyword=keyword,
        )
        msgs, older, newer = uow.messages.query_window(
            **window, before_sequence=before_seq, after_sequence=after_seq, limit=limit
        )
        page: dict[str, Any] = {}
        if msgs and newer:
            page["next_after_message_id"] = format_entity_id(
                msgs[-1].message_id, entity_kind="message"
            )
        if msgs and older:
            page["next_before_message_id"] = format_entity_id(
                msgs[0].message_id, entity_kind="message"
            )
        if msgs and not unread and (older or newer):
            total = uow.messages.count_matching(**window)
            following = (
                uow.messages.count_matching(
                    **window, after_sequence=msgs[-1].event_sequence
                )
                if newer
                else 0
            )
            if (
                total > limit
                and following % limit == 0
                and len(msgs) == min(limit, total - following)
            ):
                pages = (total + limit - 1) // limit
                page["page"] = f"{pages - following // limit}/{pages}"
        return msgs, page


class SendMessageHandler:
    """`message_send`: append-only publish with atomic inline attachments, inline @mentions, and Outbox enqueue."""

    def __init__(
        self,
        *,
        tx: TransactionManager,
        ids: IdGeneratorPort,
        on_committed: Callable[[Chat, tuple[int, ...]], None],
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
        recipients: tuple[int, ...] = ()

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            nonlocal changed, recipients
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
            recipients = tuple(
                m.session_id
                for m in active_members
                if m.member_id != q.member.member_id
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
            self._on_committed(changed, recipients)
        return receipt
