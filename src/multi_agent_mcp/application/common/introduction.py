"""One private identity introduction per new identity, attached to real input only."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from multi_agent_mcp.application.common.caller import (
    CallerContext,
    revalidate_live_ticket_and_lease,
)
from multi_agent_mcp.domain.canonical import canonical_json_str, now_ms
from multi_agent_mcp.domain.model.agent import (
    AgentSession,
    AgentWakeupMode,
    RegisteredAgent,
)
from multi_agent_mcp.domain.model.collaboration import AgentIdentity
from multi_agent_mcp.domain.ports.repositories import UnitOfWork


@dataclass(frozen=True)
class AgentIntroduction:
    identity: AgentIdentity
    first: bool

    @classmethod
    def pending(
        cls, session: AgentSession, environment: RegisteredAgent
    ) -> AgentIntroduction | None:
        identity = AgentIdentity.of(session, environment)
        previous = session.presented_identity_sha256
        if identity.digest == previous:
            return None
        return cls(identity, previous is None)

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


def pull_introduction(
    uow: UnitOfWork, caller: CallerContext, tool: str
) -> dict[str, Any]:
    """Attach only to a private read of actual incoming content, inside its transaction."""
    if caller.agent.wakeup_mode is not AgentWakeupMode.PULL_ONLY:
        return {}
    _, session, environment = revalidate_live_ticket_and_lease(
        uow, ticket_id=caller.ticket.ticket_id, required_tool=tool, current_ms=now_ms()
    )
    return present_to_reader(uow, session, environment)


def present_to_reader(
    uow: UnitOfWork, session: AgentSession, environment: RegisteredAgent
) -> dict[str, Any]:
    """The caller owns the write transaction and has validated the live reader."""
    if environment.wakeup_mode is not AgentWakeupMode.PULL_ONLY:
        return {}
    intro = AgentIntroduction.pending(session, environment)
    if not intro:
        return {}
    uow.sessions.record_identity(session, intro.identity.digest)
    return {"agent_context": intro.content(session)}
