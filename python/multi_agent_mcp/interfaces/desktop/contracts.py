"""Read-only control-plane projections, with no server or database imports."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from enum import Enum
from hashlib import sha256
from importlib.resources import files
from types import MappingProxyType
from typing import Any, Mapping

_DISPLAY = json.loads(files(__package__).joinpath("display.json").read_bytes())
if _DISPLAY["codec"] != 1:
    raise ValueError("Invalid driver display schema")
AgentDriverKind = Enum(
    "AgentDriverKind", {key.upper(): key for key in _DISPLAY["modes"]}, type=str
)
DEFAULT_MAX_LIVE_SESSIONS = _DISPLAY["default_live_sessions"]
MAX_LIVE_SESSIONS_LIMIT = _DISPLAY["maximum_live_sessions"]
DANGEROUS_PERMISSION_MODES = frozenset(_DISPLAY["dangerous"])
DRIVER_ALL_PERMISSION_MODES = MappingProxyType(
    {AgentDriverKind(k): frozenset(v["all"]) for k, v in _DISPLAY["modes"].items()}
)
DRIVER_SAFE_DEFAULT_PERMISSION_MODES = MappingProxyType(
    {AgentDriverKind(k): frozenset(v["safe"]) for k, v in _DISPLAY["modes"].items()}
)


class DirectoryIdentityError(ValueError):
    """A response or selection did not contain a canonical typed identifier."""


def parse_directory_id(value: object, kind: str) -> int:
    prefix = {"project": "prj", "chat": "cht", "session": "ses"}[kind]
    if (
        not isinstance(value, str)
        or not re.fullmatch(prefix + r"_[1-9][0-9]{0,18}", value)
        or int(value[4:]) > 2**63 - 1
    ):
        raise DirectoryIdentityError(f"Invalid {kind} ID.")
    return int(value[4:])


def compute_approval_payload_sha256(payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    return sha256(canonical.encode()).hexdigest()


@dataclass(frozen=True)
class ModelEntry:
    model_id: str
    display_name: str
    is_default: bool = False
    resolved_model: str | None = None
    effort_support: str = "unknown"
    supported_efforts: tuple[str, ...] = ()
    default_effort: str | None = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ModelEntry:
        entry = cls(**{**data, "supported_efforts": tuple(data["supported_efforts"])})
        if (
            not entry.model_id
            or entry.effort_support not in {"known_set", "unknown", "unsupported"}
            or bool(entry.supported_efforts) != (entry.effort_support == "known_set")
        ):
            raise ValueError("Invalid model catalog entry.")
        return entry


class ExecutionStatus(str, Enum):
    IDLE = "idle"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    WAITING_INPUT = "waiting_input"
    WAITING_INTERACTION = "waiting_interaction"
    UNKNOWN = "unknown"


class DeliveryStatus(str, Enum):
    PENDING = "pending"
    CLAIMED = "claimed"
    DELIVERED = "delivered"
    RETRY_WAIT = "retry_wait"
    CANCELLED = "cancelled"
    DEAD_LETTER = "dead_letter"


class DispatchHistory(str, Enum):
    NONE = "none"
    INTENT_RECORDED = "intent_recorded"
    UNKNOWN = "unknown"

    def failure_outcome_for(self, status: DeliveryStatus) -> str | None:
        if status is not DeliveryStatus.DEAD_LETTER:
            return None
        return {
            self.NONE: "not_delivered",
            self.INTENT_RECORDED: "outcome_unknown",
            self.UNKNOWN: "evidence_insufficient",
        }[self]


class DispatchPhase(str, Enum):
    NOT_STARTED = "not_started"
    DISPATCHING = "dispatching"
    CONFIRMED = "confirmed"


class InputEvidence(str, Enum):
    WRITTEN = "written"
    ACCEPTED = "accepted"
    AWAITING_CONFIRMATION = "awaiting_confirmation"
    CLAUDE_ASSISTANT = "claude_assistant"
    CODEX_USER_MESSAGE = "codex_user_message"
    ACP_TURN = "acp_turn"
    NATIVE_RESULT = "native_result"
