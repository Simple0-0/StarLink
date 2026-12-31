"""Delivery Outbox view supporting chat_messages, group_invitation, and chatless approval_result tasks."""

from __future__ import annotations

import json
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from multi_agent_mcp.interfaces.desktop.api_client import DesktopApiClient
from multi_agent_mcp.interfaces.desktop.contracts import DeliveryStatus, DispatchHistory
from multi_agent_mcp.interfaces.desktop.sse_worker import (
    AsyncTaskDispatcher,
    format_client_error,
)
from multi_agent_mcp.interfaces.desktop.theme import (
    apply_mono_style,
    configure_table_columns,
    format_ts_ms,
    make_status_item,
    make_table_item,
    plain_label,
    style_table,
)
from multi_agent_mcp.interfaces.desktop.views.delivery_diagnostics import (
    DeliveryTaskDiagnostics,
    validate_delivery_tasks_response,
)


class OutboxView(QWidget):
    """Displays persistent delivery tasks (including chatless approval_result), disabling group wakeup reset when chat_id is None."""

    def __init__(
        self,
        *,
        api: DesktopApiClient,
        dispatcher: AsyncTaskDispatcher,
        capabilities: dict[str, bool],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._api = api
        self._dispatcher = dispatcher
        self._tasks: list[dict[str, Any]] = []
        self._parsed_tasks: list[DeliveryTaskDiagnostics] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(plain_label("投递 Outbox 与运行诊断", object_name="PageTitle"))
        top.addStretch(1)

        self._status_filter = QComboBox()
        self._status_filter.addItem("全部状态", "")
        for st in DeliveryStatus:
            self._status_filter.addItem(st.value, st.value)
        self._status_filter.currentIndexChanged.connect(self.refresh)
        top.addWidget(self._status_filter)

        self._btn_reset_cb = QPushButton("重置所选群聊唤醒冷却", self)
        self._btn_reset_cb.setEnabled(False)
        self._btn_reset_cb.clicked.connect(self._reset_selected_cb)
        top.addWidget(self._btn_reset_cb)
        self._btn_reset_cb.setVisible(bool(capabilities.get("can_operate_runtime")))

        btn_ref = QPushButton("刷新")
        btn_ref.clicked.connect(self.refresh)
        top.addWidget(btn_ref)
        root.addLayout(top)

        root.addWidget(
            plain_label(
                "展示持久化投递任务、外发历史与结局分类；取消非失败，死信区分未送达、结果未知与证据不足。",
                object_name="Muted",
                word_wrap=True,
            )
        )

        self._table = QTableWidget(0, 10)
        self._table.setHorizontalHeaderLabels(
            [
                "Delivery ID",
                "Chat / 审批单号",
                "Target Session",
                "状态 / 结局",
                "时机",
                "阶段",
                "类型",
                "序号区间",
                "尝试",
                "外发历史",
            ]
        )
        style_table(self._table)
        configure_table_columns(
            self._table,
            [
                ("interactive", 104),
                ("interactive", 118),
                ("interactive", 98),
                ("contents", None),
                ("contents", None),
                ("contents", None),
                ("interactive", 112),
                ("contents", None),
                ("contents", None),
                ("stretch", None),
            ],
        )
        self._table.currentCellChanged.connect(self._on_row_changed)
        root.addWidget(self._table, 2)

        root.addWidget(
            plain_label("结构化脱敏诊断详情（PlainText）：", object_name="Muted")
        )
        self.diagnostic_view = QPlainTextEdit()
        self.diagnostic_view.setReadOnly(True)
        apply_mono_style(self.diagnostic_view, read_only=True)
        self.diagnostic_view.setMaximumHeight(185)
        root.addWidget(self.diagnostic_view, 1)

    def refresh(self) -> None:
        st = str(self._status_filter.currentData() or "") or None

        def _work() -> tuple[list[dict[str, Any]], list[DeliveryTaskDiagnostics]]:
            res = self._api.list_delivery_tasks(status=st, limit=100)
            return validate_delivery_tasks_response(res, context="投递 Outbox")

        def _ok(
            pair: tuple[list[dict[str, Any]], list[DeliveryTaskDiagnostics]],
        ) -> None:
            tasks, parsed = pair
            prev_row = self._table.currentRow()
            prev_id = (
                str(self._tasks[prev_row].get("delivery_id") or "")
                if 0 <= prev_row < len(self._tasks)
                else ""
            )
            self._tasks = tasks
            self._parsed_tasks = parsed
            self._table.setRowCount(len(self._tasks))
            restore_row = -1
            for r, (t, diag) in enumerate(
                zip(self._tasks, self._parsed_tasks, strict=True)
            ):
                did = str(t.get("delivery_id") or "")
                if prev_id and did == prev_id:
                    restore_row = r
                if t.get("from_sequence") is not None:
                    f_end = t.get("frozen_end_sequence")
                    seq = (
                        f"{t.get('from_sequence')}–{t.get('through_sequence')} (页末 {f_end})"
                        if f_end is not None and f_end != t.get("through_sequence")
                        else f"{t.get('from_sequence')}–{t.get('through_sequence')}"
                    )
                else:
                    seq = "-"
                chat_or_req = (
                    str(t["chat_id"])
                    if t.get("chat_id")
                    else (
                        f"审批:{t['approval_request_id']}"
                        if t.get("approval_request_id")
                        else "-"
                    )
                )
                self._table.setItem(r, 0, make_table_item(did, tooltip=did, mono=True))
                self._table.setItem(
                    r, 1, make_table_item(chat_or_req, tooltip=chat_or_req, mono=True)
                )
                target_sid = str(t.get("target_session_id") or "")
                self._table.setItem(
                    r, 2, make_table_item(target_sid, tooltip=target_sid, mono=True)
                )
                self._table.setItem(
                    r,
                    3,
                    make_status_item(
                        diag.status_label,
                        diag.status_tone,
                        tooltip=diag.summary,
                    ),
                )
                self._table.setItem(
                    r,
                    4,
                    make_table_item(
                        str(t.get("delivery_timing") or "next"),
                        align=Qt.AlignmentFlag.AlignCenter,
                    ),
                )
                self._table.setItem(
                    r,
                    5,
                    make_table_item(
                        diag.dispatch_phase.value,
                        align=Qt.AlignmentFlag.AlignCenter,
                    ),
                )
                self._table.setItem(
                    r,
                    6,
                    make_table_item(
                        str(t.get("delivery_kind") or ""),
                        mono=True,
                    ),
                )
                self._table.setItem(
                    r,
                    7,
                    make_table_item(
                        seq, mono=seq != "-", align=Qt.AlignmentFlag.AlignCenter
                    ),
                )
                self._table.setItem(
                    r,
                    8,
                    make_table_item(
                        f"{t.get('attempts')}/{t.get('max_attempts')}",
                        mono=True,
                        align=Qt.AlignmentFlag.AlignCenter,
                    ),
                )
                self._table.setItem(
                    r,
                    9,
                    make_table_item(
                        diag.dispatch_history_label,
                        tooltip=diag.summary,
                        muted=(diag.dispatch_history is DispatchHistory.NONE),
                    ),
                )
            if self._tasks:
                target_row = restore_row if restore_row >= 0 else 0
                self._table.setCurrentCell(target_row, 0)
            self._on_row_changed(self._table.currentRow(), 0, -1, 0)

        def _err(exc: BaseException) -> None:
            self._tasks = []
            self._parsed_tasks = []
            self._table.setRowCount(0)
            self._btn_reset_cb.setEnabled(False)
            self.diagnostic_view.setPlainText(f"加载失败：{format_client_error(exc)}")

        self._dispatcher.submit(_work, on_success=_ok, on_error=_err)

    def _on_row_changed(self, row: int, _col: int, _pr: int, _pc: int) -> None:
        if 0 <= row < len(self._tasks):
            t = self._tasks[row]
            diag = self._parsed_tasks[row] if row < len(self._parsed_tasks) else None
            has_chat = bool(t.get("chat_id"))
            self._btn_reset_cb.setEnabled(has_chat)
            self._btn_reset_cb.setToolTip(
                ""
                if has_chat
                else "审批结果投递 (approval_result) 不属于任何聊天，无群唤醒冷却可重置。"
            )
            payload: dict[str, Any] = {
                "status": diag.status.value if diag else t.get("status"),
                **({"status_summary": diag.summary} if diag is not None else {}),
                "dispatch_history": (
                    diag.dispatch_history.value if diag else t.get("dispatch_history")
                ),
                **(
                    {"dispatch_history_label": diag.dispatch_history_label}
                    if diag is not None
                    else {}
                ),
                "failure_outcome": (
                    diag.failure_outcome if diag else t.get("failure_outcome")
                ),
                **(
                    {"failure_outcome_label": diag.failure_outcome_label}
                    if diag is not None
                    else {}
                ),
                "delivery_id": t.get("delivery_id"),
                "delivery_kind": t.get("delivery_kind"),
                "delivery_timing": t.get("delivery_timing"),
                "dispatch_phase": (
                    diag.dispatch_phase.value if diag else t.get("dispatch_phase")
                ),
                "chat_id": t.get("chat_id"),
                "approval_request_id": t.get("approval_request_id"),
                "frozen_end_sequence": t.get("frozen_end_sequence"),
                "diagnostic": t.get("diagnostic"),
                "ack_payload": t.get("ack_payload"),
                "available_at": format_ts_ms(t.get("available_at_ms")),
                "dispatch_started_at": format_ts_ms(t.get("dispatch_started_at_ms")),
                "updated_at": format_ts_ms(t.get("updated_at_ms")),
                "claimed_by_runtime_id": t.get("claimed_by_runtime_id"),
                "delivery_guarantee": t.get("delivery_guarantee"),
                "input_uuid": t.get("input_uuid"),
            }
            self.diagnostic_view.setPlainText(
                json.dumps(payload, ensure_ascii=False, indent=2)
            )
        else:
            self._btn_reset_cb.setEnabled(False)
            self.diagnostic_view.clear()

    def _reset_selected_cb(self) -> None:
        row = self._table.currentRow()
        if not (0 <= row < len(self._tasks)):
            QMessageBox.information(
                self, "提示", "请先选中一条属于目标群聊的投递记录。"
            )
            return
        cid = self._tasks[row].get("chat_id")
        if not cid:
            return
        cid_str = str(cid)
        self._dispatcher.submit(
            lambda: self._api.reset_group_wakeup_guard(chat_id=cid_str),
            on_success=lambda _r: (
                self.refresh(),
                QMessageBox.information(
                    self, "已重置", f"群聊 {cid_str} 的唤醒限流冷却已重置。"
                ),
            ),
            on_error=lambda e: QMessageBox.warning(
                self, "重置失败", format_client_error(e)
            ),
        )
