"""Typed domain error hierarchy and deterministic error codes."""

from __future__ import annotations

from enum import Enum
from typing import Any


class DomainErrorCode(str, Enum):
    INVALID_ARGUMENT = "invalid_argument"
    NOT_FOUND = "not_found"
    PERMISSION_DENIED = "permission_denied"
    TOOL_NOT_AUTHORIZED = "tool_not_authorized"
    AUTHENTICATION_REQUIRED = "authentication_required"
    TICKET_INVALID = "ticket_invalid"
    TICKET_REVOKED = "ticket_revoked"
    TICKET_EXPIRED = "ticket_expired"
    ENROLLMENT_TOKEN_INVALID = "enrollment_token_invalid"
    ENROLLMENT_TOKEN_NOT_FOR_MCP = "enrollment_token_not_for_mcp"
    CONSOLE_TOKEN_NOT_FOR_COLLABORATION = "console_token_not_for_collaboration"
    OPERATOR_CREDENTIAL_INVALID = "operator_credential_invalid"
    OPERATOR_CREDENTIAL_REVOKED = "operator_credential_revoked"
    OPERATOR_TOKEN_NOT_FOR_COLLABORATION = "operator_token_not_for_collaboration"
    SESSION_LEASE_ACTIVE = "session_lease_active"
    AGENT_LIVE_SESSIONS_FULL = "agent_live_sessions_full"
    LEASE_STREAM_REQUIRED = "lease_stream_required"
    SERVICE_SHUTTING_DOWN = "service_shutting_down"
    SERVER_INSTANCE_LOCKED = "server_instance_locked"
    RESUME_CREDENTIAL_REQUIRED = "resume_credential_required"
    CONVERSATION_BINDING_MISMATCH = "conversation_binding_mismatch"
    DIRECT_CHAT_PRIVACY_PROTECTED = "direct_chat_privacy_protected"
    SESSION_NAME_REQUIRED = "session_name_required"
    AMBIGUOUS_MENTION = "ambiguous_mention"
    NAME_ID_MISMATCH = "name_id_mismatch"
    CONFLICT = "conflict"
    COMMAND_CONFLICT = "command_conflict"
    INVALID_STATE_TRANSITION = "invalid_state_transition"
    SPEAKING_REVOKED = "speaking_revoked"
    DIRECT_CHAT_OPERATION_NOT_ALLOWED = "direct_chat_operation_not_allowed"
    SESSION_NOT_DISCOVERABLE = "session_not_discoverable"
    SESSION_ALREADY_IN_CHAT = "session_already_in_chat"
    INVITATION_ALREADY_PENDING = "invitation_already_pending"
    APPROVAL_NOT_PENDING = "approval_not_pending"
    APPROVAL_EXPIRED = "approval_expired"
    DUPLICATE_PENDING_APPROVAL = "duplicate_pending_approval"
    APPROVAL_DIGEST_MISMATCH = "approval_digest_mismatch"
    TARGET_AGENT_VERSION_CONFLICT = "target_agent_version_conflict"
    MANAGED_EXECUTION_UNAVAILABLE = "managed_execution_unavailable"
    INTERACTION_CHANNEL_UNAVAILABLE = "interaction_channel_unavailable"
    INTERACTION_NOT_PENDING = "interaction_not_pending"
    INTERACTION_EXPIRED = "interaction_expired"
    INTERACTION_UNSUPPORTED = "interaction_unsupported"
    INTERACTION_CAPACITY_EXCEEDED = "interaction_capacity_exceeded"
    DISPATCH_YIELDED = "dispatch_yielded"
    ATTACHMENT_UNAVAILABLE = "attachment_unavailable"
    BINARY_ATTACHMENT = "binary_attachment"
    DRIVER_ERROR = "driver_error"
    DELIVERY_OUTCOME_UNKNOWN = "delivery_outcome_unknown"
    TURN_CANCELLED = "turn_cancelled"
    ENVELOPE_BUDGET_EXCEEDED = "envelope_budget_exceeded"
    RUNTIME_BUSY = "runtime_busy"
    PERSISTENCE_ERROR = "persistence_error"
    SCHEMA_VERSION_MISMATCH = "schema_version_mismatch"


