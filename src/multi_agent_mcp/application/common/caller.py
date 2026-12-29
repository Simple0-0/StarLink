"""Strict 4-actor authentication: LocalConsole (`mac1.`), Operator (`mao1.`), Enrollment (`mae1.`), and Session AccessTicket (`mam1.`)."""

from __future__ import annotations

import hmac
import secrets
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from multi_agent_mcp.domain.canonical import now_ms, sha256_text
from multi_agent_mcp.domain.errors import (
    AuthenticationError,
    DomainErrorCode,
    PermissionDeniedError,
    ToolNotAuthorizedError,
)
from multi_agent_mcp.domain.model.agent import (
    AgentSessionStatus,
    AgentStatus,
    AgentWakeupMode,
    RegisteredAgent,
)
from multi_agent_mcp.domain.model.collaboration import EnvironmentAccess, SessionAccess
from multi_agent_mcp.domain.model.common import Principal
from multi_agent_mcp.domain.model.operator import (
    OPERATOR_TOKEN_PREFIX,
    OperatorCredential,
    OperatorStatus,
)
from multi_agent_mcp.domain.model.ticket import (
    COLLAB_CAPABILITIES,
    AccessTicket,
    AgentEnrollmentToken,
    EnrollmentTokenStatus,
    TicketOrigin,
    TicketStatus,
)
from multi_agent_mcp.domain.ports.repositories import TransactionManager, UnitOfWork

TOKEN_PREFIX = "mam1"
ENROLLMENT_TOKEN_PREFIX = "mae1"
CONSOLE_TOKEN_PREFIX = "mac1"
RESUME_SECRET_PREFIX = "mar1"
ENROLL_CLAIM_SECRET_PREFIX = "macl1"


def mint_bearer_token(ticket_id: str) -> tuple[str, str]:
    """Generate a high-entropy AccessTicket Bearer token `(mam1.<ticket_id>.<secret>, secret_sha256)`."""
    secret = secrets.token_urlsafe(32)
    return f"{TOKEN_PREFIX}.{ticket_id}.{secret}", sha256_text(secret)


def mint_operator_token(credential_id: str) -> tuple[str, str]:
    """Generate a high-entropy OperatorCredential Bearer token `(mao1.<credential_id>.<secret>, secret_sha256)`."""
    secret = secrets.token_urlsafe(32)
    return f"{OPERATOR_TOKEN_PREFIX}.{credential_id}.{secret}", sha256_text(secret)


def mint_enrollment_token(enrollment_id: str) -> tuple[str, str]:
    """Generate a high-entropy AgentEnrollmentToken `(mae1.<enrollment_id>.<secret>, secret_sha256)`."""
    secret = secrets.token_urlsafe(32)
    return f"{ENROLLMENT_TOKEN_PREFIX}.{enrollment_id}.{secret}", sha256_text(secret)


def mint_resume_secret() -> tuple[str, str]:
    """Generate a high-entropy session resume secret `(mar1.<secret>, secret_sha256)`."""
    secret = secrets.token_urlsafe(32)
    return f"{RESUME_SECRET_PREFIX}.{secret}", sha256_text(secret)


def mint_enroll_claim_secret() -> tuple[str, str]:
    """Generate a high-entropy one-time pre-flight enroll claim secret `(macl1.<secret>, secret_sha256)`."""
    secret = secrets.token_urlsafe(32)
    return f"{ENROLL_CLAIM_SECRET_PREFIX}.{secret}", sha256_text(secret)


def extract_enroll_claim_secret_body(raw_secret: str) -> str:
    if not isinstance(raw_secret, str):
        raise AuthenticationError(
            "Invalid enroll claim secret.",
            code=DomainErrorCode.ENROLLMENT_TOKEN_INVALID,
        )
    cleaned = raw_secret.strip()
    prefix = f"{ENROLL_CLAIM_SECRET_PREFIX}."
    if not cleaned.startswith(prefix) or len(cleaned) <= len(prefix) + 15:
        raise AuthenticationError(
            "Malformed enroll claim secret (expected macl1.<high-entropy-secret>).",
            code=DomainErrorCode.ENROLLMENT_TOKEN_INVALID,
        )
    return cleaned[len(prefix) :]


