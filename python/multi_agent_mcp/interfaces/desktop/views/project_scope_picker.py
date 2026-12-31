"""Reusable V2 Project Grouping UI widgets shared by CollaborationSpace, SessionsView, and NativeSpace.

Provides:
- `ProjectScopePicker` + `ProjectScopePopover`: 32px unified scope selector (all / unassigned / single project)
  with quick reset, >8 search filter, and project create/manage actions (zero extra navigation rail).
- `ProjectScopeNoticeBar`: non-blocking single-line banner for out-of-scope reading, deep-links, or deleted projects.
- `DirectoryPagerBar`: compact explicit cursor pagination bar for 200+ directory / table browsing.
- `DirBatchBar`: ID-anchored bulk organize bar with explicit current-page vs cross-page selection counts.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Literal

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, Qt, Signal
from PySide6.QtGui import QIcon, QMouseEvent, QPainter, QPaintEvent, QResizeEvent
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from multi_agent_mcp.interfaces.desktop.theme import ElidedLabel, plain_label
from multi_agent_mcp.interfaces.desktop.views.project_state import (
    ProjectScope,
    ProjectsSnapshot,
)
from multi_agent_mcp.interfaces.desktop.views.reader_primitives import (
    focus_safe_set_visible,
)


class ProjectScopePopover(QFrame):
    """Lightweight popup menu for selecting `all` / `unassigned` / single project or launching CRUD."""

    scope_chosen = Signal(object)  # ProjectScope
    create_project_requested = Signal()
    manage_projects_requested = Signal()

    def __init__(
        self,
        *,
        count_kind: Literal["chat", "session"],
        can_manage_projects: bool,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(
            parent, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint
        )
        self.setObjectName("ProjectScopePopover")
        self.setFixedWidth(272)
        self.setMaximumHeight(360)
        self._count_kind = count_kind
        self._can_manage = can_manage_projects
        self._snapshot = ProjectsSnapshot()
        self._scope = ProjectScope.all_items()

        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)

        self._search = QLineEdit(self)
        self._search.setPlaceholderText("筛选项目名称...")
        self._search.setClearButtonEnabled(True)
        self._search.textChanged.connect(self._rebuild_list)
        root.addWidget(self._search)
        self._search.setVisible(False)

        self._list = QListWidget(self)
        self._list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self._list.itemActivated.connect(self._on_item_activated)
        self._list.itemClicked.connect(self._on_item_activated)
        root.addWidget(self._list, 1)

        if self._can_manage:
            sep = QFrame(self)
            sep.setFixedHeight(1)
            sep.setStyleSheet("background-color: #E2E8F0;")
            root.addWidget(sep)

            foot = QHBoxLayout()
            foot.setContentsMargins(0, 2, 0, 0)
            foot.setSpacing(6)
            btn_new = QPushButton("+ 新建项目…", self)
            btn_new.setProperty("variant", "subtle")
            btn_new.setProperty("compact", "true")
            btn_new.clicked.connect(self._on_create)
            foot.addWidget(btn_new, 1)

            btn_manage = QPushButton("管理项目…", self)
            btn_manage.setProperty("compact", "true")
            btn_manage.clicked.connect(self._on_manage)
            foot.addWidget(btn_manage, 1)
            root.addLayout(foot)

    def open_below(
        self,
        anchor: QWidget,
        *,
        snapshot: ProjectsSnapshot,
        current_scope: ProjectScope,
    ) -> None:
        self._snapshot = snapshot
        self._scope = current_scope
        self._search.clear()
        self._search.setVisible(len(snapshot.projects) > 8)
        self._rebuild_list()
        self.adjustSize()
        pos = anchor.mapToGlobal(QPoint(0, anchor.height() + 4))
        self.move(pos)
        self.show()
        if self._search.isVisible():
            self._search.setFocus()
        else:
            self._list.setFocus()

    def _primary_count(self, chats: int, sessions: int) -> int:
        return chats if self._count_kind == "chat" else sessions

    def _rebuild_list(self) -> None:
        kw = self._search.text().strip().casefold()
        self._list.clear()

        if not kw:
            all_cnt = self._primary_count(
                self._snapshot.total_chats, self._snapshot.total_sessions
            )
            all_mark = "✓ " if self._scope.kind == "all" else "   "
            it_all = QListWidgetItem(f"{all_mark}全部（{all_cnt}）")
            it_all.setData(Qt.ItemDataRole.UserRole, ProjectScope.all_items())
            it_all.setToolTip(
                f"工作区全部可见对象 · 聊天 {self._snapshot.total_chats} · 会话 {self._snapshot.total_sessions}"
            )
            self._list.addItem(it_all)

            un_cnt = self._primary_count(
                self._snapshot.unassigned_chats, self._snapshot.unassigned_sessions
            )
            un_mark = "✓ " if self._scope.kind == "unassigned" else "   "
            it_un = QListWidgetItem(f"{un_mark}未分组（{un_cnt}）")
            it_un.setData(Qt.ItemDataRole.UserRole, ProjectScope.unassigned())
            it_un.setToolTip(
                f"尚未加入任何项目的对象 · 聊天 {self._snapshot.unassigned_chats} · 会话 {self._snapshot.unassigned_sessions}"
            )
            self._list.addItem(it_un)

        matched = [
            p for p in self._snapshot.projects if not kw or kw in p.name.casefold()
        ]
        if not matched and not self._snapshot.projects:
            empty_it = QListWidgetItem("   （尚未创建项目）")
            empty_it.setFlags(Qt.ItemFlag.NoItemFlags)
            self._list.addItem(empty_it)
            return
        if not matched and kw:
            empty_it = QListWidgetItem("   （无匹配项目）")
            empty_it.setFlags(Qt.ItemFlag.NoItemFlags)
            self._list.addItem(empty_it)
            return

        for proj in matched:
            cnt = self._primary_count(proj.chat_count, proj.session_count)
            is_cur = self._scope.kind == "project" and self._scope.project_id == proj.id
            mark = "✓ " if is_cur else "   "
            it = QListWidgetItem(f"{mark}{proj.name}（{cnt}）")
            it.setData(Qt.ItemDataRole.UserRole, ProjectScope.for_project(proj.id))
            it.setToolTip(
                f"{proj.name} ({proj.id})\n协作聊天：{proj.chat_count} · 协作者会话：{proj.session_count}"
            )
            self._list.addItem(it)

    def _on_item_activated(self, item: QListWidgetItem) -> None:
        scope = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(scope, ProjectScope):
            self.hide()
            self.scope_chosen.emit(scope)

    def _on_create(self) -> None:
        self.hide()
        self.create_project_requested.emit()

    def _on_manage(self) -> None:
        self.hide()
        self.manage_projects_requested.emit()


class _ProjectScopeTriggerButton(QPushButton):
    """QPushButton with a crisp right-aligned SVG chevron and pixel-safe elision (no tofu glyphs or clipping)."""

    def __init__(self, text: str, parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        svg_path = Path(__file__).resolve().parent.parent / "chevron_down.svg"
        self._chevron_icon = QIcon(str(svg_path))
        self._full_text = text

    def setText(self, text: str) -> None:  # noqa: N802
        self._full_text = text
        self._sync_elided_text()

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._sync_elided_text()

    def _sync_elided_text(self) -> None:
        avail = self.width() - 38
        if avail <= 24:
            super().setText(self._full_text)
            return
        elided = self.fontMetrics().elidedText(
            self._full_text, Qt.TextElideMode.ElideMiddle, avail
        )
        super().setText(elided)

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        super().paintEvent(event)
        if self._chevron_icon.isNull():
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        sz = 12
        rect = QRect(self.width() - sz - 10, (self.height() - sz) // 2, sz, sz)
        self._chevron_icon.paint(painter, rect)
        painter.end()


class ProjectScopePicker(QWidget):
    """32px unified project scope trigger placed inside Collaboration, Sessions, and Native spaces."""

    scope_changed = Signal(object)  # ProjectScope
    create_project_requested = Signal()
    manage_projects_requested = Signal()

    def __init__(
        self,
        *,
        count_kind: Literal["chat", "session"],
        tone: Literal["default", "native"] = "default",
        can_manage_projects: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._count_kind = count_kind
        self._tone = tone
        self._can_manage = can_manage_projects
        self._snapshot = ProjectsSnapshot()
        self._scope = ProjectScope.all_items()
        self._popover: ProjectScopePopover | None = None

        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)

        self._trigger = _ProjectScopeTriggerButton("项目：全部", self)
        self._trigger.setObjectName("ProjectScopeTrigger")
        self._trigger.setProperty("tone", tone)
        self._trigger.setProperty("filtered", "false")
        self._trigger.setCursor(Qt.CursorShape.PointingHandCursor)
        self._trigger.setFixedHeight(32)
        self._trigger.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self._trigger.clicked.connect(self._open_popover)
        lay.addWidget(self._trigger, 1)

        self._btn_clear = QPushButton("×", self)
        self._btn_clear.setProperty("variant", "ghost")
        self._btn_clear.setProperty("compact", "true")
        self._btn_clear.setFixedSize(26, 30)
        self._btn_clear.setToolTip("清除项目筛选，回到「全部」")
        self._btn_clear.clicked.connect(
            lambda: self.scope_changed.emit(ProjectScope.all_items())
        )
        lay.addWidget(self._btn_clear)
        self._btn_clear.setVisible(False)

    @property
    def scope(self) -> ProjectScope:
        return self._scope

    def set_state(self, *, snapshot: ProjectsSnapshot, scope: ProjectScope) -> None:
        self._snapshot = snapshot
        self._scope = scope
        self._sync_label()

    def _sync_label(self) -> None:
        is_filtered = self._scope.kind != "all"
        if self._scope.kind == "all":
            cnt = (
                self._snapshot.total_chats
                if self._count_kind == "chat"
                else self._snapshot.total_sessions
            )
            text = f"项目：全部 ({cnt})"
            tip = (
                f"当前作用域：全部\n"
                f"协作聊天：{self._snapshot.total_chats} · 协作者会话：{self._snapshot.total_sessions}"
            )
        elif self._scope.kind == "unassigned":
            cnt = (
                self._snapshot.unassigned_chats
                if self._count_kind == "chat"
                else self._snapshot.unassigned_sessions
            )
            text = f"项目：未分组 ({cnt})"
            tip = (
                f"当前作用域：未分组\n"
                f"协作聊天：{self._snapshot.unassigned_chats} · 协作者会话：{self._snapshot.unassigned_sessions}"
            )
        else:
            rec = self._snapshot.by_id(self._scope.project_id)
            if rec is not None:
                cnt = (
                    rec.chat_count if self._count_kind == "chat" else rec.session_count
                )
                short_nm = rec.name if len(rec.name) <= 14 else rec.name[:13] + "…"
                text = f"项目：{short_nm} ({cnt})"
                tip = (
                    f"当前项目：{rec.name} ({rec.id})\n"
                    f"协作聊天：{rec.chat_count} · 协作者会话：{rec.session_count}"
                )
            else:
                text = f"项目：{self._scope.project_id}"
                tip = f"当前项目：{self._scope.project_id}"

        self._trigger.setText(text)
        self._trigger.setToolTip(tip)
        self._trigger.setProperty("filtered", "true" if is_filtered else "false")
        self._trigger.style().unpolish(self._trigger)
        self._trigger.style().polish(self._trigger)
        focus_safe_set_visible(
            self._btn_clear, is_filtered, fallback_focus=self._trigger
        )

    def _open_popover(self) -> None:
        if self._popover is None:
            self._popover = ProjectScopePopover(
                count_kind=self._count_kind,
                can_manage_projects=self._can_manage,
                parent=self,
            )
            self._popover.scope_chosen.connect(self.scope_changed.emit)
            self._popover.create_project_requested.connect(
                self.create_project_requested.emit
            )
            self._popover.manage_projects_requested.connect(
                self.manage_projects_requested.emit
            )
        self._popover.open_below(
            self._trigger, snapshot=self._snapshot, current_scope=self._scope
        )


class ProjectScopeNoticeBar(QFrame):
    """Non-blocking single-line banner for out-of-scope reading, deep-links, or deleted projects."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ProjectScopeNoticeBar")
        self._lay = QHBoxLayout(self)
        self._lay.setContentsMargins(12, 6, 12, 6)
        self._lay.setSpacing(8)

        self._msg_lbl = ElidedLabel("", object_name="Muted")
        self._msg_lbl.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        self._lay.addWidget(self._msg_lbl, 1)

        self._action_host = QWidget(self)
        self._action_lay = QHBoxLayout(self._action_host)
        self._action_lay.setContentsMargins(0, 0, 0, 0)
        self._action_lay.setSpacing(6)
        self._lay.addWidget(self._action_host)

        self._btn_dismiss = QPushButton("×", self)
        self._btn_dismiss.setProperty("variant", "ghost")
        self._btn_dismiss.setProperty("compact", "true")
        self._btn_dismiss.setFixedWidth(26)
        self._btn_dismiss.clicked.connect(self.clear_notice)
        self._lay.addWidget(self._btn_dismiss)
        self.setVisible(False)

    def show_notice(
        self,
        text: str,
        *,
        tone: Literal["warn", "info"] = "warn",
        actions: list[tuple[str, Callable[[], None]]] | None = None,
    ) -> None:
        self.setProperty("tone", tone)
        self.style().unpolish(self)
        self.style().polish(self)
        self._msg_lbl.setText(text)
        self._msg_lbl.setToolTip(text)
        while self._action_lay.count():
            child = self._action_lay.takeAt(0)
            w = child.widget()
            if w is not None:
                w.deleteLater()
        for label, cb in actions or ():
            btn = QPushButton(label, self._action_host)
            btn.setProperty("variant", "subtle")
            btn.setProperty("compact", "true")
            btn.clicked.connect(cb)
            self._action_lay.addWidget(btn)
        focus_safe_set_visible(self, True)

    def clear_notice(self) -> None:
        focus_safe_set_visible(self, False, fallback_focus=self.parentWidget())


