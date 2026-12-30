"""Read only native directory metadata. Executed locally or as a stdlib-only SSH reader."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import uuid
from contextlib import closing
from pathlib import Path
from urllib.parse import unquote, urlsplit


def _same_id(left: str, right: str) -> bool:
    if not isinstance(left, str) or not isinstance(right, str):
        return False
    if left == right:
        return True
    try:
        return uuid.UUID(left) == uuid.UUID(right)
    except (AttributeError, ValueError):
        return False


def _file_path(uri: str) -> str | None:
    if not isinstance(uri, str):
        return None
    try:
        parsed = urlsplit(uri)
        if (
            parsed.scheme != "file"
            or parsed.netloc not in ("", "localhost")
            or parsed.query
            or parsed.fragment
        ):
            return None
        path = unquote(parsed.path, errors="strict")
    except ValueError:
        return None
    if os.name == "nt" and re.match(r"^/[A-Za-z]:/", path):
        path = path[1:].replace("/", "\\")
    return path if os.path.isabs(path) and "\0" not in path else None


def _agy_lock_directories(root: Path) -> dict[str, str]:
    """Only a distinct, held per-conversation lock on a single interactive process identifies its cwd."""
    result = {}
    if not sys.platform.startswith("linux"):
        return result
    presence = root / "presence"
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            if (
                proc.stat().st_uid != os.getuid()
                or (proc / "comm").read_text().strip() != "agy"
            ):
                continue
            args = (proc / "cmdline").read_bytes().split(b"\0")
            if any(x in args for x in (b"server", b"acp", b"--worker", b"--hub")):
                continue
            locks = []
            for fd in (proc / "fd").iterdir():
                try:
                    dest = Path(os.readlink(fd))
                    if dest.parent != presence or dest.suffix != ".lock":
                        continue
                    info = (proc / "fdinfo" / fd.name).read_text()
                    if re.search(
                        r"^lock:\s+\d+: FLOCK\s+ADVISORY\s+WRITE\s+"
                        + proc.name
                        + r"\s",
                        info,
                        re.M,
                    ):
                        locks.append((dest, fd))
                except FileNotFoundError:
                    continue
            if len(locks) == 1:
                dest, fd = locks[0]
                cwd = os.readlink(proc / "cwd")
                if fd.samefile(dest) and not cwd.endswith(" (deleted)"):
                    result[dest.stem] = cwd
        except OSError:
            continue
    return result


def _varint(data: bytes, offset: int) -> tuple[int, int]:
    value = 0
    for shift in range(0, 70, 7):
        byte = data[offset]
        offset += 1
        value |= (byte & 127) << shift
        if byte < 128:
            return value, offset
    raise ValueError("Invalid metadata varint")


def _bytes_fields(data: bytes, numbers: tuple[int, ...]):
    """Read only the specified length-delimited protobuf fields. No text/path search."""
    pos = 0
    while pos < len(data):
        key, pos = _varint(data, pos)
        number, wire = divmod(key, 8)
        if not number:
            raise ValueError("Invalid field")
        if wire == 0:
            _, pos = _varint(data, pos)
        elif wire == 2:
            size, pos = _varint(data, pos)
            end = pos + size
            if end > len(data):
                raise ValueError("Truncated metadata")
            if number in numbers:
                yield data[pos:end]
            pos = end
        elif wire in (1, 5):
            pos += 8 if wire == 1 else 4
        else:
            raise ValueError("Unsupported wire type")
        if pos > len(data):
            raise ValueError("Truncated metadata")


def _workspace_uris(data: bytes, *, execution: bool) -> list[str]:
    """Keep malformed or unsupported records isolated, never recover partial paths."""
    try:
        if execution:
            # ExecutorMetadata.cascade_config / request_override_config -> CascadeConfig.dynamic_workspace_uris.
            return [
                value.decode()
                for config in _bytes_fields(data, (10, 17))
                for value in _bytes_fields(config, (12,))
            ]
        # TrajectoryMetadata.workspace_uris
        return [value.decode() for value in _bytes_fields(data, (7,))]
    except (IndexError, ValueError, TypeError):
        return []


def _agy_metadata(path: Path) -> tuple[list[str], list[str]]:
    """Use only this conversation's declared and most recent dynamic workspace sets."""
    static = []
    try:
        with closing(
            sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)
        ) as db:
            db.execute("BEGIN")
            tables = {
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            if "trajectory_meta" not in tables:
                return [], []
            owners = db.execute(
                "SELECT DISTINCT cascade_id FROM trajectory_meta LIMIT 2"
            ).fetchall()
            if len(owners) != 1 or not _same_id(owners[0][0], path.stem):
                raise OSError("Conversation database identity mismatch")
            if "trajectory_metadata_blob" in tables:
                for (data,) in db.execute(
                    "SELECT data FROM trajectory_metadata_blob WHERE length(data)<=4194304"
                ):
                    static.extend(_workspace_uris(data, execution=False))
            if "executor_metadata" in tables and not static:
                row = db.execute(
                    "SELECT CASE WHEN length(data)<=4194304 THEN data END FROM executor_metadata ORDER BY idx DESC LIMIT 1"
                ).fetchone()
                if row and row[0]:
                    return [], _workspace_uris(row[0], execution=True)
    except sqlite3.DatabaseError as exc:
        if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_NOTADB:
            raise
    return static, []


def _antigravity_records(root: Path, sid: str | None) -> list[dict]:
    index = root / "conversation_summaries.db"
    summaries = {}
    if index.is_file():
        with closing(
            sqlite3.connect(index.as_uri() + "?mode=ro", uri=True, timeout=2)
        ) as db:
            for key, title, raw in db.execute(
                "SELECT conversation_id,title,workspace_uris FROM conversation_summaries"
            ):
                if sid and not _same_id(key, sid):
                    continue
                try:
                    uris = json.loads(raw or "[]")
                except (ValueError, TypeError):
                    uris = []
                summaries[key] = (title, uris if isinstance(uris, list) else [])
    locks = _agy_lock_directories(root)
    rows = []
    for path in (root / "conversations").glob("*.db"):
        key = path.stem
        if (sid and not _same_id(key, sid)) or path.is_symlink() or not path.is_file():
            continue
        title, uris = summaries.get(key, (None, []))
        primary = [_file_path(u) for u in uris]
        live = locks.get(key)
        static, dynamic = _agy_metadata(path) if sid else ([], [])
        rows.append(
            dict(
                id=key,
                title=title,
                updated_at_ms=path.stat().st_mtime_ns // 1000000,
                declared=[p for p in primary + [_file_path(u) for u in static] if p],
                live=live,
                dynamic=[p for u in dynamic if (p := _file_path(u))],
            )
        )
    return rows


def _claude_records(projects: Path, sid: str | None) -> list[dict]:
    rows = []
    for path in projects.glob("*/*.jsonl"):
        if (
            (sid and not _same_id(path.stem, sid))
            or path.is_symlink()
            or path.parent.is_symlink()
            or not path.is_file()
        ):
            continue
        title = None
        paths = set()
        try:
            with path.open("rb") as stream:
                for line in stream:
                    if not sid and stream.tell() - len(line) >= 8192:
                        break
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(record, dict) or record.get("isSidechain"):
                        continue
                    record_id = record.get("sessionId")
                    if record_id and not _same_id(record_id, path.stem):
                        continue
                    if record.get("type") == "custom-title" and isinstance(
                        record.get("customTitle"), str
                    ):
                        title = record["customTitle"][:128]
                    if isinstance(record.get("cwd"), str) and record["cwd"]:
                        paths.add(record["cwd"])
            rows.append(
                dict(
                    id=path.stem,
                    title=title,
                    updated_at_ms=path.stat().st_mtime_ns // 1000000,
                    declared=sorted(paths),
                )
            )
        except FileNotFoundError:
            continue
    return rows


def _grok_records(root: Path, sid: str | None) -> list[dict]:
    sessions = root / "sessions"
    if sid is None and not sessions.exists():
        return []
    directories = [sessions / str(uuid.UUID(sid))] if sid else sessions.iterdir()
    rows = []
    for directory in directories:
        try:
            canonical = str(uuid.UUID(directory.name))
        except ValueError:
            continue
        if (
            directory.is_symlink()
            or canonical != directory.name
            or not directory.is_dir()
        ):
            continue
        path = directory / "meta.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        if (
            not isinstance(data, dict)
            or data.get("sessionId") != canonical
            or data.get("isArchived")
        ):
            continue
        roots = data.get("workspacePaths")
        if not isinstance(roots, list) or not all(isinstance(x, str) for x in roots):
            raise ValueError("Invalid Grok workspace paths")
        timestamp = data.get("updatedAtMs") or data.get("createdAtMs")
        if type(timestamp) is not int:
            raise ValueError("Invalid Grok session timestamp")
        rows.append(
            dict(
                id=canonical,
                title=str(data.get("title") or "")[:128],
                updated_at_ms=timestamp,
                declared=roots,
            )
        )
    return rows


def workspace_records(driver: str, root: Path, sid: str | None) -> list[dict]:
    if driver == "grok_build":
        return _grok_records(root, sid)
    if driver == "antigravity_cli":
        return _antigravity_records(root, sid)
    if driver == "claude_code":
        return _claude_records(root, sid)
    raise ValueError("Unsupported native metadata store")


if __name__ == "__main__":
    _, driver, directory, target = sys.argv
    print(json.dumps(workspace_records(driver, Path(directory), target or None)))
