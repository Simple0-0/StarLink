"""RegisteredAgent dialog: named workspaces catalog, allowed permission modes, max_live_sessions, and model catalog preview."""

from __future__ import annotations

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
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from multi_agent_mcp.interfaces.desktop.api_client import generate_operation_id
from multi_agent_mcp.interfaces.desktop.contracts import (
    DANGEROUS_PERMISSION_MODES,
    DEFAULT_MAX_LIVE_SESSIONS,
    DRIVER_ALL_PERMISSION_MODES,
    DRIVER_SAFE_DEFAULT_PERMISSION_MODES,
    MAX_LIVE_SESSIONS_LIMIT,
    AgentDriverKind,
)
from multi_agent_mcp.interfaces.desktop.dialogs.driver_options_widget import (
    PERMISSION_MODE_LABELS,
)
from multi_agent_mcp.interfaces.desktop.theme import apply_mono_style, plain_label


def _parse_kv_lines(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ValueError(f"键值对格式错误（需要 KEY=VALUE）：{line}")
        k, v = line.split("=", 1)
        k = k.strip()
        if not k:
            raise ValueError(f"环境变量名不能为空：{line}")
        if k in out:
            raise ValueError(f"环境变量 '{k}' 重复定义：{line}")
        out[k] = v.strip()
    return out


_DRIVER_CMD_HINTS: dict[str, str] = {
    "claude_code": "每行一段启动命令（零 shell 拼接），例如：\nclaude  或  C:\\path\\to\\claude.exe",
    "antigravity_cli": "每行一段启动命令（零 shell 拼接，驱动自动附加 acp --stdio），例如：\nagy  或  /home/user/.local/bin/agy",
    "codex": "每行一段启动命令（零 shell 拼接，驱动自动附加 app-server --stdio），例如：\ncodex.exe",
    "deepseek_harness": "填写 dsh 可执行文件路径，驱动自动附加 --profile acp。仅支持一个主工作目录。",
    "grok_build": "填写 Grok 可执行文件或代理脚本绝对路径，驱动自动附加 agent --no-leader stdio。\n如 /home/user/.local/bin/grok-proxy",
    "opencode": "每行一段启动命令（零 shell 拼接，驱动自动附加 acp --cwd），例如：\nopencode.exe",
}


def _format_driver_capability_suffix(caps: dict[str, Any] | None) -> str:
    if not isinstance(caps, dict):
        return ""
    tags: list[str] = []
    if caps.get("supports_managed_execution"):
        tags.append("托管执行")
    if caps.get("supports_model_listing"):
        tags.append("模型探测")
    if caps.get("supports_mid_turn_input"):
        tags.append("轮中追加")
    ik = list(caps.get("interaction_kinds") or [])
    if "permission" in ik:
        tags.append("原生审批")
    if "user_input" in ik:
        tags.append("原生提问")
    return f" · {' / '.join(tags)}" if tags else ""


class AgentFormDialog(QDialog):
    """Registers or updates a RegisteredAgent execution environment (named workspaces, allowed permission modes, max_live_sessions)."""

    def __init__(
        self,
        *,
        secret_reference_names: list[str],
        driver_capabilities: dict[str, dict[str, Any]] | None = None,
        existing: dict[str, Any] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._existing = existing
        self._secret_names = secret_reference_names
        self._driver_caps = dict(driver_capabilities or {})
        self._payload: dict[str, Any] | None = None
        self._mode_checkboxes: dict[str, QCheckBox] = {}
        self.setWindowTitle(
            "编辑执行环境 (RegisteredAgent)"
            if existing
            else "登记新执行环境 (RegisteredAgent)"
        )
        self.setMinimumSize(700, 620)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 16, 16, 16)
        outer.setSpacing(12)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        body_widget = QWidget()
        body = QVBoxLayout(body_widget)
        body.setContentsMargins(0, 0, 6, 0)
        body.setSpacing(12)

        def _compact_combo(combo: QComboBox) -> QComboBox:
            combo.setSizeAdjustPolicy(
                QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
            )
            combo.setMinimumContentsLength(16)
            combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            return combo

        # 1. Basic info, wakeup mode, and max_live_sessions
        basic_box = QGroupBox("1. 基础信息、接入方式与并发上限")
        bf = QFormLayout(basic_box)
        bf.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        self._name_edit = QLineEdit()
        self._name_edit.setPlaceholderText(
            "例如 Codex Desktop、Claude Code CLI、Codex CLI"
        )
        bf.addRow("环境名称 *", self._name_edit)

        self._desc_edit = QLineEdit()
        self._desc_edit.setPlaceholderText("可选：简述该执行环境的定位或所在主机")
        bf.addRow("描述（可选）", self._desc_edit)

        self._wakeup_combo = _compact_combo(QComboBox())
        self._wakeup_combo.addItem("外部客户端主动接入 (pull_only)", "pull_only")
        self._wakeup_combo.addItem("托管 CLI 执行环境 (sdk_driver)", "sdk_driver")
        self._wakeup_combo.addItem("HTTP Push 回调 (http_push)", "http_push")
        self._wakeup_combo.currentIndexChanged.connect(self._update_visibility)
        if existing is not None:
            self._wakeup_combo.setEnabled(False)
        bf.addRow("接入方式 *", self._wakeup_combo)

        self._max_live_spin = QSpinBox()
        self._max_live_spin.setRange(1, MAX_LIVE_SESSIONS_LIMIT)
        self._max_live_spin.setValue(DEFAULT_MAX_LIVE_SESSIONS)
        self._max_live_spin.setSuffix(" 个同时运行对话")
        bf.addRow("同时运行上限 (max_live_sessions)", self._max_live_spin)
        body.addWidget(basic_box)

        # 2a. Pull-Only guide
        self._pull_box = QGroupBox(
            "2. 外部客户端主动接入（Codex Desktop / Claude Desktop / Cursor）"
        )
        pv = QVBoxLayout(self._pull_box)
        pv.addWidget(
            plain_label(
                "此模式用于 Codex Desktop、Codex CLI (Pull)、Claude Desktop 等外部自主接入客户端。\n"
                "无需填写工作目录、启动命令或模型；登记完成后，点击「签发接入凭证 (mae1.)」即可生成一键配置文件（含 ~/.codex/config.toml 模板）。",
                object_name="Muted",
                word_wrap=True,
            )
        )
        body.addWidget(self._pull_box)

        # 2b. HTTP Push section
        self._http_box = QGroupBox("2. HTTP Push 接收端配置")
        hf = QFormLayout(self._http_box)
        self._http_endpoint = QLineEdit()
        self._http_endpoint.setPlaceholderText("例如 http://127.0.0.1:9000/webhook/mcp")
        hf.addRow("回调 URL *", self._http_endpoint)
        self._http_secret_ref = QComboBox()
        self._http_secret_ref.setEditable(True)
        self._http_secret_ref.addItem("")
        for name in secret_reference_names:
            self._http_secret_ref.addItem(name)
        hf.addRow("HMAC 签名密钥引用名", self._http_secret_ref)
        self._http_timeout = QSpinBox()
        self._http_timeout.setRange(3, 300)
        self._http_timeout.setValue(15)
        hf.addRow("超时秒数", self._http_timeout)
        body.addWidget(self._http_box)

        # 2c. SDK Driver section
        self._sdk_box = QGroupBox("2. 托管 CLI 驱动与启动配置")
        sf = QFormLayout(self._sdk_box)
        sf.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)

        self._transport_combo = _compact_combo(QComboBox())
        self._transport_combo.addItem("本机原生进程 (local_process)", "local_process")
        self._transport_combo.addItem(
            "SSH 远端 POSIX 进程 (ssh_process)", "ssh_process"
        )
        self._transport_combo.currentIndexChanged.connect(self._update_visibility)
        sf.addRow("执行位置 *", self._transport_combo)

        self._driver_combo = _compact_combo(QComboBox())
        for dk_val, base_lbl in (
            ("claude_code", "Claude Code CLI (claude_code)"),
            ("antigravity_cli", "Antigravity CLI (antigravity_cli)"),
            ("codex", "Codex CLI (codex)"),
            ("opencode", "OpenCode CLI (opencode)"),
            ("grok_build", "Grok Build CLI (grok_build)"),
            ("deepseek_harness", "DeepSeek Harness (deepseek_harness)"),
        ):
            suffix = _format_driver_capability_suffix(self._driver_caps.get(dk_val))
            self._driver_combo.addItem(f"{base_lbl}{suffix}", dk_val)
        self._driver_combo.currentIndexChanged.connect(self._on_driver_changed)
        if existing is not None:
            self._driver_combo.setEnabled(False)
        sf.addRow("CLI 驱动协议 *", self._driver_combo)

        cmd_row = QHBoxLayout()
        cmd_row.setSpacing(8)
        self._cmd_edit = QPlainTextEdit()
        apply_mono_style(self._cmd_edit)
        self._cmd_edit.setPlaceholderText(_DRIVER_CMD_HINTS["claude_code"])
        self._cmd_edit.setMaximumHeight(64)
        btn_exe = QPushButton("选择文件...")
        btn_exe.clicked.connect(self._pick_executable)
        cmd_row.addWidget(self._cmd_edit, 1)
        cmd_row.addWidget(btn_exe, 0, Qt.AlignmentFlag.AlignTop)
        sf.addRow("启动命令 *", cmd_row)

        self._extra_args_edit = QPlainTextEdit()
        apply_mono_style(self._extra_args_edit)
        self._extra_args_edit.setPlaceholderText(
            "可选：附加参数 extra_args（每行一个，禁止写入 --model / --effort / --permission-mode 等保留标志）"
        )
        self._extra_args_edit.setMaximumHeight(52)
        sf.addRow("附加参数", self._extra_args_edit)

        self._env_edit = QPlainTextEdit()
        apply_mono_style(self._env_edit)
        self._env_edit.setPlaceholderText(
            "可选：非密环境变量（每行 KEY=VALUE；禁止放密钥或危险加载器变量）"
        )
        self._env_edit.setMaximumHeight(52)
        sf.addRow("普通环境变量", self._env_edit)

        self._env_secret_edit = QPlainTextEdit()
        apply_mono_style(self._env_secret_edit)
        loaded_hint = (
            ", ".join(secret_reference_names)
            if secret_reference_names
            else "（当前服务端未加载密钥引用）"
        )
        self._env_secret_edit.setPlaceholderText(
            f"可选：密钥引用映射（每行 ENV_NAME=SECRET_REF_NAME）\n当前可用：{loaded_hint}"
        )
        self._env_secret_edit.setMaximumHeight(52)
        sf.addRow("密钥引用", self._env_secret_edit)
        body.addWidget(self._sdk_box)

        # 3. Shared Named Workspaces Catalog (optional; empty still permits dynamic workspace approval on instantiate)
        self._ws_box = QGroupBox(
            "3. 共享具名工作区目录（可选；留空时 Agent 自主创建仍可按路径提交审批）"
        )
        wv = QVBoxLayout(self._ws_box)
        wv.addWidget(
            plain_label(
                "只有一个工作区时自动使用。多个工作区可勾选一个默认值，留空则创建时需选择。"
                "更改默认值只影响新建会话。",
                object_name="Muted",
                word_wrap=True,
            )
        )
        self._ws_table = QTableWidget(0, 4)
        self._ws_table.setHorizontalHeaderLabels(
            ["逻辑名称 (name)", "目标绝对路径 (path)", "用途说明 (description)", "默认"]
        )
        self._ws_table.itemChanged.connect(self._on_workspace_default_changed)
        self._ws_table.verticalHeader().setVisible(False)
        self._ws_table.verticalHeader().setDefaultSectionSize(36)
        self._ws_table.setAlternatingRowColors(True)
        self._ws_table.setShowGrid(False)
        self._ws_table.setMaximumHeight(168)
        wh = self._ws_table.horizontalHeader()
        wh.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        self._ws_table.setColumnWidth(0, 140)
        wh.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        wh.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        self._ws_table.setColumnWidth(2, 180)
        wh.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        wv.addWidget(self._ws_table)

        ws_btns = QHBoxLayout()
        btn_add_ws = QPushButton("+ 添加工作区行")
        btn_add_ws.clicked.connect(lambda: self._add_workspace_row("", "", ""))
        btn_browse_ws = QPushButton("+ 选择本机目录...")
        btn_browse_ws.clicked.connect(self._browse_add_workspace)
        btn_del_ws = QPushButton("删除选中行")
        btn_del_ws.setProperty("variant", "danger")
        btn_del_ws.clicked.connect(self._remove_selected_workspace_row)
        ws_btns.addWidget(btn_add_ws)
        ws_btns.addWidget(btn_browse_ws)
        ws_btns.addWidget(btn_del_ws)
        ws_btns.addStretch(1)
        wv.addLayout(ws_btns)
        body.addWidget(self._ws_box)

        # 4. Allowed Permission Modes & Optional Default Model Recommendation
        self._policy_box = QGroupBox("4. 允许的审批模式与推荐模型（可选）")
        pol_lay = QVBoxLayout(self._policy_box)
        self._modes_hint = plain_label("", object_name="Muted", word_wrap=True)
        pol_lay.addWidget(self._modes_hint)
        self._modes_container = QWidget()
        self._modes_layout = QVBoxLayout(self._modes_container)
        self._modes_layout.setContentsMargins(0, 0, 0, 0)
        self._modes_layout.setSpacing(4)
        pol_lay.addWidget(self._modes_container)

        dm_form = QFormLayout()
        self._default_model_edit = QLineEdit()
        self._default_model_edit.setPlaceholderText(
            "可选：仅作 UI 预填推荐（Agent 自主创建时仍须显式传 model，绝不静默回填）"
        )
        dm_form.addRow("推荐默认模型", self._default_model_edit)
        self._catalog_summary_lbl = plain_label("", object_name="Muted", word_wrap=True)
        dm_form.addRow("已缓存模型目录", self._catalog_summary_lbl)
        pol_lay.addLayout(dm_form)
        body.addWidget(self._policy_box)

        # 5. SSH Transport sub-box
        self._ssh_box = QGroupBox("5. SSH 远端 POSIX 传输配置")
        sshf = QFormLayout(self._ssh_box)
        self._ssh_host = QLineEdit()
        self._ssh_host.setPlaceholderText("例如 192.168.1.20 或 dev.example.com")
        sshf.addRow("SSH 主机 *", self._ssh_host)
        self._ssh_port = QSpinBox()
        self._ssh_port.setRange(1, 65535)
        self._ssh_port.setValue(22)
        sshf.addRow("SSH 端口", self._ssh_port)
        self._ssh_user = QLineEdit()
        sshf.addRow("SSH 用户名 *", self._ssh_user)

        self._ssh_hkp = QComboBox()
        self._ssh_hkp.addItem("严格校验 known_hosts (strict · 推荐)", "strict")
        self._ssh_hkp.addItem("首次信任新主机密钥 (accept_new)", "accept_new")
        sshf.addRow("主机密钥策略", self._ssh_hkp)

        self._ssh_cred_ref = QComboBox()
        self._ssh_cred_ref.setEditable(True)
        self._ssh_cred_ref.addItem("（留空使用本机受信任 SSH 身份）", "")
        for name in secret_reference_names:
            self._ssh_cred_ref.addItem(name, name)
        sshf.addRow("私钥路径引用", self._ssh_cred_ref)

        kh_row = QHBoxLayout()
        self._ssh_kh_path = QLineEdit()
        self._ssh_kh_path.setPlaceholderText("可选：本机 known_hosts 文件绝对路径")
        btn_kh = QPushButton("选择文件")
        btn_kh.clicked.connect(self._pick_known_hosts)
        kh_row.addWidget(self._ssh_kh_path, 1)
        kh_row.addWidget(btn_kh)
        sshf.addRow("本机 known_hosts", kh_row)
        body.addWidget(self._ssh_box)

        # 6. MCP Callback sub-box
        self._cb_box = QGroupBox("6. MCP 回调路由 (McpCallbackSpec)")
        cbf = QFormLayout(self._cb_box)
        self._cb_mode = QComboBox()
        self._cb_mode.addItem("默认本机 MCP 地址 (service_default)", "service_default")
        self._cb_mode.addItem("显式受信任直连地址 (direct_url)", "direct_url")
        self._cb_mode.addItem(
            "独立 SSH 反向隧道 (ssh_reverse_tunnel · 物理隔离控制面)",
            "ssh_reverse_tunnel",
        )
        self._cb_mode.currentIndexChanged.connect(self._update_callback_fields)
        cbf.addRow("回调模式", self._cb_mode)

        self._cb_direct_url = QLineEdit()
        self._cb_direct_url.setPlaceholderText("例如 https://mcp.example.com/mcp/")
        cbf.addRow("直连 MCP URL", self._cb_direct_url)

        self._cb_tunnel_bind = QComboBox()
        self._cb_tunnel_bind.addItem("127.0.0.1", "127.0.0.1")
        self._cb_tunnel_bind.addItem("::1", "::1")
        cbf.addRow("远端隧道绑定地址", self._cb_tunnel_bind)

        self._cb_tunnel_port = QSpinBox()
        self._cb_tunnel_port.setRange(0, 65535)
        self._cb_tunnel_port.setValue(0)
        cbf.addRow("远端隧道端口 (0=动态分配)", self._cb_tunnel_port)
        body.addWidget(self._cb_box)

        body.addStretch(1)
        scroll.setWidget(body_widget)
        outer.addWidget(scroll, 1)

        btns = QHBoxLayout()
        self._footer_hint = plain_label("", object_name="Muted")
        btns.addWidget(self._footer_hint)
        btns.addStretch(1)
        btn_cancel = QPushButton("取消")
        btn_cancel.clicked.connect(self.reject)
        btns.addWidget(btn_cancel)
        btn_ok = QPushButton("保存修改" if existing else "登记执行环境")
        btn_ok.setProperty("variant", "primary")
        btn_ok.clicked.connect(self._on_submit)
        btns.addWidget(btn_ok)
        outer.addLayout(btns)

        self._rebuild_permission_mode_checkboxes("claude_code", selected=None)
        if existing is not None:
            self._populate_existing(existing)
        self._update_visibility()

    @property
    def payload(self) -> dict[str, Any] | None:
        return self._payload

    def _add_workspace_row(
        self, name: str, path: str, desc: str, *, is_default: bool = False
    ) -> None:
        r = self._ws_table.rowCount()
        self._ws_table.insertRow(r)
        self._ws_table.setItem(r, 0, QTableWidgetItem(name))
        self._ws_table.setItem(r, 1, QTableWidgetItem(path))
        self._ws_table.setItem(r, 2, QTableWidgetItem(desc))
        marker = QTableWidgetItem()
        marker.setFlags(
            Qt.ItemFlag.ItemIsEnabled
            | Qt.ItemFlag.ItemIsUserCheckable
            | Qt.ItemFlag.ItemIsSelectable
        )
        marker.setCheckState(
            Qt.CheckState.Checked if is_default else Qt.CheckState.Unchecked
        )
        self._ws_table.setItem(r, 3, marker)

    def _on_workspace_default_changed(self, item: QTableWidgetItem) -> None:
        if item.column() != 3 or item.checkState() != Qt.CheckState.Checked:
            return
        for row in range(self._ws_table.rowCount()):
            if row != item.row():
                self._ws_table.item(row, 3).setCheckState(Qt.CheckState.Unchecked)

    def _browse_add_workspace(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择本机工作区目录")
        if not d:
            return
        from pathlib import Path

        p = Path(d)
        self._add_workspace_row(p.name or "workspace", str(p), "")

    def _remove_selected_workspace_row(self) -> None:
        r = self._ws_table.currentRow()
        if r >= 0:
            self._ws_table.removeRow(r)

    def _rebuild_permission_mode_checkboxes(
        self, driver_kind: str, *, selected: set[str] | None
    ) -> None:
        while self._modes_layout.count():
            child = self._modes_layout.takeAt(0)
            w = child.widget()
            if w is not None:
                w.deleteLater()
        self._mode_checkboxes.clear()
        try:
            dk = AgentDriverKind(driver_kind)
        except ValueError:
            return
        all_modes = sorted(DRIVER_ALL_PERMISSION_MODES.get(dk, frozenset()))
        self._modes_hint.setText(
            "勾选允许的审批模式。红色选项会绕过人工审批，请谨慎开启。"
            if all_modes
            else "沿用原生权限策略。原生授权请求会出现在「运行交互」。"
        )
        safe_defaults = DRIVER_SAFE_DEFAULT_PERMISSION_MODES.get(dk, frozenset())
        chosen = selected if selected is not None else set(safe_defaults)
        for m in all_modes:
            cb = QCheckBox(PERMISSION_MODE_LABELS.get(m, m))
            cb.setChecked(m in chosen)
            if m in DANGEROUS_PERMISSION_MODES:
                cb.setStyleSheet("color: #DC2626; font-weight: 600;")
            self._modes_layout.addWidget(cb)
            self._mode_checkboxes[m] = cb

    def _populate_existing(self, item: dict[str, Any]) -> None:
        ref = item.get("agent") or {}
        self._name_edit.setText(str(ref.get("name") or ""))
        self._desc_edit.setText(str(item.get("description") or ""))
        self._select_combo_data(
            self._wakeup_combo, str(item.get("wakeup_mode") or "pull_only")
        )
        if item.get("max_live_sessions") is not None:
            self._max_live_spin.setValue(int(item["max_live_sessions"]))

        transport = item.get("transport") or {}
        if transport.get("kind") == "http":
            self._http_endpoint.setText(str(transport.get("callback_url") or ""))
            self._http_secret_ref.setCurrentText(
                str(transport.get("signing_secret_ref") or "")
            )
            self._http_timeout.setValue(int(transport.get("timeout_seconds") or 15))
        elif transport.get("kind") in ("local_process", "ssh_process"):
            self._select_combo_data(self._transport_combo, str(transport["kind"]))
            if transport["kind"] == "ssh_process":
                self._ssh_host.setText(str(transport.get("host") or ""))
                self._ssh_port.setValue(int(transport.get("port") or 22))
                self._ssh_user.setText(str(transport.get("username") or ""))
                self._select_combo_data(
                    self._ssh_hkp, str(transport.get("host_key_policy") or "strict")
                )
                cred = str(transport.get("credential_ref") or "")
                self._ssh_cred_ref.setCurrentText(cred)
                self._ssh_kh_path.setText(str(transport.get("known_hosts_path") or ""))

        dk = str(item.get("driver_kind") or "none")
        if self._driver_combo.findData(dk) >= 0:
            self._select_combo_data(self._driver_combo, dk)
            existing_modes = set(item.get("allowed_permission_modes") or [])
            self._rebuild_permission_mode_checkboxes(dk, selected=existing_modes)

        for ws in item.get("workspaces") or []:
            self._add_workspace_row(
                str(ws.get("name") or ""),
                str(ws.get("path") or ""),
                str(ws.get("description") or ""),
                is_default=ws.get("is_default", False),
            )

        self._default_model_edit.setText(str(item.get("default_model") or ""))
        cat = item.get("model_catalog") or {}
        models = cat.get("models") or []
        self._catalog_summary_lbl.setText(
            f"状态: {cat.get('status', 'unknown')} · 完整度: {cat.get('completeness', 'unknown')} · 已发现 {len(models)} 个模型"
        )

        ls = item.get("launch_spec") or {}
        if ls.get("command"):
            self._cmd_edit.setPlainText("\n".join(str(x) for x in ls["command"]))
        if ls.get("extra_args"):
            self._extra_args_edit.setPlainText(
                "\n".join(str(x) for x in ls["extra_args"])
            )
        if ls.get("env"):
            self._env_edit.setPlainText(
                "\n".join(f"{k}={v}" for k, v in ls["env"].items())
            )
        if ls.get("env_secret_refs"):
            self._env_secret_edit.setPlainText(
                "\n".join(f"{k}={v}" for k, v in ls["env_secret_refs"].items())
            )

        cb = item.get("mcp_callback") or {}
        if cb.get("mode"):
            self._select_combo_data(self._cb_mode, str(cb["mode"]))
        if cb.get("direct_url"):
            self._cb_direct_url.setText(str(cb["direct_url"]))
        if cb.get("tunnel_remote_bind_host"):
            self._select_combo_data(
                self._cb_tunnel_bind, str(cb["tunnel_remote_bind_host"])
            )
        if cb.get("tunnel_remote_port") is not None:
            self._cb_tunnel_port.setValue(int(cb["tunnel_remote_port"]))

    @staticmethod
    def _select_combo_data(combo: QComboBox, val: str) -> None:
        idx = combo.findData(val)
        if idx >= 0:
            combo.setCurrentIndex(idx)

    def _on_driver_changed(self) -> None:
        dk = str(self._driver_combo.currentData() or "claude_code")
        self._cmd_edit.setPlaceholderText(
            _DRIVER_CMD_HINTS.get(dk, "每行一段启动命令参数（零 shell 拼接）")
        )
        self._rebuild_permission_mode_checkboxes(dk, selected=None)

    def _update_visibility(self) -> None:
        mode = str(self._wakeup_combo.currentData())
        is_pull = mode == "pull_only"
        is_http = mode == "http_push"
        is_sdk = mode == "sdk_driver"
        is_ssh = is_sdk and str(self._transport_combo.currentData()) == "ssh_process"

        self._max_live_spin.setEnabled(not is_http)
        self._pull_box.setVisible(is_pull)
        self._http_box.setVisible(is_http)
        self._sdk_box.setVisible(is_sdk)
        self._ws_box.setVisible(is_sdk)
        self._policy_box.setVisible(is_sdk)
        self._ssh_box.setVisible(is_ssh)
        self._cb_box.setVisible(is_sdk)

        if is_pull:
            self._footer_hint.setText("外部主动接入：仅需填写名称与同时运行上限。")
        elif is_http:
            self._footer_hint.setText(
                "HTTP Push 模式：推送事件至目标 Webhook，绝不携带 MCP Bearer。"
            )
        else:
            self._footer_hint.setText(
                "只填命令与环境即可保存；添加具名工作区后即向普通 Agent 开放自主创建。"
            )

        if is_sdk:
            if is_ssh and str(self._cb_mode.currentData()) == "service_default":
                self._select_combo_data(self._cb_mode, "ssh_reverse_tunnel")
            elif (not is_ssh) and str(
                self._cb_mode.currentData()
            ) == "ssh_reverse_tunnel":
                self._select_combo_data(self._cb_mode, "service_default")
            self._update_callback_fields()

    def _update_callback_fields(self) -> None:
        cb = str(self._cb_mode.currentData())
        self._cb_direct_url.setEnabled(cb == "direct_url")
        self._cb_tunnel_bind.setEnabled(cb == "ssh_reverse_tunnel")
        self._cb_tunnel_port.setEnabled(cb == "ssh_reverse_tunnel")

    def _pick_executable(self) -> None:
        p, _ = QFileDialog.getOpenFileName(
            self,
            "选择本机 CLI 可执行文件",
            "",
            "Executable (*.exe *.cmd *.bat *);;All Files (*)",
        )
        if p:
            lines = [x for x in self._cmd_edit.toPlainText().splitlines() if x.strip()]
            if lines:
                lines[0] = p
            else:
                lines = [p]
            self._cmd_edit.setPlainText("\n".join(lines))

    def _pick_known_hosts(self) -> None:
        p, _ = QFileDialog.getOpenFileName(self, "选择本机 known_hosts 文件")
        if p:
            self._ssh_kh_path.setText(p)

    def _collect_workspaces(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for r in range(self._ws_table.rowCount()):
            n_item = self._ws_table.item(r, 0)
            p_item = self._ws_table.item(r, 1)
            d_item = self._ws_table.item(r, 2)
            wname = n_item.text().strip() if n_item else ""
            wpath = p_item.text().strip() if p_item else ""
            wdesc = d_item.text().strip() if d_item else ""
            is_default = self._ws_table.item(r, 3).checkState() == Qt.CheckState.Checked
            if not wname and not wpath and not wdesc and not is_default:
                continue
            if not wname or not wpath:
                raise ValueError(
                    f"工作区第 {r + 1} 行必须同时填写逻辑名称与目标绝对路径。"
                )
            entry: dict[str, Any] = {"name": wname, "path": wpath, "description": wdesc}
            if is_default:
                entry["is_default"] = True
            rows.append(entry)
        return rows

    def _on_submit(self) -> None:
        name = self._name_edit.text().strip()
        if not name:
            QMessageBox.warning(self, "参数缺失", "请填写执行环境名称。")
            return
        wakeup = str(self._wakeup_combo.currentData())
        transport: dict[str, Any] | None = None
        driver_kind: str | None = None
        driver_config: dict[str, Any] | None = None
        launch_spec: dict[str, Any] | None = None
        mcp_callback: dict[str, Any] | None = None
        workspaces: list[dict[str, Any]] | None = None
        allowed_modes: list[str] | None = None
        default_model: str | None = None
        max_live: int | None = None

        try:
            if wakeup == "pull_only":
                driver_kind = "none"
                max_live = int(self._max_live_spin.value())
            elif wakeup == "http_push":
                url = self._http_endpoint.text().strip()
                if not url:
                    raise ValueError("HTTP Push 必须填写回调 URL。")
                transport = {
                    "kind": "http",
                    "callback_url": url,
                    "timeout_seconds": int(self._http_timeout.value()),
                }
                sref = self._http_secret_ref.currentText().strip()
                if sref:
                    transport["signing_secret_ref"] = sref
                driver_kind = "http_push"
                driver_config = {"driver_kind": "http_push"}
                max_live = None
            else:
                max_live = int(self._max_live_spin.value())
                tkind = str(self._transport_combo.currentData())
                if tkind == "local_process":
                    transport = {"kind": "local_process"}
                else:
                    shost = self._ssh_host.text().strip()
                    suser = self._ssh_user.text().strip()
                    if not shost or not suser:
                        raise ValueError("SSH 远端模式必须填写主机和用户名。")
                    cred_raw = self._ssh_cred_ref.currentData()
                    if cred_raw is None:
                        cred_raw = self._ssh_cred_ref.currentText().strip()
                    cred_str = str(cred_raw).strip()
                    if cred_str.startswith("（"):
                        cred_str = ""
                    transport = {
                        "kind": "ssh_process",
                        "host": shost,
                        "port": int(self._ssh_port.value()),
                        "username": suser,
                        "host_key_policy": str(self._ssh_hkp.currentData()),
                        "remote_os": "posix",
                        "credential_ref": cred_str or None,
                        "known_hosts_path": self._ssh_kh_path.text().strip() or None,
                    }

                driver_kind = str(self._driver_combo.currentData() or "claude_code")
                driver_config = {"driver_kind": driver_kind}
                cmd_lines = [
                    x.strip()
                    for x in self._cmd_edit.toPlainText().splitlines()
                    if x.strip()
                ]
                if not cmd_lines:
                    raise ValueError(
                        "托管 CLI 驱动必须提供启动命令 command（至少一行可执行文件）。"
                    )
                extra_args = [
                    x.strip()
                    for x in self._extra_args_edit.toPlainText().splitlines()
                    if x.strip()
                ]
                env_map = _parse_kv_lines(self._env_edit.toPlainText())
                env_secret_map = _parse_kv_lines(self._env_secret_edit.toPlainText())
                launch_spec = {
                    "command": cmd_lines,
                    "extra_args": extra_args,
                    "env": env_map,
                    "env_secret_refs": env_secret_map,
                }
                cb_mode = str(self._cb_mode.currentData())
                mcp_callback = {"mode": cb_mode}
                if cb_mode == "direct_url":
                    du = self._cb_direct_url.text().strip()
                    if not du:
                        raise ValueError("direct_url 模式必须填写直连 MCP URL。")
                    mcp_callback["direct_url"] = du
                elif cb_mode == "ssh_reverse_tunnel":
                    mcp_callback["tunnel_remote_bind_host"] = str(
                        self._cb_tunnel_bind.currentData()
                    )
                    mcp_callback["tunnel_remote_port"] = int(
                        self._cb_tunnel_port.value()
                    )
                workspaces = self._collect_workspaces()
                allowed_modes = sorted(
                    m for m, cb in self._mode_checkboxes.items() if cb.isChecked()
                )
                default_model = self._default_model_edit.text().strip() or None
        except ValueError as exc:
            QMessageBox.warning(self, "配置校验失败", str(exc))
            return

        if self._existing is None:
            body: dict[str, Any] = {
                "operation_id": generate_operation_id("op_ag"),
                "name": name,
                "description": self._desc_edit.text().strip(),
                "wakeup_mode": wakeup,
                "transport": transport,
                "driver_kind": driver_kind,
                "driver_config": driver_config,
                "launch_spec": launch_spec,
                "mcp_callback": mcp_callback,
                "workspaces": workspaces,
                "allowed_permission_modes": allowed_modes,
                "default_model": default_model,
                "max_live_sessions": max_live,
            }
        else:
            orig_name = str((self._existing.get("agent") or {}).get("name") or "")
            body = {
                "operation_id": generate_operation_id("op_ag_upd"),
                "name": orig_name,
                "new_name": name if name != orig_name else None,
                "description": self._desc_edit.text().strip(),
                "transport": transport,
                "driver_config": driver_config,
                "launch_spec": launch_spec,
                "mcp_callback": mcp_callback,
                "workspaces": workspaces,
                "allowed_permission_modes": allowed_modes,
                "default_model": default_model,
                "clear_default_model": (
                    wakeup == "sdk_driver" and default_model is None
                ),
                "max_live_sessions": max_live,
            }
        self._payload = body
        self.accept()
