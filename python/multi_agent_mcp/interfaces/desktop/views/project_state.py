"""Authoritative frontend state and traversal helpers for StarLink v15 Project Grouping.

Strictly adheres to `contract.md`:
- `project_scope`: `"all" | "unassigned" | "project"` (`project_id` ONLY when `"project"`).
- Flat 1-level projects, independent many-to-many memberships for Chat and AgentSession.
- `/control/groups` full cursor traversal via `before_id` -> `next_before_id`, sorted descending by
  `(updated_at_ms, numeric_chat_id)` after complete collection.
- Delta membership calculation so "管理归属" never overwrites concurrent edits by others.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from multi_agent_mcp.interfaces.desktop.api_client import DesktopApiClient
from multi_agent_mcp.interfaces.desktop.contracts import (
    DirectoryIdentityError,
    parse_directory_id,
)

ProjectScopeKind = Literal["all", "unassigned", "project"]


@dataclass(frozen=True)
class ProjectScope:
    """Immutable workspace-wide human project filter shared by Collaboration, Sessions, and Native spaces."""

    kind: ProjectScopeKind = "all"
    project_id: str | None = None

    def __post_init__(self) -> None:
        if self.kind == "project":
            try:
                parse_directory_id(self.project_id or "", "project")
            except DirectoryIdentityError as exc:
                raise ValueError(
                    f"project_id must be a canonical prj_<pos_int>: {self.project_id!r}"
                ) from exc
        elif self.project_id is not None:
            raise ValueError("project_id must be None when kind != 'project'")

    @classmethod
    def all_items(cls) -> ProjectScope:
        return cls(kind="all", project_id=None)

    @classmethod
    def unassigned(cls) -> ProjectScope:
        return cls(kind="unassigned", project_id=None)

    @classmethod
    def for_project(cls, project_id: str) -> ProjectScope:
        return cls(kind="project", project_id=project_id.strip())

    def to_api_kwargs(self) -> dict[str, Any]:
        if self.kind == "project":
            return {"project_scope": "project", "project_id": self.project_id}
        return {"project_scope": self.kind, "project_id": None}


@dataclass(frozen=True)
class ProjectRecord:
    """Immutable snapshot of one Control-Plane project from `GET /api/v1/control/projects`."""

    id: str
    name: str
    version: int
    session_count: int
    chat_count: int


@dataclass(frozen=True)
class ProjectsSnapshot:
    """Authoritative control-plane project directory and workspace-visible counts."""

    projects: tuple[ProjectRecord, ...] = ()
    total_sessions: int = 0
    total_chats: int = 0
    unassigned_sessions: int = 0
    unassigned_chats: int = 0

    @classmethod
    def from_api_payload(cls, payload: dict[str, Any]) -> ProjectsSnapshot:
        if not isinstance(payload, dict):
            raise RuntimeError("项目列表响应格式非法：预期 JSON 对象。")
        raw_projects = payload.get("projects")
        total = payload.get("total")
        unassigned = payload.get("unassigned")
        if (
            not isinstance(raw_projects, list)
            or not isinstance(total, dict)
            or not isinstance(unassigned, dict)
        ):
            raise RuntimeError(
                "项目列表响应缺少必需字段（projects / total / unassigned）。"
            )
        recs: list[ProjectRecord] = []
        for item in raw_projects:
            if not isinstance(item, dict):
                raise RuntimeError("项目列表包含非对象项。")
            pid = item.get("id")
            try:
                parse_directory_id(pid, "project")  # type: ignore[arg-type]
            except DirectoryIdentityError as exc:
                raise RuntimeError(f"项目记录 id 非法：{item!r}") from exc
            assert isinstance(pid, str)
            raw_name = item.get("name")
            name = raw_name.strip() if isinstance(raw_name, str) else ""
            ver = item.get("version")
            s_cnt = item.get("session_count")
            c_cnt = item.get("chat_count")
            if (
                not name
                or isinstance(ver, bool)
                or not isinstance(ver, int)
                or ver < 0
                or isinstance(s_cnt, bool)
                or not isinstance(s_cnt, int)
                or isinstance(c_cnt, bool)
                or not isinstance(c_cnt, int)
            ):
                raise RuntimeError(f"项目记录字段非法：{item!r}")
            recs.append(
                ProjectRecord(
                    id=pid,
                    name=name,
                    version=ver,
                    session_count=s_cnt,
                    chat_count=c_cnt,
                )
            )
        recs.sort(key=lambda r: (r.name.casefold(), r.id))
        t_s = total.get("session_count")
        t_c = total.get("chat_count")
        u_s = unassigned.get("session_count")
        u_c = unassigned.get("chat_count")
        if any(
            isinstance(v, bool) or not isinstance(v, int) for v in (t_s, t_c, u_s, u_c)
        ):
            raise RuntimeError("项目统计计数字段非法。")
        return cls(
            projects=tuple(recs),
            total_sessions=int(t_s),
            total_chats=int(t_c),
            unassigned_sessions=int(u_s),
            unassigned_chats=int(u_c),
        )

    def by_id(self, project_id: str | None) -> ProjectRecord | None:
        if not project_id:
            return None
        for p in self.projects:
            if p.id == project_id:
                return p
        return None


def parse_project_refs(
    item: dict[str, Any], *, context: str = "记录"
) -> list[dict[str, str]]:
    """Single authoritative v15 parser for mandatory `projects: [{id, name}]` without silent fallback."""
    if not isinstance(item, dict) or "projects" not in item:
        raise RuntimeError(f"{context}缺少必填字段 projects（疑似不兼容旧响应）。")
    raw = item["projects"]
    if not isinstance(raw, list):
        raise RuntimeError(f"{context}字段 projects 必须为列表。")
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for entry in raw:
        if not isinstance(entry, dict):
            raise RuntimeError(f"{context}字段 projects 包含非对象元素。")
        pid = entry.get("id")
        pname = entry.get("name")
        try:
            parse_directory_id(pid, "project")  # type: ignore[arg-type]
        except DirectoryIdentityError as exc:
            raise RuntimeError(f"{context}字段 projects 项 id 非法：{entry!r}") from exc
        if not isinstance(pname, str) or not pname.strip():
            raise RuntimeError(f"{context}字段 projects 项缺少合法 name：{entry!r}")
        assert isinstance(pid, str)
        if pid in seen:
            continue
        seen.add(pid)
        out.append({"id": pid, "name": pname.strip()})
    out.sort(key=lambda r: (r["name"].casefold(), r["id"]))
    return out


def parse_requested_projects(
    detail: dict[str, Any], *, context: str = "审批详情"
) -> list[dict[str, str | None]]:
    """Strictly parse top-level `requested_projects: [{id, name}]` (`name=None` when deleted)."""
    if not isinstance(detail, dict) or "requested_projects" not in detail:
        raise RuntimeError(f"{context}缺少必填字段 requested_projects。")
    raw = detail["requested_projects"]
    if not isinstance(raw, list):
        raise RuntimeError(f"{context}字段 requested_projects 必须为列表。")
    out: list[dict[str, str | None]] = []
    seen: set[str] = set()
    for entry in raw:
        if not isinstance(entry, dict):
            raise RuntimeError(f"{context}字段 requested_projects 包含非对象元素。")
        pid = entry.get("id")
        try:
            parse_directory_id(pid, "project")  # type: ignore[arg-type]
        except DirectoryIdentityError as exc:
            raise RuntimeError(
                f"{context}字段 requested_projects 项 id 非法：{entry!r}"
            ) from exc
        if "name" not in entry:
            raise RuntimeError(
                f"{context}字段 requested_projects 项缺少 name 键：{entry!r}"
            )
        raw_name = entry["name"]
        if raw_name is None:
            pname: str | None = None
        elif isinstance(raw_name, str) and raw_name.strip():
            pname = raw_name.strip()
        else:
            raise RuntimeError(
                f"{context}字段 requested_projects 项 name 非法：{entry!r}"
            )
        assert isinstance(pid, str)
        if pid in seen:
            continue
        seen.add(pid)
        out.append({"id": pid, "name": pname})
    return out


def parse_original_project_ids(raw: Any, *, context: str = "原始申请") -> list[str]:
    """Validate optional `project_ids` array on frozen approval `original_payload` (omitted -> `[]`)."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise RuntimeError(f"{context}字段 project_ids 必须为列表。")
    out: list[str] = []
    seen: set[str] = set()
    for pid in raw:
        try:
            parse_directory_id(pid, "project")
        except DirectoryIdentityError as exc:
            raise RuntimeError(f"{context}字段 project_ids 含非法 ID：{pid!r}") from exc
        assert isinstance(pid, str)
        if pid not in seen:
            seen.add(pid)
            out.append(pid)
    return out


