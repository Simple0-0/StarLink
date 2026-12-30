"""ApprovalRequest domain aggregate for autonomous environment, workspace and native import requests with human one-click review."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping

from multi_agent_mcp.domain.canonical import (
    canonical_sha256,
    format_entity_id,
    normalize_workspace_path,
    parse_entity_id,
    require_identity,
    require_non_empty_text,
    require_non_negative_int,
    require_positive_int,
    require_session_description,
    require_sha256,
    require_single_line_name,
)
from multi_agent_mcp.domain.errors import ValidationError
from multi_agent_mcp.domain.model.agent import (
    DEFAULT_MAX_LIVE_SESSIONS,
    DRIVER_ALL_PERMISSION_MODES,
    DRIVER_SAFE_DEFAULT_PERMISSION_MODES,
    MAX_LIVE_SESSIONS_LIMIT,
    MAX_WORKSPACES_PER_AGENT,
    AgentDriverKind,
    LocalProcessTransport,
    McpCallbackMode,
    McpCallbackSpec,
    ProcessLaunchSpec,
    SshHostKeyPolicy,
    SshProcessTransport,
    TransportKind,
    WorkspaceEntry,
    default_driver_env_config,
    launch_spec_from_dict,
    mcp_callback_from_dict,
    transport_from_dict,
    validate_env_key_allowed,
    validate_launch_spec_reserved_flags,
)
from multi_agent_mcp.domain.model.project import parse_project_ids, public_project_ids
from multi_agent_mcp.domain.model.workspace_selection import SessionCreationIntent

_MANAGED_DRIVER_KINDS: frozenset[AgentDriverKind] = frozenset(
    {
        AgentDriverKind.CLAUDE_CODE,
        AgentDriverKind.ANTIGRAVITY_CLI,
        AgentDriverKind.CODEX,
        AgentDriverKind.OPENCODE,
        AgentDriverKind.GROK_BUILD,
    }
)


class ApprovalKind(str, Enum):
    REGISTER_AGENT = "register_agent"
    ADD_WORKSPACE = "add_workspace"
    IMPORT_CONVERSATION = "import_conversation"


class ApprovalStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


def canonical_approval_dedup_key(name: str) -> str:
    cleaned = require_single_line_name(name, field_name="dedup_name", max_length=128)
    return " ".join(cleaned.split()).casefold()


@dataclass(frozen=True)
class WorkspaceRequestDraft:
    """Workspace item proposed by an Agent (path is optional so operator can supply remote path)."""

    name: str
    description: str = ""
    path: str | None = None

    def __post_init__(self) -> None:
        cleaned_name = require_single_line_name(
            self.name, field_name="workspace.name", max_length=64
        )
        object.__setattr__(self, "name", cleaned_name)
        cleaned_desc = require_session_description(
            self.description,
            field_name=f"workspace['{cleaned_name}'].description",
            max_length=500,
        )
        object.__setattr__(self, "description", cleaned_desc)
        if self.path is not None and self.path.strip():
            norm_path = normalize_workspace_path(
                self.path,
                field_name=f"workspace['{cleaned_name}'].path",
                require_posix=False,
            )
            object.__setattr__(self, "path", norm_path)
        else:
            object.__setattr__(self, "path", None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "description": self.description,
            "name": self.name,
            "path": self.path,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WorkspaceRequestDraft:
        if not isinstance(data, Mapping):
            raise ValidationError("workspace draft must be an object.")
        allowed = {"name", "path", "description"}
        unknown = set(data.keys()) - allowed
        if unknown:
            raise ValidationError(f"Unknown workspace draft fields: {sorted(unknown)}.")
        raw_path = data.get("path")
        if raw_path is not None and not isinstance(raw_path, str):
            raise ValidationError("workspace.path must be a string when supplied.")
        return cls(
            name=data.get("name", ""),
            description=data.get("description", ""),
            path=raw_path,
        )


def validate_register_agent_original_payload(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and canonicalize an Agent-submitted `register_agent` payload (NO secrets allowed!)."""
    if not isinstance(raw, Mapping):
        raise ValidationError("register_agent payload must be an object.")
    forbidden_keys = {
        "credential_ref",
        "env_secret_refs",
        "signing_secret_ref",
        "requester_session_id",
        "status",
        "decided_by",
        "decided_by_actor",
        "final_payload",
    }
    hit = forbidden_keys & set(raw.keys())
    if hit:
        raise ValidationError(
            f"Agent register_agent request must not contain restricted fields: {sorted(hit)}."
        )

    name = require_single_line_name(raw.get("name"), field_name="name", max_length=128)
    description = require_session_description(
        str(raw.get("description", "") or ""), field_name="description", max_length=512
    )
    reason = require_non_empty_text(
        raw.get("reason"), field_name="reason", max_length=2000
    )

    try:
        dk = AgentDriverKind(str(raw.get("driver_kind", "")))
    except ValueError as exc:
        raise ValidationError(f"Invalid driver_kind: {raw.get('driver_kind')}") from exc
    if dk not in _MANAGED_DRIVER_KINDS:
        raise ValidationError(
            "environment_request(register) supports managed sdk_driver kinds only "
            "(claude_code, antigravity_cli, codex, opencode, grok_build)."
        )

    try:
        tk = TransportKind(str(raw.get("transport_kind", "")))
    except ValueError as exc:
        raise ValidationError(
            f"Invalid transport_kind: {raw.get('transport_kind')}"
        ) from exc
    if tk not in {TransportKind.LOCAL_PROCESS, TransportKind.SSH_PROCESS}:
        raise ValidationError(
            "environment_request(register) requires transport_kind='local_process' or 'ssh_process'."
        )

    if tk is TransportKind.LOCAL_PROCESS:
        for ssh_k in ("ssh_host", "ssh_username", "ssh_port"):
            if raw.get(ssh_k) is not None:
                raise ValidationError(
                    f"{ssh_k} is only allowed when transport_kind='ssh_process'."
                )
        transport_dict = LocalProcessTransport().to_dict()
        default_cb_mode = McpCallbackMode.SERVICE_DEFAULT
    else:
        ssh_host = require_identity(raw.get("ssh_host"), field_name="ssh_host")
        ssh_username = require_identity(
            raw.get("ssh_username"), field_name="ssh_username"
        )
        ssh_port_raw = raw.get("ssh_port", 22)
        if type(ssh_port_raw) is not int:
            raise ValidationError("ssh_port must be an integer.")
        transport_spec = SshProcessTransport(
            host=ssh_host,
            username=ssh_username,
            credential_ref=None,
            port=ssh_port_raw,
            host_key_policy=SshHostKeyPolicy.STRICT,
        )
        transport_dict = transport_spec.to_dict()
        default_cb_mode = McpCallbackMode.SSH_REVERSE_TUNNEL

    raw_cmd = raw.get("command")
    if not isinstance(raw_cmd, (list, tuple)) or not raw_cmd:
        raise ValidationError("command must be a non-empty list of strings.")
    raw_extra = raw.get("extra_args") or ()
    if not isinstance(raw_extra, (list, tuple)):
        raise ValidationError("extra_args must be a list of strings.")
    raw_env = raw.get("env") or {}
    if isinstance(raw_env, (list, tuple)):
        env_dict: dict[str, str] = {}
        for item in raw_env:
            if not isinstance(item, Mapping):
                raise ValidationError("env entries must be {key, value} objects.")
            k = validate_env_key_allowed(str(item.get("key", "")), field_name="env.key")
            v = item.get("value")
            if not isinstance(v, str) or "\x00" in v or len(v) > 4096:
                raise ValidationError(
                    f"env['{k}'] must be a valid string <= 4096 chars."
                )
            if k in env_dict:
                raise ValidationError(f"Duplicate env key '{k}'.")
            env_dict[k] = v
    elif isinstance(raw_env, Mapping):
        env_dict = dict(raw_env)
    else:
        raise ValidationError("env must be a mapping or list of {key, value}.")

    launch_spec = ProcessLaunchSpec(
        command=tuple(raw_cmd),
        extra_args=tuple(raw_extra),
        env=env_dict,
        env_secret_refs={},
    )
    validate_launch_spec_reserved_flags(driver_kind=dk, launch_spec=launch_spec)

    raw_req_secrets = raw.get("required_secret_names") or ()
    if not isinstance(raw_req_secrets, (list, tuple)):
        raise ValidationError("required_secret_names must be a list of strings.")
    req_secrets: list[str] = []
    seen_sec: set[str] = set()
    for s in raw_req_secrets:
        cleaned_s = require_identity(
            s, field_name="required_secret_names[]", max_length=128
        )
        if cleaned_s not in seen_sec:
            seen_sec.add(cleaned_s)
            req_secrets.append(cleaned_s)

    cb_mode_raw = raw.get("mcp_callback_mode")
    cb_mode = (
        McpCallbackMode(cb_mode_raw) if cb_mode_raw is not None else default_cb_mode
    )
    cb_spec = McpCallbackSpec(
        mode=cb_mode,
        direct_url=raw.get("mcp_direct_url"),
    )
    if (
        tk is TransportKind.LOCAL_PROCESS
        and cb_spec.mode is McpCallbackMode.SSH_REVERSE_TUNNEL
    ):
        raise ValidationError(
            "local_process cannot use mcp_callback_mode='ssh_reverse_tunnel'."
        )
    if (
        tk is TransportKind.SSH_PROCESS
        and cb_spec.mode is McpCallbackMode.SERVICE_DEFAULT
    ):
        raise ValidationError(
            "ssh_process cannot use mcp_callback_mode='service_default'."
        )

    raw_ws = raw.get("workspaces") or ()
    if not isinstance(raw_ws, (list, tuple)):
        raise ValidationError("workspaces must be a list of workspace drafts.")
    if len(raw_ws) > MAX_WORKSPACES_PER_AGENT:
        raise ValidationError(
            f"workspaces cannot exceed {MAX_WORKSPACES_PER_AGENT} entries."
        )
    is_posix = tk is TransportKind.SSH_PROCESS
    seen_ws: set[str] = set()
    ws_dicts: list[dict[str, Any]] = []
    for item in raw_ws:
        draft = (
            item
            if isinstance(item, WorkspaceRequestDraft)
            else WorkspaceRequestDraft.from_dict(item)
        )
        ckey = draft.name.strip().casefold()
        if ckey in seen_ws:
            raise ValidationError(f"Duplicate workspace name '{draft.name}'.")
        seen_ws.add(ckey)
        if draft.path is not None:
            norm_p = normalize_workspace_path(
                draft.path,
                field_name=f"workspace['{draft.name}'].path",
                require_posix=is_posix,
            )
            draft = WorkspaceRequestDraft(
                name=draft.name, description=draft.description, path=norm_p
            )
        ws_dicts.append(draft.to_dict())

    raw_modes = raw.get("allowed_permission_modes")
    if raw_modes is None:
        modes_sorted = sorted(DRIVER_SAFE_DEFAULT_PERMISSION_MODES[dk])
    else:
        if not isinstance(raw_modes, (list, tuple, set, frozenset)):
            raise ValidationError("allowed_permission_modes must be a list of strings.")
        modes_set = {str(m) for m in raw_modes}
        invalid_modes = modes_set - DRIVER_ALL_PERMISSION_MODES[dk]
        if invalid_modes:
            raise ValidationError(
                f"Invalid allowed_permission_modes for '{dk.value}': {sorted(invalid_modes)}."
            )
        modes_sorted = sorted(modes_set)

    default_model_raw = raw.get("default_model")
    default_model = (
        require_identity(default_model_raw, field_name="default_model", max_length=128)
        if default_model_raw is not None and str(default_model_raw).strip()
        else None
    )

    max_live_raw = raw.get("max_live_sessions", DEFAULT_MAX_LIVE_SESSIONS)
    if max_live_raw is None:
        max_live = DEFAULT_MAX_LIVE_SESSIONS
    elif type(max_live_raw) is not int or not (
        1 <= max_live_raw <= MAX_LIVE_SESSIONS_LIMIT
    ):
        raise ValidationError(
            f"max_live_sessions must be between 1 and {MAX_LIVE_SESSIONS_LIMIT}."
        )
    else:
        max_live = max_live_raw

    return {
        "allowed_permission_modes": modes_sorted,
        "default_model": default_model,
        "description": description,
        "driver_config": default_driver_env_config(dk).to_dict(),
        "driver_kind": dk.value,
        "launch_spec": launch_spec.to_dict(),
        "max_live_sessions": max_live,
        "mcp_callback": cb_spec.to_dict(),
        "name": name,
        "reason": reason,
        "required_secret_names": req_secrets,
        "transport": transport_dict,
        "wakeup_mode": "sdk_driver",
        "workspaces": ws_dicts,
    }


