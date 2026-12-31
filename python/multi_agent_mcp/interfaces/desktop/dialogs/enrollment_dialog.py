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
from multi_agent_mcp.interfaces.desktop.bridge_config import (
    BridgeCommand,
    installed_bridge,
)
from multi_agent_mcp.interfaces.desktop.config_store import default_desktop_data_dir
from multi_agent_mcp.interfaces.desktop.theme import apply_mono_style, plain_label


class IssueEnrollmentTokenDialog(QDialog):
    """Issues a RegisteredAgent-level enrollment token (`mae1.`) — uniform tool catalog, capacity on RegisteredAgent."""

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
                "Agent 接入凭证（mae1.）用于外部客户端主动接入，包括 WorkBuddy 和 DeepSeek Harness。"
                "普通 AgentSession 使用相同的协作工具。所属 RegisteredAgent 的 max_live_sessions 决定并发上限。",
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
        self._executable = installed_bridge()

        title_prefix = "轮换后的新接入凭证" if is_rotation else "一次性 Agent 接入凭证"
        self.setWindowTitle(f"{title_prefix} · {enrollment_id}")
        self.setMinimumSize(720, 560)

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 18, 18, 18)
        root.setSpacing(10)
        root.addWidget(
            plain_label(
                "安全提醒：mae1. 凭证仅用于 starlink-bridge 自动建立会话与流式租约，绝不可直接传给 /mcp/；"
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

        if not Path(self._executable).is_file():
            root.addWidget(
                plain_label(
                    f"未找到 {self._executable}。请先保存凭证。使用标准输入输出接入前，请在宿主环境安装 StarLink 的平台包。",
                    object_name="WarningBanner",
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
        self._workbuddy_edit = self._make_readonly_box()
        self._deepseek_edit = self._make_readonly_box()
        self._sdk_edit = self._make_readonly_box()

        self.tabs.addTab(self._codex_edit, "Codex 桌面 / CLI")
        self.tabs.addTab(self._claude_code_edit, "Claude Code CLI")
        self.tabs.addTab(self._shared_desktop_edit, "Claude Desktop 等")
        self.tabs.addTab(self._workbuddy_edit, "WorkBuddy")
        self.tabs.addTab(self._deepseek_edit, "DeepSeek Harness")
        self.tabs.addTab(self._sdk_edit, "Python SDK")
        self._host_hint = plain_label("", object_name="WarningBanner", word_wrap=True)
        self.tabs.currentChanged.connect(self._show_host_hint)
        self._show_host_hint()
        root.addWidget(self._host_hint)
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

    def _show_host_hint(self) -> None:
        target = self.tabs.currentWidget()
        instructions = {
            self._workbuddy_edit: "合并到用户或项目的 .workbuddy/mcp.json，只选一处。",
            self._deepseek_edit: (
                "将此 JSON 数组合并到外部 Web 配置 profiles/web/cordis.patch.yml 的顶层列表。"
                "请勿放入托管 acp 配置。"
            ),
        }.get(target)
        self._host_hint.setVisible(instructions is not None)
        if instructions:
            self._host_hint.setText(
                instructions
                + " 该配置共用一个协作身份和已读进度，仅限一个活跃接入进程。"
                "通过 message_read 主动收件，不会自动唤醒窗口。"
            )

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

        bridge = BridgeCommand(self._executable, self._mcp_url, tok_path)
        self._codex_edit.setPlainText(
            "# Codex Desktop / CLI · ~/.codex/config.toml\n"
            "# 使用宿主提供的 threadId，重新打开相同对话时恢复原协作者。\n"
            + bridge.codex(enroll=True)
        )
        hook = {
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "mcp__multi_agent_mcp__.*",
                        "hooks": [{"type": "command", "command": bridge.claude_hook()}],
                    }
                ]
            }
        }
        interactive = bridge.add(
            "claude",
            "--session-mode",
            "conversation",
            "--conversation-source",
            "claude-tool-hook",
            "--host-namespace",
            "claude_code",
        )
        printing = bridge.add(
            "claude",
            "--session-mode",
            "conversation",
            "--conversation-source",
            "env",
            "--conversation-id-env",
            "CLAUDE_CODE_SESSION_ID",
            "--host-namespace",
            "claude_code",
        )
        self._claude_code_edit.setPlainText(
            "# 交互式 Claude Code CLI。命令和 Hook 必须在同一宿主环境运行。\n"
            + interactive
            + "\n\n# 合并到 ~/.claude/settings.json 的 PreToolUse\n"
            + json.dumps(hook, ensure_ascii=False, indent=2)
            + "\n\n# 仅供宿主确实提供 CLAUDE_CODE_SESSION_ID 的打印模式，二选一\n"
            + printing
            + "\n"
        )
        desktop = {
            "mcpServers": {
                "multi-agent-mcp": bridge.persistent(
                    "desktop_shared", f"{self._label_hint}-desktop"
                )
            }
        }
        agy = bridge.add(
            "agy",
            "--session-mode",
            "persistent",
            "--identity-key",
            f"{self._label_hint}-agy",
            "--host-namespace",
            "antigravity",
        )
        opencode = {
            "mcp": {
                "multi_agent_mcp": {
                    "type": "local",
                    "command": [
                        self._executable,
                        *bridge.args(
                            "--session-mode",
                            "persistent",
                            "--identity-key",
                            f"{self._label_hint}-opencode",
                            "--host-namespace",
                            "opencode_shared",
                        ),
                    ],
                }
            }
        }
        self._shared_desktop_edit.setPlainText(
            "# Claude Desktop · 一个共享身份。保留原 identity-key 和命名空间。\n"
            + json.dumps(desktop, ensure_ascii=False, indent=2)
            + "\n\n# Antigravity CLI。WSL 中请使用 Linux 版程序和该环境可读的凭证路径。\n"
            + agy
            + "\n\n# OpenCode 外部共享宿主\n"
            + json.dumps(opencode, ensure_ascii=False, indent=2)
            + "\n"
        )
        self._workbuddy_edit.setPlainText(
            json.dumps(
                {
                    "mcpServers": {
                        "multi-agent-mcp": bridge.persistent("workbuddy", "shared")
                    }
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        deepseek_server = {
            "id": "starlink-mcp",
            "name": "@deepseek-ai/dsh-mcp-client",
            "config": {
                "serverName": "multi_agent_mcp",
                "transport": "stdio",
                **bridge.persistent("deepseek_harness", "shared"),
            },
        }
        self._deepseek_edit.setPlainText(
            json.dumps([{"insert": [deepseek_server]}], ensure_ascii=False, indent=2)
        )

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
