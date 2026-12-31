"""Single source of truth for AgentSession presentation facts and cursor-validated `/sessions` pagination.

Shared by SessionsView, NativeConversationsView, and NativeContextDrawer so status mappings
and pagination rules are never duplicated across modules.
"""

from __future__ import annotations

from typing import Any

from multi_agent_mcp.interfaces.desktop.api_client import DesktopApiClient
from multi_agent_mcp.interfaces.desktop.contracts import (
    DirectoryIdentityError,
    ExecutionStatus,
    parse_directory_id,
)
from multi_agent_mcp.interfaces.desktop.views.project_state import parse_project_refs

WAKEUP_MODE_LABELS: dict[str, str] = {
    "sdk_driver": "自动接收 · 托管",
    "http_push": "自动接收 · HTTP 回调",
    "pull_only": "主动拉取 (MCP)",
}

WAKEUP_MODE_TONES: dict[str, str] = {
    "sdk_driver": "info",
    "http_push": "info",
    "pull_only": "muted",
}

REACHABILITY_LABELS: dict[str, str] = {
    "pull_connected": "外部接入 · 在线",
    "pull_offline": "外部接入 · 离线",
    "http_push": "HTTP Push",
    "managed_running": "托管 · 已驻留",
    "managed_on_demand": "托管 · 按需唤醒",
}

REACHABILITY_TONES: dict[str, str] = {
    "pull_connected": "ok",
    "managed_running": "ok",
    "managed_on_demand": "info",
    "http_push": "info",
    "pull_offline": "muted",
}

EXECUTION_STATUS_LABELS: dict[str, str] = {
    ExecutionStatus.IDLE.value: "空闲",
    ExecutionStatus.RUNNING.value: "执行中",
    ExecutionStatus.WAITING_APPROVAL.value: "等待审批",
    ExecutionStatus.WAITING_INPUT.value: "等待回答",
    ExecutionStatus.WAITING_INTERACTION.value: "等待交互",
    ExecutionStatus.UNKNOWN.value: "未知",
}

EXECUTION_STATUS_TONES: dict[str, str] = {
    ExecutionStatus.IDLE.value: "ok",
    ExecutionStatus.RUNNING.value: "info",
    ExecutionStatus.WAITING_APPROVAL.value: "warn",
    ExecutionStatus.WAITING_INPUT.value: "warn",
    ExecutionStatus.WAITING_INTERACTION.value: "warn",
    ExecutionStatus.UNKNOWN.value: "muted",
}

DRIVER_KIND_LABELS: dict[str, str] = {
    "claude_code": "Claude Code",
    "antigravity_cli": "Antigravity CLI",
    "codex": "Codex",
    "opencode": "OpenCode",
    "grok_build": "Grok Build CLI",
    "deepseek_harness": "DeepSeek Harness",
}

LIFECYCLE_STATUS_LABELS: dict[str, str] = {
    "active": "活跃",
    "closed": "已关闭",
    "deleting": "删除中",
    "deleted": "已删除",
}


def format_wakeup_mode(wakeup_mode: str | None) -> tuple[str, str]:
    key = str(wakeup_mode or "").strip()
    return WAKEUP_MODE_LABELS.get(
        key, "未配置" if not key else key
    ), WAKEUP_MODE_TONES.get(key, "muted")


def format_reachability(
    reachability: str | None,
    *,
    is_auto_enrolled: bool = False,
    enrollment_identity_kind: str | None = None,
) -> tuple[str, str]:
    key = str(reachability or "").strip()
    label = REACHABILITY_LABELS.get(key, "未知" if not key else key)
    if is_auto_enrolled and enrollment_identity_kind:
        kind_zh = {
            "persistent": "持久",
            "conversation": "原生对话",
            "workspace": "工作区",
            "ephemeral": "临时",
        }.get(str(enrollment_identity_kind), str(enrollment_identity_kind))
        label = f"{label} [{kind_zh}]"
    return label, REACHABILITY_TONES.get(key, "muted")


def format_execution_status(
    exec_status: ExecutionStatus | str | None,
) -> tuple[str, str]:
    key = (
        exec_status.value
        if isinstance(exec_status, ExecutionStatus)
        else str(exec_status or ExecutionStatus.UNKNOWN.value)
    )
    return EXECUTION_STATUS_LABELS.get(key, "未知"), EXECUTION_STATUS_TONES.get(
        key, "muted"
    )


