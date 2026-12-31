"""Control Plane Approval Center view: Pending / History tabs, live detail fetch, and authoritative pending_count."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PySide6.QtWidgets import (
    QHBoxLayout,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from multi_agent_mcp.interfaces.desktop.api_client import DesktopApiClient
from multi_agent_mcp.interfaces.desktop.dialogs.approval_dialog import (
    ApprovalReviewDialog,
)
from multi_agent_mcp.interfaces.desktop.sse_worker import (
    AsyncTaskDispatcher,
    format_client_error,
)
from multi_agent_mcp.interfaces.desktop.theme import (
    configure_table_columns,
    format_ts_ms,
    make_status_item,
    make_table_item,
    plain_label,
    style_table,
)
from multi_agent_mcp.interfaces.desktop.views.project_state import (
    parse_requested_projects,
)


class ApprovalsView(QWidget):
    """Displays pending and historical autonomous Agent requests (environment, workspace, native import)."""

    def __init__(
        self,
        *,
        api: DesktopApiClient,
        dispatcher: AsyncTaskDispatcher,
        on_pending_count_changed: Callable[[int], None] | None = None,
        on_approval_decided: Callable[[], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._api = api
        self._dispatcher = dispatcher
        self._on_pending_count_changed = on_pending_count_changed
        self._on_approval_decided = on_approval_decided
        self._pending_items: list[dict[str, Any]] = []
        self._history_items: list[dict[str, Any]] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(plain_label("自主申请与一键审批中心", object_name="PageTitle"))
        top.addStretch(1)
        btn_open = QPushButton("查看 / 审阅选中项")
        btn_open.setProperty("variant", "primary")
        btn_open.clicked.connect(self._open_selected)
        top.addWidget(btn_open)
        btn_ref = QPushButton("刷新")
        btn_ref.clicked.connect(self.refresh)
        top.addWidget(btn_ref)
        root.addLayout(top)

        root.addWidget(
            plain_label(
                "Agent 提交的执行环境登记、工作区新增或已有对话接入申请在此等候人工确认。点击条目时实时拉取最新详情与双摘要，未批准前零命令执行。",
                object_name="Muted",
                word_wrap=True,
            )
        )

        self.tabs = QTabWidget()
        self._pending_table = self._build_table()
        self._pending_table.doubleClicked.connect(lambda _idx: self._open_selected())
        self._history_table = self._build_table()
        self._history_table.doubleClicked.connect(lambda _idx: self._open_selected())
        self.tabs.addTab(self._pending_table, "待审批")
        self.tabs.addTab(self._history_table, "全部记录 / 历史")
        root.addWidget(self.tabs, 1)

    @staticmethod
    def _build_table() -> QTableWidget:
        tbl = QTableWidget(0, 7)
        tbl.setHorizontalHeaderLabels(
            [
                "申请单号",
                "类型",
                "目标名称",
                "申请人",
                "状态",
                "提交时间",
                "过期 / 决定时间",
            ]
        )
        style_table(tbl)
        configure_table_columns(
            tbl,
            [
                ("interactive", 155),
                ("interactive", 128),
                ("stretch", None),
                ("interactive", 190),
                ("contents", None),
                ("contents", None),
                ("interactive", 165),
            ],
        )
        return tbl

    def refresh(self) -> None:
        def _work() -> tuple[dict[str, Any], dict[str, Any]]:
            pending = self._api.list_control_approvals(status="pending", limit=100)
            all_rows = self._api.list_control_approvals(limit=100)
            return pending, all_rows

        def _ok(pair: tuple[dict[str, Any], dict[str, Any]]) -> None:
            pend_res, all_res = pair
            self._pending_items = list(pend_res.get("approvals") or [])
            self._history_items = [
                a
                for a in (all_res.get("approvals") or [])
                if a.get("status") != "pending"
            ]
            pcount = int(pend_res.get("pending_count", len(self._pending_items)))
            self.tabs.setTabText(0, f"待审批 ({pcount})" if pcount > 0 else "待审批")
            self._render_table(self._pending_table, self._pending_items)
            self._render_table(self._history_table, self._history_items)
            if self._on_pending_count_changed is not None:
                self._on_pending_count_changed(pcount)

        def _err(exc: BaseException) -> None:
            QMessageBox.warning(self, "加载审批列表失败", format_client_error(exc))

        self._dispatcher.submit(_work, on_success=_ok, on_error=_err)

    @staticmethod
    def _render_table(table: QTableWidget, items: list[dict[str, Any]]) -> None:
        _status_tones = {
            "pending": "warn",
            "approved": "ok",
            "rejected": "danger",
            "expired": "muted",
            "cancelled": "muted",
        }
        table.setRowCount(len(items))
        for r, item in enumerate(items):
            req = item.get("requester") or {}
            req_str = (
                f"{req.get('session_name') or '?'} ({req.get('agent_name') or '?'})"
            )
            ts2 = (
                format_ts_ms(item.get("decided_at_ms"))
                if item.get("decided_at_ms")
                else f"过期: {format_ts_ms(item.get('expires_at_ms'))}"
            )
            rid = str(item.get("request_id") or "")
            table.setItem(r, 0, make_table_item(rid, tooltip=rid, mono=True))
            label = (
                "新增目录并创建会话"
                if (item.get("original_payload") or {}).get("session_creation")
                else "导入已有原生对话"
                if item.get("kind") == "import_conversation"
                else str(item.get("kind") or "")
            )
            table.setItem(r, 1, make_table_item(label, tooltip=label))
            disp = str(item.get("display_name") or "")
            table.setItem(r, 2, make_table_item(disp, tooltip=disp))
            table.setItem(r, 3, make_table_item(req_str, tooltip=req_str))
            st_val = str(item.get("status") or "")
            table.setItem(
                r, 4, make_status_item(st_val, _status_tones.get(st_val, "muted"))
            )
            table.setItem(
                r,
                5,
                make_table_item(format_ts_ms(item.get("created_at_ms")), mono=True),
            )
            table.setItem(r, 6, make_table_item(ts2, tooltip=ts2, mono=True))

    def _selected_request_id(self) -> str | None:
        if self.tabs.currentIndex() == 0:
            row = self._pending_table.currentRow()
            if 0 <= row < len(self._pending_items):
                return str(self._pending_items[row].get("request_id") or "")
        else:
            row = self._history_table.currentRow()
            if 0 <= row < len(self._history_items):
                return str(self._history_items[row].get("request_id") or "")
        return None

    def _open_selected(self) -> None:
        rid = self._selected_request_id()
        if not rid:
            QMessageBox.information(self, "提示", "请先选中一条申请记录。")
            return

        def _work() -> dict[str, Any]:
            detail = self._api.get_control_approval_detail(request_id=rid)
            parse_requested_projects(detail, context=f"审批详情 ({rid})")
            return detail

        def _ok(detail: dict[str, Any]) -> None:
            dlg = ApprovalReviewDialog(
                api=self._api,
                dispatcher=self._dispatcher,
                detail=detail,
                parent=self,
            )
            dlg.exec()
            self.refresh()
            if dlg.decided and self._on_approval_decided is not None:
                self._on_approval_decided()

        self._dispatcher.submit(
            _work,
            on_success=_ok,
            on_error=lambda e: QMessageBox.warning(
                self, "读取申请详情失败", format_client_error(e)
            ),
        )
