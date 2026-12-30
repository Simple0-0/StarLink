"""One identity lookup for explicit native imports, first binding and self-enrollment."""

from __future__ import annotations

from multi_agent_mcp.domain.canonical import (
    compute_enrollment_identity_key_sha256,
    now_ms,
)
from multi_agent_mcp.domain.errors import ConflictError
from multi_agent_mcp.domain.model.agent import (
    AgentDriverKind,
    AgentSession,
    AgentSessionStatus,
    canonical_native_id,
)
from multi_agent_mcp.domain.model.common import NamedEntityRef
from multi_agent_mcp.domain.ports.repositories import UnitOfWork

_NATIVE_DRIVERS = frozenset(
    k.value
    for k in (
        AgentDriverKind.CODEX,
        AgentDriverKind.CLAUDE_CODE,
        AgentDriverKind.ANTIGRAVITY_CLI,
        AgentDriverKind.OPENCODE,
        AgentDriverKind.GROK_BUILD,
    )
)


def enrollment_namespace(uow: UnitOfWork, host: str) -> str | None:
    if host in _NATIVE_DRIVERS:
        return "local:" + host
    if host.startswith("remote_"):
        after = 0
        while agents := uow.agents.list_agents(
            include_disabled=True, after_id=after, limit=100
        ):
            for agent in agents:
                ns = agent.native_conversation_namespace()
                if ns.startswith("ssh:") and host_for_namespace(ns) == host:
                    return ns
            after = agents[-1].agent_id
    return None


def host_for_namespace(namespace: str) -> str:
    if namespace.startswith("ssh:"):
        from multi_agent_mcp.domain.canonical import sha256_text

        return "remote_" + sha256_text(namespace)[:24]
    return namespace.removeprefix("local:")


class NativeConversationIndex:
    """Transaction-local projection. An enrollment digest identifies a candidate, never authorizes access."""

    def __init__(
        self, uow: UnitOfWork, namespace: str, *, external_id: str | None = None
    ):
        self.namespace = namespace
        self.bound: dict[str, list[AgentSession]] = {}
        self.enrolled: dict[str, dict[str, AgentSession]] = {}
        environments = {}
        for row in uow.sessions.native_candidates(external_id, now_ms=now_ms()):
            if row.external_session_id is None:
                if row.enrollment_id and row.enrollment_conversation_key_sha256:
                    self.enrolled.setdefault(row.enrollment_id, {})[
                        row.enrollment_conversation_key_sha256
                    ] = row
                continue
            if row.agent_id not in environments:
                agent = uow.agents.get_by_id(row.agent_id)
                if agent is None:
                    raise ConflictError(
                        "Native binding lost its execution environment."
                    )
                environments[row.agent_id] = agent.native_conversation_namespace()
            if environments[row.agent_id] == namespace:
                key = canonical_native_id(namespace, row.external_session_id)
                self.bound.setdefault(key, []).append(row)

    def matches(self, external_id: str) -> list[AgentSession]:
        key = canonical_native_id(self.namespace, external_id)
        hits = list(self.bound.get(key, ()))
        host = host_for_namespace(self.namespace)
        for enrollment_id, rows in self.enrolled.items():
            digest = compute_enrollment_identity_key_sha256(
                enrollment_id=enrollment_id,
                session_mode="conversation",
                host_namespace=host,
                client_identity_key=key,
            )
            if digest in rows:
                hits.append(rows[digest])
        return hits

    def binding(self, external_id: str) -> tuple[str, AgentSession | None]:
        matches = self.matches(external_id)
        if len(matches) > 1:
            return "conflict", None
        if not matches:
            return "new", None
        owner = matches[0]
        if owner.status is AgentSessionStatus.CLOSED:
            return "closing", owner
        return (
            "managed" if owner.external_session_id is not None else "enrolled"
        ), owner

    def review(self, external_id: str) -> dict:
        state, owner = self.binding(external_id)
        return {
            "binding": state,
            "session": NamedEntityRef.of(
                owner.name, owner.session_id, entity_kind="session"
            ).to_dict()
            if owner
            else None,
        }

    def owner(self, external_id: str) -> AgentSession | None:
        state, owner = self.binding(external_id)
        if state == "conflict":
            raise ConflictError(
                "Multiple AgentSessions claim this conversation. Resolve the conflict before import."
            )
        if state == "closing":
            raise ConflictError(
                "The previous runtime is still closing. Retry after it exits."
            )
        return owner
