"""Parameterized SQLite repository implementations with optimistic locking, 3-way delivery tasks, approvals, and operators."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from typing import Any

from multi_agent_mcp.domain.canonical import canonical_json_str
from multi_agent_mcp.domain.errors import (
    ConflictError,
    DomainErrorCode,
    NotFoundError,
    PersistenceError,
)
from multi_agent_mcp.domain.model.agent import (
    AgentDriverKind,
    AgentSession,
    AgentSessionStatus,
    AgentStatus,
    AgentWakeupMode,
    EmptySessionRuntimeConfig,
    EnrollmentIdentityKind,
    ModelCatalogMatch,
    ModelCatalogProjection,
    RegisteredAgent,
    SessionBindingStatus,
    WorkspaceEntry,
    driver_env_config_from_dict,
    launch_spec_from_dict,
    mcp_callback_from_dict,
    session_runtime_config_from_dict,
    transport_from_dict,
)
from multi_agent_mcp.domain.model.approval import (
    ApprovalKind,
    ApprovalRequest,
    ApprovalStatus,
)
from multi_agent_mcp.domain.model.chat import (
    Chat,
    ChatKind,
    ChatMember,
    ChatStatus,
    DirectChat,
    GroupChat,
    HistoryVisibility,
    MemberDeliveryBindingStatus,
    MemberDeliveryState,
    MemberRole,
    MemberStatus,
    NotificationMode,
    default_direct_title,
)
from multi_agent_mcp.domain.model.collaboration import EnvironmentAccess, SessionAccess
from multi_agent_mcp.domain.model.common import (
    DeliveryTiming,
    NamedEntityRef,
    Principal,
)
from multi_agent_mcp.domain.model.delivery import (
    ChatWakeupState,
    DeliveryGuarantee,
    DeliveryKind,
    DeliveryStatus,
    DeliveryTask,
    DispatchHistory,
    DispatchPhase,
    InputEvidence,
    RuntimeLeaseState,
    SessionRuntimeLease,
)
from multi_agent_mcp.domain.model.invitation import ChatInvitation, InvitationStatus
from multi_agent_mcp.domain.model.message import (
    AttachmentStatus,
    BlobCleanupEntry,
    ChatAttachment,
    ChatEvent,
    ChatMessage,
    CommandLedgerEntry,
    MessageReference,
)
from multi_agent_mcp.domain.model.operator import OperatorCredential, OperatorStatus
from multi_agent_mcp.domain.model.project import ProjectScope
from multi_agent_mcp.domain.model.ticket import (
    AccessTicket,
    AgentEnrollmentToken,
    EnrollmentTokenStatus,
    TicketOrigin,
    TicketStatus,
)
from multi_agent_mcp.domain.ports.repositories import (
    AccessibleChat,
    ControlChatEntry,
    DirectoryMember,
    InboxMembership,
    UnreadSelection,
)
from multi_agent_mcp.infrastructure.persistence.sqlite.projects import project_filter


def _require_updated(cursor: sqlite3.Cursor, *, entity: str) -> None:
    if cursor.rowcount != 1:
        raise ConflictError(f"Optimistic concurrency conflict while updating {entity}.")


def _directory_pattern(keyword: str) -> str:
    literal = keyword.strip().replace("!", "!!").replace("%", "!%").replace("_", "!_")
    return f"%{literal}%"


def _translate_integrity_error(
    exc: sqlite3.IntegrityError, *, context: str
) -> ConflictError:
    msg = str(exc)
    if "pending_target_key" in msg:
        return ConflictError(
            "A pending invitation already exists for this target in this chat.",
            code=DomainErrorCode.INVITATION_ALREADY_PENDING,
        )
    if "active_direct_pair_key" in msg:
        return ConflictError(
            "An active direct chat already exists between these two participants.",
            code=DomainErrorCode.CONFLICT,
        )
    if "active_external_binding_key" in msg:
        return ConflictError(
            "External session ID is already bound to another active AgentSession in the same runtime environment.",
            code=DomainErrorCode.CONFLICT,
        )
    if (
        "uq_approval_pending_register" in msg
        or "uq_approval_pending_add_ws" in msg
        or "uq_approval_pending_import" in msg
        or "approval_request.requester_session_id" in msg
    ):
        return ConflictError(
            "A pending approval request with the same name already exists for this requester.",
            code=DomainErrorCode.DUPLICATE_PENDING_APPROVAL,
        )
    return ConflictError(f"Integrity constraint violation during {context}: {msg}")


class SqliteAgentRepository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    @staticmethod
    def _row_to_model(row: sqlite3.Row) -> RegisteredAgent:
        ws_raw = json.loads(str(row["workspaces_json"] or "[]"))
        modes_raw = json.loads(str(row["allowed_permission_modes_json"] or "[]"))
        catalog_raw = json.loads(str(row["model_catalog_json"] or "{}"))
        return RegisteredAgent(
            agent_id=int(row["agent_id"]),
            name=str(row["name"]),
            description=str(row["description"]),
            status=AgentStatus(str(row["status"])),
            wakeup_mode=AgentWakeupMode(str(row["wakeup_mode"])),
            transport=transport_from_dict(json.loads(str(row["transport_json"]))),
            driver_config=driver_env_config_from_dict(
                json.loads(str(row["driver_config_json"]))
            ),
            launch_spec=(
                launch_spec_from_dict(json.loads(str(row["launch_spec_json"])))
                if row["launch_spec_json"] is not None
                else None
            ),
            mcp_callback=(
                mcp_callback_from_dict(json.loads(str(row["mcp_callback_json"])))
                if row["mcp_callback_json"] is not None
                else None
            ),
            workspaces=tuple(WorkspaceEntry.from_dict(w) for w in ws_raw),
            workspaces_version=int(row["workspaces_version"]),
            allowed_permission_modes=frozenset(str(m) for m in modes_raw),
            default_model=row["default_model"],
            max_live_sessions=(
                int(row["max_live_sessions"])
                if row["max_live_sessions"] is not None
                else None
            ),
            model_catalog=ModelCatalogProjection.from_dict(catalog_raw),
            version=int(row["version"]),
            created_at_ms=int(row["created_at_ms"]),
            updated_at_ms=int(row["updated_at_ms"]),
        )

    def insert(self, agent: RegisteredAgent) -> None:
        try:
            self._conn.execute(
                """
                INSERT INTO registered_agent (
                    agent_id, name, description, status, wakeup_mode,
                    driver_kind, transport_kind, transport_json, driver_config_json,
                    launch_spec_json, mcp_callback_json,
                    workspaces_json, workspaces_version, allowed_permission_modes_json,
                    default_model, max_live_sessions, model_catalog_json,
                    version, created_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    agent.agent_id,
                    agent.name,
                    agent.description,
                    agent.status.value,
                    agent.wakeup_mode.value,
                    agent.driver_kind.value,
                    agent.transport_kind.value,
                    canonical_json_str(agent.transport.to_dict()),
                    canonical_json_str(agent.driver_config.to_dict()),
                    (
                        canonical_json_str(agent.launch_spec.to_dict())
                        if agent.launch_spec is not None
                        else None
                    ),
                    (
                        canonical_json_str(agent.mcp_callback.to_dict())
                        if agent.mcp_callback is not None
                        else None
                    ),
                    canonical_json_str([w.to_dict() for w in agent.workspaces]),
                    agent.workspaces_version,
                    canonical_json_str(sorted(agent.allowed_permission_modes)),
                    agent.default_model,
                    agent.max_live_sessions,
                    canonical_json_str(agent.model_catalog.to_dict()),
                    agent.version,
                    agent.created_at_ms,
                    agent.updated_at_ms,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise _translate_integrity_error(exc, context="agent.insert") from exc

    def update(self, agent: RegisteredAgent, *, expected_version: int) -> None:
        try:
            cur = self._conn.execute(
                """
                UPDATE registered_agent
                SET name = ?, description = ?, status = ?, wakeup_mode = ?,
                    driver_kind = ?, transport_kind = ?, transport_json = ?,
                    driver_config_json = ?, launch_spec_json = ?, mcp_callback_json = ?,
                    workspaces_json = ?, workspaces_version = ?,
                    allowed_permission_modes_json = ?, default_model = ?,
                    max_live_sessions = ?, model_catalog_json = ?,
                    version = ?, updated_at_ms = ?
                WHERE agent_id = ? AND version = ?
                """,
                (
                    agent.name,
                    agent.description,
                    agent.status.value,
                    agent.wakeup_mode.value,
                    agent.driver_kind.value,
                    agent.transport_kind.value,
                    canonical_json_str(agent.transport.to_dict()),
                    canonical_json_str(agent.driver_config.to_dict()),
                    (
                        canonical_json_str(agent.launch_spec.to_dict())
                        if agent.launch_spec is not None
                        else None
                    ),
                    (
                        canonical_json_str(agent.mcp_callback.to_dict())
                        if agent.mcp_callback is not None
                        else None
                    ),
                    canonical_json_str([w.to_dict() for w in agent.workspaces]),
                    agent.workspaces_version,
                    canonical_json_str(sorted(agent.allowed_permission_modes)),
                    agent.default_model,
                    agent.max_live_sessions,
                    canonical_json_str(agent.model_catalog.to_dict()),
                    agent.version,
                    agent.updated_at_ms,
                    agent.agent_id,
                    expected_version,
                ),
            )
            _require_updated(cur, entity="registered_agent")
        except sqlite3.IntegrityError as exc:
            raise _translate_integrity_error(exc, context="agent.update") from exc

    def update_model_catalog_cas(
        self,
        *,
        agent_id: int,
        catalog: ModelCatalogProjection,
        expected_version: int,
    ) -> bool:
        """Update model_catalog_json WITHOUT bumping agent.version (never restarts warm runtimes)."""
        cur = self._conn.execute(
            """
            UPDATE registered_agent
            SET model_catalog_json = ?
            WHERE agent_id = ? AND version = ?
            """,
            (canonical_json_str(catalog.to_dict()), agent_id, expected_version),
        )
        return cur.rowcount == 1

    def delete(self, agent_id: int) -> None:
        cur = self._conn.execute(
            "DELETE FROM registered_agent WHERE agent_id = ?",
            (agent_id,),
        )
        _require_updated(cur, entity="registered_agent")

    def by_ids(self, ids: tuple[int, ...]) -> dict[int, RegisteredAgent]:
        if not ids:
            return {}
        rows = self._conn.execute(
            "SELECT * FROM registered_agent WHERE agent_id IN (SELECT value FROM json_each(?))",
            (json.dumps(ids),),
        )
        return {r["agent_id"]: self._row_to_model(r) for r in rows}

    def get_by_id(self, agent_id: int) -> RegisteredAgent | None:
        row = self._conn.execute(
            "SELECT * FROM registered_agent WHERE agent_id = ?",
            (agent_id,),
        ).fetchone()
        return self._row_to_model(row) if row is not None else None

    def list_agents(
        self,
        *,
        include_disabled: bool = False,
        keyword: str | None = None,
        after_id: int = 0,
        limit: int = 50,
    ) -> tuple[RegisteredAgent, ...]:
        clauses = ["agent_id > ?"]
        params: list[Any] = [after_id]
        if not include_disabled:
            clauses.append("status = 'active'")
        if keyword and keyword.strip():
            like = f"%{keyword.strip()}%"
            clauses.append("(name LIKE ? OR description LIKE ?)")
            params.extend([like, like])
        params.append(limit)
        rows = self._conn.execute(
            f"SELECT * FROM registered_agent WHERE {' AND '.join(clauses)} "
            "ORDER BY agent_id ASC LIMIT ?",
            params,
        ).fetchall()
        return tuple(self._row_to_model(r) for r in rows)


class SqliteApprovalRepository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    @staticmethod
    def _row_to_model(row: sqlite3.Row) -> ApprovalRequest:
        return ApprovalRequest(
            request_id=str(row["request_id"]),
            kind=ApprovalKind(str(row["kind"])),
            requester_session_id=int(row["requester_session_id"]),
            requester_session_name_snapshot=str(row["requester_session_name_snapshot"]),
            requester_agent_id=int(row["requester_agent_id"]),
            requester_agent_name_snapshot=str(row["requester_agent_name_snapshot"]),
            target_agent_id=(
                int(row["target_agent_id"])
                if row["target_agent_id"] is not None
                else None
            ),
            target_agent_version_at_submit=(
                int(row["target_agent_version_at_submit"])
                if row["target_agent_version_at_submit"] is not None
                else None
            ),
            dedup_key=str(row["dedup_key"]),
            display_name=str(row["display_name"]),
            original_payload=json.loads(str(row["original_payload_json"])),
            original_payload_sha256=str(row["original_payload_sha256"]),
            status=ApprovalStatus(str(row["status"])),
            final_payload=(
                json.loads(str(row["final_payload_json"]))
                if row["final_payload_json"] is not None
                else None
            ),
            final_payload_sha256=row["final_payload_sha256"],
            decision_reason=row["decision_reason"],
            decided_by_actor=row["decided_by_actor"],
            resulting_agent_id=(
                int(row["resulting_agent_id"])
                if row["resulting_agent_id"] is not None
                else None
            ),
            resulting_agent_name_snapshot=row["resulting_agent_name_snapshot"],
            resulting_workspace_name=row["resulting_workspace_name"],
            resulting_session_id=row["resulting_session_id"],
            resulting_session_name_snapshot=row["resulting_session_name_snapshot"],
            version=int(row["version"]),
            created_at_ms=int(row["created_at_ms"]),
            expires_at_ms=int(row["expires_at_ms"]),
            decided_at_ms=(
                int(row["decided_at_ms"]) if row["decided_at_ms"] is not None else None
            ),
            updated_at_ms=int(row["updated_at_ms"]),
        )

    def insert(self, req: ApprovalRequest) -> None:
        try:
            self._conn.execute(
                """
                INSERT INTO approval_request (
                    request_id, kind, requester_session_id,
                    requester_session_name_snapshot, requester_agent_id,
                    requester_agent_name_snapshot, target_agent_id,
                    target_agent_version_at_submit, dedup_key, display_name,
                    original_payload_json, original_payload_sha256, status,
                    final_payload_json, final_payload_sha256, decision_reason,
                    decided_by_actor, resulting_agent_id,
                    resulting_agent_name_snapshot, resulting_workspace_name,
                    resulting_session_id, resulting_session_name_snapshot,
                    version, created_at_ms, expires_at_ms, decided_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    req.request_id,
                    req.kind.value,
                    req.requester_session_id,
                    req.requester_session_name_snapshot,
                    req.requester_agent_id,
                    req.requester_agent_name_snapshot,
                    req.target_agent_id,
                    req.target_agent_version_at_submit,
                    req.dedup_key,
                    req.display_name,
                    canonical_json_str(req.original_payload),
                    req.original_payload_sha256,
                    req.status.value,
                    (
                        canonical_json_str(req.final_payload)
                        if req.final_payload is not None
                        else None
                    ),
                    req.final_payload_sha256,
                    req.decision_reason,
                    req.decided_by_actor,
                    req.resulting_agent_id,
                    req.resulting_agent_name_snapshot,
                    req.resulting_workspace_name,
                    req.resulting_session_id,
                    req.resulting_session_name_snapshot,
                    req.version,
                    req.created_at_ms,
                    req.expires_at_ms,
                    req.decided_at_ms,
                    req.updated_at_ms,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise _translate_integrity_error(
                exc, context="approval_request.insert"
            ) from exc

    def update(self, req: ApprovalRequest, *, expected_version: int) -> None:
        try:
            cur = self._conn.execute(
                """
                UPDATE approval_request
                SET status = ?, final_payload_json = ?, final_payload_sha256 = ?,
                    decision_reason = ?, decided_by_actor = ?,
                    resulting_agent_id = ?, resulting_agent_name_snapshot = ?,
                    resulting_workspace_name = ?, resulting_session_id = ?, resulting_session_name_snapshot = ?,
                    version = ?, decided_at_ms = ?, updated_at_ms = ?
                WHERE request_id = ? AND version = ?
                """,
                (
                    req.status.value,
                    (
                        canonical_json_str(req.final_payload)
                        if req.final_payload is not None
                        else None
                    ),
                    req.final_payload_sha256,
                    req.decision_reason,
                    req.decided_by_actor,
                    req.resulting_agent_id,
                    req.resulting_agent_name_snapshot,
                    req.resulting_workspace_name,
                    req.resulting_session_id,
                    req.resulting_session_name_snapshot,
                    req.version,
                    req.decided_at_ms,
                    req.updated_at_ms,
                    req.request_id,
                    expected_version,
                ),
            )
            _require_updated(cur, entity="approval_request")
        except sqlite3.IntegrityError as exc:
            raise _translate_integrity_error(
                exc, context="approval_request.update"
            ) from exc

    def get_by_id(self, request_id: str) -> ApprovalRequest | None:
        row = self._conn.execute(
            "SELECT * FROM approval_request WHERE request_id = ?",
            (request_id,),
        ).fetchone()
        return self._row_to_model(row) if row is not None else None

    def find_pending_duplicate(
        self,
        *,
        requester_session_id: int,
        kind: ApprovalKind,
        dedup_key: str,
        target_agent_id: int | None = None,
    ) -> ApprovalRequest | None:
        if kind is ApprovalKind.REGISTER_AGENT:
            row = self._conn.execute(
                """
                SELECT * FROM approval_request
                WHERE status = 'pending'
                  AND kind = 'register_agent'
                  AND requester_session_id = ?
                  AND dedup_key = ?
                LIMIT 1
                """,
                (requester_session_id, dedup_key),
            ).fetchone()
        else:
            row = self._conn.execute(
                """
                SELECT * FROM approval_request
                WHERE status = 'pending'
                  AND kind = ?
                  AND requester_session_id = ?
                  AND target_agent_id = ?
                  AND dedup_key = ?
                LIMIT 1
                """,
                (kind.value, requester_session_id, target_agent_id, dedup_key),
            ).fetchone()
        return self._row_to_model(row) if row is not None else None

    def list_requests(
        self,
        *,
        requester_session_id: int | None = None,
        status: ApprovalStatus | None = None,
        kind: ApprovalKind | None = None,
        target_agent_id: int | None = None,
        after_id: str = "",
        limit: int = 50,
    ) -> tuple[ApprovalRequest, ...]:
        clauses = ["1=1"]
        params: list[Any] = []
        if requester_session_id is not None:
            clauses.append("requester_session_id = ?")
            params.append(requester_session_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status.value)
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind.value)
        if target_agent_id is not None:
            clauses.append("target_agent_id = ?")
            params.append(target_agent_id)
        if after_id:
            # IDs are random. Resolve both parts of the ordering key in this
            # snapshot, even if the previous item has since changed status.
            anchor_sql = (
                "SELECT created_at_ms FROM approval_request WHERE request_id = ?"
            )
            anchor_args: list[Any] = [after_id]
            if requester_session_id is not None:
                anchor_sql += " AND requester_session_id = ?"
                anchor_args.append(requester_session_id)
            anchor = self._conn.execute(anchor_sql, anchor_args).fetchone()
            if anchor is None:
                raise NotFoundError("Approval cursor not found.")
            clauses.append(
                "(created_at_ms < ? OR (created_at_ms = ? AND request_id > ?))"
            )
            params.extend((anchor[0], anchor[0], after_id))
        params.append(limit)
        rows = self._conn.execute(
            f"SELECT * FROM approval_request WHERE {' AND '.join(clauses)} "
            "ORDER BY created_at_ms DESC, request_id ASC LIMIT ?",
            params,
        ).fetchall()
        return tuple(self._row_to_model(r) for r in rows)

    def count_pending(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS cnt FROM approval_request WHERE status = 'pending'"
        ).fetchone()
        return int(row["cnt"])

    def list_expired_pending(
        self, *, now_ms: int, limit: int = 100
    ) -> tuple[ApprovalRequest, ...]:
        rows = self._conn.execute(
            """
            SELECT * FROM approval_request
            WHERE status = 'pending' AND expires_at_ms <= ?
            ORDER BY expires_at_ms ASC, created_at_ms ASC
            LIMIT ?
            """,
            (now_ms, limit),
        ).fetchall()
        return tuple(self._row_to_model(r) for r in rows)


class SqliteOperatorCredentialRepository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    @staticmethod
    def _row_to_model(row: sqlite3.Row) -> OperatorCredential:
        return OperatorCredential(
            credential_id=str(row["credential_id"]),
            name=str(row["name"]),
            secret_sha256=str(row["secret_sha256"]),
            status=OperatorStatus(str(row["status"])),
            created_at_ms=int(row["created_at_ms"]),
            last_used_at_ms=(
                int(row["last_used_at_ms"])
                if row["last_used_at_ms"] is not None
                else None
            ),
            revoked_at_ms=(
                int(row["revoked_at_ms"]) if row["revoked_at_ms"] is not None else None
            ),
        )

    def insert(self, cred: OperatorCredential) -> None:
        try:
            self._conn.execute(
                """
                INSERT INTO operator_credential (
                    credential_id, name, secret_sha256, status,
                    created_at_ms, last_used_at_ms, revoked_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cred.credential_id,
                    cred.name,
                    cred.secret_sha256,
                    cred.status.value,
                    cred.created_at_ms,
                    cred.last_used_at_ms,
                    cred.revoked_at_ms,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise _translate_integrity_error(
                exc, context="operator_credential.insert"
            ) from exc

    def get_by_id(self, credential_id: str) -> OperatorCredential | None:
        row = self._conn.execute(
            "SELECT * FROM operator_credential WHERE credential_id = ?",
            (credential_id,),
        ).fetchone()
        return self._row_to_model(row) if row is not None else None

    def list_credentials(
        self,
        *,
        status: OperatorStatus | None = None,
        limit: int = 100,
    ) -> tuple[OperatorCredential, ...]:
        clauses = ["1=1"]
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status.value)
        params.append(limit)
        rows = self._conn.execute(
            f"SELECT * FROM operator_credential WHERE {' AND '.join(clauses)} "
            "ORDER BY created_at_ms DESC LIMIT ?",
            params,
        ).fetchall()
        return tuple(self._row_to_model(r) for r in rows)

    def touch_last_used(self, *, credential_id: str, now_ms: int) -> None:
        self._conn.execute(
            "UPDATE operator_credential SET last_used_at_ms = ? WHERE credential_id = ? AND status = 'active'",
            (now_ms, credential_id),
        )

    def revoke(self, *, credential_id: str, now_ms: int) -> bool:
        cur = self._conn.execute(
            """
            UPDATE operator_credential
            SET status = 'revoked', revoked_at_ms = ?
            WHERE credential_id = ? AND status = 'active'
            """,
            (now_ms, credential_id),
        )
        return cur.rowcount == 1


class SqliteEnrollmentTokenRepository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    @staticmethod
    def _row_to_model(row: sqlite3.Row) -> AgentEnrollmentToken:
        return AgentEnrollmentToken(
            enrollment_id=str(row["enrollment_id"]),
            agent_id=int(row["agent_id"]),
            label=str(row["label"]),
            status=EnrollmentTokenStatus(str(row["status"])),
            secret_sha256=str(row["secret_sha256"]),
            default_discoverable=bool(int(row["default_discoverable"])),
            lease_ttl_seconds=int(row["lease_ttl_seconds"]),
            ticket_ttl_seconds=int(row["ticket_ttl_seconds"]),
            issued_by_actor=str(row["issued_by_actor"]),
            expires_at_ms=(
                int(row["expires_at_ms"]) if row["expires_at_ms"] is not None else None
            ),
            last_used_at_ms=(
                int(row["last_used_at_ms"])
                if row["last_used_at_ms"] is not None
                else None
            ),
            version=int(row["version"]),
            created_at_ms=int(row["created_at_ms"]),
            updated_at_ms=int(row["updated_at_ms"]),
        )

    def insert(self, token: AgentEnrollmentToken) -> None:
        try:
            self._conn.execute(
                """
                INSERT INTO agent_enrollment_token (
                    enrollment_id, agent_id, label, status, secret_sha256,
                    default_discoverable, lease_ttl_seconds, ticket_ttl_seconds,
                    issued_by_actor, expires_at_ms, last_used_at_ms,
                    version, created_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    token.enrollment_id,
                    token.agent_id,
                    token.label,
                    token.status.value,
                    token.secret_sha256,
                    1 if token.default_discoverable else 0,
                    token.lease_ttl_seconds,
                    token.ticket_ttl_seconds,
                    token.issued_by_actor,
                    token.expires_at_ms,
                    token.last_used_at_ms,
                    token.version,
                    token.created_at_ms,
                    token.updated_at_ms,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise _translate_integrity_error(
                exc, context="agent_enrollment_token.insert"
            ) from exc

    def update(self, token: AgentEnrollmentToken, *, expected_version: int) -> None:
        cur = self._conn.execute(
            """
            UPDATE agent_enrollment_token
            SET label = ?, status = ?, secret_sha256 = ?,
                default_discoverable = ?, lease_ttl_seconds = ?,
                ticket_ttl_seconds = ?, expires_at_ms = ?, last_used_at_ms = ?,
                version = ?, updated_at_ms = ?
            WHERE enrollment_id = ? AND version = ?
            """,
            (
                token.label,
                token.status.value,
                token.secret_sha256,
                1 if token.default_discoverable else 0,
                token.lease_ttl_seconds,
                token.ticket_ttl_seconds,
                token.expires_at_ms,
                token.last_used_at_ms,
                token.version,
                token.updated_at_ms,
                token.enrollment_id,
                expected_version,
            ),
        )
        _require_updated(cur, entity="agent_enrollment_token")

    def delete(self, enrollment_id: str) -> None:
        cur = self._conn.execute(
            "DELETE FROM agent_enrollment_token WHERE enrollment_id = ?",
            (enrollment_id,),
        )
        _require_updated(cur, entity="agent_enrollment_token")

    def delete_for_agent(self, agent_id: int) -> tuple[str, ...]:
        rows = self._conn.execute(
            "SELECT enrollment_id FROM agent_enrollment_token WHERE agent_id = ?",
            (agent_id,),
        ).fetchall()
        ids = tuple(str(r["enrollment_id"]) for r in rows)
        if ids:
            self._conn.execute(
                "DELETE FROM agent_enrollment_token WHERE agent_id = ?",
                (agent_id,),
            )
        return ids

    def get_by_id(self, enrollment_id: str) -> AgentEnrollmentToken | None:
        row = self._conn.execute(
            "SELECT * FROM agent_enrollment_token WHERE enrollment_id = ?",
            (enrollment_id,),
        ).fetchone()
        return self._row_to_model(row) if row is not None else None

    def list_tokens(
        self,
        *,
        agent_id: int | None = None,
        status: EnrollmentTokenStatus | None = None,
        limit: int = 100,
    ) -> tuple[AgentEnrollmentToken, ...]:
        clauses = ["1=1"]
        params: list[Any] = []
        if agent_id is not None:
            clauses.append("agent_id = ?")
            params.append(agent_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status.value)
        params.append(limit)
        rows = self._conn.execute(
            f"SELECT * FROM agent_enrollment_token WHERE {' AND '.join(clauses)} "
            "ORDER BY created_at_ms DESC LIMIT ?",
            params,
        ).fetchall()
        return tuple(self._row_to_model(r) for r in rows)


# SQL projection of HistoryVisibilityPolicy for directory ranking only.
_VISIBLE_FLOOR = "CASE WHEN c.history_visibility='since_join' THEN m.joined_after_sequence ELSE 0 END"
_RECENT_CONTACTS = f"""
WITH mine AS MATERIALIZED (
    SELECT c.chat_id, c.chat_kind, m.session_id AS viewer, {_VISIBLE_FLOOR} AS floor
    FROM chat_member m JOIN chat c ON c.chat_id=m.chat_id
    WHERE m.session_id=? AND m.status='active' AND c.status IN ('active','closed')
), group_last AS (
    SELECT v.chat_id, x.sender_member_id, MAX(x.event_sequence) AS seq
    FROM mine v CROSS JOIN chat_message x ON x.chat_id=v.chat_id AND x.event_sequence>v.floor
    WHERE v.chat_kind='group'
    GROUP BY v.chat_id,x.sender_member_id
), positions AS (
    SELECT v.chat_id, p.session_id AS peer,
        (SELECT max(x.event_sequence) FROM chat_message x WHERE x.chat_id=v.chat_id AND x.event_sequence>v.floor) AS seq
    FROM mine v JOIN chat_member p ON p.chat_id=v.chat_id AND p.session_id<>v.viewer
    WHERE v.chat_kind='direct'
    UNION ALL
    SELECT g.chat_id,p.session_id,g.seq
    FROM group_last g JOIN mine v ON v.chat_id=g.chat_id
    JOIN chat_member p ON p.member_id=g.sender_member_id AND p.chat_id=g.chat_id
    WHERE p.status='active' AND p.session_id<>v.viewer
), ranked AS (
    SELECT p.peer,x.sent_at_ms AS last_ms,x.message_id AS last_id,
        row_number() OVER (PARTITION BY p.peer ORDER BY x.sent_at_ms DESC,x.message_id DESC) AS rn
    FROM positions p JOIN chat_message x ON x.chat_id=p.chat_id AND x.event_sequence=p.seq
)
SELECT peer,last_ms,last_id FROM ranked WHERE rn=1
"""


class SqliteAgentSessionRepository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def access_subject(
        self, session_id: int
    ) -> tuple[SessionAccess, EnvironmentAccess | None] | None:
        row = self._conn.execute(
            """
            SELECT s.session_id,s.agent_id,s.status,s.name,s.description,s.version,
                   s.presented_identity_sha256,s.enrollment_id,s.active_lease_id,
                   s.active_lease_expires_at_ms,a.status AS agent_status,a.wakeup_mode
            FROM agent_session s LEFT JOIN registered_agent a ON s.agent_id=a.agent_id
            WHERE s.session_id=?
        """,
            (session_id,),
        ).fetchone()
        if row is None:
            return None
        session = SessionAccess(
            session_id=row["session_id"],
            agent_id=row["agent_id"],
            status=AgentSessionStatus(row["status"]),
            name=row["name"],
            description=row["description"],
            version=row["version"],
            presented_identity_sha256=row["presented_identity_sha256"],
            enrollment_id=row["enrollment_id"],
            active_lease_id=row["active_lease_id"],
            active_lease_expires_at_ms=row["active_lease_expires_at_ms"],
        )
        agent = (
            EnvironmentAccess(
                row["agent_id"],
                AgentStatus(row["agent_status"]),
                AgentWakeupMode(row["wakeup_mode"]),
            )
            if row["agent_status"] is not None
            else None
        )
        return session, agent

    def pushable_session_ids(self, ids: tuple[int, ...]) -> frozenset[int]:
        if not ids:
            return frozenset()
        rows = self._conn.execute(
            """
            SELECT s.session_id FROM agent_session s JOIN registered_agent a ON s.agent_id=a.agent_id
            WHERE s.session_id IN (SELECT value FROM json_each(?))
            AND s.status='active' AND a.status='active' AND a.wakeup_mode IN ('sdk_driver','http_push')
        """,
            (json.dumps(ids),),
        )
        return frozenset(row[0] for row in rows)

    @staticmethod
    def _row_to_model(row: sqlite3.Row) -> AgentSession:
        raw_extra = row["additional_workspaces_json"]
        additional_ws = tuple(str(x) for x in json.loads(str(raw_extra or "[]")))
        raw_rc = json.loads(str(row["runtime_config_json"] or "{}"))
        if raw_rc and "driver_kind" in raw_rc:
            rc = session_runtime_config_from_dict(
                driver_kind=AgentDriverKind(str(raw_rc["driver_kind"])), data=raw_rc
            )
        else:
            rc = EmptySessionRuntimeConfig()
        return AgentSession(
            session_id=int(row["session_id"]),
            agent_id=int(row["agent_id"]),
            name=str(row["name"]),
            description=str(row["description"]),
            initial_prompt=row["initial_prompt"],
            presented_identity_sha256=row["presented_identity_sha256"],
            discoverable=bool(int(row["discoverable"])),
            status=AgentSessionStatus(str(row["status"])),
            binding_status=SessionBindingStatus(str(row["binding_status"])),
            external_session_id=row["external_session_id"],
            workspace_root=row["workspace_root"],
            additional_workspaces=additional_ws,
            model=row["model"],
            model_catalog_match=ModelCatalogMatch(str(row["model_catalog_match"])),
            model_verified_refresh_id=row["model_verified_refresh_id"],
            runtime_config=rc,
            config_version=int(row["config_version"]),
            enrollment_id=row["enrollment_id"],
            resume_secret_sha256=row["resume_secret_sha256"],
            active_lease_id=row["active_lease_id"],
            active_lease_expires_at_ms=(
                int(row["active_lease_expires_at_ms"])
                if row["active_lease_expires_at_ms"] is not None
                else None
            ),
            active_bridge_instance_id=row["active_bridge_instance_id"],
            last_enroll_request_id=row["last_enroll_request_id"],
            enrollment_identity_kind=(
                EnrollmentIdentityKind(str(row["enrollment_identity_kind"]))
                if row["enrollment_identity_kind"] is not None
                else None
            ),
            enrollment_conversation_key_sha256=row[
                "enrollment_conversation_key_sha256"
            ],
            pending_enroll_claim_sha256=row["pending_enroll_claim_sha256"],
            pending_enroll_claim_expires_at_ms=(
                int(row["pending_enroll_claim_expires_at_ms"])
                if row["pending_enroll_claim_expires_at_ms"] is not None
                else None
            ),
            version=int(row["version"]),
            created_at_ms=int(row["created_at_ms"]),
            updated_at_ms=int(row["updated_at_ms"]),
        )

    def _compute_active_external_binding_key(self, session: AgentSession) -> str | None:
        if (
            session.status is not AgentSessionStatus.ACTIVE
            or session.binding_status is not SessionBindingStatus.BOUND
            or session.external_session_id is None
        ):
            return None
        agent = SqliteAgentRepository(self._conn).get_by_id(session.agent_id)
        if agent is None:
            return None
        return session.active_external_binding_key_for(agent)

    def insert(self, session: AgentSession) -> None:
        binding_key = self._compute_active_external_binding_key(session)
        try:
            self._conn.execute(
                """
                INSERT INTO agent_session (
                    session_id, agent_id, name, description, initial_prompt,presented_identity_sha256,discoverable,
                    status, binding_status, external_session_id,
                    active_external_binding_key, workspace_root,
                    additional_workspaces_json, model, model_catalog_match,
                    model_verified_refresh_id, runtime_config_json, config_version,
                    enrollment_id, resume_secret_sha256,
                    active_lease_id, active_lease_expires_at_ms,
                    active_bridge_instance_id, last_enroll_request_id,
                    enrollment_identity_kind, enrollment_conversation_key_sha256,
                    pending_enroll_claim_sha256, pending_enroll_claim_expires_at_ms,
                    version, created_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session.session_id,
                    session.agent_id,
                    session.name,
                    session.description,
                    session.initial_prompt,
                    session.presented_identity_sha256,
                    1 if session.discoverable else 0,
                    session.status.value,
                    session.binding_status.value,
                    session.external_session_id,
                    binding_key,
                    session.workspace_root,
                    canonical_json_str(list(session.additional_workspaces)),
                    session.model,
                    session.model_catalog_match.value,
                    session.model_verified_refresh_id,
                    canonical_json_str(session.runtime_config.to_dict()),
                    session.config_version,
                    session.enrollment_id,
                    session.resume_secret_sha256,
                    session.active_lease_id,
                    session.active_lease_expires_at_ms,
                    session.active_bridge_instance_id,
                    session.last_enroll_request_id,
                    (
                        session.enrollment_identity_kind.value
                        if session.enrollment_identity_kind is not None
                        else None
                    ),
                    session.enrollment_conversation_key_sha256,
                    session.pending_enroll_claim_sha256,
                    session.pending_enroll_claim_expires_at_ms,
                    session.version,
                    session.created_at_ms,
                    session.updated_at_ms,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise _translate_integrity_error(
                exc, context="agent_session.insert"
            ) from exc

    def update(self, session: AgentSession, *, expected_version: int) -> None:
        binding_key = self._compute_active_external_binding_key(session)
        try:
            cur = self._conn.execute(
                """
                UPDATE agent_session
                SET agent_id = ?, name = ?, description = ?, discoverable = ?, status = ?,
                    binding_status = ?, external_session_id = ?,
                    active_external_binding_key = ?, workspace_root = ?,
                    additional_workspaces_json = ?, model = ?,
                    model_catalog_match = ?, model_verified_refresh_id = ?,
                    runtime_config_json = ?, config_version = ?,
                    enrollment_id = ?, resume_secret_sha256 = ?,
                    active_lease_id = ?, active_lease_expires_at_ms = ?,
                    active_bridge_instance_id = ?, last_enroll_request_id = ?,
                    enrollment_identity_kind = ?, enrollment_conversation_key_sha256 = ?,
                    pending_enroll_claim_sha256 = ?, pending_enroll_claim_expires_at_ms = ?,
                    version = ?, updated_at_ms = ?
                WHERE session_id = ? AND version = ?
                """,
                (
                    session.agent_id,
                    session.name,
                    session.description,
                    1 if session.discoverable else 0,
                    session.status.value,
                    session.binding_status.value,
                    session.external_session_id,
                    binding_key,
                    session.workspace_root,
                    canonical_json_str(list(session.additional_workspaces)),
                    session.model,
                    session.model_catalog_match.value,
                    session.model_verified_refresh_id,
                    canonical_json_str(session.runtime_config.to_dict()),
                    session.config_version,
                    session.enrollment_id,
                    session.resume_secret_sha256,
                    session.active_lease_id,
                    session.active_lease_expires_at_ms,
                    session.active_bridge_instance_id,
                    session.last_enroll_request_id,
                    (
                        session.enrollment_identity_kind.value
                        if session.enrollment_identity_kind is not None
                        else None
                    ),
                    session.enrollment_conversation_key_sha256,
                    session.pending_enroll_claim_sha256,
                    session.pending_enroll_claim_expires_at_ms,
                    session.version,
                    session.updated_at_ms,
                    session.session_id,
                    expected_version,
                ),
            )
            _require_updated(cur, entity="agent_session")
        except sqlite3.IntegrityError as exc:
            raise _translate_integrity_error(
                exc, context="agent_session.update"
            ) from exc

    def delete(self, session_id: int) -> None:
        cur = self._conn.execute(
            "DELETE FROM agent_session WHERE session_id = ?",
            (session_id,),
        )
        _require_updated(cur, entity="agent_session")

    def record_identity(
        self, session: AgentSession | SessionAccess, digest: str
    ) -> None:
        # Receipt is independent of profile/config edits. Only this method can advance it.
        result = self._conn.execute(
            """UPDATE agent_session SET presented_identity_sha256=?
               WHERE session_id=? AND version=? AND presented_identity_sha256 IS ?""",
            (
                digest,
                session.session_id,
                session.version,
                session.presented_identity_sha256,
            ),
        )
        if result.rowcount != 1:
            raise ConflictError("Agent identity changed during introduction.")

    def by_ids(self, ids: tuple[int, ...]) -> dict[int, AgentSession]:
        if not ids:
            return {}
        rows = self._conn.execute(
            "SELECT * FROM agent_session WHERE session_id IN (SELECT value FROM json_each(?))",
            (json.dumps(ids),),
        )
        return {r["session_id"]: self._row_to_model(r) for r in rows}

    def get_by_id(self, session_id: int) -> AgentSession | None:
        row = self._conn.execute(
            "SELECT * FROM agent_session WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        return self._row_to_model(row) if row is not None else None

    def native_candidates(
        self, external_id: str | None, *, now_ms: int
    ) -> list[AgentSession]:
        rows = self._conn.execute(
            """SELECT s.* FROM agent_session s
                WHERE (s.external_session_id IS NOT NULL
                    AND (? IS NULL OR s.external_session_id = ? COLLATE NOCASE)
                    AND (s.status='active' OR EXISTS (
                       SELECT 1 FROM session_runtime_lease l
                       WHERE l.session_id=s.session_id AND l.lease_expires_at_ms>?
                   )))
                   OR (s.status='active' AND s.enrollment_identity_kind='conversation'
                       AND s.external_session_id IS NULL)""",
            (external_id, external_id, now_ms),
        )
        return [self._row_to_model(row) for row in rows]

    def find_by_enrollment_request(
        self, *, enrollment_id: str, request_id: str
    ) -> AgentSession | None:
        row = self._conn.execute(
            """
            SELECT * FROM agent_session
            WHERE enrollment_id = ? AND last_enroll_request_id = ?
            ORDER BY session_id DESC LIMIT 1
            """,
            (enrollment_id, request_id),
        ).fetchone()
        return self._row_to_model(row) if row is not None else None

    def find_active_by_enrollment_identity_key(
        self, *, enrollment_id: str, key_sha256: str
    ) -> AgentSession | None:
        row = self._conn.execute(
            """
            SELECT * FROM agent_session
            WHERE enrollment_id = ?
              AND enrollment_conversation_key_sha256 = ?
              AND status = 'active'
            LIMIT 1
            """,
            (enrollment_id, key_sha256),
        ).fetchone()
        return self._row_to_model(row) if row is not None else None

    def count_live_leases_for_agent(
        self,
        *,
        agent_id: int,
        now_ms: int,
        exclude_session_id: int | None = None,
    ) -> int:
        if exclude_session_id is not None:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM agent_session
                WHERE agent_id = ?
                  AND session_id <> ?
                  AND status = 'active'
                  AND active_lease_id IS NOT NULL
                  AND active_lease_expires_at_ms IS NOT NULL
                  AND active_lease_expires_at_ms > ?
                """,
                (agent_id, exclude_session_id, now_ms),
            ).fetchone()
        else:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM agent_session
                WHERE agent_id = ?
                  AND status = 'active'
                  AND active_lease_id IS NOT NULL
                  AND active_lease_expires_at_ms IS NOT NULL
                  AND active_lease_expires_at_ms > ?
                """,
                (agent_id, now_ms),
            ).fetchone()
        return int(row["cnt"])

    def list_sessions_with_active_lease(
        self, *, after_id: int = 0, limit: int = 200
    ) -> tuple[AgentSession, ...]:
        rows = self._conn.execute(
            """
            SELECT * FROM agent_session
            WHERE active_lease_id IS NOT NULL AND session_id > ?
            ORDER BY session_id ASC LIMIT ?
            """,
            (after_id, limit),
        ).fetchall()
        return tuple(self._row_to_model(r) for r in rows)

    def clear_leases_for_enrollment(
        self, *, enrollment_id: str, now_ms: int
    ) -> tuple[str, ...]:
        rows = self._conn.execute(
            """
            SELECT active_lease_id FROM agent_session
            WHERE enrollment_id = ? AND active_lease_id IS NOT NULL
            """,
            (enrollment_id,),
        ).fetchall()
        lease_ids = tuple(str(r["active_lease_id"]) for r in rows)
        if lease_ids:
            self._conn.execute(
                """
                UPDATE agent_session
                SET active_lease_id = NULL,
                    active_lease_expires_at_ms = NULL,
                    active_bridge_instance_id = NULL,
                    last_enroll_request_id = NULL,
                    pending_enroll_claim_sha256 = NULL,
                    pending_enroll_claim_expires_at_ms = NULL,
                    version = version + 1,
                    updated_at_ms = ?
                WHERE enrollment_id = ? AND active_lease_id IS NOT NULL
                """,
                (now_ms, enrollment_id),
            )
        return lease_ids

    def list_sessions(
        self,
        *,
        recent_for: Principal | None = None,
        project_scope: ProjectScope | None = None,
        agent_id: int | None = None,
        enrollment_id: str | None = None,
        discoverable_only: bool = False,
        active_only: bool = True,
        keyword: str | None = None,
        after_id: int = 0,
        limit: int = 50,
    ) -> tuple[AgentSession, ...]:
        clauses = ["session_id > ?"]
        params: list[Any] = [after_id]
        if project_scope is not None:
            project_filter("session", project_scope, clauses, params)
        if agent_id is not None:
            clauses.append("agent_id = ?")
            params.append(agent_id)
        if enrollment_id is not None:
            clauses.append("enrollment_id = ?")
            params.append(enrollment_id)
        if discoverable_only:
            clauses.append("discoverable = 1")
        if active_only:
            clauses.append("status = 'active'")
        if keyword and keyword.strip() and project_scope is not None:
            like = _directory_pattern(keyword)
            clauses.append(
                "(name LIKE ? ESCAPE '!' OR description LIKE ? ESCAPE '!' OR 'ses_'||session_id = ?)"
            )
            params.extend([like, like, keyword.strip()])
        elif keyword and keyword.strip():
            like = f"%{keyword.strip()}%"
            clauses.append("(name LIKE ? OR description LIKE ?)")
            params.extend([like, like])
        source = "agent_session"
        order = "session_id ASC"
        if recent_for is not None:
            # Reduce visible messages to one position per author (one per DM)
            # before looking up timestamps. Never rank by profile or chat edits.
            source += f" JOIN ({_RECENT_CONTACTS}) activity ON activity.peer=agent_session.session_id"
            params.insert(0, recent_for.session_id_int)
            order = "activity.last_ms DESC, activity.last_id DESC,session_id DESC"
        params.append(limit)
        rows = self._conn.execute(
            f"SELECT agent_session.* FROM {source} WHERE {' AND '.join(clauses)} ORDER BY {order} LIMIT ?",
            params,
        ).fetchall()
        return tuple(self._row_to_model(r) for r in rows)


class SqliteSessionRuntimeLeaseRepository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    @staticmethod
    def _row_to_model(row: sqlite3.Row) -> SessionRuntimeLease:
        return SessionRuntimeLease(
            session_id=int(row["session_id"]),
            runtime_instance_id=str(row["runtime_instance_id"]),
            owner_worker_id=str(row["owner_worker_id"]),
            state=RuntimeLeaseState(str(row["state"])),
            runtime_fingerprint=str(row["runtime_fingerprint"]),
            lease_expires_at_ms=int(row["lease_expires_at_ms"]),
            generation=int(row["generation"]),
            last_activity_at_ms=int(row["last_activity_at_ms"]),
            created_at_ms=int(row["created_at_ms"]),
            updated_at_ms=int(row["updated_at_ms"]),
        )

    def by_session_ids(self, ids: tuple[int, ...]) -> dict[int, SessionRuntimeLease]:
        if not ids:
            return {}
        rows = self._conn.execute(
            "SELECT * FROM session_runtime_lease WHERE session_id IN (SELECT value FROM json_each(?))",
            (json.dumps(ids),),
        )
        return {r["session_id"]: self._row_to_model(r) for r in rows}

    def get_by_session(self, session_id: int) -> SessionRuntimeLease | None:
        row = self._conn.execute(
            "SELECT * FROM session_runtime_lease WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        return self._row_to_model(row) if row is not None else None

    def count_live_for_agent(
        self,
        *,
        agent_id: int,
        now_ms: int,
        exclude_session_id: int | None = None,
    ) -> int:
        if exclude_session_id is not None:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM session_runtime_lease l
                JOIN agent_session s ON s.session_id = l.session_id
                WHERE s.agent_id = ?
                  AND l.session_id <> ?
                  AND l.lease_expires_at_ms > ?
                """,
                (agent_id, exclude_session_id, now_ms),
            ).fetchone()
        else:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM session_runtime_lease l
                JOIN agent_session s ON s.session_id = l.session_id
                WHERE s.agent_id = ?
                  AND l.lease_expires_at_ms > ?
                """,
                (agent_id, now_ms),
            ).fetchone()
        return int(row["cnt"])

    def acquire_or_takeover(
        self,
        *,
        session_id: int,
        runtime_instance_id: str,
        owner_worker_id: str,
        runtime_fingerprint: str,
        lease_expires_at_ms: int,
        now_ms: int,
    ) -> tuple[SessionRuntimeLease | None, str | None]:
        existing = self.get_by_session(session_id)
        if existing is None:
            lease = SessionRuntimeLease(
                session_id=session_id,
                runtime_instance_id=runtime_instance_id,
                owner_worker_id=owner_worker_id,
                state=RuntimeLeaseState.STARTING,
                runtime_fingerprint=runtime_fingerprint,
                lease_expires_at_ms=lease_expires_at_ms,
                generation=1,
                last_activity_at_ms=now_ms,
                created_at_ms=now_ms,
                updated_at_ms=now_ms,
            )
            try:
                self._conn.execute(
                    """
                    INSERT INTO session_runtime_lease (
                        session_id, runtime_instance_id, owner_worker_id, state,
                        runtime_fingerprint, lease_expires_at_ms, generation,
                        last_activity_at_ms, created_at_ms, updated_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        lease.session_id,
                        lease.runtime_instance_id,
                        lease.owner_worker_id,
                        lease.state.value,
                        lease.runtime_fingerprint,
                        lease.lease_expires_at_ms,
                        lease.generation,
                        lease.last_activity_at_ms,
                        lease.created_at_ms,
                        lease.updated_at_ms,
                    ),
                )
            except sqlite3.IntegrityError:
                return None, None
            return lease, None

        if existing.lease_expires_at_ms > now_ms:
            return None, None

        new_generation = existing.generation + 1
        cur = self._conn.execute(
            """
            UPDATE session_runtime_lease
            SET runtime_instance_id = ?,
                owner_worker_id = ?,
                state = 'starting',
                runtime_fingerprint = ?,
                lease_expires_at_ms = ?,
                generation = ?,
                last_activity_at_ms = ?,
                updated_at_ms = ?
            WHERE session_id = ?
              AND generation = ?
              AND lease_expires_at_ms <= ?
            """,
            (
                runtime_instance_id,
                owner_worker_id,
                runtime_fingerprint,
                lease_expires_at_ms,
                new_generation,
                now_ms,
                now_ms,
                session_id,
                existing.generation,
                now_ms,
            ),
        )
        if cur.rowcount != 1:
            return None, None
        return self.get_by_session(session_id), existing.runtime_instance_id

    def update_state_and_renew(
        self,
        *,
        session_id: int,
        runtime_instance_id: str,
        owner_worker_id: str,
        state: RuntimeLeaseState,
        lease_expires_at_ms: int,
        now_ms: int,
        update_last_activity: bool = False,
    ) -> bool:
        cur = self._conn.execute(
            """
            UPDATE session_runtime_lease
            SET state = ?,
                lease_expires_at_ms = ?,
                last_activity_at_ms = CASE WHEN ? THEN ? ELSE last_activity_at_ms END,
                updated_at_ms = ?
            WHERE session_id = ?
              AND runtime_instance_id = ?
              AND owner_worker_id = ?
              AND lease_expires_at_ms > ?
            """,
            (
                state.value,
                lease_expires_at_ms,
                1 if update_last_activity else 0,
                now_ms,
                now_ms,
                session_id,
                runtime_instance_id,
                owner_worker_id,
                now_ms,
            ),
        )
        return cur.rowcount == 1

    def release(
        self,
        *,
        session_id: int,
        runtime_instance_id: str,
        owner_worker_id: str | None = None,
    ) -> bool:
        if owner_worker_id is not None:
            cur = self._conn.execute(
                """
                DELETE FROM session_runtime_lease
                WHERE session_id = ?
                  AND runtime_instance_id = ?
                  AND owner_worker_id = ?
                """,
                (session_id, runtime_instance_id, owner_worker_id),
            )
        else:
            cur = self._conn.execute(
                """
                DELETE FROM session_runtime_lease
                WHERE session_id = ? AND runtime_instance_id = ?
                """,
                (session_id, runtime_instance_id),
            )
        return cur.rowcount == 1


class SqliteTicketRepository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    @staticmethod
    def _row_to_model(row: sqlite3.Row) -> AccessTicket:
        return AccessTicket(
            ticket_id=str(row["ticket_id"]),
            status=TicketStatus(str(row["status"])),
            secret_sha256=row["secret_sha256"],
            session_id=int(row["session_id"]),
            ticket_origin=TicketOrigin(str(row["ticket_origin"])),
            issued_by_actor=row["issued_by_actor"],
            expires_at_ms=(
                int(row["expires_at_ms"]) if row["expires_at_ms"] is not None else None
            ),
            issued_by_enrollment_id=row["issued_by_enrollment_id"],
            issued_by_lease_id=row["issued_by_lease_id"],
            issued_by_runtime_id=row["issued_by_runtime_id"],
            version=int(row["version"]),
            created_at_ms=int(row["created_at_ms"]),
            updated_at_ms=int(row["updated_at_ms"]),
        )

    def insert(self, ticket: AccessTicket) -> None:
        try:
            self._conn.execute(
                """
                INSERT INTO access_ticket (
                    ticket_id, status, secret_sha256, session_id,
                    ticket_origin, issued_by_actor, expires_at_ms,
                    issued_by_enrollment_id, issued_by_lease_id, issued_by_runtime_id,
                    version, created_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ticket.ticket_id,
                    ticket.status.value,
                    ticket.secret_sha256,
                    ticket.session_id,
                    ticket.ticket_origin.value,
                    ticket.issued_by_actor,
                    ticket.expires_at_ms,
                    ticket.issued_by_enrollment_id,
                    ticket.issued_by_lease_id,
                    ticket.issued_by_runtime_id,
                    ticket.version,
                    ticket.created_at_ms,
                    ticket.updated_at_ms,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise _translate_integrity_error(exc, context="ticket.insert") from exc

    def update(self, ticket: AccessTicket, *, expected_version: int) -> None:
        try:
            cur = self._conn.execute(
                """
                UPDATE access_ticket
                SET status = ?, secret_sha256 = ?, expires_at_ms = ?,
                    version = ?, updated_at_ms = ?
                WHERE ticket_id = ? AND version = ?
                """,
                (
                    ticket.status.value,
                    ticket.secret_sha256,
                    ticket.expires_at_ms,
                    ticket.version,
                    ticket.updated_at_ms,
                    ticket.ticket_id,
                    expected_version,
                ),
            )
            _require_updated(cur, entity="access_ticket")
        except sqlite3.IntegrityError as exc:
            raise _translate_integrity_error(exc, context="ticket.update") from exc

    def delete(self, ticket_id: str) -> None:
        cur = self._conn.execute(
            "DELETE FROM access_ticket WHERE ticket_id = ?",
            (ticket_id,),
        )
        _require_updated(cur, entity="access_ticket")

    def delete_for_session(self, session_id: int) -> tuple[str, ...]:
        rows = self._conn.execute(
            "SELECT ticket_id FROM access_ticket WHERE session_id = ?",
            (session_id,),
        ).fetchall()
        ticket_ids = tuple(str(r["ticket_id"]) for r in rows)
        if ticket_ids:
            self._conn.execute(
                "DELETE FROM access_ticket WHERE session_id = ?",
                (session_id,),
            )
        return ticket_ids

    def get_by_id(self, ticket_id: str) -> AccessTicket | None:
        row = self._conn.execute(
            "SELECT * FROM access_ticket WHERE ticket_id = ?",
            (ticket_id,),
        ).fetchone()
        return self._row_to_model(row) if row is not None else None

    def revoke_for_runtime(
        self, *, runtime_instance_id: str, now_ms: int
    ) -> tuple[str, ...]:
        rows = self._conn.execute(
            """
            SELECT ticket_id FROM access_ticket
            WHERE ticket_origin = 'managed_runtime'
              AND issued_by_runtime_id = ?
              AND status <> 'revoked'
            """,
            (runtime_instance_id,),
        ).fetchall()
        ids = tuple(str(r["ticket_id"]) for r in rows)
        if ids:
            self._conn.execute(
                """
                UPDATE access_ticket
                SET status = 'revoked', version = version + 1, updated_at_ms = ?
                WHERE ticket_origin = 'managed_runtime'
                  AND issued_by_runtime_id = ?
                  AND status <> 'revoked'
                """,
                (now_ms, runtime_instance_id),
            )
        return ids

    def revoke_managed_runtime_tickets_for_session(
        self, *, session_id: int, now_ms: int
    ) -> tuple[str, ...]:
        rows = self._conn.execute(
            """
            SELECT ticket_id FROM access_ticket
            WHERE session_id = ?
              AND ticket_origin = 'managed_runtime'
              AND status <> 'revoked'
            """,
            (session_id,),
        ).fetchall()
        ids = tuple(str(r["ticket_id"]) for r in rows)
        if ids:
            self._conn.execute(
                """
                UPDATE access_ticket
                SET status = 'revoked', version = version + 1, updated_at_ms = ?
                WHERE session_id = ?
                  AND ticket_origin = 'managed_runtime'
                  AND status <> 'revoked'
                """,
                (now_ms, session_id),
            )
        return ids

    def revoke_managed_runtime_tickets_for_agent(
        self, *, agent_id: int, now_ms: int
    ) -> tuple[str, ...]:
        rows = self._conn.execute(
            """
            SELECT t.ticket_id FROM access_ticket t
            JOIN agent_session s ON s.session_id = t.session_id
            WHERE s.agent_id = ?
              AND t.ticket_origin = 'managed_runtime'
              AND t.status <> 'revoked'
            """,
            (agent_id,),
        ).fetchall()
        ids = tuple(str(r["ticket_id"]) for r in rows)
        if ids:
            placeholders = ",".join("?" for _ in ids)
            self._conn.execute(
                f"""
                UPDATE access_ticket
                SET status = 'revoked', version = version + 1, updated_at_ms = ?
                WHERE ticket_id IN ({placeholders}) AND status <> 'revoked'
                """,
                [now_ms, *ids],
            )
        return ids

    def orphaned_runtime_ids(self, now_ms: int) -> tuple[str, ...]:
        rows = self._conn.execute(
            """
            SELECT t.ticket_id
            FROM access_ticket t
            WHERE t.ticket_origin = 'managed_runtime'
              AND t.status <> 'revoked'
              AND (
                    t.issued_by_runtime_id IS NULL
                 OR NOT EXISTS (
                        SELECT 1 FROM session_runtime_lease l
                        WHERE l.runtime_instance_id = t.issued_by_runtime_id
                          AND l.lease_expires_at_ms > ?
                    )
              )
            """,
            (now_ms,),
        ).fetchall()
        return tuple(str(r["ticket_id"]) for r in rows)

    def revoke_orphaned_managed_runtime_tickets(
        self, *, now_ms: int
    ) -> tuple[str, ...]:
        ids = self.orphaned_runtime_ids(now_ms)
        if ids:
            placeholders = ",".join("?" for _ in ids)
            self._conn.execute(
                f"""
                UPDATE access_ticket
                SET status = 'revoked', version = version + 1, updated_at_ms = ?
                WHERE ticket_id IN ({placeholders}) AND status <> 'revoked'
                """,
                [now_ms, *ids],
            )
        return ids

    def extend_managed_runtime_ticket_expiry(
        self,
        *,
        ticket_id: str,
        expected_version: int,
        new_expires_at_ms: int,
        now_ms: int,
    ) -> bool:
        cur = self._conn.execute(
            """
            UPDATE access_ticket
            SET expires_at_ms = ?, version = version + 1, updated_at_ms = ?
            WHERE ticket_id = ?
              AND version = ?
              AND ticket_origin = 'managed_runtime'
              AND status = 'active'
              AND expires_at_ms > ? AND expires_at_ms < ?
            """,
            (
                new_expires_at_ms,
                now_ms,
                ticket_id,
                expected_version,
                now_ms,
                new_expires_at_ms,
            ),
        )
        return cur.rowcount == 1

    def revoke_for_enrollment(
        self, *, enrollment_id: str, now_ms: int
    ) -> tuple[str, ...]:
        rows = self._conn.execute(
            """
            SELECT ticket_id FROM access_ticket
            WHERE issued_by_enrollment_id = ? AND status <> 'revoked'
            """,
            (enrollment_id,),
        ).fetchall()
        ids = tuple(str(r["ticket_id"]) for r in rows)
        if ids:
            self._conn.execute(
                """
                UPDATE access_ticket
                SET status = 'revoked', version = version + 1, updated_at_ms = ?
                WHERE issued_by_enrollment_id = ? AND status <> 'revoked'
                """,
                (now_ms, enrollment_id),
            )
        return ids

    def revoke_for_session_lease(
        self, *, session_id: int, lease_id: str, now_ms: int
    ) -> tuple[str, ...]:
        rows = self._conn.execute(
            """
            SELECT ticket_id FROM access_ticket
            WHERE session_id = ?
              AND ticket_origin = 'enrollment_lease'
              AND issued_by_lease_id = ?
              AND status <> 'revoked'
            """,
            (session_id, lease_id),
        ).fetchall()
        ids = tuple(str(r["ticket_id"]) for r in rows)
        if ids:
            self._conn.execute(
                """
                UPDATE access_ticket
                SET status = 'revoked', version = version + 1, updated_at_ms = ?
                WHERE session_id = ?
                  AND ticket_origin = 'enrollment_lease'
                  AND issued_by_lease_id = ?
                  AND status <> 'revoked'
                """,
                (now_ms, session_id, lease_id),
            )
        return ids

    def revoke_enrollment_tickets_for_session(
        self, *, session_id: int, now_ms: int
    ) -> tuple[str, ...]:
        rows = self._conn.execute(
            """
            SELECT ticket_id FROM access_ticket
            WHERE session_id = ?
              AND ticket_origin = 'enrollment_lease'
              AND issued_by_enrollment_id IS NOT NULL
              AND status <> 'revoked'
            """,
            (session_id,),
        ).fetchall()
        ids = tuple(str(r["ticket_id"]) for r in rows)
        if ids:
            self._conn.execute(
                """
                UPDATE access_ticket
                SET status = 'revoked', version = version + 1, updated_at_ms = ?
                WHERE session_id = ?
                  AND ticket_origin = 'enrollment_lease'
                  AND issued_by_enrollment_id IS NOT NULL
                  AND status <> 'revoked'
                """,
                (now_ms, session_id),
            )
        return ids

    def list_tickets(
        self,
        *,
        session_id: int | None = None,
        status: TicketStatus | None = None,
        limit: int = 100,
    ) -> tuple[AccessTicket, ...]:
        clauses = ["1=1"]
        params: list[Any] = []
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status.value)
        params.append(limit)
        rows = self._conn.execute(
            f"SELECT * FROM access_ticket WHERE {' AND '.join(clauses)} "
            "ORDER BY created_at_ms DESC LIMIT ?",
            params,
        ).fetchall()
        return tuple(self._row_to_model(r) for r in rows)


class SqliteChatRepository:
    def by_ids(self, ids: tuple[int, ...]) -> dict[int, Chat]:
        if not ids:
            return {}
        rows = self._conn.execute(
            "SELECT * FROM chat WHERE chat_id IN (SELECT value FROM json_each(?))",
            (json.dumps(ids),),
        ).fetchall()
        direct = [r for r in rows if r["title"] is None]
        people = self._directory_members(direct) if direct else {}
        return {
            r["chat_id"]: self._row_to_model(
                r, participants=tuple(people.get(r["chat_id"], ()))
            )
            for r in rows
        }

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def _row_to_model(
        self,
        row: sqlite3.Row,
        *,
        participants: tuple[DirectoryMember, ...] | None = None,
    ) -> Chat:
        kind = ChatKind(str(row["chat_kind"]))
        if kind is ChatKind.DIRECT:
            title = row["title"]
            if title is None:
                if participants is None:
                    names = [
                        r[0] or "已删除"
                        for r in self._conn.execute(
                            "SELECT s.name FROM chat_member m LEFT JOIN agent_session s ON s.session_id=m.session_id WHERE m.chat_id=? ORDER BY m.member_id",
                            (row["chat_id"],),
                        )
                    ]
                else:
                    names = [
                        p.session.name if p.session else "已删除" for p in participants
                    ]
                if len(names) != 2:
                    raise PersistenceError(
                        "Direct chat must contain two peer identities."
                    )
                title = default_direct_title(*names)
            return DirectChat(
                chat_id=int(row["chat_id"]),
                title=title,
                uses_member_title=row["title"] is None,
                description=str(row["description"]),
                status=ChatStatus(str(row["status"])),
                history_visibility=HistoryVisibility(str(row["history_visibility"])),
                event_sequence=int(row["event_sequence"]),
                version=int(row["version"]),
                created_at_ms=int(row["created_at_ms"]),
                updated_at_ms=int(row["updated_at_ms"]),
                pair_participants_key=str(row["pair_participants_key"]),
                active_direct_pair_key=row["active_direct_pair_key"],
            )
        return GroupChat(
            chat_id=int(row["chat_id"]),
            title=str(row["title"]),
            description=str(row["description"]),
            status=ChatStatus(str(row["status"])),
            history_visibility=HistoryVisibility(str(row["history_visibility"])),
            event_sequence=int(row["event_sequence"]),
            version=int(row["version"]),
            created_at_ms=int(row["created_at_ms"]),
            updated_at_ms=int(row["updated_at_ms"]),
            allow_member_invites=bool(int(row["allow_member_invites"])),
            allow_member_mention_all=bool(int(row["allow_member_mention_all"])),
        )

    def insert(self, chat: Chat) -> None:
        allow_invites = (
            1 if isinstance(chat, GroupChat) and chat.allow_member_invites else 0
        )
        allow_mention_all = (
            1 if isinstance(chat, GroupChat) and chat.allow_member_mention_all else 0
        )
        pair_key = chat.pair_participants_key if isinstance(chat, DirectChat) else None
        active_pair_key = (
            chat.active_direct_pair_key if isinstance(chat, DirectChat) else None
        )
        try:
            self._conn.execute(
                """
                INSERT INTO chat (
                    chat_id, chat_kind, title, description, status,
                    history_visibility, allow_member_invites, allow_member_mention_all,
                    pair_participants_key, active_direct_pair_key,
                    event_sequence, version, created_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    chat.chat_id,
                    chat.chat_kind.value,
                    None
                    if isinstance(chat, DirectChat) and chat.uses_member_title
                    else chat.title,
                    chat.description,
                    chat.status.value,
                    chat.history_visibility.value,
                    allow_invites,
                    allow_mention_all,
                    pair_key,
                    active_pair_key,
                    chat.event_sequence,
                    chat.version,
                    chat.created_at_ms,
                    chat.updated_at_ms,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise _translate_integrity_error(exc, context="chat.insert") from exc

    def update(self, chat: Chat, *, expected_version: int) -> None:
        allow_invites = (
            1 if isinstance(chat, GroupChat) and chat.allow_member_invites else 0
        )
        allow_mention_all = (
            1 if isinstance(chat, GroupChat) and chat.allow_member_mention_all else 0
        )
        active_pair_key = (
            chat.active_direct_pair_key if isinstance(chat, DirectChat) else None
        )
        try:
            cur = self._conn.execute(
                """
                UPDATE chat
                SET title = ?, description = ?, status = ?, history_visibility = ?,
                    allow_member_invites = ?, allow_member_mention_all = ?,
                    active_direct_pair_key = ?, event_sequence = ?,
                    version = ?, updated_at_ms = ?
                WHERE chat_id = ? AND version = ?
                """,
                (
                    None
                    if isinstance(chat, DirectChat) and chat.uses_member_title
                    else chat.title,
                    chat.description,
                    chat.status.value,
                    chat.history_visibility.value,
                    allow_invites,
                    allow_mention_all,
                    active_pair_key,
                    chat.event_sequence,
                    chat.version,
                    chat.updated_at_ms,
                    chat.chat_id,
                    expected_version,
                ),
            )
            _require_updated(cur, entity="chat")
            if chat.status is ChatStatus.DELETED:
                self._conn.execute(
                    """DELETE FROM chat_member_read_ahead WHERE member_id IN
                    (SELECT member_id FROM chat_member WHERE chat_id=?)""",
                    (chat.chat_id,),
                )
        except sqlite3.IntegrityError as exc:
            raise _translate_integrity_error(exc, context="chat.update") from exc

    def get_by_id(self, chat_id: int) -> Chat | None:
        row = self._conn.execute(
            "SELECT * FROM chat WHERE chat_id = ?",
            (chat_id,),
        ).fetchone()
        return self._row_to_model(row) if row is not None else None

    def get_chat_kind(self, chat_id: int) -> ChatKind | None:
        row = self._conn.execute(
            "SELECT chat_kind FROM chat WHERE chat_id = ?",
            (chat_id,),
        ).fetchone()
        return ChatKind(str(row["chat_kind"])) if row is not None else None

    def get_active_direct_by_pair_key(self, pair_key: str) -> Chat | None:
        row = self._conn.execute(
            "SELECT * FROM chat WHERE active_direct_pair_key = ?",
            (pair_key,),
        ).fetchone()
        return self._row_to_model(row) if row is not None else None

    def list_groups_for_control_plane(
        self,
        *,
        chat_kind: ChatKind | None = ChatKind.GROUP,
        status: str | None = None,
        keyword: str | None = None,
        before_id: int | None = None,
        project_scope: ProjectScope,
        limit: int = 100,
    ) -> tuple[ControlChatEntry, ...]:
        clauses: list[str] = []
        params: list[Any] = []
        project_filter("chat", project_scope, clauses, params)
        if before_id is not None:
            clauses.append("chat_id < ?")
            params.append(before_id)
        if chat_kind is not None:
            clauses.append("chat_kind = ?")
            params.append(chat_kind.value)
        if status and status.strip():
            clauses.append("status = ?")
            params.append(status.strip())
        else:
            clauses.append("status IN ('active', 'closed')")
        if keyword and keyword.strip():
            like = _directory_pattern(keyword)
            clauses.append("""
                (title LIKE ? ESCAPE '!' OR description LIKE ? ESCAPE '!'
                 OR 'cht_'||chat_id = ? OR EXISTS (
                     SELECT 1 FROM chat_member cm JOIN agent_session s ON s.session_id=cm.session_id
                     WHERE cm.chat_id=chat.chat_id AND (chat.chat_kind='direct' OR cm.status='active')
                       AND s.name LIKE ? ESCAPE '!'
                 ))
            """)
            params.extend([like, like, keyword.strip(), like])
        params.append(limit)
        # Page first. Read only the visible preview, without loading messages' attachments.
        rows = self._conn.execute(
            f"""
            WITH page AS (
                SELECT * FROM chat WHERE {" AND ".join(clauses)} ORDER BY chat_id DESC LIMIT ?
            )
            SELECT p.*,w.cooldown_until_ms,
                (SELECT count(*) FROM chat_message WHERE chat_id=p.chat_id) AS messages,
                (SELECT count(*) FROM (SELECT 1 FROM chat_invitation
                    WHERE chat_id=p.chat_id AND status='pending' LIMIT 200)) AS pending,
                m.sent_at_ms AS latest_ms, substr(m.content_text,1,120) AS preview
            FROM page p LEFT JOIN chat_wakeup_state w ON w.chat_id=p.chat_id
            LEFT JOIN chat_message m ON m.message_id=(
                SELECT message_id FROM chat_message WHERE chat_id=p.chat_id
                ORDER BY event_sequence DESC LIMIT 1)
            ORDER BY p.chat_id DESC
        """,
            params,
        ).fetchall()
        if not rows:
            return ()
        participants = self._directory_members(rows)
        entries = []
        for row in rows:
            people = tuple(participants[row["chat_id"]])
            entries.append(
                ControlChatEntry(
                    chat=self._row_to_model(row, participants=people),
                    participants=people,
                    message_count=row["messages"],
                    last_message_at_ms=row["latest_ms"],
                    last_message_preview=row["preview"],
                    pending_invitation_count=row["pending"],
                    cooldown_until_ms=row["cooldown_until_ms"],
                )
            )
        return tuple(entries)

    def _directory_members(
        self, rows: list[sqlite3.Row]
    ) -> dict[int, list[DirectoryMember]]:
        participants: dict[int, list[DirectoryMember]] = {
            row["chat_id"]: [] for row in rows
        }
        # Retain both direct peers even after closure, but only current group members.
        members = self._conn.execute(
            f"""
            SELECT cm.*,s.name AS session_name,a.agent_id,a.name AS agent_name
            FROM chat_member cm JOIN chat c ON c.chat_id=cm.chat_id
            LEFT JOIN agent_session s ON s.session_id=cm.session_id
            LEFT JOIN registered_agent a ON a.agent_id=s.agent_id
            WHERE cm.chat_id IN ({",".join("?" for _ in rows)})
              AND (c.chat_kind='direct' OR cm.status='active')
            ORDER BY cm.chat_id,cm.member_id
        """,
            tuple(participants),
        )
        for row in members:
            participants[row["chat_id"]].append(
                DirectoryMember(
                    _chat_member_from_row(row),
                    NamedEntityRef.of(
                        row["session_name"], row["session_id"], entity_kind="session"
                    )
                    if row["session_name"] is not None
                    else None,
                    NamedEntityRef.of(
                        row["agent_name"], row["agent_id"], entity_kind="agent"
                    )
                    if row["agent_id"] is not None
                    else None,
                )
            )
        return participants

    def list_accessible_chat_summaries(
        self,
        *,
        project_scope: ProjectScope | None = None,
        principal: Principal,
        recent: bool,
        peer_session_id: int | None,
        chat_kind: ChatKind | None = None,
        keyword: str | None = None,
        after_id: int = 0,
        limit: int = 50,
    ) -> tuple[tuple[AccessibleChat, ...], bool]:
        clauses = [
            "m.session_id = ?",
            "m.status = 'active'",
            "c.status IN ('active', 'closed')",
            "c.chat_id > ?",
        ]
        params: list[Any] = [principal.session_id_int, after_id]
        if project_scope is not None:
            project_filter("chat", project_scope, clauses, params, chat_alias="c")
        if chat_kind is not None:
            clauses.append("c.chat_kind = ?")
            params.append(chat_kind.value)
        if keyword and keyword.strip():
            like = f"%{keyword.strip()}%"
            clauses.append(
                "(c.title LIKE ? OR c.description LIKE ? OR (c.title IS NULL AND EXISTS(SELECT 1 FROM chat_member cm JOIN agent_session s ON s.session_id=cm.session_id WHERE cm.chat_id=c.chat_id AND s.name LIKE ?)))"
            )
            params.extend([like, like, like])
        if peer_session_id is not None:
            clauses.append(
                "c.chat_kind='direct' AND EXISTS (SELECT 1 FROM chat_member p WHERE p.chat_id=c.chat_id AND p.session_id=? AND p.session_id<>m.session_id)"
            )
            params.append(peer_session_id)
        latest = ""
        order = "c.chat_id ASC"
        if recent:
            latest = f""" LEFT JOIN chat_message last ON last.chat_id=c.chat_id AND last.event_sequence=(
                SELECT max(x.event_sequence) FROM chat_message x WHERE x.chat_id=c.chat_id AND x.event_sequence>{_VISIBLE_FLOOR}
            )"""
            order = "last.sent_at_ms DESC,last.message_id DESC,c.chat_id DESC"
        params.append(limit if recent else limit + 1)
        rows = self._conn.execute(
            f"SELECT c.* FROM chat c JOIN chat_member m ON m.chat_id=c.chat_id {latest} "
            f"WHERE {' AND '.join(clauses)} ORDER BY {order} LIMIT ?",
            params,
        ).fetchall()
        if not rows:
            return (), False
        has_more = len(rows) > limit
        rows = rows[:limit]
        people = self._directory_members(rows)
        page = []
        for row in rows:
            members = tuple(people[row["chat_id"]])
            chat = self._row_to_model(row, participants=members)
            own = next(
                p for p in members if p.member.session_id == principal.session_id_int
            )
            peer = (
                next((p for p in members if p is not own), None)
                if chat.chat_kind is ChatKind.DIRECT
                else None
            )
            page.append(
                AccessibleChat(
                    chat,
                    own,
                    peer,
                    sum(p.member.status is MemberStatus.ACTIVE for p in members),
                )
            )
        return tuple(page), has_more


def _chat_member_from_row(row: sqlite3.Row) -> ChatMember:
    return ChatMember(
        member_id=int(row["member_id"]),
        chat_id=int(row["chat_id"]),
        principal=Principal.agent_session(int(row["session_id"])),
        role=MemberRole(str(row["role"])),
        can_speak=bool(int(row["can_speak"])),
        status=MemberStatus(str(row["status"])),
        joined_after_sequence=int(row["joined_after_sequence"]),
        read_through_sequence=int(row["read_through_sequence"]),
        joined_at_ms=int(row["joined_at_ms"]),
        left_at_ms=(int(row["left_at_ms"]) if row["left_at_ms"] is not None else None),
        version=int(row["version"]),
    )


class SqliteMemberRepository:
    def inbox_memberships(
        self, session_id: int, *, chat_ids: tuple[int, ...], agent_ids: tuple[int, ...]
    ) -> tuple[InboxMembership, ...]:
        # Establish a shared chat before resolving a peer's display name.
        params: list[object] = []
        peer_join = ""
        projection = ""
        if agent_ids:
            peer_join = """
                JOIN chat_member peer ON peer.chat_id=m.chat_id
                 AND peer.session_id IN (SELECT value FROM json_each(?))
                 AND (peer.status='active' OR (c.chat_kind='direct' AND c.status='closed'))
            """
            projection = ",peer.session_id AS peer_id,peer.member_id AS sender_id"
            params.append(json.dumps(agent_ids))
        params.append(session_id)
        chat_filter = ""
        if chat_ids:
            chat_filter = " AND m.chat_id IN (SELECT value FROM json_each(?))"
            params.append(json.dumps(chat_ids))
        rows = self._conn.execute(
            f"""
            SELECT m.*, c.status AS chat_status, c.event_sequence AS latest {projection}
            FROM chat_member m JOIN chat c ON c.chat_id=m.chat_id {peer_join}
            WHERE m.session_id=? AND m.status='active' AND c.status IN ('active','closed')
                {chat_filter} ORDER BY m.chat_id
        """,
            params,
        )
        own: dict[int, sqlite3.Row] = {}
        senders: dict[int, list[tuple[int, int]]] = {}
        for row in rows:
            cid = row["chat_id"]
            own[cid] = row
            if agent_ids:
                senders.setdefault(cid, []).append((row["peer_id"], row["sender_id"]))
        return tuple(
            InboxMembership(
                _chat_member_from_row(row),
                ChatStatus(row["chat_status"]),
                row["latest"],
                tuple(senders.get(cid, ())),
            )
            for cid, row in own.items()
        )

    def by_ids(self, ids: tuple[int, ...]) -> dict[int, ChatMember]:
        if not ids:
            return {}
        rows = self._conn.execute(
            "SELECT * FROM chat_member WHERE member_id IN (SELECT value FROM json_each(?))",
            (json.dumps(ids),),
        )
        return {r["member_id"]: _chat_member_from_row(r) for r in rows}

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def insert(self, member: ChatMember) -> None:
        try:
            self._conn.execute(
                """
                INSERT INTO chat_member (
                    member_id, chat_id, session_id,
                    role, can_speak,
                    status, joined_after_sequence, read_through_sequence,
                    joined_at_ms, left_at_ms, version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    member.member_id,
                    member.chat_id,
                    member.session_id,
                    member.role.value,
                    1 if member.can_speak else 0,
                    member.status.value,
                    member.joined_after_sequence,
                    member.read_through_sequence,
                    member.joined_at_ms,
                    member.left_at_ms,
                    member.version,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise _translate_integrity_error(exc, context="chat_member.insert") from exc

    def update(self, member: ChatMember, *, expected_version: int) -> None:
        try:
            cur = self._conn.execute(
                """
                UPDATE chat_member
                SET role = ?,
                    can_speak = ?, status = ?, joined_after_sequence = ?,
                    read_through_sequence = ?, joined_at_ms = ?,
                    left_at_ms = ?, version = ?
                WHERE member_id = ? AND version = ?
                """,
                (
                    member.role.value,
                    1 if member.can_speak else 0,
                    member.status.value,
                    member.joined_after_sequence,
                    member.read_through_sequence,
                    member.joined_at_ms,
                    member.left_at_ms,
                    member.version,
                    member.member_id,
                    expected_version,
                ),
            )
            _require_updated(cur, entity="chat_member")
            if member.status is not MemberStatus.ACTIVE:
                self._conn.execute(
                    "DELETE FROM chat_member_read_ahead WHERE member_id=?",
                    (member.member_id,),
                )
            elif member.read_through_sequence == member.joined_after_sequence:
                self._conn.execute(
                    "DELETE FROM chat_member_read_ahead WHERE member_id=? AND joined_after_sequence<>?",
                    (member.member_id, member.joined_after_sequence),
                )
        except sqlite3.IntegrityError as exc:
            raise _translate_integrity_error(exc, context="chat_member.update") from exc

    def get_by_id(self, *, chat_id: int, member_id: int) -> ChatMember | None:
        row = self._conn.execute(
            "SELECT * FROM chat_member WHERE chat_id = ? AND member_id = ?",
            (chat_id, member_id),
        ).fetchone()
        return _chat_member_from_row(row) if row is not None else None

    def get_by_principal(
        self, *, chat_id: int, principal: Principal
    ) -> ChatMember | None:
        row = self._conn.execute(
            "SELECT * FROM chat_member WHERE chat_id = ? AND session_id = ?",
            (chat_id, principal.session_id_int),
        ).fetchone()
        return _chat_member_from_row(row) if row is not None else None

    def current_names(self, *, chat_id: int) -> dict[int, str]:
        """Read names in the same transaction as membership and send authorization."""
        return dict(
            self._conn.execute(
                "SELECT m.member_id, s.name FROM chat_member m JOIN agent_session s ON s.session_id=m.session_id WHERE m.chat_id=? AND m.status='active' ORDER BY m.member_id",
                (chat_id,),
            )
        )

    def list_by_chat(
        self, *, chat_id: int, active_only: bool = True
    ) -> tuple[ChatMember, ...]:
        if active_only:
            rows = self._conn.execute(
                "SELECT * FROM chat_member WHERE chat_id = ? AND status = 'active' ORDER BY member_id ASC",
                (chat_id,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM chat_member WHERE chat_id = ? ORDER BY member_id ASC",
                (chat_id,),
            ).fetchall()
        return tuple(_chat_member_from_row(r) for r in rows)

    def count_active_chats_for_principal(self, principal: Principal) -> int:
        row = self._conn.execute(
            """
            SELECT COUNT(*) AS cnt
            FROM chat_member cm
            JOIN chat c ON c.chat_id = cm.chat_id
            WHERE cm.session_id = ?
              AND cm.status = 'active'
              AND c.status = 'active'
            """,
            (principal.session_id_int,),
        ).fetchone()
        return int(row["cnt"])

    def list_owned_active_groups_for_principal(
        self, principal: Principal
    ) -> tuple[Chat, ...]:
        rows = self._conn.execute(
            """
            SELECT c.*
            FROM chat_member cm
            JOIN chat c ON c.chat_id = cm.chat_id
            WHERE cm.session_id = ?
              AND cm.status = 'active'
              AND cm.role = 'owner'
              AND c.chat_kind = 'group'
              AND c.status = 'active'
            ORDER BY c.chat_id ASC
            """,
            (principal.session_id_int,),
        ).fetchall()
        return tuple(SqliteChatRepository(self._conn)._row_to_model(r) for r in rows)

    def has_any_direct_chat_membership(self, principal: Principal) -> bool:
        row = self._conn.execute(
            """
            SELECT 1
            FROM chat_member cm
            JOIN chat c ON c.chat_id = cm.chat_id
            WHERE cm.session_id = ?
              AND c.chat_kind = 'direct'
            LIMIT 1
            """,
            (principal.session_id_int,),
        ).fetchone()
        return row is not None


class SqliteDeliveryStateRepository:
    def for_epochs(
        self, epochs: tuple[tuple[int, int], ...]
    ) -> dict[tuple[int, int], MemberDeliveryState]:
        if not epochs:
            return {}
        rows = self._conn.execute(
            """
            SELECT * FROM member_delivery_state WHERE (member_id,joined_after_sequence) IN (
                SELECT json_extract(value,'$[0]'),json_extract(value,'$[1]') FROM json_each(?)
            )
        """,
            (json.dumps(epochs),),
        )
        return {
            (r["member_id"], r["joined_after_sequence"]): self._row_to_model(r)
            for r in rows
        }

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    @staticmethod
    def _row_to_model(row: sqlite3.Row) -> MemberDeliveryState:
        return MemberDeliveryState(
            member_id=int(row["member_id"]),
            joined_after_sequence=int(row["joined_after_sequence"]),
            chat_id=int(row["chat_id"]),
            session_id=(
                int(row["session_id"]) if row["session_id"] is not None else None
            ),
            binding_status=MemberDeliveryBindingStatus(str(row["binding_status"])),
            notification_mode=NotificationMode(str(row["notification_mode"])),
            delivered_through_sequence=int(row["delivered_through_sequence"]),
            version=int(row["version"]),
            created_at_ms=int(row["created_at_ms"]),
            updated_at_ms=int(row["updated_at_ms"]),
            released_at_ms=(
                int(row["released_at_ms"])
                if row["released_at_ms"] is not None
                else None
            ),
        )

    def insert(self, state: MemberDeliveryState) -> None:
        try:
            self._conn.execute(
                """
                INSERT INTO member_delivery_state (
                    member_id, joined_after_sequence, chat_id, session_id,
                    binding_status, notification_mode,
                    delivered_through_sequence,
                    version, created_at_ms, updated_at_ms, released_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    state.member_id,
                    state.joined_after_sequence,
                    state.chat_id,
                    state.session_id,
                    state.binding_status.value,
                    state.notification_mode.value,
                    state.delivered_through_sequence,
                    state.version,
                    state.created_at_ms,
                    state.updated_at_ms,
                    state.released_at_ms,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise _translate_integrity_error(
                exc, context="member_delivery_state.insert"
            ) from exc

    def update(self, state: MemberDeliveryState, *, expected_version: int) -> None:
        cur = self._conn.execute(
            """
            UPDATE member_delivery_state
            SET binding_status = ?, notification_mode = ?,
                delivered_through_sequence = ?,
                version = ?, updated_at_ms = ?, released_at_ms = ?
            WHERE member_id = ? AND joined_after_sequence = ? AND version = ?
            """,
            (
                state.binding_status.value,
                state.notification_mode.value,
                state.delivered_through_sequence,
                state.version,
                state.updated_at_ms,
                state.released_at_ms,
                state.member_id,
                state.joined_after_sequence,
                expected_version,
            ),
        )
        _require_updated(cur, entity="member_delivery_state")

    def current_for_chat(self, chat_id: int) -> dict[int, MemberDeliveryState]:
        rows = self._conn.execute(
            """SELECT d.* FROM member_delivery_state d JOIN chat_member m
            ON d.member_id=m.member_id AND d.joined_after_sequence=m.joined_after_sequence
            WHERE m.chat_id=? AND d.chat_id=m.chat_id""",
            (chat_id,),
        )
        return {r["member_id"]: self._row_to_model(r) for r in rows}

    def get_for_epoch(
        self, *, member_id: int, joined_after_sequence: int
    ) -> MemberDeliveryState | None:
        row = self._conn.execute(
            """
            SELECT * FROM member_delivery_state
            WHERE member_id = ? AND joined_after_sequence = ?
            """,
            (member_id, joined_after_sequence),
        ).fetchone()
        return self._row_to_model(row) if row is not None else None

    def list_active_for_chat(self, *, chat_id: int) -> tuple[MemberDeliveryState, ...]:
        rows = self._conn.execute(
            """
            SELECT * FROM member_delivery_state
            WHERE chat_id = ? AND binding_status = 'active'
            ORDER BY member_id ASC
            """,
            (chat_id,),
        ).fetchall()
        return tuple(self._row_to_model(r) for r in rows)

    def count_active_bindings_for_session(
        self,
        *,
        session_id: int,
        exclude_chat_id: int | None = None,
    ) -> int:
        if exclude_chat_id is not None:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM member_delivery_state
                WHERE session_id = ? AND binding_status = 'active' AND chat_id <> ?
                """,
                (session_id, exclude_chat_id),
            ).fetchone()
        else:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM member_delivery_state
                WHERE session_id = ? AND binding_status = 'active'
                """,
                (session_id,),
            ).fetchone()
        return int(row["cnt"])

    def detach_session(self, *, session_id: int, now_ms: int) -> int:
        cur = self._conn.execute(
            """
            UPDATE member_delivery_state
            SET session_id = NULL,
                binding_status = 'released',
                released_at_ms = COALESCE(released_at_ms, ?),
                version = version + 1,
                updated_at_ms = ?
            WHERE session_id = ?
            """,
            (now_ms, now_ms, session_id),
        )
        return cur.rowcount


class SqliteInvitationRepository:
    # Pending invitations identify the live inviter. A settled invitation records the sender at issuance.
    _READ = """
        SELECT i.*, CASE WHEN i.status='pending' THEN (
            SELECT s.name FROM chat_member m JOIN agent_session s ON s.session_id=m.session_id
            WHERE m.member_id=i.inviter_member_id AND m.chat_id=i.chat_id
        ) END AS current_inviter_name FROM chat_invitation i
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    @staticmethod
    def _row_to_model(row: sqlite3.Row) -> ChatInvitation:
        return ChatInvitation(
            invitation_id=int(row["invitation_id"]),
            chat_id=int(row["chat_id"]),
            inviter_member_id=int(row["inviter_member_id"]),
            inviter_name=str(row["current_inviter_name"] or row["inviter_name"]),
            target_principal=Principal.agent_session(int(row["target_session_id"])),
            suggested_notification_mode=NotificationMode(
                str(row["suggested_notification_mode"])
            ),
            member_prompt=str(row["member_prompt"]),
            invite_message=str(row["invite_message"]),
            status=InvitationStatus(str(row["status"])),
            decision_reason=row["decision_reason"],
            result_member_id=(
                int(row["result_member_id"])
                if row["result_member_id"] is not None
                else None
            ),
            result_joined_after_sequence=(
                int(row["result_joined_after_sequence"])
                if row["result_joined_after_sequence"] is not None
                else None
            ),
            created_event_sequence=int(row["created_event_sequence"]),
            settled_event_sequence=(
                int(row["settled_event_sequence"])
                if row["settled_event_sequence"] is not None
                else None
            ),
            version=int(row["version"]),
            created_at_ms=int(row["created_at_ms"]),
            updated_at_ms=int(row["updated_at_ms"]),
        )

    def insert(self, invitation: ChatInvitation) -> None:
        try:
            self._conn.execute(
                """
                INSERT INTO chat_invitation (
                    invitation_id, chat_id, inviter_member_id, inviter_name,
                    target_session_id,
                    suggested_notification_mode,
                    member_prompt, invite_message, status, pending_target_key,
                    decision_reason, result_member_id, result_joined_after_sequence,
                    created_event_sequence, settled_event_sequence,
                    version, created_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    invitation.invitation_id,
                    invitation.chat_id,
                    invitation.inviter_member_id,
                    invitation.inviter_name,
                    invitation.target_principal.session_id_int,
                    invitation.suggested_notification_mode.value,
                    invitation.member_prompt,
                    invitation.invite_message,
                    invitation.status.value,
                    invitation.pending_target_key,
                    invitation.decision_reason,
                    invitation.result_member_id,
                    invitation.result_joined_after_sequence,
                    invitation.created_event_sequence,
                    invitation.settled_event_sequence,
                    invitation.version,
                    invitation.created_at_ms,
                    invitation.updated_at_ms,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise _translate_integrity_error(
                exc, context="chat_invitation.insert"
            ) from exc

    def update(self, invitation: ChatInvitation, *, expected_version: int) -> None:
        try:
            cur = self._conn.execute(
                """
                UPDATE chat_invitation
                SET status = ?, pending_target_key = ?, decision_reason = ?,
                    result_member_id = ?, result_joined_after_sequence = ?,
                    settled_event_sequence = ?, version = ?, updated_at_ms = ?
                WHERE invitation_id = ? AND version = ?
                """,
                (
                    invitation.status.value,
                    invitation.pending_target_key,
                    invitation.decision_reason,
                    invitation.result_member_id,
                    invitation.result_joined_after_sequence,
                    invitation.settled_event_sequence,
                    invitation.version,
                    invitation.updated_at_ms,
                    invitation.invitation_id,
                    expected_version,
                ),
            )
            _require_updated(cur, entity="chat_invitation")
        except sqlite3.IntegrityError as exc:
            raise _translate_integrity_error(
                exc, context="chat_invitation.update"
            ) from exc

    def get_by_id(self, invitation_id: int) -> ChatInvitation | None:
        row = self._conn.execute(
            self._READ + " WHERE invitation_id = ?",
            (invitation_id,),
        ).fetchone()
        return self._row_to_model(row) if row is not None else None

    def list_invitations(
        self,
        *,
        chat_id: int | None = None,
        target_principal: Principal | None = None,
        status: InvitationStatus | None = None,
        after_id: int = 0,
        limit: int = 50,
    ) -> tuple[ChatInvitation, ...]:
        clauses = ["invitation_id > ?"]
        params: list[Any] = [after_id]
        if chat_id is not None:
            clauses.append("chat_id = ?")
            params.append(chat_id)
        if target_principal is not None:
            clauses.append("target_session_id = ?")
            params.append(target_principal.session_id_int)
        if status is not None:
            clauses.append("status = ?")
            params.append(status.value)
        params.append(limit)
        rows = self._conn.execute(
            self._READ + f" WHERE {' AND '.join(clauses)} "
            "ORDER BY invitation_id ASC LIMIT ?",
            params,
        ).fetchall()
        return tuple(self._row_to_model(r) for r in rows)

    def cancel_all_pending_for_chat(
        self,
        *,
        chat_id: int,
        settled_event_sequence: int,
        reason: str,
        now_ms: int,
    ) -> int:
        cur = self._conn.execute(
            """
            UPDATE chat_invitation
            SET status = 'cancelled', pending_target_key = NULL,
                decision_reason = ?, settled_event_sequence = ?,
                version = version + 1, updated_at_ms = ?
            WHERE chat_id = ? AND status = 'pending'
            """,
            (reason, settled_event_sequence, now_ms, chat_id),
        )
        return cur.rowcount


class SqliteEventRepository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def append(self, event: ChatEvent) -> None:
        self._conn.execute(
            """
            INSERT INTO chat_event (
                chat_id, event_sequence, event_type, actor_key, actor_member_id,
                payload_json, payload_sha256, created_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event.chat_id,
                event.event_sequence,
                event.event_type,
                event.actor_key,
                event.actor_member_id,
                canonical_json_str(event.payload),
                event.payload_sha256,
                event.created_at_ms,
            ),
        )

    def list_by_chat(
        self, *, chat_id: int, after_sequence: int = 0, limit: int = 200
    ) -> tuple[ChatEvent, ...]:
        rows = self._conn.execute(
            """
            SELECT * FROM chat_event
            WHERE chat_id = ? AND event_sequence > ?
            ORDER BY event_sequence ASC LIMIT ?
            """,
            (chat_id, after_sequence, limit),
        ).fetchall()
        return tuple(
            ChatEvent(
                chat_id=int(r["chat_id"]),
                event_sequence=int(r["event_sequence"]),
                event_type=str(r["event_type"]),
                actor_key=str(r["actor_key"]),
                actor_member_id=(
                    int(r["actor_member_id"])
                    if r["actor_member_id"] is not None
                    else None
                ),
                payload=json.loads(str(r["payload_json"])),
                payload_sha256=str(r["payload_sha256"]),
                created_at_ms=int(r["created_at_ms"]),
            )
            for r in rows
        )


class SqliteAttachmentRepository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    @staticmethod
    def _row_to_model(row: sqlite3.Row) -> ChatAttachment:
        return ChatAttachment(
            attachment_id=int(row["attachment_id"]),
            chat_id=int(row["chat_id"]),
            message_id=int(row["message_id"]),
            ordinal=int(row["ordinal"]),
            uploader_member_id=int(row["uploader_member_id"]),
            uploader_joined_after_sequence=int(row["uploader_joined_after_sequence"]),
            uploader_session_id=(
                int(row["uploader_session_id"])
                if row["uploader_session_id"] is not None
                else None
            ),
            filename=str(row["filename"]),
            mime_type=str(row["mime_type"]),
            byte_size=int(row["byte_size"]),
            content_sha256=str(row["content_sha256"]),
            blob_locator=str(row["blob_locator"]),
            status=AttachmentStatus(str(row["status"])),
            version=int(row["version"]),
            created_at_ms=int(row["created_at_ms"]),
            updated_at_ms=int(row["updated_at_ms"]),
        )

    def insert(self, attachment: ChatAttachment) -> None:
        try:
            self._conn.execute(
                """
                INSERT INTO chat_attachment (
                    attachment_id, chat_id, message_id, ordinal,
                    uploader_member_id, uploader_joined_after_sequence,
                    uploader_session_id, filename, mime_type, byte_size,
                    content_sha256, blob_locator, status, version,
                    created_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    attachment.attachment_id,
                    attachment.chat_id,
                    attachment.message_id,
                    attachment.ordinal,
                    attachment.uploader_member_id,
                    attachment.uploader_joined_after_sequence,
                    attachment.uploader_session_id,
                    attachment.filename,
                    attachment.mime_type,
                    attachment.byte_size,
                    attachment.content_sha256,
                    attachment.blob_locator,
                    attachment.status.value,
                    attachment.version,
                    attachment.created_at_ms,
                    attachment.updated_at_ms,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise _translate_integrity_error(
                exc, context="chat_attachment.insert"
            ) from exc

    def update(self, attachment: ChatAttachment, *, expected_version: int) -> None:
        cur = self._conn.execute(
            """
            UPDATE chat_attachment
            SET status = ?, version = ?, updated_at_ms = ?
            WHERE attachment_id = ? AND version = ?
            """,
            (
                attachment.status.value,
                attachment.version,
                attachment.updated_at_ms,
                attachment.attachment_id,
                expected_version,
            ),
        )
        _require_updated(cur, entity="chat_attachment")

    def get_by_id(self, attachment_id: int) -> ChatAttachment | None:
        row = self._conn.execute(
            "SELECT * FROM chat_attachment WHERE attachment_id = ?",
            (attachment_id,),
        ).fetchone()
        return self._row_to_model(row) if row is not None else None

    def list_by_message_ids(
        self, message_ids: tuple[int, ...]
    ) -> dict[int, tuple[ChatAttachment, ...]]:
        if not message_ids:
            return {}
        placeholders = ",".join("?" for _ in message_ids)
        rows = self._conn.execute(
            f"SELECT * FROM chat_attachment WHERE message_id IN ({placeholders}) "
            "ORDER BY message_id ASC, ordinal ASC",
            list(message_ids),
        ).fetchall()
        grouped: dict[int, list[ChatAttachment]] = {}
        for r in rows:
            att = self._row_to_model(r)
            grouped.setdefault(att.message_id, []).append(att)
        return {mid: tuple(items) for mid, items in grouped.items()}

    def list_by_chat(self, *, chat_id: int) -> tuple[ChatAttachment, ...]:
        rows = self._conn.execute(
            "SELECT * FROM chat_attachment WHERE chat_id = ? ORDER BY message_id ASC, ordinal ASC",
            (chat_id,),
        ).fetchall()
        return tuple(self._row_to_model(r) for r in rows)

    def enqueue_blob_cleanup(
        self, *, cleanup_id: int, blob_locator: str, reason: str, now_ms: int
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO blob_cleanup_outbox (
                cleanup_id, blob_locator, reason, attempts, created_at_ms, last_error
            ) VALUES (?, ?, ?, 0, ?, NULL)
            """,
            (cleanup_id, blob_locator, reason, now_ms),
        )

    def list_pending_blob_cleanups(
        self, *, limit: int = 100
    ) -> tuple[BlobCleanupEntry, ...]:
        rows = self._conn.execute(
            "SELECT * FROM blob_cleanup_outbox ORDER BY cleanup_id ASC LIMIT ?",
            (limit,),
        ).fetchall()
        return tuple(
            BlobCleanupEntry(
                cleanup_id=int(r["cleanup_id"]),
                blob_locator=str(r["blob_locator"]),
                reason=str(r["reason"]),
                attempts=int(r["attempts"]),
                created_at_ms=int(r["created_at_ms"]),
                last_error=r["last_error"],
            )
            for r in rows
        )

    def delete_blob_cleanup(self, cleanup_id: int) -> None:
        self._conn.execute(
            "DELETE FROM blob_cleanup_outbox WHERE cleanup_id = ?",
            (cleanup_id,),
        )

    def record_blob_cleanup_failure(self, *, cleanup_id: int, error: str) -> None:
        self._conn.execute(
            """
            UPDATE blob_cleanup_outbox
            SET attempts = attempts + 1, last_error = ?
            WHERE cleanup_id = ?
            """,
            (error, cleanup_id),
        )


class SqliteMessageRepository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def _hydrate_rows(self, rows: list[sqlite3.Row]) -> tuple[ChatMessage, ...]:
        if not rows:
            return ()
        msg_ids = tuple(int(r["message_id"]) for r in rows)
        att_map = SqliteAttachmentRepository(self._conn).list_by_message_ids(msg_ids)
        result: list[ChatMessage] = []
        for row in rows:
            mid = int(row["message_id"])
            raw_mentions = json.loads(str(row["mentions_json"]))
            att_refs = tuple(a.to_ref() for a in att_map.get(mid, ()))
            result.append(
                ChatMessage(
                    message_id=mid,
                    chat_id=int(row["chat_id"]),
                    event_sequence=int(row["event_sequence"]),
                    sender_member_id=int(row["sender_member_id"]),
                    sender_session_id=(
                        int(row["sender_session_id"])
                        if row["sender_session_id"] is not None
                        else None
                    ),
                    sender_name=str(row["sender_name"]),
                    content_text=str(row["content_text"]),
                    attachments=att_refs,
                    mentions=tuple(
                        NamedEntityRef(name=str(m["name"]), id=str(m["id"]))
                        for m in raw_mentions
                    ),
                    mention_all=bool(int(row["mention_all"])),
                    reply_to_message_id=(
                        int(row["reply_to_message_id"])
                        if row["reply_to_message_id"] is not None
                        else None
                    ),
                    delivery_timing=DeliveryTiming(str(row["delivery_timing"])),
                    sent_at_ms=int(row["sent_at_ms"]),
                )
            )
        return tuple(result)

    def insert(self, message: ChatMessage) -> None:
        self._conn.execute(
            """
            INSERT INTO chat_message (
                message_id, chat_id, event_sequence, sender_member_id,
                sender_session_id, sender_name, content_text, mentions_json,
                mention_all, reply_to_message_id, delivery_timing, sent_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                message.message_id,
                message.chat_id,
                message.event_sequence,
                message.sender_member_id,
                message.sender_session_id,
                message.sender_name,
                message.content_text,
                canonical_json_str([m.to_dict() for m in message.mentions]),
                1 if message.mention_all else 0,
                message.reply_to_message_id,
                message.delivery_timing.value,
                message.sent_at_ms,
            ),
        )

    def get_by_id(self, *, chat_id: int, message_id: int) -> ChatMessage | None:
        row = self._conn.execute(
            "SELECT * FROM chat_message WHERE chat_id = ? AND message_id = ?",
            (chat_id, message_id),
        ).fetchone()
        return self._hydrate_rows([row])[0] if row is not None else None

    def references(
        self, *, chat_id: int, message_ids: tuple[int, ...]
    ) -> dict[int, MessageReference]:
        if not message_ids:
            return {}
        rows = self._conn.execute(
            """
            SELECT message_id,event_sequence,sender_member_id,sender_name FROM chat_message
            WHERE chat_id=? AND message_id IN (SELECT value FROM json_each(?))
        """,
            (chat_id, json.dumps(message_ids)),
        )
        return {row[0]: MessageReference(*row) for row in rows}

    def get_by_global_id(self, message_id: int) -> ChatMessage | None:
        row = self._conn.execute(
            "SELECT * FROM chat_message WHERE message_id = ?",
            (message_id,),
        ).fetchone()
        return self._hydrate_rows([row])[0] if row is not None else None

    def get_by_ids(
        self, *, chat_id: int, message_ids: tuple[int, ...]
    ) -> tuple[ChatMessage, ...]:
        if not message_ids:
            return ()
        placeholders = ",".join("?" for _ in message_ids)
        rows = self._conn.execute(
            f"SELECT * FROM chat_message WHERE chat_id = ? AND message_id IN ({placeholders}) "
            "ORDER BY event_sequence ASC",
            [chat_id, *message_ids],
        ).fetchall()
        return self._hydrate_rows(list(rows))

    def get_latest_visible(
        self, *, chat_id: int, min_sequence: int, max_sequence: int | None = None
    ) -> ChatMessage | None:
        clauses = ["chat_id = ?", "event_sequence >= ?"]
        params: list[Any] = [chat_id, min_sequence]
        if max_sequence is not None:
            clauses.append("event_sequence <= ?")
            params.append(max_sequence)
        row = self._conn.execute(
            f"SELECT * FROM chat_message WHERE {' AND '.join(clauses)} "
            "ORDER BY event_sequence DESC LIMIT 1",
            params,
        ).fetchone()
        return self._hydrate_rows([row])[0] if row is not None else None

    # All receipt queries use the same two-part read set: the contiguous
    # prefix on the membership, then individual IDs above that prefix.
    _NEW_FOR_MEMBER = """
        x.chat_id=m.chat_id AND x.event_sequence>m.read_through_sequence
        AND x.sender_member_id<>m.member_id
        AND NOT EXISTS (SELECT 1 FROM chat_member_read_ahead r
          WHERE r.member_id=m.member_id AND r.joined_after_sequence=m.joined_after_sequence
          AND r.message_id=x.message_id)
    """

    def _unread_by_member(
        self, members: tuple[ChatMember, ...], senders: tuple[int, ...], *, heads: bool
    ) -> list[sqlite3.Row]:
        if not members:
            return []
        args: list[Any] = []
        where = self._NEW_FOR_MEMBER
        if senders:
            where += " AND x.sender_member_id IN (SELECT value FROM json_each(?))"
            args.append(json.dumps(senders))
        args.append(json.dumps([m.member_id for m in members]))
        if heads:
            sql = f"""SELECT m.member_id FROM chat_member m JOIN chat_message first_msg
                ON first_msg.message_id=(SELECT x.message_id FROM chat_message x
                  WHERE {where} ORDER BY x.event_sequence LIMIT 1)
                WHERE m.member_id IN (SELECT value FROM json_each(?))
                ORDER BY first_msg.sent_at_ms,first_msg.message_id"""
        else:
            sql = f"""SELECT m.member_id,(SELECT count(*) FROM chat_message x
                WHERE {where}) AS n FROM chat_member m
                WHERE m.member_id IN (SELECT value FROM json_each(?))"""
        return self._conn.execute(sql, args).fetchall()

    def unread_counts(
        self,
        members: tuple[ChatMember, ...],
        *,
        sender_member_ids: tuple[int, ...] = (),
    ) -> dict[int, int]:
        return {
            row["member_id"]: row["n"]
            for row in self._unread_by_member(members, sender_member_ids, heads=False)
        }

    def unread_heads(
        self, members: tuple[ChatMember, ...], *, sender_member_ids: tuple[int, ...]
    ) -> tuple[int, ...]:
        return tuple(
            row["member_id"]
            for row in self._unread_by_member(members, sender_member_ids, heads=True)
        )

    def _unread_positions(
        self, member: ChatMember, ids: tuple[int, ...]
    ) -> list[sqlite3.Row]:
        if not ids:
            return []
        return self._conn.execute(
            f"""
            SELECT x.message_id,x.event_sequence FROM chat_member m JOIN chat_message x
              ON {self._NEW_FOR_MEMBER}
            WHERE m.member_id=? AND m.chat_id=? AND m.joined_after_sequence=?
              AND m.status='active' AND x.message_id IN (SELECT value FROM json_each(?))
            ORDER BY x.event_sequence""",
            (
                member.member_id,
                member.chat_id,
                member.joined_after_sequence,
                json.dumps(ids),
            ),
        ).fetchall()

    def unread_ids(
        self, member: ChatMember, message_ids: tuple[int, ...]
    ) -> tuple[int, ...]:
        return tuple(
            r["message_id"] for r in self._unread_positions(member, message_ids)
        )

    def record_read(
        self, member: ChatMember, message_ids: tuple[int, ...]
    ) -> ChatMember:
        """Atomically union actual returned/confirmed incoming IDs, compacting the prefix."""
        fresh = self._unread_positions(member, message_ids)
        if not fresh:
            return member
        # Look for the first real hole after taking this selection. A sequence
        # may represent a membership change or an outgoing message.
        gap = self._conn.execute(
            f"""SELECT x.event_sequence FROM chat_member m JOIN chat_message x
            ON {self._NEW_FOR_MEMBER}
            WHERE m.member_id=? AND x.message_id NOT IN (SELECT value FROM json_each(?))
            ORDER BY x.event_sequence LIMIT 1""",
            (member.member_id, json.dumps(message_ids)),
        ).fetchone()
        previous = member.read_through_sequence
        end = (
            self._conn.execute(
                """SELECT max(event_sequence) FROM chat_message
            WHERE chat_id=? AND sender_member_id<>? AND event_sequence>?
              AND event_sequence<?""",
                (
                    member.chat_id,
                    member.member_id,
                    previous,
                    gap[0] if gap else 2**63 - 1,
                ),
            ).fetchone()[0]
            or previous
        )
        updated = replace(member, read_through_sequence=end, version=member.version + 1)
        SqliteMemberRepository(self._conn).update(
            updated, expected_version=member.version
        )
        key = (member.member_id, member.joined_after_sequence)
        if end > previous:
            self._conn.execute(
                """DELETE FROM chat_member_read_ahead
                WHERE member_id=? AND joined_after_sequence=? AND message_id IN (
                    SELECT message_id FROM chat_message WHERE chat_id=? AND event_sequence>? AND event_sequence<=?
                )""",
                (*key, member.chat_id, previous, end),
            )
        self._conn.executemany(
            """INSERT INTO chat_member_read_ahead
            (member_id,joined_after_sequence,message_id) VALUES(?,?,?)""",
            [(*key, r["message_id"]) for r in fresh if r["event_sequence"] > end],
        )
        return updated

    @staticmethod
    def _build_filter_where(
        *,
        chat_id: int,
        unread: UnreadSelection | None = None,
        incoming_for: ChatMember | None = None,
        min_sequence: int,
        max_sequence: int | None = None,
        before_sequence: int | None = None,
        after_sequence: int | None = None,
        sender_name: str | None = None,
        keyword: str | None = None,
    ) -> tuple[str, list[Any]]:
        clauses = ["chat_id = ?", "event_sequence >= ?"]
        params: list[Any] = [chat_id, min_sequence]
        if unread is not None:
            if unread.member.chat_id != chat_id:
                raise ValueError("Unread selection belongs to a different chat.")
            if incoming_for is not None:
                raise ValueError(
                    "Select either incoming history or unread consumption."
                )
            incoming_for = unread.member
            clauses.append("event_sequence > ?")
            params.append(unread.member.read_through_sequence)
            clauses.append("""NOT EXISTS (SELECT 1 FROM chat_member_read_ahead r
                WHERE r.member_id=? AND r.joined_after_sequence=? AND r.message_id=chat_message.message_id)""")
            params.extend(
                [unread.member.member_id, unread.member.joined_after_sequence]
            )
            if unread.sender_member_ids:
                clauses.append("sender_member_id IN (SELECT value FROM json_each(?))")
                params.append(json.dumps(unread.sender_member_ids))
        if incoming_for is not None:
            if incoming_for.chat_id != chat_id:
                raise ValueError("Recipient belongs to a different chat.")
            clauses.append("sender_member_id <> ?")
            params.append(incoming_for.member_id)
        if max_sequence is not None:
            clauses.append("event_sequence <= ?")
            params.append(max_sequence)
        if before_sequence is not None:
            clauses.append("event_sequence < ?")
            params.append(before_sequence)
        if after_sequence is not None:
            clauses.append("event_sequence > ?")
            params.append(after_sequence)
        if sender_name and sender_name.strip():
            clauses.append("sender_name = ?")
            params.append(sender_name.strip())
        if keyword and keyword.strip():
            clauses.append("content_text LIKE ?")
            params.append(f"%{keyword.strip()}%")
        return " AND ".join(clauses), params

    def query_window(
        self,
        *,
        chat_id: int,
        unread: UnreadSelection | None = None,
        incoming_for: ChatMember | None = None,
        min_sequence: int,
        max_sequence: int | None,
        before_sequence: int | None,
        after_sequence: int | None,
        sender_name: str | None,
        keyword: str | None,
        limit: int,
    ) -> tuple[tuple[ChatMessage, ...], bool, bool]:
        where_sql, params = self._build_filter_where(
            chat_id=chat_id,
            unread=unread,
            incoming_for=incoming_for,
            min_sequence=min_sequence,
            max_sequence=max_sequence,
            before_sequence=before_sequence,
            after_sequence=after_sequence,
            sender_name=sender_name,
            keyword=keyword,
        )
        if after_sequence is not None and before_sequence is None:
            rows = self._conn.execute(
                f"SELECT * FROM chat_message WHERE {where_sql} "
                "ORDER BY event_sequence ASC LIMIT ?",
                [*params, limit + 1],
            ).fetchall()
            has_newer = len(rows) > limit
            msgs = self._hydrate_rows(list(rows[:limit]))
            has_older = False
            if msgs:
                older_sql, older_params = self._build_filter_where(
                    chat_id=chat_id,
                    unread=unread,
                    incoming_for=incoming_for,
                    min_sequence=min_sequence,
                    max_sequence=max_sequence,
                    before_sequence=msgs[0].event_sequence,
                    after_sequence=None,
                    sender_name=sender_name,
                    keyword=keyword,
                )
                older_row = self._conn.execute(
                    f"SELECT 1 FROM chat_message WHERE {older_sql} LIMIT 1",
                    older_params,
                ).fetchone()
                has_older = older_row is not None
            return msgs, has_older, has_newer

        rows = self._conn.execute(
            f"SELECT * FROM chat_message WHERE {where_sql} "
            "ORDER BY event_sequence DESC LIMIT ?",
            [*params, limit + 1],
        ).fetchall()
        has_older = len(rows) > limit
        msgs = self._hydrate_rows(list(reversed(rows[:limit])))
        has_newer = False
        if msgs:
            newer_sql, newer_params = self._build_filter_where(
                chat_id=chat_id,
                unread=unread,
                incoming_for=incoming_for,
                min_sequence=min_sequence,
                max_sequence=max_sequence,
                before_sequence=None,
                after_sequence=msgs[-1].event_sequence,
                sender_name=sender_name,
                keyword=keyword,
            )
            newer_row = self._conn.execute(
                f"SELECT 1 FROM chat_message WHERE {newer_sql} LIMIT 1",
                newer_params,
            ).fetchone()
            has_newer = newer_row is not None
        return msgs, has_older, has_newer

    def count_matching(
        self,
        *,
        chat_id: int,
        unread: UnreadSelection | None = None,
        incoming_for: ChatMember | None = None,
        min_sequence: int,
        max_sequence: int | None = None,
        before_sequence: int | None = None,
        after_sequence: int | None = None,
        sender_name: str | None = None,
        keyword: str | None = None,
    ) -> int:
        where_sql, params = self._build_filter_where(
            chat_id=chat_id,
            unread=unread,
            incoming_for=incoming_for,
            min_sequence=min_sequence,
            max_sequence=max_sequence,
            before_sequence=before_sequence,
            after_sequence=after_sequence,
            sender_name=sender_name,
            keyword=keyword,
        )
        row = self._conn.execute(
            f"SELECT COUNT(*) AS cnt FROM chat_message WHERE {where_sql}",
            params,
        ).fetchone()
        return int(row["cnt"])

    def has_incoming(
        self,
        *,
        sender_member_ids: tuple[int, ...] = (),
        member: ChatMember,
        min_sequence: int,
        after_sequence: int | None,
        through_sequence: int | None = None,
        sender_name: str | None = None,
        keyword: str | None = None,
    ) -> bool:
        where, params = self._build_filter_where(
            chat_id=member.chat_id,
            incoming_for=member,
            min_sequence=min_sequence,
            after_sequence=after_sequence,
            max_sequence=through_sequence,
            sender_name=sender_name,
            keyword=keyword,
        )
        if sender_member_ids:
            where += " AND sender_member_id IN (SELECT value FROM json_each(?))"
            params.append(json.dumps(sender_member_ids))
        return (
            self._conn.execute(
                f"SELECT 1 FROM chat_message WHERE {where} LIMIT 1", params
            ).fetchone()
            is not None
        )


class SqliteCommandLedgerRepository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def get(self, command_identity_sha256: str) -> CommandLedgerEntry | None:
        row = self._conn.execute(
            "SELECT * FROM command_ledger WHERE command_identity_sha256 = ?",
            (command_identity_sha256,),
        ).fetchone()
        if row is None:
            return None
        return CommandLedgerEntry(
            command_identity_sha256=str(row["command_identity_sha256"]),
            actor_principal_key=str(row["actor_principal_key"]),
            command_name=str(row["command_name"]),
            operation_id=str(row["operation_id"]),
            request_fingerprint=str(row["request_fingerprint"]),
            status=str(row["status"]),
            receipt=json.loads(str(row["receipt_json"])),
            created_at_ms=int(row["created_at_ms"]),
        )

    def insert(self, entry: CommandLedgerEntry) -> None:
        self._conn.execute(
            """
            INSERT INTO command_ledger (
                command_identity_sha256, actor_principal_key, command_name,
                operation_id, request_fingerprint, status, receipt_json,
                created_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entry.command_identity_sha256,
                entry.actor_principal_key,
                entry.command_name,
                entry.operation_id,
                entry.request_fingerprint,
                entry.status,
                canonical_json_str(entry.receipt),
                entry.created_at_ms,
            ),
        )


class SqliteDeliveryTaskRepository:
    # A claim awaiting late proof protects its frozen range, not an execution slot.
    _OCCUPIES_SLOT = f"json_extract(ack_json,'$.input_evidence') IS NOT '{InputEvidence.AWAITING_CONFIRMATION.value}'"

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    @staticmethod
    def _row_to_model(row: sqlite3.Row) -> DeliveryTask:
        return DeliveryTask(
            delivery_id=str(row["delivery_id"]),
            introduction_json=row["introduction_json"],
            delivery_kind=DeliveryKind(str(row["delivery_kind"])),
            delivery_timing=DeliveryTiming(str(row["delivery_timing"])),
            chat_id=(int(row["chat_id"]) if row["chat_id"] is not None else None),
            target_session_id=int(row["target_session_id"]),
            target_member_id=(
                int(row["target_member_id"])
                if row["target_member_id"] is not None
                else None
            ),
            joined_after_sequence=(
                int(row["joined_after_sequence"])
                if row["joined_after_sequence"] is not None
                else None
            ),
            target_invitation_id=(
                int(row["target_invitation_id"])
                if row["target_invitation_id"] is not None
                else None
            ),
            approval_request_id=row["approval_request_id"],
            from_sequence=(
                int(row["from_sequence"]) if row["from_sequence"] is not None else None
            ),
            through_sequence=(
                int(row["through_sequence"])
                if row["through_sequence"] is not None
                else None
            ),
            status=DeliveryStatus(str(row["status"])),
            claimed_by_worker_id=row["claimed_by_worker_id"],
            claimed_by_runtime_id=row["claimed_by_runtime_id"],
            input_uuid=row["input_uuid"],
            lease_expires_at_ms=(
                int(row["lease_expires_at_ms"])
                if row["lease_expires_at_ms"] is not None
                else None
            ),
            dispatch_phase=DispatchPhase(str(row["dispatch_phase"])),
            dispatch_history=DispatchHistory(row["dispatch_history"]),
            dispatch_started_at_ms=(
                int(row["dispatch_started_at_ms"])
                if row["dispatch_started_at_ms"] is not None
                else None
            ),
            attempts=int(row["attempts"]),
            max_attempts=int(row["max_attempts"]),
            available_at_ms=(
                int(row["available_at_ms"])
                if row["available_at_ms"] is not None
                else None
            ),
            delivery_guarantee=(
                DeliveryGuarantee(str(row["delivery_guarantee"]))
                if row["delivery_guarantee"] is not None
                else None
            ),
            ack_payload=(
                json.loads(str(row["ack_json"]))
                if row["ack_json"] is not None
                else None
            ),
            last_error=row["last_error"],
            version=int(row["version"]),
            created_at_ms=int(row["created_at_ms"]),
            updated_at_ms=int(row["updated_at_ms"]),
            batch_origin_sequence=(
                int(row["batch_origin_sequence"])
                if row["batch_origin_sequence"] is not None
                else None
            ),
            batch_end_sequence=(
                int(row["batch_end_sequence"])
                if row["batch_end_sequence"] is not None
                else None
            ),
            frozen_end_sequence=(
                int(row["frozen_end_sequence"])
                if row["frozen_end_sequence"] is not None
                else None
            ),
            frozen_page_index=(
                int(row["frozen_page_index"])
                if row["frozen_page_index"] is not None
                else None
            ),
            frozen_total_pages=(
                int(row["frozen_total_pages"])
                if row["frozen_total_pages"] is not None
                else None
            ),
            frozen_has_more_pages=bool(int(row["frozen_has_more_pages"])),
            frozen_message_ids=(
                tuple(int(x) for x in json.loads(str(row["frozen_message_ids_json"])))
                if row["frozen_message_ids_json"] is not None
                else None
            ),
        )

    def insert(self, task: DeliveryTask) -> None:
        self._conn.execute(
            """
            INSERT INTO delivery_task (
                delivery_id, delivery_kind, delivery_timing, chat_id, target_session_id,
                target_member_id, joined_after_sequence, target_invitation_id,
                approval_request_id, from_sequence, through_sequence,
                batch_origin_sequence, batch_end_sequence, frozen_end_sequence,
                frozen_page_index, frozen_total_pages, frozen_has_more_pages,
                frozen_message_ids_json,
                status, claimed_by_worker_id, claimed_by_runtime_id, input_uuid,
                lease_expires_at_ms, dispatch_phase, dispatch_history, dispatch_started_at_ms,
                attempts, max_attempts, available_at_ms,
                delivery_guarantee, ack_json, last_error,
                version, created_at_ms, updated_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                task.delivery_id,
                task.delivery_kind.value,
                task.delivery_timing.value,
                task.chat_id,
                task.target_session_id,
                task.target_member_id,
                task.joined_after_sequence,
                task.target_invitation_id,
                task.approval_request_id,
                task.from_sequence,
                task.through_sequence,
                task.batch_origin_sequence,
                task.batch_end_sequence,
                task.frozen_end_sequence,
                task.frozen_page_index,
                task.frozen_total_pages,
                1 if task.frozen_has_more_pages else 0,
                (
                    canonical_json_str(list(task.frozen_message_ids))
                    if task.frozen_message_ids is not None
                    else None
                ),
                task.status.value,
                task.claimed_by_worker_id,
                task.claimed_by_runtime_id,
                task.input_uuid,
                task.lease_expires_at_ms,
                task.dispatch_phase.value,
                task.dispatch_history.value,
                task.dispatch_started_at_ms,
                task.attempts,
                task.max_attempts,
                task.available_at_ms,
                task.delivery_guarantee.value if task.delivery_guarantee else None,
                canonical_json_str(task.ack_payload)
                if task.ack_payload is not None
                else None,
                task.last_error,
                task.version,
                task.created_at_ms,
                task.updated_at_ms,
            ),
        )

    def coalesce_pending_chat_message_task(
        self,
        *,
        chat_id: int,
        member_id: int,
        joined_after_sequence: int,
        through_sequence: int,
        delivery_timing: DeliveryTiming,
        now_ms: int,
        defer_until_ms: int | None = None,
    ) -> tuple[bool, int | None]:
        row = self._conn.execute(
            """
            SELECT delivery_id, delivery_timing, through_sequence, available_at_ms, version
            FROM delivery_task
            WHERE chat_id = ?
              AND delivery_kind = 'chat_messages'
              AND target_member_id = ?
              AND joined_after_sequence = ?
              AND status = 'pending'
              AND batch_end_sequence IS NULL
            ORDER BY through_sequence DESC, from_sequence DESC
            LIMIT 1
            """,
            (chat_id, member_id, joined_after_sequence),
        ).fetchone()
        if row is None:
            return False, None
        tail_timing = DeliveryTiming(str(row["delivery_timing"]))
        tail_through = int(row["through_sequence"])
        if (
            tail_timing is DeliveryTiming.NEXT
            and delivery_timing is DeliveryTiming.LATER
        ):
            return False, tail_through

        existing_avail = (
            int(row["available_at_ms"]) if row["available_at_ms"] is not None else None
        )
        if existing_avail is None and defer_until_ms is None:
            new_avail: int | None = None
        else:
            new_avail = max(
                x for x in (existing_avail, defer_until_ms) if x is not None
            )
        new_through = max(tail_through, through_sequence)
        cur = self._conn.execute(
            """
            UPDATE delivery_task
            SET through_sequence = ?,
                available_at_ms = ?,
                version = version + 1,
                updated_at_ms = ?
            WHERE delivery_id = ? AND version = ?
            """,
            (
                new_through,
                new_avail,
                now_ms,
                str(row["delivery_id"]),
                int(row["version"]),
            ),
        )
        _require_updated(cur, entity="delivery_task")
        return True, new_through

    def get_by_id(self, delivery_id: str) -> DeliveryTask | None:
        row = self._conn.execute(
            "SELECT * FROM delivery_task WHERE delivery_id = ?",
            (delivery_id,),
        ).fetchone()
        return self._row_to_model(row) if row is not None else None

    def get_by_input_uuid(self, input_uuid: str) -> DeliveryTask | None:
        row = self._conn.execute(
            "SELECT * FROM delivery_task WHERE input_uuid = ?",
            (input_uuid,),
        ).fetchone()
        return self._row_to_model(row) if row is not None else None

    def list_tasks_for_control_plane(
        self,
        *,
        include_direct_chats: bool = True,
        chat_id: int | None = None,
        status: DeliveryStatus | None = None,
        limit: int = 100,
    ) -> tuple[DeliveryTask, ...]:
        clauses = ["1=1"]
        params: list[Any] = []
        if not include_direct_chats:
            clauses.append(
                "(dt.delivery_kind = 'approval_result' OR c.chat_kind = 'group')"
            )
        if chat_id is not None:
            clauses.append("dt.chat_id = ?")
            params.append(chat_id)
        if status is not None:
            clauses.append("dt.status = ?")
            params.append(status.value)
        params.append(limit)
        rows = self._conn.execute(
            "SELECT dt.* FROM delivery_task dt "
            "LEFT JOIN chat c ON c.chat_id = dt.chat_id "
            f"WHERE {' AND '.join(clauses)} "
            "ORDER BY dt.created_at_ms DESC LIMIT ?",
            params,
        ).fetchall()
        return tuple(self._row_to_model(r) for r in rows)

    def count_active_claimed_for_session(self, *, session_id: int, now_ms: int) -> int:
        row = self._conn.execute(
            f"""
            SELECT COUNT(*) AS cnt FROM delivery_task
            WHERE target_session_id = ?
              AND status = 'claimed'
              AND {self._OCCUPIES_SLOT}
              AND lease_expires_at_ms IS NOT NULL
              AND lease_expires_at_ms > ?
            """,
            (session_id, now_ms),
        ).fetchone()
        return int(row["cnt"])

    def has_blocking_task_for_participation(
        self,
        *,
        candidate: DeliveryTask,
        allow_mid_turn_append: bool,
    ) -> bool:
        if (
            candidate.delivery_kind is not DeliveryKind.CHAT_MESSAGES
            or candidate.chat_id is None
            or candidate.target_member_id is None
            or candidate.joined_after_sequence is None
            or candidate.from_sequence is None
            or candidate.through_sequence is None
        ):
            return False

        cand_origin = (
            candidate.batch_origin_sequence
            if candidate.batch_origin_sequence is not None
            else candidate.from_sequence
        )
        cand_from = candidate.from_sequence
        cand_through = candidate.through_sequence

        earlier_sql = """
            (
                COALESCE(batch_origin_sequence, from_sequence) < ?
             OR (
                    COALESCE(batch_origin_sequence, from_sequence) = ?
                AND (
                        from_sequence < ?
                     OR (from_sequence = ? AND through_sequence < ?)
                )
             )
            )
        """
        base_params: list[Any] = [
            candidate.chat_id,
            candidate.target_member_id,
            candidate.joined_after_sequence,
            candidate.delivery_id,
        ]
        earlier_params: list[Any] = [
            cand_origin,
            cand_origin,
            cand_from,
            cand_from,
            cand_through,
        ]

        row = self._conn.execute(
            f"""
            SELECT 1 FROM delivery_task
            WHERE chat_id = ?
              AND delivery_kind = 'chat_messages'
              AND target_member_id = ?
              AND joined_after_sequence = ?
              AND delivery_id <> ?
              AND status IN ('pending', 'retry_wait')
              AND {earlier_sql}
            LIMIT 1
            """,
            [*base_params, *earlier_params],
        ).fetchone()
        if row is not None:
            return True

        if not allow_mid_turn_append:
            row = self._conn.execute(
                f"""
                SELECT 1 FROM delivery_task
                WHERE chat_id = ?
                  AND delivery_kind = 'chat_messages'
                  AND target_member_id = ?
                  AND joined_after_sequence = ?
                  AND delivery_id <> ?
                  AND status = 'claimed'
                  AND {self._OCCUPIES_SLOT}
                LIMIT 1
                """,
                base_params,
            ).fetchone()
            return row is not None

        row = self._conn.execute(
            f"""
            SELECT 1 FROM delivery_task
            WHERE chat_id = ?
              AND delivery_kind = 'chat_messages'
              AND target_member_id = ?
              AND joined_after_sequence = ?
              AND delivery_id <> ?
              AND status = 'claimed'
              AND {self._OCCUPIES_SLOT}
              AND (
                    dispatch_phase = 'not_started'
                 OR frozen_has_more_pages = 1
                 OR NOT ({earlier_sql})
              )
            LIMIT 1
            """,
            [*base_params, *earlier_params],
        ).fetchone()
        return row is not None

    def has_ready_later_task_for_session(
        self,
        *,
        session_id: int,
        exclude_delivery_id: str,
        now_ms: int,
        before_or_at_created_ms: int | None = None,
    ) -> bool:
        """Fairness Drain Gate covering `later` messages, invitations, and approval_result notifications."""
        clauses = [
            "dt.target_session_id = ?",
            "dt.delivery_id <> ?",
            "dt.status = 'pending'",
            "dt.delivery_timing = 'later'",
            "(dt.available_at_ms IS NULL OR dt.available_at_ms <= ?)",
            """
            (
                dt.delivery_kind IN ('group_invitation', 'approval_result')
             OR NOT EXISTS (
                    SELECT 1 FROM delivery_task p
                    WHERE p.chat_id = dt.chat_id
                      AND p.delivery_kind = 'chat_messages'
                      AND p.target_member_id = dt.target_member_id
                      AND p.joined_after_sequence = dt.joined_after_sequence
                      AND p.delivery_id <> dt.delivery_id
                      AND p.status IN ('pending', 'retry_wait')
                      AND (
                            COALESCE(p.batch_origin_sequence, p.from_sequence) < COALESCE(dt.batch_origin_sequence, dt.from_sequence)
                         OR (
                                COALESCE(p.batch_origin_sequence, p.from_sequence) = COALESCE(dt.batch_origin_sequence, dt.from_sequence)
                            AND (
                                    p.from_sequence < dt.from_sequence
                                 OR (p.from_sequence = dt.from_sequence AND p.through_sequence < dt.through_sequence)
                            )
                         )
                      )
                )
            )
            """,
        ]
        params: list[Any] = [session_id, exclude_delivery_id, now_ms]
        if before_or_at_created_ms is not None:
            clauses.append("dt.created_at_ms <= ?")
            params.append(before_or_at_created_ms)
        row = self._conn.execute(
            f"SELECT 1 FROM delivery_task dt WHERE {' AND '.join(clauses)} LIMIT 1",
            params,
        ).fetchone()
        return row is not None

    def has_pending_dispatch(self, worker_id: str) -> bool:
        return (
            self._conn.execute(
                f"""SELECT 1 FROM delivery_task
            WHERE status='claimed' AND claimed_by_worker_id=? AND dispatch_phase='dispatching'
              AND {self._OCCUPIES_SLOT} LIMIT 1""",
                (worker_id,),
            ).fetchone()
            is not None
        )

    def check_frozen_recipients(self) -> None:
        # An already frozen request may have been transmitted. Changing its
        # payload under the same delivery ID would destroy idempotency.
        invalid = self._conn.execute("""
            SELECT t.delivery_id FROM delivery_task t
            WHERE t.delivery_kind='chat_messages'
              AND t.status IN ('pending','claimed','retry_wait')
              AND t.frozen_message_ids_json IS NOT NULL AND EXISTS (
                SELECT 1 FROM json_each(t.frozen_message_ids_json) j
                JOIN chat_message m ON m.message_id=j.value
                WHERE m.chat_id=t.chat_id AND m.sender_member_id=t.target_member_id
              ) LIMIT 1
        """).fetchone()
        if invalid:
            raise PersistenceError(
                f"Unsettled delivery {invalid[0]} contains a message from its recipient. "
                "Resolve the original delivery before switching versions."
            )

    def unstarted_for_worker(self, worker_id: str) -> tuple[DeliveryTask, ...]:
        rows = self._conn.execute(
            """
            SELECT * FROM delivery_task WHERE status='claimed' AND dispatch_phase='not_started'
            AND claimed_by_worker_id=? AND input_uuid IS NOT NULL
            ORDER BY created_at_ms,delivery_id""",
            (worker_id,),
        )
        return tuple(self._row_to_model(r) for r in rows)

    def has_expired_claims(self, now_ms: int) -> bool:
        return (
            self._conn.execute(
                "SELECT 1 FROM delivery_task WHERE status='claimed' AND lease_expires_at_ms <= ? LIMIT 1",
                (now_ms,),
            ).fetchone()
            is not None
        )

    def ready_heads(
        self,
        *,
        now_ms: int,
        after: tuple[int, int],
        limit: int,
        worker_id: str,
        unavailable: tuple[int, ...],
    ) -> tuple[tuple[int, DeliveryTask], ...]:
        """Rank inside each queue before due-time filtering; rotate across recipients."""
        if (
            self._conn.execute(
                """
            SELECT 1 FROM delivery_task WHERE status IN ('pending','retry_wait')
            AND (available_at_ms IS NULL OR available_at_ms<=?) LIMIT 1""",
                (now_ms,),
            ).fetchone()
            is None
        ):
            return ()
        rows = self._conn.execute(
            """
            WITH occupied(session_id) AS (
                SELECT value FROM json_each(?)
                UNION ALL
                SELECT session_id FROM session_runtime_lease
                WHERE lease_expires_at_ms>? AND (owner_worker_id<>? OR state='closing')
                UNION ALL
                SELECT work.target_session_id
                FROM delivery_task work JOIN agent_session s ON work.target_session_id=s.session_id
                JOIN registered_agent a ON s.agent_id=a.agent_id
                WHERE work.status='claimed' AND work.lease_expires_at_ms>?
                  AND a.wakeup_mode='http_push'
            ), ranked AS (
                SELECT
                    dt.*,
                    ROW_NUMBER() OVER (
                        PARTITION BY
                            dt.target_session_id,
                            dt.delivery_kind,
                            CASE
                                WHEN dt.delivery_kind = 'approval_result' THEN COALESCE(dt.approval_request_id, '')
                                ELSE CAST(COALESCE(dt.chat_id, 0) AS TEXT)
                            END
                        ORDER BY
                            CASE WHEN dt.batch_end_sequence IS NOT NULL THEN 0 ELSE 1 END ASC,
                            COALESCE(dt.batch_origin_sequence, dt.from_sequence, 0) ASC,
                            COALESCE(dt.from_sequence, 0) ASC,
                            COALESCE(dt.through_sequence, 0) ASC,
                            dt.created_at_ms ASC,
                            dt.delivery_id ASC
                    ) AS rn
                FROM delivery_task dt
                WHERE dt.status IN ('pending', 'retry_wait')
                  AND dt.target_session_id NOT IN (SELECT session_id FROM occupied)
            ), ready AS (
                SELECT ranked.*,row_number() OVER (
                    PARTITION BY target_session_id
                    ORDER BY CASE WHEN batch_end_sequence IS NOT NULL THEN 0 ELSE 1 END,
                    created_at_ms,coalesce(from_sequence,0),delivery_id
                ) AS priority_round
                FROM ranked WHERE rn=1 AND (available_at_ms IS NULL OR available_at_ms <= ?)
            )
            SELECT * FROM ready
            ORDER BY CASE WHEN (priority_round,target_session_id) > (?,?) THEN 0 ELSE 1 END,
                     priority_round,target_session_id
            LIMIT ?
            """,
            (json.dumps(unavailable), now_ms, worker_id, now_ms, now_ms, *after, limit),
        ).fetchall()
        return tuple((r["priority_round"], self._row_to_model(r)) for r in rows)

    def list_expired_claimed_tasks(
        self, *, now_ms: int, limit: int = 50
    ) -> tuple[DeliveryTask, ...]:
        rows = self._conn.execute(
            """
            SELECT * FROM delivery_task
            WHERE status = 'claimed'
              AND lease_expires_at_ms IS NOT NULL
              AND lease_expires_at_ms <= ?
            ORDER BY lease_expires_at_ms ASC, created_at_ms ASC
            LIMIT ?
            """,
            (now_ms, limit),
        ).fetchall()
        return tuple(self._row_to_model(r) for r in rows)

    def latest_confirmed(self, chat_id: int) -> dict[tuple[int, int], int]:
        rows = self._conn.execute(
            """SELECT target_member_id, joined_after_sequence, max(frozen_end_sequence)
            FROM delivery_task WHERE chat_id=? AND status='delivered' AND delivery_kind='chat_messages'
            AND frozen_end_sequence IS NOT NULL GROUP BY target_member_id,joined_after_sequence""",
            (chat_id,),
        )
        return {(r[0], r[1]): r[2] for r in rows}

    def max_frozen_end_sequence(
        self,
        *,
        chat_id: int,
        member_id: int,
        joined_after_sequence: int,
    ) -> int:
        row = self._conn.execute(
            """
            SELECT MAX(frozen_end_sequence) AS max_seq
            FROM delivery_task
            WHERE chat_id = ?
              AND delivery_kind = 'chat_messages'
              AND target_member_id = ?
              AND joined_after_sequence = ?
              AND frozen_end_sequence IS NOT NULL
              AND status <> 'cancelled'
            """,
            (chat_id, member_id, joined_after_sequence),
        ).fetchone()
        if row is None or row["max_seq"] is None:
            return 0
        return int(row["max_seq"])

    def confirmed_pages_after(
        self,
        *,
        chat_id: int,
        member_id: int,
        joined_after_sequence: int,
        after_sequence: int,
    ) -> tuple[tuple[int, int], ...]:
        # Never materialize a long tail of full task, prompt or receipt objects behind a hole.
        key = (chat_id, member_id, joined_after_sequence, after_sequence)
        blocked = self._conn.execute(
            """
            SELECT min(frozen_end_sequence) FROM delivery_task
            WHERE chat_id=? AND target_member_id=? AND joined_after_sequence=?
              AND frozen_end_sequence>? AND delivery_kind='chat_messages'
              AND status IN ('claimed','pending','retry_wait','dead_letter')""",
            key,
        ).fetchone()[0]
        rows = self._conn.execute(
            """SELECT
            CASE WHEN coalesce(frozen_page_index,1)=1 THEN max(from_sequence,coalesce(batch_origin_sequence,from_sequence))
              ELSE from_sequence END AS start_seq, frozen_end_sequence
            FROM delivery_task WHERE chat_id=? AND target_member_id=? AND joined_after_sequence=?
            AND frozen_end_sequence>? AND delivery_kind='chat_messages'
            AND status='delivered' AND frozen_end_sequence<? ORDER BY frozen_end_sequence""",
            (*key, blocked or 9223372036854775807),
        )
        return tuple((r[0], r[1]) for r in rows)

    def update_pending_timing(
        self,
        *,
        delivery_id: str,
        delivery_timing: DeliveryTiming,
        expected_version: int,
        now_ms: int,
    ) -> bool:
        cur = self._conn.execute(
            """
            UPDATE delivery_task
            SET delivery_timing = ?,
                version = version + 1,
                updated_at_ms = ?
            WHERE delivery_id = ?
              AND version = ?
              AND status = 'pending'
            """,
            (delivery_timing.value, now_ms, delivery_id, expected_version),
        )
        return cur.rowcount == 1

    def claim_task(
        self,
        *,
        delivery_id: str,
        worker_id: str,
        claimed_by_runtime_id: str | None,
        input_uuid: str,
        lease_expires_at_ms: int,
        expected_version: int,
        now_ms: int,
        delivery_timing: DeliveryTiming | None = None,
        batch_origin_sequence: int | None = None,
        batch_end_sequence: int | None = None,
        frozen_end_sequence: int | None = None,
        frozen_page_index: int | None = None,
        frozen_total_pages: int | None = None,
        frozen_has_more_pages: bool = False,
        frozen_message_ids: tuple[int, ...] | None = None,
        continuation_task: DeliveryTask | None = None,
    ) -> DeliveryTask | None:
        frozen_ids_json = (
            canonical_json_str(list(frozen_message_ids))
            if frozen_message_ids is not None
            else None
        )
        cur = self._conn.execute(
            """
            UPDATE delivery_task
            SET status = 'claimed',
                claimed_by_worker_id = ?,
                claimed_by_runtime_id = ?,
                input_uuid = ?,
                lease_expires_at_ms = ?,
                dispatch_phase = 'not_started',
                dispatch_started_at_ms = NULL,
                attempts = attempts + 1,
                available_at_ms = NULL,
                delivery_timing = COALESCE(?, delivery_timing),
                batch_origin_sequence = COALESCE(batch_origin_sequence, ?),
                batch_end_sequence = COALESCE(batch_end_sequence, ?),
                frozen_end_sequence = COALESCE(frozen_end_sequence, ?),
                frozen_page_index = COALESCE(frozen_page_index, ?),
                frozen_total_pages = COALESCE(frozen_total_pages, ?),
                frozen_has_more_pages = CASE
                    WHEN frozen_message_ids_json IS NULL THEN ?
                    ELSE frozen_has_more_pages
                END,
                frozen_message_ids_json = COALESCE(frozen_message_ids_json, ?),
                version = version + 1,
                updated_at_ms = ?
            WHERE delivery_id = ?
              AND version = ?
              AND status IN ('pending', 'retry_wait')
              AND (available_at_ms IS NULL OR available_at_ms <= ?)
            """,
            (
                worker_id,
                claimed_by_runtime_id,
                input_uuid,
                lease_expires_at_ms,
                delivery_timing.value if delivery_timing is not None else None,
                batch_origin_sequence,
                batch_end_sequence,
                frozen_end_sequence,
                frozen_page_index,
                frozen_total_pages,
                1 if frozen_has_more_pages else 0,
                frozen_ids_json,
                now_ms,
                delivery_id,
                expected_version,
                now_ms,
            ),
        )
        if cur.rowcount != 1:
            return None
        if continuation_task is not None:
            self.insert(continuation_task)
        return self.get_by_id(delivery_id)

    def mark_dispatching(
        self,
        *,
        delivery_id: str,
        introduction_json: str | None,
        worker_id: str,
        claimed_by_runtime_id: str | None,
        expected_version: int,
        now_ms: int,
    ) -> DeliveryTask | None:
        cur = self._conn.execute(
            """
            UPDATE delivery_task
            SET dispatch_phase = 'dispatching', dispatch_history = 'intent_recorded', introduction_json=COALESCE(introduction_json,?),
                dispatch_started_at_ms = ?,
                claimed_by_runtime_id = COALESCE(?, claimed_by_runtime_id),
                version = version + 1,
                updated_at_ms = ?
            WHERE delivery_id = ?
              AND version = ?
              AND status = 'claimed'
              AND claimed_by_worker_id = ?
              AND dispatch_phase = 'not_started'
            """,
            (
                introduction_json,
                now_ms,
                claimed_by_runtime_id,
                now_ms,
                delivery_id,
                expected_version,
                worker_id,
            ),
        )
        if cur.rowcount != 1:
            return None
        return self.get_by_id(delivery_id)

    def yield_unstarted_claim(
        self,
        *,
        delivery_id: str,
        worker_id: str,
        claimed_by_runtime_id: str | None,
        input_uuid: str,
        expected_version: int,
        now_ms: int,
        available_at_ms: int | None = None,
    ) -> bool:
        """Atomically release a `claimed + not_started` task when mid-turn appendability closes before dispatch.

        Reverses ONLY this claim's `attempts + 1` increment while strictly preserving frozen pages,
        sequence boundaries, continuation pages, and any prior real failures.
        """
        cur = self._conn.execute(
            """
            UPDATE delivery_task
            SET status = CASE WHEN attempts > 1 THEN 'retry_wait' ELSE 'pending' END,
                attempts = CASE WHEN attempts > 0 THEN attempts - 1 ELSE 0 END,
                available_at_ms = ?,
                claimed_by_worker_id = NULL,
                claimed_by_runtime_id = NULL,
                input_uuid = NULL,
                lease_expires_at_ms = NULL,
                version = version + 1,
                updated_at_ms = ?
            WHERE delivery_id = ?
              AND version = ?
              AND status = 'claimed'
              AND dispatch_phase = 'not_started'
              AND claimed_by_worker_id = ?
              AND input_uuid = ?
              AND (? IS NULL OR claimed_by_runtime_id = ?)
            """,
            (
                available_at_ms,
                now_ms,
                delivery_id,
                expected_version,
                worker_id,
                input_uuid,
                claimed_by_runtime_id,
                claimed_by_runtime_id,
            ),
        )
        return cur.rowcount == 1

    def renew_lease(
        self,
        *,
        delivery_id: str,
        worker_id: str,
        expected_version: int,
        new_lease_expires_at_ms: int,
        now_ms: int,
    ) -> bool:
        cur = self._conn.execute(
            """
            UPDATE delivery_task
            SET lease_expires_at_ms = ?,
                updated_at_ms = ?
            WHERE delivery_id = ?
              AND status = 'claimed'
              AND claimed_by_worker_id = ?
              AND version = ?
              AND (lease_expires_at_ms IS NULL OR lease_expires_at_ms > ?)
            """,
            (
                new_lease_expires_at_ms,
                now_ms,
                delivery_id,
                worker_id,
                expected_version,
                now_ms,
            ),
        )
        return cur.rowcount == 1

    def record_input_receipt(
        self, *, task: DeliveryTask, ack_payload: dict[str, object], now_ms: int
    ) -> None:
        """Append receipt facts without changing ownership, delivery status or watermarks."""
        cur = self._conn.execute(
            """
            UPDATE delivery_task SET ack_json=?, version=version+1, updated_at_ms=?
            WHERE delivery_id=? AND input_uuid=? AND target_session_id=?
              AND claimed_by_runtime_id=? AND version=? AND status=?
              AND ((status='claimed' AND dispatch_phase='dispatching')
                OR (status='delivered' AND dispatch_phase='confirmed'))
            """,
            (
                canonical_json_str(ack_payload),
                now_ms,
                task.delivery_id,
                task.input_uuid,
                task.target_session_id,
                task.claimed_by_runtime_id,
                task.version,
                task.status.value,
            ),
        )
        _require_updated(cur, entity="delivery_task")

    def mark_delivered(
        self,
        *,
        delivery_id: str,
        delivery_guarantee: DeliveryGuarantee,
        ack_payload: dict[str, object],
        expected_version: int,
        now_ms: int,
    ) -> None:
        cur = self._conn.execute(
            """
            UPDATE delivery_task
            SET status = 'delivered',
                claimed_by_worker_id = NULL,
                lease_expires_at_ms = NULL,
                dispatch_phase = 'confirmed', dispatch_history = 'intent_recorded',
                dispatch_started_at_ms = COALESCE(dispatch_started_at_ms, ?),
                delivery_guarantee = ?,
                ack_json = ?,
                last_error = NULL,
                version = version + 1,
                updated_at_ms = ?
            WHERE delivery_id = ? AND version = ?
            """,
            (
                now_ms,
                delivery_guarantee.value,
                canonical_json_str(ack_payload),
                now_ms,
                delivery_id,
                expected_version,
            ),
        )
        _require_updated(cur, entity="delivery_task")

    def mark_retry_or_dead_letter(
        self,
        *,
        delivery_id: str,
        next_status: DeliveryStatus,
        available_at_ms: int | None,
        last_error: str,
        expected_version: int,
        now_ms: int,
        delivery_guarantee: DeliveryGuarantee | None = None,
        ack_payload: dict[str, object] | None = None,
    ) -> None:
        if next_status is DeliveryStatus.RETRY_WAIT:
            cur = self._conn.execute(
                """
                UPDATE delivery_task
                SET status = 'retry_wait',
                    claimed_by_worker_id = NULL,
                    claimed_by_runtime_id = NULL,
                    lease_expires_at_ms = NULL,
                    dispatch_phase = 'not_started',
                    dispatch_started_at_ms = NULL,
                    available_at_ms = ?,
                    delivery_guarantee = COALESCE(?, delivery_guarantee),
                    ack_json = COALESCE(?, ack_json),
                    last_error = ?,
                    version = version + 1,
                    updated_at_ms = ?
                WHERE delivery_id = ? AND version = ?
                """,
                (
                    available_at_ms,
                    delivery_guarantee.value
                    if delivery_guarantee is not None
                    else None,
                    canonical_json_str(ack_payload)
                    if ack_payload is not None
                    else None,
                    last_error,
                    now_ms,
                    delivery_id,
                    expected_version,
                ),
            )
        else:
            cur = self._conn.execute(
                """
                UPDATE delivery_task
                SET status = ?,
                    claimed_by_worker_id = NULL,
                    lease_expires_at_ms = NULL,
                    available_at_ms = ?,
                    delivery_guarantee = COALESCE(?, delivery_guarantee),
                    ack_json = COALESCE(?, ack_json),
                    last_error = ?,
                    version = version + 1,
                    updated_at_ms = ?
                WHERE delivery_id = ? AND version = ?
                """,
                (
                    next_status.value,
                    available_at_ms,
                    delivery_guarantee.value
                    if delivery_guarantee is not None
                    else None,
                    canonical_json_str(ack_payload)
                    if ack_payload is not None
                    else None,
                    last_error,
                    now_ms,
                    delivery_id,
                    expected_version,
                ),
            )
        _require_updated(cur, entity="delivery_task")

    def mark_runtime_dispatching_dead_letter(
        self,
        *,
        runtime_instance_id: str,
        last_error: str,
        now_ms: int,
    ) -> int:
        cur = self._conn.execute(
            """
            UPDATE delivery_task
            SET status = 'dead_letter',
                claimed_by_worker_id = NULL,
                lease_expires_at_ms = NULL,
                available_at_ms = NULL,
                last_error = ?,
                version = version + 1,
                updated_at_ms = ?
            WHERE claimed_by_runtime_id = ?
              AND status = 'claimed'
              AND dispatch_phase = 'dispatching'
            """,
            (last_error, now_ms, runtime_instance_id),
        )
        return cur.rowcount

    def mark_cancelled(
        self,
        *,
        delivery_id: str,
        reason: str,
        expected_version: int,
        now_ms: int,
    ) -> None:
        cur = self._conn.execute(
            """
            UPDATE delivery_task
            SET status = 'cancelled',
                claimed_by_worker_id = NULL,
                lease_expires_at_ms = NULL,
                available_at_ms = NULL,
                last_error = ?,
                version = version + 1,
                updated_at_ms = ?
            WHERE delivery_id = ? AND version = ?
            """,
            (reason, now_ms, delivery_id, expected_version),
        )
        _require_updated(cur, entity="delivery_task")

    def cancel_pending_for_member_epoch(
        self,
        *,
        chat_id: int,
        member_id: int,
        joined_after_sequence: int,
        reason: str,
        now_ms: int,
    ) -> int:
        cur = self._conn.execute(
            """
            UPDATE delivery_task
            SET status = 'cancelled',
                claimed_by_worker_id = NULL,
                lease_expires_at_ms = NULL,
                available_at_ms = NULL,
                last_error = ?,
                version = version + 1,
                updated_at_ms = ?
            WHERE chat_id = ? AND target_member_id = ? AND joined_after_sequence = ?
              AND status IN ('pending', 'retry_wait')
            """,
            (reason, now_ms, chat_id, member_id, joined_after_sequence),
        )
        return cur.rowcount

    def cancel_pending_for_chat(self, *, chat_id: int, reason: str, now_ms: int) -> int:
        cur = self._conn.execute(
            """
            UPDATE delivery_task
            SET status = 'cancelled',
                claimed_by_worker_id = NULL,
                lease_expires_at_ms = NULL,
                available_at_ms = NULL,
                last_error = ?,
                version = version + 1,
                updated_at_ms = ?
            WHERE chat_id = ? AND status IN ('pending', 'retry_wait')
            """,
            (reason, now_ms, chat_id),
        )
        return cur.rowcount

    def cancel_pending_for_session(
        self, *, session_id: int, reason: str, now_ms: int
    ) -> int:
        cur = self._conn.execute(
            """
            UPDATE delivery_task
            SET status = 'cancelled',
                claimed_by_worker_id = NULL,
                lease_expires_at_ms = NULL,
                available_at_ms = NULL,
                last_error = ?,
                version = version + 1,
                updated_at_ms = ?
            WHERE target_session_id = ? AND status IN ('pending', 'retry_wait')
            """,
            (reason, now_ms, session_id),
        )
        return cur.rowcount

    def cancel_pending_for_agent(
        self, *, agent_id: int, reason: str, now_ms: int
    ) -> int:
        cur = self._conn.execute(
            """
            UPDATE delivery_task
            SET status = 'cancelled',
                claimed_by_worker_id = NULL,
                lease_expires_at_ms = NULL,
                available_at_ms = NULL,
                last_error = ?,
                version = version + 1,
                updated_at_ms = ?
            WHERE target_session_id IN (
                SELECT session_id FROM agent_session WHERE agent_id = ?
            ) AND status IN ('pending', 'retry_wait')
            """,
            (reason, now_ms, agent_id),
        )
        return cur.rowcount

    def release_deferred_for_chat(self, *, chat_id: int, now_ms: int) -> int:
        cur = self._conn.execute(
            """
            UPDATE delivery_task
            SET available_at_ms = NULL,
                version = version + 1,
                updated_at_ms = ?
            WHERE chat_id = ?
              AND status = 'pending'
              AND available_at_ms IS NOT NULL
            """,
            (now_ms, chat_id),
        )
        return cur.rowcount

    def delete_for_session(self, session_id: int) -> int:
        cur = self._conn.execute(
            "DELETE FROM delivery_task WHERE target_session_id = ?",
            (session_id,),
        )
        return cur.rowcount


class SqliteWakeupStateRepository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def get(self, chat_id: int) -> ChatWakeupState | None:
        row = self._conn.execute(
            "SELECT * FROM chat_wakeup_state WHERE chat_id = ?",
            (chat_id,),
        ).fetchone()
        if row is None:
            return None
        return ChatWakeupState(
            chat_id=int(row["chat_id"]),
            window_started_at_ms=int(row["window_started_at_ms"]),
            window_agent_messages=int(row["window_agent_messages"]),
            cooldown_until_ms=(
                int(row["cooldown_until_ms"])
                if row["cooldown_until_ms"] is not None
                else None
            ),
            circuit_breaker_tripped=bool(int(row["circuit_breaker_tripped"])),
            updated_at_ms=int(row["updated_at_ms"]),
        )

    def upsert(self, state: ChatWakeupState) -> None:
        self._conn.execute(
            """
            INSERT INTO chat_wakeup_state (
                chat_id, window_started_at_ms, window_agent_messages,
                cooldown_until_ms, circuit_breaker_tripped, updated_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                window_started_at_ms = excluded.window_started_at_ms,
                window_agent_messages = excluded.window_agent_messages,
                cooldown_until_ms = excluded.cooldown_until_ms,
                circuit_breaker_tripped = excluded.circuit_breaker_tripped,
                updated_at_ms = excluded.updated_at_ms
            """,
            (
                state.chat_id,
                state.window_started_at_ms,
                state.window_agent_messages,
                state.cooldown_until_ms,
                1 if state.circuit_breaker_tripped else 0,
                state.updated_at_ms,
            ),
        )
