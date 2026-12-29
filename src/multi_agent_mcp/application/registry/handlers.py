"""Control Plane & self-identity handlers for RegisteredAgent, AgentSession, manual AccessTicket, and private history."""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import Callable
from typing import Any

from multi_agent_mcp.application.common.caller import (
    CallerContext,
    ControlActor,
    LocalConsoleContext,
    OperatorContext,
    mint_bearer_token,
)
from multi_agent_mcp.application.common.entity_qualifier import (
    ChatEventAppender,
    EntityQualifier,
)
from multi_agent_mcp.application.common.idempotency import IdempotencyExecutor
from multi_agent_mcp.application.common.security_policy import ServerSecurityPolicy
from multi_agent_mcp.application.registry.model_catalog import (
    validate_session_model_and_effort,
)
from multi_agent_mcp.application.registry.native_identity import (
    NativeConversationIndex,
    host_for_namespace,
)
from multi_agent_mcp.application.registry.project_handlers import (
    apply_projects,
    project_refs,
)
from multi_agent_mcp.domain.canonical import (
    format_entity_id,
    normalize_workspace_path,
    now_ms,
    parse_optional_after_id,
    require_identity,
    require_session_description,
    require_single_line_name,
)
from multi_agent_mcp.domain.errors import (
    ConflictError,
    DomainErrorCode,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)
from multi_agent_mcp.domain.model.agent import (
    DEFAULT_MAX_LIVE_SESSIONS,
    DRIVER_SAFE_DEFAULT_PERMISSION_MODES,
    AgentDriverKind,
    AgentSession,
    AgentSessionStatus,
    AgentStatus,
    AgentWakeupMode,
    McpCallbackMode,
    McpCallbackSpec,
    ModelCatalogProjection,
    RegisteredAgent,
    SessionBindingStatus,
    SessionRuntimeConfig,
    TransportKind,
    WorkspaceEntry,
    canonical_native_id,
    default_driver_env_config,
    driver_env_config_from_dict,
    launch_spec_from_dict,
    mcp_callback_from_dict,
    session_runtime_config_from_dict,
    transport_from_dict,
)
from multi_agent_mcp.domain.model.approval import ApprovalStatus
from multi_agent_mcp.domain.model.chat import ChatKind
from multi_agent_mcp.domain.model.collaboration import AgentIdentity, validated_profile
from multi_agent_mcp.domain.model.common import (
    DeliveryTiming,
    IdGeneratorPort,
    NamedEntityRef,
)
from multi_agent_mcp.domain.model.delivery import (
    DeliveryKind,
    DeliveryStatus,
    DeliveryTask,
    DispatchPhase,
    DriverCapabilities,
    RuntimeLeaseState,
    SessionRuntimeLease,
)
from multi_agent_mcp.domain.model.invitation import InvitationStatus
from multi_agent_mcp.domain.model.project import (
    ProjectDelta,
    parse_project_ids,
    project_ids_field,
)
from multi_agent_mcp.domain.model.ticket import (
    AccessTicket,
    TicketOrigin,
    TicketStatus,
)
from multi_agent_mcp.domain.ports.driver import AgentDriverRegistry
from multi_agent_mcp.domain.ports.repositories import TransactionManager, UnitOfWork
from multi_agent_mcp.domain.state.transitions import (
    require_session_binding_transition,
    require_ticket_transition,
)


def _require_control_actor(caller: ControlActor) -> None:
    if not isinstance(caller, (LocalConsoleContext, OperatorContext)):
        raise PermissionDeniedError(
            "This operation requires Control Plane local console or operator authorization."
        )


def compute_session_reachability(
    session: AgentSession,
    agent: RegisteredAgent | None,
    *,
    now_ms_val: int,
    runtime_lease: SessionRuntimeLease | None = None,
) -> str:
    """5-state factual reachability projection: pull_connected | pull_offline | http_push | managed_on_demand | managed_running."""
    if agent is not None and agent.status is AgentStatus.ACTIVE:
        if agent.wakeup_mode is AgentWakeupMode.HTTP_PUSH:
            return "http_push"
        if agent.wakeup_mode is AgentWakeupMode.SDK_DRIVER:
            if (
                runtime_lease is not None
                and runtime_lease.lease_expires_at_ms > now_ms_val
                and runtime_lease.state
                in {
                    RuntimeLeaseState.STARTING,
                    RuntimeLeaseState.ACTIVE,
                    RuntimeLeaseState.IDLE,
                }
            ):
                return "managed_running"
            return "managed_on_demand"
    if (
        session.active_lease_id is not None
        and session.active_lease_expires_at_ms is not None
        and session.active_lease_expires_at_ms > now_ms_val
    ):
        return "pull_connected"
    return "pull_offline"


def serialize_agent(
    agent: RegisteredAgent,
    *,
    live_sessions: int | None = None,
    driver_capabilities: DriverCapabilities | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "agent": NamedEntityRef.of(
            agent.name, agent.agent_id, entity_kind="agent"
        ).to_dict(),
        "allowed_permission_modes": sorted(agent.allowed_permission_modes),
        "allows_native_default_permission_mode": agent.allows_native_default_permission_mode(),
        "created_at_ms": agent.created_at_ms,
        "default_model": agent.default_model,
        "default_workspace": default.name
        if (default := agent.default_workspace)
        else None,
        "description": agent.description,
        "driver_config": agent.driver_config.to_dict(),
        "driver_kind": agent.driver_kind.value,
        "native_host_namespace": host_for_namespace(
            agent.native_conversation_namespace()
        )
        if agent.wakeup_mode is AgentWakeupMode.SDK_DRIVER
        else None,
        "launch_spec": (
            agent.launch_spec.to_dict() if agent.launch_spec is not None else None
        ),
        "max_live_sessions": agent.max_live_sessions,
        "mcp_callback": (
            agent.mcp_callback.to_dict() if agent.mcp_callback is not None else None
        ),
        "model_catalog": agent.model_catalog.to_dict(),
        "permission_mode_required": agent.permission_mode_required(),
        "status": agent.status.value,
        "transport": agent.transport.to_dict(),
        "transport_kind": agent.transport_kind.value,
        "updated_at_ms": agent.updated_at_ms,
        "version": agent.version,
        "wakeup_mode": agent.wakeup_mode.value,
        "workspaces": [w.to_dict() for w in agent.workspaces],
        "workspaces_version": agent.workspaces_version,
    }
    if live_sessions is not None:
        out["live_sessions"] = live_sessions
    if driver_capabilities is not None:
        out["interaction_kinds"] = sorted(
            k.value for k in driver_capabilities.interaction_kinds
        )
        out["supports_managed_execution"] = (
            driver_capabilities.supports_managed_execution
        )
        out["supports_mid_turn_input"] = driver_capabilities.supports_mid_turn_input
        out["supports_model_listing"] = driver_capabilities.supports_model_listing
    return out


def serialize_session(
    session: AgentSession,
    *,
    agent: RegisteredAgent | None = None,
    runtime_lease: SessionRuntimeLease | None = None,
    include_runtime_details: bool = False,
) -> dict[str, Any]:
    t_now = now_ms()
    reachability = compute_session_reachability(
        session, agent, now_ms_val=t_now, runtime_lease=runtime_lease
    )
    payload: dict[str, Any] = {
        "agent_id": format_entity_id(session.agent_id, entity_kind="agent"),
        "description": session.description,
        "discoverable": session.discoverable,
        "model": session.model,
        "reachability": reachability,
        "session": NamedEntityRef.of(
            session.name, session.session_id, entity_kind="session"
        ).to_dict(),
        "status": session.status.value,
    }
    if agent is not None:
        payload["agent"] = NamedEntityRef.of(
            agent.name, agent.agent_id, entity_kind="agent"
        ).to_dict()
        payload["driver_kind"] = agent.driver_kind.value
        payload["wakeup_mode"] = agent.wakeup_mode.value
    if include_runtime_details:
        lease_active = bool(
            session.active_lease_id is not None
            and session.active_lease_expires_at_ms is not None
            and session.active_lease_expires_at_ms > t_now
        )
        payload.update(
            {
                "active_lease_expires_at_ms": session.active_lease_expires_at_ms,
                "additional_workspaces": list(session.additional_workspaces),
                "binding_status": session.binding_status.value,
                "config_version": session.config_version,
                "created_at_ms": session.created_at_ms,
                "enrollment_id": session.enrollment_id,
                "enrollment_identity_kind": (
                    session.enrollment_identity_kind.value
                    if session.enrollment_identity_kind is not None
                    else None
                ),
                "external_session_id": session.external_session_id,
                "native_host_namespace": host_for_namespace(
                    agent.native_conversation_namespace()
                )
                if agent.wakeup_mode is AgentWakeupMode.SDK_DRIVER
                else None,
                "has_conversation_key": (
                    session.enrollment_conversation_key_sha256 is not None
                ),
                "is_auto_enrolled": session.enrollment_id is not None,
                "lease_active": lease_active,
                "model_catalog_match": session.model_catalog_match.value,
                "model_verified_refresh_id": session.model_verified_refresh_id,
                "runtime_config": session.runtime_config.to_dict(),
                "updated_at_ms": session.updated_at_ms,
                "version": session.version,
                "workspace_root": session.workspace_root,
            }
        )
    return payload


