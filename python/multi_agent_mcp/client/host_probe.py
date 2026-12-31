"""Presence-only host diagnostics. Executing hooks belongs to starlink-bridge."""

from __future__ import annotations

import hashlib
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any


def default_correlation_dir() -> Path:
    if os.name == "nt":
        base = Path(
            os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")
        )
        return base / "MultiAgentMCP" / "tool_use_correlations"
    xdg = os.environ.get("XDG_STATE_HOME")
    if xdg:
        return Path(xdg) / "multi-agent-mcp" / "tool_use_correlations"
    return (
        Path.home() / ".local" / "state" / "multi-agent-mcp" / "tool_use_correlations"
    )


_SAFE_ENV_PRESENCE_KEYS: tuple[str, ...] = (
    "CLAUDE_CODE_SESSION_ID",
    "CODEX_THREAD_ID",
    "CODEX_SESSION_ID",
    "ANTIGRAVITY_CONVERSATION_ID",
    "ANTIGRAVITY_ROOT_CONVERSATION_ID",
)
_SAFE_META_KEYS: frozenset[str] = frozenset(
    {"threadId", "sessionId", "windowId", "callId", "claudecode/toolUseId"}
)


def probe_host_diagnostics(
    *,
    raw_env: Mapping[str, str] | None = None,
    sample_meta: Mapping[str, Any] | None = None,
    expected_hook_tool_use_id: str | None = None,
    correlation_dir: Path | None = None,
) -> dict[str, Any]:
    """Privacy-safe host identity capability probe (NEVER emits raw env values, secrets, or raw `_meta` values)."""
    env_map = raw_env if raw_env is not None else os.environ
    env_presence = {
        key: bool((env_map.get(key) or "").strip()) for key in _SAFE_ENV_PRESENCE_KEYS
    }
    meta_observed = isinstance(sample_meta, Mapping)
    meta_map = sample_meta if meta_observed else {}
    observed_allowed_meta_keys = sorted(
        k for k in meta_map.keys() if isinstance(k, str) and k in _SAFE_META_KEYS
    )
    meta_thread_present = bool(str(meta_map.get("threadId") or "").strip())
    meta_claude_tuid = str(meta_map.get("claudecode/toolUseId") or "").strip()
    meta_claude_tuid_present = bool(meta_claude_tuid)

    tuid_matched: bool | None = None
    if expected_hook_tool_use_id is not None and meta_claude_tuid:
        tuid_matched = (
            hashlib.sha256(
                expected_hook_tool_use_id.strip().encode("utf-8")
            ).hexdigest()
            == hashlib.sha256(meta_claude_tuid.encode("utf-8")).hexdigest()
        )

    corr_dir = correlation_dir or default_correlation_dir()
    if meta_thread_present:
        recommended_source = "meta-thread-id"
        recommended_mode = "conversation"
    elif meta_claude_tuid_present:
        recommended_source = "claude-tool-hook"
        recommended_mode = "conversation"
    elif env_presence["CLAUDE_CODE_SESSION_ID"]:
        recommended_source = "env"
        recommended_mode = "conversation"
    else:
        recommended_source = "explicit_shared_or_ephemeral"
        recommended_mode = "persistent_or_ephemeral"

    return {
        "correlation_dir_exists": corr_dir.exists(),
        "env_presence": env_presence,
        "hook_tool_use_id_matched": tuid_matched,
        "meta_claude_tool_use_id_present": meta_claude_tuid_present,
        "meta_observed": meta_observed,
        "meta_thread_id_present": meta_thread_present,
        "observed_allowed_meta_keys": observed_allowed_meta_keys,
        "platform": sys.platform,
        "probe_scope": "mcp_request_observed" if meta_observed else "cli_env_only",
        "recommended_conversation_source": recommended_source,
        "recommended_session_mode": recommended_mode,
    }
