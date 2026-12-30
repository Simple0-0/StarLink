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

import asyncio
import json
import os
import sys
import threading
import urllib.parse
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from typing import Any, BinaryIO
from weakref import WeakValueDictionary

import anyio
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


# Reserve RPC connections for ordinary work and for ping even under long waits.
_MAX_WAITING_CALLS = 64
_MAX_ORDINARY_AND_WAITING = 96
_MAX_BRIDGE_CALLS = 100


class StdioToHttpMcpBridge:
    """Stateless JSON-RPC stdio-to-HTTP bridge supporting direct `mam1.` and streaming multi-handle `mae1.` enrollment."""

    def __init__(
        self,
        *,
        mcp_url: str,
        bearer_token: str,
        timeout_seconds: float = 60.0,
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

        self._timeout = httpx.Timeout(timeout_seconds)
        self._wait_timeout = httpx.Timeout(timeout_seconds, read=None)
        self._ordering: WeakValueDictionary[
            CanonicalIdentityKey | None, asyncio.Lock
        ] = WeakValueDictionary()
        self._hook_order = asyncio.Lock()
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
                timeout_seconds=timeout_seconds,
                lease_wait_ms=self._lease_wait_ms,
                idle_release_seconds=max(0.0, float(handle_idle_release_seconds)),
                enable_background_renew=enable_background_renew,
                send_explicit_release=send_explicit_release,
            )
        else:
            self._static_bearer_token = cleaned_token
        self._rpc = httpx.AsyncClient(
            timeout=self._timeout,
            limits=httpx.Limits(
                max_connections=_MAX_BRIDGE_CALLS, max_keepalive_connections=20
            ),
            follow_redirects=True,
            trust_env=not _is_loopback_url(self._mcp_url),
        )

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

    async def _forward_http(
        self,
        *,
        payload: dict[str, Any],
        bearer_token: str | None,
        pinned_handle: EnrolledSessionHandle | None = None,
        waiting: bool = False,
    ) -> list[dict[str, Any]]:
        req_id = payload.get("id")
        token = bearer_token
        timeout = self._timeout
        if waiting:
            timeout = self._wait_timeout
            wait_seconds = payload["params"]["arguments"].get("timeout_seconds")
            if (
                type(wait_seconds) is int
                and 0 < wait_seconds <= 2**53 - 1
                and self._timeout.read is not None
            ):
                # Include the caller's wait in addition to normal transport time.
                timeout = httpx.Timeout(
                    self._timeout.read, read=wait_seconds + self._timeout.read
                )
        for attempt in range(2):
            headers = {"Accept": "application/json, text/event-stream"}
            if token is not None:
                headers["Authorization"] = f"Bearer {token}"
            try:
                resp = await self._rpc.post(
                    self._mcp_url,
                    headers=headers,
                    json=payload,
                    timeout=timeout,
                )
            except httpx.HTTPError as exc:
                if req_id is None:
                    return []
                return [
                    _jsonrpc_error(
                        req_id, -32000, f"MCP transport error: {type(exc).__name__}"
                    )
                ]
            if req_id is None or resp.status_code == 202:
                return []
            try:
                responses = _extract_response_payloads(resp)
            except (ValueError, UnicodeError):
                responses = []
            if resp.status_code >= 400:
                if responses and "jsonrpc" in responses[0]:
                    return responses
                return [
                    _jsonrpc_error(
                        req_id,
                        -32001,
                        f"Multi-Agent MCP server returned HTTP {resp.status_code}",
                    )
                ]
            if not responses:
                return [
                    _jsonrpc_error(req_id, -32002, "Invalid or empty MCP response.")
                ]
            if (
                not waiting
                and not attempt
                and pinned_handle is not None
                and self._expired_before_dispatch(responses[0], req_id)
            ):
                token = await asyncio.to_thread(
                    pinned_handle.renew_now, rotate_ticket=True
                )
                continue
            return responses
        raise AssertionError("Unreachable retry state")

    @staticmethod
    def _expired_before_dispatch(
        response: dict[str, Any], request_id: int | str
    ) -> bool:
        result = response.get("result")
        if (
            response.get("id") != request_id
            or not isinstance(result, dict)
            or result.get("isError") is not True
        ):
            return False
        meta = result.get("_meta")
        return (
            isinstance(meta, dict)
            and meta.get("starlink/pre_dispatch_error") == "ticket_expired"
        )

    @staticmethod
    def _is_wait(payload: dict[str, Any]) -> bool:
        params = payload.get("params")
        if (
            payload.get("method") != "tools/call"
            or not isinstance(params, dict)
            or params.get("name") != "message_read"
        ):
            return False
        args = params.get("arguments")
        return (
            isinstance(args, dict)
            and args.get("action") == "incoming"
            and args.get("wait") is True
        )

    @asynccontextmanager
    async def _pinned(
        self, key: CanonicalIdentityKey | None, profile: dict[str, str | None]
    ) -> AsyncIterator[EnrolledSessionHandle | None]:
        if self._enrollment_client is None:
            yield None
            return
        assert key is not None
        cancelled = threading.Event()
        pin = self._enrollment_client.use_handle(
            key,
            session_name=profile.get("name", self._session_name),
            role_description=profile.get("role_description", self._role_description),
            initial_prompt=self._initial_prompt,
            workspace_root=profile.get("workspace_root", self._workspace_root),
            model=profile.get("model", self._model),
            lease_wait_ms=self._lease_wait_ms,
            cancel_event=cancelled,
        )
        # Enrollment is blocking and can return a pinned handle after cancellation.
        # Keep responsibility for that handle until it is actually released.
        opening = asyncio.create_task(asyncio.to_thread(pin.__enter__))
        try:
            handle = await asyncio.shield(opening)
        except asyncio.CancelledError:
            cancelled.set()
            while not opening.done():
                try:
                    await asyncio.shield(opening)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not opening.cancelled() and opening.exception() is None:
                pin.__exit__(None, None, None)
            raise
        try:
            yield handle
        finally:
            pin.__exit__(None, None, None)

    async def forward_message(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        """One async path for ordinary, multi-identity and waiting RPCs."""
        req_id = payload.get("id")
        method = payload.get("method")
        try:
            if method == "tools/list" and self._enrollment_client is not None:
                if req_id is None:
                    return []
                catalog = await asyncio.to_thread(
                    self._enrollment_client.discover_tools
                )
                return [
                    {
                        "id": req_id,
                        "jsonrpc": "2.0",
                        "result": {"tools": catalog["tools"]},
                    }
                ]
            if method == "ping":
                return await self._forward_http(
                    payload=payload, bearer_token=self._static_bearer_token
                )
            key = None
            profile = {}
            if method == "tools/call" and self._enrollment_client is not None:
                if self._correlator is not None:
                    # Only resolving the ordered hook records needs serialization.
                    async with self._hook_order:
                        key = await asyncio.to_thread(
                            self._resolve_call_identity_key, payload=payload
                        )
                else:
                    key = self._resolve_call_identity_key(payload=payload)
                profile = _profile_declaration(payload)
            lane = self._ordering.setdefault(key, asyncio.Lock())
            await lane.acquire()
            holding = True
            try:
                if method != "tools/call":
                    return await self._forward_http(
                        payload=payload, bearer_token=self._static_bearer_token
                    )
                async with self._pinned(key, profile) as handle:
                    token = (
                        handle.get_bearer_token()
                        if handle is not None
                        else self._static_bearer_token
                    )
                    waiting = self._is_wait(payload)
                    if waiting:
                        # A wait fences earlier commands and pins the original handle.
                        # The HTTP response must not keep later commands in this lane.
                        lane.release()
                        holding = False
                    return await self._forward_http(
                        payload=payload,
                        bearer_token=token,
                        pinned_handle=handle,
                        waiting=waiting,
                    )
            finally:
                if holding:
                    lane.release()
        except ValidationError as exc:
            return (
                [_profile_error(req_id, exc.code.value, str(exc))]
                if req_id is not None
                else []
            )
        except EnrollmentClientError as exc:
            if req_id is None:
                return []
            if exc.code == "session_name_required":
                return [_profile_error(req_id, exc.code, str(exc))]
            return [
                _jsonrpc_error(
                    req_id,
                    -32001 if method == "tools/list" else -32002,
                    str(exc),
                    data={"code": exc.code, "details": exc.details},
                )
            ]
        except Exception as exc:
            if req_id is None:
                return []
            return [
                _jsonrpc_error(
                    req_id, -32001, f"Bridge forwarding failed: {type(exc).__name__}"
                )
            ]

    async def aclose(self) -> None:
        try:
            if self._enrollment_client is not None:
                await asyncio.to_thread(self._enrollment_client.close_all)
        finally:
            await self._rpc.aclose()

    async def serve_streams(
        self, *, stdin: BinaryIO | None = None, stdout: BinaryIO | None = None
    ) -> None:
        """One reader, one writer. Bound ordinary work separately from long polls."""
        source = stdin if stdin is not None else sys.stdin.buffer
        sink = stdout if stdout is not None else sys.stdout.buffer
        pending: dict[tuple[type, int | str], asyncio.Task[None]] = {}
        calls: set[asyncio.Task[None]] = set()
        waits: set[asyncio.Task[None]] = set()
        output: asyncio.Queue[
            tuple[dict[str, Any], asyncio.Future[None] | None] | None
        ] = asyncio.Queue(maxsize=128)

        def flush(reply: dict[str, Any]) -> None:
            sink.write((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
            sink.flush()

        async def writer() -> None:
            while (frame := await output.get()) is not None:
                reply, receipt = frame
                if receipt is not None and receipt.cancelled():
                    continue
                await asyncio.to_thread(flush, reply)
                if receipt is not None and not receipt.done():
                    receipt.set_result(None)

        async def answer(message: dict[str, Any]) -> None:
            for reply in await self.forward_message(message):
                receipt = asyncio.get_running_loop().create_future()
                await output.put((reply, receipt))
                await receipt

        async def reject(rid: Any, code: int, reason: str) -> None:
            await output.put((_jsonrpc_error(rid, code, reason), None))

        def completed(
            task: asyncio.Task[None], key: tuple[type, int | str] | None
        ) -> None:
            if key is not None and pending.get(key) is task:
                del pending[key]
            waits.discard(task)
            calls.discard(task)

        try:
            async with asyncio.TaskGroup() as group:
                group.create_task(writer())
                while raw := await anyio.to_thread.run_sync(
                    source.readline, abandon_on_cancel=True
                ):
                    if not raw.strip():
                        continue
                    try:
                        msg = json.loads(raw)
                    except (ValueError, UnicodeError):
                        await reject(None, -32700, "Parse error: invalid JSON")
                        continue
                    if not isinstance(msg, dict):
                        await reject(None, -32600, "Expected a JSON-RPC object.")
                        continue
                    if msg.get("method") == "notifications/cancelled":
                        params = msg.get("params")
                        rid = (
                            params.get("requestId")
                            if isinstance(params, dict)
                            else None
                        )
                        if type(rid) in (str, int):
                            current = pending.get((type(rid), rid))
                            if current is not None:
                                current.cancel()
                        continue
                    rid = msg.get("id")
                    if rid is None and msg.get("method") == "tools/call":
                        await reject(
                            None, -32600, "Tool requests require a request ID."
                        )
                        continue
                    if rid is not None and type(rid) not in (int, str):
                        await reject(None, -32600, "Invalid request ID.")
                        continue
                    key = (type(rid), rid) if rid is not None else None
                    if key is not None and key in pending and not pending[key].done():
                        await reject(None, -32600, "Duplicate in-flight request ID.")
                        continue
                    waiting = self._is_wait(msg)
                    if (
                        (waiting and len(waits) >= _MAX_WAITING_CALLS)
                        or (
                            len(calls) >= _MAX_ORDINARY_AND_WAITING
                            and msg.get("method") != "ping"
                        )
                        or len(calls) >= _MAX_BRIDGE_CALLS
                    ):
                        if rid is not None:
                            await reject(
                                rid, -32000, "Bridge busy. Retry the same operation."
                            )
                        continue
                    task = group.create_task(answer(msg))
                    calls.add(task)
                    if waiting:
                        waits.add(task)
                    if key is not None:
                        pending[key] = task
                    task.add_done_callback(partial(completed, key=key))
                # EOF never waits indefinitely for a future chat message.
                for task in tuple(waits):
                    task.cancel()
                await asyncio.gather(*tuple(calls), return_exceptions=True)
                await output.put(None)
        finally:
            await self.aclose()
