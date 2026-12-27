"""Signed HTTP Push delivery adapter supporting chat_messages, group_invitation, and chatless approval_result."""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Mapping
from typing import Any

import httpx

from multi_agent_mcp.domain.canonical import (
    canonical_json_bytes,
    canonical_sha256,
    format_entity_id,
    now_ms,
)
from multi_agent_mcp.domain.diagnostics import sanitize_diagnostic_text
from multi_agent_mcp.domain.errors import DriverExecutionError
from multi_agent_mcp.domain.model.agent import (
    AgentDriverKind,
    HttpPushEnvConfig,
    HttpTransport,
    ModelCatalogProjection,
    RegisteredAgent,
)
from multi_agent_mcp.domain.model.delivery import (
    ActiveRuntimeSnapshot,
    AgentConversationSummary,
    AgentDriverEventKind,
    AgentPrivateHistoryMessage,
    AgentStreamEvent,
    DeliveryGuarantee,
    DeliveryKind,
    DriverCapabilities,
    ExecutionStatus,
    NativeExecutionTarget,
    RuntimeExecutionOutcome,
    RuntimeInputSubmission,
    RuntimeSubmitAck,
)
from multi_agent_mcp.domain.ports.driver import RuntimeEventCallbacks

_HTTP_PUSH_CAPABILITIES = DriverCapabilities(
    supports_mid_turn_input=False,
    supports_warm_process=False,
    max_in_flight_inputs=1,
    supports_concurrent_executors=False,
    delivery_guarantee=DeliveryGuarantee.SESSION_QUEUE_ACCEPTED,
    supports_model_listing=False,
    supports_managed_execution=False,
    interaction_kinds=frozenset(),
)


