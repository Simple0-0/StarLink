"""Agents execution environments view: live capacity, named workspaces, model refresh, and Probe."""

from __future__ import annotations

import json
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from multi_agent_mcp.interfaces.desktop.api_client import (
    DesktopApiClient,
    generate_operation_id,
)
from multi_agent_mcp.interfaces.desktop.dialogs.agent_dialog import AgentFormDialog
from multi_agent_mcp.interfaces.desktop.dialogs.enrollment_dialog import (
    EnrollmentRevealDialog,
    IssueEnrollmentTokenDialog,
)
from multi_agent_mcp.interfaces.desktop.dialogs.probe_dialog import ProbeAgentDialog
from multi_agent_mcp.interfaces.desktop.sse_worker import (
    AsyncTaskDispatcher,
    format_client_error,
)
from multi_agent_mcp.interfaces.desktop.theme import (
    FlowLayout,
    apply_mono_style,
    configure_table_columns,
    make_status_item,
    make_table_item,
    plain_label,
    style_table,
)


class AgentsView(QWidget):
    """Lists RegisteredAgents showing live/max_live_sessions, workspaces, model catalog refresh, and Probe."""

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
        self._agents: list[dict[str, Any]] = []
        self._secret_names: list[str] = []
        self._driver_caps: dict[str, dict[str, Any]] = {}

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(
            plain_label("执行环境与托管运行时 (Agents)", object_name="PageTitle")
        )
        top.addStretch(1)

        self._btn_add = QPushButton("+ 登记执行环境", self)
        self._btn_add.setProperty("variant", "primary")
        self._btn_add.clicked.connect(self._register_agent)
        top.addWidget(self._btn_add)
        self._btn_add.setVisible(bool(capabilities.get("can_manage_agents")))

        btn_ref = QPushButton("刷新", self)
        btn_ref.clicked.connect(self.refresh)
        top.addWidget(btn_ref)
        root.addLayout(top)

        self._actions_bar = QWidget(self)
        actions = FlowLayout(self._actions_bar, margin=0, h_spacing=8, v_spacing=6)
        actions.addWidget(plain_label("选中项操作：", object_name="Muted"))

        self._btn_enroll = QPushButton("签发接入凭证 (mae1.)", self._actions_bar)
        self._btn_enroll.setProperty("variant", "subtle")
        self._btn_enroll.clicked.connect(self._issue_enrollment_for_selected)
        actions.addWidget(self._btn_enroll)
        self._btn_enroll.setVisible(bool(capabilities.get("can_manage_tickets")))

        self._btn_refresh_models = QPushButton("刷新模型目录", self._actions_bar)
        self._btn_refresh_models.clicked.connect(self._refresh_models_selected)
        actions.addWidget(self._btn_refresh_models)
        self._btn_refresh_models.setVisible(
            bool(capabilities.get("can_operate_runtime"))
        )

        self._btn_edit = QPushButton("编辑配置 / 工作区", self._actions_bar)
        self._btn_edit.clicked.connect(self._edit_selected)
        actions.addWidget(self._btn_edit)
        self._btn_edit.setVisible(bool(capabilities.get("can_manage_agents")))

        self._btn_toggle = QPushButton("启用 / 停用", self._actions_bar)
        self._btn_toggle.clicked.connect(self._toggle_selected_status)
        actions.addWidget(self._btn_toggle)
        self._btn_toggle.setVisible(bool(capabilities.get("can_manage_agents")))

        self._btn_probe = QPushButton("连通探测 (Probe)", self._actions_bar)
        self._btn_probe.clicked.connect(self._probe_selected)
        actions.addWidget(self._btn_probe)
        self._btn_probe.setVisible(bool(capabilities.get("can_operate_runtime")))

        self._btn_delete = QPushButton("删除环境", self._actions_bar)
        self._btn_delete.setProperty("variant", "danger")
        self._btn_delete.clicked.connect(self._delete_selected)
        actions.addWidget(self._btn_delete)
        self._btn_delete.setVisible(bool(capabilities.get("can_manage_agents")))
        root.addWidget(self._actions_bar)

        self._table = QTableWidget(0, 9)
        self._table.setHorizontalHeaderLabels(
            [
                "名称",
                "ID",
                "接入模式",
                "传输",
                "驱动",
                "实时占用",
                "具名工作区",
                "模型目录",
                "状态 / 启动摘要",
            ]
        )
        style_table(self._table)
        configure_table_columns(
            self._table,
            [
                ("interactive", 210),
                ("interactive", 136),
                ("contents", None),
                ("contents", None),
                ("interactive", 165),
                ("contents", None),
                ("contents", None),
                ("contents", None),
                ("stretch", None),
            ],
        )
        self._table.currentCellChanged.connect(self._on_row_changed)
        root.addWidget(self._table, 2)

        root.addWidget(
            plain_label(
                "选中执行环境详细配置（纯文本只读，绝不含密钥明文）：",
                object_name="Muted",
            )
        )
        self._detail = QPlainTextEdit()
        self._detail.setReadOnly(True)
        apply_mono_style(self._detail, read_only=True)
        self._detail.setMaximumHeight(200)
        root.addWidget(self._detail, 1)

    def refresh(self) -> None:
        def _work() -> tuple[dict[str, Any], dict[str, Any]]:
            agents = self._api.list_agents(include_disabled=True)
            while cursor := agents.get("next_after_id"):
                page = self._api.list_agents(include_disabled=True, after_id=cursor)
                agents["agents"].extend(page["agents"])
                agents["next_after_id"] = page.get("next_after_id")
            sys_info = self._api.system_info()
            return agents, sys_info

        def _ok(pair: tuple[dict[str, Any], dict[str, Any]]) -> None:
            agents_res, sys_res = pair
            prev_id = str(
                ((self._selected_agent() or {}).get("agent") or {}).get("id") or ""
            )
            self._agents = list(agents_res.get("agents") or [])
            self._secret_names = list(sys_res.get("secret_reference_names") or [])
            self._driver_caps = dict(sys_res.get("driver_capabilities") or {})
            self._table.setRowCount(len(self._agents))
            restore_row = -1
            for r, ag in enumerate(self._agents):
                ref = ag.get("agent") or {}
                aid = str(ref.get("id") or "")
                aname = str(ref.get("name") or "")
                if prev_id and aid == prev_id:
                    restore_row = r
                wmode = str(ag.get("wakeup_mode") or "")
                dk = str(ag.get("driver_kind") or "-")
                self._table.setItem(r, 0, make_table_item(aname, tooltip=aname))
                self._table.setItem(r, 1, make_table_item(aid, tooltip=aid, mono=True))
                self._table.setItem(
                    r,
                    2,
                    make_status_item(
                        wmode, "info" if wmode == "sdk_driver" else "muted"
                    ),
                )
                self._table.setItem(
                    r,
                    3,
                    make_table_item(str(ag.get("transport_kind") or "-"), mono=True),
                )
                caps = self._driver_caps.get(dk) or {}
                cap_tags: list[str] = []
                if wmode == "sdk_driver":
                    if caps.get("supports_managed_execution"):
                        cap_tags.append("执行")
                    if caps.get("supports_model_listing"):
                        cap_tags.append("模型")
                    if caps.get("supports_mid_turn_input"):
                        cap_tags.append("轮中")
                    ik = list(caps.get("interaction_kinds") or [])
                    if "permission" in ik:
                        cap_tags.append("审批")
                    if "user_input" in ik:
                        cap_tags.append("提问")
                drv_label = f"{dk} ({'/'.join(cap_tags)})" if cap_tags else dk
                self._table.setItem(r, 4, make_table_item(drv_label, tooltip=drv_label))
                max_live = ag.get("max_live_sessions")
                live_now = ag.get("live_sessions", 0)
                cap_str = f"{live_now} / {max_live}" if max_live is not None else "-"
                self._table.setItem(
                    r,
                    5,
                    make_table_item(
                        cap_str, mono=True, align=Qt.AlignmentFlag.AlignCenter
                    ),
                )

                ws_list = ag.get("workspaces") or []
                ws_str = (
                    f"{len(ws_list)} 个 (v{ag.get('workspaces_version', 0)})"
                    if wmode == "sdk_driver"
                    else "-"
                )
                self._table.setItem(
                    r, 6, make_table_item(ws_str, align=Qt.AlignmentFlag.AlignCenter)
                )

                cat = ag.get("model_catalog") or {}
                cat_st = str(cat.get("status") or "unknown")
                cat_cnt = len(cat.get("models") or [])
                cat_str = (
                    f"ok ({cat_cnt})"
                    if cat_st == "ok"
                    else (cat_st if wmode == "sdk_driver" else "-")
                )
                cat_item = (
                    make_status_item(cat_str, "ok")
                    if cat_st == "ok" and wmode == "sdk_driver"
                    else make_table_item(cat_str, align=Qt.AlignmentFlag.AlignCenter)
                )
                self._table.setItem(r, 7, cat_item)

                st = str(ag.get("status") or "")
                if wmode == "sdk_driver":
                    ls = ag.get("launch_spec") or {}
                    cmd_list = ls.get("command") or []
                    cmd_head = str(cmd_list[0]) if cmd_list else "-"
                    cb = (ag.get("mcp_callback") or {}).get("mode") or "-"
                    summary = f"{st} · {cmd_head} ({cb})"
                elif wmode == "http_push":
                    summary = f"{st} · {(ag.get('transport') or {}).get('callback_url') or '-'}"
                else:
                    summary = f"{st} · 外部主动接入"
                self._table.setItem(
                    r,
                    8,
                    make_table_item(summary, tooltip=summary, muted=(st != "active")),
                )
            if self._agents:
                target_row = restore_row if restore_row >= 0 else 0
                self._table.setCurrentCell(target_row, 0)
            self._on_row_changed(self._table.currentRow(), 0, -1, 0)

        def _err(exc: BaseException) -> None:
            self._detail.setPlainText(f"加载失败：{format_client_error(exc)}")

        self._dispatcher.submit(_work, on_success=_ok, on_error=_err)

    def _selected_agent(self) -> dict[str, Any] | None:
        row = self._table.currentRow()
        if 0 <= row < len(self._agents):
            return self._agents[row]
        return None

    def _on_row_changed(self, row: int, _col: int, _pr: int, _pc: int) -> None:
        ag = self._agents[row] if 0 <= row < len(self._agents) else None
        is_sdk = bool(ag and ag.get("wakeup_mode") == "sdk_driver")
        self._btn_refresh_models.setEnabled(is_sdk)
        if ag is not None:
            self._detail.setPlainText(json.dumps(ag, ensure_ascii=False, indent=2))
        else:
            self._detail.clear()

    def _refresh_models_selected(self) -> None:
        ag = self._selected_agent()
        if ag is None or ag.get("wakeup_mode") != "sdk_driver":
            QMessageBox.information(
                self, "提示", "请先选中一个托管 CLI 执行环境 (sdk_driver)。"
            )
            return
        ref = ag.get("agent") or {}
        aid = str(ref.get("id") or "")
        aname = str(ref.get("name") or aid)
        self._btn_refresh_models.setEnabled(False)

        def _ok(res: dict[str, Any]) -> None:
            self._btn_refresh_models.setEnabled(True)
            self.refresh()
            cat = res.get("model_catalog") or {}
            st = cat.get("status")
            cnt = len(cat.get("models") or [])
            err = cat.get("error")
            msg = f"环境「{aname}」模型目录刷新完成：status={st}，共 {cnt} 个模型。" + (
                f"\n说明：{err}" if err else ""
            )
            QMessageBox.information(self, "刷新模型目录", msg)

        def _err(exc: BaseException) -> None:
            self._btn_refresh_models.setEnabled(True)
            QMessageBox.warning(self, "刷新模型目录失败", format_client_error(exc))

        self._dispatcher.submit(
            lambda: self._api.refresh_agent_models(agent_id=aid),
            on_success=_ok,
            on_error=_err,
        )

    def _register_agent(self) -> None:
        dlg = AgentFormDialog(
            secret_reference_names=self._secret_names,
            driver_capabilities=self._driver_caps,
            parent=self,
        )
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.payload:
            payload = dlg.payload
            self._dispatcher.submit(
                lambda: self._api.register_agent(payload),
                on_success=lambda _r: self.refresh(),
                on_error=lambda e: QMessageBox.warning(
                    self, "登记失败", format_client_error(e)
                ),
            )

    def _edit_selected(self) -> None:
        ag = self._selected_agent()
        if ag is None:
            QMessageBox.information(self, "提示", "请先选中一个执行环境。")
            return
        aid = str((ag.get("agent") or {}).get("id") or "")
        dlg = AgentFormDialog(
            secret_reference_names=self._secret_names,
            driver_capabilities=self._driver_caps,
            existing=ag,
            parent=self,
        )
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.payload:
            self._dispatcher.submit(
                lambda: self._api.update_agent(agent_id=aid, payload=dlg.payload),  # type: ignore[arg-type]
                on_success=lambda _r: self.refresh(),
                on_error=lambda e: QMessageBox.warning(
                    self, "更新失败", format_client_error(e)
                ),
            )

    def _toggle_selected_status(self) -> None:
        ag = self._selected_agent()
        if ag is None:
            QMessageBox.information(self, "提示", "请先选中一个执行环境。")
            return
        ref = ag.get("agent") or {}
        aid = str(ref.get("id") or "")
        aname = str(ref.get("name") or "")
        next_st = "disabled" if ag.get("status") == "active" else "active"
        if (
            next_st == "disabled"
            and QMessageBox.question(
                self,
                "停用执行环境",
                f"停用「{aname}」将取消其待投递任务并回收热进程与隧道，确认继续吗？",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        self._dispatcher.submit(
            lambda: self._api.set_agent_status(
                agent_id=aid,
                name=aname,
                status=next_st,
                operation_id=generate_operation_id("op_ag_st"),
            ),
            on_success=lambda _r: self.refresh(),
            on_error=lambda e: QMessageBox.warning(
                self, "状态更新失败", format_client_error(e)
            ),
        )

    def _delete_selected(self) -> None:
        ag = self._selected_agent()
        if ag is None:
            QMessageBox.information(self, "提示", "请先选中一个要删除的执行环境。")
            return
        ref = ag.get("agent") or {}
        aid = str(ref.get("id") or "")
        aname = str(ref.get("name") or "")
        if (
            QMessageBox.question(
                self,
                "永久删除执行环境",
                f"确定永久删除执行环境「{aname}」({aid}) 吗？\n\n"
                "系统会一并删除其下未加入活跃聊天的 AgentSession 及其专属票据，"
                "拒绝指向它的待批工作区申请，并保留历史聊天消息。此操作不可恢复。",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        self._dispatcher.submit(
            lambda: self._api.delete_agent(
                agent_id=aid,
                name=aname,
                operation_id=generate_operation_id("op_ag_del"),
            ),
            on_success=lambda _r: self.refresh(),
            on_error=lambda e: QMessageBox.warning(
                self, "删除失败", format_client_error(e)
            ),
        )

    def _issue_enrollment_for_selected(self) -> None:
        ag = self._selected_agent()
        if ag is None:
            QMessageBox.information(self, "提示", "请先选中一个执行环境。")
            return
        if ag.get("wakeup_mode") == "sdk_driver":
            QMessageBox.information(
                self,
                "托管环境无需接入凭证",
                "sdk_driver 托管执行环境由服务端自动签发并滑动续期托管运行票据，无需也不支持签发 mae1. 接入凭证。",
            )
            return
        if ag.get("status") != "active":
            QMessageBox.warning(
                self, "不可签发", "仅 active 状态的执行环境可签发接入凭证。"
            )
            return
        aid = str((ag.get("agent") or {}).get("id") or "")
        dlg = IssueEnrollmentTokenDialog(
            agents=self._agents, preset_agent_id=aid, parent=self
        )
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.payload:
            target_aid = dlg.target_agent_id
            target_aname = dlg.target_agent_name
            payload = dlg.payload

            def _ok(res: dict[str, Any]) -> None:
                tok = str(res.get("enrollment_token") or "")
                eid = str((res.get("enrollment") or {}).get("enrollment_id") or "")
                if tok:
                    rev = EnrollmentRevealDialog(
                        enrollment_id=eid,
                        enrollment_token=tok,
                        mcp_url=self._mcp_url,
                        agent_name=target_aname,
                        parent=self,
                    )
                    rev.exec()

            self._dispatcher.submit(
                lambda: self._api.issue_enrollment_token(
                    agent_id=target_aid, payload=payload
                ),
                on_success=_ok,
                on_error=lambda e: QMessageBox.warning(
                    self, "签发接入凭证失败", format_client_error(e)
                ),
            )

    def _probe_selected(self) -> None:
        ag = self._selected_agent()
        if ag is None:
            QMessageBox.information(self, "提示", "请先选中一个执行环境。")
            return
        ref = ag.get("agent") or {}
        dlg = ProbeAgentDialog(
            api=self._api,
            dispatcher=self._dispatcher,
            agent_id=str(ref.get("id") or ""),
            agent_name=str(ref.get("name") or ""),
            parent=self,
        )
        dlg.exec()
