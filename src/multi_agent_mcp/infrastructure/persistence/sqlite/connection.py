"""SQLite v15 connection factory, strict structural integrity verification, WAL/FK pragmas, and Unit-of-Work."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from multi_agent_mcp.domain.errors import SchemaVersionError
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

logger = logging.getLogger(__name__)
_SCHEMA_PATH = Path(__file__).with_name("schema.sql")
SCHEMA_USER_VERSION = 15

EXPECTED_TABLES: frozenset[str] = frozenset(
    {
        "registered_agent",
        "agent_enrollment_token",
        "agent_session",
        "session_runtime_lease",
        "access_ticket",
        "chat",
        "chat_member",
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
assert len(EXPECTED_TABLES) == 20

_REQUIRED_COLUMNS: dict[str, frozenset[str]] = {
    "control_project": frozenset({"project_id", "name", "name_key", "version"}),
    "control_project_item": frozenset({"project_id", "chat_id", "session_id"}),
    "registered_agent": frozenset(
        {
            "agent_id",
            "driver_config_json",
            "workspaces_json",
            "workspaces_version",
            "allowed_permission_modes_json",
            "default_model",
            "max_live_sessions",
            "model_catalog_json",
        }
    ),
    "agent_enrollment_token": frozenset(
        {"enrollment_id", "agent_id", "secret_sha256", "lease_ttl_seconds"}
    ),
    "agent_session": frozenset(
        {
            "session_id",
            "agent_id",
            "model",
            "model_catalog_match",
            "model_verified_refresh_id",
            "initial_prompt",
            "presented_identity_sha256",
            "runtime_config_json",
            "config_version",
        }
    ),
    "access_ticket": frozenset({"ticket_id", "session_id", "ticket_origin", "status"}),
    "chat_member": frozenset(
        {"member_id", "chat_id", "session_id", "role", "can_speak"}
    ),
    "chat_invitation": frozenset({"invitation_id", "chat_id", "target_session_id"}),
    "chat_event": frozenset({"chat_id", "event_sequence", "actor_key"}),
    "chat_message": frozenset({"message_id", "chat_id", "sender_session_id"}),
    "chat_attachment": frozenset({"attachment_id", "message_id", "ordinal"}),
    "approval_request": frozenset(
        {
            "request_id",
            "kind",
            "requester_session_id",
            "dedup_key",
            "resulting_session_id",
            "resulting_session_name_snapshot",
            "original_payload_sha256",
            "final_payload_sha256",
            "status",
            "expires_at_ms",
        }
    ),
    "operator_credential": frozenset(
        {"credential_id", "name", "secret_sha256", "status"}
    ),
    "delivery_task": frozenset(
        {"delivery_id", "delivery_kind", "chat_id", "approval_request_id"}
    ),
}

_REQUIRED_INDEXES: frozenset[str] = frozenset(
    {
        "idx_project_items",
        "idx_agent_session_agent_lease",
        "uq_agent_session_active_enrollment_identity",
        "uq_approval_pending_register",
        "uq_approval_pending_add_ws",
        "uq_approval_pending_import",
        "uq_delivery_task_approval_request",
        "idx_chat_attachment_message",
    }
)

_REQUIRED_DDL_SNIPPETS: dict[str, tuple[str, ...]] = {
    "control_project": ("name_key TEXT NOT NULL UNIQUE", "CHECK (version >= 0)"),
    "control_project_item": (
        "CHECK ((chat_id IS NULL) <> (session_id IS NULL))",
        "project_id INTEGER NOT NULL REFERENCES control_project(project_id) ON DELETE CASCADE",
        "chat_id INTEGER REFERENCES chat(chat_id) ON DELETE CASCADE",
        "session_id INTEGER REFERENCES agent_session(session_id) ON DELETE CASCADE",
    ),
    "approval_request": ("import_conversation",),
    "chat_member": (
        "role <> 'owner' OR can_speak = 1",
        "role IN ('owner', 'member', 'peer')",
    ),
    "chat_attachment": ("UNIQUE (message_id, ordinal)",),
    "delivery_task": ("approval_result", "approval_result_dispatched"),
}


@dataclass(frozen=True)
class SqliteDatabaseConfig:
    database_path: Path
    busy_timeout_ms: int = 30000


class SqliteUnitOfWork:
    """Per-transaction repository bundle sharing a single sqlite3 connection."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._savepoint_seq = 0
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

    @contextmanager
    def savepoint(self) -> Iterator[None]:
        self._savepoint_seq += 1
        sp_name = f"sp_uow_{self._savepoint_seq}"
        self._conn.execute(f"SAVEPOINT {sp_name}")
        try:
            yield
        except BaseException:
            self._conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
            self._conn.execute(f"RELEASE SAVEPOINT {sp_name}")
            raise
        else:
            self._conn.execute(f"RELEASE SAVEPOINT {sp_name}")


