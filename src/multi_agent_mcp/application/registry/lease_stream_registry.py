"""Process-local HTTP Streaming lease registry, monotonic challenge tracker, and cross-thread waiter hub.

Strictly tracks live stream lifecycles, challenge anti-replay, and wakeup notifications.
Authoritative lease & authorization state ALWAYS lives in SQLite (`agent_session.active_lease_id`).
"""

from __future__ import annotations

import asyncio
import hmac
import secrets
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from multi_agent_mcp.domain.canonical import now_ms

_CHALLENGE_PREFIX = "lch_"


def mint_lease_challenge() -> str:
    return f"{_CHALLENGE_PREFIX}{secrets.token_urlsafe(24)}"


@dataclass
class ActiveLeaseStream:
    """In-memory handle for one live `POST /api/v1/agent-auth/lease-stream` connection."""

    lease_id: str
    session_id: int
    enrollment_id: str
    identity_key_sha256: str | None
    lease_expires_at_ms: int
    effective_heartbeat_seconds: float
    evict_event: asyncio.Event
    evict_reason: str | None = None
    latest_seq: int = 0
    latest_challenge: str = field(default_factory=mint_lease_challenge)
    prev_seq: int | None = None
    prev_challenge: str | None = None
    last_consumed_seq: int = -1
    last_consumed_rotate: bool | None = None
    last_consumed_receipt: dict[str, Any] | None = None
    # This lock is local to renew callers. Heartbeats and disconnects never wait on SQLite.
    renewal_lock: threading.Lock = field(
        default_factory=threading.Lock, repr=False, compare=False
    )


