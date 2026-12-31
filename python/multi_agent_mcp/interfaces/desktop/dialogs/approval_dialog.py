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

from multi_agent_mcp.interfaces.desktop.api_client import (
    DesktopApiClient,
    generate_operation_id,
)
from multi_agent_mcp.interfaces.desktop.contracts import (
    DANGEROUS_PERMISSION_MODES,
    DRIVER_ALL_PERMISSION_MODES,
    MAX_LIVE_SESSIONS_LIMIT,
    AgentDriverKind,
    compute_approval_payload_sha256,
)
from multi_agent_mcp.interfaces.desktop.dialogs.agent_dialog import _parse_kv_lines
from multi_agent_mcp.interfaces.desktop.dialogs.driver_options_widget import (
    PERMISSION_MODE_LABELS,
    SessionRuntimeConfigEditorWidget,
)
from multi_agent_mcp.interfaces.desktop.dialogs.native_workspace import (
    NativeWorkspacePicker,
)
from multi_agent_mcp.interfaces.desktop.sse_worker import (
    AsyncTaskDispatcher,
    format_client_error,
)
from multi_agent_mcp.interfaces.desktop.theme import (
    apply_mono_style,
    format_ts_ms,
    plain_label,
)
from multi_agent_mcp.interfaces.desktop.views.project_state import (
    parse_original_project_ids,
    parse_requested_projects,
)


