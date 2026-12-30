"""Offline v11–v17 -> v18 export. Explicit source and fresh candidate; never switches a live service."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from multi_agent_mcp.domain.canonical import (
    canonical_json_str,
    canonical_sha256,
    format_entity_id,
    parse_entity_id,
)
from multi_agent_mcp.infrastructure.persistence.sqlite.connection import (
    EXPECTED_TABLES,
    SCHEMA_USER_VERSION,
    verify_schema_integrity,
)

_V17_SCHEMA_SHA256 = "6cdcd942a9f105cde0c68ccff4312483837062d7e19470144811c27b37276550"
_V16_SCHEMA_SHA256 = "7c1b2fdc8219291a95c2d0f0591610e4278887af546ed9525e7ffd4cbe9ae1f9"
_V15_SCHEMA_SHA256 = "fc1c575683bfa41730d23370ab96ad709aac733f37a3a4c0e59ccd1e31875c73"
_V14_SCHEMA_SHA256 = "cb4e3c355f2231f3555ca9f8da8946d415ab51ec1f5e0b338f87c62861f74659"
_V13_SCHEMA_SHA256 = "73725547ab9074eeca26fb088ba3aabb0c3e39f8efb67d6b2486d669f831e1a1"
_V12_SCHEMA_SHA256 = "aeee9e1b42d517b48ae0df4ab147882f256bbcd25eb1685d1d5eb927067370db"
_V11_SCHEMA_SHA256 = "9697aa0fde2ab37e240467b764a4f4655031c8b6083a7c8891b637badae504c5"


def _source_version(source: sqlite3.Connection) -> int:
    version = source.execute("PRAGMA user_version").fetchone()[0]
    expected = {
        11: _V11_SCHEMA_SHA256,
        12: _V12_SCHEMA_SHA256,
        13: _V13_SCHEMA_SHA256,
        14: _V14_SCHEMA_SHA256,
        15: _V15_SCHEMA_SHA256,
        16: _V16_SCHEMA_SHA256,
        17: _V17_SCHEMA_SHA256,
    }.get(version)
    if expected is None:
        raise ValueError("Expected a v11–v17 backup")
    ddl = list(
        source.execute(
            "SELECT type,name,sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY name"
        )
    )
    if hashlib.sha256(json.dumps(ddl).encode()).hexdigest() != expected:
        raise ValueError(f"Unknown v{version} schema")
    if (
        version >= 15
        and source.execute(
            "SELECT 1 FROM session_runtime_lease UNION ALL SELECT 1 FROM delivery_task WHERE status='claimed' LIMIT 1"
        ).fetchone()
    ):
        raise ValueError("Drain runtime leases and claimed deliveries before export")
    if version >= 12:
        return version
    if source.execute(
        "SELECT 1 FROM session_runtime_lease UNION ALL SELECT 1 FROM delivery_task WHERE status IN ('claimed','retry_wait') LIMIT 1"
    ).fetchone():
        raise ValueError(
            "Drain runtimes, claims and in-progress retries before exporting"
        )
    if source.execute(
        "SELECT 1 FROM approval_request WHERE status='pending' AND json_type(original_payload_json,'$.session_creation') IS NOT NULL"
    ).fetchone():
        raise ValueError("Resolve outstanding creation approvals before exporting")
    if source.execute("""SELECT 1 FROM member_delivery_state s WHERE s.member_prompt <> '' AND NOT EXISTS
        (SELECT 1 FROM chat_invitation i WHERE i.chat_id=s.chat_id AND i.result_member_id=s.member_id
        AND i.result_joined_after_sequence=s.joined_after_sequence AND i.member_prompt=s.member_prompt) LIMIT 1""").fetchone():
        raise ValueError("Member instructions without corresponding invitation")
    return version


def _runtime_config(config: dict[str, Any]) -> None:
    if config.pop("append_system_prompt", None):
        raise ValueError(
            "Resolve nonempty Claude system instructions explicitly before exporting"
        )


def _convert_approval(obj: dict[str, Any]) -> None:
    for key in ("original_payload", "final_payload"):
        body = obj.get(key)
        if not body or "session_creation" not in body:
            continue
        if canonical_sha256(body) != obj[key + "_sha256"]:
            raise ValueError("Creation approval digest mismatch")
        intent = body["session_creation"]
        _runtime_config(intent["runtime_config"])
        intent["initial_prompt"] = ""
        obj[key + "_sha256"] = canonical_sha256(body)


def _agent_id(session_id: str) -> str:
    return format_entity_id(
        parse_entity_id(session_id, entity_kind="session"), entity_kind="agent"
    )


def _environment_id(agent_id: str) -> str:
    return format_entity_id(
        parse_entity_id(agent_id, entity_kind="agent"), entity_kind="environment"
    )


def _convert_receipt(command: str, receipt: dict[str, Any]) -> dict[str, Any]:
    # Only typed receipt fields are converted. Message bodies and arbitrary JSON remain opaque.
    if command == "agent_instantiate" and receipt.get("status") == "created":
        env = receipt.pop("agent")
        env["id"] = _environment_id(env["id"])
        receipt["environment"] = env
        subject = receipt.pop("session")
        subject["id"] = _agent_id(subject["id"])
        receipt["agent"] = subject
    elif command == "self_profile":
        subject = receipt["session"]
        receipt = {
            "id": _agent_id(subject["id"]),
            "name": subject["name"],
            "delivery_mode": "active_fetch"
            if receipt["wakeup_mode"] == "pull_only"
            else "auto_receive",
            "role_description": receipt["description"],
            "model": receipt["model"],
            "workspace_root": receipt["workspace_root"],
            "discoverable": receipt["discoverable"],
        }
    elif command == "chat_manage:create" or command.startswith("group_membership:"):
        for inv in receipt.get("invitations", []) + (
            [receipt["invitation"]] if "invitation" in receipt else []
        ):
            inv.pop("target_principal", None)
            if "target_session" in inv:
                ref = inv.pop("target_session")
                inv["target_agent"] = {"id": _agent_id(ref["id"]), "name": ref["name"]}
            if inv.get("status") != "pending":
                inv.pop("member_prompt", None)
    elif command.startswith("agent_request:"):
        req = receipt["request"]
        if "target_agent_id" in req:
            req["target_environment_id"] = _environment_id(req.pop("target_agent_id"))
        if "resulting_agent" in req:
            env = req.pop("resulting_agent")
            env["id"] = _environment_id(env["id"])
            req["resulting_environment"] = env
        if "resulting_session" in req:
            ref = req.pop("resulting_session")
            req["resulting_agent"] = {"id": _agent_id(ref["id"]), "name": ref["name"]}
    if "approval" in receipt:
        _convert_approval(receipt["approval"])
    if "session_detail" in receipt and "runtime_config" in receipt["session_detail"]:
        _runtime_config(receipt["session_detail"]["runtime_config"])
    return receipt


def _project(table: str, row: dict[str, Any]) -> dict[str, Any]:
    if table == "agent_session":
        row.update(initial_prompt="", presented_identity_sha256=None)
        cfg = json.loads(row["runtime_config_json"])
        _runtime_config(cfg)
        row["runtime_config_json"] = canonical_json_str(cfg)
    elif table == "delivery_task":
        row["introduction_json"] = None
    elif table == "member_delivery_state":
        del row["member_prompt"], row["last_delivered_prompt_sha256"]
    elif table == "command_ledger":
        row["receipt_json"] = canonical_json_str(
            _convert_receipt(row["command_name"], json.loads(row["receipt_json"]))
        )
    elif table == "approval_request":
        for key in ("original_payload", "final_payload"):
            if row[key + "_json"] is not None:
                row[key] = json.loads(row[key + "_json"])
        _convert_approval(row)
        for key in ("original_payload", "final_payload"):
            if key in row:
                row[key + "_json"] = canonical_json_str(row.pop(key))
    return row


def _dispatch_history(task: dict[str, Any]) -> str:
    # retry_wait in v15 discarded earlier dispatch_phase and dispatch_started_at_ms.
    if (
        task["dispatch_phase"] in ("dispatching", "confirmed")
        or task["status"] == "delivered"
    ):
        return "intent_recorded"
    if task["attempts"] > 0:
        return "unknown"
    if (
        task["status"] not in ("pending", "cancelled")
        or task["dispatch_started_at_ms"] is not None
        or task["delivery_guarantee"] is not None
        or task["ack_json"] is not None
    ):
        raise ValueError(f"Inconsistent dispatch evidence for {task['delivery_id']}")
    return "none"


def _audit_participation(db: sqlite3.Connection) -> None:
    # Rejoining changes the member's current epoch. A released historical epoch
    # remains authoritative even if deleting the session cleared its live link.
    missing = db.execute("""
        SELECT m.member_id FROM chat_member m
        LEFT JOIN member_delivery_state s
          ON s.member_id=m.member_id AND s.joined_after_sequence=m.joined_after_sequence
        WHERE s.member_id IS NULL LIMIT 1
        """).fetchone()
    if missing:
        raise ValueError(f"Missing member participation for {missing[0]}")
    invalid = db.execute("""
        SELECT m.member_id FROM chat_member m
        JOIN member_delivery_state s ON s.member_id=m.member_id
        JOIN chat c ON c.chat_id=m.chat_id
        WHERE m.chat_id<>s.chat_id OR m.read_through_sequence>c.event_sequence
           OR s.delivered_through_sequence>c.event_sequence
           OR s.joined_after_sequence>m.joined_after_sequence
           OR (s.session_id IS NOT NULL AND s.session_id<>m.session_id)
           OR (s.binding_status='active' AND s.joined_after_sequence<>m.joined_after_sequence)
        LIMIT 1
        """).fetchone()
    if invalid:
        raise ValueError(f"Invalid member participation or progress for {invalid[0]}")
    mismatch = db.execute("""
        SELECT d.delivery_id FROM delivery_task d
        WHERE (d.delivery_kind='chat_messages' AND NOT EXISTS (
            SELECT 1 FROM member_delivery_state s JOIN chat_member m ON m.member_id=s.member_id
            WHERE s.chat_id=d.chat_id AND s.member_id=d.target_member_id
              AND s.joined_after_sequence=d.joined_after_sequence
              AND m.session_id=d.target_session_id
        )) OR (d.delivery_kind='group_invitation' AND NOT EXISTS (
            SELECT 1 FROM chat_invitation i WHERE i.invitation_id=d.target_invitation_id
              AND i.chat_id=d.chat_id AND i.target_session_id=d.target_session_id
        )) OR (d.delivery_kind='approval_result' AND NOT EXISTS (
            SELECT 1 FROM approval_request r WHERE r.request_id=d.approval_request_id
              AND r.requester_session_id=d.target_session_id
        )) LIMIT 1
        """).fetchone()
    if mismatch:
        raise ValueError(f"Delivery recipient mismatch for {mismatch[0]}")


def _audit_candidate(db: sqlite3.Connection) -> None:
    _audit_participation(db)
    wrong_sender = db.execute("""
        SELECT msg.message_id FROM chat_message msg
        JOIN chat_member m ON m.member_id=msg.sender_member_id
        JOIN chat c ON c.chat_id=msg.chat_id
        WHERE m.chat_id<>msg.chat_id OR msg.event_sequence>c.event_sequence
           OR (msg.sender_session_id IS NOT NULL AND msg.sender_session_id<>m.session_id)
        LIMIT 1
        """).fetchone()
    if wrong_sender:
        raise ValueError(f"Message sender or position mismatch for {wrong_sender[0]}")
    wrong_attachment = db.execute("""
        SELECT a.attachment_id FROM chat_attachment a
        JOIN chat_message msg ON msg.message_id=a.message_id
        LEFT JOIN member_delivery_state s
          ON s.member_id=a.uploader_member_id AND s.joined_after_sequence=a.uploader_joined_after_sequence
        WHERE a.chat_id<>msg.chat_id OR a.uploader_member_id<>msg.sender_member_id
           OR s.member_id IS NULL OR s.joined_after_sequence>=msg.event_sequence
           OR (a.uploader_session_id IS NOT NULL AND msg.sender_session_id IS NOT NULL
               AND a.uploader_session_id<>msg.sender_session_id)
        LIMIT 1
        """).fetchone()
    if wrong_attachment:
        raise ValueError(f"Attachment origin mismatch for {wrong_attachment[0]}")
    for approval in db.execute("""
        SELECT request_id, original_payload_json, original_payload_sha256,
               final_payload_json, final_payload_sha256 FROM approval_request
        """):
        for stage in ("original", "final"):
            payload = approval[f"{stage}_payload_json"]
            digest = approval[f"{stage}_payload_sha256"]
            if payload is not None and canonical_sha256(json.loads(payload)) != digest:
                raise ValueError(
                    f"Approval {stage} digest mismatch for {approval['request_id']}"
                )
    pages = db.execute("""
        SELECT delivery_id, chat_id, joined_after_sequence, through_sequence,
               frozen_end_sequence, frozen_message_ids_json
        FROM delivery_task WHERE delivery_kind='chat_messages'
          AND (frozen_message_ids_json IS NOT NULL OR status='delivered')
        """)
    for t in pages:
        ids = json.loads(t["frozen_message_ids_json"] or "null")
        if (
            not isinstance(ids, list)
            or not ids
            or any(type(i) is not int or i <= 0 for i in ids)
        ):
            raise ValueError(f"Invalid frozen page {t['delivery_id']}")
        rows = db.execute(
            """SELECT message_id,event_sequence FROM chat_message
            WHERE chat_id=? AND message_id IN (SELECT value FROM json_each(?)) ORDER BY event_sequence""",
            (t["chat_id"], t["frozen_message_ids_json"]),
        ).fetchall()
        if (
            [r[0] for r in rows] != ids
            or rows[-1][1] != t["frozen_end_sequence"]
            or rows[0][1] <= t["joined_after_sequence"]
            or rows[-1][1] > t["through_sequence"]
        ):
            raise ValueError(f"Frozen page mismatch {t['delivery_id']}")


def _row_digest(row: dict[str, Any]) -> bytes:
    return hashlib.sha256(
        json.dumps(row, sort_keys=True, ensure_ascii=False).encode()
    ).digest()


def _restore_read_ahead(db: sqlite3.Connection) -> int:
    """Import only confirmed recipient IDs above the existing prefix in the current epoch."""
    # _audit_candidate already validated ownership, epoch and the exact ordered IDs.
    db.execute("""
        INSERT INTO chat_member_read_ahead(member_id,joined_after_sequence,message_id)
        SELECT DISTINCT m.member_id,m.joined_after_sequence,x.message_id
        FROM chat_member m JOIN chat c ON c.chat_id=m.chat_id AND c.status IN ('active','closed') JOIN delivery_task d
          ON m.member_id=d.target_member_id AND d.chat_id=m.chat_id
          AND d.joined_after_sequence=m.joined_after_sequence
        JOIN json_each(d.frozen_message_ids_json) j
        JOIN chat_message x ON x.message_id=j.value AND x.chat_id=m.chat_id
        WHERE m.status='active' AND d.delivery_kind='chat_messages' AND d.status='delivered'
          AND x.event_sequence>m.read_through_sequence AND x.sender_member_id<>m.member_id
    """)
    # Verify the old and new unread sets in both directions, independently of page boundaries.
    mismatch = db.execute("""
        WITH candidates AS (
          SELECT m.member_id mid,m.joined_after_sequence epoch,x.message_id msg
          FROM chat_member m JOIN chat c ON c.chat_id=m.chat_id AND c.status IN ('active','closed') JOIN chat_message x ON x.chat_id=m.chat_id
          WHERE m.status='active' AND x.sender_member_id<>m.member_id AND x.event_sequence>m.read_through_sequence
        ), confirmed AS (
          SELECT d.target_member_id,d.joined_after_sequence,j.value
          FROM delivery_task d JOIN json_each(d.frozen_message_ids_json) j
          WHERE d.delivery_kind='chat_messages' AND d.status='delivered'
        ), previous AS (
          SELECT * FROM candidates EXCEPT SELECT * FROM confirmed
        ), current AS (
          SELECT * FROM candidates EXCEPT SELECT member_id,joined_after_sequence,message_id FROM chat_member_read_ahead
        )
        SELECT * FROM (SELECT * FROM previous EXCEPT SELECT * FROM current)
        UNION ALL
        SELECT * FROM (SELECT * FROM current EXCEPT SELECT * FROM previous)
        LIMIT 1
    """).fetchone()
    if mismatch:
        raise ValueError(f"Unread selection changed for member {mismatch[0]}")
    return db.execute("SELECT count(*) FROM chat_member_read_ahead").fetchone()[0]


def export_workspace(source_path: Path, destination: Path) -> dict[str, int]:
    """Read a stopped backup under one snapshot and create a verified, independent database."""
    if destination.exists() or not source_path.is_file():
        raise ValueError("Supply an existing backup and an unused output path")
    counts: dict[str, int] = {}
    with closing(
        sqlite3.connect(source_path.resolve().as_uri() + "?mode=ro", uri=True)
    ) as src:
        src.execute("BEGIN")
        source_version = _source_version(src)
        src.row_factory = sqlite3.Row
        destination.touch(exist_ok=False, mode=0o600)
        try:
            with closing(sqlite3.connect(destination)) as dst:
                dst.row_factory = sqlite3.Row
                dst.executescript(
                    Path(__file__)
                    .with_name("infrastructure")
                    .joinpath("persistence/sqlite/schema.sql")
                    .read_text(encoding="utf-8")
                )
                with dst:
                    dst.execute("BEGIN IMMEDIATE")
                    dst.execute("PRAGMA defer_foreign_keys=ON")
                    for table in sorted(EXPECTED_TABLES - {"chat_member_read_ahead"}):
                        if source_version < 15 and table in {
                            "control_project",
                            "control_project_item",
                        }:
                            counts[table] = 0
                            continue
                        count = 0
                        expected = hashlib.sha256()
                        for original in src.execute(
                            f'SELECT * FROM "{table}" ORDER BY rowid'
                        ):
                            row = dict(original)
                            if source_version == 11:
                                row = _project(table, row)
                            if source_version < 14 and table == "chat_member":
                                del row["display_name"], row["active_display_name"]
                            elif source_version < 14 and table == "chat_invitation":
                                del row["proposed_display_name"]
                            elif (
                                source_version < 14
                                and table == "command_ledger"
                                and (
                                    row["command_name"] == "chat_manage:create"
                                    or row["command_name"].startswith(
                                        "group_membership:"
                                    )
                                )
                            ):
                                result = json.loads(row["receipt_json"])
                                for invite in result.get("invitations", []) + (
                                    [result["invitation"]]
                                    if result.get("invitation")
                                    else []
                                ):
                                    invite.pop("proposed_display_name", None)
                                row["receipt_json"] = canonical_json_str(result)
                            if source_version < 13 and table == "approval_request":
                                row.update(
                                    resulting_session_id=None,
                                    resulting_session_name_snapshot=None,
                                )
                            if (
                                source_version < 13
                                and table == "approval_request"
                                and row["kind"] == "add_workspace"
                                and row["status"] == "approved"
                            ):
                                body = json.loads(row["original_payload_json"])
                                if "session_creation" in body:
                                    if (
                                        canonical_sha256(body)
                                        != row["original_payload_sha256"]
                                    ):
                                        raise ValueError(
                                            "Creation approval digest mismatch"
                                        )
                                    ref = body["session_creation"]["session"]
                                    row["resulting_session_id"] = parse_entity_id(
                                        ref["id"], entity_kind="session"
                                    )
                                    row["resulting_session_name_snapshot"] = ref["name"]
                            if source_version < 16 and table == "member_delivery_state":
                                del row["notified_scan_sequence"]
                            if source_version < 16 and table == "delivery_task":
                                row["dispatch_history"] = _dispatch_history(row)
                            expected.update(_row_digest(row))
                            fields = ",".join(row)
                            placeholders = ",".join("?" for _ in row)
                            dst.execute(
                                f'INSERT INTO "{table}" ({fields}) VALUES ({placeholders})',
                                tuple(row.values()),
                            )
                            count += 1
                        if (
                            dst.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
                            != count
                        ):
                            raise ValueError(f"Record count mismatch in {table}")
                        actual = hashlib.sha256()
                        for stored in dst.execute(
                            f'SELECT * FROM "{table}" ORDER BY rowid'
                        ):
                            actual.update(_row_digest(dict(stored)))
                        if actual.digest() != expected.digest():
                            raise ValueError(f"Projection mismatch in {table}")
                        counts[table] = count
                    dst.execute(f"PRAGMA user_version={SCHEMA_USER_VERSION}")
                    verify_schema_integrity(dst, db_path=destination)
                    _audit_candidate(dst)
                    counts["chat_member_read_ahead"] = _restore_read_ahead(dst)
                    if (
                        dst.execute("PRAGMA foreign_key_check").fetchone()
                        or dst.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
                    ):
                        raise ValueError("Invalid candidate database")
        except BaseException:
            destination.unlink(missing_ok=True)
            raise
    return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    print(json.dumps(export_workspace(args.source, args.destination), sort_keys=True))
