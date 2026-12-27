"""Manual Session AccessTicket (`mam1.`) issuance dialog and one-time plaintext reveal."""

from __future__ import annotations

import json
import os
import re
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
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from multi_agent_mcp.interfaces.desktop.api_client import generate_operation_id
from multi_agent_mcp.interfaces.desktop.config_store import default_desktop_data_dir
from multi_agent_mcp.interfaces.desktop.theme import apply_mono_style, plain_label


def resolve_stdio_python_executable() -> str:
    """Resolve console `python.exe` (NEVER `pythonw.exe`) so stdio-bridge has working stdin/stdout streams."""
    exe = Path(sys.executable).resolve()
    if exe.name.lower() == "pythonw.exe":
        cand = exe.with_name("python.exe")
        if cand.is_file():
            return str(cand)
    return str(exe)


class IssueTicketDialog(QDialog):
    """Issues a manual AccessTicket (`mam1.`) strictly for non-enrolled pull_only or http_push AgentSessions."""

    def __init__(
        self,
        *,
        sessions: list[dict[str, Any]],
        preset_session_id: str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("签发手工会话访问票据 (mam1.)")
        self.setMinimumWidth(540)
        self._payload: dict[str, Any] | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 18, 18, 18)
        root.setSpacing(10)
        root.addWidget(
            plain_label(
                "仅支持为手工创建的 pull_only / http_push 会话签发静态票据；所有普通会话共享统一的 8 工具协作目录。\n"
                "远端控制面维护请到「服务与设置」签发独立的维护凭证 (mao1.)。",
                object_name="Muted",
                word_wrap=True,
            )
        )

        form = QFormLayout()
        self._sess_combo = QComboBox()
        eligible = [
            s
            for s in sessions
            if s.get("status") == "active"
            and not s.get("is_auto_enrolled")
            and s.get("wakeup_mode") in {"pull_only", "http_push", None}
        ]
        selected_idx = 0
        for idx, item in enumerate(eligible):
            ref = item.get("session") or {}
            sid = str(ref.get("id") or "")
            sname = str(ref.get("name") or sid)
            self._sess_combo.addItem(f"{sname} ({sid})", {"id": sid, "name": sname})
            if preset_session_id and sid == preset_session_id:
                selected_idx = idx
        if self._sess_combo.count() > 0:
            self._sess_combo.setCurrentIndex(selected_idx)
        form.addRow("目标 AgentSession", self._sess_combo)

        ttl_row = QHBoxLayout()
        self._use_ttl = QCheckBox("设置有效期（秒）：")
        self._ttl_spin = QSpinBox()
        self._ttl_spin.setRange(60, 31536000)
        self._ttl_spin.setValue(86400)
        self._ttl_spin.setEnabled(False)
        self._use_ttl.toggled.connect(self._ttl_spin.setEnabled)
        ttl_row.addWidget(self._use_ttl)
        ttl_row.addWidget(self._ttl_spin)
        ttl_row.addStretch(1)
        form.addRow("票据有效期", ttl_row)
        root.addLayout(form)

        btns = QHBoxLayout()
        btns.addStretch(1)
        btn_cancel = QPushButton("取消")
        btn_cancel.clicked.connect(self.reject)
        btns.addWidget(btn_cancel)
        btn_ok = QPushButton("签发票据 (mam1.)")
        btn_ok.setProperty("variant", "primary")
        btn_ok.clicked.connect(self._on_submit)
        btns.addWidget(btn_ok)
        root.addLayout(btns)

    @property
    def payload(self) -> dict[str, Any] | None:
        return self._payload

    def _on_submit(self) -> None:
        ref = self._sess_combo.currentData()
        if not ref:
            QMessageBox.warning(
                self,
                "无可签发会话",
                "请先手工创建一个 pull_only 或 http_push 类型的 AgentSession。",
            )
            return
        self._payload = {
            "operation_id": generate_operation_id("op_tkt"),
            "target_session": ref,
            "ttl_seconds": (
                int(self._ttl_spin.value()) if self._use_ttl.isChecked() else None
            ),
        }
        self.accept()


