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

from multi_agent_mcp.domain.model.delivery import InputEvidence
from multi_agent_mcp.interfaces.desktop.api_client import DesktopApiClient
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

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(plain_label("投递 Outbox 与运行诊断", object_name="PageTitle"))
        top.addStretch(1)

        self._status_filter = QComboBox()
        self._status_filter.addItem("全部状态", "")
        for st in (
            "pending",
            "claimed",
            "retry_wait",
            "delivered",
            "cancelled",
            "dead_letter",
        ):
            self._status_filter.addItem(st, st)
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
                "诊断视图展示三路持久化投递任务（chat_messages / group_invitation / approval_result）、投递时机 (next/later) 与脱敏终止原因。",
                object_name="Muted",
                word_wrap=True,
            )
        )

        self._table = QTableWidget(0, 9)
        self._table.setHorizontalHeaderLabels(
            [
                "Delivery ID",
                "Chat / 审批单号",
                "Target Session",
                "状态",
                "时机",
                "阶段",
                "类型",
                "序号区间",
                "尝试",
            ]
        )
        style_table(self._table)
        configure_table_columns(
            self._table,
            [
                ("interactive", 148),
                ("interactive", 172),
                ("interactive", 148),
                ("contents", None),
                ("contents", None),
                ("contents", None),
                ("interactive", 125),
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

        def _work() -> dict[str, Any]:
            return self._api.list_delivery_tasks(status=st, limit=100)

        def _ok(res: dict[str, Any]) -> None:
            _status_tones = {
                "delivered": "ok",
                "claimed": "info",
                "pending": "warn",
                "retry_wait": "warn",
                "待核实": "warn",
                "dead_letter": "danger",
                "cancelled": "muted",
            }
            prev_row = self._table.currentRow()
            prev_id = (
                str(self._tasks[prev_row].get("delivery_id") or "")
                if 0 <= prev_row < len(self._tasks)
                else ""
            )
            self._tasks = list(res.get("tasks") or [])
            self._table.setRowCount(len(self._tasks))
            restore_row = -1
            for r, t in enumerate(self._tasks):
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
                status = str(t.get("status") or "")
                proof = (t.get("ack_payload") or {}).get("input_evidence")
                if (
                    status == "claimed"
                    and proof == InputEvidence.AWAITING_CONFIRMATION.value
                ):
                    status = "待核实"
                self._table.setItem(
                    r, 3, make_status_item(status, _status_tones.get(status, "muted"))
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
                        str(t.get("dispatch_phase") or "-"),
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
            if self._tasks:
                target_row = restore_row if restore_row >= 0 else 0
                self._table.setCurrentCell(target_row, 0)
            self._on_row_changed(self._table.currentRow(), 0, -1, 0)

        def _err(exc: BaseException) -> None:
            self.diagnostic_view.setPlainText(f"加载失败：{format_client_error(exc)}")

        self._dispatcher.submit(_work, on_success=_ok, on_error=_err)

    def _on_row_changed(self, row: int, _col: int, _pr: int, _pc: int) -> None:
        if 0 <= row < len(self._tasks):
            t = self._tasks[row]
            has_chat = bool(t.get("chat_id"))
            self._btn_reset_cb.setEnabled(has_chat)
            self._btn_reset_cb.setToolTip(
                ""
                if has_chat
                else "审批结果投递 (approval_result) 不属于任何聊天，无群唤醒冷却可重置。"
            )
            payload = {
                "ack_payload": t.get("ack_payload"),
                "approval_request_id": t.get("approval_request_id"),
                "available_at": format_ts_ms(t.get("available_at_ms")),
                "chat_id": t.get("chat_id"),
                "claimed_by_runtime_id": t.get("claimed_by_runtime_id"),
                "delivery_guarantee": t.get("delivery_guarantee"),
                "delivery_id": t.get("delivery_id"),
                "delivery_kind": t.get("delivery_kind"),
                "delivery_timing": t.get("delivery_timing"),
                "diagnostic": t.get("diagnostic"),
                "dispatch_phase": t.get("dispatch_phase"),
                "dispatch_started_at": format_ts_ms(t.get("dispatch_started_at_ms")),
                "frozen_end_sequence": t.get("frozen_end_sequence"),
                "input_uuid": t.get("input_uuid"),
                "status": t.get("status"),
                "updated_at": format_ts_ms(t.get("updated_at_ms")),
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
