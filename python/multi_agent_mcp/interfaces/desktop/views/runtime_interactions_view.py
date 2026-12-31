"""Native PySide6 Runtime Interactions console view for live native Ask (`user_input`) and Approve (`permission`)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSplitter,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from multi_agent_mcp.interfaces.desktop.api_client import (
    DesktopApiClient,
    generate_operation_id,
)
from multi_agent_mcp.interfaces.desktop.sse_worker import (
    AsyncTaskDispatcher,
    format_client_error,
)
from multi_agent_mcp.interfaces.desktop.theme import (
    apply_mono_style,
    configure_table_columns,
    make_status_item,
    make_table_item,
    plain_label,
    style_table,
)

_KIND_LABELS: dict[str, str] = {
    "permission": "待授权 (Approve)",
    "user_input": "待回答 (Ask)",
}

_SCOPE_LABELS: dict[str, str] = {
    "once": "仅本次",
    "turn": "本轮",
    "session": "本会话",
    "persistent_rule": "永久规则 [请仔细核对]",
}

_TURN_EFFECT_LABELS: dict[str, str] = {
    "continue_allowed": "不强制中止本轮",
    "abort_turn": "将中止当前回合",
    "unknown": "回合影响未知",
}


class RuntimeInteractionsView(QWidget):
    """Dedicated human-in-the-loop view for native CLI permission approvals and user questions."""

    def __init__(
        self,
        *,
        api: DesktopApiClient,
        dispatcher: AsyncTaskDispatcher,
        on_pending_count_changed: Callable[[int], None] | None = None,
        on_open_native_conversation: Callable[[str], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._api = api
        self._dispatcher = dispatcher
        self._on_pending_count_changed = on_pending_count_changed
        self._on_open_native = on_open_native_conversation
        self._items: list[dict[str, Any]] = []
        self._selected_id: str | None = None
        self._last_revision: int = -1
        self._last_instance_id: str | None = None
        self._detail_seq: int = 0
        self._list_seq: int = 0

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(
            plain_label("运行交互（原生授权与提问）", object_name="PageTitle")
        )
        top.addStretch(1)

        self._kind_filter = QComboBox()
        self._kind_filter.addItem("全部待处理", "")
        self._kind_filter.addItem("仅待授权 (permission)", "permission")
        self._kind_filter.addItem("仅待回答 (user_input)", "user_input")
        self._kind_filter.currentIndexChanged.connect(self.refresh)
        top.addWidget(self._kind_filter)

        btn_ref = QPushButton("刷新")
        btn_ref.clicked.connect(self.refresh)
        top.addWidget(btn_ref)
        root.addLayout(top)

        root.addWidget(
            plain_label(
                "所有标题、命令、路径与选项均按不可信纯文本展示。关闭窗口或切换标签不会提交任何决定；"
                "涉及持久规则或中止回合的选项会明确标注影响范围。",
                object_name="Muted",
                word_wrap=True,
            )
        )

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)

        # Left pane: pending summaries (zero raw command/question content)
        left_w = QWidget()
        left_w.setMinimumWidth(300)
        left_lay = QVBoxLayout(left_w)
        left_lay.setContentsMargins(0, 0, 8, 0)
        self._table = QTableWidget(0, 6)
        self._table.setHorizontalHeaderLabels(
            ["类型", "会话", "软件 / 主机", "状态", "剩余时间", "交互 ID"]
        )
        style_table(self._table)
        configure_table_columns(
            self._table,
            [
                ("contents", None),
                ("interactive", 132),
                ("interactive", 118),
                ("contents", None),
                ("contents", None),
                ("stretch", None),
            ],
        )
        self._table.currentCellChanged.connect(self._on_row_changed)
        left_lay.addWidget(self._table, 1)
        splitter.addWidget(left_w)

        # Right pane: frozen typed detail & explicit human decision controls
        self._detail_scroll = QScrollArea()
        self._detail_scroll.setMinimumWidth(360)
        self._detail_scroll.setWidgetResizable(True)
        self._detail_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._reset_detail_pane("请在左侧选择一条待处理的原生请求。")
        splitter.addWidget(self._detail_scroll)

        splitter.setStretchFactor(0, 5)
        splitter.setStretchFactor(1, 6)
        splitter.setSizes([460, 560])
        root.addWidget(splitter, 1)

    def clear_state(self) -> None:
        """Clear stale selection and drafts on server/identity switch."""
        self._list_seq += 1
        self._items = []
        self._selected_id = None
        self._last_revision = -1
        self._last_instance_id = None
        self._table.setRowCount(0)
        self._reset_detail_pane("连接状态已重置，请刷新。")

    def refresh(self) -> None:
        self._list_seq += 1
        seq = self._list_seq
        kind_val = str(self._kind_filter.currentData() or "") or None

        def _work() -> dict[str, Any]:
            return self._api.list_runtime_interactions(kind=kind_val, limit=100)

        def _ok(res: dict[str, Any]) -> None:
            if seq != self._list_seq:
                return
            inst = str(res.get("instance_id") or "")
            rev = int(res.get("revision", 0))
            if self._last_instance_id is not None and inst != self._last_instance_id:
                self._selected_id = None
                self._reset_detail_pane("正在切换连接…")
            self._last_instance_id = inst
            self._last_revision = rev

            pending_cnt = int(res.get("pending_count", 0))
            if self._on_pending_count_changed is not None:
                self._on_pending_count_changed(pending_cnt)

            self._items = list(res.get("interactions") or [])
            prev_sel = self._selected_id
            self._table.blockSignals(True)
            self._table.setRowCount(len(self._items))
            restore_row = -1
            for r, it in enumerate(self._items):
                iid = str(it.get("interaction_id") or "")
                if iid == prev_sel:
                    restore_row = r
                kind_raw = str(it.get("kind") or "")
                kind_str = _KIND_LABELS.get(kind_raw, kind_raw)
                rem_sec = max(0, int(it.get("remaining_ms", 0)) // 1000)
                rem_str = f"{rem_sec // 60}m {rem_sec % 60}s"
                self._table.setItem(
                    r,
                    0,
                    make_status_item(
                        kind_str, "warn" if kind_raw == "permission" else "info"
                    ),
                )
                sess_name = str(it.get("session_name") or "")
                self._table.setItem(r, 1, make_table_item(sess_name, tooltip=sess_name))
                host_txt = f"{it.get('driver_kind') or '-'} · {it.get('host_label') or 'local'}"
                self._table.setItem(r, 2, make_table_item(host_txt, tooltip=host_txt))
                st_val = str(it.get("status") or "")
                self._table.setItem(
                    r,
                    3,
                    make_status_item(
                        st_val, "warn" if st_val == "pending" else "muted"
                    ),
                )
                self._table.setItem(
                    r,
                    4,
                    make_table_item(
                        rem_str, mono=True, align=Qt.AlignmentFlag.AlignCenter
                    ),
                )
                self._table.setItem(r, 5, make_table_item(iid, tooltip=iid, mono=True))
            selected = restore_row if restore_row >= 0 else 0
            if self._items:
                self._table.setCurrentCell(selected, 0)
            self._table.blockSignals(False)
            if not self._items:
                self._selected_id = None
                self._reset_detail_pane("当前没有待处理的原生授权或提问请求。")
                return

            current = self._items[selected]
            card = self._detail_scroll.widget()
            if isinstance(card, _InteractionCard) and card.matches(current):
                return
            self._load_detail(current["interaction_id"])

        def _err(exc: BaseException) -> None:
            if seq != self._list_seq:
                return
            self._reset_detail_pane(f"加载运行交互失败：{format_client_error(exc)}")

        self._dispatcher.submit(_work, on_success=_ok, on_error=_err)

    def _on_row_changed(self, row: int, _col: int, _pr: int, _pc: int) -> None:
        if 0 <= row < len(self._items):
            iid = str(self._items[row].get("interaction_id") or "")
            if iid and iid != self._selected_id:
                self._load_detail(iid)
        else:
            self._selected_id = None
            self._reset_detail_pane("请在左侧选择一条待处理的原生请求。")

    def _load_detail(self, interaction_id: str) -> None:
        self._selected_id = interaction_id
        self._reset_detail_pane("正在读取交互详情…")
        seq = self._detail_seq

        def _work() -> dict[str, Any]:
            return self._api.get_runtime_interaction_detail(
                interaction_id=interaction_id
            )

        def _ok(res: dict[str, Any]) -> None:
            if seq != self._detail_seq or interaction_id != self._selected_id:
                return
            detail = res.get("interaction")
            if (
                not isinstance(detail, dict)
                or detail.get("interaction_id") != interaction_id
            ):
                self._reset_detail_pane("交互详情不可用。")
                return
            self._replace_detail(
                _InteractionCard(
                    detail,
                    self._dispatch_submit,
                    on_open_native_conversation=self._on_open_native,
                )
            )

        def _err(exc: BaseException) -> None:
            if seq != self._detail_seq:
                return
            self._reset_detail_pane(f"读取交互详情失败：{format_client_error(exc)}")

        self._dispatcher.submit(_work, on_success=_ok, on_error=_err)

    def _replace_detail(self, widget: QWidget) -> None:
        previous = self._detail_scroll.takeWidget()
        if previous is not None:
            previous.setEnabled(False)
            previous.hide()
            previous.deleteLater()
        self._detail_scroll.setWidget(widget)

    def _reset_detail_pane(self, message: str) -> None:
        self._detail_seq += 1
        self._replace_detail(plain_label(message, object_name="Muted", word_wrap=True))

    def _dispatch_submit(
        self,
        card: _InteractionCard,
        response: dict[str, Any],
    ) -> None:
        if (
            self._detail_scroll.widget() is not card
            or self._selected_id != card.interaction_id
            or not card.isEnabled()
        ):
            return
        card.setEnabled(False)
        op_id = generate_operation_id("op_ri")
        interaction_id, version = card.interaction_id, card.version

        def _work() -> dict[str, Any]:
            return self._api.submit_runtime_interaction_response(
                interaction_id=interaction_id,
                operation_id=op_id,
                expected_version=version,
                response=response,
            )

        def _ok(_res: dict[str, Any]) -> None:
            if self._detail_scroll.widget() is card:
                self._reset_detail_pane("已提交，正在更新交互状态…")
                self.refresh()

        def _err(exc: BaseException) -> None:
            if self._detail_scroll.widget() is not card:
                return
            card.setEnabled(True)
            QMessageBox.warning(self, "提交决定失败", format_client_error(exc))
            self.refresh()

        self._dispatcher.submit(_work, on_success=_ok, on_error=_err)


class _InteractionCard(QWidget):
    """One immutable native request identity and its own editable response."""

    def __init__(
        self,
        detail: dict[str, Any],
        submit: Callable[[_InteractionCard, dict[str, Any]], None],
        *,
        on_open_native_conversation: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__()
        self.interaction_id = detail["interaction_id"]
        self.version = detail["version"]
        self.status = detail["status"]
        self._submit = submit
        self._on_open_native = on_open_native_conversation
        self._grant_checkboxes: dict[str, QCheckBox] = {}
        self._scope_combo: QComboBox | None = None
        self._question_controls: list[dict[str, Any]] = []
        self._detail_layout = QVBoxLayout(self)
        self._detail_layout.setContentsMargins(10, 0, 6, 10)
        self._detail_layout.setSpacing(10)
        self._render_detail(detail)

    def matches(self, summary: dict[str, Any]) -> bool:
        return (self.interaction_id, self.version, self.status) == (
            summary["interaction_id"],
            summary["version"],
            summary["status"],
        )

    def _render_detail(self, detail: dict[str, Any]) -> None:
        status = self.status
        kind = str(detail.get("kind") or "")
        can_respond = bool(detail.get("can_respond", False))

        # Header metadata (pure plain text)
        meta_box = QGroupBox("原生运行上下文")
        ml = QVBoxLayout(meta_box)
        ml.addWidget(
            plain_label(
                f"会话：{detail.get('session_name')} ({detail.get('session_id')}) · "
                f"环境：{detail.get('agent_name')} ({detail.get('driver_kind')}) · "
                f"主机：{detail.get('host_label') or 'local'}",
                word_wrap=True,
                selectable=True,
            )
        )
        ws = detail.get("workspace_root") or "-"
        ml.addWidget(
            plain_label(
                f"工作目录：{ws} · 原生方法：{detail.get('native_method') or '-'} · "
                f"状态：{status} (v{self.version})",
                object_name="Muted",
                word_wrap=True,
                selectable=True,
            )
        )
        sid = str(detail.get("session_id") or "")
        if sid and self._on_open_native is not None:
            link_row = QHBoxLayout()
            link_row.setContentsMargins(0, 2, 0, 0)
            btn_native = QPushButton("查看原生对话上下文 ↗")
            btn_native.setProperty("variant", "native_subtle")
            btn_native.setAutoDefault(False)
            btn_native.setDefault(False)
            btn_native.clicked.connect(
                lambda _c=False, target_sid=sid: self._on_open_native(target_sid)  # type: ignore[misc]
            )
            link_row.addWidget(btn_native)
            link_row.addStretch(1)
            ml.addLayout(link_row)
        self._detail_layout.addWidget(meta_box)

        if not can_respond:
            end_reason = detail.get("end_reason") or ""
            end_detail = detail.get("end_detail") or ""
            self._detail_layout.addWidget(
                plain_label(
                    f"该交互当前状态为 {status}，不可再次提交决定。"
                    + (f"（原因：{end_reason} {end_detail}）" if end_reason else ""),
                    object_name="WarningBanner",
                    word_wrap=True,
                )
            )
            self._detail_layout.addStretch(1)
            return

        if kind == "permission" and isinstance(detail.get("permission"), dict):
            self._render_permission_card(detail["permission"])
        elif kind == "user_input" and isinstance(detail.get("user_input"), dict):
            self._render_user_input_card(detail["user_input"])
        else:
            self._detail_layout.addWidget(
                plain_label("未知交互载荷类型。", object_name="Muted")
            )
        self._detail_layout.addStretch(1)

    def _render_permission_card(self, perm: dict[str, Any]) -> None:
        if not perm["can_allow"]:
            self._detail_layout.addWidget(
                plain_label(
                    "本次仅可拒绝或取消。原生选项受限，或授权范围无法完整核对。",
                    object_name="WarningBanner",
                    word_wrap=True,
                )
            )
        if perm.get("human_only"):
            self._detail_layout.addWidget(
                plain_label(
                    "原生标记：此操作必须由真实人类单次确认。",
                    object_name="WarningBanner",
                    word_wrap=True,
                )
            )

        info_box = QGroupBox(f"待授权操作：{perm.get('action') or '-'}")
        il = QVBoxLayout(info_box)
        il.addWidget(
            plain_label(str(perm.get("summary") or ""), word_wrap=True, selectable=True)
        )
        if perm.get("reason"):
            il.addWidget(
                plain_label(
                    f"原生理由：{perm['reason']}",
                    object_name="Muted",
                    word_wrap=True,
                    selectable=True,
                )
            )
        target_box = QPlainTextEdit()
        target_box.setReadOnly(True)
        apply_mono_style(target_box, read_only=True)
        target_box.setMaximumHeight(150)
        target_lines = [str(perm.get("target") or "")]
        for td in perm.get("target_details") or ():
            target_lines.append(str(td))
        target_box.setPlainText("\n".join(target_lines))
        il.addWidget(target_box)
        self._detail_layout.addWidget(info_box)

        if perm.get("mode") == "subset":
            sub_box = QGroupBox("选择授予的权限子集与作用域")
            sl = QVBoxLayout(sub_box)
            for g in perm.get("grant_items") or ():
                gk = str(g.get("grant_key") or "")
                cb = QCheckBox(str(g.get("label") or gk))
                cb.setChecked(False)
                cb.setEnabled(perm["can_allow"])
                if g.get("detail"):
                    cb.setToolTip(str(g["detail"]))
                self._grant_checkboxes[gk] = cb
                sl.addWidget(cb)
            scope_row = QHBoxLayout()
            scope_row.addWidget(plain_label("作用范围："))
            self._scope_combo = QComboBox()
            for sc in perm.get("scope_choices") or ():
                self._scope_combo.addItem(
                    str(sc.get("label") or sc.get("scope_key")),
                    str(sc.get("scope_key") or ""),
                )
            scope_row.addWidget(self._scope_combo, 1)
            sl.addLayout(scope_row)

            btn_row = QHBoxLayout()
            btn_submit = QPushButton("提交所选权限")
            btn_submit.setEnabled(perm["can_allow"])
            btn_submit.setAutoDefault(False)
            btn_submit.setDefault(False)
            btn_submit.clicked.connect(
                lambda _c=False: self._submit_subset(empty_reject=False)
            )
            btn_row.addWidget(btn_submit)
            if perm.get("allow_empty_grants"):
                btn_deny = QPushButton("全部拒绝（空权限）")
                btn_deny.setProperty("variant", "danger")
                btn_deny.setAutoDefault(False)
                btn_deny.setDefault(False)
                btn_deny.clicked.connect(
                    lambda _c=False: self._submit_subset(empty_reject=True)
                )
                btn_row.addWidget(btn_deny)
            btn_row.addStretch(1)
            sl.addLayout(btn_row)
            self._detail_layout.addWidget(sub_box)
            return

        # Discrete permission options (ZERO default/Enter auto-allow!)
        opt_box = QGroupBox("原生可选决定（请明确点击一项）")
        ol = QVBoxLayout(opt_box)
        can_allow = perm["can_allow"]
        for opt in perm.get("options") or ():
            okey = str(opt.get("option_key") or "")
            dec = str(opt.get("decision") or "")
            scope = _SCOPE_LABELS.get(
                str(opt.get("scope") or ""), str(opt.get("scope") or "")
            )
            te = _TURN_EFFECT_LABELS.get(
                str(opt.get("turn_effect") or ""), str(opt.get("turn_effect") or "")
            )
            btn = QPushButton(f"{opt.get('label') or okey}  [{scope} · {te}]")
            btn.setAutoDefault(False)
            btn.setDefault(False)
            if dec in {"deny", "cancel"}:
                btn.setProperty("variant", "danger")
            elif dec == "allow" and not can_allow:
                btn.setEnabled(False)
            btn.clicked.connect(
                lambda _c=False, k=okey: self._submit_discrete_permission(k)
            )
            ol.addWidget(btn)
            if opt.get("detail"):
                ol.addWidget(
                    plain_label(
                        f"规则/详情：{opt['detail']}",
                        object_name="Muted",
                        word_wrap=True,
                        selectable=True,
                    )
                )
        self._detail_layout.addWidget(opt_box)

    def _render_user_input_card(self, ureq: dict[str, Any]) -> None:
        if ureq.get("control_char_warning"):
            self._detail_layout.addWidget(
                plain_label(
                    "提示：问题文本包含特殊控制字符，请按纯文本谨慎核对。",
                    object_name="WarningBanner",
                    word_wrap=True,
                )
            )
        self._detail_layout.addWidget(
            plain_label(
                f"{ureq.get('title') or '原生提问'}（回答将直接提交给原生 Agent 运行时处理）",
                word_wrap=True,
                selectable=True,
            )
        )

        for q in ureq.get("questions") or ():
            qk = str(q.get("question_key") or "")
            q_type = str(q.get("input_type") or "free_text")
            req_tag = " [必填]" if q.get("required") else " [选填]"
            q_box = QGroupBox(f"{q.get('title') or qk}{req_tag}")
            ql = QVBoxLayout(q_box)
            if q.get("description"):
                ql.addWidget(
                    plain_label(
                        str(q["description"]),
                        object_name="Muted",
                        word_wrap=True,
                        selectable=True,
                    )
                )
            ctrl: dict[str, Any] = {
                "input_type": q_type,
                "question_key": qk,
                "required": bool(q.get("required", True)),
            }
            if q_type == "single_select":
                grp = QButtonGroup(q_box)
                grp.setExclusive(True)
                radios: list[tuple[str, QRadioButton]] = []
                for opt in q.get("options") or ():
                    ok = str(opt.get("option_key") or "")
                    lbl = str(opt.get("label") or ok)
                    desc = str(opt.get("description") or "")
                    rb = QRadioButton(f"{lbl} — {desc}" if desc else lbl)
                    grp.addButton(rb)
                    ql.addWidget(rb)
                    radios.append((ok, rb))
                ctrl["radios"] = radios
                if q.get("allow_other"):
                    other = QLineEdit()
                    other.setPlaceholderText("可选：其他自由文本说明")
                    ql.addWidget(other)
                    ctrl["other_edit"] = other
            elif q_type == "multi_select":
                checks: list[tuple[str, QCheckBox]] = []
                for opt in q.get("options") or ():
                    ok = str(opt.get("option_key") or "")
                    lbl = str(opt.get("label") or ok)
                    desc = str(opt.get("description") or "")
                    cb = QCheckBox(f"{lbl} — {desc}" if desc else lbl)
                    ql.addWidget(cb)
                    checks.append((ok, cb))
                ctrl["checks"] = checks
                if q.get("allow_other"):
                    other = QLineEdit()
                    other.setPlaceholderText("可选：其他自由文本说明")
                    ql.addWidget(other)
                    ctrl["other_edit"] = other
            else:
                txt = QLineEdit()
                txt.setPlaceholderText("请输入回答（无预设值）")
                ql.addWidget(txt)
                ctrl["text_edit"] = txt

            self._question_controls.append(ctrl)
            self._detail_layout.addWidget(q_box)

        btn_row = QHBoxLayout()
        btn_send = QPushButton("提交回答")
        btn_send.setProperty("variant", "primary")
        btn_send.setAutoDefault(False)
        btn_send.setDefault(False)
        btn_send.clicked.connect(
            lambda _c=False: self._submit_user_input(action="accept")
        )
        btn_row.addWidget(btn_send)

        if ureq.get("supports_decline"):
            btn_dec = QPushButton("明确拒答 (decline)")
            btn_dec.setProperty("variant", "danger")
            btn_dec.setAutoDefault(False)
            btn_dec.setDefault(False)
            btn_dec.clicked.connect(
                lambda _c=False: self._submit_user_input(action="decline")
            )
            btn_row.addWidget(btn_dec)

        if ureq.get("supports_cancel"):
            btn_can = QPushButton("取消表单 (cancel)")
            btn_can.setAutoDefault(False)
            btn_can.setDefault(False)
            btn_can.clicked.connect(
                lambda _c=False: self._submit_user_input(action="cancel")
            )
            btn_row.addWidget(btn_can)

        btn_row.addStretch(1)
        self._detail_layout.addLayout(btn_row)

    def _submit_discrete_permission(self, option_key: str) -> None:
        self._submit(self, {"kind": "permission", "option_key": option_key})

    def _submit_subset(self, *, empty_reject: bool) -> None:
        grants = (
            []
            if empty_reject
            else [gk for gk, cb in self._grant_checkboxes.items() if cb.isChecked()]
        )
        scope_key = (
            str(self._scope_combo.currentData() or "turn")
            if self._scope_combo is not None
            else "turn"
        )
        self._submit(
            self, {"grant_keys": grants, "kind": "permission", "scope_key": scope_key}
        )

    def _submit_user_input(self, *, action: str) -> None:
        if action == "decline":
            payload: dict[str, Any] = {"kind": "decline"}
        elif action == "cancel":
            payload = {"kind": "cancel"}
        else:
            answers: list[dict[str, Any]] = []
            for ctrl in self._question_controls:
                qk = str(ctrl["question_key"])
                q_type = str(ctrl["input_type"])
                opt_keys: list[str] = []
                txt: str | None = None
                if q_type == "single_select":
                    for ok, rb in ctrl.get("radios") or ():
                        if rb.isChecked():
                            opt_keys.append(ok)
                            break
                    other_ed = ctrl.get("other_edit")
                    if isinstance(other_ed, QLineEdit) and other_ed.text().strip():
                        txt = other_ed.text().strip()
                elif q_type == "multi_select":
                    for ok, cb in ctrl.get("checks") or ():
                        if cb.isChecked():
                            opt_keys.append(ok)
                    other_ed = ctrl.get("other_edit")
                    if isinstance(other_ed, QLineEdit) and other_ed.text().strip():
                        txt = other_ed.text().strip()
                else:
                    ted = ctrl.get("text_edit")
                    if isinstance(ted, QLineEdit) and ted.text().strip():
                        txt = ted.text().strip()
                if opt_keys or (txt is not None and txt != ""):
                    entry: dict[str, Any] = {"question_key": qk}
                    if opt_keys:
                        entry["option_keys"] = opt_keys
                    if txt is not None and txt != "":
                        entry["text"] = txt
                    answers.append(entry)
            payload = {"answers": answers, "kind": "user_input"}

        self._submit(self, payload)
