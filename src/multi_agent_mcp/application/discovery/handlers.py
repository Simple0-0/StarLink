"""Read-only discovery handlers centered on AgentSession and Chat."""

from __future__ import annotations

from typing import Any

from multi_agent_mcp.application.common.caller import CallerContext
from multi_agent_mcp.application.common.entity_qualifier import EntityQualifier
from multi_agent_mcp.application.registry.handlers import compute_session_reachability
from multi_agent_mcp.domain.canonical import (
    format_entity_id,
    now_ms,
    parse_optional_after_id,
)
from multi_agent_mcp.domain.errors import ValidationError
from multi_agent_mcp.domain.model.chat import (
    ChatKind,
    GroupChat,
    MemberRole,
)
from multi_agent_mcp.domain.model.common import NamedEntityRef
from multi_agent_mcp.domain.ports.repositories import TransactionManager


class ListDiscoverableSessionsHandler:
    """`collab_query:peers`: lists published peer AgentSessions."""

    def __init__(self, *, tx: TransactionManager) -> None:
        self._tx = tx

    def handle(
        self,
        *,
        caller: CallerContext,
        keyword: str | None = None,
        after_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        caller.require_tool("collab_query:peers")
        if limit < 1 or limit > 200:
            raise ValidationError("limit must be between 1 and 200.")
        after_int = parse_optional_after_id(after_id, entity_kind="session")
        t_now = now_ms()
        caller_session_id = caller.session.session_id
        with self._tx.read() as uow:
            sessions = uow.sessions.list_sessions(
                discoverable_only=True,
                active_only=True,
                keyword=keyword,
                after_id=after_int,
                limit=limit,
            )
            items: list[dict[str, Any]] = []
            for s in sessions:
                ag = uow.agents.get_by_id(s.agent_id)
                rt_lease = uow.runtime_leases.get_by_session(s.session_id)
                items.append(
                    {
                        "agent": (
                            NamedEntityRef.of(
                                ag.name, ag.agent_id, entity_kind="agent"
                            ).to_dict()
                            if ag is not None
                            else None
                        ),
                        "description": s.description,
                        "is_self": s.session_id == caller_session_id,
                        "reachability": compute_session_reachability(
                            s, ag, now_ms_val=t_now, runtime_lease=rt_lease
                        ),
                        "session": NamedEntityRef.of(
                            s.name, s.session_id, entity_kind="session"
                        ).to_dict(),
                        "wakeup_mode": ag.wakeup_mode.value if ag else None,
                    }
                )
        return {
            "next_after_id": (
                format_entity_id(sessions[-1].session_id, entity_kind="session")
                if len(sessions) == limit
                else None
            ),
            "sessions": items,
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
        keyword: str | None = None,
        after_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        caller.require_tool("collab_query:chats")
        if limit < 1 or limit > 200:
            raise ValidationError("limit must be between 1 and 200.")
        kind_enum = ChatKind(chat_kind) if chat_kind is not None else None
        after_int = parse_optional_after_id(after_id, entity_kind="chat")
        with self._tx.read() as uow:
            chats = uow.chats.list_accessible_for_principal(
                principal=caller.principal,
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
                        self_m.display_name, self_m.member_id, entity_kind="member"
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
                        peer_sess_ref: dict[str, str] | None = None
                        peer_ag_ref: dict[str, str] | None = None
                        peer_deleted = False
                        psess = uow.sessions.get_by_id(peer_m.principal.session_id_int)
                        if psess is not None:
                            peer_sess_ref = NamedEntityRef.of(
                                psess.name, psess.session_id, entity_kind="session"
                            ).to_dict()
                            pag = uow.agents.get_by_id(psess.agent_id)
                            if pag is not None:
                                peer_ag_ref = NamedEntityRef.of(
                                    pag.name, pag.agent_id, entity_kind="agent"
                                ).to_dict()
                        else:
                            peer_deleted = True
                        chat_item["peer"] = {
                            "agent": peer_ag_ref,
                            "member": NamedEntityRef.of(
                                peer_m.display_name,
                                peer_m.member_id,
                                entity_kind="member",
                            ).to_dict(),
                            "principal_kind": peer_m.principal.kind.value,
                            "session": peer_sess_ref,
                            "session_deleted": peer_deleted,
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
    """`collab_query:chat_detail`: detailed snapshot respecting member_prompt privacy and co-members."""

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
            is_owner = q.member.role is MemberRole.OWNER
            members_out: list[dict[str, Any]] = []
            self_info: dict[str, Any] | None = None
            for m in members:
                d_state = uow.delivery_states.get_for_epoch(
                    member_id=m.member_id,
                    joined_after_sequence=m.joined_after_sequence,
                )
                session_ref_dict: dict[str, str] | None = None
                agent_ref_dict: dict[str, str] | None = None
                session_deleted = False
                sess = uow.sessions.get_by_id(m.principal.session_id_int)
                if sess is not None:
                    session_ref_dict = NamedEntityRef.of(
                        sess.name, sess.session_id, entity_kind="session"
                    ).to_dict()
                    ag = uow.agents.get_by_id(sess.agent_id)
                    if ag is not None:
                        agent_ref_dict = NamedEntityRef.of(
                            ag.name, ag.agent_id, entity_kind="agent"
                        ).to_dict()
                else:
                    session_deleted = True
                entry: dict[str, Any] = {
                    "agent": agent_ref_dict,
                    "can_speak": m.can_speak,
                    "member": NamedEntityRef.of(
                        m.display_name, m.member_id, entity_kind="member"
                    ).to_dict(),
                    "principal_kind": m.principal.kind.value,
                    "role": m.role.value,
                    "session": session_ref_dict,
                    "session_deleted": session_deleted,
                }
                if is_owner and d_state is not None:
                    entry["member_prompt"] = d_state.member_prompt
                members_out.append(entry)
                if m.member_id == q.member.member_id:
                    unread_count = uow.messages.count_in_range(
                        chat_id=q.chat.chat_id,
                        after_sequence=m.read_through_sequence,
                        through_sequence=q.chat.event_sequence,
                    )
                    self_info = {
                        "can_speak": m.can_speak,
                        "member": NamedEntityRef.of(
                            m.display_name, m.member_id, entity_kind="member"
                        ).to_dict(),
                        "member_prompt": d_state.member_prompt if d_state else "",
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
                "members": members_out,
                "profile": {
                    "description": q.chat.description,
                    "title": q.chat.title,
                },
                "self_member": self_info,
                "settings": settings,
                "status": q.chat.status.value,
            }
