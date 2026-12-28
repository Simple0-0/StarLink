"""Read-only discovery handlers centered on AgentSession and Chat."""

from __future__ import annotations

from typing import Any

from multi_agent_mcp.application.common.caller import (
    CallerContext,
    revalidate_live_ticket_and_lease,
)
from multi_agent_mcp.application.common.entity_qualifier import (
    EntityQualifier,
    current_member_name,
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
from multi_agent_mcp.domain.model.collaboration import AgentIdentity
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
    ) -> dict[str, Any]:
        caller.require_tool("collab_query:agents")
        if limit < 1 or limit > 200:
            raise ValidationError("limit must be between 1 and 200.")
        after_int = parse_optional_after_id(after_id, entity_kind="agent")
        page = await self._status.page(
            caller=caller,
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
                format_entity_id(page[-1].session.session_id, entity_kind="agent")
                if len(page) == limit
                else None
            ),
            "agents": [
                {
                    **AgentIdentity.of(item.session, item.agent).to_dict(),
                    "execution_status": item.execution_status.value,
                }
                for item in page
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
        project_id: str | None = None,
        keyword: str | None = None,
        after_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        caller.require_tool("collab_query:chats")
        if limit < 1 or limit > 200:
            raise ValidationError("limit must be between 1 and 200.")
        kind_enum = ChatKind(chat_kind) if chat_kind is not None else None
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
            chats = uow.chats.list_accessible_for_principal(
                principal=caller.principal,
                project_scope=scope,
                chat_kind=kind_enum,
                keyword=keyword,
                after_id=after_int,
                limit=limit,
            )
            items: list[dict[str, Any]] = []
            for ch in chats:
                self_m = uow.members.get_by_principal(
                    chat_id=ch.chat_id, principal=caller.principal
                )
                if self_m is None:
                    continue
                members = uow.members.list_by_chat(chat_id=ch.chat_id, active_only=True)
                unread_count = uow.messages.count_in_range(
                    chat_id=ch.chat_id,
                    after_sequence=self_m.read_through_sequence,
                    through_sequence=ch.event_sequence,
                )
                chat_item: dict[str, Any] = {
                    "chat": NamedEntityRef.of(
                        ch.title, ch.chat_id, entity_kind="chat"
                    ).to_dict(),
                    "chat_kind": ch.chat_kind.value,
                    "description": ch.description,
                    "history_visibility": ch.history_visibility.value,
                    "member_count": len(members),
                    "self_can_speak": self_m.can_speak,
                    "self_member": NamedEntityRef.of(
                        current_member_name(uow, self_m),
                        self_m.member_id,
                        entity_kind="member",
                    ).to_dict(),
                    "self_role": self_m.role.value,
                    "status": ch.status.value,
                    "unread_count": unread_count,
                }
                if ch.chat_kind is ChatKind.DIRECT:
                    all_dm_members = uow.members.list_by_chat(
                        chat_id=ch.chat_id, active_only=False
                    )
                    peer_m = next(
                        (m for m in all_dm_members if m.member_id != self_m.member_id),
                        None,
                    )
                    if peer_m is not None:
                        psess = uow.sessions.get_by_id(peer_m.principal.session_id_int)
                        chat_item["peer"] = {
                            "agent": NamedEntityRef.of(
                                psess.name, psess.session_id, entity_kind="agent"
                            ).to_dict()
                            if psess
                            else None,
                            "agent_deleted": psess is None,
                            "member": member_identity(
                                peer_m, psess.name if psess else None
                            ),
                        }
                items.append(chat_item)
        return {
            "chats": items,
            "next_after_id": (
                format_entity_id(chats[-1].chat_id, entity_kind="chat")
                if len(chats) == limit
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
            for m in members:
                sess = uow.sessions.get_by_id(m.principal.session_id_int)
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
                    unread_count = uow.messages.count_in_range(
                        chat_id=q.chat.chat_id,
                        after_sequence=m.read_through_sequence,
                        through_sequence=q.chat.event_sequence,
                    )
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