def mint_local_console_secret() -> str:
    """Generate a process-local ephemeral memory-only secret (`mac1.<secret>`) for embedded Desktop Console."""
    return f"{CONSOLE_TOKEN_PREFIX}.{secrets.token_urlsafe(32)}"


def extract_bearer_raw(auth_header: str | None) -> str:
    if not auth_header or not isinstance(auth_header, str):
        raise AuthenticationError(
            "Missing Authorization Bearer token.",
            code=DomainErrorCode.AUTHENTICATION_REQUIRED,
        )
    parts = auth_header.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise AuthenticationError(
            "Authorization header must use Bearer scheme.",
            code=DomainErrorCode.TICKET_INVALID,
        )
    token = parts[1].strip()
    if not token:
        raise AuthenticationError(
            "Empty Bearer token.",
            code=DomainErrorCode.TICKET_INVALID,
        )
    return token


def parse_bearer_token(auth_header: str | None) -> tuple[str, str]:
    """Parse a collaboration AccessTicket (`mam1.`), explicitly rejecting `mae1.`, `mac1.`, and `mao1.`."""
    token = extract_bearer_raw(auth_header)
    if token.startswith(f"{ENROLLMENT_TOKEN_PREFIX}."):
        raise AuthenticationError(
            "Agent enrollment token (mae1.*) cannot call MCP or collaboration endpoints directly; "
            "use stdio-bridge or open a streaming lease via POST /api/v1/agent-auth/lease-stream.",
            code=DomainErrorCode.ENROLLMENT_TOKEN_NOT_FOR_MCP,
        )
    if token.startswith(f"{CONSOLE_TOKEN_PREFIX}."):
        raise AuthenticationError(
            "Local console token (mac1.*) cannot be used on MCP or collaboration endpoints.",
            code=DomainErrorCode.CONSOLE_TOKEN_NOT_FOR_COLLABORATION,
        )
    if token.startswith(f"{OPERATOR_TOKEN_PREFIX}."):
        raise PermissionDeniedError(
            "Operator maintenance credential (mao1.*) cannot be used on MCP or collaboration endpoints.",
            code=DomainErrorCode.OPERATOR_TOKEN_NOT_FOR_COLLABORATION,
        )
    segments = token.split(".", 2)
    if (
        len(segments) != 3
        or segments[0] != TOKEN_PREFIX
        or not segments[1]
        or not segments[2]
    ):
        raise AuthenticationError(
            "Malformed access ticket token.",
            code=DomainErrorCode.TICKET_INVALID,
        )
    return segments[1], segments[2]


def parse_operator_token(raw_token: str) -> tuple[str, str]:
    segments = raw_token.split(".", 2)
    if (
        len(segments) != 3
        or segments[0] != OPERATOR_TOKEN_PREFIX
        or not segments[1]
        or not segments[2]
    ):
        raise AuthenticationError(
            "Malformed operator credential token (expected mao1.<credential_id>.<secret>).",
            code=DomainErrorCode.OPERATOR_CREDENTIAL_INVALID,
        )
    return segments[1], segments[2]


def parse_enrollment_token(auth_header: str | None) -> tuple[str, str]:
    token = extract_bearer_raw(auth_header)
    segments = token.split(".", 2)
    if (
        len(segments) != 3
        or segments[0] != ENROLLMENT_TOKEN_PREFIX
        or not segments[1]
        or not segments[2]
    ):
        raise AuthenticationError(
            "Malformed agent enrollment token (expected mae1.<enrollment_id>.<secret>).",
            code=DomainErrorCode.ENROLLMENT_TOKEN_INVALID,
        )
    return segments[1], segments[2]