def serialize_ticket_metadata(ticket: AccessTicket) -> dict[str, Any]:
    return {
        "created_at_ms": ticket.created_at_ms,
        "expires_at_ms": ticket.expires_at_ms,
        "issued_by_actor": ticket.issued_by_actor,
        "issued_by_enrollment_id": ticket.issued_by_enrollment_id,
        "issued_by_lease_id": ticket.issued_by_lease_id,
        "issued_by_runtime_id": ticket.issued_by_runtime_id,
        "principal": ticket.principal.key,
        "session_id": format_entity_id(ticket.session_id, entity_kind="session"),
        "status": ticket.status.value,
        "ticket_id": ticket.ticket_id,
        "ticket_origin": ticket.ticket_origin.value,
        "updated_at_ms": ticket.updated_at_ms,
        "version": ticket.version,
    }


def _parse_workspaces_input(
    raw: list[dict[str, Any]] | tuple[WorkspaceEntry, ...] | None,
) -> tuple[WorkspaceEntry, ...]:
    if not raw:
        return ()
    entries: list[WorkspaceEntry] = []
    for item in raw:
        if isinstance(item, WorkspaceEntry):
            entries.append(item)
        else:
            entries.append(WorkspaceEntry.from_dict(item))
    return tuple(entries)


def _resolve_allowed_modes_input(
    *,
    wakeup_mode: AgentWakeupMode,
    driver_kind: AgentDriverKind,
    raw_modes: list[str] | tuple[str, ...] | set[str] | frozenset[str] | None,
) -> frozenset[str]:
    if wakeup_mode is not AgentWakeupMode.SDK_DRIVER:
        if raw_modes:
            raise ValidationError(
                "allowed_permission_modes is only valid for sdk_driver agents."
            )
        return frozenset()
    if raw_modes is None:
        return DRIVER_SAFE_DEFAULT_PERMISSION_MODES[driver_kind]
    return frozenset(str(m) for m in raw_modes)


def _resolve_max_live_input(
    *,
    wakeup_mode: AgentWakeupMode,
    max_live_sessions: int | None,
) -> int | None:
    if wakeup_mode is AgentWakeupMode.HTTP_PUSH:
        if max_live_sessions is not None:
            raise ValidationError("http_push agent must not specify max_live_sessions.")
        return None
    if max_live_sessions is None:
        return DEFAULT_MAX_LIVE_SESSIONS
    return max_live_sessions


def _default_session_runtime_config(agent: RegisteredAgent) -> SessionRuntimeConfig:
    """Return an empty native-default SessionRuntimeConfig (all optional parameters None)."""
    return session_runtime_config_from_dict(driver_kind=agent.driver_kind, data=None)


def _validate_runtime_config_for_agent(
    *,
    agent: RegisteredAgent,
    runtime_config: SessionRuntimeConfig,
) -> None:
    if agent.wakeup_mode is not AgentWakeupMode.SDK_DRIVER:
        return
    if runtime_config.driver_kind is not agent.driver_kind:
        raise ValidationError(
            f"Session runtime_config driver '{runtime_config.driver_kind.value}' does not match agent driver '{agent.driver_kind.value}'."
        )
    pm = runtime_config.permission_mode_value
    if pm is None:
        if agent.permission_mode_required():
            raise ValidationError(
                f"Explicit permission_mode is required for agent '{agent.name}' because "
                f"allowed_permission_modes ({sorted(agent.allowed_permission_modes)}) excludes the native baseline mode."
            )
        return
    if agent.allowed_permission_modes and (pm not in agent.allowed_permission_modes):
        raise PermissionDeniedError(
            f"Permission mode '{pm}' is not permitted by agent '{agent.name}' "
            f"(allowed: {sorted(agent.allowed_permission_modes)})."
        )


class RegisterAgentHandler:
    """Control Plane registration of a RegisteredAgent execution environment (shared tx helper for approvals)."""

    def __init__(
        self,
        *,
        tx: TransactionManager,
        ids: IdGeneratorPort,
        on_committed: Callable[[], None],
        idempotency: IdempotencyExecutor,
        policy: ServerSecurityPolicy,
    ) -> None:
        self._tx = tx
        self._ids = ids
        self._on_committed = on_committed
        self._idempotency = idempotency
        self._policy = policy

    def insert_agent_in_transaction(
        self,
        uow: UnitOfWork,
        *,
        name: str,
        description: str,
        wakeup_mode: str | AgentWakeupMode,
        transport: dict[str, Any] | None = None,
        driver_kind: str | AgentDriverKind | None = None,
        driver_config: dict[str, Any] | None = None,
        launch_spec: dict[str, Any] | None = None,
        mcp_callback: dict[str, Any] | None = None,
        workspaces: list[dict[str, Any]] | tuple[WorkspaceEntry, ...] | None = None,
        allowed_permission_modes: list[str]
        | tuple[str, ...]
        | set[str]
        | frozenset[str]
        | None = None,
        default_model: str | None = None,
        max_live_sessions: int | None = None,
        t_now: int,
    ) -> RegisteredAgent:
        mode_enum = (
            wakeup_mode
            if isinstance(wakeup_mode, AgentWakeupMode)
            else AgentWakeupMode(wakeup_mode)
        )
        t_spec = transport_from_dict(transport or {"kind": "none"})

        if driver_config is not None:
            d_cfg = driver_env_config_from_dict(driver_config)
        elif driver_kind is not None:
            dk_enum = (
                driver_kind
                if isinstance(driver_kind, AgentDriverKind)
                else AgentDriverKind(driver_kind)
            )
            d_cfg = default_driver_env_config(dk_enum)
        elif mode_enum is AgentWakeupMode.HTTP_PUSH:
            d_cfg = default_driver_env_config(AgentDriverKind.HTTP_PUSH)
        else:
            d_cfg = default_driver_env_config(AgentDriverKind.NONE)

        l_spec = launch_spec_from_dict(launch_spec) if launch_spec is not None else None
        if mcp_callback is not None:
            cb_spec: McpCallbackSpec | None = mcp_callback_from_dict(mcp_callback)
        elif mode_enum is AgentWakeupMode.SDK_DRIVER:
            default_mode = (
                McpCallbackMode.SSH_REVERSE_TUNNEL
                if t_spec.kind is TransportKind.SSH_PROCESS
                else McpCallbackMode.SERVICE_DEFAULT
            )
            cb_spec = McpCallbackSpec(mode=default_mode)
        else:
            cb_spec = None

        ws_tuple = _parse_workspaces_input(workspaces)
        modes_set = _resolve_allowed_modes_input(
            wakeup_mode=mode_enum,
            driver_kind=d_cfg.driver_kind,
            raw_modes=allowed_permission_modes,
        )
        resolved_max_live = _resolve_max_live_input(
            wakeup_mode=mode_enum,
            max_live_sessions=max_live_sessions,
        )
        cleaned_default_model = (
            require_identity(
                default_model.strip(), field_name="default_model", max_length=128
            )
            if isinstance(default_model, str) and default_model.strip()
            else None
        )

        agent = RegisteredAgent(
            agent_id=self._ids.next_id(),
            name=require_single_line_name(
                name, field_name="agent.name", max_length=128
            ),
            description=description,
            status=AgentStatus.ACTIVE,
            wakeup_mode=mode_enum,
            transport=t_spec,
            driver_config=d_cfg,
            launch_spec=l_spec,
            mcp_callback=cb_spec,
            workspaces=ws_tuple,
            workspaces_version=0,
            allowed_permission_modes=modes_set,
            default_model=cleaned_default_model,
            max_live_sessions=resolved_max_live,
            model_catalog=ModelCatalogProjection(),
            version=0,
            created_at_ms=t_now,
            updated_at_ms=t_now,
        )
        self._policy.validate_agent_registration_constraints(agent)
        uow.agents.insert(agent)
        return agent

    def handle(
        self,
        *,
        caller: ControlActor,
        operation_id: str,
        name: str,
        description: str,
        wakeup_mode: str,
        transport: dict[str, Any] | None = None,
        driver_kind: str | None = None,
        driver_config: dict[str, Any] | None = None,
        launch_spec: dict[str, Any] | None = None,
        mcp_callback: dict[str, Any] | None = None,
        workspaces: list[dict[str, Any]] | None = None,
        allowed_permission_modes: list[str] | None = None,
        default_model: str | None = None,
        max_live_sessions: int | None = None,
    ) -> dict[str, Any]:
        _require_control_actor(caller)
        fp_payload = {
            "allowed_permission_modes": (
                sorted(allowed_permission_modes)
                if allowed_permission_modes is not None
                else None
            ),
            "default_model": default_model.strip() if default_model else None,
            "description": description,
            "driver_config": driver_config,
            "driver_kind": driver_kind,
            "launch_spec": launch_spec,
            "max_live_sessions": max_live_sessions,
            "mcp_callback": mcp_callback,
            "name": name.strip(),
            "transport": transport,
            "wakeup_mode": wakeup_mode,
            "workspaces": workspaces,
        }

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            agent = self.insert_agent_in_transaction(
                uow,
                name=name,
                description=description,
                wakeup_mode=wakeup_mode,
                transport=transport,
                driver_kind=driver_kind,
                driver_config=driver_config,
                launch_spec=launch_spec,
                mcp_callback=mcp_callback,
                workspaces=workspaces,
                allowed_permission_modes=allowed_permission_modes,
                default_model=default_model,
                max_live_sessions=max_live_sessions,
                t_now=t_now,
            )
            return {"agent_detail": serialize_agent(agent, live_sessions=0)}

        receipt, replayed = self._idempotency.execute(
            caller=caller,
            command_name="control_agent_register",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
        )
        if not replayed:
            self._on_committed()
        return receipt


