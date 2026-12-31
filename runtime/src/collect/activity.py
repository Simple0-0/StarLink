"""Read native CLI metadata on the execution host. Uses only the Python standard library."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def _live_process(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def _held(lock: Path) -> bool:
    try:
        stream = lock.open("r+b")
    except FileNotFoundError:
        return False
    with stream:
        return False


def _opencode_in_use(sid: str) -> bool:
    """Recognize exact -s/--session targets only. Do not infer ownership from a working directory."""
    import re

    if not re.fullmatch("[a-zA-Z0-9._-]+", sid):
        raise ValueError("Invalid OpenCode session ID")
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            if (
                proc.stat().st_uid != os.getuid()
                or (proc / "comm").read_text().strip() != "opencode"
            ):
                continue
            args = (proc / "cmdline").read_bytes().split(b"\x00")
            if any(
                (
                    arg == b"--session=" + sid.encode()
                    or (arg in (b"-s", b"--session") and args[i + 1] == sid.encode())
                    for i, arg in enumerate(args[:-1])
                )
            ):
                return True
        except (FileNotFoundError, ProcessLookupError):
            continue
    return False


def occupied(driver: str, root: Path, sid: str) -> bool:
    if (
        not sid
        or any((c in sid for c in ("/", "\\", ":", "\x00")))
        or sid in (".", "..")
    ):
        raise ValueError("Invalid external session identifier")
    if driver == "grok_build":
        import uuid

        canonical = str(uuid.UUID(sid))
        if not (root / "sessions" / canonical / "meta.json").is_file():
            raise ValueError("Unverified Grok session")
        locks = [
            root / name / (canonical + ".lock")
            for name in ("session-writers", "session-leases")
        ]
        if not all((lock.is_file() for lock in locks)):
            raise ValueError("Missing Grok ownership evidence")
        return any((_held(lock) for lock in locks))
    if driver == "opencode":
        return _opencode_in_use(sid)
    if driver == "claude_code":
        for file in (root / "sessions").glob("*.json"):
            try:
                info = json.loads(file.read_text(encoding="utf-8"))
            except FileNotFoundError:
                continue
            if str(info.get("sessionId", "")).lower() == sid.lower() and _live_process(
                int(info["pid"])
            ):
                return True
        return False
    if driver == "codex":
        return _held(root / "thread-writer-locks" / (sid + ".lock"))
    if driver == "antigravity_cli":
        if _held(root / "presence" / (sid + ".lock")):
            return True
        if Path("/proc/self/fd").is_dir():
            target = root / "conversations" / (sid + ".db")
            for proc in Path("/proc").glob("[0-9]*"):
                try:
                    if (
                        proc.stat().st_uid != os.getuid()
                        or (proc / "comm").read_text().strip() != "agy"
                    ):
                        continue
                    for fd in (proc / "fd").iterdir():
                        try:
                            if os.readlink(fd) == str(target):
                                return True
                        except FileNotFoundError:
                            continue
                except (FileNotFoundError, ProcessLookupError):
                    continue
        return False
    raise ValueError("No native occupancy probe for this driver")


def execution_records(
    driver: str, root: Path, ids: tuple[str, ...]
) -> dict[str, dict[str, object]]:
    """Batch read of scalar native facts only. Also executed as a stdlib SSH program."""
    import sqlite3
    from contextlib import closing

    if driver == "grok_build":
        facts = {}
        for sid in ids:
            try:
                facts[sid] = {"occupied": occupied(driver, root, sid)}
            except (OSError, ValueError):
                continue
        return facts
    filename = {
        "antigravity_cli": "conversation_summaries.db",
        "codex": "thread_history_1.sqlite",
    }[driver]
    path = root / filename
    wal = path.with_name(filename + "-wal")
    live_wal = wal.exists()
    if live_wal and (not path.with_name(filename + "-shm").exists()):
        return {}
    uri = path.as_uri() + ("?mode=ro" if live_wal else "?mode=ro&immutable=1")
    facts: dict[str, dict[str, object]] = {}
    with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as db:
        db.execute("PRAGMA query_only=ON")
        for sid in ids:
            if (
                not sid
                or any((c in sid for c in ("/", "\\", ":", "\x00")))
                or sid in (".", "..")
            ):
                continue
            if driver == "codex":
                row = db.execute(
                    "SELECT status, completed_at FROM thread_turns WHERE thread_id=? ORDER BY rollout_ordinal DESC LIMIT 1",
                    (sid,),
                ).fetchone()
                if row is None:
                    continue
                data = {"status": row[0], "ended": row[1] is not None}
                check_lock = row[0] == "inProgress"
            else:
                row = db.execute(
                    "SELECT status, not_fully_idle, killed, has_waiting_steps FROM conversation_summaries WHERE conversation_id=?",
                    (sid,),
                ).fetchone()
                if row is None or any((x not in (0, 1) for x in row[1:])):
                    continue
                data = {
                    "status": row[0],
                    "not_fully_idle": bool(row[1]),
                    "killed": bool(row[2]),
                    "has_waiting_steps": bool(row[3]),
                }
                check_lock = row[0] == "CASCADE_RUN_STATUS_RUNNING"
            if check_lock:
                try:
                    data["occupied"] = occupied(driver, root, sid)
                except OSError:
                    continue
            facts[sid] = data
    if not live_wal and wal.exists():
        return {}
    return facts


driver, root, method, ids = json.load(sys.stdin)
if method == "occupied":
    result = occupied(driver, Path(root), ids[0])
else:
    result = execution_records(driver, Path(root), ids)
print(json.dumps(result))
