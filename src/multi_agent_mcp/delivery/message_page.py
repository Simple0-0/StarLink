"""Immutable outbox page computed in a read snapshot, rechecked before claiming."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace

from multi_agent_mcp.application.common.introduction import AgentIntroduction
from multi_agent_mcp.application.common.security_policy import ServerSecurityPolicy
from multi_agent_mcp.application.messaging.projector import (
    VisibleMessageProjector,
    VisibleMessageView,
)
from multi_agent_mcp.delivery.envelope_builder import DeliveryEnvelopeBuilder
from multi_agent_mcp.domain.model.agent import AgentSession, RegisteredAgent
from multi_agent_mcp.domain.model.chat import Chat, ChatMember, MemberDeliveryState
from multi_agent_mcp.domain.model.common import DeliveryTiming
from multi_agent_mcp.domain.model.delivery import (
    DeliveryKind,
    DeliveryStatus,
    DeliveryTask,
    DispatchHistory,
    DispatchPhase,
)
from multi_agent_mcp.domain.policy.history_visibility_policy import (
    HistoryVisibilityPolicy,
)
from multi_agent_mcp.domain.ports.repositories import UnitOfWork, UnreadSelection


@dataclass(frozen=True, slots=True)
class FrozenPage:
    timing: DeliveryTiming
    origin: int
    end: int
    frozen_end: int
    index: int
    total: int | None
    more: bool
    ids: tuple[int, ...]
    continuation: DeliveryTask | None


def page_floor(
    uow: UnitOfWork, task: DeliveryTask, member: ChatMember, state: MemberDeliveryState
) -> int:
    if task.batch_end_sequence is not None:
        assert task.from_sequence is not None
        return max(
            task.from_sequence - 1,
            member.read_through_sequence,
            state.delivered_through_sequence,
        )
    return max(
        member.read_through_sequence,
        state.delivered_through_sequence,
        uow.delivery_tasks.max_frozen_end_sequence(
            chat_id=member.chat_id,
            member_id=member.member_id,
            joined_after_sequence=member.joined_after_sequence,
        ),
    )


def reconcile_read_page(
    uow: UnitOfWork, task: DeliveryTask, member: ChatMember, now: int
) -> DeliveryTask | None:
    """Replace only a page with no external intent, in the caller's claim/dispatch transaction."""
    if task.dispatch_history is not DispatchHistory.NONE or not task.frozen_message_ids:
        return task
    remaining = uow.messages.unread_ids(member, task.frozen_message_ids)
    if remaining == task.frozen_message_ids:
        return task
    uow.delivery_tasks.mark_cancelled(
        delivery_id=task.delivery_id,
        expected_version=task.version,
        now_ms=now,
        reason="superseded_by_partial_read"
        if remaining
        else "already_read_before_dispatch",
    )
    if not remaining:
        return None
    positions = uow.messages.references(chat_id=member.chat_id, message_ids=remaining)
    # The continuation already exists. Keep its origin/window and do not
    # turn this replacement back into a coalescible first page.
    attempts = task.attempts - int(task.status is DeliveryStatus.CLAIMED)
    replacement = replace(
        task,
        delivery_id=f"dlv_{uuid.uuid4().hex[:24]}",
        from_sequence=positions[remaining[0]].event_sequence,
        frozen_end_sequence=positions[remaining[-1]].event_sequence,
        frozen_message_ids=remaining,
        status=DeliveryStatus.RETRY_WAIT if attempts else DeliveryStatus.PENDING,
        attempts=attempts,
        claimed_by_worker_id=None,
        claimed_by_runtime_id=None,
        input_uuid=None,
        lease_expires_at_ms=None,
        version=0,
        updated_at_ms=now,
    )
    uow.delivery_tasks.insert(replacement)
    return replacement


