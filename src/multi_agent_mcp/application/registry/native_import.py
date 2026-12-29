"""Control-only admission of a conversation found in the selected native store."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from typing import Any

from multi_agent_mcp.application.common.caller import ControlActor
from multi_agent_mcp.application.common.entity_qualifier import EntityQualifier
from multi_agent_mcp.application.common.idempotency import IdempotencyExecutor
from multi_agent_mcp.application.common.security_policy import ServerSecurityPolicy
from multi_agent_mcp.application.registry.handlers import (
    CreateSessionHandler,
    InspectAgentRuntimeHandler,
    _require_control_actor,
    serialize_session,
)
from multi_agent_mcp.application.registry.native_identity import NativeConversationIndex
from multi_agent_mcp.application.registry.probe_handler import ProbeAgentRuntimeHandler
from multi_agent_mcp.application.registry.project_handlers import apply_projects
from multi_agent_mcp.domain.canonical import parse_entity_id, workspace_path_compare_key
from multi_agent_mcp.domain.errors import ConflictError, NotFoundError, ValidationError
from multi_agent_mcp.domain.model.agent import (
    AgentSession,
    AgentWakeupMode,
    RegisteredAgent,
    TransportKind,
    canonical_native_id,
    session_runtime_config_from_dict,
)
from multi_agent_mcp.domain.model.common import NamedEntityRef
from multi_agent_mcp.domain.model.project import parse_project_ids, project_ids_field
from multi_agent_mcp.domain.ports.repositories import TransactionManager, UnitOfWork


@dataclasses.dataclass(frozen=True)
class VerifiedConversation:
    environment: RegisteredAgent
    external_session_id: str
    workspace_root: str
    additional_workspaces: tuple[str, ...]


class ImportConversationHandler:
    def __init__(
        self,
        *,
        tx: TransactionManager,
        on_committed: Callable[[], None],
        idempotency: IdempotencyExecutor,
        qualifier: EntityQualifier,
        policy: ServerSecurityPolicy,
        inspect: InspectAgentRuntimeHandler,
        probe: ProbeAgentRuntimeHandler,
        sessions: CreateSessionHandler,
    ):
        self._tx = tx
        self._on_committed = on_committed
        self._idempotency = idempotency
        self._qualifier = qualifier
        self._policy = policy
        self._inspect = inspect
        self._probe = probe
        self._sessions = sessions

    async def handle(
        self,
        *,
        caller: ControlActor,
        operation_id: str,
        agent_ref: NamedEntityRef,
        external_session_id: str,
        name: str,
        description: str = "",
        initial_prompt: str = "",
        discoverable: bool = False,
        workspace_name: str | None = None,
        workspace_root: str | None = None,
        workspace_revision: str | None = None,
        additional_workspaces: list[str] | None = None,
        model: str | None = None,
        runtime_config: dict[str, Any] | None = None,
        adopt_session_id: str | None = None,
        project_ids: list[str] | tuple[str, ...] = (),
    ) -> dict[str, Any]:
        _require_control_actor(caller)
        projects = parse_project_ids(project_ids)
        if projects and adopt_session_id is not None:
            raise ValidationError("An adopted session keeps its existing projects.")
        command = dict(
            caller=caller,
            command_name="control_conversation_import",
            operation_id=operation_id,
            fingerprint_payload=dict(
                **project_ids_field(projects),
                agent=agent_ref.to_dict(),
                external_session_id=external_session_id,
                name=name,
                description=description,
                initial_prompt=initial_prompt,
                discoverable=discoverable,
                workspace_name=workspace_name,
                workspace_root=workspace_root,
                workspace_revision=workspace_revision,
                additional_workspaces=additional_workspaces,
                model=model,
                runtime_config=runtime_config,
                adopt_session_id=adopt_session_id,
            ),
        )
        prepared = await self._tx.run(lambda: self._idempotency.prepare(**command))
        if isinstance(prepared, dict):
            return prepared

        def load_target():
            with self._tx.read() as uow:
                env = self._qualifier.qualify_agent(uow, agent_ref, require_active=True)
            return env

        env = await self._tx.run(load_target)
        verified = await self.verify(
            caller=caller,
            env=env,
            external_session_id=external_session_id,
            workspace_name=workspace_name,
            workspace_root=workspace_root,
            workspace_revision=workspace_revision,
            additional_workspaces=additional_workspaces,
        )

        def commit(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            agent = self._qualifier.qualify_agent(uow, agent_ref, require_active=True)
            session, result = self.commit(
                uow,
                t_now=t_now,
                agent=agent,
                verified=verified,
                projects=projects,
                from_approval=False,
                name=name,
                description=description,
                initial_prompt=initial_prompt,
                discoverable=discoverable,
                model=model,
                runtime_config=runtime_config,
                adopt_session_id=adopt_session_id,
            )
            return {
                "session_detail": serialize_session(
                    session, agent=agent, include_runtime_details=True
                ),
                "result": result,
            }

        def publish():
            receipt, replayed = self._idempotency.commit(prepared, action=commit)
            if not replayed:
                self._on_committed()
            return receipt

        return await self._tx.run(publish)

    async def inspect_target(
        self, *, caller: ControlActor, env: RegisteredAgent, key: str
    ) -> dict[str, Any]:
        result = await self._inspect.list_conversations(
            caller=caller, agent_id=env.agent_id, external_session_id=key
        )
        if not result["conversations"]:
            raise NotFoundError(
                "Native conversation is unavailable under the workspace policy."
            )
        return result["conversations"][0]

    async def verify(
        self,
        *,
        caller: ControlActor,
        env: RegisteredAgent,
        external_session_id: str,
        workspace_root: str | None,
        workspace_revision: str | None = None,
        workspace_name: str | None = None,
        additional_workspaces: list[str] | None = None,
    ) -> VerifiedConversation:
        _require_control_actor(caller)
        if env.wakeup_mode is not AgentWakeupMode.SDK_DRIVER:
            raise ValidationError("Import requires a managed environment.")
        ns = env.native_conversation_namespace()
        key = canonical_native_id(ns, external_session_id)
        if workspace_name is not None:
            if workspace_root is not None:
                raise ValidationError("Choose only one workspace.")
            ws = env.find_workspace(workspace_name)
            if ws is None:
                raise ValidationError("Unknown workspace.")
            workspace_root = ws.path
        item = await self.inspect_target(caller=caller, env=env, key=key)
        if (
            workspace_revision is not None
            and workspace_revision != item["workspace_revision"]
        ):
            raise ConflictError("原生工作目录证据已变化，请重新核验并确认。")
        if workspace_root is None:
            workspace_root = item["workspace_root"]
        if not workspace_root:
            raise ValidationError("无法唯一识别主工作目录，请选择候选目录或手动填写。")
        root, extra = self._policy.validate_session_workspaces(
            agent=env,
            workspace_root=workspace_root,
            additional_workspaces=additional_workspaces,
        )
        assert root is not None
        posix = env.transport_kind is TransportKind.SSH_PROCESS
        choices = (
            [item["workspace_root"]]
            if item["workspace_root"]
            else item["workspace_candidates"]
        )
        if choices and workspace_path_compare_key(root, is_posix=posix) not in {
            workspace_path_compare_key(p, is_posix=posix) for p in choices
        }:
            raise ValidationError("所选目录与当前原生对话记录不符，请重新核验。")
        checks = await self._probe.probe_directories_for_agent(
            agent=env, directories=(root, *extra)
        )
        if not checks["reachable"]:
            raise ValidationError("Native workspace is unavailable.")
        return VerifiedConversation(env, key, root, extra)

    def commit(
        self,
        uow: UnitOfWork,
        *,
        t_now: int,
        agent: RegisteredAgent,
        verified: VerifiedConversation,
        projects: tuple[int, ...],
        from_approval: bool,
        name: str,
        discoverable: bool,
        adopt_session_id: str | None = None,
        description: str = "",
        initial_prompt: str = "",
        model: str | None = None,
        runtime_config: dict[str, Any] | None = None,
    ) -> tuple[AgentSession, str]:
        """One publication boundary for direct control import and an approved request."""
        if (
            agent.agent_id != verified.environment.agent_id
            or agent.version != verified.environment.version
        ):
            raise ConflictError("Execution environment changed during native import.")
        ns = agent.native_conversation_namespace()
        key = verified.external_session_id
        root = verified.workspace_root
        extra = verified.additional_workspaces
        expected = (
            parse_entity_id(adopt_session_id, entity_kind="session")
            if adopt_session_id
            else None
        )

        existing = NativeConversationIndex(uow, ns, external_id=key).owner(key)
        if projects and (existing is not None or expected is not None):
            raise ConflictError(
                "Only a new conversation can be assigned initial projects. Existing identities keep their projects."
            )
        if existing is not None and existing.external_session_id is not None:
            if existing.agent_id != agent.agent_id or expected is not None:
                raise ConflictError(
                    "Conversation already managed. Select the existing AgentSession."
                )
            return existing, "existing"
        if (existing.session_id if existing else None) != expected:
            raise ConflictError(
                "Verify and explicitly select the existing AgentSession before enabling managed delivery."
            )
        if existing:
            parent = uow.agents.get_by_id(existing.agent_id)
            if parent is None or parent.wakeup_mode is not AgentWakeupMode.PULL_ONLY:
                raise ConflictError(
                    "Only an independently enrolled pull session can be adopted."
                )
            if initial_prompt:
                raise ValidationError("Adoption retains the existing introduction.")
        config = (
            session_runtime_config_from_dict(
                driver_kind=agent.driver_kind, data=runtime_config
            )
            if runtime_config is not None
            else None
        )
        session = self._sessions.prepare_session(
            agent=agent,
            t_now=t_now,
            name=existing.name if existing else name,
            description=existing.description if existing else description,
            initial_prompt=initial_prompt,
            discoverable=existing.discoverable if existing else discoverable,
            workspace_root=root,
            additional_workspaces=extra,
            external_session_id=key,
            model=model,
            runtime_config=config,
            reserved_session_id=expected,
        )
        if existing:
            session = dataclasses.replace(
                existing,
                agent_id=agent.agent_id,
                workspace_root=root,
                additional_workspaces=extra,
                model=session.model,
                runtime_config=session.runtime_config,
                model_catalog_match=session.model_catalog_match,
                model_verified_refresh_id=session.model_verified_refresh_id,
                external_session_id=key,
                binding_status=session.binding_status,
                config_version=existing.config_version + 1,
                version=existing.version + 1,
                updated_at_ms=t_now,
            )
            uow.sessions.update(session, expected_version=existing.version)
        else:
            uow.sessions.insert(session)
            apply_projects(
                uow, "session", session.session_id, add=projects, approval=from_approval
            )
        return session, "adopted" if existing else "imported"
