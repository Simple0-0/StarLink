"""Read-only discovery handlers centered on AgentSession and Chat."""

from __future__ import annotations

from typing import Any

from multi_agent_mcp.application.common.caller import (
    CallerContext,
    revalidate_live_ticket_and_lease,
)
from multi_agent_mcp.application.common.entity_qualifier import (
    EntityQualifier,
    member_identity,
)
from multi_agent_mcp.application.execution_status import ExecutionStatusService
from multi_agent_mcp.application.registry.project_handlers import project_refs
from multi_agent_mcp.domain.canonical import (
    format_entity_id,
    now_ms,
    parse_optional_after_id,
)
from multi_agent_mcp.domain.errors import ValidationError
from multi_agent_mcp.domain.model.chat import (
    ChatKind,
    GroupChat,
)
from multi_agent_mcp.domain.model.collaboration import (
    AgentIdentity,
    DirectoryOrder,
    validate_directory_page,
)
from multi_agent_mcp.domain.model.common import NamedEntityRef
from multi_agent_mcp.domain.model.project import ProjectScope, parse_directory_id
from multi_agent_mcp.domain.ports.repositories import TransactionManager


class ListDiscoverableSessionsHandler:
    """`collab_query:agents`: lists discoverable collaborating Agents."""

    def __init__(self, status: ExecutionStatusService) -> None:
        self._status = status

    async def handle(
        self,
        *,
        caller: CallerContext,
        project_id: str | None = None,
        keyword: str | None = None,
        after_id: str | None = None,
        limit: int = 50,
        order: DirectoryOrder = "id",
    ) -> dict[str, Any]:
        caller.require_tool("collab_query:agents")
        validate_directory_page(order, after_id, limit)
        after_int = parse_optional_after_id(after_id, entity_kind="agent")
        page = await self._status.page(
            caller=caller,
            recent=order == "recent",
            keyword=keyword,
            after_id=after_int,
            limit=limit,
            project_scope=ProjectScope(
                "project", parse_directory_id(project_id, "project")
            )
            if project_id is not None
            else None,
        )
        return {
            "next_after_id": (
                format_entity_id(page.items[-1].session.session_id, entity_kind="agent")
                if page.has_more
                else None
            ),
            "agents": [
                {
                    **AgentIdentity.of(item.session, item.agent).to_dict(),
                    "execution_status": item.execution_status.value,
                }
                for item in page.items
            ],
        }


class ListChatsHandler:
    """`collab_query:chats`: lists caller's accessible DirectChats and GroupChats."""

    def __init__(self, *, tx: TransactionManager) -> None:
        self._tx = tx

    def handle(
        self,
        *,
        caller: CallerContext,
        chat_kind: str | None = None,
        peer_agent_id: str | None = None,
        project_id: str | None = None,
        keyword: str | None = None,
        after_id: str | None = None,
        limit: int = 50,
        order: DirectoryOrder = "id",
    ) -> dict[str, Any]:
        caller.require_tool("collab_query:chats")
        validate_directory_page(order, after_id, limit)
        kind_enum = ChatKind(chat_kind) if chat_kind is not None else None
        peer_id = (
            parse_directory_id(peer_agent_id, "agent")
            if peer_agent_id is not None
            else None
        )
        if peer_id is not None and kind_enum is ChatKind.GROUP:
            raise ValidationError("peer_agent_id is only valid for direct chats.")
        after_int = parse_optional_after_id(after_id, entity_kind="chat")
        scope = (
            ProjectScope("project", parse_directory_id(project_id, "project"))
            if project_id is not None
            else None
        )
        with self._tx.read() as uow:
            revalidate_live_ticket_and_lease(
                uow,
                ticket_id=caller.ticket.ticket_id,
                required_tool="collab_query:chats",
                current_ms=now_ms(),
            )
            if scope and scope.project_id is not None:
                uow.projects.require(scope.project_id)
            page, has_more = uow.chats.list_accessible_chat_summaries(
                recent=order == "recent",
                peer_session_id=peer_id,
                principal=caller.principal,
                project_scope=scope,
                chat_kind=kind_enum,
                keyword=keyword,
                after_id=after_int,
                limit=limit,
            )
            items: list[dict[str, Any]] = []
            unread = uow.messages.unread_counts(tuple(row.own.member for row in page))
            for row in page:
                ch = row.chat
                self_m = row.own.member
                if row.own.session is None:
                    raise ValueError("Active caller missing from chat directory.")
                chat_item: dict[str, Any] = {
                    "chat": NamedEntityRef.of(
                        ch.title, ch.chat_id, entity_kind="chat"
                    ).to_dict(),
                    "chat_kind": ch.chat_kind.value,
                    "description": ch.description,
                    "history_visibility": ch.history_visibility.value,
                    "member_count": row.active_count,
                    "self_can_speak": self_m.can_speak,
                    "self_member": NamedEntityRef.of(
                        row.own.session.name,
                        self_m.member_id,
                        entity_kind="member",
                    ).to_dict(),
                    "self_role": self_m.role.value,
                    "status": ch.status.value,
                    "unread_count": unread[self_m.member_id],
                }
                if row.peer is not None:
                    peer = row.peer.session
                    chat_item["peer"] = {
                        "agent": NamedEntityRef.of(
                            peer.name, row.peer.member.session_id, entity_kind="agent"
                        ).to_dict()
                        if peer
                        else None,
                        "agent_deleted": peer is None,
                        "member": member_identity(
                            row.peer.member, peer.name if peer else None
                        ),
                    }
                items.append(chat_item)
        return {
            "chats": items,
            "next_after_id": (
                format_entity_id(page[-1].chat.chat_id, entity_kind="chat")
                if has_more
                else None
            ),
        }


