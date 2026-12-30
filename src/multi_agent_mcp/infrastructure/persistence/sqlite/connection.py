"""SQLite v18 connection factory, strict structural integrity verification, WAL/FK pragmas, and Unit-of-Work."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import TypeVar

from multi_agent_mcp.domain.errors import (
    DomainError,
    DomainErrorCode,
    SchemaVersionError,
)
from multi_agent_mcp.infrastructure.persistence.sqlite.projects import (
    SqliteProjectRepository,
)
from multi_agent_mcp.infrastructure.persistence.sqlite.repositories import (
    SqliteAgentRepository,
    SqliteAgentSessionRepository,
    SqliteApprovalRepository,
    SqliteAttachmentRepository,
    SqliteChatRepository,
    SqliteCommandLedgerRepository,
    SqliteDeliveryStateRepository,
    SqliteDeliveryTaskRepository,
    SqliteEnrollmentTokenRepository,
    SqliteEventRepository,
    SqliteInvitationRepository,
    SqliteMemberRepository,
    SqliteMessageRepository,
    SqliteOperatorCredentialRepository,
    SqliteSessionRuntimeLeaseRepository,
    SqliteTicketRepository,
    SqliteWakeupStateRepository,
)

T = TypeVar("T")
logger = logging.getLogger(__name__)
_SCHEMA_PATH = Path(__file__).with_name("schema.sql")
SCHEMA_USER_VERSION = 18

EXPECTED_TABLES: frozenset[str] = frozenset(
    {
        "registered_agent",
        "agent_enrollment_token",
        "agent_session",
        "session_runtime_lease",
        "access_ticket",
        "chat",
        "chat_member",
        "chat_member_read_ahead",
        "member_delivery_state",
        "chat_invitation",
        "chat_event",
        "chat_message",
        "chat_attachment",
        "blob_cleanup_outbox",
        "command_ledger",
        "approval_request",
        "operator_credential",
        "delivery_task",
        "chat_wakeup_state",
        "control_project",
        "control_project_item",
    }
)
assert len(EXPECTED_TABLES) == 21


@dataclass(frozen=True)
class SqliteDatabaseConfig:
    database_path: Path
    busy_timeout_ms: int = 30000
    read_connections: int = 3
    queue_limit: int = 256

    def __post_init__(self) -> None:
        if min(self.read_connections, self.queue_limit, self.busy_timeout_ms) < 1:
            raise ValueError("Connection, queue and timeout limits must be positive.")


class SqliteUnitOfWork:
    """Per-transaction repository bundle sharing a single sqlite3 connection."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self.agents = SqliteAgentRepository(conn)
        self.approvals = SqliteApprovalRepository(conn)
        self.operators = SqliteOperatorCredentialRepository(conn)
        self.enrollment_tokens = SqliteEnrollmentTokenRepository(conn)
        self.sessions = SqliteAgentSessionRepository(conn)
        self.runtime_leases = SqliteSessionRuntimeLeaseRepository(conn)
        self.tickets = SqliteTicketRepository(conn)
        self.chats = SqliteChatRepository(conn)
        self.projects = SqliteProjectRepository(conn)
        self.members = SqliteMemberRepository(conn)
        self.delivery_states = SqliteDeliveryStateRepository(conn)
        self.invitations = SqliteInvitationRepository(conn)
        self.events = SqliteEventRepository(conn)
        self.messages = SqliteMessageRepository(conn)
        self.attachments = SqliteAttachmentRepository(conn)
        self.ledger = SqliteCommandLedgerRepository(conn)
        self.delivery_tasks = SqliteDeliveryTaskRepository(conn)
        self.wakeup_states = SqliteWakeupStateRepository(conn)


def _structure(conn: sqlite3.Connection) -> dict[tuple[str, str], str]:
    return {
        (str(kind), str(name)): str(sql)
        for kind, name, sql in conn.execute(
            "SELECT type,name,sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT GLOB 'sqlite_*'"
        )
    }


@lru_cache(maxsize=1)
def _expected_structure() -> dict[tuple[str, str], str]:
    """Use the shipped DDL as the sole source of truth for columns, constraints and indexes."""
    reference = sqlite3.connect(":memory:")
    try:
        reference.executescript(_SCHEMA_PATH.read_text(encoding="utf8"))
        return _structure(reference)
    finally:
        reference.close()


