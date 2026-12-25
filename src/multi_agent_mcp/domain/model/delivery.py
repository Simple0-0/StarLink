"""Delivery Outbox task model (3 independent delivery kinds), Write-Ahead dispatch phase, runtime leases, and driver I/O contracts."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Any, Literal, Mapping

from multi_agent_mcp.domain.canonical import (
    require_http_url,
    require_identity,
    require_non_empty_text,
    require_non_negative_int,
    require_positive_int,
)
from multi_agent_mcp.domain.errors import DomainError, ValidationError
from multi_agent_mcp.domain.model.agent import (
    AgentSession,
    RegisteredAgent,
    normalize_session_workspaces_for_agent,
)
from multi_agent_mcp.domain.model.common import DeliveryTiming
from multi_agent_mcp.domain.model.runtime_interaction import InteractionKind

__all__ = [
    "ActiveRuntimeSnapshot",
    "AgentConversationSummary",
    "AgentDriverEventKind",
    "AgentPrivateHistoryBlock",
    "AgentPrivateHistoryMessage",
    "AgentStreamEvent",
    "ChatWakeupState",
    "DeliveryGuarantee",
    "DeliveryKind",
    "DeliveryStatus",
    "DeliveryTask",
    "DeliveryTiming",
    "DispatchPhase",
    "DriverCapabilities",
    "McpHttpEndpointSpec",
    "RuntimeExecutionOutcome",
    "RuntimeInputSubmission",
    "RuntimeLeaseState",
    "RuntimeSubmitAck",
    "ScannedFileEntry",
    "SessionRuntimeLease",
]


class DeliveryKind(str, Enum):
    CHAT_MESSAGES = "chat_messages"
    GROUP_INVITATION = "group_invitation"
    APPROVAL_RESULT = "approval_result"


class DeliveryStatus(str, Enum):
    PENDING = "pending"
    CLAIMED = "claimed"
    DELIVERED = "delivered"
    RETRY_WAIT = "retry_wait"
    CANCELLED = "cancelled"
    DEAD_LETTER = "dead_letter"


class DispatchPhase(str, Enum):
    """Write-Ahead external dispatch boundary separating provably-unsent prep from ambiguous stdin I/O."""

    NOT_STARTED = "not_started"
    DISPATCHING = "dispatching"
    CONFIRMED = "confirmed"


class DeliveryGuarantee(str, Enum):
    SESSION_QUEUE_ACCEPTED = "session_queue_accepted"
    PROCESS_STDIN_DISPATCHED = "process_stdin_dispatched"
    INVITATION_DISPATCHED = "invitation_dispatched"
    APPROVAL_RESULT_DISPATCHED = "approval_result_dispatched"


class RuntimeLeaseState(str, Enum):
    STARTING = "starting"
    ACTIVE = "active"
    IDLE = "idle"
    CLOSING = "closing"


@dataclass(frozen=True)
class SessionRuntimeLease:
    """Cross-worker authoritative ownership record for a managed AgentSession's single active runtime."""

    session_id: int
    runtime_instance_id: str
    owner_worker_id: str
    state: RuntimeLeaseState
    runtime_fingerprint: str
    lease_expires_at_ms: int
    generation: int
    last_activity_at_ms: int
    created_at_ms: int
    updated_at_ms: int

    def __post_init__(self) -> None:
        require_positive_int(self.session_id, field_name="session_id")
        require_identity(
            self.runtime_instance_id, field_name="runtime_instance_id", max_length=64
        )
        require_identity(
            self.owner_worker_id, field_name="owner_worker_id", max_length=128
        )
        if not isinstance(self.state, RuntimeLeaseState):
            raise ValidationError("runtime_lease.state must be a RuntimeLeaseState.")
        require_identity(
            self.runtime_fingerprint, field_name="runtime_fingerprint", max_length=128
        )
        require_positive_int(self.lease_expires_at_ms, field_name="lease_expires_at_ms")
        require_positive_int(self.generation, field_name="generation")
        require_positive_int(self.last_activity_at_ms, field_name="last_activity_at_ms")
        require_positive_int(self.created_at_ms, field_name="created_at_ms")
        require_positive_int(self.updated_at_ms, field_name="updated_at_ms")
        if self.updated_at_ms < self.created_at_ms:
            raise ValidationError("updated_at_ms must be >= created_at_ms.")


