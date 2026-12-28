"""Multi-handle Stdio-to-Streamable-HTTP MCP bridge with decoupled `mae1.` tool discovery, HTTP Streaming leases, and per-call identity pinning.

Key guarantees:
- Two-stage protocol in `mae1.` mode:
  1. `initialize` & `tools/list` NEVER create an AgentSession, acquire a lease, or consume quota
     (`tools/list` queries read-only `GET /api/v1/agent-auth/tools` projected by the single authoritative catalog).
  2. First attributed `tools/call` resolves the exact per-call `CanonicalIdentityKey`, acquires & pins its
     isolated HTTP Streaming `EnrolledSessionHandle` via `AgentEnrollmentClient.use_handle(...)`, and executes
     retries and ticket refresh strictly on that handle (zero cross-conversation contamination).
- Explicit `session_mode` required in `mae1.` mode (NEVER silently defaults to `ephemeral`!).
- Authoritative identity priority:
  1. `meta-thread-id`: per-request `params._meta.threadId` (Codex CLI / `app-server`; strictly ignores `params.arguments`).
  2. `claude-tool-hook`: synchronous `PreToolUse` `tool_use_id` <-> `params._meta["claudecode/toolUseId"]` exact 1:1 consume.
  3. `env` / `explicit`: verified single-conversation process env (e.g. `CLAUDE_CODE_SESSION_ID` in print mode) or explicit ID.
  4. `persistent` / `workspace`: explicit user-chosen shared identity (never silently fallen back to from `conversation` mode).
  5. `ephemeral`: explicit user-chosen throwaway per-process identity.
- Direct `mam1.` tickets continue to pass through transparently unchanged.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import urllib.parse
from pathlib import Path
from typing import Any, BinaryIO

import httpx

from multi_agent_mcp.client.enrollment_client import (
    ALLOWED_CLIENT_SESSION_MODES,
    DEFAULT_LEASE_WAIT_MS,
    AgentEnrollmentClient,
    CanonicalIdentityKey,
    EnrolledSessionHandle,
    EnrollmentClientError,
    default_bridge_state_dir,
)
from multi_agent_mcp.domain.canonical import (
    require_identity,
)
from multi_agent_mcp.domain.errors import ValidationError
from multi_agent_mcp.domain.model.collaboration import validated_profile
from multi_agent_mcp.domain.model.project import ProjectDelta
from multi_agent_mcp.interfaces.mcp.tool_use_correlator import (
    ToolUseCorrelationError,
    ToolUseCorrelator,
)

ALLOWED_CONVERSATION_SOURCES = frozenset(
    {"explicit", "env", "meta-thread-id", "claude-tool-hook"}
)


def resolve_bearer_token(
    *,
    token_file: Path | None = None,
    token_env: str = "MAM_ACCESS_TOKEN",
) -> str:
    """Resolve Bearer credential (`mam1.*` or `mae1.*`) from file (preferred) or environment variable."""
    if token_file is not None:
        raw = token_file.read_text(encoding="utf-8").strip()
        if raw:
            return raw
        raise ValueError(f"Token file is empty: {token_file}")
    env_val = os.environ.get(token_env, "").strip()
    if env_val:
        return env_val
    raise ValueError(
        f"No Bearer token provided: pass --token-file or set environment variable {token_env}"
    )


def _normalize_mcp_url(url: str) -> str:
    cleaned = url.strip()
    if not cleaned:
        raise ValueError("MCP URL must be non-empty")
    if cleaned.endswith("/mcp"):
        return f"{cleaned}/"
    return cleaned


def _derive_api_base_url(mcp_url: str) -> str:
    normalized = _normalize_mcp_url(mcp_url).rstrip("/")
    if normalized.endswith("/mcp"):
        return normalized[: -len("/mcp")]
    return normalized


def _is_loopback_url(url: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").strip().lower()
    return host in {"127.0.0.1", "localhost", "::1"}


def _profile_declaration(payload: dict[str, Any]) -> dict[str, str | None]:
    """Validate before a first profile call can acquire a new identity. The host supplies the identity key."""
    params = payload.get("params")
    if not isinstance(params, dict) or params.get("name") != "self_profile":
        return {}
    args = params.get("arguments")
    if not isinstance(args, dict):
        raise ValidationError("Invalid self_profile arguments.")
    require_identity(args.get("operation_id"), field_name="operation_id")
    delta = ProjectDelta.parse(
        args.get("add_project_ids", ()), args.get("remove_project_ids", ())
    )
    fields = {
        k: v
        for k, v in args.items()
        if k not in ("operation_id", "add_project_ids", "remove_project_ids")
    }
    if not all(isinstance(value, str) for value in fields.values()):
        raise ValidationError("Invalid self_profile arguments.")
    if not fields and not delta:
        raise ValidationError("Supply a profile field or a project change.")
    return validated_profile(fields) if fields else {}


def _profile_error(req_id: Any, code: str, message: str) -> dict[str, Any]:
    text = json.dumps(
        {"ok": False, "error": {"code": code, "message": message}}, ensure_ascii=False
    )
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {"isError": True, "content": [{"type": "text", "text": text}]},
    }


def _jsonrpc_error(
    req_id: Any,
    code: int,
    message: str,
    *,
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": err,
    }


def _extract_response_payloads(response: httpx.Response) -> list[dict[str, Any]]:
    content_type = (response.headers.get("content-type") or "").lower()
    raw_text = response.text.strip()
    if not raw_text:
        return []
    if "text/event-stream" in content_type:
        payloads: list[dict[str, Any]] = []
        for line in raw_text.splitlines():
            if line.startswith("data:"):
                data_str = line[len("data:") :].strip()
                if data_str:
                    parsed = json.loads(data_str)
                    if isinstance(parsed, dict):
                        payloads.append(parsed)
        return payloads
    parsed = json.loads(raw_text)
    if isinstance(parsed, dict):
        return [parsed]
    if isinstance(parsed, list):
        return [item for item in parsed if isinstance(item, dict)]
    return []


def _default_host_namespace(
    *, session_mode: str, conversation_source: str, conversation_id_env: str | None
) -> str | None:
    if session_mode == "ephemeral":
        return None
    if session_mode == "workspace":
        return "workspace"
    if session_mode == "persistent":
        return "client"
    if conversation_source == "meta-thread-id":
        return "codex"
    if conversation_source == "claude-tool-hook":
        return "claude_code"
    if conversation_source == "env" and conversation_id_env == "CLAUDE_CODE_SESSION_ID":
        return "claude_code"
    return "client"


class StdioToHttpMcpBridge:
    """Stateless JSON-RPC stdio-to-HTTP bridge supporting direct `mam1.` and streaming multi-handle `mae1.` enrollment."""

    def __init__(
        self,
        *,
        mcp_url: str,
        bearer_token: str,
        timeout_seconds: float = 60.0,
        http_client: httpx.Client | None = None,
        session_mode: str | None = None,
        conversation_source: str = "explicit",
        host_namespace: str | None = None,
        conversation_id: str | None = None,
        conversation_id_env: str | None = None,
        identity_key: str | None = None,
        session_name: str | None = None,
        role_description: str = "",
        initial_prompt: str = "",
        workspace_root: str | None = None,
        model: str | None = None,
        cwd: Path | str | None = None,
        state_dir: Path | None = None,
        correlation_dir: Path | None = None,
        handle_idle_release_seconds: float = 300.0,
        lease_wait_ms: int = DEFAULT_LEASE_WAIT_MS,
        enable_background_renew: bool = True,
        send_explicit_release: bool = True,
    ) -> None:
        self._mcp_url = _normalize_mcp_url(mcp_url)
        self._api_base_url = _derive_api_base_url(self._mcp_url)
        cleaned_token = bearer_token.strip()
        if not cleaned_token:
            raise ValueError("bearer_token must be non-empty")

        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(
            timeout=timeout_seconds,
            follow_redirects=True,
            trust_env=not _is_loopback_url(self._mcp_url),
        )
        self._close_event = threading.Event()
        self._static_bearer_token: str | None = None
        self._enrollment_client: AgentEnrollmentClient | None = None
        self._correlator: ToolUseCorrelator | None = None
        self._session_mode = session_mode or ""
        self._conversation_source = conversation_source
        self._host_namespace: str | None = None
        self._conversation_id: str | None = None
        self._identity_key: str | None = None
        self._session_name = session_name
        self._role_description = role_description
        self._initial_prompt = initial_prompt
        self._workspace_root = workspace_root
        self._model = model
        self._cwd = Path(os.path.realpath(str(cwd or Path.cwd())))
        self._lease_wait_ms = max(0, int(lease_wait_ms))

        if cleaned_token.startswith("mae1."):
            if session_mode is None or session_mode not in ALLOWED_CLIENT_SESSION_MODES:
                raise ValueError(
                    f"Explicit session_mode ({sorted(ALLOWED_CLIENT_SESSION_MODES)}) is required when using an mae1. enrollment token."
                )
            self._session_mode = session_mode
            if conversation_source not in ALLOWED_CONVERSATION_SOURCES:
                raise ValueError(
                    f"conversation_source must be one of {sorted(ALLOWED_CONVERSATION_SOURCES)}"
                )
            resolved_ns = (
                host_namespace.strip()
                if host_namespace and host_namespace.strip()
                else _default_host_namespace(
                    session_mode=session_mode,
                    conversation_source=conversation_source,
                    conversation_id_env=conversation_id_env,
                )
            )
            self._host_namespace = resolved_ns

            if session_mode == "conversation":
                if conversation_source == "explicit":
                    cid = (conversation_id or "").strip()
                    if not cid:
                        raise ValueError(
                            "conversation mode with conversation_source='explicit' requires --conversation-id."
                        )
                    self._conversation_id = cid
                elif conversation_source == "env":
                    env_name = (conversation_id_env or "").strip()
                    if not env_name:
                        raise ValueError(
                            "conversation mode with conversation_source='env' requires --conversation-id-env."
                        )
                    cid = os.environ.get(env_name, "").strip()
                    if not cid:
                        raise ValueError(
                            f"Environment variable '{env_name}' is empty or unset for conversation_source='env'."
                        )
                    self._conversation_id = cid
                elif conversation_source == "claude-tool-hook":
                    self._correlator = ToolUseCorrelator(
                        correlation_dir=correlation_dir
                    )
            elif session_mode == "persistent":
                ikey = (identity_key or "").strip()
                if not ikey:
                    raise ValueError(
                        "session_mode='persistent' requires an explicit --identity-key (e.g. claude-desktop)."
                    )
                self._identity_key = ikey

            self._enrollment_client = AgentEnrollmentClient(
                api_base_url=self._api_base_url,
                enrollment_token=cleaned_token,
                state_dir=state_dir or default_bridge_state_dir(),
                http_client=self._client,
                lease_wait_ms=self._lease_wait_ms,
                idle_release_seconds=max(0.0, float(handle_idle_release_seconds)),
                enable_background_renew=enable_background_renew,
                send_explicit_release=send_explicit_release,
            )
        else:
            self._static_bearer_token = cleaned_token

    @property
    def enrollment_client(self) -> AgentEnrollmentClient | None:
        return self._enrollment_client

    @property
    def enrolled_session_id(self) -> str | None:
        """Convenience property returning the single active session ID when exactly 1 handle is open."""
        if self._enrollment_client is None:
            return None
        snap = self._enrollment_client.active_handles_snapshot()
        if len(snap) == 1:
            return next(iter(snap.values())).session_id
        return None

    @property
    def active_session_ids(self) -> list[str]:
        if self._enrollment_client is None:
            return []
        return [
            h.session_id
            for h in self._enrollment_client.active_handles_snapshot().values()
            if h.session_id
        ]

    def _resolve_call_identity_key(
        self, *, payload: dict[str, Any]
    ) -> CanonicalIdentityKey:
        """Resolve authoritative per-call `CanonicalIdentityKey` (strictly never reads `params.arguments`)."""
        if self._session_mode == "ephemeral":
            return CanonicalIdentityKey(
                session_mode="ephemeral",
                host_namespace=None,
                client_identity_key=None,
            )
        if self._session_mode == "workspace":
            assert self._host_namespace is not None
            return CanonicalIdentityKey(
                session_mode="workspace",
                host_namespace=self._host_namespace,
                client_identity_key=str(self._cwd),
            )
        if self._session_mode == "persistent":
            assert self._host_namespace is not None
            assert self._identity_key is not None
            return CanonicalIdentityKey(
                session_mode="persistent",
                host_namespace=self._host_namespace,
                client_identity_key=self._identity_key,
            )

        assert self._session_mode == "conversation"
        assert self._host_namespace is not None
        params = payload.get("params")
        meta = params.get("_meta") if isinstance(params, dict) else None
        meta_dict = meta if isinstance(meta, dict) else {}

        if self._conversation_source == "meta-thread-id":
            raw_tid = meta_dict.get("threadId")
            tid = raw_tid.strip() if isinstance(raw_tid, str) else ""
            if not tid:
                raise EnrollmentClientError(
                    "Missing native `params._meta.threadId` on tools/call; refusing to guess conversation identity or fall back to workspace/ephemeral.",
                    code="host_identity_unavailable",
                )
            return CanonicalIdentityKey(
                session_mode="conversation",
                host_namespace=self._host_namespace,
                client_identity_key=tid,
            )

        if self._conversation_source == "claude-tool-hook":
            assert self._correlator is not None
            raw_tuid = meta_dict.get("claudecode/toolUseId")
            tuid = raw_tuid.strip() if isinstance(raw_tuid, str) else ""
            rpc_tool_name = (
                str(params.get("name") or "").strip()
                if isinstance(params, dict)
                else ""
            )
            if not tuid:
                raise EnrollmentClientError(
                    "Missing `params._meta['claudecode/toolUseId']` on tools/call for exact PreToolUse Hook correlation.",
                    code="host_identity_unavailable",
                )
            try:
                native_sid = self._correlator.consume_for_tool_call(
                    tool_use_id=tuid,
                    rpc_tool_name=rpc_tool_name,
                    host_namespace=self._host_namespace,
                )
            except ToolUseCorrelationError as exc:
                raise EnrollmentClientError(str(exc), code=exc.code) from exc
            return CanonicalIdentityKey(
                session_mode="conversation",
                host_namespace=self._host_namespace,
                client_identity_key=native_sid,
            )

        if not self._conversation_id:
            raise EnrollmentClientError(
                "Missing conversation_id for conversation mode.",
                code="host_identity_unavailable",
            )
        return CanonicalIdentityKey(
            session_mode="conversation",
            host_namespace=self._host_namespace,
            client_identity_key=self._conversation_id,
        )

    def _forward_http(
        self,
        *,
        payload: dict[str, Any],
        bearer_token: str | None,
        pinned_handle: EnrolledSessionHandle | None = None,
    ) -> list[dict[str, Any]]:
        is_request = "id" in payload and payload["id"] is not None
        req_id = payload.get("id")
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        resp: httpx.Response | None = None
        token = bearer_token
        for attempt in range(2):
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            }
            if token is not None:
                headers["Authorization"] = f"Bearer {token}"
            try:
                resp = self._client.post(
                    self._mcp_url,
                    headers=headers,
                    content=body_bytes,
                )
            except httpx.HTTPError as exc:
                if not is_request:
                    return []
                return [
                    _jsonrpc_error(
                        req_id,
                        -32000,
                        f"Unable to reach Multi-Agent MCP server at {self._mcp_url}: {type(exc).__name__}",
                    )
                ]

            if resp.status_code == 401 and attempt == 0 and pinned_handle is not None:
                try:
                    # Strictly renew ONLY the pinned handle for THIS request (never cross-contaminates other handles).
                    token = pinned_handle.renew_now(rotate_ticket=True)
                    continue
                except Exception:
                    break

            if (
                resp.status_code == 200
                and attempt == 0
                and pinned_handle is not None
                and payload.get("method") == "tools/call"
            ):
                try:
                    preview = _extract_response_payloads(resp)
                    if preview and isinstance(preview[0].get("result"), dict):
                        res_obj = preview[0]["result"]
                        if res_obj.get("isError") is True:
                            txt = (res_obj.get("content") or [{}])[0].get("text", "")
                            if '"ticket_expired"' in txt:
                                token = pinned_handle.renew_now(rotate_ticket=True)
                                continue
                except Exception:
                    pass
            break

        assert resp is not None
        if resp.status_code == 202 or not resp.content.strip():
            return []

        if resp.status_code >= 400:
            try:
                body = resp.json()
                if isinstance(body, dict) and "jsonrpc" in body:
                    return [body] if is_request else []
            except Exception:
                pass
            if not is_request:
                return []
            return [
                _jsonrpc_error(
                    req_id,
                    -32001,
                    f"Multi-Agent MCP server returned HTTP {resp.status_code}",
                )
            ]

        try:
            responses = _extract_response_payloads(resp)
        except Exception as exc:
            if not is_request:
                return []
            return [
                _jsonrpc_error(
                    req_id,
                    -32002,
                    f"Failed to parse MCP server response: {type(exc).__name__}",
                )
            ]
        return responses if is_request else []

    def forward_message(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        """Forward a single JSON-RPC object, separating Stage-1 `tools/list` from Stage-2 attributed `tools/call`."""
        is_request = "id" in payload and payload["id"] is not None
        req_id = payload.get("id")
        method = str(payload.get("method") or "")

        if self._enrollment_client is None:
            return self._forward_http(
                payload=payload,
                bearer_token=self._static_bearer_token,
                pinned_handle=None,
            )

        # Stage 1: `tools/list` queries read-only `GET /api/v1/agent-auth/tools` (0 sessions, 0 leases, 0 quota)
        if method == "tools/list":
            if not is_request:
                return []
            try:
                catalog = self._enrollment_client.discover_tools()
                return [
                    {
                        "id": req_id,
                        "jsonrpc": "2.0",
                        "result": {"tools": catalog["tools"]},
                    }
                ]
            except EnrollmentClientError as exc:
                return [
                    _jsonrpc_error(
                        req_id,
                        -32001,
                        str(exc),
                        data={"code": exc.code, "details": exc.details},
                    )
                ]

        # Protocol lifecycle messages (`initialize`, `notifications/*`, `ping`) do NOT require an AgentSession!
        if method != "tools/call":
            return self._forward_http(
                payload=payload,
                bearer_token=None,
                pinned_handle=None,
            )

        # Stage 2: Attribute THIS `tools/call` to its exact `EnrolledSessionHandle` and pin atomically.
        try:
            identity_key = self._resolve_call_identity_key(payload=payload)
            profile = _profile_declaration(payload)
            with self._enrollment_client.use_handle(
                identity_key,
                session_name=profile.get("name", self._session_name),
                role_description=profile.get(
                    "role_description", self._role_description
                ),
                initial_prompt=self._initial_prompt,
                workspace_root=profile.get("workspace_root", self._workspace_root),
                model=profile.get("model", self._model),
                lease_wait_ms=self._lease_wait_ms,
                cancel_event=self._close_event,
            ) as pinned_handle:
                token = pinned_handle.get_bearer_token()
                return self._forward_http(
                    payload=payload,
                    bearer_token=token,
                    pinned_handle=pinned_handle,
                )
        except ValidationError as exc:
            return (
                [_profile_error(req_id, exc.code.value, str(exc))] if is_request else []
            )
        except EnrollmentClientError as exc:
            if exc.code == "session_name_required":
                return (
                    [_profile_error(req_id, exc.code, str(exc))] if is_request else []
                )
            if not is_request:
                return []
            return [
                _jsonrpc_error(
                    req_id,
                    -32002,
                    str(exc),
                    data={"code": exc.code, "details": exc.details},
                )
            ]
        except Exception as exc:
            if not is_request:
                return []
            return [_jsonrpc_error(req_id, -32001, str(exc))]

    def close(self) -> None:
        self._close_event.set()
        if self._enrollment_client is not None:
            self._enrollment_client.close_all()
        if self._owns_client:
            try:
                self._client.close()
            except Exception:
                pass

    def serve_streams(
        self,
        *,
        stdin: BinaryIO | None = None,
        stdout: BinaryIO | None = None,
    ) -> None:
        in_stream = stdin if stdin is not None else sys.stdin.buffer
        out_stream = stdout if stdout is not None else sys.stdout.buffer
        try:
            while True:
                raw_line = in_stream.readline()
                if not raw_line:
                    break
                text = raw_line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError:
                    err = _jsonrpc_error(None, -32700, "Parse error: invalid JSON")
                    out_stream.write((json.dumps(err) + "\n").encode("utf-8"))
                    out_stream.flush()
                    continue
                if not isinstance(msg, dict):
                    continue
                for reply in self.forward_message(msg):
                    out_stream.write(
                        (json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8")
                    )
                    out_stream.flush()
        finally:
            self.close()
