"""Control-Plane decoders and display formatters for member watermarks and delivery tasks.

Reuses domain delivery enums (`DeliveryStatus`, `DispatchHistory`, `DispatchPhase`) and
`DispatchHistory.failure_outcome_for` to strictly validate API payloads without fallbacks.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from multi_agent_mcp.interfaces.desktop.contracts import (
    DeliveryStatus,
    DispatchHistory,
    DispatchPhase,
    InputEvidence,
)

DeliveryMode = Literal["active_fetch", "auto_receive"]

DELIVERY_MODE_LABELS: dict[DeliveryMode | None, str] = {
    "active_fetch": "主动获取",
    "auto_receive": "自动接收",
    None: "接收方式不可判",
}

DISPATCH_HISTORY_LABELS: dict[DispatchHistory, str] = {
    DispatchHistory.NONE: "从未登记外发意图",
    DispatchHistory.INTENT_RECORDED: "曾登记外发意图",
    DispatchHistory.UNKNOWN: "历史证据不足",
}

FAILURE_OUTCOME_LABELS: dict[str, str] = {
    "not_delivered": "明确未送达",
    "outcome_unknown": "结果未知",
    "evidence_insufficient": "历史证据不足",
}


def _require_non_neg_int(mapping: dict[str, Any], key: str, *, context: str) -> int:
    if key not in mapping:
        raise RuntimeError(f"{context}缺少必填字段 {key}。")
    val = mapping[key]
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise RuntimeError(f"{context}字段 {key} 必须为非负整数：{val!r}")
    return val


@dataclass(frozen=True)
class MemberDeliveryFacts:
    """Strictly decoded member watermark and delivery mode facts."""

    read_through_sequence: int
    delivered_through_sequence: int
    latest_delivered_sequence: int | None
    unread_count: int
    delivery_mode: DeliveryMode | None

    @property
    def delivery_mode_label(self) -> str:
        return DELIVERY_MODE_LABELS[self.delivery_mode]

    @property
    def has_confirmed_gap(self) -> bool:
        return (
            self.latest_delivered_sequence is not None
            and self.latest_delivered_sequence > self.delivered_through_sequence
        )


def parse_group_member_delivery(
    member: dict[str, Any], *, context: str = "成员记录"
) -> MemberDeliveryFacts:
    """Strictly decode a single `GET /api/v1/control/groups/{chat_id}` `members[]` entry."""
    if not isinstance(member, dict):
        raise RuntimeError(f"{context}必须为 JSON 对象。")
    if "notified_scan_sequence" in member:
        raise RuntimeError(f"{context}包含已移除字段 notified_scan_sequence。")

    read_seq = _require_non_neg_int(member, "read_through_sequence", context=context)
    deliv_seq = _require_non_neg_int(
        member, "delivered_through_sequence", context=context
    )
    unread_cnt = _require_non_neg_int(member, "unread_count", context=context)

    if "latest_delivered_sequence" not in member:
        raise RuntimeError(f"{context}缺少必填字段 latest_delivered_sequence。")
    raw_latest = member["latest_delivered_sequence"]
    if raw_latest is None:
        latest_seq: int | None = None
    elif (
        isinstance(raw_latest, bool)
        or not isinstance(raw_latest, int)
        or raw_latest < 0
    ):
        raise RuntimeError(
            f"{context}字段 latest_delivered_sequence 必须为非负整数或 null：{raw_latest!r}"
        )
    else:
        latest_seq = raw_latest

    if "delivery_mode" not in member:
        raise RuntimeError(f"{context}缺少必填字段 delivery_mode。")
    raw_mode = member["delivery_mode"]
    if raw_mode is None:
        mode: DeliveryMode | None = None
    elif isinstance(raw_mode, str) and raw_mode in ("active_fetch", "auto_receive"):
        mode = raw_mode  # type: ignore[assignment]
    else:
        raise RuntimeError(f"{context}字段 delivery_mode 非法：{raw_mode!r}")

    return MemberDeliveryFacts(
        read_through_sequence=read_seq,
        delivered_through_sequence=deliv_seq,
        latest_delivered_sequence=latest_seq,
        unread_count=unread_cnt,
        delivery_mode=mode,
    )


def validate_control_group_detail_members(
    detail: dict[str, Any], *, context: str = "会话详情"
) -> list[MemberDeliveryFacts]:
    """Validate all `members[]` items in `GET /api/v1/control/groups/{chat_id}`."""
    if not isinstance(detail, dict) or "members" not in detail:
        raise RuntimeError(f"{context}缺少必填字段 members。")
    raw_members = detail["members"]
    if not isinstance(raw_members, list):
        raise RuntimeError(f"{context}字段 members 必须为列表。")
    results: list[MemberDeliveryFacts] = []
    for idx, m in enumerate(raw_members):
        mid = (
            str((m.get("member") or {}).get("id") or f"#{idx}")
            if isinstance(m, dict)
            else f"#{idx}"
        )
        results.append(parse_group_member_delivery(m, context=f"{context}成员 ({mid})"))
    return results


@dataclass(frozen=True)
class DeliveryTaskDiagnostics:
    """Strictly decoded delivery task status, phase, dispatch history, and failure outcome."""

    status: DeliveryStatus
    dispatch_history: DispatchHistory
    failure_outcome: str | None
    dispatch_phase: DispatchPhase
    awaiting_confirmation: bool
    status_label: str
    status_tone: str
    dispatch_history_label: str
    failure_outcome_label: str | None
    summary: str


def _parse_required_enum(
    mapping: dict[str, Any], key: str, enum_cls: type[Any], *, context: str
) -> Any:
    if key not in mapping:
        raise RuntimeError(f"{context}缺少必填字段 {key}。")
    raw = mapping[key]
    if not isinstance(raw, str):
        raise RuntimeError(f"{context}字段 {key} 非法：{raw!r}")
    try:
        return enum_cls(raw)
    except ValueError as exc:
        raise RuntimeError(f"{context}字段 {key} 非法：{raw!r}") from exc


def parse_delivery_task(
    task: dict[str, Any], *, context: str = "投递任务"
) -> DeliveryTaskDiagnostics:
    """Strictly decode a single `GET /api/v1/delivery/tasks` `tasks[]` entry."""
    if not isinstance(task, dict):
        raise RuntimeError(f"{context}必须为 JSON 对象。")

    status: DeliveryStatus = _parse_required_enum(
        task, "status", DeliveryStatus, context=context
    )
    dispatch_history: DispatchHistory = _parse_required_enum(
        task, "dispatch_history", DispatchHistory, context=context
    )
    dispatch_phase: DispatchPhase = _parse_required_enum(
        task, "dispatch_phase", DispatchPhase, context=context
    )

    if "failure_outcome" not in task:
        raise RuntimeError(f"{context}缺少必填字段 failure_outcome。")
    failure_outcome = task["failure_outcome"]
    expected_outcome = dispatch_history.failure_outcome_for(status)
    if expected_outcome is None:
        if failure_outcome is not None:
            raise RuntimeError(
                f"{context}非死信状态 ({status.value}) 的 failure_outcome 必须为 null，实际={failure_outcome!r}。"
            )
    elif failure_outcome != expected_outcome:
        raise RuntimeError(
            f"{context}死信结局与外发历史矛盾：dispatch_history={dispatch_history.value!r} "
            f"预期 failure_outcome={expected_outcome!r}，实际={failure_outcome!r}。"
        )

    if (
        status is DeliveryStatus.DELIVERED
        or dispatch_phase is not DispatchPhase.NOT_STARTED
    ) and dispatch_history is not DispatchHistory.INTENT_RECORDED:
        raise RuntimeError(
            f"{context}状态 ({status.value}) 或阶段 ({dispatch_phase.value}) 要求 "
            f"dispatch_history 为 intent_recorded，实际={dispatch_history.value!r}。"
        )

    ack_payload = task.get("ack_payload")
    if ack_payload is not None and not isinstance(ack_payload, dict):
        raise RuntimeError(f"{context}字段 ack_payload 必须为对象或 null。")
    proof = ack_payload.get("input_evidence") if isinstance(ack_payload, dict) else None
    awaiting = (
        status is DeliveryStatus.CLAIMED
        and proof == InputEvidence.AWAITING_CONFIRMATION.value
    )

    dh_label = DISPATCH_HISTORY_LABELS[dispatch_history]
    fo_label = (
        FAILURE_OUTCOME_LABELS[failure_outcome]
        if isinstance(failure_outcome, str)
        else None
    )

    if status is DeliveryStatus.DELIVERED:
        st_label, st_tone = "已确认送达", "ok"
        summary = "已确认送达；执行结果见 ack_payload.turn_outcome。"
    elif awaiting:
        st_label, st_tone = "待核实", "warn"
        summary = "已登记外发意图，待核实目标输入确认。"
    elif status is DeliveryStatus.CLAIMED:
        st_label, st_tone = "处理中 (claimed)", "info"
        summary = (
            "处理中；曾登记外发意图，不可断言从未发送。"
            if dispatch_history is DispatchHistory.INTENT_RECORDED
            else "处理中；历史外发证据不足，不可断言从未发送。"
            if dispatch_history is DispatchHistory.UNKNOWN
            else "处理中；尚未登记外发意图。"
        )
    elif status is DeliveryStatus.PENDING:
        st_label, st_tone = "待投递", "warn"
        summary = (
            "待投递；曾登记外发意图，不可断言从未发送。"
            if dispatch_history is DispatchHistory.INTENT_RECORDED
            else "待投递；历史外发证据不足，不可断言从未发送。"
            if dispatch_history is DispatchHistory.UNKNOWN
            else "待投递；尚未登记外发意图。"
        )
    elif status is DeliveryStatus.RETRY_WAIT:
        st_label, st_tone = "等待重试", "warn"
        summary = (
            "等待重试；曾登记外发意图，不可断言从未发送。"
            if dispatch_history is DispatchHistory.INTENT_RECORDED
            else "等待重试；历史外发证据不足，不可断言从未发送。"
            if dispatch_history is DispatchHistory.UNKNOWN
            else "等待重试；尚未登记外发意图。"
        )
    elif status is DeliveryStatus.CANCELLED:
        st_tone = "muted"
        if dispatch_history is DispatchHistory.INTENT_RECORDED:
            st_label = "已取消 · 曾登记外发"
            summary = "已取消（非投递失败）；曾登记外发意图，无法确认先前外发结果，不可断言从未发送。"
        elif dispatch_history is DispatchHistory.UNKNOWN:
            st_label = "已取消 · 历史证据不足"
            summary = "已取消（非投递失败）；历史外发证据不足，不可断言从未发送。"
        else:
            st_label = "已取消（未外发）"
            summary = "已取消（非投递失败）；全程未登记外发意图。"
    else:
        assert failure_outcome is not None
        if failure_outcome == "not_delivered":
            st_label, st_tone = "死信 · 明确未送达", "danger"
            summary = "已入死信；未登记外发意图，明确未送达。"
        elif failure_outcome == "outcome_unknown":
            st_label, st_tone = "死信 · 结果未知", "warn"
            summary = "已入死信；曾登记外发意图但未获确认，结果未知。"
        else:
            st_label, st_tone = "死信 · 历史证据不足", "warn"
            summary = "已入死信；历史外发证据不足，无法判断是否发出。"

    return DeliveryTaskDiagnostics(
        status=status,
        dispatch_history=dispatch_history,
        failure_outcome=failure_outcome,
        dispatch_phase=dispatch_phase,
        awaiting_confirmation=awaiting,
        status_label=st_label,
        status_tone=st_tone,
        dispatch_history_label=dh_label,
        failure_outcome_label=fo_label,
        summary=summary,
    )


def validate_delivery_tasks_response(
    payload: dict[str, Any], *, context: str = "投递任务列表"
) -> tuple[list[dict[str, Any]], list[DeliveryTaskDiagnostics]]:
    """Validate `GET /api/v1/delivery/tasks` response strictly per contract."""
    if not isinstance(payload, dict) or "tasks" not in payload:
        raise RuntimeError(f"{context}缺少必填字段 tasks。")
    raw_tasks = payload["tasks"]
    if not isinstance(raw_tasks, list):
        raise RuntimeError(f"{context}字段 tasks 必须为列表。")
    tasks: list[dict[str, Any]] = []
    parsed: list[DeliveryTaskDiagnostics] = []
    for idx, t in enumerate(raw_tasks):
        did = (
            str(t.get("delivery_id") or f"#{idx}") if isinstance(t, dict) else f"#{idx}"
        )
        diag = parse_delivery_task(t, context=f"{context}任务 ({did})")
        tasks.append(t)
        parsed.append(diag)
    return tasks, parsed
