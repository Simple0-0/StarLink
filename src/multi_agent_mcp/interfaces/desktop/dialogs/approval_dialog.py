"""Human one-click Approval Review dialog: full uncollapsed preview, editable final draft, draft probe invalidation, dual SHA-256 verification."""

from __future__ import annotations

import json
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from multi_agent_mcp.domain.model.agent import (
    DANGEROUS_PERMISSION_MODES,
    DRIVER_ALL_PERMISSION_MODES,
    MAX_LIVE_SESSIONS_LIMIT,
    AgentDriverKind,
)
from multi_agent_mcp.domain.model.approval import compute_approval_payload_sha256
from multi_agent_mcp.interfaces.desktop.api_client import (
    DesktopApiClient,
    generate_operation_id,
)
from multi_agent_mcp.interfaces.desktop.dialogs.agent_dialog import _parse_kv_lines
from multi_agent_mcp.interfaces.desktop.dialogs.driver_options_widget import (
    PERMISSION_MODE_LABELS,
)
from multi_agent_mcp.interfaces.desktop.sse_worker import (
    AsyncTaskDispatcher,
    format_client_error,
)
from multi_agent_mcp.interfaces.desktop.theme import format_ts_ms, plain_label


class ApprovalReviewDialog(QDialog):
    """Operator review dialog for `register_agent` and `add_workspace` approval requests.

    Guarantees:
    - ZERO automatic command execution on open; static PlainText preview only.
    - Full uncollapsed display of original untrusted request + SHA-256 + shared-instance scope notice.
    - Editable final draft (`add_workspace` strictly limited to workspace fields; `register_agent` allows editing all business fields & binding secret refs).
    - Optional operator-initiated `probe-draft` invalidated immediately on ANY field edit.
    - Submits dual digests (`expected_original_sha256` & `expected_final_sha256`) + `expected_target_agent_version`.
    - Explicit reason required for rejection.
    """

    def __init__(
        self,
        *,
        api: DesktopApiClient,
        dispatcher: AsyncTaskDispatcher,
        detail: dict[str, Any],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._api = api
        self._dispatcher = dispatcher
        self._detail = detail
        self._approval: dict[str, Any] = dict(detail.get("approval") or {})
        self._target_agent: dict[str, Any] | None = detail.get("target_agent")
        self._secret_names: list[str] = list(detail.get("available_secret_refs") or [])
        self._request_id = str(self._approval.get("request_id") or "")
        self._kind = str(self._approval.get("kind") or "register_agent")
        self._session_creation = (
            self._approval["original_payload"].get("session_creation")
            if self._kind == "add_workspace"
            else None
        )
        self._status = str(self._approval.get("status") or "pending")
        self._orig_sha = str(self._approval.get("original_payload_sha256") or "")
        self._is_pending = self._status == "pending"
        self._last_probe_sha: str | None = None
        self._mode_checkboxes: dict[str, QCheckBox] = {}
        self._decided: bool = False

        self.setWindowTitle(f"审批详情 · {self._request_id} ({self._kind})")
        self.setMinimumSize(780, 680)

        outer = QVBoxLayout(self)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        body_w = QWidget()
        body = QVBoxLayout(body_w)
        body.setSpacing(10)

        # Scope & Drift Notices
        body.addWidget(
            plain_label(
                str(
                    detail.get("scope_notice")
                    or "重要：批准后的执行环境与工作区面向整个实例共享，申请人不会获得专属特权。"
                ),
                object_name="WarningBanner",
                word_wrap=True,
            )
        )
        if detail.get("target_agent_version_drifted"):
            drift_lbl = plain_label(
                "警告：目标 RegisteredAgent 的配置版本在申请提交后已发生变更！请仔细核对当前目标环境信息，确认无误后再提交批准。",
                object_name="WarningBanner",
                word_wrap=True,
            )
            drift_lbl.setStyleSheet("color: #DC2626; font-weight: 700;")
            body.addWidget(drift_lbl)

        # Metadata box
        meta_box = QGroupBox("申请元数据（系统事实）")
        mf = QFormLayout(meta_box)
        req_info = self._approval.get("requester") or {}
        mf.addRow("申请单号", plain_label(self._request_id, selectable=True))
        mf.addRow("类型 / 状态", plain_label(f"{self._kind} · {self._status}"))
        mf.addRow(
            "申请人快照",
            plain_label(
                f"{req_info.get('session_name')} ({req_info.get('session_id')}) · "
                f"所属 {req_info.get('agent_name')} · 状态: {req_info.get('status')}",
                word_wrap=True,
            ),
        )
        mf.addRow(
            "提交 / 过期时间",
            plain_label(
                f"{format_ts_ms(self._approval.get('created_at_ms'))}  →  "
                f"{format_ts_ms(self._approval.get('expires_at_ms'))}"
            ),
        )
        mf.addRow(
            "原始申请摘要 (SHA-256)", plain_label(self._orig_sha, selectable=True)
        )
        if self._approval.get("decided_by_actor"):
            mf.addRow(
                "审批结果",
                plain_label(
                    f"{self._approval.get('decided_by_actor')} @ "
                    f"{format_ts_ms(self._approval.get('decided_at_ms'))} · "
                    f"理由: {self._approval.get('decision_reason') or '（无）'}",
                    word_wrap=True,
                ),
            )
        body.addWidget(meta_box)

        # Uncollapsed Original Untrusted Proposal (PlainText)
        orig_box = QGroupBox("原始申请内容（不可信 Agent 提交，永久不可变，完整展示）")
        ov = QVBoxLayout(orig_box)
        orig_payload = self._approval.get("original_payload") or {}
        reason_txt = str(orig_payload.get("reason") or "")
        if reason_txt:
            ov.addWidget(
                plain_label(f"申请人说明（不可信文本）：{reason_txt}", word_wrap=True)
            )
        self._orig_view = QPlainTextEdit()
        self._orig_view.setReadOnly(True)
        self._orig_view.setMaximumHeight(160)
        self._orig_view.setPlainText(
            json.dumps(orig_payload, ensure_ascii=False, indent=2)
        )
        ov.addWidget(self._orig_view)
        body.addWidget(orig_box)

        # Editable Final Payload Box
        if self._kind == "register_agent":
            self._build_register_agent_editor(body, orig_payload)
        elif self._session_creation is not None:
            self._build_session_review(body, self._session_creation)
        else:
            self._build_add_workspace_editor(body, orig_payload)

        # Optional Draft Probe Panel (operator-initiated only, invalidated on any edit!)
        self._probe_box = QGroupBox(
            "可选：草稿连通性探测（零自动执行，仅在您点击后执行）"
        )
        pv = QVBoxLayout(self._probe_box)
        prow = QHBoxLayout()
        self._btn_probe = QPushButton("对当前最终草稿执行连通探测")
        self._btn_probe.setEnabled(self._is_pending)
        self._btn_probe.clicked.connect(self._run_draft_probe)
        prow.addWidget(self._btn_probe)
        self._probe_badge = plain_label("未探测", object_name="Muted")
        prow.addWidget(self._probe_badge, 1)
        pv.addLayout(prow)
        self._probe_output = QPlainTextEdit()
        self._probe_output.setReadOnly(True)
        self._probe_output.setMaximumHeight(110)
        pv.addWidget(self._probe_output)
        body.addWidget(self._probe_box)

        body.addStretch(1)
        scroll.setWidget(body_w)
        outer.addWidget(scroll, 1)

        # Decision bar
        foot = QHBoxLayout()
        if self._kind == "register_agent" and self._is_pending:
            self._refresh_models_cb = QCheckBox("批准后异步刷新模型目录")
            self._refresh_models_cb.setChecked(True)
            foot.addWidget(self._refresh_models_cb)
        else:
            self._refresh_models_cb = None
        foot.addStretch(1)

        if self._is_pending:
            self._btn_reject = QPushButton("拒绝申请...")
            self._btn_reject.setProperty("variant", "danger")
            self._btn_reject.clicked.connect(self._on_reject)
            foot.addWidget(self._btn_reject)

            self._btn_approve = QPushButton(
                "批准并创建会话"
                if self._session_creation is not None
                else "确认并一键批准"
            )
            self._btn_approve.setProperty("variant", "primary")
            self._btn_approve.clicked.connect(self._on_approve)
            foot.addWidget(self._btn_approve)

        btn_close = QPushButton("关闭")
        btn_close.clicked.connect(self.accept if self._decided else self.reject)
        foot.addWidget(btn_close)
        outer.addLayout(foot)

    @property
    def decided(self) -> bool:
        return self._decided

    @property
    def probe_valid(self) -> bool:
        return self._last_probe_sha is not None

    def _invalidate_probe(self, *_args: Any) -> None:
        if self._last_probe_sha is not None:
            self._last_probe_sha = None
            self._probe_badge.setObjectName("StatusPillWarn")
            self._probe_badge.setText("草稿已修改，旧探测结果已失效（可重新探测）")
            self._probe_badge.style().polish(self._probe_badge)

    def _build_register_agent_editor(
        self, body: QVBoxLayout, orig: dict[str, Any]
    ) -> None:
        src = self._approval.get("final_payload") or orig
        box = QGroupBox("最终批准内容（审核并可按需修改后落库）")
        form = QFormLayout(box)

        self._reg_name = QLineEdit(str(src.get("name") or ""))
        self._reg_name.textChanged.connect(self._invalidate_probe)
        form.addRow("环境名称 *", self._reg_name)

        self._reg_desc = QLineEdit(str(src.get("description") or ""))
        self._reg_desc.textChanged.connect(self._invalidate_probe)
        form.addRow("描述", self._reg_desc)

        self._reg_driver = QComboBox()
        for label, val in [
            ("claude_code", "claude_code"),
            ("antigravity_cli", "antigravity_cli"),
            ("codex", "codex"),
            ("opencode", "opencode"),
        ]:
            self._reg_driver.addItem(label, val)
        dk = str(src.get("driver_kind") or "claude_code")
        idx = self._reg_driver.findData(dk)
        if idx >= 0:
            self._reg_driver.setCurrentIndex(idx)
        self._reg_driver.currentIndexChanged.connect(self._on_reg_driver_changed)
        form.addRow("驱动类型 *", self._reg_driver)

        transport = src.get("transport") or {}
        self._reg_tkind = QComboBox()
        self._reg_tkind.addItem("本机原生进程 (local_process)", "local_process")
        self._reg_tkind.addItem("SSH 远端 POSIX 进程 (ssh_process)", "ssh_process")
        tidx = self._reg_tkind.findData(str(transport.get("kind") or "local_process"))
        if tidx >= 0:
            self._reg_tkind.setCurrentIndex(tidx)
        self._reg_tkind.currentIndexChanged.connect(self._invalidate_probe)
        form.addRow("执行传输 *", self._reg_tkind)

        self._reg_ssh_host = QLineEdit(str(transport.get("host") or ""))
        self._reg_ssh_host.textChanged.connect(self._invalidate_probe)
        form.addRow("SSH 主机", self._reg_ssh_host)
        self._reg_ssh_port = QSpinBox()
        self._reg_ssh_port.setRange(1, 65535)
        self._reg_ssh_port.setValue(int(transport.get("port") or 22))
        self._reg_ssh_port.valueChanged.connect(self._invalidate_probe)
        form.addRow("SSH 端口", self._reg_ssh_port)
        self._reg_ssh_user = QLineEdit(str(transport.get("username") or ""))
        self._reg_ssh_user.textChanged.connect(self._invalidate_probe)
        form.addRow("SSH 用户名", self._reg_ssh_user)
        self._reg_ssh_cred = QComboBox()
        self._reg_ssh_cred.setEditable(True)
        self._reg_ssh_cred.addItem("", "")
        for sname in self._secret_names:
            self._reg_ssh_cred.addItem(sname, sname)
        self._reg_ssh_cred.setCurrentText(str(transport.get("credential_ref") or ""))
        self._reg_ssh_cred.currentTextChanged.connect(self._invalidate_probe)
        form.addRow("SSH 私钥引用", self._reg_ssh_cred)

        ls = src.get("launch_spec") or {}
        self._reg_cmd = QPlainTextEdit(
            "\n".join(str(x) for x in (ls.get("command") or []))
        )
        self._reg_cmd.setMaximumHeight(60)
        self._reg_cmd.textChanged.connect(self._invalidate_probe)
        form.addRow("启动命令 (argv 每行一项) *", self._reg_cmd)

        self._reg_extra = QPlainTextEdit(
            "\n".join(str(x) for x in (ls.get("extra_args") or []))
        )
        self._reg_extra.setMaximumHeight(48)
        self._reg_extra.textChanged.connect(self._invalidate_probe)
        form.addRow("附加参数", self._reg_extra)

        self._reg_env = QPlainTextEdit(
            "\n".join(f"{k}={v}" for k, v in (ls.get("env") or {}).items())
        )
        self._reg_env.setMaximumHeight(52)
        self._reg_env.textChanged.connect(self._invalidate_probe)
        form.addRow("非密环境变量", self._reg_env)

        req_sec = orig.get("required_secret_names") or []
        self._reg_env_sec = QPlainTextEdit(
            "\n".join(f"{k}={v}" for k, v in (ls.get("env_secret_refs") or {}).items())
        )
        self._reg_env_sec.setPlaceholderText(
            f"声明需要密钥: {', '.join(req_sec) if req_sec else '无'}；可用引用: {', '.join(self._secret_names) or '无'}"
        )
        self._reg_env_sec.setMaximumHeight(52)
        self._reg_env_sec.textChanged.connect(self._invalidate_probe)
        form.addRow("密钥引用映射", self._reg_env_sec)

        cb = src.get("mcp_callback") or {}
        self._reg_cb_mode = QComboBox()
        for lbl, mv in [
            ("service_default", "service_default"),
            ("direct_url", "direct_url"),
            ("ssh_reverse_tunnel", "ssh_reverse_tunnel"),
        ]:
            self._reg_cb_mode.addItem(lbl, mv)
        cidx = self._reg_cb_mode.findData(str(cb.get("mode") or "service_default"))
        if cidx >= 0:
            self._reg_cb_mode.setCurrentIndex(cidx)
        self._reg_cb_mode.currentIndexChanged.connect(self._invalidate_probe)
        form.addRow("MCP 回调模式", self._reg_cb_mode)

        self._reg_cb_url = QLineEdit(str(cb.get("direct_url") or ""))
        self._reg_cb_url.textChanged.connect(self._invalidate_probe)
        form.addRow("直连 MCP URL", self._reg_cb_url)

        self._reg_max_live = QSpinBox()
        self._reg_max_live.setRange(1, MAX_LIVE_SESSIONS_LIMIT)
        self._reg_max_live.setValue(int(src.get("max_live_sessions") or 4))
        self._reg_max_live.valueChanged.connect(self._invalidate_probe)
        form.addRow("同时运行上限", self._reg_max_live)

        self._reg_default_model = QLineEdit(str(src.get("default_model") or ""))
        self._reg_default_model.textChanged.connect(self._invalidate_probe)
        form.addRow("推荐默认模型", self._reg_default_model)

        # Named workspaces table
        self._reg_ws_table = QTableWidget(0, 3)
        self._reg_ws_table.setHorizontalHeaderLabels(
            ["逻辑名称", "目标绝对路径 *", "用途说明"]
        )
        self._reg_ws_table.verticalHeader().setVisible(False)
        self._reg_ws_table.setMaximumHeight(130)
        wh = self._reg_ws_table.horizontalHeader()
        wh.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        wh.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        wh.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        for ws in src.get("workspaces") or []:
            r = self._reg_ws_table.rowCount()
            self._reg_ws_table.insertRow(r)
            self._reg_ws_table.setItem(
                r, 0, QTableWidgetItem(str(ws.get("name") or ""))
            )
            self._reg_ws_table.setItem(
                r, 1, QTableWidgetItem(str(ws.get("path") or ""))
            )
            self._reg_ws_table.setItem(
                r, 2, QTableWidgetItem(str(ws.get("description") or ""))
            )
        self._reg_ws_table.itemChanged.connect(self._invalidate_probe)
        form.addRow("具名工作区", self._reg_ws_table)

        ws_btn_row = QHBoxLayout()
        btn_add_r = QPushButton("+ 添加工作区")
        btn_add_r.clicked.connect(
            lambda: self._reg_ws_table.insertRow(self._reg_ws_table.rowCount())
        )
        btn_del_r = QPushButton("删除选中")
        btn_del_r.clicked.connect(
            lambda: (
                self._reg_ws_table.removeRow(self._reg_ws_table.currentRow())
                if self._reg_ws_table.currentRow() >= 0
                else None
            )
        )
        ws_btn_row.addWidget(btn_add_r)
        ws_btn_row.addWidget(btn_del_r)
        ws_btn_row.addStretch(1)
        form.addRow("", ws_btn_row)

        self._reg_modes_wrap = QWidget()
        self._reg_modes_lay = QVBoxLayout(self._reg_modes_wrap)
        self._reg_modes_lay.setContentsMargins(0, 0, 0, 0)
        self._reg_modes_lay.setSpacing(3)
        form.addRow("允许审批模式", self._reg_modes_wrap)
        self._populate_reg_modes(
            dk, selected=set(src.get("allowed_permission_modes") or [])
        )

        if not self._is_pending:
            box.setEnabled(False)
        body.addWidget(box)

    def _populate_reg_modes(self, dk_str: str, *, selected: set[str]) -> None:
        while self._reg_modes_lay.count():
            child = self._reg_modes_lay.takeAt(0)
            w = child.widget()
            if w is not None:
                w.deleteLater()
        self._mode_checkboxes.clear()
        try:
            dk = AgentDriverKind(dk_str)
        except ValueError:
            return
        for m in sorted(DRIVER_ALL_PERMISSION_MODES.get(dk, frozenset())):
            cb = QCheckBox(PERMISSION_MODE_LABELS.get(m, m))
            cb.setChecked(m in selected)
            if m in DANGEROUS_PERMISSION_MODES:
                cb.setStyleSheet("color: #DC2626; font-weight: 600;")
            cb.toggled.connect(self._invalidate_probe)
            self._reg_modes_lay.addWidget(cb)
            self._mode_checkboxes[m] = cb

    def _on_reg_driver_changed(self) -> None:
        self._invalidate_probe()
        dk = str(self._reg_driver.currentData() or "claude_code")
        self._populate_reg_modes(dk, selected=set())

    def _build_session_review(self, body: QVBoxLayout, intent: dict[str, Any]) -> None:
        box = QGroupBox("新增共享工作区并创建会话")
        form = QFormLayout(box)
        env = (self._target_agent or {}).get("agent") or {}

        def field(label: str, value: str) -> None:
            form.addRow(label, plain_label(value, word_wrap=True, selectable=True))

        field(
            "执行环境",
            f"{env.get('name', '')} ({self._approval.get('target_agent_id')})",
        )
        field("会话名称", intent["session"]["name"])
        field("会话描述", intent["description"] or "—")
        field("模型", intent["model"])
        field("运行参数", json.dumps(intent["runtime_config"], ensure_ascii=False))
        for index, entry in enumerate(intent["workspaces"]):
            role = "主目录" if index == 0 else f"附加目录 {index}"
            state = "申请新增" if entry["add"] else "已登记"
            field(f"{role} · {state}", f"{entry['name']}  —  {entry['path']}")
        if self._is_pending:
            form.addRow(
                plain_label(
                    "批准后会将申请目录加入该环境的共享目录，并按以上设置自动创建一个会话。要更改设置，请拒绝后重新申请。",
                    word_wrap=True,
                )
            )
        elif self._approval.get("resulting_session"):
            field("已创建会话", self._approval["resulting_session"]["id"])
        body.addWidget(box)

    def _build_add_workspace_editor(
        self, body: QVBoxLayout, orig: dict[str, Any]
    ) -> None:
        src = self._approval.get("final_payload") or orig
        box = QGroupBox(
            "最终追加工作区内容（仅修改工作区字段，绝不修改目标软件命令或主机）"
        )
        form = QFormLayout(box)

        ag_label = "（目标环境已不存在）"
        if self._target_agent is not None:
            aref = self._target_agent.get("agent") or {}
            ag_label = (
                f"{aref.get('name')} ({aref.get('id')}) · "
                f"v{self._target_agent.get('version')} · {self._target_agent.get('transport_kind')}"
            )
        form.addRow("目标执行环境", plain_label(ag_label, word_wrap=True))

        self._ws_name_edit = QLineEdit(str(src.get("workspace_name") or ""))
        self._ws_name_edit.textChanged.connect(self._invalidate_probe)
        form.addRow("逻辑名称 (workspace_name) *", self._ws_name_edit)

        prow = QHBoxLayout()
        self._ws_path_edit = QLineEdit(str(src.get("workspace_path") or ""))
        self._ws_path_edit.setPlaceholderText(
            "必填：目标环境中的规范绝对路径（若申请人未填请在此补齐）"
        )
        self._ws_path_edit.textChanged.connect(self._invalidate_probe)
        prow.addWidget(self._ws_path_edit, 1)
        if (
            self._target_agent
            and self._target_agent.get("transport_kind") == "local_process"
        ):
            btn_pick = QPushButton("浏览...")
            btn_pick.clicked.connect(self._pick_local_ws_dir)
            prow.addWidget(btn_pick)
        form.addRow("目标绝对路径 (workspace_path) *", prow)

        self._ws_desc_edit = QLineEdit(str(src.get("workspace_description") or ""))
        self._ws_desc_edit.textChanged.connect(self._invalidate_probe)
        form.addRow("用途说明", self._ws_desc_edit)

        if not self._is_pending:
            box.setEnabled(False)
        body.addWidget(box)

    def _pick_local_ws_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择工作区目录")
        if d:
            self._ws_path_edit.setText(d)

    def build_final_payload(self) -> dict[str, Any]:
        """Collect operator-confirmed final payload (strictly separated by approval kind)."""
        if self._session_creation is not None:
            return dict(self._approval["original_payload"])
        if self._kind == "add_workspace":
            return {
                "workspace_description": self._ws_desc_edit.text().strip(),
                "workspace_name": self._ws_name_edit.text().strip(),
                "workspace_path": self._ws_path_edit.text().strip(),
            }

        dk = str(self._reg_driver.currentData() or "claude_code")
        tk = str(self._reg_tkind.currentData() or "local_process")
        if tk == "local_process":
            transport: dict[str, Any] = {"kind": "local_process"}
        else:
            transport = {
                "credential_ref": self._reg_ssh_cred.currentText().strip() or None,
                "host": self._reg_ssh_host.text().strip(),
                "host_key_policy": "strict",
                "port": int(self._reg_ssh_port.value()),
                "remote_os": "posix",
                "kind": "ssh_process",
                "username": self._reg_ssh_user.text().strip(),
            }
        cmd = [x.strip() for x in self._reg_cmd.toPlainText().splitlines() if x.strip()]
        extra = [
            x.strip() for x in self._reg_extra.toPlainText().splitlines() if x.strip()
        ]
        env_map = _parse_kv_lines(self._reg_env.toPlainText())
        env_sec_map = _parse_kv_lines(self._reg_env_sec.toPlainText())
        cb_mode = str(self._reg_cb_mode.currentData() or "service_default")
        mcp_cb: dict[str, Any] = {"mode": cb_mode}
        if cb_mode == "direct_url":
            mcp_cb["direct_url"] = self._reg_cb_url.text().strip()
        ws_list: list[dict[str, str]] = []
        for r in range(self._reg_ws_table.rowCount()):
            n_it = self._reg_ws_table.item(r, 0)
            p_it = self._reg_ws_table.item(r, 1)
            d_it = self._reg_ws_table.item(r, 2)
            wn = n_it.text().strip() if n_it else ""
            wp = p_it.text().strip() if p_it else ""
            wd = d_it.text().strip() if d_it else ""
            if not wn and not wp and not wd:
                continue
            ws_list.append({"name": wn, "path": wp, "description": wd})
        modes = sorted(m for m, cb in self._mode_checkboxes.items() if cb.isChecked())
        return {
            "allowed_permission_modes": modes,
            "default_model": self._reg_default_model.text().strip() or None,
            "description": self._reg_desc.text().strip(),
            "driver_config": {"driver_kind": dk},
            "driver_kind": dk,
            "launch_spec": {
                "command": cmd,
                "env": env_map,
                "env_secret_refs": env_sec_map,
                "extra_args": extra,
            },
            "max_live_sessions": int(self._reg_max_live.value()),
            "mcp_callback": mcp_cb,
            "name": self._reg_name.text().strip(),
            "transport": transport,
            "wakeup_mode": "sdk_driver",
            "workspaces": ws_list,
        }

    def build_approve_request_body(
        self, *, operation_id: str | None = None
    ) -> dict[str, Any]:
        final_payload = self.build_final_payload()
        final_sha = compute_approval_payload_sha256(final_payload)
        target_ver: int | None = None
        if self._kind == "add_workspace" and self._target_agent is not None:
            target_ver = int(self._target_agent.get("version", 0))
        return {
            "expected_final_sha256": final_sha,
            "expected_original_sha256": self._orig_sha,
            "expected_target_agent_version": target_ver,
            "final_payload": final_payload,
            "operation_id": operation_id or generate_operation_id("op_apr_ok"),
            "refresh_models_after_approve": bool(
                self._refresh_models_cb is not None
                and self._refresh_models_cb.isChecked()
            ),
        }

    def _run_draft_probe(self) -> None:
        try:
            draft = self.build_final_payload()
        except ValueError as exc:
            QMessageBox.warning(self, "草稿格式错误", str(exc))
            return
        self._btn_probe.setEnabled(False)
        self._probe_badge.setObjectName("StatusPillInfo")
        self._probe_badge.setText("探测中...")
        self._probe_badge.style().polish(self._probe_badge)

        def _work() -> dict[str, Any]:
            return self._api.probe_control_approval_draft(
                request_id=self._request_id, draft_payload=draft
            )

        def _ok(res: dict[str, Any]) -> None:
            self._btn_probe.setEnabled(True)
            probe = res.get("probe") or {}
            reachable = bool(probe.get("reachable"))
            self._last_probe_sha = str(res.get("draft_sha256") or "")
            self._probe_badge.setObjectName(
                "StatusPillOk" if reachable else "StatusPillWarn"
            )
            self._probe_badge.setText(
                "当前草稿探测通过" if reachable else "当前草稿探测未通过"
            )
            self._probe_badge.style().polish(self._probe_badge)
            lines = [str(probe.get("summary") or "")]
            for chk in probe.get("checks") or []:
                mark = "✓" if chk.get("ok") else "✗"
                lines.append(f"{mark} [{chk.get('step')}] {chk.get('detail')}")
            self._probe_output.setPlainText("\n".join(lines))

        def _err(exc: BaseException) -> None:
            self._btn_probe.setEnabled(True)
            self._last_probe_sha = None
            self._probe_badge.setObjectName("StatusPillWarn")
            self._probe_badge.setText("探测失败")
            self._probe_badge.style().polish(self._probe_badge)
            self._probe_output.setPlainText(format_client_error(exc))

        self._dispatcher.submit(_work, on_success=_ok, on_error=_err)

    def _on_approve(self) -> None:
        try:
            body = self.build_approve_request_body()
        except ValueError as exc:
            QMessageBox.warning(self, "配置校验失败", str(exc))
            return
        self._btn_approve.setEnabled(False)

        def _ok(_res: dict[str, Any]) -> None:
            self._decided = True
            QMessageBox.information(
                self,
                "已批准",
                (
                    f"已批准并自动创建会话 {_res['approval']['resulting_session']['id']}"
                    if self._session_creation is not None
                    else f"申请 {self._request_id} 已批准并生效（面向全实例共享）。"
                ),
            )
            self.accept()

        def _err(exc: BaseException) -> None:
            self._btn_approve.setEnabled(True)
            QMessageBox.warning(self, "批准失败", format_client_error(exc))

        self._dispatcher.submit(
            lambda: self._api.approve_control_request(
                request_id=self._request_id, payload=body
            ),
            on_success=_ok,
            on_error=_err,
        )

    def _on_reject(self) -> None:
        reason, ok = QInputDialog.getText(
            self,
            "拒绝申请（理由必填）",
            "请输入拒绝理由（将安全转告原申请 Agent）：",
        )
        if not ok:
            return
        if not reason.strip():
            QMessageBox.warning(self, "参数缺失", "拒绝申请时必须填写拒绝理由。")
            return
        body = {
            "operation_id": generate_operation_id("op_apr_rej"),
            "reason": reason.strip(),
        }
        self._btn_reject.setEnabled(False)

        def _ok(_res: dict[str, Any]) -> None:
            self._decided = True
            QMessageBox.information(self, "已拒绝", f"申请 {self._request_id} 已拒绝。")
            self.accept()

        def _err(exc: BaseException) -> None:
            self._btn_reject.setEnabled(True)
            QMessageBox.warning(self, "拒绝失败", format_client_error(exc))

        self._dispatcher.submit(
            lambda: self._api.reject_control_request(
                request_id=self._request_id, payload=body
            ),
            on_success=_ok,
            on_error=_err,
        )
