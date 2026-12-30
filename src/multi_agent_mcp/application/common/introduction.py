"""One private identity introduction per new identity, attached to real input only."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from multi_agent_mcp.domain.canonical import canonical_json_str
from multi_agent_mcp.domain.errors import ConflictError
from multi_agent_mcp.domain.model.agent import (
    AgentSession,
    AgentWakeupMode,
    RegisteredAgent,
)
from multi_agent_mcp.domain.model.collaboration import (
    AgentIdentity,
    EnvironmentAccess,
    SessionAccess,
)
from multi_agent_mcp.domain.ports.repositories import UnitOfWork


@dataclass(frozen=True)
class AgentIntroduction:
    identity: AgentIdentity
    first: bool

    @classmethod
    def pending(
        cls,
        session: AgentSession | SessionAccess,
        environment: RegisteredAgent | EnvironmentAccess,
    ) -> AgentIntroduction | None:
        identity = AgentIdentity.of(session, environment)
        previous = session.presented_identity_sha256
        if identity.digest == previous:
            return None
        return cls(identity, previous is None)

    @classmethod
    def for_reader(
        cls, session: SessionAccess, environment: EnvironmentAccess
    ) -> AgentIntroduction | None:
        if environment.wakeup_mode is not AgentWakeupMode.PULL_ONLY:
            return None
        return cls.pending(session, environment)

    def reader_payload(self, uow: UnitOfWork, session: SessionAccess) -> dict[str, Any]:
        """Prepare private content in the reader's snapshot without consuming it."""
        live = uow.sessions.get_by_id(session.session_id)
        if live is None or live.version != session.version:
            raise ConflictError("Profile changed during introduction.")
        return {"agent_context": self.content(live)}

    @classmethod
    def for_delivery(
        cls, session: AgentSession, environment: RegisteredAgent, frozen: str | None
    ) -> AgentIntroduction | None:
        if frozen is None:
            return cls.pending(session, environment)
        # A retry belongs to the original delivery ID even after a profile edit.
        record = json.loads(frozen)
        if record is None:
            return None
        result = cls(AgentIdentity(**record["identity"]), record["first"])
        if (
            result.identity.id != AgentIdentity.of(session, environment).id
            or type(result.first) is not bool
        ):
            raise ValueError("Invalid frozen introduction")
        return result

    def snapshot(self) -> str:
        # The private immutable prompt stays on the AgentSession.
        return canonical_json_str(
            {"identity": self.identity.to_dict(), "first": self.first}
        )

    def content(self, session: AgentSession) -> dict[str, Any]:
        payload: dict[str, Any] = {"identity": self.identity.to_dict()}
        if self.first and session.initial_prompt:
            payload["initial_prompt"] = session.initial_prompt
        return payload


def present_to_reader(
    uow: UnitOfWork, session: SessionAccess, environment: EnvironmentAccess
) -> dict[str, Any]:
    """The caller owns the write transaction and has validated the live reader."""
    intro = AgentIntroduction.for_reader(session, environment)
    if not intro:
        return {}
    payload = intro.reader_payload(uow, session)
    uow.sessions.record_identity(session, intro.identity.digest)
    return payload
