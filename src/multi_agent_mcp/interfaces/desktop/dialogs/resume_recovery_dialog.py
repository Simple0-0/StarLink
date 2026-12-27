"""One-click verified resume-secret reset & local protected v2 recovery dialog."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from multi_agent_mcp.client.enrollment_client import (
    default_bridge_state_dir,
    verified_import_resume_secret,
)
from multi_agent_mcp.interfaces.desktop.api_client import (
    DesktopApiClient,
    generate_operation_id,
)
from multi_agent_mcp.interfaces.desktop.theme import apply_mono_style, plain_label


class ResumeRecoveryDialog(QDialog):
    """Two-step safe recovery for lost AgentSession `mar1.` resume credentials."""

    def __init__(
        self,
        *,
        api: DesktopApiClient,
        session_item: dict[str, Any],
        state_dir: Path | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._api = api
        self._session_item = session_item
        self._state_dir = state_dir or default_bridge_state_dir()
        ref = session_item.get("session") or {}
        self._session_id = str(ref.get("id") or "")
        self._session_name = str(ref.get("name") or self._session_id)
        self._enrollment_id = str(session_item.get("enrollment_id") or "")
        self._identity_kind = str(
            session_item.get("enrollment_identity_kind") or "conversation"
        )
        self._reset_secret: str = ""
        self._saved_local_path: Path | None = None

        self.setWindowTitle(f"重置并恢复续接凭证 · {self._session_name}")
        self.setMinimumSize(680, 560)

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 18, 18, 18)
        root.setSpacing(10)

        root.addWidget(
            plain_label(
                "安全重置：默认先核验您填写的宿主命名空间与原生身份键与服务端绑定一致，"
                "通过后才作废旧 mar1. 并签发新凭证；重置后可直接一键写入本机受保护 v2 存储。",
                object_name="WarningBanner",
                word_wrap=True,
            )
        )

        form = QFormLayout()
        form.setSpacing(8)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        form.addRow(
            "目标会话", plain_label(f"{self._session_name} ({self._session_id})")
        )
        url_lbl = plain_label(self._api.base_url, selectable=True)
        apply_mono_style(url_lbl)
        form.addRow("服务端地址", url_lbl)
        self._link_id = QLineEdit()
        apply_mono_style(self._link_id)
        self._link_id.setPlaceholderText(
            "填写已授权的接入凭证 ID (enr_…)，请勿输入密钥"
        )
        enr_lbl = plain_label(self._enrollment_id, selectable=True)
        apply_mono_style(enr_lbl)
        form.addRow(
            "所属接入凭证",
            enr_lbl if self._enrollment_id else self._link_id,
        )

        self._mode_combo = QComboBox()
        for mode_val, label in [
            ("conversation", "conversation（原生逐对话 1:1）"),
            ("persistent", "persistent（显式应用级持久共享）"),
            ("workspace", "workspace（显式工作目录共享）"),
        ]:
            self._mode_combo.addItem(label, mode_val)
        idx = self._mode_combo.findData(self._identity_kind)
        if idx >= 0:
            self._mode_combo.setCurrentIndex(idx)
        self._mode_combo.setEnabled(False)
        form.addRow("身份绑定模式", self._mode_combo)

        self._ns_edit = QLineEdit()
        self._ns_edit.setPlaceholderText(
            "例如：codex / claude_code / native_sdk / desktop_shared"
        )
        form.addRow("宿主命名空间 (host_namespace)", self._ns_edit)

        self._key_edit = QLineEdit()
        self._key_edit.setPlaceholderText(
            "输入原生对话 threadId / session_id / identity_key"
        )
        form.addRow("原生身份键 (client_identity_key)", self._key_edit)

        self._skip_verify_cb = QCheckBox(
            "跳过重置前身份键核验（仅限跨机远端恢复；风险：将立即作废旧 mar1.）"
        )
        if not self._enrollment_id:
            self._ns_edit.setText(str(session_item.get("native_host_namespace") or ""))
            self._key_edit.setText(str(session_item.get("external_session_id") or ""))
            self._ns_edit.setReadOnly(True)
            self._key_edit.setReadOnly(True)
            self._skip_verify_cb.setEnabled(False)
        form.addRow("", self._skip_verify_cb)
        root.addLayout(form)

        step1_row = QHBoxLayout()
        self._btn_reset = QPushButton("步骤 1：安全重置并生成新 mar1.")
        self._btn_reset.setProperty("variant", "primary")
        self._btn_reset.clicked.connect(self._on_reset_clicked)
        step1_row.addWidget(self._btn_reset)
        step1_row.addStretch(1)
        root.addLayout(step1_row)

        tok_row = QHBoxLayout()
        tok_row.setSpacing(8)
        self._secret_edit = QLineEdit()
        self._secret_edit.setReadOnly(True)
        apply_mono_style(self._secret_edit, read_only=True)
        self._secret_edit.setPlaceholderText(
            "完成步骤 1 后，一次性新 mar1. 将显示在此处"
        )
        self._btn_copy_secret = QPushButton("复制 mar1.")
        self._btn_copy_secret.setEnabled(False)
        self._btn_copy_secret.clicked.connect(
            lambda: QApplication.clipboard().setText(self._secret_edit.text())
        )
        self._btn_save_tmp = QPushButton("保存一次性 .secret 文件")
        self._btn_save_tmp.setEnabled(False)
        self._btn_save_tmp.clicked.connect(self._on_save_temp_secret_file)
        tok_row.addWidget(self._secret_edit, 1)
        tok_row.addWidget(self._btn_copy_secret)
        tok_row.addWidget(self._btn_save_tmp)
        root.addLayout(tok_row)

        step2_row = QHBoxLayout()
        self._btn_write_local = QPushButton(
            "步骤 2：一键校验并写入本机受保护 v2 存储（推荐）"
        )
        self._btn_write_local.setProperty("variant", "primary")
        self._btn_write_local.setEnabled(False)
        self._btn_write_local.clicked.connect(self._on_write_local_clicked)
        step2_row.addWidget(self._btn_write_local)
        step2_row.addStretch(1)
        root.addLayout(step2_row)

        self._status_lbl = plain_label("", object_name="Muted", word_wrap=True)
        root.addWidget(self._status_lbl)

        self._cli_hint_edit = QPlainTextEdit()
        self._cli_hint_edit.setReadOnly(True)
        apply_mono_style(self._cli_hint_edit, read_only=True)
        self._cli_hint_edit.setMaximumHeight(130)
        root.addWidget(self._cli_hint_edit)

        foot = QHBoxLayout()
        foot.addStretch(1)
        btn_close = QPushButton("关闭窗口（自动清除明文）")
        btn_close.clicked.connect(self.accept)
        foot.addWidget(btn_close)
        root.addLayout(foot)

    @property
    def reset_secret(self) -> str:
        return self._reset_secret

    @property
    def saved_local_path(self) -> Path | None:
        return self._saved_local_path

    def current_session_mode(self) -> str:
        return str(self._mode_combo.currentData() or "conversation")

    def execute_reset(self, *, operation_id: str | None = None) -> dict[str, Any]:
        ns = self._ns_edit.text().strip()
        key = self._key_edit.text().strip()
        op_id = operation_id or generate_operation_id("op_rst_mar")
        skip_verify = self._skip_verify_cb.isChecked()
        if not skip_verify and (not ns or not key):
            raise ValueError(
                "请先填写宿主命名空间与原生身份键以在重置前完成服务端绑定核验（或显式勾选跳过核验用于远端导入）。"
            )
        if not self._enrollment_id and not self._link_id.text().strip().startswith(
            "enr_"
        ):
            raise ValueError("请提供接入凭证 ID。")
        res = self._api.reset_session_resume_secret(
            **(
                {"link_enrollment_id": self._link_id.text().strip()}
                if not self._enrollment_id
                else {}
            ),
            session_id=self._session_id,
            operation_id=op_id,
            verify_host_namespace=None if skip_verify else ns,
            verify_client_identity_key=None if skip_verify else key,
        )

        secret = str(res.get("resume_secret") or "")
        enr_id = str(res.get("enrollment_id") or self._enrollment_id)
        self._enrollment_id = enr_id
        self._reset_secret = secret
        self._secret_edit.setText(secret)
        self._secret_edit.setCursorPosition(0)
        has_secret = bool(secret)
        self._btn_copy_secret.setEnabled(has_secret)
        self._btn_save_tmp.setEnabled(has_secret)
        self._btn_write_local.setEnabled(has_secret)
        self._rebuild_cli_hint()
        if has_secret:
            self._status_lbl.setText(
                "服务端已重置续接凭证并吊销旧租约派生票据。请点击「步骤 2」校验并写入本机 v2 存储。"
            )
        return res

    def execute_local_write(self) -> Path:
        if not self._reset_secret:
            raise ValueError("尚未生成新续接凭证，请先完成步骤 1。")
        mode = self.current_session_mode()
        ns = self._ns_edit.text().strip()
        key = self._key_edit.text().strip()
        if not ns or not key:
            raise ValueError(
                "请填写目标宿主命名空间 (host_namespace) 与原生身份键 (client_identity_key)。"
            )
        saved = verified_import_resume_secret(
            api_base_url=self._api.base_url,
            enrollment_id=self._enrollment_id,
            session_id=self._session_id,
            resume_secret=self._reset_secret,
            session_mode=mode,
            host_namespace=ns,
            client_identity_key=key,
            verify_fn=lambda: self._api.verify_session_resume(
                session_id=self._session_id,
                resume_secret=self._reset_secret,
                session_mode=mode,
                host_namespace=ns,
                client_identity_key=key,
            ),
            state_dir=self._state_dir,
        )
        self._saved_local_path = saved
        self._status_lbl.setText(
            f"服务端校验通过，已安全写入本机受保护 v2 存储：{saved}"
        )
        return saved

    def _rebuild_cli_hint(self, *, secret_file_path: str = "<tmp_mar1_file>") -> None:
        mode = self.current_session_mode()
        ns = self._ns_edit.text().strip() or "<host_namespace>"
        key = self._key_edit.text().strip() or "<client_identity_key>"
        cmd = (
            "# 跨机/远端主机安全导入命令：\n"
            f'python -m multi_agent_mcp import-resume-secret --url "{self._api.base_url}" '
            f'--enrollment-id "{self._enrollment_id}" --session-id "{self._session_id}" '
            f'--session-mode "{mode}" --host-namespace "{ns}" --identity-key "{key}" '
            f'--token-file "<mae1_agent.token>" --secret-file "{secret_file_path}" --delete-secret-file'
        )
        self._cli_hint_edit.setPlainText(cmd)

    def _on_reset_clicked(self) -> None:
        try:
            self.execute_reset()
        except Exception as exc:
            self._status_lbl.setText(f"重置被拦截（旧凭证未被修改）：{exc}")
            QMessageBox.warning(self, "重置续接凭证失败", str(exc))

    def _on_write_local_clicked(self) -> None:
        try:
            saved = self.execute_local_write()
            QMessageBox.information(
                self,
                "恢复成功",
                f"服务端绑定校验通过，已原子写入本机受保护 v2 存储：\n{saved}",
            )
        except Exception as exc:
            self._status_lbl.setText(f"校验或写入失败（原本地绑定未受影响）：{exc}")
            QMessageBox.warning(self, "写入本机受保护存储失败", str(exc))

    def _on_save_temp_secret_file(self) -> None:
        if not self._reset_secret:
            return
        default_path = self._state_dir / f"{self._session_id}_reset.secret"
        dest, _ = QFileDialog.getSaveFileName(
            self,
            "保存一次性续接凭证文件 (mar1.)",
            str(default_path),
            "Secret Files (*.secret);;All Files (*)",
        )
        if not dest:
            return
        p = Path(dest).resolve()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(self._reset_secret + "\n", encoding="utf-8")
        if sys.platform != "win32":
            try:
                os.chmod(p, 0o600)
            except OSError:
                pass
        self._rebuild_cli_hint(secret_file_path=str(p))
        self._status_lbl.setText(f"已导出临时秘密文件：{p}（导入后将自动删除）")

    def done(self, result: int) -> None:
        self._reset_secret = ""
        self._secret_edit.clear()
        super().done(result)
