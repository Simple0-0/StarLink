"""AgentSession directory with independent execution, reachability and lifecycle views."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QHideEvent, QShowEvent
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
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
    PrivateHistoryDialog,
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
    configure_table_columns,
    make_status_item,
    make_table_item,
    plain_label,
    style_table,
)

_REACHABILITY_LABELS: dict[str, str] = {
    "pull_connected": "外部接入 · 在线",
    "pull_offline": "外部接入 · 离线",
    "http_push": "HTTP Push",
    "managed_running": "托管 · 已驻留",
    "managed_on_demand": "托管 · 按需唤醒",
}


_EXECUTION_LABELS = {
    ExecutionStatus.IDLE: "空闲",
    ExecutionStatus.RUNNING: "执行中",
    ExecutionStatus.WAITING_APPROVAL: "等待审批",
    ExecutionStatus.WAITING_INPUT: "等待回答",
    ExecutionStatus.WAITING_INTERACTION: "等待交互",
    ExecutionStatus.UNKNOWN: "未知",
}


_EXECUTION_TONES: dict[str, str] = {
    ExecutionStatus.IDLE.value: "ok",
    ExecutionStatus.RUNNING.value: "info",
    ExecutionStatus.WAITING_APPROVAL.value: "warn",
    ExecutionStatus.WAITING_INPUT.value: "warn",
    ExecutionStatus.WAITING_INTERACTION.value: "warn",
    ExecutionStatus.UNKNOWN.value: "muted",
}

_REACHABILITY_TONES: dict[str, str] = {
    "pull_connected": "ok",
    "managed_running": "ok",
    "managed_on_demand": "info",
    "http_push": "info",
    "pull_offline": "muted",
}


class SessionsView(QWidget):
    """Manages concrete AgentSession principals with 5-state reachability, runtime config, native import, and private history."""

    def __init__(
        self,
        *,
        api: DesktopApiClient,
        dispatcher: AsyncTaskDispatcher,
        capabilities: dict[str, bool],
        mcp_url: str = "http://127.0.0.1:8765/mcp/",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._api = api
        self._dispatcher = dispatcher
        self._caps = capabilities
        self._mcp_url = mcp_url
        self._sessions: list[dict[str, Any]] = []
        self._agents: list[dict[str, Any]] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(plain_label("AgentSession 协作主体管理", object_name="PageTitle"))
        top.addStretch(1)

        self._btn_create = QPushButton("+ 创建会话")
        self._btn_create.setProperty("variant", "primary")
        self._btn_create.setVisible(bool(capabilities.get("can_manage_sessions")))
        self._btn_create.clicked.connect(self._create_session)
        top.addWidget(self._btn_create)

        self._btn_import = QPushButton("扫描并导入对话")
        self._btn_import.setVisible(bool(capabilities.get("can_inspect_conversations")))
        self._btn_import.clicked.connect(self._import_conversation)
        top.addWidget(self._btn_import)
        self._btn_connect = QPushButton("连接原生服务")
        self._btn_connect.setVisible(bool(capabilities.get("can_operate_runtime")))
        self._btn_connect.clicked.connect(self._connect_native)
        top.addWidget(self._btn_connect)

        btn_ref = QPushButton("刷新")
        btn_ref.clicked.connect(self.refresh)
        top.addWidget(btn_ref)
        root.addLayout(top)

        self._actions_bar = QWidget()
        actions = FlowLayout(self._actions_bar, margin=0, h_spacing=8, v_spacing=6)
        actions.addWidget(plain_label("选中项操作：", object_name="Muted"))

        self._btn_issue_ticket = QPushButton("签发手工票据")
        self._btn_issue_ticket.setVisible(bool(capabilities.get("can_manage_tickets")))
        self._btn_issue_ticket.clicked.connect(self._issue_ticket_for_selected)
        actions.addWidget(self._btn_issue_ticket)

        self._btn_switch_model = QPushButton("模型 / 模式")
        self._btn_switch_model.setVisible(bool(capabilities.get("can_manage_sessions")))
        self._btn_switch_model.clicked.connect(self._switch_model_mode_selected)
        actions.addWidget(self._btn_switch_model)

        self._btn_edit = QPushButton("编辑 / 工作区")
        self._btn_edit.setVisible(bool(capabilities.get("can_manage_sessions")))
        self._btn_edit.clicked.connect(self._edit_selected)
        actions.addWidget(self._btn_edit)

        self._btn_probe_ws = QPushButton("探测工作目录")
        self._btn_probe_ws.setVisible(bool(capabilities.get("can_operate_runtime")))
        self._btn_probe_ws.clicked.connect(self._probe_selected_workspace)
        actions.addWidget(self._btn_probe_ws)

        self._btn_priv = QPushButton("私有轨迹")
        self._btn_priv.setVisible(bool(capabilities.get("can_inspect_private_history")))
        self._btn_priv.clicked.connect(self._open_private_history)
        actions.addWidget(self._btn_priv)

        self._btn_reset_resume = QPushButton("关联 / 重置续接凭证")
        self._btn_reset_resume.setVisible(
            bool(capabilities.get("can_recover_session_identity"))
        )
        self._btn_reset_resume.clicked.connect(self._reset_resume_secret_selected)
        actions.addWidget(self._btn_reset_resume)

        self._btn_close = QPushButton("关闭会话")
        self._btn_close.setVisible(bool(capabilities.get("can_manage_sessions")))
        self._btn_close.clicked.connect(self._close_selected)
        actions.addWidget(self._btn_close)

        self._btn_delete = QPushButton("删除会话")
        self._btn_delete.setProperty("variant", "danger")
        self._btn_delete.setVisible(bool(capabilities.get("can_manage_sessions")))
        self._btn_delete.clicked.connect(self._delete_selected)
        actions.addWidget(self._btn_delete)
        root.addWidget(self._actions_bar)

        self._table = QTableWidget(0, 11)
        self._table.setHorizontalHeaderLabels(
            [
                "会话名称",
                "Session ID",
                "执行状态",
                "所属执行环境",
                "可达性状态",
                "模型 / 模式",
                "运行交互",
                "公开可发现",
                "会话状态",
                "外部对话 ID",
                "工作目录",
            ]
        )
        style_table(self._table)
        configure_table_columns(
            self._table,
            [
                ("interactive", 168),
                ("interactive", 136),
                ("contents", None),
                ("interactive", 156),
                ("interactive", 142),
                ("interactive", 168),
                ("contents", None),
                ("contents", None),
                ("contents", None),
                ("interactive", 130),
                ("stretch", None),
            ],
        )
        self._table.currentCellChanged.connect(self._on_row_changed)
        root.addWidget(self._table, 1)

        self._loading = False
        self._refresh_requested = False
        self._status_timer = QTimer(self)
        self._status_timer.setInterval(4000)
        self._status_timer.timeout.connect(self._poll_status)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._status_timer.start()

    def hideEvent(self, event: QHideEvent) -> None:
        self._status_timer.stop()
        super().hideEvent(event)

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
            sess = self._api.list_sessions(active_only=False, limit=100)
            ags: list[dict[str, Any]] = []
            if not background and self._caps.get("can_list_agents"):
                ags = list(
                    self._api.list_agents(include_disabled=True).get("agents") or []
                )
            return sess, ags

        def _ok(pair: tuple[dict[str, Any], list[dict[str, Any]]]) -> None:
            if not _finish():
                return
            selected = ((self._selected() or {}).get("session") or {}).get("id")
            sess_res, ags = pair
            self._sessions = list(sess_res.get("sessions") or [])
            if not background:
                self._agents = ags
            current = -1
            self._table.setRowCount(len(self._sessions))
            for r, s in enumerate(self._sessions):
                sref = s.get("session") or {}
                aref = s.get("agent") or {}
                if selected and selected == sref.get("id"):
                    current = r
                exec_status = s["execution_status"]
                exec_key = (
                    exec_status.value
                    if isinstance(exec_status, ExecutionStatus)
                    else str(exec_status)
                )
                self._table.setItem(
                    r,
                    2,
                    make_status_item(
                        _EXECUTION_LABELS[exec_status],
                        _EXECUTION_TONES.get(exec_key, "muted"),
                    ),
                )
                sname = str(sref.get("name") or "")
                sid_txt = str(sref.get("id") or "")
                self._table.setItem(r, 0, make_table_item(sname, tooltip=sname))
                self._table.setItem(
                    r, 1, make_table_item(sid_txt, tooltip=sid_txt, mono=True)
                )
                env_txt = str(
                    aref.get("name") or aref.get("id") or s.get("agent_id") or "-"
                )
                self._table.setItem(r, 3, make_table_item(env_txt, tooltip=env_txt))
                reach = str(s.get("reachability") or "")
                reach_txt = _REACHABILITY_LABELS.get(reach, reach or "-")
                if s.get("is_auto_enrolled") and s.get("enrollment_identity_kind"):
                    reach_txt = f"{reach_txt} [{s['enrollment_identity_kind']}]"
                self._table.setItem(
                    r,
                    4,
                    make_status_item(
                        reach_txt,
                        _REACHABILITY_TONES.get(reach, "muted"),
                        tooltip=reach_txt,
                        align=Qt.AlignmentFlag.AlignLeft
                        | Qt.AlignmentFlag.AlignVCenter,
                    ),
                )
                rt_summary = format_session_runtime_summary(
                    s.get("driver_kind"),
                    s.get("model"),
                    s.get("runtime_config"),
                )
                self._table.setItem(
                    r, 5, make_table_item(rt_summary, tooltip=rt_summary)
                )
                ri = s.get("runtime_interaction") or {}
                ri_pending = int(ri.get("pending_count", 0))
                ri_static = list(ri.get("static_interaction_kinds") or [])
                ri_active = list(ri.get("active_interaction_kinds") or [])
                if ri_pending > 0:
                    ri_txt = f"待答 {ri_pending}"
                    ri_item = make_status_item(ri_txt, "warn", tooltip=ri_txt)
                elif ri.get("runtime_active"):
                    ri_txt = (
                        "已激活(" + ",".join(ri_active) + ")"
                        if ri_active
                        else "已驻留(无交互)"
                    )
                    ri_item = make_table_item(ri_txt, tooltip=ri_txt)
                elif ri_static:
                    ri_txt = "支持:" + ",".join(ri_static)
                    ri_item = make_table_item(ri_txt, tooltip=ri_txt, muted=True)
                else:
                    ri_item = make_table_item(
                        "-", align=Qt.AlignmentFlag.AlignCenter, muted=True
                    )
                self._table.setItem(r, 6, ri_item)
                self._table.setItem(
                    r,
                    7,
                    make_table_item(
                        "是" if s.get("discoverable") else "否",
                        align=Qt.AlignmentFlag.AlignCenter,
                    ),
                )
                sess_st = str(s.get("status") or "active")
                self._table.setItem(
                    r,
                    8,
                    make_status_item(sess_st, "ok" if sess_st == "active" else "muted"),
                )
                ext_txt = str(s.get("external_session_id") or "（待懒绑定）")
                self._table.setItem(
                    r,
                    9,
                    make_table_item(
                        ext_txt,
                        tooltip=ext_txt,
                        mono=bool(s.get("external_session_id")),
                        muted=not bool(s.get("external_session_id")),
                    ),
                )
                primary_ws = s.get("workspace_root")
                extra_ws = list(s.get("additional_workspaces") or [])
                if primary_ws:
                    ws_label = (
                        f"{primary_ws} (+{len(extra_ws)} 附加)"
                        if extra_ws
                        else str(primary_ws)
                    )
                else:
                    ws_label = "-"
                ws_tip = ws_label
                if primary_ws and extra_ws:
                    ws_tip = (
                        "主目录: "
                        + str(primary_ws)
                        + "\n附加目录 (--add-dir):\n"
                        + "\n".join(str(x) for x in extra_ws)
                    )
                ws_item = make_table_item(
                    ws_label, tooltip=ws_tip, mono=bool(primary_ws)
                )
                self._table.setItem(r, 10, ws_item)
            if self._table.currentRow() != current:
                self._table.setCurrentCell(current, 0 if current >= 0 else -1)
            self._on_row_changed(self._table.currentRow(), 0, -1, 0)

        def _err(exc: BaseException) -> None:
            if not _finish():
                return
            for row, session in enumerate(self._sessions):
                session["execution_status"] = ExecutionStatus.UNKNOWN.value
                self._table.setItem(
                    row,
                    2,
                    make_status_item(
                        _EXECUTION_LABELS[ExecutionStatus.UNKNOWN], "muted"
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
                self, "不可签发", "仅 active 状态的 AgentSession 可以签发手工票据。"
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

    def _open_private_history(self) -> None:
        item = self._selected()
        if item is None:
            QMessageBox.information(self, "提示", "请先选中一个 AgentSession。")
            return
        ref = item.get("session") or {}
        dlg = PrivateHistoryDialog(
            api=self._api,
            dispatcher=self._dispatcher,
            session_id=str(ref.get("id") or ""),
            session_name=str(ref.get("name") or ""),
            parent=self,
        )
        dlg.exec()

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
