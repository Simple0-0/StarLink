"""Step-by-step read-only runtime Probe diagnostics dialog."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QPushButton,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from multi_agent_mcp.interfaces.desktop.api_client import DesktopApiClient
from multi_agent_mcp.interfaces.desktop.sse_worker import (
    AsyncTaskDispatcher,
    format_client_error,
)
from multi_agent_mcp.interfaces.desktop.theme import (
    configure_table_columns,
    make_status_item,
    make_table_item,
    plain_label,
    style_table,
)


class ProbeAgentDialog(QDialog):
    """Executes POST /api/v1/agents/{id}/probe asynchronously and displays every diagnostic step in PlainText."""

    def __init__(
        self,
        *,
        api: DesktopApiClient,
        dispatcher: AsyncTaskDispatcher,
        agent_id: str,
        agent_name: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._api = api
        self._dispatcher = dispatcher
        self._agent_id = agent_id
        self.setWindowTitle(f"连通性探测 · {agent_name}")
        self.setMinimumSize(680, 420)

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 18, 18, 18)
        root.setSpacing(10)
        header_row = QHBoxLayout()
        header_row.setSpacing(10)
        title_lbl = plain_label(
            f"{agent_name} ({agent_id})", object_name="PageTitle", word_wrap=True
        )
        header_row.addWidget(title_lbl, 1)
        self._status_pill = plain_label("正在探测...", object_name="StatusPillInfo")
        header_row.addWidget(self._status_pill, 0, Qt.AlignmentFlag.AlignTop)
        root.addLayout(header_row)

        self._summary_lbl = plain_label(
            "仅执行无副作用只读诊断：不创建聊天、不调用大模型、不签发正式票据。",
            object_name="Muted",
            word_wrap=True,
        )
        root.addWidget(self._summary_lbl)

        self._table = QTableWidget(0, 3)
        self._table.setHorizontalHeaderLabels(["诊断步骤", "结果", "详细信息"])
        style_table(self._table)
        configure_table_columns(
            self._table,
            [
                ("contents", None),
                ("contents", None),
                ("stretch", None),
            ],
        )
        self._table.setWordWrap(True)
        root.addWidget(self._table, 1)

        btns = QHBoxLayout()
        self._btn_retry = QPushButton("重新探测")
        self._btn_retry.clicked.connect(self._run_probe)
        btns.addWidget(self._btn_retry)
        btns.addStretch(1)
        btn_close = QPushButton("关闭")
        btn_close.clicked.connect(self.accept)
        btns.addWidget(btn_close)
        root.addLayout(btns)

        self._run_probe()

    def _run_probe(self) -> None:
        self._btn_retry.setEnabled(False)
        self._status_pill.setObjectName("StatusPillInfo")
        self._status_pill.setText("探测中...")
        self._status_pill.style().polish(self._status_pill)
        self._table.setRowCount(0)

        def _work() -> dict[str, Any]:
            return self._api.probe_agent(agent_id=self._agent_id)

        def _ok(res: dict[str, Any]) -> None:
            self._btn_retry.setEnabled(True)
            reachable = bool(res.get("reachable"))
            mode = str(res.get("probe_mode") or "")
            summary = str(res.get("summary") or "")
            self._status_pill.setObjectName(
                "StatusPillOk" if reachable else "StatusPillWarn"
            )
            self._status_pill.setText(
                f"通过 ({mode})" if reachable else f"未通过 ({mode})"
            )
            self._status_pill.style().polish(self._status_pill)
            self._summary_lbl.setText(summary)

            checks = res.get("checks") or []
            self._table.setRowCount(len(checks))
            for row, chk in enumerate(checks):
                step_txt = str(chk.get("step") or "")
                passed = bool(chk.get("ok"))
                detail_txt = str(chk.get("detail") or "")
                self._table.setItem(row, 0, make_table_item(step_txt, mono=True))
                self._table.setItem(
                    row,
                    1,
                    make_status_item(
                        "通过" if passed else "失败", "ok" if passed else "danger"
                    ),
                )
                self._table.setItem(
                    row, 2, make_table_item(detail_txt, tooltip=detail_txt)
                )
            self._table.resizeRowsToContents()

        def _err(exc: BaseException) -> None:
            self._btn_retry.setEnabled(True)
            self._status_pill.setObjectName("StatusPillWarn")
            self._status_pill.setText("探测失败")
            self._status_pill.style().polish(self._status_pill)
            self._summary_lbl.setText(format_client_error(exc))

        self._dispatcher.submit(_work, on_success=_ok, on_error=_err)
