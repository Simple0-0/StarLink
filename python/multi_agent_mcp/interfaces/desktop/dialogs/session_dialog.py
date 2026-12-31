"""AgentSession creation/edit with self-contained model/runtime_config, named-or-manual workspace, and conversation importer."""

from __future__ import annotations

from typing import Any

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from multi_agent_mcp.interfaces.desktop.api_client import (
    DesktopApiClient,
    generate_operation_id,
)
from multi_agent_mcp.interfaces.desktop.contracts import parse_directory_id
from multi_agent_mcp.interfaces.desktop.dialogs.driver_options_widget import (
    SessionRuntimeConfigEditorWidget,
)
from multi_agent_mcp.interfaces.desktop.dialogs.native_workspace import (
    NativeWorkspacePicker,
)
from multi_agent_mcp.interfaces.desktop.dialogs.project_dialogs import (
    SelectInitialProjectsDialog,
)
from multi_agent_mcp.interfaces.desktop.sse_worker import (
    AsyncTaskDispatcher,
    format_client_error,
)
from multi_agent_mcp.interfaces.desktop.theme import (
    ElidedLabel,
    apply_mono_style,
    configure_table_columns,
    format_ts_ms,
    plain_label,
    style_table,
)
from multi_agent_mcp.interfaces.desktop.views.project_state import ProjectsSnapshot


