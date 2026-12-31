"""Service status, OperatorCredential (`mao1.`) management, all 4 instance outer-frame allowlists, encrypted secrets vault, and tray/shortcut settings."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from typing import Any

from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from multi_agent_mcp.interfaces.desktop.api_client import (
    DesktopApiClient,
    generate_operation_id,
)
from multi_agent_mcp.interfaces.desktop.config_store import (
    ConnectionProfile,
    CredentialStore,
    DesktopConfig,
    DesktopConfigStore,
)
from multi_agent_mcp.interfaces.desktop.shortcut import install_windows_desktop_shortcut
from multi_agent_mcp.interfaces.desktop.sse_worker import (
    AsyncTaskDispatcher,
    format_client_error,
)
from multi_agent_mcp.interfaces.desktop.theme import (
    apply_mono_style,
    configure_table_columns,
    format_ts_ms,
    make_status_item,
    make_table_item,
    plain_label,
    style_table,
)


def _lines_tuple(edit: QPlainTextEdit) -> tuple[str, ...]:
    return tuple(
        line.strip() for line in edit.toPlainText().splitlines() if line.strip()
    )


class SettingsView(QWidget):
    """Manages local server settings, all 4 outer-frame allowlists, `mao1.` operator credentials, DPAPI secrets, and shortcut."""

    def __init__(
        self,
        *,
        api: DesktopApiClient,
        dispatcher: AsyncTaskDispatcher,
        profile: ConnectionProfile,
        config_store: DesktopConfigStore,
        config: DesktopConfig,
        credential_store: CredentialStore,
        server_mode_label: str,
        mcp_url: str,
        can_read_system_info: bool,
        on_switch_connection: Callable[[], None],
        on_restart_local_server: Callable[[], None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._api = api
        self._dispatcher = dispatcher
        self._profile = profile
        self._config_store = config_store
        self._config = config
        self._credential_store = credential_store
        self._mcp_url = mcp_url
        self._can_read_system_info = can_read_system_info
        self._on_switch = on_switch_connection
        self._on_restart = on_restart_local_server
        self._operators: list[dict[str, Any]] = []

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        body = QWidget()
        lay = QVBoxLayout(body)
        lay.setContentsMargins(16, 16, 16, 16)
        lay.setSpacing(12)

        lay.addWidget(
            plain_label("本地服务、安全外框与维护凭证设置", object_name="PageTitle")
        )

        # 1. Runtime & MCP endpoint card
        info_box = QGroupBox("当前服务与 MCP 接入信息")
        inf = QFormLayout(info_box)
        inf.setSpacing(10)
        inf.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        inf.addRow("运行模式", plain_label(server_mode_label))
        inf.addRow("工作区配置", plain_label(profile.name, word_wrap=True))
        if profile.mode == "local_embedded":
            db_lbl = plain_label(profile.db_path, word_wrap=True, selectable=True)
            apply_mono_style(db_lbl)
            inf.addRow("SQLite 数据库", db_lbl)

        mcp_row = QHBoxLayout()
        mcp_row.setSpacing(8)
        self._mcp_edit = QLineEdit(mcp_url)
        self._mcp_edit.setReadOnly(True)
        apply_mono_style(self._mcp_edit, read_only=True)
        btn_copy_mcp = QPushButton("复制 MCP URL")
        btn_copy_mcp.setProperty("variant", "primary")
        btn_copy_mcp.clicked.connect(
            lambda: QApplication.clipboard().setText(self._mcp_edit.text())
        )
        mcp_row.addWidget(self._mcp_edit, 1)
        mcp_row.addWidget(btn_copy_mcp)
        inf.addRow("MCP 端点地址", mcp_row)

        self._sys_summary = QPlainTextEdit()
        self._sys_summary.setReadOnly(True)
        apply_mono_style(self._sys_summary, read_only=True)
        self._sys_summary.setMaximumHeight(140)
        inf.addRow("运行时只读摘要", self._sys_summary)

        action_row = QHBoxLayout()
        action_row.setSpacing(8)
        btn_switch = QPushButton("切换工作区 / 连接远端服务...")
        btn_switch.clicked.connect(self._on_switch)
        action_row.addWidget(btn_switch)

        btn_ref = QPushButton("刷新服务状态")
        btn_ref.clicked.connect(self.refresh)
        action_row.addWidget(btn_ref)
        action_row.addStretch(1)
        inf.addRow("快捷操作", action_row)
        lay.addWidget(info_box)

        # 2. Persistent Remote Operator Credentials (`mao1.`) Management
        op_box = QGroupBox("远端维护凭证管理 (OperatorCredential · mao1.)")
        op_lay = QVBoxLayout(op_box)
        op_lay.setSpacing(8)
        op_lay.addWidget(
            plain_label(
                "维护凭证 (mao1.) 仅用于远端连接控制面与审批中心，与 Agent 协作凭证 (mam1./mae1.) 彻底隔离，绝不可用于 MCP 或聊天。",
                object_name="Muted",
                word_wrap=True,
            )
        )
        self._op_table = QTableWidget(0, 5)
        self._op_table.setHorizontalHeaderLabels(
            ["Credential ID", "名称", "状态", "创建时间", "吊销时间"]
        )
        style_table(self._op_table)
        self._op_table.setMaximumHeight(150)
        configure_table_columns(
            self._op_table,
            [
                ("interactive", 155),
                ("interactive", 180),
                ("contents", None),
                ("contents", None),
                ("stretch", None),
            ],
        )
        op_lay.addWidget(self._op_table)

        op_btns = QHBoxLayout()
        op_btns.setSpacing(8)
        btn_new_op = QPushButton("+ 签发维护凭证 (mao1.)")
        btn_new_op.setProperty("variant", "subtle")
        btn_new_op.clicked.connect(self._create_operator)
        btn_rev_op = QPushButton("吊销所选维护凭证")
        btn_rev_op.setProperty("variant", "danger")
        btn_rev_op.clicked.connect(self._revoke_operator)
        op_btns.addWidget(btn_new_op)
        op_btns.addWidget(btn_rev_op)
        op_btns.addStretch(1)
        op_lay.addLayout(op_btns)
        lay.addWidget(op_box)

        # 3. Local Embedded Governance & All 4 Instance Outer-Frame Allowlists
        if profile.mode == "local_embedded":
            wg_box = QGroupBox("运行策略与实例安全外框（保存并重启本机服务后生效）")
            wg_form = QFormLayout(wg_box)

            self._direct_audit_cb = QCheckBox(
                "允许桌面控制台只读观测单聊 (DirectChat)（取消勾选则仅显示群聊与审批投递）"
            )
            self._direct_audit_cb.setChecked(bool(profile.allow_direct_chat_audit))
            wg_form.addRow("单聊观测权限", self._direct_audit_cb)

            self._approval_ttl_spin = QSpinBox()
            self._approval_ttl_spin.setRange(1, 720)
            self._approval_ttl_spin.setValue(
                max(1, int(profile.approval_request_ttl_hours))
            )
            self._approval_ttl_spin.setSuffix(" 小时")
            wg_form.addRow("待审批有效期 (TTL)", self._approval_ttl_spin)

            self._wg_enabled_cb = QCheckBox(
                "启用滑动时间窗自动唤醒限流（取消勾选后不限制连续唤醒次数）"
            )
            self._wg_enabled_cb.setChecked(bool(profile.wakeup_guard_enabled))
            wg_form.addRow("自动唤醒限流", self._wg_enabled_cb)

            self._wg_window_spin = QSpinBox()
            self._wg_window_spin.setRange(10, 86400)
            self._wg_window_spin.setValue(int(profile.wakeup_window_seconds))
            self._wg_window_spin.setSuffix(" 秒")
            wg_form.addRow("滑动时间窗长度", self._wg_window_spin)

            self._wg_max_spin = QSpinBox()
            self._wg_max_spin.setRange(1, 500)
            self._wg_max_spin.setValue(int(profile.max_agent_wakeups_per_window))
            self._wg_max_spin.setSuffix(" 条 / 窗")
            wg_form.addRow("每窗最大自动唤醒数", self._wg_max_spin)

            self._wg_cooldown_spin = QSpinBox()
            self._wg_cooldown_spin.setRange(5, 3600)
            self._wg_cooldown_spin.setValue(int(profile.wakeup_cooldown_seconds))
            self._wg_cooldown_spin.setSuffix(" 秒")
            wg_form.addRow("超限冷却恢复时长", self._wg_cooldown_spin)

            self._runtime_idle_ttl_spin = QSpinBox()
            self._runtime_idle_ttl_spin.setRange(10, 86400)
            self._runtime_idle_ttl_spin.setValue(
                max(10, int(profile.runtime_idle_ttl_seconds))
            )
            self._runtime_idle_ttl_spin.setSuffix(" 秒")
            wg_form.addRow("托管进程空闲回收 TTL", self._runtime_idle_ttl_spin)

            def _sync_wg_enabled(checked: bool) -> None:
                self._wg_window_spin.setEnabled(checked)
                self._wg_max_spin.setEnabled(checked)
                self._wg_cooldown_spin.setEnabled(checked)

            self._wg_enabled_cb.toggled.connect(_sync_wg_enabled)
            _sync_wg_enabled(self._wg_enabled_cb.isChecked())

            self._ws_allowlist_edit = self._make_allowlist_edit(
                profile.allowed_workspace_roots,
                "允许的工作区根目录前缀（每行一个绝对路径；留空不加额外外框限制）",
            )
            wg_form.addRow("工作目录外框白名单", self._ws_allowlist_edit)

            self._ssh_allowlist_edit = self._make_allowlist_edit(
                profile.allowed_ssh_hosts,
                "允许连接的 SSH 主机名（每行一个；留空不加额外外框限制）",
            )
            wg_form.addRow("SSH 主机外框白名单", self._ssh_allowlist_edit)

            self._exe_allowlist_edit = self._make_allowlist_edit(
                profile.allowed_launch_executables,
                "允许启动的 CLI 可执行文件或basename（每行一个；留空不加额外外框限制）",
            )
            wg_form.addRow("可执行程序外框白名单", self._exe_allowlist_edit)

            self._cb_allowlist_edit = self._make_allowlist_edit(
                profile.allowed_mcp_callback_urls,
                "允许的直连 MCP 回调 URL 前缀（每行一个；留空不加额外外框限制）",
            )
            wg_form.addRow("MCP 回调外框白名单", self._cb_allowlist_edit)

            wg_btns = QHBoxLayout()
            btn_save_wg = QPushButton("保存策略与安全外框并重启本机服务")
            btn_save_wg.setProperty("variant", "primary")
            btn_save_wg.clicked.connect(self._save_policy_and_restart)
            wg_btns.addWidget(btn_save_wg)
            wg_btns.addStretch(1)
            wg_form.addRow("", wg_btns)
            lay.addWidget(wg_box)

            # 4. Local encrypted Secret References vault
            sec_box = QGroupBox(
                "本机加密密钥引用库（供 SSH credential_ref 与 env_secret_refs 使用）"
            )
            sv = QVBoxLayout(sec_box)
            sv.addWidget(
                plain_label(
                    "仅展示已保存的引用键名，绝不回显明文；通过系统加密凭证库保护，增删后重启本机服务即注入内存。",
                    object_name="Muted",
                    word_wrap=True,
                )
            )
            self._sec_list = QListWidget()
            self._sec_list.setMaximumHeight(100)
            sv.addWidget(self._sec_list)

            s_btns = QHBoxLayout()
            btn_add_sec = QPushButton("+ 添加/更新密钥引用")
            btn_add_sec.clicked.connect(self._add_secret_ref)
            btn_del_sec = QPushButton("删除所选引用")
            btn_del_sec.setProperty("variant", "danger")
            btn_del_sec.clicked.connect(self._delete_secret_ref)
            btn_restart = QPushButton("重启本机服务使生效")
            btn_restart.setProperty("variant", "primary")
            btn_restart.clicked.connect(self._on_restart)
            s_btns.addWidget(btn_add_sec)
            s_btns.addWidget(btn_del_sec)
            s_btns.addWidget(btn_restart)
            s_btns.addStretch(1)
            sv.addLayout(s_btns)
            lay.addWidget(sec_box)
            self._reload_secret_list()
        else:
            self._sec_list = None

        # 5. Desktop Preferences & Windows Shortcut
        pref_box = QGroupBox("桌面程序偏好与快捷启动")
        pv = QVBoxLayout(pref_box)
        self._tray_cb = QCheckBox(
            "关闭主窗口时最小化到系统托盘，保持本机 MCP 服务持续为外部 Agent 在线"
        )
        self._tray_cb.setChecked(profile.minimize_to_tray_on_close)
        self._tray_cb.toggled.connect(self._toggle_tray_pref)
        pv.addWidget(self._tray_cb)

        sc_row = QHBoxLayout()
        btn_shortcut = QPushButton(
            "在 Windows 桌面创建无黑框快捷方式 (Multi-Agent MCP.lnk)"
        )
        btn_shortcut.setEnabled(sys.platform == "win32")
        btn_shortcut.clicked.connect(self._create_shortcut)
        sc_row.addWidget(btn_shortcut)
        sc_row.addStretch(1)
        pv.addLayout(sc_row)
        lay.addWidget(pref_box)

        lay.addStretch(1)
        scroll.setWidget(body)
        outer.addWidget(scroll)

    @staticmethod
    def _make_allowlist_edit(
        values: tuple[str, ...], placeholder: str
    ) -> QPlainTextEdit:
        ed = QPlainTextEdit()
        apply_mono_style(ed)
        ed.setPlaceholderText(placeholder)
        ed.setMaximumHeight(68)
        if values:
            ed.setPlainText("\n".join(values))
        return ed

    def refresh(self) -> None:
        def _work() -> tuple[dict[str, Any] | None, dict[str, Any]]:
            sys_res = self._api.system_info() if self._can_read_system_info else None
            ops_res = self._api.list_operators(limit=100)
            return sys_res, ops_res

        def _ok(pair: tuple[dict[str, Any] | None, dict[str, Any]]) -> None:
            sys_res, ops_res = pair
            if sys_res is not None:
                self._sys_summary.setPlainText(
                    json.dumps(sys_res, ensure_ascii=False, indent=2)
                )
            self._operators = list(ops_res.get("operators") or [])
            self._op_table.setRowCount(len(self._operators))
            for r, op in enumerate(self._operators):
                cid = str(op.get("credential_id") or "")
                oname = str(op.get("name") or "")
                ost = str(op.get("status") or "")
                self._op_table.setItem(
                    r, 0, make_table_item(cid, tooltip=cid, mono=True)
                )
                self._op_table.setItem(r, 1, make_table_item(oname, tooltip=oname))
                self._op_table.setItem(
                    r, 2, make_status_item(ost, "ok" if ost == "active" else "danger")
                )
                self._op_table.setItem(
                    r,
                    3,
                    make_table_item(format_ts_ms(op.get("created_at_ms")), mono=True),
                )
                rev_txt = (
                    format_ts_ms(op.get("revoked_at_ms"))
                    if op.get("revoked_at_ms")
                    else "-"
                )
                self._op_table.setItem(
                    r,
                    4,
                    make_table_item(
                        rev_txt,
                        mono=bool(op.get("revoked_at_ms")),
                        muted=not bool(op.get("revoked_at_ms")),
                    ),
                )

        def _err(exc: BaseException) -> None:
            self._sys_summary.setPlainText(f"读取失败：{format_client_error(exc)}")

        self._dispatcher.submit(_work, on_success=_ok, on_error=_err)

    def _create_operator(self) -> None:
        name, ok = QInputDialog.getText(
            self, "签发远端维护凭证 (mao1.)", "维护凭证名称（例如 laptop-ops）："
        )
        if not ok or not name.strip():
            return

        def _ok(res: dict[str, Any]) -> None:
            self.refresh()
            tok = str(res.get("operator_token") or "")
            if tok:
                QApplication.clipboard().setText(tok)
                QMessageBox.information(
                    self,
                    "一次性维护凭证已签发（已复制到剪贴板）",
                    f"维护凭证 (mao1.) 仅展示此一次，服务端仅保存哈希：\n\n{tok}\n\n"
                    "请妥善保存用于远端桌面连接（此凭证绝不可用于 MCP 或聊天）。",
                )

        self._dispatcher.submit(
            lambda: self._api.create_operator(
                {
                    "name": name.strip(),
                    "operation_id": generate_operation_id("op_crt_op"),
                }
            ),
            on_success=_ok,
            on_error=lambda e: QMessageBox.warning(
                self, "签发失败", format_client_error(e)
            ),
        )

    def _revoke_operator(self) -> None:
        row = self._op_table.currentRow()
        if not (0 <= row < len(self._operators)):
            QMessageBox.information(self, "提示", "请先选中一条维护凭证。")
            return
        op = self._operators[row]
        cid = str(op.get("credential_id") or "")
        if op.get("status") == "revoked":
            QMessageBox.information(self, "提示", "该维护凭证已处于 revoked 状态。")
            return
        if (
            QMessageBox.question(
                self,
                "吊销维护凭证",
                f"确定立即吊销维护凭证 {cid}（{op.get('name')}）吗？\n使用该凭证的远端控制面实时连接将立即断开。",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        self._dispatcher.submit(
            lambda: self._api.revoke_operator(
                credential_id=cid,
                operation_id=generate_operation_id("op_rev_op"),
            ),
            on_success=lambda _r: self.refresh(),
            on_error=lambda e: QMessageBox.warning(
                self, "吊销失败", format_client_error(e)
            ),
        )

    def _reload_secret_list(self) -> None:
        if self._sec_list is None:
            return
        self._sec_list.clear()
        refs = self._credential_store.load_secret_references(self._profile.profile_id)
        for name in sorted(refs.keys()):
            self._sec_list.addItem(name)

    def _add_secret_ref(self) -> None:
        key, ok1 = QInputDialog.getText(
            self, "添加密钥引用", "引用名（例如 SSH_PROD_KEY 或 ANTHROPIC_KEY）："
        )
        if not ok1 or not key.strip():
            return
        val, ok2 = QInputDialog.getText(
            self,
            "设置密钥值",
            f"输入引用「{key.strip()}」对应的密钥值或私钥路径：",
            QLineEdit.EchoMode.Password,
        )
        if not ok2 or not val:
            return
        refs = self._credential_store.load_secret_references(self._profile.profile_id)
        refs[key.strip()] = val
        self._credential_store.save_secret_references(self._profile.profile_id, refs)
        self._reload_secret_list()
        QMessageBox.information(
            self,
            "已加密保存",
            f"引用名「{key.strip()}」已存入系统加密凭证库，点击重启本机服务后生效。",
        )

    def _delete_secret_ref(self) -> None:
        if self._sec_list is None:
            return
        item = self._sec_list.currentItem()
        if item is None:
            return
        key = item.text()
        refs = self._credential_store.load_secret_references(self._profile.profile_id)
        refs.pop(key, None)
        self._credential_store.save_secret_references(self._profile.profile_id, refs)
        self._reload_secret_list()

    def _save_policy_and_restart(self) -> None:
        self._profile.allow_direct_chat_audit = self._direct_audit_cb.isChecked()
        self._profile.approval_request_ttl_hours = int(self._approval_ttl_spin.value())
        self._profile.wakeup_guard_enabled = self._wg_enabled_cb.isChecked()
        self._profile.wakeup_window_seconds = int(self._wg_window_spin.value())
        self._profile.max_agent_wakeups_per_window = int(self._wg_max_spin.value())
        self._profile.wakeup_cooldown_seconds = int(self._wg_cooldown_spin.value())
        self._profile.runtime_idle_ttl_seconds = int(
            self._runtime_idle_ttl_spin.value()
        )
        self._profile.allowed_workspace_roots = _lines_tuple(self._ws_allowlist_edit)
        self._profile.allowed_ssh_hosts = _lines_tuple(self._ssh_allowlist_edit)
        self._profile.allowed_launch_executables = _lines_tuple(
            self._exe_allowlist_edit
        )
        self._profile.allowed_mcp_callback_urls = _lines_tuple(self._cb_allowlist_edit)
        self._config.upsert_profile(self._profile)
        self._config_store.save(self._config)
        self._on_restart()

    def _toggle_tray_pref(self, checked: bool) -> None:
        self._profile.minimize_to_tray_on_close = checked
        self._config.upsert_profile(self._profile)
        self._config_store.save(self._config)

    def _create_shortcut(self) -> None:
        try:
            lnk = install_windows_desktop_shortcut(
                data_dir=self._config_store.data_dir,
            )
            QMessageBox.information(
                self, "创建成功", f"已在桌面创建无黑框快捷方式：\n{lnk}"
            )
        except Exception as exc:
            QMessageBox.warning(self, "创建失败", str(exc))
