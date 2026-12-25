"""Polymorphic Chat lifecycle handlers (`DirectChat` ==2 direct admission; `GroupChat` owner-only governance & delete)."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from multi_agent_mcp.application.common.caller import (
    CallerContext,
    ControlActor,
    LocalConsoleContext,
    OperatorContext,
)
from multi_agent_mcp.application.common.entity_qualifier import (
    ChatEventAppender,
    EntityQualifier,
)
from multi_agent_mcp.application.common.idempotency import IdempotencyExecutor
from multi_agent_mcp.application.common.security_policy import ServerSecurityPolicy
from multi_agent_mcp.application.invitation.handlers import serialize_invitation
from multi_agent_mcp.application.invitation.invitation_service import (
    create_pending_invitation_in_tx,
)
from multi_agent_mcp.application.membership.handlers import (
    transfer_group_ownership_in_tx,
)
from multi_agent_mcp.domain.canonical import (
    canonical_sha256,
    derive_member_display_name,
    format_entity_id,
    now_ms,
    parse_entity_id,
    require_member_display_name,
    require_prompt_text,
    require_single_line_name,
)
from multi_agent_mcp.domain.errors import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)
from multi_agent_mcp.domain.model.agent import AgentSession
from multi_agent_mcp.domain.model.chat import (
    Chat,
    ChatFactory,
    ChatKind,
    ChatMember,
    ChatStatus,
    GroupChat,
    HistoryVisibility,
    MemberDeliveryBindingStatus,
    MemberDeliveryState,
    MemberRole,
    MemberStatus,
    NotificationMode,
    make_pair_participants_key,
)
from multi_agent_mcp.domain.model.common import (
    IdGeneratorPort,
    NamedEntityRef,
)
from multi_agent_mcp.domain.model.message import AttachmentStatus, ChatEvent
from multi_agent_mcp.domain.policy.permission_guard import ChatPermissionGuard
from multi_agent_mcp.domain.ports.repositories import TransactionManager, UnitOfWork
from multi_agent_mcp.domain.ports.storage import BlobStorePort
from multi_agent_mcp.domain.state.transitions import require_chat_transition


def _resolve_display_name(
    explicit: str | None,
    *,
    session: AgentSession,
    field_name: str,
) -> str:
    if explicit is not None:
        return require_member_display_name(
            explicit, field_name=field_name, max_length=128
        )
    return derive_member_display_name(
        session.name,
        field_name=field_name,
        fallback_prefix="session",
        fallback_id=str(session.session_id),
        max_length=128,
    )


def _build_default_direct_title(first_name: str, second_name: str) -> str:
    """Build default DirectChat title guaranteed to fit within Chat.title <= 255 chars."""
    raw = f"Direct: {first_name} <-> {second_name}"
    if len(raw) <= 255:
        return raw
    return f"Direct: {first_name[:119]}… <-> {second_name[:119]}…"


@dataclass(frozen=True)
class InitialMemberInput:
    session_ref: NamedEntityRef
    display_name: str | None = None
    notification_mode: NotificationMode | None = None
    member_prompt: str = ""
    invite_message: str = ""


class CreateChatHandler:
    """`chat_manage:create`: DirectChat (==2 direct admission, pair reuse) & GroupChat (owner + formal pending invitations)."""

    def __init__(
        self,
        *,
        ids: IdGeneratorPort,
        idempotency: IdempotencyExecutor,
        qualifier: EntityQualifier,
        policy: ServerSecurityPolicy | None = None,
        on_outbox_enqueued: Callable[[], None] | None = None,
    ) -> None:
        self._ids = ids
        self._idempotency = idempotency
        self._qualifier = qualifier
        self._policy = policy or ServerSecurityPolicy()
        self._on_outbox_enqueued = on_outbox_enqueued

    def bind_outbox_notifier(self, callback: Callable[[], None] | None) -> None:
        self._on_outbox_enqueued = callback

    def handle(
        self,
        *,
        caller: CallerContext,
        operation_id: str,
        chat_kind: str,
        initial_members: list[InitialMemberInput],
        creator_display_name: str | None = None,
        title: str | None = None,
        description: str = "",
        history_visibility: str | None = None,
        allow_member_invites: bool = False,
        allow_member_mention_all: bool = False,
        creator_notification_mode: str | None = None,
    ) -> dict[str, Any]:
        caller.require_tool("chat_manage:create")
        kind_enum = ChatKind(chat_kind)
        vis_enum = (
            HistoryVisibility(history_visibility)
            if history_visibility is not None
            else None
        )
        explicit_creator_name = (
            require_member_display_name(
                creator_display_name, field_name="creator_display_name", max_length=128
            )
            if creator_display_name is not None
            else None
        )
        creator_notif = (
            NotificationMode(creator_notification_mode)
            if creator_notification_mode is not None
            else None
        )

        fp_payload = {
            "allow_member_invites": allow_member_invites,
            "allow_member_mention_all": allow_member_mention_all,
            "chat_kind": kind_enum.value,
            "creator_display_name": explicit_creator_name,
            "creator_notification_mode": creator_notif.value if creator_notif else None,
            "description": description,
            "history_visibility": vis_enum.value if vis_enum else None,
            "initial_members": [
                {
                    "display_name": (
                        m.display_name.strip() if m.display_name is not None else None
                    ),
                    "invite_message": m.invite_message,
                    "member_prompt": m.member_prompt,
                    "notification_mode": (
                        m.notification_mode.value if m.notification_mode else None
                    ),
                    "session": m.session_ref.to_dict(),
                }
                for m in initial_members
            ],
            "title": title.strip() if title else None,
        }
        enqueued_delivery = False

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            nonlocal enqueued_delivery
            live_creator_sess = uow.sessions.get_by_id(caller.session.session_id)
            if live_creator_sess is None:
                raise PermissionDeniedError("Caller AgentSession is unavailable.")

            # === Branch A: DirectChat (strictly 2 peers, pair reuse BEFORE nickname conflict check) ===
            if kind_enum is ChatKind.DIRECT:
                if len(initial_members) != 1:
                    raise ValidationError(
                        f"DirectChat requires exactly 1 peer (2 total participants, got {len(initial_members) + 1})."
                    )
                item = initial_members[0]
                require_prompt_text(item.member_prompt, field_name="member_prompt")
                peer_sess, _ = self._qualifier.qualify_session(
                    uow,
                    item.session_ref,
                    caller=caller,
                    require_active=True,
                    require_discoverable_for_caller=True,
                )
                peer_principal = peer_sess.principal

                participants = (caller.principal, peer_principal)
                pair_key = make_pair_participants_key(participants[0], participants[1])
                existing_dm = uow.chats.get_active_direct_by_pair_key(pair_key)
                if existing_dm is not None:
                    existing_members = uow.members.list_by_chat(
                        chat_id=existing_dm.chat_id, active_only=True
                    )
                    return {
                        "chat": NamedEntityRef.of(
                            existing_dm.title, existing_dm.chat_id, entity_kind="chat"
                        ).to_dict(),
                        "chat_kind": existing_dm.chat_kind.value,
                        "members": [
                            {
                                "member": NamedEntityRef.of(
                                    m.display_name, m.member_id, entity_kind="member"
                                ).to_dict(),
                                "role": m.role.value,
                            }
                            for m in existing_members
                        ],
                        "reused": True,
                    }

                creator_name = _resolve_display_name(
                    explicit_creator_name,
                    session=live_creator_sess,
                    field_name="creator_display_name",
                )
                peer_disp = _resolve_display_name(
                    item.display_name,
                    session=peer_sess,
                    field_name="display_name",
                )
                if peer_disp == creator_name:
                    raise ValidationError(
                        f"Initial member display names collided ('{creator_name}'). "
                        "Provide distinct explicit `display_name` values."
                    )

                resolved_title = (
                    title.strip()
                    if title and title.strip()
                    else _build_default_direct_title(creator_name, peer_disp)
                )
                new_chat_id = self._ids.next_id()
                chat = ChatFactory.create_new(
                    chat_id=new_chat_id,
                    chat_kind=ChatKind.DIRECT,
                    title=resolved_title,
                    description=description,
                    participants=participants,
                    history_visibility=vis_enum,
                    allow_member_invites=False,
                    allow_member_mention_all=False,
                    now_ms=t_now,
                )
                try:
                    uow.chats.insert(chat)
                except ConflictError:
                    existing_dm = uow.chats.get_active_direct_by_pair_key(pair_key)
                    if existing_dm is not None:
                        existing_members = uow.members.list_by_chat(
                            chat_id=existing_dm.chat_id, active_only=True
                        )
                        return {
                            "chat": NamedEntityRef.of(
                                existing_dm.title,
                                existing_dm.chat_id,
                                entity_kind="chat",
                            ).to_dict(),
                            "chat_kind": existing_dm.chat_kind.value,
                            "members": [
                                {
                                    "member": NamedEntityRef.of(
                                        m.display_name,
                                        m.member_id,
                                        entity_kind="member",
                                    ).to_dict(),
                                    "role": m.role.value,
                                }
                                for m in existing_members
                            ],
                            "reused": True,
                        }
                    raise

                resolved_entries = [
                    (
                        caller.principal,
                        creator_name,
                        live_creator_sess,
                        creator_notif,
                        True,
                    ),
                    (
                        peer_principal,
                        peer_disp,
                        peer_sess,
                        item.notification_mode,
                        False,
                    ),
                ]
                created_members: list[dict[str, Any]] = []
                creator_member_id: int | None = None
                for (
                    principal,
                    disp,
                    sess,
                    notif_opt,
                    is_creator,
                ) in resolved_entries:
                    member_id = self._ids.next_id()
                    if is_creator:
                        creator_member_id = member_id
                    role = chat.initial_member_role(is_creator=is_creator)
                    member = ChatMember(
                        member_id=member_id,
                        chat_id=new_chat_id,
                        principal=principal,
                        display_name=disp,
                        role=role,
                        can_speak=True,
                        status=MemberStatus.ACTIVE,
                        joined_after_sequence=1,
                        read_through_sequence=1,
                        joined_at_ms=t_now,
                        left_at_ms=None,
                        version=0,
                    )
                    uow.members.insert(member)
                    effective_notif = notif_opt or chat.default_notification_mode()
                    uow.delivery_states.insert(
                        MemberDeliveryState(
                            member_id=member_id,
                            joined_after_sequence=1,
                            chat_id=new_chat_id,
                            session_id=sess.session_id,
                            binding_status=MemberDeliveryBindingStatus.ACTIVE,
                            notification_mode=effective_notif,
                            member_prompt="",
                            delivered_through_sequence=1,
                            notified_scan_sequence=1,
                            version=0,
                            created_at_ms=t_now,
                            updated_at_ms=t_now,
                            released_at_ms=None,
                        )
                    )
                    created_members.append(
                        {
                            "member": NamedEntityRef.of(
                                disp, member_id, entity_kind="member"
                            ).to_dict(),
                            "notification_mode": effective_notif.value,
                            "role": role.value,
                        }
                    )
                ev_payload = {
                    "chat_kind": chat.chat_kind.value,
                    "member_ids": [m["member"]["id"] for m in created_members],
                    "title": chat.title,
                }
                uow.events.append(
                    ChatEvent(
                        chat_id=new_chat_id,
                        event_sequence=1,
                        event_type="chat_created",
                        actor_key=caller.actor_key,
                        actor_member_id=creator_member_id,
                        payload=ev_payload,
                        payload_sha256=canonical_sha256(ev_payload),
                        created_at_ms=t_now,
                    )
                )
                return {
                    "chat": NamedEntityRef.of(
                        chat.title, chat.chat_id, entity_kind="chat"
                    ).to_dict(),
                    "chat_kind": chat.chat_kind.value,
                    "members": created_members,
                    "reused": False,
                }

            # === Branch B: GroupChat (creator joins as OWNER; initial_members become formal pending invitations) ===
            resolved_title = title.strip() if title and title.strip() else ""
            if not resolved_title:
                raise ValidationError("`title` is required when creating a GroupChat.")

            creator_name = _resolve_display_name(
                explicit_creator_name,
                session=live_creator_sess,
                field_name="creator_display_name",
            )

            validated_invites: list[tuple[InitialMemberInput, str]] = []
            seen_names: set[str] = {creator_name}
            for item in initial_members:
                require_prompt_text(item.member_prompt, field_name="member_prompt")
                require_prompt_text(item.invite_message, field_name="invite_message")
                if item.display_name is not None:
                    disp = require_member_display_name(
                        item.display_name, field_name="display_name", max_length=128
                    )
                else:
                    inv_sess, _ = self._qualifier.qualify_session(
                        uow,
                        item.session_ref,
                        caller=caller,
                        require_active=True,
                        require_discoverable_for_caller=True,
                    )
                    disp = _resolve_display_name(
                        None,
                        session=inv_sess,
                        field_name="display_name",
                    )
                if disp in seen_names:
                    raise ValidationError(
                        f"Initial member display names collided ('{disp}'). "
                        "Provide distinct explicit `display_name` values."
                    )
                seen_names.add(disp)
                validated_invites.append((item, disp))

            new_chat_id = self._ids.next_id()
            chat = ChatFactory.create_new(
                chat_id=new_chat_id,
                chat_kind=ChatKind.GROUP,
                title=resolved_title,
                description=description,
                participants=(caller.principal,),
                history_visibility=vis_enum,
                allow_member_invites=allow_member_invites,
                allow_member_mention_all=allow_member_mention_all,
                now_ms=t_now,
            )

            uow.chats.insert(chat)
            owner_member_id = self._ids.next_id()
            owner_member = ChatMember(
                member_id=owner_member_id,
                chat_id=new_chat_id,
                principal=caller.principal,
                display_name=creator_name,
                role=chat.initial_member_role(is_creator=True),
                can_speak=True,
                status=MemberStatus.ACTIVE,
                joined_after_sequence=1,
                read_through_sequence=1,
                joined_at_ms=t_now,
                left_at_ms=None,
                version=0,
            )
            uow.members.insert(owner_member)
            owner_notif = creator_notif or chat.default_notification_mode()
            uow.delivery_states.insert(
                MemberDeliveryState(
                    member_id=owner_member_id,
                    joined_after_sequence=1,
                    chat_id=new_chat_id,
                    session_id=live_creator_sess.session_id,
                    binding_status=MemberDeliveryBindingStatus.ACTIVE,
                    notification_mode=owner_notif,
                    member_prompt="",
                    delivered_through_sequence=1,
                    notified_scan_sequence=1,
                    version=0,
                    created_at_ms=t_now,
                    updated_at_ms=t_now,
                    released_at_ms=None,
                )
            )
            ev_payload = {
                "chat_kind": chat.chat_kind.value,
                "member_ids": [format_entity_id(owner_member_id, entity_kind="member")],
                "title": chat.title,
            }
            uow.events.append(
                ChatEvent(
                    chat_id=new_chat_id,
                    event_sequence=1,
                    event_type="chat_created",
                    actor_key=caller.actor_key,
                    actor_member_id=owner_member_id,
                    payload=ev_payload,
                    payload_sha256=canonical_sha256(ev_payload),
                    created_at_ms=t_now,
                )
            )

            current_chat: Chat = chat
            invitations_out: list[dict[str, Any]] = []
            for item, disp in validated_invites:
                created = create_pending_invitation_in_tx(
                    uow,
                    ids=self._ids,
                    qualifier=self._qualifier,
                    policy=self._policy,
                    caller=caller,
                    chat=current_chat,
                    inviter=owner_member,
                    target_session_ref=item.session_ref,
                    proposed_display_name=disp,
                    suggested_notification_mode=(
                        item.notification_mode
                        or current_chat.default_notification_mode()
                    ),
                    member_prompt=item.member_prompt,
                    invite_message=item.invite_message,
                    t_now=t_now,
                )
                current_chat = created.chat
                if created.enqueued_delivery:
                    enqueued_delivery = True
                invitations_out.append(
                    serialize_invitation(
                        uow,
                        created.invitation,
                        chat_title=current_chat.title,
                    )
                )

            return {
                "chat": NamedEntityRef.of(
                    current_chat.title, current_chat.chat_id, entity_kind="chat"
                ).to_dict(),
                "chat_kind": current_chat.chat_kind.value,
                "invitations": invitations_out,
                "members": [
                    {
                        "member": NamedEntityRef.of(
                            creator_name, owner_member_id, entity_kind="member"
                        ).to_dict(),
                        "notification_mode": owner_notif.value,
                        "role": owner_member.role.value,
                    }
                ],
                "reused": False,
            }

        receipt, replayed = self._idempotency.execute(
            caller=caller,
            command_name="chat_manage:create",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
            required_tool="chat_manage:create",
        )
        if not replayed and enqueued_delivery and self._on_outbox_enqueued is not None:
            self._on_outbox_enqueued()
        return receipt


class UpdateChatHandler:
    """`chat_manage:update`: GroupChat owner only (DirectChat deterministically rejected)."""

    def __init__(
        self,
        *,
        idempotency: IdempotencyExecutor,
        qualifier: EntityQualifier,
        guard: ChatPermissionGuard,
    ) -> None:
        self._idempotency = idempotency
        self._qualifier = qualifier
        self._guard = guard

    def handle(
        self,
        *,
        caller: CallerContext,
        operation_id: str,
        chat_ref: NamedEntityRef,
        title: str | None = None,
        description: str | None = None,
        history_visibility: str | None = None,
        allow_member_invites: bool | None = None,
        allow_member_mention_all: bool | None = None,
    ) -> dict[str, Any]:
        caller.require_tool("chat_manage:update")
        parse_entity_id(chat_ref.id, entity_kind="chat")
        clean_title = (
            require_single_line_name(title, field_name="title", max_length=255)
            if title is not None
            else None
        )
        vis_enum = (
            HistoryVisibility(history_visibility)
            if history_visibility is not None
            else None
        )
        fp_payload = {
            "allow_member_invites": allow_member_invites,
            "allow_member_mention_all": allow_member_mention_all,
            "chat": chat_ref.to_dict(),
            "description": description,
            "history_visibility": vis_enum.value if vis_enum else None,
            "title": clean_title,
        }

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            q = self._qualifier.qualify_chat_member_caller(
                uow, caller=caller, chat_ref=chat_ref
            )
            self._guard.require_can_update_chat(chat=q.chat, actor=q.member)
            assert isinstance(q.chat, GroupChat)
            updated_chat = dataclasses.replace(
                q.chat,
                title=clean_title if clean_title is not None else q.chat.title,
                description=(
                    description if description is not None else q.chat.description
                ),
                history_visibility=vis_enum or q.chat.history_visibility,
                allow_member_invites=(
                    allow_member_invites
                    if allow_member_invites is not None
                    else q.chat.allow_member_invites
                ),
                allow_member_mention_all=(
                    allow_member_mention_all
                    if allow_member_mention_all is not None
                    else q.chat.allow_member_mention_all
                ),
            )
            final_chat, _ = ChatEventAppender.append_audit(
                uow,
                chat=updated_chat,
                event_type="chat_updated",
                actor_key=caller.actor_key,
                actor_member_id=q.member.member_id,
                payload={
                    "allow_member_invites": updated_chat.allow_member_invites,
                    "allow_member_mention_all": updated_chat.allow_member_mention_all,
                    "description": updated_chat.description,
                    "history_visibility": updated_chat.history_visibility.value,
                    "title": updated_chat.title,
                },
                now_ms=t_now,
            )
            assert isinstance(final_chat, GroupChat)
            return {
                "chat": NamedEntityRef.of(
                    final_chat.title, final_chat.chat_id, entity_kind="chat"
                ).to_dict(),
                "profile": {
                    "description": final_chat.description,
                    "title": final_chat.title,
                },
                "settings": {
                    "allow_member_invites": final_chat.allow_member_invites,
                    "allow_member_mention_all": final_chat.allow_member_mention_all,
                    "history_visibility": final_chat.history_visibility.value,
                },
            }

        receipt, _ = self._idempotency.execute(
            caller=caller,
            command_name="chat_manage:update",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
            required_tool="chat_manage:update",
        )
        return receipt


class DeleteChatHandler:
    """`chat_manage:delete`: GroupChat OWNER ONLY; cascades bindings, invitations, outbox, and isolated blobs."""

    def __init__(
        self,
        *,
        tx: TransactionManager,
        ids: IdGeneratorPort,
        idempotency: IdempotencyExecutor,
        qualifier: EntityQualifier,
        guard: ChatPermissionGuard,
        blobs: BlobStorePort,
    ) -> None:
        self._tx = tx
        self._ids = ids
        self._idempotency = idempotency
        self._qualifier = qualifier
        self._guard = guard
        self._blobs = blobs

    def handle(
        self,
        *,
        caller: CallerContext,
        operation_id: str,
        chat_ref: NamedEntityRef,
    ) -> dict[str, Any]:
        caller.require_tool("chat_manage:delete")
        parse_entity_id(chat_ref.id, entity_kind="chat")
        fp_payload = {"chat": chat_ref.to_dict()}
        blobs_to_delete: list[str] = []

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            q = self._qualifier.qualify_chat_member_caller(
                uow, caller=caller, chat_ref=chat_ref
            )
            self._guard.require_can_delete_chat(chat=q.chat, actor=q.member)

            require_chat_transition(q.chat.status, ChatStatus.DELETING)
            deleting_chat = dataclasses.replace(q.chat, status=ChatStatus.DELETING)
            chat_after_req, req_seq = ChatEventAppender.append_audit(
                uow,
                chat=deleting_chat,
                event_type="chat_deleting",
                actor_key=caller.actor_key,
                actor_member_id=q.member.member_id,
                payload={
                    "chat_id": format_entity_id(q.chat.chat_id, entity_kind="chat")
                },
                now_ms=t_now,
            )

            uow.invitations.cancel_all_pending_for_chat(
                chat_id=q.chat.chat_id,
                settled_event_sequence=req_seq,
                reason="chat_deleted",
                now_ms=t_now,
            )
            active_states = uow.delivery_states.list_active_for_chat(
                chat_id=q.chat.chat_id
            )
            for st in active_states:
                released = dataclasses.replace(
                    st,
                    binding_status=MemberDeliveryBindingStatus.RELEASED,
                    version=st.version + 1,
                    updated_at_ms=t_now,
                    released_at_ms=t_now,
                )
                uow.delivery_states.update(released, expected_version=st.version)

            uow.delivery_tasks.cancel_pending_for_chat(
                chat_id=q.chat.chat_id,
                reason="chat_deleted",
                now_ms=t_now,
            )

            for att in uow.attachments.list_by_chat(chat_id=q.chat.chat_id):
                if att.status is not AttachmentStatus.DELETED:
                    deleted_att = dataclasses.replace(
                        att,
                        status=AttachmentStatus.DELETED,
                        version=att.version + 1,
                        updated_at_ms=t_now,
                    )
                    uow.attachments.update(deleted_att, expected_version=att.version)
                    blobs_to_delete.append(att.blob_locator)

            require_chat_transition(chat_after_req.status, ChatStatus.DELETED)
            deleted_chat = dataclasses.replace(
                chat_after_req, status=ChatStatus.DELETED
            )
            _, _ = ChatEventAppender.append_audit(
                uow,
                chat=deleted_chat,
                event_type="chat_deleted",
                actor_key=caller.actor_key,
                actor_member_id=q.member.member_id,
                payload={
                    "chat_id": format_entity_id(q.chat.chat_id, entity_kind="chat")
                },
                now_ms=t_now,
            )
            return {
                "chat": NamedEntityRef.of(
                    q.chat.title, q.chat.chat_id, entity_kind="chat"
                ).to_dict(),
                "status": ChatStatus.DELETED.value,
            }

        receipt, replayed = self._idempotency.execute(
            caller=caller,
            command_name="chat_manage:delete",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
            required_tool="chat_manage:delete",
        )
        if not replayed and blobs_to_delete:
            for locator in blobs_to_delete:
                try:
                    self._blobs.delete(locator)
                except Exception:
                    with self._tx.write() as cleanup_uow:
                        cleanup_uow.attachments.enqueue_blob_cleanup(
                            cleanup_id=self._ids.next_id(),
                            blob_locator=locator,
                            reason="chat_delete_blob_cleanup",
                            now_ms=now_ms(),
                        )
        return receipt


class ControlPlaneGroupGovernanceHandler:
    """Control-Plane emergency governance for GroupChats ONLY (owner recovery / dissolve; DirectChat -> 404)."""

    def __init__(
        self,
        *,
        tx: TransactionManager,
        ids: IdGeneratorPort,
        idempotency: IdempotencyExecutor,
        blobs: BlobStorePort,
    ) -> None:
        self._tx = tx
        self._ids = ids
        self._idempotency = idempotency
        self._blobs = blobs

    @staticmethod
    def _require_group_governance_auth(caller: ControlActor) -> None:
        if not isinstance(caller, (LocalConsoleContext, OperatorContext)):
            raise PermissionDeniedError(
                "Emergency group governance requires Control Plane console or operator authorization."
            )

    def emergency_transfer_owner(
        self,
        *,
        caller: ControlActor,
        operation_id: str,
        chat_id: int,
        target_member_id: int,
    ) -> dict[str, Any]:
        self._require_group_governance_auth(caller)
        fp_payload = {
            "chat_id": format_entity_id(chat_id, entity_kind="chat"),
            "target_member_id": format_entity_id(
                target_member_id, entity_kind="member"
            ),
        }

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            chat = uow.chats.get_by_id(chat_id)
            if (
                chat is None
                or chat.chat_kind is not ChatKind.GROUP
                or chat.status is ChatStatus.DELETED
            ):
                raise NotFoundError(
                    f"GroupChat id '{format_entity_id(chat_id, entity_kind='chat')}' was not found."
                )
            chat.require_active()
            members = uow.members.list_by_chat(chat_id=chat.chat_id, active_only=True)
            target = next((m for m in members if m.member_id == target_member_id), None)
            if target is None:
                raise NotFoundError(
                    f"Active member id '{format_entity_id(target_member_id, entity_kind='member')}' was not found in group."
                )
            current_owner = next(
                (m for m in members if m.role is MemberRole.OWNER), None
            )
            if (
                current_owner is not None
                and current_owner.member_id == target.member_id
            ):
                raise ConflictError("Target member is already the group owner.")

            updated_chat, promoted = transfer_group_ownership_in_tx(
                uow,
                chat=chat,
                current_owner=current_owner,
                target=target,
                actor_key=caller.actor_key,
                actor_member_id=None,
                event_type="emergency_owner_transferred",
                extra_payload={"emergency_control_plane_actor": caller.actor_key},
                t_now=t_now,
            )
            return {
                "can_speak": promoted.can_speak,
                "chat": NamedEntityRef.of(
                    updated_chat.title, updated_chat.chat_id, entity_kind="chat"
                ).to_dict(),
                "new_owner": NamedEntityRef.of(
                    promoted.display_name, promoted.member_id, entity_kind="member"
                ).to_dict(),
            }

        receipt, _ = self._idempotency.execute(
            caller=caller,
            command_name="control_group_emergency_transfer_owner",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
        )
        return receipt

    def emergency_dissolve_group(
        self,
        *,
        caller: ControlActor,
        operation_id: str,
        chat_id: int,
    ) -> dict[str, Any]:
        self._require_group_governance_auth(caller)
        fp_payload = {"chat_id": format_entity_id(chat_id, entity_kind="chat")}
        blobs_to_delete: list[str] = []

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            chat = uow.chats.get_by_id(chat_id)
            if (
                chat is None
                or chat.chat_kind is not ChatKind.GROUP
                or chat.status is ChatStatus.DELETED
            ):
                raise NotFoundError(
                    f"GroupChat id '{format_entity_id(chat_id, entity_kind='chat')}' was not found."
                )
            chat.require_active()
            require_chat_transition(chat.status, ChatStatus.DELETING)
            deleting_chat = dataclasses.replace(chat, status=ChatStatus.DELETING)
            chat_after_req, req_seq = ChatEventAppender.append_audit(
                uow,
                chat=deleting_chat,
                event_type="chat_deleting",
                actor_key=caller.actor_key,
                actor_member_id=None,
                payload={
                    "chat_id": format_entity_id(chat.chat_id, entity_kind="chat"),
                    "emergency_control_plane_actor": caller.actor_key,
                },
                now_ms=t_now,
            )
            uow.invitations.cancel_all_pending_for_chat(
                chat_id=chat.chat_id,
                settled_event_sequence=req_seq,
                reason="chat_deleted",
                now_ms=t_now,
            )
            for st in uow.delivery_states.list_active_for_chat(chat_id=chat.chat_id):
                uow.delivery_states.update(
                    dataclasses.replace(
                        st,
                        binding_status=MemberDeliveryBindingStatus.RELEASED,
                        version=st.version + 1,
                        updated_at_ms=t_now,
                        released_at_ms=t_now,
                    ),
                    expected_version=st.version,
                )
            uow.delivery_tasks.cancel_pending_for_chat(
                chat_id=chat.chat_id, reason="chat_deleted", now_ms=t_now
            )
            for att in uow.attachments.list_by_chat(chat_id=chat.chat_id):
                if att.status is not AttachmentStatus.DELETED:
                    uow.attachments.update(
                        dataclasses.replace(
                            att,
                            status=AttachmentStatus.DELETED,
                            version=att.version + 1,
                            updated_at_ms=t_now,
                        ),
                        expected_version=att.version,
                    )
                    blobs_to_delete.append(att.blob_locator)
            require_chat_transition(chat_after_req.status, ChatStatus.DELETED)
            deleted_chat = dataclasses.replace(
                chat_after_req, status=ChatStatus.DELETED
            )
            ChatEventAppender.append_audit(
                uow,
                chat=deleted_chat,
                event_type="emergency_dissolved",
                actor_key=caller.actor_key,
                actor_member_id=None,
                payload={
                    "chat_id": format_entity_id(chat.chat_id, entity_kind="chat"),
                    "emergency_control_plane_actor": caller.actor_key,
                },
                now_ms=t_now,
            )
            return {
                "chat": NamedEntityRef.of(
                    chat.title, chat.chat_id, entity_kind="chat"
                ).to_dict(),
                "status": ChatStatus.DELETED.value,
            }

        receipt, replayed = self._idempotency.execute(
            caller=caller,
            command_name="control_group_emergency_dissolve",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
        )
        if not replayed and blobs_to_delete:
            for locator in blobs_to_delete:
                try:
                    self._blobs.delete(locator)
                except Exception:
                    with self._tx.write() as cleanup_uow:
                        cleanup_uow.attachments.enqueue_blob_cleanup(
                            cleanup_id=self._ids.next_id(),
                            blob_locator=locator,
                            reason="emergency_dissolve_blob_cleanup",
                            now_ms=now_ms(),
                        )
        return receipt
