"""Fail-closed single-instance exclusive OS lock per SQLite database.

Enforces strictly one lease-serving Multi-Agent MCP server process per canonical SQLite
database path. Held from server startup (before accepting traffic or reclaiming leases)
until final shutdown; automatically released by the OS kernel on abrupt process crash.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path

from multi_agent_mcp.domain.errors import ServerInstanceLockError

_PROCESS_LOCKS_GUARD = threading.Lock()
_HELD_CANONICAL_LOCK_PATHS: set[str] = set()


def canonical_server_lock_path(db_path: Path) -> Path:
    resolved_db = Path(os.path.realpath(str(db_path)))
    return resolved_db.with_name(f"{resolved_db.name}.server.lock")


class SingleInstanceServerLock:
    """Exclusive non-blocking OS lock guaranteeing at most one lease-serving server per SQLite DB."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = Path(os.path.realpath(str(db_path)))
        self._lock_path = canonical_server_lock_path(self._db_path)
        self._lock_key = os.path.normcase(str(self._lock_path))
        self._fd: int | None = None
        self._acquired = False

    @property
    def lock_path(self) -> Path:
        return self._lock_path

    @property
    def is_acquired(self) -> bool:
        return self._acquired

    def acquire(self) -> None:
        if self._acquired:
            return
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        with _PROCESS_LOCKS_GUARD:
            if self._lock_key in _HELD_CANONICAL_LOCK_PATHS:
                raise ServerInstanceLockError(
                    f"Another Multi-Agent MCP server instance in this process already holds the exclusive lock "
                    f"for database '{self._db_path}' ({self._lock_path})."
                )
            fd = os.open(str(self._lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise ServerInstanceLockError(
                    f"Another Multi-Agent MCP lease server already holds the exclusive lock "
                    f"for database '{self._db_path}' ({self._lock_path}). "
                    "Only one lease-serving server process per SQLite database is supported."
                ) from exc
            try:
                os.ftruncate(fd, 0)
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, f"pid={os.getpid()}\n".encode("ascii"))
            except OSError:
                pass
            self._fd = fd
            self._acquired = True
            _HELD_CANONICAL_LOCK_PATHS.add(self._lock_key)

    def release(self) -> None:
        with _PROCESS_LOCKS_GUARD:
            if not self._acquired:
                return
            fd = self._fd
            self._fd = None
            self._acquired = False
            _HELD_CANONICAL_LOCK_PATHS.discard(self._lock_key)
        if fd is not None:
            try:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass
