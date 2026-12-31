"""Credential Management view: Agent Enrollment Tokens (`mae1.`) + Session AccessTickets (`mam1.`)."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QHBoxLayout,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from multi_agent_mcp.interfaces.desktop.api_client import (
    DesktopApiClient,
    generate_operation_id,
)
from multi_agent_mcp.interfaces.desktop.dialogs.enrollment_dialog import (
    EnrollmentRevealDialog,
    IssueEnrollmentTokenDialog,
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
    format_ts_ms,
    make_status_item,
    make_table_item,
    plain_label,
    style_table,
)


class TicketsView(QWidget):
    """Unified Collaboration Credential Management: Tab 1 Enrollment Tokens (mae1.) & Tab 2 Session Tickets (mam1.)."""

    def __init__(
        self,
        *,
        api: DesktopApiClient,
        dispatcher: AsyncTaskDispatcher,
        mcp_url: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._api = api
        self._dispatcher = dispatcher
        self._mcp_url = mcp_url

        self._enrollments: list[dict[str, Any]] = []
        self._agents: list[dict[str, Any]] = []
        self._tickets: list[dict[str, Any]] = []
        self._sessions: list[dict[str, Any]] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(
            plain_label("协作凭证管理（mae1. / mam1.）", object_name="PageTitle")
        )
        top.addStretch(1)
        btn_ref_all = QPushButton("刷新全部")
        btn_ref_all.clicked.connect(self.refresh)
        top.addWidget(btn_ref_all)
        root.addLayout(top)

        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_enrollment_tab(), "Agent 接入凭证 (mae1.)")
        self.tabs.addTab(self._build_ticket_tab(), "Session 访问票据 (mam1.)")
        root.addWidget(self.tabs, 1)

    def _build_enrollment_tab(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(10)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        bar.addWidget(plain_label("状态筛选：", object_name="Muted"))
        self._enr_status = QComboBox()
        self._enr_status.addItem("全部状态", None)
        self._enr_status.addItem("有效 (active)", "active")
        self._enr_status.addItem("已吊销 (revoked)", "revoked")
        self._enr_status.currentIndexChanged.connect(lambda _i: self.refresh())
        bar.addWidget(self._enr_status)
        bar.addStretch(1)

        btn_issue = QPushButton("+ 签发 Agent 接入凭证 (mae1.)")
        btn_issue.setProperty("variant", "primary")
        btn_issue.clicked.connect(self._issue_enrollment)
        bar.addWidget(btn_issue)
        lay.addLayout(bar)

        act_wrap = QWidget()
        act = FlowLayout(act_wrap, margin=0, h_spacing=8, v_spacing=6)
        act.addWidget(plain_label("选中项操作：", object_name="Muted"))
        btn_rot = QPushButton("轮换密钥（保留原会话身份）")
        btn_rot.clicked.connect(self._rotate_enrollment)
        act.addWidget(btn_rot)

        btn_rev = QPushButton("吊销凭证（级联失效）")
        btn_rev.clicked.connect(self._revoke_enrollment)
        act.addWidget(btn_rev)

        btn_del = QPushButton("删除凭证")
        btn_del.setProperty("variant", "danger")
        btn_del.clicked.connect(self._delete_enrollment)
        act.addWidget(btn_del)
        lay.addWidget(act_wrap)

        self._enr_table = QTableWidget(0, 7)
        self._enr_table.setHorizontalHeaderLabels(
            [
                "Enrollment ID",
                "所属执行环境",
                "标签",
                "状态",
                "环境实时活跃租约",
                "最近使用",
                "创建时间",
            ]
        )
        style_table(self._enr_table)
        configure_table_columns(
            self._enr_table,
            [
                ("interactive", 142),
                ("interactive", 170),
                ("stretch", None),
                ("contents", None),
                ("contents", None),
                ("contents", None),
                ("contents", None),
            ],
        )
        lay.addWidget(self._enr_table, 1)
        return page

    def _build_ticket_tab(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(10)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        bar.addWidget(plain_label("状态筛选：", object_name="Muted"))
        self._status_filter = QComboBox()
        self._status_filter.addItem("全部状态", None)
        self._status_filter.addItem("有效 (active)", "active")
        self._status_filter.addItem("已吊销 (revoked)", "revoked")
        self._status_filter.currentIndexChanged.connect(lambda _i: self.refresh())
        bar.addWidget(self._status_filter)
        bar.addStretch(1)

        self._btn_issue = QPushButton("+ 签发手工票据 (mam1.)")
        self._btn_issue.setProperty("variant", "primary")
        self._btn_issue.clicked.connect(self._issue_ticket)
        bar.addWidget(self._btn_issue)
        lay.addLayout(bar)

        actions_wrap = QWidget()
        actions = FlowLayout(actions_wrap, margin=0, h_spacing=8, v_spacing=6)
        actions.addWidget(plain_label("选中项操作：", object_name="Muted"))

        self._btn_revoke = QPushButton("吊销票据")
        self._btn_revoke.clicked.connect(self._revoke_selected)
        actions.addWidget(self._btn_revoke)

        self._btn_delete = QPushButton("删除票据")
        self._btn_delete.setProperty("variant", "danger")
        self._btn_delete.clicked.connect(self._delete_selected)
        actions.addWidget(self._btn_delete)
        lay.addWidget(actions_wrap)

        self._table = QTableWidget(0, 7)
        self._table.setHorizontalHeaderLabels(
            [
                "Ticket ID",
                "归属主体",
                "签发来源",
                "状态",
                "绑定引用",
                "过期时间",
                "创建时间",
            ]
        )
        style_table(self._table)
        configure_table_columns(
            self._table,
            [
                ("interactive", 155),
                ("interactive", 195),
                ("interactive", 170),
                ("contents", None),
                ("interactive", 155),
                ("contents", None),
                ("stretch", None),
            ],
        )
        lay.addWidget(self._table, 1)
        return page

    def refresh(self) -> None:
        tkt_status = self._status_filter.currentData()
        enr_status = self._enr_status.currentData()

        def _work() -> tuple[
            dict[str, Any], dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]
        ]:
            enrs = self._api.list_enrollment_tokens(status=enr_status, limit=100)
            tkts = self._api.list_tickets(status=tkt_status, limit=100)
            ags = list(
                self._api.list_agents(include_disabled=True, limit=100).get("agents")
                or []
            )
            sess = list(
                self._api.list_sessions(active_only=True, limit=100).get("sessions")
                or []
            )
            return enrs, tkts, ags, sess

        def _ok(
            quad: tuple[
                dict[str, Any],
                dict[str, Any],
                list[dict[str, Any]],
                list[dict[str, Any]],
            ],
        ) -> None:
            enrs_res, tkts_res, ags, sess = quad
            self._enrollments = list(enrs_res.get("enrollment_tokens") or [])
            self._tickets = list(tkts_res.get("tickets") or [])
            self._agents = ags
            self._sessions = sess
            self._render_enrollments()
            self._render_tickets()

        def _err(exc: BaseException) -> None:
            QMessageBox.warning(self, "加载凭证失败", format_client_error(exc))

        self._dispatcher.submit(_work, on_success=_ok, on_error=_err)

    def _render_enrollments(self) -> None:
        self._enr_table.setRowCount(len(self._enrollments))
        for r, item in enumerate(self._enrollments):
            ag = item.get("agent") or {}
            ag_name = str(ag.get("name") or item.get("agent_id") or "")
            max_live = item.get("max_live_sessions")
            active_leases = item.get("active_leases", 0)
            leases_str = (
                f"{active_leases} / {max_live}"
                if max_live is not None
                else str(active_leases)
            )
            eid = str(item.get("enrollment_id") or "")
            lbl = str(item.get("label") or "")
            st = str(item.get("status") or "")
            self._enr_table.setItem(r, 0, make_table_item(eid, tooltip=eid, mono=True))
            self._enr_table.setItem(r, 1, make_table_item(ag_name, tooltip=ag_name))
            self._enr_table.setItem(r, 2, make_table_item(lbl, tooltip=lbl))
            self._enr_table.setItem(
                r, 3, make_status_item(st, "ok" if st == "active" else "danger")
            )
            self._enr_table.setItem(
                r,
                4,
                make_table_item(
                    leases_str, mono=True, align=Qt.AlignmentFlag.AlignCenter
                ),
            )
            last_used = (
                format_ts_ms(item.get("last_used_at_ms"))
                if item.get("last_used_at_ms")
                else "尚未使用"
            )
            self._enr_table.setItem(
                r,
                5,
                make_table_item(
                    last_used,
                    mono=bool(item.get("last_used_at_ms")),
                    muted=not bool(item.get("last_used_at_ms")),
                ),
            )
            self._enr_table.setItem(
                r,
                6,
                make_table_item(format_ts_ms(item.get("created_at_ms")), mono=True),
            )

    def _render_tickets(self) -> None:
        self._table.setRowCount(len(self._tickets))
        for r, t in enumerate(self._tickets):
            tid = str(t.get("ticket_id") or "")
            st = str(t.get("status") or "")
            origin_raw = str(t.get("ticket_origin") or "manual")
            origin_labels = {
                "manual": "手工签发 (manual)",
                "enrollment_lease": "自动租约 (enrollment_lease)",
                "managed_runtime": "托管运行时 (managed_runtime)",
            }
            origin_text = origin_labels.get(origin_raw, origin_raw)
            rt_id = t.get("issued_by_runtime_id")
            enr_id = t.get("issued_by_enrollment_id")
            if rt_id:
                binding_ref = f"runtime:{str(rt_id)[:18]}"
            elif enr_id:
                binding_ref = f"enrollment:{str(enr_id)[:16]}"
            else:
                binding_ref = "-"
            principal = str(t.get("principal") or "")
            self._table.setItem(r, 0, make_table_item(tid, tooltip=tid, mono=True))
            self._table.setItem(
                r, 1, make_table_item(principal, tooltip=principal, mono=True)
            )
            self._table.setItem(r, 2, make_table_item(origin_text, tooltip=origin_text))
            self._table.setItem(
                r, 3, make_status_item(st, "ok" if st == "active" else "danger")
            )
            self._table.setItem(
                r,
                4,
                make_table_item(
                    binding_ref, tooltip=binding_ref, mono=binding_ref != "-"
                ),
            )
            exp_txt = (
                format_ts_ms(t.get("expires_at_ms"))
                if t.get("expires_at_ms")
                else "永不过期"
            )
            self._table.setItem(
                r,
                5,
                make_table_item(
                    exp_txt,
                    mono=bool(t.get("expires_at_ms")),
                    muted=not bool(t.get("expires_at_ms")),
                ),
            )
            self._table.setItem(
                r,
                6,
                make_table_item(format_ts_ms(t.get("created_at_ms")), mono=True),
            )

    def _selected_enrollment(self) -> dict[str, Any] | None:
        row = self._enr_table.currentRow()
        if 0 <= row < len(self._enrollments):
            return self._enrollments[row]
        return None

    def _issue_enrollment(self) -> None:
        dlg = IssueEnrollmentTokenDialog(agents=self._agents, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.payload:
            target_aid = dlg.target_agent_id
            target_aname = dlg.target_agent_name
            payload = dlg.payload

            def _ok(res: dict[str, Any]) -> None:
                self.refresh()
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
                    self, "签发失败", format_client_error(e)
                ),
            )

    def _rotate_enrollment(self) -> None:
        item = self._selected_enrollment()
        if item is None:
            QMessageBox.information(self, "提示", "请先选中一条 Agent 接入凭证。")
            return
        eid = str(item.get("enrollment_id") or "")
        if item.get("status") != "active":
            QMessageBox.information(
                self, "不可轮换", "仅 active 状态的接入凭证可轮换密钥。"
            )
            return
        if (
            QMessageBox.question(
                self,
                "轮换 Agent 接入凭证密钥",
                f"确定轮换 {eid} 的密钥吗？\n\n"
                "轮换保留相同的 enrollment_id，旧派生的短期票据将失效，更新客户端 .token 文件后原会话可无缝恢复。",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        ag_name = str((item.get("agent") or {}).get("name") or "agent")

        def _ok(res: dict[str, Any]) -> None:
            self.refresh()
            tok = str(res.get("enrollment_token") or "")
            if tok:
                rev = EnrollmentRevealDialog(
                    enrollment_id=eid,
                    enrollment_token=tok,
                    mcp_url=self._mcp_url,
                    agent_name=ag_name,
                    is_rotation=True,
                    parent=self,
                )
                rev.exec()

        self._dispatcher.submit(
            lambda: self._api.rotate_enrollment_token(
                enrollment_id=eid,
                operation_id=generate_operation_id("op_enr_rot"),
                revoke_active_tickets=True,
            ),
            on_success=_ok,
            on_error=lambda e: QMessageBox.warning(
                self, "轮换失败", format_client_error(e)
            ),
        )

    def _revoke_enrollment(self) -> None:
        item = self._selected_enrollment()
        if item is None:
            QMessageBox.information(self, "提示", "请先选中一条 Agent 接入凭证。")
            return
        eid = str(item.get("enrollment_id") or "")
        if item.get("status") == "revoked":
            QMessageBox.information(
                self, "提示", "该凭证已吊销，可直接点击「删除凭证」清理。"
            )
            return
        if (
            QMessageBox.question(
                self,
                "吊销 Agent 接入凭证",
                f"确定吊销 {eid} 吗？\n\n该凭证派生的全部活跃租约与短期 mam1. 票据将立即级联失效。",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        self._dispatcher.submit(
            lambda: self._api.revoke_enrollment_token(
                enrollment_id=eid,
                operation_id=generate_operation_id("op_enr_rev"),
            ),
            on_success=lambda _r: self.refresh(),
            on_error=lambda e: QMessageBox.warning(
                self, "吊销失败", format_client_error(e)
            ),
        )

    def _delete_enrollment(self) -> None:
        item = self._selected_enrollment()
        if item is None:
            QMessageBox.information(self, "提示", "请先选中一条要删除的接入凭证。")
            return
        eid = str(item.get("enrollment_id") or "")
        if item.get("status") == "active":
            if (
                QMessageBox.question(
                    self,
                    "吊销并永久删除接入凭证",
                    f"接入凭证 {eid} 当前处于 active 状态。删除前将先级联吊销所有派生票据与租约，随后永久删除，确认继续吗？",
                )
                != QMessageBox.StandardButton.Yes
            ):
                return

            def _rev_then_del() -> dict[str, Any]:
                self._api.revoke_enrollment_token(
                    enrollment_id=eid,
                    operation_id=generate_operation_id("op_enr_rd"),
                )
                return self._api.delete_enrollment_token(
                    enrollment_id=eid,
                    operation_id=generate_operation_id("op_enr_del"),
                )

            self._dispatcher.submit(
                _rev_then_del,
                on_success=lambda _r: self.refresh(),
                on_error=lambda e: QMessageBox.warning(
                    self, "删除失败", format_client_error(e)
                ),
            )
            return
        if (
            QMessageBox.question(
                self,
                "永久删除接入凭证",
                f"确定永久删除已吊销的接入凭证 {eid} 吗？",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        self._dispatcher.submit(
            lambda: self._api.delete_enrollment_token(
                enrollment_id=eid,
                operation_id=generate_operation_id("op_enr_del"),
            ),
            on_success=lambda _r: self.refresh(),
            on_error=lambda e: QMessageBox.warning(
                self, "删除失败", format_client_error(e)
            ),
        )

    def _selected(self) -> dict[str, Any] | None:
        row = self._table.currentRow()
        if 0 <= row < len(self._tickets):
            return self._tickets[row]
        return None

    def _issue_ticket(self) -> None:
        manual_sessions = [
            s
            for s in self._sessions
            if not s.get("is_auto_enrolled") and s.get("wakeup_mode") != "sdk_driver"
        ]
        dlg = IssueTicketDialog(sessions=manual_sessions, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.payload:

            def _ok(res: dict[str, Any]) -> None:
                self.refresh()
                tok = res.get("bearer_token")
                tid = str((res.get("ticket") or {}).get("ticket_id") or "")
                if isinstance(tok, str) and tok:
                    principal_hint = str(
                        (res.get("ticket") or {}).get("principal") or "agent"
                    ).split(":", 1)[-1]
                    rev = TicketRevealDialog(
                        ticket_id=tid,
                        access_token=tok,
                        mcp_url=self._mcp_url,
                        label_hint=principal_hint,
                        parent=self,
                    )
                    rev.exec()

            self._dispatcher.submit(
                lambda: self._api.issue_ticket(dlg.payload),  # type: ignore[arg-type]
                on_success=_ok,
                on_error=lambda e: QMessageBox.warning(
                    self, "签发失败", format_client_error(e)
                ),
            )

    def _revoke_selected(self) -> None:
        t = self._selected()
        if t is None:
            QMessageBox.information(self, "提示", "请先选中一条票据。")
            return
        tid = str(t.get("ticket_id") or "")
        if t.get("status") == "revoked":
            QMessageBox.information(
                self, "提示", "该票据已处于 revoked 状态，可直接点击「删除票据」清理。"
            )
            return
        if (
            QMessageBox.question(
                self,
                "吊销票据",
                f"确定立即吊销票据 {tid} 吗？对应客户端会话将立即失效。",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        self._dispatcher.submit(
            lambda: self._api.revoke_ticket(
                ticket_id=tid, operation_id=generate_operation_id("op_rev")
            ),
            on_success=lambda _r: self.refresh(),
            on_error=lambda e: QMessageBox.warning(
                self, "吊销失败", format_client_error(e)
            ),
        )

    def _delete_selected(self) -> None:
        t = self._selected()
        if t is None:
            QMessageBox.information(self, "提示", "请先选中一条要删除的票据。")
            return
        tid = str(t.get("ticket_id") or "")
        st = str(t.get("status") or "")
        if st == "active":
            if (
                QMessageBox.question(
                    self,
                    "吊销并永久删除票据",
                    f"票据 {tid} 当前处于有效 (active) 状态。删除前将先自动吊销该票据，随后永久删除，确认继续吗？",
                )
                != QMessageBox.StandardButton.Yes
            ):
                return

            def _revoke_then_delete() -> dict[str, Any]:
                self._api.revoke_ticket(
                    ticket_id=tid, operation_id=generate_operation_id("op_rev_del")
                )
                return self._api.delete_ticket(
                    ticket_id=tid, operation_id=generate_operation_id("op_tkt_del")
                )

            self._dispatcher.submit(
                _revoke_then_delete,
                on_success=lambda _r: self.refresh(),
                on_error=lambda e: QMessageBox.warning(
                    self, "删除票据失败", format_client_error(e)
                ),
            )
            return

        if (
            QMessageBox.question(
                self,
                "永久删除票据",
                f"确定永久删除票据 {tid}（当前状态：{st}）吗？此操作不可恢复。",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        self._dispatcher.submit(
            lambda: self._api.delete_ticket(
                ticket_id=tid, operation_id=generate_operation_id("op_tkt_del")
            ),
            on_success=lambda _r: self.refresh(),
            on_error=lambda e: QMessageBox.warning(
                self, "删除票据失败", format_client_error(e)
            ),
        )
