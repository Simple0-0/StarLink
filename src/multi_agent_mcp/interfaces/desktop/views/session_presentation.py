"""Single source of truth for AgentSession presentation facts and cursor-validated `/sessions` pagination.

Shared by SessionsView, NativeConversationsView, and NativeContextDrawer so status mappings
and pagination rules are never duplicated across modules.
"""

from __future__ import annotations

from typing import Any

from multi_agent_mcp.domain.model.delivery import ExecutionStatus
from multi_agent_mcp.interfaces.desktop.api_client import DesktopApiClient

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
    page_limit: int = 100,
) -> list[dict[str, Any]]:
    """Fetch complete session directory using live ascending `after_id` pagination.

    - No arbitrary page-count cap (traverses until a short batch `< page_limit`).
    - Explicitly raises `RuntimeError` if server cursor fails to advance on a full page,
      preventing silent truncation or infinite loops.
    """
    if page_limit <= 0:
        raise ValueError("page_limit must be positive")

    collected: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    after_id: str | None = None

    while True:
        res = api.list_sessions(
            active_only=active_only,
            after_id=after_id,
            limit=page_limit,
        )
        batch = list(res.get("sessions") or [])
        if not batch:
            break

        added_in_batch = 0
        last_id: str | None = None
        for item in batch:
            sid = str((item.get("session") or {}).get("id") or "")
            if sid:
                last_id = sid
                if sid not in seen_ids:
                    seen_ids.add(sid)
                    collected.append(item)
                    added_in_batch += 1
            else:
                raise RuntimeError("协作者目录的记录缺少会话 ID，无法继续。")

        if len(batch) < page_limit:
            break

        if not last_id or last_id == after_id or added_in_batch == 0:
            raise RuntimeError(
                f"会话分页游标异常：after_id={after_id!r} 未向前推进，已中止以避免死循环或漏项。"
            )
        after_id = last_id

    return collected