@dataclass(frozen=True)
class DeliveryTask:
    """Durable Outbox delivery unit supporting 3 strictly discriminated kinds: chat_messages, group_invitation, approval_result."""

    delivery_id: str
    delivery_kind: DeliveryKind
    chat_id: int | None
    target_session_id: int
    target_member_id: int | None
    joined_after_sequence: int | None
    target_invitation_id: int | None
    from_sequence: int | None
    through_sequence: int | None
    status: DeliveryStatus
    claimed_by_worker_id: str | None
    lease_expires_at_ms: int | None
    attempts: int
    max_attempts: int
    available_at_ms: int | None
    delivery_guarantee: DeliveryGuarantee | None
    ack_payload: dict[str, Any] | None
    last_error: str | None
    version: int
    created_at_ms: int
    updated_at_ms: int
    delivery_timing: DeliveryTiming = DeliveryTiming.NEXT
    approval_request_id: str | None = None
    batch_origin_sequence: int | None = None
    batch_end_sequence: int | None = None
    frozen_end_sequence: int | None = None
    frozen_page_index: int | None = None
    frozen_total_pages: int | None = None
    frozen_has_more_pages: bool = False
    frozen_message_ids: tuple[int, ...] | None = None
    claimed_by_runtime_id: str | None = None
    input_uuid: str | None = None
    dispatch_phase: DispatchPhase = DispatchPhase.NOT_STARTED
    dispatch_started_at_ms: int | None = None

    def __post_init__(self) -> None:
        require_identity(self.delivery_id, field_name="delivery_id", max_length=64)
        if not isinstance(self.delivery_kind, DeliveryKind):
            raise ValidationError("delivery_kind must be a DeliveryKind.")
        if not isinstance(self.delivery_timing, DeliveryTiming):
            raise ValidationError("delivery_timing must be a DeliveryTiming.")
        require_positive_int(self.target_session_id, field_name="target_session_id")

        if self.delivery_kind is DeliveryKind.CHAT_MESSAGES:
            if self.chat_id is None:
                raise ValidationError("chat_messages delivery_task requires chat_id.")
            require_positive_int(self.chat_id, field_name="chat_id")
            if self.target_member_id is None or self.joined_after_sequence is None:
                raise ValidationError(
                    "chat_messages delivery_task requires target_member_id and joined_after_sequence."
                )
            require_positive_int(self.target_member_id, field_name="target_member_id")
            require_positive_int(
                self.joined_after_sequence, field_name="joined_after_sequence"
            )
            if (
                self.target_invitation_id is not None
                or self.approval_request_id is not None
            ):
                raise ValidationError(
                    "chat_messages delivery_task must not set target_invitation_id or approval_request_id."
                )
            if self.from_sequence is None or self.through_sequence is None:
                raise ValidationError(
                    "chat_messages delivery_task requires from_sequence and through_sequence."
                )
            require_positive_int(self.from_sequence, field_name="from_sequence")
            require_positive_int(self.through_sequence, field_name="through_sequence")
            if self.through_sequence < self.from_sequence:
                raise ValidationError("through_sequence must be >= from_sequence.")
        elif self.delivery_kind is DeliveryKind.GROUP_INVITATION:
            if self.chat_id is None:
                raise ValidationError(
                    "group_invitation delivery_task requires chat_id."
                )
            require_positive_int(self.chat_id, field_name="chat_id")
            if self.target_invitation_id is None:
                raise ValidationError(
                    "group_invitation delivery_task requires target_invitation_id."
                )
            require_positive_int(
                self.target_invitation_id, field_name="target_invitation_id"
            )
            if (
                self.target_member_id is not None
                or self.joined_after_sequence is not None
                or self.approval_request_id is not None
            ):
                raise ValidationError(
                    "group_invitation delivery_task must not set member or approval fields."
                )
            if self.from_sequence is None or self.through_sequence is None:
                raise ValidationError(
                    "group_invitation delivery_task requires from_sequence and through_sequence."
                )
            require_positive_int(self.from_sequence, field_name="from_sequence")
            require_positive_int(self.through_sequence, field_name="through_sequence")
            if self.through_sequence < self.from_sequence:
                raise ValidationError("through_sequence must be >= from_sequence.")
            if self.delivery_timing is not DeliveryTiming.LATER:
                raise ValidationError(
                    "group_invitation delivery_task must use delivery_timing='later'."
                )
        else:  # APPROVAL_RESULT
            if self.approval_request_id is None:
                raise ValidationError(
                    "approval_result delivery_task requires approval_request_id."
                )
            require_identity(
                self.approval_request_id,
                field_name="approval_request_id",
                max_length=64,
            )
            if (
                self.chat_id is not None
                or self.target_member_id is not None
                or self.joined_after_sequence is not None
                or self.target_invitation_id is not None
                or self.from_sequence is not None
                or self.through_sequence is not None
                or self.batch_origin_sequence is not None
                or self.batch_end_sequence is not None
                or self.frozen_end_sequence is not None
                or self.frozen_page_index is not None
                or self.frozen_total_pages is not None
                or self.frozen_has_more_pages
                or self.frozen_message_ids is not None
            ):
                raise ValidationError(
                    "approval_result delivery_task must not set chat, member, invitation, sequence, or paging fields."
                )
            if self.delivery_timing is not DeliveryTiming.LATER:
                raise ValidationError(
                    "approval_result delivery_task must use delivery_timing='later'."
                )

        if not isinstance(self.status, DeliveryStatus):
            raise ValidationError("delivery.status must be a DeliveryStatus.")
        require_non_negative_int(self.attempts, field_name="attempts")
        require_positive_int(self.max_attempts, field_name="max_attempts")
        if self.status is DeliveryStatus.RETRY_WAIT and self.attempts < 1:
            raise ValidationError(
                "retry_wait delivery_task must have attempts >= 1 (cooldown deferral stays pending with available_at_ms)."
            )
        if self.available_at_ms is not None:
            require_positive_int(self.available_at_ms, field_name="available_at_ms")
        require_non_negative_int(self.version, field_name="version")
        require_positive_int(self.created_at_ms, field_name="created_at_ms")
        require_positive_int(self.updated_at_ms, field_name="updated_at_ms")
        if self.batch_origin_sequence is not None:
            require_positive_int(
                self.batch_origin_sequence, field_name="batch_origin_sequence"
            )
        if self.batch_end_sequence is not None:
            require_positive_int(
                self.batch_end_sequence, field_name="batch_end_sequence"
            )
        if (
            self.batch_origin_sequence is not None
            and self.batch_end_sequence is not None
            and self.batch_end_sequence < self.batch_origin_sequence
        ):
            raise ValidationError(
                "batch_end_sequence must be >= batch_origin_sequence."
            )
        if (self.frozen_message_ids is None) != (self.frozen_end_sequence is None):
            raise ValidationError(
                "frozen_message_ids and frozen_end_sequence must either both be set or both be None."
            )
        if self.frozen_end_sequence is not None:
            require_positive_int(
                self.frozen_end_sequence, field_name="frozen_end_sequence"
            )
        if self.frozen_page_index is not None:
            require_positive_int(self.frozen_page_index, field_name="frozen_page_index")
        if self.frozen_total_pages is not None:
            require_positive_int(
                self.frozen_total_pages, field_name="frozen_total_pages"
            )
        if (
            self.frozen_page_index is not None
            and self.frozen_total_pages is not None
            and self.frozen_page_index > self.frozen_total_pages
        ):
            raise ValidationError("frozen_page_index must be <= frozen_total_pages.")
        if type(self.frozen_has_more_pages) is not bool:
            raise ValidationError("frozen_has_more_pages must be a bool.")
        if self.frozen_message_ids is not None:
            for mid in self.frozen_message_ids:
                require_positive_int(mid, field_name="frozen_message_id")
        if self.claimed_by_runtime_id is not None:
            require_identity(
                self.claimed_by_runtime_id,
                field_name="claimed_by_runtime_id",
                max_length=64,
            )
        if self.input_uuid is not None:
            require_identity(self.input_uuid, field_name="input_uuid", max_length=64)
        if not isinstance(self.dispatch_phase, DispatchPhase):
            raise ValidationError("dispatch_phase must be a DispatchPhase.")
        if self.dispatch_phase is DispatchPhase.NOT_STARTED:
            if self.dispatch_started_at_ms is not None:
                raise ValidationError(
                    "dispatch_started_at_ms must be None when dispatch_phase='not_started'."
                )
        elif self.dispatch_started_at_ms is not None:
            require_positive_int(
                self.dispatch_started_at_ms, field_name="dispatch_started_at_ms"
            )


