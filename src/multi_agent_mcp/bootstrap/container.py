"""Explicit Spring-style IoC Composition Root (`ApplicationContainer`)."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from multi_agent_mcp.application.attachment.handlers import ReadAttachmentHandler
from multi_agent_mcp.application.chat.handlers import (
    ControlPlaneGroupGovernanceHandler,
    CreateChatHandler,
    DeleteChatHandler,
    UpdateChatHandler,
)
from multi_agent_mcp.application.common.caller import (
    EnrollmentAuthenticator,
    TicketAuthenticator,
    mint_operator_token,
)
from multi_agent_mcp.application.common.entity_qualifier import EntityQualifier
from multi_agent_mcp.application.common.idempotency import IdempotencyExecutor
from multi_agent_mcp.application.discovery.control_group_audit import (
    ControlPlaneGroupAuditHandler,
)
from multi_agent_mcp.application.discovery.handlers import (
    GetChatDetailHandler,
    ListChatsHandler,
    ListDiscoverableSessionsHandler,
)
from multi_agent_mcp.application.execution_status import ExecutionStatusService
from multi_agent_mcp.application.invitation.handlers import (
    CancelInvitationHandler,
    ListInvitationsHandler,
    RespondInvitationHandler,
    SendInvitationHandler,
)
from multi_agent_mcp.application.membership.handlers import (
    LeaveChatHandler,
    RemoveMemberHandler,
    UpdateMemberHandler,
    UpdateSelfMemberHandler,
)
from multi_agent_mcp.application.messaging.handlers import (
    ReadHistoryHandler,
    SendMessageHandler,
)
from multi_agent_mcp.application.messaging.receiving import ReadIncomingHandler
from multi_agent_mcp.application.registry.approval_handlers import (
    ApprovalExpirationSweeper,
    ApproveRequestHandler,
    CancelApprovalRequestHandler,
    GetControlApprovalDetailHandler,
    ListControlApprovalsHandler,
    MyApprovalRequestsHandler,
    ProbeApprovalDraftHandler,
    RejectRequestHandler,
    SubmitApprovalRequestHandler,
)
from multi_agent_mcp.application.registry.enrollment_handlers import (
    AckAgentEnrollHandler,
    DeleteEnrollmentTokenHandler,
    EnrollAgentSessionHandler,
    IssueEnrollmentTokenHandler,
    ListEnrollmentTokensHandler,
    ReclaimOrphanedEnrollmentLeasesHandler,
    ReleaseAgentSessionLeaseHandler,
    RenewAgentSessionLeaseHandler,
    ResetSessionResumeSecretHandler,
    RevokeEnrollmentTokenHandler,
    RotateEnrollmentTokenHandler,
    UpdateEnrollmentTokenHandler,
    VerifySessionResumeHandler,
    release_lease_if_current,
)
from multi_agent_mcp.application.registry.handlers import (
    BindExternalSessionHandler,
    CreateSessionHandler,
    DeleteAgentHandler,
    DeleteSessionHandler,
    DeleteTicketHandler,
    GetSelfSessionHandler,
    InspectAgentRuntimeHandler,
    IssueTicketHandler,
    ListAgentsHandler,
    RegisterAgentHandler,
    RevokeTicketHandler,
    SetAgentStatusHandler,
    UpdateAgentHandler,
    UpdateSelfProfileHandler,
    UpdateSessionHandler,
)
from multi_agent_mcp.application.registry.instantiation import ManagedAgentInstantiation
from multi_agent_mcp.application.registry.lease_stream_registry import (
    LeaseStreamRegistry,
    LeaseWaiterHub,
)
from multi_agent_mcp.application.registry.model_catalog import ModelCatalogHandler
from multi_agent_mcp.application.registry.native_import import ImportConversationHandler
from multi_agent_mcp.application.registry.operator_handlers import (
    CreateOperatorHandler,
    ListOperatorsHandler,
    RevokeOperatorHandler,
    serialize_operator_credential,
)
from multi_agent_mcp.application.registry.probe_handler import (
    ProbeAgentRuntimeHandler,
    ProbeSessionWorkspaceHandler,
)
from multi_agent_mcp.application.registry.project_handlers import (
    CollaborationProjects,
    ControlProjectService,
)
from multi_agent_mcp.application.runtime_interaction import RuntimeInteractionService
from multi_agent_mcp.bootstrap.settings import ServiceSettings
from multi_agent_mcp.domain.canonical import (
    format_entity_id,
    now_ms,
    parse_entity_id,
    require_single_line_name,
)
from multi_agent_mcp.domain.model.chat import Chat, ChatKind
from multi_agent_mcp.domain.model.common import MonotonicIdGenerator
from multi_agent_mcp.domain.model.invitation import ChatInvitation, InvitationStatus
from multi_agent_mcp.domain.model.operator import OperatorCredential, OperatorStatus
from multi_agent_mcp.domain.policy.history_visibility_policy import (
    HistoryVisibilityPolicy,
)
from multi_agent_mcp.domain.policy.notification_policy import (
    NotificationRoutingPolicy,
)
from multi_agent_mcp.domain.policy.permission_guard import ChatPermissionGuard
from multi_agent_mcp.domain.ports.driver import AgentDriverRegistry
from multi_agent_mcp.infrastructure.persistence.sqlite.connection import (
    SqliteDatabaseConfig,
    SqliteTransactionManager,
)
from multi_agent_mcp.infrastructure.storage.local_blob_store import LocalBlobStore


class ApplicationContainer:
    """Explicitly wires all @Singleton services and manages reverse-order graceful shutdown."""

    def __init__(self, settings: ServiceSettings) -> None:
        self._close_task: asyncio.Task[None] | None = None
        self.settings = settings
        self.policy = settings.security_policy
        self.ids = MonotonicIdGenerator()
        self.tx = SqliteTransactionManager(
            SqliteDatabaseConfig(database_path=settings.database_path)
        )
        self.blobs = LocalBlobStore(settings.blob_root_dir)
        self.driver_registry = AgentDriverRegistry()

        # Shared cross-cutting domain & application services
        self.authenticator = TicketAuthenticator(
            self.tx,
            local_console_secret=settings.local_console_secret,
        )
        self.enrollment_authenticator = EnrollmentAuthenticator(self.tx)
        self.idempotency = IdempotencyExecutor(self.tx)
        self.qualifier = EntityQualifier(self.policy)
        self.permission_guard = ChatPermissionGuard()
        self.visibility_policy = HistoryVisibilityPolicy()
        self.notification_policy = NotificationRoutingPolicy()

        # Registry, Operator & AccessTicket Handlers
        self.register_agent = RegisterAgentHandler(
            on_committed=self._directory_updated,
            tx=self.tx,
            ids=self.ids,
            idempotency=self.idempotency,
            policy=self.policy,
        )
        self.update_agent = UpdateAgentHandler(
            on_committed=self._directory_updated,
            idempotency=self.idempotency,
            qualifier=self.qualifier,
            policy=self.policy,
        )
        self.set_agent_status = SetAgentStatusHandler(
            on_committed=self._directory_updated,
            idempotency=self.idempotency,
            qualifier=self.qualifier,
        )
        self.delete_agent = DeleteAgentHandler(
            on_committed=self._subjects_removed,
            idempotency=self.idempotency,
            qualifier=self.qualifier,
            policy=self.policy,
        )
        self.list_agents = ListAgentsHandler(
            tx=self.tx,
            drivers=self.driver_registry,
        )
        self.model_catalog = ModelCatalogHandler(
            tx=self.tx,
            drivers=self.driver_registry,
            secret_references=settings.secret_references,
        )
        self.create_session = CreateSessionHandler(
            on_committed=self._directory_updated,
            ids=self.ids,
            idempotency=self.idempotency,
            qualifier=self.qualifier,
            policy=self.policy,
        )
        self.instantiation = ManagedAgentInstantiation(
            on_directory_updated=self._directory_updated,
            tx=self.tx,
            idempotency=self.idempotency,
            policy=self.policy,
            drivers=self.driver_registry,
            sessions=self.create_session,
            on_approval_updated=self._approval_updated_callback,
        )
        self.update_session = UpdateSessionHandler(
            on_committed=self._directory_updated,
            idempotency=self.idempotency,
            qualifier=self.qualifier,
            policy=self.policy,
        )
        self.get_self_session = GetSelfSessionHandler(tx=self.tx)
        self.update_self_profile = UpdateSelfProfileHandler(
            on_directory_updated=self._directory_updated,
            on_projects_changed=self._projects_changed,
            idempotency=self.idempotency,
        )
        self.delete_session = DeleteSessionHandler(
            on_committed=self._subjects_removed,
            idempotency=self.idempotency,
            qualifier=self.qualifier,
        )
        self.bind_external_session = BindExternalSessionHandler(tx=self.tx)
        self.issue_ticket = IssueTicketHandler(
            idempotency=self.idempotency,
            qualifier=self.qualifier,
            policy=self.policy,
        )
        self.revoke_ticket = RevokeTicketHandler(
            on_committed=self.ticket_revoked, idempotency=self.idempotency
        )
        self.delete_ticket = DeleteTicketHandler(
            on_committed=self._directory_updated, idempotency=self.idempotency
        )

        # Operator Credential (`mao1.`) Handlers
        self.create_operator = CreateOperatorHandler(idempotency=self.idempotency)
        self.list_operators = ListOperatorsHandler(tx=self.tx)
        self.revoke_operator = RevokeOperatorHandler(idempotency=self.idempotency)

        # Agent Enrollment (`mae1.`) & Lease Stream Handlers
        self.issue_enrollment_token = IssueEnrollmentTokenHandler(
            on_committed=self._directory_updated,
            idempotency=self.idempotency,
            qualifier=self.qualifier,
            policy=self.policy,
        )
        self.list_enrollment_tokens = ListEnrollmentTokensHandler(tx=self.tx)
        self.update_enrollment_token = UpdateEnrollmentTokenHandler(
            on_committed=self._directory_updated,
            idempotency=self.idempotency,
        )
        self.rotate_enrollment_token = RotateEnrollmentTokenHandler(
            on_committed=self._credentials_changed,
            idempotency=self.idempotency,
        )
        self.revoke_enrollment_token = RevokeEnrollmentTokenHandler(
            on_committed=self._credentials_changed,
            idempotency=self.idempotency,
        )
        self.delete_enrollment_token = DeleteEnrollmentTokenHandler(
            on_committed=self._credentials_changed,
            idempotency=self.idempotency,
        )
        self.lease_stream_registry = LeaseStreamRegistry()
        self.lease_waiter_hub = LeaseWaiterHub()
        self.enroll_agent_session = EnrollAgentSessionHandler(
            tx=self.tx,
            ids=self.ids,
        )
        self.ack_agent_enroll = AckAgentEnrollHandler(tx=self.tx)
        self.renew_agent_session_lease = RenewAgentSessionLeaseHandler(
            tx=self.tx,
            lease_stream_registry=self.lease_stream_registry,
        )
        self.release_agent_session_lease = ReleaseAgentSessionLeaseHandler(tx=self.tx)
        self.verify_session_resume = VerifySessionResumeHandler(tx=self.tx)
        self.reclaim_orphaned_enrollment_leases = (
            ReclaimOrphanedEnrollmentLeasesHandler(tx=self.tx)
        )
        self.reset_session_resume_secret = ResetSessionResumeSecretHandler(
            on_committed=self._credentials_changed, idempotency=self.idempotency
        )

        # Runtime Inspection & Probing
        self.inspect_agent_runtime = InspectAgentRuntimeHandler(
            tx=self.tx,
            drivers=self.driver_registry,
            policy=self.policy,
        )
        self.probe_agent_runtime = ProbeAgentRuntimeHandler(
            tx=self.tx,
            secret_references=settings.secret_references,
        )
        self.import_conversation = ImportConversationHandler(
            on_committed=self._directory_updated,
            tx=self.tx,
            idempotency=self.idempotency,
            qualifier=self.qualifier,
            policy=self.policy,
            inspect=self.inspect_agent_runtime,
            probe=self.probe_agent_runtime,
            sessions=self.create_session,
        )
        self.probe_session_workspace = ProbeSessionWorkspaceHandler(
            tx=self.tx,
            policy=self.policy,
            secret_references=settings.secret_references,
        )

        # Autonomous Agent Request & Human One-Click Approval Handlers
        self.submit_approval = SubmitApprovalRequestHandler(
            tx=self.tx,
            idempotency=self.idempotency,
            policy=self.policy,
        )
        self.cancel_approval = CancelApprovalRequestHandler(
            tx=self.tx,
            idempotency=self.idempotency,
            policy=self.policy,
        )
        self.my_requests = MyApprovalRequestsHandler(tx=self.tx)
        self.list_control_approvals = ListControlApprovalsHandler(tx=self.tx)
        self.get_control_approval_detail = GetControlApprovalDetailHandler(
            tx=self.tx,
            secret_references=settings.secret_references,
        )
        self.probe_approval_draft = ProbeApprovalDraftHandler(
            tx=self.tx,
            policy=self.policy,
            probe=self.probe_agent_runtime,
            native_import=self.import_conversation,
        )
        self.approve_request = ApproveRequestHandler(
            on_committed=self._directory_updated,
            tx=self.tx,
            idempotency=self.idempotency,
            policy=self.policy,
            register_agent=self.register_agent,
            update_agent=self.update_agent,
            instantiation=self.instantiation,
            native_import=self.import_conversation,
        )
        self.reject_request = RejectRequestHandler(
            tx=self.tx,
            idempotency=self.idempotency,
            policy=self.policy,
        )
        self.approval_sweeper = ApprovalExpirationSweeper(
            tx=self.tx,
            policy=self.policy,
        )

        # Discovery & Control-Plane Read-Only Audit Handlers
        # In-memory native runtime interaction service (Ask & Approve; zero DB schema change)
        self.runtime_interactions = RuntimeInteractionService(
            tx=self.tx,
            policy=self.policy,
            local_console_enabled=settings.local_console_secret is not None,
        )

        self.execution_status = ExecutionStatusService(
            tx=self.tx,
            drivers=self.driver_registry,
            interactions=self.runtime_interactions,
            connection=lambda sid: (
                self.delivery_orchestrator.native_connection_for(sid)
                if self.delivery_orchestrator
                else None
            ),
        )
        self.list_sessions = ListDiscoverableSessionsHandler(self.execution_status)
        self.list_chats = ListChatsHandler(tx=self.tx)
        self.get_chat_detail = GetChatDetailHandler(
            tx=self.tx,
            qualifier=self.qualifier,
        )
        self.control_projects = ControlProjectService(
            tx=self.tx, ids=self.ids, idempotency=self.idempotency, policy=self.policy
        )
        self.control_group_audit = ControlPlaneGroupAuditHandler(
            tx=self.tx,
            blobs=self.blobs,
            policy=self.policy,
        )

        # Chat Lifecycle Handlers
        self.collaboration_projects = CollaborationProjects(
            guard=self.permission_guard,
            tx=self.tx,
            idempotency=self.idempotency,
            qualifier=self.qualifier,
            on_change=self._projects_changed,
        )
        self.create_chat = CreateChatHandler(
            on_created=self._chat_created,
            on_projects_changed=self._projects_changed,
            ids=self.ids,
            idempotency=self.idempotency,
            qualifier=self.qualifier,
            policy=self.policy,
        )
        self.update_chat = UpdateChatHandler(
            on_committed=self._chat_directory_changed,
            idempotency=self.idempotency,
            qualifier=self.qualifier,
            guard=self.permission_guard,
        )
        self.delete_chat = DeleteChatHandler(
            on_committed=self._chat_directory_changed,
            tx=self.tx,
            ids=self.ids,
            idempotency=self.idempotency,
            qualifier=self.qualifier,
            guard=self.permission_guard,
            blobs=self.blobs,
        )
        self.control_group_governance = ControlPlaneGroupGovernanceHandler(
            on_transfer=self._owner_transferred,
            on_dissolve=self._group_dissolved,
            tx=self.tx,
            ids=self.ids,
            idempotency=self.idempotency,
            blobs=self.blobs,
        )

        # Invitation Handlers
        self.send_invitation = SendInvitationHandler(
            on_committed=self._invitation_changed,
            ids=self.ids,
            idempotency=self.idempotency,
            qualifier=self.qualifier,
            guard=self.permission_guard,
            policy=self.policy,
        )
        self.list_invitations = ListInvitationsHandler(
            tx=self.tx,
            qualifier=self.qualifier,
        )
        self.respond_invitation = RespondInvitationHandler(
            on_committed=self._invitation_changed,
            ids=self.ids,
            idempotency=self.idempotency,
            qualifier=self.qualifier,
        )
        self.cancel_invitation = CancelInvitationHandler(
            on_committed=self._invitation_changed,
            idempotency=self.idempotency,
            qualifier=self.qualifier,
            guard=self.permission_guard,
        )

        # Membership Handlers
        self.update_self_member = UpdateSelfMemberHandler(
            on_committed=self._chat_updated,
            idempotency=self.idempotency,
            qualifier=self.qualifier,
            guard=self.permission_guard,
        )
        self.leave_chat = LeaveChatHandler(
            on_committed=self._chat_directory_changed,
            idempotency=self.idempotency,
            qualifier=self.qualifier,
            guard=self.permission_guard,
        )
        self.update_member = UpdateMemberHandler(
            on_committed=self._chat_updated,
            idempotency=self.idempotency,
            qualifier=self.qualifier,
            guard=self.permission_guard,
        )
        self.remove_member = RemoveMemberHandler(
            on_committed=self._chat_directory_changed,
            idempotency=self.idempotency,
            qualifier=self.qualifier,
            guard=self.permission_guard,
        )

        # Messaging & Attachment Read Handlers
        self.read_incoming = ReadIncomingHandler(
            tx=self.tx,
            qualifier=self.qualifier,
            visibility=self.visibility_policy,
            on_read=self._member_read,
            activity=self.execution_status,
        )
        self.read_history = ReadHistoryHandler(
            on_read=self._member_read,
            tx=self.tx,
            qualifier=self.qualifier,
            guard=self.permission_guard,
            visibility=self.visibility_policy,
        )
        self.send_message = SendMessageHandler(
            on_committed=self._message_posted,
            tx=self.tx,
            ids=self.ids,
            idempotency=self.idempotency,
            qualifier=self.qualifier,
            guard=self.permission_guard,
            visibility=self.visibility_policy,
            notification_policy=self.notification_policy,
            policy=self.policy,
            blobs=self.blobs,
        )
        self.read_attachment = ReadAttachmentHandler(
            tx=self.tx,
            qualifier=self.qualifier,
            guard=self.permission_guard,
            visibility=self.visibility_policy,
            blobs=self.blobs,
        )

        # Optional pluggable delivery orchestrator & UI signal broker
        self.delivery_orchestrator: Any = None
        self.ui_event_broker: Any = None

    def attach_delivery_orchestrator(self, orchestrator: Any) -> None:
        self.delivery_orchestrator = orchestrator
        orchestrator.bind_receipt_listener(
            lambda chat_id: self.read_incoming.waiters.notify(chat_id=chat_id)
        )
        self.runtime_interactions.bind_notifiers(
            on_orchestrator_wakeup=orchestrator.notify_new_work
        )
        self.create_chat.bind_outbox_notifier(orchestrator.notify_new_work)
        self.send_invitation.bind_outbox_notifier(orchestrator.notify_new_work)
        self.send_message.bind_outbox_notifier(orchestrator.notify_new_work)
        self.update_session.bind_session_closed_hook(orchestrator.notify_session_closed)
        self.delete_session.bind_session_closed_hook(orchestrator.notify_session_closed)
        self.set_agent_status.bind_agent_disabled_hook(
            orchestrator.notify_agent_disabled
        )
        self.delete_agent.bind_runtime_hooks(
            on_agent_disabled=orchestrator.notify_agent_disabled,
            on_session_closed=orchestrator.notify_session_closed,
            on_outbox_enqueued=orchestrator.notify_new_work,
            on_approval_updated=self._approval_updated_callback,
        )
        self._rebind_approval_notifiers()

    def ticket_revoked(self, ticket_id: str) -> None:
        self.read_incoming.waiters.notify(ticket_id=ticket_id)
        if self.ui_event_broker:
            self.ui_event_broker.publish_ticket_revoked(ticket_id)

    def _credentials_changed(self, ticket_ids: tuple[str, ...]) -> None:
        for ticket_id in ticket_ids:
            self.ticket_revoked(ticket_id)
        self._directory_updated()

    def _subjects_removed(
        self, ticket_ids: tuple[str, ...], chats: tuple[str, ...]
    ) -> None:
        if self.ui_event_broker:
            for chat in chats:
                cid = parse_entity_id(chat, entity_kind="chat")
                # Invitations exist exclusively on groups.
                self.ui_event_broker.publish_invitation_updated(chat_id=cid)
                self.ui_event_broker.publish_workspace_group_updated(cid)
        self._credentials_changed(ticket_ids)

    def _directory_updated(self) -> None:
        if self.ui_event_broker is not None:
            self.ui_event_broker.publish_directory_updated()

    def _chat_created(
        self, kind: ChatKind, chat_id: int, invited: tuple[str, ...]
    ) -> None:
        broker = self.ui_event_broker
        if broker is None:
            return
        broker.publish_chat_updated(chat_id)
        if kind is ChatKind.GROUP:
            broker.publish_directory_updated(chat_id=chat_id)
            for target_id in invited:
                broker.publish_invitation_updated(
                    chat_id=chat_id, target_agent_id=target_id
                )
            if invited:
                broker.publish_delivery_updated(chat_id)
        if kind is ChatKind.GROUP or self.policy.allow_control_plane_direct_chat_audit:
            broker.publish_workspace_group_updated(chat_id)

    def _owner_transferred(self, chat_id: int) -> None:
        if self.ui_event_broker:
            self.ui_event_broker.publish_chat_updated(chat_id)
            self.ui_event_broker.publish_workspace_group_updated(chat_id)

    def _group_dissolved(self, chat_id: int) -> None:
        self.read_incoming.waiters.notify(chat_id=chat_id)
        if self.ui_event_broker:
            self.ui_event_broker.publish_directory_updated(chat_id=chat_id)
            self.ui_event_broker.publish_workspace_group_updated(chat_id)

    def _chat_updated(self, chat: Chat) -> None:
        self.read_incoming.waiters.notify(chat_id=chat.chat_id)
        if self.ui_event_broker:
            self.ui_event_broker.publish_chat_updated(chat.chat_id)
            self._workspace_changed(chat.chat_kind, chat.chat_id)

    def _chat_directory_changed(self, chat: Chat) -> None:
        self._chat_updated(chat)
        if self.ui_event_broker and chat.chat_kind is ChatKind.GROUP:
            self.ui_event_broker.publish_directory_updated(chat_id=chat.chat_id)

    def _message_posted(self, chat: Chat, recipients: tuple[int, ...]) -> None:
        self.read_incoming.waiters.notify(chat_id=chat.chat_id, session_ids=recipients)
        if self.ui_event_broker:
            self.ui_event_broker.publish_chat_updated(chat.chat_id)
            self._workspace_changed(chat.chat_kind, chat.chat_id)
        if self.ui_event_broker and (
            chat.chat_kind is ChatKind.GROUP
            or self.policy.allow_control_plane_direct_chat_audit
        ):
            self.ui_event_broker.publish_delivery_updated(chat.chat_id)

    def _invitation_changed(self, invite: ChatInvitation) -> None:
        if invite.status is InvitationStatus.ACCEPTED:
            self.read_incoming.waiters.notify(chat_id=invite.chat_id)
        broker = self.ui_event_broker
        if not broker:
            return
        broker.publish_invitation_updated(
            chat_id=invite.chat_id,
            target_agent_id=format_entity_id(
                invite.target_principal.session_id_int, entity_kind="agent"
            ),
        )
        broker.publish_chat_updated(invite.chat_id)
        broker.publish_workspace_group_updated(invite.chat_id)
        if invite.status is InvitationStatus.ACCEPTED:
            broker.publish_directory_updated(chat_id=invite.chat_id)
        if invite.status is InvitationStatus.PENDING:
            broker.publish_delivery_updated(invite.chat_id)

    def _member_read(self, kind: ChatKind, chat_id: int) -> None:
        self.read_incoming.waiters.notify(chat_id=chat_id)
        self._workspace_changed(kind, chat_id)

    def _workspace_changed(self, kind: ChatKind, chat_id: int) -> None:
        if self.ui_event_broker and (
            kind is ChatKind.GROUP or self.policy.allow_control_plane_direct_chat_audit
        ):
            self.ui_event_broker.publish_workspace_group_updated(chat_id)

    def _projects_changed(self, kind: ChatKind | None) -> None:
        if (
            kind is ChatKind.DIRECT
            and not self.policy.allow_control_plane_direct_chat_audit
        ):
            return
        if self.ui_event_broker is not None:
            self.ui_event_broker.publish_projects_updated()

    def _approval_updated_callback(self, request_id: str) -> None:
        if self.ui_event_broker is not None and hasattr(
            self.ui_event_broker, "publish_approval_updated"
        ):
            self.ui_event_broker.publish_approval_updated(request_id)

    def _rebind_approval_notifiers(self) -> None:
        outbox_cb = (
            self.delivery_orchestrator.notify_new_work
            if self.delivery_orchestrator is not None
            else None
        )
        self.submit_approval.bind_notifiers(
            on_approval_updated=self._approval_updated_callback,
            on_outbox_enqueued=outbox_cb,
        )
        self.cancel_approval.bind_notifiers(
            on_approval_updated=self._approval_updated_callback,
            on_outbox_enqueued=outbox_cb,
        )
        self.approve_request.bind_notifiers(
            on_approval_updated=self._approval_updated_callback,
            on_outbox_enqueued=outbox_cb,
            on_post_approve_model_refresh=self.approve_request._on_post_approve_model_refresh,
        )
        self.reject_request.bind_notifiers(
            on_approval_updated=self._approval_updated_callback,
            on_outbox_enqueued=outbox_cb,
        )
        self.approval_sweeper.bind_notifiers(
            on_approval_updated=self._approval_updated_callback,
            on_outbox_enqueued=outbox_cb,
        )

    def bind_ui_event_broker(self, broker: Any) -> None:
        self.ui_event_broker = broker
        self.revoke_operator.bind_revoked_notifier(broker.publish_operator_revoked)
        if hasattr(broker, "publish_runtime_interaction_updated"):
            self.runtime_interactions.bind_notifiers(
                on_signal_changed=broker.publish_runtime_interaction_updated
            )
        outbox_cb = (
            self.delivery_orchestrator.notify_new_work
            if self.delivery_orchestrator is not None
            else None
        )
        self.delete_agent.bind_runtime_hooks(
            on_agent_disabled=(
                self.delivery_orchestrator.notify_agent_disabled
                if self.delivery_orchestrator is not None
                else None
            ),
            on_session_closed=(
                self.delivery_orchestrator.notify_session_closed
                if self.delivery_orchestrator is not None
                else None
            ),
            on_outbox_enqueued=outbox_cb,
            on_approval_updated=self._approval_updated_callback,
        )
        self._rebind_approval_notifiers()

    def reconcile_pending_blob_cleanups(self) -> int:
        """Best-effort drain of blob_cleanup_outbox (runs at startup or operator maintenance)."""
        cleaned = 0
        with self.tx.read() as uow:
            pending = uow.attachments.list_pending_blob_cleanups(limit=200)
        for item in pending:
            try:
                self.blobs.delete(item.blob_locator)
            except Exception as exc:
                with self.tx.write() as uow:
                    uow.attachments.record_blob_cleanup_failure(
                        cleanup_id=item.cleanup_id, error=str(exc)
                    )
            else:
                with self.tx.write() as uow:
                    uow.attachments.delete_blob_cleanup(item.cleanup_id)
                cleaned += 1
        return cleaned

    def bootstrap_operator_credential(
        self, *, name: str = "root_operator"
    ) -> dict[str, Any]:
        """Mint a persistent remote Control Plane OperatorCredential (`mao1.`) out-of-band via CLI."""
        cleaned_name = require_single_line_name(
            name, field_name="operator.name", max_length=128
        )
        t_now = now_ms()
        cred_id = f"op_root_{uuid.uuid4().hex[:16]}"
        raw_token, secret_hash = mint_operator_token(cred_id)
        cred = OperatorCredential(
            credential_id=cred_id,
            name=cleaned_name,
            secret_sha256=secret_hash,
            status=OperatorStatus.ACTIVE,
            created_at_ms=t_now,
            last_used_at_ms=None,
            revoked_at_ms=None,
        )
        with self.tx.write() as uow:
            uow.operators.insert(cred)
        return {
            "operator": serialize_operator_credential(cred),
            "operator_token": raw_token,
        }

    def release_lease_on_disconnect(
        self, *, session_id: int, lease_id: str
    ) -> dict[str, Any]:
        """Conditional atomic lease release for stream disconnect/cancellation (preserves unexpired pending claim)."""
        with self.tx.write() as uow:
            return release_lease_if_current(
                uow,
                session_id=session_id,
                lease_id=lease_id,
                now_ms=now_ms(),
                burn_pending_claim=False,
            )

    def begin_shutdown(self, *, reason: str = "server_shutdown") -> None:
        """Pre-drain shutdown hook called BEFORE Uvicorn waits on active connections."""
        self.read_incoming.waiters.shutdown()
        if self.delivery_orchestrator is not None:
            self.delivery_orchestrator.begin_shutdown()
        self.lease_stream_registry.begin_shutdown(reason=reason)
        self.lease_waiter_hub.wake_all()
        if self.ui_event_broker is not None and hasattr(
            self.ui_event_broker, "publish_server_shutdown"
        ):
            self.ui_event_broker.publish_server_shutdown()

    async def aclose(self) -> None:
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close_services())
        if self._close_task.done():
            self._close_task.result()
        else:
            await asyncio.shield(self._close_task)

    async def _close_services(self) -> None:
        try:
            await self._drain()
        finally:
            await asyncio.to_thread(self.tx.close)

    async def _drain(self) -> None:
        self.begin_shutdown(reason="server_shutdown")
        await self.execution_status.aclose()
        await self.runtime_interactions.shutdown()
        if self.delivery_orchestrator is not None:
            await self.delivery_orchestrator.aclose()
        await self.driver_registry.aclose()
