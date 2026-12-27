"""Shared ACP v1 stdio JSON-RPC 2.0 protocol engine (single reader, exclusive write slot, Permission & Elicitation Form)."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from multi_agent_mcp.domain.canonical import canonical_json_str
from multi_agent_mcp.domain.diagnostics import redact_secrets, sanitize_diagnostic_text
from multi_agent_mcp.domain.errors import (
    DeliveryOutcomeUnknownError,
    DriverExecutionError,
)
from multi_agent_mcp.domain.model.delivery import (
    AgentDriverEventKind,
    AgentStreamEvent,
    InputEvidence,
    RuntimeInputReceipt,
)
from multi_agent_mcp.domain.model.runtime_interaction import (
    MAX_INTERACTION_SUMMARY_CHARS,
    BlockingScope,
    BlockingScopeKind,
    InputResponse,
    InteractionEnd,
    InteractionEndReason,
    InteractionKind,
    NativeInteraction,
    NativeRequestKey,
    PermissionDecision,
    PermissionOption,
    PermissionRequest,
    PermissionResponse,
    PermissionScope,
    PermissionTarget,
    PermissionTurnEffect,
    UserInputAction,
    UserInputChoice,
    UserInputQuestion,
    UserInputRequest,
    UserInputType,
    WriteDenied,
    WriteGranted,
    WritePurpose,
    WriteResult,
)
from multi_agent_mcp.domain.ports.driver import (
    InteractionHandle,
    ManagedProcessHandle,
    RuntimeEventCallbacks,
)
from multi_agent_mcp.managed_runtime.interaction_write import write_interaction_frame

logger = logging.getLogger("multi_agent_mcp.managed_runtime.acp_protocol")

ACP_PROTOCOL_VERSION = 1
ACP_METHOD_NOT_FOUND = -32601
ACP_INVALID_PARAMS = -32602
_SENSITIVE_FIELD_TOKENS = (
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "credential",
    "private_key",
)


class AcpJsonRpcError(Exception):
    def __init__(self, code: int | None, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def flatten_config_option_choices(opt: Mapping[str, Any]) -> list[tuple[str, str]]:
    """Extract `(value, name)` pairs from flat or grouped ACP configOption definitions."""
    choices: list[tuple[str, str]] = []
    raw_options = opt.get("options")
    if not isinstance(raw_options, list):
        return choices
    for entry in raw_options:
        if not isinstance(entry, dict):
            continue
        if isinstance(entry.get("options"), list):
            for nested in entry["options"]:
                if isinstance(nested, dict) and nested.get("value") is not None:
                    val = str(nested["value"])
                    choices.append((val, str(nested.get("name") or val)))
        elif entry.get("value") is not None:
            val = str(entry["value"])
            choices.append((val, str(entry.get("name") or val)))
    return choices


def match_choice_value(
    desired: str,
    choices: list[tuple[str, str]],
    *,
    aliases: tuple[str, ...] = (),
) -> str | None:
    candidates = [desired, *aliases]
    lower_candidates = [c.lower() for c in candidates]
    for cand in candidates:
        for val, _name in choices:
            if val == cand:
                return val
    for lc in lower_candidates:
        for val, name in choices:
            if val.lower() == lc or name.lower() == lc:
                return val
    return None


@dataclass
class _PendingAcpRequest:
    key: NativeRequestKey
    raw_rpc_id: int | str
    method: str
    cancelled: bool = False
    handle: InteractionHandle | None = None
    task: asyncio.Task[None] | None = None


@dataclass
class _ParsedElicitationForm:
    request: UserInputRequest
    prop_types: dict[str, str]  # prop_key -> "single" | "multi" | "string"


def _is_sensitive_schema_field(prop_key: str, prop_def: Mapping[str, Any]) -> bool:
    fmt = str(prop_def.get("format") or "").lower()
    if fmt in {"password", "secret"} or prop_def.get("writeOnly") is True:
        return True
    lowered = f"{prop_key} {prop_def.get('title') or ''}".lower()
    return any(tok in lowered for tok in _SENSITIVE_FIELD_TOKENS)


def parse_acp_elicitation_form(
    *,
    params: Mapping[str, Any],
    secret_values: list[str],
) -> _ParsedElicitationForm | None:
    """Losslessly map ACP `elicitation/create` (`mode='form'`) property-by-property (zero q1/_other heuristics)."""
    mode = str(params.get("mode") or "form").strip().lower()
    if mode != "form":
        return None
    schema = params.get("requestedSchema")
    if not isinstance(schema, Mapping):
        return None
    if str(schema.get("type") or "object") != "object":
        return None
    raw_props = schema.get("properties")
    if not isinstance(raw_props, Mapping) or not raw_props:
        return None

    required_raw = schema.get("required")
    required_set: set[str] = (
        {str(x) for x in required_raw if isinstance(x, str)}
        if isinstance(required_raw, list)
        else set()
    )

    questions: list[UserInputQuestion] = []
    prop_types: dict[str, str] = {}
    for prop_key, prop_def in raw_props.items():
        if (
            not isinstance(prop_key, str)
            or not prop_key
            or not isinstance(prop_def, Mapping)
        ):
            return None
        if _is_sensitive_schema_field(prop_key, prop_def):
            return None
        title = redact_secrets(
            str(prop_def.get("title") or prop_key).strip() or prop_key,
            secret_values=secret_values,
        )[:2048]
        description = redact_secrets(
            str(prop_def.get("description") or "").strip(),
            secret_values=secret_values,
        )[:4096]
        is_req = prop_key in required_set
        ptype = str(prop_def.get("type") or "")

        if ptype == "string" and isinstance(prop_def.get("oneOf"), list):
            choices: list[UserInputChoice] = []
            seen_const: set[str] = set()
            for opt in prop_def["oneOf"]:
                if not isinstance(opt, Mapping) or opt.get("const") is None:
                    return None
                cval = str(opt["const"])
                if not cval or cval in seen_const:
                    return None
                seen_const.add(cval)
                clbl = redact_secrets(
                    str(opt.get("title") or cval).strip() or cval,
                    secret_values=secret_values,
                )[:512]
                cdesc = redact_secrets(
                    str(opt.get("description") or "").strip(),
                    secret_values=secret_values,
                )[:1024]
                choices.append(
                    UserInputChoice(option_key=cval, label=clbl, description=cdesc)
                )
            if not choices:
                return None
            prop_types[prop_key] = "single"
            questions.append(
                UserInputQuestion(
                    question_key=prop_key,
                    title=title,
                    description=description,
                    input_type=UserInputType.SINGLE_SELECT,
                    options=tuple(choices),
                    required=is_req,
                    allow_other=False,
                    is_secret=False,
                )
            )
        elif ptype == "string" and isinstance(prop_def.get("enum"), list):
            choices = []
            seen_const = set()
            for opt in prop_def["enum"]:
                cval = str(opt)
                if not cval or cval in seen_const:
                    return None
                seen_const.add(cval)
                choices.append(UserInputChoice(option_key=cval, label=cval[:512]))
            if not choices:
                return None
            prop_types[prop_key] = "single"
            questions.append(
                UserInputQuestion(
                    question_key=prop_key,
                    title=title,
                    description=description,
                    input_type=UserInputType.SINGLE_SELECT,
                    options=tuple(choices),
                    required=is_req,
                    allow_other=False,
                    is_secret=False,
                )
            )
        elif ptype == "array":
            items = prop_def.get("items")
            if not isinstance(items, Mapping):
                return None
            any_of = items.get("anyOf") or items.get("oneOf")
            raw_enum = items.get("enum")
            choices = []
            seen_const = set()
            if isinstance(any_of, list):
                for opt in any_of:
                    if not isinstance(opt, Mapping) or opt.get("const") is None:
                        return None
                    cval = str(opt["const"])
                    if not cval or cval in seen_const:
                        return None
                    seen_const.add(cval)
                    clbl = redact_secrets(
                        str(opt.get("title") or cval).strip() or cval,
                        secret_values=secret_values,
                    )[:512]
                    cdesc = redact_secrets(
                        str(opt.get("description") or "").strip(),
                        secret_values=secret_values,
                    )[:1024]
                    choices.append(
                        UserInputChoice(option_key=cval, label=clbl, description=cdesc)
                    )
            elif isinstance(raw_enum, list):
                for opt in raw_enum:
                    cval = str(opt)
                    if not cval or cval in seen_const:
                        return None
                    seen_const.add(cval)
                    choices.append(UserInputChoice(option_key=cval, label=cval[:512]))
            else:
                return None
            if not choices:
                return None
            prop_types[prop_key] = "multi"
            questions.append(
                UserInputQuestion(
                    question_key=prop_key,
                    title=title,
                    description=description,
                    input_type=UserInputType.MULTI_SELECT,
                    options=tuple(choices),
                    required=is_req,
                    allow_other=False,
                    is_secret=False,
                )
            )
        elif ptype == "string":
            prop_types[prop_key] = "string"
            questions.append(
                UserInputQuestion(
                    question_key=prop_key,
                    title=title,
                    description=description,
                    input_type=UserInputType.FREE_TEXT,
                    options=(),
                    required=is_req,
                    allow_other=False,
                    is_secret=False,
                )
            )
        else:
            # Unsupported nested object/number/boolean schema shape -> fail closed cleanly
            return None

    msg_title = redact_secrets(
        str(params.get("message") or "原生表单用户输入").strip() or "原生表单用户输入",
        secret_values=secret_values,
    )[:512]
    tcall_id = (
        str(params.get("toolCallId")).strip()
        if isinstance(params.get("toolCallId"), str)
        and str(params.get("toolCallId")).strip()
        else None
    )
    return _ParsedElicitationForm(
        request=UserInputRequest(
            title=msg_title,
            summary=f"ACP 表单（{len(questions)} 项）",
            tool_name="ask_question",
            tool_call_id=tcall_id,
            questions=tuple(questions),
            supports_decline=True,
            supports_cancel=True,
            allow_empty_submit=not bool(required_set),
        ),
        prop_types=prop_types,
    )


def build_acp_permission_request(
    *,
    params: Mapping[str, Any],
    cached_tool_calls: Mapping[str, dict[str, Any]],
    secret_values: list[str],
) -> tuple[PermissionRequest, dict[str, str]] | None:
    """Translate ACP `session/request_permission` into frozen PermissionRequest + `option_key -> optionId` map."""
    raw_options = params.get("options")
    if not isinstance(raw_options, list) or not raw_options:
        return None

    tool_call = params.get("toolCall")
    tc_dict = dict(tool_call) if isinstance(tool_call, Mapping) else {}
    tcall_id = (
        str(tc_dict.get("toolCallId") or params.get("toolCallId") or "").strip() or None
    )
    cached = cached_tool_calls.get(tcall_id) if tcall_id else None
    merged_tc = {**(cached or {}), **tc_dict}

    tc_title = str(merged_tc.get("title") or params.get("title") or "").strip()
    tc_kind = str(merged_tc.get("kind") or "").strip()
    tc_name = str(merged_tc.get("name") or tc_kind or tc_title or "").strip()
    raw_input = (
        merged_tc.get("rawInput")
        or merged_tc.get("input")
        or merged_tc.get("locations")
    )
    has_target_evidence = bool(tc_title or raw_input or tc_name)

    target_raw = (
        canonical_json_str(raw_input)
        if raw_input is not None
        else (tc_title or tc_name or "unknown_operation")
    )
    target = PermissionTarget.project(target_raw, secret_values=secret_values)
    summary = redact_secrets(
        tc_title or f"{tc_name or 'operation'}: {target.text}",
        secret_values=secret_values,
    )[:MAX_INTERACTION_SUMMARY_CHARS]
    can_allow = has_target_evidence and target.complete
    options: list[PermissionOption] = []
    option_key_to_id: dict[str, str] = {}
    for idx, opt in enumerate(raw_options, start=1):
        if not isinstance(opt, Mapping):
            continue
        opt_id = str(opt.get("optionId") or "").strip()
        if not opt_id:
            continue
        kind_raw = str(opt.get("kind") or "").strip().lower()
        name_raw = str(opt.get("name") or opt_id).strip()
        okey = f"opt_{idx}"
        if kind_raw == "allow_once":
            dec = PermissionDecision.ALLOW
            scope = PermissionScope.ONCE
        elif kind_raw == "allow_always":
            dec = PermissionDecision.ALLOW
            scope = PermissionScope.PERSISTENT_RULE
        elif kind_raw == "reject_once":
            dec = PermissionDecision.DENY
            scope = PermissionScope.ONCE
        elif kind_raw == "reject_always":
            dec = PermissionDecision.DENY
            scope = PermissionScope.PERSISTENT_RULE
        else:
            continue
        if dec is PermissionDecision.ALLOW and not can_allow:
            continue
        option_key_to_id[okey] = opt_id
        options.append(
            PermissionOption(
                option_key=okey,
                label=redact_secrets(name_raw, secret_values=secret_values)[:256],
                decision=dec,
                scope=scope,
                turn_effect=PermissionTurnEffect.CONTINUE_ALLOWED,
                detail=f"optionId={opt_id} ({kind_raw})",
            )
        )
    if not options:
        return None
    details: list[str] = []
    if tc_kind:
        details.append(f"kind={tc_kind}")
    return (
        PermissionRequest(
            action=redact_secrets(
                tc_name or tc_kind or "acp_tool_call", secret_values=secret_values
            )[:128],
            target=target.text,
            summary=summary or "ACP 权限申请",
            tool_name=redact_secrets(tc_name, secret_values=secret_values)[:128]
            or None,
            tool_call_id=tcall_id,
            can_allow=can_allow,
            truncated=target.truncated,
            options=tuple(options),
            target_details=tuple(details),
        ),
        option_key_to_id,
    )


class AcpStdioConnection:
    """Single-reader, exclusive-write-slot ACP v1 JSON-RPC 2.0 connection engine."""

    def __init__(
        self,
        *,
        session_id: int,
        runtime_instance_id: str,
        handle: ManagedProcessHandle,
        callbacks: RuntimeEventCallbacks,
        secret_values: list[str],
        supports_elicitation_form: bool,
        driver_label: str,
    ) -> None:
        self.session_id = session_id
        self.runtime_instance_id = runtime_instance_id
        self.handle = handle
        self.callbacks = callbacks
        self.secret_values = secret_values
        self.supports_elicitation_form = supports_elicitation_form
        self.driver_label = driver_label

        self.external_session_id: str = ""
        self.accepting_interactions: bool = False
        self.active_input_id: str | None = None
        self.last_activity_monotonic: float = time.monotonic()
        self.closed: bool = False
        self.tainted_unanswered_ask: bool = False

        self._rpc_seq: int = 0
        self._pending_rpcs: dict[tuple[str, str], asyncio.Future[dict[str, Any]]] = {}
        self._pending_server_reqs: dict[NativeRequestKey, _PendingAcpRequest] = {}
        self._tool_call_cache: dict[str, dict[str, Any]] = {}
        self._pending_ask_tool_calls: set[str] = set()
        self._turn_assistant_chunks: list[str] = []
        self._collecting_turn: bool = False
        self._written_prompt: tuple[str, str] | None = None
        self._confirmed_prompt = False
        self._reader_task: asyncio.Task[None] | None = None

    def start_reader(self) -> None:
        if self._reader_task is None:
            self._reader_task = asyncio.create_task(self._reader_loop())

    def next_rpc_id(self) -> int:
        self._rpc_seq += 1
        return self._rpc_seq

    @property
    def has_pending_interactions(self) -> bool:
        return bool(self._pending_server_reqs) or bool(self._pending_ask_tool_calls)

    @property
    def pending_interaction_count(self) -> int:
        return len(self._pending_server_reqs)

    def begin_turn_collection(self, input_id: str) -> None:
        self.active_input_id = input_id
        self.accepting_interactions = True
        self._turn_assistant_chunks.clear()
        self._pending_ask_tool_calls.clear()
        self._collecting_turn = True
        self._confirmed_prompt = False
        self._written_prompt = None

    def finish_turn_collection(self) -> tuple[str, bool]:
        """Returns `(assistant_text, has_dangling_ask_question)`."""
        text = "".join(self._turn_assistant_chunks)
        self._turn_assistant_chunks.clear()
        dangling_ask = bool(self._pending_ask_tool_calls)
        if dangling_ask:
            self.tainted_unanswered_ask = True
        self._collecting_turn = False
        self._written_prompt = None
        self.active_input_id = None
        return text, dangling_ask

    async def send_rpc(
        self,
        *,
        method: str,
        params: Mapping[str, Any],
        stage: str,
        timeout: float | None = 60.0,
        post_dispatch: bool = False,
    ) -> dict[str, Any]:
        req_id = self.next_rpc_id()
        key = ("int", str(req_id))
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending_rpcs[key] = fut
        frame_out = {
            "id": req_id,
            "jsonrpc": "2.0",
            "method": method,
            "params": dict(params),
        }
        try:
            async with self.handle.acquire_write_slot(timeout=15.0) as writer:
                await writer.write_line(canonical_json_str(frame_out), timeout=15.0)
        except DeliveryOutcomeUnknownError:
            self._pending_rpcs.pop(key, None)
            raise
        except Exception as exc:
            self._pending_rpcs.pop(key, None)
            if post_dispatch:
                raise DeliveryOutcomeUnknownError(
                    sanitize_diagnostic_text(
                        f"Failed to send ACP '{method}' after write-ahead commitment: {exc}",
                        secret_values=self.secret_values,
                    ),
                    stage=stage,
                ) from exc
            raise DriverExecutionError(
                sanitize_diagnostic_text(
                    f"Failed to send ACP '{method}' to {self.driver_label}: {exc}",
                    secret_values=self.secret_values,
                ),
                stage=stage,
                retryable=True,
            ) from exc

        if method == "session/prompt" and self.active_input_id and not fut.done():
            self._written_prompt = key
            await self.callbacks.on_input_receipt(
                RuntimeInputReceipt(
                    self.session_id,
                    self.runtime_instance_id,
                    self.active_input_id,
                    InputEvidence.WRITTEN,
                )
            )

        try:
            if timeout is not None:
                return await asyncio.wait_for(fut, timeout=timeout)
            return await fut
        except TimeoutError as exc:
            self._pending_rpcs.pop(key, None)
            if post_dispatch:
                raise DeliveryOutcomeUnknownError(
                    f"ACP '{method}' timed out awaiting response.", stage=stage
                ) from exc
            raise DriverExecutionError(
                f"ACP '{method}' timed out awaiting response.",
                stage=stage,
                retryable=True,
            ) from exc

    async def send_notification(
        self, *, method: str, params: Mapping[str, Any]
    ) -> None:
        if self.closed or not self.handle.is_running or self.handle.is_write_corrupted:
            return
        frame = {
            "jsonrpc": "2.0",
            "method": method,
            "params": dict(params),
        }
        try:
            async with self.handle.acquire_write_slot(timeout=5.0) as writer:
                await writer.write_line(canonical_json_str(frame), timeout=5.0)
        except Exception:
            pass

    async def cancel_active_turn(self, *, reason: str = "turn_cancelled") -> None:
        """Send ACP `session/cancel` once first, then respond cancelled to each pending request."""
        if (
            self.external_session_id
            and self.handle.is_running
            and not self.handle.is_write_corrupted
        ):
            await self.send_notification(
                method="session/cancel",
                params={"sessionId": self.external_session_id},
            )
        for pend in list(self._pending_server_reqs.values()):
            pend.cancelled = True
            if pend.handle is not None:
                try:
                    await pend.handle.withdraw(
                        reason=InteractionEndReason.RUNTIME_CLOSED,
                        detail=reason,
                    )
                except Exception:
                    pass
            await self._write_cancel_reply_best_effort(pend)

    async def _write_cancel_reply_best_effort(self, pend: _PendingAcpRequest) -> None:
        if not self.handle.is_running or self.handle.is_write_corrupted:
            return
        if pend.method == "session/request_permission":
            reply: dict[str, Any] = {
                "id": pend.raw_rpc_id,
                "jsonrpc": "2.0",
                "result": {"outcome": {"outcome": "cancelled"}},
            }
        elif pend.method == "elicitation/create":
            reply = {
                "id": pend.raw_rpc_id,
                "jsonrpc": "2.0",
                "result": {"action": "cancel"},
            }
        else:
            return
        try:
            async with self.handle.acquire_write_slot(timeout=3.0) as writer:
                await writer.write_line(canonical_json_str(reply), timeout=3.0)
        except Exception:
            pass

    async def _write_rpc_error(
        self, *, raw_rpc_id: int | str, code: int, message: str
    ) -> None:
        if not self.handle.is_running or self.handle.is_write_corrupted:
            return
        reply = {
            "error": {"code": code, "message": message},
            "id": raw_rpc_id,
            "jsonrpc": "2.0",
        }
        try:
            async with self.handle.acquire_write_slot(timeout=5.0) as writer:
                await writer.write_line(canonical_json_str(reply), timeout=5.0)
        except Exception:
            pass

    async def _reader_loop(self) -> None:
        try:
            while not self.closed:
                raw_line = await self.handle.read_line()
                if raw_line is None:
                    stderr_tail = await self.handle.read_stderr_tail()
                    redacted = sanitize_diagnostic_text(
                        f"{self.driver_label} ACP process exited unexpectedly. stderr={stderr_tail}",
                        secret_values=self.secret_values,
                    )
                    err: Exception = (
                        DeliveryOutcomeUnknownError(
                            redacted, stage="post_dispatch_connection_lost"
                        )
                        if self._collecting_turn
                        else DriverExecutionError(
                            redacted, stage="acp_eof", retryable=True
                        )
                    )
                    self._fail_all_pending_rpcs(err)
                    return

                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    if self._collecting_turn and line[0] in "{[":
                        self._fail_all_pending_rpcs(
                            DeliveryOutcomeUnknownError(
                                f"{self.driver_label} ACP emitted corrupted JSON-RPC frame.",
                                stage="acp_protocol_corrupt",
                            )
                        )
                        return
                    continue
                if not isinstance(msg, dict):
                    if self._collecting_turn:
                        self._fail_all_pending_rpcs(
                            DeliveryOutcomeUnknownError(
                                f"{self.driver_label} ACP emitted non-object JSON-RPC frame.",
                                stage="acp_protocol_corrupt",
                            )
                        )
                        return
                    continue

                self.last_activity_monotonic = time.monotonic()

                # 1. Server -> Client Reverse Request (has BOTH method and non-null id)
                if "method" in msg and "id" in msg and msg["id"] is not None:
                    self._dispatch_inbound_request(msg)
                    continue

                # 2. Server -> Client Notification (has method, no id)
                if "method" in msg and "id" not in msg:
                    await self._dispatch_notification(msg)
                    continue

                # 3. Outbound RPC Response (has id, no method)
                if "id" in msg and msg["id"] is not None:
                    rid = msg["id"]
                    if type(rid) is int:
                        key = ("int", str(rid))
                    elif isinstance(rid, str):
                        key = ("str", rid)
                    else:
                        continue
                    fut = self._pending_rpcs.pop(key, None)
                    if fut is None or fut.done():
                        continue
                    err_obj = msg.get("error")
                    if err_obj is not None:
                        code = (
                            int(err_obj["code"])
                            if isinstance(err_obj, dict)
                            and isinstance(err_obj.get("code"), int)
                            else None
                        )
                        err_text = (
                            str(err_obj.get("message") or err_obj)
                            if isinstance(err_obj, dict)
                            else str(err_obj)
                        )
                        fut.set_exception(
                            AcpJsonRpcError(
                                code,
                                sanitize_diagnostic_text(
                                    err_text, secret_values=self.secret_values
                                ),
                            )
                        )
                    else:
                        res = msg.get("result")
                        if not isinstance(res, dict):
                            if self._collecting_turn:
                                fut.set_exception(
                                    DeliveryOutcomeUnknownError(
                                        f"{self.driver_label} ACP response missing valid object 'result'.",
                                        stage="acp_protocol_corrupt",
                                    )
                                )
                            else:
                                fut.set_result({})
                        else:
                            fut.set_result(res)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._fail_all_pending_rpcs(
                DeliveryOutcomeUnknownError(
                    sanitize_diagnostic_text(
                        f"{self.driver_label} ACP reader loop error: {exc}",
                        secret_values=self.secret_values,
                    ),
                    stage="acp_reader_error",
                )
            )

    def _fail_all_pending_rpcs(self, exc: Exception) -> None:
        for _k, fut in list(self._pending_rpcs.items()):
            if not fut.done():
                fut.set_exception(exc)
        self._pending_rpcs.clear()

    async def _dispatch_notification(self, msg: Mapping[str, Any]) -> None:
        if msg.get("method") != "session/update":
            return
        p_obj = msg.get("params")
        upd = p_obj.get("update") if isinstance(p_obj, Mapping) else None
        if not isinstance(upd, Mapping):
            return
        if (
            p_obj.get("sessionId")
            and self.external_session_id
            and p_obj["sessionId"] != self.external_session_id
        ):
            return
        u_kind = str(upd.get("sessionUpdate") or "")
        if (
            not self._confirmed_prompt
            and self.active_input_id
            and self._written_prompt in self._pending_rpcs
            and self.external_session_id
            and p_obj.get("sessionId") == self.external_session_id
        ):
            # ACP permits one active prompt. Loading history, metadata changes, and
            # tool updates from an older turn do not prove receipt of this input.
            content = upd.get("content")
            if (
                u_kind == "agent_message_chunk"
                and isinstance(content, Mapping)
                and content.get("type") == "text"
                and isinstance(content.get("text"), str)
                and content["text"]
            ) or (
                u_kind == "tool_call"
                and isinstance(upd.get("toolCallId"), str)
                and upd["toolCallId"]
                and upd.get("status") in ("pending", "in_progress", "completed")
            ):
                self._confirmed_prompt = await self.callbacks.on_input_receipt(
                    RuntimeInputReceipt(
                        self.session_id,
                        self.runtime_instance_id,
                        self.active_input_id,
                        InputEvidence.ACP_TURN,
                    )
                )
        if u_kind == "agent_message_chunk":
            content = upd.get("content")
            if (
                isinstance(content, Mapping)
                and content.get("type") == "text"
                and content.get("text")
            ):
                txt = str(content["text"])
                if self._collecting_turn:
                    self._turn_assistant_chunks.append(txt)
                await self.callbacks.on_stream_event(
                    session_id=self.session_id,
                    runtime_instance_id=self.runtime_instance_id,
                    event=AgentStreamEvent(
                        kind=AgentDriverEventKind.TEXT_DELTA,
                        external_session_id=self.external_session_id or None,
                        text=txt,
                    ),
                )
        elif u_kind in {"tool_call", "tool_call_update"}:
            tcall_id = str(upd.get("toolCallId") or "").strip()
            tname = str(upd.get("name") or upd.get("title") or "").strip()
            tstatus = str(upd.get("status") or "").strip().lower()
            if tcall_id:
                existing = self._tool_call_cache.get(tcall_id, {})
                merged = dict(existing)
                for k in (
                    "toolCallId",
                    "title",
                    "name",
                    "kind",
                    "status",
                    "rawInput",
                    "locations",
                ):
                    if upd.get(k) is not None:
                        merged[k] = upd.get(k)
                self._tool_call_cache[tcall_id] = merged
                # Track pending ask_question immediately so unanswered prompts cannot contaminate the next turn.
                is_ask_tool = (
                    tname.lower() == "ask_question"
                    or str(merged.get("name") or "").lower() == "ask_question"
                    or "ask_question" in str(merged.get("title") or "").lower()
                )
                if is_ask_tool:
                    if tstatus in {"pending", "in_progress", ""}:
                        self._pending_ask_tool_calls.add(tcall_id)
                    elif tstatus in {"completed", "failed", "cancelled", "rejected"}:
                        self._pending_ask_tool_calls.discard(tcall_id)
            if u_kind == "tool_call":
                await self.callbacks.on_stream_event(
                    session_id=self.session_id,
                    runtime_instance_id=self.runtime_instance_id,
                    event=AgentStreamEvent(
                        kind=AgentDriverEventKind.TOOL_USE,
                        external_session_id=self.external_session_id or None,
                        tool_name=tname,
                        tool_call_id=tcall_id,
                    ),
                )

    def _dispatch_inbound_request(self, msg: Mapping[str, Any]) -> None:
        raw_id = msg["id"]
        if type(raw_id) is not int and not (isinstance(raw_id, str) and raw_id):
            return
        method = str(msg.get("method") or "")
        params = msg.get("params") if isinstance(msg.get("params"), Mapping) else {}

        # Startup/config phase (not_started): NEVER open human approval, fail closed!
        if not self.accepting_interactions:
            if method == "session/request_permission":
                asyncio.create_task(
                    self._write_cancel_reply_best_effort(
                        _PendingAcpRequest(
                            key=NativeRequestKey.from_rpc_id(
                                session_id=self.session_id,
                                runtime_instance_id=self.runtime_instance_id,
                                rpc_id=raw_id,
                            ),
                            raw_rpc_id=raw_id,
                            method=method,
                        )
                    )
                )
            elif method == "elicitation/create":
                asyncio.create_task(
                    self._write_cancel_reply_best_effort(
                        _PendingAcpRequest(
                            key=NativeRequestKey.from_rpc_id(
                                session_id=self.session_id,
                                runtime_instance_id=self.runtime_instance_id,
                                rpc_id=raw_id,
                            ),
                            raw_rpc_id=raw_id,
                            method=method,
                        )
                    )
                )
            else:
                asyncio.create_task(
                    self._write_rpc_error(
                        raw_rpc_id=raw_id,
                        code=ACP_METHOD_NOT_FOUND,
                        message=f"Method '{method}' rejected during startup phase.",
                    )
                )
            return

        if method not in {"session/request_permission", "elicitation/create"}:
            asyncio.create_task(
                self._write_rpc_error(
                    raw_rpc_id=raw_id,
                    code=ACP_METHOD_NOT_FOUND,
                    message=f"Method '{method}' is not supported by Multi-Agent MCP ACP driver.",
                )
            )
            return

        if method == "elicitation/create" and not self.supports_elicitation_form:
            asyncio.create_task(
                self._write_rpc_error(
                    raw_rpc_id=raw_id,
                    code=ACP_METHOD_NOT_FOUND,
                    message="Driver does not declare ACP elicitation form support.",
                )
            )
            return

        # Verify sessionId matches active bound session!
        req_sid = str(params.get("sessionId") or "").strip()
        if req_sid and self.external_session_id and req_sid != self.external_session_id:
            asyncio.create_task(
                self._write_rpc_error(
                    raw_rpc_id=raw_id,
                    code=ACP_INVALID_PARAMS,
                    message="ACP reverse request sessionId mismatch.",
                )
            )
            return

        key = NativeRequestKey.from_rpc_id(
            session_id=self.session_id,
            runtime_instance_id=self.runtime_instance_id,
            rpc_id=raw_id,
        )
        if key in self._pending_server_reqs:
            return
        pend = _PendingAcpRequest(key=key, raw_rpc_id=raw_id, method=method)
        self._pending_server_reqs[key] = pend
        pend.task = asyncio.create_task(
            self._handle_inbound_interaction(pend, dict(params))
        )

    async def _handle_inbound_interaction(
        self, pend: _PendingAcpRequest, params: dict[str, Any]
    ) -> None:
        try:
            native_interaction: NativeInteraction
            perm_opt_map: dict[str, str] = {}
            parsed_form: _ParsedElicitationForm | None = None

            blocking = (
                BlockingScope(
                    kind=BlockingScopeKind.BLOCKED_INPUTS,
                    input_ids=(self.active_input_id,),
                )
                if self.active_input_id is not None
                else BlockingScope(BlockingScopeKind.BLOCKED_RUNTIME)
            )

            if pend.method == "session/request_permission":
                built = build_acp_permission_request(
                    params=params,
                    cached_tool_calls=self._tool_call_cache,
                    secret_values=self.secret_values,
                )
                if built is None:
                    await self._write_cancel_reply_best_effort(pend)
                    return
                perm_req, perm_opt_map = built
                native_interaction = NativeInteraction(
                    key=pend.key,
                    kind=InteractionKind.PERMISSION,
                    native_method="session/request_permission",
                    external_session_id=self.external_session_id or None,
                    native_item_id=perm_req.tool_call_id,
                    blocking_scope=blocking,
                    permission=perm_req,
                )
            else:
                parsed_form = parse_acp_elicitation_form(
                    params=params,
                    secret_values=self.secret_values,
                )
                if parsed_form is None:
                    await self._write_cancel_reply_best_effort(pend)
                    return
                # Formal elicitation/create received; clear pending ask_question tracking once answered.
                tcall_id = parsed_form.request.tool_call_id
                native_interaction = NativeInteraction(
                    key=pend.key,
                    kind=InteractionKind.USER_INPUT,
                    native_method="elicitation/create",
                    external_session_id=self.external_session_id or None,
                    native_item_id=tcall_id,
                    blocking_scope=blocking,
                    user_input=parsed_form.request,
                )

            if pend.cancelled or self.closed:
                return

            try:
                ihandle = await self.callbacks.interactions.open(native_interaction)
            except Exception:
                if not pend.cancelled and not self.closed:
                    await self._write_cancel_reply_best_effort(pend)
                return

            pend.handle = ihandle
            if pend.cancelled:
                await ihandle.withdraw(
                    reason=InteractionEndReason.RUNTIME_CLOSED,
                    detail="cancelled_before_open_completed",
                )
                return

            wait_res = await ihandle.wait_response()
            if pend.cancelled or self.closed:
                return
            if isinstance(wait_res, InteractionEnd) and wait_res.reason in {
                InteractionEndReason.NATIVE_CANCELLED,
                InteractionEndReason.NATIVE_RESOLVED,
                InteractionEndReason.RUNTIME_CLOSED,
            }:
                return

            try:
                async with self.handle.acquire_write_slot(timeout=15.0) as writer:
                    if pend.cancelled or self.closed:
                        return
                    permit = await ihandle.begin_write()
                    if isinstance(permit, WriteGranted):
                        if isinstance(permit.response, PermissionResponse):
                            assert permit.response.option_key is not None
                            opt_id = perm_opt_map.get(permit.response.option_key)
                            if not opt_id:
                                await ihandle.finish_write(
                                    purpose=WritePurpose.HUMAN_RESPONSE,
                                    result=WriteResult.NOT_WRITTEN,
                                    detail="missing_option_id",
                                )
                                return
                            reply_frame: dict[str, Any] = {
                                "id": pend.raw_rpc_id,
                                "jsonrpc": "2.0",
                                "result": {
                                    "outcome": {
                                        "optionId": opt_id,
                                        "outcome": "selected",
                                    }
                                },
                            }
                        else:
                            assert isinstance(permit.response, InputResponse)
                            assert parsed_form is not None
                            if permit.response.action is UserInputAction.DECLINE:
                                form_res: dict[str, Any] = {"action": "decline"}
                            elif permit.response.action is UserInputAction.CANCEL:
                                form_res = {"action": "cancel"}
                            else:
                                content_map: dict[str, Any] = {}
                                for ans in permit.response.answers:
                                    pt = parsed_form.prop_types.get(ans.question_key)
                                    if pt == "single":
                                        if ans.option_keys:
                                            content_map[ans.question_key] = (
                                                ans.option_keys[0]
                                            )
                                    elif pt == "multi":
                                        if ans.option_keys:
                                            content_map[ans.question_key] = list(
                                                ans.option_keys
                                            )
                                    elif pt == "string":
                                        if ans.text is not None and ans.text != "":
                                            content_map[ans.question_key] = ans.text
                                form_res = {
                                    "action": "accept",
                                    "content": content_map,
                                }
                            reply_frame = {
                                "id": pend.raw_rpc_id,
                                "jsonrpc": "2.0",
                                "result": form_res,
                            }
                            if parsed_form.request.tool_call_id:
                                self._pending_ask_tool_calls.discard(
                                    parsed_form.request.tool_call_id
                                )

                        await write_interaction_frame(
                            writer,
                            ihandle,
                            frame=reply_frame,
                            purpose=WritePurpose.HUMAN_RESPONSE,
                        )
                    elif isinstance(permit, WriteDenied) and permit.cleanup_permitted:
                        if pend.cancelled or self.closed:
                            await ihandle.finish_write(
                                purpose=WritePurpose.PROTOCOL_CLEANUP,
                                result=WriteResult.NOT_WRITTEN,
                                detail="cancelled_before_cleanup",
                            )
                            return
                        if pend.method == "session/request_permission":
                            cleanup_frame: dict[str, Any] = {
                                "id": pend.raw_rpc_id,
                                "jsonrpc": "2.0",
                                "result": {"outcome": {"outcome": "cancelled"}},
                            }
                        else:
                            cleanup_frame = {
                                "id": pend.raw_rpc_id,
                                "jsonrpc": "2.0",
                                "result": {"action": "cancel"},
                            }
                        await write_interaction_frame(
                            writer,
                            ihandle,
                            frame=cleanup_frame,
                            purpose=WritePurpose.PROTOCOL_CLEANUP,
                        )
            except DriverExecutionError:
                await ihandle.finish_write(
                    purpose=WritePurpose.HUMAN_RESPONSE,
                    result=WriteResult.NOT_WRITTEN,
                    detail="write_slot_unavailable",
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "ACP inbound interaction handler failed for session_id=%s method=%s",
                self.session_id,
                pend.method,
            )
        finally:
            if self._pending_server_reqs.get(pend.key) is pend:
                self._pending_server_reqs.pop(pend.key, None)

    async def aclose(
        self, *, send_cancel: bool = False, reason: str = "closed"
    ) -> None:
        if self.closed:
            return
        if send_cancel:
            await self.cancel_active_turn(reason=reason)
        self.closed = True
        pending_list = list(self._pending_server_reqs.values())
        self._pending_server_reqs.clear()
        current = asyncio.current_task()
        for pend in pending_list:
            pend.cancelled = True
            if pend.handle is not None:
                try:
                    await pend.handle.withdraw(
                        reason=InteractionEndReason.RUNTIME_CLOSED,
                        detail=reason,
                    )
                except Exception:
                    pass
            if (
                pend.task is not None
                and pend.task is not current
                and not pend.task.done()
            ):
                pend.task.cancel()
        if (
            self._reader_task is not None
            and self._reader_task is not current
            and not self._reader_task.done()
        ):
            self._reader_task.cancel()
        self._fail_all_pending_rpcs(
            DriverExecutionError(
                f"{self.driver_label} ACP connection closed ({reason}).",
                stage="acp_closed",
                retryable=False,
            )
        )
        for pend in pending_list:
            if pend.task is not None and pend.task is not current:
                try:
                    await pend.task
                except BaseException:
                    pass
        if self._reader_task is not None and self._reader_task is not current:
            try:
                await self._reader_task
            except BaseException:
                pass
