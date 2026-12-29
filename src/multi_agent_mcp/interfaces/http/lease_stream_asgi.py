"""Dedicated ASGI Response owning the entire `POST /api/v1/agent-auth/lease-stream` connection lifecycle.

Unlike Starlette's `StreamingResponse` (whose generator never runs if `http.response.start` fails
and which spawns its own `receive` reader), `LeaseStreamAsgiResponse`:
- Owns ASGI `receive()` exclusively (single consumer);
- Wraps `http.response.start`, NDJSON Frame 1 (`enrolled`), periodic `heartbeat` frames,
  server-side TTL expiry checks, and targeted `evict_event` termination in ONE `try ... finally`;
- Guarantees idempotent, cancellation-safe conditional atomic lease cleanup (`release_lease_if_current`)
  regardless of whether disconnect occurs before headers, during Frame 1, or mid-stream;
- Emits waiter notifications and SSE revocations ONLY when `released is True`.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

import anyio
from starlette.responses import Response
from starlette.types import Receive, Scope, Send

from multi_agent_mcp.application.registry.lease_stream_registry import (
    ActiveLeaseStream,
    LeaseStreamRegistry,
    LeaseWaiterHub,
)
from multi_agent_mcp.domain.canonical import canonical_json_str, now_ms

logger = logging.getLogger("multi_agent_mcp.lease_stream")


def _encode_ndjson_frame(obj: dict[str, Any]) -> bytes:
    return (canonical_json_str(obj) + "\n").encode("utf-8")


async def finish_lease_operation(task: asyncio.Task[Any]) -> None:
    """Keep the original worker as the sole owner even after a disconnect."""
    with anyio.CancelScope(shield=True):
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break


class LeaseStreamAsgiResponse(Response):
    """Single-owner ASGI NDJSON streaming response for an enrolled AgentSession lease."""

    media_type = "application/x-ndjson"

    def __init__(
        self,
        *,
        enroll_result: dict[str, Any],
        active_stream: ActiveLeaseStream,
        registry: LeaseStreamRegistry,
        waiter_hub: LeaseWaiterHub,
        release_lease_fn: Callable[[int, str], dict[str, Any]],
        on_released: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.status_code = 200
        self.media_type = "application/x-ndjson"
        self.background = None
        self.init_headers(
            {
                "Cache-Control": "no-cache, no-store",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            }
        )
        # Ensure Starlette NEVER emits a Content-Length header on a streaming NDJSON response.
        self.raw_headers = [
            (k, v) for (k, v) in self.raw_headers if k.lower() != b"content-length"
        ]
        self._enroll_result = enroll_result
        self._stream = active_stream
        self._registry = registry
        self._waiter_hub = waiter_hub
        self._release_lease_fn = release_lease_fn
        self._on_released = on_released
        self._cleaned_up = False

    def cleanup_sync(self) -> dict[str, Any] | None:
        """Idempotent synchronous cleanup (also callable if ASGI response is abandoned before `__call__`)."""
        if self._cleaned_up:
            return None
        self._cleaned_up = True
        self._registry.unregister(self._stream.lease_id)
        try:
            res = self._release_lease_fn(self._stream.session_id, self._stream.lease_id)
        except Exception:
            logger.exception(
                "lease_stream.cleanup_error session_id=%s lease_id=%s",
                self._stream.session_id,
                self._stream.lease_id,
            )
            return None
        if res.get("released") is True:
            self._waiter_hub.notify(
                session_id=self._stream.session_id,
                enrollment_id=self._stream.enrollment_id,
                identity_key_sha256=self._stream.identity_key_sha256,
            )
            if self._on_released is not None:
                try:
                    self._on_released(res)
                except Exception:
                    pass
        return res

    async def release(self) -> None:
        if self._cleaned_up:
            return
        # Release has its own worker admission, even when the regular DB queue is full.
        task = asyncio.create_task(asyncio.to_thread(self.cleanup_sync))
        await finish_lease_operation(task)
        task.result()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        _ = scope
        disconnected_ev = asyncio.Event()

        async def _watch_disconnect() -> None:
            try:
                while True:
                    msg = await receive()
                    if msg.get("type") == "http.disconnect":
                        disconnected_ev.set()
                        return
            except BaseException:
                disconnected_ev.set()
                return

        disconnect_task = asyncio.create_task(_watch_disconnect())
        try:
            # 1. Send HTTP 200 response headers FIRST inside protected try...finally (catches header-send ClientDisconnect!)
            await send(
                {
                    "type": "http.response.start",
                    "status": self.status_code,
                    "headers": self.raw_headers,
                }
            )

            # 2. Immediately send Frame 1 carrying complete enrollment result + seq=0 challenge!
            frame1_payload = {
                "bearer_token": self._enroll_result["bearer_token"],
                "event": "enrolled",
                "heartbeat_challenge": self._stream.latest_challenge,
                "heartbeat_interval_seconds": self._stream.effective_heartbeat_seconds,
                "heartbeat_seq": self._stream.latest_seq,
                "lease_expires_at_ms": self._enroll_result["lease_expires_at_ms"],
                "lease_id": self._enroll_result["lease_id"],
                "lease_ttl_seconds": self._enroll_result["lease_ttl_seconds"],
                "ok": True,
                "replayed": self._enroll_result["replayed"],
                "resume_secret": self._enroll_result["resume_secret"],
                "resumed": self._enroll_result["resumed"],
                "revoked_ticket_ids": self._enroll_result["revoked_ticket_ids"],
                "session": self._enroll_result["session"],
                "ticket": self._enroll_result["ticket"],
            }
            await send(
                {
                    "type": "http.response.body",
                    "body": _encode_ndjson_frame(frame1_payload),
                    "more_body": True,
                }
            )

            # 3. Active heartbeat & lifecycle wait loop
            hb_interval = max(0.05, float(self._stream.effective_heartbeat_seconds))
            while (
                not disconnected_ev.is_set() and not self._stream.evict_event.is_set()
            ):
                # Check server-side lease TTL expiry before sleeping full heartbeat interval
                t_now = now_ms()
                remaining_ttl_sec = (self._stream.lease_expires_at_ms - t_now) / 1000.0
                if remaining_ttl_sec <= 0:
                    try:
                        await send(
                            {
                                "type": "http.response.body",
                                "body": _encode_ndjson_frame(
                                    {
                                        "event": "lease_expired",
                                        "lease_id": self._stream.lease_id,
                                        "server_time_ms": t_now,
                                    }
                                ),
                                "more_body": False,
                            }
                        )
                    except Exception:
                        pass
                    return

                wait_slice = min(hb_interval, max(0.05, remaining_ttl_sec))
                disc_waiter = asyncio.create_task(disconnected_ev.wait())
                evict_waiter = asyncio.create_task(self._stream.evict_event.wait())
                try:
                    done, pending = await asyncio.wait(
                        {disc_waiter, evict_waiter},
                        timeout=wait_slice,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    for t in (disc_waiter, evict_waiter):
                        if not t.done():
                            t.cancel()
                            try:
                                await t
                            except BaseException:
                                pass

                if disconnected_ev.is_set():
                    return

                if self._stream.evict_event.is_set():
                    try:
                        await send(
                            {
                                "type": "http.response.body",
                                "body": _encode_ndjson_frame(
                                    {
                                        "event": "lease_revoked",
                                        "lease_id": self._stream.lease_id,
                                        "reason": self._stream.evict_reason
                                        or "lease_revoked",
                                        "server_time_ms": now_ms(),
                                    }
                                ),
                                "more_body": False,
                            }
                        )
                    except Exception:
                        pass
                    return

                # Timeout elapsed: check expiry again, else rotate monotonic challenge & push heartbeat frame
                t_now = now_ms()
                if self._registry.is_expired(self._stream.lease_id, current_ms=t_now):
                    try:
                        await send(
                            {
                                "type": "http.response.body",
                                "body": _encode_ndjson_frame(
                                    {
                                        "event": "lease_expired",
                                        "lease_id": self._stream.lease_id,
                                        "server_time_ms": t_now,
                                    }
                                ),
                                "more_body": False,
                            }
                        )
                    except Exception:
                        pass
                    return

                rotated = self._registry.rotate_challenge(self._stream.lease_id)
                if rotated is None:
                    return
                seq, challenge = rotated
                hb_frame = _encode_ndjson_frame(
                    {
                        "challenge": challenge,
                        "event": "heartbeat",
                        "lease_id": self._stream.lease_id,
                        "seq": seq,
                        "server_time_ms": t_now,
                    }
                )
                await send(
                    {
                        "type": "http.response.body",
                        "body": hb_frame,
                        "more_body": True,
                    }
                )
        except BaseException:
            # Any ClientDisconnect, write failure, BrokenPipeError, or CancelledError falls straight into finally!
            pass
        finally:
            if not disconnect_task.done():
                disconnect_task.cancel()
                try:
                    await disconnect_task
                except BaseException:
                    pass
            await self.release()
