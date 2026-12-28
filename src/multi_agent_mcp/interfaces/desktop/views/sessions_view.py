"""AgentSession directory with 7-column V2 table, three independent status dimensions, detail card, and NativeSpace deep-link."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QHideEvent, QResizeEvent, QShowEvent
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from multi_agent_mcp.domain.model.delivery import ExecutionStatus
from multi_agent_mcp.interfaces.desktop.api_client import (
    DesktopApiClient,
    generate_operation_id,
)
from multi_agent_mcp.interfaces.desktop.dialogs.driver_options_widget import (
    format_session_runtime_summary,
)
from multi_agent_mcp.interfaces.desktop.dialogs.resume_recovery_dialog import (
    ResumeRecoveryDialog,
)
from multi_agent_mcp.interfaces.desktop.dialogs.session_dialog import (
    ImportConversationsDialog,
    QuickSwitchModelModeDialog,
    SessionFormDialog,
)
from multi_agent_mcp.interfaces.desktop.dialogs.ticket_dialog import (
    IssueTicketDialog,
    TicketRevealDialog,
)
from multi_agent_mcp.interfaces.desktop.sse_worker import (
    AsyncTaskDispatcher,
    format_client_error,
)
from multi_agent_mcp.interfaces.desktop.theme import (
    FlowLayout,
    make_status_item,
    make_table_item,
    plain_label,
    style_table,
)
from multi_agent_mcp.interfaces.desktop.views.session_presentation import (
    EXECUTION_STATUS_LABELS,
    compact_session_status,
    fetch_all_sessions,
    format_execution_status,
    format_lifecycle_status,
    format_reachability,
    format_wakeup_mode,
)

EXECUTION_STATUS_COL = 3

_INTERACTION_KIND_SHORT: dict[str, str] = {
    "permission": "授权",
    "user_input": "提问",
}


def _format_runtime_interaction_cell(ri: dict[str, Any]) -> tuple[str, str, str | None]:
    """Return `(short_label, full_tooltip, status_tone_or_none)` sized for 980px 150% DPI."""
    pending = int(ri.get("pending_count", 0))
    static_kinds = [str(x) for x in (ri.get("static_interaction_kinds") or [])]
    active_kinds = [str(x) for x in (ri.get("active_interaction_kinds") or [])]

    def _zh_join(kinds: list[str]) -> str:
        return "/".join(_INTERACTION_KIND_SHORT.get(k, k) for k in kinds)

    if pending > 0:
        return f"待答 {pending}", f"当前有 {pending} 条待处理原生交互", "warn"
    if ri.get("runtime_active"):
        if active_kinds:
            return (
                f"激活·{_zh_join(active_kinds)}",
                "已激活原生交互：" + ", ".join(active_kinds),
                None,
            )
        return "已驻留", "已驻留（当前无活跃交互通道）", None
    if static_kinds:
        return (
            _zh_join(static_kinds),
            "支持原生交互：" + ", ".join(static_kinds),
            None,
        )
    return "-", "不支持原生交互", None


class SessionsView(QWidget):
    """Manages AgentSession principals with 3 independent status facts (wakeup_mode / reachability / execution_status) and technical detail card."""

    def __init__(
        self,
        *,
        api: DesktopApiClient,
        dispatcher: AsyncTaskDispatcher,
        capabilities: dict[str, bool],
        mcp_url: str = "http://127.0.0.1:8765/mcp/",
        on_open_native_conversation: Callable[[str], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._api = api
        self._dispatcher = dispatcher
        self._caps = capabilities
        self._mcp_url = mcp_url
        self._on_open_native = on_open_native_conversation
        self._sessions: list[dict[str, Any]] = []
        self._agents: list[dict[str, Any]] = []
        self._pending_select_id: str | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(plain_label("协作者会话管理", object_name="PageTitle"))
        top.addStretch(1)

        self._btn_create = QPushButton("+ 创建会话", self)
        self._btn_create.setProperty("variant", "primary")
        self._btn_create.clicked.connect(self._create_session)
        top.addWidget(self._btn_create)
        self._btn_create.setVisible(bool(capabilities.get("can_manage_sessions")))

        self._btn_import = QPushButton("扫描并导入对话", self)
        self._btn_import.clicked.connect(self._import_conversation)
        top.addWidget(self._btn_import)
        self._btn_import.setVisible(bool(capabilities.get("can_inspect_conversations")))

        self._btn_connect = QPushButton("连接原生服务", self)
        self._btn_connect.clicked.connect(self._connect_native)
        top.addWidget(self._btn_connect)
        self._btn_connect.setVisible(bool(capabilities.get("can_operate_runtime")))

        btn_ref = QPushButton("刷新", self)
        btn_ref.clicked.connect(self.refresh)
        top.addWidget(btn_ref)
        root.addLayout(top)

        self._actions_bar = QWidget(self)
        actions = FlowLayout(self._actions_bar, margin=0, h_spacing=8, v_spacing=6)
        actions.addWidget(plain_label("选中项操作：", object_name="Muted"))

        self._btn_issue_ticket = QPushButton("签发手工票据", self._actions_bar)
        self._btn_issue_ticket.clicked.connect(self._issue_ticket_for_selected)
        actions.addWidget(self._btn_issue_ticket)
        self._btn_issue_ticket.setVisible(bool(capabilities.get("can_manage_tickets")))

        self._btn_switch_model = QPushButton("模型 / 模式", self._actions_bar)
        self._btn_switch_model.clicked.connect(self._switch_model_mode_selected)
        actions.addWidget(self._btn_switch_model)
        self._btn_switch_model.setVisible(bool(capabilities.get("can_manage_sessions")))

        self._btn_edit = QPushButton("编辑 / 工作区", self._actions_bar)
        self._btn_edit.clicked.connect(self._edit_selected)
        actions.addWidget(self._btn_edit)
        self._btn_edit.setVisible(bool(capabilities.get("can_manage_sessions")))

        self._btn_probe_ws = QPushButton("探测工作目录", self._actions_bar)
        self._btn_probe_ws.clicked.connect(self._probe_selected_workspace)
        actions.addWidget(self._btn_probe_ws)
        self._btn_probe_ws.setVisible(bool(capabilities.get("can_operate_runtime")))

        self._btn_open_native = QPushButton("打开原生对话 ↗", self._actions_bar)
        self._btn_open_native.setProperty("variant", "native_subtle")
        self._btn_open_native.clicked.connect(self._open_native_conversation)
        actions.addWidget(self._btn_open_native)
        self._btn_open_native.setVisible(
            bool(capabilities.get("can_inspect_private_history"))
        )

        self._btn_reset_resume = QPushButton("关联 / 重置续接凭证", self._actions_bar)
        self._btn_reset_resume.clicked.connect(self._reset_resume_secret_selected)
        actions.addWidget(self._btn_reset_resume)
        self._btn_reset_resume.setVisible(
            bool(capabilities.get("can_recover_session_identity"))
        )

        self._btn_close = QPushButton("关闭会话", self._actions_bar)
        self._btn_close.clicked.connect(self._close_selected)
        actions.addWidget(self._btn_close)
        self._btn_close.setVisible(bool(capabilities.get("can_manage_sessions")))

        self._btn_delete = QPushButton("删除会话", self._actions_bar)
        self._btn_delete.setProperty("variant", "danger")
        self._btn_delete.clicked.connect(self._delete_selected)
        actions.addWidget(self._btn_delete)
        self._btn_delete.setVisible(bool(capabilities.get("can_manage_sessions")))
        root.addWidget(self._actions_bar)

        # V2 7-column main table: dedicated responsive column sizing for 980-1360px at 100%-150% DPI
        self._table = QTableWidget(0, 7)
        self._table.setHorizontalHeaderLabels(
            [
                "协作者会话",
                "接收方式",
                "连接状态",
                "执行状态",
                "执行环境",
                "模型 / 模式",
                "运行交互",
            ]
        )
        style_table(self._table)
        self._table.setWordWrap(True)
        self._table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self._table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        row_h = max(48, self._table.fontMetrics().lineSpacing() * 2 + 14)
        self._table.verticalHeader().setDefaultSectionSize(row_h)
        header = self._table.horizontalHeader()
        header.setMinimumSectionSize(52)
        header.setStretchLastSection(False)
        for col in range(7):
            header.setSectionResizeMode(
                col,
                QHeaderView.ResizeMode.Stretch
                if col == 5
                else QHeaderView.ResizeMode.Interactive,
            )
        self._sync_table_column_widths()
        self._table.currentCellChanged.connect(self._on_row_changed)
        root.addWidget(self._table, 1)

        # Bottom Technical Detail Card for selected session
        self._detail_card = QFrame()
        self._detail_card.setObjectName("CardMuted")
        dc_lay = QVBoxLayout(self._detail_card)
        dc_lay.setContentsMargins(12, 10, 12, 10)
        dc_lay.setSpacing(4)

        dc_hdr = QHBoxLayout()
        dc_hdr.setSpacing(8)
        self._detail_title_lbl = plain_label(
            "选中会话技术详情", object_name="SectionTitle"
        )
        dc_hdr.addWidget(self._detail_title_lbl, 1)
        self._detail_status_pill = plain_label("", object_name="StatusPillMuted")
        self._detail_status_pill.setVisible(False)
        dc_hdr.addWidget(self._detail_status_pill)
        dc_lay.addLayout(dc_hdr)

        self._detail_meta_lbl = plain_label(
            "在上方列表选中一个协作者会话，以查看 Session ID、外部原生对话 ID、工作目录、公开策略与职责说明。",
            object_name="Muted",
            word_wrap=True,
            selectable=True,
        )
        dc_lay.addWidget(self._detail_meta_lbl)
        root.addWidget(self._detail_card)

        self._loading = False
        self._refresh_requested = False
        self._status_timer = QTimer(self)
        self._status_timer.setInterval(4000)
        self._status_timer.timeout.connect(self._poll_status)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._sync_table_column_widths()
        self._status_timer.start()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._sync_table_column_widths()

    def _sync_table_column_widths(self) -> None:
        """Keep all 7 columns strictly within the viewport width across 980px-1360px & 100%-150% DPI."""
        vp_w = self._table.viewport().width()
        if vp_w <= 0:
            vp_w = max(720, self.width() - 32)
        if vp_w <= 820:
            # Compact 980x620 (incl. 150% DPI where viewport ~762px): fixed sum 586px, col 5 stretches ~176px
            fixed = {0: 152, 1: 80, 2: 102, 3: 72, 4: 96, 6: 84}
        else:
            fixed = {0: 176, 1: 92, 2: 118, 3: 80, 4: 116, 6: 96}
        # Scale down gently if viewport is even narrower so sum + col5 never overflows
        fixed_sum = sum(fixed.values())
        min_model_w = 120
        if fixed_sum + min_model_w > vp_w and fixed_sum > 0:
            ratio = max(0.7, (vp_w - min_model_w) / float(fixed_sum))
            fixed = {c: max(54, int(w * ratio)) for c, w in fixed.items()}
        for col, width in fixed.items():
            self._table.setColumnWidth(col, width)

    def hideEvent(self, event: QHideEvent) -> None:
        self._status_timer.stop()
        super().hideEvent(event)

    def select_session_by_id(self, session_id: str) -> bool:
        self._pending_select_id = session_id
        for idx, s in enumerate(self._sessions):
            if str((s.get("session") or {}).get("id") or "") == session_id:
                self._table.setCurrentCell(idx, 0)
                self._pending_select_id = None
                return True
        return False

    def _poll_status(self) -> None:
        if self.isVisible() and not self._loading:
            self._load(background=True)

    def refresh(self) -> None:
        if self._loading:
            self._refresh_requested = True
            return
        self._load(background=False)

    def _load(self, *, background: bool) -> None:
        self._loading = True

        def _finish() -> bool:
            self._loading = False
            if self._refresh_requested:
                self._refresh_requested = False
                self.refresh()
                return False
            return True

        def _work() -> tuple[dict[str, Any], list[dict[str, Any]]]:
            collected = fetch_all_sessions(self._api, active_only=False, page_limit=100)
            ags: list[dict[str, Any]] = []
            if not background and self._caps.get("can_list_agents"):
                ags = list(
                    self._api.list_agents(include_disabled=True).get("agents") or []
                )
            return {"sessions": collected}, ags

        def _ok(pair: tuple[dict[str, Any], list[dict[str, Any]]]) -> None:
            if not _finish():
                return
            selected = self._pending_select_id or (
                (self._selected() or {}).get("session") or {}
            ).get("id")
            sess_res, ags = pair
            self._sessions = list(sess_res.get("sessions") or [])
            if not background:
                self._agents = ags

            current = -1
            self._table.setRowCount(len(self._sessions))
            for r, s in enumerate(self._sessions):
                sref = s.get("session") or {}
                aref = s.get("agent") or {}
                sid_txt = str(sref.get("id") or "")
                sname = str(sref.get("name") or "")
                if selected and selected == sid_txt:
                    current = r

                # Col 0: Session Name + ID (always distinguishes duplicate names right in the table)
                closed_tag = " [已关闭]" if s.get("status") == "closed" else ""
                disp_cell = (
                    f"{sname}{closed_tag}\n{sid_txt}"
                    if sid_txt
                    else f"{sname}{closed_tag}"
                )
                self._table.setItem(
                    r,
                    0,
                    make_table_item(
                        disp_cell,
                        tooltip=f"{sname}\nSession ID: {sid_txt}",
                    ),
                )

                # Col 1: Wakeup mode (接收方式) — compact Chinese label + full tooltip
                wmode_raw = str(s.get("wakeup_mode") or "").strip()
                full_w_lbl, w_tone = format_wakeup_mode(wmode_raw)
                short_w_lbl, short_reach_txt, _ = compact_session_status(s)
                self._table.setItem(
                    r,
                    1,
                    make_status_item(short_w_lbl, w_tone, tooltip=full_w_lbl),
                )

                # Col 2: Reachability (连接状态) — compact Chinese label + full tooltip (NO guessed native port)
                reach_raw = str(s.get("reachability") or "").strip()
                full_reach_txt, reach_tone = format_reachability(
                    reach_raw,
                    is_auto_enrolled=bool(s.get("is_auto_enrolled")),
                    enrollment_identity_kind=s.get("enrollment_identity_kind"),
                )
                self._table.setItem(
                    r,
                    2,
                    make_status_item(
                        short_reach_txt,
                        reach_tone,
                        tooltip=full_reach_txt,
                        align=Qt.AlignmentFlag.AlignLeft
                        | Qt.AlignmentFlag.AlignVCenter,
                    ),
                )

                # Col 3: Execution status (执行状态) — independent fact #3
                exec_lbl, exec_tone = format_execution_status(s.get("execution_status"))
                self._table.setItem(
                    r,
                    EXECUTION_STATUS_COL,
                    make_status_item(exec_lbl, exec_tone),
                )

                # Col 4: RegisteredAgent
                env_txt = str(
                    aref.get("name") or aref.get("id") or s.get("agent_id") or "-"
                )
                self._table.setItem(r, 4, make_table_item(env_txt, tooltip=env_txt))

                # Col 5: Model / Mode
                rt_summary = format_session_runtime_summary(
                    s.get("driver_kind"),
                    s.get("model"),
                    s.get("runtime_config"),
                )
                self._table.setItem(
                    r, 5, make_table_item(rt_summary, tooltip=rt_summary)
                )

                # Col 6: Runtime interaction summary (compact Chinese text, full detail in tooltip)
                ri = s.get("runtime_interaction") or {}
                ri_short, ri_tip, ri_tone = _format_runtime_interaction_cell(ri)
                if ri_tone is not None:
                    ri_item = make_status_item(ri_short, ri_tone, tooltip=ri_tip)
                elif ri_short == "-":
                    ri_item = make_table_item(
                        "-",
                        tooltip=ri_tip,
                        align=Qt.AlignmentFlag.AlignCenter,
                        muted=True,
                    )
                else:
                    ri_item = make_table_item(
                        ri_short,
                        tooltip=ri_tip,
                        align=Qt.AlignmentFlag.AlignCenter,
                        muted=not bool(ri.get("runtime_active")),
                    )
                self._table.setItem(r, 6, ri_item)

            if current >= 0:
                self._pending_select_id = None
            if self._table.currentRow() != current:
                self._table.setCurrentCell(current, 0 if current >= 0 else -1)
            self._sync_table_column_widths()
            self._on_row_changed(self._table.currentRow(), 0, -1, 0)

        def _err(exc: BaseException) -> None:
            if not _finish():
                return
            for row, session in enumerate(self._sessions):
                session["execution_status"] = ExecutionStatus.UNKNOWN.value
                self._table.setItem(
                    row,
                    EXECUTION_STATUS_COL,
                    make_status_item(
                        EXECUTION_STATUS_LABELS[ExecutionStatus.UNKNOWN.value], "muted"
                    ),
                )
            if not background:
                QMessageBox.warning(self, "加载会话失败", format_client_error(exc))

        self._dispatcher.submit(_work, on_success=_ok, on_error=_err)

    def _selected(self) -> dict[str, Any] | None:
        row = self._table.currentRow()
        if 0 <= row < len(self._sessions):
            return self._sessions[row]
        return None

    def _on_row_changed(self, row: int, _col: int, _pr: int, _pc: int) -> None:
        item = self._sessions[row] if 0 <= row < len(self._sessions) else None
        is_auto = bool(item and item.get("is_auto_enrolled"))
        is_sdk = bool(item and item.get("wakeup_mode") == "sdk_driver")
        can_manual_ticket = (not is_auto) and (not is_sdk)
        self._btn_issue_ticket.setEnabled(can_manual_ticket)
        self._btn_issue_ticket.setToolTip(
            "托管会话与自动接入会话的运行凭证由系统自动管理，禁止签发并行静态票据。"
            if not can_manual_ticket
            else "为手工创建的 pull_only / http_push 会话签发独立 AccessTicket (mam1.)。"
        )
        self._btn_open_native.setEnabled(item is not None)
        self._update_detail_card(item)

    def _update_detail_card(self, item: dict[str, Any] | None) -> None:
        if item is None:
            self._detail_title_lbl.setText("选中会话技术详情")
            self._detail_status_pill.setVisible(False)
            self._detail_meta_lbl.setText(
                "在上方列表选中一个协作者会话，以查看 Session ID、外部原生对话 ID、工作目录、公开策略与职责说明。"
            )
            return

        sref = item.get("session") or {}
        sname = str(sref.get("name") or "-")
        sid = str(sref.get("id") or "-")
        sess_st = str(item.get("status") or "active")
        st_zh = format_lifecycle_status(sess_st)
        self._detail_title_lbl.setText(f"技术详情 · {sname}")
        self._detail_status_pill.setText(st_zh)
        self._detail_status_pill.setObjectName(
            "StatusPillOk" if sess_st == "active" else "StatusPillMuted"
        )
        self._detail_status_pill.style().unpolish(self._detail_status_pill)
        self._detail_status_pill.style().polish(self._detail_status_pill)
        self._detail_status_pill.setVisible(True)

        ext_id = str(item.get("external_session_id") or "待懒绑定")
        disc = "公开可发现" if item.get("discoverable") else "仅受邀可见"
        primary_ws = str(item.get("workspace_root") or "未指定")
        extra_ws = [str(x) for x in (item.get("additional_workspaces") or [])]
        ws_line = (
            f"{primary_ws}  (+{len(extra_ws)} 附加: {', '.join(extra_ws)})"
            if extra_ws
            else primary_ws
        )
        lines = [
            f"Session ID: {sid}  ·  外部原生对话 ID: {ext_id}  ·  公开策略: {disc}",
            f"工作目录: {ws_line}",
        ]
        desc = str(item.get("description") or "").strip()
        if desc:
            lines.append(f"职责说明: {desc}")
        self._detail_meta_lbl.setText("\n".join(lines))

    def _connect_native(self) -> None:
        from PySide6.QtWidgets import QInputDialog, QLineEdit

        item = self._selected()
        if (
            not item
            or item.get("native_host_namespace") not in ("codex", "opencode")
            or not item.get("external_session_id")
        ):
            QMessageBox.information(
                self,
                "连接原生服务",
                "请选择已关联本机 Codex 或 OpenCode 原生对话的会话。",
            )
            return
        sid = item["session"]["id"]
        port, ok = QInputDialog.getInt(
            self,
            "连接原生服务",
            "原窗口需已用本会话身份接入 MCP。仅连接已确认的本机服务。\n输入 127.0.0.1 端口，0 解除本次连接。",
            0,
            0,
            65535,
        )
        if not ok:
            return
        secret = ""
        if port:
            label = (
                "Codex WebSocket 访问令牌"
                if item["native_host_namespace"] == "codex"
                else "OpenCode Server 密码"
            )
            secret, ok = QInputDialog.getText(
                self,
                "仅当前在线租约有效",
                label + "（仅存内存）",
                QLineEdit.EchoMode.Password,
            )
            if not ok or not secret:
                return
        self._dispatcher.submit(
            lambda: self._api.native_connection(sid, port=port, secret=secret),
            on_success=lambda _: QMessageBox.information(
                self,
                "原生服务",
                "已登记，投递前核验原生对话及运行状态。"
                if port
                else "本次连接已解除。",
            ),
            on_error=lambda e: QMessageBox.warning(
                self, "连接失败", format_client_error(e)
            ),
        )

    def _submit_session(self, payload: dict[str, Any]) -> dict[str, Any]:
        if "external_session_id" in payload:
            return self._api.import_conversation(payload)
        return self._api.create_session(payload)

    def _create_session(self) -> None:
        dlg = SessionFormDialog(
            agents=self._agents, api=self._api, dispatcher=self._dispatcher, parent=self
        )
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.payload:
            self._dispatcher.submit(
                lambda: self._submit_session(dlg.payload),  # type: ignore[arg-type]
                on_success=lambda _r: self.refresh(),
                on_error=lambda e: QMessageBox.warning(
                    self, "创建失败", format_client_error(e)
                ),
            )

    def _import_conversation(self) -> None:
        imp = ImportConversationsDialog(
            api=self._api, dispatcher=self._dispatcher, agents=self._agents, parent=self
        )
        if imp.exec() == QDialog.DialogCode.Accepted and imp.selected_conversation:
            aid, ext_id, _title, ws_root = imp.selected_conversation
            dlg = SessionFormDialog(
                agents=self._agents,
                preset_agent_id=aid,
                api=self._api,
                dispatcher=self._dispatcher,
                preset_external_id=ext_id,
                adopt_session=imp.adopt_session,
                preset_workspace_root=ws_root,
                parent=self,
            )
            if dlg.exec() == QDialog.DialogCode.Accepted and dlg.payload:
                self._dispatcher.submit(
                    lambda: self._submit_session(dlg.payload),  # type: ignore[arg-type]
                    on_success=lambda _r: self.refresh(),
                    on_error=lambda e: QMessageBox.warning(
                        self, "导入创建失败", format_client_error(e)
                    ),
                )

    def _issue_ticket_for_selected(self) -> None:
        item = self._selected()
        if item is None:
            QMessageBox.information(
                self, "提示", "请先选中一个要签发凭证的 AgentSession。"
            )
            return
        if item.get("is_auto_enrolled") or item.get("wakeup_mode") == "sdk_driver":
            QMessageBox.information(
                self,
                "由系统自动管理凭证",
                "自动接入会话与托管 CLI 会话均由系统自动签发与轮换短期运行票据，禁止手工签发并行静态票据。",
            )
            return
        if item.get("status") != "active":
            QMessageBox.warning(
                self, "不可签发", "仅活跃状态的 AgentSession 可以签发手工票据。"
            )
            return
        ref = item.get("session") or {}
        sid = str(ref.get("id") or "")
        sname = str(ref.get("name") or "agent")
        active_sessions = [
            s
            for s in self._sessions
            if s.get("status") == "active"
            and not s.get("is_auto_enrolled")
            and s.get("wakeup_mode") != "sdk_driver"
        ]
        dlg = IssueTicketDialog(
            sessions=active_sessions, preset_session_id=sid, parent=self
        )
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.payload:
            payload = dlg.payload

            def _ok(res: dict[str, Any]) -> None:
                tok = res.get("bearer_token")
                tid = str((res.get("ticket") or {}).get("ticket_id") or "")
                if isinstance(tok, str) and tok:
                    rev = TicketRevealDialog(
                        ticket_id=tid,
                        access_token=tok,
                        mcp_url=self._mcp_url,
                        label_hint=sname,
                        parent=self,
                    )
                    rev.exec()

            self._dispatcher.submit(
                lambda: self._api.issue_ticket(payload),
                on_success=_ok,
                on_error=lambda e: QMessageBox.warning(
                    self, "签发失败", format_client_error(e)
                ),
            )

    def _switch_model_mode_selected(self) -> None:
        item = self._selected()
        if item is None:
            QMessageBox.information(self, "提示", "请先选中一个 AgentSession。")
            return
        aid = str(item.get("agent_id") or (item.get("agent") or {}).get("id") or "")
        parent_ag = next(
            (
                a
                for a in self._agents
                if str((a.get("agent") or {}).get("id") or "") == aid
            ),
            None,
        )
        if parent_ag is None or parent_ag.get("wakeup_mode") != "sdk_driver":
            QMessageBox.information(
                self,
                "不支持切换",
                "仅托管 CLI 驱动（sdk_driver）下的会话支持设置模型与运行模式。",
            )
            return
        sid = str((item.get("session") or {}).get("id") or "")
        dlg = QuickSwitchModelModeDialog(
            session=item, parent_agent=parent_ag, parent=self
        )
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.payload:
            self._dispatcher.submit(
                lambda: self._api.update_session(session_id=sid, payload=dlg.payload),  # type: ignore[arg-type]
                on_success=lambda _r: self.refresh(),
                on_error=lambda e: QMessageBox.warning(
                    self, "切换失败", format_client_error(e)
                ),
            )

    def _edit_selected(self) -> None:
        item = self._selected()
        if item is None:
            QMessageBox.information(self, "提示", "请先选中一个 AgentSession。")
            return
        sid = str((item.get("session") or {}).get("id") or "")
        dlg = SessionFormDialog(agents=self._agents, existing=item, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.payload:
            self._dispatcher.submit(
                lambda: self._api.update_session(session_id=sid, payload=dlg.payload),  # type: ignore[arg-type]
                on_success=lambda _r: self.refresh(),
                on_error=lambda e: QMessageBox.warning(
                    self, "更新失败", format_client_error(e)
                ),
            )

    def _close_selected(self) -> None:
        item = self._selected()
        if item is None:
            QMessageBox.information(self, "提示", "请先选中一个 AgentSession。")
            return
        ref = item.get("session") or {}
        sid = str(ref.get("id") or "")
        sname = str(ref.get("name") or "")
        if (
            QMessageBox.question(
                self,
                "关闭 AgentSession",
                f"关闭「{sname}」将取消其待投递任务、吊销运行票据并回收热进程，确认继续吗？",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        payload = {
            "operation_id": generate_operation_id("op_ses_cls"),
            "name": sname,
            "status": "closed",
        }
        self._dispatcher.submit(
            lambda: self._api.update_session(session_id=sid, payload=payload),
            on_success=lambda _r: self.refresh(),
            on_error=lambda e: QMessageBox.warning(
                self, "关闭失败", format_client_error(e)
            ),
        )

    def _delete_selected(self) -> None:
        item = self._selected()
        if item is None:
            QMessageBox.information(self, "提示", "请先选中一个要删除的 AgentSession。")
            return
        ref = item.get("session") or {}
        sid = str(ref.get("id") or "")
        sname = str(ref.get("name") or "")
        if (
            QMessageBox.question(
                self,
                "永久删除 AgentSession",
                f"确定永久删除会话「{sname}」({sid}) 吗？\n\n"
                "系统会删除该会话专属票据与投递任务并取消待处理邀请；"
                "若它仍在活跃聊天中将被安全拦截（已有历史聊天消息与审批审计会完整保留）。此操作不可恢复。",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        self._dispatcher.submit(
            lambda: self._api.delete_session(
                session_id=sid,
                name=sname,
                operation_id=generate_operation_id("op_ses_del"),
            ),
            on_success=lambda _r: self.refresh(),
            on_error=lambda e: QMessageBox.warning(
                self, "删除会话失败", format_client_error(e)
            ),
        )

    def _probe_selected_workspace(self) -> None:
        item = self._selected()
        if item is None:
            QMessageBox.information(self, "提示", "请先选中一个 AgentSession。")
            return
        ref = item.get("session") or {}
        sid = str(ref.get("id") or "")
        sname = str(ref.get("name") or sid)

        def _ok(res: dict[str, Any]) -> None:
            lines = [str(res.get("summary") or "")]
            for chk in res.get("checks") or []:
                mark = "✓" if chk.get("ok") else "✗"
                lines.append(f"{mark} [{chk.get('step')}] {chk.get('detail')}")
            QMessageBox.information(self, f"工作目录探测 · {sname}", "\n".join(lines))

        self._dispatcher.submit(
            lambda: self._api.probe_session(session_id=sid),
            on_success=_ok,
            on_error=lambda e: QMessageBox.warning(
                self, "工作目录探测失败", format_client_error(e)
            ),
        )

    def _open_native_conversation(self) -> None:
        item = self._selected()
        if item is None:
            QMessageBox.information(self, "提示", "请先选中一个 AgentSession。")
            return
        sid = str((item.get("session") or {}).get("id") or "")
        if sid and self._on_open_native is not None:
            self._on_open_native(sid)

    def _reset_resume_secret_selected(self) -> None:
        item = self._selected()
        if item is None:
            QMessageBox.information(
                self, "提示", "请先选中一个自动接入的 AgentSession。"
            )
            return
        if not item.get("is_auto_enrolled") and not (
            item.get("native_host_namespace") and item.get("external_session_id")
        ):
            QMessageBox.information(
                self,
                "无需重置",
                "仅通过 Agent 接入凭证（mae1.）自动建立的会话拥有续接凭证（mar1.）。",
            )
            return
        if item.get("status") != "active":
            QMessageBox.warning(self, "不可操作", "已关闭的会话无法重置续接凭证。")
            return
        if item.get("enrollment_identity_kind") == "ephemeral":
            QMessageBox.warning(
                self, "不可操作", "临时会话（ephemeral）不支持通过续接凭证恢复。"
            )
            return
        dlg = ResumeRecoveryDialog(
            api=self._api,
            session_item=item,
            parent=self,
        )
        dlg.exec()
        self.refresh()
