"""Pluggable ExecutionTransport and continuous single-executor AgentDriver ports."""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from multi_agent_mcp.domain.errors import NotFoundError
from multi_agent_mcp.domain.model.agent import (
    AgentDriverKind,
    ModelCatalogProjection,
    RegisteredAgent,
    TransportKind,
)
from multi_agent_mcp.domain.model.delivery import (
    ActiveRuntimeSnapshot,
    AgentConversationSummary,
    AgentPrivateHistoryMessage,
    AgentStreamEvent,
    DriverCapabilities,
    ExecutionStatus,
    NativeExecutionTarget,
    RuntimeExecutionOutcome,
    RuntimeInputReceipt,
    RuntimeInputSubmission,
    RuntimeSubmitAck,
)
from multi_agent_mcp.domain.model.runtime_interaction import (
    InputResponse,
    InteractionEnd,
    InteractionEndReason,
    NativeInteraction,
    PermissionResponse,
    WritePermit,
    WritePurpose,
    WriteResult,
)


@dataclass(frozen=True)
class EphemeralWorkspaceDir:
    """Private `0700` ephemeral directory owned by a single managed process runtime."""

    dir_path: str
    is_remote: bool


@dataclass(frozen=True)
class SshTunnelEndpoint:
    """Resolved remote loopback MCP endpoint created by a managed SSH reverse tunnel."""

    remote_mcp_url: str
    remote_bind_host: str
    remote_port: int


@runtime_checkable
class ManagedTunnelHandle(Protocol):
    @property
    def endpoint(self) -> SshTunnelEndpoint: ...
    @property
    def is_alive(self) -> bool: ...
    async def close(self) -> None: ...


@runtime_checkable
class ProcessWriteSlot(Protocol):
    """Exclusive scoped writer yielded by `ManagedProcessHandle.acquire_write_slot()`."""

    async def write_line(self, line: str, *, timeout: float | None = None) -> None: ...


@runtime_checkable
class ManagedProcessHandle(Protocol):
    @property
    def is_running(self) -> bool: ...
    @property
    def is_write_corrupted(self) -> bool: ...
    def acquire_write_slot(
        self, *, timeout: float | None = None
    ) -> AbstractAsyncContextManager[ProcessWriteSlot]: ...
    async def close_stdin(self) -> None: ...
    async def read_line(self) -> str | None: ...
    async def read_stderr_tail(self) -> str: ...
    async def terminate(self) -> None: ...


@runtime_checkable
class ExecutionTransportPort(Protocol):
    @property
    def transport_kind(self) -> TransportKind: ...

    async def resolve_home_dir(self, *, agent: RegisteredAgent) -> str: ...
    async def native_occupied(
        self, *, agent: RegisteredAgent, root: str, external_session_id: str
    ) -> bool: ...
    async def native_execution_records(
        self, *, agent: RegisteredAgent, root: str, ids: tuple[str, ...]
    ) -> dict[str, dict[str, object]]: ...

    async def native_workspace_records(
        self, *, agent: RegisteredAgent, root: str, external_session_id: str | None
    ) -> list[dict[str, Any]]: ...

    async def create_ephemeral_dir(
        self, *, agent: RegisteredAgent, prefix: str = "mam_"
    ) -> EphemeralWorkspaceDir: ...

    async def write_ephemeral_file(
        self,
        *,
        agent: RegisteredAgent,
        directory: EphemeralWorkspaceDir,
        filename: str,
        content: str,
    ) -> str: ...

    async def remove_ephemeral_dir(
        self, *, agent: RegisteredAgent, directory: EphemeralWorkspaceDir
    ) -> None: ...

    async def spawn_process(
        self,
        *,
        agent: RegisteredAgent,
        argv: tuple[str, ...],
        cwd: str,
        env_overrides: dict[str, str] | None = None,
        secret_env: dict[str, str] | None = None,
        ephemeral_dir: EphemeralWorkspaceDir | None = None,
    ) -> ManagedProcessHandle: ...

    async def open_reverse_tunnel(
        self,
        *,
        agent: RegisteredAgent,
        local_port: int,
        mcp_path: str = "/mcp/",
    ) -> ManagedTunnelHandle: ...

    async def probe_connection(
        self,
        *,
        agent: RegisteredAgent,
        local_mcp_port: int | None = None,
        mcp_path: str = "/mcp/",
    ) -> list[dict[str, Any]]: ...

    async def probe_directories(
        self,
        *,
        agent: RegisteredAgent,
        directories: tuple[str, ...],
    ) -> list[dict[str, Any]]: ...

    async def read_text_file(
        self,
        *,
        agent: RegisteredAgent,
        path: str,
    ) -> str: ...


@runtime_checkable
class InteractionHandle(Protocol):
    """Driver-owned handle for one opened native runtime interaction."""

    @property
    def interaction_id(self) -> str: ...

    async def wait_response(
        self,
    ) -> PermissionResponse | InputResponse | InteractionEnd: ...

    async def withdraw(
        self, *, reason: InteractionEndReason, detail: str = ""
    ) -> None: ...

    async def begin_write(self) -> WritePermit: ...

    async def finish_write(
        self,
        *,
        purpose: WritePurpose,
        result: WriteResult,
        detail: str = "",
    ) -> None: ...


@runtime_checkable
class RuntimeInteractionPort(Protocol):
    """Narrow bidirectional port allowing drivers to open native Ask/Approve interactions."""

    async def open(self, request: NativeInteraction) -> InteractionHandle: ...