def verify_schema_integrity(conn: sqlite3.Connection, *, db_path: Path) -> None:
    current = conn.execute("PRAGMA user_version").fetchone()[0]
    if current != SCHEMA_USER_VERSION:
        raise SchemaVersionError(
            f"Database '{db_path}' has incompatible schema user_version={current} "
            f"(expected {SCHEMA_USER_VERSION}). Use the offline workspace export. No automatic migration or deletion."
        )
    actual = _structure(conn)
    expected = _expected_structure()
    for kind, name in sorted(actual.keys() | expected.keys()):
        if actual.get((kind, name)) != expected.get((kind, name)):
            detail = (
                "project cleanup trigger"
                if name == "remove_deleted_chat_projects"
                else (
                    "project uniqueness index"
                    if name.startswith("uq_project_")
                    else kind
                )
            )
            raise SchemaVersionError(f"Invalid v18 {detail} {name} in '{db_path}'.")


class SqliteTransactionManager:
    """Owns bounded, exclusively borrowed readers and a FIFO WAL writer."""

    def __init__(self, config: SqliteDatabaseConfig) -> None:
        self._config = config
        self._config.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize_schema()
        self._condition = threading.Condition()
        self._readers: list[sqlite3.Connection] = []
        self._writer: sqlite3.Connection | None = None
        self._writing = False
        self._borrowed_reads = 0
        self._waiters: deque[object] = deque()
        self._local = threading.local()
        self._closing = False
        self._closed = False
        self._pending = threading.BoundedSemaphore(config.queue_limit)
        self._executor = ThreadPoolExecutor(
            max_workers=config.read_connections + 1, thread_name_prefix="StarLink-DB"
        )

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self._config.database_path),
            timeout=self._config.busy_timeout_ms / 1000.0,
            isolation_level=None,
            check_same_thread=False,
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA synchronous = NORMAL")
            return conn
        except BaseException:
            conn.close()
            raise

    def _initialize_schema(self) -> None:
        ddl = _SCHEMA_PATH.read_text(encoding="utf-8")
        db_path = self._config.database_path
        # If a non-empty database file already exists, verify v18 schema integrity
        # via a strictly READ-ONLY connection BEFORE enabling WAL mode so
        # incompatible or corrupted databases are refused with ZERO bytes modified!
        if db_path.exists() and db_path.stat().st_size > 0:
            ro_conn = sqlite3.connect(
                f"{db_path.resolve().as_uri()}?mode=ro",
                uri=True,
                timeout=self._config.busy_timeout_ms / 1000.0,
                isolation_level=None,
                check_same_thread=False,
            )
            ro_conn.row_factory = sqlite3.Row
            try:
                existing_tables = ro_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
                if existing_tables:
                    verify_schema_integrity(ro_conn, db_path=db_path)
                else:
                    row = ro_conn.execute("PRAGMA user_version").fetchone()
                    current_ver = int(row[0]) if row is not None else 0
                    if current_ver not in (0, SCHEMA_USER_VERSION):
                        raise SchemaVersionError(
                            f"Empty database '{db_path}' has unexpected user_version={current_ver}."
                        )
            finally:
                ro_conn.close()

        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            existing_tables = conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
            if not existing_tables:
                row = conn.execute("PRAGMA user_version").fetchone()
                current_ver = int(row[0]) if row is not None else 0
                if current_ver not in (0, SCHEMA_USER_VERSION):
                    raise SchemaVersionError(
                        f"Empty database '{db_path}' has unexpected user_version={current_ver}."
                    )
                conn.executescript(ddl)
                conn.execute(f"PRAGMA user_version = {SCHEMA_USER_VERSION}")
                verify_schema_integrity(conn, db_path=db_path)
                return
            verify_schema_integrity(conn, db_path=db_path)
        finally:
            conn.close()

    def _check_open(self) -> None:
        if self._closing:
            raise DomainError(
                DomainErrorCode.SERVICE_SHUTTING_DOWN, "Database is shutting down."
            )

    @staticmethod
    def _busy() -> DomainError:
        return DomainError(
            DomainErrorCode.RUNTIME_BUSY,
            "Database admission is busy. Retry the same operation.",
            details={"retryable": True},
        )

    def _check_admission(self, deadline: float) -> None:
        self._check_open()
        cancelled = getattr(self._local, "cancelled", None)
        if cancelled is not None and cancelled.is_set():
            raise CancelledError()
        if time.monotonic() >= deadline:
            raise self._busy()

    def _reserve(self, write: bool, deadline: float) -> sqlite3.Connection | None:
        if getattr(self._local, "borrowing", False):
            raise RuntimeError(
                "Nested transactions are forbidden. Pass the current UnitOfWork."
            )
        with self._condition:
            self._check_admission(deadline)
            if write:
                if len(self._waiters) >= self._config.queue_limit:
                    raise self._busy()
                ticket = object()
                self._waiters.append(ticket)
                try:
                    while self._writing or self._waiters[0] is not ticket:
                        self._condition.wait(deadline - time.monotonic())
                        self._check_admission(deadline)
                    self._writing = True
                    conn, self._writer = self._writer, None
                finally:
                    self._waiters.remove(ticket)
                    if not self._writing:
                        self._condition.notify_all()
            else:
                while self._borrowed_reads == self._config.read_connections:
                    self._condition.wait(deadline - time.monotonic())
                    self._check_admission(deadline)
                self._borrowed_reads += 1
                conn = self._readers.pop() if self._readers else None
            self._local.borrowing = True
            return conn

    @contextmanager
    def _transaction(self, write: bool) -> Iterator[SqliteUnitOfWork]:
        deadline = getattr(self._local, "deadline", None)
        if deadline is None:
            deadline = time.monotonic() + self._config.busy_timeout_ms / 1000
        conn = self._reserve(write, deadline)
        discard = False
        try:
            if conn is None:
                conn = self._connect()
                if not write:
                    conn.execute("PRAGMA query_only = ON")
            self._check_admission(deadline)
            if write:
                # Include queue time in the SQLite writer-lock budget.
                remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
                conn.execute(f"PRAGMA busy_timeout = {remaining_ms}")
                conn.execute("BEGIN IMMEDIATE")
            else:
                conn.execute("BEGIN DEFERRED")
            self._check_admission(deadline)
            yield SqliteUnitOfWork(conn)
            if write:
                conn.execute("COMMIT")
        except sqlite3.DatabaseError as exc:
            discard = not isinstance(exc, sqlite3.IntegrityError)
            if getattr(exc, "sqlite_errorcode", 0) & 255 in (
                sqlite3.SQLITE_BUSY,
                sqlite3.SQLITE_LOCKED,
            ):
                raise self._busy() from exc
            raise
        finally:
            try:
                if conn is not None and conn.in_transaction:
                    conn.execute("ROLLBACK")
            except BaseException:
                discard = True
                raise
            finally:
                with self._condition:
                    self._local.borrowing = False
                    if write:
                        self._writing = False
                    else:
                        self._borrowed_reads -= 1
                    try:
                        if conn is not None:
                            if discard or self._closing:
                                conn.close()
                            elif write:
                                self._writer = conn
                            else:
                                self._readers.append(conn)
                    finally:
                        if (
                            write
                            or self._closing
                            or self._borrowed_reads == self._config.read_connections - 1
                        ):
                            self._condition.notify_all()

    def read(self) -> AbstractContextManager[SqliteUnitOfWork]:
        return self._transaction(False)

    def write(self) -> AbstractContextManager[SqliteUnitOfWork]:
        return self._transaction(True)

    async def run(self, operation: Callable[[], T]) -> T:
        """Run a synchronous database operation off-loop; no connection crosses await."""
        cancel = threading.Event()
        deadline = time.monotonic() + self._config.busy_timeout_ms / 1000

        def execute() -> T:
            self._local.cancelled = cancel
            self._local.deadline = deadline
            try:
                self._check_admission(deadline)
                return operation()
            finally:
                del self._local.cancelled, self._local.deadline

        loop = asyncio.get_running_loop()
        with self._condition:
            self._check_open()
            if not self._pending.acquire(blocking=False):
                raise self._busy()
            try:
                future = self._executor.submit(execute)
            except BaseException:
                self._pending.release()
                raise
            future.add_done_callback(lambda _: self._pending.release())
        result = asyncio.wrap_future(future, loop=loop)
        try:
            return await asyncio.shield(result)
        except asyncio.CancelledError:
            cancel.set()
            future.cancel()
            with self._condition:
                self._condition.notify_all()
            # Even repeated cancellation cannot detach an already admitted commit.
            while not result.done():
                try:
                    await asyncio.shield(result)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if result.done() and not result.cancelled():
                result.exception()
            raise

    def close(self) -> None:
        if getattr(self._local, "borrowing", False):
            raise RuntimeError("Cannot close a database from inside a transaction.")
        with self._condition:
            if self._closing:
                self._condition.wait_for(lambda: self._closed)
                return
            self._closing = True
            self._condition.notify_all()
        try:
            self._executor.shutdown(wait=True)
            with self._condition:
                self._condition.wait_for(
                    lambda: not self._writing and not self._borrowed_reads
                )
                while self._readers:
                    self._readers.pop().close()
                if self._writer is not None:
                    self._writer.close()
                    self._writer = None
        finally:
            with self._condition:
                self._closed = True
                self._condition.notify_all()