@dataclass(frozen=True)
class ChatWakeupState:
    chat_id: int
    window_started_at_ms: int
    window_agent_messages: int
    cooldown_until_ms: int | None
    circuit_breaker_tripped: bool
    updated_at_ms: int


class AgentDriverEventKind(str, Enum):
    SESSION_INIT = "session_init"
    TEXT_DELTA = "text_delta"
    THINKING_DELTA = "thinking_delta"
    TOOL_USE = "tool_use"
    TOOL_RESULT = "tool_result"
    TURN_COMPLETED = "turn_completed"
    ERROR = "error"


@dataclass(frozen=True)
class AgentStreamEvent:
    kind: AgentDriverEventKind
    external_session_id: str | None = None
    text: str = ""
    tool_name: str | None = None
    tool_call_id: str | None = None


@dataclass(frozen=True)
class McpHttpEndpointSpec:
    server_name: str
    headers: Mapping[str, str]
    url: str | None = None
    tunnel_local_port: int | None = None
    mcp_path: str = "/mcp/"

    def __post_init__(self) -> None:
        require_identity(self.server_name, field_name="mcp_server_name")
        if (self.url is None) == (self.tunnel_local_port is None):
            raise ValidationError(
                "McpHttpEndpointSpec requires exactly one of url or tunnel_local_port."
            )
        if self.url is not None:
            require_http_url(self.url, field_name="mcp_url")
        if self.tunnel_local_port is not None:
            if type(self.tunnel_local_port) is not int or not (
                1 <= self.tunnel_local_port <= 65535
            ):
                raise ValidationError("tunnel_local_port must be between 1 and 65535.")
        if not isinstance(self.mcp_path, str) or not self.mcp_path.startswith("/"):
            raise ValidationError("mcp_path must start with '/'.")
        cleaned = {str(k): str(v) for k, v in self.headers.items()}
        object.__setattr__(self, "headers", MappingProxyType(cleaned))


