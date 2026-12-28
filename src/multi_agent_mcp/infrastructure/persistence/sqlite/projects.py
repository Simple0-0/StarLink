"""Shared project storage and directory membership filters."""

from __future__ import annotations

import sqlite3
from typing import Literal

from multi_agent_mcp.domain.errors import ConflictError, NotFoundError
from multi_agent_mcp.domain.model.project import (
    ControlProject,
    ProjectCounts,
    ProjectDirectory,
    ProjectItemKind,
    ProjectScope,
)

_COLUMNS: dict[ProjectItemKind, str] = {"chat": "chat_id", "session": "session_id"}


def project_filter(
    kind: ProjectItemKind,
    scope: ProjectScope,
    clauses: list[str],
    params: list[object],
    *,
    chat_alias: Literal["chat", "c"] = "chat",
) -> None:
    if scope.mode == "all":
        return
    table = chat_alias if kind == "chat" else "agent_session"
    column = _COLUMNS[kind]
    query = f"SELECT 1 FROM control_project_item i WHERE i.{column} = {table}.{column}"
    if scope.mode == "unassigned":
        clauses.append(f"NOT EXISTS ({query})")
    else:
        clauses.append(f"EXISTS ({query} AND i.project_id = ?)")
        params.append(scope.project_id)


def visible_chat_condition(include_direct: bool) -> str:
    return "c.status IN ('active','closed')" + (
        "" if include_direct else " AND c.chat_kind='group'"
    )


class SqliteProjectRepository:
    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn

    @staticmethod
    def _project(row: sqlite3.Row) -> ControlProject:
        return ControlProject(row["project_id"], row["name"], row["version"])

    def list_public(
        self, *, after_id: int, keyword: str | None, limit: int
    ) -> tuple[ControlProject, ...]:
        pattern = (keyword or "").strip().casefold()
        rows = self._conn.execute(
            """
            SELECT project_id,name,version FROM control_project
            WHERE project_id > ? AND instr(name_key, ?) > 0
            ORDER BY project_id LIMIT ?
        """,
            (after_id, pattern, limit),
        )
        return tuple(self._project(row) for row in rows)

    def require(self, project_id: int) -> ControlProject:
        row = self._conn.execute(
            "SELECT * FROM control_project WHERE project_id=?", (project_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError("项目已不存在，请刷新目录。")
        return self._project(row)

    def insert(self, project: ControlProject) -> None:
        try:
            self._conn.execute(
                "INSERT INTO control_project(project_id,name,name_key) VALUES(?,?,?)",
                (project.project_id, project.name, project.name.casefold()),
            )
        except sqlite3.IntegrityError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                raise
            raise ConflictError("项目名称已存在。") from exc

    def _expected(self, project_id: int, expected_version: int) -> ControlProject:
        current = self.require(project_id)
        if current.version != expected_version:
            raise ConflictError("项目已被其他操作修改，请刷新后重试。")
        return current

    def rename(self, project_id: int, name: str, expected_version: int) -> None:
        if self._expected(project_id, expected_version).name == name:
            return
        try:
            self._conn.execute(
                "UPDATE control_project SET name=?,name_key=?,version=version+1 WHERE project_id=?",
                (name, name.casefold(), project_id),
            )
        except sqlite3.IntegrityError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                raise
            raise ConflictError("项目名称已存在。") from exc

    def delete(self, project_id: int, expected_version: int) -> None:
        self._expected(project_id, expected_version)
        self._conn.execute(
            "DELETE FROM control_project WHERE project_id=?", (project_id,)
        )

    def directory(self, *, include_direct: bool) -> ProjectDirectory:
        visible = visible_chat_condition(include_direct)
        rows = self._conn.execute(f"""
            SELECT p.*,count(i.session_id) AS sessions,count(c.chat_id) AS chats
            FROM control_project p
            LEFT JOIN control_project_item i USING(project_id)
            LEFT JOIN chat c ON c.chat_id=i.chat_id AND {visible}
            GROUP BY p.project_id ORDER BY p.name_key,p.project_id
        """)
        projects = tuple(
            (self._project(row), ProjectCounts(row["sessions"], row["chats"]))
            for row in rows
        )
        sessions = self._conn.execute("""
            SELECT count(*), count(*) FILTER (WHERE NOT EXISTS (
                SELECT 1 FROM control_project_item i WHERE i.session_id=s.session_id
            )) FROM agent_session s
        """).fetchone()
        chats = self._conn.execute(f"""
            SELECT count(*), count(*) FILTER (WHERE NOT EXISTS (
                SELECT 1 FROM control_project_item i WHERE i.chat_id=c.chat_id
            )) FROM chat c WHERE {visible}
        """).fetchone()
        return ProjectDirectory(
            projects,
            ProjectCounts(sessions[0], chats[0]),
            ProjectCounts(sessions[1], chats[1]),
        )

    def affiliations(
        self, kind: ProjectItemKind, ids: tuple[int, ...]
    ) -> dict[int, list[ControlProject]]:
        result: dict[int, list[ControlProject]] = {item_id: [] for item_id in ids}
        if not ids:
            return result
        column = _COLUMNS[kind]
        rows = self._conn.execute(
            f"""
            SELECT i.{column},p.* FROM control_project_item i
            JOIN control_project p USING(project_id)
            WHERE i.{column} IN ({",".join("?" for _ in ids)})
            ORDER BY p.name_key,p.project_id
        """,
            ids,
        )
        for row in rows:
            result[row[column]].append(self._project(row))
        return result

    def require_visible(
        self, kind: ProjectItemKind, ids: tuple[int, ...], *, include_direct: bool
    ) -> None:
        source = (
            "chat c WHERE " + visible_chat_condition(include_direct) + " AND"
            if kind == "chat"
            else "agent_session WHERE"
        )
        # Stay below SQLite's host parameter limit even for large bulk edits.
        for offset in range(0, len(ids), 500):
            batch = ids[offset : offset + 500]
            count = self._conn.execute(
                f"SELECT count(*) FROM {source} {_COLUMNS[kind]} IN ({','.join('?' for _ in batch)})",
                batch,
            ).fetchone()[0]
            if count != len(batch):
                raise NotFoundError("所选对象不存在或不可见，请刷新目录。")

    def assign(
        self,
        kind: ProjectItemKind,
        ids: tuple[int, ...],
        *,
        add: tuple[int, ...],
        remove: tuple[int, ...],
    ) -> bool:
        if not ids:
            return False
        column = _COLUMNS[kind]
        if remove:
            affected = self._conn.executemany(
                f"DELETE FROM control_project_item WHERE {column}=? AND project_id=?",
                ((item, project) for item in ids for project in remove),
            ).rowcount
            if affected != len(ids) * len(remove):
                raise ConflictError("所选对象的项目归属已变化，请刷新后重试。")
        inserted = 0
        if add:
            inserted = self._conn.executemany(
                f"INSERT INTO control_project_item({column},project_id) VALUES(?,?) "
                f"ON CONFLICT({column},project_id) WHERE {column} IS NOT NULL DO NOTHING",
                ((item, project) for item in ids for project in add),
            ).rowcount
        return bool(remove or inserted)
