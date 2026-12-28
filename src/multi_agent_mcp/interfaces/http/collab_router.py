"""Collaboration REST Router & Continuous-Auth Signal SSE (`/api/v1/collaboration/*`, `/collaboration/agents/self`, `/chats/*`, `/invitations/*`, `/events/stream`)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from functools import partial
from typing import Any, Literal

from anyio import from_thread
from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from multi_agent_mcp.application.chat.handlers import InitialMemberInput
from multi_agent_mcp.application.common.caller import CallerContext
from multi_agent_mcp.application.messaging.handlers import InlineAttachmentInput
from multi_agent_mcp.application.registry.handlers import _UNSET
from multi_agent_mcp.bootstrap.container import ApplicationContainer
from multi_agent_mcp.domain.canonical import (
    canonical_json_str,
    format_entity_id,
    parse_entity_id,
)
from multi_agent_mcp.domain.errors import DomainError, ValidationError
from multi_agent_mcp.domain.model.chat import ChatKind, MemberStatus, NotificationMode
from multi_agent_mcp.domain.model.collaboration import (
    collaboration_subject,
    execution_environment,
)
from multi_agent_mcp.domain.model.common import NamedEntityRef
from multi_agent_mcp.interfaces.http.event_broker import UiEventBroker, UiSignalEvent
from multi_agent_mcp.interfaces.workspace_selection import WorkspaceSelectionSchema


class _CollabNamedRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    id: str

    def to_domain(self) -> NamedEntityRef:
        return NamedEntityRef(name=self.name, id=self.id)


class _InstantiationBody(BaseModel):
    project_ids: list[str] = Field(default_factory=list)
    model_config = ConfigDict(extra="forbid", strict=True)
    operation_id: str
    environment: _CollabNamedRef
    name: str
    workspace: WorkspaceSelectionSchema | None = None
    model: str
    role_description: str = ""
    initial_prompt: str = ""
    additional_workspaces: list[WorkspaceSelectionSchema] | None = None
    expected_workspaces_version: int | None = None
    permission_mode: str | None = None
    effort: str | None = None
    sandbox: bool | None = None

    @field_validator("workspace")
    @classmethod
    def validate_explicit_workspace(
        cls, value: WorkspaceSelectionSchema | None
    ) -> WorkspaceSelectionSchema:
        if value is None:
            raise ValueError(
                "Omit workspace to use the default, or provide a selection object."
            )
        return value


class _SubmitApprovalRequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str
    kind: Literal["register_agent", "add_workspace", "import_conversation"]
    environment: _CollabNamedRef | None = None
    payload: dict[str, Any]


class _CancelApprovalRequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str


class _InitialMemberBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent: _CollabNamedRef
    notification_mode: (
        Literal["all_messages", "mentions_only", "manual_only"] | None
    ) = None
    member_prompt: str = ""
    invite_message: str = ""

    def to_input(self) -> InitialMemberInput:
        return InitialMemberInput(
            session_ref=collaboration_subject(self.agent.to_domain()),
            notification_mode=(
                NotificationMode(self.notification_mode)
                if self.notification_mode is not None
                else None
            ),
            member_prompt=self.member_prompt,
            invite_message=self.invite_message,
        )


class _CreateChatBody(BaseModel):
    project_ids: list[str] = Field(default_factory=list)
    model_config = ConfigDict(extra="forbid")
    operation_id: str
    chat_kind: Literal["direct", "group"]
    initial_members: list[_InitialMemberBody] = []
    title: str | None = None
    description: str = ""
    history_visibility: Literal["all", "since_join"] | None = None
    allow_member_invites: bool = False
    allow_member_mention_all: bool = False
    creator_notification_mode: (
        Literal["all_messages", "mentions_only", "manual_only"] | None
    ) = None


class _UpdateChatBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str
    name: str
    title: str | None = None
    description: str | None = None
    history_visibility: Literal["all", "since_join"] | None = None
    allow_member_invites: bool | None = None
    allow_member_mention_all: bool | None = None


class _DeleteChatBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str
    name: str


class _InlineAttachmentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    filename: str
    mime_type: str | None = None
    content_text: str | None = None
    content_base64: str | None = None

    def to_input(self) -> InlineAttachmentInput:
        return InlineAttachmentInput(
            filename=self.filename,
            mime_type=self.mime_type,
            content_text=self.content_text,
            content_base64=self.content_base64,
        )


class _SendMessageBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str
    name: str
    text: str | None = None
    reply_to_message_id: str | None = None
    attachments: list[_InlineAttachmentBody] | None = None
    delivery_timing: Literal["next", "later"] = "next"


class _ProjectDeltaBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str
    add_project_ids: list[str] = Field(default_factory=list)
    remove_project_ids: list[str] = Field(default_factory=list)


class _ChatProjectsBody(_ProjectDeltaBody):
    name: str


class _UpdateSelfProfileBody(_ProjectDeltaBody):
    name: str | None = None
    role_description: str | None = None
    workspace_root: str | None = None
    model: str | None = None


class _UpdateSelfMemberBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str
    name: str
    notification_mode: Literal["all_messages", "mentions_only", "manual_only"]


class _LeaveChatBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str
    name: str


class _ManageMemberBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str
    chat_name: str
    member_name: str
    action: Literal["update_member", "remove"]
    role: Literal["owner"] | None = None
    can_speak: bool | None = None


class _SendInvitationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str
    chat_name: str
    target_agent: _CollabNamedRef
    suggested_notification_mode: Literal[
        "all_messages", "mentions_only", "manual_only"
    ] = "mentions_only"
    member_prompt: str = ""
    invite_message: str = ""


class _RespondInvitationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str
    chat: _CollabNamedRef
    decision: Literal["accept", "reject"]
    notification_mode: (
        Literal["all_messages", "mentions_only", "manual_only"] | None
    ) = None
    reason: str | None = None


class _CancelInvitationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str
    chat: _CollabNamedRef
    reason: str | None = None


def build_collab_router(
    container: ApplicationContainer,
    event_broker: UiEventBroker,
    *,
    sse_heartbeat_seconds: float = 10.0,
) -> APIRouter:
    """Thin Collaboration REST router accepting strictly AgentSession `mam1.` AccessTickets."""
    router = APIRouter(prefix="/api/v1")

    def _auth(request: Request) -> CallerContext:
        return container.authenticator.authenticate(
            request.headers.get("authorization")
        )

    def _is_group_chat(chat_id: int) -> bool:
        with container.tx.read() as uow:
            return uow.chats.get_chat_kind(chat_id) is ChatKind.GROUP

    def _is_control_observable_chat(chat_id: int) -> bool:
        if container.policy.allow_control_plane_direct_chat_audit:
            return True
        return _is_group_chat(chat_id)

    # --- Peer Discovery, Managed Environments, Read-Only Models & Autonomous Requests ---

    @router.get("/collaboration/projects")
    def list_projects(
        request: Request,
        keyword: str | None = None,
        after_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        return {
            "ok": True,
            **container.collaboration_projects.list_projects(
                caller=_auth(request), keyword=keyword, after_id=after_id, limit=limit
            ),
        }

    @router.get("/collaboration/agents")
    def list_agents(
        request: Request,
        keyword: str | None = None,
        project_id: str | None = None,
        after_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        return {
            "ok": True,
            **from_thread.run(
                partial(
                    container.list_sessions.handle,
                    caller=_auth(request),
                    keyword=keyword,
                    project_id=project_id,
                    after_id=after_id,
                    limit=limit,
                )
            ),
        }

    @router.get("/collaboration/environments")
    def available_environments(
        request: Request,
        keyword: str | None = None,
        after_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        data = container.instantiation.list_environments(
            caller=_auth(request), keyword=keyword, after_id=after_id, limit=limit
        )
        return {"ok": True, **data}

    @router.get("/collaboration/environments/{environment_id}/models")
    def read_agent_models(
        request: Request,
        environment_id: str,
        name: str,
    ) -> dict[str, Any]:
        data = container.model_catalog.read_for_caller(
            caller=_auth(request),
            agent_ref=execution_environment(
                NamedEntityRef(name=name, id=environment_id)
            ),
        )
        return {"ok": True, **data}

    @router.post("/collaboration/instances")
    def instantiate(request: Request, body: _InstantiationBody) -> dict[str, Any]:
        data = container.instantiation.instantiate(
            project_ids=body.project_ids,
            caller=_auth(request),
            operation_id=body.operation_id,
            agent_ref=execution_environment(body.environment.to_domain()),
            name=body.name,
            workspace=body.workspace.to_domain()
            if body.workspace is not None
            else None,
            model=body.model,
            description=body.role_description,
            initial_prompt=body.initial_prompt,
            additional_workspaces=[
                w.to_domain() for w in body.additional_workspaces or ()
            ],
            expected_workspaces_version=body.expected_workspaces_version,
            permission_mode=body.permission_mode,
            effort=body.effort,
            sandbox=body.sandbox,
        )
        return {"ok": True, **data}

    @router.post("/collaboration/requests")
    def submit_approval_request(
        request: Request, body: _SubmitApprovalRequestBody
    ) -> dict[str, Any]:
        caller = _auth(request)
        if body.kind == "register_agent":
            if body.environment is not None:
                raise ValidationError(
                    "environment must be omitted for register_agent requests."
                )
            draft = dict(body.payload)
            if "max_live_sessions" in draft:
                raise ValidationError(
                    "Unknown environment parameter. Use max_live_agents."
                )
            if "max_live_agents" in draft:
                draft["max_live_sessions"] = draft.pop("max_live_agents")
            res = container.submit_approval.submit_register_agent(
                caller=caller,
                operation_id=body.operation_id,
                payload=draft,
            )
            return {"ok": True, **res}
        if body.environment is None:
            raise ValidationError(f"environment is required for {body.kind} requests.")
        submit = (
            container.submit_approval.submit_import_conversation
            if body.kind == "import_conversation"
            else container.submit_approval.submit_add_workspace
        )
        res = submit(
            caller=caller,
            operation_id=body.operation_id,
            target_agent_ref=execution_environment(body.environment.to_domain()),
            payload=body.payload,
        )
        return {"ok": True, **res}

    @router.get("/collaboration/requests")
    def list_my_approval_requests(
        request: Request,
        request_id: str | None = None,
        status: Literal["pending", "approved", "rejected", "cancelled", "expired"]
        | None = None,
        after_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        return {
            "ok": True,
            **container.list_my_approvals.handle(
                caller=_auth(request),
                request_id=request_id,
                status=status,
                after_id=after_id,
                limit=limit,
            ),
        }

    @router.post("/collaboration/requests/{request_id}/cancel")
    def cancel_my_approval_request(
        request: Request,
        request_id: str,
        body: _CancelApprovalRequestBody,
    ) -> dict[str, Any]:
        return {
            "ok": True,
            **container.cancel_approval.handle(
                caller=_auth(request),
                operation_id=body.operation_id,
                request_id=request_id,
            ),
        }

    # --- Self Session Identity ---

    @router.get("/collaboration/agents/self")
    def get_self_session(request: Request) -> dict[str, Any]:
        caller = _auth(request)
        return {"ok": True, **container.get_self_session.handle(caller=caller)}

    @router.patch("/collaboration/agents/self")
    def update_self_profile(
        request: Request, body: _UpdateSelfProfileBody
    ) -> dict[str, Any]:
        caller = _auth(request)
        name_arg: Any = body.name if "name" in body.model_fields_set else _UNSET
        desc_arg: Any = (
            body.role_description
            if "role_description" in body.model_fields_set
            else _UNSET
        )
        ws_arg: Any = (
            body.workspace_root if "workspace_root" in body.model_fields_set else _UNSET
        )
        model_arg: Any = body.model if "model" in body.model_fields_set else _UNSET
        res = container.update_self_profile.handle(
            caller=caller,
            operation_id=body.operation_id,
            add_project_ids=body.add_project_ids,
            remove_project_ids=body.remove_project_ids,
            name=name_arg,
            description=desc_arg,
            workspace_root=ws_arg,
            model=model_arg,
        )
        return {"ok": True, **res}

    # --- Chats ---

    @router.get("/chats")
    def list_chats(
        request: Request,
        chat_kind: Literal["direct", "group"] | None = None,
        keyword: str | None = None,
        project_id: str | None = None,
        after_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        caller = _auth(request)
        return {
            "ok": True,
            **container.list_chats.handle(
                caller=caller,
                chat_kind=chat_kind,
                keyword=keyword,
                project_id=project_id,
                after_id=after_id,
                limit=limit,
            ),
        }

    @router.post("/chats")
    def create_chat(request: Request, body: _CreateChatBody) -> dict[str, Any]:
        caller = _auth(request)
        res = container.create_chat.handle(
            project_ids=body.project_ids,
            caller=caller,
            operation_id=body.operation_id,
            chat_kind=body.chat_kind,
            initial_members=[m.to_input() for m in body.initial_members],
            title=body.title,
            description=body.description,
            history_visibility=body.history_visibility,
            allow_member_invites=body.allow_member_invites,
            allow_member_mention_all=body.allow_member_mention_all,
            creator_notification_mode=body.creator_notification_mode,
        )
        return {"ok": True, **res}

    @router.post("/chats/{chat_id}/projects")
    def update_chat_projects(
        request: Request, chat_id: str, body: _ChatProjectsBody
    ) -> dict[str, Any]:
        return {
            "ok": True,
            **container.collaboration_projects.update_chat(
                caller=_auth(request),
                operation_id=body.operation_id,
                chat_ref=NamedEntityRef(id=chat_id, name=body.name),
                add_project_ids=body.add_project_ids,
                remove_project_ids=body.remove_project_ids,
            ),
        }

    @router.get("/chats/{chat_id}")
    def get_chat_detail(
        request: Request,
        chat_id: str,
        name: str,
    ) -> dict[str, Any]:
        caller = _auth(request)
        return {
            "ok": True,
            **container.get_chat_detail.handle(
                caller=caller,
                chat_ref=NamedEntityRef(name=name, id=chat_id),
            ),
        }

    @router.patch("/chats/{chat_id}")
    def update_chat(
        request: Request, chat_id: str, body: _UpdateChatBody
    ) -> dict[str, Any]:
        caller = _auth(request)
        res = container.update_chat.handle(
            caller=caller,
            operation_id=body.operation_id,
            chat_ref=NamedEntityRef(name=body.name, id=chat_id),
            title=body.title,
            description=body.description,
            history_visibility=body.history_visibility,
            allow_member_invites=body.allow_member_invites,
            allow_member_mention_all=body.allow_member_mention_all,
        )
        chat_int = parse_entity_id(chat_id, entity_kind="chat")
        event_broker.publish_chat_updated(chat_int)
        if _is_control_observable_chat(chat_int):
            event_broker.publish_workspace_group_updated(chat_int)
        if _is_group_chat(chat_int):
            event_broker.publish_directory_updated(chat_id=chat_int)
        return {"ok": True, **res}

    @router.delete("/chats/{chat_id}")
    def delete_chat(
        request: Request, chat_id: str, body: _DeleteChatBody
    ) -> dict[str, Any]:
        caller = _auth(request)
        res = container.delete_chat.handle(
            caller=caller,
            operation_id=body.operation_id,
            chat_ref=NamedEntityRef(name=body.name, id=chat_id),
        )
        chat_int = parse_entity_id(chat_id, entity_kind="chat")
        if _is_control_observable_chat(chat_int):
            event_broker.publish_workspace_group_updated(chat_int)
        if _is_group_chat(chat_int):
            event_broker.publish_directory_updated(chat_id=chat_int)
        return {"ok": True, **res}

    # --- Messages & Explicit Read Progress ---

    @router.get("/chats/{chat_id}/messages")
    def read_history(
        request: Request,
        chat_id: str,
        name: str,
        limit: int = 20,
        unread_only: bool = False,
        before_message_id: str | None = None,
        after_message_id: str | None = None,
        through_message_id: str | None = None,
        sender_name: str | None = None,
        keyword: str | None = None,
    ) -> dict[str, Any]:
        caller = _auth(request)
        return {
            "ok": True,
            **container.read_history.handle(
                caller=caller,
                chat_ref=NamedEntityRef(name=name, id=chat_id),
                limit=limit,
                unread_only=unread_only,
                before_message_id=before_message_id,
                after_message_id=after_message_id,
                through_message_id=through_message_id,
                sender_name=sender_name,
                keyword=keyword,
            ),
        }

    @router.get("/messages/{message_id}")
    def read_single_message(request: Request, message_id: str) -> dict[str, Any]:
        caller = _auth(request)
        return {
            "ok": True,
            **container.read_history.handle(caller=caller, message_id=message_id),
        }

    @router.post("/chats/{chat_id}/messages")
    def send_message(
        request: Request, chat_id: str, body: _SendMessageBody
    ) -> dict[str, Any]:
        caller = _auth(request)
        res = container.send_message.handle(
            caller=caller,
            operation_id=body.operation_id,
            chat_ref=NamedEntityRef(name=body.name, id=chat_id),
            text=body.text,
            reply_to_message_id=body.reply_to_message_id,
            attachments=[a.to_input() for a in body.attachments]
            if body.attachments is not None
            else None,
            delivery_timing=body.delivery_timing,
        )
        chat_int = parse_entity_id(chat_id, entity_kind="chat")
        event_broker.publish_chat_updated(chat_int)
        if _is_control_observable_chat(chat_int):
            event_broker.publish_delivery_updated(chat_int)
            event_broker.publish_workspace_group_updated(chat_int)
        return {"ok": True, **res}

    # --- Attachments (read-only; uploads are inline on POST /chats/{chat_id}/messages) ---

    @router.get("/messages/{message_id}/attachments/{attachment_id}")
    def read_attachment(
        request: Request,
        message_id: str,
        attachment_id: str,
        mode: Literal["auto", "text", "base64", "metadata_only"] = "auto",
    ) -> dict[str, Any]:
        caller = _auth(request)
        return {
            "ok": True,
            **container.read_attachment.handle(
                caller=caller,
                message_id=message_id,
                attachment_id=attachment_id,
                mode=mode,
            ),
        }

    # --- Membership ---

    @router.patch("/chats/{chat_id}/members/self")
    def update_self_member(
        request: Request, chat_id: str, body: _UpdateSelfMemberBody
    ) -> dict[str, Any]:
        caller = _auth(request)
        res = container.update_self_member.handle(
            caller=caller,
            operation_id=body.operation_id,
            chat_ref=NamedEntityRef(name=body.name, id=chat_id),
            notification_mode=body.notification_mode,
        )
        chat_int = parse_entity_id(chat_id, entity_kind="chat")
        event_broker.publish_chat_updated(chat_int)
        return {"ok": True, **res}

    @router.post("/chats/{chat_id}/members/leave")
    def leave_chat(
        request: Request, chat_id: str, body: _LeaveChatBody
    ) -> dict[str, Any]:
        caller = _auth(request)
        res = container.leave_chat.handle(
            caller=caller,
            operation_id=body.operation_id,
            chat_ref=NamedEntityRef(name=body.name, id=chat_id),
        )
        chat_int = parse_entity_id(chat_id, entity_kind="chat")
        event_broker.publish_chat_updated(chat_int)
        if _is_control_observable_chat(chat_int):
            event_broker.publish_workspace_group_updated(chat_int)
        if _is_group_chat(chat_int):
            event_broker.publish_directory_updated(chat_id=chat_int)
        return {"ok": True, **res}

    @router.post("/chats/{chat_id}/members/{member_id}/manage")
    def manage_member(
        request: Request,
        chat_id: str,
        member_id: str,
        body: _ManageMemberBody,
    ) -> dict[str, Any]:
        caller = _auth(request)
        chat_ref = NamedEntityRef(name=body.chat_name, id=chat_id)
        member_ref = NamedEntityRef(name=body.member_name, id=member_id)
        if body.action == "update_member":
            res = container.update_member.handle(
                caller=caller,
                operation_id=body.operation_id,
                chat_ref=chat_ref,
                member_ref=member_ref,
                role=body.role,
                can_speak=body.can_speak,
            )
        else:
            res = container.remove_member.handle(
                caller=caller,
                operation_id=body.operation_id,
                chat_ref=chat_ref,
                member_ref=member_ref,
            )
        chat_int = parse_entity_id(chat_id, entity_kind="chat")
        event_broker.publish_chat_updated(chat_int)
        if _is_control_observable_chat(chat_int):
            event_broker.publish_workspace_group_updated(chat_int)
            if body.action == "remove":
                event_broker.publish_directory_updated(chat_id=chat_int)
        return {"ok": True, **res}

    # --- Invitations ---

    @router.get("/invitations")
    def list_invitations(
        request: Request,
        chat_id: str | None = None,
        chat_name: str | None = None,
        status: Literal["pending", "accepted", "rejected", "cancelled"] | None = None,
        after_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        caller = _auth(request)
        chat_ref = (
            NamedEntityRef(name=chat_name, id=chat_id)
            if chat_id is not None and chat_name is not None
            else None
        )
        return {
            "ok": True,
            **container.list_invitations.handle(
                caller=caller,
                chat_ref=chat_ref,
                status=status,
                after_id=after_id,
                limit=limit,
            ),
        }

    @router.post("/chats/{chat_id}/invitations")
    def send_invitation(
        request: Request, chat_id: str, body: _SendInvitationBody
    ) -> dict[str, Any]:
        caller = _auth(request)
        res = container.send_invitation.handle(
            caller=caller,
            operation_id=body.operation_id,
            chat_ref=NamedEntityRef(name=body.chat_name, id=chat_id),
            target_session_ref=collaboration_subject(body.target_agent.to_domain()),
            suggested_notification_mode=body.suggested_notification_mode,
            member_prompt=body.member_prompt,
            invite_message=body.invite_message,
        )
        chat_int = parse_entity_id(chat_id, entity_kind="chat")
        event_broker.publish_invitation_updated(
            chat_id=chat_int,
            target_agent_id=res["invitation"].get("target_agent", {}).get("id"),
        )
        if _is_control_observable_chat(chat_int):
            event_broker.publish_delivery_updated(chat_int)
            event_broker.publish_workspace_group_updated(chat_int)
        return {"ok": True, **res}

    @router.post("/invitations/{invitation_id}/respond")
    def respond_invitation(
        request: Request, invitation_id: str, body: _RespondInvitationBody
    ) -> dict[str, Any]:
        caller = _auth(request)
        res = container.respond_invitation.handle(
            caller=caller,
            operation_id=body.operation_id,
            chat_ref=body.chat.to_domain(),
            invitation_id=invitation_id,
            decision=body.decision,
            notification_mode=body.notification_mode,
            reason=body.reason,
        )
        chat_int = parse_entity_id(body.chat.id, entity_kind="chat")
        event_broker.publish_invitation_updated(
            chat_id=chat_int,
            target_agent_id=format_entity_id(
                caller.session.session_id, entity_kind="agent"
            ),
        )
        event_broker.publish_chat_updated(chat_int)
        if _is_control_observable_chat(chat_int):
            event_broker.publish_directory_updated(chat_id=chat_int)
            event_broker.publish_workspace_group_updated(chat_int)
        return {"ok": True, **res}

    @router.post("/invitations/{invitation_id}/cancel")
    def cancel_invitation(
        request: Request, invitation_id: str, body: _CancelInvitationBody
    ) -> dict[str, Any]:
        caller = _auth(request)
        res = container.cancel_invitation.handle(
            caller=caller,
            operation_id=body.operation_id,
            chat_ref=body.chat.to_domain(),
            invitation_id=invitation_id,
            reason=body.reason,
        )
        chat_int = parse_entity_id(body.chat.id, entity_kind="chat")
        event_broker.publish_invitation_updated(
            chat_id=chat_int,
            target_agent_id=res["invitation"].get("target_agent", {}).get("id"),
        )
        if _is_control_observable_chat(chat_int):
            event_broker.publish_workspace_group_updated(chat_int)
        return {"ok": True, **res}

    # --- Signal-Only Collaboration SSE with Continuous SQLite Re-Auth ---

    def _is_active_chat_member(chat_id: int, live_caller: CallerContext) -> bool:
        with container.tx.read() as uow:
            m = uow.members.get_by_principal(
                chat_id=chat_id, principal=live_caller.principal
            )
            return m is not None and m.status is MemberStatus.ACTIVE

    def _should_forward(ev: UiSignalEvent, live_caller: CallerContext) -> bool:
        if ev.event_type == "session_invalidated":
            return ev.revoked_ticket_id == live_caller.ticket.ticket_id
        if ev.event_type == "directory_updated":
            if ev.chat_id is None:
                return True
            return _is_active_chat_member(ev.chat_id, live_caller)
        if ev.event_type == "invitation_updated":
            if ev.target_agent_id == format_entity_id(
                live_caller.session.session_id, entity_kind="agent"
            ):
                return True
            if ev.chat_id is not None and _is_active_chat_member(
                ev.chat_id, live_caller
            ):
                return True
            return False
        if ev.event_type == "chat_updated":
            return ev.chat_id is not None and _is_active_chat_member(
                ev.chat_id, live_caller
            )
        return False

    @router.get("/events/stream")
    async def events_stream(request: Request) -> StreamingResponse:
        initial_caller = _auth(request)
        ticket_id = initial_caller.ticket.ticket_id
        sub_id, queue = event_broker.subscribe()

        async def _generator() -> AsyncIterator[str]:
            try:
                yield f"event: connected\ndata: {json.dumps({'ok': True})}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        ev = await asyncio.wait_for(
                            queue.get(), timeout=sse_heartbeat_seconds
                        )
                    except TimeoutError:
                        try:
                            container.authenticator.authenticate_by_ticket_id(ticket_id)
                        except DomainError:
                            yield f"event: session_invalidated\ndata: {canonical_json_str({'type': 'session_invalidated'})}\n\n"
                            break
                        yield ": keepalive\n\n"
                        continue

                    if ev.event_type == "server_shutdown":
                        break

                    try:
                        live_caller = container.authenticator.authenticate_by_ticket_id(
                            ticket_id
                        )
                    except DomainError:
                        yield f"event: session_invalidated\ndata: {canonical_json_str({'type': 'session_invalidated'})}\n\n"
                        break

                    if ev.event_type == "session_invalidated":
                        if ev.revoked_ticket_id == ticket_id:
                            yield f"event: session_invalidated\ndata: {canonical_json_str(ev.to_wire_dict())}\n\n"
                            break
                        continue

                    if _should_forward(ev, live_caller):
                        yield f"event: {ev.event_type}\ndata: {canonical_json_str(ev.to_wire_dict())}\n\n"
            finally:
                event_broker.unsubscribe(sub_id)

        return StreamingResponse(
            _generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-store",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    return router
