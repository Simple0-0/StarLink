"""Immutable domain value objects and strict validation for native runtime interactions (Ask & Approve)."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Literal, TypeAlias

from multi_agent_mcp.domain.canonical import (
    require_identity,
    require_non_empty_text,
    require_positive_int,
)
from multi_agent_mcp.domain.diagnostics import redact_secrets
from multi_agent_mcp.domain.errors import ValidationError

MAX_INTERACTION_SUMMARY_CHARS = 4096
MAX_INTERACTION_DETAIL_CHARS = 16384
MAX_INTERACTION_OPTIONS = 64
MAX_INTERACTION_QUESTIONS = 32
MAX_ANSWER_TEXT_CHARS = 16384


def contains_dangerous_control_chars(text: str) -> bool:
    """Detect NUL, ANSI/C0 control sequences (excluding \\n, \\r, \\t), or BiDi override characters."""
    for ch in text:
        cp = ord(ch)
        if cp == 0x00 or (cp < 0x20 and ch not in ("\n", "\r", "\t")) or cp == 0x7F:
            return True
        if cp in {
            0x202A,
            0x202B,
            0x202C,
            0x202D,
            0x202E,
            0x2066,
            0x2067,
            0x2068,
            0x2069,
        }:
            return True
    return False


class InteractionKind(str, Enum):
    PERMISSION = "permission"
    USER_INPUT = "user_input"


class InteractionStatus(str, Enum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    WRITING = "writing"
    WRITTEN = "written"
    NOT_WRITTEN = "not_written"
    UNKNOWN = "unknown"
    WITHDRAWN = "withdrawn"
    EXPIRED = "expired"
    UNAVAILABLE = "unavailable"


TERMINAL_INTERACTION_STATUSES: frozenset[InteractionStatus] = frozenset(
    {
        InteractionStatus.WRITTEN,
        InteractionStatus.NOT_WRITTEN,
        InteractionStatus.UNKNOWN,
        InteractionStatus.WITHDRAWN,
        InteractionStatus.EXPIRED,
        InteractionStatus.UNAVAILABLE,
    }
)


class PermissionDecision(str, Enum):
    ALLOW = "allow"
    DENY = "deny"
    CANCEL = "cancel"


class PermissionScope(str, Enum):
    ONCE = "once"
    TURN = "turn"
    SESSION = "session"
    PERSISTENT_RULE = "persistent_rule"


class PermissionTurnEffect(str, Enum):
    CONTINUE_ALLOWED = "continue_allowed"
    ABORT_TURN = "abort_turn"
    UNKNOWN = "unknown"


class UserInputType(str, Enum):
    SINGLE_SELECT = "single_select"
    MULTI_SELECT = "multi_select"
    FREE_TEXT = "free_text"


class UserInputAction(str, Enum):
    ACCEPT = "accept"
    DECLINE = "decline"
    CANCEL = "cancel"


class BlockingScopeKind(str, Enum):
    NONBLOCKING = "nonblocking"
    BLOCKED_INPUTS = "blocked_inputs"
    BLOCKED_RUNTIME = "blocked_runtime"


class InteractionEndReason(str, Enum):
    NATIVE_RESOLVED = "native_resolved"
    NATIVE_CANCELLED = "native_cancelled"
    USER_CANCELLED = "user_cancelled"
    EXPIRED = "expired"
    AUTHORITY_REVOKED = "authority_revoked"
    RUNTIME_CLOSED = "runtime_closed"
    CHANNEL_UNAVAILABLE = "channel_unavailable"
    UNSUPPORTED = "unsupported"
    SUPERSEDED = "superseded"


class WritePurpose(str, Enum):
    HUMAN_RESPONSE = "human_response"
    PROTOCOL_CLEANUP = "protocol_cleanup"


class WriteResult(str, Enum):
    WRITTEN = "written"
    NOT_WRITTEN = "not_written"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class NativeRequestKey:
    """Exact per-runtime native RPC identity preserving JSON-RPC int vs str ID typing (including 0)."""

    session_id: int
    runtime_instance_id: str
    request_id_type: Literal["int", "str"]
    request_id_value: str

    def __post_init__(self) -> None:
        require_positive_int(self.session_id, field_name="key.session_id")
        require_identity(
            self.runtime_instance_id,
            field_name="key.runtime_instance_id",
            max_length=64,
        )
        if self.request_id_type not in ("int", "str"):
            raise ValidationError("key.request_id_type must be 'int' or 'str'.")
        if not isinstance(self.request_id_value, str) or not self.request_id_value:
            raise ValidationError("key.request_id_value must be a non-empty string.")
        if self.request_id_type == "int":
            try:
                int(self.request_id_value)
            except ValueError as exc:
                raise ValidationError(
                    "key.request_id_value must parse as int when request_id_type='int'."
                ) from exc

    @classmethod
    def from_rpc_id(
        cls,
        *,
        session_id: int,
        runtime_instance_id: str,
        rpc_id: int | str,
    ) -> NativeRequestKey:
        if type(rpc_id) is int:
            return cls(
                session_id=session_id,
                runtime_instance_id=runtime_instance_id,
                request_id_type="int",
                request_id_value=str(rpc_id),
            )
        if isinstance(rpc_id, str) and rpc_id:
            return cls(
                session_id=session_id,
                runtime_instance_id=runtime_instance_id,
                request_id_type="str",
                request_id_value=rpc_id,
            )
        raise ValidationError(
            "Native RPC request id must be an int (not bool) or non-empty str."
        )

    @property
    def raw_rpc_id(self) -> int | str:
        return (
            int(self.request_id_value)
            if self.request_id_type == "int"
            else self.request_id_value
        )


@dataclass(frozen=True)
class BlockingScope:
    """Explicit evidence-based blocking scope for execution budget clock deduction."""

    kind: BlockingScopeKind
    input_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.kind, BlockingScopeKind):
            raise ValidationError("blocking_scope.kind must be a BlockingScopeKind.")
        if not isinstance(self.input_ids, tuple):
            raise ValidationError("blocking_scope.input_ids must be a tuple[str, ...].")
        if self.kind is BlockingScopeKind.BLOCKED_INPUTS:
            if not self.input_ids:
                raise ValidationError(
                    "BLOCKED_INPUTS requires at least one explicit input_id."
                )
            for iid in self.input_ids:
                require_identity(
                    iid, field_name="blocking_scope.input_id", max_length=64
                )
        elif self.input_ids:
            raise ValidationError(
                f"{self.kind.value} must not specify explicit input_ids."
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "input_ids": list(self.input_ids),
            "kind": self.kind.value,
        }


@dataclass(frozen=True)
class PermissionOption:
    """One frozen discrete native permission decision with orthogonal decision, scope, and turn_effect."""

    option_key: str
    label: str
    decision: PermissionDecision
    scope: PermissionScope
    turn_effect: PermissionTurnEffect
    description: str = ""
    detail: str = ""
    human_only: bool = False

    def __post_init__(self) -> None:
        require_identity(self.option_key, field_name="option.option_key", max_length=64)
        require_non_empty_text(self.label, field_name="option.label", max_length=256)
        if not isinstance(self.decision, PermissionDecision):
            raise ValidationError("option.decision must be a PermissionDecision.")
        if not isinstance(self.scope, PermissionScope):
            raise ValidationError("option.scope must be a PermissionScope.")
        if not isinstance(self.turn_effect, PermissionTurnEffect):
            raise ValidationError("option.turn_effect must be a PermissionTurnEffect.")
        if not isinstance(self.description, str) or len(self.description) > 1024:
            raise ValidationError("option.description must be a string <= 1024 chars.")
        if not isinstance(self.detail, str) or len(self.detail) > 4096:
            raise ValidationError("option.detail must be a string <= 4096 chars.")
        if type(self.human_only) is not bool:
            raise ValidationError("option.human_only must be a bool.")

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision.value,
            "description": self.description,
            "detail": self.detail,
            "human_only": self.human_only,
            "label": self.label,
            "option_key": self.option_key,
            "scope": self.scope.value,
            "turn_effect": self.turn_effect.value,
        }


@dataclass(frozen=True)
class PermissionGrantItem:
    """One selectable grant entry for permission-subset approvals (e.g., Codex requestPermissions)."""

    grant_key: str
    label: str
    category: str
    detail: str = ""

    def __post_init__(self) -> None:
        require_identity(self.grant_key, field_name="grant.grant_key", max_length=64)
        require_non_empty_text(self.label, field_name="grant.label", max_length=256)
        require_non_empty_text(
            self.category, field_name="grant.category", max_length=64
        )
        if not isinstance(self.detail, str) or len(self.detail) > 2048:
            raise ValidationError("grant.detail must be a string <= 2048 chars.")

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "detail": self.detail,
            "grant_key": self.grant_key,
            "label": self.label,
        }


@dataclass(frozen=True)
class PermissionScopeChoice:
    """One valid lifetime scope choice for permission-subset approvals (e.g., turn / session)."""

    scope_key: str
    label: str

    def __post_init__(self) -> None:
        require_identity(self.scope_key, field_name="scope.scope_key", max_length=64)
        require_non_empty_text(self.label, field_name="scope.label", max_length=128)

    def to_dict(self) -> dict[str, Any]:
        return {"label": self.label, "scope_key": self.scope_key}


@dataclass(frozen=True)
class PermissionResponse:
    """Typed human decision for a PermissionRequest: either discrete `option_key` OR subset `grant_keys + scope_key`."""

    option_key: str | None = None
    grant_keys: tuple[str, ...] | None = None
    scope_key: str | None = None

    def __post_init__(self) -> None:
        is_discrete = self.option_key is not None
        is_subset = self.grant_keys is not None or self.scope_key is not None
        if is_discrete == is_subset:
            raise ValidationError(
                "PermissionResponse must specify either option_key OR (grant_keys + scope_key), not both."
            )
        if is_discrete:
            assert self.option_key is not None
            require_identity(
                self.option_key, field_name="response.option_key", max_length=64
            )
        else:
            if self.grant_keys is None or not isinstance(self.grant_keys, tuple):
                raise ValidationError(
                    "PermissionResponse subset shape requires grant_keys tuple."
                )
            if self.scope_key is None:
                raise ValidationError(
                    "PermissionResponse subset shape requires scope_key."
                )
            require_identity(
                self.scope_key, field_name="response.scope_key", max_length=64
            )
            seen: set[str] = set()
            for gk in self.grant_keys:
                require_identity(gk, field_name="response.grant_key", max_length=64)
                if gk in seen:
                    raise ValidationError(f"Duplicate grant_key '{gk}'.")
                seen.add(gk)


@dataclass(frozen=True)
class PermissionTarget:
    """Bounded presentation of the native target, with loss detected before clipping."""

    text: str
    truncated: bool
    redacted: bool

    @classmethod
    def project(cls, raw: str, *, secret_values: list[str]) -> PermissionTarget:
        visible = redact_secrets(raw, secret_values=secret_values)
        return cls(
            text=visible[:MAX_INTERACTION_DETAIL_CHARS],
            truncated=max(len(raw), len(visible)) > MAX_INTERACTION_DETAIL_CHARS,
            redacted=visible != raw,
        )

    @property
    def complete(self) -> bool:
        return bool(self.text.strip()) and not (
            self.truncated
            or self.redacted
            or contains_dangerous_control_chars(self.text)
        )


@dataclass(frozen=True)
class PermissionRequest:
    """Frozen native execution/tool/file/scope permission request presented to a human control actor."""

    action: str
    target: str
    summary: str
    reason: str = ""
    tool_name: str | None = None
    tool_call_id: str | None = None
    approval_id: str | None = None
    human_only: bool = False
    can_allow: bool = True
    truncated: bool = False
    options: tuple[PermissionOption, ...] = ()
    grant_items: tuple[PermissionGrantItem, ...] = ()
    scope_choices: tuple[PermissionScopeChoice, ...] = ()
    allow_empty_grants: bool = False
    target_details: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        require_non_empty_text(
            self.action, field_name="permission.action", max_length=128
        )
        require_non_empty_text(
            self.target,
            field_name="permission.target",
            max_length=MAX_INTERACTION_DETAIL_CHARS,
        )
        require_non_empty_text(
            self.summary,
            field_name="permission.summary",
            max_length=MAX_INTERACTION_SUMMARY_CHARS,
        )
        if (
            not isinstance(self.reason, str)
            or len(self.reason) > MAX_INTERACTION_SUMMARY_CHARS
        ):
            raise ValidationError("permission.reason exceeds allowed size.")
        if type(self.human_only) is not bool:
            raise ValidationError("permission.human_only must be a bool.")
        if type(self.can_allow) is not bool:
            raise ValidationError("permission.can_allow must be a bool.")
        if type(self.truncated) is not bool:
            raise ValidationError("permission.truncated must be a bool.")
        if type(self.allow_empty_grants) is not bool:
            raise ValidationError("permission.allow_empty_grants must be a bool.")
        if not isinstance(self.options, tuple) or not isinstance(
            self.grant_items, tuple
        ):
            raise ValidationError("permission options and grant_items must be tuples.")
        if not isinstance(self.scope_choices, tuple) or not isinstance(
            self.target_details, tuple
        ):
            raise ValidationError(
                "permission scope_choices and target_details must be tuples."
            )

        is_discrete = bool(self.options)
        is_subset = bool(self.grant_items) or bool(self.scope_choices)
        if is_discrete == is_subset:
            raise ValidationError(
                "PermissionRequest must use either discrete options OR grant_items + scope_choices."
            )
        if is_discrete:
            if len(self.options) > MAX_INTERACTION_OPTIONS:
                raise ValidationError("Too many permission options.")
            keys: set[str] = set()
            for opt in self.options:
                if not isinstance(opt, PermissionOption):
                    raise ValidationError("Invalid PermissionOption element.")
                if opt.option_key in keys:
                    raise ValidationError(f"Duplicate option_key '{opt.option_key}'.")
                keys.add(opt.option_key)
                if not self.can_allow and opt.decision is PermissionDecision.ALLOW:
                    raise ValidationError(
                        "PermissionRequest with can_allow=False cannot expose ALLOW options."
                    )
        else:
            if not self.scope_choices:
                raise ValidationError(
                    "Permission-subset request requires at least one scope_choice."
                )
            if not self.grant_items and not self.allow_empty_grants:
                raise ValidationError(
                    "Permission-subset request requires grant_items or allow_empty_grants=True."
                )
            gkeys: set[str] = set()
            for g in self.grant_items:
                if not isinstance(g, PermissionGrantItem):
                    raise ValidationError("Invalid PermissionGrantItem element.")
                if g.grant_key in gkeys:
                    raise ValidationError(f"Duplicate grant_key '{g.grant_key}'.")
                gkeys.add(g.grant_key)
            skeys: set[str] = set()
            for sc in self.scope_choices:
                if not isinstance(sc, PermissionScopeChoice):
                    raise ValidationError("Invalid PermissionScopeChoice element.")
                if sc.scope_key in skeys:
                    raise ValidationError(f"Duplicate scope_key '{sc.scope_key}'.")
                skeys.add(sc.scope_key)
            if not self.can_allow and self.grant_items:
                raise ValidationError(
                    "Permission-subset request with can_allow=False cannot expose grantable items."
                )

    @property
    def is_subset_mode(self) -> bool:
        return bool(self.scope_choices)

    def has_control_char_warning(self) -> bool:
        texts = [
            self.action,
            self.target,
            self.summary,
            self.reason,
            *self.target_details,
        ]
        texts.extend(o.label for o in self.options)
        texts.extend(o.detail for o in self.options)
        texts.extend(g.label for g in self.grant_items)
        texts.extend(g.detail for g in self.grant_items)
        return any(contains_dangerous_control_chars(t) for t in texts)

    @property
    def allows_grants(self) -> bool:
        return (
            self.can_allow
            and not self.truncated
            and not self.has_control_char_warning()
        )

    def validate_response(self, resp: PermissionResponse) -> None:
        if not isinstance(resp, PermissionResponse):
            raise ValidationError("Expected PermissionResponse.")
        if self.is_subset_mode:
            if resp.option_key is not None:
                raise ValidationError(
                    "Permission-subset request requires grant_keys and scope_key, not option_key."
                )
            assert resp.grant_keys is not None and resp.scope_key is not None
            valid_grants = {g.grant_key for g in self.grant_items}
            valid_scopes = {s.scope_key for s in self.scope_choices}
            if resp.scope_key not in valid_scopes:
                raise ValidationError(
                    f"Unknown scope_key '{resp.scope_key}' for this permission request."
                )
            for gk in resp.grant_keys:
                if gk not in valid_grants:
                    raise ValidationError(
                        f"Unknown grant_key '{gk}' for this permission request."
                    )
            if resp.grant_keys and not self.allows_grants:
                raise ValidationError(
                    "Allowing grants is blocked because target details are incomplete or truncated."
                )
            if not resp.grant_keys and not self.allow_empty_grants:
                raise ValidationError(
                    "Empty grant_keys is not supported by this permission request."
                )
        else:
            if resp.option_key is None:
                raise ValidationError(
                    "Discrete permission request requires option_key."
                )
            opt_map = {o.option_key: o for o in self.options}
            opt = opt_map.get(resp.option_key)
            if opt is None:
                raise ValidationError(
                    f"Unknown option_key '{resp.option_key}' for this permission request."
                )
            if opt.decision is PermissionDecision.ALLOW and not self.allows_grants:
                raise ValidationError(
                    "Allow option is blocked because target details are incomplete or truncated."
                )

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "allow_empty_grants": self.allow_empty_grants,
            "approval_id": self.approval_id,
            "can_allow": self.allows_grants,
            "control_char_warning": self.has_control_char_warning(),
            "grant_items": [g.to_dict() for g in self.grant_items],
            "human_only": self.human_only,
            "mode": "subset" if self.is_subset_mode else "discrete",
            "options": [o.to_dict() for o in self.options],
            "reason": self.reason,
            "scope_choices": [s.to_dict() for s in self.scope_choices],
            "summary": self.summary,
            "target": self.target,
            "target_details": list(self.target_details),
            "tool_call_id": self.tool_call_id,
            "tool_name": self.tool_name,
            "truncated": self.truncated,
        }


@dataclass(frozen=True)
class UserInputChoice:
    """One immutable option within a single-select or multi-select question."""

    option_key: str
    label: str
    description: str = ""

    def __post_init__(self) -> None:
        require_identity(
            self.option_key, field_name="choice.option_key", max_length=128
        )
        require_non_empty_text(self.label, field_name="choice.label", max_length=512)
        if not isinstance(self.description, str) or len(self.description) > 1024:
            raise ValidationError("choice.description must be <= 1024 chars.")

    def to_dict(self) -> dict[str, Any]:
        return {
            "description": self.description,
            "label": self.label,
            "option_key": self.option_key,
        }


@dataclass(frozen=True)
class UserInputQuestion:
    """One question or form property belonging to a native UserInputRequest (`required=False` is valid)."""

    question_key: str
    title: str
    input_type: UserInputType
    description: str = ""
    options: tuple[UserInputChoice, ...] = ()
    required: bool = True
    allow_other: bool = False
    is_secret: bool = False

    def __post_init__(self) -> None:
        require_identity(
            self.question_key, field_name="question.question_key", max_length=128
        )
        require_non_empty_text(self.title, field_name="question.title", max_length=2048)
        if not isinstance(self.input_type, UserInputType):
            raise ValidationError("question.input_type must be a UserInputType.")
        if not isinstance(self.description, str) or len(self.description) > 4096:
            raise ValidationError("question.description exceeds 4096 chars.")
        if type(self.required) is not bool:
            raise ValidationError("question.required must be a bool.")
        if type(self.allow_other) is not bool:
            raise ValidationError("question.allow_other must be a bool.")
        if type(self.is_secret) is not bool:
            raise ValidationError("question.is_secret must be a bool.")
        if self.is_secret:
            raise ValidationError(
                "Sensitive/secret input questions are rejected in v1 (cannot guarantee zero native persistence)."
            )
        if not isinstance(self.options, tuple):
            raise ValidationError("question.options must be a tuple.")
        if self.input_type in (UserInputType.SINGLE_SELECT, UserInputType.MULTI_SELECT):
            if not self.options and not self.allow_other:
                raise ValidationError(
                    f"{self.input_type.value} question requires at least one option."
                )
            if len(self.options) > MAX_INTERACTION_OPTIONS:
                raise ValidationError("Too many choices for question.")
            seen: set[str] = set()
            for opt in self.options:
                if not isinstance(opt, UserInputChoice):
                    raise ValidationError("Invalid UserInputChoice element.")
                if opt.option_key in seen:
                    raise ValidationError(
                        f"Duplicate choice option_key '{opt.option_key}' in question '{self.question_key}'."
                    )
                seen.add(opt.option_key)
        elif self.options:
            raise ValidationError("free_text question must not specify static options.")

    def to_dict(self) -> dict[str, Any]:
        return {
            "allow_other": self.allow_other,
            "description": self.description,
            "input_type": self.input_type.value,
            "is_secret": self.is_secret,
            "options": [o.to_dict() for o in self.options],
            "question_key": self.question_key,
            "required": self.required,
            "title": self.title,
        }


@dataclass(frozen=True)
class UserInputAnswer:
    """One answered property/question keyed strictly by `question_key`."""

    question_key: str
    option_keys: tuple[str, ...] = ()
    text: str | None = None

    def __post_init__(self) -> None:
        require_identity(
            self.question_key, field_name="answer.question_key", max_length=128
        )
        if not isinstance(self.option_keys, tuple):
            raise ValidationError("answer.option_keys must be a tuple[str, ...].")
        seen: set[str] = set()
        for ok in self.option_keys:
            require_identity(ok, field_name="answer.option_key", max_length=128)
            if ok in seen:
                raise ValidationError(f"Duplicate option_key '{ok}' in answer.")
            seen.add(ok)
        if self.text is not None:
            if not isinstance(self.text, str) or "\x00" in self.text:
                raise ValidationError("answer.text must be a valid string.")
            if len(self.text) > MAX_ANSWER_TEXT_CHARS:
                raise ValidationError(
                    f"answer.text exceeds {MAX_ANSWER_TEXT_CHARS} chars."
                )


@dataclass(frozen=True)
class InputResponse:
    """Typed human response to a UserInputRequest: `accept` (+ answers), `decline`, or `cancel`."""

    action: UserInputAction = UserInputAction.ACCEPT
    answers: tuple[UserInputAnswer, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.action, UserInputAction):
            raise ValidationError("InputResponse.action must be a UserInputAction.")
        if not isinstance(self.answers, tuple):
            raise ValidationError("InputResponse.answers must be a tuple.")
        if self.action is not UserInputAction.ACCEPT and self.answers:
            raise ValidationError(
                f"InputResponse with action='{self.action.value}' must not carry answers."
            )
        seen: set[str] = set()
        for ans in self.answers:
            if not isinstance(ans, UserInputAnswer):
                raise ValidationError("Invalid UserInputAnswer element.")
            if ans.question_key in seen:
                raise ValidationError(
                    f"Duplicate answer for question_key '{ans.question_key}'."
                )
            seen.add(ans.question_key)


@dataclass(frozen=True)
class UserInputRequest:
    """Frozen native structured user question / form request."""

    title: str
    summary: str = ""
    tool_name: str | None = None
    tool_call_id: str | None = None
    questions: tuple[UserInputQuestion, ...] = ()
    supports_decline: bool = False
    supports_cancel: bool = True
    allow_empty_submit: bool = False

    def __post_init__(self) -> None:
        require_non_empty_text(
            self.title, field_name="user_input.title", max_length=512
        )
        if (
            not isinstance(self.summary, str)
            or len(self.summary) > MAX_INTERACTION_SUMMARY_CHARS
        ):
            raise ValidationError("user_input.summary exceeds allowed size.")
        if not isinstance(self.questions, tuple) or not self.questions:
            raise ValidationError("UserInputRequest requires at least one question.")
        if len(self.questions) > MAX_INTERACTION_QUESTIONS:
            raise ValidationError("Too many questions in UserInputRequest.")
        if type(self.supports_decline) is not bool:
            raise ValidationError("supports_decline must be a bool.")
        if type(self.supports_cancel) is not bool:
            raise ValidationError("supports_cancel must be a bool.")
        if type(self.allow_empty_submit) is not bool:
            raise ValidationError("allow_empty_submit must be a bool.")
        seen: set[str] = set()
        for q in self.questions:
            if not isinstance(q, UserInputQuestion):
                raise ValidationError("Invalid UserInputQuestion element.")
            if q.question_key in seen:
                raise ValidationError(f"Duplicate question_key '{q.question_key}'.")
            seen.add(q.question_key)

    def has_control_char_warning(self) -> bool:
        texts = [self.title, self.summary]
        for q in self.questions:
            texts.extend([q.title, q.description])
            texts.extend(o.label for o in q.options)
        return any(contains_dangerous_control_chars(t) for t in texts)

    def validate_response(self, resp: InputResponse) -> None:
        if not isinstance(resp, InputResponse):
            raise ValidationError("Expected InputResponse.")
        if resp.action is UserInputAction.DECLINE:
            if not self.supports_decline:
                raise ValidationError(
                    "Native protocol does not support 'decline' for this question."
                )
            return
        if resp.action is UserInputAction.CANCEL:
            if not self.supports_cancel:
                raise ValidationError(
                    "Native protocol does not support 'cancel' for this question."
                )
            return

        q_map = {q.question_key: q for q in self.questions}
        ans_map = {a.question_key: a for a in resp.answers}
        for qk in ans_map:
            if qk not in q_map:
                raise ValidationError(
                    f"Unknown question_key '{qk}' for this user input request."
                )

        if not resp.answers:
            if any(q.required for q in self.questions) or not self.allow_empty_submit:
                raise ValidationError(
                    "Empty submission is not permitted because required questions are unanswered or schema forbids empty submit."
                )
            return

        for q in self.questions:
            ans = ans_map.get(q.question_key)
            if ans is None:
                if q.required:
                    raise ValidationError(
                        f"Missing required answer for question '{q.question_key}'."
                    )
                continue
            has_opts = bool(ans.option_keys)
            has_text = ans.text is not None and ans.text != ""
            if not has_opts and not has_text:
                if q.required:
                    raise ValidationError(
                        f"Required question '{q.question_key}' cannot have an empty answer."
                    )
                continue
            valid_opt_keys = {o.option_key for o in q.options}
            if q.input_type is UserInputType.FREE_TEXT:
                if has_opts:
                    raise ValidationError(
                        f"Free-text question '{q.question_key}' does not accept option_keys."
                    )
            elif q.input_type is UserInputType.SINGLE_SELECT:
                if len(ans.option_keys) > 1:
                    raise ValidationError(
                        f"Single-select question '{q.question_key}' accepts at most one option_key."
                    )
                for ok in ans.option_keys:
                    if ok not in valid_opt_keys:
                        raise ValidationError(
                            f"Unknown option_key '{ok}' for question '{q.question_key}'."
                        )
                if has_text and not q.allow_other:
                    raise ValidationError(
                        f"Question '{q.question_key}' does not allow free-text 'other' input."
                    )
            else:  # MULTI_SELECT
                for ok in ans.option_keys:
                    if ok not in valid_opt_keys:
                        raise ValidationError(
                            f"Unknown option_key '{ok}' for question '{q.question_key}'."
                        )
                if has_text and not q.allow_other:
                    raise ValidationError(
                        f"Question '{q.question_key}' does not allow free-text 'other' input."
                    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "allow_empty_submit": self.allow_empty_submit,
            "control_char_warning": self.has_control_char_warning(),
            "questions": [q.to_dict() for q in self.questions],
            "summary": self.summary,
            "supports_cancel": self.supports_cancel,
            "supports_decline": self.supports_decline,
            "title": self.title,
            "tool_call_id": self.tool_call_id,
            "tool_name": self.tool_name,
        }


@dataclass(frozen=True)
class NativeInteraction:
    """Complete frozen native reverse request opened by a managed driver against RuntimeInteractionPort."""

    key: NativeRequestKey
    kind: InteractionKind
    native_method: str
    external_session_id: str | None = None
    native_turn_id: str | None = None
    native_item_id: str | None = None
    blocking_scope: BlockingScope = BlockingScope(BlockingScopeKind.BLOCKED_RUNTIME)
    native_deadline_ms: int | None = None
    permission: PermissionRequest | None = None
    user_input: UserInputRequest | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.key, NativeRequestKey):
            raise ValidationError("NativeInteraction.key must be a NativeRequestKey.")
        if not isinstance(self.kind, InteractionKind):
            raise ValidationError("NativeInteraction.kind must be an InteractionKind.")
        require_non_empty_text(
            self.native_method, field_name="native_method", max_length=128
        )
        if not isinstance(self.blocking_scope, BlockingScope):
            raise ValidationError("blocking_scope must be a BlockingScope.")
        if self.native_deadline_ms is not None:
            require_positive_int(
                self.native_deadline_ms, field_name="native_deadline_ms"
            )
        if self.kind is InteractionKind.PERMISSION:
            if (
                not isinstance(self.permission, PermissionRequest)
                or self.user_input is not None
            ):
                raise ValidationError(
                    "PERMISSION interaction requires permission payload and user_input=None."
                )
        else:
            if (
                not isinstance(self.user_input, UserInputRequest)
                or self.permission is not None
            ):
                raise ValidationError(
                    "USER_INPUT interaction requires user_input payload and permission=None."
                )


@dataclass(frozen=True)
class InteractionEnd:
    """Terminal non-response outcome returned from `InteractionHandle.wait_response()`."""

    reason: InteractionEndReason
    detail: str = ""


@dataclass(frozen=True)
class WriteGranted:
    """Atomic single-use grant allowing the unique driver writer to emit the human decision."""

    interaction_id: str
    response: PermissionResponse | InputResponse


@dataclass(frozen=True)
class WriteDenied:
    """Atomic denial returned from `begin_write()`; grants at most one protocol_cleanup when appropriate."""

    interaction_id: str
    reason: InteractionEndReason
    cleanup_permitted: bool


WritePermit: TypeAlias = WriteGranted | WriteDenied
InteractionResponseValue: TypeAlias = PermissionResponse | InputResponse