def validate_register_agent_final_payload(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and canonicalize an Operator-confirmed `register_agent` final payload (secret refs allowed, all workspace paths required)."""
    if not isinstance(raw, Mapping):
        raise ValidationError("final_payload must be an object.")
    name = require_single_line_name(raw.get("name"), field_name="name", max_length=128)
    description = require_session_description(
        str(raw.get("description", "") or ""), field_name="description", max_length=512
    )
    try:
        dk = AgentDriverKind(str(raw.get("driver_kind", "")))
    except ValueError as exc:
        raise ValidationError(f"Invalid driver_kind: {raw.get('driver_kind')}") from exc
    if dk not in _MANAGED_DRIVER_KINDS:
        raise ValidationError(
            "Approved register_agent final_payload requires a managed sdk_driver kind."
        )

    transport = transport_from_dict(raw.get("transport") or {})
    if transport.kind not in {TransportKind.LOCAL_PROCESS, TransportKind.SSH_PROCESS}:
        raise ValidationError(
            "Approved register_agent requires local_process or ssh_process transport."
        )
    launch_spec = launch_spec_from_dict(raw.get("launch_spec") or {})
    validate_launch_spec_reserved_flags(driver_kind=dk, launch_spec=launch_spec)
    mcp_cb = mcp_callback_from_dict(raw.get("mcp_callback") or {})

    raw_ws = raw.get("workspaces") or ()
    if not isinstance(raw_ws, (list, tuple)):
        raise ValidationError("final_payload.workspaces must be a list.")
    is_posix = transport.kind is TransportKind.SSH_PROCESS
    seen_ws: set[str] = set()
    ws_entries: list[dict[str, str]] = []
    for item in raw_ws:
        if not isinstance(item, Mapping):
            raise ValidationError("final_payload workspace entry must be an object.")
        if not item.get("path") or not str(item.get("path")).strip():
            raise ValidationError(
                f"Approved workspace '{item.get('name', '')}' must specify a concrete absolute path."
            )
        entry = WorkspaceEntry.from_dict(item)
        if entry.canonical_name_key in seen_ws:
            raise ValidationError(f"Duplicate workspace name '{entry.name}'.")
        seen_ws.add(entry.canonical_name_key)
        norm_p = normalize_workspace_path(
            entry.path,
            field_name=f"workspace['{entry.name}'].path",
            require_posix=is_posix,
        )
        ws_entries.append(
            WorkspaceEntry(
                name=entry.name, path=norm_p, description=entry.description
            ).to_dict()
        )

    raw_modes = raw.get("allowed_permission_modes")
    if raw_modes is None:
        modes_sorted = sorted(DRIVER_SAFE_DEFAULT_PERMISSION_MODES[dk])
    else:
        if not isinstance(raw_modes, (list, tuple, set, frozenset)):
            raise ValidationError("allowed_permission_modes must be a list of strings.")
        modes_set = {str(m) for m in raw_modes}
        invalid_modes = modes_set - DRIVER_ALL_PERMISSION_MODES[dk]
        if invalid_modes:
            raise ValidationError(
                f"Invalid allowed_permission_modes for '{dk.value}': {sorted(invalid_modes)}."
            )
        modes_sorted = sorted(modes_set)

    default_model_raw = raw.get("default_model")
    default_model = (
        require_identity(default_model_raw, field_name="default_model", max_length=128)
        if default_model_raw is not None and str(default_model_raw).strip()
        else None
    )

    max_live_raw = raw.get("max_live_sessions", DEFAULT_MAX_LIVE_SESSIONS)
    if type(max_live_raw) is not int or not (
        1 <= max_live_raw <= MAX_LIVE_SESSIONS_LIMIT
    ):
        raise ValidationError(
            f"max_live_sessions must be between 1 and {MAX_LIVE_SESSIONS_LIMIT}."
        )

    driver_cfg_raw = raw.get("driver_config")
    driver_cfg_dict = (
        dict(driver_cfg_raw)
        if isinstance(driver_cfg_raw, Mapping)
        else default_driver_env_config(dk).to_dict()
    )
    driver_cfg_dict["driver_kind"] = dk.value

    return {
        "allowed_permission_modes": modes_sorted,
        "default_model": default_model,
        "description": description,
        "driver_config": driver_cfg_dict,
        "driver_kind": dk.value,
        "launch_spec": launch_spec.to_dict(),
        "max_live_sessions": max_live_raw,
        "mcp_callback": mcp_cb.to_dict(),
        "name": name,
        "transport": transport.to_dict(),
        "wakeup_mode": "sdk_driver",
        "workspaces": ws_entries,
    }


def validate_add_workspace_original_payload(
    raw: Mapping[str, Any],
    *,
    is_posix: bool,
) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ValidationError("add_workspace payload must be an object.")
    unknown = set(raw) - {"workspace", "reason"}
    if unknown:
        raise ValidationError(
            f"Unknown add_workspace request fields: {sorted(unknown)}."
        )
    draft = WorkspaceRequestDraft.from_dict(raw.get("workspace"))
    reason = require_non_empty_text(
        raw.get("reason"), field_name="reason", max_length=2000
    )
    path = (
        normalize_workspace_path(
            draft.path, field_name="workspace.path", require_posix=is_posix
        )
        if draft.path is not None
        else None
    )
    # The canonical approval draft is also the input to the command fingerprint.
    return {
        "reason": reason,
        "workspace_description": draft.description,
        "workspace_name": draft.name,
        "workspace_path": path,
    }


def validate_add_workspace_final_payload(
    raw: Mapping[str, Any],
    *,
    is_posix: bool,
) -> dict[str, Any]:
    """Operator-confirmed add_workspace final payload (strictly workspace fields only; path required!)."""
    if not isinstance(raw, Mapping):
        raise ValidationError("add_workspace final_payload must be an object.")
    allowed = {"workspace_name", "workspace_path", "workspace_description"}
    unknown = set(raw.keys()) - allowed
    if unknown:
        raise ValidationError(
            f"add_workspace final_payload may only contain workspace_name, workspace_path, workspace_description (got {sorted(unknown)})."
        )
    ws_name = require_single_line_name(
        raw.get("workspace_name"), field_name="workspace_name", max_length=64
    )
    raw_path = raw.get("workspace_path")
    if raw_path is None or not str(raw_path).strip():
        raise ValidationError(
            "Approved add_workspace final_payload requires a non-empty absolute workspace_path."
        )
    ws_path = normalize_workspace_path(
        str(raw_path), field_name="workspace_path", require_posix=is_posix
    )
    ws_desc = require_session_description(
        str(raw.get("workspace_description", "") or ""),
        field_name="workspace_description",
        max_length=500,
    )
    return {
        "workspace_description": ws_desc,
        "workspace_name": ws_name,
        "workspace_path": ws_path,
    }


@dataclass(frozen=True)
class ApprovalRequest:
    """Authoritative single-terminal human-approval record for autonomous agent environment changes."""

    request_id: str
    kind: ApprovalKind
    requester_session_id: int
    requester_session_name_snapshot: str
    requester_agent_id: int
    requester_agent_name_snapshot: str
    target_agent_id: int | None
    target_agent_version_at_submit: int | None
    dedup_key: str
    display_name: str
    original_payload: dict[str, Any]
    original_payload_sha256: str
    status: ApprovalStatus
    final_payload: dict[str, Any] | None
    final_payload_sha256: str | None
    decision_reason: str | None
    decided_by_actor: str | None
    resulting_agent_id: int | None
    resulting_agent_name_snapshot: str | None
    resulting_workspace_name: str | None
    version: int
    created_at_ms: int
    expires_at_ms: int
    decided_at_ms: int | None
    updated_at_ms: int
    # Historical receipt, independent of later renames and deletion of the collaborator.
    resulting_session_id: int | None = None
    resulting_session_name_snapshot: str | None = None

    def __post_init__(self) -> None:
        require_identity(self.request_id, field_name="request_id", max_length=64)
        if not isinstance(self.kind, ApprovalKind):
            raise ValidationError("approval.kind must be an ApprovalKind.")
        require_positive_int(
            self.requester_session_id, field_name="requester_session_id"
        )
        require_single_line_name(
            self.requester_session_name_snapshot,
            field_name="requester_session_name_snapshot",
            max_length=128,
        )
        require_positive_int(self.requester_agent_id, field_name="requester_agent_id")
        require_single_line_name(
            self.requester_agent_name_snapshot,
            field_name="requester_agent_name_snapshot",
            max_length=128,
        )
        require_non_empty_text(self.dedup_key, field_name="dedup_key", max_length=128)
        require_single_line_name(
            self.display_name, field_name="display_name", max_length=128
        )
        require_sha256(
            self.original_payload_sha256, field_name="original_payload_sha256"
        )
        if not isinstance(self.status, ApprovalStatus):
            raise ValidationError("approval.status must be an ApprovalStatus.")
        if self.kind is ApprovalKind.REGISTER_AGENT:
            if (
                self.target_agent_id is not None
                or self.target_agent_version_at_submit is not None
            ):
                raise ValidationError(
                    "register_agent request must not set target_agent_id or target_agent_version_at_submit."
                )
        else:
            if self.status is ApprovalStatus.PENDING and (
                self.target_agent_id is None
                or self.target_agent_version_at_submit is None
            ):
                raise ValidationError(
                    "Pending environment-specific request requires target_agent_id and target_agent_version_at_submit."
                )
        if self.status is ApprovalStatus.PENDING:
            if (
                self.decided_at_ms is not None
                or self.final_payload is not None
                or self.final_payload_sha256 is not None
                or self.decided_by_actor is not None
                or self.resulting_agent_id is not None
            ):
                raise ValidationError(
                    "Pending approval request must not set decision fields."
                )
        elif self.status is ApprovalStatus.APPROVED:
            if (
                self.decided_at_ms is None
                or self.final_payload is None
                or self.final_payload_sha256 is None
                or self.decided_by_actor is None
            ):
                raise ValidationError(
                    "Approved request requires decided_at_ms, final_payload, final_payload_sha256, and decided_by_actor."
                )
            require_sha256(self.final_payload_sha256, field_name="final_payload_sha256")
        else:
            if self.decided_at_ms is None:
                raise ValidationError(
                    f"{self.status.value} approval request requires decided_at_ms."
                )
            if self.final_payload is not None or self.final_payload_sha256 is not None:
                raise ValidationError(
                    f"{self.status.value} approval request must not set final_payload."
                )
        expects_session = self.status is ApprovalStatus.APPROVED and (
            self.kind is ApprovalKind.IMPORT_CONVERSATION
            or self.session_creation is not None
        )
        if expects_session:
            require_positive_int(
                self.resulting_session_id, field_name="resulting_session_id"
            )
            require_single_line_name(
                self.resulting_session_name_snapshot,
                field_name="resulting_session_name_snapshot",
                max_length=128,
            )
            if (
                self.session_creation is not None
                and self.resulting_session != self.session_creation["session"]
            ):
                raise ValidationError(
                    "The resulting session does not match the approved creation intent."
                )
        elif (
            self.resulting_session_id is not None
            or self.resulting_session_name_snapshot is not None
        ):
            raise ValidationError(
                "Only approved imports and creations have a resulting session."
            )
        require_non_negative_int(self.version, field_name="version")
        require_positive_int(self.created_at_ms, field_name="created_at_ms")
        require_positive_int(self.expires_at_ms, field_name="expires_at_ms")
        if self.expires_at_ms <= self.created_at_ms:
            raise ValidationError("expires_at_ms must be > created_at_ms.")
        require_positive_int(self.updated_at_ms, field_name="updated_at_ms")

    @property
    def session_creation(self) -> SessionCreationIntent | None:
        if self.kind is ApprovalKind.ADD_WORKSPACE:
            return self.original_payload.get("session_creation")
        return None

    @property
    def resulting_session(self) -> dict[str, str] | None:
        if (
            self.resulting_session_id is not None
            and self.resulting_session_name_snapshot is not None
        ):
            return {
                "name": self.resulting_session_name_snapshot,
                "id": format_entity_id(
                    self.resulting_session_id, entity_kind="session"
                ),
            }
        return None

    def sanitized_final_summary(self) -> dict[str, Any] | None:
        """Non-sensitive projection of operator-approved final payload for the original requester."""
        if self.final_payload is None or self.kind is ApprovalKind.IMPORT_CONVERSATION:
            return None
        if self.kind is ApprovalKind.REGISTER_AGENT:
            ws_public = [
                {
                    "description": str(w.get("description", "")),
                    "name": str(w.get("name", "")),
                }
                for w in (self.final_payload.get("workspaces") or ())
            ]
            return {
                "allowed_permission_modes": list(
                    self.final_payload.get("allowed_permission_modes") or ()
                ),
                "default_model": self.final_payload.get("default_model"),
                "description": str(self.final_payload.get("description", "")),
                "driver_kind": str(self.final_payload.get("driver_kind", "")),
                "max_live_sessions": self.final_payload.get("max_live_sessions"),
                "name": str(self.final_payload.get("name", "")),
                "workspaces": ws_public,
            }
        if self.session_creation is not None:
            primary, *extras = self.session_creation["workspaces"]
            return {
                "workspace": primary["name"],
                "additional_workspaces": [e["name"] for e in extras],
                "model": self.session_creation["model"],
            }
        return {
            "workspace_description": str(
                self.final_payload.get("workspace_description", "")
            ),
            "workspace_name": str(self.final_payload.get("workspace_name", "")),
        }

    @property
    def requested_project_ids(self) -> tuple[int, ...]:
        if self.kind is ApprovalKind.IMPORT_CONVERSATION:
            payload = self.original_payload
        elif self.session_creation is not None:
            payload = self.session_creation
        else:
            return ()
        return parse_project_ids(payload.get("project_ids", ()))

    def to_requester_dict(self) -> dict[str, Any]:
        """Sanitized requester-only view (ZERO command lines, env vars, SSH hosts, or secret refs)."""
        out: dict[str, Any] = {
            "created_at_ms": self.created_at_ms,
            "decided_at_ms": self.decided_at_ms,
            "decision_reason": self.decision_reason,
            "display_name": self.display_name,
            "expires_at_ms": self.expires_at_ms,
            "kind": self.kind.value,
            "request_id": self.request_id,
            "status": self.status.value,
        }
        if self.target_agent_id is not None:
            out["target_environment_id"] = format_entity_id(
                self.target_agent_id, entity_kind="environment"
            )
        if (
            self.resulting_agent_id is not None
            and self.resulting_agent_name_snapshot is not None
        ):
            out["resulting_environment"] = {
                "id": format_entity_id(
                    self.resulting_agent_id, entity_kind="environment"
                ),
                "name": self.resulting_agent_name_snapshot,
            }
        if (
            self.session_creation is not None
            or self.kind is ApprovalKind.IMPORT_CONVERSATION
        ):
            # Only the immutable selection. Never reveal the current affiliations
            # of a different Agent, even to its original creator.
            selected = public_project_ids(self.requested_project_ids)
            out["requested_project_ids"] = selected
            if self.resulting_session is not None and not (
                self.final_payload or {}
            ).get("adopt_session_id"):
                out["applied_project_ids"] = list(selected)
                if (
                    self.session_creation
                    and "workspace_source" in self.session_creation
                ):
                    out["workspace_source"] = self.session_creation["workspace_source"]
        if self.resulting_session is not None:
            ref = self.resulting_session
            out["resulting_agent"] = {
                "id": format_entity_id(
                    parse_entity_id(ref["id"], entity_kind="session"),
                    entity_kind="agent",
                ),
                "name": ref["name"],
            }
        if self.resulting_workspace_name is not None:
            out["resulting_workspace_name"] = self.resulting_workspace_name
        summary = self.sanitized_final_summary()
        if summary is not None:
            if "max_live_sessions" in summary:
                summary["max_live_agents"] = summary.pop("max_live_sessions")
            out["final_summary"] = summary
        return out

    def to_operator_dict(
        self, *, requester_status: str | None = None
    ) -> dict[str, Any]:
        """Full Control Plane operator view (secret values never stored; only ref names)."""
        out: dict[str, Any] = {
            "created_at_ms": self.created_at_ms,
            "decided_at_ms": self.decided_at_ms,
            "decided_by_actor": self.decided_by_actor,
            "decision_reason": self.decision_reason,
            "display_name": self.display_name,
            "expires_at_ms": self.expires_at_ms,
            "final_payload": self.final_payload,
            "final_payload_sha256": self.final_payload_sha256,
            "kind": self.kind.value,
            "original_payload": self.original_payload,
            "original_payload_sha256": self.original_payload_sha256,
            "request_id": self.request_id,
            "requester": {
                "agent_id": format_entity_id(
                    self.requester_agent_id, entity_kind="agent"
                ),
                "agent_name": self.requester_agent_name_snapshot,
                "session_id": format_entity_id(
                    self.requester_session_id, entity_kind="session"
                ),
                "session_name": self.requester_session_name_snapshot,
                "status": requester_status or "unknown",
            },
            "status": self.status.value,
            "target_agent_id": (
                format_entity_id(self.target_agent_id, entity_kind="agent")
                if self.target_agent_id is not None
                else None
            ),
            "target_agent_version_at_submit": self.target_agent_version_at_submit,
            "updated_at_ms": self.updated_at_ms,
            "version": self.version,
        }
        if (
            self.resulting_agent_id is not None
            and self.resulting_agent_name_snapshot is not None
        ):
            out["resulting_agent"] = {
                "id": format_entity_id(self.resulting_agent_id, entity_kind="agent"),
                "name": self.resulting_agent_name_snapshot,
            }
        if self.resulting_session is not None:
            out["resulting_session"] = self.resulting_session
        if self.resulting_workspace_name is not None:
            out["resulting_workspace_name"] = self.resulting_workspace_name
        return out


def compute_approval_payload_sha256(payload: Mapping[str, Any]) -> str:
    return canonical_sha256(payload)