@dataclass(frozen=True)
class DriverCapabilities:
    """Static protocol capabilities declared by each AgentDriver implementation."""

    supports_mid_turn_input: bool
    supports_warm_process: bool
    max_in_flight_inputs: int
    supports_concurrent_executors: bool
    delivery_guarantee: DeliveryGuarantee
    supports_model_listing: bool = False
    supports_managed_execution: bool = True
    interaction_kinds: frozenset[InteractionKind] = frozenset()

    def __post_init__(self) -> None:
        if type(self.supports_mid_turn_input) is not bool:
            raise ValidationError("supports_mid_turn_input must be a bool.")
        if type(self.supports_warm_process) is not bool:
            raise ValidationError("supports_warm_process must be a bool.")
        require_positive_int(
            self.max_in_flight_inputs, field_name="max_in_flight_inputs"
        )
        if type(self.supports_concurrent_executors) is not bool:
            raise ValidationError("supports_concurrent_executors must be a bool.")
        if not isinstance(self.delivery_guarantee, DeliveryGuarantee):
            raise ValidationError("delivery_guarantee must be a DeliveryGuarantee.")
        if type(self.supports_model_listing) is not bool:
            raise ValidationError("supports_model_listing must be a bool.")
        if type(self.supports_managed_execution) is not bool:
            raise ValidationError("supports_managed_execution must be a bool.")
        if not isinstance(self.interaction_kinds, frozenset):
            raise ValidationError(
                "interaction_kinds must be a frozenset[InteractionKind]."
            )
        for kind in self.interaction_kinds:
            if not isinstance(kind, InteractionKind):
                raise ValidationError(
                    "interaction_kinds elements must be InteractionKind."
                )


@dataclass(frozen=True)
class ActiveRuntimeSnapshot:
    """Read-only point-in-time summary of a session's in-process Managed Runtime."""

    session_id: int
    agent_id: int
    runtime_instance_id: str
    runtime_fingerprint: str
    external_session_id: str | None
    in_flight_input_ids: tuple[str, ...]
    supports_mid_turn_now: bool
    last_activity_monotonic: float
    is_starting: bool = False
    has_pending_server_request: bool = False
    active_interaction_kinds: frozenset[InteractionKind] = frozenset()
    pending_interaction_count: int = 0