def format_project_hint(
    projects: list[dict[str, str]],
    scope: ProjectScope,
    *,
    max_name_chars: int = 10,
) -> tuple[str, str]:
    """Return `(compact_badge, full_tooltip)` from already-parsed `[{id, name}]` project refs.

    - In `project` scope (A): hide A itself; show `+N` only when also in N other projects.
    - In `all` scope: 0 -> empty; 1 -> `[Name]`; >1 -> `[Name +N]`.
    - In `unassigned` scope: empty.
    """
    if not projects:
        return "", "未归属任何项目（未分组）"

    all_names = [r["name"] for r in projects]
    full_tip = f"所属项目（{len(projects)}）：{'、'.join(all_names)}"

    if scope.kind == "unassigned":
        return "", full_tip

    if scope.kind == "project" and scope.project_id:
        others = [r["name"] for r in projects if r["id"] != scope.project_id]
        if not others:
            return "", full_tip
        return (
            f"+{len(others)}项目",
            f"同时属于其他项目：{'、'.join(others)}\n{full_tip}",
        )

    first = all_names[0]
    short_first = first[:max_name_chars] + "…" if len(first) > max_name_chars else first
    if len(all_names) == 1:
        return f"[{short_first}]", full_tip
    return f"[{short_first} +{len(all_names) - 1}]", full_tip


