"""Signal-only UI event broker (`chat_updated`, `invitation_updated`, `directory_updated`, `delivery_updated`, `approval_updated`, `session_invalidated`)."""

from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass
from typing import Any

from multi_agent_mcp.domain.canonical import format_entity_id, now_ms


@dataclass(frozen=True)
class UiSignalEvent:
    """Lightweight invalidation signal — NEVER carries unprojected chat/approval content or bypasses REST auth."""

    event_type: str
    chat_id: int | None = None
    target_agent_id: str | None = None
    revoked_ticket_id: str | None = None
    revoked_operator_id: str | None = None
    approval_request_id: str | None = None
    require_ops_read: bool = False
    ts_ms: int = 0

    def to_wire_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ts_ms": self.ts_ms or now_ms(),
            "type": self.event_type,
        }
        if self.chat_id is not None:
            payload["chat_id"] = format_entity_id(self.chat_id, entity_kind="chat")
        if self.approval_request_id is not None:
            payload["approval_request_id"] = self.approval_request_id
        return payload


class UiEventBroker:
    """Thread-safe async pub/sub hub dispatching bounded signal queues to connected SSE clients."""

    def __init__(self, *, max_queue_size: int = 128) -> None:
        self._max_queue_size = max_queue_size
        self._lock = threading.Lock()
        self._subscribers: dict[
            int, tuple[asyncio.AbstractEventLoop, asyncio.Queue[UiSignalEvent]]
        ] = {}
        self._next_sub_id = 0

    def subscribe(self) -> tuple[int, asyncio.Queue[UiSignalEvent]]:
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[UiSignalEvent] = asyncio.Queue(maxsize=self._max_queue_size)
        with self._lock:
            self._next_sub_id += 1
            sub_id = self._next_sub_id
            self._subscribers[sub_id] = (loop, q)
        return sub_id, q

    def unsubscribe(self, sub_id: int) -> None:
        with self._lock:
            self._subscribers.pop(sub_id, None)

    def publish(self, event: UiSignalEvent) -> None:
        stamped = (
            event
            if event.ts_ms > 0
            else UiSignalEvent(
                event_type=event.event_type,
                chat_id=event.chat_id,
                target_agent_id=event.target_agent_id,
                revoked_ticket_id=event.revoked_ticket_id,
                revoked_operator_id=event.revoked_operator_id,
                approval_request_id=event.approval_request_id,
                require_ops_read=event.require_ops_read,
                ts_ms=now_ms(),
            )
        )
        with self._lock:
            targets = list(self._subscribers.values())
        for loop, q in targets:
            if loop.is_closed():
                continue

            def _put(
                queue: asyncio.Queue[UiSignalEvent] = q, ev: UiSignalEvent = stamped
            ) -> None:
                if queue.full():
                    try:
                        queue.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                try:
                    queue.put_nowait(ev)
                except asyncio.QueueFull:
                    pass

            try:
                loop.call_soon_threadsafe(_put)
            except RuntimeError:
                pass

    def publish_chat_updated(self, chat_id: int) -> None:
        self.publish(UiSignalEvent(event_type="chat_updated", chat_id=chat_id))

    def publish_invitation_updated(
        self, *, chat_id: int, target_agent_id: str | None = None
    ) -> None:
        self.publish(
            UiSignalEvent(
                event_type="invitation_updated",
                chat_id=chat_id,
                target_agent_id=target_agent_id,
            )
        )

    def publish_projects_updated(self) -> None:
        self.publish(
            UiSignalEvent(event_type="projects_updated", require_ops_read=True)
        )

    def publish_directory_updated(self, *, chat_id: int | None = None) -> None:
        self.publish(UiSignalEvent(event_type="directory_updated", chat_id=chat_id))

    def publish_delivery_updated(self, chat_id: int | None = None) -> None:
        self.publish(
            UiSignalEvent(
                event_type="delivery_updated",
                chat_id=chat_id,
                require_ops_read=True,
            )
        )

    def publish_approval_updated(self, request_id: str) -> None:
        """Signal-only approval state change notice (NEVER broadcasts request payload)."""
        self.publish(
            UiSignalEvent(
                event_type="approval_updated",
                approval_request_id=request_id,
                require_ops_read=True,
            )
        )

    def publish_runtime_interaction_updated(self) -> None:
        """Signal-only runtime interaction state change notice (NEVER broadcasts command/question/answer content)."""
        self.publish(
            UiSignalEvent(
                event_type="runtime_interaction_updated",
                require_ops_read=True,
            )
        )

    def publish_server_shutdown(self) -> None:
        self.publish(UiSignalEvent(event_type="server_shutdown"))

    def publish_workspace_group_updated(self, chat_id: int) -> None:
        self.publish(
            UiSignalEvent(
                event_type="workspace_group_updated",
                chat_id=chat_id,
                require_ops_read=True,
            )
        )

    def publish_ticket_revoked(self, ticket_id: str) -> None:
        self.publish(
            UiSignalEvent(
                event_type="session_invalidated",
                revoked_ticket_id=ticket_id,
            )
        )

    def publish_operator_revoked(self, credential_id: str) -> None:
        self.publish(
            UiSignalEvent(
                event_type="session_invalidated",
                revoked_operator_id=credential_id,
            )
        )
