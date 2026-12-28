"""Control-Plane Project Grouping dialogs (v15 frozen contract).

Provides:
- `ProjectManagementDialog`: create, rename (with `expected_version`), delete (associations only).
- `ManageMembershipsDialog`: single-target delta checkbox editor (no-op skips request, preserves concurrent edits).
- `AssignToProjectDialog`: single/batch add, create-and-join, atomic A->B move keeping C, and optional
  explicit unchecked-by-default group member co-assignment (`members: [{member_id, joined_after_sequence}]`).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from multi_agent_mcp.interfaces.desktop.api_client import (
    DesktopApiClient,
    generate_operation_id,
)
from multi_agent_mcp.interfaces.desktop.sse_worker import (
    AsyncTaskDispatcher,
    format_client_error,
)
from multi_agent_mcp.interfaces.desktop.theme import (
    configure_table_columns,
    make_table_item,
    plain_label,
    style_table,
)
from multi_agent_mcp.interfaces.desktop.views.project_state import (
    ProjectRecord,
    ProjectsSnapshot,
    compute_membership_delta,
)

_MAX_PROJECT_NAME_LEN = 64


def validate_project_name(raw: str) -> str | None:
    """Validate project name per contract: stripped, non-empty single line, <= 64 chars."""
    name = raw.strip()
    if not name or "\n" in name or "\r" in name or len(name) > _MAX_PROJECT_NAME_LEN:
        return None
    return name


class ProjectManagementDialog(QDialog):
    """Manage 1-level Control-Plane projects (create, rename, delete without touching chats/sessions)."""

    def __init__(
        self,
        *,
        api: DesktopApiClient,
        dispatcher: AsyncTaskDispatcher,
        snapshot: ProjectsSnapshot,
        on_projects_changed: Callable[[], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._api = api
        self._dispatcher = dispatcher
        self._snapshot = snapshot
        self._on_projects_changed = on_projects_changed
        self._pending_create_op_id: str | None = None
        self._last_create_name: str = ""
        self._pending_rename_op: tuple[str, int, str, str] | None = None
        self._pending_delete_op: tuple[str, int, str] | None = None
        self._busy_mutation: bool = False

        self.setWindowTitle("管理项目分组")
        self.resize(620, 460)
        self.setMinimumSize(520, 380)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        root.addWidget(
            plain_label(
                "项目是人与 Agent 共享的公共辅助组织，不影响权限、工作目录、上下文与消息投递；"
                "项目创建、重命名与删除仅限人工控制面，删除项目只会解除归属关联，绝不删除原会话或聊天记录。",
                object_name="Muted",
                word_wrap=True,
            )
        )

        # Quick Create Row
        create_row = QHBoxLayout()
        create_row.setSpacing(8)
        self._new_name_edit = QLineEdit(self)
        self._new_name_edit.setMaxLength(_MAX_PROJECT_NAME_LEN)
        self._new_name_edit.setPlaceholderText("输入新项目名称（单行，最多 64 字）...")
        self._new_name_edit.textChanged.connect(self._on_create_input_changed)
        self._new_name_edit.returnPressed.connect(self._create_project)
        create_row.addWidget(self._new_name_edit, 1)

        self._btn_create = QPushButton("+ 新建项目", self)
        self._btn_create.setProperty("variant", "primary")
        self._btn_create.clicked.connect(self._create_project)
        create_row.addWidget(self._btn_create)
        root.addLayout(create_row)

        # Summary strip
        self._summary_lbl = plain_label("", object_name="Muted")
        root.addWidget(self._summary_lbl)

        # Projects Table
        self._table = QTableWidget(0, 4, self)
        self._table.setHorizontalHeaderLabels(
            ["项目名称", "协作聊天", "协作者会话", "项目 ID"]
        )
        style_table(self._table)
        configure_table_columns(
            self._table,
            [
                ("stretch", None),
                ("contents", None),
                ("contents", None),
                ("interactive", 120),
            ],
        )
        self._table.currentCellChanged.connect(self._sync_action_buttons)
        root.addWidget(self._table, 1)

        # Bottom Actions
        btns = QHBoxLayout()
        btns.setSpacing(8)
        self._btn_rename = QPushButton("重命名", self)
        self._btn_rename.clicked.connect(self._rename_selected)
        btns.addWidget(self._btn_rename)

        self._btn_delete = QPushButton("删除项目", self)
        self._btn_delete.setProperty("variant", "danger")
        self._btn_delete.clicked.connect(self._delete_selected)
        btns.addWidget(self._btn_delete)

        btns.addStretch(1)
        btn_close = QPushButton("关闭", self)
        btn_close.clicked.connect(self.accept)
        btns.addWidget(btn_close)
        root.addLayout(btns)

        self._apply_snapshot(snapshot)

    def _on_create_input_changed(self, text: str) -> None:
        if text.strip() != self._last_create_name:
            self._pending_create_op_id = None

    def _apply_snapshot(self, snapshot: ProjectsSnapshot) -> None:
        self._snapshot = snapshot
        self._summary_lbl.setText(
            f"共 {len(snapshot.projects)} 个项目 · "
            f"工作区总计 {snapshot.total_chats} 聊天 / {snapshot.total_sessions} 会话 · "
            f"未分组 {snapshot.unassigned_chats} 聊天 / {snapshot.unassigned_sessions} 会话"
        )
        prev_id = self._selected_project().id if self._selected_project() else None
        self._table.setRowCount(len(snapshot.projects))
        restore_row = -1
        for r, proj in enumerate(snapshot.projects):
            if prev_id and proj.id == prev_id:
                restore_row = r
            self._table.setItem(r, 0, make_table_item(proj.name, tooltip=proj.name))
            self._table.setItem(
                r,
                1,
                make_table_item(
                    str(proj.chat_count), align=Qt.AlignmentFlag.AlignCenter
                ),
            )
            self._table.setItem(
                r,
                2,
                make_table_item(
                    str(proj.session_count), align=Qt.AlignmentFlag.AlignCenter
                ),
            )
            self._table.setItem(
                r,
                3,
                make_table_item(
                    f"{proj.id} (v{proj.version})", tooltip=proj.id, mono=True
                ),
            )
        if restore_row >= 0:
            self._table.setCurrentCell(restore_row, 0)
        elif snapshot.projects:
            self._table.setCurrentCell(0, 0)
        self._sync_action_buttons()

    def _selected_project(self) -> ProjectRecord | None:
        row = self._table.currentRow()
        if 0 <= row < len(self._snapshot.projects):
            return self._snapshot.projects[row]
        return None

    def _sync_action_buttons(self, *_args: object) -> None:
        has_sel = self._selected_project() is not None and not self._busy_mutation
        self._btn_rename.setEnabled(has_sel)
        self._btn_delete.setEnabled(has_sel)
        self._btn_create.setEnabled(not self._busy_mutation)

    def _reload_projects(self, *, after_commit_note: str | None = None) -> None:
        def _work() -> dict[str, Any]:
            return self._api.list_control_projects()

        def _ok(res: dict[str, Any]) -> None:
            self._apply_snapshot(ProjectsSnapshot.from_api_payload(res))
            if self._on_projects_changed is not None:
                self._on_projects_changed()

        def _err(exc: BaseException) -> None:
            prefix = f"{after_commit_note}\n" if after_commit_note else ""
            QMessageBox.warning(
                self,
                "刷新项目列表失败",
                f"{prefix}{format_client_error(exc)}",
            )

        self._dispatcher.submit(_work, on_success=_ok, on_error=_err)

    def _create_project(self) -> None:
        if self._busy_mutation:
            return
        name = validate_project_name(self._new_name_edit.text())
        if name is None:
            QMessageBox.warning(
                self, "名称无效", "请输入非空单行项目名称（最多 64 字符）。"
            )
            return
        if self._pending_create_op_id is None or self._last_create_name != name:
            self._pending_create_op_id = generate_operation_id("op_prj_new")
            self._last_create_name = name
        op_id = self._pending_create_op_id
        self._busy_mutation = True
        self._sync_action_buttons()

        def _ok(_res: dict[str, Any]) -> None:
            self._busy_mutation = False
            self._pending_create_op_id = None
            self._last_create_name = ""
            self._new_name_edit.clear()
            self._sync_action_buttons()
            self._reload_projects(
                after_commit_note="项目已创建成功，但刷新列表失败，请稍后刷新查看。"
            )

        def _err(exc: BaseException) -> None:
            self._busy_mutation = False
            self._sync_action_buttons()
            QMessageBox.warning(
                self,
                "新建项目失败",
                f"{format_client_error(exc)}\n（再次提交相同名称将自动复用同一防重操作号）",
            )

        self._dispatcher.submit(
            lambda: self._api.create_control_project(operation_id=op_id, name=name),
            on_success=_ok,
            on_error=_err,
        )

    def _rename_selected(self) -> None:
        if self._busy_mutation:
            return
        proj = self._selected_project()
        if proj is None:
            return
        raw_name, ok = QInputDialog.getText(
            self,
            "重命名项目",
            f"输入项目「{proj.name}」的新名称（最多 64 字）：",
            text=proj.name,
        )
        if not ok:
            return
        new_name = validate_project_name(raw_name)
        if new_name is None:
            QMessageBox.warning(
                self, "名称无效", "请输入非空单行项目名称（最多 64 字符）。"
            )
            return
        if new_name == proj.name:
            return
        if self._pending_rename_op is not None and self._pending_rename_op[:3] == (
            proj.id,
            proj.version,
            new_name,
        ):
            op_id = self._pending_rename_op[3]
        else:
            op_id = generate_operation_id("op_prj_ren")
            self._pending_rename_op = (proj.id, proj.version, new_name, op_id)

        self._busy_mutation = True
        self._sync_action_buttons()

        def _ok(_res: dict[str, Any]) -> None:
            self._busy_mutation = False
            self._pending_rename_op = None
            self._sync_action_buttons()
            self._reload_projects(
                after_commit_note="项目已重命名，但刷新列表失败，请稍后刷新查看。"
            )

        def _err(exc: BaseException) -> None:
            self._busy_mutation = False
            self._sync_action_buttons()
            QMessageBox.warning(self, "重命名失败", format_client_error(exc))

        self._dispatcher.submit(
            lambda: self._api.rename_control_project(
                project_id=proj.id,
                operation_id=op_id,
                expected_version=proj.version,
                name=new_name,
            ),
            on_success=_ok,
            on_error=_err,
        )

    def _delete_selected(self) -> None:
        if self._busy_mutation:
            return
        proj = self._selected_project()
        if proj is None:
            return
        if (
            QMessageBox.question(
                self,
                f"删除项目分组「{proj.name}」",
                f"仅删除该项目分组及归属关系（当前关联 {proj.chat_count} 个协作聊天、{proj.session_count} 个协作者会话），"
                "绝不会关闭或删除任何聊天或协作者会话。\n\n"
                "仅属于该项目的条目将自动回到「未分组」；同时属于其他项目的条目将保留其他项目归属。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        if self._pending_delete_op is not None and self._pending_delete_op[:2] == (
            proj.id,
            proj.version,
        ):
            op_id = self._pending_delete_op[2]
        else:
            op_id = generate_operation_id("op_prj_del")
            self._pending_delete_op = (proj.id, proj.version, op_id)

        self._busy_mutation = True
        self._sync_action_buttons()

        def _ok(_res: dict[str, Any]) -> None:
            self._busy_mutation = False
            self._pending_delete_op = None
            self._sync_action_buttons()
            self._reload_projects(
                after_commit_note="项目分组已删除，但刷新列表失败，请稍后刷新查看。"
            )

        def _err(exc: BaseException) -> None:
            self._busy_mutation = False
            self._sync_action_buttons()
            QMessageBox.warning(self, "删除项目失败", format_client_error(exc))

        self._dispatcher.submit(
            lambda: self._api.delete_control_project(
                project_id=proj.id,
                operation_id=op_id,
                expected_version=proj.version,
            ),
            on_success=_ok,
            on_error=_err,
        )


class ManageMembershipsDialog(QDialog):
    """Single-object checkbox membership editor sending ONLY exact `(add, remove)` delta."""

    def __init__(
        self,
        *,
        api: DesktopApiClient,
        dispatcher: AsyncTaskDispatcher,
        snapshot: ProjectsSnapshot,
        target_kind: Literal["chat", "session"],
        target_id: str,
        target_label: str,
        initial_project_ids: set[str],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._api = api
        self._dispatcher = dispatcher
        self._snapshot = snapshot
        self._target_kind = target_kind
        self._target_id = target_id
        self._initial_ids = set(initial_project_ids)
        self._checkboxes: dict[str, QCheckBox] = {}
        self._pending_op_id: str | None = None
        self._last_delta: tuple[tuple[str, ...], tuple[str, ...]] | None = None
        self._pending_inline_create_op: tuple[str, str] | None = None
        self._changed = False

        kind_zh = "协作聊天" if target_kind == "chat" else "协作者会话"
        self.setWindowTitle(f"管理归属 · {target_label}")
        self.setMinimumWidth(440)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        root.addWidget(
            plain_label(
                f"{kind_zh}：{target_label} ({target_id})",
                object_name="SectionTitle",
                word_wrap=True,
            )
        )
        root.addWidget(
            plain_label(
                "勾选该对象所属的一级项目；仅提交本次增减差量，不覆盖其他人的新选择。",
                object_name="Muted",
                word_wrap=True,
            )
        )

        # Inline quick create project & check it
        new_row = QHBoxLayout()
        new_row.setSpacing(6)
        self._new_proj_edit = QLineEdit(self)
        self._new_proj_edit.setMaxLength(_MAX_PROJECT_NAME_LEN)
        self._new_proj_edit.setPlaceholderText("或新建项目并立即加入...")
        new_row.addWidget(self._new_proj_edit, 1)
        self._btn_quick_create = QPushButton("新建并勾选", self)
        self._btn_quick_create.setProperty("variant", "subtle")
        self._btn_quick_create.clicked.connect(self._create_and_join_inline)
        new_row.addWidget(self._btn_quick_create)
        root.addLayout(new_row)

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setMaximumHeight(260)
        self._list_host = QWidget(scroll)
        self._list_lay = QVBoxLayout(self._list_host)
        self._list_lay.setContentsMargins(8, 8, 8, 8)
        self._list_lay.setSpacing(6)
        self._list_lay.setAlignment(Qt.AlignmentFlag.AlignTop)
        scroll.setWidget(self._list_host)
        root.addWidget(scroll, 1)

        self._delta_lbl = plain_label(
            "当前未变更归属。", object_name="Muted", word_wrap=True
        )
        root.addWidget(self._delta_lbl)

        self._rebuild_checkboxes()

        btns = QHBoxLayout()
        btns.addStretch(1)
        btn_cancel = QPushButton("取消", self)
        btn_cancel.clicked.connect(self.reject)
        btns.addWidget(btn_cancel)
        self._btn_save = QPushButton("保存归属", self)
        self._btn_save.setProperty("variant", "primary")
        self._btn_save.clicked.connect(self._save_delta)
        btns.addWidget(self._btn_save)
        root.addLayout(btns)

    @property
    def changed(self) -> bool:
        return self._changed

    def _rebuild_checkboxes(self, *, force_checked: set[str] | None = None) -> None:
        if self._checkboxes:
            prev_checked = {
                pid for pid, cb in self._checkboxes.items() if cb.isChecked()
            }
        else:
            prev_checked = set(self._initial_ids)
        if force_checked:
            prev_checked |= force_checked
        while self._list_lay.count():
            child = self._list_lay.takeAt(0)
            w = child.widget()
            if w is not None:
                w.deleteLater()
        self._checkboxes.clear()

        if not self._snapshot.projects:
            self._list_lay.addWidget(
                plain_label(
                    "暂无项目，可在上方输入名称直接「新建并勾选」。",
                    object_name="Muted",
                    word_wrap=True,
                )
            )
            self._sync_delta_summary()
            return

        for proj in self._snapshot.projects:
            cb = QCheckBox(
                f"{proj.name}（{proj.chat_count} 聊天 · {proj.session_count} 会话）",
                self._list_host,
            )
            cb.setChecked(proj.id in prev_checked)
            cb.toggled.connect(self._invalidate_pending_op)
            self._list_lay.addWidget(cb)
            self._checkboxes[proj.id] = cb
        self._sync_delta_summary()

    def _invalidate_pending_op(self, *_args: object) -> None:
        self._pending_op_id = None
        self._last_delta = None
        self._sync_delta_summary()

    def _sync_delta_summary(self) -> None:
        selected_ids = {pid for pid, cb in self._checkboxes.items() if cb.isChecked()}
        add_ids, remove_ids = compute_membership_delta(self._initial_ids, selected_ids)
        if not add_ids and not remove_ids:
            self._delta_lbl.setText("当前未变更归属（无变化不会发起请求）。")
        elif not selected_ids:
            self._delta_lbl.setText(
                f"将移出 {len(remove_ids)} 个项目，清空全部归属后该对象将回到「未分组」。"
            )
        else:
            parts: list[str] = []
            if add_ids:
                parts.append(f"新增 {len(add_ids)} 个项目")
            if remove_ids:
                parts.append(f"移出 {len(remove_ids)} 个项目")
            self._delta_lbl.setText("将" + "、".join(parts) + "。")

    def _create_and_join_inline(self) -> None:
        if not self._btn_quick_create.isEnabled():
            return
        name = validate_project_name(self._new_proj_edit.text())
        if name is None:
            QMessageBox.warning(
                self, "名称无效", "请输入非空单行项目名称（最多 64 字符）。"
            )
            return
        if (
            self._pending_inline_create_op is not None
            and self._pending_inline_create_op[0] == name
        ):
            op_id = self._pending_inline_create_op[1]
        else:
            op_id = generate_operation_id("op_prj_caj")
            self._pending_inline_create_op = (name, op_id)

        self._btn_quick_create.setEnabled(False)
        chat_ids = [self._target_id] if self._target_kind == "chat" else None
        session_ids = [self._target_id] if self._target_kind == "session" else None

        def _work() -> tuple[str, dict[str, Any] | None, BaseException | None]:
            created = self._api.create_control_project(
                operation_id=op_id,
                name=name,
                chat_ids=chat_ids,
                session_ids=session_ids,
            )
            new_pid = str(created.get("project_id") or "")
            try:
                refreshed = self._api.list_control_projects()
            except BaseException as refresh_exc:
                return new_pid, None, refresh_exc
            return new_pid, refreshed, None

        def _ok(
            triple: tuple[str, dict[str, Any] | None, BaseException | None],
        ) -> None:
            self._btn_quick_create.setEnabled(True)
            new_pid, refreshed, refresh_exc = triple
            self._pending_inline_create_op = None
            self._new_proj_edit.clear()
            self._changed = True
            if new_pid:
                self._initial_ids.add(new_pid)
            if refreshed is not None:
                self._snapshot = ProjectsSnapshot.from_api_payload(refreshed)
                self._rebuild_checkboxes(force_checked={new_pid} if new_pid else None)
            elif refresh_exc is not None:
                QMessageBox.warning(
                    self,
                    "新项目已创建并加入",
                    f"新项目「{name}」已创建并加入当前对象，但刷新项目列表失败（已有勾选已保留）：\n"
                    f"{format_client_error(refresh_exc)}",
                )

        def _err(exc: BaseException) -> None:
            self._btn_quick_create.setEnabled(True)
            QMessageBox.warning(
                self,
                "新建并加入失败",
                f"{format_client_error(exc)}\n（再次提交相同名称将自动复用同一防重操作号）",
            )

        self._dispatcher.submit(_work, on_success=_ok, on_error=_err)

    def _save_delta(self) -> None:
        if not self._btn_save.isEnabled():
            return
        selected_ids = {pid for pid, cb in self._checkboxes.items() if cb.isChecked()}
        add_ids, remove_ids = compute_membership_delta(self._initial_ids, selected_ids)
        if not add_ids and not remove_ids:
            # Contract: no delta -> DO NOT send redundant network request!
            self.accept()
            return

        delta_key = (tuple(add_ids), tuple(remove_ids))
        if self._pending_op_id is None or self._last_delta != delta_key:
            self._pending_op_id = generate_operation_id("op_prj_asg")
            self._last_delta = delta_key
        op_id = self._pending_op_id
        self._btn_save.setEnabled(False)
        chat_ids = [self._target_id] if self._target_kind == "chat" else None
        session_ids = [self._target_id] if self._target_kind == "session" else None

        def _ok(_res: dict[str, Any]) -> None:
            self._btn_save.setEnabled(True)
            self._changed = True
            self.accept()

        def _err(exc: BaseException) -> None:
            self._btn_save.setEnabled(True)
            QMessageBox.warning(self, "保存归属失败", format_client_error(exc))

        self._dispatcher.submit(
            lambda: self._api.assign_control_projects(
                operation_id=op_id,
                add_project_ids=add_ids or None,
                remove_project_ids=remove_ids or None,
                chat_ids=chat_ids,
                session_ids=session_ids,
            ),
            on_success=_ok,
            on_error=_err,
        )


class AssignToProjectDialog(QDialog):
    """Single/batch add, create-and-join, atomic A->B move (preserving C), and explicit group member co-assignment."""

    def __init__(
        self,
        *,
        api: DesktopApiClient,
        dispatcher: AsyncTaskDispatcher,
        snapshot: ProjectsSnapshot,
        mode: Literal["add", "move"],
        chat_ids: list[str] | None = None,
        session_ids: list[str] | None = None,
        source_project: ProjectRecord | None = None,
        summary_text: str = "",
        eligible_group_members: list[dict[str, Any]] | None = None,
        on_refresh_group_members: Callable[[], list[dict[str, Any]]] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._api = api
        self._dispatcher = dispatcher
        self._snapshot = snapshot
        self._mode = mode
        self._chat_ids = list(chat_ids or [])
        self._session_ids = list(session_ids or [])
        self._source_project = source_project
        self._eligible_members = (
            list(eligible_group_members or [])
            if mode == "add" and len(self._chat_ids) == 1 and not self._session_ids
            else []
        )
        self._on_refresh_group_members = on_refresh_group_members
        self._member_checkboxes: list[tuple[QCheckBox, dict[str, Any]]] = []
        self._pending_op_id: str | None = None
        self._last_submit_sig: Any = None
        self._pending_move_target_op: tuple[str, str] | None = None
        self._target_project_id: str | None = None
        self._switch_to_created: bool = False

        self.setWindowTitle(
            f"从「{source_project.name}」移至其他项目"
            if mode == "move" and source_project is not None
            else "加入项目"
        )
        self.setMinimumWidth(500)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        if summary_text:
            root.addWidget(
                plain_label(summary_text, object_name="SectionTitle", word_wrap=True)
            )
        if mode == "move" and source_project is not None:
            root.addWidget(
                plain_label(
                    f"从「{source_project.name}」移至目标项目，并保留其他项目归属。",
                    object_name="Muted",
                    word_wrap=True,
                )
            )

        # Target project selector (+ inline create option in add mode; create button in move mode)
        target_row = QHBoxLayout()
        target_row.setSpacing(8)
        target_row.addWidget(plain_label("目标项目："))
        self._project_combo = QComboBox(self)
        self._populate_project_combo()
        self._project_combo.currentIndexChanged.connect(self._on_target_changed)
        target_row.addWidget(self._project_combo, 1)
        if mode == "move":
            # Design §7.3: honest explicit 2-step create target project B before atomic A->B move
            self._btn_new_target = QPushButton("+ 新建目标项目…", self)
            self._btn_new_target.setProperty("variant", "subtle")
            self._btn_new_target.setProperty("compact", "true")
            self._btn_new_target.clicked.connect(self._create_move_target_project)
            target_row.addWidget(self._btn_new_target)
        root.addLayout(target_row)

        self._new_name_row = QWidget(self)
        nr_lay = QHBoxLayout(self._new_name_row)
        nr_lay.setContentsMargins(0, 0, 0, 0)
        nr_lay.setSpacing(8)
        nr_lay.addWidget(plain_label("新项目名："))
        self._new_name_edit = QLineEdit(self._new_name_row)
        self._new_name_edit.setMaxLength(_MAX_PROJECT_NAME_LEN)
        self._new_name_edit.setPlaceholderText("输入新项目名称（单行，最多 64 字）...")
        self._new_name_edit.textChanged.connect(self._invalidate_op)
        nr_lay.addWidget(self._new_name_edit, 1)
        root.addWidget(self._new_name_row)

        self._switch_after_cb = QCheckBox("创建后立即切换到该项目", self)
        self._switch_after_cb.setChecked(True)
        root.addWidget(self._switch_after_cb)
        self._switch_after_cb.setVisible(False)

        # Optional explicit group member co-assignment (ONLY for single active GroupChat + pure add/create!)
        self._mem_box: QFrame | None = None
        self._mem_lay: QVBoxLayout | None = None
        self._mem_count_lbl = plain_label("", object_name="Muted")
        self._btn_refresh_members: QPushButton | None = None
        if self._eligible_members or (
            mode == "add"
            and len(self._chat_ids) == 1
            and not self._session_ids
            and on_refresh_group_members is not None
        ):
            mem_box = QFrame(self)
            mem_box.setObjectName("CardMuted")
            ml = QVBoxLayout(mem_box)
            ml.setContentsMargins(12, 10, 12, 10)
            ml.setSpacing(6)
            mhdr = QHBoxLayout()
            mhdr.addWidget(
                plain_label(
                    "可选：同时加入指定群成员会话（默认全不勾选）",
                    object_name="SectionTitle",
                ),
                1,
            )
            mhdr.addWidget(self._mem_count_lbl)
            ml.addLayout(mhdr)
            ml.addWidget(
                plain_label(
                    "默认全不勾选，只加入勾选的会话；后续进退群不影响项目分组。",
                    object_name="Muted",
                    word_wrap=True,
                )
            )
            mtools = QHBoxLayout()
            mtools.setSpacing(6)
            btn_all_m = QPushButton("全选可用成员", mem_box)
            btn_all_m.setProperty("variant", "ghost")
            btn_all_m.setProperty("compact", "true")
            btn_all_m.clicked.connect(lambda: self._set_all_members_checked(True))
            mtools.addWidget(btn_all_m)
            btn_none_m = QPushButton("全不选", mem_box)
            btn_none_m.setProperty("variant", "ghost")
            btn_none_m.setProperty("compact", "true")
            btn_none_m.clicked.connect(lambda: self._set_all_members_checked(False))
            mtools.addWidget(btn_none_m)
            if on_refresh_group_members is not None:
                self._btn_refresh_members = QPushButton("刷新成员列表", mem_box)
                self._btn_refresh_members.setProperty("variant", "subtle")
                self._btn_refresh_members.setProperty("compact", "true")
                self._btn_refresh_members.clicked.connect(self._reload_group_members)
                mtools.addWidget(self._btn_refresh_members)
            mtools.addStretch(1)
            ml.addLayout(mtools)

            self._mem_scroll = QScrollArea(mem_box)
            self._mem_scroll.setWidgetResizable(True)
            self._mem_scroll.setHorizontalScrollBarPolicy(
                Qt.ScrollBarPolicy.ScrollBarAlwaysOff
            )
            self._mem_scroll.setMaximumHeight(220)
            mem_host = QWidget(self._mem_scroll)
            self._mem_lay = QVBoxLayout(mem_host)
            self._mem_lay.setContentsMargins(4, 4, 4, 4)
            self._mem_lay.setSpacing(6)
            self._mem_lay.setAlignment(Qt.AlignmentFlag.AlignTop)
            self._mem_scroll.setWidget(mem_host)
            ml.addWidget(self._mem_scroll)
            root.addWidget(mem_box)
            self._mem_box = mem_box
            self._rebuild_member_checkboxes()

        self._err_banner = plain_label("", object_name="WarningBanner", word_wrap=True)
        root.addWidget(self._err_banner)
        self._err_banner.setVisible(False)

        btns = QHBoxLayout()
        btns.addStretch(1)
        btn_cancel = QPushButton("取消", self)
        btn_cancel.clicked.connect(self.reject)
        btns.addWidget(btn_cancel)
        self._btn_ok = QPushButton("确认移至" if mode == "move" else "确认加入", self)
        self._btn_ok.setProperty("variant", "primary")
        self._btn_ok.clicked.connect(self._on_submit)
        btns.addWidget(self._btn_ok)
        root.addLayout(btns)

        self._on_target_changed()

    @property
    def target_project_id(self) -> str | None:
        return self._target_project_id

    @property
    def switch_to_created(self) -> bool:
        return self._switch_to_created

    def _populate_project_combo(self, *, select_id: str | None = None) -> None:
        self._project_combo.blockSignals(True)
        self._project_combo.clear()
        exclude_id = (
            self._source_project.id
            if self._mode == "move" and self._source_project is not None
            else None
        )
        for proj in self._snapshot.projects:
            if exclude_id and proj.id == exclude_id:
                continue
            self._project_combo.addItem(
                f"{proj.name}（{proj.chat_count} 聊天 · {proj.session_count} 会话）",
                proj.id,
            )
        if self._mode == "add":
            self._project_combo.addItem("+ 新建项目并加入...", "__new__")
        if select_id:
            idx = self._project_combo.findData(select_id)
            if idx >= 0:
                self._project_combo.setCurrentIndex(idx)
        self._project_combo.blockSignals(False)

    def _rebuild_member_checkboxes(self) -> None:
        if self._mem_lay is None:
            return
        while self._mem_lay.count():
            child = self._mem_lay.takeAt(0)
            w = child.widget()
            if w is not None:
                w.deleteLater()
        self._member_checkboxes.clear()
        host = self._mem_lay.parentWidget()
        if not self._eligible_members:
            self._mem_lay.addWidget(
                plain_label("当前无可勾选的活跃成员会话。", object_name="Muted")
            )
        for m in self._eligible_members:
            sname = str(m["session_name"])
            mname = str(m["member_name"])
            ag = f" · {m['agent_name']}" if m.get("agent_name") else ""
            if mname and mname != sname:
                raw_text = f"{sname}（群名：{mname}）{ag} · {m['session_id']}"
            else:
                raw_text = f"{sname}{ag} · {m['session_id']}"
            cb = QCheckBox("", host)
            elided = cb.fontMetrics().elidedText(
                raw_text, Qt.TextElideMode.ElideMiddle, 390
            )
            cb.setText(elided)
            cb.setToolTip(
                f"协作者：{sname} ({m['session_id']})\n"
                + (f"群成员名：{mname}\n" if mname and mname != sname else "")
                + (f"执行环境：{m['agent_name']}" if m.get("agent_name") else "")
            )
            cb.setChecked(False)  # Contract: MUST default to unchecked!
            cb.toggled.connect(self._on_member_toggled)
            self._mem_lay.addWidget(cb)
            self._member_checkboxes.append((cb, m))
        if hasattr(self, "_mem_scroll"):
            visible_rows = max(2, min(6, len(self._eligible_members)))
            self._mem_scroll.setMinimumHeight(min(204, visible_rows * 32 + 16))
        self._sync_member_count()

    def _set_all_members_checked(self, checked: bool) -> None:
        for cb, _m in self._member_checkboxes:
            cb.setChecked(checked)

    def _on_member_toggled(self, *_args: object) -> None:
        self._invalidate_op()
        self._sync_member_count()

    def _sync_member_count(self) -> None:
        sel = sum(1 for cb, _m in self._member_checkboxes if cb.isChecked())
        self._mem_count_lbl.setText(f"已选 {sel} / {len(self._member_checkboxes)} 位")

    def _reload_group_members(self) -> None:
        if self._on_refresh_group_members is None:
            return
        if self._btn_refresh_members is not None:
            self._btn_refresh_members.setEnabled(False)

        def _ok(fresh: list[dict[str, Any]]) -> None:
            if self._btn_refresh_members is not None:
                self._btn_refresh_members.setEnabled(True)
            self._eligible_members = list(fresh)
            self._err_banner.setVisible(False)
            self._invalidate_op()
            self._rebuild_member_checkboxes()

        def _err(exc: BaseException) -> None:
            if self._btn_refresh_members is not None:
                self._btn_refresh_members.setEnabled(True)
            QMessageBox.warning(self, "刷新成员列表失败", format_client_error(exc))

        self._dispatcher.submit(
            self._on_refresh_group_members, on_success=_ok, on_error=_err
        )

    def _create_move_target_project(self) -> None:
        if hasattr(self, "_btn_new_target") and not self._btn_new_target.isEnabled():
            return
        raw, ok = QInputDialog.getText(
            self, "新建目标项目", "输入新项目名称（单行，最多 64 字）："
        )
        if not ok:
            return
        name = validate_project_name(raw)
        if name is None:
            QMessageBox.warning(
                self, "名称无效", "请输入非空单行项目名称（最多 64 字符）。"
            )
            return
        if (
            self._pending_move_target_op is not None
            and self._pending_move_target_op[0] == name
        ):
            op_id = self._pending_move_target_op[1]
        else:
            op_id = generate_operation_id("op_prj_new")
            self._pending_move_target_op = (name, op_id)

        if hasattr(self, "_btn_new_target"):
            self._btn_new_target.setEnabled(False)

        def _work() -> tuple[str, dict[str, Any] | None, BaseException | None]:
            created = self._api.create_control_project(operation_id=op_id, name=name)
            new_pid = str(created.get("project_id") or "")
            try:
                refreshed = self._api.list_control_projects()
            except BaseException as refresh_exc:
                return new_pid, None, refresh_exc
            return new_pid, refreshed, None

        def _ok(
            triple: tuple[str, dict[str, Any] | None, BaseException | None],
        ) -> None:
            if hasattr(self, "_btn_new_target"):
                self._btn_new_target.setEnabled(True)
            new_pid, refreshed, refresh_exc = triple
            self._pending_move_target_op = None
            if refreshed is not None:
                self._snapshot = ProjectsSnapshot.from_api_payload(refreshed)
                self._populate_project_combo(select_id=new_pid)
                self._on_target_changed()
            else:
                if new_pid and self._project_combo.findData(new_pid) == -1:
                    self._project_combo.addItem(f"{name}（新项目）", new_pid)
                    self._project_combo.setCurrentIndex(
                        self._project_combo.findData(new_pid)
                    )
                    self._on_target_changed()
                if refresh_exc is not None:
                    QMessageBox.warning(
                        self,
                        "目标项目已创建",
                        f"目标项目「{name}」已创建并选中，但刷新项目列表失败：\n{format_client_error(refresh_exc)}",
                    )

        def _err(exc: BaseException) -> None:
            if hasattr(self, "_btn_new_target"):
                self._btn_new_target.setEnabled(True)
            QMessageBox.warning(
                self,
                "新建目标项目失败",
                f"{format_client_error(exc)}\n（再次提交相同名称将自动复用同一防重操作号）",
            )

        self._dispatcher.submit(_work, on_success=_ok, on_error=_err)

    def _invalidate_op(self, *_args: object) -> None:
        self._pending_op_id = None
        self._last_submit_sig = None

    def _on_target_changed(self) -> None:
        self._invalidate_op()
        is_new = self._project_combo.currentData() == "__new__"
        self._new_name_row.setVisible(is_new)
        self._switch_after_cb.setVisible(self._mode == "add" and is_new)
        if self._mode == "move":
            self._btn_ok.setEnabled(self._project_combo.count() > 0)
        if is_new:
            self._new_name_edit.setFocus()

    def _selected_member_choices(self) -> list[dict[str, Any]]:
        return [
            {
                "member_id": m["member_id"],
                "joined_after_sequence": m["joined_after_sequence"],
            }
            for cb, m in self._member_checkboxes
            if cb.isChecked()
        ]

    def _on_submit(self) -> None:
        if not self._btn_ok.isEnabled():
            return
        chosen = self._project_combo.currentData()
        is_new = chosen == "__new__"
        members = self._selected_member_choices()

        new_name: str | None = None
        if is_new:
            new_name = validate_project_name(self._new_name_edit.text())
            if new_name is None:
                QMessageBox.warning(
                    self, "名称无效", "请输入非空单行项目名称（最多 64 字符）。"
                )
                return

        sig = (
            self._mode,
            chosen,
            new_name,
            tuple(self._chat_ids),
            tuple(self._session_ids),
            tuple((m["member_id"], m["joined_after_sequence"]) for m in members),
        )
        if self._pending_op_id is None or self._last_submit_sig != sig:
            self._pending_op_id = generate_operation_id("op_prj_act")
            self._last_submit_sig = sig
        op_id = self._pending_op_id
        self._btn_ok.setEnabled(False)
        self._err_banner.setVisible(False)

        def _work() -> str:
            if self._mode == "add":
                if is_new:
                    res = self._api.create_control_project(
                        operation_id=op_id,
                        name=new_name or "",
                        chat_ids=self._chat_ids or None,
                        session_ids=None if members else (self._session_ids or None),
                        members=members or None,
                    )
                    return str(res.get("project_id") or "")
                target_pid = str(chosen)
                self._api.assign_control_projects(
                    operation_id=op_id,
                    add_project_ids=[target_pid],
                    chat_ids=self._chat_ids or None,
                    session_ids=None if members else (self._session_ids or None),
                    members=members or None,
                )
                return target_pid

            # Move mode: strictly single atomic `remove=[source] + add=[target]` (no implicit 2-step!)
            assert self._source_project is not None
            target_pid = str(chosen or "")
            if not target_pid:
                raise RuntimeError("请先新建或选择一个目标项目。")
            self._api.assign_control_projects(
                operation_id=op_id,
                add_project_ids=[target_pid],
                remove_project_ids=[self._source_project.id],
                chat_ids=self._chat_ids or None,
                session_ids=self._session_ids or None,
            )
            return target_pid

        def _ok(pid: str) -> None:
            self._btn_ok.setEnabled(True)
            self._target_project_id = pid
            self._switch_to_created = bool(
                self._mode == "add" and is_new and self._switch_after_cb.isChecked()
            )
            self.accept()

        def _err(exc: BaseException) -> None:
            self._btn_ok.setEnabled(True)
            msg = format_client_error(exc)
            if members and ("409" in msg or "conflict" in msg.lower()):
                self._err_banner.setText(
                    f"提交未生效：{msg}。如群成员已退群或重入，请点击上方「刷新成员列表」后重试。"
                )
            else:
                self._err_banner.setText(f"提交失败（再次点击将安全防重重试）：{msg}")
            self._err_banner.setVisible(True)

        self._dispatcher.submit(_work, on_success=_ok, on_error=_err)


class SelectInitialProjectsDialog(QDialog):
    """Lightweight multi-select picker for optional initial `project_ids` on new Session creation.

    Strictly read-only over existing projects (never creates/renames/deletes projects inside session form,
    never pre-checks any scope automatically).
    """

    def __init__(
        self,
        *,
        snapshot: ProjectsSnapshot,
        selected_ids: set[str] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._snapshot = snapshot
        self._selected: set[str] = set(selected_ids or ())
        self._checkboxes: dict[str, QCheckBox] = {}

        self.setWindowTitle("选择初始归属项目（可选）")
        self.setMinimumWidth(420)
        self.setMaximumHeight(460)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        root.addWidget(
            plain_label(
                "默认全不勾选（保持未分组）。项目仅作公共辅助分组，不影响工作目录、权限或上下文；"
                "如需新建或管理项目，请使用工作台项目选择器。",
                object_name="Muted",
                word_wrap=True,
            )
        )

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        container = QWidget(scroll)
        lay = QVBoxLayout(container)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)

        if not snapshot.projects:
            lay.addWidget(
                plain_label(
                    "当前尚无项目，将保持「未分组」。",
                    object_name="Muted",
                    word_wrap=True,
                )
            )
        else:
            fm = self.fontMetrics()
            for proj in snapshot.projects:
                label = fm.elidedText(
                    f"{proj.name}（{proj.id}）",
                    Qt.TextElideMode.ElideMiddle,
                    340,
                )
                cb = QCheckBox(label, container)
                cb.setChecked(proj.id in self._selected)
                cb.setToolTip(
                    f"{proj.name} ({proj.id})\n协作者会话：{proj.session_count} · 协作聊天：{proj.chat_count}"
                )
                lay.addWidget(cb)
                self._checkboxes[proj.id] = cb
        lay.addStretch(1)
        scroll.setWidget(container)
        row_count = min(max(len(snapshot.projects), 1), 7)
        scroll.setMinimumHeight(max(72, row_count * 30 + 18))
        scroll.setMaximumHeight(240)
        root.addWidget(scroll, 1)

        foot = QHBoxLayout()
        btn_clear = QPushButton("清空选择", self)
        btn_clear.setProperty("variant", "ghost")
        btn_clear.clicked.connect(self._clear_all)
        foot.addWidget(btn_clear)
        foot.addStretch(1)
        btn_cancel = QPushButton("取消", self)
        btn_cancel.clicked.connect(self.reject)
        foot.addWidget(btn_cancel)
        btn_ok = QPushButton("确定", self)
        btn_ok.setProperty("variant", "primary")
        btn_ok.clicked.connect(self._confirm)
        foot.addWidget(btn_ok)
        root.addLayout(foot)

    @property
    def selected_project_ids(self) -> set[str]:
        return set(self._selected)

    def _clear_all(self) -> None:
        for cb in self._checkboxes.values():
            cb.setChecked(False)

    def _confirm(self) -> None:
        self._selected = {pid for pid, cb in self._checkboxes.items() if cb.isChecked()}
        self.accept()
