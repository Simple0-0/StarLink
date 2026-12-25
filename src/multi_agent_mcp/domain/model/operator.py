"""Persistent remote Control Plane OperatorCredential (`mao1.`) separated cleanly from collaboration identities."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from multi_agent_mcp.domain.canonical import (
    require_identity,
    require_positive_int,
    require_sha256,
    require_single_line_name,
)
from multi_agent_mcp.domain.errors import ValidationError

OPERATOR_TOKEN_PREFIX = "mao1"


class OperatorStatus(str, Enum):
    ACTIVE = "active"
    REVOKED = "revoked"


@dataclass(frozen=True)
class OperatorCredential:
    """Durable Control Plane maintenance credential (`mao1.`); NEVER valid on MCP or collaboration routes."""

    credential_id: str
    name: str
    secret_sha256: str
    status: OperatorStatus
    created_at_ms: int
    last_used_at_ms: int | None = None
    revoked_at_ms: int | None = None

    def __post_init__(self) -> None:
        require_identity(
            self.credential_id, field_name="operator.credential_id", max_length=64
        )
        require_single_line_name(self.name, field_name="operator.name", max_length=128)
        require_sha256(self.secret_sha256, field_name="operator.secret_sha256")
        if not isinstance(self.status, OperatorStatus):
            raise ValidationError("operator.status must be an OperatorStatus.")
        require_positive_int(self.created_at_ms, field_name="operator.created_at_ms")
        if self.last_used_at_ms is not None:
            require_positive_int(
                self.last_used_at_ms, field_name="operator.last_used_at_ms"
            )
        if self.status is OperatorStatus.ACTIVE:
            if self.revoked_at_ms is not None:
                raise ValidationError(
                    "Active OperatorCredential must have revoked_at_ms=None."
                )
        else:
            if self.revoked_at_ms is None:
                raise ValidationError(
                    "Revoked OperatorCredential requires revoked_at_ms."
                )
            require_positive_int(
                self.revoked_at_ms, field_name="operator.revoked_at_ms"
            )

    @property
    def actor_key(self) -> str:
        return f"operator:{self.credential_id}"
