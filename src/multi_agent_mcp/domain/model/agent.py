"""RegisteredAgent (execution environment + named workspaces + capacity) and AgentSession (concrete collaborating entity)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Any, Literal, Mapping, TypeAlias

from multi_agent_mcp.domain.canonical import (
    canonical_sha256,
    extract_url_hostname,
    is_loopback_host,
    normalize_workspace_path,
    require_absolute_path,
    require_argv_token,
    require_env_var_name,
    require_http_url,
    require_identity,
    require_non_empty_text,
    require_non_negative_int,
    require_positive_int,
    require_prompt_text,
    require_session_description,
    require_sha256,
    require_single_line_name,
    workspace_path_compare_key,
)
from multi_agent_mcp.domain.errors import ValidationError
from multi_agent_mcp.domain.model.common import Principal

DEFAULT_MAX_LIVE_SESSIONS = 4
MAX_LIVE_SESSIONS_LIMIT = 256
MAX_WORKSPACES_PER_AGENT = 64
MAX_ADDITIONAL_WORKSPACES = 16


class AgentStatus(str, Enum):
    ACTIVE = "active"
    DISABLED = "disabled"


class AgentWakeupMode(str, Enum):
    PULL_ONLY = "pull_only"
    SDK_DRIVER = "sdk_driver"
    HTTP_PUSH = "http_push"


class AgentDriverKind(str, Enum):
    NONE = "none"
    CLAUDE_CODE = "claude_code"
    ANTIGRAVITY_CLI = "antigravity_cli"
    CODEX = "codex"
    OPENCODE = "opencode"
    GROK_BUILD = "grok_build"
    HTTP_PUSH = "http_push"


DRIVER_SUPPORTS_ADDITIONAL_WORKSPACES: frozenset[AgentDriverKind] = frozenset(
    {
        AgentDriverKind.CLAUDE_CODE,
        AgentDriverKind.ANTIGRAVITY_CLI,
        AgentDriverKind.CODEX,
    }
)

DRIVER_SUPPORTS_SANDBOX: frozenset[AgentDriverKind] = frozenset(
    {
        AgentDriverKind.ANTIGRAVITY_CLI,
        AgentDriverKind.CODEX,
    }
)


class TransportKind(str, Enum):
    NONE = "none"
    LOCAL_PROCESS = "local_process"
    SSH_PROCESS = "ssh_process"
    HTTP = "http"


class SshHostKeyPolicy(str, Enum):
    STRICT = "strict"
    ACCEPT_NEW = "accept_new"


class McpCallbackMode(str, Enum):
    SERVICE_DEFAULT = "service_default"
    DIRECT_URL = "direct_url"
    SSH_REVERSE_TUNNEL = "ssh_reverse_tunnel"


class ClaudePermissionMode(str, Enum):
    DEFAULT = "default"
    MANUAL = "manual"
    AUTO = "auto"
    ACCEPT_EDITS = "acceptEdits"
    BYPASS_PERMISSIONS = "bypassPermissions"
    PLAN = "plan"
    DONT_ASK = "dontAsk"


class AntigravityExecutionMode(str, Enum):
    DEFAULT = "default"
    ACCEPT_EDITS = "accept-edits"
    AUTO = "auto"
    PLAN = "plan"
    BYPASS_PERMISSIONS = "bypass-permissions"


class CodexApprovalPolicy(str, Enum):
    UNTRUSTED = "untrusted"
    ON_REQUEST = "on-request"
    NEVER = "never"


class CodexSandboxMode(str, Enum):
    READ_ONLY = "read-only"
    WORKSPACE_WRITE = "workspace-write"
    DANGER_FULL_ACCESS = "danger-full-access"


class GrokBuildMode(str, Enum):
    DEFAULT = "default"
    PLAN = "plan"
    ASK = "ask"


class OpenCodeExecutionMode(str, Enum):
    BUILD = "build"
    PLAN = "plan"


DANGEROUS_PERMISSION_MODES: frozenset[str] = frozenset(
    {
        ClaudePermissionMode.BYPASS_PERMISSIONS.value,
        ClaudePermissionMode.DONT_ASK.value,
        AntigravityExecutionMode.BYPASS_PERMISSIONS.value,
        CodexApprovalPolicy.NEVER.value,
    }
)

DRIVER_ALL_PERMISSION_MODES: dict[AgentDriverKind, frozenset[str]] = {
    AgentDriverKind.NONE: frozenset(),
    AgentDriverKind.HTTP_PUSH: frozenset(),
    AgentDriverKind.CLAUDE_CODE: frozenset(m.value for m in ClaudePermissionMode),
    AgentDriverKind.ANTIGRAVITY_CLI: frozenset(
        m.value for m in AntigravityExecutionMode
    ),
    AgentDriverKind.CODEX: frozenset(m.value for m in CodexApprovalPolicy),
    AgentDriverKind.GROK_BUILD: frozenset(m.value for m in GrokBuildMode),
    AgentDriverKind.OPENCODE: frozenset(m.value for m in OpenCodeExecutionMode),
}

DRIVER_SAFE_DEFAULT_PERMISSION_MODES: dict[AgentDriverKind, frozenset[str]] = {
    AgentDriverKind.NONE: frozenset(),
    AgentDriverKind.HTTP_PUSH: frozenset(),
    AgentDriverKind.CLAUDE_CODE: frozenset(
        {
            ClaudePermissionMode.DEFAULT.value,
            ClaudePermissionMode.PLAN.value,
            ClaudePermissionMode.AUTO.value,
            ClaudePermissionMode.ACCEPT_EDITS.value,
        }
    ),
    AgentDriverKind.ANTIGRAVITY_CLI: frozenset(
        {
            AntigravityExecutionMode.DEFAULT.value,
            AntigravityExecutionMode.PLAN.value,
            AntigravityExecutionMode.AUTO.value,
            AntigravityExecutionMode.ACCEPT_EDITS.value,
        }
    ),
    AgentDriverKind.CODEX: frozenset(
        {
            CodexApprovalPolicy.ON_REQUEST.value,
            CodexApprovalPolicy.UNTRUSTED.value,
        }
    ),
    AgentDriverKind.GROK_BUILD: DRIVER_ALL_PERMISSION_MODES[AgentDriverKind.GROK_BUILD],
    AgentDriverKind.OPENCODE: frozenset(
        {
            OpenCodeExecutionMode.BUILD.value,
            OpenCodeExecutionMode.PLAN.value,
        }
    ),
}

# Used ONLY to determine whether `allowed_permission_modes` permits omitting `permission_mode`
# (i.e. following the native CLI's own default without MCP passing a mode override).
DRIVER_NATIVE_BASELINE_PERMISSION_MODE: dict[AgentDriverKind, str | None] = {
    AgentDriverKind.NONE: None,
    AgentDriverKind.HTTP_PUSH: None,
    AgentDriverKind.CLAUDE_CODE: ClaudePermissionMode.DEFAULT.value,
    AgentDriverKind.ANTIGRAVITY_CLI: AntigravityExecutionMode.DEFAULT.value,
    AgentDriverKind.CODEX: CodexApprovalPolicy.ON_REQUEST.value,
    AgentDriverKind.GROK_BUILD: GrokBuildMode.DEFAULT.value,
    AgentDriverKind.OPENCODE: OpenCodeExecutionMode.BUILD.value,
}

DRIVER_RESERVED_CLI_FLAGS: dict[AgentDriverKind, frozenset[str]] = {
    AgentDriverKind.NONE: frozenset(),
    AgentDriverKind.HTTP_PUSH: frozenset(),
    AgentDriverKind.CLAUDE_CODE: frozenset(
        {
            "-p",
            "--print",
            "--input-format",
            "--output-format",
            "--mcp-config",
            "--strict-mcp-config",
            "--resume",
            "--permission-mode",
            "--permission-prompt-tool",
            "--permission-prompts",
            "--allowedTools",
            "--model",
            "--effort",
            "--append-system-prompt",
            "--add-dir",
        }
    ),
    AgentDriverKind.ANTIGRAVITY_CLI: frozenset(
        {
            "--stdio",
            "--dangerously-skip-permissions",
            "--sandbox",
            "--agent",
            "--model",
            "--mode",
            "--effort",
            "--add-dir",
            "--workspace",
            "--no-server",
            "-p",
            "--print",
            "--prompt",
            "--input-format",
            "--output-format",
            "--resume",
            "-r",
            "--conversation",
            "-c",
            "--continue",
            "--worker",
        }
    ),
    AgentDriverKind.CODEX: frozenset(
        {
            "--json",
            "-m",
            "--model",
            "-c",
            "--config",
            "-C",
            "--cd",
            "-a",
            "--ask-for-approval",
            "-s",
            "--sandbox",
            "--add-dir",
            "--full-auto",
            "--dangerously-bypass-approvals-and-sandbox",
        }
    ),
    AgentDriverKind.GROK_BUILD: frozenset(
        {
            "--model",
            "-m",
            "--effort",
            "--reasoning-effort",
            "--always-approve",
            "--yolo",
            "--permission-mode",
            "--allow",
            "--deny",
            "--allowedTools",
            "--allowed-tools",
            "--agent-profile",
            "--leader",
            "--no-leader",
            "--leader-socket",
            "--cwd",
            "--add-dir",
            "--sandbox",
            "--session-id",
            "-s",
            "--resume",
            "-r",
            "--fork",
            "--continue",
            "-c",
            "--single",
            "-p",
            "--system-prompt",
            "--system-prompt-override",
            "--rules",
            "--debug",
            "--debug-file",
        }
    ),
    AgentDriverKind.OPENCODE: frozenset(
        {
            "--format",
            "--model",
            "-m",
            "--session",
            "--auto",
            "--agent",
            "--cwd",
            "--dir",
            "--port",
            "--attach",
            "--continue",
            "-c",
            "-s",
            "--fork",
            "--print-logs",
        }
    ),
}


# Case-insensitive dangerous loader/execution env vars blocked on managed agents
FORBIDDEN_ENV_VAR_NAMES_UPPER: frozenset[str] = frozenset(
    {
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "LD_AUDIT",
        "DYLD_INSERT_LIBRARIES",
        "DYLD_LIBRARY_PATH",
        "DYLD_FRAMEWORK_PATH",
        "PYTHONSTARTUP",
        "PYTHONPATH",
        "PYTHONHOME",
        "NODE_OPTIONS",
        "BASH_ENV",
        "ENV",
        "ZDOTDIR",
        "SSH_ASKPASS",
        "GIT_SSH_COMMAND",
        "IFS",
    }
)


def _extract_flag_name(token: str) -> str | None:
    if not token.startswith("-") or token == "-" or token == "--":
        return None
    if "=" in token:
        return token.split("=", 1)[0]
    return token


def validate_env_key_allowed(name: str, *, field_name: str) -> str:
    cleaned = require_env_var_name(name, field_name=field_name)
    upper = cleaned.upper()
    if upper in FORBIDDEN_ENV_VAR_NAMES_UPPER or upper.startswith("MAM_"):
        raise ValidationError(
            f"{field_name} '{cleaned}' is forbidden for security isolation."
        )
    return cleaned


@dataclass(frozen=True)
class ProcessLaunchSpec:
    """Orthogonal structured process launch specification for managed CLI drivers."""

    command: tuple[str, ...]
    extra_args: tuple[str, ...] = ()
    env: Mapping[str, str] = MappingProxyType({})
    env_secret_refs: Mapping[str, str] = MappingProxyType({})

    def __post_init__(self) -> None:
        if not isinstance(self.command, tuple) or not (1 <= len(self.command) <= 16):
            raise ValidationError(
                "launch_spec.command must be a non-empty list of 1 to 16 tokens."
            )
        cleaned_cmd: list[str] = []
        for idx, tok in enumerate(self.command):
            cleaned_cmd.append(
                require_argv_token(
                    tok,
                    field_name=f"launch_spec.command[{idx}]",
                    single_line=(idx == 0),
                )
            )
        object.__setattr__(self, "command", tuple(cleaned_cmd))

        if not isinstance(self.extra_args, tuple) or len(self.extra_args) > 64:
            raise ValidationError(
                "launch_spec.extra_args must be a list of at most 64 tokens."
            )
        cleaned_extra = tuple(
            require_argv_token(tok, field_name=f"launch_spec.extra_args[{idx}]")
            for idx, tok in enumerate(self.extra_args)
        )
        object.__setattr__(self, "extra_args", cleaned_extra)

        if not isinstance(self.env, Mapping):
            raise ValidationError("launch_spec.env must be a mapping.")
        cleaned_env: dict[str, str] = {}
        env_upper: set[str] = set()
        for k, v in self.env.items():
            key = validate_env_key_allowed(k, field_name="launch_spec.env")
            if not isinstance(v, str) or "\x00" in v or len(v) > 4096:
                raise ValidationError(
                    f"launch_spec.env['{key}'] must be a valid string <= 4096 chars."
                )
            if key in cleaned_env:
                raise ValidationError(
                    f"Duplicate environment variable '{key}' in launch_spec.env."
                )
            env_upper.add(key.upper())
            cleaned_env[key] = v
        object.__setattr__(self, "env", MappingProxyType(cleaned_env))

        if not isinstance(self.env_secret_refs, Mapping):
            raise ValidationError("launch_spec.env_secret_refs must be a mapping.")
        cleaned_refs: dict[str, str] = {}
        for k, ref in self.env_secret_refs.items():
            key = validate_env_key_allowed(k, field_name="launch_spec.env_secret_refs")
            if key.upper() in env_upper:
                raise ValidationError(
                    f"Environment variable '{key}' cannot appear in both env and env_secret_refs."
                )
            if key in cleaned_refs:
                raise ValidationError(
                    f"Duplicate environment variable '{key}' in launch_spec.env_secret_refs."
                )
            cleaned_refs[key] = require_identity(
                ref, field_name=f"launch_spec.env_secret_refs['{key}']"
            )
        object.__setattr__(self, "env_secret_refs", MappingProxyType(cleaned_refs))

    def to_dict(self) -> dict[str, Any]:
        return {
            "command": list(self.command),
            "env": dict(self.env),
            "env_secret_refs": dict(self.env_secret_refs),
            "extra_args": list(self.extra_args),
        }


def launch_spec_from_dict(data: Mapping[str, Any]) -> ProcessLaunchSpec:
    if not isinstance(data, Mapping):
        raise ValidationError("launch_spec must be an object.")
    raw_cmd = data.get("command")
    if not isinstance(raw_cmd, (list, tuple)):
        raise ValidationError("launch_spec.command must be a list of strings.")
    raw_extra = data.get("extra_args")
    if raw_extra is None:
        extra_tuple: tuple[str, ...] = ()
    elif isinstance(raw_extra, (list, tuple)):
        extra_tuple = tuple(raw_extra)
    else:
        raise ValidationError("launch_spec.extra_args must be a list of strings.")
    return ProcessLaunchSpec(
        command=tuple(raw_cmd),
        extra_args=extra_tuple,
        env=data.get("env") or {},
        env_secret_refs=data.get("env_secret_refs") or {},
    )


def validate_launch_spec_reserved_flags(
    *,
    driver_kind: AgentDriverKind,
    launch_spec: ProcessLaunchSpec,
) -> None:
    reserved_lower = {
        f.lower() for f in DRIVER_RESERVED_CLI_FLAGS.get(driver_kind, frozenset())
    }
    for src_name, tokens in (
        ("launch_spec.command", launch_spec.command[1:]),
        ("launch_spec.extra_args", launch_spec.extra_args),
    ):
        for tok in tokens:
            flag = _extract_flag_name(tok)
            if flag is not None and flag.lower() in reserved_lower:
                raise ValidationError(
                    f"{src_name} token '{tok}' conflicts with driver-managed flag '{flag}'."
                )


@dataclass(frozen=True)
class McpCallbackSpec:
    """Orthogonal MCP callback routing specification for managed `sdk_driver` agents."""

    mode: McpCallbackMode
    direct_url: str | None = None
    tunnel_remote_bind_host: str = "127.0.0.1"
    tunnel_remote_port: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.mode, McpCallbackMode):
            raise ValidationError("mcp_callback.mode must be a McpCallbackMode.")
        if self.mode is McpCallbackMode.DIRECT_URL:
            if self.direct_url is None:
                raise ValidationError(
                    "mcp_callback.direct_url is required when mode='direct_url'."
                )
            cleaned_url = require_http_url(
                self.direct_url, field_name="mcp_callback.direct_url"
            )
            object.__setattr__(self, "direct_url", cleaned_url)
        else:
            if self.direct_url is not None:
                raise ValidationError(
                    "mcp_callback.direct_url may only be set when mode='direct_url'."
                )

        if self.mode is McpCallbackMode.SSH_REVERSE_TUNNEL:
            bind = require_identity(
                self.tunnel_remote_bind_host,
                field_name="mcp_callback.tunnel_remote_bind_host",
                max_length=64,
            )
            if bind not in {"127.0.0.1", "::1"}:
                raise ValidationError(
                    "mcp_callback.tunnel_remote_bind_host must be loopback ('127.0.0.1' or '::1')."
                )
            object.__setattr__(self, "tunnel_remote_bind_host", bind)
            if type(self.tunnel_remote_port) is not int or not (
                0 <= self.tunnel_remote_port <= 65535
            ):
                raise ValidationError(
                    "mcp_callback.tunnel_remote_port must be between 0 and 65535."
                )
        else:
            if self.tunnel_remote_bind_host != "127.0.0.1" or (
                self.tunnel_remote_port != 0
            ):
                raise ValidationError(
                    "tunnel_remote_bind_host/tunnel_remote_port are only valid when mode='ssh_reverse_tunnel'."
                )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"mode": self.mode.value}
        if self.mode is McpCallbackMode.DIRECT_URL:
            payload["direct_url"] = self.direct_url
        elif self.mode is McpCallbackMode.SSH_REVERSE_TUNNEL:
            payload["tunnel_remote_bind_host"] = self.tunnel_remote_bind_host
            payload["tunnel_remote_port"] = self.tunnel_remote_port
        return payload


def mcp_callback_from_dict(data: Mapping[str, Any]) -> McpCallbackSpec:
    if not isinstance(data, Mapping):
        raise ValidationError("mcp_callback must be an object.")
    mode = McpCallbackMode(str(data.get("mode", "")))
    return McpCallbackSpec(
        mode=mode,
        direct_url=data.get("direct_url"),
        tunnel_remote_bind_host=str(data.get("tunnel_remote_bind_host", "127.0.0.1")),
        tunnel_remote_port=int(data.get("tunnel_remote_port", 0)),
    )


@dataclass(frozen=True)
class NoTransport:
    @property
    def kind(self) -> TransportKind:
        return TransportKind.NONE

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind.value}


@dataclass(frozen=True)
class LocalProcessTransport:
    @property
    def kind(self) -> TransportKind:
        return TransportKind.LOCAL_PROCESS

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind.value}


@dataclass(frozen=True)
class SshProcessTransport:
    host: str
    username: str
    credential_ref: str | None = None
    port: int = 22
    host_key_policy: SshHostKeyPolicy = SshHostKeyPolicy.STRICT
    known_hosts_path: str | None = None
    remote_os: Literal["posix"] = "posix"
    connect_timeout_seconds: int = 15
    server_alive_interval_seconds: int = 15

    def __post_init__(self) -> None:
        require_identity(self.host, field_name="ssh.host")
        require_identity(self.username, field_name="ssh.username")
        if self.credential_ref is not None:
            require_identity(self.credential_ref, field_name="ssh.credential_ref")
        if type(self.port) is not int or not (1 <= self.port <= 65535):
            raise ValidationError("ssh.port must be between 1 and 65535.")
        if not isinstance(self.host_key_policy, SshHostKeyPolicy):
            raise ValidationError("ssh.host_key_policy must be an SshHostKeyPolicy.")
        if self.known_hosts_path is not None:
            require_absolute_path(
                self.known_hosts_path, field_name="ssh.known_hosts_path"
            )
        if self.remote_os != "posix":
            raise ValidationError("ssh.remote_os currently supports 'posix' only.")
        if type(self.connect_timeout_seconds) is not int or not (
            1 <= self.connect_timeout_seconds <= 120
        ):
            raise ValidationError(
                "ssh.connect_timeout_seconds must be between 1 and 120."
            )
        if type(self.server_alive_interval_seconds) is not int or not (
            5 <= self.server_alive_interval_seconds <= 120
        ):
            raise ValidationError(
                "ssh.server_alive_interval_seconds must be between 5 and 120."
            )

    @property
    def kind(self) -> TransportKind:
        return TransportKind.SSH_PROCESS

    def to_dict(self) -> dict[str, Any]:
        return {
            "connect_timeout_seconds": self.connect_timeout_seconds,
            "credential_ref": self.credential_ref,
            "host": self.host,
            "host_key_policy": self.host_key_policy.value,
            "kind": self.kind.value,
            "known_hosts_path": self.known_hosts_path,
            "port": self.port,
            "remote_os": self.remote_os,
            "server_alive_interval_seconds": self.server_alive_interval_seconds,
            "username": self.username,
        }


@dataclass(frozen=True)
class HttpTransport:
    callback_url: str
    signing_secret_ref: str | None = None
    timeout_seconds: int = 15
    extra_headers: Mapping[str, str] = MappingProxyType({})

    def __post_init__(self) -> None:
        require_http_url(self.callback_url, field_name="http.callback_url")
        if self.signing_secret_ref is not None:
            require_identity(
                self.signing_secret_ref,
                field_name="http.signing_secret_ref",
            )
        if type(self.timeout_seconds) is not int or not (
            1 <= self.timeout_seconds <= 300
        ):
            raise ValidationError("http.timeout_seconds must be between 1 and 300.")
        if not isinstance(self.extra_headers, Mapping):
            raise ValidationError("http.extra_headers must be a mapping.")
        cleaned: dict[str, str] = {}
        for k, v in self.extra_headers.items():
            if not isinstance(k, str) or not isinstance(v, str):
                raise ValidationError(
                    "http.extra_headers keys and values must be strings."
                )
            cleaned[k] = v
        object.__setattr__(self, "extra_headers", MappingProxyType(cleaned))

    @property
    def kind(self) -> TransportKind:
        return TransportKind.HTTP

    def to_dict(self) -> dict[str, Any]:
        return {
            "callback_url": self.callback_url,
            "extra_headers": dict(self.extra_headers),
            "kind": self.kind.value,
            "signing_secret_ref": self.signing_secret_ref,
            "timeout_seconds": self.timeout_seconds,
        }


TransportSpec: TypeAlias = (
    NoTransport | LocalProcessTransport | SshProcessTransport | HttpTransport
)


def transport_from_dict(data: Mapping[str, Any]) -> TransportSpec:
    kind = TransportKind(str(data.get("kind", "")))
    if kind is TransportKind.NONE:
        return NoTransport()
    if kind is TransportKind.LOCAL_PROCESS:
        return LocalProcessTransport()
    if kind is TransportKind.SSH_PROCESS:
        cred_ref = data.get("credential_ref")
        return SshProcessTransport(
            host=str(data["host"]),
            username=str(data["username"]),
            credential_ref=str(cred_ref) if cred_ref is not None else None,
            port=int(data.get("port", 22)),
            host_key_policy=SshHostKeyPolicy(
                str(data.get("host_key_policy", SshHostKeyPolicy.STRICT.value))
            ),
            known_hosts_path=data.get("known_hosts_path"),
            remote_os=data.get("remote_os", "posix"),
            connect_timeout_seconds=int(data.get("connect_timeout_seconds", 15)),
            server_alive_interval_seconds=int(
                data.get("server_alive_interval_seconds", 15)
            ),
        )
    if kind is TransportKind.HTTP:
        return HttpTransport(
            callback_url=str(data["callback_url"]),
            signing_secret_ref=data.get("signing_secret_ref"),
            timeout_seconds=int(data.get("timeout_seconds", 15)),
            extra_headers=data.get("extra_headers") or {},
        )
    raise ValidationError(f"Unsupported transport kind '{kind}'.")


# ---------------------------------------------------------------------------
# Named Workspace Catalog & Model Catalog Projection
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WorkspaceEntry:
    """Named shared workspace directory registered on a managed execution environment."""

    name: str
    path: str
    description: str = ""
    is_default: bool = False

    def __post_init__(self) -> None:
        if type(self.is_default) is not bool:
            raise ValidationError("workspace.is_default must be a boolean.")
        cleaned_name = require_single_line_name(
            self.name, field_name="workspace.name", max_length=64
        )
        object.__setattr__(self, "name", cleaned_name)
        norm_path = normalize_workspace_path(
            self.path,
            field_name=f"workspace['{cleaned_name}'].path",
            require_posix=False,
        )
        object.__setattr__(self, "path", norm_path)
        cleaned_desc = require_session_description(
            self.description,
            field_name=f"workspace['{cleaned_name}'].description",
            max_length=500,
        )
        object.__setattr__(self, "description", cleaned_desc)

    @property
    def canonical_name_key(self) -> str:
        return self.name.strip().casefold()

    def to_dict(self) -> dict[str, str | bool]:
        return {
            "description": self.description,
            "name": self.name,
            "path": self.path,
            **({"is_default": True} if self.is_default else {}),
        }

    def to_public_dict(self) -> dict[str, str]:
        """Public directory view for Agent callers (exposes name + description, not host path)."""
        return {
            "description": self.description,
            "name": self.name,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WorkspaceEntry:
        if not isinstance(data, Mapping):
            raise ValidationError("workspace entry must be an object.")
        allowed = {"name", "path", "description", "is_default"}
        unknown = set(data.keys()) - allowed
        if unknown:
            raise ValidationError(f"Unknown workspace fields: {sorted(unknown)}.")
        return cls(
            name=str(data.get("name", "")),
            path=str(data.get("path", "")),
            description=str(data.get("description", "") or ""),
            is_default=data.get("is_default", False),
        )


@dataclass(frozen=True)
class ModelEntry:
    """Single model entry in a rebuildable ModelCatalogProjection."""

    model_id: str
    display_name: str
    is_default: bool = False
    resolved_model: str | None = None
    effort_support: Literal["known_set", "unsupported", "unknown"] = "unknown"
    supported_efforts: tuple[str, ...] = ()
    default_effort: str | None = None

    def __post_init__(self) -> None:
        require_identity(self.model_id, field_name="model.model_id", max_length=128)
        require_single_line_name(
            self.display_name, field_name="model.display_name", max_length=255
        )
        if type(self.is_default) is not bool:
            raise ValidationError("model.is_default must be a bool.")
        if self.resolved_model is not None:
            require_identity(
                self.resolved_model, field_name="model.resolved_model", max_length=128
            )
        if self.effort_support not in {"known_set", "unsupported", "unknown"}:
            raise ValidationError(
                "model.effort_support must be 'known_set', 'unsupported', or 'unknown'."
            )
        if not isinstance(self.supported_efforts, tuple):
            raise ValidationError("model.supported_efforts must be a tuple.")
        cleaned_efforts = tuple(
            require_identity(e, field_name="model.supported_efforts[]", max_length=64)
            for e in self.supported_efforts
        )
        object.__setattr__(self, "supported_efforts", cleaned_efforts)
        if self.effort_support == "known_set" and not cleaned_efforts:
            raise ValidationError(
                "model with effort_support='known_set' must provide supported_efforts."
            )
        if self.effort_support != "known_set" and cleaned_efforts:
            raise ValidationError(
                "supported_efforts is only valid when effort_support='known_set'."
            )
        if self.default_effort is not None:
            require_identity(
                self.default_effort, field_name="model.default_effort", max_length=64
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "default_effort": self.default_effort,
            "display_name": self.display_name,
            "effort_support": self.effort_support,
            "is_default": self.is_default,
            "model_id": self.model_id,
            "resolved_model": self.resolved_model,
            "supported_efforts": list(self.supported_efforts),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ModelEntry:
        return cls(
            model_id=str(data["model_id"]),
            display_name=str(data.get("display_name") or data["model_id"]),
            is_default=bool(data.get("is_default", False)),
            resolved_model=data.get("resolved_model"),
            effort_support=data.get("effort_support", "unknown"),
            supported_efforts=tuple(data.get("supported_efforts") or ()),
            default_effort=data.get("default_effort"),
        )


@dataclass(frozen=True)
class ModelCatalogProjection:
    """Rebuildable, provenance-stamped model catalog projection cached on RegisteredAgent."""

    status: Literal["unknown", "ok", "unsupported", "probe_failed"] = "unknown"
    completeness: Literal["authoritative", "hint", "unknown"] = "unknown"
    fetched_at_ms: int | None = None
    refresh_id: str | None = None
    source_agent_version: int | None = None
    source_env_fingerprint: str | None = None
    probe_protocol_version: str | None = None
    models: tuple[ModelEntry, ...] = ()
    error: str | None = None

    def __post_init__(self) -> None:
        if self.status not in {"unknown", "ok", "unsupported", "probe_failed"}:
            raise ValidationError("model_catalog.status is invalid.")
        if self.completeness not in {"authoritative", "hint", "unknown"}:
            raise ValidationError("model_catalog.completeness is invalid.")
        if self.fetched_at_ms is not None:
            require_positive_int(
                self.fetched_at_ms, field_name="model_catalog.fetched_at_ms"
            )
        if self.refresh_id is not None:
            require_identity(
                self.refresh_id, field_name="model_catalog.refresh_id", max_length=64
            )
        if self.source_agent_version is not None:
            require_non_negative_int(
                self.source_agent_version,
                field_name="model_catalog.source_agent_version",
            )
        if self.source_env_fingerprint is not None:
            require_sha256(
                self.source_env_fingerprint,
                field_name="model_catalog.source_env_fingerprint",
            )
        if self.probe_protocol_version is not None:
            require_identity(
                self.probe_protocol_version,
                field_name="model_catalog.probe_protocol_version",
                max_length=64,
            )
        if not isinstance(self.models, tuple):
            raise ValidationError("model_catalog.models must be a tuple.")
        if self.error is not None:
            require_non_empty_text(
                self.error, field_name="model_catalog.error", max_length=1024
            )

    def find_model(self, model_id: str) -> ModelEntry | None:
        for entry in self.models:
            if entry.model_id == model_id:
                return entry
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "completeness": self.completeness,
            "error": self.error,
            "fetched_at_ms": self.fetched_at_ms,
            "models": [m.to_dict() for m in self.models],
            "probe_protocol_version": self.probe_protocol_version,
            "refresh_id": self.refresh_id,
            "source_agent_version": self.source_agent_version,
            "source_env_fingerprint": self.source_env_fingerprint,
            "status": self.status,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> ModelCatalogProjection:
        if not data:
            return cls()
        return cls(
            status=data.get("status", "unknown"),
            completeness=data.get("completeness", "unknown"),
            fetched_at_ms=data.get("fetched_at_ms"),
            refresh_id=data.get("refresh_id"),
            source_agent_version=data.get("source_agent_version"),
            source_env_fingerprint=data.get("source_env_fingerprint"),
            probe_protocol_version=data.get("probe_protocol_version"),
            models=tuple(ModelEntry.from_dict(m) for m in (data.get("models") or ())),
            error=data.get("error"),
        )


# ---------------------------------------------------------------------------
# Environment-only Driver Config (ZERO session fields!)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NoDriverEnvConfig:
    @property
    def driver_kind(self) -> AgentDriverKind:
        return AgentDriverKind.NONE

    def to_dict(self) -> dict[str, Any]:
        return {"driver_kind": self.driver_kind.value}


@dataclass(frozen=True)
class ClaudeCodeEnvConfig:
    backend: str = "cli_stream_json"

    def __post_init__(self) -> None:
        if self.backend not in {"cli_stream_json", "claude_agent_sdk"}:
            raise ValidationError(
                "claude_code.backend must be 'cli_stream_json' or 'claude_agent_sdk'."
            )

    @property
    def driver_kind(self) -> AgentDriverKind:
        return AgentDriverKind.CLAUDE_CODE

    def to_dict(self) -> dict[str, Any]:
        return {"backend": self.backend, "driver_kind": self.driver_kind.value}


@dataclass(frozen=True)
class AntigravityEnvConfig:
    backend: str = "acp_stdio"

    def __post_init__(self) -> None:
        if self.backend != "acp_stdio":
            raise ValidationError("antigravity_cli.backend must be 'acp_stdio'.")

    @property
    def driver_kind(self) -> AgentDriverKind:
        return AgentDriverKind.ANTIGRAVITY_CLI

    def to_dict(self) -> dict[str, Any]:
        return {"backend": self.backend, "driver_kind": self.driver_kind.value}


@dataclass(frozen=True)
class CodexEnvConfig:
    backend: str = "app_server_stdio"

    def __post_init__(self) -> None:
        if self.backend != "app_server_stdio":
            raise ValidationError("codex.backend must be 'app_server_stdio'.")

    @property
    def driver_kind(self) -> AgentDriverKind:
        return AgentDriverKind.CODEX

    def to_dict(self) -> dict[str, Any]:
        return {"backend": self.backend, "driver_kind": self.driver_kind.value}


@dataclass(frozen=True)
class GrokBuildEnvConfig:
    @property
    def driver_kind(self) -> AgentDriverKind:
        return AgentDriverKind.GROK_BUILD

    def to_dict(self) -> dict[str, Any]:
        return {"driver_kind": self.driver_kind.value}


@dataclass(frozen=True)
class OpenCodeEnvConfig:
    backend: str = "acp_stdio"

    def __post_init__(self) -> None:
        if self.backend != "acp_stdio":
            raise ValidationError("opencode.backend must be 'acp_stdio'.")

    @property
    def driver_kind(self) -> AgentDriverKind:
        return AgentDriverKind.OPENCODE

    def to_dict(self) -> dict[str, Any]:
        return {"backend": self.backend, "driver_kind": self.driver_kind.value}


@dataclass(frozen=True)
class HttpPushEnvConfig:
    protocol_version: str = "v1"

    def __post_init__(self) -> None:
        require_identity(self.protocol_version, field_name="http_push.protocol_version")

    @property
    def driver_kind(self) -> AgentDriverKind:
        return AgentDriverKind.HTTP_PUSH

    def to_dict(self) -> dict[str, Any]:
        return {
            "driver_kind": self.driver_kind.value,
            "protocol_version": self.protocol_version,
        }


DriverEnvConfig: TypeAlias = (
    NoDriverEnvConfig
    | ClaudeCodeEnvConfig
    | AntigravityEnvConfig
    | CodexEnvConfig
    | GrokBuildEnvConfig
    | OpenCodeEnvConfig
    | HttpPushEnvConfig
)


def default_driver_env_config(driver_kind: AgentDriverKind) -> DriverEnvConfig:
    if driver_kind is AgentDriverKind.NONE:
        return NoDriverEnvConfig()
    if driver_kind is AgentDriverKind.CLAUDE_CODE:
        return ClaudeCodeEnvConfig()
    if driver_kind is AgentDriverKind.ANTIGRAVITY_CLI:
        return AntigravityEnvConfig()
    if driver_kind is AgentDriverKind.CODEX:
        return CodexEnvConfig()
    if driver_kind is AgentDriverKind.GROK_BUILD:
        return GrokBuildEnvConfig()
    if driver_kind is AgentDriverKind.OPENCODE:
        return OpenCodeEnvConfig()
    if driver_kind is AgentDriverKind.HTTP_PUSH:
        return HttpPushEnvConfig()
    raise ValidationError(f"Unsupported driver_kind '{driver_kind}'.")


def driver_env_config_from_dict(data: Mapping[str, Any]) -> DriverEnvConfig:
    if not isinstance(data, Mapping):
        raise ValidationError("driver_config must be an object.")
    kind = AgentDriverKind(str(data.get("driver_kind", "")))
    if kind is AgentDriverKind.NONE:
        unknown = set(data.keys()) - {"driver_kind"}
        if unknown:
            raise ValidationError(
                f"Unknown none driver_config fields: {sorted(unknown)}."
            )
        return NoDriverEnvConfig()
    if kind is AgentDriverKind.CLAUDE_CODE:
        unknown = set(data.keys()) - {"driver_kind", "backend"}
        if unknown:
            raise ValidationError(
                f"Unknown claude_code driver_config fields: {sorted(unknown)}."
            )
        return ClaudeCodeEnvConfig(backend=str(data.get("backend", "cli_stream_json")))
    if kind is AgentDriverKind.ANTIGRAVITY_CLI:
        unknown = set(data.keys()) - {"driver_kind", "backend"}
        if unknown:
            raise ValidationError(
                f"Unknown antigravity_cli driver_config fields: {sorted(unknown)}."
            )
        return AntigravityEnvConfig(backend=str(data.get("backend", "acp_stdio")))
    if kind is AgentDriverKind.CODEX:
        unknown = set(data.keys()) - {"driver_kind", "backend"}
        if unknown:
            raise ValidationError(
                f"Unknown codex driver_config fields: {sorted(unknown)}."
            )
        return CodexEnvConfig(backend=str(data.get("backend", "app_server_stdio")))
    if kind is AgentDriverKind.GROK_BUILD:
        if set(data) != {"driver_kind"}:
            raise ValidationError("grok_build accepts only driver_kind.")
        return GrokBuildEnvConfig()
    if kind is AgentDriverKind.OPENCODE:
        unknown = set(data.keys()) - {"driver_kind", "backend"}
        if unknown:
            raise ValidationError(
                f"Unknown opencode driver_config fields: {sorted(unknown)}."
            )
        return OpenCodeEnvConfig(backend=str(data.get("backend", "acp_stdio")))
    if kind is AgentDriverKind.HTTP_PUSH:
        unknown = set(data.keys()) - {"driver_kind", "protocol_version"}
        if unknown:
            raise ValidationError(
                f"Unknown http_push driver_config fields: {sorted(unknown)}."
            )
        return HttpPushEnvConfig(
            protocol_version=str(data.get("protocol_version", "v1"))
        )
    raise ValidationError(f"Unsupported driver_kind '{kind}'.")


# ---------------------------------------------------------------------------
# Per-Session Self-Contained Runtime Config (ZERO inheritance!)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EmptySessionRuntimeConfig:
    @property
    def driver_kind(self) -> AgentDriverKind:
        return AgentDriverKind.NONE

    @property
    def permission_mode_value(self) -> str | None:
        return None

    @property
    def effort_value(self) -> str | None:
        return None

    def to_dict(self) -> dict[str, Any]:
        return {}


@dataclass(frozen=True)
class ClaudeSessionRuntimeConfig:
    permission_mode: ClaudePermissionMode | None = None
    effort: str | None = None

    def __post_init__(self) -> None:
        if self.permission_mode is not None and not isinstance(
            self.permission_mode, ClaudePermissionMode
        ):
            raise ValidationError(
                "claude.permission_mode must be a ClaudePermissionMode or None."
            )
        if self.effort is not None:
            require_identity(self.effort, field_name="claude.effort", max_length=64)

    @property
    def driver_kind(self) -> AgentDriverKind:
        return AgentDriverKind.CLAUDE_CODE

    @property
    def permission_mode_value(self) -> str | None:
        return self.permission_mode.value if self.permission_mode is not None else None

    @property
    def effort_value(self) -> str | None:
        return self.effort

    def to_dict(self) -> dict[str, Any]:
        return {
            "driver_kind": self.driver_kind.value,
            "effort": self.effort,
            "permission_mode": (
                self.permission_mode.value if self.permission_mode is not None else None
            ),
        }


@dataclass(frozen=True)
class AntigravitySessionRuntimeConfig:
    mode: AntigravityExecutionMode | None = None
    effort: str | None = None
    sandbox: bool | None = None
    agent_name: str | None = None

    def __post_init__(self) -> None:
        if self.mode is not None and not isinstance(
            self.mode, AntigravityExecutionMode
        ):
            raise ValidationError(
                "antigravity.mode must be an AntigravityExecutionMode or None."
            )
        if self.effort is not None:
            require_identity(
                self.effort, field_name="antigravity.effort", max_length=64
            )
        if self.sandbox is not None and type(self.sandbox) is not bool:
            raise ValidationError("antigravity.sandbox must be a bool or None.")
        if self.agent_name is not None:
            require_identity(self.agent_name, field_name="antigravity.agent_name")

    @property
    def driver_kind(self) -> AgentDriverKind:
        return AgentDriverKind.ANTIGRAVITY_CLI

    @property
    def permission_mode_value(self) -> str | None:
        return self.mode.value if self.mode is not None else None

    @property
    def effort_value(self) -> str | None:
        return self.effort

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent_name": self.agent_name,
            "driver_kind": self.driver_kind.value,
            "effort": self.effort,
            "mode": self.mode.value if self.mode is not None else None,
            "sandbox": self.sandbox,
        }


@dataclass(frozen=True)
class CodexSessionRuntimeConfig:
    approval_policy: CodexApprovalPolicy | None = None
    effort: str | None = None
    sandbox_mode: CodexSandboxMode | None = None

    def __post_init__(self) -> None:
        if self.approval_policy is not None and not isinstance(
            self.approval_policy, CodexApprovalPolicy
        ):
            raise ValidationError(
                "codex.approval_policy must be a CodexApprovalPolicy or None."
            )
        if self.effort is not None:
            require_identity(self.effort, field_name="codex.effort", max_length=64)
        if self.sandbox_mode is not None and not isinstance(
            self.sandbox_mode, CodexSandboxMode
        ):
            raise ValidationError(
                "codex.sandbox_mode must be a CodexSandboxMode or None."
            )

    @property
    def driver_kind(self) -> AgentDriverKind:
        return AgentDriverKind.CODEX

    @property
    def permission_mode_value(self) -> str | None:
        return self.approval_policy.value if self.approval_policy is not None else None

    @property
    def effort_value(self) -> str | None:
        return self.effort

    def to_dict(self) -> dict[str, Any]:
        return {
            "approval_policy": (
                self.approval_policy.value if self.approval_policy is not None else None
            ),
            "driver_kind": self.driver_kind.value,
            "effort": self.effort,
            "sandbox_mode": (
                self.sandbox_mode.value if self.sandbox_mode is not None else None
            ),
        }


@dataclass(frozen=True)
class GrokBuildSessionRuntimeConfig:
    mode: GrokBuildMode | None = None
    effort: str | None = None

    def __post_init__(self) -> None:
        if self.mode is not None and not isinstance(self.mode, GrokBuildMode):
            raise ValidationError("Invalid grok_build.mode.")
        if self.effort is not None:
            require_identity(self.effort, field_name="grok_build.effort", max_length=64)

    @property
    def driver_kind(self) -> AgentDriverKind:
        return AgentDriverKind.GROK_BUILD

    @property
    def permission_mode_value(self) -> str | None:
        return self.mode.value if self.mode is not None else None

    @property
    def effort_value(self) -> str | None:
        return self.effort

    def to_dict(self) -> dict[str, Any]:
        return {
            "driver_kind": self.driver_kind.value,
            "mode": self.permission_mode_value,
            "effort": self.effort,
        }


@dataclass(frozen=True)
class OpenCodeSessionRuntimeConfig:
    mode: OpenCodeExecutionMode | None = None
    effort: str | None = None

    def __post_init__(self) -> None:
        if self.mode is not None and not isinstance(self.mode, OpenCodeExecutionMode):
            raise ValidationError(
                "opencode.mode must be an OpenCodeExecutionMode or None."
            )
        if self.effort is not None:
            require_identity(self.effort, field_name="opencode.effort", max_length=64)

    @property
    def driver_kind(self) -> AgentDriverKind:
        return AgentDriverKind.OPENCODE

    @property
    def permission_mode_value(self) -> str | None:
        return self.mode.value if self.mode is not None else None

    @property
    def effort_value(self) -> str | None:
        return self.effort

    def to_dict(self) -> dict[str, Any]:
        return {
            "driver_kind": self.driver_kind.value,
            "effort": self.effort,
            "mode": self.mode.value if self.mode is not None else None,
        }


SessionRuntimeConfig: TypeAlias = (
    EmptySessionRuntimeConfig
    | ClaudeSessionRuntimeConfig
    | AntigravitySessionRuntimeConfig
    | CodexSessionRuntimeConfig
    | GrokBuildSessionRuntimeConfig
    | OpenCodeSessionRuntimeConfig
)


def session_runtime_config_from_dict(
    *,
    driver_kind: AgentDriverKind,
    data: Mapping[str, Any] | None,
) -> SessionRuntimeConfig:
    raw = dict(data or {})
    if driver_kind in {AgentDriverKind.NONE, AgentDriverKind.HTTP_PUSH}:
        if raw:
            raise ValidationError(
                f"Driver '{driver_kind.value}' does not accept session runtime_config fields."
            )
        return EmptySessionRuntimeConfig()
    if driver_kind is AgentDriverKind.CLAUDE_CODE:
        allowed = {"driver_kind", "permission_mode", "effort"}
        unknown = set(raw.keys()) - allowed
        if unknown:
            raise ValidationError(
                f"Unknown claude_code runtime_config fields: {sorted(unknown)}."
            )
        pm = raw.get("permission_mode")
        pm_enum: ClaudePermissionMode | None = None
        if pm is not None and str(pm).strip() != "":
            try:
                pm_enum = ClaudePermissionMode(pm)
            except ValueError as exc:
                raise ValidationError(
                    f"Invalid claude permission_mode '{pm}'."
                ) from exc
        eff = raw.get("effort")
        return ClaudeSessionRuntimeConfig(
            permission_mode=pm_enum,
            effort=(str(eff).strip() if isinstance(eff, str) and eff.strip() else None),
        )
    if driver_kind is AgentDriverKind.ANTIGRAVITY_CLI:
        allowed = {
            "driver_kind",
            "mode",
            "permission_mode",
            "effort",
            "sandbox",
            "agent_name",
        }
        unknown = set(raw.keys()) - allowed
        if unknown:
            raise ValidationError(
                f"Unknown antigravity_cli runtime_config fields: {sorted(unknown)}."
            )
        if (
            raw.get("mode") is not None
            and raw.get("permission_mode") is not None
            and raw["mode"] != raw["permission_mode"]
        ):
            raise ValidationError("Conflicting 'mode' and 'permission_mode' values.")
        mode_raw = (
            raw.get("mode")
            if raw.get("mode") is not None
            else raw.get("permission_mode")
        )
        mode_enum: AntigravityExecutionMode | None = None
        if mode_raw is not None and str(mode_raw).strip() != "":
            try:
                mode_enum = AntigravityExecutionMode(mode_raw)
            except ValueError as exc:
                raise ValidationError(
                    f"Invalid antigravity mode '{mode_raw}'."
                ) from exc
        eff = raw.get("effort")
        sbx = raw.get("sandbox")
        if sbx is not None and type(sbx) is not bool:
            raise ValidationError("antigravity.sandbox must be a bool or None.")
        aname = raw.get("agent_name")
        return AntigravitySessionRuntimeConfig(
            mode=mode_enum,
            effort=(str(eff).strip() if isinstance(eff, str) and eff.strip() else None),
            sandbox=sbx,
            agent_name=(
                str(aname).strip() if isinstance(aname, str) and aname.strip() else None
            ),
        )
    if driver_kind is AgentDriverKind.CODEX:
        allowed = {
            "driver_kind",
            "approval_policy",
            "permission_mode",
            "effort",
            "sandbox_mode",
        }
        unknown = set(raw.keys()) - allowed
        if unknown:
            raise ValidationError(
                f"Unknown codex runtime_config fields: {sorted(unknown)}."
            )
        if (
            raw.get("approval_policy") is not None
            and raw.get("permission_mode") is not None
            and raw["approval_policy"] != raw["permission_mode"]
        ):
            raise ValidationError(
                "Conflicting 'approval_policy' and 'permission_mode' values."
            )
        ap_raw = (
            raw.get("approval_policy")
            if raw.get("approval_policy") is not None
            else raw.get("permission_mode")
        )
        ap_enum: CodexApprovalPolicy | None = None
        if ap_raw is not None and str(ap_raw).strip() != "":
            try:
                ap_enum = CodexApprovalPolicy(ap_raw)
            except ValueError as exc:
                raise ValidationError(
                    f"Invalid codex approval_policy '{ap_raw}'."
                ) from exc
        sm_raw = raw.get("sandbox_mode")
        sm_enum: CodexSandboxMode | None = None
        if sm_raw is not None and str(sm_raw).strip() != "":
            try:
                sm_enum = CodexSandboxMode(sm_raw)
            except ValueError as exc:
                raise ValidationError(
                    f"Invalid codex sandbox_mode '{sm_raw}'."
                ) from exc
        eff = raw.get("effort")
        return CodexSessionRuntimeConfig(
            approval_policy=ap_enum,
            effort=(str(eff).strip() if isinstance(eff, str) and eff.strip() else None),
            sandbox_mode=sm_enum,
        )
    if driver_kind is AgentDriverKind.GROK_BUILD:
        if (
            set(raw) - {"driver_kind", "mode", "effort"}
            or raw.get("driver_kind", driver_kind.value) != driver_kind.value
        ):
            raise ValidationError("Invalid grok_build runtime_config fields.")
        try:
            mode = GrokBuildMode(raw["mode"]) if raw.get("mode") is not None else None
        except ValueError as exc:
            raise ValidationError("Invalid grok_build mode.") from exc
        return GrokBuildSessionRuntimeConfig(mode=mode, effort=raw.get("effort"))
    if driver_kind is AgentDriverKind.OPENCODE:
        allowed = {"driver_kind", "mode", "permission_mode", "effort"}
        unknown = set(raw.keys()) - allowed
        if unknown:
            raise ValidationError(
                f"Unknown opencode runtime_config fields: {sorted(unknown)}."
            )
        if (
            raw.get("mode") is not None
            and raw.get("permission_mode") is not None
            and raw["mode"] != raw["permission_mode"]
        ):
            raise ValidationError("Conflicting 'mode' and 'permission_mode' values.")
        mode_raw = (
            raw.get("mode")
            if raw.get("mode") is not None
            else raw.get("permission_mode")
        )
        oc_mode: OpenCodeExecutionMode | None = None
        if mode_raw is not None and str(mode_raw).strip() != "":
            try:
                oc_mode = OpenCodeExecutionMode(mode_raw)
            except ValueError as exc:
                raise ValidationError(f"Invalid opencode mode '{mode_raw}'.") from exc
        eff = raw.get("effort")
        return OpenCodeSessionRuntimeConfig(
            mode=oc_mode,
            effort=(str(eff).strip() if isinstance(eff, str) and eff.strip() else None),
        )
    raise ValidationError(f"Unsupported driver_kind '{driver_kind}'.")


# ---------------------------------------------------------------------------
# RegisteredAgent (Execution Environment)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RegisteredAgent:
    """Registered software & execution environment owning shared named workspaces and live capacity."""

    agent_id: int
    name: str
    description: str
    status: AgentStatus
    wakeup_mode: AgentWakeupMode
    transport: TransportSpec
    driver_config: DriverEnvConfig
    version: int
    created_at_ms: int
    updated_at_ms: int
    launch_spec: ProcessLaunchSpec | None = None
    mcp_callback: McpCallbackSpec | None = None
    workspaces: tuple[WorkspaceEntry, ...] = ()
    workspaces_version: int = 0
    allowed_permission_modes: frozenset[str] = frozenset()
    default_model: str | None = None
    max_live_sessions: int | None = DEFAULT_MAX_LIVE_SESSIONS
    model_catalog: ModelCatalogProjection = ModelCatalogProjection()

    def __post_init__(self) -> None:
        require_positive_int(self.agent_id, field_name="agent_id")
        require_single_line_name(self.name, field_name="agent.name", max_length=128)
        if not isinstance(self.description, str) or "\x00" in self.description:
            raise ValidationError("agent.description must be a valid string.")
        if not isinstance(self.status, AgentStatus):
            raise ValidationError("agent.status must be an AgentStatus.")
        if not isinstance(self.wakeup_mode, AgentWakeupMode):
            raise ValidationError("agent.wakeup_mode must be an AgentWakeupMode.")
        require_non_negative_int(self.version, field_name="version")
        require_non_negative_int(
            self.workspaces_version, field_name="workspaces_version"
        )
        require_positive_int(self.created_at_ms, field_name="created_at_ms")
        require_positive_int(self.updated_at_ms, field_name="updated_at_ms")
        if self.updated_at_ms < self.created_at_ms:
            raise ValidationError("updated_at_ms must be >= created_at_ms.")
        if not isinstance(self.workspaces, tuple):
            raise ValidationError("agent.workspaces must be a tuple of WorkspaceEntry.")
        if not isinstance(self.allowed_permission_modes, frozenset):
            raise ValidationError(
                "agent.allowed_permission_modes must be a frozenset[str]."
            )
        if not isinstance(self.model_catalog, ModelCatalogProjection):
            raise ValidationError(
                "agent.model_catalog must be a ModelCatalogProjection."
            )

        dk = self.driver_config.driver_kind
        tk = self.transport.kind

        if self.wakeup_mode is AgentWakeupMode.PULL_ONLY:
            if dk is not AgentDriverKind.NONE or tk is not TransportKind.NONE:
                raise ValidationError(
                    "pull_only agent must use driver_kind='none' and transport_kind='none'."
                )
            if self.launch_spec is not None or self.mcp_callback is not None:
                raise ValidationError(
                    "pull_only agent must not specify launch_spec or mcp_callback."
                )
            if (
                self.workspaces
                or self.allowed_permission_modes
                or self.default_model is not None
            ):
                raise ValidationError(
                    "pull_only agent must not set workspaces, allowed_permission_modes, or default_model."
                )
            if type(self.max_live_sessions) is not int or not (
                1 <= self.max_live_sessions <= MAX_LIVE_SESSIONS_LIMIT
            ):
                raise ValidationError(
                    f"pull_only agent requires max_live_sessions between 1 and {MAX_LIVE_SESSIONS_LIMIT}."
                )
        elif self.wakeup_mode is AgentWakeupMode.HTTP_PUSH:
            if dk is not AgentDriverKind.HTTP_PUSH or tk is not TransportKind.HTTP:
                raise ValidationError(
                    "http_push agent must use driver_kind='http_push' and transport_kind='http'."
                )
            if self.launch_spec is not None or self.mcp_callback is not None:
                raise ValidationError(
                    "http_push agent must not specify launch_spec or mcp_callback."
                )
            if (
                self.workspaces
                or self.allowed_permission_modes
                or self.default_model is not None
            ):
                raise ValidationError(
                    "http_push agent must not set workspaces, allowed_permission_modes, or default_model."
                )
            if self.max_live_sessions is not None:
                raise ValidationError(
                    "http_push agent must have max_live_sessions=None."
                )
        elif self.wakeup_mode is AgentWakeupMode.SDK_DRIVER:
            if dk not in {
                AgentDriverKind.CLAUDE_CODE,
                AgentDriverKind.ANTIGRAVITY_CLI,
                AgentDriverKind.CODEX,
                AgentDriverKind.OPENCODE,
                AgentDriverKind.GROK_BUILD,
            }:
                raise ValidationError(
                    "sdk_driver agent requires claude_code, antigravity_cli, codex, opencode, or grok_build driver."
                )
            if tk not in {TransportKind.LOCAL_PROCESS, TransportKind.SSH_PROCESS}:
                raise ValidationError(
                    "sdk_driver agent requires local_process or ssh_process transport."
                )
            if self.launch_spec is None or not isinstance(
                self.launch_spec, ProcessLaunchSpec
            ):
                raise ValidationError(
                    "sdk_driver agent requires a structured launch_spec."
                )
            if self.mcp_callback is None or not isinstance(
                self.mcp_callback, McpCallbackSpec
            ):
                raise ValidationError(
                    "sdk_driver agent requires an explicit mcp_callback specification."
                )
            if type(self.max_live_sessions) is not int or not (
                1 <= self.max_live_sessions <= MAX_LIVE_SESSIONS_LIMIT
            ):
                raise ValidationError(
                    f"sdk_driver agent requires max_live_sessions between 1 and {MAX_LIVE_SESSIONS_LIMIT}."
                )
            if self.default_model is not None:
                cleaned_dm = require_identity(
                    self.default_model, field_name="agent.default_model", max_length=128
                )
                object.__setattr__(self, "default_model", cleaned_dm)

            valid_modes = DRIVER_ALL_PERMISSION_MODES[dk]
            invalid_modes = self.allowed_permission_modes - valid_modes
            if invalid_modes:
                raise ValidationError(
                    f"Invalid allowed_permission_modes for driver '{dk.value}': {sorted(invalid_modes)}."
                )

            if len(self.workspaces) > MAX_WORKSPACES_PER_AGENT:
                raise ValidationError(
                    f"agent.workspaces cannot exceed {MAX_WORKSPACES_PER_AGENT} entries."
                )
            is_posix = tk is TransportKind.SSH_PROCESS
            seen_names: set[str] = set()
            normalized_ws: list[WorkspaceEntry] = []
            has_default = False
            for entry in self.workspaces:
                if not isinstance(entry, WorkspaceEntry):
                    raise ValidationError(
                        "agent.workspaces must contain WorkspaceEntry instances."
                    )
                if entry.is_default:
                    if has_default:
                        raise ValidationError("Only one workspace can be the default.")
                    has_default = True
                ckey = entry.canonical_name_key
                if ckey in seen_names:
                    raise ValidationError(
                        f"Duplicate workspace name '{entry.name}' in agent.workspaces."
                    )
                seen_names.add(ckey)
                norm_p = normalize_workspace_path(
                    entry.path,
                    field_name=f"workspace['{entry.name}'].path",
                    require_posix=is_posix,
                )
                normalized_ws.append(
                    WorkspaceEntry(
                        name=entry.name,
                        path=norm_p,
                        description=entry.description,
                        is_default=entry.is_default,
                    )
                )
            object.__setattr__(self, "workspaces", tuple(normalized_ws))

            validate_launch_spec_reserved_flags(
                driver_kind=dk, launch_spec=self.launch_spec
            )

            if tk is TransportKind.LOCAL_PROCESS:
                if self.mcp_callback.mode not in {
                    McpCallbackMode.SERVICE_DEFAULT,
                    McpCallbackMode.DIRECT_URL,
                }:
                    raise ValidationError(
                        "local_process agent mcp_callback.mode must be 'service_default' or 'direct_url'."
                    )
            else:
                if self.mcp_callback.mode not in {
                    McpCallbackMode.SSH_REVERSE_TUNNEL,
                    McpCallbackMode.DIRECT_URL,
                }:
                    raise ValidationError(
                        "ssh_process agent mcp_callback.mode must be 'ssh_reverse_tunnel' or 'direct_url' (service_default is forbidden)."
                    )
                if self.mcp_callback.mode is McpCallbackMode.DIRECT_URL:
                    assert self.mcp_callback.direct_url is not None
                    if is_loopback_host(
                        extract_url_hostname(self.mcp_callback.direct_url)
                    ):
                        raise ValidationError(
                            "ssh_process direct_url must not point to a loopback address; use mode='ssh_reverse_tunnel' instead."
                        )

    @property
    def driver_kind(self) -> AgentDriverKind:
        return self.driver_config.driver_kind

    @property
    def transport_kind(self) -> TransportKind:
        return self.transport.kind

    @property
    def default_workspace(self) -> WorkspaceEntry | None:
        if len(self.workspaces) == 1:
            return self.workspaces[0]
        return next((entry for entry in self.workspaces if entry.is_default), None)

    @property
    def workspace_selection_mode(
        self,
    ) -> Literal[
        "explicit_default", "sole_workspace", "needs_selection", "no_registered"
    ]:
        default = self.default_workspace
        if default:
            return "explicit_default" if default.is_default else "sole_workspace"
        return "needs_selection" if self.workspaces else "no_registered"

    def workspace_choices(self) -> dict[str, Any]:
        """The execution host owns path syntax. Only registered public names leave this boundary."""
        default = self.default_workspace
        return {
            "host_path_style": "posix"
            if self.transport_kind is TransportKind.SSH_PROCESS or os.name == "posix"
            else "windows",
            "workspace_selection_mode": self.workspace_selection_mode,
            "workspaces_version": self.workspaces_version,
            "default_workspace": default.name if default else None,
            "workspaces": [w.to_public_dict() for w in self.workspaces],
        }

    def require_default_workspace(self) -> WorkspaceEntry:
        default = self.default_workspace
        if default is not None:
            return default
        if not self.workspaces:
            raise ValidationError(
                "No registered workspace. Specify an absolute path for approval or request add_workspace.",
                details=self.workspace_choices(),
            )
        raise ValidationError(
            "Multiple workspaces have no default. Choose a workspace by name or path.",
            details=self.workspace_choices(),
        )

    def find_workspace(self, name: str) -> WorkspaceEntry | None:
        key = name.strip().casefold()
        for entry in self.workspaces:
            if entry.canonical_name_key == key:
                return entry
        return None

    def allows_native_default_permission_mode(self) -> bool:
        """Whether omitting `permission_mode` (`None` = follow native CLI default) is permitted by `allowed_permission_modes`."""
        if not self.allowed_permission_modes:
            return True
        baseline = DRIVER_NATIVE_BASELINE_PERMISSION_MODE.get(self.driver_kind)
        if baseline is None:
            return True
        return baseline in self.allowed_permission_modes

    def permission_mode_required(self) -> bool:
        return (
            bool(self.allowed_permission_modes)
            and not self.allows_native_default_permission_mode()
        )

    def native_conversation_namespace(self) -> str:
        """Canonical runtime-host + driver namespace for globally unique external conversation binding."""
        if self.wakeup_mode is AgentWakeupMode.SDK_DRIVER:
            if isinstance(self.transport, SshProcessTransport):
                return (
                    f"ssh:{self.driver_kind.value}:"
                    f"{self.transport.username}@{self.transport.host.strip().lower()}:{self.transport.port}"
                )
            return f"local:{self.driver_kind.value}"
        if self.wakeup_mode is AgentWakeupMode.HTTP_PUSH:
            return f"http:{self.agent_id}"
        return f"pull:{self.agent_id}"

    def runtime_environment_fingerprint(self) -> str:
        """Deterministic identity of execution host/store environment immutable while bound sessions exist."""
        payload: dict[str, Any] = {
            "driver_config": self.driver_config.to_dict(),
            "driver_kind": self.driver_kind.value,
            "namespace": self.native_conversation_namespace(),
            "transport_kind": self.transport_kind.value,
            "wakeup_mode": self.wakeup_mode.value,
        }
        if isinstance(self.transport, SshProcessTransport):
            payload["ssh_target"] = {
                "host": self.transport.host.strip().lower(),
                "port": self.transport.port,
                "remote_os": self.transport.remote_os,
                "username": self.transport.username,
            }
        return canonical_sha256(payload)

    def catalog_source_fingerprint(
        self, *, resolved_secret_env: Mapping[str, str] | None = None
    ) -> str:
        """CAS provenance digest preventing stale model_catalog probe writebacks across env edits."""
        return canonical_sha256(
            {
                "driver_config": self.driver_config.to_dict(),
                "driver_kind": self.driver_kind.value,
                "launch_spec": (
                    self.launch_spec.to_dict() if self.launch_spec is not None else None
                ),
                "secret_env_sha256": (
                    canonical_sha256(dict(resolved_secret_env))
                    if resolved_secret_env
                    else None
                ),
                "transport": self.transport.to_dict(),
            }
        )


# ---------------------------------------------------------------------------
# AgentSession
# ---------------------------------------------------------------------------


class AgentSessionStatus(str, Enum):
    ACTIVE = "active"
    CLOSED = "closed"


class SessionBindingStatus(str, Enum):
    UNBOUND = "unbound"
    BOUND = "bound"
    CLOSED = "closed"


class EnrollmentIdentityKind(str, Enum):
    """Authoritative identity lifecycle kind for auto-enrolled AgentSessions."""

    EPHEMERAL = "ephemeral"
    CONVERSATION = "conversation"
    PERSISTENT = "persistent"
    WORKSPACE = "workspace"


class ModelCatalogMatch(str, Enum):
    MATCHED = "matched"
    UNVERIFIED = "unverified"
    NOT_APPLICABLE = "not_applicable"


def canonical_native_id(namespace: str, external_session_id: str) -> str:
    from multi_agent_mcp.domain.identity_canonical import (
        normalize_native_conversation_id,
    )

    driver = namespace.partition(":")[2].partition(":")[0]
    return normalize_native_conversation_id(
        driver, require_identity(external_session_id, field_name="external_session_id")
    )


def make_active_external_binding_key(namespace: str, external_session_id: str) -> str:
    cleaned_ns = require_identity(namespace, field_name="native_conversation_namespace")
    cleaned_ext = canonical_native_id(cleaned_ns, external_session_id)
    return f"{cleaned_ns}:{cleaned_ext}"


def normalize_session_workspaces_for_agent(
    *,
    agent: RegisteredAgent,
    workspace_root: str | None,
    additional_workspaces: tuple[str, ...] | list[str] | None,
) -> tuple[str | None, tuple[str, ...]]:
    """Pure domain validation & normalization of AgentSession workspace fields against parent RegisteredAgent."""
    raw_extra = tuple(additional_workspaces) if additional_workspaces else ()
    if agent.wakeup_mode is AgentWakeupMode.PULL_ONLY:
        if raw_extra:
            raise ValidationError(
                "Only sdk_driver sessions may specify additional_workspaces."
            )
        if workspace_root is None or (
            isinstance(workspace_root, str) and not workspace_root.strip()
        ):
            return None, ()
        return (
            normalize_workspace_path(
                workspace_root, field_name="workspace_root", require_posix=False
            ),
            (),
        )

    if agent.wakeup_mode is AgentWakeupMode.HTTP_PUSH:
        if workspace_root is not None:
            raise ValidationError("http_push sessions must not specify workspace_root.")
        if raw_extra:
            raise ValidationError(
                "Only sdk_driver sessions may specify additional_workspaces."
            )
        return None, ()

    if workspace_root is None or (
        isinstance(workspace_root, str) and not workspace_root.strip()
    ):
        raise ValidationError(
            "sdk_driver AgentSession requires a non-empty absolute workspace_root."
        )
    is_posix = agent.transport_kind is TransportKind.SSH_PROCESS
    norm_primary = normalize_workspace_path(
        workspace_root, field_name="workspace_root", require_posix=is_posix
    )
    if not raw_extra:
        return norm_primary, ()

    if agent.driver_kind not in DRIVER_SUPPORTS_ADDITIONAL_WORKSPACES:
        raise ValidationError(
            f"Driver '{agent.driver_kind.value}' does not support additional_workspaces (--add-dir)."
        )
    if len(raw_extra) > MAX_ADDITIONAL_WORKSPACES:
        raise ValidationError(
            f"additional_workspaces cannot exceed {MAX_ADDITIONAL_WORKSPACES} directories."
        )

    primary_key = workspace_path_compare_key(norm_primary, is_posix=is_posix)
    seen_keys: set[str] = {primary_key}
    norm_extras: list[str] = []
    for idx, entry in enumerate(raw_extra):
        norm_entry = normalize_workspace_path(
            entry,
            field_name=f"additional_workspaces[{idx}]",
            require_posix=is_posix,
        )
        ckey = workspace_path_compare_key(norm_entry, is_posix=is_posix)
        if ckey == primary_key:
            raise ValidationError(
                f"additional_workspaces[{idx}] ('{norm_entry}') duplicates primary workspace_root."
            )
        if ckey in seen_keys:
            raise ValidationError(
                f"additional_workspaces[{idx}] ('{norm_entry}') is duplicated."
            )
        seen_keys.add(ckey)
        norm_extras.append(norm_entry)
    return norm_primary, tuple(norm_extras)


@dataclass(frozen=True)
class AgentSession:
    """First-class collaborating entity owning its lifecycle, workspace, self-contained runtime config, and native binding."""

    session_id: int
    agent_id: int
    name: str
    description: str
    discoverable: bool
    status: AgentSessionStatus
    binding_status: SessionBindingStatus
    external_session_id: str | None
    workspace_root: str | None
    version: int
    created_at_ms: int
    updated_at_ms: int
    additional_workspaces: tuple[str, ...] = ()
    model: str | None = None
    model_catalog_match: ModelCatalogMatch = ModelCatalogMatch.NOT_APPLICABLE
    model_verified_refresh_id: str | None = None
    runtime_config: SessionRuntimeConfig = EmptySessionRuntimeConfig()
    config_version: int = 0
    enrollment_id: str | None = None
    resume_secret_sha256: str | None = None
    active_lease_id: str | None = None
    active_lease_expires_at_ms: int | None = None
    active_bridge_instance_id: str | None = None
    last_enroll_request_id: str | None = None
    enrollment_identity_kind: EnrollmentIdentityKind | None = None
    enrollment_conversation_key_sha256: str | None = None
    pending_enroll_claim_sha256: str | None = None
    pending_enroll_claim_expires_at_ms: int | None = None
    initial_prompt: str = field(default="", repr=False)
    presented_identity_sha256: str | None = None

    def __post_init__(self) -> None:
        require_positive_int(self.session_id, field_name="session_id")
        require_positive_int(self.agent_id, field_name="agent_id")
        require_single_line_name(self.name, field_name="session.name", max_length=128)
        require_session_description(
            self.description, field_name="role_description", max_length=512
        )
        require_prompt_text(self.initial_prompt, field_name="initial_prompt")
        if self.presented_identity_sha256 is not None:
            require_sha256(
                self.presented_identity_sha256, field_name="presented_identity_sha256"
            )
        if type(self.discoverable) is not bool:
            raise ValidationError("session.discoverable must be a bool.")
        if not isinstance(self.status, AgentSessionStatus):
            raise ValidationError("session.status must be an AgentSessionStatus.")
        if not isinstance(self.binding_status, SessionBindingStatus):
            raise ValidationError(
                "session.binding_status must be a SessionBindingStatus."
            )
        if self.external_session_id is not None:
            require_identity(self.external_session_id, field_name="external_session_id")

        norm_primary: str | None = None
        if self.workspace_root is not None:
            norm_primary = normalize_workspace_path(
                self.workspace_root, field_name="workspace_root", require_posix=False
            )
            object.__setattr__(self, "workspace_root", norm_primary)
        if not isinstance(self.additional_workspaces, tuple):
            raise ValidationError("additional_workspaces must be a tuple of strings.")
        if self.additional_workspaces:
            if norm_primary is None:
                raise ValidationError(
                    "additional_workspaces cannot be set when workspace_root is None."
                )
            if len(self.additional_workspaces) > MAX_ADDITIONAL_WORKSPACES:
                raise ValidationError(
                    f"additional_workspaces cannot exceed {MAX_ADDITIONAL_WORKSPACES} directories."
                )
            primary_key = workspace_path_compare_key(norm_primary, is_posix=False)
            seen_keys: set[str] = {primary_key}
            cleaned_extras: list[str] = []
            for idx, entry in enumerate(self.additional_workspaces):
                norm_entry = normalize_workspace_path(
                    entry,
                    field_name=f"additional_workspaces[{idx}]",
                    require_posix=False,
                )
                ckey = workspace_path_compare_key(norm_entry, is_posix=False)
                if ckey == primary_key:
                    raise ValidationError(
                        f"additional_workspaces[{idx}] ('{norm_entry}') duplicates primary workspace_root."
                    )
                if ckey in seen_keys:
                    raise ValidationError(
                        f"additional_workspaces[{idx}] ('{norm_entry}') is duplicated."
                    )
                seen_keys.add(ckey)
                cleaned_extras.append(norm_entry)
            object.__setattr__(self, "additional_workspaces", tuple(cleaned_extras))

        if self.model is not None:
            cleaned_model = require_identity(
                self.model, field_name="session.model", max_length=128
            )
            object.__setattr__(self, "model", cleaned_model)
        if not isinstance(self.model_catalog_match, ModelCatalogMatch):
            raise ValidationError(
                "session.model_catalog_match must be a ModelCatalogMatch."
            )
        if self.model_verified_refresh_id is not None:
            require_identity(
                self.model_verified_refresh_id,
                field_name="session.model_verified_refresh_id",
                max_length=64,
            )
        require_non_negative_int(self.config_version, field_name="config_version")
        require_non_negative_int(self.version, field_name="version")
        require_positive_int(self.created_at_ms, field_name="created_at_ms")
        require_positive_int(self.updated_at_ms, field_name="updated_at_ms")
        if self.updated_at_ms < self.created_at_ms:
            raise ValidationError("updated_at_ms must be >= created_at_ms.")

        if self.binding_status is SessionBindingStatus.UNBOUND:
            if self.external_session_id is not None:
                raise ValidationError(
                    "unbound session must have external_session_id=None."
                )
        elif self.binding_status is SessionBindingStatus.BOUND:
            if self.external_session_id is None:
                raise ValidationError(
                    "bound session requires non-empty external_session_id."
                )
        if self.status is AgentSessionStatus.CLOSED and (
            self.binding_status is not SessionBindingStatus.CLOSED
        ):
            raise ValidationError("closed session must have binding_status='closed'.")

        if self.enrollment_id is not None:
            require_identity(
                self.enrollment_id, field_name="session.enrollment_id", max_length=64
            )
        if self.resume_secret_sha256 is not None:
            require_sha256(
                self.resume_secret_sha256, field_name="session.resume_secret_sha256"
            )
            if self.enrollment_id is None:
                raise ValidationError("resume_secret_sha256 requires enrollment_id.")
        if self.active_lease_id is not None:
            require_identity(
                self.active_lease_id,
                field_name="session.active_lease_id",
                max_length=64,
            )
            if self.active_lease_expires_at_ms is None:
                raise ValidationError(
                    "active_lease_id requires active_lease_expires_at_ms."
                )
            require_positive_int(
                self.active_lease_expires_at_ms,
                field_name="session.active_lease_expires_at_ms",
            )
        elif self.active_lease_expires_at_ms is not None:
            raise ValidationError(
                "active_lease_expires_at_ms requires active_lease_id."
            )
        if self.active_bridge_instance_id is not None:
            require_identity(
                self.active_bridge_instance_id,
                field_name="session.active_bridge_instance_id",
                max_length=64,
            )
        if self.last_enroll_request_id is not None:
            require_identity(
                self.last_enroll_request_id,
                field_name="session.last_enroll_request_id",
                max_length=64,
            )
        if self.enrollment_id is None:
            if (
                self.enrollment_identity_kind is not None
                or self.enrollment_conversation_key_sha256 is not None
                or self.pending_enroll_claim_sha256 is not None
                or self.pending_enroll_claim_expires_at_ms is not None
            ):
                raise ValidationError(
                    "Non-enrolled AgentSession must not set enrollment_identity_kind, enrollment_conversation_key_sha256, or pending_enroll_claim fields."
                )
        else:
            if not isinstance(self.enrollment_identity_kind, EnrollmentIdentityKind):
                raise ValidationError(
                    "Enrolled AgentSession requires a valid enrollment_identity_kind."
                )
            if self.enrollment_identity_kind is EnrollmentIdentityKind.EPHEMERAL:
                if self.enrollment_conversation_key_sha256 is not None:
                    raise ValidationError(
                        "Ephemeral AgentSession must have enrollment_conversation_key_sha256=None."
                    )
            else:
                if self.enrollment_conversation_key_sha256 is None:
                    raise ValidationError(
                        f"AgentSession with enrollment_identity_kind='{self.enrollment_identity_kind.value}' requires enrollment_conversation_key_sha256."
                    )
                require_sha256(
                    self.enrollment_conversation_key_sha256,
                    field_name="session.enrollment_conversation_key_sha256",
                )
        if (self.pending_enroll_claim_sha256 is None) != (
            self.pending_enroll_claim_expires_at_ms is None
        ):
            raise ValidationError(
                "pending_enroll_claim_sha256 and pending_enroll_claim_expires_at_ms must either both be set or both be None."
            )
        if self.pending_enroll_claim_sha256 is not None:
            require_sha256(
                self.pending_enroll_claim_sha256,
                field_name="session.pending_enroll_claim_sha256",
            )
            require_positive_int(
                self.pending_enroll_claim_expires_at_ms,
                field_name="session.pending_enroll_claim_expires_at_ms",
            )

    @property
    def principal(self) -> Principal:
        return Principal.agent_session(self.session_id)

    def active_external_binding_key_for(self, agent: RegisteredAgent) -> str | None:
        """Compute globally unique active binding key scoped by parent agent runtime namespace."""
        if (
            self.status is AgentSessionStatus.ACTIVE
            and self.binding_status is SessionBindingStatus.BOUND
            and self.external_session_id is not None
        ):
            return make_active_external_binding_key(
                agent.native_conversation_namespace(), self.external_session_id
            )
        return None
