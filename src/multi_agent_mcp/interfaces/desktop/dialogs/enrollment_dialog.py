"""AgentEnrollmentToken (`mae1.`) issuance dialog and one-time reveal with Codex Desktop / Codex CLI template."""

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
from multi_agent_mcp.interfaces.desktop.dialogs.ticket_dialog import (
    resolve_stdio_python_executable,
)
from multi_agent_mcp.interfaces.desktop.theme import apply_mono_style, plain_label


class IssueEnrollmentTokenDialog(QDialog):
    """Issues a RegisteredAgent-level enrollment token (`mae1.`) — uniform 8-tool catalog, capacity on RegisteredAgent."""

    def __init__(
        self,
        *,
        agents: list[dict[str, Any]],
        preset_agent_id: str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("签发 Agent 接入凭证 (mae1.)")
        self.setMinimumWidth(560)
        self._payload: dict[str, Any] | None = None
        self._target_agent_id: str = ""
        self._target_agent_name: str = ""

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 18, 18, 18)
        root.setSpacing(10)
        root.addWidget(
            plain_label(
                "Agent 接入凭证（mae1.）面向外部主动接入客户端（Codex Desktop、Codex CLI、Claude Desktop、Antigravity）。"
                "所有接入的普通 AgentSession 享有统一的 8 工具协作目录，同时运行上限统一由所属 RegisteredAgent 的 max_live_sessions 控制。",
                object_name="Muted",
                word_wrap=True,
            )
        )

        form = QFormLayout()
        self._agent_combo = QComboBox()
        eligible = [
            a
            for a in agents
            if a.get("status") == "active"
            and a.get("wakeup_mode") in {"pull_only", "http_push"}
        ]
        selected_idx = 0
        for idx, ag in enumerate(eligible):
            ref = ag.get("agent") or {}
            aid = str(ref.get("id") or "")
            aname = str(ref.get("name") or aid)
            mode = str(ag.get("wakeup_mode") or "")
            self._agent_combo.addItem(
                f"{aname} ({mode} · {aid})", {"id": aid, "name": aname}
            )
            if preset_agent_id and aid == preset_agent_id:
                selected_idx = idx
        if self._agent_combo.count() > 0:
            self._agent_combo.setCurrentIndex(selected_idx)
        form.addRow("目标 Agent（仅 pull_only / http_push）", self._agent_combo)

        self._label_edit = QLineEdit()
        self._label_edit.setPlaceholderText("例如：本机 Codex Desktop 默认接入凭证")
        if self._agent_combo.count() > 0:
            cur = self._agent_combo.currentData() or {}
            self._label_edit.setText(f"{cur.get('name', 'Agent')} 接入凭证")
        form.addRow("凭证标签", self._label_edit)

        self._discoverable_cb = QCheckBox("新接入的会话默认公开可被其他 Agent 发现")
        self._discoverable_cb.setChecked(True)
        form.addRow("公开可见性", self._discoverable_cb)

        self._lease_ttl = QSpinBox()
        self._lease_ttl.setRange(30, 600)
        self._lease_ttl.setValue(180)
        self._lease_ttl.setSuffix(" 秒")
        form.addRow("活跃租约时长", self._lease_ttl)

        self._ticket_ttl = QSpinBox()
        self._ticket_ttl.setRange(60, 43200)
        self._ticket_ttl.setValue(1800)
        self._ticket_ttl.setSuffix(" 秒")
        form.addRow("短期运行票据 TTL", self._ticket_ttl)

        ttl_row = QHBoxLayout()
        self._use_ttl = QCheckBox("设置接入凭证总有效期（秒）：")
        self._ttl_spin = QSpinBox()
        self._ttl_spin.setRange(60, 31536000)
        self._ttl_spin.setValue(2592000)
        self._ttl_spin.setEnabled(False)
        self._use_ttl.toggled.connect(self._ttl_spin.setEnabled)
        ttl_row.addWidget(self._use_ttl)
        ttl_row.addWidget(self._ttl_spin)
        ttl_row.addStretch(1)
        form.addRow("凭证过期时间", ttl_row)

        root.addLayout(form)

        btns = QHBoxLayout()
        btns.addStretch(1)
        btn_cancel = QPushButton("取消")
        btn_cancel.clicked.connect(self.reject)
        btns.addWidget(btn_cancel)
        btn_ok = QPushButton("签发接入凭证 (mae1.)")
        btn_ok.setProperty("variant", "primary")
        btn_ok.clicked.connect(self._on_submit)
        btns.addWidget(btn_ok)
        root.addLayout(btns)

    @property
    def target_agent_id(self) -> str:
        return self._target_agent_id

    @property
    def target_agent_name(self) -> str:
        return self._target_agent_name

    @property
    def payload(self) -> dict[str, Any] | None:
        return self._payload

    def _on_submit(self) -> None:
        ag_ref = self._agent_combo.currentData()
        if not isinstance(ag_ref, dict) or not ag_ref.get("id"):
            QMessageBox.warning(
                self,
                "无可用 Agent",
                "请先登记至少一个 active 状态的 pull_only 或 http_push Agent（sdk_driver 托管环境由服务端自动签发运行票据）。",
            )
            return
        label = self._label_edit.text().strip()
        if not label:
            QMessageBox.warning(self, "参数缺失", "请填写接入凭证标签。")
            return
        self._target_agent_id = str(ag_ref["id"])
        self._target_agent_name = str(ag_ref["name"])
        self._payload = {
            "agent_name": self._target_agent_name,
            "default_discoverable": self._discoverable_cb.isChecked(),
            "label": label,
            "lease_ttl_seconds": int(self._lease_ttl.value()),
            "operation_id": generate_operation_id("op_enr"),
            "ticket_ttl_seconds": int(self._ticket_ttl.value()),
            "ttl_seconds": (
                int(self._ttl_spin.value()) if self._use_ttl.isChecked() else None
            ),
        }
        self.accept()


