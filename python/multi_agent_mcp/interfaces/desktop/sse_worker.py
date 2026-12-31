"""Qt threadpool async runner and continuous-auth SSE signal listener thread."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from typing import Any

import httpx
from PySide6.QtCore import QObject, QRunnable, QThread, QThreadPool, Signal

from multi_agent_mcp.interfaces.desktop.api_client import (
    ApiClientError,
    DesktopApiClient,
)


class _WorkerSignals(QObject):
    succeeded = Signal(object)
    failed = Signal(object)


class _CallableRunnable(QRunnable):
    def __init__(self, fn: Callable[[], Any]) -> None:
        super().__init__()
        self._fn = fn
        self.signals = _WorkerSignals()

    def run(self) -> None:
        try:
            res = self._fn()
        except BaseException as exc:
            try:
                self.signals.failed.emit(exc)
            except RuntimeError:
                pass
            return
        try:
            self.signals.succeeded.emit(res)
        except RuntimeError:
            pass


class AsyncTaskDispatcher(QObject):
    """Dispatches blocking network/IO callables onto QThreadPool and delivers results safely on the Qt GUI thread."""

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._pool = QThreadPool.globalInstance()
        # Keep strong refs to active signal wrappers until completion to avoid premature GC
        self._active: set[_WorkerSignals] = set()

    def submit(
        self,
        fn: Callable[[], Any],
        *,
        on_success: Callable[[Any], None] | None = None,
        on_error: Callable[[BaseException], None] | None = None,
    ) -> None:
        runnable = _CallableRunnable(fn)
        sig = runnable.signals
        self._active.add(sig)

        def _done(val: Any) -> None:
            self._active.discard(sig)
            if on_success is not None:
                on_success(val)

        def _fail(exc: BaseException) -> None:
            self._active.discard(sig)
            if on_error is not None:
                on_error(exc)

        sig.succeeded.connect(_done)
        sig.failed.connect(_fail)
        self._pool.start(runnable)


class SseSignalThread(QThread):
    """Background SSE subscriber consuming Control-Plane `/api/v1/control/events/stream` (ZERO DirectChat signals)."""

    connected = Signal()
    disconnected = Signal(str)
    chat_updated = Signal(str)
    invitation_updated = Signal(str)
    workspace_group_updated = Signal(str)
    directory_updated = Signal()
    projects_updated = Signal()
    delivery_updated = Signal()
    approval_updated = Signal(str)
    runtime_interaction_updated = Signal()
    session_invalidated = Signal()

    def __init__(
        self,
        api: DesktopApiClient,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._api = api
        self._stop_event = threading.Event()
        self._client_lock = threading.Lock()
        self._active_client: httpx.Client | None = None

    def request_stop(self) -> None:
        self._stop_event.set()
        with self._client_lock:
            cli = self._active_client
        if cli is not None:
            try:
                cli.close()
            except Exception:
                pass

    def run(self) -> None:
        backoff = 1.0
        headers = {
            "Authorization": f"Bearer {self._api.bearer_token}",
            "Accept": "text/event-stream",
        }
        while not self._stop_event.is_set():
            try:
                client = httpx.Client(
                    base_url=self._api.base_url,
                    transport=self._api.transport(),
                    trust_env=self._api.trust_env,
                    timeout=httpx.Timeout(
                        connect=10.0, read=60.0, write=10.0, pool=10.0
                    ),
                )
            except httpx.ConnectError:
                return
            with self._client_lock:
                self._active_client = client
            try:
                with client.stream(
                    "GET", "/api/v1/control/events/stream", headers=headers
                ) as resp:
                    if resp.status_code == 401:
                        self.session_invalidated.emit()
                        return
                    if resp.status_code >= 400:
                        self.disconnected.emit(f"SSE HTTP {resp.status_code}")
                    else:
                        backoff = 1.0
                        self.connected.emit()
                        event_name = ""
                        data_lines: list[str] = []
                        for line in resp.iter_lines():
                            if self._stop_event.is_set():
                                return
                            if line == "":
                                if event_name or data_lines:
                                    should_stop = self._dispatch_event(
                                        event_name, "\n".join(data_lines)
                                    )
                                    event_name = ""
                                    data_lines = []
                                    if should_stop:
                                        return
                                continue
                            if line.startswith(":"):
                                continue
                            if line.startswith("event:"):
                                event_name = line[6:].strip()
                            elif line.startswith("data:"):
                                data_lines.append(line[5:].strip())
                        # A graceful end of the stream also leaves a gap before reconnect.
                        if not self._stop_event.is_set():
                            self.disconnected.emit("实时信号流已结束")
            except httpx.HTTPError as exc:
                if not self._stop_event.is_set():
                    self.disconnected.emit(str(exc))
            except Exception as exc:
                if not self._stop_event.is_set():
                    self.disconnected.emit(str(exc))
            finally:
                with self._client_lock:
                    self._active_client = None
                try:
                    client.close()
                except Exception:
                    pass

            if self._stop_event.is_set():
                return
            self._stop_event.wait(backoff)
            backoff = min(backoff * 2.0, 10.0)

    def _dispatch_event(self, event_name: str, raw_data: str) -> bool:
        payload: dict[str, Any] = {}
        if raw_data:
            try:
                parsed = json.loads(raw_data)
                if isinstance(parsed, dict):
                    payload = parsed
            except json.JSONDecodeError:
                pass
        ev = event_name or str(payload.get("type") or "")
        chat_id = str(payload.get("chat_id") or "")
        if ev == "session_invalidated":
            self.session_invalidated.emit()
            return True
        if ev == "chat_updated":
            self.chat_updated.emit(chat_id)
        elif ev == "invitation_updated":
            self.invitation_updated.emit(chat_id)
        elif ev == "workspace_group_updated":
            self.workspace_group_updated.emit(chat_id)
        elif ev == "directory_updated":
            self.directory_updated.emit()
        elif ev == "projects_updated":
            self.projects_updated.emit()
        elif ev == "delivery_updated":
            self.delivery_updated.emit()
        elif ev == "approval_updated":
            self.approval_updated.emit(str(payload.get("approval_request_id") or ""))
        elif ev == "runtime_interaction_updated":
            self.runtime_interaction_updated.emit()
        return False


def format_client_error(exc: BaseException) -> str:
    if isinstance(exc, ApiClientError):
        return f"[{exc.code}] {exc.message}"
    return str(exc)