class ApprovalReviewDialog(QDialog):
    """Operator review for environments, workspaces and existing conversations.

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

        # Frozen contract: top-level `requested_projects: [{id, name}]` (`name=None` if deleted).
        self._requested_projects: list[dict[str, str | None]] = (
            parse_requested_projects(
                detail, context=f"审批详情 ({self._request_id or self._kind})"
            )
        )
        orig_payload_raw = self._approval.get("original_payload") or {}
        if self._session_creation is not None:
            self._original_requested_project_ids: list[str] = (
                parse_original_project_ids(
                    self._session_creation.get("project_ids"),
                    context="工作区创建会话申请",
                )
            )
        elif self._kind == "import_conversation":
            self._original_requested_project_ids = parse_original_project_ids(
                orig_payload_raw.get("project_ids"),
                context="原生对话导入申请",
            )
        else:
            self._original_requested_project_ids = []
        self._deleted_requested_project_ids: list[str] = [
            str(p["id"]) for p in self._requested_projects if p["name"] is None
        ]
        req_id_set = {str(p["id"]) for p in self._requested_projects}
        orig_id_set = set(self._original_requested_project_ids)
        self._projects_mismatch: bool = req_id_set != orig_id_set
        self._adopt_with_projects: bool = bool(
            self._kind == "import_conversation"
            and (orig_payload_raw.get("binding") or {}).get("session")
            and (self._requested_projects or self._original_requested_project_ids)
        )
        if self._projects_mismatch:
            orig_txt = "、".join(sorted(orig_id_set)) or "无"
            req_txt = "、".join(sorted(req_id_set)) or "无"
            self._projects_block_reason: str | None = (
                f"审批详情中的项目投影（{req_txt}）与原始冻结申请（{orig_txt}）不一致，已禁止批准；请刷新后核对或拒绝重提。"
            )
        elif self._deleted_requested_project_ids:
            deleted_list = "、".join(self._deleted_requested_project_ids)
            self._projects_block_reason = f"原申请包含已删除的项目（{deleted_list}），无法批准；请拒绝或取消后由申请人重新申请。"
        elif self._adopt_with_projects:
            self._projects_block_reason = "该导入申请为原地接管已有身份，不得携带项目归属；请拒绝或取消后重新申请。"
        else:
            self._projects_block_reason = None

        self.setWindowTitle(f"审批详情 · {self._request_id} ({self._kind})")
        self.setMinimumSize(780, 680)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 14, 14, 14)
        outer.setSpacing(10)
        scroll = QScrollArea()
        self._review_scroll = scroll
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        body_w = QWidget()
        body = QVBoxLayout(body_w)
        body.setContentsMargins(0, 0, 6, 0)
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
                object_name="DangerBanner",
                word_wrap=True,
            )
            body.addWidget(drift_lbl)
        if (
            self._projects_mismatch
            and self._session_creation is None
            and self._kind != "import_conversation"
            and self._projects_block_reason
        ):
            body.addWidget(
                plain_label(
                    self._projects_block_reason,
                    object_name="DangerBanner",
                    word_wrap=True,
                )
            )

        # Metadata box
        meta_box = QGroupBox("申请元数据（系统事实）")
        mf = QFormLayout(meta_box)
        mf.setSpacing(8)
        req_info = self._approval.get("requester") or {}
        rid_lbl = plain_label(self._request_id, selectable=True)
        apply_mono_style(rid_lbl)
        mf.addRow("申请单号", rid_lbl)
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
        sha_lbl = plain_label(self._orig_sha, selectable=True, word_wrap=True)
        apply_mono_style(sha_lbl)
        mf.addRow("原始申请摘要 (SHA-256)", sha_lbl)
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
        apply_mono_style(self._orig_view, read_only=True)
        self._orig_view.setMaximumHeight(160)
        self._orig_view.setPlainText(
            json.dumps(orig_payload, ensure_ascii=False, indent=2)
        )
        ov.addWidget(self._orig_view)
        if self._kind != "import_conversation":
            body.addWidget(meta_box)
            body.addWidget(orig_box)

        if self._kind == "register_agent":
            self._build_register_agent_editor(body, orig_payload)
        elif self._kind == "import_conversation":
            self._build_import_review(body, orig_payload)
            body.addWidget(meta_box)
            body.addWidget(orig_box)
        elif self._session_creation is not None:
            self._build_session_review(body, self._session_creation)
        else:
            self._build_add_workspace_editor(body, orig_payload)

        # Import verification is required and stays visible alongside the decision.
        # Other approval kinds keep their optional, scrollable draft probe.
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
        apply_mono_style(self._probe_output, read_only=True)
        self._probe_output.setMaximumHeight(110)
        pv.addWidget(self._probe_output)
        if self._kind == "import_conversation":
            self._probe_box.setTitle("核验原生对话（只读，不启动模型）")
            self._btn_probe.setText("核验原生对话")
            self._probe_badge.setWordWrap(True)
            self._probe_output.setFixedHeight(57)
            self._probe_output.hide()
            if self._is_pending:
                pv.addWidget(self._confirm_import)
            else:
                self._probe_box.hide()
        else:
            body.addWidget(self._probe_box)

        body.addStretch(1)
        scroll.setWidget(body_w)
        outer.addWidget(scroll, 1)

        if self._kind == "import_conversation":
            outer.addWidget(self._probe_box)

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
            if self._kind == "import_conversation":
                self._btn_approve.setText("批准接入")
                self._btn_approve.setAutoDefault(False)
                self._update_import_action()
            elif self._projects_block_reason:
                self._btn_approve.setEnabled(False)
                self._btn_approve.setToolTip(self._projects_block_reason)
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

    def _format_requested_projects_text(self) -> str:
        if not self._requested_projects and not self._original_requested_project_ids:
            return "未指定（保持未分组）"
        by_id = {str(entry["id"]): entry["name"] for entry in self._requested_projects}
        ordered_ids = list(self._original_requested_project_ids) + [
            pid for pid in by_id if pid not in self._original_requested_project_ids
        ]
        parts: list[str] = []
        for pid in ordered_ids:
            if pid not in by_id:
                parts.append(f"{pid}（缺少投影）")
            elif by_id[pid] is None:
                parts.append(f"{pid}（已删除）")
            else:
                parts.append(f"{by_id[pid]} ({pid})")
        return "、".join(parts)

    def _build_import_review(self, body: QVBoxLayout, orig: dict[str, Any]) -> None:
        box = QGroupBox("导入已有原生对话")
        form = QFormLayout(box)
        env = self._target_agent or {}
        source = env.get("agent") or {}
        requester = self._approval.get("requester") or {}
        form.addRow(
            "申请人",
            plain_label(
                f"{requester.get('session_name')} · {requester.get('agent_name')} （下方可查看申请原文）",
                word_wrap=True,
            ),
        )
        form.addRow(
            "执行环境",
            plain_label(
                f"{source.get('name', '已删除')} · {env.get('driver_kind', '')} · {self._approval['target_agent_id']}"
            ),
        )
        form.addRow(
            "原生对话 ID", plain_label(orig["external_session_id"], selectable=True)
        )
        form.addRow(
            "申请归属项目（只读）",
            plain_label(
                self._format_requested_projects_text(),
                word_wrap=True,
                selectable=True,
            ),
        )
        if self._projects_block_reason:
            form.addRow(
                plain_label(
                    self._projects_block_reason,
                    object_name="DangerBanner",
                    word_wrap=True,
                )
            )
        final = self._approval.get("final_payload") or {}
        self._adopt_ref = orig["binding"]["session"]
        proposed_name = (self._adopt_ref or {}).get("name") or orig.get("name") or ""
        self._import_name = QLineEdit(final.get("name", proposed_name))
        self._import_name.setReadOnly(bool(self._adopt_ref))
        self._import_name.setMaxLength(128)
        self._import_name.setPlaceholderText("为新协作者命名，不会修改原生对话标题")
        form.addRow("协作者名称", self._import_name)
        self._import_workspace = NativeWorkspacePicker()
        if final.get("workspace_root"):
            self._import_workspace.directory.setText(final["workspace_root"])
        form.addRow("工作目录", self._import_workspace)
        if self._is_pending:
            self._import_config = SessionRuntimeConfigEditorWidget()
            if env:
                self._import_config.configure_for_agent(env)
                self._import_config.load_session_values(model=None, runtime_config=None)
            form.addRow(self._import_config)
            confirmation = "确认接入并在协作目录公开此协作者"
            if self._adopt_ref:
                confirmation = (
                    f"确认将 {self._adopt_ref['id']} 原地转为托管，保留原身份与聊天记录"
                )
            self._confirm_import = QCheckBox(confirmation)
            self._confirm_import.toggled.connect(self._update_import_action)
            self._import_workspace.changed.connect(self._import_directory_changed)
            self._import_name.textChanged.connect(self._update_import_action)
        else:
            box.setEnabled(False)
        body.addWidget(box)

    def _import_directory_changed(self, *_: Any) -> None:
        self._last_probe_sha = None
        self._confirm_import.setChecked(False)
        self._probe_output.hide()
        self._update_import_action()

    def _update_import_action(self, *_: Any) -> None:
        self._confirm_import.setEnabled(self.probe_valid)
        if self._projects_block_reason:
            hint = self._projects_block_reason
        elif not self._btn_probe.isEnabled():
            hint = "正在核验原生对话…"
        elif (
            not self.probe_valid
            and self._import_workspace.choices.count() > 1
            and not self._import_workspace.path
        ):
            hint = "原生记录存在冲突，请选择主工作目录。"
        elif not self.probe_valid:
            hint = (
                "工作目录已填写，请重新核验原生对话。"
                if self._import_workspace.path
                else "请先核验原生对话，系统会尝试读取工作目录。"
            )
        elif not self._import_name.text().strip():
            hint = "请填写协作者名称。"
        elif not self._confirm_import.isChecked():
            hint = "已核验。请勾选下方确认项后批准接入。"
        else:
            hint = ""
        self._btn_approve.setEnabled(not hint)
        self._btn_approve.setToolTip(hint)
        self._probe_badge.setText(hint or "已核验并确认，可以批准接入。")
        self._probe_badge.setObjectName(
            "StatusPillOk"
            if (self.probe_valid and not self._projects_block_reason)
            else "StatusPillWarn"
        )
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
            ("Grok Build CLI", "grok_build"),
            ("DeepSeek Harness", "deepseek_harness"),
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
        modes = sorted(DRIVER_ALL_PERMISSION_MODES.get(dk, frozenset()))
        if not modes:
            self._reg_modes_lay.addWidget(plain_label("沿用原生权限策略"))
        for m in modes:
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
        field("职责描述", intent["description"] or "—")
        field("初始化内容（首次输入）", intent["initial_prompt"] or "—")
        field("模型", intent["model"])
        field("运行参数", json.dumps(intent["runtime_config"], ensure_ascii=False))
        field("申请归属项目（只读）", self._format_requested_projects_text())
        if self._projects_block_reason:
            form.addRow(
                plain_label(
                    self._projects_block_reason,
                    object_name="DangerBanner",
                    word_wrap=True,
                )
            )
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
        if self._kind == "import_conversation":
            if not self._confirm_import.isChecked() or not self.probe_valid:
                raise ValueError("请先核验原生对话并确认接入。")
            model, cfg = self._import_config.build_model_and_runtime_config()
            return {
                "name": self._import_name.text().strip(),
                "workspace_root": self._import_workspace.path,
                "workspace_revision": self._import_workspace.revision,
                "adopt_session_id": self._adopt_ref["id"] if self._adopt_ref else None,
                "discoverable": True,
                "runtime_config": cfg,
                "model": model,
            }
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
        if (
            self._kind in ("add_workspace", "import_conversation")
            and self._target_agent is not None
        ):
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
            if self._kind == "import_conversation":
                draft = {}
                requested_path = self._import_workspace.path
                self._import_directory_changed()
            else:
                draft = self.build_final_payload()
        except ValueError as exc:
            QMessageBox.warning(self, "草稿格式错误", str(exc))
            return
        self._btn_probe.setEnabled(False)
        self._probe_badge.setObjectName("StatusPillInfo")
        self._probe_badge.setText(
            "正在核验原生对话…" if self._kind == "import_conversation" else "探测中..."
        )
        self._probe_badge.style().polish(self._probe_badge)

        def _work() -> dict[str, Any]:
            return self._api.probe_control_approval_draft(
                request_id=self._request_id, draft_payload=draft
            )

        def _ok(res: dict[str, Any]) -> None:
            self._btn_probe.setEnabled(True)
            probe = res.get("probe") or {}
            reachable = bool(probe.get("reachable"))
            if self._kind == "import_conversation":
                if requested_path != self._import_workspace.path:
                    self._probe_badge.setText("目录已修改，请重新核验")
                    return
                item = probe["conversation"]
                self._import_workspace.present(item)
                self._probe_output.show()
                if not self._import_workspace.path:
                    conflict = item["workspace_root_source"] == "conflict"
                    self._probe_badge.setText(
                        "请选择主工作目录，再次核验。"
                        if conflict
                        else "已找到对话。请填写工作目录，再次核验。"
                    )
                    instruction = (
                        "原生记录不一致，请从候选目录中选择。"
                        if conflict
                        else "原生记录未指定目录。请填写目标主机上的绝对路径。"
                    )
                    self._probe_output.setPlainText(
                        f"原生标题：{item['title']}\n{instruction}"
                    )
                    editor = (
                        self._import_workspace.choices
                        if conflict
                        else self._import_workspace.directory
                    )
                    self._review_scroll.ensureWidgetVisible(editor)
                    editor.setFocus()
                    return
                source = {
                    "verified": "原生记录",
                    "conflict": "人工选择",
                    "unknown": "人工指定",
                }[item["workspace_root_source"]]
                self._probe_output.setPlainText(
                    f"原生标题：{item['title']}\n目录来源：{source}。批准时将重新检查。"
                )
                self._last_probe_sha = item["workspace_revision"]
                self._update_import_action()
                return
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
            if self._kind == "import_conversation":
                self._probe_output.show()
                self._probe_badge.setText("核验失败，请查看下方原因后重试。")

        self._dispatcher.submit(_work, on_success=_ok, on_error=_err)

    def _on_approve(self) -> None:
        if self._projects_block_reason:
            QMessageBox.warning(self, "无法批准", self._projects_block_reason)
            return
        try:
            body = self.build_approve_request_body()
        except ValueError as exc:
            QMessageBox.warning(self, "配置校验失败", str(exc))
            return
        self._btn_approve.setEnabled(False)
        if self._kind == "import_conversation":
            self._review_scroll.setEnabled(False)
            self._probe_box.setEnabled(False)
            self._btn_reject.setEnabled(False)
            self._btn_approve.setText("正在接入…")

        def _ok(_res: dict[str, Any]) -> None:
            self._decided = True
            QMessageBox.information(
                self,
                "已批准",
                (
                    f"已接入协作者 {_res['approval']['resulting_session']['name']}"
                    if self._kind == "import_conversation"
                    else f"已批准并自动创建会话 {_res['approval']['resulting_session']['id']}"
                    if self._session_creation is not None
                    else f"申请 {self._request_id} 已批准并生效（面向全实例共享）。"
                ),
            )
            self.accept()

        def _err(exc: BaseException) -> None:
            if self._kind == "import_conversation":
                self._review_scroll.setEnabled(True)
                self._probe_box.setEnabled(True)
                self._btn_reject.setEnabled(True)
                self._btn_approve.setText("批准接入")
                self._update_import_action()
            else:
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
