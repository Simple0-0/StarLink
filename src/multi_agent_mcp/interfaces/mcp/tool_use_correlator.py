"""Exact per-call `tool_use_id` Hook correlator (Claude Code `PreToolUse` <-> `_meta['claudecode/toolUseId']`) and privacy-safe host probe.

Design invariants:
- Sticky conflict preservation: once conflicting `session_id`s are recorded for the same `tool_use_id`
  within TTL (`A -> B -> B`), `ambiguous=True` persists until consumed or expired;
- 64 deterministic sharded stable lock files (`shard_00.lock`..`shard_63.lock`, never unlinked) eliminate
  all lock-file-unlink races across concurrent hook & bridge processes while bounding disk footprint;
- Consume explicitly verifies `host_namespace`, `tool_use_id`, `tool_name_suffix`, `ambiguous`, and TTL;
- `probe_host_diagnostics` reports explicit `probe_scope` (`"mcp_request_observed"` vs `"cli_env_only"`).
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from multi_agent_mcp.client.enrollment_client import exclusive_file_lock

_CORRELATION_VERSION = 1
_DEFAULT_TTL_SECONDS = 60.0
_PRUNE_AGE_SECONDS = 300.0
_LOCK_SHARD_COUNT = 64


class ToolUseCorrelationError(RuntimeError):
    """Fail-closed error when exact `tool_use_id` correlation is missing, expired, mismatched, or ambiguous."""

    def __init__(
        self, message: str, *, code: str = "host_identity_unavailable"
    ) -> None:
        self.code = code
        super().__init__(message)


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


def extract_tool_name_suffix(raw_tool_name: str) -> str:
    """Normalize namespaced MCP hook tool names (e.g. `mcp__multi_agent_mcp__message_send` -> `message_send`)."""
    cleaned = raw_tool_name.strip()
    if "__" in cleaned:
        return cleaned.rsplit("__", 1)[-1].strip()
    return cleaned


class ToolUseCorrelator:
    """Protected one-time `tool_use_id -> session_id` store with 64-shard stable locks and sticky ambiguity."""

    def __init__(self, *, correlation_dir: Path | None = None) -> None:
        self._dir = correlation_dir or default_correlation_dir()

    @property
    def correlation_dir(self) -> Path:
        return self._dir

    def _paths_for(self, *, host_namespace: str, tool_use_id: str) -> tuple[Path, Path]:
        digest = hashlib.sha256(
            f"{host_namespace}\x00{tool_use_id}".encode("utf-8")
        ).hexdigest()[:32]
        shard_idx = int(digest[:4], 16) % _LOCK_SHARD_COUNT
        return (
            self._dir / f"tu_{digest}.corr.json",
            self._dir / f"shard_{shard_idx:02d}.lock",
        )

    def _prune_expired_best_effort(self, *, now_ms_val: int) -> None:
        if not self._dir.exists():
            return
        cutoff_ms = now_ms_val - int(_PRUNE_AGE_SECONDS * 1000)
        pruned = 0
        try:
            for entry in self._dir.iterdir():
                if pruned >= 20:
                    break
                if not entry.name.endswith(".corr.json"):
                    continue
                try:
                    if int(entry.stat().st_mtime * 1000) < cutoff_ms:
                        entry.unlink(missing_ok=True)
                        pruned += 1
                except OSError:
                    pass
        except OSError:
            pass

    def record_pre_tool_use(
        self,
        *,
        tool_use_id: str,
        session_id: str,
        tool_name: str,
        host_namespace: str = "claude_code",
        ttl_seconds: float = _DEFAULT_TTL_SECONDS,
    ) -> Path:
        cleaned_tuid = tool_use_id.strip()
        cleaned_sid = session_id.strip()
        suffix = extract_tool_name_suffix(tool_name)
        if not cleaned_tuid or not cleaned_sid or not suffix:
            raise ToolUseCorrelationError(
                "PreToolUse hook payload requires non-empty tool_use_id, session_id, and tool_name."
            )
        corr_path, lock_path = self._paths_for(
            host_namespace=host_namespace, tool_use_id=cleaned_tuid
        )
        now_ms_val = int(time.time() * 1000)
        expires_at_ms = now_ms_val + int(max(5.0, float(ttl_seconds)) * 1000)

        with exclusive_file_lock(lock_path):
            ambiguous = False
            if corr_path.exists():
                try:
                    prev = json.loads(corr_path.read_text(encoding="utf-8"))
                    if (
                        isinstance(prev, dict)
                        and int(prev.get("expires_at_ms") or 0) >= now_ms_val
                    ):
                        # Sticky ambiguity within TTL — once conflicted (A -> B -> B), NEVER clear ambiguity.
                        if (
                            bool(prev.get("ambiguous"))
                            or str(prev.get("session_id") or "") != cleaned_sid
                        ):
                            ambiguous = True
                except Exception:
                    ambiguous = True

            self._dir.mkdir(parents=True, exist_ok=True)
            payload = {
                "ambiguous": ambiguous,
                "created_at_ms": now_ms_val,
                "expires_at_ms": expires_at_ms,
                "host_namespace": host_namespace,
                "session_id": cleaned_sid,
                "tool_name_suffix": suffix,
                "tool_use_id": cleaned_tuid,
                "version": _CORRELATION_VERSION,
            }
            tmp_path = self._dir / f".{corr_path.name}.{uuid.uuid4().hex[:8]}.tmp"
            fd = os.open(str(tmp_path), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps(payload, ensure_ascii=False))
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp_path, corr_path)
                if os.name != "nt":
                    try:
                        os.chmod(corr_path, 0o600)
                    except OSError:
                        pass
            except Exception:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise

        self._prune_expired_best_effort(now_ms_val=now_ms_val)
        return corr_path

    def consume_for_tool_call(
        self,
        *,
        tool_use_id: str,
        rpc_tool_name: str,
        host_namespace: str = "claude_code",
        wait_timeout_seconds: float = 0.5,
    ) -> str:
        """Atomically look up and one-time consume the exact correlation for `(host_namespace, tool_use_id)`."""
        cleaned_tuid = tool_use_id.strip()
        cleaned_rpc = rpc_tool_name.strip()
        if not cleaned_tuid:
            raise ToolUseCorrelationError(
                "Missing tool_use_id metadata for exact Hook correlation.",
                code="host_identity_unavailable",
            )
        corr_path, lock_path = self._paths_for(
            host_namespace=host_namespace, tool_use_id=cleaned_tuid
        )
        deadline = time.monotonic() + max(0.0, float(wait_timeout_seconds))
        while True:
            if corr_path.exists():
                with exclusive_file_lock(lock_path):
                    if corr_path.exists():
                        raw_text = corr_path.read_text(encoding="utf-8")
                        corr_path.unlink(missing_ok=True)
                        try:
                            data = json.loads(raw_text)
                        except Exception as exc:
                            raise ToolUseCorrelationError(
                                "Corrupted tool_use correlation record.",
                                code="host_identity_unavailable",
                            ) from exc
                        now_ms_val = int(time.time() * 1000)
                        if (
                            not isinstance(data, dict)
                            or data.get("version") != _CORRELATION_VERSION
                        ):
                            raise ToolUseCorrelationError(
                                "Unsupported tool_use correlation record format.",
                                code="host_identity_unavailable",
                            )
                        if str(data.get("host_namespace") or "") != host_namespace:
                            raise ToolUseCorrelationError(
                                "PreToolUse correlation host_namespace mismatch.",
                                code="host_identity_unavailable",
                            )
                        if bool(data.get("ambiguous")):
                            raise ToolUseCorrelationError(
                                "Conflicting PreToolUse session_id records detected for the same tool_use_id.",
                                code="host_identity_ambiguous",
                            )
                        if int(data.get("expires_at_ms") or 0) < now_ms_val:
                            raise ToolUseCorrelationError(
                                "PreToolUse correlation record expired before tools/call arrived.",
                                code="host_identity_unavailable",
                            )
                        if str(data.get("tool_use_id") or "") != cleaned_tuid:
                            raise ToolUseCorrelationError(
                                "PreToolUse correlation tool_use_id mismatch.",
                                code="host_identity_unavailable",
                            )
                        rec_suffix = str(data.get("tool_name_suffix") or "")
                        if rec_suffix != cleaned_rpc:
                            raise ToolUseCorrelationError(
                                f"PreToolUse correlation tool name mismatch (hook='{rec_suffix}', rpc='{cleaned_rpc}').",
                                code="host_identity_unavailable",
                            )
                        sid = str(data.get("session_id") or "").strip()
                        if not sid:
                            raise ToolUseCorrelationError(
                                "PreToolUse correlation missing session_id.",
                                code="host_identity_unavailable",
                            )
                        return sid
            if time.monotonic() >= deadline:
                raise ToolUseCorrelationError(
                    "No matching PreToolUse correlation found for this tool_use_id. "
                    "Ensure the Claude Code PreToolUse hook (`multi-agent-mcp claude-tool-hook`) is installed.",
                    code="host_identity_unavailable",
                )
            time.sleep(0.02)


def handle_claude_pre_tool_use_hook(
    stdin_text: str,
    *,
    correlation_dir: Path | None = None,
) -> dict[str, Any]:
    """Process a Claude Code `PreToolUse` hook event on stdin without rewriting any LLM tool arguments."""
    if not stdin_text or not stdin_text.strip():
        return {}
    payload = json.loads(stdin_text)
    if not isinstance(payload, dict):
        return {}
    session_id = str(payload.get("session_id") or "").strip()
    tool_use_id = str(payload.get("tool_use_id") or "").strip()
    tool_name = str(payload.get("tool_name") or "").strip()
    if session_id and tool_use_id and tool_name:
        correlator = ToolUseCorrelator(correlation_dir=correlation_dir)
        correlator.record_pre_tool_use(
            tool_use_id=tool_use_id,
            session_id=session_id,
            tool_name=tool_name,
            host_namespace="claude_code",
        )
    # Never emit `updatedInput` or alter tool arguments!
    return {}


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