@dataclass(frozen=True)
class RuntimeInputSubmission:
    """One frozen DeliveryTask submitted to an AgentSession's single active runtime or Webhook endpoint."""

    input_id: str
    delivery_id: str
    chat_id: int | None
    delivery_timing: DeliveryTiming
    agent: RegisteredAgent
    session: AgentSession
    prompt_envelope: dict[str, Any]
    prompt_text: str
    delivery_kind: DeliveryKind = DeliveryKind.CHAT_MESSAGES
    approval_request_id: str | None = None
    mcp_endpoint: McpHttpEndpointSpec | None = None
    runtime_instance_id: str | None = None

    def __post_init__(self) -> None:
        require_identity(self.input_id, field_name="input_id", max_length=64)
        require_identity(self.delivery_id, field_name="delivery_id", max_length=64)
        if not isinstance(self.delivery_kind, DeliveryKind):
            raise ValidationError("delivery_kind must be a DeliveryKind.")
        if self.delivery_kind is DeliveryKind.APPROVAL_RESULT:
            if self.chat_id is not None:
                raise ValidationError(
                    "approval_result RuntimeInputSubmission must have chat_id=None."
                )
            if self.approval_request_id is None:
                raise ValidationError(
                    "approval_result RuntimeInputSubmission requires approval_request_id."
                )
            require_identity(
                self.approval_request_id,
                field_name="approval_request_id",
                max_length=64,
            )
        else:
            if self.chat_id is None:
                raise ValidationError(
                    f"{self.delivery_kind.value} RuntimeInputSubmission requires chat_id."
                )
            require_positive_int(self.chat_id, field_name="chat_id")
            if self.approval_request_id is not None:
                raise ValidationError(
                    f"{self.delivery_kind.value} RuntimeInputSubmission must not set approval_request_id."
                )
        if not isinstance(self.delivery_timing, DeliveryTiming):
            raise ValidationError("delivery_timing must be a DeliveryTiming.")
        if not isinstance(self.agent, RegisteredAgent):
            raise ValidationError("agent must be a RegisteredAgent.")
        if not isinstance(self.session, AgentSession):
            raise ValidationError("session must be an AgentSession.")
        if self.agent.agent_id != self.session.agent_id:
            raise ValidationError("session does not belong to agent.")
        if self.runtime_instance_id is not None:
            require_identity(
                self.runtime_instance_id,
                field_name="runtime_instance_id",
                max_length=64,
            )
        require_non_empty_text(
            self.prompt_text, field_name="prompt_text", max_length=262144
        )
        normalize_session_workspaces_for_agent(
            agent=self.agent,
            workspace_root=self.session.workspace_root,
            additional_workspaces=self.session.additional_workspaces,
        )


@dataclass(frozen=True)
class RuntimeExecutionOutcome:
    """Explicit result event emitted by a Driver when one or more submitted inputs settle."""

    session_id: int
    runtime_instance_id: str | None
    settled_input_ids: tuple[str, ...]
    delivery_guarantee: DeliveryGuarantee
    external_session_id: str | None
    ack_payload: dict[str, Any]
    assistant_text: str = ""
    error: DomainError | None = None
    fatal_runtime_closed: bool = False


@dataclass(frozen=True)
class RuntimeSubmitAck:
    """Immediate return receipt from `AgentDriverPort.submit_input`."""

    runtime_instance_id: str | None
    accepted_mid_turn: bool
    dispatch_started_at_ms: int
    delivery_guarantee: DeliveryGuarantee
    immediate_outcome: RuntimeExecutionOutcome | None = None


@dataclass(frozen=True)
class ScannedFileEntry:
    path: str
    mtime_ms: int
    head_text: str = ""


@dataclass(frozen=True)
class AgentConversationSummary:
    external_session_id: str
    title: str
    updated_at_ms: int
    workspace_root: str | None = None
    workspace_root_source: Literal["verified", "query_filter", "unknown"] = "unknown"


@dataclass(frozen=True)
class AgentPrivateHistoryBlock:
    kind: str
    content: str
    tool_name: str | None = None
    tool_call_id: str | None = None


@dataclass(frozen=True)
class AgentPrivateHistoryMessage:
    message_id: str
    role: str
    blocks: tuple[AgentPrivateHistoryBlock, ...]
    created_at_ms: int | None = None