@runtime_checkable
class RuntimeEventCallbacks(Protocol):
    """Persist-First and Write-Ahead callbacks bridging zero-DB Drivers to DeliveryOrchestrator."""

    @property
    def interactions(self) -> RuntimeInteractionPort: ...

    async def before_external_dispatch(
        self,
        *,
        session_id: int,
        runtime_instance_id: str | None,
        delivery_id: str,
        input_id: str,
    ) -> int:
        """Atomically re-verify live authority & persist `dispatch_phase='dispatching'` BEFORE writing external I/O."""
        ...

    async def on_session_bound(
        self,
        *,
        session_id: int,
        runtime_instance_id: str | None,
        delivery_id: str,
        external_session_id: str,
    ) -> None: ...

    async def on_stream_event(
        self,
        *,
        session_id: int,
        runtime_instance_id: str | None,
        event: AgentStreamEvent,
    ) -> None: ...

    async def on_input_receipt(self, receipt: RuntimeInputReceipt) -> bool:
        """Persist independent transport or native input evidence without ending the turn."""
        ...

    async def on_execution_outcome(
        self,
        outcome: RuntimeExecutionOutcome,
    ) -> frozenset[str]:
        """Persist settlement per input_id and return the exact set of successfully persisted input_ids."""
        ...

    async def on_runtime_closed(
        self,
        *,
        session_id: int,
        runtime_instance_id: str,
        reason: str,
    ) -> None: ...


@runtime_checkable
class AgentDriverPort(Protocol):
    @property
    def driver_kind(self) -> AgentDriverKind: ...

    @property
    def capabilities(self) -> DriverCapabilities: ...

    def compute_runtime_fingerprint(
        self,
        *,
        submission: RuntimeInputSubmission,
    ) -> str: ...

    async def observe_execution(
        self, *, agent: RegisteredAgent, targets: tuple[NativeExecutionTarget, ...]
    ) -> dict[str, ExecutionStatus]: ...

    def get_active_runtime_state(
        self, *, session_id: int
    ) -> ActiveRuntimeSnapshot | None: ...

    def list_active_runtime_snapshots(
        self, *, agent_id: int | None = None
    ) -> tuple[ActiveRuntimeSnapshot, ...]: ...

    async def list_models(
        self, *, agent: RegisteredAgent
    ) -> ModelCatalogProjection: ...

    async def submit_input(
        self,
        submission: RuntimeInputSubmission,
        *,
        callbacks: RuntimeEventCallbacks,
    ) -> RuntimeSubmitAck: ...

    async def reap_idle_runtimes(
        self,
        *,
        idle_ttl_seconds: float,
        callbacks: RuntimeEventCallbacks,
    ) -> int: ...

    async def list_conversations(
        self,
        *,
        agent: RegisteredAgent,
        workspace_root: str | None = None,
    ) -> tuple[AgentConversationSummary, ...]: ...

    async def resolve_conversation_workspace(
        self, *, agent: RegisteredAgent, external_session_id: str
    ) -> AgentConversationSummary: ...

    async def read_private_history(
        self,
        *,
        agent: RegisteredAgent,
        external_session_id: str,
        workspace_root: str | None = None,
        limit: int = 100,
    ) -> tuple[AgentPrivateHistoryMessage, ...]: ...

    async def close_session_runtime(
        self,
        *,
        session_id: int,
        reason: str = "closed",
        callbacks: RuntimeEventCallbacks | None = None,
    ) -> None: ...

    async def close_agent_runtimes(
        self,
        *,
        agent_id: int,
        reason: str = "agent_disabled",
        callbacks: RuntimeEventCallbacks | None = None,
    ) -> None: ...

    async def aclose(self) -> None: ...


class AgentDriverRegistry:
    """Explicit registry mapping AgentDriverKind -> AgentDriverPort."""

    def __init__(self) -> None:
        self._drivers: dict[AgentDriverKind, AgentDriverPort] = {}

    def register(self, driver: AgentDriverPort) -> None:
        self._drivers[driver.driver_kind] = driver

    def get(self, kind: AgentDriverKind) -> AgentDriverPort | None:
        return self._drivers.get(kind)

    def require(self, kind: AgentDriverKind) -> AgentDriverPort:
        driver = self._drivers.get(kind)
        if driver is None:
            raise NotFoundError(f"No driver registered for driver_kind='{kind.value}'.")
        return driver

    def list_registered_kinds(self) -> tuple[AgentDriverKind, ...]:
        return tuple(self._drivers.keys())

    def list_drivers(self) -> tuple[AgentDriverPort, ...]:
        return tuple(self._drivers.values())

    async def close_session_runtime(
        self,
        *,
        session_id: int,
        reason: str = "closed",
        callbacks: RuntimeEventCallbacks | None = None,
    ) -> None:
        for driver in list(self._drivers.values()):
            await driver.close_session_runtime(
                session_id=session_id, reason=reason, callbacks=callbacks
            )

    async def close_agent_runtimes(
        self,
        *,
        agent_id: int,
        reason: str = "agent_disabled",
        callbacks: RuntimeEventCallbacks | None = None,
    ) -> None:
        for driver in list(self._drivers.values()):
            await driver.close_agent_runtimes(
                agent_id=agent_id, reason=reason, callbacks=callbacks
            )

    async def aclose(self) -> None:
        for driver in list(self._drivers.values()):
            await driver.aclose()
