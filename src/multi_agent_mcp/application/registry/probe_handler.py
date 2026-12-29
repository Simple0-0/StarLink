"""Read-only Control Plane runtime connectivity & workspace configuration probe (supports persisted agents and approval drafts)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from multi_agent_mcp.application.common.caller import (
    ControlActor,
    LocalConsoleContext,
    OperatorContext,
)
from multi_agent_mcp.application.common.security_policy import ServerSecurityPolicy
from multi_agent_mcp.domain.canonical import format_entity_id
from multi_agent_mcp.domain.diagnostics import sanitize_diagnostic_text
from multi_agent_mcp.domain.errors import (
    DomainError,
    NotFoundError,
    PermissionDeniedError,
)
from multi_agent_mcp.domain.model.agent import (
    AgentWakeupMode,
    HttpTransport,
    RegisteredAgent,
    SshProcessTransport,
    TransportKind,
)
from multi_agent_mcp.domain.model.common import NamedEntityRef
from multi_agent_mcp.domain.ports.driver import ExecutionTransportPort
from multi_agent_mcp.domain.ports.repositories import TransactionManager


class ProbeAgentRuntimeHandler:
    """Side-effect-free step-by-step diagnostics for a RegisteredAgent or an operator approval draft."""

    def __init__(
        self,
        *,
        tx: TransactionManager,
        transports: Mapping[TransportKind, ExecutionTransportPort] | None = None,
        secret_references: Mapping[str, str] | None = None,
        resolve_mcp_only_port: Callable[[], int | None] | None = None,
        mcp_path: str = "/mcp/",
    ) -> None:
        self._tx = tx
        self._transports: dict[TransportKind, ExecutionTransportPort] = dict(
            transports or {}
        )
        self._secrets: Mapping[str, str] = secret_references or {}
        self._resolve_mcp_only_port = resolve_mcp_only_port
        self._mcp_path = mcp_path

    def register_transport(self, transport: ExecutionTransportPort) -> None:
        self._transports[transport.transport_kind] = transport

    def bind_mcp_only_port_resolver(self, resolver: Callable[[], int | None]) -> None:
        self._resolve_mcp_only_port = resolver

    async def probe_agent_object(
        self,
        agent: RegisteredAgent,
        *,
        include_agent_ref: bool = True,
        probe_registered_workspaces: bool = False,
    ) -> dict[str, Any]:
        """Core read-only connectivity probe usable by both persisted agents and unpersisted approval drafts."""
        checks: list[dict[str, Any]] = [
            {
                "detail": f"wakeup_mode={agent.wakeup_mode.value}, transport={agent.transport_kind.value}, driver={agent.driver_kind.value}",
                "ok": True,
                "step": "config_valid",
            }
        ]
        base_out: dict[str, Any] = {}
        if include_agent_ref:
            base_out["agent"] = NamedEntityRef.of(
                agent.name, agent.agent_id, entity_kind="agent"
            ).to_dict()

        if agent.wakeup_mode is AgentWakeupMode.PULL_ONLY:
            return {
                **base_out,
                "checks": checks,
                "probe_mode": "config_verified_only",
                "reachable": None,
                "summary": "Pull-only agent configuration is valid; live client connectivity is initiated by the external MCP client.",
            }

        if agent.wakeup_mode is AgentWakeupMode.HTTP_PUSH:
            assert isinstance(agent.transport, HttpTransport)
            missing_refs: list[str] = []
            if (
                agent.transport.signing_secret_ref is not None
                and agent.transport.signing_secret_ref not in self._secrets
            ):
                missing_refs.append(agent.transport.signing_secret_ref)
            refs_ok = len(missing_refs) == 0
            checks.append(
                {
                    "detail": (
                        "All referenced signing secrets are loaded."
                        if refs_ok
                        else f"Missing MAM_SECRET_* reference(s): {', '.join(missing_refs)}"
                    ),
                    "ok": refs_ok,
                    "step": "secret_refs_present",
                }
            )
            return {
                **base_out,
                "checks": checks,
                "probe_mode": "config_verified_only",
                "reachable": None,
                "summary": (
                    "HTTP Push configuration and signing secret references verified (live callback POST is not invoked during probe)."
                    if refs_ok
                    else "HTTP Push configuration is missing required signing secret reference(s)."
                ),
            }

        missing_refs = []
        if (
            isinstance(agent.transport, SshProcessTransport)
            and agent.transport.credential_ref is not None
            and agent.transport.credential_ref not in self._secrets
        ):
            missing_refs.append(agent.transport.credential_ref)
        if agent.launch_spec is not None:
            for ref in agent.launch_spec.env_secret_refs.values():
                if ref not in self._secrets and ref not in missing_refs:
                    missing_refs.append(ref)

        refs_ok = len(missing_refs) == 0
        checks.append(
            {
                "detail": (
                    "All referenced credentials and env_secret_refs are loaded."
                    if refs_ok
                    else f"Missing MAM_SECRET_* reference(s): {', '.join(missing_refs)}"
                ),
                "ok": refs_ok,
                "step": "secret_refs_present",
            }
        )
        if not refs_ok:
            return {
                **base_out,
                "checks": checks,
                "probe_mode": "live_transport_probe",
                "reachable": False,
                "summary": f"Missing required secret reference(s): {', '.join(missing_refs)}.",
            }

        transport = self._transports.get(agent.transport_kind)
        if transport is None:
            checks.append(
                {
                    "detail": f"Managed runtime transport '{agent.transport_kind.value}' is not enabled in this server mode.",
                    "ok": False,
                    "step": "transport_registered",
                }
            )
            return {
                **base_out,
                "checks": checks,
                "probe_mode": "live_transport_probe",
                "reachable": False,
                "summary": f"Transport '{agent.transport_kind.value}' is not enabled.",
            }

        local_mcp_port = (
            self._resolve_mcp_only_port()
            if self._resolve_mcp_only_port is not None
            else None
        )
        try:
            transport_checks = await transport.probe_connection(
                agent=agent,
                local_mcp_port=local_mcp_port,
                mcp_path=self._mcp_path,
            )
            checks.extend(transport_checks)
            if probe_registered_workspaces and agent.workspaces:
                dir_checks = await transport.probe_directories(
                    agent=agent,
                    directories=tuple(w.path for w in agent.workspaces),
                )
                checks.extend(dir_checks)
        except Exception as exc:
            checks.append(
                {
                    "detail": sanitize_diagnostic_text(
                        str(exc), secret_values=self._secrets.values()
                    ),
                    "ok": False,
                    "step": "transport_probe",
                }
            )

        all_ok = all(bool(item.get("ok")) for item in checks)
        return {
            **base_out,
            "checks": checks,
            "probe_mode": "live_transport_probe",
            "reachable": all_ok,
            "summary": (
                "All runtime connectivity and isolation checks passed."
                if all_ok
                else "One or more runtime probe checks failed."
            ),
        }

    async def probe_directories_for_agent(
        self,
        *,
        agent: RegisteredAgent,
        directories: tuple[str, ...],
    ) -> dict[str, Any]:
        """Read-only workspace directory check for an approval draft targeting an existing agent."""
        checks: list[dict[str, Any]] = []
        if (
            isinstance(agent.transport, SshProcessTransport)
            and agent.transport.credential_ref is not None
            and agent.transport.credential_ref not in self._secrets
        ):
            checks.append(
                {
                    "detail": f"Missing MAM_SECRET_{agent.transport.credential_ref} SSH credential reference.",
                    "ok": False,
                    "step": "secret_refs_present",
                }
            )
            return {
                "checks": checks,
                "probe_mode": "live_workspace_probe",
                "reachable": False,
                "summary": "Missing required SSH credential reference.",
            }
        transport = self._transports.get(agent.transport_kind)
        if transport is None:
            checks.append(
                {
                    "detail": f"Managed runtime transport '{agent.transport_kind.value}' is not enabled in this server mode.",
                    "ok": False,
                    "step": "transport_registered",
                }
            )
            return {
                "checks": checks,
                "probe_mode": "live_workspace_probe",
                "reachable": False,
                "summary": f"Transport '{agent.transport_kind.value}' is not enabled.",
            }
        try:
            dir_checks = await transport.probe_directories(
                agent=agent, directories=directories
            )
            checks.extend(dir_checks)
        except Exception as exc:
            checks.append(
                {
                    "detail": sanitize_diagnostic_text(
                        str(exc), secret_values=self._secrets.values()
                    ),
                    "ok": False,
                    "step": "workspace_probe",
                }
            )
        all_ok = all(bool(item.get("ok")) for item in checks)
        return {
            "checks": checks,
            "probe_mode": "live_workspace_probe",
            "reachable": all_ok,
            "summary": (
                "Workspace directories verified."
                if all_ok
                else "One or more workspace directories are missing or inaccessible."
            ),
        }

    async def handle(
        self,
        *,
        caller: ControlActor,
        agent_id: int,
    ) -> dict[str, Any]:
        if not isinstance(caller, (LocalConsoleContext, OperatorContext)):
            raise PermissionDeniedError(
                "Probing agent runtime connectivity requires Control Plane console or operator authorization."
            )

        def load_environment():
            with self._tx.read() as uow:
                agent = uow.agents.get_by_id(agent_id)
                if agent is None:
                    raise NotFoundError(
                        f"RegisteredAgent id '{format_entity_id(agent_id, entity_kind='agent')}' was not found."
                    )
            return agent

        agent = await self._tx.run(load_environment)
        return await self.probe_agent_object(agent, include_agent_ref=True)


class ProbeSessionWorkspaceHandler:
    """Read-only Control Plane probe verifying a concrete AgentSession's workspace directories."""

    def __init__(
        self,
        *,
        tx: TransactionManager,
        policy: ServerSecurityPolicy | None = None,
        transports: Mapping[TransportKind, ExecutionTransportPort] | None = None,
        secret_references: Mapping[str, str] | None = None,
    ) -> None:
        self._tx = tx
        self._policy = policy or ServerSecurityPolicy()
        self._transports: dict[TransportKind, ExecutionTransportPort] = dict(
            transports or {}
        )
        self._secrets: Mapping[str, str] = secret_references or {}

    def register_transport(self, transport: ExecutionTransportPort) -> None:
        self._transports[transport.transport_kind] = transport

    async def handle(
        self,
        *,
        caller: ControlActor,
        session_id: int,
    ) -> dict[str, Any]:
        if not isinstance(caller, (LocalConsoleContext, OperatorContext)):
            raise PermissionDeniedError(
                "Probing session workspaces requires Control Plane console or operator authorization."
            )

        def load_target():
            with self._tx.read() as uow:
                session = uow.sessions.get_by_id(session_id)
                if session is None:
                    raise NotFoundError(
                        f"AgentSession id '{format_entity_id(session_id, entity_kind='session')}' was not found."
                    )
                agent = uow.agents.get_by_id(session.agent_id)
                if agent is None:
                    raise NotFoundError(
                        f"Parent RegisteredAgent id '{format_entity_id(session.agent_id, entity_kind='agent')}' was not found."
                    )
            return session, agent

        session, agent = await self._tx.run(load_target)

        sess_ref = NamedEntityRef.of(
            session.name, session.session_id, entity_kind="session"
        ).to_dict()
        agent_ref = NamedEntityRef.of(
            agent.name, agent.agent_id, entity_kind="agent"
        ).to_dict()

        if agent.wakeup_mode is not AgentWakeupMode.SDK_DRIVER:
            return {
                "agent": agent_ref,
                "checks": [
                    {
                        "detail": f"wakeup_mode={agent.wakeup_mode.value} does not manage host workspace directories.",
                        "ok": True,
                        "step": "workspace_not_applicable",
                    }
                ],
                "probe_mode": "config_verified_only",
                "reachable": None,
                "session": sess_ref,
                "summary": "Non-sdk_driver sessions do not bind managed workspace directories.",
            }

        checks: list[dict[str, Any]] = []
        try:
            norm_primary, norm_extras = self._policy.validate_session_workspaces(
                agent=agent,
                workspace_root=session.workspace_root,
                additional_workspaces=session.additional_workspaces,
            )
            checks.append(
                {
                    "detail": "Primary and additional workspaces satisfy format and allowed_workspace_roots policy.",
                    "ok": True,
                    "step": "workspace_policy_allowed",
                }
            )
        except DomainError as exc:
            checks.append(
                {
                    "detail": str(exc),
                    "ok": False,
                    "step": "workspace_policy_allowed",
                }
            )
            return {
                "agent": agent_ref,
                "checks": checks,
                "probe_mode": "live_workspace_probe",
                "reachable": False,
                "session": sess_ref,
                "summary": "Session workspace configuration violated path or allowlist policy.",
            }

        if (
            isinstance(agent.transport, SshProcessTransport)
            and agent.transport.credential_ref is not None
            and agent.transport.credential_ref not in self._secrets
        ):
            checks.append(
                {
                    "detail": f"Missing MAM_SECRET_{agent.transport.credential_ref} SSH credential reference.",
                    "ok": False,
                    "step": "secret_refs_present",
                }
            )
            return {
                "agent": agent_ref,
                "checks": checks,
                "probe_mode": "live_workspace_probe",
                "reachable": False,
                "session": sess_ref,
                "summary": "Missing required SSH credential reference.",
            }

        transport = self._transports.get(agent.transport_kind)
        if transport is None:
            checks.append(
                {
                    "detail": f"Managed runtime transport '{agent.transport_kind.value}' is not enabled in this server mode.",
                    "ok": False,
                    "step": "transport_registered",
                }
            )
            return {
                "agent": agent_ref,
                "checks": checks,
                "probe_mode": "live_workspace_probe",
                "reachable": False,
                "session": sess_ref,
                "summary": f"Transport '{agent.transport_kind.value}' is not enabled.",
            }

        assert norm_primary is not None
        dirs = (norm_primary, *norm_extras)
        try:
            dir_checks = await transport.probe_directories(
                agent=agent, directories=dirs
            )
            checks.extend(dir_checks)
        except Exception as exc:
            checks.append(
                {
                    "detail": sanitize_diagnostic_text(
                        str(exc), secret_values=self._secrets.values()
                    ),
                    "ok": False,
                    "step": "workspace_probe",
                }
            )

        all_ok = all(bool(item.get("ok")) for item in checks)
        return {
            "agent": agent_ref,
            "checks": checks,
            "probe_mode": "live_workspace_probe",
            "reachable": all_ok,
            "session": sess_ref,
            "summary": (
                "All session workspace directories verified."
                if all_ok
                else "One or more session workspace directories are missing or inaccessible."
            ),
        }
