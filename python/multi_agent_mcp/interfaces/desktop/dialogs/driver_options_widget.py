"""Session model and runtime options for managed drivers."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QComboBox,
    QFormLayout,
    QLineEdit,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from multi_agent_mcp.interfaces.desktop.contracts import (
    DRIVER_ALL_PERMISSION_MODES,
    AgentDriverKind,
    ModelEntry,
)
from multi_agent_mcp.interfaces.desktop.dialogs.model_choices import (
    ModelChoice,
    model_choices,
)
from multi_agent_mcp.interfaces.desktop.theme import apply_mono_style, plain_label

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
    "ask": "ask — 询问模式",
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
    elif driver_kind in ("opencode", "grok_build", "deepseek_harness"):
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
    """Session model and runtime configuration editor preserving `None = follow native default`."""

    def __init__(self, *, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._driver_kind: str = "claude_code"
        self._choices: dict[str, ModelChoice] = {}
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

        self._model_combo = self._make_combo()
        self._model_combo.setMaxVisibleItems(12)
        self._model_id = QLineEdit()
        apply_mono_style(self._model_id)
        self._model_id.setPlaceholderText("填写原生模型 ID")
        self._model_id.hide()
        models = QVBoxLayout()
        models.addWidget(self._model_combo)
        models.addWidget(self._model_id)
        top_form.addRow("模型 (model)", models)

        self._effort_combo = self._make_combo()
        self._effort_id = QLineEdit()
        apply_mono_style(self._effort_id)
        self._effort_id.setPlaceholderText("填写原生驱动支持的推理强度")
        self._effort_id.hide()
        efforts = QVBoxLayout()
        efforts.addWidget(self._effort_combo)
        efforts.addWidget(self._effort_id)
        top_form.addRow("推理强度 (effort)", efforts)
        self._model_combo.currentIndexChanged.connect(self._model_selected)
        self._effort_combo.currentIndexChanged.connect(self._effort_selected)
        lay.addLayout(top_form)

        # Driver-specific stacked panel: 0=claude_code, 1=antigravity_cli, 2=codex, 3=mode + effort
        self._stack = QStackedWidget()

        # Page 0: Claude Code
        p_claude = QWidget()
        cf = QFormLayout(p_claude)
        cf.setContentsMargins(0, 0, 0, 0)
        cf.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        self._claude_perm = self._make_combo()
        cf.addRow("权限模式", self._claude_perm)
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

        # Page 3: OpenCode and Grok Build
        p_oc = QWidget()
        of = QFormLayout(p_oc)
        of.setContentsMargins(0, 0, 0, 0)
        of.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        self._acp_mode = self._make_combo()
        of.addRow("运行模式", self._acp_mode)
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
        entries = [ModelEntry.from_dict(row) for row in catalog.get("models", ())]
        options = model_choices(dk, entries)
        self._choices = {choice.primary.model_id: choice for choice in options}
        status = catalog.get("status")
        authoritative = (
            status == "ok" and catalog.get("completeness") == "authoritative"
        )
        default = agent.get("default_model")
        with QSignalBlocker(self._model_combo):
            self._model_combo.clear()
            self._model_id.clear()
            self._model_combo.addItem("跟随原生默认", "")
            for item in options:
                tag = "  [默认]" if item.primary.is_default else ""
                self._model_combo.addItem(item.label + tag, item.primary.model_id)
            if not authoritative:
                self._model_combo.addItem("自定义模型 ID…")
        if options:
            self._catalog_hint.setText(
                f"可选 {len(options)} 个模型。选择模型后，推理强度会随之更新。"
            )
        else:
            self._catalog_hint.setText("暂无可选模型。可在执行环境中刷新模型目录。")
        self.set_model(default)

        allowed = list(agent.get("allowed_permission_modes") or [])
        if not allowed:
            try:
                allowed = sorted(DRIVER_ALL_PERMISSION_MODES[AgentDriverKind(dk)])
            except ValueError:
                allowed = []
        self._allowed_modes = allowed

        self._stack.setVisible(bool(allowed))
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
            target_combo = self._acp_mode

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

    def _model_selected(self) -> None:
        self._model_id.setVisible(self._model_combo.currentData() is None)
        self._refresh_effort_choices()

    def _effort_selected(self) -> None:
        self._effort_id.setVisible(self._effort_combo.currentData() is None)

    def _refresh_effort_choices(
        self, model: str | None = None, saved_effort: str | None = None
    ) -> None:
        combo = self._effort_combo
        key = self._model_combo.currentData()
        choice = self._choices.get(key)
        entry = choice.primary if choice else None
        with QSignalBlocker(combo):
            combo.clear()
            self._effort_id.clear()
            combo.setEnabled(True)
            if choice and choice.variants:
                selected_id = model or choice.primary.model_id
                for level, mid in choice.variants:
                    combo.addItem(
                        "XHigh" if level == "xhigh" else level.capitalize(), level
                    )
                    idx = combo.count() - 1
                    combo.setItemData(idx, mid, Qt.ItemDataRole.ToolTipRole)
                    if mid == selected_id:
                        combo.setCurrentIndex(idx)
                if saved_effort:
                    # An explicit per-session ACP override is a distinct saved setting.
                    combo.addItem(
                        f"{saved_effort}（已保存的独立强度 · {selected_id}）",
                        (selected_id, saved_effort),
                    )
                    combo.setCurrentIndex(combo.count() - 1)
            elif entry and entry.effort_support == "unsupported" and not saved_effort:
                combo.addItem("当前模型不支持推理强度", "")
                combo.setEnabled(False)
            else:
                combo.addItem("跟随原生默认", "")
                if entry and entry.effort_support == "known_set":
                    for level in entry.supported_efforts:
                        tag = "  [默认]" if level == entry.default_effort else ""
                        combo.addItem(level + tag, level)
                elif not entry or entry.effort_support == "unknown":
                    combo.addItem("自定义强度…")
                if saved_effort:
                    idx = combo.findData(saved_effort)
                    if idx < 0:
                        combo.addItem(f"{saved_effort}（已保存）", saved_effort)
                        idx = combo.count() - 1
                    combo.setCurrentIndex(idx)
        self._effort_selected()

    def set_model(self, model: str | None, *, effort: str | None = None) -> None:
        choice = next(
            (c for c in self._choices.values() if model and c.contains(model)), None
        )
        with QSignalBlocker(self._model_combo):
            key = choice.primary.model_id if choice else model or ""
            index = self._model_combo.findData(key)
            if index < 0:
                self._model_combo.addItem(f"{model}（当前配置）", model)
                index = self._model_combo.count() - 1
            self._model_combo.setCurrentIndex(index)
        self._model_id.hide()
        self._refresh_effort_choices(model, effort)

    def _selection(self) -> tuple[str | None, str | None]:
        key = self._model_combo.currentData()
        effort = self._effort_combo.currentData()
        choice = self._choices.get(key)
        if choice and choice.variants:
            if isinstance(effort, tuple):
                return effort
            # Variant IDs are authoritative; sending a second ACP effort could override the selected ID.
            return dict(choice.variants)[effort], None
        model = self._model_id.text().strip() if key is None else key
        if effort is None:
            effort = self._effort_id.text().strip()
        return model or None, effort or None

    def load_session_values(
        self,
        *,
        model: str | None,
        runtime_config: dict[str, Any] | None,
    ) -> None:
        cfg = runtime_config or {}
        self.set_model(model, effort=cfg.get("effort"))
        if self._driver_kind == "claude_code":
            pm = str(cfg.get("permission_mode") or "")
            idx = self._claude_perm.findData(pm)
            if idx >= 0:
                self._claude_perm.setCurrentIndex(idx)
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
        elif self._driver_kind in ("opencode", "grok_build"):
            md = str(cfg.get("mode") or "")
            idx = self._acp_mode.findData(md)
            if idx >= 0:
                self._acp_mode.setCurrentIndex(idx)

    def build_model_and_runtime_config(self) -> tuple[str | None, dict[str, Any]]:
        model, effort = self._selection()
        if self._driver_kind == "claude_code":
            cfg: dict[str, Any] = {"driver_kind": "claude_code"}
            pm = str(self._claude_perm.currentData() or "").strip()
            if pm:
                cfg["permission_mode"] = pm
            if effort:
                cfg["effort"] = effort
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
        cfg = {"driver_kind": self._driver_kind}
        oc_md = str(self._acp_mode.currentData() or "").strip()
        if self._allowed_modes and oc_md:
            cfg["mode"] = oc_md
        if effort:
            cfg["effort"] = effort
        return model, cfg
