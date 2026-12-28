"""Control Plane REST API, Dual-Layer Agent Auth, Approvals, Operators, Audit, Control SSE, and Collab Router Composition."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from functools import partial
from typing import Any, Literal

from anyio import from_thread
from fastapi import APIRouter, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from multi_agent_mcp.application.common.caller import (
    CallerContext,
    ControlActor,
    EnrollmentCallerContext,
    LocalConsoleContext,
    OperatorContext,
    revalidate_live_operator,
)
from multi_agent_mcp.application.registry.handlers import (
    serialize_session,
    serialize_ticket_metadata,
)
from multi_agent_mcp.application.registry.lease_stream_registry import LeaseWaiterHub
from multi_agent_mcp.application.registry.operator_handlers import (
    serialize_operator_credential,
)
from multi_agent_mcp.application.registry.project_handlers import ProjectSelection
from multi_agent_mcp.bootstrap.container import ApplicationContainer
from multi_agent_mcp.domain.canonical import (
    canonical_json_str,
    compute_enrollment_identity_key_sha256,
    format_entity_id,
    now_ms,
    parse_entity_id,
)
from multi_agent_mcp.domain.diagnostics import sanitize_diagnostic_text
from multi_agent_mcp.domain.errors import (
    ConflictError,
    DomainError,
    DomainErrorCode,
    NotFoundError,
    ValidationError,
)
from multi_agent_mcp.domain.model.chat import ChatKind, ChatStatus
from multi_agent_mcp.domain.model.common import NamedEntityRef
from multi_agent_mcp.domain.model.delivery import ChatWakeupState, DeliveryStatus
from multi_agent_mcp.domain.model.project import (
    ProjectScope,
    parse_directory_id,
    parse_project_ids,
)
from multi_agent_mcp.domain.model.runtime_interaction import InteractionKind
from multi_agent_mcp.domain.model.ticket import TicketStatus
from multi_agent_mcp.interfaces.http.collab_router import build_collab_router
from multi_agent_mcp.interfaces.http.event_broker import UiEventBroker, UiSignalEvent
from multi_agent_mcp.interfaces.http.lease_stream_asgi import LeaseStreamAsgiResponse


def _http_status_for_error(code: DomainErrorCode) -> int:
    if code in {
        DomainErrorCode.AUTHENTICATION_REQUIRED,
        DomainErrorCode.TICKET_INVALID,
        DomainErrorCode.TICKET_REVOKED,
        DomainErrorCode.TICKET_EXPIRED,
        DomainErrorCode.ENROLLMENT_TOKEN_INVALID,
        DomainErrorCode.ENROLLMENT_TOKEN_NOT_FOR_MCP,
        DomainErrorCode.CONSOLE_TOKEN_NOT_FOR_COLLABORATION,
        DomainErrorCode.OPERATOR_CREDENTIAL_INVALID,
        DomainErrorCode.OPERATOR_CREDENTIAL_REVOKED,
    }:
        return 401
    if code in {
        DomainErrorCode.PERMISSION_DENIED,
        DomainErrorCode.TOOL_NOT_AUTHORIZED,
        DomainErrorCode.SPEAKING_REVOKED,
        DomainErrorCode.DIRECT_CHAT_OPERATION_NOT_ALLOWED,
        DomainErrorCode.SESSION_NOT_DISCOVERABLE,
        DomainErrorCode.DIRECT_CHAT_PRIVACY_PROTECTED,
        DomainErrorCode.OPERATOR_TOKEN_NOT_FOR_COLLABORATION,
    }:
        return 403
    if code in {
        DomainErrorCode.NOT_FOUND,
        DomainErrorCode.ATTACHMENT_UNAVAILABLE,
    }:
        return 404
    if code in {
        DomainErrorCode.CONFLICT,
        DomainErrorCode.COMMAND_CONFLICT,
        DomainErrorCode.INVALID_STATE_TRANSITION,
        DomainErrorCode.SESSION_ALREADY_IN_CHAT,
        DomainErrorCode.INVITATION_ALREADY_PENDING,
        DomainErrorCode.SESSION_LEASE_ACTIVE,
        DomainErrorCode.AGENT_LIVE_SESSIONS_FULL,
        DomainErrorCode.LEASE_STREAM_REQUIRED,
        DomainErrorCode.SERVER_INSTANCE_LOCKED,
        DomainErrorCode.RESUME_CREDENTIAL_REQUIRED,
        DomainErrorCode.CONVERSATION_BINDING_MISMATCH,
        DomainErrorCode.APPROVAL_NOT_PENDING,
        DomainErrorCode.APPROVAL_EXPIRED,
        DomainErrorCode.DUPLICATE_PENDING_APPROVAL,
        DomainErrorCode.APPROVAL_DIGEST_MISMATCH,
        DomainErrorCode.TARGET_AGENT_VERSION_CONFLICT,
        DomainErrorCode.MANAGED_EXECUTION_UNAVAILABLE,
        DomainErrorCode.INTERACTION_CHANNEL_UNAVAILABLE,
        DomainErrorCode.INTERACTION_NOT_PENDING,
        DomainErrorCode.INTERACTION_CAPACITY_EXCEEDED,
        DomainErrorCode.TURN_CANCELLED,
    }:
        return 409
    if code is DomainErrorCode.INTERACTION_EXPIRED:
        return 410
    if code is DomainErrorCode.INTERACTION_UNSUPPORTED:
        return 422
    if code in {
        DomainErrorCode.SESSION_NAME_REQUIRED,
        DomainErrorCode.AMBIGUOUS_MENTION,
        DomainErrorCode.INVALID_ARGUMENT,
        DomainErrorCode.NAME_ID_MISMATCH,
        DomainErrorCode.BINARY_ATTACHMENT,
        DomainErrorCode.ENVELOPE_BUDGET_EXCEEDED,
    }:
        return 400
    if code in {
        DomainErrorCode.RUNTIME_BUSY,
        DomainErrorCode.SERVICE_SHUTTING_DOWN,
    }:
        return 503
    if code in {
        DomainErrorCode.DRIVER_ERROR,
        DomainErrorCode.DELIVERY_OUTCOME_UNKNOWN,
    }:
        return 502
    return 500


def _project_scope(
    mode: Literal["all", "unassigned", "project"], project_id: str | None
) -> ProjectScope:
    return ProjectScope(
        mode,
        parse_directory_id(project_id, "project") if project_id is not None else None,
    )


def _selection_ids(ids: list[str], kind: Literal["session", "chat"]) -> tuple[int, ...]:
    return tuple(sorted({parse_directory_id(raw, kind) for raw in ids}))


class _MemberChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    member_id: str
    joined_after_sequence: int


class _ProjectItems(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    operation_id: str
    session_ids: list[str] = Field(default_factory=list)
    chat_ids: list[str] = Field(default_factory=list)
    members: list[_MemberChoice] = Field(default_factory=list)

    def selection(self) -> ProjectSelection:
        return ProjectSelection(
            chat_ids=_selection_ids(self.chat_ids, "chat"),
            session_ids=_selection_ids(self.session_ids, "session"),
            members=tuple(
                sorted(
                    {
                        (
                            parse_directory_id(m.member_id, "member"),
                            m.joined_after_sequence,
                        )
                        for m in self.members
                    }
                )
            ),
        )


class _CreateProject(_ProjectItems):
    name: str


class _ChangeMemberships(_ProjectItems):
    add_project_ids: list[str] = Field(default_factory=list)
    remove_project_ids: list[str] = Field(default_factory=list)


class _ProjectVersion(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    operation_id: str
    expected_version: int


class _RenameProject(_ProjectVersion):
    name: str


class _NamedRefBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    id: str

    def to_domain(self) -> NamedEntityRef:
        return NamedEntityRef(name=self.name, id=self.id)


class _RegisterAgentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str
    name: str
    description: str = ""
    wakeup_mode: str = "pull_only"
    transport: dict[str, Any] | None = None
    driver_kind: str | None = None
    driver_config: dict[str, Any] | None = None
    launch_spec: dict[str, Any] | None = None
    mcp_callback: dict[str, Any] | None = None
    workspaces: list[dict[str, Any]] | None = None
    allowed_permission_modes: list[str] | None = None
    default_model: str | None = None
    max_live_sessions: int | None = None


class _UpdateAgentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str
    name: str
    new_name: str | None = None
    description: str | None = None
    transport: dict[str, Any] | None = None
    driver_config: dict[str, Any] | None = None
    launch_spec: dict[str, Any] | None = None
    mcp_callback: dict[str, Any] | None = None
    workspaces: list[dict[str, Any]] | None = None
    allowed_permission_modes: list[str] | None = None
    default_model: str | None = None
    clear_default_model: bool = False
    max_live_sessions: int | None = None


class _SetAgentStatusBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str
    name: str
    status: str


class _DeleteNamedEntityBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str
    name: str


class _CreateSessionBody(BaseModel):
    project_ids: list[str] = Field(default_factory=list)
    model_config = ConfigDict(extra="forbid")
    operation_id: str
    agent: _NamedRefBody
    name: str
    description: str = ""
    initial_prompt: str = ""
    discoverable: bool = False
    workspace_name: str | None = None
    workspace_root: str | None = None
    additional_workspaces: list[str] | None = None
    model: str | None = None
    runtime_config: dict[str, Any] | None = None


class _ImportConversationBody(_CreateSessionBody):
    workspace_revision: str | None = None
    external_session_id: str
    adopt_session_id: str | None = None


class _UpdateSessionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str
    name: str
    new_name: str | None = None
    description: str | None = None
    discoverable: bool | None = None
    status: str | None = None
    workspace_root: str | None = None
    additional_workspaces: list[str] | None = None
    model: str | None = None
    clear_model: bool = False
    runtime_config: dict[str, Any] | None = None


class _IssueTicketBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str
    target_session: _NamedRefBody
    ttl_seconds: int | None = None


class _OperationOnlyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str


class _CreateOperatorBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str
    name: str


class _IssueEnrollmentTokenBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str
    agent_name: str
    label: str
    default_discoverable: bool = True
    lease_ttl_seconds: int = 180
    ticket_ttl_seconds: int = 1800
    ttl_seconds: int | None = None


class _UpdateEnrollmentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str
    label: str | None = None
    default_discoverable: bool | None = None
    lease_ttl_seconds: int | None = None
    ticket_ttl_seconds: int | None = None


class _RotateEnrollmentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str
    revoke_active_tickets: bool = True


class _AgentLeaseStreamBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str
    bridge_instance_id: str
    session_mode: Literal["ephemeral", "conversation", "persistent", "workspace"]
    host_namespace: str | None = None
    client_identity_key: str | None = None
    session_name: str | None = None
    role_description: str = ""
    initial_prompt: str = ""
    workspace_root: str | None = None
    model: str | None = None
    resume_session_id: str | None = None
    resume_secret: str | None = None
    enroll_claim_secret: str | None = None
    wait_timeout_ms: int = 1000


class _AgentAckEnrollBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str
    lease_id: str
    resume_secret: str


class _AgentRenewBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str
    lease_id: str
    resume_secret: str
    lease_seq: int
    lease_challenge: str
    rotate_ticket: bool = False


class _AgentReleaseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str
    lease_id: str
    resume_secret: str


class _AgentVerifyResumeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str
    resume_secret: str
    session_mode: Literal["conversation", "persistent", "workspace"]
    host_namespace: str
    client_identity_key: str


class _ControlVerifyResumeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    resume_secret: str
    session_mode: Literal["conversation", "persistent", "workspace"]
    host_namespace: str
    client_identity_key: str


class _SubmitRuntimeInteractionResponseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str
    expected_version: int
    response: dict[str, Any]


class _NativeConnectionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    port: int = Field(strict=True, ge=1, le=65535)
    secret: SecretStr = Field(min_length=1, max_length=4096)


class _ResetSessionResumeSecretBody(BaseModel):
    link_enrollment_id: str | None = None
    model_config = ConfigDict(extra="forbid")
    operation_id: str
    verify_host_namespace: str | None = None
    verify_client_identity_key: str | None = None


class _ProbeApprovalDraftBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    draft_payload: dict[str, Any]


class _ApproveRequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str
    expected_original_sha256: str
    final_payload: dict[str, Any]
    expected_final_sha256: str
    expected_target_agent_version: int | None = None
    decision_reason: str | None = None
    refresh_models_after_approve: bool = False


class _RejectRequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str
    reason: str


class _EmergencyTransferOwnerBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str
    target_member_id: str


def _parse_sanitized_last_error(
    raw_last_error: str | None, *, secret_values: Any
) -> dict[str, Any] | None:
    if not raw_last_error:
        return None
    try:
        parsed = json.loads(raw_last_error)
        if isinstance(parsed, dict) and "summary" in parsed and "code" in parsed:
            return parsed
    except json.JSONDecodeError:
        pass
    return {
        "code": "delivery_error",
        "diagnostic_id": None,
        "retryable": False,
        "stage": "delivery",
        "summary": sanitize_diagnostic_text(
            raw_last_error, secret_values=secret_values
        ),
    }


def _control_capabilities_summary(
    *,
    allow_direct_chat_audit: bool = True,
    can_respond_runtime_interactions: bool = False,
    runtime_interaction_channel_available: bool = False,
) -> dict[str, bool]:
    return {
        "can_inspect_conversations": True,
        "can_inspect_private_history": True,
        "can_list_agents": True,
        "can_manage_agents": True,
        "can_manage_approvals": True,
        "can_manage_operators": True,
        "can_manage_projects": True,
        "can_manage_sessions": True,
        "can_manage_tickets": True,
        "can_observe_direct_chats": allow_direct_chat_audit,
        "can_observe_groups": True,
        "can_operate_runtime": True,
        "can_recover_session_identity": True,
        "can_respond_runtime_interactions": can_respond_runtime_interactions,
        "can_use_chats": False,
        "runtime_interaction_channel_available": runtime_interaction_channel_available,
    }


def _session_capabilities_summary() -> dict[str, bool]:
    return {
        "can_inspect_conversations": False,
        "can_inspect_private_history": False,
        "can_list_agents": False,
        "can_manage_agents": False,
        "can_manage_approvals": False,
        "can_manage_operators": False,
        "can_manage_projects": False,
        "can_manage_sessions": False,
        "can_manage_tickets": False,
        "can_observe_direct_chats": False,
        "can_observe_groups": False,
        "can_operate_runtime": False,
        "can_recover_session_identity": False,
        "can_respond_runtime_interactions": False,
        "can_use_chats": True,
        "runtime_interaction_channel_available": False,
    }


def build_control_plane_app(
    container: ApplicationContainer,
    *,
    sse_heartbeat_seconds: float = 10.0,
    mcp_server: Any = None,
) -> FastAPI:
    from multi_agent_mcp import __version__
    from multi_agent_mcp.interfaces.mcp.server import (
        compute_mcp_catalog_version,
        create_multi_agent_mcp_server,
        project_mcp_tools,
    )

    app = FastAPI(title="Multi-Agent MCP Control Plane", version=__version__)
    catalog_mcp = (
        mcp_server
        if mcp_server is not None
        else create_multi_agent_mcp_server(container)
    )
    catalog_version = compute_mcp_catalog_version(catalog_mcp)

    event_broker = container.ui_event_broker
    if not isinstance(event_broker, UiEventBroker):
        event_broker = UiEventBroker()
    container.bind_ui_event_broker(event_broker)

    def _is_group_chat(chat_id: int) -> bool:
        try:
            with container.tx.read() as uow:
                return uow.chats.get_chat_kind(chat_id) is ChatKind.GROUP
        except Exception:
            return False

    def _is_control_observable_chat(chat_id: int) -> bool:
        if container.policy.allow_control_plane_direct_chat_audit:
            return True
        return _is_group_chat(chat_id)

    if container.delivery_orchestrator is not None:

        def _on_delivery_signal(chat_id: int | None) -> None:
            if chat_id is None:
                event_broker.publish_delivery_updated(None)
                return
            if _is_control_observable_chat(chat_id):
                event_broker.publish_delivery_updated(chat_id)
                event_broker.publish_workspace_group_updated(chat_id)

        container.delivery_orchestrator.bind_delivery_signal_listener(
            _on_delivery_signal
        )

    app.state.event_broker = event_broker

    @app.exception_handler(RequestValidationError)
    async def _handle_request_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        _ = request
        # Strip raw user inputs from validation errors so private answers/tokens never echo back.
        sanitized_errors = [
            {
                "loc": list(e.get("loc", ())),
                "msg": str(e.get("msg", "Invalid input")),
                "type": str(e.get("type", "validation_error")),
            }
            for e in exc.errors()
        ]
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": DomainErrorCode.INVALID_ARGUMENT.value,
                    "details": {"errors": sanitized_errors},
                    "message": "Invalid request payload.",
                },
                "ok": False,
            },
        )

    @app.exception_handler(DomainError)
    async def _handle_domain_error(request: Request, exc: DomainError) -> JSONResponse:
        status_code = _http_status_for_error(exc.code)
        if exc.code is DomainErrorCode.INVALID_ARGUMENT and request.url.path.startswith(
            "/api/v1/control/runtime-interactions"
        ):
            status_code = 422
        err_obj: dict[str, Any] = {
            "code": exc.code.value,
            "message": sanitize_diagnostic_text(
                str(exc),
                secret_values=container.settings.secret_references.values(),
            ),
        }
        if exc.details is not None:
            err_obj["details"] = exc.details
        return JSONResponse(
            status_code=status_code,
            content={
                "error": err_obj,
                "ok": False,
            },
        )

    def _auth_control(request: Request) -> ControlActor:
        return container.authenticator.authenticate_control_plane(
            request.headers.get("authorization")
        )

    def _auth_enrollment(request: Request) -> EnrollmentCallerContext:
        return container.enrollment_authenticator.authenticate(
            request.headers.get("authorization")
        )

    router = APIRouter(prefix="/api/v1")

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {"ok": True, "service": "multi-agent-mcp"}

    # --- Identity & Capability Introspection (`mac1.` local_console, `mao1.` operator, or `mam1.` agent_session) ---

    @router.get("/auth/me")
    def auth_me(request: Request) -> dict[str, Any]:
        actor = container.authenticator.authenticate_any_me(
            request.headers.get("authorization")
        )
        if isinstance(actor, LocalConsoleContext):
            return {
                "actor": actor.actor_key,
                "auth_mode": "local_console",
                "capabilities": _control_capabilities_summary(
                    allow_direct_chat_audit=container.policy.allow_control_plane_direct_chat_audit,
                    can_respond_runtime_interactions=container.runtime_interactions.can_actor_respond(
                        actor
                    ),
                    runtime_interaction_channel_available=container.runtime_interactions.is_channel_available(),
                ),
                "ok": True,
                "operator": None,
                "principal": None,
                "principal_kind": "local_console",
                "ticket": None,
            }
        if isinstance(actor, OperatorContext):
            return {
                "actor": actor.actor_key,
                "auth_mode": "operator",
                "capabilities": _control_capabilities_summary(
                    allow_direct_chat_audit=container.policy.allow_control_plane_direct_chat_audit,
                    can_respond_runtime_interactions=container.runtime_interactions.can_actor_respond(
                        actor
                    ),
                    runtime_interaction_channel_available=container.runtime_interactions.is_channel_available(),
                ),
                "ok": True,
                "operator": serialize_operator_credential(actor.credential),
                "principal": None,
                "principal_kind": "operator",
                "ticket": None,
            }
        assert isinstance(actor, CallerContext)
        return {
            "actor": actor.actor_key,
            "auth_mode": "agent_session",
            "capabilities": _session_capabilities_summary(),
            "expires_at_ms": actor.ticket.expires_at_ms,
            "ok": True,
            "operator": None,
            "principal": actor.principal.key,
            "principal_kind": actor.principal.kind.value,
            "ticket": serialize_ticket_metadata(actor.ticket),
        }

    # --- System Info & Read-Only Runtime Metadata (secret key NAMES only, NEVER values!) ---

    @router.get("/system/info")
    def system_info(request: Request) -> dict[str, Any]:
        _auth_control(request)
        s = container.settings
        p = container.policy
        mcp_only = getattr(app.state, "mcp_only_server", None)
        drv_caps: dict[str, dict[str, Any]] = {}
        for dk in container.driver_registry.list_registered_kinds():
            drv = container.driver_registry.get(dk)
            if drv is not None:
                drv_caps[dk.value] = {
                    "interaction_kinds": sorted(
                        k.value for k in drv.capabilities.interaction_kinds
                    ),
                    "supports_managed_execution": drv.capabilities.supports_managed_execution,
                    "supports_mid_turn_input": drv.capabilities.supports_mid_turn_input,
                    "supports_model_listing": drv.capabilities.supports_model_listing,
                }
        return {
            "driver_capabilities": drv_caps,
            "mcp_only_port": getattr(mcp_only, "port", None),
            "ok": True,
            "policy_summary": {
                "allow_control_plane_direct_chat_audit": p.allow_control_plane_direct_chat_audit,
                "allow_remote_operator_runtime_interactions": p.allow_remote_operator_runtime_interactions,
                "allowed_http_callback_hosts": list(p.allowed_http_callback_hosts),
                "allowed_launch_executables": list(p.allowed_launch_executables),
                "allowed_mcp_callback_urls": list(p.allowed_mcp_callback_urls),
                "allowed_ssh_hosts": list(p.allowed_ssh_hosts),
                "allowed_workspace_roots": list(p.allowed_workspace_roots),
                "approval_request_ttl_hours": p.approval_request_ttl_hours,
                "delivery_lease_ms": p.delivery_lease_ms,
                "delivery_page_max_chars": p.delivery_page_max_chars,
                "max_agent_wakeups_per_window": p.max_agent_wakeups_per_window,
                "max_in_flight_inputs_per_session": p.max_in_flight_inputs_per_session,
                "require_https_for_non_loopback_direct_url": p.require_https_for_non_loopback_direct_url,
                "runtime_idle_ttl_seconds": p.runtime_idle_ttl_seconds,
                "runtime_interaction_wait_timeout_seconds": p.runtime_interaction_wait_timeout_seconds,
                "runtime_ticket_refresh_margin_seconds": p.runtime_ticket_refresh_margin_seconds,
                "runtime_ticket_ttl_seconds": p.runtime_ticket_ttl_seconds,
                "wakeup_cooldown_seconds": p.wakeup_cooldown_seconds,
                "wakeup_guard_enabled": p.wakeup_guard_enabled,
                "wakeup_window_seconds": p.wakeup_window_seconds,
            },
            "public_mcp_url": s.public_mcp_url,
            "registered_drivers": sorted(drv_caps.keys()),
            "runtime_interaction_channel_available": container.runtime_interactions.is_channel_available(),
            "secret_reference_names": sorted(s.secret_references.keys()),
            "service_modes": {
                "delivery_orchestrator_enabled": s.enable_delivery_orchestrator,
                "managed_runtime_enabled": s.enable_managed_runtime,
            },
        }

    # --- RegisteredAgent Control Endpoints ---

    @router.post("/agents")
    def register_agent(request: Request, body: _RegisterAgentBody) -> dict[str, Any]:
        caller = _auth_control(request)
        res = container.register_agent.handle(
            caller=caller,
            operation_id=body.operation_id,
            name=body.name,
            description=body.description,
            wakeup_mode=body.wakeup_mode,
            transport=body.transport,
            driver_kind=body.driver_kind,
            driver_config=body.driver_config,
            launch_spec=body.launch_spec,
            mcp_callback=body.mcp_callback,
            workspaces=body.workspaces,
            allowed_permission_modes=body.allowed_permission_modes,
            default_model=body.default_model,
            max_live_sessions=body.max_live_sessions,
        )
        event_broker.publish_directory_updated()
        return {"ok": True, **res}

    @router.get("/agents")
    def list_agents(
        request: Request,
        include_disabled: bool = False,
        keyword: str | None = None,
        after_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        return {
            "ok": True,
            **container.list_agents.handle(
                caller=caller,
                include_disabled=include_disabled,
                keyword=keyword,
                after_id=after_id,
                limit=limit,
            ),
        }

    @router.patch("/agents/{agent_id}")
    def update_agent(
        request: Request, agent_id: str, body: _UpdateAgentBody
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        res = container.update_agent.handle(
            caller=caller,
            operation_id=body.operation_id,
            agent_ref=NamedEntityRef(name=body.name, id=agent_id),
            name=body.new_name,
            description=body.description,
            transport=body.transport,
            driver_config=body.driver_config,
            launch_spec=body.launch_spec,
            mcp_callback=body.mcp_callback,
            workspaces=body.workspaces,
            allowed_permission_modes=body.allowed_permission_modes,
            default_model=body.default_model,
            clear_default_model=body.clear_default_model,
            max_live_sessions=body.max_live_sessions,
        )
        event_broker.publish_directory_updated()
        return {"ok": True, **res}

    @router.post("/agents/{agent_id}/status")
    def set_agent_status(
        request: Request, agent_id: str, body: _SetAgentStatusBody
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        res = container.set_agent_status.handle(
            caller=caller,
            operation_id=body.operation_id,
            agent_ref=NamedEntityRef(name=body.name, id=agent_id),
            status=body.status,
        )
        event_broker.publish_directory_updated()
        return {"ok": True, **res}

    @router.delete("/agents/{agent_id}")
    def delete_agent(
        request: Request, agent_id: str, body: _DeleteNamedEntityBody
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        res = container.delete_agent.handle(
            caller=caller,
            operation_id=body.operation_id,
            agent_ref=NamedEntityRef(name=body.name, id=agent_id),
        )
        for tid in res.get("deleted_ticket_ids") or []:
            event_broker.publish_ticket_revoked(str(tid))
        for cid in res.get("cancelled_invitation_chat_ids") or []:
            c_int = parse_entity_id(str(cid), entity_kind="chat")
            event_broker.publish_invitation_updated(chat_id=c_int)
            if _is_group_chat(c_int):
                event_broker.publish_workspace_group_updated(c_int)
        event_broker.publish_directory_updated()
        return {"ok": True, **res}

    @router.post("/agents/{agent_id}/probe")
    async def probe_agent(request: Request, agent_id: str) -> dict[str, Any]:
        caller = _auth_control(request)
        return {
            "ok": True,
            **(
                await container.probe_agent_runtime.handle(
                    caller=caller,
                    agent_id=parse_entity_id(agent_id, entity_kind="agent"),
                )
            ),
        }

    @router.post("/agents/{agent_id}/models/refresh")
    async def refresh_agent_models(request: Request, agent_id: str) -> dict[str, Any]:
        caller = _auth_control(request)
        res = await container.model_catalog.refresh(
            caller=caller,
            agent_id=parse_entity_id(agent_id, entity_kind="agent"),
        )
        event_broker.publish_directory_updated()
        return {"ok": True, **res}

    # --- Control Plane Approvals (`/api/v1/control/approvals*`) ---

    @router.get("/control/approvals")
    def list_control_approvals(
        request: Request,
        status: Literal["pending", "approved", "rejected", "cancelled", "expired"]
        | None = None,
        kind: Literal["register_agent", "add_workspace", "import_conversation"]
        | None = None,
        after_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        return {
            "ok": True,
            **container.list_control_approvals.handle(
                caller=caller,
                status=status,
                kind=kind,
                after_id=after_id,
                limit=limit,
            ),
        }

    @router.get("/control/approvals/{request_id}")
    def get_control_approval_detail(
        request: Request, request_id: str
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        return {
            "ok": True,
            **container.get_control_approval_detail.handle(
                caller=caller,
                request_id=request_id,
            ),
        }

    @router.post("/control/approvals/{request_id}/probe-draft")
    async def probe_control_approval_draft(
        request: Request,
        request_id: str,
        body: _ProbeApprovalDraftBody,
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        return {
            "ok": True,
            **(
                await container.probe_approval_draft.handle(
                    caller=caller,
                    request_id=request_id,
                    draft_payload=body.draft_payload,
                )
            ),
        }

    @router.post("/control/approvals/{request_id}/approve")
    async def approve_control_request(
        request: Request,
        request_id: str,
        body: _ApproveRequestBody,
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        res = await container.approve_request.handle(
            caller=caller,
            operation_id=body.operation_id,
            request_id=request_id,
            expected_original_sha256=body.expected_original_sha256,
            final_payload=body.final_payload,
            expected_final_sha256=body.expected_final_sha256,
            expected_target_agent_version=body.expected_target_agent_version,
            decision_reason=body.decision_reason,
            refresh_models_after_approve=body.refresh_models_after_approve,
        )
        event_broker.publish_directory_updated()
        return {"ok": True, **res}

    @router.post("/control/approvals/{request_id}/reject")
    def reject_control_request(
        request: Request,
        request_id: str,
        body: _RejectRequestBody,
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        res = container.reject_request.handle(
            caller=caller,
            operation_id=body.operation_id,
            request_id=request_id,
            reason=body.reason,
        )
        return {"ok": True, **res}

    # --- Control Plane Persistent Operator Credentials (`mao1.`) ---

    @router.post("/control/operators")
    def create_operator(request: Request, body: _CreateOperatorBody) -> dict[str, Any]:
        caller = _auth_control(request)
        return {
            "ok": True,
            **container.create_operator.handle(
                caller=caller,
                operation_id=body.operation_id,
                name=body.name,
            ),
        }

    @router.get("/control/operators")
    def list_operators(
        request: Request,
        status: Literal["active", "revoked"] | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        return {
            "ok": True,
            **container.list_operators.handle(
                caller=caller,
                status=status,
                limit=limit,
            ),
        }

    @router.post("/control/operators/{credential_id}/revoke")
    def revoke_operator(
        request: Request,
        credential_id: str,
        body: _OperationOnlyBody,
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        return {
            "ok": True,
            **container.revoke_operator.handle(
                caller=caller,
                operation_id=body.operation_id,
                credential_id=credential_id,
            ),
        }

    # --- Agent Enrollment Token (`mae1.`) Control Endpoints ---

    @router.post("/agents/{agent_id}/enrollment-tokens")
    def issue_enrollment_token(
        request: Request, agent_id: str, body: _IssueEnrollmentTokenBody
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        res = container.issue_enrollment_token.handle(
            caller=caller,
            operation_id=body.operation_id,
            agent_ref=NamedEntityRef(name=body.agent_name, id=agent_id),
            label=body.label,
            default_discoverable=body.default_discoverable,
            lease_ttl_seconds=body.lease_ttl_seconds,
            ticket_ttl_seconds=body.ticket_ttl_seconds,
            ttl_seconds=body.ttl_seconds,
        )
        event_broker.publish_directory_updated()
        return {"ok": True, **res}

    @router.get("/enrollment-tokens")
    def list_enrollment_tokens(
        request: Request,
        agent_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        return {
            "ok": True,
            **container.list_enrollment_tokens.handle(
                caller=caller,
                agent_id=agent_id,
                status=status,
                limit=limit,
            ),
        }

    @router.patch("/enrollment-tokens/{enrollment_id}")
    def update_enrollment_token(
        request: Request, enrollment_id: str, body: _UpdateEnrollmentBody
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        res = container.update_enrollment_token.handle(
            caller=caller,
            operation_id=body.operation_id,
            enrollment_id=enrollment_id,
            label=body.label,
            default_discoverable=body.default_discoverable,
            lease_ttl_seconds=body.lease_ttl_seconds,
            ticket_ttl_seconds=body.ticket_ttl_seconds,
        )
        event_broker.publish_directory_updated()
        return {"ok": True, **res}

    @router.post("/enrollment-tokens/{enrollment_id}/rotate")
    def rotate_enrollment_token(
        request: Request, enrollment_id: str, body: _RotateEnrollmentBody
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        res = container.rotate_enrollment_token.handle(
            caller=caller,
            operation_id=body.operation_id,
            enrollment_id=enrollment_id,
            revoke_active_tickets=body.revoke_active_tickets,
        )
        evicted = res.pop("evicted_lease_ids", [])
        if evicted:
            container.lease_stream_registry.evict_leases(
                evicted, reason="enrollment_token_rotated"
            )
            container.lease_waiter_hub.wake_all()
        for tid in res.get("revoked_ticket_ids") or []:
            event_broker.publish_ticket_revoked(str(tid))
        event_broker.publish_directory_updated()
        return {"ok": True, **res}

    @router.post("/enrollment-tokens/{enrollment_id}/revoke")
    def revoke_enrollment_token(
        request: Request, enrollment_id: str, body: _OperationOnlyBody
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        res = container.revoke_enrollment_token.handle(
            caller=caller,
            operation_id=body.operation_id,
            enrollment_id=enrollment_id,
        )
        evicted = res.pop("evicted_lease_ids", [])
        if evicted:
            container.lease_stream_registry.evict_leases(
                evicted, reason="enrollment_token_revoked"
            )
            container.lease_waiter_hub.wake_all()
        for tid in res.get("revoked_ticket_ids") or []:
            event_broker.publish_ticket_revoked(str(tid))
        event_broker.publish_directory_updated()
        return {"ok": True, **res}

    @router.delete("/enrollment-tokens/{enrollment_id}")
    def delete_enrollment_token(
        request: Request, enrollment_id: str, body: _OperationOnlyBody
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        res = container.delete_enrollment_token.handle(
            caller=caller,
            operation_id=body.operation_id,
            enrollment_id=enrollment_id,
        )
        evicted = res.pop("evicted_lease_ids", [])
        if evicted:
            container.lease_stream_registry.evict_leases(
                evicted, reason="enrollment_token_deleted"
            )
            container.lease_waiter_hub.wake_all()
        for tid in res.get("revoked_ticket_ids") or []:
            event_broker.publish_ticket_revoked(str(tid))
        event_broker.publish_directory_updated()
        return {"ok": True, **res}

    # --- Runtime Agent Enrollment Auth Plane (`/api/v1/agent-auth/*`, strictly `mae1.` Bearer) ---

    @router.get("/agent-auth/tools")
    def agent_auth_tools(request: Request) -> dict[str, Any]:
        """Read-only uniform 8-tool MCP catalog projection for `mae1.` (0 sessions, 0 leases, 0 quota)."""
        caller = _auth_enrollment(request)
        return {
            "catalog_version": catalog_version,
            "enrollment_id": caller.enrollment.enrollment_id,
            "enrollment_version": caller.enrollment.version,
            "ok": True,
            "tools": project_mcp_tools(catalog_mcp),
        }

    @router.post("/agent-auth/lease-stream")
    async def agent_auth_lease_stream(
        request: Request, body: _AgentLeaseStreamBody
    ) -> Response:
        """Single authoritative HTTP Streaming lease protocol."""
        if container.lease_stream_registry.is_shutting_down():
            raise ConflictError(
                "Service is shutting down and not accepting new lease streams.",
                code=DomainErrorCode.SERVICE_SHUTTING_DOWN,
            )

        caller = _auth_enrollment(request)
        loop = asyncio.get_running_loop()
        container.lease_stream_registry.bind_event_loop(loop)
        container.lease_waiter_hub.bind_event_loop(loop)

        waiter_keys: list[tuple[Any, ...]] = []
        if body.resume_session_id is not None:
            try:
                waiter_keys.append(
                    LeaseWaiterHub.session_key(
                        parse_entity_id(body.resume_session_id, entity_kind="session")
                    )
                )
            except DomainError:
                pass
        if (
            body.session_mode != "ephemeral"
            and body.host_namespace is not None
            and body.client_identity_key is not None
        ):
            try:
                key_sha = compute_enrollment_identity_key_sha256(
                    enrollment_id=caller.enrollment.enrollment_id,
                    session_mode=body.session_mode,
                    host_namespace=body.host_namespace,
                    client_identity_key=body.client_identity_key,
                )
                waiter_keys.append(
                    LeaseWaiterHub.identity_key(
                        caller.enrollment.enrollment_id, key_sha
                    )
                )
            except DomainError:
                pass

        clamped_wait_ms = max(
            0,
            min(
                int(body.wait_timeout_ms),
                int(container.settings.lease_stream_max_wait_ms),
            ),
        )
        deadline = time.monotonic() + (clamped_wait_ms / 1000.0)

        def _sync_enroll() -> dict[str, Any]:
            return container.enroll_agent_session.handle(
                caller=caller,
                request_id=body.request_id,
                bridge_instance_id=body.bridge_instance_id,
                session_mode=body.session_mode,
                host_namespace=body.host_namespace,
                client_identity_key=body.client_identity_key,
                session_name=body.session_name,
                description=body.role_description,
                initial_prompt=body.initial_prompt,
                workspace_root=body.workspace_root,
                model=body.model,
                resume_session_id=body.resume_session_id,
                resume_secret=body.resume_secret,
                enroll_claim_secret=body.enroll_claim_secret,
            )

        def _release_orphan_sync(sid_int: int, lid: str) -> None:
            try:
                rel = container.release_lease_on_disconnect(
                    session_id=sid_int, lease_id=lid
                )
                if rel.get("released") is True:
                    container.lease_waiter_hub.notify(
                        session_id=sid_int,
                        enrollment_id=rel.get("enrollment_id"),
                        identity_key_sha256=rel.get("identity_key_sha256"),
                    )
                    for tid in rel.get("revoked_ticket_ids") or []:
                        event_broker.publish_ticket_revoked(str(tid))
                    event_broker.publish_directory_updated()
            except Exception:
                pass

        async def _enroll_cancel_safe() -> dict[str, Any]:
            fut = loop.run_in_executor(None, _sync_enroll)
            try:
                return await asyncio.shield(fut)
            except asyncio.CancelledError:

                def _on_late_done(done_fut: asyncio.Future[dict[str, Any]]) -> None:
                    if done_fut.cancelled():
                        return
                    try:
                        committed = done_fut.result()
                    except BaseException:
                        return
                    sid_int = committed.get("session_id_int")
                    lid = committed.get("lease_id")
                    if isinstance(sid_int, int) and isinstance(lid, str):
                        loop.run_in_executor(None, _release_orphan_sync, sid_int, lid)

                fut.add_done_callback(_on_late_done)
                raise

        wait_ev, unsubscribe = container.lease_waiter_hub.subscribe(waiter_keys)
        enroll_result: dict[str, Any] | None = None
        try:
            final_attempt_done = False
            while True:
                if container.lease_stream_registry.is_shutting_down():
                    raise ConflictError(
                        "Service is shutting down and not accepting new lease streams.",
                        code=DomainErrorCode.SERVICE_SHUTTING_DOWN,
                    )
                wait_ev.clear()
                try:
                    enroll_result = await _enroll_cancel_safe()
                    break
                except ConflictError as exc:
                    # ONLY wait on same-session handover (`SESSION_LEASE_ACTIVE`);
                    # `AGENT_LIVE_SESSIONS_FULL` fails fast with HTTP 409 immediately!
                    if exc.code is not DomainErrorCode.SESSION_LEASE_ACTIVE:
                        raise
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or final_attempt_done:
                        raise
                    if await request.is_disconnected():
                        return Response(status_code=499)
                    try:
                        await asyncio.wait_for(
                            wait_ev.wait(), timeout=min(remaining, 0.2)
                        )
                    except TimeoutError:
                        if deadline - time.monotonic() <= 0:
                            final_attempt_done = True
                        continue
        finally:
            unsubscribe()

        assert enroll_result is not None
        sid_int = int(enroll_result["session_id_int"])
        lid = str(enroll_result["lease_id"])
        enr_id = str(enroll_result["enrollment_id"])
        key_sha_val = enroll_result.get("identity_key_sha256")
        lease_ttl_sec = int(enroll_result["lease_ttl_seconds"])
        configured_hb = float(
            container.settings.lease_stream_heartbeat_interval_seconds
        )
        effective_hb = min(configured_hb, max(0.05, float(lease_ttl_sec) / 4.0))

        def _on_released(rel: dict[str, Any]) -> None:
            for tid in rel.get("revoked_ticket_ids") or []:
                event_broker.publish_ticket_revoked(str(tid))
            event_broker.publish_directory_updated()

        response_obj: LeaseStreamAsgiResponse | None = None
        try:
            active_stream = container.lease_stream_registry.register(
                lease_id=lid,
                session_id=sid_int,
                enrollment_id=enr_id,
                identity_key_sha256=(
                    str(key_sha_val) if isinstance(key_sha_val, str) else None
                ),
                lease_expires_at_ms=int(enroll_result["lease_expires_at_ms"]),
                effective_heartbeat_seconds=effective_hb,
            )
            response_obj = LeaseStreamAsgiResponse(
                enroll_result=enroll_result,
                active_stream=active_stream,
                registry=container.lease_stream_registry,
                waiter_hub=container.lease_waiter_hub,
                release_lease_fn=lambda sid, lid: container.release_lease_on_disconnect(
                    session_id=sid, lease_id=lid
                ),
                on_released=_on_released,
            )
            if container.lease_stream_registry.is_shutting_down():
                response_obj.cleanup_sync()
                raise ConflictError(
                    "Service is shutting down and not accepting new lease streams.",
                    code=DomainErrorCode.SERVICE_SHUTTING_DOWN,
                )
            for tid in enroll_result.get("revoked_ticket_ids") or []:
                event_broker.publish_ticket_revoked(str(tid))
            event_broker.publish_directory_updated()
            return response_obj
        except BaseException:
            if response_obj is not None:
                response_obj.cleanup_sync()
            else:
                _release_orphan_sync(sid_int, lid)
            raise

    @router.post("/agent-auth/verify-resume")
    def agent_auth_verify_resume(
        request: Request, body: _AgentVerifyResumeBody
    ) -> dict[str, Any]:
        """Read-only zero-side-effect verification of a local resume binding before overwriting disk state."""
        caller = _auth_enrollment(request)
        res = container.verify_session_resume.verify_for_enrollment(
            caller=caller,
            session_id=body.session_id,
            resume_secret=body.resume_secret,
            session_mode=body.session_mode,
            host_namespace=body.host_namespace,
            client_identity_key=body.client_identity_key,
        )
        return {"ok": True, **res}

    @router.post("/agent-auth/ack-enroll")
    def agent_auth_ack_enroll(
        request: Request, body: _AgentAckEnrollBody
    ) -> dict[str, Any]:
        caller = _auth_enrollment(request)
        res = container.ack_agent_enroll.handle(
            caller=caller,
            session_id=body.session_id,
            lease_id=body.lease_id,
            resume_secret=body.resume_secret,
        )
        return {"ok": True, **res}

    @router.post("/agent-auth/renew")
    def agent_auth_renew(request: Request, body: _AgentRenewBody) -> dict[str, Any]:
        caller = _auth_enrollment(request)
        res = container.renew_agent_session_lease.handle(
            caller=caller,
            session_id=body.session_id,
            lease_id=body.lease_id,
            resume_secret=body.resume_secret,
            lease_seq=body.lease_seq,
            lease_challenge=body.lease_challenge,
            rotate_ticket=body.rotate_ticket,
        )
        if not res.get("replayed"):
            for tid in res.get("revoked_ticket_ids") or []:
                event_broker.publish_ticket_revoked(str(tid))
        return {"ok": True, **res}

    @router.post("/agent-auth/release")
    def agent_auth_release(request: Request, body: _AgentReleaseBody) -> dict[str, Any]:
        caller = _auth_enrollment(request)
        res = container.release_agent_session_lease.handle(
            caller=caller,
            session_id=body.session_id,
            lease_id=body.lease_id,
            resume_secret=body.resume_secret,
        )
        sid_int = res.pop("session_id_int", None)
        enr_id = res.pop("enrollment_id", None)
        key_sha = res.pop("identity_key_sha256", None)
        if res.get("released") is True:
            container.lease_stream_registry.evict_leases(
                [body.lease_id], reason="explicit_release"
            )
            container.lease_waiter_hub.notify(
                session_id=sid_int if isinstance(sid_int, int) else None,
                enrollment_id=str(enr_id) if isinstance(enr_id, str) else None,
                identity_key_sha256=str(key_sha) if isinstance(key_sha, str) else None,
            )
            for tid in res.get("revoked_ticket_ids") or []:
                event_broker.publish_ticket_revoked(str(tid))
            event_broker.publish_directory_updated()
        return {"ok": True, **res}

    # --- AgentSession Control Endpoints ---

    @router.post("/sessions/import")
    async def import_conversation(
        request: Request, body: _ImportConversationBody
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        res = await container.import_conversation.handle(
            caller=caller,
            agent_ref=body.agent.to_domain(),
            **body.model_dump(exclude={"agent"}),
        )
        event_broker.publish_directory_updated()
        return {"ok": True, **res}

    @router.post("/sessions")
    def create_session(request: Request, body: _CreateSessionBody) -> dict[str, Any]:
        caller = _auth_control(request)
        res = container.create_session.handle(
            initial_prompt=body.initial_prompt,
            project_ids=body.project_ids,
            caller=caller,
            operation_id=body.operation_id,
            agent_ref=body.agent.to_domain(),
            name=body.name,
            description=body.description,
            discoverable=body.discoverable,
            workspace_name=body.workspace_name,
            workspace_root=body.workspace_root,
            additional_workspaces=body.additional_workspaces,
            model=body.model,
            runtime_config=body.runtime_config,
        )
        event_broker.publish_directory_updated()
        return {"ok": True, **res}

    def _project_result(result: tuple[dict[str, Any], bool]) -> dict[str, Any]:
        receipt, replayed = result
        if not replayed:
            event_broker.publish_projects_updated()
        return {"ok": True, "replayed": replayed, **receipt}

    @router.get("/control/projects")
    def list_projects(request: Request) -> dict[str, Any]:
        return {
            "ok": True,
            **container.control_projects.directory(_auth_control(request)),
        }

    @router.post("/control/projects")
    def create_project(request: Request, body: _CreateProject) -> dict[str, Any]:
        return _project_result(
            container.control_projects.create(
                caller=_auth_control(request),
                operation_id=body.operation_id,
                name=body.name,
                selection=body.selection(),
            )
        )

    @router.post("/control/projects/assign")
    def change_project_memberships(
        request: Request, body: _ChangeMemberships
    ) -> dict[str, Any]:
        return _project_result(
            container.control_projects.assign(
                caller=_auth_control(request),
                operation_id=body.operation_id,
                selection=body.selection(),
                add=parse_project_ids(body.add_project_ids),
                remove=parse_project_ids(body.remove_project_ids),
            )
        )

    @router.patch("/control/projects/{project_id}")
    def rename_project(
        request: Request, project_id: str, body: _RenameProject
    ) -> dict[str, Any]:
        return _project_result(
            container.control_projects.rename(
                caller=_auth_control(request),
                operation_id=body.operation_id,
                project_id=parse_directory_id(project_id, "project"),
                expected_version=body.expected_version,
                name=body.name,
            )
        )

    @router.delete("/control/projects/{project_id}")
    def delete_project(
        request: Request, project_id: str, body: _ProjectVersion
    ) -> dict[str, Any]:
        return _project_result(
            container.control_projects.delete(
                caller=_auth_control(request),
                operation_id=body.operation_id,
                project_id=parse_directory_id(project_id, "project"),
                expected_version=body.expected_version,
            )
        )

    @router.get("/sessions")
    def list_sessions_admin(
        request: Request,
        agent_id: str | None = None,
        enrollment_id: str | None = None,
        discoverable_only: bool = False,
        active_only: bool = True,
        keyword: str | None = None,
        after_id: str | None = None,
        project_scope: Literal["all", "unassigned", "project"] = "all",
        project_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        if not 1 <= limit <= 200:
            raise ValidationError("limit must be between 1 and 200.")
        agent_int_id = (
            parse_entity_id(agent_id, entity_kind="agent")
            if agent_id is not None
            else None
        )
        after_int = (
            parse_directory_id(after_id, "session") if after_id is not None else 0
        )
        page = from_thread.run(
            partial(
                container.execution_status.page,
                caller=caller,
                agent_id=agent_int_id,
                enrollment_id=enrollment_id,
                discoverable_only=discoverable_only,
                active_only=active_only,
                keyword=keyword,
                after_id=after_int,
                limit=limit + 1,
                project_scope=_project_scope(project_scope, project_id),
            )
        )
        serialized_sessions: list[dict[str, Any]] = []
        for entry in page[:limit]:
            s, ag = entry.session, entry.agent
            item = serialize_session(
                s,
                agent=ag,
                runtime_lease=entry.lease,
                include_runtime_details=True,
            )
            item["projects"] = [p.reference() for p in entry.projects]
            item["execution_status"] = entry.execution_status.value
            drv = container.driver_registry.get(ag.driver_kind)
            snap = entry.snapshot
            item["runtime_interaction"] = {
                "active_interaction_kinds": (
                    sorted(k.value for k in snap.active_interaction_kinds)
                    if snap is not None
                    else []
                ),
                "has_pending_server_request": bool(
                    (snap is not None and snap.has_pending_server_request)
                    or entry.pending_count > 0
                ),
                "pending_count": entry.pending_count,
                "runtime_active": snap is not None,
                "static_interaction_kinds": (
                    sorted(k.value for k in drv.capabilities.interaction_kinds)
                    if drv is not None
                    else []
                ),
                "supports_mid_turn_now": (
                    bool(snap.supports_mid_turn_now) if snap is not None else False
                ),
            }
            serialized_sessions.append(item)
        return {
            "ok": True,
            "sessions": serialized_sessions,
            "next_after_id": serialized_sessions[-1]["session"]["id"]
            if len(page) > limit
            else None,
        }

    @router.patch("/sessions/{session_id}")
    def update_session(
        request: Request, session_id: str, body: _UpdateSessionBody
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        res = container.update_session.handle(
            caller=caller,
            operation_id=body.operation_id,
            session_ref=NamedEntityRef(name=body.name, id=session_id),
            name=body.new_name,
            description=body.description,
            discoverable=body.discoverable,
            status=body.status,
            workspace_root=body.workspace_root,
            additional_workspaces=body.additional_workspaces,
            model=body.model,
            clear_model=body.clear_model,
            runtime_config=body.runtime_config,
        )
        evicted = res.pop("evicted_lease_ids", [])
        if evicted:
            container.lease_stream_registry.evict_leases(
                evicted, reason="session_closed"
            )
            container.lease_waiter_hub.notify(
                session_id=parse_entity_id(session_id, entity_kind="session")
            )
        event_broker.publish_directory_updated()
        return {"ok": True, **res}

    @router.post("/sessions/{session_id}/verify-resume")
    def control_verify_session_resume(
        request: Request,
        session_id: str,
        body: _ControlVerifyResumeBody,
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        res = container.verify_session_resume.verify_for_control(
            caller=caller,
            session_id=session_id,
            resume_secret=body.resume_secret,
            session_mode=body.session_mode,
            host_namespace=body.host_namespace,
            client_identity_key=body.client_identity_key,
        )
        return {"ok": True, **res}

    @router.put("/sessions/{session_id}/native-connection")
    async def connect_native(
        request: Request, session_id: str, body: _NativeConnectionBody
    ) -> dict[str, bool]:
        _auth_control(request)
        orchestrator = container.delivery_orchestrator
        if not orchestrator:
            raise ConflictError("Delivery is disabled.")
        orchestrator.connect_native(
            parse_entity_id(session_id, entity_kind="session"),
            port=body.port,
            secret=body.secret.get_secret_value(),
        )
        return {"ok": True}

    @router.delete("/sessions/{session_id}/native-connection")
    async def disconnect_native(request: Request, session_id: str) -> dict[str, bool]:
        _auth_control(request)
        if container.delivery_orchestrator:
            container.delivery_orchestrator.disconnect_native(
                parse_entity_id(session_id, entity_kind="session")
            )
        return {"ok": True}

    @router.post("/sessions/{session_id}/reset-resume-secret")
    def reset_session_resume_secret(
        request: Request,
        session_id: str,
        body: _ResetSessionResumeSecretBody,
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        res = container.reset_session_resume_secret.handle(
            caller=caller,
            operation_id=body.operation_id,
            session_id=session_id,
            link_enrollment_id=body.link_enrollment_id,
            verify_host_namespace=body.verify_host_namespace,
            verify_client_identity_key=body.verify_client_identity_key,
        )
        evicted = res.pop("evicted_lease_ids", [])
        if evicted:
            container.lease_stream_registry.evict_leases(
                evicted, reason="resume_secret_reset"
            )
            container.lease_waiter_hub.notify(
                session_id=parse_entity_id(session_id, entity_kind="session")
            )
        for tid in res.get("revoked_ticket_ids") or []:
            event_broker.publish_ticket_revoked(str(tid))
        event_broker.publish_directory_updated()
        return {"ok": True, **res}

    @router.post("/sessions/{session_id}/probe")
    async def probe_session(request: Request, session_id: str) -> dict[str, Any]:
        caller = _auth_control(request)
        return {
            "ok": True,
            **(
                await container.probe_session_workspace.handle(
                    caller=caller,
                    session_id=parse_entity_id(session_id, entity_kind="session"),
                )
            ),
        }

    @router.delete("/sessions/{session_id}")
    def delete_session(
        request: Request, session_id: str, body: _DeleteNamedEntityBody
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        res = container.delete_session.handle(
            caller=caller,
            operation_id=body.operation_id,
            session_ref=NamedEntityRef(name=body.name, id=session_id),
        )
        for tid in res.get("deleted_ticket_ids") or []:
            event_broker.publish_ticket_revoked(str(tid))
        for cid in res.get("cancelled_invitation_chat_ids") or []:
            c_int = parse_entity_id(str(cid), entity_kind="chat")
            event_broker.publish_invitation_updated(chat_id=c_int)
            if _is_group_chat(c_int):
                event_broker.publish_workspace_group_updated(c_int)
        event_broker.publish_directory_updated()
        return {"ok": True, **res}

    # --- Manual AccessTicket Issuance (non-enrolled pull_only / http_push only), Revocation & Listing ---

    @router.post("/tickets")
    def issue_ticket(request: Request, body: _IssueTicketBody) -> dict[str, Any]:
        caller = _auth_control(request)
        return {
            "ok": True,
            **container.issue_ticket.handle(
                caller=caller,
                operation_id=body.operation_id,
                target_session_ref=body.target_session.to_domain(),
                ttl_seconds=body.ttl_seconds,
            ),
        }

    @router.post("/tickets/{ticket_id}/revoke")
    def revoke_ticket(
        request: Request, ticket_id: str, body: _OperationOnlyBody
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        res = container.revoke_ticket.handle(
            caller=caller,
            operation_id=body.operation_id,
            ticket_id=ticket_id,
        )
        event_broker.publish_ticket_revoked(ticket_id)
        return {"ok": True, **res}

    @router.delete("/tickets/{ticket_id}")
    def delete_ticket(
        request: Request, ticket_id: str, body: _OperationOnlyBody
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        res = container.delete_ticket.handle(
            caller=caller,
            operation_id=body.operation_id,
            ticket_id=ticket_id,
        )
        event_broker.publish_directory_updated()
        return {"ok": True, **res}

    @router.get("/tickets")
    def list_tickets(
        request: Request,
        status: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        _auth_control(request)
        st_enum = TicketStatus(status) if status else None
        with container.tx.read() as uow:
            tickets = uow.tickets.list_tickets(status=st_enum, limit=limit)
        return {
            "ok": True,
            "tickets": [serialize_ticket_metadata(t) for t in tickets],
        }

    # --- Control-Plane Read-Only Workspace Chat Observation & Emergency Group Governance ---

    @router.get("/control/groups")
    def control_list_groups(
        request: Request,
        chat_kind: Literal["all", "group", "direct"] | None = None,
        status: str | None = None,
        keyword: str | None = None,
        before_id: str | None = None,
        project_scope: Literal["all", "unassigned", "project"] = "all",
        project_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        if set(request.query_params) - {
            "chat_kind",
            "status",
            "keyword",
            "project_scope",
            "project_id",
            "before_id",
            "limit",
        }:
            raise ValidationError("Unsupported chat directory parameter.")
        return {
            "ok": True,
            **container.control_group_audit.list_groups(
                caller=caller,
                chat_kind=chat_kind,
                status=status,
                keyword=keyword,
                before_id=before_id,
                project_scope=_project_scope(project_scope, project_id),
                limit=limit,
            ),
        }

    @router.get("/control/groups/{chat_id}")
    def control_get_group_detail(request: Request, chat_id: str) -> dict[str, Any]:
        caller = _auth_control(request)
        return {
            "ok": True,
            **container.control_group_audit.get_group_detail(
                caller=caller,
                chat_id=parse_entity_id(chat_id, entity_kind="chat"),
            ),
        }

    @router.get("/control/groups/{chat_id}/messages")
    def control_read_group_messages(
        request: Request,
        chat_id: str,
        before_message_id: str | None = None,
        after_message_id: str | None = None,
        sender_name: str | None = None,
        keyword: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        return {
            "ok": True,
            **container.control_group_audit.read_group_messages(
                caller=caller,
                chat_id=parse_entity_id(chat_id, entity_kind="chat"),
                before_message_id=before_message_id,
                after_message_id=after_message_id,
                sender_name=sender_name,
                keyword=keyword,
                limit=limit,
            ),
        }

    @router.get(
        "/control/groups/{chat_id}/messages/{message_id}/attachments/{attachment_id}"
    )
    def control_read_group_attachment(
        request: Request,
        chat_id: str,
        message_id: str,
        attachment_id: str,
        mode: Literal["metadata", "text", "base64"] = "metadata",
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        return {
            "ok": True,
            **container.control_group_audit.read_group_attachment(
                caller=caller,
                chat_id=parse_entity_id(chat_id, entity_kind="chat"),
                message_id=message_id,
                attachment_id=attachment_id,
                mode=mode,
            ),
        }

    @router.post("/control/groups/{chat_id}/emergency-transfer-owner")
    def control_emergency_transfer_owner(
        request: Request, chat_id: str, body: _EmergencyTransferOwnerBody
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        chat_int = parse_entity_id(chat_id, entity_kind="chat")
        res = container.control_group_governance.emergency_transfer_owner(
            caller=caller,
            operation_id=body.operation_id,
            chat_id=chat_int,
            target_member_id=parse_entity_id(
                body.target_member_id, entity_kind="member"
            ),
        )
        event_broker.publish_chat_updated(chat_int)
        event_broker.publish_workspace_group_updated(chat_int)
        return {"ok": True, **res}

    @router.post("/control/groups/{chat_id}/emergency-dissolve")
    def control_emergency_dissolve_group(
        request: Request, chat_id: str, body: _OperationOnlyBody
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        chat_int = parse_entity_id(chat_id, entity_kind="chat")
        res = container.control_group_governance.emergency_dissolve_group(
            caller=caller,
            operation_id=body.operation_id,
            chat_id=chat_int,
        )
        event_broker.publish_directory_updated(chat_id=chat_int)
        event_broker.publish_workspace_group_updated(chat_int)
        return {"ok": True, **res}

    @router.post("/control/groups/{chat_id}/wakeup-guard/reset")
    def control_reset_group_wakeup_guard(
        request: Request, chat_id: str
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        chat_int_id = parse_entity_id(chat_id, entity_kind="chat")
        t_now = now_ms()
        released_tasks = 0
        with container.tx.write() as uow:
            if isinstance(caller, OperatorContext):
                revalidate_live_operator(
                    uow, credential_id=caller.credential.credential_id
                )
            ch = uow.chats.get_by_id(chat_int_id)
            if (
                ch is None
                or ch.status is ChatStatus.DELETED
                or (
                    ch.chat_kind is ChatKind.DIRECT
                    and not container.policy.allow_control_plane_direct_chat_audit
                )
            ):
                raise NotFoundError(f"GroupChat id '{chat_id}' was not found.")
            uow.wakeup_states.upsert(
                ChatWakeupState(
                    chat_id=chat_int_id,
                    window_started_at_ms=t_now,
                    window_agent_messages=0,
                    cooldown_until_ms=None,
                    circuit_breaker_tripped=False,
                    updated_at_ms=t_now,
                )
            )
            released_tasks = uow.delivery_tasks.release_deferred_for_chat(
                chat_id=chat_int_id, now_ms=t_now
            )
        if released_tasks > 0 and container.delivery_orchestrator is not None:
            container.delivery_orchestrator.notify_new_work()
        event_broker.publish_delivery_updated(chat_int_id)
        event_broker.publish_workspace_group_updated(chat_int_id)
        return {
            "chat_id": format_entity_id(chat_int_id, entity_kind="chat"),
            "circuit_breaker_tripped": False,
            "cooldown_until_ms": None,
            "ok": True,
            "released_deferred_tasks": released_tasks,
        }

    # --- Control Plane Runtime Interactions (`/api/v1/control/runtime-interactions*`, strictly authorized) ---

    @router.get("/control/runtime-interactions")
    async def list_runtime_interactions(
        request: Request,
        response: Response,
        session_id: str | None = None,
        kind: Literal["permission", "user_input"] | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        actor = await asyncio.to_thread(_auth_control, request)
        response.headers["Cache-Control"] = "no-store"
        sess_int = (
            parse_entity_id(session_id, entity_kind="session")
            if session_id is not None
            else None
        )
        kind_enum = InteractionKind(kind) if kind is not None else None
        return {
            "ok": True,
            **container.runtime_interactions.list_interactions(
                actor=actor,
                session_id=sess_int,
                kind=kind_enum,
                limit=limit,
                cursor=cursor,
            ),
        }

    @router.get("/control/runtime-interactions/{interaction_id}")
    async def get_runtime_interaction_detail(
        request: Request,
        response: Response,
        interaction_id: str,
    ) -> dict[str, Any]:
        actor = await asyncio.to_thread(_auth_control, request)
        response.headers["Cache-Control"] = "no-store"
        return {
            "interaction": container.runtime_interactions.get_interaction_detail(
                actor=actor,
                interaction_id=interaction_id,
            ),
            "ok": True,
        }

    @router.post(
        "/control/runtime-interactions/{interaction_id}/responses",
        status_code=202,
    )
    async def submit_runtime_interaction_response(
        request: Request,
        response: Response,
        interaction_id: str,
        body: _SubmitRuntimeInteractionResponseBody,
    ) -> dict[str, Any]:
        actor = await asyncio.to_thread(_auth_control, request)
        response.headers["Cache-Control"] = "no-store"
        return await container.runtime_interactions.submit_response(
            actor=actor,
            interaction_id=interaction_id,
            operation_id=body.operation_id,
            expected_version=body.expected_version,
            response_payload=body.response,
        )

    # --- Dedicated Control-Plane Signal SSE (strictly `mac1.` or `mao1.`, instant revocation disconnect) ---

    @router.get("/control/events/stream")
    async def control_events_stream(request: Request) -> StreamingResponse:
        initial_actor = _auth_control(request)
        is_local = initial_actor.is_local_console
        operator_id = (
            initial_actor.credential.credential_id
            if isinstance(initial_actor, OperatorContext)
            else None
        )
        sub_id, queue = event_broker.subscribe()

        def _reauth_control() -> ControlActor:
            if is_local:
                return initial_actor
            assert operator_id is not None
            return container.authenticator.authenticate_operator_by_id(operator_id)

        def _should_forward_control(ev: UiSignalEvent) -> bool:
            if ev.event_type == "session_invalidated":
                return (not is_local) and (ev.revoked_operator_id == operator_id)
            if ev.event_type == "runtime_interaction_updated":
                return is_local or bool(
                    container.policy.allow_remote_operator_runtime_interactions
                )
            if ev.event_type not in {
                "directory_updated",
                "delivery_updated",
                "workspace_group_updated",
                "projects_updated",
                "approval_updated",
            }:
                return False
            if ev.chat_id is not None and not _is_control_observable_chat(ev.chat_id):
                return False
            return True

        async def _generator() -> AsyncIterator[str]:
            try:
                yield f"event: connected\ndata: {json.dumps({'ok': True, 'channel': 'control'})}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        ev = await asyncio.wait_for(
                            queue.get(), timeout=sse_heartbeat_seconds
                        )
                    except TimeoutError:
                        try:
                            _reauth_control()
                        except DomainError:
                            yield f"event: session_invalidated\ndata: {canonical_json_str({'type': 'session_invalidated'})}\n\n"
                            break
                        yield ": keepalive\n\n"
                        continue

                    if ev.event_type == "server_shutdown":
                        break

                    if ev.event_type == "session_invalidated":
                        if (not is_local) and (ev.revoked_operator_id == operator_id):
                            yield f"event: session_invalidated\ndata: {canonical_json_str(ev.to_wire_dict())}\n\n"
                            break
                        continue

                    try:
                        _reauth_control()
                    except DomainError:
                        yield f"event: session_invalidated\ndata: {canonical_json_str({'type': 'session_invalidated'})}\n\n"
                        break

                    if _should_forward_control(ev):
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

    # --- Control-Plane On-Demand Runtime History Inspection ---

    @router.get("/agents/{agent_id}/conversations")
    async def list_agent_conversations(
        request: Request,
        agent_id: str,
        workspace_root: str | None = None,
        external_session_id: str | None = None,
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        return {
            "ok": True,
            **(
                await container.inspect_agent_runtime.list_conversations(
                    caller=caller,
                    agent_id=parse_entity_id(agent_id, entity_kind="agent"),
                    workspace_root=workspace_root,
                    external_session_id=external_session_id,
                )
            ),
        }

    @router.get("/sessions/{session_id}/private-history")
    async def read_private_history(
        request: Request,
        session_id: str,
        limit: int = 100,
    ) -> dict[str, Any]:
        caller = _auth_control(request)
        return {
            "ok": True,
            **(
                await container.inspect_agent_runtime.read_private_history(
                    caller=caller,
                    session_id=parse_entity_id(session_id, entity_kind="session"),
                    limit=limit,
                )
            ),
        }

    # --- Delivery Outbox Observability (supports nullable chat_id for approval_result!) ---

    @router.get("/delivery/tasks")
    def list_delivery_tasks(
        request: Request,
        chat_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        _auth_control(request)
        st_enum = DeliveryStatus(status) if status else None
        chat_int_id = (
            parse_entity_id(chat_id, entity_kind="chat")
            if chat_id is not None
            else None
        )
        secret_vals = list(container.settings.secret_references.values())
        include_direct = container.policy.allow_control_plane_direct_chat_audit
        with container.tx.read() as uow:
            if chat_int_id is not None:
                kind = uow.chats.get_chat_kind(chat_int_id)
                if kind is None or (kind is ChatKind.DIRECT and not include_direct):
                    raise NotFoundError(f"Chat id '{chat_id}' was not found.")
            tasks = uow.delivery_tasks.list_tasks_for_control_plane(
                include_direct_chats=include_direct,
                chat_id=chat_int_id,
                status=st_enum,
                limit=limit,
            )
        return {
            "ok": True,
            "tasks": [
                {
                    "ack_payload": t.ack_payload,
                    "approval_request_id": t.approval_request_id,
                    "attempts": t.attempts,
                    "available_at_ms": t.available_at_ms,
                    "chat_id": (
                        format_entity_id(t.chat_id, entity_kind="chat")
                        if t.chat_id is not None
                        else None
                    ),
                    "claimed_by_runtime_id": t.claimed_by_runtime_id,
                    "created_at_ms": t.created_at_ms,
                    "delivery_guarantee": (
                        t.delivery_guarantee.value if t.delivery_guarantee else None
                    ),
                    "delivery_id": t.delivery_id,
                    "delivery_kind": t.delivery_kind.value,
                    "delivery_timing": t.delivery_timing.value,
                    "diagnostic": _parse_sanitized_last_error(
                        t.last_error, secret_values=secret_vals
                    ),
                    "dispatch_phase": t.dispatch_phase.value,
                    "dispatch_started_at_ms": t.dispatch_started_at_ms,
                    "from_sequence": t.from_sequence,
                    "frozen_end_sequence": t.frozen_end_sequence,
                    "frozen_has_more_pages": t.frozen_has_more_pages,
                    "input_uuid": t.input_uuid,
                    "joined_after_sequence": t.joined_after_sequence,
                    "max_attempts": t.max_attempts,
                    "status": t.status.value,
                    "target_member_id": (
                        format_entity_id(t.target_member_id, entity_kind="member")
                        if t.target_member_id is not None
                        else None
                    ),
                    "target_session_id": format_entity_id(
                        t.target_session_id, entity_kind="session"
                    ),
                    "through_sequence": t.through_sequence,
                    "updated_at_ms": t.updated_at_ms,
                }
                for t in tasks
            ],
        }

    app.include_router(
        build_collab_router(
            container,
            event_broker,
            sse_heartbeat_seconds=sse_heartbeat_seconds,
        )
    )
    app.include_router(router)
    return app
