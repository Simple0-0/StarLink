use serde_json::{Value, json};
use std::fmt;

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Code {
    InvalidArgument,
    NotFound,
    PermissionDenied,
    ToolNotAuthorized,
    AuthenticationRequired,
    TicketInvalid,
    TicketRevoked,
    TicketExpired,
    EnrollmentTokenInvalid,
    EnrollmentTokenNotForMcp,
    ConsoleTokenNotForCollaboration,
    OperatorCredentialInvalid,
    OperatorCredentialRevoked,
    OperatorTokenNotForCollaboration,
    SessionLeaseActive,
    AgentLiveSessionsFull,
    LeaseStreamRequired,
    ServiceShuttingDown,
    ServerInstanceLocked,
    ResumeCredentialRequired,
    ConversationBindingMismatch,
    DirectChatPrivacyProtected,
    SessionNameRequired,
    AmbiguousMention,
    NameIdMismatch,
    Conflict,
    CommandConflict,
    InvalidStateTransition,
    SpeakingRevoked,
    DirectChatOperationNotAllowed,
    SessionNotDiscoverable,
    SessionAlreadyInChat,
    InvitationAlreadyPending,
    ApprovalNotPending,
    ApprovalExpired,
    DuplicatePendingApproval,
    ApprovalDigestMismatch,
    TargetAgentVersionConflict,
    ManagedExecutionUnavailable,
    InteractionChannelUnavailable,
    InteractionNotPending,
    InteractionExpired,
    InteractionUnsupported,
    InteractionCapacityExceeded,
    DispatchYielded,
    AttachmentUnavailable,
    BinaryAttachment,
    DriverError,
    DeliveryOutcomeUnknown,
    TurnCancelled,
    EnvelopeBudgetExceeded,
    RuntimeBusy,
    PersistenceError,
    SchemaVersionMismatch,
}
impl Code {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::InvalidArgument => "invalid_argument",
            Self::NotFound => "not_found",
            Self::PermissionDenied => "permission_denied",
            Self::ToolNotAuthorized => "tool_not_authorized",
            Self::AuthenticationRequired => "authentication_required",
            Self::TicketInvalid => "ticket_invalid",
            Self::TicketRevoked => "ticket_revoked",
            Self::TicketExpired => "ticket_expired",
            Self::EnrollmentTokenInvalid => "enrollment_token_invalid",
            Self::EnrollmentTokenNotForMcp => "enrollment_token_not_for_mcp",
            Self::ConsoleTokenNotForCollaboration => "console_token_not_for_collaboration",
            Self::OperatorCredentialInvalid => "operator_credential_invalid",
            Self::OperatorCredentialRevoked => "operator_credential_revoked",
            Self::OperatorTokenNotForCollaboration => "operator_token_not_for_collaboration",
            Self::SessionLeaseActive => "session_lease_active",
            Self::AgentLiveSessionsFull => "agent_live_sessions_full",
            Self::LeaseStreamRequired => "lease_stream_required",
            Self::ServiceShuttingDown => "service_shutting_down",
            Self::ServerInstanceLocked => "server_instance_locked",
            Self::ResumeCredentialRequired => "resume_credential_required",
            Self::ConversationBindingMismatch => "conversation_binding_mismatch",
            Self::DirectChatPrivacyProtected => "direct_chat_privacy_protected",
            Self::SessionNameRequired => "session_name_required",
            Self::AmbiguousMention => "ambiguous_mention",
            Self::NameIdMismatch => "name_id_mismatch",
            Self::Conflict => "conflict",
            Self::CommandConflict => "command_conflict",
            Self::InvalidStateTransition => "invalid_state_transition",
            Self::SpeakingRevoked => "speaking_revoked",
            Self::DirectChatOperationNotAllowed => "direct_chat_operation_not_allowed",
            Self::SessionNotDiscoverable => "session_not_discoverable",
            Self::SessionAlreadyInChat => "session_already_in_chat",
            Self::InvitationAlreadyPending => "invitation_already_pending",
            Self::ApprovalNotPending => "approval_not_pending",
            Self::ApprovalExpired => "approval_expired",
            Self::DuplicatePendingApproval => "duplicate_pending_approval",
            Self::ApprovalDigestMismatch => "approval_digest_mismatch",
            Self::TargetAgentVersionConflict => "target_agent_version_conflict",
            Self::ManagedExecutionUnavailable => "managed_execution_unavailable",
            Self::InteractionChannelUnavailable => "interaction_channel_unavailable",
            Self::InteractionNotPending => "interaction_not_pending",
            Self::InteractionExpired => "interaction_expired",
            Self::InteractionUnsupported => "interaction_unsupported",
            Self::InteractionCapacityExceeded => "interaction_capacity_exceeded",
            Self::DispatchYielded => "dispatch_yielded",
            Self::AttachmentUnavailable => "attachment_unavailable",
            Self::BinaryAttachment => "binary_attachment",
            Self::DriverError => "driver_error",
            Self::DeliveryOutcomeUnknown => "delivery_outcome_unknown",
            Self::TurnCancelled => "turn_cancelled",
            Self::EnvelopeBudgetExceeded => "envelope_budget_exceeded",
            Self::RuntimeBusy => "runtime_busy",
            Self::PersistenceError => "persistence_error",
            Self::SchemaVersionMismatch => "schema_version_mismatch",
        }
    }
    pub fn http_status(self) -> u16 {
        match self {
            Self::InvalidArgument
            | Self::SessionNameRequired
            | Self::AmbiguousMention
            | Self::NameIdMismatch
            | Self::BinaryAttachment
            | Self::EnvelopeBudgetExceeded => 400,
            Self::AuthenticationRequired
            | Self::TicketInvalid
            | Self::TicketRevoked
            | Self::TicketExpired
            | Self::EnrollmentTokenInvalid
            | Self::EnrollmentTokenNotForMcp
            | Self::ConsoleTokenNotForCollaboration
            | Self::OperatorCredentialInvalid
            | Self::OperatorCredentialRevoked => 401,
            Self::PermissionDenied
            | Self::ToolNotAuthorized
            | Self::OperatorTokenNotForCollaboration
            | Self::DirectChatPrivacyProtected
            | Self::SpeakingRevoked
            | Self::DirectChatOperationNotAllowed
            | Self::SessionNotDiscoverable => 403,
            Self::NotFound | Self::AttachmentUnavailable => 404,
            Self::SessionLeaseActive
            | Self::AgentLiveSessionsFull
            | Self::LeaseStreamRequired
            | Self::ServerInstanceLocked
            | Self::ResumeCredentialRequired
            | Self::ConversationBindingMismatch
            | Self::Conflict
            | Self::CommandConflict
            | Self::InvalidStateTransition
            | Self::SessionAlreadyInChat
            | Self::InvitationAlreadyPending
            | Self::ApprovalNotPending
            | Self::ApprovalExpired
            | Self::DuplicatePendingApproval
            | Self::ApprovalDigestMismatch
            | Self::TargetAgentVersionConflict
            | Self::ManagedExecutionUnavailable
            | Self::InteractionChannelUnavailable
            | Self::InteractionNotPending
            | Self::InteractionCapacityExceeded
            | Self::TurnCancelled => 409,
            Self::InteractionExpired => 410,
            Self::InteractionUnsupported => 422,
            Self::DispatchYielded | Self::PersistenceError | Self::SchemaVersionMismatch => 500,
            Self::DriverError | Self::DeliveryOutcomeUnknown => 502,
            Self::ServiceShuttingDown | Self::RuntimeBusy => 503,
        }
    }
}
#[derive(Debug, Clone)]
pub struct Fault {
    pub code: Code,
    pub message: String,
    pub details: Option<Box<Value>>,
}

impl Fault {
    pub fn new(code: Code, message: impl Into<String>) -> Self {
        Self {
            code,
            message: message.into(),
            details: None,
        }
    }
    pub fn invalid(message: impl Into<String>) -> Self {
        Self::new(Code::InvalidArgument, message)
    }
    pub fn with_details(mut self, details: Value) -> Self {
        self.details = Some(Box::new(details));
        self
    }
    pub fn body(&self) -> Value {
        let mut error = json!({ "code": self.code.as_str(), "message": self.message });
        if let Some(details) = &self.details {
            error["details"] = (**details).clone();
        }
        json!({ "error": error, "ok": false })
    }
}
impl fmt::Display for Fault {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}: {}", self.code.as_str(), self.message)
    }
}
impl std::error::Error for Fault {}
