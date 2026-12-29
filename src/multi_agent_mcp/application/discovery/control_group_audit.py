"""Read-only Control-Plane GroupChat observation handlers (DirectChats hidden unless explicitly enabled)."""

from __future__ import annotations

import base64
from typing import Any

from multi_agent_mcp.application.common.caller import (
    ControlActor,
    LocalConsoleContext,
    OperatorContext,
    revalidate_live_operator,
)
from multi_agent_mcp.application.common.entity_qualifier import member_identity
from multi_agent_mcp.application.common.security_policy import ServerSecurityPolicy
from multi_agent_mcp.application.messaging.projector import VisibleMessageProjector
from multi_agent_mcp.domain.canonical import (
    format_entity_id,
    format_iso_timestamp,
    now_ms,
    parse_entity_id,
)
from multi_agent_mcp.domain.errors import (
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)
from multi_agent_mcp.domain.model.chat import (
    Chat,
    ChatKind,
    ChatStatus,
    GroupChat,
    MemberRole,
    MemberStatus,
)
from multi_agent_mcp.domain.model.collaboration import AgentIdentity
from multi_agent_mcp.domain.model.common import (
    NamedEntityRef,
    Principal,
)
from multi_agent_mcp.domain.model.project import ProjectScope, parse_directory_id
from multi_agent_mcp.domain.ports.repositories import TransactionManager, UnitOfWork
from multi_agent_mcp.domain.ports.storage import BlobStorePort

_ALL_PROJECTS = ProjectScope()


