"""Uvicorn Server wrapper guaranteeing pre-drain stream eviction before connection wait & lifespan shutdown."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import uvicorn


class MultiAgentUvicornServer(uvicorn.Server):
    """Triggers `on_begin_shutdown` BEFORE Uvicorn waits on active HTTP streaming connections.

    Breaks the Uvicorn 0.58+ shutdown deadlock where Uvicorn waits for open `/lease-stream`
    and SSE connections to close before entering `lifespan.shutdown`.
    """

    def __init__(
        self,
        config: uvicorn.Config,
        *,
        on_begin_shutdown: Callable[[], None] | None = None,
    ) -> None:
        self._on_begin_shutdown = on_begin_shutdown
        self._shutdown_hook_fired = False
        self._should_exit_flag = False
        super().__init__(config)

    @property
    def should_exit(self) -> bool:  # type: ignore[override]
        return self._should_exit_flag

    @should_exit.setter
    def should_exit(self, value: bool) -> None:
        self._should_exit_flag = bool(value)
        if self._should_exit_flag:
            self._fire_begin_shutdown()

    def _fire_begin_shutdown(self) -> None:
        if self._shutdown_hook_fired:
            return
        self._shutdown_hook_fired = True
        if self._on_begin_shutdown is not None:
            try:
                self._on_begin_shutdown()
            except Exception:
                pass

    def handle_exit(self, sig: int, frame: Any) -> None:
        self._fire_begin_shutdown()
        super().handle_exit(sig, frame)