def extract_resume_secret_body(raw_secret: str) -> str:
    if not isinstance(raw_secret, str):
        raise AuthenticationError(
            "Invalid resume secret.",
            code=DomainErrorCode.ENROLLMENT_TOKEN_INVALID,
        )
    cleaned = raw_secret.strip()
    prefix = f"{RESUME_SECRET_PREFIX}."
    if not cleaned.startswith(prefix) or len(cleaned) <= len(prefix):
        raise AuthenticationError(
            "Malformed session resume secret (expected mar1.<secret>).",
            code=DomainErrorCode.ENROLLMENT_TOKEN_INVALID,
        )
    return cleaned[len(prefix) :]


@runtime_checkable
class ControlActor(Protocol):
    """Authenticated Control Plane maintenance actor (`LocalConsoleContext` mac1. or `OperatorContext` mao1.)."""

    @property
    def actor_key(self) -> str: ...
    @property
    def auth_mode(self) -> str: ...
    @property
    def is_local_console(self) -> bool: ...
    @property
    def credential_id(self) -> str | None: ...


@dataclass(frozen=True)
class LocalConsoleContext:
    """In-process ephemeral Desktop Console actor (`mac1.`)."""

    actor_label: str = "console:local"

    @property
    def actor_key(self) -> str:
        return self.actor_label

    @property
    def auth_mode(self) -> str:
        return "local_console"

    @property
    def is_local_console(self) -> bool:
        return True

    @property
    def credential_id(self) -> str | None:
        return None


@dataclass(frozen=True)
class OperatorContext:
    """Persistent remote Control Plane maintenance actor (`mao1.`)."""

    credential: OperatorCredential

    @property
    def actor_key(self) -> str:
        return self.credential.actor_key

    @property
    def auth_mode(self) -> str:
        return "operator"

    @property
    def is_local_console(self) -> bool:
        return False

    @property
    def credential_id(self) -> str | None:
        return self.credential.credential_id


@dataclass(frozen=True)
class EnrollmentCallerContext:
    """RegisteredAgent enrollment actor (`mae1.`) strictly scoped to `/api/v1/agent-auth/*`."""

    enrollment: AgentEnrollmentToken
    agent: RegisteredAgent

    @property
    def actor_key(self) -> str:
        return f"enrollment:{self.enrollment.enrollment_id}"


@dataclass(frozen=True)
class CallerContext:
    """Authenticated collaborating AgentSession actor (`mam1.`) with uniform collaboration catalog."""

    ticket: AccessTicket
    principal: Principal
    session: SessionAccess
    agent: EnvironmentAccess

    @property
    def actor_key(self) -> str:
        return self.principal.key

    @property
    def auth_mode(self) -> str:
        return "agent_session"

    @property
    def session_id(self) -> int:
        return self.session.session_id

    @property
    def effective_tools(self) -> frozenset[str]:
        return COLLAB_CAPABILITIES

    def require_tool(self, tool_name: str) -> None:
        if tool_name not in COLLAB_CAPABILITIES:
            raise ToolNotAuthorizedError(
                f"Tool '{tool_name}' is not a valid collaboration capability."
            )