class SessionFormDialog(QDialog):
    """Creates or edits an AgentSession (named workspace picker OR manual absolute path + self-contained runtime_config)."""

    def __init__(
        self,
        *,
        agents: list[dict[str, Any]],
        existing: dict[str, Any] | None = None,
        api: DesktopApiClient | None = None,
        dispatcher: AsyncTaskDispatcher | None = None,
        preset_agent_id: str | None = None,
        preset_external_id: str | None = None,
        adopt_session: dict[str, str] | None = None,
        preset_name: str | None = None,
        preset_workspace_root: str | None = None,
        projects_snapshot: ProjectsSnapshot | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._existing = existing
        self._api = api
        self._dispatcher = dispatcher
        self._adopt = adopt_session
        self._projects_snapshot: ProjectsSnapshot | None = (
            projects_snapshot if (existing is None and adopt_session is None) else None
        )
        # Contract: NEVER auto-check current ActiveProjectScope; always start unassigned.
        self._selected_project_ids: set[str] = set()
        self._agents_by_id: dict[str, dict[str, Any]] = {
            str((a.get("agent") or {}).get("id") or ""): a for a in agents
        }
        self._payload: dict[str, Any] | None = None
        self.setWindowTitle("编辑 AgentSession" if existing else "创建 AgentSession")
        self.setMinimumWidth(620)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)
        self._form = QFormLayout()
        self._form.setSpacing(8)
        self._form.setFieldGrowthPolicy(
            QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow
        )
        form = self._form

        self._agent_combo = QComboBox()
        for item in agents:
            ref = item.get("agent") or {}
            aid = str(ref.get("id") or "")
            aname = str(ref.get("name") or aid)
            self._agent_combo.addItem(f"{aname} ({aid})", {"id": aid, "name": aname})
        if existing is not None:
            ex_aid = str(existing.get("agent_id") or "")
            for idx in range(self._agent_combo.count()):
                if self._agent_combo.itemData(idx)["id"] == ex_aid:
                    self._agent_combo.setCurrentIndex(idx)
                    break
            self._agent_combo.setEnabled(False)
        elif preset_agent_id:
            for idx in range(self._agent_combo.count()):
                if self._agent_combo.itemData(idx)["id"] == preset_agent_id:
                    self._agent_combo.setCurrentIndex(idx)
                    break
        if preset_external_id:
            self._agent_combo.setEnabled(False)
        self._agent_combo.currentIndexChanged.connect(self._sync_agent_panels)
        form.addRow("所属 RegisteredAgent", self._agent_combo)

        self._name_edit = QLineEdit(preset_name or "")
        self._name_edit.setPlaceholderText(
            "建议使用便于辨识职责的名称，例如后端架构师、代码审查员"
        )
        form.addRow("会话名称 *", self._name_edit)

        self._desc_edit = QLineEdit()
        form.addRow("职责描述", self._desc_edit)
        if existing is None:
            self._initial_prompt = QPlainTextEdit()
            self._initial_prompt.setMaximumHeight(92)
            self._initial_prompt.setPlaceholderText(
                "可选。与首条消息或入群邀请一起提供一次，创建时不唤醒。"
            )
            form.addRow("初始化内容", self._initial_prompt)

        self._disc_cb = QCheckBox("在协作目录中公开可被发现与邀请 (discoverable)")
        self._disc_cb.setChecked(True if existing is None else False)
        form.addRow("公开策略", self._disc_cb)

        self._projects_row_widget: QWidget | None = None
        self._projects_summary_lbl: ElidedLabel | None = None
        self._btn_pick_projects: QPushButton | None = None
        if self._projects_snapshot is not None:
            proj_w = QWidget(self)
            proj_lay = QHBoxLayout(proj_w)
            proj_lay.setContentsMargins(0, 0, 0, 0)
            proj_lay.setSpacing(8)
            self._projects_summary_lbl = ElidedLabel("", object_name="Muted")
            proj_lay.addWidget(self._projects_summary_lbl, 1)
            self._btn_pick_projects = QPushButton("选择项目…", proj_w)
            self._btn_pick_projects.setProperty("variant", "subtle")
            self._btn_pick_projects.setProperty("compact", "true")
            self._btn_pick_projects.clicked.connect(self._pick_initial_projects)
            proj_lay.addWidget(self._btn_pick_projects)
            self._projects_row_widget = proj_w
            self._sync_projects_summary()
            form.addRow("所属项目（可选）", proj_w)

        self._ext_id_edit = QLineEdit(preset_external_id or "")
        self._ext_id_edit.setPlaceholderText("留空则在首次唤醒时自动懒绑定")
        if existing is not None or preset_external_id:
            self._ext_id_edit.setEnabled(False)
        if adopt_session:
            self._name_edit.setText(adopt_session["name"])
            self._name_edit.setEnabled(False)
            self._desc_edit.setEnabled(False)
            self._initial_prompt.setEnabled(False)
            self._disc_cb.setEnabled(False)
            form.addRow(
                plain_label(
                    "启用自动接收，保留原会话的名称、职责、公开设置、聊天与成员关系。"
                )
            )
        form.addRow("外部对话 ID（可选）", self._ext_id_edit)

        # Named workspace selector (optional convenience on create when parent has workspaces)
        self._named_ws_combo = QComboBox()
        self._named_ws_combo.currentIndexChanged.connect(self._on_named_ws_selected)
        form.addRow("具名工作区（快捷选择）", self._named_ws_combo)

        self._ws_container = QWidget()
        ws_outer = QVBoxLayout(self._ws_container)
        ws_outer.setContentsMargins(0, 0, 0, 0)
        ws_outer.setSpacing(4)
        ws_row = QHBoxLayout()
        ws_row.setContentsMargins(0, 0, 0, 0)
        self._ws_edit = QLineEdit(preset_workspace_root or "")
        apply_mono_style(self._ws_edit)
        self._ws_edit.setPlaceholderText("选择具名工作区或填写路径，主动获取型可留空")
        self._btn_ws = QPushButton("浏览...")
        self._btn_ws.clicked.connect(self._pick_ws)
        ws_row.addWidget(self._ws_edit, 1)
        ws_row.addWidget(self._btn_ws)
        ws_outer.addLayout(ws_row)
        self._ws_lock_hint = plain_label("", object_name="Muted", word_wrap=True)
        self._ws_lock_hint.setVisible(False)
        ws_outer.addWidget(self._ws_lock_hint)
        form.addRow("主工作目录", self._ws_container)
        self._native_workspace = NativeWorkspacePicker()
        self._resolve_btn = QPushButton("核验原生对话并识别目录")
        self._resolve_btn.clicked.connect(self._resolve_native)
        form.addRow("原生工作目录", self._native_workspace)
        form.addRow(self._resolve_btn)
        form.setRowVisible(self._native_workspace, False)
        form.setRowVisible(self._resolve_btn, False)

        self._pull_model_edit = QLineEdit()
        self._pull_model_edit.setPlaceholderText(
            "可选：仅作展示信息的模型名（pull_only）"
        )
        form.addRow("展示模型（可选）", self._pull_model_edit)

        self._extra_ws_container = QWidget()
        ew_lay = QVBoxLayout(self._extra_ws_container)
        ew_lay.setContentsMargins(0, 0, 0, 0)
        ew_lay.setSpacing(4)
        ew_row = QHBoxLayout()
        ew_row.setContentsMargins(0, 0, 0, 0)
        self._extra_ws_edit = QPlainTextEdit()
        apply_mono_style(self._extra_ws_edit)
        self._extra_ws_edit.setPlaceholderText(
            "可选：附加工作目录（--add-dir，每行一个绝对路径，最多 16 个；已绑定会话也可随时增删）"
        )
        self._extra_ws_edit.setMaximumHeight(68)
        self._btn_add_extra_ws = QPushButton("添加目录...")
        self._btn_add_extra_ws.clicked.connect(self._pick_extra_ws)
        ew_row.addWidget(self._extra_ws_edit, 1)
        ew_row.addWidget(self._btn_add_extra_ws)
        ew_lay.addLayout(ew_row)
        form.addRow("附加工作目录", self._extra_ws_container)
        root.addLayout(form)

        # Self-contained session runtime config group (sdk_driver only)
        self._runtime_box = QGroupBox("会话独立运行配置 (model / runtime_config)")
        rt_lay = QVBoxLayout(self._runtime_box)
        self.runtime_editor = SessionRuntimeConfigEditorWidget()
        rt_lay.addWidget(self.runtime_editor)
        root.addWidget(self._runtime_box)

        if existing is not None:
            ref = existing.get("session") or {}
            self._name_edit.setText(str(ref.get("name") or ""))
            self._desc_edit.setText(str(existing.get("description") or ""))
            self._disc_cb.setChecked(bool(existing.get("discoverable")))
            self._ext_id_edit.setText(str(existing.get("external_session_id") or ""))
            self._ws_edit.setText(str(existing.get("workspace_root") or ""))
            self._pull_model_edit.setText(str(existing.get("model") or ""))
            extras = existing.get("additional_workspaces") or []
            if extras:
                self._extra_ws_edit.setPlainText("\n".join(str(x) for x in extras))
            bstatus = str(existing.get("binding_status") or "unbound")
            sstatus = str(existing.get("status") or "active")
            primary_mutable = sstatus == "active" and bstatus == "unbound"
            self._ws_edit.setEnabled(primary_mutable)
            self._btn_ws.setEnabled(primary_mutable)
            if not primary_mutable:
                self._ws_lock_hint.setText(
                    "已绑定外部对话（或已关闭），主工作目录已锁定不可变更；活跃会话仍可随时增删附加目录。"
                )
                self._ws_lock_hint.setVisible(True)
            extra_mutable = sstatus == "active"
            self._extra_ws_edit.setEnabled(extra_mutable)
            self._btn_add_extra_ws.setEnabled(extra_mutable)

        self._sync_agent_panels()
        if existing is None:
            self._ext_id_edit.textChanged.connect(self._native_selection_changed)
            if preset_external_id:
                self._resolve_native()
        if existing is not None and not self._runtime_box.isHidden():
            self.runtime_editor.load_session_values(
                model=existing.get("model"),
                runtime_config=existing.get("runtime_config"),
            )

        btns = QHBoxLayout()
        btns.addStretch(1)
        btn_cancel = QPushButton("取消")
        btn_cancel.clicked.connect(self.reject)
        btns.addWidget(btn_cancel)
        btn_ok = QPushButton("保存" if existing else "创建会话")
        btn_ok.setProperty("variant", "primary")
        btn_ok.clicked.connect(self._on_submit)
        btns.addWidget(btn_ok)
        root.addLayout(btns)

    @property
    def payload(self) -> dict[str, Any] | None:
        return self._payload

    @property
    def selected_project_ids(self) -> set[str]:
        return set(self._selected_project_ids)

    def set_selected_project_ids(self, project_ids: list[str] | set[str]) -> None:
        if self._projects_snapshot is None:
            self._selected_project_ids.clear()
            return
        valid = set()
        for pid in project_ids:
            parse_directory_id(pid, "project")
            valid.add(pid)
        self._selected_project_ids = valid
        self._sync_projects_summary()

    def _sync_projects_summary(self) -> None:
        if self._projects_summary_lbl is None or self._btn_pick_projects is None:
            return
        snap = self._projects_snapshot
        if snap is None or not snap.projects:
            self._projects_summary_lbl.setText("暂无项目（保持未分组）")
            self._projects_summary_lbl.setToolTip(
                "当前工作区尚未创建项目，新建会话将保持未分组。"
            )
            self._btn_pick_projects.setEnabled(False)
            return
        self._btn_pick_projects.setEnabled(True)
        if not self._selected_project_ids:
            self._projects_summary_lbl.setText("未分组（默认不选，不影响目录或权限）")
            self._projects_summary_lbl.setToolTip(
                "默认不选即未分组；仅作公共辅助组织，不影响工作目录、权限或上下文。"
            )
            return
        names = [
            p.name for p in snap.projects if p.id in self._selected_project_ids
        ] or sorted(self._selected_project_ids)
        joined = "、".join(names)
        self._projects_summary_lbl.setText(
            f"已选 {len(self._selected_project_ids)} 个：{joined}"
        )
        self._projects_summary_lbl.setToolTip(f"初始归属项目：{joined}")

    def _pick_initial_projects(self) -> None:
        if self._projects_snapshot is None:
            return
        dlg = SelectInitialProjectsDialog(
            snapshot=self._projects_snapshot,
            selected_ids=self._selected_project_ids,
            parent=self,
        )
        try:
            if dlg.exec() == QDialog.DialogCode.Accepted:
                self._selected_project_ids = dlg.selected_project_ids
                self._sync_projects_summary()
        finally:
            dlg.deleteLater()

    def _selected_parent_agent(self) -> dict[str, Any] | None:
        if self._existing is not None:
            ex_aid = str(
                self._existing.get("agent_id")
                or (self._existing.get("agent") or {}).get("id")
                or ""
            )
            if ex_aid in self._agents_by_id:
                return self._agents_by_id[ex_aid]
        ref = self._agent_combo.currentData()
        if isinstance(ref, dict):
            return self._agents_by_id.get(str(ref.get("id") or ""))
        return None

    def _sync_agent_panels(self) -> None:
        parent_ag = self._selected_parent_agent()
        if parent_ag is None:
            self._runtime_box.setVisible(False)
            self._form.setRowVisible(self._ext_id_edit, False)
            self._form.setRowVisible(self._named_ws_combo, False)
            self._form.setRowVisible(self._ws_container, False)
            self._form.setRowVisible(self._pull_model_edit, False)
            self._form.setRowVisible(self._extra_ws_container, False)
            return
        wakeup = str(parent_ag.get("wakeup_mode") or "")
        dkind = str(parent_ag.get("driver_kind") or "")
        tkind = str(parent_ag.get("transport_kind") or "")
        is_sdk = wakeup == "sdk_driver"
        is_pull = wakeup == "pull_only"
        supports_extra = is_sdk and dkind in ("claude_code", "antigravity_cli", "codex")

        self._form.setRowVisible(self._ext_id_edit, is_sdk)
        self._form.setRowVisible(self._ws_container, is_sdk or is_pull)
        self._form.setRowVisible(self._pull_model_edit, is_pull)
        self._form.setRowVisible(self._extra_ws_container, supports_extra)
        self._btn_ws.setVisible(is_pull or tkind == "local_process")
        self._btn_add_extra_ws.setVisible(tkind == "local_process")

        workspaces = list(parent_ag.get("workspaces") or [])
        show_named = is_sdk and self._existing is None and len(workspaces) > 0
        if self._existing is None and self._named_ws_combo.count():
            # A path chosen for another host is never a default on this one.
            self._ws_edit.clear()
            self._ext_id_edit.clear()
        self._form.setRowVisible(self._named_ws_combo, show_named)
        self._named_ws_combo.blockSignals(True)
        self._named_ws_combo.clear()
        self._named_ws_combo.addItem("（手动填写目标绝对路径）", None)
        for ws in workspaces:
            wname = str(ws.get("name") or "")
            wpath = str(ws.get("path") or "")
            is_default = wname == parent_ag.get("default_workspace")
            label = f"{wname}  →  {wpath}" + ("（默认）" if is_default else "")
            self._named_ws_combo.addItem(label, ws)
            if show_named and is_default and not self._ws_edit.text():
                self._named_ws_combo.setCurrentIndex(self._named_ws_combo.count() - 1)
        self._named_ws_combo.blockSignals(False)
        if self._existing is None:
            self._on_named_ws_selected()

        self._runtime_box.setVisible(is_sdk)
        if is_sdk:
            self.runtime_editor.configure_for_agent(parent_ag)
        if self._existing is None:
            self._native_selection_changed()

    def _native_selection_changed(self) -> None:
        self._native_workspace.reset()
        env = self._selected_parent_agent()
        if not env or self._existing is not None:
            return
        sdk = env.get("wakeup_mode") == "sdk_driver"
        native = bool(sdk and self._ext_id_edit.text().strip())
        self._form.setRowVisible(self._native_workspace, native)
        self._form.setRowVisible(self._resolve_btn, native)
        self._form.setRowVisible(
            self._named_ws_combo, sdk and not native and bool(env.get("workspaces"))
        )
        self._form.setRowVisible(
            self._ws_container,
            not native and (sdk or env.get("wakeup_mode") == "pull_only"),
        )

    def _resolve_native(self) -> None:
        agent_id = self._agent_combo.currentData()["id"]
        sid = self._ext_id_edit.text().strip()
        self._native_workspace.reset()
        self._resolve_btn.setEnabled(False)
        self._resolve_btn.setText("正在核验…")

        def current() -> bool:
            self._resolve_btn.setEnabled(True)
            self._resolve_btn.setText("核验原生对话并识别目录")
            return (
                self._agent_combo.currentData()["id"] == agent_id
                and self._ext_id_edit.text().strip() == sid
            )

        def resolved(result: dict[str, Any]) -> None:
            if not current():
                return
            rows = result["conversations"]
            if len(rows) != 1:
                QMessageBox.warning(
                    self, "未找到原生对话", "请核对执行环境、原生 ID 和工作目录授权。"
                )
                return
            item = rows[0]
            if (
                item["binding"] not in ("new", "enrolled")
                or item["session"] != self._adopt
            ):
                QMessageBox.warning(
                    self, "身份已变化", "请通过扫描并导入对话重新确认身份。"
                )
                return
            self._native_workspace.present(item)

        def failed(error: BaseException) -> None:
            if current():
                QMessageBox.warning(self, "核验失败", format_client_error(error))

        self._dispatcher.submit(
            lambda: self._api.list_agent_conversations(
                agent_id=agent_id, external_session_id=sid
            ),
            on_success=resolved,
            on_error=failed,
        )

    def _on_named_ws_selected(self) -> None:
        ws = self._named_ws_combo.currentData()
        if isinstance(ws, dict) and ws.get("path"):
            self._ws_edit.setText(str(ws["path"]))
            self._ws_edit.setEnabled(False)
            self._btn_ws.setEnabled(False)
        else:
            self._ws_edit.setEnabled(True)
            self._btn_ws.setEnabled(True)

    def _pick_ws(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择会话主工作目录")
        if d:
            self._ws_edit.setText(d)

    def _pick_extra_ws(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "添加附加工作目录 (--add-dir)")
        if d:
            existing_lines = [
                x.strip()
                for x in self._extra_ws_edit.toPlainText().splitlines()
                if x.strip()
            ]
            if d not in existing_lines:
                existing_lines.append(d)
                self._extra_ws_edit.setPlainText("\n".join(existing_lines))

    def _on_submit(self) -> None:
        name = self._name_edit.text().strip()
        if not name:
            QMessageBox.warning(self, "参数缺失", "请填写会话名称。")
            return
        parent_ag = self._selected_parent_agent()
        is_sdk = bool(parent_ag and parent_ag.get("wakeup_mode") == "sdk_driver")
        is_pull = bool(parent_ag and parent_ag.get("wakeup_mode") == "pull_only")
        supports_extra = is_sdk and str(parent_ag.get("driver_kind") or "") in (
            "claude_code",
            "antigravity_cli",
            "codex",
        )
        ws_text = self._ws_edit.text().strip()
        extra_list = (
            [
                x.strip()
                for x in self._extra_ws_edit.toPlainText().splitlines()
                if x.strip()
            ]
            if supports_extra
            else []
        )

        model_val: str | None = None
        rt_cfg: dict[str, Any] | None = None
        if is_sdk:
            model_val, rt_cfg = self.runtime_editor.build_model_and_runtime_config()
        elif is_pull:
            model_val = self._pull_model_edit.text().strip() or None

        if self._existing is None:
            agent_ref = self._agent_combo.currentData()
            if not agent_ref:
                QMessageBox.warning(
                    self, "缺少执行环境", "请先登记至少一个 RegisteredAgent。"
                )
                return
            chosen_named = self._named_ws_combo.currentData()
            ws_name: str | None = None
            ws_root: str | None = None
            if is_sdk:
                if self._ext_id_edit.text().strip():
                    if (
                        not self._native_workspace.revision
                        or not self._native_workspace.path
                    ):
                        QMessageBox.warning(
                            self, "缺少原生目录", "请先核验原生对话，确认主工作目录。"
                        )
                        return
                    ws_root = self._native_workspace.path
                elif isinstance(chosen_named, dict) and chosen_named.get("name"):
                    ws_name = str(chosen_named["name"])
                else:
                    if not ws_text:
                        QMessageBox.warning(
                            self,
                            "缺少主工作目录",
                            "托管 CLI (sdk_driver) 会话必须选择具名工作区或填写主工作目录（workspace_root）。",
                        )
                        return
                    ws_root = ws_text
            elif is_pull:
                ws_root = ws_text or None
            chosen_pids = (
                sorted(self._selected_project_ids)
                if (self._adopt is None and self._selected_project_ids)
                else []
            )
            for pid in chosen_pids:
                parse_directory_id(pid, "project")
            self._payload = {
                "operation_id": generate_operation_id("op_ses"),
                "agent": agent_ref,
                "name": name,
                "description": self._desc_edit.text().strip(),
                "initial_prompt": self._initial_prompt.toPlainText(),
                "discoverable": self._disc_cb.isChecked(),
                **(
                    {
                        "external_session_id": self._ext_id_edit.text().strip(),
                        "workspace_revision": self._native_workspace.revision,
                    }
                    if is_sdk and self._ext_id_edit.text().strip()
                    else {}
                ),
                **({"adopt_session_id": self._adopt["id"]} if self._adopt else {}),
                **({"project_ids": chosen_pids} if chosen_pids else {}),
                "workspace_name": ws_name,
                "workspace_root": ws_root,
                "additional_workspaces": (extra_list if supports_extra else None),
                "model": model_val,
                "runtime_config": rt_cfg,
            }
        else:
            orig_name = str((self._existing.get("session") or {}).get("name") or "")
            body: dict[str, Any] = {
                "operation_id": generate_operation_id("op_ses_upd"),
                "name": orig_name,
                "new_name": name if name != orig_name else None,
                "description": self._desc_edit.text().strip(),
                "discoverable": self._disc_cb.isChecked(),
                "model": model_val,
                "clear_model": (model_val is None and (is_sdk or is_pull)),
                "runtime_config": rt_cfg,
            }
            if is_sdk and self._ws_edit.isEnabled():
                if not ws_text:
                    QMessageBox.warning(
                        self,
                        "缺少主工作目录",
                        "托管 CLI (sdk_driver) 会话主工作目录不能为空。",
                    )
                    return
                body["workspace_root"] = ws_text
            elif is_pull and self._ws_edit.isEnabled():
                body["workspace_root"] = ws_text or None
            if supports_extra and self._extra_ws_edit.isEnabled():
                body["additional_workspaces"] = extra_list
            self._payload = body
        self.accept()


class QuickSwitchModelModeDialog(QDialog):
    """Focused dialog to update a single AgentSession's independent model & runtime_config."""

    def __init__(
        self,
        *,
        session: dict[str, Any],
        parent_agent: dict[str, Any],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        sref = session.get("session") or {}
        self._session_name = str(sref.get("name") or "")
        self._payload: dict[str, Any] | None = None
        self.setWindowTitle(f"切换模型 / 模式 · {self._session_name}")
        self.setMinimumWidth(520)

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 18, 18, 18)
        root.setSpacing(12)
        root.addWidget(
            plain_label(
                f"为会话「{self._session_name}」设置运行模型、推理强度与模式（下一轮自动热恢复生效）",
                object_name="PageTitle",
                word_wrap=True,
            )
        )
        self.editor = SessionRuntimeConfigEditorWidget()
        self.editor.configure_for_agent(parent_agent)
        self.editor.load_session_values(
            model=session.get("model"),
            runtime_config=session.get("runtime_config"),
        )
        root.addWidget(self.editor)

        btns = QHBoxLayout()
        btns.addStretch(1)
        btn_cancel = QPushButton("取消")
        btn_cancel.clicked.connect(self.reject)
        btns.addWidget(btn_cancel)
        btn_ok = QPushButton("应用切换")
        btn_ok.setProperty("variant", "primary")
        btn_ok.clicked.connect(self._submit)
        btns.addWidget(btn_ok)
        root.addLayout(btns)

    @property
    def payload(self) -> dict[str, Any] | None:
        return self._payload

    def _submit(self) -> None:
        model_val, rt_cfg = self.editor.build_model_and_runtime_config()
        self._payload = {
            "operation_id": generate_operation_id("op_ses_sw"),
            "name": self._session_name,
            "model": model_val,
            "clear_model": model_val is None,
            "runtime_config": rt_cfg,
        }
        self.accept()


class ImportConversationsDialog(QDialog):
    """Scans a managed Agent's local/remote native conversations and returns selected external_session_id."""

    def __init__(
        self,
        *,
        api: DesktopApiClient,
        dispatcher: AsyncTaskDispatcher,
        agents: list[dict[str, Any]],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._api = api
        self._dispatcher = dispatcher
        self._selected: tuple[str, str, str, str | None] | None = None
        self.adopt_session: dict[str, str] | None = None
        self._convs: list[dict[str, Any]] = []
        self.setWindowTitle("扫描托管 Agent 已有对话")
        self.setMinimumSize(760, 480)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)
        top = QHBoxLayout()
        top.setSpacing(8)
        self._agent_combo = QComboBox()
        for item in agents:
            if item.get("wakeup_mode") == "sdk_driver":
                ref = item.get("agent") or {}
                self._agent_combo.addItem(
                    f"{ref.get('name')} ({ref.get('id')})", str(ref.get("id") or "")
                )
        top.addWidget(plain_label("托管 Agent:"))
        top.addWidget(self._agent_combo, 1)
        self._btn_scan = QPushButton("扫描对话目录")
        self._btn_scan.setProperty("variant", "primary")
        self._btn_scan.clicked.connect(self._scan)
        top.addWidget(self._btn_scan)
        root.addLayout(top)

        flt_row = QHBoxLayout()
        flt_row.setSpacing(8)
        flt_row.addWidget(plain_label("工作目录筛选（可选）:"))
        self._ws_filter_edit = QLineEdit()
        apply_mono_style(self._ws_filter_edit)
        self._ws_filter_edit.setPlaceholderText(
            "留空查看全部记录。筛选仅用于查找，选中后将按原生 ID 核验工作目录。"
        )
        flt_row.addWidget(self._ws_filter_edit, 1)
        root.addLayout(flt_row)

        self._status = plain_label(
            "选择托管 CLI Agent 并点击扫描。", object_name="Muted"
        )
        root.addWidget(self._status)

        self._table = QTableWidget(0, 5)
        self._table.setHorizontalHeaderLabels(
            ["外部对话 ID", "标题摘要", "工作目录（来源）", "最近更新", "接入状态"]
        )
        style_table(self._table)
        configure_table_columns(
            self._table,
            [
                ("interactive", 150),
                ("interactive", 170),
                ("stretch", None),
                ("contents", None),
                ("contents", None),
            ],
        )
        self._agent_combo.currentIndexChanged.connect(self._invalidate_scan)
        self._ws_filter_edit.textChanged.connect(self._invalidate_scan)
        root.addWidget(self._table, 1)

        btns = QHBoxLayout()
        btns.addStretch(1)
        btn_cancel = QPushButton("关闭")
        btn_cancel.clicked.connect(self.reject)
        btns.addWidget(btn_cancel)
        btn_import = QPushButton("导入为 AgentSession")
        btn_import.setProperty("variant", "primary")
        btn_import.clicked.connect(self._on_pick)
        btns.addWidget(btn_import)
        root.addLayout(btns)

    @property
    def selected_conversation(self) -> tuple[str, str, str, str | None] | None:
        return self._selected

    def _invalidate_scan(self) -> None:
        self._convs = []
        self._table.setRowCount(0)

    def _scan(self) -> None:
        aid = self._agent_combo.currentData()
        if not aid:
            QMessageBox.information(self, "提示", "没有可用的 sdk_driver 托管 Agent。")
            return
        ws_filter = self._ws_filter_edit.text().strip() or None
        self._btn_scan.setEnabled(False)
        self._agent_combo.setEnabled(False)
        self._convs.clear()
        self._table.setRowCount(0)
        self._status.setText("正在扫描对话目录...")

        def _work() -> dict[str, Any]:
            return self._api.list_agent_conversations(
                agent_id=str(aid), workspace_root=ws_filter
            )

        def _ok(res: dict[str, Any]) -> None:
            self._btn_scan.setEnabled(True)
            self._agent_combo.setEnabled(True)
            self._apply_scan_result(res)

        def _err(exc: BaseException) -> None:
            self._btn_scan.setEnabled(True)
            self._agent_combo.setEnabled(True)
            self._status.setText(format_client_error(exc))

        self._dispatcher.submit(_work, on_success=_ok, on_error=_err)

    def _apply_scan_result(self, res: dict[str, Any]) -> None:
        convs = list(res.get("conversations") or [])
        self._convs = convs
        unverified_cnt = int(res.get("filtered_unverified_count") or 0)
        extra_note = (
            f"（因工作目录白名单已过滤 {unverified_cnt} 条无法确认目录归属的对话）"
            if unverified_cnt > 0
            else ""
        )
        self._status.setText(f"共发现 {len(convs)} 条原生对话记录。{extra_note}")
        self._table.setRowCount(len(convs))
        _src_labels = {
            "verified": "已验证",
            "conflict": "多个候选 · 选中后核验",
            "unknown": "未知 · 选中后核验",
        }
        for r, c in enumerate(convs):
            state = {
                "managed": "已托管",
                "new": "可导入",
                "closing": "正在关闭",
                "enrolled": "可启用托管",
                "conflict": "归属冲突",
            }[c["binding"]]
            self._table.setItem(
                r,
                4,
                QTableWidgetItem(state + " " + (c["session"] or {}).get("name", "")),
            )
            self._table.setItem(
                r, 0, QTableWidgetItem(str(c.get("external_session_id") or ""))
            )
            self._table.setItem(r, 1, QTableWidgetItem(str(c.get("title") or "")))
            ws_val = c.get("workspace_root")
            src_tag = _src_labels.get(
                str(c.get("workspace_root_source") or "unknown"), "未知"
            )
            ws_disp = f"{ws_val} ({src_tag})" if ws_val else f"（{src_tag}）"
            self._table.setItem(r, 2, QTableWidgetItem(ws_disp))
            self._table.setItem(
                r, 3, QTableWidgetItem(format_ts_ms(c.get("updated_at_ms")))
            )

    def _on_pick(self) -> None:
        row = self._table.currentRow()
        if row < 0 or row >= len(self._convs):
            QMessageBox.information(self, "提示", "请先选中一条原生对话。")
            return
        aid = str(self._agent_combo.currentData() or "")
        conv = self._convs[row]
        if conv["binding"] == "enrolled":
            target = conv["session"]
            if (
                QMessageBox.question(
                    self,
                    "确认启用托管",
                    f"对已有会话 {target['name']} ({target['id']}) 启用自动接收？请确认原生对话及接入身份一致。",
                )
                != QMessageBox.StandardButton.Yes
            ):
                return
            self.adopt_session = target
        elif conv["binding"] != "new":
            QMessageBox.information(
                self, "请检查已有会话", "该对话已有绑定或存在冲突，不能重复导入。"
            )
            return
        ext_id = str(conv.get("external_session_id") or "")
        title = str(conv.get("title") or "")
        ws_root = conv.get("workspace_root")
        self._selected = (aid, ext_id, title, str(ws_root) if ws_root else None)
        self.accept()