def build_codex_desktop_toml_snippet(
    *,
    python_executable: str,
    mcp_url: str,
    token_file_path: str,
) -> str:
    """Authoritative Codex Desktop / Codex CLI `~/.codex/config.toml` snippet (zero plaintext secret in argv)."""
    py_toml = python_executable.replace("\\", "\\\\")
    tok_toml = token_file_path.replace("\\", "\\\\")
    return (
        "# === Codex Desktop / Codex CLI 一键接入模板（~/.codex/config.toml）===\n"
        "# 每个原生线程通过 params._meta.threadId 自动建立/恢复独立 AgentSession（零目录猜测、零明文入参）：\n"
        "[mcp_servers.multi_agent_mcp]\n"
        f'command = "{py_toml}"\n'
        "args = [\n"
        '  "-m", "multi_agent_mcp", "stdio-bridge",\n'
        f'  "--url", "{mcp_url}",\n'
        f'  "--token-file", "{tok_toml}",\n'
        '  "--session-mode", "conversation",\n'
        '  "--conversation-source", "meta-thread-id",\n'
        '  "--host-namespace", "codex",\n'
        '  "--lease-wait-ms", "1000"\n'
        "]\n\n"
        "# 或在终端通过 Codex CLI 命令自动写入：\n"
        f'codex mcp add multi_agent_mcp -- "{python_executable}" -m multi_agent_mcp stdio-bridge '
        f'--url "{mcp_url}" --token-file "{token_file_path}" '
        "--session-mode conversation --conversation-source meta-thread-id --host-namespace codex --lease-wait-ms 1000\n"
    )


