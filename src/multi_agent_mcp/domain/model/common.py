"""Shared identity primitives: Principal (AgentSession-only), NamedEntityRef, ParticipationEpoch, and ID generation."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from enum import Enum
from typing import Protocol, runtime_checkable

from multi_agent_mcp.domain.canonical import (
    format_entity_id,
    parse_entity_id,
    require_identity,
    require_non_empty_text,
    require_positive_int,
)
from multi_agent_mcp.domain.errors import ValidationError

# Custom epoch 2026-01-01T00:00:00Z keeps internal 64-bit IDs compact (< 2^53 for 69+ years)
_ID_EPOCH_MS = 1_767_225_600_000


class PrincipalKind(str, Enum):
    AGENT_SESSION = "agent_session"


class DeliveryTiming(str, Enum):
    """Sender-chosen message delivery timing intent (`next` = earliest allowed opportunity; `later` = after current turn)."""

    NEXT = "next"
    LATER = "later"


@dataclass(frozen=True)
class Principal:
    """Collaborating participant identity (strictly AgentSession)."""

    kind: PrincipalKind
    id: str

    def __post_init__(self) -> None:
        if self.kind is not PrincipalKind.AGENT_SESSION:
            raise ValidationError("principal.kind must be PrincipalKind.AGENT_SESSION.")
        require_identity(self.id, field_name="principal.id")
        parse_entity_id(self.id, entity_kind="session")

    @property
    def key(self) -> str:
        return f"{self.kind.value}:{self.id}"

    @property
    def session_id_int(self) -> int:
        return parse_entity_id(self.id, entity_kind="session")

    @classmethod
    def agent_session(cls, session_id: int) -> Principal:
        return cls(
            PrincipalKind.AGENT_SESSION,
            format_entity_id(session_id, entity_kind="session"),
        )

    @classmethod
    def from_key(cls, raw: str) -> Principal:
        cleaned = require_identity(raw, field_name="principal_key")
        if ":" not in cleaned:
            raise ValidationError("principal_key must have '<kind>:<id>' format.")
        raw_kind, raw_id = cleaned.split(":", 1)
        try:
            kind = PrincipalKind(raw_kind)
        except ValueError as exc:
            raise ValidationError(f"Unsupported principal kind '{raw_kind}'.") from exc
        return cls(kind, raw_id)


@dataclass(frozen=True)
class NamedEntityRef:
    """Dual-field semantic entity reference: primary semantic `name` + typed-prefix authoritative `id`."""

    name: str
    id: str

    def __post_init__(self) -> None:
        require_non_empty_text(self.name, field_name="entity.name", max_length=255)
        require_identity(self.id, field_name="entity.id", max_length=64)

    def to_dict(self) -> dict[str, str]:
        return {"id": self.id, "name": self.name}

    @classmethod
    def of(
        cls,
        name: str,
        identifier: int,
        *,
        entity_kind: str,
    ) -> NamedEntityRef:
        return cls(
            name=name,
            id=format_entity_id(identifier, entity_kind=entity_kind),
        )


@dataclass(frozen=True)
class ParticipationEpoch:
    """Monotonic membership participation identity preventing stale credential reuse."""

    chat_id: int
    member_id: int
    joined_after_sequence: int

    def __post_init__(self) -> None:
        require_positive_int(self.chat_id, field_name="chat_id")
        require_positive_int(self.member_id, field_name="member_id")
        require_positive_int(
            self.joined_after_sequence,
            field_name="joined_after_sequence",
        )


@runtime_checkable
class IdGeneratorPort(Protocol):
    def next_id(self) -> int: ...


class MonotonicIdGenerator:
    """Thread-safe monotonic positive 64-bit integer ID generator relative to 2026-01-01T00:00:00Z."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last_ms = 0
        self._seq = 0

    def next_id(self) -> int:
        with self._lock:
            rel_ms = max(1, int(time.time() * 1000) - _ID_EPOCH_MS)
            if rel_ms <= self._last_ms:
                self._seq += 1
                if self._seq >= 4096:
                    self._last_ms += 1
                    self._seq = 0
            else:
                self._last_ms = rel_ms
                self._seq = 0
            return (self._last_ms << 12) | self._seq