def verify_schema_integrity(conn: sqlite3.Connection, *, db_path: Path) -> None:
    """Strictly verify user_version=15, exact 20 tables, required columns, unique indexes, and key CHECK constraints."""
    row = conn.execute("PRAGMA user_version").fetchone()
    current_ver = int(row[0]) if row is not None else 0
    if current_ver != SCHEMA_USER_VERSION:
        raise SchemaVersionError(
            f"Database '{db_path}' has incompatible schema user_version={current_ver} "
            f"(expected {SCHEMA_USER_VERSION}). Use the offline workspace export for v15. No automatic migration or deletion."
        )

    table_rows = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    actual_tables = {str(r["name"]): str(r["sql"] or "") for r in table_rows}
    if set(actual_tables.keys()) != EXPECTED_TABLES:
        missing = sorted(EXPECTED_TABLES - set(actual_tables.keys()))
        extra = sorted(set(actual_tables.keys()) - EXPECTED_TABLES)
        raise SchemaVersionError(
            f"Database '{db_path}' reports user_version={SCHEMA_USER_VERSION} but table layout is invalid "
            f"(missing={missing}, extra={extra})."
        )

    state_cols = {
        r["name"] for r in conn.execute("PRAGMA table_info(member_delivery_state)")
    }
    if state_cols != {
        "member_id",
        "joined_after_sequence",
        "chat_id",
        "session_id",
        "binding_status",
        "notification_mode",
        "delivered_through_sequence",
        "notified_scan_sequence",
        "version",
        "created_at_ms",
        "updated_at_ms",
        "released_at_ms",
    }:
        raise SchemaVersionError("Invalid member_delivery_state columns.")
    if "introduction_json" not in {
        r["name"] for r in conn.execute("PRAGMA table_info(delivery_task)")
    }:
        raise SchemaVersionError("Missing delivery_task.introduction_json.")
    for tbl, req_cols in _REQUIRED_COLUMNS.items():
        col_rows = conn.execute(f"PRAGMA table_info({tbl})").fetchall()
        actual_cols = {str(c["name"]) for c in col_rows}
        missing_cols = sorted(req_cols - actual_cols)
        if missing_cols:
            raise SchemaVersionError(
                f"Database '{db_path}' table '{tbl}' is missing required v15 columns: {missing_cols}."
            )

    for table, retired in (
        ("chat_member", {"display_name", "active_display_name"}),
        ("chat_invitation", {"proposed_display_name"}),
    ):
        if retired.intersection(
            r["name"] for r in conn.execute(f"PRAGMA table_info({table})")
        ):
            raise SchemaVersionError("Unexpected chat-specific nickname columns.")
    if any(
        r["name"] == "title" and r["notnull"]
        for r in conn.execute("PRAGMA table_info(chat)")
    ):
        raise SchemaVersionError(
            "Automatic direct chat titles require a nullable title."
        )

    idx_rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'index' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    actual_indexes = {str(r["name"]) for r in idx_rows}
    missing_idx = sorted(_REQUIRED_INDEXES - actual_indexes)
    if missing_idx:
        raise SchemaVersionError(
            f"Database '{db_path}' is missing required v15 indexes: {missing_idx}."
        )

    for kind in ("chat", "session"):
        index = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name=?",
            (f"uq_project_{kind}",),
        ).fetchone()
        if index is None or " ".join(index[0].split()) != (
            f"CREATE UNIQUE INDEX uq_project_{kind} ON control_project_item({kind}_id, project_id) "
            f"WHERE {kind}_id IS NOT NULL"
        ):
            raise SchemaVersionError(f"Invalid project {kind} uniqueness index.")
    cleanup = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='remove_deleted_chat_projects'"
    ).fetchone()
    if cleanup is None or " ".join(cleanup[0].split()) != (
        "CREATE TRIGGER remove_deleted_chat_projects AFTER UPDATE OF status ON chat "
        "WHEN NEW.status = 'deleted' BEGIN DELETE FROM control_project_item WHERE chat_id = NEW.chat_id; END"
    ):
        raise SchemaVersionError("Invalid project cleanup for deleted chats.")

    for tbl, snippets in _REQUIRED_DDL_SNIPPETS.items():
        ddl_sql = actual_tables[tbl]
        for snippet in snippets:
            if snippet not in ddl_sql:
                raise SchemaVersionError(
                    f"Database '{db_path}' table '{tbl}' is missing required v15 constraint '{snippet}'."
                )


class SqliteTransactionManager:
    """Creates short-lived, thread-safe WAL connections with explicit BEGIN IMMEDIATE write locks."""

    def __init__(self, config: SqliteDatabaseConfig) -> None:
        self._config = config
        self._config.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self._config.database_path),
            timeout=self._config.busy_timeout_ms / 1000.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {int(self._config.busy_timeout_ms)}")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    def _initialize_schema(self) -> None:
        ddl = _SCHEMA_PATH.read_text(encoding="utf-8")
        db_path = self._config.database_path
        # If a non-empty database file already exists, verify v15 schema integrity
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

    @contextmanager
    def read(self) -> Iterator[SqliteUnitOfWork]:
        conn = self._connect()
        try:
            conn.execute("BEGIN DEFERRED")
            try:
                yield SqliteUnitOfWork(conn)
            finally:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
        finally:
            conn.close()

    @contextmanager
    def write(self) -> Iterator[SqliteUnitOfWork]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield SqliteUnitOfWork(conn)
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            else:
                if conn.in_transaction:
                    conn.execute("COMMIT")
        finally:
            conn.close()