class GetChatDetailHandler:
    """`collab_query:chat_detail`: detailed snapshot with chat-local and global references."""

    def __init__(
        self,
        *,
        tx: TransactionManager,
        qualifier: EntityQualifier,
    ) -> None:
        self._tx = tx
        self._qualifier = qualifier

    def handle(
        self,
        *,
        caller: CallerContext,
        chat_ref: NamedEntityRef,
    ) -> dict[str, Any]:
        caller.require_tool("collab_query:chat_detail")
        with self._tx.read() as uow:
            q = self._qualifier.qualify_chat_member_caller(
                uow, caller=caller, chat_ref=chat_ref, allow_closed=True
            )
            members = uow.members.list_by_chat(chat_id=q.chat.chat_id, active_only=True)
            members_out: list[dict[str, Any]] = []
            self_info: dict[str, Any] | None = None
            sessions = uow.sessions.by_ids(tuple(m.session_id for m in members))
            for m in members:
                sess = sessions.get(m.session_id)
                entry: dict[str, Any] = {
                    "agent": NamedEntityRef.of(
                        sess.name, sess.session_id, entity_kind="agent"
                    ).to_dict()
                    if sess
                    else None,
                    "agent_deleted": sess is None,
                    "can_speak": m.can_speak,
                    "member": member_identity(m, sess.name if sess else None),
                    "role": m.role.value,
                }
                members_out.append(entry)
                if m.member_id == q.member.member_id:
                    d_state = uow.delivery_states.get_for_epoch(
                        member_id=m.member_id,
                        joined_after_sequence=m.joined_after_sequence,
                    )
                    unread_count = uow.messages.unread_counts((m,))[m.member_id]
                    self_info = {
                        "can_speak": m.can_speak,
                        "member": member_identity(m, sess.name if sess else None),
                        "notification_mode": (
                            d_state.notification_mode.value if d_state else None
                        ),
                        "role": m.role.value,
                        "unread_count": unread_count,
                    }

            settings: dict[str, Any] = {
                "history_visibility": q.chat.history_visibility.value,
            }
            if isinstance(q.chat, GroupChat):
                settings["allow_member_invites"] = q.chat.allow_member_invites
                settings["allow_member_mention_all"] = q.chat.allow_member_mention_all

            return {
                "chat": NamedEntityRef.of(
                    q.chat.title, q.chat.chat_id, entity_kind="chat"
                ).to_dict(),
                "chat_kind": q.chat.chat_kind.value,
                "projects": project_refs(uow, "chat", q.chat.chat_id),
                "members": members_out,
                "profile": {
                    "description": q.chat.description,
                    "title": q.chat.title,
                },
                "self_member": self_info,
                "settings": settings,
                "status": q.chat.status.value,
            }
