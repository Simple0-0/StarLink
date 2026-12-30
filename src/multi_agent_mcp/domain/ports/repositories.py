"""Repository and Unit-of-Work Protocols isolating domain/application from SQL details."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Protocol, TypeVar, runtime_checkable

from multi_agent_mcp.domain.model.agent import (
    AgentSession,
    ModelCatalogProjection,
    RegisteredAgent,
)
from multi_agent_mcp.domain.model.approval import (
    ApprovalKind,
    ApprovalRequest,
    ApprovalStatus,
)
from multi_agent_mcp.domain.model.chat import (
    Chat,
    ChatKind,
    ChatMember,
    ChatStatus,
    MemberDeliveryState,
)
from multi_agent_mcp.domain.model.collaboration import EnvironmentAccess, SessionAccess
from multi_agent_mcp.domain.model.common import (
    DeliveryTiming,
    NamedEntityRef,
    Principal,
)
from multi_agent_mcp.domain.model.delivery import (
    ChatWakeupState,
    DeliveryGuarantee,
    DeliveryStatus,
    DeliveryTask,
    RuntimeLeaseState,
    SessionRuntimeLease,
)
from multi_agent_mcp.domain.model.invitation import ChatInvitation, InvitationStatus
from multi_agent_mcp.domain.model.message import (
    BlobCleanupEntry,
    ChatAttachment,
    ChatEvent,
    ChatMessage,
    CommandLedgerEntry,
    MessageReference,
)
from multi_agent_mcp.domain.model.operator import OperatorCredential, OperatorStatus
from multi_agent_mcp.domain.model.project import (
    ControlProject,
    ProjectDirectory,
    ProjectItemKind,
    ProjectScope,
)
from multi_agent_mcp.domain.model.ticket import (
    AccessTicket,
    AgentEnrollmentToken,
    EnrollmentTokenStatus,
    TicketStatus,
)


@runtime_checkable
class AgentRepository(Protocol):
    def by_ids(self, ids: tuple[int, ...]) -> dict[int, RegisteredAgent]: ...
    def insert(self, agent: RegisteredAgent) -> None: ...
    def update(self, agent: RegisteredAgent, *, expected_version: int) -> None: ...
    def update_model_catalog_cas(
        self,
        *,
        agent_id: int,
        catalog: ModelCatalogProjection,
        expected_version: int,
    ) -> bool:
        """Update model_catalog_json without bumping agent.version when agent version still matches."""
        ...

    def delete(self, agent_id: int) -> None: ...
    def get_by_id(self, agent_id: int) -> RegisteredAgent | None: ...
    def list_agents(
        self,
        *,
        include_disabled: bool = False,
        keyword: str | None = None,
        after_id: int = 0,
        limit: int = 50,
    ) -> tuple[RegisteredAgent, ...]: ...


@runtime_checkable
class ApprovalRepository(Protocol):
    def insert(self, req: ApprovalRequest) -> None: ...
    def update(self, req: ApprovalRequest, *, expected_version: int) -> None: ...
    def get_by_id(self, request_id: str) -> ApprovalRequest | None: ...
    def find_pending_duplicate(
        self,
        *,
        requester_session_id: int,
        kind: ApprovalKind,
        dedup_key: str,
        target_agent_id: int | None = None,
    ) -> ApprovalRequest | None: ...
    def list_requests(
        self,
        *,
        requester_session_id: int | None = None,
        status: ApprovalStatus | None = None,
        kind: ApprovalKind | None = None,
        target_agent_id: int | None = None,
        after_id: str = "",
        limit: int = 50,
    ) -> tuple[ApprovalRequest, ...]: ...
    def count_pending(self) -> int: ...
    def list_expired_pending(
        self, *, now_ms: int, limit: int = 100
    ) -> tuple[ApprovalRequest, ...]: ...


@runtime_checkable
class OperatorCredentialRepository(Protocol):
    def insert(self, cred: OperatorCredential) -> None: ...
    def get_by_id(self, credential_id: str) -> OperatorCredential | None: ...
    def list_credentials(
        self,
        *,
        status: OperatorStatus | None = None,
        limit: int = 100,
    ) -> tuple[OperatorCredential, ...]: ...
    def touch_last_used(self, *, credential_id: str, now_ms: int) -> None: ...
    def revoke(self, *, credential_id: str, now_ms: int) -> bool: ...


@runtime_checkable
class EnrollmentTokenRepository(Protocol):
    def insert(self, token: AgentEnrollmentToken) -> None: ...
    def update(self, token: AgentEnrollmentToken, *, expected_version: int) -> None: ...
    def delete(self, enrollment_id: str) -> None: ...
    def delete_for_agent(self, agent_id: int) -> tuple[str, ...]: ...
    def get_by_id(self, enrollment_id: str) -> AgentEnrollmentToken | None: ...
    def list_tokens(
        self,
        *,
        agent_id: int | None = None,
        status: EnrollmentTokenStatus | None = None,
        limit: int = 100,
    ) -> tuple[AgentEnrollmentToken, ...]: ...


@runtime_checkable
class AgentSessionRepository(Protocol):
    def access_subject(
        self, session_id: int
    ) -> tuple[SessionAccess, EnvironmentAccess | None] | None: ...
    def pushable_session_ids(self, ids: tuple[int, ...]) -> frozenset[int]: ...
    def by_ids(self, ids: tuple[int, ...]) -> dict[int, AgentSession]: ...
    def insert(self, session: AgentSession) -> None: ...
    def update(self, session: AgentSession, *, expected_version: int) -> None: ...
    def delete(self, session_id: int) -> None: ...
    def record_identity(
        self, session: AgentSession | SessionAccess, digest: str
    ) -> None: ...
    def get_by_id(self, session_id: int) -> AgentSession | None: ...
    def native_candidates(
        self, external_id: str | None, *, now_ms: int
    ) -> list[AgentSession]: ...
    def find_by_enrollment_request(
        self, *, enrollment_id: str, request_id: str
    ) -> AgentSession | None: ...
    def find_active_by_enrollment_identity_key(
        self, *, enrollment_id: str, key_sha256: str
    ) -> AgentSession | None: ...
    def count_live_leases_for_agent(
        self,
        *,
        agent_id: int,
        now_ms: int,
        exclude_session_id: int | None = None,
    ) -> int: ...
    def list_sessions_with_active_lease(
        self, *, after_id: int = 0, limit: int = 200
    ) -> tuple[AgentSession, ...]: ...
    def clear_leases_for_enrollment(
        self, *, enrollment_id: str, now_ms: int
    ) -> tuple[str, ...]: ...
    def list_sessions(
        self,
        *,
        recent_for: Principal | None = None,
        project_scope: ProjectScope | None = None,
        agent_id: int | None = None,
        enrollment_id: str | None = None,
        discoverable_only: bool = False,
        active_only: bool = True,
        keyword: str | None = None,
        after_id: int = 0,
        limit: int = 50,
    ) -> tuple[AgentSession, ...]: ...


@runtime_checkable
class SessionRuntimeLeaseRepository(Protocol):
    def by_session_ids(
        self, ids: tuple[int, ...]
    ) -> dict[int, SessionRuntimeLease]: ...
    def get_by_session(self, session_id: int) -> SessionRuntimeLease | None: ...
    def count_live_for_agent(
        self,
        *,
        agent_id: int,
        now_ms: int,
        exclude_session_id: int | None = None,
    ) -> int: ...
    def acquire_or_takeover(
        self,
        *,
        session_id: int,
        runtime_instance_id: str,
        owner_worker_id: str,
        runtime_fingerprint: str,
        lease_expires_at_ms: int,
        now_ms: int,
    ) -> tuple[SessionRuntimeLease | None, str | None]:
        """Atomically acquire ownership when unowned or expired; returns `(lease, replaced_runtime_id)`."""
        ...

    def update_state_and_renew(
        self,
        *,
        session_id: int,
        runtime_instance_id: str,
        owner_worker_id: str,
        state: RuntimeLeaseState,
        lease_expires_at_ms: int,
        now_ms: int,
        update_last_activity: bool = False,
    ) -> bool: ...

    def release(
        self,
        *,
        session_id: int,
        runtime_instance_id: str,
        owner_worker_id: str | None = None,
    ) -> bool: ...


@runtime_checkable
class TicketRepository(Protocol):
    def insert(self, ticket: AccessTicket) -> None: ...
    def update(self, ticket: AccessTicket, *, expected_version: int) -> None: ...
    def delete(self, ticket_id: str) -> None: ...
    def delete_for_session(self, session_id: int) -> tuple[str, ...]: ...
    def get_by_id(self, ticket_id: str) -> AccessTicket | None: ...
    def revoke_for_runtime(
        self, *, runtime_instance_id: str, now_ms: int
    ) -> tuple[str, ...]: ...
    def revoke_managed_runtime_tickets_for_session(
        self, *, session_id: int, now_ms: int
    ) -> tuple[str, ...]: ...
    def revoke_managed_runtime_tickets_for_agent(
        self, *, agent_id: int, now_ms: int
    ) -> tuple[str, ...]: ...
    def orphaned_runtime_ids(self, now_ms: int) -> tuple[str, ...]: ...
    def revoke_orphaned_managed_runtime_tickets(
        self, *, now_ms: int
    ) -> tuple[str, ...]: ...
    def extend_managed_runtime_ticket_expiry(
        self,
        *,
        ticket_id: str,
        expected_version: int,
        new_expires_at_ms: int,
        now_ms: int,
    ) -> bool: ...
    def revoke_for_enrollment(
        self, *, enrollment_id: str, now_ms: int
    ) -> tuple[str, ...]: ...
    def revoke_for_session_lease(
        self, *, session_id: int, lease_id: str, now_ms: int
    ) -> tuple[str, ...]: ...
    def revoke_enrollment_tickets_for_session(
        self, *, session_id: int, now_ms: int
    ) -> tuple[str, ...]: ...
    def list_tickets(
        self,
        *,
        session_id: int | None = None,
        status: TicketStatus | None = None,
        limit: int = 100,
    ) -> tuple[AccessTicket, ...]: ...


@dataclass(frozen=True)
class DirectoryMember:
    member: ChatMember
    session: NamedEntityRef | None
    agent: NamedEntityRef | None


@dataclass(frozen=True, slots=True)
class AccessibleChat:
    chat: Chat
    own: DirectoryMember
    peer: DirectoryMember | None
    active_count: int


@dataclass(frozen=True)
class ControlChatEntry:
    chat: Chat
    participants: tuple[DirectoryMember, ...]
    message_count: int
    last_message_at_ms: int | None
    last_message_preview: str | None
    pending_invitation_count: int
    cooldown_until_ms: int | None


@runtime_checkable
class ChatRepository(Protocol):
    def by_ids(self, ids: tuple[int, ...]) -> dict[int, Chat]: ...
    def insert(self, chat: Chat) -> None: ...
    def update(self, chat: Chat, *, expected_version: int) -> None: ...
    def get_by_id(self, chat_id: int) -> Chat | None: ...
    def get_chat_kind(self, chat_id: int) -> ChatKind | None: ...
    def get_active_direct_by_pair_key(self, pair_key: str) -> Chat | None: ...
    def list_groups_for_control_plane(
        self,
        *,
        chat_kind: ChatKind | None = ChatKind.GROUP,
        status: str | None = None,
        keyword: str | None = None,
        before_id: int | None = None,
        project_scope: ProjectScope,
        limit: int = 100,
    ) -> tuple[ControlChatEntry, ...]: ...
    def list_accessible_chat_summaries(
        self,
        *,
        project_scope: ProjectScope | None = None,
        principal: Principal,
        recent: bool,
        peer_session_id: int | None,
        chat_kind: ChatKind | None = None,
        keyword: str | None = None,
        after_id: int = 0,
        limit: int = 50,
    ) -> tuple[tuple[AccessibleChat, ...], bool]: ...


@dataclass(frozen=True, slots=True)
class InboxMembership:
    member: ChatMember
    status: ChatStatus
    latest_sequence: int
    # These pairs are populated only for a sender-scoped query.
    senders: tuple[tuple[int, int], ...] = ()


@runtime_checkable
class MemberRepository(Protocol):
    def inbox_memberships(
        self, session_id: int, *, chat_ids: tuple[int, ...], agent_ids: tuple[int, ...]
    ) -> tuple[InboxMembership, ...]: ...
    def by_ids(self, ids: tuple[int, ...]) -> dict[int, ChatMember]: ...
    def insert(self, member: ChatMember) -> None: ...
    def update(self, member: ChatMember, *, expected_version: int) -> None: ...
    def get_by_id(self, *, chat_id: int, member_id: int) -> ChatMember | None: ...
    def get_by_principal(
        self, *, chat_id: int, principal: Principal
    ) -> ChatMember | None: ...
    def current_names(self, *, chat_id: int) -> dict[int, str]: ...

    def list_by_chat(
        self, *, chat_id: int, active_only: bool = True
    ) -> tuple[ChatMember, ...]: ...
    def count_active_chats_for_principal(self, principal: Principal) -> int: ...
    def list_owned_active_groups_for_principal(
        self, principal: Principal
    ) -> tuple[Chat, ...]: ...
    def has_any_direct_chat_membership(self, principal: Principal) -> bool: ...


@runtime_checkable
class DeliveryStateRepository(Protocol):
    def for_epochs(
        self, epochs: tuple[tuple[int, int], ...]
    ) -> dict[tuple[int, int], MemberDeliveryState]: ...
    def current_for_chat(self, chat_id: int) -> dict[int, MemberDeliveryState]: ...

    def insert(self, state: MemberDeliveryState) -> None: ...
    def update(self, state: MemberDeliveryState, *, expected_version: int) -> None: ...
    def get_for_epoch(
        self, *, member_id: int, joined_after_sequence: int
    ) -> MemberDeliveryState | None: ...
    def list_active_for_chat(
        self, *, chat_id: int
    ) -> tuple[MemberDeliveryState, ...]: ...
    def count_active_bindings_for_session(
        self,
        *,
        session_id: int,
        exclude_chat_id: int | None = None,
    ) -> int: ...
    def detach_session(self, *, session_id: int, now_ms: int) -> int: ...


@runtime_checkable
class InvitationRepository(Protocol):
    def insert(self, invitation: ChatInvitation) -> None: ...
    def update(self, invitation: ChatInvitation, *, expected_version: int) -> None: ...
    def get_by_id(self, invitation_id: int) -> ChatInvitation | None: ...
    def list_invitations(
        self,
        *,
        chat_id: int | None = None,
        target_principal: Principal | None = None,
        status: InvitationStatus | None = None,
        after_id: int = 0,
        limit: int = 50,
    ) -> tuple[ChatInvitation, ...]: ...
    def cancel_all_pending_for_chat(
        self,
        *,
        chat_id: int,
        settled_event_sequence: int,
        reason: str,
        now_ms: int,
    ) -> int: ...


@runtime_checkable
class EventRepository(Protocol):
    def append(self, event: ChatEvent) -> None: ...
    def list_by_chat(
        self, *, chat_id: int, after_sequence: int = 0, limit: int = 200
    ) -> tuple[ChatEvent, ...]: ...


@dataclass(frozen=True, slots=True)
class UnreadSelection:
    member: ChatMember
    sender_member_ids: tuple[int, ...] = ()


@runtime_checkable
class MessageRepository(Protocol):
    def unread_counts(
        self,
        members: tuple[ChatMember, ...],
        *,
        sender_member_ids: tuple[int, ...] = (),
    ) -> dict[int, int]: ...
    def unread_heads(
        self, members: tuple[ChatMember, ...], *, sender_member_ids: tuple[int, ...]
    ) -> tuple[int, ...]: ...
    def record_read(
        self, member: ChatMember, message_ids: tuple[int, ...]
    ) -> ChatMember: ...
    def unread_ids(
        self, member: ChatMember, message_ids: tuple[int, ...]
    ) -> tuple[int, ...]: ...

    def insert(self, message: ChatMessage) -> None: ...
    def get_by_id(self, *, chat_id: int, message_id: int) -> ChatMessage | None: ...
    def references(
        self, *, chat_id: int, message_ids: tuple[int, ...]
    ) -> dict[int, MessageReference]: ...
    def get_by_global_id(self, message_id: int) -> ChatMessage | None: ...
    def get_by_ids(
        self, *, chat_id: int, message_ids: tuple[int, ...]
    ) -> tuple[ChatMessage, ...]: ...
    def get_latest_visible(
        self, *, chat_id: int, min_sequence: int, max_sequence: int | None = None
    ) -> ChatMessage | None: ...
    def query_window(
        self,
        *,
        unread: UnreadSelection | None = None,
        incoming_for: ChatMember | None = None,
        chat_id: int,
        min_sequence: int,
        max_sequence: int | None,
        before_sequence: int | None,
        after_sequence: int | None,
        sender_name: str | None,
        keyword: str | None,
        limit: int,
    ) -> tuple[tuple[ChatMessage, ...], bool, bool]: ...
    def count_matching(
        self,
        *,
        unread: UnreadSelection | None = None,
        incoming_for: ChatMember | None = None,
        chat_id: int,
        min_sequence: int,
        max_sequence: int | None = None,
        before_sequence: int | None = None,
        after_sequence: int | None = None,
        sender_name: str | None = None,
        keyword: str | None = None,
    ) -> int: ...
    def has_incoming(
        self,
        *,
        sender_member_ids: tuple[int, ...] = (),
        member: ChatMember,
        min_sequence: int,
        after_sequence: int | None,
        through_sequence: int | None = None,
        sender_name: str | None = None,
        keyword: str | None = None,
    ) -> bool: ...


@runtime_checkable
class AttachmentRepository(Protocol):
    def insert(self, attachment: ChatAttachment) -> None: ...
    def update(self, attachment: ChatAttachment, *, expected_version: int) -> None: ...
    def get_by_id(self, attachment_id: int) -> ChatAttachment | None: ...
    def list_by_message_ids(
        self, message_ids: tuple[int, ...]
    ) -> dict[int, tuple[ChatAttachment, ...]]: ...
    def list_by_chat(self, *, chat_id: int) -> tuple[ChatAttachment, ...]: ...
    def enqueue_blob_cleanup(
        self, *, cleanup_id: int, blob_locator: str, reason: str, now_ms: int
    ) -> None: ...
    def list_pending_blob_cleanups(
        self, *, limit: int = 100
    ) -> tuple[BlobCleanupEntry, ...]: ...
    def delete_blob_cleanup(self, cleanup_id: int) -> None: ...
    def record_blob_cleanup_failure(self, *, cleanup_id: int, error: str) -> None: ...


@runtime_checkable
class CommandLedgerRepository(Protocol):
    def get(self, command_identity_sha256: str) -> CommandLedgerEntry | None: ...
    def insert(self, entry: CommandLedgerEntry) -> None: ...


@runtime_checkable
class DeliveryTaskRepository(Protocol):
    def check_frozen_recipients(self) -> None: ...
    def latest_confirmed(self, chat_id: int) -> dict[tuple[int, int], int]: ...

    def insert(self, task: DeliveryTask) -> None: ...
    def coalesce_pending_chat_message_task(
        self,
        *,
        chat_id: int,
        member_id: int,
        joined_after_sequence: int,
        through_sequence: int,
        delivery_timing: DeliveryTiming,
        now_ms: int,
        defer_until_ms: int | None = None,
    ) -> tuple[bool, int | None]:
        """Coalesce into unfrozen tail respecting delivery_timing & event_sequence; returns `(coalesced, tail_through_seq)`."""
        ...

    def get_by_id(self, delivery_id: str) -> DeliveryTask | None: ...
    def get_by_input_uuid(self, input_uuid: str) -> DeliveryTask | None: ...
    def list_tasks_for_control_plane(
        self,
        *,
        include_direct_chats: bool = True,
        chat_id: int | None = None,
        status: DeliveryStatus | None = None,
        limit: int = 100,
    ) -> tuple[DeliveryTask, ...]: ...
    def count_active_claimed_for_session(
        self, *, session_id: int, now_ms: int
    ) -> int: ...
    def has_blocking_task_for_participation(
        self,
        *,
        candidate: DeliveryTask,
        allow_mid_turn_append: bool,
    ) -> bool: ...
    def has_ready_later_task_for_session(
        self,
        *,
        session_id: int,
        exclude_delivery_id: str,
        now_ms: int,
        before_or_at_created_ms: int | None = None,
    ) -> bool: ...
    def ready_heads(
        self,
        *,
        now_ms: int,
        after: tuple[int, int],
        limit: int,
        worker_id: str,
        unavailable: tuple[int, ...],
    ) -> tuple[tuple[int, DeliveryTask], ...]: ...
    def has_expired_claims(self, now_ms: int) -> bool: ...
    def has_pending_dispatch(self, worker_id: str) -> bool: ...
    def unstarted_for_worker(self, worker_id: str) -> tuple[DeliveryTask, ...]: ...
    def list_expired_claimed_tasks(
        self, *, now_ms: int, limit: int = 50
    ) -> tuple[DeliveryTask, ...]: ...
    def max_frozen_end_sequence(
        self,
        *,
        chat_id: int,
        member_id: int,
        joined_after_sequence: int,
    ) -> int: ...
    def confirmed_pages_after(
        self,
        *,
        chat_id: int,
        member_id: int,
        joined_after_sequence: int,
        after_sequence: int,
    ) -> tuple[tuple[int, int], ...]: ...
    def update_pending_timing(
        self,
        *,
        delivery_id: str,
        delivery_timing: DeliveryTiming,
        expected_version: int,
        now_ms: int,
    ) -> bool: ...
    def claim_task(
        self,
        *,
        delivery_id: str,
        worker_id: str,
        claimed_by_runtime_id: str | None,
        input_uuid: str,
        lease_expires_at_ms: int,
        expected_version: int,
        now_ms: int,
        delivery_timing: DeliveryTiming | None = None,
        batch_origin_sequence: int | None = None,
        batch_end_sequence: int | None = None,
        frozen_end_sequence: int | None = None,
        frozen_page_index: int | None = None,
        frozen_total_pages: int | None = None,
        frozen_has_more_pages: bool = False,
        frozen_message_ids: tuple[int, ...] | None = None,
        continuation_task: DeliveryTask | None = None,
    ) -> DeliveryTask | None: ...
    def mark_dispatching(
        self,
        *,
        delivery_id: str,
        introduction_json: str | None,
        worker_id: str,
        claimed_by_runtime_id: str | None,
        expected_version: int,
        now_ms: int,
    ) -> DeliveryTask | None: ...
    def yield_unstarted_claim(
        self,
        *,
        delivery_id: str,
        worker_id: str,
        claimed_by_runtime_id: str | None,
        input_uuid: str,
        expected_version: int,
        now_ms: int,
        available_at_ms: int | None = None,
    ) -> bool: ...
    def renew_lease(
        self,
        *,
        delivery_id: str,
        worker_id: str,
        expected_version: int,
        new_lease_expires_at_ms: int,
        now_ms: int,
    ) -> bool: ...
    def record_input_receipt(
        self, *, task: DeliveryTask, ack_payload: dict[str, object], now_ms: int
    ) -> None: ...

    def mark_delivered(
        self,
        *,
        delivery_id: str,
        delivery_guarantee: DeliveryGuarantee,
        ack_payload: dict[str, object],
        expected_version: int,
        now_ms: int,
    ) -> None: ...
    def mark_retry_or_dead_letter(
        self,
        *,
        delivery_id: str,
        next_status: DeliveryStatus,
        available_at_ms: int | None,
        last_error: str,
        expected_version: int,
        now_ms: int,
        delivery_guarantee: DeliveryGuarantee | None = None,
        ack_payload: dict[str, object] | None = None,
    ) -> None: ...
    def mark_runtime_dispatching_dead_letter(
        self,
        *,
        runtime_instance_id: str,
        last_error: str,
        now_ms: int,
    ) -> int: ...
    def mark_cancelled(
        self,
        *,
        delivery_id: str,
        reason: str,
        expected_version: int,
        now_ms: int,
    ) -> None: ...
    def cancel_pending_for_member_epoch(
        self,
        *,
        chat_id: int,
        member_id: int,
        joined_after_sequence: int,
        reason: str,
        now_ms: int,
    ) -> int: ...
    def cancel_pending_for_chat(
        self, *, chat_id: int, reason: str, now_ms: int
    ) -> int: ...
    def cancel_pending_for_session(
        self, *, session_id: int, reason: str, now_ms: int
    ) -> int: ...
    def cancel_pending_for_agent(
        self, *, agent_id: int, reason: str, now_ms: int
    ) -> int: ...
    def release_deferred_for_chat(self, *, chat_id: int, now_ms: int) -> int: ...
    def delete_for_session(self, session_id: int) -> int: ...


@runtime_checkable
class WakeupStateRepository(Protocol):
    def get(self, chat_id: int) -> ChatWakeupState | None: ...
    def upsert(self, state: ChatWakeupState) -> None: ...


@runtime_checkable
class ProjectRepository(Protocol):
    def list_public(
        self, *, after_id: int, keyword: str | None, limit: int
    ) -> tuple[ControlProject, ...]: ...
    def require(self, project_id: int) -> ControlProject: ...
    def insert(self, project: ControlProject) -> None: ...
    def rename(self, project_id: int, name: str, expected_version: int) -> None: ...
    def delete(self, project_id: int, expected_version: int) -> None: ...
    def directory(self, *, include_direct: bool) -> ProjectDirectory: ...
    def affiliations(
        self, kind: ProjectItemKind, ids: tuple[int, ...]
    ) -> dict[int, list[ControlProject]]: ...
    def require_visible(
        self, kind: ProjectItemKind, ids: tuple[int, ...], *, include_direct: bool
    ) -> None: ...
    def assign(
        self,
        kind: ProjectItemKind,
        ids: tuple[int, ...],
        *,
        add: tuple[int, ...],
        remove: tuple[int, ...],
    ) -> bool: ...


@runtime_checkable
class UnitOfWork(Protocol):
    projects: ProjectRepository
    agents: AgentRepository
    approvals: ApprovalRepository
    operators: OperatorCredentialRepository
    enrollment_tokens: EnrollmentTokenRepository
    sessions: AgentSessionRepository
    runtime_leases: SessionRuntimeLeaseRepository
    tickets: TicketRepository
    chats: ChatRepository
    members: MemberRepository
    delivery_states: DeliveryStateRepository
    invitations: InvitationRepository
    events: EventRepository
    messages: MessageRepository
    attachments: AttachmentRepository
    ledger: CommandLedgerRepository
    delivery_tasks: DeliveryTaskRepository
    wakeup_states: WakeupStateRepository


T = TypeVar("T")


@runtime_checkable
class TransactionManager(Protocol):
    async def run(self, operation: Callable[[], T]) -> T: ...
    def read(self) -> AbstractContextManager[UnitOfWork]: ...
    def write(self) -> AbstractContextManager[UnitOfWork]: ...