def compute_membership_delta(
    initial_ids: set[str], selected_ids: set[str]
) -> tuple[list[str], list[str]]:
    """Compute non-overlapping `(add_project_ids, remove_project_ids)` delta for `POST /control/projects/assign`."""
    add_ids = sorted(selected_ids - initial_ids)
    remove_ids = sorted(initial_ids - selected_ids)
    return add_ids, remove_ids


def eligible_group_members_for_project(detail: dict[str, Any]) -> list[dict[str, Any]]:
    """Return active group members with live session & joined_after_sequence eligible for explicit co-assignment."""
    if detail.get("chat_kind") == "direct" or detail.get("status") != "active":
        return []
    eligible: list[dict[str, Any]] = []
    for m in detail.get("members") or []:
        if not isinstance(m, dict):
            continue
        if m.get("status") != "active" or m.get("session_deleted"):
            continue
        sref = m.get("session")
        mref = m.get("member")
        joined_seq = m.get("joined_after_sequence")
        if (
            not isinstance(sref, dict)
            or not sref.get("id")
            or not isinstance(mref, dict)
            or not mref.get("id")
            or not isinstance(joined_seq, int)
        ):
            continue
        aref = m.get("agent")
        eligible.append(
            {
                "member_id": str(mref["id"]),
                "member_name": str(mref.get("name") or mref["id"]),
                "session_id": str(sref["id"]),
                "session_name": str(sref.get("name") or sref["id"]),
                "agent_name": str(aref.get("name") or "")
                if isinstance(aref, dict)
                else "",
                "joined_after_sequence": joined_seq,
            }
        )
    return eligible