class LeaseStreamRegistry:
    """Thread-safe registry binding active HTTP Streaming lease connections to monotonic challenge verification & targeted eviction."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._streams: dict[str, ActiveLeaseStream] = {}
        self._shutting_down: bool = False
        self._shutdown_reason: str = "server_shutdown"

    def bind_event_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        with self._lock:
            self._loop = loop
            self._shutting_down = False

    def is_shutting_down(self) -> bool:
        with self._lock:
            return self._shutting_down

    def active_count(self) -> int:
        with self._lock:
            return len(self._streams)

    def register(
        self,
        *,
        lease_id: str,
        session_id: int,
        enrollment_id: str,
        identity_key_sha256: str | None,
        lease_expires_at_ms: int,
        effective_heartbeat_seconds: float,
    ) -> ActiveLeaseStream:
        ev = asyncio.Event()
        stream = ActiveLeaseStream(
            lease_id=lease_id,
            session_id=session_id,
            enrollment_id=enrollment_id,
            identity_key_sha256=identity_key_sha256,
            lease_expires_at_ms=lease_expires_at_ms,
            effective_heartbeat_seconds=effective_heartbeat_seconds,
            evict_event=ev,
        )
        with self._lock:
            if self._shutting_down:
                stream.evict_reason = self._shutdown_reason
                ev.set()
            self._streams[lease_id] = stream
        return stream

    def unregister(self, lease_id: str) -> ActiveLeaseStream | None:
        with self._lock:
            return self._streams.pop(lease_id, None)

    def get(self, lease_id: str) -> ActiveLeaseStream | None:
        with self._lock:
            return self._streams.get(lease_id)

    def rotate_challenge(self, lease_id: str) -> tuple[int, str] | None:
        """Advance monotonic sequence and mint a fresh challenge for the next heartbeat frame."""
        with self._lock:
            stream = self._streams.get(lease_id)
            if stream is None:
                return None
            stream.prev_seq = stream.latest_seq
            stream.prev_challenge = stream.latest_challenge
            stream.latest_seq += 1
            stream.latest_challenge = mint_lease_challenge()
            return stream.latest_seq, stream.latest_challenge

    def check_renew_challenge(
        self,
        *,
        lease_id: str,
        lease_seq: int,
        lease_challenge: str,
        rotate_ticket: bool,
    ) -> tuple[str, dict[str, Any] | None]:
        """Validate monotonic `(lease_seq, lease_challenge)` for an active stream.

        Returns:
        - `("ok", None)` when the challenge is fresh and matches current or previous frame;
        - `("replay", cached_receipt)` when exact `(lease_id, lease_seq, rotate_ticket)` is retried;
        - `("invalid", None)` when the stream is absent, shutting down, seq already consumed, or challenge mismatches.
        """
        with self._lock:
            stream = self._streams.get(lease_id)
            if (
                stream is None
                or self._shutting_down
                or stream.evict_reason is not None
                or stream.lease_expires_at_ms <= now_ms()
            ):
                return "invalid", None

            matched = False
            if lease_seq == stream.latest_seq and hmac.compare_digest(
                lease_challenge, stream.latest_challenge
            ):
                matched = True
            elif (
                stream.prev_seq is not None
                and stream.prev_challenge is not None
                and lease_seq == stream.prev_seq
                and hmac.compare_digest(lease_challenge, stream.prev_challenge)
            ):
                matched = True

            if not matched:
                return "invalid", None

            if lease_seq == stream.last_consumed_seq:
                if (
                    stream.last_consumed_rotate == rotate_ticket
                    and stream.last_consumed_receipt is not None
                ):
                    return "replay", dict(stream.last_consumed_receipt)
                return "invalid", None

            if lease_seq < stream.last_consumed_seq:
                return "invalid", None

            return "ok", None

    def record_renew_success(
        self,
        *,
        lease_id: str,
        lease_seq: int,
        rotate_ticket: bool,
        new_lease_expires_at_ms: int,
        receipt: dict[str, Any],
    ) -> None:
        with self._lock:
            stream = self._streams.get(lease_id)
            if stream is None:
                return
            if lease_seq >= stream.last_consumed_seq:
                stream.last_consumed_seq = lease_seq
                stream.last_consumed_rotate = rotate_ticket
                stream.last_consumed_receipt = dict(receipt)
            if new_lease_expires_at_ms > stream.lease_expires_at_ms:
                stream.lease_expires_at_ms = new_lease_expires_at_ms

    def is_expired(self, lease_id: str, *, current_ms: int | None = None) -> bool:
        t_now = current_ms if current_ms is not None else now_ms()
        with self._lock:
            stream = self._streams.get(lease_id)
            if stream is None:
                return True
            return t_now >= stream.lease_expires_at_ms

    def _signal_event_threadsafe(
        self, loop: asyncio.AbstractEventLoop | None, ev: asyncio.Event
    ) -> None:
        if loop is None or loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            ev.set()
        else:
            try:
                loop.call_soon_threadsafe(ev.set)
            except RuntimeError:
                pass

    def evict_leases(
        self, lease_ids: tuple[str, ...] | list[str], *, reason: str
    ) -> int:
        """Thread-safely signal ONLY the exact specified `lease_id` streams to terminate (never broadcasts by session!)."""
        if not lease_ids:
            return 0
        targets: list[asyncio.Event] = []
        with self._lock:
            loop = self._loop
            for lid in lease_ids:
                stream = self._streams.get(lid)
                if stream is not None:
                    if stream.evict_reason is None:
                        stream.evict_reason = reason
                    targets.append(stream.evict_event)
        for ev in targets:
            self._signal_event_threadsafe(loop, ev)
        return len(targets)

    def begin_shutdown(self, *, reason: str = "server_shutdown") -> int:
        """Stop accepting new lease streams and signal all active streams to drain BEFORE Uvicorn waits on connections."""
        targets: list[asyncio.Event] = []
        with self._lock:
            self._shutting_down = True
            self._shutdown_reason = reason
            loop = self._loop
            for stream in self._streams.values():
                if stream.evict_reason is None:
                    stream.evict_reason = reason
                targets.append(stream.evict_event)
        for ev in targets:
            self._signal_event_threadsafe(loop, ev)
        return len(targets)


class LeaseWaiterHub:
    """Thread-safe in-process wakeup hub accelerating bounded lease handover waits (never an auth source of truth)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._waiters: dict[tuple[Any, ...], set[asyncio.Event]] = {}

    def bind_event_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        with self._lock:
            self._loop = loop

    @staticmethod
    def session_key(session_id: int) -> tuple[str, int]:
        return ("session", session_id)

    @staticmethod
    def identity_key(enrollment_id: str, key_sha256: str) -> tuple[str, str, str]:
        return ("identity", enrollment_id, key_sha256)

    def subscribe(
        self, keys: list[tuple[Any, ...]]
    ) -> tuple[asyncio.Event, Callable[[], None]]:
        ev = asyncio.Event()
        unique_keys = list(dict.fromkeys(keys))
        with self._lock:
            for k in unique_keys:
                self._waiters.setdefault(k, set()).add(ev)

        def _unsubscribe() -> None:
            with self._lock:
                for k in unique_keys:
                    bucket = self._waiters.get(k)
                    if bucket is not None:
                        bucket.discard(ev)
                        if not bucket:
                            self._waiters.pop(k, None)

        return ev, _unsubscribe

    def notify(
        self,
        *,
        session_id: int | None = None,
        enrollment_id: str | None = None,
        identity_key_sha256: str | None = None,
    ) -> int:
        keys: list[tuple[Any, ...]] = []
        if session_id is not None:
            keys.append(self.session_key(session_id))
        if enrollment_id is not None and identity_key_sha256 is not None:
            keys.append(self.identity_key(enrollment_id, identity_key_sha256))
        if not keys:
            return 0
        events: list[asyncio.Event] = []
        with self._lock:
            loop = self._loop
            for k in keys:
                bucket = self._waiters.get(k)
                if bucket:
                    events.extend(bucket)
        if not events or loop is None or loop.is_closed():
            return 0
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        for ev in events:
            if running is loop:
                ev.set()
            else:
                try:
                    loop.call_soon_threadsafe(ev.set)
                except RuntimeError:
                    pass
        return len(events)

    def wake_all(self) -> None:
        events: list[asyncio.Event] = []
        with self._lock:
            loop = self._loop
            for bucket in self._waiters.values():
                events.extend(bucket)
        if not events or loop is None or loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        for ev in events:
            if running is loop:
                ev.set()
            else:
                try:
                    loop.call_soon_threadsafe(ev.set)
                except RuntimeError:
                    pass
