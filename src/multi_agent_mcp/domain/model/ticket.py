"""Uniform MCP collaboration tool catalog, AccessTicket (`mam1.`), and AgentEnrollmentToken (`mae1.`)."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Literal, get_args

from multi_agent_mcp.domain.canonical import (
    require_identity,
    require_non_negative_int,
    require_positive_int,
    require_sha256,
)
from multi_agent_mcp.domain.errors import ValidationError
from multi_agent_mcp.domain.model.common import Principal

# ---------------------------------------------------------------------------
# Authoritative uniform MCP collaboration tool catalog (9 tools, 32 actions)
# ---------------------------------------------------------------------------

CollaborationQueryAction = Literal[
    "self",
    "agents",
    "projects",
    "environments",
    "models",
    "chats",
    "chat_detail",
    "invitations",
]

ChatManagementAction = Literal[
    "create",
    "update",
    "delete",
    "leave",
    "update_my_settings",
    "update_projects",
]

AgentAddAction = Literal["create", "import"]
EnvironmentRequestAction = Literal["register", "add_workspace"]
MyRequestAction = Literal["list", "get", "cancel"]
MessageReadAction = Literal["incoming", "history", "attachment"]
GroupMembershipAction = Literal[
    "invite",
    "cancel_invite",
    "accept_invite",
    "reject_invite",
    "update_member",
    "remove",
]

MCP_TOOL_ACTIONS: dict[str, tuple[str, ...]] = {
    "collab_query": get_args(CollaborationQueryAction),
    "agent_add": get_args(AgentAddAction),
    "environment_request": get_args(EnvironmentRequestAction),
    "my_requests": get_args(MyRequestAction),
    "self_profile": (),
    "message_read": get_args(MessageReadAction),
    "message_send": (),
    "chat_manage": get_args(ChatManagementAction),
    "group_membership": get_args(GroupMembershipAction),
}

ALL_MCP_TOOL_NAMES: frozenset[str] = frozenset(MCP_TOOL_ACTIONS.keys())

COLLAB_CAPABILITIES: frozenset[str] = frozenset(
    (tool if not actions else f"{tool}:{a}")
    for tool, actions in MCP_TOOL_ACTIONS.items()
    for a in (actions if actions else ("",))
)


def visible_tool_actions() -> dict[str, tuple[str, ...] | None]:
    """Uniform visible MCP tool catalog identical for every authenticated AgentSession."""
    return {
        tool: (actions if actions else None)
        for tool, actions in MCP_TOOL_ACTIONS.items()
    }


def is_valid_collab_action(tool: str, action: str | None = None) -> bool:
    if tool not in MCP_TOOL_ACTIONS:
        return False
    actions = MCP_TOOL_ACTIONS[tool]
    if not actions:
        return action is None
    return action is not None and action in actions


class TicketStatus(str, Enum):
    ACTIVE = "active"
    REVOKED = "revoked"


class TicketOrigin(str, Enum):
    """Authoritative issuance provenance of an AccessTicket."""

    MANUAL = "manual"
    ENROLLMENT_LEASE = "enrollment_lease"
    MANAGED_RUNTIME = "managed_runtime"


@dataclass(frozen=True)
class AccessTicket:
    """Session-scoped Bearer identity credential (`mam1.`) for collaboration and MCP endpoints."""

    ticket_id: str
    status: TicketStatus
    secret_sha256: str | None
    session_id: int
    ticket_origin: TicketOrigin
    issued_by_actor: str | None
    expires_at_ms: int | None
    version: int
    created_at_ms: int
    updated_at_ms: int
    issued_by_enrollment_id: str | None = None
    issued_by_lease_id: str | None = None
    issued_by_runtime_id: str | None = None

    def __post_init__(self) -> None:
        require_identity(self.ticket_id, field_name="ticket_id", max_length=64)
        if not isinstance(self.status, TicketStatus):
            raise ValidationError("ticket.status must be a TicketStatus.")
        require_positive_int(self.session_id, field_name="ticket.session_id")
        if not isinstance(self.ticket_origin, TicketOrigin):
            raise ValidationError("ticket.ticket_origin must be a TicketOrigin.")

        if self.status is TicketStatus.ACTIVE:
            if self.secret_sha256 is None:
                raise ValidationError("active ticket requires secret_sha256.")
            require_sha256(self.secret_sha256, field_name="secret_sha256")
        else:
            if self.secret_sha256 is not None:
                require_sha256(self.secret_sha256, field_name="secret_sha256")

        if self.issued_by_actor is not None:
            require_identity(
                self.issued_by_actor, field_name="issued_by_actor", max_length=129
            )
        if self.expires_at_ms is not None:
            require_positive_int(self.expires_at_ms, field_name="expires_at_ms")
        if self.issued_by_enrollment_id is not None:
            require_identity(
                self.issued_by_enrollment_id,
                field_name="issued_by_enrollment_id",
                max_length=64,
            )
        if self.issued_by_lease_id is not None:
            require_identity(
                self.issued_by_lease_id,
                field_name="issued_by_lease_id",
                max_length=64,
            )
        if self.issued_by_runtime_id is not None:
            require_identity(
                self.issued_by_runtime_id,
                field_name="issued_by_runtime_id",
                max_length=64,
            )

        if self.ticket_origin is TicketOrigin.MANUAL:
            if (
                self.issued_by_enrollment_id is not None
                or self.issued_by_lease_id is not None
                or self.issued_by_runtime_id is not None
            ):
                raise ValidationError(
                    "manual ticket must not set enrollment, lease, or runtime provenance IDs."
                )
        elif self.ticket_origin is TicketOrigin.ENROLLMENT_LEASE:
            if (
                self.issued_by_enrollment_id is None
                or self.issued_by_lease_id is None
                or self.issued_by_runtime_id is not None
            ):
                raise ValidationError(
                    "enrollment_lease ticket requires issued_by_enrollment_id and issued_by_lease_id (and no runtime ID)."
                )
        else:  # MANAGED_RUNTIME
            if (
                self.issued_by_enrollment_id is not None
                or self.issued_by_lease_id is not None
            ):
                raise ValidationError(
                    "managed_runtime ticket must not set enrollment or lease IDs."
                )
            if (
                self.status is not TicketStatus.REVOKED
                and self.issued_by_runtime_id is None
            ):
                raise ValidationError(
                    "Active managed_runtime ticket requires a live issued_by_runtime_id."
                )

        require_non_negative_int(self.version, field_name="version")
        require_positive_int(self.created_at_ms, field_name="created_at_ms")
        require_positive_int(self.updated_at_ms, field_name="updated_at_ms")

    @property
    def principal(self) -> Principal:
        return Principal.agent_session(self.session_id)


class EnrollmentTokenStatus(str, Enum):
    ACTIVE = "active"
    REVOKED = "revoked"


@dataclass(frozen=True)
class AgentEnrollmentToken:
    """RegisteredAgent-scoped client enrollment credential (`mae1.`)."""

    enrollment_id: str
    agent_id: int
    label: str
    status: EnrollmentTokenStatus
    secret_sha256: str
    default_discoverable: bool
    lease_ttl_seconds: int
    ticket_ttl_seconds: int
    issued_by_actor: str
    expires_at_ms: int | None
    last_used_at_ms: int | None
    version: int
    created_at_ms: int
    updated_at_ms: int

    def __post_init__(self) -> None:
        require_identity(self.enrollment_id, field_name="enrollment_id", max_length=64)
        require_positive_int(self.agent_id, field_name="agent_id")
        if (
            not isinstance(self.label, str)
            or not self.label.strip()
            or len(self.label) > 129
            or "\n" in self.label
            or "\r" in self.label
            or "\x00" in self.label
        ):
            raise ValidationError(
                "enrollment.label must be a single-line non-empty string <= 129 chars."
            )
        if not isinstance(self.status, EnrollmentTokenStatus):
            raise ValidationError("enrollment.status must be an EnrollmentTokenStatus.")
        require_sha256(self.secret_sha256, field_name="enrollment.secret_sha256")
        if type(self.default_discoverable) is not bool:
            raise ValidationError("default_discoverable must be a bool.")
        if type(self.lease_ttl_seconds) is not int or not (
            30 <= self.lease_ttl_seconds <= 600
        ):
            raise ValidationError("lease_ttl_seconds must be between 30 and 600.")
        if type(self.ticket_ttl_seconds) is not int or not (
            60 <= self.ticket_ttl_seconds <= 43200
        ):
            raise ValidationError("ticket_ttl_seconds must be between 60 and 43200.")
        require_identity(
            self.issued_by_actor, field_name="issued_by_actor", max_length=129
        )
        if self.expires_at_ms is not None:
            require_positive_int(self.expires_at_ms, field_name="expires_at_ms")
        if self.last_used_at_ms is not None:
            require_positive_int(self.last_used_at_ms, field_name="last_used_at_ms")
        require_non_negative_int(self.version, field_name="version")
        require_positive_int(self.created_at_ms, field_name="created_at_ms")
        require_positive_int(self.updated_at_ms, field_name="updated_at_ms")