class ControlPlaneGroupAuditHandler:
    """Strictly read-only workspace chat observation for Desktop Console (`mac1.`) and root operators.

    DirectChat visibility is governed uniformly by `ServerSecurityPolicy.allow_control_plane_direct_chat_audit`.
    """

    def __init__(
        self,
        *,
        tx: TransactionManager,
        blobs: BlobStorePort,
        policy: ServerSecurityPolicy | None = None,
    ) -> None:
        self._tx = tx
        self._blobs = blobs
        self._policy = policy or ServerSecurityPolicy()

    @staticmethod
    def _require_control_audit_actor(caller: ControlActor) -> None:
        if not isinstance(caller, (LocalConsoleContext, OperatorContext)):
            raise PermissionDeniedError(
                "Observing workspace chats requires Control Plane console or operator authorization."
            )

    def _require_observable_chat(self, uow: UnitOfWork, chat_id: int) -> Chat:
        chat = uow.chats.get_by_id(chat_id)
        if chat is None or chat.status is ChatStatus.DELETED:
            raise NotFoundError(
                f"Chat id '{format_entity_id(chat_id, entity_kind='chat')}' was not found."
            )
        if (
            chat.chat_kind is ChatKind.DIRECT
            and not self._policy.allow_control_plane_direct_chat_audit
        ):
            raise NotFoundError(
                f"GroupChat id '{format_entity_id(chat_id, entity_kind='chat')}' was not found."
            )
        return chat

    @staticmethod
    def _resolve_principal_identity(
        uow: UnitOfWork,
        principal: Principal | None,
        cache: dict[str, tuple[dict[str, str] | None, dict[str, str] | None, bool]],
    ) -> tuple[dict[str, str] | None, dict[str, str] | None, bool]:
        """Resolve `(session_ref, agent_ref, session_deleted)` with per-request caching."""
        if principal is None:
            return (None, None, True)
        key = principal.key
        cached = cache.get(key)
        if cached is not None:
            return cached
        session_ref: dict[str, str] | None = None
        agent_ref: dict[str, str] | None = None
        session_deleted = False
        sess = uow.sessions.get_by_id(principal.session_id_int)
        if sess is not None:
            session_ref = NamedEntityRef.of(
                sess.name, sess.session_id, entity_kind="session"
            ).to_dict()
            ag = uow.agents.get_by_id(sess.agent_id)
            if ag is not None:
                agent_ref = NamedEntityRef.of(
                    ag.name, ag.agent_id, entity_kind="agent"
                ).to_dict()
        else:
            session_deleted = True
        result = (session_ref, agent_ref, session_deleted)
        cache[key] = result
        return result

    def list_groups(
        self,
        *,
        caller: ControlActor,
        chat_kind: str | None = None,
        status: str | None = None,
        keyword: str | None = None,
        before_id: str | None = None,
        project_scope: ProjectScope = _ALL_PROJECTS,
        limit: int = 50,
    ) -> dict[str, Any]:
        self._require_control_audit_actor(caller)
        if limit < 1 or limit > 200:
            raise ValidationError("limit must be between 1 and 200.")
        if chat_kind is not None and chat_kind not in {"all", "group", "direct"}:
            raise ValidationError("chat_kind must be one of: all, group, direct.")
        if not self._policy.allow_control_plane_direct_chat_audit:
            effective_kind: ChatKind | None = ChatKind.GROUP
        else:
            if chat_kind == "group":
                effective_kind = ChatKind.GROUP
            elif chat_kind == "direct":
                effective_kind = ChatKind.DIRECT
            else:
                effective_kind = None
        if status not in (None, "active", "closed"):
            raise ValidationError("Chat status must be active or closed.")
        before = (
            parse_directory_id(before_id, "chat") if before_id is not None else None
        )
        t_now = now_ms()
        with self._tx.read() as uow:
            if isinstance(caller, OperatorContext):
                revalidate_live_operator(
                    uow, credential_id=caller.credential.credential_id
                )
            if project_scope.project_id is not None:
                uow.projects.require(project_scope.project_id)
            if chat_kind == "direct" and effective_kind is ChatKind.GROUP:
                return {"groups": [], "next_before_id": None}
            groups = uow.chats.list_groups_for_control_plane(
                chat_kind=effective_kind,
                status=status,
                keyword=keyword,
                before_id=before,
                project_scope=project_scope,
                limit=limit + 1,
            )
            has_more = len(groups) > limit
            groups = groups[:limit]
            affiliations = uow.projects.affiliations(
                "chat", tuple(g.chat.chat_id for g in groups)
            )
            items: list[dict[str, Any]] = []
            for entry in groups:
                ch = entry.chat
                participants_out = []
                for person in entry.participants:
                    m = person.member
                    participants_out.append(
                        {
                            "agent": person.agent.to_dict() if person.agent else None,
                            "member": member_identity(
                                m, person.session.name if person.session else None
                            ),
                            "principal": m.principal.key,
                            "principal_kind": m.principal.kind.value,
                            "role": m.role.value,
                            "session": person.session.to_dict()
                            if person.session
                            else None,
                            "session_deleted": person.session is None,
                            "status": m.status.value,
                        }
                    )
                active_members = [
                    p
                    for p in participants_out
                    if p["status"] == MemberStatus.ACTIVE.value
                ]
                in_cooldown = (
                    entry.cooldown_until_ms is not None
                    and entry.cooldown_until_ms > t_now
                )
                items.append(
                    {
                        "chat": NamedEntityRef.of(
                            ch.title, ch.chat_id, entity_kind="chat"
                        ).to_dict(),
                        "chat_kind": ch.chat_kind.value,
                        "projects": [p.reference() for p in affiliations[ch.chat_id]],
                        "created_at_ms": ch.created_at_ms,
                        "description": ch.description,
                        "in_wakeup_cooldown": in_cooldown,
                        "last_message_at_ms": entry.last_message_at_ms,
                        "last_message_preview": entry.last_message_preview,
                        "member_count": len(active_members),
                        "member_names": [
                            p["member"]["name"]
                            for p in active_members
                            if p["member"]["name"] is not None
                        ],
                        "message_count": entry.message_count,
                        "owner": next(
                            (
                                p["member"]
                                for p in active_members
                                if p["role"] == MemberRole.OWNER.value
                            ),
                            None,
                        ),
                        "participants": participants_out,
                        "pending_invitation_count": entry.pending_invitation_count,
                        "status": ch.status.value,
                        "updated_at_ms": ch.updated_at_ms,
                    }
                )
        return {
            "groups": items,
            "next_before_id": (
                format_entity_id(groups[-1].chat.chat_id, entity_kind="chat")
                if has_more
                else None
            ),
        }

    def get_group_detail(
        self,
        *,
        caller: ControlActor,
        chat_id: int,
    ) -> dict[str, Any]:
        self._require_control_audit_actor(caller)
        t_now = now_ms()
        with self._tx.read() as uow:
            chat = self._require_observable_chat(uow, chat_id)
            members = uow.members.list_by_chat(chat_id=chat.chat_id, active_only=False)
            invitations = (
                uow.invitations.list_invitations(
                    chat_id=chat.chat_id,
                    limit=200,
                )
                if isinstance(chat, GroupChat)
                else ()
            )
            sessions = uow.sessions.by_ids(
                tuple(
                    {m.session_id for m in members}
                    | {inv.target_principal.session_id_int for inv in invitations}
                )
            )
            agents = uow.agents.by_ids(tuple({s.agent_id for s in sessions.values()}))
            identities = {
                s.principal.key: (
                    NamedEntityRef.of(
                        s.name, s.session_id, entity_kind="session"
                    ).to_dict(),
                    NamedEntityRef.of(
                        ag.name, ag.agent_id, entity_kind="agent"
                    ).to_dict()
                    if (ag := agents.get(s.agent_id))
                    else None,
                    False,
                )
                for s in sessions.values()
            }
            states = uow.delivery_states.current_for_chat(chat_id)
            unread = uow.messages.unread_counts(members)
            confirmed = uow.delivery_tasks.latest_confirmed(chat_id)
            members_out: list[dict[str, Any]] = []
            for m in members:
                if (
                    chat.chat_kind is ChatKind.GROUP
                    and m.status is not MemberStatus.ACTIVE
                ):
                    continue
                d_state = states.get(m.member_id)
                session_ref_dict, agent_ref_dict, session_deleted = identities.get(
                    m.principal.key, (None, None, True)
                )
                sess = sessions.get(m.session_id)
                env = agents.get(sess.agent_id) if sess else None
                unread_count = unread[m.member_id]
                members_out.append(
                    {
                        "agent": agent_ref_dict,
                        "can_speak": m.can_speak,
                        "delivered_through_sequence": (
                            d_state.delivered_through_sequence if d_state else 0
                        ),
                        "joined_after_sequence": m.joined_after_sequence,
                        "member": member_identity(
                            m, (session_ref_dict or {}).get("name")
                        ),
                        "notification_mode": (
                            d_state.notification_mode.value if d_state else None
                        ),
                        "delivery_mode": AgentIdentity.of(sess, env).delivery_mode
                        if sess and env
                        else None,
                        "latest_delivered_sequence": confirmed.get(
                            (m.member_id, m.joined_after_sequence)
                        ),
                        "principal": m.principal.key,
                        "principal_kind": m.principal.kind.value,
                        "read_through_sequence": m.read_through_sequence,
                        "role": m.role.value,
                        "session": session_ref_dict,
                        "session_deleted": session_deleted,
                        "status": m.status.value,
                        "unread_count": unread_count,
                    }
                )

            invitations_out: list[dict[str, Any]] = []
            for inv in invitations:
                target_session_ref, target_agent_ref, target_deleted = identities.get(
                    inv.target_principal.key, (None, None, True)
                )
                invitations_out.append(
                    {
                        "created_at_ms": inv.created_at_ms,
                        "decision_reason": inv.decision_reason,
                        "invitation_id": format_entity_id(
                            inv.invitation_id, entity_kind="invitation"
                        ),
                        "invite_message": inv.invite_message,
                        "inviter_name": inv.inviter_name,
                        "status": inv.status.value,
                        "suggested_notification_mode": inv.suggested_notification_mode.value,
                        "target_agent": target_agent_ref,
                        "target_principal": inv.target_principal.key,
                        "target_session": target_session_ref,
                        "target_session_deleted": target_deleted,
                        "updated_at_ms": inv.updated_at_ms,
                    }
                )

            ws = uow.wakeup_states.get(chat.chat_id)
            in_cooldown = bool(
                ws is not None
                and ws.cooldown_until_ms is not None
                and ws.cooldown_until_ms > t_now
            )
            wakeup_state = {
                "circuit_breaker_tripped": in_cooldown,
                "cooldown_until_ms": ws.cooldown_until_ms if ws else None,
                "in_cooldown": in_cooldown,
                "updated_at_ms": ws.updated_at_ms if ws else None,
                "window_agent_messages": ws.window_agent_messages if ws else 0,
                "window_started_at_ms": ws.window_started_at_ms if ws else 0,
            }

            return {
                "chat": NamedEntityRef.of(
                    chat.title, chat.chat_id, entity_kind="chat"
                ).to_dict(),
                "chat_kind": chat.chat_kind.value,
                "projects": [
                    p.reference()
                    for p in uow.projects.affiliations("chat", (chat_id,))[chat_id]
                ],
                "event_sequence": chat.event_sequence,
                "invitations": invitations_out,
                "members": members_out,
                "profile": {
                    "description": chat.description,
                    "title": chat.title,
                },
                "settings": {
                    "allow_member_invites": (
                        chat.allow_member_invites
                        if isinstance(chat, GroupChat)
                        else False
                    ),
                    "allow_member_mention_all": (
                        chat.allow_member_mention_all
                        if isinstance(chat, GroupChat)
                        else False
                    ),
                    "history_visibility": chat.history_visibility.value,
                },
                "status": chat.status.value,
                "wakeup_state": wakeup_state,
            }

    def read_group_messages(
        self,
        *,
        caller: ControlActor,
        chat_id: int,
        before_message_id: str | None = None,
        after_message_id: str | None = None,
        sender_name: str | None = None,
        keyword: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        self._require_control_audit_actor(caller)
        if limit < 1 or limit > 200:
            raise ValidationError("limit must be between 1 and 200.")
        if before_message_id is not None and after_message_id is not None:
            raise ValidationError(
                "Specify at most one of before_message_id or after_message_id."
            )
        with self._tx.read() as uow:
            chat = self._require_observable_chat(uow, chat_id)
            before_seq: int | None = None
            after_seq: int | None = None
            if before_message_id is not None:
                m_id = parse_entity_id(before_message_id, entity_kind="message")
                anchor = uow.messages.get_by_id(chat_id=chat.chat_id, message_id=m_id)
                if anchor is None:
                    raise NotFoundError("Anchor message was not found in this group.")
                before_seq = anchor.event_sequence
            if after_message_id is not None:
                m_id = parse_entity_id(after_message_id, entity_kind="message")
                anchor = uow.messages.get_by_id(chat_id=chat.chat_id, message_id=m_id)
                if anchor is None:
                    raise NotFoundError("Anchor message was not found in this group.")
                after_seq = anchor.event_sequence

            msgs, has_before, has_after = uow.messages.query_window(
                chat_id=chat.chat_id,
                min_sequence=1,
                max_sequence=None,
                before_sequence=before_seq,
                after_sequence=after_seq,
                sender_name=sender_name,
                keyword=keyword,
                limit=limit,
            )
            total_count = uow.messages.count_matching(
                chat_id=chat.chat_id,
                min_sequence=1,
                sender_name=sender_name,
                keyword=keyword,
            )
            projected = VisibleMessageProjector.project_many(
                uow, messages=msgs, min_visible_sequence=1
            )
            identity_cache: dict[
                str, tuple[dict[str, str] | None, dict[str, str] | None, bool]
            ] = {}
            messages_out: list[dict[str, Any]] = []
            for raw_msg, view in zip(msgs, projected, strict=True):
                item = view.to_mcp_dict(include_resolved_mentions=True)
                sref, aref, sdel = self._resolve_principal_identity(
                    uow, raw_msg.sender_principal, identity_cache
                )
                item["sender_principal"] = (
                    raw_msg.sender_principal.key
                    if raw_msg.sender_principal is not None
                    else None
                )
                item["sender_session"] = sref
                item["sender_session_deleted"] = sdel
                item["sender_agent"] = aref
                messages_out.append(item)
            return {
                "chat": NamedEntityRef.of(
                    chat.title, chat.chat_id, entity_kind="chat"
                ).to_dict(),
                "has_more_after": has_after,
                "has_more_before": has_before,
                "messages": messages_out,
                "read_only": True,
                "total_count": total_count,
            }

    def read_group_attachment(
        self,
        *,
        caller: ControlActor,
        chat_id: int,
        message_id: str,
        attachment_id: str,
        mode: str = "metadata",
        max_bytes: int = 1_048_576,
    ) -> dict[str, Any]:
        self._require_control_audit_actor(caller)
        if mode not in {"metadata", "text", "base64"}:
            raise ValidationError("mode must be one of: metadata, text, base64.")
        msg_int_id = parse_entity_id(message_id, entity_kind="message")
        att_int_id = parse_entity_id(attachment_id, entity_kind="attachment")
        with self._tx.read() as uow:
            chat = self._require_observable_chat(uow, chat_id)
            msg = uow.messages.get_by_id(chat_id=chat.chat_id, message_id=msg_int_id)
            if msg is None:
                raise NotFoundError("Message not found in this group.")
            att = uow.attachments.get_by_id(att_int_id)
            if (
                att is None
                or att.chat_id != chat.chat_id
                or att.message_id != msg.message_id
            ):
                raise NotFoundError(
                    "Attachment is not linked to the specified message."
                )

        result: dict[str, Any] = {
            "attachment": {
                "attachment_id": format_entity_id(
                    att.attachment_id, entity_kind="attachment"
                ),
                "byte_size": att.byte_size,
                "filename": att.filename,
                "mime_type": att.mime_type,
                "sha256": att.content_sha256,
                "uploaded_at": format_iso_timestamp(att.created_at_ms),
            },
            "chat": NamedEntityRef.of(
                chat.title, chat.chat_id, entity_kind="chat"
            ).to_dict(),
            "mode": mode,
        }
        if mode == "metadata":
            return result
        raw = self._blobs.read_verified(
            blob_locator=att.blob_locator,
            expected_sha256=att.content_sha256,
        )
        if len(raw) > max_bytes:
            raise ValidationError(
                f"Attachment size ({len(raw)} bytes) exceeds max_bytes ({max_bytes})."
            )
        if mode == "text":
            result["content_text"] = raw.decode("utf-8", errors="replace")
        else:
            result["content_base64"] = base64.b64encode(raw).decode("ascii")
        return result
