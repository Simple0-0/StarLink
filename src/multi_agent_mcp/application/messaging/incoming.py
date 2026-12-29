"""One request's incoming-message selection and process-local wakeups.

Signals are hints. The same database read authorizes the caller and resolves the
window on every wake, including the final check at a caller-defined deadline.
"""

from __future__ import annotations

import asyncio
import random
import threading
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from time import monotonic_ns
from typing import Any

from multi_agent_mcp.domain.canonical import now_ms
from multi_agent_mcp.domain.errors import (
    DomainError,
    DomainErrorCode,
    PermissionDeniedError,
)
from multi_agent_mcp.domain.model.common import ParticipationEpoch


@dataclass(slots=True)
class IncomingRead:
    epoch: ParticipationEpoch | None = None
    closed: bool = False
    final: bool = False
    expires_at_ms: int | None = None

    def bind(self, epoch: ParticipationEpoch) -> None:
        if self.epoch is None:
            self.epoch = epoch
        elif self.epoch != epoch:
            raise PermissionDeniedError("Original participation expired while waiting.")


class MessageWaiters:
    """Bounded listeners across the main and MCP-only event loops."""

    def __init__(self, capacity: int = 128):
        self._capacity = capacity
        self._lock = threading.Lock()
        self._closed = False
        self._listeners: dict[
            int, dict[asyncio.Event, tuple[asyncio.AbstractEventLoop, str]]
        ] = {}
        self._count = 0

    @property
    def count(self) -> int:
        with self._lock:
            return self._count

    def _require_open(self) -> None:
        if self._closed:
            raise DomainError(
                DomainErrorCode.SERVICE_SHUTTING_DOWN, "Service is stopping."
            )

    @contextmanager
    def _listen(self, chat_id: int, ticket_id: str) -> Iterator[asyncio.Event]:
        changed = asyncio.Event()
        with self._lock:
            self._require_open()
            if self._count >= self._capacity:
                raise DomainError(
                    DomainErrorCode.RUNTIME_BUSY,
                    "Message wait capacity reached.",
                    details={"retryable": True},
                )
            self._listeners.setdefault(chat_id, {})[changed] = (
                asyncio.get_running_loop(),
                ticket_id,
            )
            self._count += 1
        try:
            yield changed
        finally:
            with self._lock:
                group = self._listeners[chat_id]
                del group[changed]
                if not group:
                    del self._listeners[chat_id]
                self._count -= 1

    def notify(
        self, *, chat_id: int | None = None, ticket_id: str | None = None
    ) -> None:
        with self._lock:
            groups = (
                self._listeners.values()
                if chat_id is None
                else (self._listeners.get(chat_id, {}),)
            )
            targets = [
                (event, loop)
                for group in groups
                for event, (loop, ticket) in group.items()
                if ticket_id is None or ticket == ticket_id
            ]
        for event, loop in targets:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                # The target loop has already shut down.
                continue

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
        self.notify()

    async def receive(
        self,
        *,
        ticket_id: str,
        timeout_ms: int | None,
        query: Callable[[IncomingRead], Awaitable[dict[str, Any] | None]],
        disconnected: Callable[[], Awaitable[bool]] | None,
    ) -> dict[str, Any]:
        start = monotonic_ns()
        deadline = start + timeout_ms * 1_000_000 if timeout_ms is not None else None
        state = IncomingRead()

        def finish(result: dict[str, Any], matched: str) -> dict[str, Any]:
            outcome = (
                matched
                if result["messages"]
                else ("chat_closed" if state.closed else "timeout")
            )
            return {
                **result,
                "wait_outcome": outcome,
                "waited_ms": (monotonic_ns() - start) // 1_000_000,
            }

        self._require_open()
        first = await query(state)
        if first is not None:
            return finish(first, "immediate")
        assert state.epoch is not None
        with self._listen(state.epoch.chat_id, ticket_id) as event:
            # Register before the second read. Clear before each check so a
            # concurrent commit can only cause an extra check, never a missed one.
            while True:
                event.clear()
                self._require_open()
                if disconnected is not None and await disconnected():
                    raise asyncio.CancelledError()
                state.final = deadline is not None and monotonic_ns() >= deadline
                result = await query(state)
                if result is not None:
                    return finish(result, "matched")
                # Low-rate staggered revalidation covers revocation and lost signals.
                check = monotonic_ns() + random.randrange(1500, 2001) * 1_000_000
                if state.expires_at_ms is not None:
                    check = min(
                        check,
                        monotonic_ns()
                        + max(0, state.expires_at_ms - now_ms()) * 1_000_000,
                    )
                if deadline is not None:
                    check = min(check, deadline)
                while not event.is_set() and (interval := check - monotonic_ns()) > 0:
                    remaining = interval / 1_000_000_000
                    try:
                        await asyncio.wait_for(
                            event.wait(),
                            min(remaining, 0.25) if disconnected else remaining,
                        )
                    except TimeoutError:
                        if disconnected is not None and await disconnected():
                            raise asyncio.CancelledError() from None