def _validate_live_ticket_and_lease(
    uow: UnitOfWork,
    *,
    ticket: AccessTicket,
    current_ms: int,
) -> tuple[SessionAccess, EnvironmentAccess]:
    if ticket.status is TicketStatus.REVOKED:
        raise AuthenticationError(
            "Access ticket has been revoked.",
            code=DomainErrorCode.TICKET_REVOKED,
        )
    if ticket.secret_sha256 is None:
        raise AuthenticationError(
            "Invalid access ticket.",
            code=DomainErrorCode.TICKET_INVALID,
        )
    if ticket.expires_at_ms is not None and ticket.expires_at_ms <= current_ms:
        raise AuthenticationError(
            "Access ticket has expired.",
            code=DomainErrorCode.TICKET_EXPIRED,
        )

    subject = uow.sessions.access_subject(ticket.session_id)
    if subject is None or subject[0].status is not AgentSessionStatus.ACTIVE:
        raise PermissionDeniedError("Bound AgentSession is closed or unavailable.")
    session, agent = subject
    if agent is None or agent.status is not AgentStatus.ACTIVE:
        raise PermissionDeniedError(
            "Parent RegisteredAgent is disabled or unavailable."
        )

    if ticket.ticket_origin is TicketOrigin.ENROLLMENT_LEASE:
        assert ticket.issued_by_enrollment_id is not None
        assert ticket.issued_by_lease_id is not None
        enr = uow.enrollment_tokens.get_by_id(ticket.issued_by_enrollment_id)
        if enr is None or enr.status is not EnrollmentTokenStatus.ACTIVE:
            raise AuthenticationError(
                "Parent AgentEnrollmentToken has been revoked or deleted.",
                code=DomainErrorCode.TICKET_REVOKED,
            )
        if enr.expires_at_ms is not None and enr.expires_at_ms <= current_ms:
            raise AuthenticationError(
                "Parent AgentEnrollmentToken has expired.",
                code=DomainErrorCode.TICKET_EXPIRED,
            )
        parent = (
            agent
            if agent.agent_id == enr.agent_id
            else uow.agents.get_by_id(enr.agent_id)
        )
        if (
            parent is None
            or parent.status is not AgentStatus.ACTIVE
            or session.enrollment_id != enr.enrollment_id
        ):
            raise PermissionDeniedError("Enrollment authorization is inactive.")
        if (
            session.active_lease_id != ticket.issued_by_lease_id
            or session.active_lease_expires_at_ms is None
            or session.active_lease_expires_at_ms <= current_ms
        ):
            raise AuthenticationError(
                "Session lease bound to this access ticket has expired or been replaced.",
                code=DomainErrorCode.TICKET_EXPIRED,
            )
    elif ticket.ticket_origin is TicketOrigin.MANAGED_RUNTIME:
        if ticket.issued_by_runtime_id is None:
            raise AuthenticationError(
                "Managed runtime ticket is missing runtime provenance.",
                code=DomainErrorCode.TICKET_REVOKED,
            )
        lease = uow.runtime_leases.get_by_session(session.session_id)
        if (
            lease is None
            or lease.runtime_instance_id != ticket.issued_by_runtime_id
            or lease.lease_expires_at_ms <= current_ms
        ):
            raise AuthenticationError(
                "Managed runtime lease bound to this access ticket has expired or been replaced.",
                code=DomainErrorCode.TICKET_EXPIRED,
            )

    return session, agent


def revalidate_live_ticket_and_lease(
    uow: UnitOfWork,
    *,
    ticket_id: str,
    required_tool: str | None = None,
    current_ms: int,
) -> tuple[AccessTicket, SessionAccess, EnvironmentAccess]:
    """Re-verify live ticket, session, agent, enrollment/runtime lease inside BEGIN IMMEDIATE."""
    ticket = uow.tickets.get_by_id(ticket_id)
    if ticket is None:
        raise AuthenticationError(
            "Invalid access ticket.",
            code=DomainErrorCode.TICKET_INVALID,
        )
    session, agent = _validate_live_ticket_and_lease(
        uow, ticket=ticket, current_ms=current_ms
    )
    if required_tool is not None and required_tool not in COLLAB_CAPABILITIES:
        raise ToolNotAuthorizedError(
            f"Tool '{required_tool}' is not a valid collaboration capability."
        )
    return ticket, session, agent