class MessagePagePlanner:
    def __init__(
        self, policy: ServerSecurityPolicy, visibility: HistoryVisibilityPolicy
    ):
        self._policy = policy
        self._visibility = visibility

    def _slice_page_by_char_budget(
        self,
        *,
        chat: Chat,
        views: tuple[VisibleMessageView, ...],
        page_index: int,
        introduction_chars: int = 0,
    ) -> int:
        if len(views) <= 1:
            return len(views)
        budget = self._policy.delivery_page_max_chars - introduction_chars
        selected = 1
        for count in range(2, len(views) + 1):
            rendered = DeliveryEnvelopeBuilder.render_chat_messages_prompt(
                chat=chat,
                views=views[:count],
                page_index=page_index,
                total_pages=None,
                has_more_pages=True,
            )
            if len(rendered) <= budget:
                selected = count
            else:
                break
        return selected

    def _count_exact_pages_within_window(
        self,
        *,
        chat: Chat,
        views: tuple[VisibleMessageView, ...],
        first_page_count: int,
        page_index: int,
    ) -> int:
        pages = page_index
        idx = first_page_count
        while idx < len(views):
            pages += 1
            step = self._slice_page_by_char_budget(
                chat=chat,
                views=views[idx:],
                page_index=pages,
            )
            idx += max(1, step)
        return pages

    def prepare(
        self,
        uow: UnitOfWork,
        *,
        cand: DeliveryTask,
        chat: Chat,
        member: ChatMember,
        after_floor: int,
        session: AgentSession,
        agent: RegisteredAgent,
        t_now: int,
    ) -> FrozenPage | None:
        assert cand.through_sequence is not None
        assert cand.frozen_message_ids is None
        min_vis = self._visibility.min_visible_sequence(chat=chat, member=member)
        batch_end = cand.batch_end_sequence or cand.through_sequence
        if batch_end <= after_floor:
            return None
        effective_timing = cand.delivery_timing
        page_index = cand.frozen_page_index
        total_pages = cand.frozen_total_pages
        batch_origin = cand.batch_origin_sequence
        continuation_task = None
        window_msgs, _, has_more_beyond_window = uow.messages.query_window(
            chat_id=chat.chat_id,
            unread=UnreadSelection(member),
            min_sequence=min_vis,
            max_sequence=batch_end,
            before_sequence=None,
            after_sequence=after_floor,
            sender_name=None,
            keyword=None,
            limit=self._policy.delivery_page_limit,
        )
        if not window_msgs:
            return None

        if any(m.delivery_timing is DeliveryTiming.LATER for m in window_msgs):
            effective_timing = DeliveryTiming.LATER

        page_index = page_index or 1
        opening = AgentIntroduction.for_delivery(session, agent, cand.introduction_json)
        opening_chars = (
            len(DeliveryEnvelopeBuilder.render_introduction(opening.content(session)))
            if opening
            else 0
        )
        views = VisibleMessageProjector.project_many(
            uow, messages=window_msgs, min_visible_sequence=min_vis
        )
        count = self._slice_page_by_char_budget(
            chat=chat,
            views=views,
            page_index=page_index,
            introduction_chars=opening_chars,
        )
        selected_msgs = window_msgs[:count]
        frozen_ids = tuple(m.message_id for m in selected_msgs)
        frozen_end = selected_msgs[-1].event_sequence
        batch_origin = batch_origin or selected_msgs[0].event_sequence
        has_more_pages = (count < len(window_msgs)) or has_more_beyond_window

        if total_pages is not None:
            total_pages = max(page_index, total_pages)
        elif not has_more_beyond_window:
            total_pages = self._count_exact_pages_within_window(
                chat=chat,
                views=views,
                first_page_count=count,
                page_index=page_index,
            )
        else:
            total_pages = None

        if has_more_pages:
            continuation_task = DeliveryTask(
                delivery_id=f"dlv_{uuid.uuid4().hex[:24]}",
                delivery_kind=DeliveryKind.CHAT_MESSAGES,
                delivery_timing=effective_timing,
                chat_id=chat.chat_id,
                target_session_id=session.session_id,
                target_member_id=member.member_id,
                joined_after_sequence=member.joined_after_sequence,
                target_invitation_id=None,
                approval_request_id=None,
                from_sequence=frozen_end + 1,
                through_sequence=batch_end,
                batch_origin_sequence=batch_origin,
                batch_end_sequence=batch_end,
                frozen_end_sequence=None,
                frozen_page_index=page_index + 1,
                frozen_total_pages=total_pages,
                frozen_has_more_pages=False,
                frozen_message_ids=None,
                status=DeliveryStatus.PENDING,
                claimed_by_worker_id=None,
                claimed_by_runtime_id=None,
                input_uuid=None,
                lease_expires_at_ms=None,
                dispatch_phase=DispatchPhase.NOT_STARTED,
                dispatch_started_at_ms=None,
                attempts=0,
                max_attempts=self._policy.delivery_max_attempts,
                available_at_ms=None,
                delivery_guarantee=None,
                ack_payload=None,
                last_error=None,
                version=0,
                created_at_ms=t_now,
                updated_at_ms=t_now,
            )

        return FrozenPage(
            effective_timing,
            batch_origin,
            batch_end,
            frozen_end,
            page_index,
            total_pages,
            has_more_pages,
            frozen_ids,
            continuation_task,
        )