class DirectoryPagerBar(QFrame):
    """Compact explicit pagination footer for 200+ item directories and tables."""

    prev_clicked = Signal()
    next_clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("DirPagerBar")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(8, 5, 8, 5)
        lay.setSpacing(6)

        self._btn_prev = QPushButton("‹", self)
        self._btn_prev.setProperty("compact", "true")
        self._btn_prev.setFixedWidth(28)
        self._btn_prev.setToolTip("上一页")
        self._btn_prev.clicked.connect(self.prev_clicked.emit)
        lay.addWidget(self._btn_prev)

        self._info_lbl = plain_label("第 1 页", object_name="Muted")
        self._info_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self._info_lbl, 1)

        self._btn_next = QPushButton("›", self)
        self._btn_next.setProperty("compact", "true")
        self._btn_next.setFixedWidth(28)
        self._btn_next.setToolTip("下一页")
        self._btn_next.clicked.connect(self.next_clicked.emit)
        lay.addWidget(self._btn_next)

    def set_state(
        self,
        *,
        info_text: str,
        can_prev: bool,
        can_next: bool,
    ) -> None:
        self._info_lbl.setText(info_text)
        self._btn_prev.setEnabled(can_prev)
        self._btn_next.setEnabled(can_next)


class DirBatchBar(QFrame):
    """Compact ID-anchored bulk organize bar for Collaboration, Native, and Sessions views.

    Dedicates a full-width top summary line so cross-page selection counts
    (`已选 N · 本页 X · 他页 Y`) remain 100% visible without elision even at 980x620.
    """

    select_page_clicked = Signal()
    clear_selection_clicked = Signal()
    join_clicked = Signal()
    move_clicked = Signal()
    remove_clicked = Signal()
    done_clicked = Signal()

    def __init__(
        self,
        *,
        tone: Literal["default", "native"] = "default",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("DirBatchBar")
        self.setProperty("tone", tone)

        root = QVBoxLayout(self)
        root.setContentsMargins(8, 6, 8, 6)
        root.setSpacing(5)

        self._count_lbl = plain_label("已选 0 项", object_name="DirBatchCount")
        self._count_lbl.setProperty("cross_page", "false")
        self._count_lbl.setWordWrap(True)
        root.addWidget(self._count_lbl)

        row1 = QHBoxLayout()
        row1.setSpacing(4)
        self._btn_select_page = QPushButton("全选本页", self)
        self._btn_select_page.setProperty("variant", "ghost")
        self._btn_select_page.setProperty("compact", "true")
        self._btn_select_page.setToolTip("全选当前页所有条目")
        self._btn_select_page.clicked.connect(self.select_page_clicked.emit)
        row1.addWidget(self._btn_select_page, 1)

        self._btn_clear = QPushButton("清空", self)
        self._btn_clear.setProperty("variant", "ghost")
        self._btn_clear.setProperty("compact", "true")
        self._btn_clear.clicked.connect(self.clear_selection_clicked.emit)
        row1.addWidget(self._btn_clear, 1)

        self._btn_done = QPushButton("完成", self)
        self._btn_done.setProperty("compact", "true")
        self._btn_done.clicked.connect(self.done_clicked.emit)
        row1.addWidget(self._btn_done, 1)
        root.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(4)
        self._btn_join = QPushButton("加入…", self)
        self._btn_join.setProperty("variant", "primary")
        self._btn_join.setProperty("compact", "true")
        self._btn_join.setToolTip("将所选对象加入项目（支持新建项目并加入）")
        self._btn_join.clicked.connect(self.join_clicked.emit)
        row2.addWidget(self._btn_join, 1)

        self._btn_move = QPushButton("移至…", self)
        self._btn_move.setProperty("variant", "subtle")
        self._btn_move.setProperty("compact", "true")
        self._btn_move.clicked.connect(self.move_clicked.emit)
        row2.addWidget(self._btn_move, 1)

        self._btn_remove = QPushButton("移出", self)
        self._btn_remove.setProperty("variant", "danger")
        self._btn_remove.setProperty("compact", "true")
        self._btn_remove.clicked.connect(self.remove_clicked.emit)
        row2.addWidget(self._btn_remove, 1)
        root.addLayout(row2)

        self.setVisible(False)

    def update_state(
        self,
        *,
        total_selected: int,
        in_page_selected: int,
        in_single_project: bool,
        project_name: str = "",
    ) -> None:
        other_cnt = max(0, total_selected - in_page_selected)
        is_cross = other_cnt > 0
        if is_cross:
            count_text = (
                f"已选 {total_selected} · 本页 {in_page_selected} · 他页 {other_cnt}"
            )
            tip = (
                f"当前共选中 {total_selected} 项（本页 {in_page_selected} 项，"
                f"其他分页 {other_cnt} 项），批量操作将同时作用于全部已选项。"
            )
        else:
            count_text = f"已选 {total_selected} 项"
            tip = count_text
        self._count_lbl.setText(count_text)
        self._count_lbl.setToolTip(tip)
        self._count_lbl.setProperty("cross_page", "true" if is_cross else "false")
        self._count_lbl.style().unpolish(self._count_lbl)
        self._count_lbl.style().polish(self._count_lbl)
        has_sel = total_selected > 0
        self._btn_join.setEnabled(has_sel)
        self._btn_move.setVisible(in_single_project)
        self._btn_move.setEnabled(has_sel and in_single_project)
        self._btn_remove.setVisible(in_single_project)
        self._btn_remove.setEnabled(has_sel and in_single_project)
        if in_single_project and project_name:
            self._btn_move.setToolTip(
                f"从「{project_name}」移至其他项目，并保留其他项目归属"
            )
            self._btn_remove.setToolTip(f"仅移出「{project_name}」，保留其他项目归属")


class BatchCheckClickCoordinator(QObject):
    """Guarantee a single left-click on either check indicator or text area flips checkbox state once."""

    def __init__(self, viewport: QWidget, parent: QObject | None = None) -> None:
        super().__init__(parent or viewport)
        self._indicator_toggled = False
        self._in_click_toggle = False
        viewport.installEventFilter(self)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if (
            event.type()
            in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick)
            and isinstance(event, QMouseEvent)
            and event.button() == Qt.MouseButton.LeftButton
        ):
            self._indicator_toggled = False
        return False

    def mark_item_changed(self) -> None:
        if not self._in_click_toggle:
            self._indicator_toggled = True

    def toggle_on_click(self, toggle_fn: Callable[[], None]) -> None:
        if self._indicator_toggled:
            self._indicator_toggled = False
            return
        self._in_click_toggle = True
        try:
            toggle_fn()
        finally:
            self._in_click_toggle = False