def revalidate_live_operator(
    uow: UnitOfWork,
    *,
    credential_id: str,
) -> OperatorCredential:
    """Re-verify live OperatorCredential inside BEGIN IMMEDIATE."""
    cred = uow.operators.get_by_id(credential_id)
    if cred is None:
        raise AuthenticationError(
            "Operator credential not found.",
            code=DomainErrorCode.OPERATOR_CREDENTIAL_INVALID,
        )
    if cred.status is not OperatorStatus.ACTIVE:
        raise AuthenticationError(
            "Operator credential has been revoked.",
            code=DomainErrorCode.OPERATOR_CREDENTIAL_REVOKED,
        )
    return cred


class TicketAuthenticator:
    """Authenticates collaboration `mam1.` tickets and strictly isolated Control Plane `mac1.`/`mao1.` actors."""

    def __init__(
        self,
        tx: TransactionManager,
        *,
        local_console_secret: str | None = None,
    ) -> None:
        self._tx = tx
        self._local_console_secret = (
            local_console_secret.strip()
            if local_console_secret and local_console_secret.strip()
            else None
        )

    @property
    def has_local_console_secret(self) -> bool:
        return self._local_console_secret is not None

    def verify_local_console_token(self, raw_token: str) -> bool:
        if self._local_console_secret is None:
            return False
        return hmac.compare_digest(raw_token.strip(), self._local_console_secret)

    def authenticate_control_plane(self, auth_header: str | None) -> ControlActor:
        """Accepts ONLY local console `mac1.` or active operator `mao1.`; strictly rejects `mam1.`/`mae1.` with 403."""
        raw_token = extract_bearer_raw(auth_header)
        if raw_token.startswith(f"{CONSOLE_TOKEN_PREFIX}."):
            if self.verify_local_console_token(raw_token):
                return LocalConsoleContext()
            raise AuthenticationError(
                "Invalid local console secret.",
                code=DomainErrorCode.OPERATOR_CREDENTIAL_INVALID,
            )
        if raw_token.startswith(f"{TOKEN_PREFIX}.") or raw_token.startswith(
            f"{ENROLLMENT_TOKEN_PREFIX}."
        ):
            raise PermissionDeniedError(
                "Collaboration or enrollment credentials cannot access Control Plane endpoints; "
                "use the local console or an operator credential (mao1.*)."
            )
        if raw_token.startswith(f"{OPERATOR_TOKEN_PREFIX}."):
            cred_id, secret = parse_operator_token(raw_token)
            with self._tx.read() as uow:
                cred = uow.operators.get_by_id(cred_id)
                if cred is None:
                    raise AuthenticationError(
                        "Invalid operator credential.",
                        code=DomainErrorCode.OPERATOR_CREDENTIAL_INVALID,
                    )
                if cred.status is not OperatorStatus.ACTIVE:
                    raise AuthenticationError(
                        "Operator credential has been revoked.",
                        code=DomainErrorCode.OPERATOR_CREDENTIAL_REVOKED,
                    )
                if not hmac.compare_digest(sha256_text(secret), cred.secret_sha256):
                    raise AuthenticationError(
                        "Invalid operator credential secret.",
                        code=DomainErrorCode.OPERATOR_CREDENTIAL_INVALID,
                    )
            return OperatorContext(credential=cred)
        raise AuthenticationError(
            "Malformed Control Plane credential (expected mac1.* or mao1.*).",
            code=DomainErrorCode.OPERATOR_CREDENTIAL_INVALID,
        )

    def authenticate_operator_by_id(self, credential_id: str) -> OperatorContext:
        """Re-authenticate an active Control Plane SSE subscription against live SQLite operator status."""
        with self._tx.read() as uow:
            cred = revalidate_live_operator(uow, credential_id=credential_id)
            return OperatorContext(credential=cred)

    def authenticate_any_me(
        self, auth_header: str | None
    ) -> ControlActor | CallerContext:
        """Authenticate `GET /api/v1/auth/me` distinguishing local_console, operator, and agent_session."""
        raw_token = extract_bearer_raw(auth_header)
        if raw_token.startswith(f"{CONSOLE_TOKEN_PREFIX}.") or raw_token.startswith(
            f"{OPERATOR_TOKEN_PREFIX}."
        ):
            return self.authenticate_control_plane(auth_header)
        return self.authenticate(auth_header)

    async def authenticate_async(self, auth_header: str | None) -> CallerContext:
        return await self._tx.run(lambda: self.authenticate(auth_header))

    def authenticate(self, auth_header: str | None) -> CallerContext:
        ticket_id, secret = parse_bearer_token(auth_header)
        current_ms = now_ms()
        with self._tx.read() as uow:
            ticket = uow.tickets.get_by_id(ticket_id)
            if ticket is None:
                raise AuthenticationError(
                    "Invalid access ticket.",
                    code=DomainErrorCode.TICKET_INVALID,
                )
            session, agent = _validate_live_ticket_and_lease(
                uow, ticket=ticket, current_ms=current_ms
            )
            assert ticket.secret_sha256 is not None
            if not hmac.compare_digest(sha256_text(secret), ticket.secret_sha256):
                raise AuthenticationError(
                    "Invalid access ticket secret.",
                    code=DomainErrorCode.TICKET_INVALID,
                )
            return CallerContext(
                ticket=ticket,
                principal=ticket.principal,
                session=session,
                agent=agent,
            )

    def authenticate_by_ticket_id(self, ticket_id: str) -> CallerContext:
        """Re-authenticate an active collaboration SSE subscription against live SQLite ticket & lease state."""
        current_ms = now_ms()
        with self._tx.read() as uow:
            ticket = uow.tickets.get_by_id(ticket_id)
            if ticket is None:
                raise AuthenticationError(
                    "Invalid access ticket.",
                    code=DomainErrorCode.TICKET_INVALID,
                )
            session, agent = _validate_live_ticket_and_lease(
                uow, ticket=ticket, current_ms=current_ms
            )
            return CallerContext(
                ticket=ticket,
                principal=ticket.principal,
                session=session,
                agent=agent,
            )


