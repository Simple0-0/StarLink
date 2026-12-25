"""Authoritative state transition guards for Chat, Invitation, SessionBinding, Ticket, and ApprovalRequest."""

from __future__ import annotations

from multi_agent_mcp.domain.errors import InvalidStateTransitionError
from multi_agent_mcp.domain.model.agent import SessionBindingStatus
from multi_agent_mcp.domain.model.approval import ApprovalStatus
from multi_agent_mcp.domain.model.chat import ChatStatus
from multi_agent_mcp.domain.model.invitation import InvitationStatus
from multi_agent_mcp.domain.model.ticket import TicketStatus

CHAT_TRANSITIONS: dict[ChatStatus, frozenset[ChatStatus]] = {
    ChatStatus.ACTIVE: frozenset({ChatStatus.CLOSED, ChatStatus.DELETING}),
    ChatStatus.CLOSED: frozenset({ChatStatus.DELETED}),
    ChatStatus.DELETING: frozenset({ChatStatus.DELETED}),
    ChatStatus.DELETED: frozenset(),
}

INVITATION_TRANSITIONS: dict[InvitationStatus, frozenset[InvitationStatus]] = {
    InvitationStatus.PENDING: frozenset(
        {
            InvitationStatus.ACCEPTED,
            InvitationStatus.REJECTED,
            InvitationStatus.CANCELLED,
        }
    ),
    InvitationStatus.ACCEPTED: frozenset(),
    InvitationStatus.REJECTED: frozenset(),
    InvitationStatus.CANCELLED: frozenset(),
}

SESSION_BINDING_TRANSITIONS: dict[
    SessionBindingStatus, frozenset[SessionBindingStatus]
] = {
    SessionBindingStatus.UNBOUND: frozenset(
        {SessionBindingStatus.BOUND, SessionBindingStatus.CLOSED}
    ),
    SessionBindingStatus.BOUND: frozenset({SessionBindingStatus.CLOSED}),
    SessionBindingStatus.CLOSED: frozenset(),
}

TICKET_TRANSITIONS: dict[TicketStatus, frozenset[TicketStatus]] = {
    TicketStatus.ACTIVE: frozenset({TicketStatus.REVOKED}),
    TicketStatus.REVOKED: frozenset(),
}

APPROVAL_TRANSITIONS: dict[ApprovalStatus, frozenset[ApprovalStatus]] = {
    ApprovalStatus.PENDING: frozenset(
        {
            ApprovalStatus.APPROVED,
            ApprovalStatus.REJECTED,
            ApprovalStatus.CANCELLED,
            ApprovalStatus.EXPIRED,
        }
    ),
    ApprovalStatus.APPROVED: frozenset(),
    ApprovalStatus.REJECTED: frozenset(),
    ApprovalStatus.CANCELLED: frozenset(),
    ApprovalStatus.EXPIRED: frozenset(),
}


def require_chat_transition(current: ChatStatus, target: ChatStatus) -> None:
    if target not in CHAT_TRANSITIONS[current]:
        raise InvalidStateTransitionError(
            f"Illegal chat status transition: {current.value} -> {target.value}."
        )


def require_invitation_transition(
    current: InvitationStatus, target: InvitationStatus
) -> None:
    if target not in INVITATION_TRANSITIONS[current]:
        raise InvalidStateTransitionError(
            f"Illegal invitation status transition: {current.value} -> {target.value}."
        )


def require_session_binding_transition(
    current: SessionBindingStatus, target: SessionBindingStatus
) -> None:
    if target not in SESSION_BINDING_TRANSITIONS[current]:
        raise InvalidStateTransitionError(
            f"Illegal session binding transition: {current.value} -> {target.value}."
        )


def require_ticket_transition(current: TicketStatus, target: TicketStatus) -> None:
    if target not in TICKET_TRANSITIONS[current]:
        raise InvalidStateTransitionError(
            f"Illegal ticket status transition: {current.value} -> {target.value}."
        )


def require_approval_transition(
    current: ApprovalStatus, target: ApprovalStatus
) -> None:
    if target not in APPROVAL_TRANSITIONS[current]:
        raise InvalidStateTransitionError(
            f"Illegal approval status transition: {current.value} -> {target.value}."
        )
