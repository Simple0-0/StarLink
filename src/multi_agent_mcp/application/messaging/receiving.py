"""Recipient-scoped inbox. Waiting changes scheduling only, never selection or read marks."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from functools import partial
from typing import Any

from multi_agent_mcp.application.common.caller import (
    CallerContext,
    revalidate_live_ticket_and_lease,
)
from multi_agent_mcp.application.common.entity_qualifier import EntityQualifier
from multi_agent_mcp.application.common.introduction import AgentIntroduction
from multi_agent_mcp.application.execution_status import (
    ActivitySubject,
    ExecutionStatusService,
)
from multi_agent_mcp.application.messaging.incoming import IncomingRead, MessageWaiters
from multi_agent_mcp.application.messaging.projector import VisibleMessageProjector
from multi_agent_mcp.domain.canonical import (
    canonical_json_str,
    format_entity_id,
    now_ms,
    parse_entity_id,
)
from multi_agent_mcp.domain.errors import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)
from multi_agent_mcp.domain.model.chat import Chat, ChatKind, ChatMember, ChatStatus
from multi_agent_mcp.domain.model.common import NamedEntityRef
from multi_agent_mcp.domain.policy.history_visibility_policy import (
    HistoryVisibilityPolicy,
)
from multi_agent_mcp.domain.ports.repositories import (
    InboxMembership,
    TransactionManager,
    UnitOfWork,
    UnreadSelection,
)

_TOOL = "message_read:incoming"
_MAX_REFS = 16
_SOFT_PAGE_CHARS = 200_000


def _refs(values: tuple[NamedEntityRef, ...] | None, kind: str) -> dict[int, str]:
    if values is None:
        return {}
    if not 1 <= len(values) <= _MAX_REFS:
        raise ValidationError(
            f"Supply 1–{_MAX_REFS} {kind} references or omit the field."
        )
    refs = {
        parse_entity_id(ref.id, entity_kind=kind): ref.name.strip() for ref in values
    }
    if len(refs) != len(values):
        raise ValidationError(f"Duplicate {kind} reference.")
    return refs


@dataclass(frozen=True, slots=True)
class _Query:
    caller: CallerContext
    chats: dict[int, str]
    agents: dict[int, str]
    anchor: str | None
    keyword: str | None
    sender_name: str | None
    limit: int
    wait: bool

    @property
    def filtered(self) -> bool:
        return self.sender_name is not None or self.keyword is not None

    @property
    def counted(self) -> bool:
        return self.anchor is None and not self.filtered


@dataclass(frozen=True, slots=True)
class _Scope:
    targets: dict[int, InboxMembership]
    changes: list[dict[str, str]]
    after: int | None

    @property
    def senders(self) -> tuple[int, ...]:
        return tuple(mid for row in self.targets.values() for _, mid in row.senders)

    @property
    def members(self) -> tuple[ChatMember, ...]:
        return tuple(
            t.member
            for t in self.targets.values()
            if t.latest_sequence > t.member.read_through_sequence
        )


@dataclass(slots=True)
class _Batch:
    scope: _Scope
    selected: dict[int, tuple[int, ...]]
    chats: dict[int, Chat]
    result: dict[str, Any]
    introduction: AgentIntroduction | None = None
    activity: ActivitySubject | None = None


class ReadIncomingHandler:
    def __init__(
        self,
        *,
        tx: TransactionManager,
        qualifier: EntityQualifier,
        visibility: HistoryVisibilityPolicy,
        on_read: Callable[[ChatKind, int], None],
        activity: ExecutionStatusService,
    ) -> None:
        self._tx = tx
        self._qualifier = qualifier
        self._visibility = visibility
        self._on_read = on_read
        self._activity = activity
        self.waiters = MessageWaiters()

    async def receive(
        self,
        *,
        caller: CallerContext,
        chats: tuple[NamedEntityRef, ...] | None = None,
        agents: tuple[NamedEntityRef, ...] | None = None,
        after_message_id: str | None = None,
        keyword: str | None = None,
        sender_name: str | None = None,
        limit: int = 20,
        wait: bool = False,
        timeout_seconds: int | None = None,
        disconnected: Callable[[], Awaitable[bool]] | None = None,
    ) -> dict[str, Any]:
        caller.require_tool(_TOOL)
        if type(wait) is not bool or (
            timeout_seconds is not None
            and (not wait or type(timeout_seconds) is not int or timeout_seconds <= 0)
        ):
            raise ValidationError(
                "timeout_seconds requires wait=true and a positive whole number of seconds."
            )
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValidationError("limit must be in 1..100")
        if after_message_id is not None and (chats is not None or agents is not None):
            raise ValidationError(
                "after_message_id identifies its own chat. Omit chats and agents."
            )
        query = _Query(
            caller,
            _refs(chats, "chat"),
            _refs(agents, "agent"),
            after_message_id,
            keyword,
            sender_name,
            limit,
            wait,
        )
        if caller.session.session_id in query.agents:
            raise ValidationError("Select other collaborators, not yourself.")
        if query.filtered and (
            any(v is not None and not v.strip() for v in (sender_name, keyword))
            or (query.anchor is None and len(query.chats) != 1)
        ):
            raise ValidationError(
                "Non-blank keyword or sender_name requires one explicit chat or an anchor."
            )

        async def attempt(state: IncomingRead) -> dict[str, Any] | None:
            for _ in range(4):
                batch = await self._tx.run(partial(self._preview, query, state))
                if batch is None:
                    return None
                if not batch.selected:
                    if batch.activity:
                        activity = self._activity.peek(batch.activity)
                        if activity is not None:
                            batch.result["peer_activity"] = activity.value
                    return batch.result
                if disconnected is not None and await disconnected():
                    raise asyncio.CancelledError()
                if await self._tx.run(partial(self._commit, query, state, batch)):
                    return batch.result
            raise ConflictError("Concurrent inbox change. Retry the read.")

        if wait:
            return await self.waiters.receive(
                session_id=caller.session.session_id,
                ticket_id=caller.ticket.ticket_id,
                timeout_seconds=timeout_seconds,
                query=attempt,
                disconnected=disconnected,
            )
        result = await attempt(IncomingRead(final=True))
        assert result is not None
        return result

    def _resolve(self, uow: UnitOfWork, q: _Query, state: IncomingRead) -> _Scope:
        if q.anchor is not None:
            access = self._qualifier.qualify_message_access(
                uow,
                caller=q.caller,
                message_id=q.anchor,
                visibility=self._visibility,
                allow_closed=True,
            )
            cid = access.chat.chat_id
            epoch = access.member.participation_epoch
            if state.epochs.setdefault(cid, epoch) != epoch:
                raise PermissionDeniedError("Original participation expired.")
            return _Scope(
                {
                    cid: InboxMembership(
                        access.member, access.chat.status, access.chat.event_sequence
                    )
                },
                [],
                access.message.event_sequence,
            )

        explicit = uow.chats.by_ids(tuple(q.chats))
        changed = []
        sid = q.caller.session.session_id
        rows = uow.members.inbox_memberships(
            sid, chat_ids=tuple(q.chats), agent_ids=tuple(q.agents)
        )
        targets = {t.member.chat_id: t for t in rows}
        if q.chats:
            mine = (
                targets
                if not q.agents
                else {
                    t.member.chat_id: t
                    for t in uow.members.inbox_memberships(
                        sid, chat_ids=tuple(q.chats), agent_ids=()
                    )
                }
            )
            for cid, name in q.chats.items():
                own = mine.get(cid)
                if (
                    own is None
                    or cid not in explicit
                    or explicit[cid].title.strip() != name
                    or state.epochs.setdefault(cid, own.member.participation_epoch)
                    != own.member.participation_epoch
                ):
                    if not state.started:
                        raise NotFoundError("Chat not found or not accessible.")
                    targets.pop(cid, None)
                    changed.append(
                        {
                            "id": format_entity_id(cid, entity_kind="chat"),
                            "status": "inaccessible",
                        }
                    )
            if not targets and changed:
                raise PermissionDeniedError(
                    "Original participation expired or inaccessible."
                )
        if q.agents:
            # Resolve name only after proving a shared membership. Never match
            # on a mutable or duplicated display name.
            shared = {peer for t in targets.values() for peer, _ in t.senders}
            for aid, name in q.agents.items():
                subject = uow.sessions.access_subject(aid) if aid in shared else None
                if not subject or subject[0].name.strip() != name:
                    if not state.started:
                        raise NotFoundError(
                            "Collaborator not found in the selected chats."
                        )
                    changed.append(
                        {
                            "id": format_entity_id(aid, entity_kind="agent"),
                            "status": "inaccessible",
                        }
                    )
                    # A renamed/revoked sender must not hide another
                    # selected collaborator's still-authorized group message.
                    for cid, row in tuple(targets.items()):
                        keep = tuple(pair for pair in row.senders if pair[0] != aid)
                        if keep:
                            targets[cid] = replace(row, senders=keep)
                        else:
                            del targets[cid]
            if not targets:
                raise PermissionDeniedError(
                    "Selected collaboration is no longer available."
                )
        return _Scope(targets, changed, None)

    def _preview(self, q: _Query, state: IncomingRead) -> _Batch | None:
        with self._tx.read() as uow:
            ticket, reader, env = revalidate_live_ticket_and_lease(
                uow,
                ticket_id=q.caller.ticket.ticket_id,
                required_tool=_TOOL,
                current_ms=now_ms(),
            )
            state.expires_at_ms = ticket.expires_at_ms
            scope = self._resolve(uow, q, state)
            targets = scope.targets
            started = state.started
            state.started = True
            for row in targets.values():
                state.initial.setdefault(
                    row.member.participation_epoch, row.latest_sequence
                )
            if scope.after is not None or q.filtered:
                ready = list(targets)
            else:
                heads = uow.messages.unread_heads(
                    scope.members, sender_member_ids=scope.senders
                )
                by_member = {t.member.member_id: cid for cid, t in targets.items()}
                ready = [by_member[mid] for mid in heads[: q.limit]]
            chats = uow.chats.by_ids(tuple(ready))
            intro = AgentIntroduction.for_reader(reader, env) if ready else None
            opening = intro.reader_payload(uow, reader) if intro else {}
            changes = list(scope.changes)
            closed = []
            if (
                q.chats
                or q.anchor
                or (
                    q.agents
                    and all(t.status == ChatStatus.CLOSED for t in targets.values())
                )
            ):
                closed = [
                    cid for cid, t in targets.items() if t.status == ChatStatus.CLOSED
                ]
            closing = {
                cid: {
                    "id": format_entity_id(cid, entity_kind="chat"),
                    "status": "closed",
                }
                for cid in closed
            }
            envelope = {"outcome": "messages", "chats": [], **opening}
            if q.counted:
                envelope["remaining_unread"] = 2**63 - 1
            if q.wait:
                envelope["waited_seconds"] = 2**63 - 1
            if closing or changes:
                envelope["changes"] = [*changes, *closing.values()]
            pages, selected = self._collect(
                uow,
                q,
                scope,
                ready,
                chats,
                _SOFT_PAGE_CHARS - len(canonical_json_str(envelope)),
            )
            changes.extend(item for cid, item in closing.items() if cid not in selected)
            outcome = "messages"
            if not selected:
                if changes:
                    outcome = "scope_changed"
                elif q.wait and started and self._taken_elsewhere(uow, q, scope, state):
                    outcome = "received_elsewhere"
                elif not state.final:
                    return None
                else:
                    outcome = "timeout" if q.wait else "empty"
            result: dict[str, Any] = {"outcome": outcome, "chats": pages}
            if changes:
                result["changes"] = changes
            batch = _Batch(scope, selected, chats, result, intro)
            if selected:
                result.update(opening)
            else:
                if q.counted:
                    result["remaining_unread"] = 0
                if (
                    not changes
                    and len(targets) == 1
                    and (q.chats or q.agents or q.anchor)
                ):
                    cid = next(iter(targets))
                    chat = uow.chats.get_by_id(cid)
                    if (
                        chat
                        and chat.chat_kind is ChatKind.DIRECT
                        and chat.status is ChatStatus.ACTIVE
                    ):
                        batch.activity = self._activity.direct_peer(
                            uow, cid, q.caller.session.session_id
                        )
            return batch

    @staticmethod
    def _taken_elsewhere(
        uow: UnitOfWork, q: _Query, scope: _Scope, state: IncomingRead
    ) -> bool:
        if scope.after is not None:
            return False
        for target in scope.targets.values():
            member = target.member
            start = state.initial[member.participation_epoch]
            if target.latest_sequence > start and uow.messages.has_incoming(
                member=member,
                min_sequence=member.joined_after_sequence + 1,
                after_sequence=start,
                sender_member_ids=tuple(mid for _, mid in target.senders),
                keyword=q.keyword,
                sender_name=q.sender_name,
            ):
                return True
        return False

    def _collect(
        self,
        uow: UnitOfWork,
        q: _Query,
        scope: _Scope,
        ready: list[int],
        chats: dict[int, Chat],
        chars: int,
    ) -> tuple[list[dict[str, Any]], dict[int, tuple[int, ...]]]:
        # Divide the total budget in rounds. Small chats give unused slots
        # back immediately. Only hydrate rows which can fit this round.
        remaining = q.limit
        if scope.after is not None:
            chars -= len(',"next_after_message_id":"msg_9223372036854775807"')
        groups: dict[int, dict[str, Any]] = {}
        ids: dict[int, list[int]] = {}
        after = {}
        while ready and remaining:
            next_round = []
            # Give each chat a chance before a single chat can fill the character budget.
            quota = (
                1 if not groups and len(ready) > 1 else max(1, remaining // len(ready))
            )
            for cid in ready:
                if remaining <= 0:
                    break
                target = scope.targets[cid]
                member = target.member
                chat = chats[cid]
                anchored = scope.after is not None
                floor = self._visibility.min_visible_sequence(chat=chat, member=member)
                msgs, _, more = uow.messages.query_window(
                    chat_id=cid,
                    min_sequence=floor,
                    unread=None
                    if anchored
                    else UnreadSelection(
                        member, tuple(mid for _, mid in target.senders)
                    ),
                    incoming_for=member if anchored else None,
                    max_sequence=None,
                    before_sequence=None,
                    after_sequence=after.get(
                        cid, scope.after if anchored else member.read_through_sequence
                    ),
                    sender_name=q.sender_name,
                    keyword=q.keyword,
                    limit=min(quota, remaining),
                )
                if not msgs:
                    continue
                group = groups.get(cid)
                if group is None:
                    group = {
                        "chat": NamedEntityRef.of(
                            chat.title, cid, entity_kind="chat"
                        ).to_dict(),
                        "messages": [],
                    }
                    if chat.status is ChatStatus.CLOSED:
                        group["status"] = "closed"
                    chars -= len(canonical_json_str(group)) + 1
                views = VisibleMessageProjector.project_many(
                    uow, messages=msgs, min_visible_sequence=floor
                )
                for msg, view in zip(msgs, views, strict=True):
                    item = view.to_mcp_dict()
                    cost = len(canonical_json_str(item)) + 1
                    if cost > chars and ids:
                        more = True
                        break
                    groups[cid] = group
                    ids.setdefault(cid, []).append(msg.message_id)
                    group["messages"].append(item)
                    remaining -= 1
                    chars -= cost
                    after[cid] = msg.event_sequence
                else:
                    if more:
                        next_round.append(cid)
                if anchored and more and group["messages"]:
                    group["next_after_message_id"] = group["messages"][-1]["message_id"]
            ready = next_round
        return list(groups.values()), {cid: tuple(mids) for cid, mids in ids.items()}

    def _commit(self, q: _Query, state: IncomingRead, batch: _Batch) -> bool:
        changed = []
        with self._tx.write() as uow:
            _, reader, env = revalidate_live_ticket_and_lease(
                uow,
                ticket_id=q.caller.ticket.ticket_id,
                required_tool=_TOOL,
                current_ms=now_ms(),
            )
            if AgentIntroduction.for_reader(reader, env) != batch.introduction:
                return False
            current = self._resolve(uow, q, state)
            if current.changes != batch.scope.changes:
                return False
            material = uow.chats.by_ids(tuple(batch.selected))
            for cid in batch.selected:
                row = current.targets.get(cid)
                old = batch.scope.targets[cid]
                if (
                    row is None
                    or row.member != old.member
                    or row.senders != old.senders
                    or row.status != old.status
                ):
                    return False
                chat = material[cid]
                if (
                    chat.title != batch.chats[cid].title
                    or chat.history_visibility != batch.chats[cid].history_visibility
                ):
                    return False
            for cid, ids in batch.selected.items():
                member = current.targets[cid].member
                if uow.messages.record_read(member, ids) != member:
                    changed.append((material[cid].chat_kind, cid))
            if q.counted:
                # The repository reads the current, post-write prefix for each member.
                counts = uow.messages.unread_counts(
                    current.members, sender_member_ids=current.senders
                )
                batch.result["remaining_unread"] = sum(counts.values())
            if batch.introduction:
                uow.sessions.record_identity(reader, batch.introduction.identity.digest)
        for kind, cid in changed:
            self._on_read(kind, cid)
        return True