class EnrollmentAuthenticator:
    """Validates `mae1.*` AgentEnrollmentTokens strictly for `/api/v1/agent-auth/*`."""

    def __init__(self, tx: TransactionManager) -> None:
        self._tx = tx

    def authenticate(self, auth_header: str | None) -> EnrollmentCallerContext:
        enrollment_id, secret = parse_enrollment_token(auth_header)
        current_ms = now_ms()
        with self._tx.read() as uow:
            token = uow.enrollment_tokens.get_by_id(enrollment_id)
            if token is None:
                raise AuthenticationError(
                    "Invalid agent enrollment token.",
                    code=DomainErrorCode.ENROLLMENT_TOKEN_INVALID,
                )
            if token.status is not EnrollmentTokenStatus.ACTIVE:
                raise AuthenticationError(
                    "Agent enrollment token has been revoked.",
                    code=DomainErrorCode.TICKET_REVOKED,
                )
            if token.expires_at_ms is not None and token.expires_at_ms <= current_ms:
                raise AuthenticationError(
                    "Agent enrollment token has expired.",
                    code=DomainErrorCode.TICKET_EXPIRED,
                )
            if not hmac.compare_digest(sha256_text(secret), token.secret_sha256):
                raise AuthenticationError(
                    "Invalid agent enrollment token secret.",
                    code=DomainErrorCode.ENROLLMENT_TOKEN_INVALID,
                )
            agent = uow.agents.get_by_id(token.agent_id)
            if agent is None or agent.status is not AgentStatus.ACTIVE:
                raise PermissionDeniedError(
                    "Parent RegisteredAgent is disabled or unavailable."
                )
            if agent.wakeup_mode not in {
                AgentWakeupMode.PULL_ONLY,
                AgentWakeupMode.HTTP_PUSH,
            }:
                raise PermissionDeniedError(
                    "Agent enrollment tokens are only permitted for pull_only or http_push agents."
                )
            return EnrollmentCallerContext(enrollment=token, agent=agent)
