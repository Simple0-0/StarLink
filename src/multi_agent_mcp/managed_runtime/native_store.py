"""Read native CLI metadata on the execution host. Uses only the Python standard library."""

from __future__ import annotations

import json
import os
from pathlib import Path


def _live_process(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        handle = kernel.OpenProcess(0x1000, 0, pid)
        if not handle:
            return ctypes.get_last_error() != 87
        code = wintypes.DWORD()
        try:
            return (
                not kernel.GetExitCodeProcess(
                    wintypes.HANDLE(handle), ctypes.byref(code)
                )
                or code.value == 259
            )
        finally:
            kernel.CloseHandle(wintypes.HANDLE(handle))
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
        if os.name == "nt":
            import msvcrt

            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                import errno

                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                return True
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
        return False


def _opencode_in_use(sid: str) -> bool:
    """Recognize exact -s/--session targets only. Do not infer ownership from a working directory."""
    import re
    import subprocess

    if os.name == "nt":
        # Filter on the host. Never return command lines or server passwords.
        command = (
            "$ErrorActionPreference='Stop'; "
            "$s=[regex]::Escape($env:MAM_SESSION_PROBE); "
            r"""$pattern='(?:^|\s)(?:-s|--session)(?:=|\s+)"?'+$s+'"?(\s|$)'; """
            """$p=Get-CimInstance Win32_Process -Filter "Name='opencode.exe'" | """
            "Where-Object { $_.CommandLine -cmatch $pattern }; "
            "if ($p) { 'active' } else { 'absent' }"
        )
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                command,
            ],
            capture_output=True,
            check=True,
            timeout=6,
            creationflags=subprocess.CREATE_NO_WINDOW,
            env={**os.environ, "MAM_SESSION_PROBE": sid},
        )
        if result.stdout.strip() not in (b"active", b"absent"):
            raise OSError("Cannot verify OpenCode ownership")
        return result.stdout.strip() == b"active"
    if not re.fullmatch(r"[a-zA-Z0-9._-]+", sid):
        raise ValueError("Invalid OpenCode session ID")
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            if (
                proc.stat().st_uid != os.getuid()
                or (proc / "comm").read_text().strip() != "opencode"
            ):
                continue
            args = (proc / "cmdline").read_bytes().split(b"\0")
            if any(
                arg == b"--session=" + sid.encode()
                or (arg in (b"-s", b"--session") and args[i + 1] == sid.encode())
                for i, arg in enumerate(args[:-1])
            ):
                return True
        except (FileNotFoundError, ProcessLookupError):
            continue
    return False


def occupied(driver: str, root: Path, sid: str) -> bool:
    if not sid or any(c in sid for c in ("/", "\\", ":", "\0")) or sid in (".", ".."):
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
        if not all(lock.is_file() for lock in locks):
            raise ValueError("Missing Grok ownership evidence")
        return any(_held(lock) for lock in locks)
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
        # A second tab may outlive the first terminal that held the presence lock.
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


def _claude_activity(
    root: Path, ids: tuple[str, ...], command: tuple[str, ...]
) -> dict[str, dict[str, object]]:
    """Keep the CLI's process list and all non-status fields on the host."""
    import subprocess
    import uuid

    # A peer directory read must never run an arbitrary launcher script or a
    # wrapper containing an interactive prompt. Only the CLI's read command is safe.
    if (
        len(command) != 1
        or Path(command[0]).name.lower() not in ("claude", "claude.exe")
        or not root.is_absolute()
    ):
        raise ValueError("Invalid Claude status command")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("MAM_")}
    env.update(
        CLAUDE_CONFIG_DIR=str(root),
        DISABLE_AUTOUPDATER="1",
        CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
    )
    result = subprocess.run(
        [*command, "agents", "--json"],
        cwd=root,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=3.5,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    rows = json.loads(result.stdout)
    if not isinstance(rows, list):
        raise ValueError("Invalid agent list")
    matches: dict[str, dict[str, object]] = {}
    for item in rows:
        if not isinstance(item, dict):
            raise ValueError("Invalid agent entry")
        raw = item.get("sessionId")
        if not isinstance(raw, str) or not raw:
            continue
        try:
            sid = str(uuid.UUID(raw))
        except ValueError:
            sid = raw
        if sid in ids:
            matches[sid] = (
                {}
                if sid in matches
                else {
                    "status": item.get("status"),
                    "waitingFor": item.get("waitingFor"),
                }
            )
    return {sid: matches.get(sid, {"absent": True}) for sid in ids}


def execution_records(
    driver: str, root: Path, ids: tuple[str, ...], command: tuple[str, ...]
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
    if driver == "claude_code":
        return _claude_activity(root, ids, command)
    filename = {
        "antigravity_cli": "conversation_summaries.db",
        "codex": "thread_history_1.sqlite",
    }[driver]
    path = root / filename
    # A live WAL must be included. For a cold database do not create WAL sidecars.
    wal = path.with_name(filename + "-wal")
    live_wal = wal.exists()
    if live_wal and not path.with_name(filename + "-shm").exists():
        return {}
    uri = path.as_uri() + ("?mode=ro" if live_wal else "?mode=ro&immutable=1")
    facts: dict[str, dict[str, object]] = {}
    with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as db:
        db.execute("PRAGMA query_only=ON")
        for sid in ids:
            if (
                not sid
                or any(c in sid for c in ("/", "\\", ":", "\0"))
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
                if row is None or any(x not in (0, 1) for x in row[1:]):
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


if __name__ == "__main__":
    import sys

    _, driver, root, *args = sys.argv
    if len(args) == 1:
        print(json.dumps(occupied(driver, Path(root), args[0])))
    else:
        ids, command = map(json.loads, args)
        print(
            json.dumps(
                execution_records(driver, Path(root), tuple(ids), tuple(command))
            )
        )