class UpdateAgentHandler:
    """Control Plane update of RegisteredAgent (shared append_workspaces_in_transaction for approvals)."""

    def __init__(
        self,
        *,
        on_committed: Callable[[], None],
        idempotency: IdempotencyExecutor,
        qualifier: EntityQualifier,
        policy: ServerSecurityPolicy,
    ) -> None:
        self._on_committed = on_committed
        self._idempotency = idempotency
        self._qualifier = qualifier
        self._policy = policy

    def append_workspaces_in_transaction(
        self,
        uow: UnitOfWork,
        *,
        existing: RegisteredAgent,
        workspaces: tuple[WorkspaceEntry, ...],
        t_now: int,
    ) -> RegisteredAgent:
        """Append to the active, version-checked snapshot read by the approval transaction."""
        if existing.wakeup_mode is not AgentWakeupMode.SDK_DRIVER:
            raise ValidationError(
                "Only managed sdk_driver agents support named workspaces."
            )
        if not workspaces:
            return existing
        for workspace in workspaces:
            if existing.find_workspace(workspace.name) is not None:
                raise ConflictError(
                    f"Workspace name '{workspace.name}' already exists on agent '{existing.name}'."
                )
        updated = dataclasses.replace(
            existing,
            workspaces=(*existing.workspaces, *workspaces),
            workspaces_version=existing.workspaces_version + 1,
            version=existing.version + 1,
            updated_at_ms=t_now,
        )
        self._policy.validate_agent_registration_constraints(updated)
        uow.agents.update(updated, expected_version=existing.version)
        return updated

    def handle(
        self,
        *,
        caller: ControlActor,
        operation_id: str,
        agent_ref: NamedEntityRef,
        name: str | None = None,
        description: str | None = None,
        transport: dict[str, Any] | None = None,
        driver_config: dict[str, Any] | None = None,
        launch_spec: dict[str, Any] | None = None,
        mcp_callback: dict[str, Any] | None = None,
        workspaces: list[dict[str, Any]] | None = None,
        allowed_permission_modes: list[str] | None = None,
        default_model: str | None = None,
        clear_default_model: bool = False,
        max_live_sessions: int | None = None,
    ) -> dict[str, Any]:
        _require_control_actor(caller)
        fp_payload = {
            "agent": agent_ref.to_dict(),
            "allowed_permission_modes": (
                sorted(allowed_permission_modes)
                if allowed_permission_modes is not None
                else None
            ),
            "clear_default_model": bool(clear_default_model),
            "default_model": default_model,
            "description": description,
            "driver_config": driver_config,
            "launch_spec": launch_spec,
            "max_live_sessions": max_live_sessions,
            "mcp_callback": mcp_callback,
            "name": name,
            "transport": transport,
            "workspaces": workspaces,
        }

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            existing = self._qualifier.qualify_agent(
                uow, agent_ref, require_active=False
            )
            new_transport = (
                transport_from_dict(transport)
                if transport is not None
                else existing.transport
            )
            new_driver_cfg = (
                driver_env_config_from_dict(driver_config)
                if driver_config is not None
                else existing.driver_config
            )
            new_launch = (
                launch_spec_from_dict(launch_spec)
                if launch_spec is not None
                else existing.launch_spec
            )
            new_cb = (
                mcp_callback_from_dict(mcp_callback)
                if mcp_callback is not None
                else existing.mcp_callback
            )
            new_workspaces = (
                _parse_workspaces_input(workspaces)
                if workspaces is not None
                else existing.workspaces
            )
            new_modes = (
                _resolve_allowed_modes_input(
                    wakeup_mode=existing.wakeup_mode,
                    driver_kind=new_driver_cfg.driver_kind,
                    raw_modes=allowed_permission_modes,
                )
                if allowed_permission_modes is not None
                else existing.allowed_permission_modes
            )
            if clear_default_model:
                new_default_model = None
            elif default_model is not None:
                new_default_model = (
                    require_identity(
                        default_model.strip(),
                        field_name="default_model",
                        max_length=128,
                    )
                    if default_model.strip()
                    else None
                )
            else:
                new_default_model = existing.default_model

            new_max_live = (
                _resolve_max_live_input(
                    wakeup_mode=existing.wakeup_mode,
                    max_live_sessions=max_live_sessions,
                )
                if max_live_sessions is not None
                else existing.max_live_sessions
            )

            prelim = RegisteredAgent(
                agent_id=existing.agent_id,
                name=name.strip() if name is not None else existing.name,
                description=(
                    description if description is not None else existing.description
                ),
                status=existing.status,
                wakeup_mode=existing.wakeup_mode,
                transport=new_transport,
                driver_config=new_driver_cfg,
                launch_spec=new_launch,
                mcp_callback=new_cb,
                workspaces=new_workspaces,
                workspaces_version=existing.workspaces_version,
                allowed_permission_modes=new_modes,
                default_model=new_default_model,
                max_live_sessions=new_max_live,
                model_catalog=existing.model_catalog,
                version=existing.version + 1,
                created_at_ms=existing.created_at_ms,
                updated_at_ms=t_now,
            )
            ws_changed = prelim.workspaces != existing.workspaces
            env_changed = (
                prelim.catalog_source_fingerprint()
                != existing.catalog_source_fingerprint()
            )
            updated = dataclasses.replace(
                prelim,
                workspaces_version=(
                    existing.workspaces_version + 1
                    if ws_changed
                    else existing.workspaces_version
                ),
                model_catalog=(
                    ModelCatalogProjection() if env_changed else existing.model_catalog
                ),
            )
            self._policy.validate_agent_registration_constraints(updated)

            if (
                updated.runtime_environment_fingerprint()
                != existing.runtime_environment_fingerprint()
            ):
                child_sessions = _list_all_sessions_for_agent(
                    uow, agent_id=existing.agent_id
                )
                for child in child_sessions:
                    if child.status is not AgentSessionStatus.ACTIVE:
                        continue
                    if child.binding_status is SessionBindingStatus.BOUND:
                        raise ConflictError(
                            f"无法修改 Agent「{existing.name}」的运行环境归属（驱动/传输/SSH 目标主机或用户）："
                            f"子会话「{child.name}」已绑定外部原生对话（{child.external_session_id}）。"
                            "请新建 RegisteredAgent 或先关闭已绑定的子会话。"
                        )
                    self._policy.validate_session_workspaces(
                        agent=updated,
                        workspace_root=child.workspace_root,
                        additional_workspaces=child.additional_workspaces,
                    )
            uow.agents.update(updated, expected_version=existing.version)
            return {"agent_detail": serialize_agent(updated)}

        receipt, replayed = self._idempotency.execute(
            caller=caller,
            command_name="control_agent_update",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
        )
        if not replayed:
            self._on_committed()
        return receipt


class SetAgentStatusHandler:
    def __init__(
        self,
        *,
        on_committed: Callable[[], None],
        idempotency: IdempotencyExecutor,
        qualifier: EntityQualifier,
    ) -> None:
        self._on_committed = on_committed
        self._idempotency = idempotency
        self._qualifier = qualifier
        self._on_agent_disabled: Callable[[int], None] | None = None

    def bind_agent_disabled_hook(self, hook: Callable[[int], None]) -> None:
        self._on_agent_disabled = hook

    def handle(
        self,
        *,
        caller: ControlActor,
        operation_id: str,
        agent_ref: NamedEntityRef,
        status: str,
    ) -> dict[str, Any]:
        _require_control_actor(caller)
        target_status = AgentStatus(status)
        fp_payload = {"agent": agent_ref.to_dict(), "status": target_status.value}
        disabled_agent_ids: list[int] = []

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            existing = self._qualifier.qualify_agent(
                uow, agent_ref, require_active=False
            )
            updated = dataclasses.replace(
                existing,
                status=target_status,
                version=existing.version + 1,
                updated_at_ms=t_now,
            )
            uow.agents.update(updated, expected_version=existing.version)
            if target_status is AgentStatus.DISABLED:
                uow.delivery_tasks.cancel_pending_for_agent(
                    agent_id=existing.agent_id,
                    reason="agent_disabled",
                    now_ms=t_now,
                )
                uow.tickets.revoke_managed_runtime_tickets_for_agent(
                    agent_id=existing.agent_id,
                    now_ms=t_now,
                )
                disabled_agent_ids.append(existing.agent_id)
            return {"agent_detail": serialize_agent(updated)}

        receipt, replayed = self._idempotency.execute(
            caller=caller,
            command_name="control_agent_set_status",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
        )
        if not replayed:
            self._on_committed()
        if not replayed and disabled_agent_ids and self._on_agent_disabled is not None:
            self._on_agent_disabled(disabled_agent_ids[0])
        return receipt