class DomainError(RuntimeError):
    """Base typed error raised across domain and application boundaries."""

    def __init__(
        self,
        code: DomainErrorCode,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        if not isinstance(code, DomainErrorCode):
            raise TypeError("code must be a DomainErrorCode")
        self.code = code
        self.details: dict[str, Any] | None = (
            dict(details) if details is not None else None
        )
        super().__init__(message)


class ValidationError(DomainError):
    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(DomainErrorCode.INVALID_ARGUMENT, message, details=details)


class NotFoundError(DomainError):
    def __init__(
        self,
        message: str,
        *,
        code: DomainErrorCode = DomainErrorCode.NOT_FOUND,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code, message, details=details)


class PermissionDeniedError(DomainError):
    def __init__(
        self,
        message: str,
        *,
        code: DomainErrorCode = DomainErrorCode.PERMISSION_DENIED,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code, message, details=details)


class ToolNotAuthorizedError(PermissionDeniedError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code=DomainErrorCode.TOOL_NOT_AUTHORIZED)


class AuthenticationError(DomainError):
    def __init__(
        self,
        message: str,
        *,
        code: DomainErrorCode = DomainErrorCode.AUTHENTICATION_REQUIRED,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code, message, details=details)


class SpeakingRevokedError(PermissionDeniedError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code=DomainErrorCode.SPEAKING_REVOKED)


class DirectChatOperationNotAllowedError(PermissionDeniedError):
    def __init__(self, message: str) -> None:
        super().__init__(
            message,
            code=DomainErrorCode.DIRECT_CHAT_OPERATION_NOT_ALLOWED,
        )


class SessionNotDiscoverableError(PermissionDeniedError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code=DomainErrorCode.SESSION_NOT_DISCOVERABLE)


class NameIdMismatchError(DomainError):
    def __init__(self, message: str) -> None:
        super().__init__(DomainErrorCode.NAME_ID_MISMATCH, message)


class ConflictError(DomainError):
    def __init__(
        self,
        message: str,
        *,
        code: DomainErrorCode = DomainErrorCode.CONFLICT,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code, message, details=details)


class CommandConflictError(ConflictError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code=DomainErrorCode.COMMAND_CONFLICT)


class InvalidStateTransitionError(ConflictError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code=DomainErrorCode.INVALID_STATE_TRANSITION)


class DriverExecutionError(DomainError):
    def __init__(
        self,
        message: str,
        *,
        code: DomainErrorCode = DomainErrorCode.DRIVER_ERROR,
        stage: str = "driver",
        retryable: bool = True,
    ) -> None:
        self.stage = stage
        self.retryable = retryable
        super().__init__(code, message)


class TransportFileNotFoundError(DriverExecutionError):
    """The execution host proved absence, distinct from a failed read."""


class DeliveryOutcomeUnknownError(DriverExecutionError):
    """Raised when input was already dispatched to an external CLI/SSH process before disconnect/timeout."""

    def __init__(self, message: str, *, stage: str = "post_dispatch") -> None:
        super().__init__(
            message,
            code=DomainErrorCode.DELIVERY_OUTCOME_UNKNOWN,
            stage=stage,
            retryable=False,
        )


class RuntimeDispatchYieldedError(DriverExecutionError):
    """Raised BEFORE before_external_dispatch when mid-turn appendability closes inside the write slot."""

    def __init__(self, message: str, *, stage: str = "mid_turn_yielded") -> None:
        super().__init__(
            message,
            code=DomainErrorCode.DISPATCH_YIELDED,
            stage=stage,
            retryable=True,
        )


class PersistenceError(DomainError):
    def __init__(self, message: str) -> None:
        super().__init__(DomainErrorCode.PERSISTENCE_ERROR, message)


class SchemaVersionError(DomainError):
    def __init__(self, message: str) -> None:
        super().__init__(DomainErrorCode.SCHEMA_VERSION_MISMATCH, message)


class ServerInstanceLockError(DomainError):
    """Raised fail-closed when another lease-serving Multi-Agent MCP server already holds the DB exclusive lock."""

    def __init__(self, message: str) -> None:
        super().__init__(DomainErrorCode.SERVER_INSTANCE_LOCKED, message)
