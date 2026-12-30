"""Bounded, cancellable wait for an inbox selection. A notification is only a hint."""

from __future__ import annotations

import asyncio
import random
import threading
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from time import monotonic_ns
from typing import Any

from multi_agent_mcp.domain.canonical import now_ms
from multi_agent_mcp.domain.errors import DomainError, DomainErrorCode
from multi_agent_mcp.domain.model.common import ParticipationEpoch

_NS_PER_SECOND = 1_000_000_000


@dataclass(slots=True)
class IncomingRead:
    """One call's participation fences and initial positions, never a durable cursor."""

    epochs: dict[int, ParticipationEpoch] = field(default_factory=dict)
    initial: dict[ParticipationEpoch, int] = field(default_factory=dict)
    started: bool = False
    final: bool = False
    expires_at_ms: int | None = None


@dataclass(frozen=True, slots=True)
class _Listener:
    session_id: int
    ticket_id: str
    chat_ids: frozenset[int]
    loop: asyncio.AbstractEventLoop
    event: asyncio.Event


class MessageWaiters:
    """One event per request across the main and MCP-only event loops."""

    def __init__(self, capacity: int = 128):
        self._capacity = capacity
        self._lock = threading.Lock()
        self._closed = False
        self._listeners: set[_Listener] = set()

    @property
    def count(self) -> int:
        with self._lock:
            return len(self._listeners)

    def _require_open(self) -> None:
        if self._closed:
            raise DomainError(
                DomainErrorCode.SERVICE_SHUTTING_DOWN, "Service is stopping."
            )

    @contextmanager
    def _listen(
        self, session_id: int, ticket_id: str, chat_ids: frozenset[int]
    ) -> Iterator[asyncio.Event]:
        listener = _Listener(
            session_id, ticket_id, chat_ids, asyncio.get_running_loop(), asyncio.Event()
        )
        with self._lock:
            self._require_open()
            if len(self._listeners) >= self._capacity:
                raise DomainError(
                    DomainErrorCode.RUNTIME_BUSY,
                    "Message wait capacity reached.",
                    details={"retryable": True},
                )
            self._listeners.add(listener)
        try:
            yield listener.event
        finally:
            with self._lock:
                self._listeners.discard(listener)

    def notify(
        self,
        *,
        chat_id: int | None = None,
        session_ids: tuple[int, ...] = (),
        ticket_id: str | None = None,
    ) -> None:
        recipients = frozenset(session_ids)
        with self._lock:
            listeners = tuple(self._listeners)
        for item in listeners:
            if ticket_id is not None and item.ticket_id != ticket_id:
                continue
            if (
                (chat_id is not None or recipients)
                and chat_id not in item.chat_ids
                and item.session_id not in recipients
            ):
                continue
            try:
                item.loop.call_soon_threadsafe(item.event.set)
            except RuntimeError:
                # A disconnected listener's loop can close before the notification.
                continue

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
        self.notify()

    async def receive(
        self,
        *,
        session_id: int,
        ticket_id: str,
        timeout_seconds: int | None,
        query: Callable[[IncomingRead], Awaitable[dict[str, Any] | None]],
        disconnected: Callable[[], Awaitable[bool]] | None,
    ) -> dict[str, Any]:
        start = monotonic_ns()
        deadline = (
            start + timeout_seconds * _NS_PER_SECOND
            if timeout_seconds is not None
            else None
        )
        state = IncomingRead()

        def finish(result: dict[str, Any]) -> dict[str, Any]:
            return {
                **result,
                "waited_seconds": round((monotonic_ns() - start) / _NS_PER_SECOND, 3),
            }

        self._require_open()
        first = await query(state)
        if first is not None:
            return finish(first)
        # A session notification also covers a newly created direct chat or a new group.
        with self._listen(
            session_id, ticket_id, frozenset(epoch.chat_id for epoch in state.initial)
        ) as event:
            while True:
                event.clear()
                self._require_open()
                if disconnected is not None and await disconnected():
                    raise asyncio.CancelledError()
                state.final = deadline is not None and monotonic_ns() >= deadline
                result = await query(state)
                if result is not None:
                    return finish(result)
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
                    remaining = interval / _NS_PER_SECOND
                    try:
                        await asyncio.wait_for(
                            event.wait(),
                            min(remaining, 0.25) if disconnected else remaining,
                        )
                    except TimeoutError:
                        if disconnected is not None and await disconnected():
                            raise asyncio.CancelledError() from None