class ListAgentsHandler:
    """Control Plane listing of RegisteredAgents with live capacity counters and driver capability metadata."""

    def __init__(
        self,
        *,
        tx: TransactionManager,
        drivers: AgentDriverRegistry | None = None,
    ) -> None:
        self._tx = tx
        self._drivers = drivers

    def handle(
        self,
        *,
        caller: ControlActor,
        include_disabled: bool = False,
        keyword: str | None = None,
        after_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        _require_control_actor(caller)
        if limit < 1 or limit > 200:
            raise ValidationError("limit must be between 1 and 200.")
        after_int = parse_optional_after_id(after_id, entity_kind="agent")
        t_now = now_ms()
        items: list[dict[str, Any]] = []
        with self._tx.read() as uow:
            agents = uow.agents.list_agents(
                include_disabled=include_disabled,
                keyword=keyword,
                after_id=after_int,
                limit=limit,
            )
            for a in agents:
                if a.wakeup_mode is AgentWakeupMode.SDK_DRIVER:
                    live = uow.runtime_leases.count_live_for_agent(
                        agent_id=a.agent_id, now_ms=t_now
                    )
                elif a.wakeup_mode is AgentWakeupMode.PULL_ONLY:
                    live = uow.sessions.count_live_leases_for_agent(
                        agent_id=a.agent_id, now_ms=t_now
                    )
                else:
                    live = 0
                drv = self._drivers.get(a.driver_kind) if self._drivers else None
                items.append(
                    serialize_agent(
                        a,
                        live_sessions=live,
                        driver_capabilities=(
                            drv.capabilities if drv is not None else None
                        ),
                    )
                )
        return {
            "agents": items,
            "next_after_id": (
                format_entity_id(agents[-1].agent_id, entity_kind="agent")
                if len(agents) == limit
                else None
            ),
        }


class CreateSessionHandler:
    """Create an unbound AgentSession. Native import has its own admission command."""

    def __init__(
        self,
        *,
        ids: IdGeneratorPort,
        on_committed: Callable[[], None],
        idempotency: IdempotencyExecutor,
        qualifier: EntityQualifier,
        policy: ServerSecurityPolicy | None = None,
    ) -> None:
        self._ids = ids
        self._on_committed = on_committed
        self._idempotency = idempotency
        self._qualifier = qualifier
        self._policy = policy or ServerSecurityPolicy()

    def handle(
        self,
        *,
        caller: ControlActor,
        operation_id: str,
        agent_ref: NamedEntityRef,
        name: str,
        description: str = "",
        initial_prompt: str = "",
        discoverable: bool = False,
        workspace_name: str | None = None,
        workspace_root: str | None = None,
        additional_workspaces: list[str] | tuple[str, ...] | None = None,
        model: str | None = None,
        runtime_config: dict[str, Any] | None = None,
        project_ids: list[str] | tuple[str, ...] = (),
    ) -> dict[str, Any]:
        _require_control_actor(caller)
        if workspace_name is not None and workspace_root is not None:
            raise ValidationError(
                "Specify at most one of `workspace_name` or `workspace_root`."
            )
        projects = parse_project_ids(project_ids)
        fp_payload: dict[str, Any] = {
            **project_ids_field(projects),
            "additional_workspaces": (
                list(additional_workspaces) if additional_workspaces else []
            ),
            "agent": agent_ref.to_dict(),
            "description": description,
            **({"initial_prompt": initial_prompt} if initial_prompt != "" else {}),
            "discoverable": discoverable,
            "model": model,
            "name": name.strip(),
            "runtime_config": runtime_config,
            "workspace_name": workspace_name,
            "workspace_root": workspace_root,
        }

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            agent = self._qualifier.qualify_agent(uow, agent_ref, require_active=True)
            resolved_ws = workspace_root
            if workspace_name is not None:
                entry = agent.find_workspace(workspace_name)
                if entry is None:
                    raise ValidationError(
                        f"Workspace '{workspace_name}' is not registered on agent '{agent.name}'."
                    )
                resolved_ws = entry.path
            elif (
                resolved_ws is None and agent.wakeup_mode is AgentWakeupMode.SDK_DRIVER
            ):
                resolved_ws = agent.require_default_workspace().path
            rt_cfg = (
                session_runtime_config_from_dict(
                    driver_kind=agent.driver_kind, data=runtime_config
                )
                if runtime_config is not None
                else _default_session_runtime_config(agent)
            )
            session = self.prepare_session(
                agent=agent,
                t_now=t_now,
                name=name,
                description=description,
                initial_prompt=initial_prompt,
                discoverable=discoverable,
                workspace_root=resolved_ws,
                additional_workspaces=additional_workspaces,
                model=model,
                runtime_config=rt_cfg,
                require_model_for_managed=False,
            )
            uow.sessions.insert(session)
            apply_projects(uow, "session", session.session_id, add=projects)
            return {
                "session_detail": serialize_session(
                    session, agent=agent, include_runtime_details=True
                )
            }

        receipt, replayed = self._idempotency.execute(
            caller=caller,
            command_name="control_session_create",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
        )
        if not replayed:
            self._on_committed()
        return receipt

    def prepare_session(
        self,
        *,
        reserved_session_id: int | None = None,
        agent: RegisteredAgent,
        t_now: int,
        name: str,
        description: str,
        initial_prompt: str = "",
        discoverable: bool,
        workspace_root: str | None,
        additional_workspaces: list[str] | tuple[str, ...] | None = None,
        external_session_id: str | None = None,
        model: str | None = None,
        runtime_config: SessionRuntimeConfig | None = None,
        require_model_for_managed: bool = False,
    ) -> AgentSession:
        """Validate a session without publishing it. A pending approval reserves its ID only."""
        norm_ws, norm_extra = self._policy.validate_session_workspaces(
            agent=agent,
            workspace_root=workspace_root,
            additional_workspaces=additional_workspaces,
        )
        effective_cfg = (
            runtime_config
            if runtime_config is not None
            else _default_session_runtime_config(agent)
        )
        _validate_runtime_config_for_agent(agent=agent, runtime_config=effective_cfg)
        clean_model, match, verified_refresh_id = validate_session_model_and_effort(
            agent=agent,
            model=model,
            effort=effective_cfg.effort_value,
            require_model_for_managed=require_model_for_managed,
        )
        binding_status = (
            SessionBindingStatus.BOUND
            if external_session_id is not None
            else SessionBindingStatus.UNBOUND
        )
        session = AgentSession(
            session_id=self._ids.next_id()
            if reserved_session_id is None
            else reserved_session_id,
            agent_id=agent.agent_id,
            name=require_single_line_name(
                name, field_name="session.name", max_length=128
            ),
            initial_prompt=initial_prompt,
            description=require_session_description(
                description, field_name="session.description", max_length=512
            ),
            discoverable=bool(discoverable),
            status=AgentSessionStatus.ACTIVE,
            binding_status=binding_status,
            external_session_id=external_session_id,
            workspace_root=norm_ws,
            additional_workspaces=norm_extra,
            model=clean_model,
            model_catalog_match=match,
            model_verified_refresh_id=verified_refresh_id,
            runtime_config=effective_cfg,
            config_version=0,
            version=0,
            created_at_ms=t_now,
            updated_at_ms=t_now,
        )
        return session


class UpdateSessionHandler:
    """Control Plane update of AgentSession metadata, workspaces, model/runtime_config (bumping config_version), or close."""

    def __init__(
        self,
        *,
        on_committed: Callable[[], None],
        idempotency: IdempotencyExecutor,
        qualifier: EntityQualifier,
        policy: ServerSecurityPolicy | None = None,
    ) -> None:
        self._on_committed = on_committed
        self._idempotency = idempotency
        self._qualifier = qualifier
        self._policy = policy or ServerSecurityPolicy()
        self._on_session_closed: Callable[[int], None] | None = None

    def bind_session_closed_hook(self, hook: Callable[[int], None]) -> None:
        self._on_session_closed = hook

    def handle(
        self,
        *,
        caller: ControlActor,
        operation_id: str,
        session_ref: NamedEntityRef,
        name: str | None = None,
        description: str | None = None,
        discoverable: bool | None = None,
        status: str | None = None,
        workspace_root: str | None = None,
        additional_workspaces: list[str] | tuple[str, ...] | None = None,
        model: str | None = None,
        clear_model: bool = False,
        runtime_config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        _require_control_actor(caller)
        target_status = AgentSessionStatus(status) if status is not None else None
        fp_payload: dict[str, Any] = {
            "additional_workspaces": (
                list(additional_workspaces)
                if additional_workspaces is not None
                else None
            ),
            "clear_model": bool(clear_model),
            "description": description,
            "discoverable": discoverable,
            "model": model,
            "name": name,
            "runtime_config": runtime_config,
            "session": session_ref.to_dict(),
            "status": target_status.value if target_status else None,
            "workspace_root": workspace_root,
        }
        closed_session_ids: list[int] = []
        fresh_evicted_leases: list[str] = []

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            existing, agent = self._qualifier.qualify_session(
                uow, session_ref, require_active=False
            )
            next_status = target_status or existing.status
            next_binding = existing.binding_status
            next_lease_id = existing.active_lease_id
            next_lease_exp = existing.active_lease_expires_at_ms
            next_bridge_id = existing.active_bridge_instance_id
            next_req_id = existing.last_enroll_request_id
            next_claim_sha = existing.pending_enroll_claim_sha256
            next_claim_exp = existing.pending_enroll_claim_expires_at_ms

            cleaned_desc = (
                require_session_description(
                    description, field_name="session.description", max_length=512
                )
                if description is not None
                else existing.description
            )
            cleaned_name = (
                require_single_line_name(
                    name, field_name="session.name", max_length=128
                )
                if name is not None
                else existing.name
            )

            next_ws = existing.workspace_root
            next_extra = existing.additional_workspaces
            if workspace_root is not None or additional_workspaces is not None:
                if (
                    existing.status is AgentSessionStatus.CLOSED
                    or next_status is AgentSessionStatus.CLOSED
                ):
                    raise ConflictError(
                        "已关闭的 AgentSession 不允许修改主工作目录或附加工作目录。"
                    )
                cand_ws = (
                    workspace_root
                    if workspace_root is not None
                    else existing.workspace_root
                )
                cand_extra = (
                    tuple(additional_workspaces)
                    if additional_workspaces is not None
                    else existing.additional_workspaces
                )
                norm_ws, norm_extra = self._policy.validate_session_workspaces(
                    agent=agent,
                    workspace_root=cand_ws,
                    additional_workspaces=cand_extra,
                )
                if workspace_root is not None and norm_ws != existing.workspace_root:
                    if existing.binding_status is not SessionBindingStatus.UNBOUND:
                        raise ConflictError(
                            f"会话「{existing.name}」已绑定外部原生对话，主工作目录不可变更；"
                            "如需更换主目录请新建会话，附加工作目录仍可随时增删。"
                        )
                    if (
                        uow.delivery_tasks.count_active_claimed_for_session(
                            session_id=existing.session_id, now_ms=t_now
                        )
                        > 0
                    ):
                        raise ConflictError(
                            f"会话「{existing.name}」当前存在执行中的投递轮次，暂不可修改主工作目录；"
                            "请等待当前轮次结束后重试。"
                        )
                next_ws = norm_ws
                next_extra = norm_extra

            next_rt_cfg = existing.runtime_config
            if runtime_config is not None:
                next_rt_cfg = session_runtime_config_from_dict(
                    driver_kind=agent.driver_kind, data=runtime_config
                )
                _validate_runtime_config_for_agent(
                    agent=agent, runtime_config=next_rt_cfg
                )

            next_model = existing.model
            next_match = existing.model_catalog_match
            next_refresh_id = existing.model_verified_refresh_id
            if clear_model or model is not None or runtime_config is not None:
                cand_model = (
                    None
                    if clear_model
                    else (model if model is not None else existing.model)
                )
                next_model, next_match, next_refresh_id = (
                    validate_session_model_and_effort(
                        agent=agent,
                        model=cand_model,
                        effort=next_rt_cfg.effort_value,
                        require_model_for_managed=False,
                    )
                )

            runtime_cfg_changed = (
                next_ws != existing.workspace_root
                or next_extra != existing.additional_workspaces
                or next_model != existing.model
                or next_rt_cfg != existing.runtime_config
            )
            next_config_version = (
                existing.config_version + 1
                if runtime_cfg_changed
                else existing.config_version
            )

            if next_status is AgentSessionStatus.CLOSED:
                owned_groups = uow.members.list_owned_active_groups_for_principal(
                    existing.principal
                )
                if owned_groups:
                    titles = "、".join(g.title for g in owned_groups[:3])
                    raise ConflictError(
                        f"无法关闭会话「{existing.name}」：它仍是 {len(owned_groups)} 个活跃群聊的群主（{titles}）。"
                        "请先通过群治理转让群主或解散对应群聊。"
                    )
                if existing.binding_status is not SessionBindingStatus.CLOSED:
                    require_session_binding_transition(
                        existing.binding_status, SessionBindingStatus.CLOSED
                    )
                    next_binding = SessionBindingStatus.CLOSED
                if existing.active_lease_id:
                    fresh_evicted_leases.append(existing.active_lease_id)
                next_lease_id = None
                next_lease_exp = None
                next_bridge_id = None
                next_req_id = None
                next_claim_sha = None
                next_claim_exp = None
                uow.delivery_tasks.cancel_pending_for_session(
                    session_id=existing.session_id,
                    reason="session_closed",
                    now_ms=t_now,
                )
                uow.tickets.revoke_managed_runtime_tickets_for_session(
                    session_id=existing.session_id,
                    now_ms=t_now,
                )
                uow.tickets.revoke_enrollment_tickets_for_session(
                    session_id=existing.session_id,
                    now_ms=t_now,
                )
                closed_session_ids.append(existing.session_id)

            updated = dataclasses.replace(
                existing,
                name=cleaned_name,
                description=cleaned_desc,
                discoverable=(
                    discoverable if discoverable is not None else existing.discoverable
                ),
                status=next_status,
                binding_status=next_binding,
                workspace_root=next_ws,
                additional_workspaces=next_extra,
                model=next_model,
                model_catalog_match=next_match,
                model_verified_refresh_id=next_refresh_id,
                runtime_config=next_rt_cfg,
                config_version=next_config_version,
                active_lease_id=next_lease_id,
                active_lease_expires_at_ms=next_lease_exp,
                active_bridge_instance_id=next_bridge_id,
                last_enroll_request_id=next_req_id,
                pending_enroll_claim_sha256=next_claim_sha,
                pending_enroll_claim_expires_at_ms=next_claim_exp,
                version=existing.version + 1,
                updated_at_ms=t_now,
            )
            uow.sessions.update(updated, expected_version=existing.version)
            rt_lease = uow.runtime_leases.get_by_session(updated.session_id)
            return {
                "session_detail": serialize_session(
                    updated,
                    agent=agent,
                    runtime_lease=rt_lease,
                    include_runtime_details=True,
                )
            }

        receipt, replayed = self._idempotency.execute(
            caller=caller,
            command_name="control_session_update",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
        )
        if not replayed:
            self._on_committed()
        if not replayed and closed_session_ids and self._on_session_closed is not None:
            self._on_session_closed(closed_session_ids[0])
        if not replayed and fresh_evicted_leases:
            return {**receipt, "evicted_lease_ids": list(fresh_evicted_leases)}
        return receipt


def own_agent_profile(
    session: AgentSession, environment: RegisteredAgent
) -> dict[str, Any]:
    return {
        **AgentIdentity.of(session, environment).to_dict(),
        "discoverable": session.discoverable,
        "workspace_root": session.workspace_root,
        "model": session.model,
    }


class GetSelfSessionHandler:
    """`collab_query(action='self')`: returns authenticated AgentSession's own collaboration identity."""

    def __init__(self, *, tx: TransactionManager) -> None:
        self._tx = tx

    def handle(self, *, caller: CallerContext) -> dict[str, Any]:
        caller.require_tool("collab_query:self")
        with self._tx.read() as uow:
            session = uow.sessions.get_by_id(caller.session.session_id)
            if session is None or session.status is not AgentSessionStatus.ACTIVE:
                raise NotFoundError("Authenticated Agent is no longer active.")
            agent = uow.agents.get_by_id(session.agent_id)
            if agent is None:
                raise NotFoundError("Parent RegisteredAgent was not found.")
            return {
                **own_agent_profile(session, agent),
                "projects": project_refs(uow, "session", session.session_id),
            }


_UNSET: Any = object()


class UpdateSelfProfileHandler:
    """Update only the authenticated profile and its project memberships."""

    def __init__(
        self,
        *,
        idempotency: IdempotencyExecutor,
        on_directory_updated: Callable[[], None],
        on_projects_changed: Callable[[ChatKind | None], None],
    ) -> None:
        self._on_directory_updated = on_directory_updated
        self._on_projects_changed = on_projects_changed
        self._idempotency = idempotency

    def handle(
        self,
        *,
        caller: CallerContext,
        operation_id: str,
        name: Any = _UNSET,
        description: Any = _UNSET,
        workspace_root: Any = _UNSET,
        model: Any = _UNSET,
        add_project_ids: list[str] | tuple[str, ...] = (),
        remove_project_ids: list[str] | tuple[str, ...] = (),
    ) -> dict[str, Any]:
        caller.require_tool("self_profile")
        delta = ProjectDelta.parse(add_project_ids, remove_project_ids)
        fields = {
            field: value
            for field, value in (
                ("name", name),
                ("role_description", description),
                ("workspace_root", workspace_root),
                ("model", model),
            )
            if value is not _UNSET
        }
        if not fields and not delta:
            raise ValidationError("Supply a profile field or a project change.")
        changes = validated_profile(fields) if fields else {}
        if "role_description" in changes:
            changes["description"] = changes.pop("role_description")
        target_session_id = caller.session.session_id
        projects_changed = False

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            nonlocal projects_changed
            existing = uow.sessions.get_by_id(target_session_id)
            if existing is None or existing.status is not AgentSessionStatus.ACTIVE:
                raise NotFoundError("Authenticated Agent is no longer active.")
            agent = uow.agents.get_by_id(existing.agent_id)
            if agent is None or agent.status is not AgentStatus.ACTIVE:
                raise NotFoundError(
                    "Parent RegisteredAgent was not found or is disabled."
                )
            if (
                workspace_root is not _UNSET or model is not _UNSET
            ) and agent.wakeup_mode is not AgentWakeupMode.PULL_ONLY:
                raise PermissionDeniedError(
                    "Only active_fetch Agents may self-report display workspace_root or model via self_profile."
                )
            projects_changed = apply_projects(
                uow, "session", target_session_id, add=delta.add, remove=delta.remove
            )
            updated = dataclasses.replace(existing, **changes)
            if updated == existing:
                return own_agent_profile(existing, agent)
            updated = dataclasses.replace(
                updated, version=existing.version + 1, updated_at_ms=t_now
            )
            uow.sessions.update(updated, expected_version=existing.version)
            return own_agent_profile(updated, agent)

        receipt, replayed = self._idempotency.execute(
            caller=caller,
            command_name="self_profile",
            operation_id=operation_id,
            fingerprint_payload={**changes, **delta.fingerprint()},
            action=_exec,
            required_tool="self_profile",
        )
        if not replayed and changes:
            self._on_directory_updated()
        if not replayed and projects_changed:
            self._on_projects_changed(None)
        return receipt


class BindExternalSessionHandler:
    """Lease-verified lazy binding of `external_session_id` preserving HTTP Push independence."""

    def __init__(self, *, tx: TransactionManager) -> None:
        self._tx = tx

    def bind(
        self,
        *,
        session_id: int,
        external_session_id: str,
        delivery_id: str,
        worker_id: str,
        expected_agent_env_fingerprint: str,
        expected_workspace_root: str | None,
    ) -> AgentSession:
        cleaned = require_identity(
            external_session_id, field_name="external_session_id"
        )
        cleaned_delivery = require_identity(
            delivery_id, field_name="delivery_id", max_length=64
        )
        cleaned_worker = require_identity(
            worker_id, field_name="worker_id", max_length=128
        )
        with self._tx.write() as uow:
            t_now = now_ms()
            task = uow.delivery_tasks.get_by_id(cleaned_delivery)
            if (
                task is None
                or task.status is not DeliveryStatus.CLAIMED
                or task.claimed_by_worker_id != cleaned_worker
                or task.lease_expires_at_ms is None
                or task.lease_expires_at_ms <= t_now
                or task.target_session_id != session_id
            ):
                raise ConflictError(
                    f"Delivery lease for '{cleaned_delivery}' is expired or no longer owned by worker '{cleaned_worker}'; "
                    "refusing stale external_session_id binding."
                )

            existing = uow.sessions.get_by_id(session_id)
            if existing is None or existing.status is not AgentSessionStatus.ACTIVE:
                raise NotFoundError(
                    f"Active AgentSession id '{session_id}' was not found."
                )
            agent = uow.agents.get_by_id(existing.agent_id)
            if agent is None:
                raise NotFoundError(
                    f"Parent RegisteredAgent id '{existing.agent_id}' was not found."
                )
            if (
                agent.runtime_environment_fingerprint()
                != expected_agent_env_fingerprint
            ):
                raise ConflictError(
                    "Parent RegisteredAgent runtime environment changed during execution; refusing external_session_id binding."
                )
            if agent.wakeup_mode is AgentWakeupMode.SDK_DRIVER:
                if (
                    expected_workspace_root is None
                    or existing.workspace_root != expected_workspace_root
                ):
                    raise ConflictError(
                        "AgentSession workspace_root no longer matches turn launch workspace; refusing external_session_id binding."
                    )
            elif agent.wakeup_mode is AgentWakeupMode.HTTP_PUSH:
                if (
                    expected_workspace_root is not None
                    or existing.workspace_root is not None
                ):
                    raise ConflictError(
                        "http_push AgentSession must not carry a workspace_root during external binding."
                    )

            if agent.wakeup_mode is AgentWakeupMode.SDK_DRIVER:
                ns = agent.native_conversation_namespace()
                cleaned = canonical_native_id(ns, cleaned)
                owner = NativeConversationIndex(uow, ns, external_id=cleaned).owner(
                    cleaned
                )
                if owner and owner.session_id != existing.session_id:
                    raise ConflictError("Native conversation already has an owner.")
            if existing.external_session_id == cleaned:
                return existing
            require_session_binding_transition(
                existing.binding_status, SessionBindingStatus.BOUND
            )
            updated = dataclasses.replace(
                existing,
                binding_status=SessionBindingStatus.BOUND,
                external_session_id=cleaned,
                version=existing.version + 1,
                updated_at_ms=t_now,
            )
            uow.sessions.update(updated, expected_version=existing.version)
            return updated


class IssueTicketHandler:
    """Control Plane manual AccessTicket (`mam1.`) issuance ONLY for non-enrolled pull_only / http_push sessions."""

    def __init__(
        self,
        *,
        idempotency: IdempotencyExecutor,
        qualifier: EntityQualifier,
        policy: ServerSecurityPolicy,
    ) -> None:
        self._idempotency = idempotency
        self._qualifier = qualifier
        self._policy = policy

    def handle(
        self,
        *,
        caller: ControlActor,
        operation_id: str,
        target_session_ref: NamedEntityRef,
        ttl_seconds: int | None = None,
    ) -> dict[str, Any]:
        _require_control_actor(caller)
        if ttl_seconds is not None:
            if type(ttl_seconds) is not int or ttl_seconds < 1:
                raise ValidationError("ttl_seconds must be a positive integer.")
            if ttl_seconds > self._policy.max_ticket_ttl_seconds:
                raise PermissionDeniedError(
                    f"ttl_seconds {ttl_seconds} exceeds max_ticket_ttl_seconds ({self._policy.max_ticket_ttl_seconds})."
                )

        fp_payload = {
            "target_session": target_session_ref.to_dict(),
            "ttl_seconds": ttl_seconds,
        }
        minted_once_token: list[str] = []

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            session, agent = self._qualifier.qualify_session(
                uow, target_session_ref, require_active=True
            )
            if session.enrollment_id is not None:
                raise ConflictError(
                    "Cannot manually issue an AccessTicket for an auto-enrolled AgentSession; "
                    "its credentials are managed exclusively by its AgentEnrollmentToken and active lease."
                )
            if agent.wakeup_mode is AgentWakeupMode.SDK_DRIVER:
                raise ConflictError(
                    "Cannot manually issue a static AccessTicket for a managed sdk_driver AgentSession; "
                    "runtime credentials are minted and rotated exclusively by DeliveryOrchestrator."
                )

            expires_at_ms = (
                t_now + ttl_seconds * 1000 if ttl_seconds is not None else None
            )
            ticket_id = f"tk_{uuid.uuid4().hex[:24]}"
            bearer_token, secret_hash = mint_bearer_token(ticket_id)
            minted_once_token.append(bearer_token)
            ticket = AccessTicket(
                ticket_id=ticket_id,
                status=TicketStatus.ACTIVE,
                secret_sha256=secret_hash,
                session_id=session.session_id,
                ticket_origin=TicketOrigin.MANUAL,
                issued_by_actor=caller.actor_key,
                expires_at_ms=expires_at_ms,
                issued_by_enrollment_id=None,
                issued_by_lease_id=None,
                issued_by_runtime_id=None,
                version=0,
                created_at_ms=t_now,
                updated_at_ms=t_now,
            )
            uow.tickets.insert(ticket)
            return {"ticket": serialize_ticket_metadata(ticket)}

        receipt, replayed = self._idempotency.execute(
            caller=caller,
            command_name="control_ticket_issue",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
        )
        if not replayed and minted_once_token:
            return {
                **receipt,
                "bearer_token": minted_once_token[0],
                "replayed": False,
                "secret_retrievable": True,
            }
        return {
            **receipt,
            "bearer_token": None,
            "recovery_hint": "Secret is never persisted and cannot be retrieved on replay; revoke this ticket and issue a new one with a new operation_id.",
            "replayed": True,
            "secret_retrievable": False,
        }


class RevokeTicketHandler:
    def __init__(
        self, *, on_committed: Callable[[str], None], idempotency: IdempotencyExecutor
    ) -> None:
        self._on_committed = on_committed
        self._idempotency = idempotency

    def handle(
        self,
        *,
        caller: ControlActor,
        operation_id: str,
        ticket_id: str,
    ) -> dict[str, Any]:
        _require_control_actor(caller)
        require_identity(ticket_id, field_name="ticket_id", max_length=64)
        fp_payload = {"ticket_id": ticket_id}

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            ticket = uow.tickets.get_by_id(ticket_id)
            if ticket is None:
                raise NotFoundError(f"AccessTicket '{ticket_id}' was not found.")
            if ticket.status is not TicketStatus.REVOKED:
                require_ticket_transition(ticket.status, TicketStatus.REVOKED)
                ticket = dataclasses.replace(
                    ticket,
                    status=TicketStatus.REVOKED,
                    version=ticket.version + 1,
                    updated_at_ms=t_now,
                )
                uow.tickets.update(ticket, expected_version=ticket.version - 1)
            return {"ticket": serialize_ticket_metadata(ticket)}

        receipt, replayed = self._idempotency.execute(
            caller=caller,
            command_name="control_ticket_revoke",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
        )
        if not replayed:
            self._on_committed(ticket_id)
        return receipt


def _cancel_pending_invitations_for_session(
    uow: UnitOfWork,
    session: AgentSession,
    *,
    actor_key: str,
    reason: str,
    t_now: int,
) -> tuple[int, ...]:
    affected_chat_ids: list[int] = []
    after_id = 0
    while True:
        pending = uow.invitations.list_invitations(
            target_principal=session.principal,
            status=InvitationStatus.PENDING,
            after_id=after_id,
            limit=100,
        )
        if not pending:
            break
        for inv in pending:
            chat = uow.chats.get_by_id(inv.chat_id)
            if chat is None:
                continue
            _, seq = ChatEventAppender.append_audit(
                uow,
                chat=chat,
                event_type="invitation_cancelled",
                actor_key=actor_key,
                actor_member_id=None,
                payload={
                    "invitation_id": format_entity_id(
                        inv.invitation_id, entity_kind="invitation"
                    ),
                    "reason": reason,
                    "target_principal": inv.target_principal.key,
                },
                now_ms=t_now,
            )
            cancelled = dataclasses.replace(
                inv,
                status=InvitationStatus.CANCELLED,
                decision_reason=reason,
                settled_event_sequence=seq,
                version=inv.version + 1,
                updated_at_ms=t_now,
            )
            uow.invitations.update(cancelled, expected_version=inv.version)
            affected_chat_ids.append(inv.chat_id)
        after_id = pending[-1].invitation_id
    return tuple(affected_chat_ids)


def _list_all_sessions_for_agent(
    uow: UnitOfWork, *, agent_id: int
) -> list[AgentSession]:
    collected: list[AgentSession] = []
    after_id = 0
    while True:
        batch = uow.sessions.list_sessions(
            agent_id=agent_id,
            active_only=False,
            after_id=after_id,
            limit=200,
        )
        if not batch:
            break
        collected.extend(batch)
        after_id = batch[-1].session_id
    return collected


class DeleteAgentHandler:
    """Control-Plane permanent deletion of a RegisteredAgent, its inactive child sessions, and pending environment-specific requests."""

    def __init__(
        self,
        *,
        on_committed: Callable[[tuple[str, ...], tuple[str, ...]], None],
        idempotency: IdempotencyExecutor,
        qualifier: EntityQualifier,
        policy: ServerSecurityPolicy | None = None,
    ) -> None:
        self._on_committed = on_committed
        self._idempotency = idempotency
        self._qualifier = qualifier
        self._policy = policy or ServerSecurityPolicy()
        self._on_agent_disabled: Callable[[int], None] | None = None
        self._on_session_closed: Callable[[int], None] | None = None
        self._on_outbox_enqueued: Callable[[], None] | None = None
        self._on_approval_updated: Callable[[str], None] | None = None

    def bind_runtime_hooks(
        self,
        *,
        on_agent_disabled: Callable[[int], None] | None = None,
        on_session_closed: Callable[[int], None] | None = None,
        on_outbox_enqueued: Callable[[], None] | None = None,
        on_approval_updated: Callable[[str], None] | None = None,
    ) -> None:
        self._on_agent_disabled = on_agent_disabled
        self._on_session_closed = on_session_closed
        self._on_outbox_enqueued = on_outbox_enqueued
        self._on_approval_updated = on_approval_updated

    def handle(
        self,
        *,
        caller: ControlActor,
        operation_id: str,
        agent_ref: NamedEntityRef,
    ) -> dict[str, Any]:
        _require_control_actor(caller)
        fp_payload = {"agent": agent_ref.to_dict()}
        deleted_agent_ids: list[int] = []
        deleted_session_ids: list[int] = []
        rejected_approval_ids: list[str] = []
        enqueued_any = False

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            nonlocal enqueued_any
            existing = self._qualifier.qualify_agent(
                uow, agent_ref, require_active=False
            )
            sessions = _list_all_sessions_for_agent(uow, agent_id=existing.agent_id)
            deleting_session_id_set = {s.session_id for s in sessions}

            blocking: list[str] = []
            for sess in sessions:
                active_chats = uow.members.count_active_chats_for_principal(
                    sess.principal
                )
                if active_chats > 0:
                    blocking.append(f"{sess.name} ({active_chats} 个活跃聊天)")
            if blocking:
                raise ConflictError(
                    "无法删除该 Agent：其下仍有会话处于活跃聊天中（"
                    + "、".join(blocking)
                    + "）。请先将这些会话移出活跃聊天或关闭/删除对应聊天。"
                )

            # Reject pending environment-specific approvals targeting this agent in the SAME tx.
            after_req_id = ""
            while True:
                pending_approvals = uow.approvals.list_requests(
                    status=ApprovalStatus.PENDING,
                    target_agent_id=existing.agent_id,
                    after_id=after_req_id,
                    limit=100,
                )
                if not pending_approvals:
                    break
                for req in pending_approvals:
                    after_req_id = req.request_id
                    rejected = dataclasses.replace(
                        req,
                        status=ApprovalStatus.REJECTED,
                        decision_reason="target_agent_deleted",
                        decided_by_actor=caller.actor_key,
                        decided_at_ms=t_now,
                        version=req.version + 1,
                        updated_at_ms=t_now,
                    )
                    uow.approvals.update(rejected, expected_version=req.version)
                    rejected_approval_ids.append(req.request_id)
                    if req.requester_session_id not in deleting_session_id_set:
                        req_sess = uow.sessions.get_by_id(req.requester_session_id)
                        req_ag = (
                            uow.agents.get_by_id(req_sess.agent_id)
                            if req_sess is not None
                            else None
                        )
                        if (
                            req_sess is not None
                            and req_sess.status is AgentSessionStatus.ACTIVE
                            and req_ag is not None
                            and req_ag.status is AgentStatus.ACTIVE
                            and req_ag.wakeup_mode
                            in {AgentWakeupMode.SDK_DRIVER, AgentWakeupMode.HTTP_PUSH}
                        ):
                            uow.delivery_tasks.insert(
                                DeliveryTask(
                                    delivery_id=f"dlv_{uuid.uuid4().hex[:24]}",
                                    delivery_kind=DeliveryKind.APPROVAL_RESULT,
                                    delivery_timing=DeliveryTiming.LATER,
                                    chat_id=None,
                                    target_session_id=req_sess.session_id,
                                    target_member_id=None,
                                    joined_after_sequence=None,
                                    target_invitation_id=None,
                                    approval_request_id=req.request_id,
                                    from_sequence=None,
                                    through_sequence=None,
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
                            )
                            enqueued_any = True

            deleted_ticket_ids: list[str] = []
            cancelled_invitation_chat_ids: list[int] = []
            for sess in sessions:
                cancelled_invitation_chat_ids.extend(
                    _cancel_pending_invitations_for_session(
                        uow,
                        sess,
                        actor_key=caller.actor_key,
                        reason="parent_agent_deleted",
                        t_now=t_now,
                    )
                )
                uow.delivery_states.detach_session(
                    session_id=sess.session_id, now_ms=t_now
                )
                uow.delivery_tasks.delete_for_session(sess.session_id)
                deleted_ticket_ids.extend(
                    uow.tickets.delete_for_session(sess.session_id)
                )
                lease = uow.runtime_leases.get_by_session(sess.session_id)
                if lease and lease.lease_expires_at_ms > t_now:
                    raise ConflictError(
                        "Close the active runtime before removing its environment."
                    )
                uow.sessions.delete(sess.session_id)
                deleted_session_ids.append(sess.session_id)

            deleted_enrollment_ids = list(
                uow.enrollment_tokens.delete_for_agent(existing.agent_id)
            )
            uow.agents.delete(existing.agent_id)
            deleted_agent_ids.append(existing.agent_id)
            return {
                "cancelled_invitation_chat_ids": [
                    format_entity_id(cid, entity_kind="chat")
                    for cid in sorted(set(cancelled_invitation_chat_ids))
                ],
                "deleted_agent": NamedEntityRef.of(
                    existing.name, existing.agent_id, entity_kind="agent"
                ).to_dict(),
                "deleted_enrollment_ids": deleted_enrollment_ids,
                "deleted_session_count": len(sessions),
                "deleted_ticket_ids": deleted_ticket_ids,
                "rejected_approval_request_ids": list(rejected_approval_ids),
            }

        receipt, replayed = self._idempotency.execute(
            caller=caller,
            command_name="agent_delete",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
        )
        if not replayed:
            self._on_committed(
                tuple(receipt["deleted_ticket_ids"]),
                tuple(receipt["cancelled_invitation_chat_ids"]),
            )
        if not replayed:
            if self._on_session_closed is not None:
                for sid in deleted_session_ids:
                    self._on_session_closed(sid)
            if deleted_agent_ids and self._on_agent_disabled is not None:
                self._on_agent_disabled(deleted_agent_ids[0])
            if self._on_approval_updated is not None:
                for rid in rejected_approval_ids:
                    self._on_approval_updated(rid)
            if enqueued_any and self._on_outbox_enqueued is not None:
                self._on_outbox_enqueued()
        return receipt


class DeleteSessionHandler:
    """Control-Plane permanent deletion of an AgentSession without erasing immutable chat or approval audit history."""

    def __init__(
        self,
        *,
        on_committed: Callable[[tuple[str, ...], tuple[str, ...]], None],
        idempotency: IdempotencyExecutor,
        qualifier: EntityQualifier,
    ) -> None:
        self._on_committed = on_committed
        self._idempotency = idempotency
        self._qualifier = qualifier
        self._on_session_closed: Callable[[int], None] | None = None

    def bind_session_closed_hook(self, hook: Callable[[int], None]) -> None:
        self._on_session_closed = hook

    def handle(
        self,
        *,
        caller: ControlActor,
        operation_id: str,
        session_ref: NamedEntityRef,
    ) -> dict[str, Any]:
        _require_control_actor(caller)
        fp_payload = {"session": session_ref.to_dict()}
        deleted_session_ids: list[int] = []

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            existing, _agent = self._qualifier.qualify_session(
                uow, session_ref, require_active=False
            )
            active_chats = uow.members.count_active_chats_for_principal(
                existing.principal
            )
            if active_chats > 0:
                raise ConflictError(
                    f"无法删除会话「{existing.name}」：它仍在 {active_chats} 个活跃聊天中。"
                    "请先将其移出活跃聊天或关闭/删除对应聊天后再删除。"
                )

            cancelled_chat_ids = _cancel_pending_invitations_for_session(
                uow,
                existing,
                actor_key=caller.actor_key,
                reason="target_session_deleted",
                t_now=t_now,
            )
            uow.delivery_states.detach_session(
                session_id=existing.session_id, now_ms=t_now
            )
            uow.delivery_tasks.delete_for_session(existing.session_id)
            deleted_ticket_ids = list(
                uow.tickets.delete_for_session(existing.session_id)
            )
            lease = uow.runtime_leases.get_by_session(existing.session_id)
            if lease and lease.lease_expires_at_ms > t_now:
                raise ConflictError(
                    "Close the active runtime before removing its conversation binding."
                )
            uow.sessions.delete(existing.session_id)
            deleted_session_ids.append(existing.session_id)
            return {
                "cancelled_invitation_chat_ids": [
                    format_entity_id(cid, entity_kind="chat")
                    for cid in sorted(set(cancelled_chat_ids))
                ],
                "deleted_session": NamedEntityRef.of(
                    existing.name, existing.session_id, entity_kind="session"
                ).to_dict(),
                "deleted_ticket_ids": deleted_ticket_ids,
            }

        receipt, replayed = self._idempotency.execute(
            caller=caller,
            command_name="session_delete",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
        )
        if not replayed:
            self._on_committed(
                tuple(receipt["deleted_ticket_ids"]),
                tuple(receipt["cancelled_invitation_chat_ids"]),
            )
        if not replayed and deleted_session_ids and self._on_session_closed is not None:
            self._on_session_closed(deleted_session_ids[0])
        return receipt


class DeleteTicketHandler:
    """Control-Plane permanent deletion of revoked AccessTickets."""

    def __init__(
        self, *, on_committed: Callable[[], None], idempotency: IdempotencyExecutor
    ) -> None:
        self._on_committed = on_committed
        self._idempotency = idempotency

    def handle(
        self,
        *,
        caller: ControlActor,
        operation_id: str,
        ticket_id: str,
    ) -> dict[str, Any]:
        _require_control_actor(caller)
        require_identity(ticket_id, field_name="ticket_id", max_length=64)
        fp_payload = {"ticket_id": ticket_id}

        def _exec(uow: UnitOfWork, _t_now: int) -> dict[str, Any]:
            ticket = uow.tickets.get_by_id(ticket_id)
            if ticket is None:
                raise NotFoundError(f"AccessTicket '{ticket_id}' was not found.")
            if ticket.status is TicketStatus.ACTIVE:
                raise ConflictError(
                    "无法直接删除仍处于 active 状态的票据；请先吊销后再删除。"
                )
            uow.tickets.delete(ticket.ticket_id)
            return {"deleted_ticket_id": ticket.ticket_id}

        receipt, replayed = self._idempotency.execute(
            caller=caller,
            command_name="ticket_delete",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
        )
        if not replayed:
            self._on_committed()
        return receipt


class InspectAgentRuntimeHandler:
    """Control-Plane ONLY native conversation & private execution history reader."""

    def __init__(
        self,
        *,
        tx: TransactionManager,
        drivers: AgentDriverRegistry,
        policy: ServerSecurityPolicy | None = None,
    ) -> None:
        self._tx = tx
        self._drivers = drivers
        self._policy = policy or ServerSecurityPolicy()

    async def list_conversations(
        self,
        *,
        caller: ControlActor,
        agent_id: int,
        external_session_id: str | None = None,
        workspace_root: str | None = None,
    ) -> dict[str, Any]:
        _require_control_actor(caller)

        def load_environment():
            with self._tx.read() as uow:
                agent = uow.agents.get_by_id(agent_id)
                if agent is None:
                    raise NotFoundError(
                        f"RegisteredAgent id '{format_entity_id(agent_id, entity_kind='agent')}' was not found."
                    )
            return agent

        agent = await self._tx.run(load_environment)
        is_posix = agent.transport_kind is TransportKind.SSH_PROCESS
        norm_filter_ws: str | None = None
        if workspace_root is not None and workspace_root.strip():
            norm_filter_ws = normalize_workspace_path(
                workspace_root,
                field_name="workspace_root",
                require_posix=is_posix,
            )
            self._policy.validate_workspace_path_allowed(
                norm_filter_ws,
                is_posix=is_posix,
                field_name="workspace_root",
            )
        driver = self._drivers.require(agent.driver_kind)
        if not driver.capabilities.supports_managed_execution:
            raise ValidationError(
                f"Driver '{agent.driver_kind.value}' does not currently support managed conversation inspection."
            )
        if external_session_id is not None:
            if norm_filter_ws is not None:
                raise ValidationError(
                    "Exact native lookup must not be scoped by a caller-supplied directory."
                )
            key = canonical_native_id(
                agent.native_conversation_namespace(), external_session_id
            )
            exact = await driver.resolve_conversation_workspace(
                agent=agent, external_session_id=key
            )
            if (
                canonical_native_id(
                    agent.native_conversation_namespace(), exact.external_session_id
                )
                != key
            ):
                raise ConflictError(
                    "The driver returned a different native conversation."
                )
            summaries = (exact,)
        else:
            summaries = await driver.list_conversations(
                agent=agent, workspace_root=norm_filter_ws
            )

        def resolve_owners():
            with self._tx.read() as uow:
                current = uow.agents.get_by_id(agent_id)
                if current is None or current.version != agent.version:
                    raise ConflictError(
                        "The execution environment changed during native lookup."
                    )
                index = NativeConversationIndex(
                    uow,
                    agent.native_conversation_namespace(),
                    external_id=key if external_session_id is not None else None,
                )
            return index

        index = await self._tx.run(resolve_owners)
        filtered_items: list[dict[str, Any]] = []
        filtered_unverified_count = 0
        for s in summaries:
            workspace = s.workspace
            if self._policy.allowed_workspace_roots:
                if not workspace.candidates:
                    filtered_unverified_count += 1
                    continue
                if not all(
                    self._policy.is_workspace_path_allowed(path, is_posix=is_posix)
                    for path in workspace.candidates
                ):
                    continue
            filtered_items.append(
                {
                    **index.review(s.external_session_id),
                    "external_session_id": s.external_session_id,
                    "title": s.title,
                    "updated_at_ms": s.updated_at_ms,
                    "workspace_root": workspace.root,
                    "workspace_root_source": workspace.status,
                    "workspace_candidates": list(workspace.candidates)
                    if workspace.status == "conflict"
                    else [],
                    "workspace_revision": workspace.revision(
                        agent,
                        canonical_native_id(
                            agent.native_conversation_namespace(), s.external_session_id
                        ),
                    ),
                }
            )
        return {
            "agent": NamedEntityRef.of(
                agent.name, agent.agent_id, entity_kind="agent"
            ).to_dict(),
            "conversations": filtered_items,
            "filtered_unverified_count": filtered_unverified_count,
        }

    async def read_private_history(
        self,
        *,
        caller: ControlActor,
        session_id: int,
        limit: int = 100,
    ) -> dict[str, Any]:
        _require_control_actor(caller)

        def load_target():
            with self._tx.read() as uow:
                session = uow.sessions.get_by_id(session_id)
                if session is None:
                    raise NotFoundError(
                        f"AgentSession id '{format_entity_id(session_id, entity_kind='session')}' was not found."
                    )
                if (
                    not self._policy.allow_control_plane_direct_chat_audit
                    and uow.members.has_any_direct_chat_membership(session.principal)
                ):
                    raise PermissionDeniedError(
                        "Private execution history is protected because this AgentSession participates (or has participated) in a private DirectChat.",
                        code=DomainErrorCode.DIRECT_CHAT_PRIVACY_PROTECTED,
                    )
                agent = uow.agents.get_by_id(session.agent_id)
                if agent is None:
                    raise NotFoundError(
                        f"RegisteredAgent id '{session.agent_id}' was not found."
                    )
            return session, agent

        session, agent = await self._tx.run(load_target)
        if session.external_session_id is None:
            return {
                "messages": [],
                "session": NamedEntityRef.of(
                    session.name, session.session_id, entity_kind="session"
                ).to_dict(),
            }
        driver = self._drivers.require(agent.driver_kind)
        if not driver.capabilities.supports_managed_execution:
            raise ValidationError(
                f"Driver '{agent.driver_kind.value}' does not currently support private history inspection."
            )
        messages = await driver.read_private_history(
            agent=agent,
            external_session_id=session.external_session_id,
            workspace_root=session.workspace_root,
            limit=limit,
        )
        return {
            "messages": [
                {
                    "blocks": [
                        {
                            "content": b.content,
                            "kind": b.kind,
                            "tool_call_id": b.tool_call_id,
                            "tool_name": b.tool_name,
                        }
                        for b in m.blocks
                    ],
                    "created_at_ms": m.created_at_ms,
                    "message_id": m.message_id,
                    "role": m.role,
                }
                for m in messages
            ],
            "session": NamedEntityRef.of(
                session.name, session.session_id, entity_kind="session"
            ).to_dict(),
        }
