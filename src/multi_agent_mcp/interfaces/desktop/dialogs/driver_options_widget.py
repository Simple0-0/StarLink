"""Reusable driver-aware SessionRuntimeConfig & Model editor widget (native-default first, zero forced overrides)."""

from __future__ import annotations

from typing import Any

from PySide6.QtWidgets import (
    QComboBox,
    QFormLayout,
    QLineEdit,
    QPlainTextEdit,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from multi_agent_mcp.domain.model.agent import (
    DANGEROUS_PERMISSION_MODES,
    DRIVER_ALL_PERMISSION_MODES,
    AgentDriverKind,
)
from multi_agent_mcp.interfaces.desktop.theme import plain_label

PERMISSION_MODE_LABELS: dict[str, str] = {
    "default": "default — 默认权限模式",
    "plan": "plan — 仅规划（只读不改文件）",
    "acceptEdits": "acceptEdits — 自动接受文件编辑",
    "accept-edits": "accept-edits — 自动接受文件编辑",
    "auto": "auto — 自动决策模式",
    "manual": "manual — 手动逐项确认",
    "dontAsk": "dontAsk — 免询问模式 [高危]",
    "bypassPermissions": "bypassPermissions — 跳过全部权限检查 [高危]",
    "bypass-permissions": "bypass-permissions — 跳过全部权限检查 [高危]",
    "untrusted": "untrusted — 非信任命令需审批",
    "on-request": "on-request — 按需审批",
    "never": "never — 永不审批 [高危]",
    "build": "build — 完整构建模式",
}

CODEX_SANDBOX_MODES: tuple[tuple[str, str], ...] = (
    ("（跟随原生默认）", ""),
    ("workspace-write — 仅工作区可写", "workspace-write"),
    ("read-only — 只读沙箱", "read-only"),
    ("danger-full-access — 完全访问 [高危]", "danger-full-access"),
)

ANTIGRAVITY_SANDBOX_OPTIONS: tuple[tuple[str, Any], ...] = (
    ("（跟随原生默认配置）", None),
    ("显式开启终端沙箱 (--sandbox)", True),
)


def is_dangerous_permission_mode(mode: str) -> bool:
    return mode in DANGEROUS_PERMISSION_MODES


def format_session_runtime_summary(
    driver_kind: str | None,
    model: str | None,
    runtime_config: dict[str, Any] | None,
) -> str:
    """Render concise human-readable model + mode + effort summary for Sessions table."""
    if not driver_kind or driver_kind in ("none", "http_push"):
        return model or "-"
    cfg = runtime_config or {}
    parts: list[str] = [model or "（未指定模型）"]
    explicit_any = False
    if driver_kind == "claude_code":
        if cfg.get("permission_mode"):
            parts.append(str(cfg["permission_mode"]))
            explicit_any = True
        if cfg.get("effort"):
            parts.append(f"effort={cfg['effort']}")
            explicit_any = True
    elif driver_kind == "antigravity_cli":
        if cfg.get("mode"):
            parts.append(str(cfg["mode"]))
            explicit_any = True
        if cfg.get("effort"):
            parts.append(f"effort={cfg['effort']}")
            explicit_any = True
        if cfg.get("sandbox") is True:
            parts.append("sandbox")
            explicit_any = True
    elif driver_kind == "codex":
        if cfg.get("approval_policy"):
            parts.append(str(cfg["approval_policy"]))
            explicit_any = True
        if cfg.get("sandbox_mode"):
            parts.append(str(cfg["sandbox_mode"]))
            explicit_any = True
        if cfg.get("effort"):
            parts.append(f"effort={cfg['effort']}")
            explicit_any = True
    elif driver_kind == "opencode":
        if cfg.get("mode"):
            parts.append(str(cfg["mode"]))
            explicit_any = True
        if cfg.get("effort"):
            parts.append(f"effort={cfg['effort']}")
            explicit_any = True
    if not explicit_any:
        parts.append("原生默认")
    return " · ".join(parts)


class SessionRuntimeConfigEditorWidget(QWidget):
    """Self-contained session model & runtime_config editor preserving `None = follow native default`."""

    def __init__(self, *, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._driver_kind: str = "claude_code"
        self._catalog_models: dict[str, dict[str, Any]] = {}
        self._allowed_modes: list[str] = []
        self._permission_mode_required: bool = False

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)

        self._catalog_hint = plain_label("", object_name="Muted", word_wrap=True)
        lay.addWidget(self._catalog_hint)

        top_form = QFormLayout()
        top_form.setContentsMargins(0, 0, 0, 0)
        top_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)

        self._model_combo = QComboBox()
        self._model_combo.setEditable(True)
        self._model_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self._model_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self._model_combo.setMinimumContentsLength(18)
        self._model_combo.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self._model_combo.currentTextChanged.connect(self._refresh_effort_choices)
        top_form.addRow("模型 (model)", self._model_combo)

        self._effort_combo = QComboBox()
        self._effort_combo.setEditable(True)
        self._effort_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self._effort_combo.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        top_form.addRow("推理强度 (effort)", self._effort_combo)
        lay.addLayout(top_form)

        # Driver-specific stacked panel: 0=claude_code, 1=antigravity_cli, 2=codex, 3=opencode
        self._stack = QStackedWidget()

        # Page 0: Claude Code
        p_claude = QWidget()
        cf = QFormLayout(p_claude)
        cf.setContentsMargins(0, 0, 0, 0)
        cf.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        self._claude_perm = self._make_combo()
        cf.addRow("权限模式", self._claude_perm)
        self._claude_prompt = QPlainTextEdit()
        self._claude_prompt.setMaximumHeight(56)
        self._claude_prompt.setPlaceholderText(
            "可选：追加到 CLI 系统提示词（--append-system-prompt）"
        )
        cf.addRow("附加系统提示", self._claude_prompt)
        self._stack.addWidget(p_claude)

        # Page 1: Antigravity CLI
        p_agy = QWidget()
        af = QFormLayout(p_agy)
        af.setContentsMargins(0, 0, 0, 0)
        af.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        self._agy_mode = self._make_combo()
        af.addRow("执行模式", self._agy_mode)
        self._agy_sandbox = self._make_combo()
        for lbl, val in ANTIGRAVITY_SANDBOX_OPTIONS:
            self._agy_sandbox.addItem(lbl, val)
        af.addRow("终端沙箱", self._agy_sandbox)
        self._agy_agent_name = QLineEdit()
        self._agy_agent_name.setPlaceholderText("可选：指定 agy --agent 名称")
        af.addRow("Agent 角色", self._agy_agent_name)
        self._stack.addWidget(p_agy)

        # Page 2: Codex CLI
        p_codex = QWidget()
        xf = QFormLayout(p_codex)
        xf.setContentsMargins(0, 0, 0, 0)
        xf.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        self._codex_approval = self._make_combo()
        xf.addRow("审批策略", self._codex_approval)
        self._codex_sandbox = self._make_combo()
        for label, val in CODEX_SANDBOX_MODES:
            self._codex_sandbox.addItem(label, val)
        xf.addRow("沙箱模式", self._codex_sandbox)
        self._stack.addWidget(p_codex)

        # Page 3: OpenCode
        p_oc = QWidget()
        of = QFormLayout(p_oc)
        of.setContentsMargins(0, 0, 0, 0)
        of.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        self._oc_mode = self._make_combo()
        of.addRow("运行模式", self._oc_mode)
        self._stack.addWidget(p_oc)

        lay.addWidget(self._stack)

    @staticmethod
    def _make_combo() -> QComboBox:
        cb = QComboBox()
        cb.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        cb.setMinimumContentsLength(16)
        cb.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        return cb

    def configure_for_agent(self, agent: dict[str, Any]) -> None:
        dk = str(agent.get("driver_kind") or "claude_code")
        self._driver_kind = dk
        self._permission_mode_required = bool(agent.get("permission_mode_required"))
        catalog = agent.get("model_catalog") or {}
        raw_models = list(catalog.get("models") or [])
        self._catalog_models = {
            str(m.get("model_id") or ""): m for m in raw_models if m.get("model_id")
        }
        status = str(catalog.get("status") or "unknown")
        comp = str(catalog.get("completeness") or "unknown")
        default_model = agent.get("default_model")

        cur_model = self.current_model()
        self._model_combo.blockSignals(True)
        self._model_combo.clear()
        self._model_combo.addItem("（请选择或输入模型 ID）", "")
        if default_model and str(default_model) not in self._catalog_models:
            self._model_combo.addItem(
                f"{default_model}（推荐默认）", str(default_model)
            )
        for m in raw_models:
            mid = str(m.get("model_id") or "")
            dname = str(m.get("display_name") or mid)
            tag = " [默认]" if m.get("is_default") else ""
            label = f"{mid} — {dname}{tag}" if dname != mid else f"{mid}{tag}"
            self._model_combo.addItem(label, mid)
        if cur_model:
            self.set_model(cur_model)
        elif default_model:
            self.set_model(str(default_model))
        self._model_combo.blockSignals(False)

        if status == "ok":
            self._catalog_hint.setText(
                f"模型目录已同步（{len(raw_models)} 个模型 · {comp}）；未指定的运行参数将遵循原生 CLI 默认配置。"
            )
        else:
            self._catalog_hint.setText(
                f"模型目录状态：{status}（可先在 Agents 页点击「刷新模型目录」，或手动输入模型 ID）。"
            )

        allowed = list(agent.get("allowed_permission_modes") or [])
        if not allowed:
            try:
                allowed = sorted(DRIVER_ALL_PERMISSION_MODES[AgentDriverKind(dk)])
            except ValueError:
                allowed = []
        self._allowed_modes = allowed

        target_combo: QComboBox | None = None
        if dk == "claude_code":
            self._stack.setCurrentIndex(0)
            target_combo = self._claude_perm
        elif dk == "antigravity_cli":
            self._stack.setCurrentIndex(1)
            target_combo = self._agy_mode
        elif dk == "codex":
            self._stack.setCurrentIndex(2)
            target_combo = self._codex_approval
        else:
            self._stack.setCurrentIndex(3)
            target_combo = self._oc_mode

        if target_combo is not None:
            prev = target_combo.currentData()
            target_combo.clear()
            if not self._permission_mode_required:
                target_combo.addItem("（跟随原生默认）", "")
            for mode in allowed:
                target_combo.addItem(PERMISSION_MODE_LABELS.get(mode, mode), mode)
            if prev is not None and target_combo.findData(prev) >= 0:
                target_combo.setCurrentIndex(target_combo.findData(prev))
            else:
                target_combo.setCurrentIndex(0)

        self._effort_combo.setEnabled(
            dk in ("claude_code", "antigravity_cli", "codex", "opencode")
        )
        self._refresh_effort_choices()

    def _refresh_effort_choices(self) -> None:
        cur_eff = self.current_effort()
        mid = self.current_model()
        entry = self._catalog_models.get(mid or "")
        self._effort_combo.blockSignals(True)
        self._effort_combo.clear()

        if entry is not None:
            support = str(entry.get("effort_support") or "unknown")
            if support == "unsupported":
                self._effort_combo.setEnabled(False)
                self._effort_combo.addItem("（当前模型不支持 effort）", "")
                self._effort_combo.blockSignals(False)
                return
            self._effort_combo.setEnabled(True)
            self._effort_combo.addItem("（跟随原生默认）", "")
            if support == "known_set":
                self._effort_combo.setEditable(False)
                for eff in entry.get("supported_efforts") or ():
                    tag = " [默认]" if eff == entry.get("default_effort") else ""
                    self._effort_combo.addItem(f"{eff}{tag}", str(eff))
            else:
                self._effort_combo.setEditable(True)
        else:
            self._effort_combo.setEnabled(True)
            self._effort_combo.setEditable(True)
            self._effort_combo.addItem("（跟随原生默认）", "")
        if cur_eff:
            idx = self._effort_combo.findData(cur_eff)
            if idx >= 0:
                self._effort_combo.setCurrentIndex(idx)
            elif self._effort_combo.isEditable():
                self._effort_combo.setEditText(cur_eff)
        self._effort_combo.blockSignals(False)

    def current_model(self) -> str | None:
        idx = self._model_combo.currentIndex()
        raw = self._model_combo.currentText().strip()
        if not raw or raw.startswith("（"):
            return None
        if idx >= 0 and self._model_combo.itemText(idx) == raw:
            val = str(self._model_combo.itemData(idx) or "").strip()
            return val or None
        return raw

    def set_model(self, model: str | None) -> None:
        if not model:
            self._model_combo.setCurrentIndex(0)
            return
        idx = self._model_combo.findData(model)
        if idx >= 0:
            self._model_combo.setCurrentIndex(idx)
        else:
            self._model_combo.setEditText(model)

    def current_effort(self) -> str | None:
        if not self._effort_combo.isEnabled():
            return None
        idx = self._effort_combo.currentIndex()
        raw = self._effort_combo.currentText().strip()
        if not raw or raw.startswith("（"):
            return None
        if idx >= 0 and self._effort_combo.itemText(idx) == raw:
            val = str(self._effort_combo.itemData(idx) or "").strip()
            return val or None
        return raw

    def load_session_values(
        self, *, model: str | None, runtime_config: dict[str, Any] | None
    ) -> None:
        self.set_model(model)
        self._refresh_effort_choices()
        cfg = runtime_config or {}
        eff = cfg.get("effort")
        if eff and self._effort_combo.isEnabled():
            idx = self._effort_combo.findData(str(eff))
            if idx >= 0:
                self._effort_combo.setCurrentIndex(idx)
            elif self._effort_combo.isEditable():
                self._effort_combo.setEditText(str(eff))
        if self._driver_kind == "claude_code":
            pm = str(cfg.get("permission_mode") or "")
            idx = self._claude_perm.findData(pm)
            if idx >= 0:
                self._claude_perm.setCurrentIndex(idx)
            self._claude_prompt.setPlainText(str(cfg.get("append_system_prompt") or ""))
        elif self._driver_kind == "antigravity_cli":
            md = str(cfg.get("mode") or "")
            idx = self._agy_mode.findData(md)
            if idx >= 0:
                self._agy_mode.setCurrentIndex(idx)
            sb_val = True if cfg.get("sandbox") is True else None
            s_idx = self._agy_sandbox.findData(sb_val)
            self._agy_sandbox.setCurrentIndex(s_idx if s_idx >= 0 else 0)
            self._agy_agent_name.setText(str(cfg.get("agent_name") or ""))
        elif self._driver_kind == "codex":
            ap = str(cfg.get("approval_policy") or "")
            idx = self._codex_approval.findData(ap)
            if idx >= 0:
                self._codex_approval.setCurrentIndex(idx)
            sb = str(cfg.get("sandbox_mode") or "")
            s_idx = self._codex_sandbox.findData(sb)
            self._codex_sandbox.setCurrentIndex(s_idx if s_idx >= 0 else 0)
        elif self._driver_kind == "opencode":
            md = str(cfg.get("mode") or "")
            idx = self._oc_mode.findData(md)
            if idx >= 0:
                self._oc_mode.setCurrentIndex(idx)

    def build_model_and_runtime_config(self) -> tuple[str | None, dict[str, Any]]:
        model = self.current_model()
        effort = self.current_effort()
        if self._driver_kind == "claude_code":
            cfg: dict[str, Any] = {"driver_kind": "claude_code"}
            pm = str(self._claude_perm.currentData() or "").strip()
            if pm:
                cfg["permission_mode"] = pm
            if effort:
                cfg["effort"] = effort
            prompt = self._claude_prompt.toPlainText().strip()
            if prompt:
                cfg["append_system_prompt"] = prompt
            return model, cfg
        if self._driver_kind == "antigravity_cli":
            cfg = {"driver_kind": "antigravity_cli"}
            md = str(self._agy_mode.currentData() or "").strip()
            if md:
                cfg["mode"] = md
            sb = self._agy_sandbox.currentData()
            if sb is True:
                cfg["sandbox"] = True
            if effort:
                cfg["effort"] = effort
            ag_name = self._agy_agent_name.text().strip()
            if ag_name:
                cfg["agent_name"] = ag_name
            return model, cfg
        if self._driver_kind == "codex":
            cfg = {"driver_kind": "codex"}
            ap = str(self._codex_approval.currentData() or "").strip()
            if ap:
                cfg["approval_policy"] = ap
            sb_m = str(self._codex_sandbox.currentData() or "").strip()
            if sb_m:
                cfg["sandbox_mode"] = sb_m
            if effort:
                cfg["effort"] = effort
            return model, cfg
        cfg = {"driver_kind": "opencode"}
        oc_md = str(self._oc_mode.currentData() or "").strip()
        if oc_md:
            cfg["mode"] = oc_md
        if effort:
            cfg["effort"] = effort
        return model, cfg