def sort_control_groups_for_display(
    groups: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Sort collected groups descending by `(updated_at_ms, numeric_chat_id)` per frozen contract.

    Strictly requires canonical `cht_<pos_int>` chat ID (via `parse_directory_id`) and integer `updated_at_ms`.
    """

    def _sort_key(g: dict[str, Any]) -> tuple[int, int]:
        if not isinstance(g, dict):
            raise RuntimeError("协作目录包含非对象记录。")
        chat = g.get("chat")
        if not isinstance(chat, dict) or not isinstance(chat.get("id"), str):
            raise RuntimeError(f"协作目录记录缺少合法 chat.id：{g!r}")
        try:
            cid_num = parse_directory_id(chat["id"], "chat")
        except DirectoryIdentityError as exc:
            raise RuntimeError(
                f"协作目录记录 chat.id 格式非法：{chat['id']!r}"
            ) from exc
        ts = g.get("updated_at_ms")
        if isinstance(ts, bool) or not isinstance(ts, int):
            raise RuntimeError(f"协作目录记录 ({chat['id']}) 缺少整型 updated_at_ms。")
        return (ts, cid_num)

    return sorted(groups, key=_sort_key, reverse=True)


def fetch_all_control_groups(
    api: DesktopApiClient,
    *,
    chat_kind: str | None = None,
    status: str | None = None,
    keyword: str | None = None,
    project_scope: str = "all",
    project_id: str | None = None,
    page_limit: int = 200,
) -> list[dict[str, Any]]:
    """Traverse `GET /api/v1/control/groups` via immutable `before_id -> next_before_id` until `None`.

    - Strictly requires v15 response keys (`groups`, `next_before_id`), canonical `cht_<pos_int>` IDs,
      integer `updated_at_ms`, and mandatory `projects` array (never silently swallows legacy shapes).
    - Validates strictly descending numeric cursor progression (`next_before_id < before_id`).
    - Sorts collected items descending by `(updated_at_ms, numeric_chat_id)`.
    """
    if page_limit <= 0 or page_limit > 200:
        raise ValueError("page_limit must be in 1..200")

    collected: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    before_id: str | None = None
    prev_cursor_num: int | None = None

    while True:
        res = api.list_control_groups(
            chat_kind=chat_kind,
            status=status,
            keyword=keyword,
            before_id=before_id,
            project_scope=project_scope,
            project_id=project_id if project_scope == "project" else None,
            limit=page_limit,
        )
        if not isinstance(res, dict) or not isinstance(res.get("groups"), list):
            raise RuntimeError("协作目录响应格式非法：缺少 groups 列表。")
        if "next_before_id" not in res:
            raise RuntimeError(
                "协作目录响应缺少 next_before_id 字段（疑似不兼容旧协议）。"
            )

        batch = res["groups"]
        for item in batch:
            if not isinstance(item, dict):
                raise RuntimeError("协作目录包含非对象记录。")
            chat = item.get("chat")
            if not isinstance(chat, dict) or not isinstance(chat.get("id"), str):
                raise RuntimeError("协作目录记录缺少 chat.id，已拒绝展示。")
            cid = chat["id"]
            try:
                parse_directory_id(cid, "chat")
            except DirectoryIdentityError as exc:
                raise RuntimeError(f"协作目录记录 chat.id 格式非法：{cid!r}") from exc
            ts = item.get("updated_at_ms")
            if isinstance(ts, bool) or not isinstance(ts, int):
                raise RuntimeError(f"协作目录记录 ({cid}) 缺少整型 updated_at_ms。")
            item["projects"] = parse_project_refs(item, context=f"协作目录记录 ({cid})")
            if cid not in seen_ids:
                seen_ids.add(cid)
                collected.append(item)

        next_before = res["next_before_id"]
        if next_before is None:
            break
        if not isinstance(next_before, str) or not next_before:
            raise RuntimeError(f"协作目录分页游标非法：next_before_id={next_before!r}")
        if not batch:
            raise RuntimeError(
                f"协作目录分页游标异常：空页却返回 next_before_id={next_before!r}。"
            )
        try:
            next_num = parse_directory_id(next_before, "chat")
        except DirectoryIdentityError as exc:
            raise RuntimeError(
                f"协作目录分页游标格式非法：{next_before!r} ({exc})"
            ) from exc
        if prev_cursor_num is not None and next_num >= prev_cursor_num:
            raise RuntimeError(
                f"协作目录分页游标异常：before_id={before_id!r} -> next_before_id={next_before!r} 未严格递减推进。"
            )
        prev_cursor_num = next_num
        before_id = next_before

    return sort_control_groups_for_display(collected)
