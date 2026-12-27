"""Public collaboration identity, shared by every chat and independent of the execution host."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Literal

from multi_agent_mcp.domain.canonical import (
    canonical_sha256,
    format_entity_id,
    normalize_workspace_path,
    parse_entity_id,
    require_identity,
    require_session_description,
    require_single_line_name,
)
from multi_agent_mcp.domain.errors import ValidationError
from multi_agent_mcp.domain.model.agent import (
    AgentSession,
    AgentWakeupMode,
    RegisteredAgent,
)
from multi_agent_mcp.domain.model.common import NamedEntityRef

PROFILE_FIELDS = frozenset({"name", "role_description", "model", "workspace_root"})


def validated_profile(fields: dict[str, str | None]) -> dict[str, str | None]:
    """Normalize explicit fields before enrollment and again at the authority boundary."""
    if not fields or fields.keys() - PROFILE_FIELDS:
        raise ValidationError("Supply name, role_description, workspace_root or model.")
    values = {}
    for key, value in fields.items():
        if key == "name":
            values[key] = require_single_line_name(
                value, field_name=key, max_length=128
            )
        elif key == "role_description":
            values[key] = require_session_description(
                value, field_name=key, max_length=512
            )
        elif value is None or (isinstance(value, str) and not value.strip()):
            values[key] = None
        elif key == "workspace_root":
            values[key] = normalize_workspace_path(
                value, field_name=key, require_posix=False
            )
        else:
            values[key] = require_identity(value, field_name=key, max_length=128)
    return values


def execution_environment(ref: NamedEntityRef) -> NamedEntityRef:
    """Convert a creation or import environment reference to the registry's private key."""
    return NamedEntityRef.of(
        ref.name,
        parse_entity_id(ref.id, entity_kind="environment"),
        entity_kind="agent",
    )


def collaboration_subject(ref: NamedEntityRef) -> NamedEntityRef:
    """Resolve a wire Agent ID into its private session namespace."""
    return NamedEntityRef.of(
        ref.name, parse_entity_id(ref.id, entity_kind="agent"), entity_kind="session"
    )


@dataclass(frozen=True)
class AgentIdentity:
    id: str
    name: str
    role_description: str
    delivery_mode: Literal["auto_receive", "active_fetch"]

    @classmethod
    def of(cls, session: AgentSession, environment: RegisteredAgent) -> AgentIdentity:
        if session.agent_id != environment.agent_id:
            raise ValueError("Collaboration identity and environment mismatch")
        return cls(
            format_entity_id(session.session_id, entity_kind="agent"),
            session.name,
            session.description,
            "active_fetch"
            if environment.wakeup_mode is AgentWakeupMode.PULL_ONLY
            else "auto_receive",
        )

    def to_dict(self) -> dict[str, str]:
        return asdict(self)

    @property
    def digest(self) -> str:
        return canonical_sha256(self.to_dict())
