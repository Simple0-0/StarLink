"""Peer discovery of managed environments (`collab_query:environments`) and workspace-aware autonomous `agent_add:create`."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from multi_agent_mcp.application.common.caller import (
    CallerContext,
    revalidate_live_ticket_and_lease,
)
from multi_agent_mcp.application.common.entity_qualifier import EntityQualifier
from multi_agent_mcp.application.common.idempotency import IdempotencyExecutor
from multi_agent_mcp.application.common.security_policy import ServerSecurityPolicy
from multi_agent_mcp.application.registry.handlers import CreateSessionHandler
from multi_agent_mcp.application.registry.project_handlers import (
    apply_projects,
    require_projects,
)
from multi_agent_mcp.application.registry.targeted_requests import (
    insert_targeted_request,
)
from multi_agent_mcp.domain.canonical import (
    canonical_sha256,
    format_entity_id,
    now_ms,
    parse_entity_id,
    parse_optional_after_id,
    require_identity,
    require_session_description,
    require_single_line_name,
)
from multi_agent_mcp.domain.errors import (
    ConflictError,
    DomainErrorCode,
    PermissionDeniedError,
    ValidationError,
)
from multi_agent_mcp.domain.model.agent import (
    DRIVER_SUPPORTS_SANDBOX,
    AgentDriverKind,
    AgentSession,
    AgentWakeupMode,
    RegisteredAgent,
    session_runtime_config_from_dict,
)
from multi_agent_mcp.domain.model.approval import ApprovalKind
from multi_agent_mcp.domain.model.common import NamedEntityRef
from multi_agent_mcp.domain.model.project import (
    parse_project_ids,
    project_ids_field,
    public_project_ids,
)
from multi_agent_mcp.domain.model.workspace_selection import (
    SessionCreationIntent,
    SessionWorkspaces,
    WorkspaceSelection,
)
from multi_agent_mcp.domain.ports.driver import AgentDriverRegistry
from multi_agent_mcp.domain.ports.repositories import TransactionManager, UnitOfWork


class ManagedAgentInstantiation:
    """Uniform autonomous discovery and creation of managed AgentSessions (zero A->B grants, zero creator privilege)."""

    def __init__(
        self,
        *,
        tx: TransactionManager,
        idempotency: IdempotencyExecutor,
        policy: ServerSecurityPolicy,
        drivers: AgentDriverRegistry,
        sessions: CreateSessionHandler,
        on_directory_updated: Callable[[], None],
        on_approval_updated: Callable[[str], None],
    ) -> None:
        self._tx = tx
        self._commands = idempotency
        self._policy = policy
        self._drivers = drivers
        self._sessions = sessions
        self._on_directory_updated = on_directory_updated
        self._on_approval_updated = on_approval_updated

    def _instantiability_status(
        self, agent: RegisteredAgent
    ) -> tuple[bool, str | None, bool]:
        """Returns `(instantiable, non_instantiable_reason, supports_model_listing)`."""
        driver = self._drivers.get(agent.driver_kind)
        supports_models = bool(
            driver is not None and driver.capabilities.supports_model_listing
        )
        supports_exec = bool(
            driver is not None and driver.capabilities.supports_managed_execution
        )
        if not supports_exec:
            return False, "managed_execution_not_available", supports_models
        return True, None, supports_models

    def list_environments(
        self,
        *,
        caller: CallerContext,
        keyword: str | None = None,
        after_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """`collab_query(action='environments')`: lists ALL active sdk_driver environments (including instantiable=false)."""
        caller.require_tool("collab_query:environments")
        if type(limit) is not int or not (1 <= limit <= 200):
            raise ValidationError("limit must be between 1 and 200.")
        cursor = parse_optional_after_id(after_id, entity_kind="environment")
        collected: list[RegisteredAgent] = []

        with self._tx.read() as uow:
            revalidate_live_ticket_and_lease(
                uow,
                ticket_id=caller.ticket.ticket_id,
                required_tool="collab_query:environments",
                current_ms=now_ms(),
            )
            while len(collected) < limit:
                batch = uow.agents.list_agents(
                    include_disabled=False,
                    keyword=keyword,
                    after_id=cursor,
                    limit=limit,
                )
                if not batch:
                    break
                for agent in batch:
                    cursor = agent.agent_id
                    if agent.wakeup_mode is not AgentWakeupMode.SDK_DRIVER:
                        continue
                    collected.append(agent)
                    if len(collected) >= limit:
                        break
                if len(batch) < limit:
                    break

        items: list[dict[str, Any]] = []
        for agent in collected:
            instantiable, reason, supports_models = self._instantiability_status(agent)
            items.append(
                {
                    "environment": NamedEntityRef.of(
                        agent.name, agent.agent_id, entity_kind="environment"
                    ).to_dict(),
                    "allowed_permission_modes": sorted(agent.allowed_permission_modes),
                    "allows_native_default_permission_mode": agent.allows_native_default_permission_mode(),
                    "default_model": agent.default_model,
                    **agent.workspace_choices(),
                    "description": agent.description,
                    "driver_kind": agent.driver_kind.value,
                    "instantiable": instantiable,
                    "max_live_agents": agent.max_live_sessions,
                    "model_catalog_status": agent.model_catalog.status,
                    "non_instantiable_reason": reason,
                    "permission_mode_required": agent.permission_mode_required(),
                    "supports_model_listing": supports_models,
                }
            )

        return {
            "environments": items,
            "next_after_id": (
                format_entity_id(collected[-1].agent_id, entity_kind="environment")
                if len(collected) == limit
                else None
            ),
        }

    def instantiate(
        self,
        *,
        caller: CallerContext,
        operation_id: str,
        agent_ref: NamedEntityRef,
        name: str,
        workspace: WorkspaceSelection,
        model: str,
        description: str = "",
        initial_prompt: str = "",
        additional_workspaces: list[WorkspaceSelection]
        | tuple[WorkspaceSelection, ...]
        | None = None,
        expected_workspaces_version: int | None = None,
        permission_mode: str | None = None,
        effort: str | None = None,
        sandbox: bool | None = None,
        project_ids: list[str] | tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """`agent_add:create`: creates a brand-new discoverable managed AgentSession or requests approval for the missing directories."""
        caller.require_tool("agent_add:create")
        clean_name = require_single_line_name(name, field_name="name", max_length=128)
        clean_desc = require_session_description(
            description, field_name="description", max_length=512
        )
        if additional_workspaces is not None and not isinstance(
            additional_workspaces, (list, tuple)
        ):
            raise ValidationError("additional_workspaces must be a list of selections.")
        extras = tuple(additional_workspaces or ())
        if not isinstance(workspace, WorkspaceSelection) or not all(
            isinstance(w, WorkspaceSelection) for w in extras
        ):
            raise ValidationError("Every workspace requires a kind and value.")
        if not isinstance(model, str) or not model.strip():
            raise ValidationError(
                "`model` is required when creating a managed Agent; default_model is never auto-filled."
            )
        clean_model = require_identity(
            model.strip(), field_name="model", max_length=128
        )

        if expected_workspaces_version is not None:
            if (
                type(expected_workspaces_version) is not int
                or expected_workspaces_version < 0
            ):
                raise ValidationError(
                    "`expected_workspaces_version` must be a non-negative integer."
                )

        clean_pm: str | None = None
        if permission_mode is not None:
            clean_pm = require_identity(
                permission_mode, field_name="permission_mode", max_length=64
            )

        clean_effort: str | None = None
        if effort is not None:
            clean_effort = require_identity(effort, field_name="effort", max_length=64)

        if sandbox is not None:
            if type(sandbox) is not bool:
                raise ValidationError("`sandbox` must be a boolean.")
            if not sandbox:
                raise ValidationError(
                    "`sandbox` may only be set to true to tighten isolation (cannot relax environment isolation)."
                )

        projects = parse_project_ids(project_ids)
        fp_payload = {
            **project_ids_field(projects),
            "additional_workspaces": [w.to_dict() for w in extras],
            "agent": agent_ref.to_dict(),
            "description": clean_desc,
            **({"initial_prompt": initial_prompt} if initial_prompt != "" else {}),
            "effort": clean_effort,
            "expected_workspaces_version": expected_workspaces_version,
            "model": clean_model,
            "name": clean_name,
            "permission_mode": clean_pm,
            "sandbox": sandbox,
            "workspace": workspace.to_dict(),
        }

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            agent = EntityQualifier.qualify_agent(uow, agent_ref, require_active=True)
            if agent.wakeup_mode is not AgentWakeupMode.SDK_DRIVER:
                raise ValidationError(
                    f"Agent '{agent.name}' has wakeup_mode='{agent.wakeup_mode.value}' and cannot be instantiated."
                )
            instantiable, reason, _ = self._instantiability_status(agent)
            if not instantiable:
                raise ConflictError(
                    f"Agent '{agent.name}' does not currently support managed execution ({reason})."
                )

            if (
                expected_workspaces_version is not None
                and expected_workspaces_version != agent.workspaces_version
            ):
                raise ConflictError(
                    f"Agent '{agent.name}' workspaces_version changed "
                    f"(expected {expected_workspaces_version}, actual {agent.workspaces_version}); "
                    "refresh collab_query(action='environments') before instantiating.",
                    code=DomainErrorCode.TARGET_AGENT_VERSION_CONFLICT,
                    details=agent.workspace_choices(),
                )

            workspaces = SessionWorkspaces.resolve(
                agent, primary=workspace, additional=extras
            )
            primary_entry, *resolved_extras = workspaces.entries

            if sandbox is not None and agent.driver_kind not in DRIVER_SUPPORTS_SANDBOX:
                raise ValidationError(
                    f"Driver '{agent.driver_kind.value}' does not support the `sandbox` parameter."
                )

            # Resolve & enforce allowed_permission_modes (None = follow native CLI default when allowed)
            resolved_pm: str | None = None
            if clean_pm is not None:
                if (
                    agent.allowed_permission_modes
                    and clean_pm not in agent.allowed_permission_modes
                ):
                    raise PermissionDeniedError(
                        f"Permission mode '{clean_pm}' is not allowed on agent '{agent.name}' "
                        f"(allowed: {sorted(agent.allowed_permission_modes)})."
                    )
                resolved_pm = clean_pm
            elif agent.permission_mode_required():
                raise ValidationError(
                    f"`permission_mode` is required for agent '{agent.name}' because its "
                    f"allowed_permission_modes ({sorted(agent.allowed_permission_modes)}) excludes the native baseline mode."
                )

            rt_dict: dict[str, Any] = {}
            if agent.driver_kind is AgentDriverKind.CLAUDE_CODE:
                if resolved_pm is not None:
                    rt_dict["permission_mode"] = resolved_pm
                if clean_effort is not None:
                    rt_dict["effort"] = clean_effort
            elif agent.driver_kind is AgentDriverKind.ANTIGRAVITY_CLI:
                if resolved_pm is not None:
                    rt_dict["mode"] = resolved_pm
                if clean_effort is not None:
                    rt_dict["effort"] = clean_effort
                if sandbox is not None:
                    rt_dict["sandbox"] = True
            elif agent.driver_kind is AgentDriverKind.CODEX:
                if resolved_pm is not None:
                    rt_dict["approval_policy"] = resolved_pm
                if clean_effort is not None:
                    rt_dict["effort"] = clean_effort
                if sandbox is not None:
                    rt_dict["sandbox_mode"] = "read-only"
            elif agent.driver_kind in (
                AgentDriverKind.OPENCODE,
                AgentDriverKind.GROK_BUILD,
            ):
                if resolved_pm is not None:
                    rt_dict["mode"] = resolved_pm
                if clean_effort is not None:
                    rt_dict["effort"] = clean_effort

            rt_cfg = session_runtime_config_from_dict(
                driver_kind=agent.driver_kind, data=rt_dict
            )

            session = self._sessions.prepare_session(
                agent=agent,
                t_now=t_now,
                name=clean_name,
                description=clean_desc,
                initial_prompt=initial_prompt,
                discoverable=True,
                workspace_root=primary_entry.path,
                additional_workspaces=tuple(e.path for e in resolved_extras),
                external_session_id=None,
                model=clean_model,
                runtime_config=rt_cfg,
                require_model_for_managed=True,
            )
            if workspaces.additions:
                require_projects(uow, projects)
                intent: SessionCreationIntent = {
                    **project_ids_field(projects),
                    "session": NamedEntityRef.of(
                        session.name, session.session_id, entity_kind="session"
                    ).to_dict(),
                    "description": session.description,
                    "initial_prompt": session.initial_prompt,
                    "model": clean_model,
                    "runtime_config": session.runtime_config.to_dict(),
                    "environment": self._environment_digest(agent),
                    "expected_workspaces_version": expected_workspaces_version,
                    "workspaces": workspaces.to_review(),
                    "workspace_source": workspaces.source,
                }
                request = insert_targeted_request(
                    uow,
                    kind=ApprovalKind.ADD_WORKSPACE,
                    caller=caller,
                    target_agent=agent,
                    display_name=session.name,
                    dedup_key=f"instantiate:{session.session_id}",
                    canon={"session_creation": intent},
                    t_now=t_now,
                    ttl_ms=self._policy.approval_request_ttl_ms,
                )
                return {
                    "status": "pending_approval",
                    "request_id": request.request_id,
                    "requested_project_ids": public_project_ids(projects),
                }

            uow.sessions.insert(session)
            apply_projects(uow, "session", session.session_id, add=projects)
            return {
                "status": "created",
                "additional_workspaces": [e.name for e in resolved_extras],
                "environment": NamedEntityRef.of(
                    agent.name, agent.agent_id, entity_kind="environment"
                ).to_dict(),
                "model": session.model,
                "model_catalog_match": session.model_catalog_match.value,
                "permission_mode": session.runtime_config.permission_mode_value,
                "agent": NamedEntityRef.of(
                    session.name, session.session_id, entity_kind="agent"
                ).to_dict(),
                "workspace": primary_entry.name,
                "workspace_source": workspaces.source,
                "applied_project_ids": public_project_ids(projects),
            }

        receipt, replayed = self._commands.execute(
            caller=caller,
            # The durable operation identity is independent of the public tool name.
            command_name="agent_instantiate",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
            required_tool="agent_add:create",
        )
        if not replayed and receipt["status"] == "pending_approval":
            self._on_approval_updated(receipt["request_id"])
        elif not replayed:
            self._on_directory_updated()
        return receipt

    @staticmethod
    def _environment_digest(agent: RegisteredAgent) -> str:
        return canonical_sha256(
            {
                "agent": agent.agent_id,
                "launch": agent.catalog_source_fingerprint(),
                "callback": agent.mcp_callback.to_dict()
                if agent.mcp_callback
                else None,
                "permission_modes": sorted(agent.allowed_permission_modes),
            }
        )

    def prepare_approved_session(
        self, agent: RegisteredAgent, intent: SessionCreationIntent, *, t_now: int
    ) -> AgentSession:
        expected = intent["expected_workspaces_version"]
        if (
            agent.wakeup_mode is not AgentWakeupMode.SDK_DRIVER
            or not self._instantiability_status(agent)[0]
            or intent["environment"] != self._environment_digest(agent)
            or (expected is not None and expected != agent.workspaces_version)
        ):
            raise ConflictError(
                "Execution environment changed. Cancel and resubmit the creation request.",
                code=DomainErrorCode.TARGET_AGENT_VERSION_CONFLICT,
            )
        primary, *extras = intent["workspaces"]
        return self._sessions.prepare_session(
            agent=agent,
            t_now=t_now,
            discoverable=True,
            reserved_session_id=parse_entity_id(
                intent["session"]["id"], entity_kind="session"
            ),
            name=intent["session"]["name"],
            description=intent["description"],
            initial_prompt=intent["initial_prompt"],
            workspace_root=primary["path"],
            additional_workspaces=tuple(e["path"] for e in extras),
            model=intent["model"],
            require_model_for_managed=True,
            runtime_config=session_runtime_config_from_dict(
                driver_kind=agent.driver_kind, data=intent["runtime_config"]
            ),
        )