class TicketRevealDialog(QDialog):
    """Shows a freshly minted Bearer token ONCE with ready-to-use Codex, HTTP MCP, Claude Desktop, and Agent prompt tabs."""

    def __init__(
        self,
        *,
        ticket_id: str,
        access_token: str,
        mcp_url: str,
        label_hint: str = "agent",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._ticket_id = ticket_id
        self._token = access_token
        self._mcp_url = mcp_url
        self._label_hint = re.sub(r"[^A-Za-z0-9_-]", "_", label_hint.strip()) or "agent"
        self._saved_token_file: Path | None = None
        self._py_exe = resolve_stdio_python_executable()

        self.setWindowTitle(f"一次性会话票据与接入指南 · {ticket_id}")
        self.setMinimumSize(680, 540)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)
        root.addWidget(
            plain_label(
                "安全提醒：服务端仅存储哈希，关闭本窗口后明文凭证将永久清除。建议先点「保存 .token 文件」，再用 --token-file 接入。",
                object_name="WarningBanner",
                word_wrap=True,
            )
        )

        tok_row = QHBoxLayout()
        tok_row.setSpacing(8)
        self._tok_edit = QLineEdit(access_token)
        self._tok_edit.setReadOnly(True)
        apply_mono_style(self._tok_edit, read_only=True)
        btn_copy_tok = QPushButton("复制 Token")
        btn_copy_tok.clicked.connect(
            lambda: QApplication.clipboard().setText(self._tok_edit.text())
        )
        btn_save_file = QPushButton("保存为 .token 文件（推荐）")
        btn_save_file.setProperty("variant", "primary")
        btn_save_file.clicked.connect(self._save_token_file)
        tok_row.addWidget(self._tok_edit, 1)
        tok_row.addWidget(btn_copy_tok)
        tok_row.addWidget(btn_save_file)
        root.addLayout(tok_row)

        self._saved_lbl = plain_label("", object_name="Muted", word_wrap=True)
        self._saved_lbl.setVisible(False)
        root.addWidget(self._saved_lbl)

        self.tabs = QTabWidget()
        self._codex_edit = self._make_readonly_box()
        self._http_edit = self._make_readonly_box()
        self._claude_edit = self._make_readonly_box()
        self._prompt_edit = self._make_readonly_box()

        self.tabs.addTab(self._codex_edit, "Codex CLI")
        self.tabs.addTab(self._http_edit, "HTTP MCP (Antigravity/Cursor)")
        self.tabs.addTab(self._claude_edit, "Claude Desktop")
        self.tabs.addTab(self._prompt_edit, "Agent 安装提示词")
        root.addWidget(self.tabs, 1)

        btns = QHBoxLayout()
        btn_copy_tab = QPushButton("复制当前标签页内容")
        btn_copy_tab.setProperty("variant", "primary")
        btn_copy_tab.clicked.connect(self._copy_current_tab)
        btns.addWidget(btn_copy_tab)
        btns.addStretch(1)
        btn_close = QPushButton("我已保存，关闭窗口")
        btn_close.clicked.connect(self.accept)
        btns.addWidget(btn_close)
        root.addLayout(btns)

        self._rebuild_snippets()

    @staticmethod
    def _make_readonly_box() -> QPlainTextEdit:
        ed = QPlainTextEdit()
        ed.setReadOnly(True)
        apply_mono_style(ed, read_only=True)
        return ed

    def _effective_token_path_str(self) -> str:
        if self._saved_token_file is not None:
            return str(self._saved_token_file)
        default_dir = default_desktop_data_dir() / "tokens"
        return str(default_dir / f"{self._label_hint}.token")

    def _save_token_file(self) -> None:
        default_dir = default_desktop_data_dir() / "tokens"
        default_dir.mkdir(parents=True, exist_ok=True)
        default_path = default_dir / f"{self._label_hint}.token"
        dest, _ = QFileDialog.getSaveFileName(
            self,
            "保存专属 Bearer Token 文件",
            str(default_path),
            "Token Files (*.token);;All Files (*)",
        )
        if not dest:
            return
        p = Path(dest).resolve()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(self._token + "\n", encoding="utf-8")
        if sys.platform != "win32":
            try:
                os.chmod(p, 0o600)
            except OSError:
                pass
        self._saved_token_file = p
        self._saved_lbl.setText(
            f"已保存 Token 文件：{p}（下方所有配置与提示词已自动填入该路径）"
        )
        self._saved_lbl.setVisible(True)
        self._rebuild_snippets()

    def _rebuild_snippets(self) -> None:
        tok_path = self._effective_token_path_str()
        py_toml = self._py_exe.replace("\\", "\\\\")
        tok_toml = tok_path.replace("\\", "\\\\")

        codex_text = (
            f'codex mcp add multi_agent_mcp -- "{self._py_exe}" -m multi_agent_mcp stdio-bridge --url "{self._mcp_url}" --token-file "{tok_path}"\n\n'
            "# 或者写入 ~/.codex/config.toml：\n"
            "[mcp_servers.multi_agent_mcp]\n"
            f'command = "{py_toml}"\n'
            f'args = ["-m", "multi_agent_mcp", "stdio-bridge", "--url", "{self._mcp_url}", "--token-file", "{tok_toml}"]\n'
        )
        self._codex_edit.setPlainText(codex_text)

        http_snippet = {
            "mcpServers": {
                "multi-agent-mcp": {
                    "type": "http",
                    "url": self._mcp_url,
                    "headers": {"Authorization": f"Bearer {self._token}"},
                }
            }
        }
        http_text = (
            f'agy mcp add multi_agent_mcp -- "{self._py_exe}" -m multi_agent_mcp stdio-bridge --url "{self._mcp_url}" --token-file "{tok_path}"\n\n'
            + json.dumps(http_snippet, ensure_ascii=False, indent=2)
        )
        self._http_edit.setPlainText(http_text)

        claude_snippet = {
            "mcpServers": {
                "multi-agent-mcp": {
                    "command": self._py_exe,
                    "args": [
                        "-m",
                        "multi_agent_mcp",
                        "stdio-bridge",
                        "--url",
                        self._mcp_url,
                        "--token-file",
                        tok_path,
                    ],
                }
            }
        }
        self._claude_edit.setPlainText(
            json.dumps(claude_snippet, ensure_ascii=False, indent=2)
        )

        prompt_text = (
            "请帮我安装并配置名为 `multi_agent_mcp` 的本地多 Agent 协作 MCP 服务器：\n\n"
            f'   - command: "{self._py_exe}"\n'
            f'   - args: ["-m", "multi_agent_mcp", "stdio-bridge", "--url", "{self._mcp_url}", "--token-file", "{tok_path}"]\n\n'
            "配置完成后，请调用 `collab_query(action='self')` 验证连通性。"
        )
        self._prompt_edit.setPlainText(prompt_text)

    def _copy_current_tab(self) -> None:
        w = self.tabs.currentWidget()
        if isinstance(w, QPlainTextEdit):
            QApplication.clipboard().setText(w.toPlainText())

    def done(self, result: int) -> None:
        self._token = ""
        self._tok_edit.clear()
        self._http_edit.clear()
        super().done(result)