class HttpPushDeliveryAdapter:
    """Delivers signed business envelopes over HTTP with strict `accepted=true` + `delivery_id` ack verification."""

    def __init__(
        self,
        *,
        secret_references: Mapping[str, str] | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._secrets = dict(secret_references or {})
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient()

    @property
    def driver_kind(self) -> AgentDriverKind:
        return AgentDriverKind.HTTP_PUSH

    @property
    def capabilities(self) -> DriverCapabilities:
        return _HTTP_PUSH_CAPABILITIES

    def compute_runtime_fingerprint(
        self,
        *,
        submission: RuntimeInputSubmission,
    ) -> str:
        return canonical_sha256(
            {
                "driver_config": submission.agent.driver_config.to_dict(),
                "driver_kind": self.driver_kind.value,
                "transport": submission.agent.transport.to_dict(),
            }
        )

    async def observe_execution(
        self, *, agent: RegisteredAgent, targets: tuple[NativeExecutionTarget, ...]
    ) -> dict[str, ExecutionStatus]:
        return {t.external_session_id: ExecutionStatus.UNKNOWN for t in targets}

    def get_active_runtime_state(
        self, *, session_id: int
    ) -> ActiveRuntimeSnapshot | None:
        _ = session_id
        return None

    def list_active_runtime_snapshots(
        self, *, agent_id: int | None = None
    ) -> tuple[ActiveRuntimeSnapshot, ...]:
        _ = agent_id
        return ()

    async def list_models(self, *, agent: RegisteredAgent) -> ModelCatalogProjection:
        return ModelCatalogProjection(
            status="unsupported",
            completeness="unknown",
            fetched_at_ms=now_ms(),
            models=(),
            error="HTTP push agents do not support model catalog probing.",
        )

    async def reap_idle_runtimes(
        self,
        *,
        idle_ttl_seconds: float,
        callbacks: RuntimeEventCallbacks,
    ) -> int:
        _ = idle_ttl_seconds, callbacks
        return 0

    async def submit_input(
        self,
        submission: RuntimeInputSubmission,
        *,
        callbacks: RuntimeEventCallbacks,
    ) -> RuntimeSubmitAck:
        transport = submission.agent.transport
        if not isinstance(transport, HttpTransport):
            raise DriverExecutionError(
                "HttpPushDeliveryAdapter requires HttpTransport.",
                stage="driver_config",
                retryable=False,
            )
        cfg = submission.agent.driver_config
        proto_ver = cfg.protocol_version if isinstance(cfg, HttpPushEnvConfig) else "v1"

        # Pure business payload: NEVER embeds Bearer credentials or mcp_endpoint.
        session_wire_id = format_entity_id(
            submission.session.session_id, entity_kind="session"
        )
        chat_wire_id = (
            format_entity_id(submission.chat_id, entity_kind="chat")
            if submission.chat_id is not None
            else None
        )
        body_obj: dict[str, Any] = {
            "approval_request_id": submission.approval_request_id,
            "chat_id": chat_wire_id,
            "delivery_id": submission.delivery_id,
            "delivery_kind": submission.delivery_kind.value,
            "delivery_timing": submission.delivery_timing.value,
            "envelope": submission.prompt_envelope,
            "external_session_id": submission.session.external_session_id,
            "input_id": submission.input_id,
            "protocol_version": proto_ver,
            "session_id": session_wire_id,
        }
        raw_body = canonical_json_bytes(body_obj)
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "X-MultiAgent-Delivery-Id": submission.delivery_id,
            "X-MultiAgent-Delivery-Kind": submission.delivery_kind.value,
            "X-MultiAgent-Delivery-Timing": submission.delivery_timing.value,
            "X-MultiAgent-Protocol-Version": proto_ver,
            "X-MultiAgent-Session-Id": session_wire_id,
        }
        for k, v in transport.extra_headers.items():
            headers[k] = v

        if transport.signing_secret_ref is not None:
            secret_value = self._secrets.get(transport.signing_secret_ref)
            if not secret_value:
                raise DriverExecutionError(
                    f"Missing signing secret for credential_ref '{transport.signing_secret_ref}'.",
                    stage="http_push_signing",
                    retryable=False,
                )
            sig = hmac.new(
                secret_value.encode("utf-8"),
                raw_body,
                hashlib.sha256,
            ).hexdigest()
            headers["X-MultiAgent-Signature-SHA256"] = sig

        dispatch_started_ms = await callbacks.before_external_dispatch(
            session_id=submission.session.session_id,
            runtime_instance_id=None,
            delivery_id=submission.delivery_id,
            input_id=submission.input_id,
        )

        try:
            resp = await self._client.post(
                transport.callback_url,
                content=raw_body,
                headers=headers,
                timeout=transport.timeout_seconds,
            )
        except Exception as exc:
            raise DriverExecutionError(
                f"HTTP push delivery to '{transport.callback_url}' failed: {exc}",
                stage="http_push",
                retryable=True,
            ) from exc

        if not (200 <= resp.status_code < 300):
            raise DriverExecutionError(
                sanitize_diagnostic_text(
                    f"HTTP push endpoint returned HTTP {resp.status_code}: {resp.text[:256]}",
                    secret_values=self._secrets.values(),
                ),
                stage="http_push",
                retryable=True,
            )

        try:
            parsed = resp.json()
        except ValueError as exc:
            raise DriverExecutionError(
                f"HTTP push endpoint returned non-JSON acknowledgement: {resp.text[:256]}",
                stage="http_push_ack",
                retryable=True,
            ) from exc

        if not isinstance(parsed, dict):
            raise DriverExecutionError(
                "HTTP push acknowledgement must be a JSON object with accepted=true and matching delivery_id.",
                stage="http_push_ack",
                retryable=True,
            )
        if parsed.get("accepted") is not True:
            raise DriverExecutionError(
                f"HTTP push endpoint did not accept delivery '{submission.delivery_id}' (accepted={parsed.get('accepted')!r}).",
                stage="http_push_ack",
                retryable=True,
            )
        returned_delivery_id = parsed.get("delivery_id")
        if returned_delivery_id != submission.delivery_id:
            raise DriverExecutionError(
                f"HTTP push acknowledgement delivery_id mismatch: expected '{submission.delivery_id}', got {returned_delivery_id!r}.",
                stage="http_push_ack",
                retryable=True,
            )

        ack_payload: dict[str, Any] = {
            "body": parsed,
            "http_status": resp.status_code,
        }
        ext_id = submission.session.external_session_id
        returned_ext = parsed.get("external_session_id")
        if isinstance(returned_ext, str) and returned_ext.strip():
            ext_id = returned_ext.strip()
            await callbacks.on_session_bound(
                session_id=submission.session.session_id,
                runtime_instance_id=None,
                delivery_id=submission.delivery_id,
                external_session_id=ext_id,
            )
            await callbacks.on_stream_event(
                session_id=submission.session.session_id,
                runtime_instance_id=None,
                event=AgentStreamEvent(
                    kind=AgentDriverEventKind.SESSION_INIT,
                    external_session_id=ext_id,
                ),
            )

        if submission.delivery_kind is DeliveryKind.APPROVAL_RESULT:
            guarantee = DeliveryGuarantee.APPROVAL_RESULT_DISPATCHED
        elif submission.delivery_kind is DeliveryKind.GROUP_INVITATION:
            guarantee = DeliveryGuarantee.INVITATION_DISPATCHED
        else:
            guarantee = self.capabilities.delivery_guarantee

        outcome = RuntimeExecutionOutcome(
            session_id=submission.session.session_id,
            runtime_instance_id=None,
            settled_input_ids=(submission.input_id,),
            delivery_guarantee=guarantee,
            external_session_id=ext_id,
            ack_payload=ack_payload,
        )
        return RuntimeSubmitAck(
            runtime_instance_id=None,
            accepted_mid_turn=False,
            dispatch_started_at_ms=dispatch_started_ms,
            delivery_guarantee=guarantee,
            immediate_outcome=outcome,
        )

    async def list_conversations(
        self,
        *,
        agent: RegisteredAgent,
        workspace_root: str | None = None,
    ) -> tuple[AgentConversationSummary, ...]:
        raise DriverExecutionError(
            "HTTP push agents do not expose local conversation directory listing."
        )

    async def resolve_conversation_workspace(
        self, *, agent: RegisteredAgent, external_session_id: str
    ) -> AgentConversationSummary:
        raise DriverExecutionError(
            "HTTP push does not own native conversation workspaces."
        )

    async def read_private_history(
        self,
        *,
        agent: RegisteredAgent,
        external_session_id: str,
        workspace_root: str | None = None,
        limit: int = 50,
    ) -> tuple[AgentPrivateHistoryMessage, ...]:
        raise DriverExecutionError(
            "HTTP push agents do not expose managed private history reading."
        )

    async def close_session_runtime(
        self,
        *,
        session_id: int,
        reason: str = "closed",
        callbacks: RuntimeEventCallbacks | None = None,
    ) -> None:
        _ = session_id, reason, callbacks
        return None

    async def close_agent_runtimes(
        self,
        *,
        agent_id: int,
        reason: str = "agent_disabled",
        callbacks: RuntimeEventCallbacks | None = None,
    ) -> None:
        _ = agent_id, reason, callbacks
        return None

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()