class EnrollmentRevealDialog(QDialog):
    """One-time reveal for newly issued or rotated `mae1.` tokens with Codex Desktop/CLI, Claude Code, Desktop & SDK templates."""

    def __init__(
        self,
        *,
        enrollment_id: str,
        enrollment_token: str,
        mcp_url: str,
        agent_name: str = "agent",
        is_rotation: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._enrollment_id = enrollment_id
        self._token = enrollment_token
        self._mcp_url = mcp_url
        self._label_hint = (
            re.sub(r"[^A-Za-z0-9_-]", "_", agent_name.strip().lower()) or "agent"
        )
        self._saved_token_file: Path | None = None
        self._py_exe = resolve_stdio_python_executable()

        title_prefix = "轮换后的新接入凭证" if is_rotation else "一次性 Agent 接入凭证"
        self.setWindowTitle(f"{title_prefix} · {enrollment_id}")
        self.setMinimumSize(720, 560)

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 18, 18, 18)
        root.setSpacing(10)
        root.addWidget(
            plain_label(
                "安全提醒：mae1. 凭证仅用于 stdio-bridge 自动建立会话与流式租约，绝不可直接传给 /mcp/；"
                "服务端仅保存哈希，关闭本窗口后明文将永久清除。请先点击「保存为 *_agent.token 文件」。",
                object_name="WarningBanner",
                word_wrap=True,
            )
        )

        root.addWidget(
            plain_label(
                "新对话首次接入时，请让协作者调用 self_profile 并填写 name，建议使用能体现职责的名称。已接入的对话自动恢复，允许重名。",
                word_wrap=True,
            )
        )

        tok_row = QHBoxLayout()
        tok_row.setSpacing(8)
        self._tok_edit = QLineEdit(enrollment_token)
        self._tok_edit.setReadOnly(True)
        apply_mono_style(self._tok_edit, read_only=True)
        self._tok_edit.setCursorPosition(0)
        btn_copy_tok = QPushButton("复制 mae1. 凭证")
        btn_copy_tok.clicked.connect(
            lambda: QApplication.clipboard().setText(self._tok_edit.text())
        )
        btn_save_file = QPushButton("保存为 *_agent.token 文件（推荐）")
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
        self._claude_code_edit = self._make_readonly_box()
        self._shared_desktop_edit = self._make_readonly_box()
        self._sdk_edit = self._make_readonly_box()

        self.tabs.addTab(self._codex_edit, "Codex Desktop / Codex CLI 接入模板")
        self.tabs.addTab(self._claude_code_edit, "Claude Code CLI (逐对话 1:1)")
        self.tabs.addTab(self._shared_desktop_edit, "Claude Desktop / 显式共享")
        self.tabs.addTab(self._sdk_edit, "自有系统 / Python SDK")
        root.addWidget(self.tabs, 1)

        btns = QHBoxLayout()
        btn_copy_tab = QPushButton("复制当前模板")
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
        return str(default_dir / f"{self._label_hint}_agent.token")

    def _save_token_file(self) -> None:
        default_dir = default_desktop_data_dir() / "tokens"
        default_dir.mkdir(parents=True, exist_ok=True)
        default_path = default_dir / f"{self._label_hint}_agent.token"
        dest, _ = QFileDialog.getSaveFileName(
            self,
            "保存 Agent 接入凭证文件 (mae1.)",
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
            f"已保存 Agent 接入凭证：{p}（下方所有接入模板已自动更新为该路径）"
        )
        self._saved_lbl.setVisible(True)
        self._rebuild_snippets()

    def _rebuild_snippets(self) -> None:
        tok_path = self._effective_token_path_str()
        api_base = self._mcp_url.rstrip("/")
        if api_base.endswith("/mcp"):
            api_base = api_base[: -len("/mcp")]

        self._codex_edit.setPlainText(
            build_codex_desktop_toml_snippet(
                python_executable=self._py_exe,
                mcp_url=self._mcp_url,
                token_file_path=tok_path,
            )
        )

        claude_hook_cfg = {
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "mcp__multi_agent_mcp__.*",
                        "hooks": [
                            {
                                "type": "command",
                                "command": f'"{self._py_exe}" -m multi_agent_mcp claude-tool-hook',
                            }
                        ],
                    }
                ]
            }
        }
        claude_code_text = (
            "# === 交互式 Claude Code CLI（PreToolUse tool_use_id 精确一对一关联）===\n"
            f'claude mcp add multi_agent_mcp -- "{self._py_exe}" -m multi_agent_mcp stdio-bridge --url "{self._mcp_url}" --token-file "{tok_path}" --session-mode conversation --conversation-source claude-tool-hook --host-namespace claude_code\n\n'
            "# 同时将以下 PreToolUse Hook 合并到 ~/.claude/settings.json：\n"
            + json.dumps(claude_hook_cfg, ensure_ascii=False, indent=2)
            + "\n\n"
            "# === 非交互打印模式 (`claude -p`)：直读 CLAUDE_CODE_SESSION_ID ===\n"
            f'claude mcp add multi_agent_mcp -- "{self._py_exe}" -m multi_agent_mcp stdio-bridge --url "{self._mcp_url}" --token-file "{tok_path}" --session-mode conversation --conversation-source env --conversation-id-env CLAUDE_CODE_SESSION_ID --host-namespace claude_code\n'
        )
        self._claude_code_edit.setPlainText(claude_code_text)

        desktop_snippet = {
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
                        "--session-mode",
                        "persistent",
                        "--identity-key",
                        f"{self._label_hint}-desktop",
                        "--host-namespace",
                        "desktop_shared",
                    ],
                }
            }
        }
        shared_text = (
            "# === 显式应用级持久共享身份（Claude Desktop / Antigravity / OpenCode 外部共享宿主）===\n"
            + json.dumps(desktop_snippet, ensure_ascii=False, indent=2)
            + "\n\n# Antigravity CLI（显式持久身份；如需单次隔离请改用 --session-mode ephemeral）：\n"
            + f'agy mcp add multi_agent_mcp -- "{self._py_exe}" -m multi_agent_mcp stdio-bridge --url "{self._mcp_url}" --token-file "{tok_path}" --session-mode persistent --identity-key "{self._label_hint}-agy" --host-namespace antigravity\n'
            + "\n# OpenCode 外部接入（说明：OpenCode MCP tools/call 不携带原生 sessionID，仅支持显式持久共享或 ephemeral）：\n"
            + json.dumps(
                {
                    "mcp": {
                        "multi_agent_mcp": {
                            "type": "local",
                            "command": [
                                self._py_exe,
                                "-m",
                                "multi_agent_mcp",
                                "stdio-bridge",
                                "--url",
                                self._mcp_url,
                                "--token-file",
                                tok_path,
                                "--session-mode",
                                "persistent",
                                "--identity-key",
                                f"{self._label_hint}-opencode",
                                "--host-namespace",
                                "opencode_shared",
                            ],
                        }
                    }
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n"
        )
        self._shared_desktop_edit.setPlainText(shared_text)

        sdk_text = (
            "# === 自有系统 / Python 宿主原生多对话 SDK ===\n"
            "from pathlib import Path\n"
            "from multi_agent_mcp.client import AgentEnrollmentClient\n\n"
            f'token = Path(r"{tok_path}").read_text(encoding="utf-8").strip()\n'
            f'client = AgentEnrollmentClient(api_base_url="{api_base}", enrollment_token=token)\n'
            "catalog = client.discover_tools()\n"
            'handle_a = client.open_conversation("conv-arch-001", host_namespace="native_sdk", session_name="Architect")\n'
            "headers_a = handle_a.get_auth_headers()\n"
            "client.close_all()\n"
        )
        self._sdk_edit.setPlainText(sdk_text)

    def _copy_current_tab(self) -> None:
        w = self.tabs.currentWidget()
        if isinstance(w, QPlainTextEdit):
            QApplication.clipboard().setText(w.toPlainText())

    def done(self, result: int) -> None:
        self._token = ""
        self._tok_edit.clear()
        super().done(result)