_WAKEUP_COMPACT_LABELS: dict[str, str] = {
    "sdk_driver": "托管接收",
    "http_push": "HTTP回调",
    "pull_only": "主动拉取",
}

_REACHABILITY_COMPACT_LABELS: dict[str, str] = {
    "managed_running": "托管 · 已驻留",
    "managed_on_demand": "托管 · 按需",
    "pull_connected": "外部 · 在线",
    "pull_offline": "外部 · 离线",
    "http_push": "HTTP Push",
}


def compact_session_status(session: dict[str, Any]) -> tuple[str, str, str]:
    """Display receipt mode, connection and activity without inferring one from another."""
    return (
        _WAKEUP_COMPACT_LABELS.get(session.get("wakeup_mode"), "未知"),
        _REACHABILITY_COMPACT_LABELS.get(session.get("reachability"), "未知"),
        format_execution_status(session.get("execution_status"))[0],
    )


def format_driver_kind(driver_kind: str | None) -> str:
    key = str(driver_kind or "").strip()
    if not key or key.lower() == "none":
        return ""
    return DRIVER_KIND_LABELS.get(key, key)


def format_lifecycle_status(status: str | None) -> str:
    key = str(status or "").strip().lower()
    return LIFECYCLE_STATUS_LABELS.get(key, "未知" if not key else str(status))


def fetch_all_sessions(
    api: DesktopApiClient,
    *,
    active_only: bool = False,
    keyword: str | None = None,
    project_scope: str = "all",
    project_id: str | None = None,
    page_limit: int = 200,
) -> list[dict[str, Any]]:
    """Fetch complete session directory using v15 ascending `after_id -> next_after_id` pagination.

    - Strictly requires v15 response keys (`sessions`, `next_after_id`), valid session IDs,
      and mandatory `projects` array (never silently swallows legacy responses).
    - Validates strictly ascending numeric `ses_<pos_int>` cursor progression.
    """
    if page_limit <= 0 or page_limit > 200:
        raise ValueError("page_limit must be in 1..200")

    collected: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    after_id: str | None = None
    prev_cursor_num: int | None = None

    while True:
        res = api.list_sessions(
            active_only=active_only,
            keyword=keyword,
            after_id=after_id,
            project_scope=project_scope,
            project_id=project_id if project_scope == "project" else None,
            limit=page_limit,
        )
        if not isinstance(res, dict) or not isinstance(res.get("sessions"), list):
            raise RuntimeError("协作者目录响应格式非法：缺少 sessions 列表。")
        if "next_after_id" not in res:
            raise RuntimeError(
                "协作者目录响应缺少 next_after_id 字段（疑似不兼容旧协议）。"
            )

        batch = res["sessions"]
        for item in batch:
            if not isinstance(item, dict):
                raise RuntimeError("协作者目录包含非对象记录。")
            sref = item.get("session")
            if not isinstance(sref, dict) or not isinstance(sref.get("id"), str):
                raise RuntimeError("协作者目录的记录缺少会话 ID，无法继续。")
            sid = sref["id"]
            try:
                parse_directory_id(sid, "session")
            except DirectoryIdentityError as exc:
                raise RuntimeError(
                    f"协作者目录记录 session.id 格式非法：{sid!r}"
                ) from exc
            item["projects"] = parse_project_refs(
                item, context=f"协作者目录记录 ({sid})"
            )
            if sid not in seen_ids:
                seen_ids.add(sid)
                collected.append(item)

        next_after = res["next_after_id"]
        if next_after is None:
            break
        if not isinstance(next_after, str) or not next_after:
            raise RuntimeError(f"会话分页游标非法：next_after_id={next_after!r}")
        if not batch:
            raise RuntimeError(
                f"会话分页游标异常：空页却返回 next_after_id={next_after!r}。"
            )
        try:
            next_num = parse_directory_id(next_after, "session")
        except DirectoryIdentityError as exc:
            raise RuntimeError(f"会话分页游标格式非法：{next_after!r} ({exc})") from exc
        if prev_cursor_num is not None and next_num <= prev_cursor_num:
            raise RuntimeError(
                f"会话分页游标异常：after_id={after_id!r} -> next_after_id={next_after!r} 未严格递增推进，已中止以避免死循环或漏项。"
            )
        prev_cursor_num = next_num
        after_id = next_after

    return collected
