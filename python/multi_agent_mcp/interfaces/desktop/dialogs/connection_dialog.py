"""Connection profile manager and human-user Bearer sign-in dialog."""

from __future__ import annotations

import uuid
from pathlib import Path

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from multi_agent_mcp.interfaces.desktop.config_store import (
    ConnectionProfile,
    CredentialStore,
    DesktopConfig,
    DesktopConfigStore,
)
from multi_agent_mcp.interfaces.desktop.theme import apply_mono_style, plain_label


class ConnectionDialog(QDialog):
    """Allows choosing/creating a Local Self-Hosted or Remote profile and entering a human user token."""

    def __init__(
        self,
        *,
        config_store: DesktopConfigStore,
        config: DesktopConfig,
        credential_store: CredentialStore,
        error_banner: str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("连接与工作区设置 · Multi-Agent MCP")
        self.setMinimumWidth(560)
        self._config_store = config_store
        self._config = config
        self._credential_store = credential_store
        self._selected_profile: ConnectionProfile | None = None
        self._entered_token: str = ""
        self._remember_token: bool = True

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 18, 18, 18)
        root.setSpacing(12)

        title = plain_label("选择本地工作区或远端 MCP 服务", object_name="PageTitle")
        root.addWidget(title)

        if error_banner:
            warn = plain_label(
                error_banner, object_name="WarningBanner", word_wrap=True
            )
            root.addWidget(warn)

        # Profile selector bar
        top_row = QHBoxLayout()
        top_row.setSpacing(8)
        self._profile_combo = QComboBox()
        self._profile_combo.currentIndexChanged.connect(self._on_profile_changed)
        top_row.addWidget(self._profile_combo, 1)

        btn_new_local = QPushButton("+ 本机工作区")
        btn_new_local.clicked.connect(self._add_local_profile)
        top_row.addWidget(btn_new_local)

        btn_new_remote = QPushButton("+ 远端服务")
        btn_new_remote.clicked.connect(self._add_remote_profile)
        top_row.addWidget(btn_new_remote)

        self._btn_delete = QPushButton("删除")
        self._btn_delete.setProperty("variant", "danger")
        self._btn_delete.clicked.connect(self._delete_current_profile)
        top_row.addWidget(self._btn_delete)
        root.addLayout(top_row)

        # Mode stack (0 = local_embedded, 1 = remote)
        self._stack = QStackedWidget()

        # Page 0: Local Embedded
        local_page = QWidget()
        lf = QFormLayout(local_page)
        lf.setContentsMargins(2, 4, 2, 4)
        lf.setSpacing(10)
        lf.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        self._local_name = QLineEdit()
        lf.addRow("工作区名称", self._local_name)

        db_row = QHBoxLayout()
        db_row.setSpacing(8)
        self._local_db = QLineEdit()
        apply_mono_style(self._local_db)
        btn_db = QPushButton("浏览...")
        btn_db.clicked.connect(self._pick_db_path)
        db_row.addWidget(self._local_db, 1)
        db_row.addWidget(btn_db)
        lf.addRow("SQLite 数据库", db_row)

        hp_row = QHBoxLayout()
        hp_row.setSpacing(8)
        self._local_host = QLineEdit("127.0.0.1")
        apply_mono_style(self._local_host)
        self._local_port = QSpinBox()
        self._local_port.setRange(1024, 65535)
        self._local_port.setValue(8765)
        hp_row.addWidget(self._local_host, 2)
        hp_row.addWidget(plain_label("端口:"))
        hp_row.addWidget(self._local_port, 1)
        lf.addRow("本地监听地址", hp_row)

        self._local_public_url = QLineEdit()
        apply_mono_style(self._local_public_url)
        self._local_public_url.setPlaceholderText(
            "留空默认 http://<host>:<port>/mcp/（供本机/远端 Agent 回调）"
        )
        lf.addRow("公开 MCP URL", self._local_public_url)

        self._local_tray = QCheckBox("关闭主窗口时最小化到系统托盘，保持 MCP 服务在线")
        self._local_tray.setChecked(True)
        lf.addRow("", self._local_tray)
        lf.addRow(
            "",
            plain_label(
                "本机自托管模式免登录启动：服务在内存中自动生成临时控制台密钥 (mac1.)，不向数据库创建虚拟用户或永久根票据。",
                object_name="Muted",
                word_wrap=True,
            ),
        )
        self._stack.addWidget(local_page)

        # Page 1: Remote Server
        remote_page = QWidget()
        rf = QFormLayout(remote_page)
        rf.setContentsMargins(2, 4, 2, 4)
        rf.setSpacing(10)
        rf.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        self._remote_name = QLineEdit()
        rf.addRow("配置名称", self._remote_name)
        self._remote_url = QLineEdit()
        apply_mono_style(self._remote_url)
        self._remote_url.setPlaceholderText(
            "例如 https://mcp.example.com 或 http://192.168.1.50:8765"
        )
        rf.addRow("远端服务地址", self._remote_url)
        self._remote_proxy = QCheckBox("允许使用系统 HTTP/HTTPS 代理访问此远端服务")
        rf.addRow("", self._remote_proxy)
        self._stack.addWidget(remote_page)

        root.addWidget(self._stack)

        # Remote Operator Token section (strictly hidden for zero-login local_embedded mode)
        self._remote_token_box = QWidget()
        tok_outer = QVBoxLayout(self._remote_token_box)
        tok_outer.setContentsMargins(0, 0, 0, 0)
        tok_outer.setSpacing(8)
        tok_form = QFormLayout()
        tok_form.setSpacing(10)
        tok_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        tok_row = QHBoxLayout()
        tok_row.setSpacing(6)
        self._token_edit = QLineEdit()
        apply_mono_style(self._token_edit)
        self._token_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._token_edit.setPlaceholderText("粘贴远端维护凭证 Operator Token (mao1.*)")
        btn_toggle = QPushButton("显示")
        btn_toggle.setCheckable(True)
        btn_toggle.toggled.connect(
            lambda checked: self._token_edit.setEchoMode(
                QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password
            )
        )
        btn_tok_file = QPushButton("从文件读取")
        btn_tok_file.clicked.connect(self._load_token_from_file)
        tok_row.addWidget(self._token_edit, 1)
        tok_row.addWidget(btn_toggle)
        tok_row.addWidget(btn_tok_file)
        tok_form.addRow("远端维护凭证", tok_row)

        self._remember_cb = QCheckBox(
            "使用系统加密凭证库记住此远端票据（Windows DPAPI CurrentUser / POSIX 0600）"
        )
        self._remember_cb.setChecked(True)
        tok_form.addRow("", self._remember_cb)
        tok_outer.addLayout(tok_form)

        note = plain_label(
            "安全提示：远端管理连接仅接受独立的维护凭证 (mao1.*)，绝不接管任何 Agent 凭证 (mam1./mae1.)。",
            object_name="Muted",
            word_wrap=True,
        )
        tok_outer.addWidget(note)
        root.addWidget(self._remote_token_box)

        # Action buttons
        btns = QHBoxLayout()
        btns.addStretch(1)
        btn_cancel = QPushButton("取消")
        btn_cancel.clicked.connect(self.reject)
        btns.addWidget(btn_cancel)
        btn_ok = QPushButton("启动并进入工作台")
        btn_ok.setProperty("variant", "primary")
        btn_ok.setDefault(True)
        btn_ok.clicked.connect(self._on_accept)
        btns.addWidget(btn_ok)
        root.addLayout(btns)

        self._reload_combo(select_id=config.active_profile_id)

    @property
    def selected_profile(self) -> ConnectionProfile | None:
        return self._selected_profile

    @property
    def entered_token(self) -> str:
        return self._entered_token

    @property
    def remember_token(self) -> bool:
        return self._remember_token

    def _reload_combo(self, *, select_id: str | None = None) -> None:
        self._profile_combo.blockSignals(True)
        self._profile_combo.clear()
        selected_idx = 0
        for idx, prof in enumerate(self._config.profiles):
            tag = "本机自托管" if prof.mode == "local_embedded" else "远端服务"
            self._profile_combo.addItem(f"[{tag}] {prof.name}", prof.profile_id)
            if select_id and prof.profile_id == select_id:
                selected_idx = idx
        self._profile_combo.setCurrentIndex(selected_idx)
        self._profile_combo.blockSignals(False)
        self._on_profile_changed(selected_idx)

    def _current_profile(self) -> ConnectionProfile | None:
        pid = self._profile_combo.currentData()
        for prof in self._config.profiles:
            if prof.profile_id == pid:
                return prof
        return None

    def _on_profile_changed(self, _index: int) -> None:
        prof = self._current_profile()
        if prof is None:
            return
        self._btn_delete.setEnabled(len(self._config.profiles) > 1)
        if prof.mode == "local_embedded":
            self._stack.setCurrentIndex(0)
            self._remote_token_box.setVisible(False)
            self._local_name.setText(prof.name)
            self._local_db.setText(prof.db_path)
            self._local_host.setText(prof.host)
            self._local_port.setValue(prof.port)
            self._local_public_url.setText(prof.public_mcp_url or "")
            self._local_tray.setChecked(prof.minimize_to_tray_on_close)
            self._token_edit.clear()
        else:
            self._stack.setCurrentIndex(1)
            self._remote_token_box.setVisible(True)
            self._remote_name.setText(prof.name)
            self._remote_url.setText(prof.base_url)
            self._remote_proxy.setChecked(prof.allow_system_proxy)
            saved_tok = self._credential_store.load_token(prof.profile_id)
            self._token_edit.setText(saved_tok or "")

    def _add_local_profile(self) -> None:
        pid = f"local_{uuid.uuid4().hex[:6]}"
        db = self._config_store.data_dir / f"workspace_{pid}.sqlite"
        prof = self._config_store.make_default_local_profile(
            db_path=db,
            profile_id=pid,
            name=f"本机工作区 ({pid[-4:]})",
        )
        self._config.upsert_profile(prof)
        self._reload_combo(select_id=pid)

    def _add_remote_profile(self) -> None:
        pid = f"remote_{uuid.uuid4().hex[:6]}"
        prof = ConnectionProfile(
            profile_id=pid,
            name="远端 MCP 服务",
            mode="remote",
            base_url="http://127.0.0.1:8765",
        )
        self._config.upsert_profile(prof)
        self._reload_combo(select_id=pid)

    def _delete_current_profile(self) -> None:
        prof = self._current_profile()
        if prof is None or len(self._config.profiles) <= 1:
            return
        self._config.remove_profile(prof.profile_id)
        self._credential_store.delete_token(prof.profile_id)
        self._config_store.save(self._config)
        self._reload_combo(select_id=self._config.active_profile_id)

    def _pick_db_path(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self,
            "选择或新建 SQLite 数据库文件",
            self._local_db.text()
            or str(self._config_store.data_dir / "workspace.sqlite"),
            "SQLite Database (*.sqlite *.db);;All Files (*)",
        )
        if path:
            self._local_db.setText(path)

    def _load_token_from_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "选择包含 Bearer Token 的文本文件",
            "",
            "Token Files (*.token *.txt);;All Files (*)",
        )
        if path:
            try:
                tok = Path(path).read_text(encoding="utf-8").strip()
                self._token_edit.setText(tok)
            except OSError as exc:
                QMessageBox.warning(self, "读取失败", f"无法读取凭证文件：{exc}")

    def _on_accept(self) -> None:
        prof = self._current_profile()
        if prof is None:
            return
        if prof.mode == "local_embedded":
            db_txt = self._local_db.text().strip()
            if not db_txt:
                QMessageBox.warning(self, "参数缺失", "请填写本机 SQLite 数据库路径。")
                return
            db_p = Path(db_txt).resolve()
            prof.name = self._local_name.text().strip() or "本机工作区"
            prof.db_path = str(db_p)
            prof.blob_dir = str(db_p.parent / f"{db_p.stem}_blobs")
            prof.host = self._local_host.text().strip() or "127.0.0.1"
            prof.port = int(self._local_port.value())
            prof.public_mcp_url = self._local_public_url.text().strip() or None
            prof.minimize_to_tray_on_close = self._local_tray.isChecked()
            self._entered_token = ""
            self._remember_token = False
        else:
            url_txt = self._remote_url.text().strip().rstrip("/")
            if not (url_txt.startswith("http://") or url_txt.startswith("https://")):
                QMessageBox.warning(
                    self, "参数无效", "远端服务地址必须以 http:// 或 https:// 开头。"
                )
                return
            if not self._token_edit.text().strip():
                QMessageBox.warning(
                    self,
                    "缺少凭证",
                    "连接远端服务时必须提供远端维护凭证 (mao1.*)。",
                )
                return
            prof.name = self._remote_name.text().strip() or "远端 MCP 服务"
            prof.base_url = url_txt
            prof.allow_system_proxy = self._remote_proxy.isChecked()
            self._entered_token = self._token_edit.text().strip()
            self._remember_token = self._remember_cb.isChecked()

        self._config.upsert_profile(prof)
        self._config.active_profile_id = prof.profile_id
        self._config_store.save(self._config)
        self._selected_profile = prof
        self.accept()
