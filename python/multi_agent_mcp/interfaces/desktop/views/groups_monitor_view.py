"""StarLink V2 CollaborationSpace: single-nav left chat directory, wide PlainText reading stage,
explicit cursor pagination with real page numbers, four-state reading continuity, and on-demand right inspector drawer."""

from __future__ import annotations

import base64
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PySide6.QtCore import QPoint, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from multi_agent_mcp.interfaces.desktop.api_client import (
    ApiClientError,
    DesktopApiClient,
    generate_operation_id,
)
from multi_agent_mcp.interfaces.desktop.dialogs.project_dialogs import (
    AssignToProjectDialog,
    ManageMembershipsDialog,
)
from multi_agent_mcp.interfaces.desktop.sse_worker import (
    AsyncTaskDispatcher,
    format_client_error,
)
from multi_agent_mcp.interfaces.desktop.theme import (
    ElidedLabel,
    format_ts_ms,
    plain_label,
)
from multi_agent_mcp.interfaces.desktop.views.collab_widgets import (
    AttachmentPreviewDialog,
    CollabInspectorDrawer,
    CollabMessageRow,
)
from multi_agent_mcp.interfaces.desktop.views.delivery_diagnostics import (
    validate_control_group_detail_members,
)
from multi_agent_mcp.interfaces.desktop.views.project_scope_picker import (
    BatchCheckClickCoordinator,
    DirBatchBar,
    DirectoryPagerBar,
    ProjectScopeNoticeBar,
    ProjectScopePicker,
)
from multi_agent_mcp.interfaces.desktop.views.project_state import (
    ProjectScope,
    ProjectsSnapshot,
    eligible_group_members_for_project,
    fetch_all_control_groups,
    format_project_hint,
    parse_project_refs,
)
from multi_agent_mcp.interfaces.desktop.views.reader_primitives import (
    READING_MAX_WIDTH_PX,
    BoundaryStateCard,
    ExplicitPagerBar,
    FloatingOverlayPositioner,
    ResponsiveDrawerShell,
    ScrollPositionTracker,
    focus_safe_set_visible,
    format_short_ts_ms,
)
from multi_agent_mcp.interfaces.desktop.views.session_presentation import (
    compact_session_status,
    fetch_all_sessions,
    format_lifecycle_status,
)

_DIRECTORY_PAGE_SIZE = 50
_INCREMENTAL_FETCH_BATCH = 50


class GroupsMonitorView(QWidget):
    """V2 CollaborationSpace — strictly read-only Control-Plane chat observation with zero dual-nav."""

    return_to_workbench_requested = Signal()
    open_native_conversation_requested = Signal(
        str, str
    )  # (session_id, source_chat_id)

    def __init__(
        self,
        *,
        api: DesktopApiClient,
        dispatcher: AsyncTaskDispatcher,
        capabilities: dict[str, bool],
        on_return_to_workbench: Callable[[], None] | None = None,
        on_open_native_conversation: Callable[[str, str], None] | None = None,
        on_project_scope_changed: Callable[[ProjectScope], None] | None = None,
        on_create_project_requested: Callable[[], None] | None = None,
        on_manage_projects_requested: Callable[[], None] | None = None,
        on_projects_mutated: Callable[[str | None], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._api = api
        self._dispatcher = dispatcher
        self._caps = capabilities
        self._can_observe_direct = bool(capabilities.get("can_observe_direct_chats"))
        self._can_operate = bool(capabilities.get("can_operate_runtime"))
        self._can_inspect_private = bool(
            capabilities.get("can_inspect_private_history")
        )
        self._can_manage_projects = bool(capabilities.get("can_manage_projects"))
        self._on_project_scope_changed = on_project_scope_changed
        self._on_create_project_requested = on_create_project_requested
        self._on_manage_projects_requested = on_manage_projects_requested
        self._on_projects_mutated = on_projects_mutated

        if on_return_to_workbench is not None:
            self.return_to_workbench_requested.connect(on_return_to_workbench)
        if on_open_native_conversation is not None:
            self.open_native_conversation_requested.connect(on_open_native_conversation)

        # Directory & project scope state (full cursor traversal via before_id -> client pagination)
        self._has_loaded_once: bool = False
        self._groups: list[dict[str, Any]] = []
        self._dir_page_index: int = 0
        self._chat_kind_filter: str = "all" if self._can_observe_direct else "group"
        self._unread_chats: set[str] = set()
        self._project_scope: ProjectScope = ProjectScope.all_items()
        self._projects_snapshot: ProjectsSnapshot = ProjectsSnapshot()
        self._batch_mode: bool = False
        self._selected_chat_ids: set[str] = set()
        self._external_notice_active: bool = False

        self._dir_search_timer = QTimer(self)
        self._dir_search_timer.setSingleShot(True)
        self._dir_search_timer.setInterval(250)
        self._dir_search_timer.timeout.connect(self._on_dir_filter_changed)

        # Active chat & timeline state
        self._active_chat_id: str | None = None
        self._active_detail: dict[str, Any] | None = None
        self._inspected_sessions: tuple[str, frozenset[str]] | None = None
        self._messages: list[dict[str, Any]] = []
        self._row_widgets: dict[str, CollabMessageRow] = {}
        self._has_more_before: bool = False
        self._has_more_after: bool = False
        self._total_count: int = 0
        self._page_size: int = 30
        self._is_latest_page: bool = True
        self._page_start_idx: int = 0
        self._page_end_idx: int = 0
        self._current_page_num: int = 1
        self._page_num_known: bool = True
        self._latest_known_message_id: str | None = None
        self._pending_new_count: int = 0

        # Active message search/filter state
        self._active_keyword: str = ""
        self._active_sender_name: str = ""
        self._matched_rows: list[CollabMessageRow] = []
        self._match_cursor: int = -1

        # Async sequence guards (prevent stale callback overwrites across chat switches & pages)
        self._list_seq: int = 0
        self._detail_seq: int = 0
        self._msg_seq: int = 0
        self._incr_seq: int = 0

        # Pending scroll restore after deep-link return
        self._pending_restore_scroll: int | None = None

        # === Build Left Directory Pane ===
        self._dir_pane = self._build_directory_pane()

        # === Build Center Reading Stage ===
        self._reading_stage = self._build_reading_stage()

        # === Build Right On-Demand Inspector Drawer ===
        self._drawer = CollabInspectorDrawer(
            can_operate_runtime=self._can_operate,
            can_inspect_private_history=self._can_inspect_private,
            can_manage_projects=self._can_manage_projects,
            parent=self,
        )
        self._drawer.close_requested.connect(lambda: self._shell.set_drawer_open(False))
        self._drawer.open_native_requested.connect(self._on_member_open_native)
        self._drawer.transfer_owner_requested.connect(self._emergency_transfer_owner)
        self._drawer.reset_wakeup_requested.connect(self._reset_wakeup_guard)
        self._drawer.dissolve_group_requested.connect(self._emergency_dissolve)
        self._drawer.manage_projects_requested.connect(
            self._open_manage_projects_for_active
        )
        self._drawer.join_group_with_members_requested.connect(
            self._open_join_active_group_with_members
        )

        # === Compose Responsive 3-Region Shell ===
        self._shell = ResponsiveDrawerShell(
            directory_pane=self._dir_pane,
            reading_stage=self._reading_stage,
            inspector_drawer=self._drawer,
            parent=self,
        )
        self._shell.set_focus_fallbacks(
            directory_fallback=self._btn_fallback_return,
            drawer_fallback=self._btn_drawer,
        )
        self._shell.directory_toggled.connect(self._on_directory_toggled)
        self._shell.drawer_toggled.connect(self._on_drawer_toggled)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self._shell, 1)

        # Keyboard shortcuts scoped to this view
        sc_find = QShortcut(QKeySequence("Ctrl+F"), self)
        sc_find.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        sc_find.activated.connect(self._open_search_bar)

        sc_esc = QShortcut(QKeySequence("Escape"), self)
        sc_esc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        sc_esc.activated.connect(self._handle_escape)

        sc_prev = QShortcut(QKeySequence("Alt+Left"), self)
        sc_prev.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        sc_prev.activated.connect(self._go_prev_page)

        sc_next = QShortcut(QKeySequence("Alt+Right"), self)
        sc_next.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        sc_next.activated.connect(self._go_next_page)

        self._render_empty_stage(
            "请选择左侧会话开始观测",
            "只读观测工作区内的协作会话；本控制台不替代成员发言，也不推进任何成员的已读水位。",
        )

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------

    def _build_directory_pane(self) -> QFrame:
        pane = QFrame(self)
        pane.setObjectName("DirPane")
        lay = QVBoxLayout(pane)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        ret_bar = QFrame()
        ret_bar.setObjectName("DirReturnBar")
        rb = QHBoxLayout(ret_bar)
        rb.setContentsMargins(10, 8, 10, 8)
        rb.setSpacing(6)

        self._btn_return_wb = QPushButton("← 返回工作台")
        self._btn_return_wb.setObjectName("BtnReturn")
        self._btn_return_wb.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_return_wb.setToolTip("返回工作台管理视图 (Alt+Home)")
        self._btn_return_wb.clicked.connect(self.return_to_workbench_requested.emit)
        rb.addWidget(self._btn_return_wb)

        self._urgent_badge = plain_label("", object_name="UrgentBadge")
        self._urgent_badge.setVisible(False)
        rb.addWidget(self._urgent_badge)

        rb.addStretch(1)

        btn_ref = QPushButton("刷新")
        btn_ref.setProperty("variant", "ghost")
        btn_ref.setProperty("compact", "true")
        btn_ref.setToolTip("刷新会话目录")
        btn_ref.clicked.connect(self.refresh_all)
        rb.addWidget(btn_ref)
        lay.addWidget(ret_bar)

        body = QWidget()
        bl = QVBoxLayout(body)
        bl.setContentsMargins(10, 10, 10, 10)
        bl.setSpacing(8)

        title_row = QHBoxLayout()
        title_row.setSpacing(6)
        title_row.addWidget(
            plain_label(
                "协作观测" if self._can_observe_direct else "群聊观测",
                object_name="SectionTitle",
            )
        )
        title_row.addStretch(1)
        self._dir_count_lbl = plain_label("", object_name="Muted")
        title_row.addWidget(self._dir_count_lbl)
        self._btn_batch_mode = QPushButton("整理", body)
        self._btn_batch_mode.setProperty("variant", "ghost")
        self._btn_batch_mode.setProperty("compact", "true")
        self._btn_batch_mode.setToolTip("批量勾选会话进行项目分组整理")
        self._btn_batch_mode.clicked.connect(self._toggle_batch_mode)
        title_row.addWidget(self._btn_batch_mode)
        self._btn_batch_mode.setVisible(self._can_manage_projects)
        bl.addLayout(title_row)

        self._project_picker = ProjectScopePicker(
            count_kind="chat",
            can_manage_projects=self._can_manage_projects,
            parent=body,
        )
        self._project_picker.scope_changed.connect(self._emit_project_scope_change)
        self._project_picker.create_project_requested.connect(self._emit_create_project)
        self._project_picker.manage_projects_requested.connect(
            self._emit_manage_projects
        )
        bl.addWidget(self._project_picker)
        self._project_picker.setVisible(self._can_manage_projects)

        if not self._can_observe_direct:
            bl.addWidget(
                plain_label(
                    "单聊隐私模式已启用：仅展示群聊，单聊不可见。",
                    object_name="Muted",
                    word_wrap=True,
                )
            )

        self._search_edit = QLineEdit(body)
        self._search_edit.setPlaceholderText(
            "搜索聊天名称、描述、成员或 ID..."
            if self._can_observe_direct
            else "搜索群名称、描述、成员或 ID..."
        )
        self._search_edit.setClearButtonEnabled(True)
        self._search_edit.textChanged.connect(lambda _t: self._dir_search_timer.start())
        self._search_edit.returnPressed.connect(self._on_dir_filter_changed)
        bl.addWidget(self._search_edit)

        self._kind_seg_row = QWidget(body)
        ks_lay = QHBoxLayout(self._kind_seg_row)
        ks_lay.setContentsMargins(0, 0, 0, 0)
        ks_lay.setSpacing(4)
        self._kind_buttons: dict[str, QPushButton] = {}
        for k_val, k_lbl in (("all", "全部"), ("group", "群聊"), ("direct", "单聊")):
            b = QPushButton(k_lbl, self._kind_seg_row)
            b.setProperty("variant", "seg")
            b.setProperty(
                "selected", "true" if k_val == self._chat_kind_filter else "false"
            )
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _c=False, kv=k_val: self.set_chat_kind_filter(kv))
            ks_lay.addWidget(b, 1)
            self._kind_buttons[k_val] = b
        bl.addWidget(self._kind_seg_row)
        self._kind_seg_row.setVisible(self._can_observe_direct)

        self._status_combo = QComboBox(body)
        self._status_combo.addItem("全部状态", None)
        self._status_combo.addItem("活跃", "active")
        self._status_combo.addItem("已关闭", "closed")
        self._status_combo.currentIndexChanged.connect(
            lambda _i: self._on_dir_filter_changed()
        )
        bl.addWidget(self._status_combo)

        self._group_list = QListWidget(body)
        self._group_list.setWordWrap(True)
        self._group_list.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self._group_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self._group_list.currentRowChanged.connect(self._on_group_selected)
        self._group_list.itemChanged.connect(self._on_group_item_changed)
        self._group_list.itemClicked.connect(self._on_group_item_clicked)
        self._batch_click = BatchCheckClickCoordinator(
            self._group_list.viewport(), self
        )
        if self._can_manage_projects:
            self._group_list.setContextMenuPolicy(
                Qt.ContextMenuPolicy.CustomContextMenu
            )
            self._group_list.customContextMenuRequested.connect(
                self._show_group_context_menu
            )
        bl.addWidget(self._group_list, 1)

        self._dir_batch_bar = DirBatchBar(parent=body)
        self._dir_batch_bar.select_page_clicked.connect(self._select_current_dir_page)
        self._dir_batch_bar.clear_selection_clicked.connect(self._clear_batch_selection)
        self._dir_batch_bar.join_clicked.connect(self._batch_join_selected)
        self._dir_batch_bar.move_clicked.connect(self._batch_move_selected)
        self._dir_batch_bar.remove_clicked.connect(self._batch_remove_selected)
        self._dir_batch_bar.done_clicked.connect(lambda: self.set_batch_mode(False))
        bl.addWidget(self._dir_batch_bar)

        self._dir_pager = DirectoryPagerBar(body)
        self._dir_pager.prev_clicked.connect(self._dir_prev_page)
        self._dir_pager.next_clicked.connect(self._dir_next_page)
        bl.addWidget(self._dir_pager)

        lay.addWidget(body, 1)
        return pane

    def _build_reading_stage(self) -> QFrame:
        stage = QFrame(self)
        stage.setObjectName("ReadingStage")
        lay = QVBoxLayout(stage)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        # Stage Header
        hdr = QFrame()
        hdr.setObjectName("StageHeader")
        hl = QVBoxLayout(hdr)
        hl.setContentsMargins(14, 9, 14, 9)
        hl.setSpacing(4)

        row1 = QHBoxLayout()
        row1.setSpacing(6)

        self._btn_toggle_dir = QPushButton("目录")
        self._btn_toggle_dir.setProperty("variant", "ghost")
        self._btn_toggle_dir.setProperty("compact", "true")
        self._btn_toggle_dir.setToolTip("收起或展开左侧会话目录")
        self._btn_toggle_dir.clicked.connect(lambda: self._shell.toggle_directory())
        row1.addWidget(self._btn_toggle_dir)

        self._btn_fallback_return = QPushButton("← 返回工作台")
        self._btn_fallback_return.setObjectName("BtnReturn")
        self._btn_fallback_return.setVisible(False)
        self._btn_fallback_return.clicked.connect(
            self.return_to_workbench_requested.emit
        )
        row1.addWidget(self._btn_fallback_return)

        self._kind_pill = plain_label("群聊", object_name="StatusPillInfo")
        self._kind_pill.setVisible(False)
        row1.addWidget(self._kind_pill)

        self._chat_title_lbl = ElidedLabel(
            "请选择左侧会话开始观测", object_name="PageTitle"
        )
        self._chat_title_lbl.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        self._chat_title_lbl.setMinimumWidth(100)
        row1.addWidget(self._chat_title_lbl, 1)

        self._cooldown_pill = plain_label("冷却中", object_name="StatusPillWarn")
        self._cooldown_pill.setVisible(False)
        row1.addWidget(self._cooldown_pill)

        row1.addWidget(plain_label("只读观测", object_name="StatusPillMuted"))

        self._btn_find = QPushButton("查找")
        self._btn_find.setProperty("compact", "true")
        self._btn_find.setToolTip("在当前会话中搜索消息 (Ctrl+F)")
        self._btn_find.clicked.connect(self._toggle_search_bar)
        row1.addWidget(self._btn_find)

        self._btn_refresh_msg = QPushButton("刷新")
        self._btn_refresh_msg.setProperty("compact", "true")
        self._btn_refresh_msg.setToolTip("重新加载当前会话详情与消息")
        self._btn_refresh_msg.clicked.connect(self._reload_active_group_latest)
        row1.addWidget(self._btn_refresh_msg)

        self._btn_drawer = QPushButton("成员与详情")
        self._btn_drawer.setProperty("variant", "subtle")
        self._btn_drawer.setProperty("compact", "true")
        self._btn_drawer.setToolTip("展开或收起右侧成员水位、邀请与治理抽屉")
        self._btn_drawer.clicked.connect(lambda: self._shell.toggle_drawer())
        row1.addWidget(self._btn_drawer)
        hl.addLayout(row1)

        self._chat_meta_lbl = ElidedLabel(
            "只读观测模式：不发言，不推进任何成员已读水位 (read_through_sequence)。",
            object_name="Muted",
        )
        hl.addWidget(self._chat_meta_lbl)
        lay.addWidget(hdr)

        self._scope_notice_bar = ProjectScopeNoticeBar(stage)
        lay.addWidget(self._scope_notice_bar)

        # Collapsible In-Chat Search Bar
        self._search_bar = QFrame()
        self._search_bar.setObjectName("SearchBarStrip")
        sb = QHBoxLayout(self._search_bar)
        sb.setContentsMargins(14, 7, 14, 7)
        sb.setSpacing(6)

        self._msg_keyword_edit = QLineEdit()
        self._msg_keyword_edit.setPlaceholderText("输入关键词按服务端检索并高亮...")
        self._msg_keyword_edit.returnPressed.connect(self._apply_message_search)
        sb.addWidget(self._msg_keyword_edit, 2)

        self._sender_filter_combo = QComboBox()
        self._sender_filter_combo.addItem("全部发送者", "")
        self._sender_filter_combo.setMinimumWidth(110)
        sb.addWidget(self._sender_filter_combo, 1)

        btn_do_find = QPushButton("检索")
        btn_do_find.setProperty("variant", "subtle")
        btn_do_find.setProperty("compact", "true")
        btn_do_find.clicked.connect(self._apply_message_search)
        sb.addWidget(btn_do_find)

        self._match_lbl = plain_label("", object_name="Muted")
        sb.addWidget(self._match_lbl)

        self._btn_match_prev = QPushButton("↑")
        self._btn_match_prev.setProperty("compact", "true")
        self._btn_match_prev.setFixedWidth(28)
        self._btn_match_prev.setEnabled(False)
        self._btn_match_prev.clicked.connect(lambda: self._step_match(-1))
        sb.addWidget(self._btn_match_prev)

        self._btn_match_next = QPushButton("↓")
        self._btn_match_next.setProperty("compact", "true")
        self._btn_match_next.setFixedWidth(28)
        self._btn_match_next.setEnabled(False)
        self._btn_match_next.clicked.connect(lambda: self._step_match(1))
        sb.addWidget(self._btn_match_next)

        btn_clear_find = QPushButton("清除")
        btn_clear_find.setProperty("compact", "true")
        btn_clear_find.clicked.connect(self._clear_message_search)
        sb.addWidget(btn_clear_find)

        btn_close_find = QPushButton("×")
        btn_close_find.setProperty("variant", "ghost")
        btn_close_find.setProperty("compact", "true")
        btn_close_find.setFixedWidth(28)
        btn_close_find.clicked.connect(self._close_search_bar)
        sb.addWidget(btn_close_find)

        self._search_bar.setVisible(False)
        lay.addWidget(self._search_bar)

        # Centered Wide Reading Scroll Area
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        outer_center = QWidget()
        oc_lay = QHBoxLayout(outer_center)
        oc_lay.setContentsMargins(16, 14, 16, 18)
        oc_lay.setSpacing(0)
        oc_lay.addStretch(1)

        self._reading_column = QWidget()
        self._reading_column.setMaximumWidth(READING_MAX_WIDTH_PX)
        self._reading_column.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        col_lay = QVBoxLayout(self._reading_column)
        col_lay.setContentsMargins(0, 0, 0, 0)
        col_lay.setSpacing(10)
        col_lay.setAlignment(Qt.AlignmentFlag.AlignTop)

        top_prev_row = QHBoxLayout()
        top_prev_row.addStretch(1)
        self._btn_top_prev = QPushButton("↑ 查看上一页更早消息")
        self._btn_top_prev.setProperty("variant", "subtle")
        self._btn_top_prev.setVisible(False)
        self._btn_top_prev.clicked.connect(self._go_prev_page)
        top_prev_row.addWidget(self._btn_top_prev)
        top_prev_row.addStretch(1)
        col_lay.addLayout(top_prev_row)

        self._msg_container = QWidget()
        self._msg_layout = QVBoxLayout(self._msg_container)
        self._msg_layout.setContentsMargins(0, 0, 0, 0)
        self._msg_layout.setSpacing(10)
        self._msg_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        col_lay.addWidget(self._msg_container)

        oc_lay.addWidget(self._reading_column, 10)
        oc_lay.addStretch(1)
        self._scroll.setWidget(outer_center)
        self._scroll.verticalScrollBar().valueChanged.connect(self._on_scroll_changed)
        lay.addWidget(self._scroll, 1)

        self._scroll_tracker = ScrollPositionTracker(self._scroll)

        # Floating Continuity Pill (inside scroll viewport)
        self._continuity_pill = QPushButton("", self._scroll.viewport())
        self._continuity_pill.setObjectName("ContinuityPill")
        self._continuity_pill.setCursor(Qt.CursorShape.PointingHandCursor)
        self._continuity_pill.setVisible(False)
        self._continuity_pill.clicked.connect(self._jump_to_latest)
        self._pill_pos = FloatingOverlayPositioner(
            self._scroll.viewport(), self._continuity_pill
        )

        # Bottom Explicit Cursor Pagination Bar
        self._pager = ExplicitPagerBar(page_sizes=(20, 30, 50), default_size=30)
        self._pager.prev_clicked.connect(self._go_prev_page)
        self._pager.next_clicked.connect(self._go_next_page)
        self._pager.latest_clicked.connect(self._jump_to_latest)
        self._pager.page_size_changed.connect(self._on_page_size_changed)
        lay.addWidget(self._pager)

        return stage

    # ------------------------------------------------------------------
    # Public Coordination API
    # ------------------------------------------------------------------

    @property
    def active_chat_id(self) -> str | None:
        return self._active_chat_id

    @property
    def shell(self) -> ResponsiveDrawerShell:
        return self._shell

    @property
    def inspector_drawer(self) -> CollabInspectorDrawer:
        return self._drawer

    @property
    def project_picker(self) -> ProjectScopePicker:
        return self._project_picker

    @property
    def project_scope(self) -> ProjectScope:
        return self._project_scope

    @property
    def batch_mode(self) -> bool:
        return self._batch_mode

    @property
    def selected_chat_ids(self) -> set[str]:
        return set(self._selected_chat_ids)

    def set_project_context(
        self,
        scope: ProjectScope,
        snapshot: ProjectsSnapshot,
        *,
        refresh: bool = True,
        notice: str | None = None,
    ) -> None:
        previous = self._project_scope
        scope_changed = scope != previous
        removed = (
            previous.kind == "project" and snapshot.by_id(previous.project_id) is None
        )
        self._project_scope = scope
        self._projects_snapshot = snapshot
        self._project_picker.set_state(snapshot=snapshot, scope=scope)
        if scope_changed:
            self._dir_page_index = 0
            self._selected_chat_ids.clear()
            self._sync_batch_bar()
        if notice:
            self._external_notice_active = True
            self._scope_notice_bar.show_notice(notice, tone="info")
        elif scope_changed:
            self._external_notice_active = False
            self._scope_notice_bar.clear_notice()

        if scope_changed and not removed:
            # A project is a new destination. Do not carry a different project's
            # filters, selection or outstanding requests into its directory.
            self.set_batch_mode(False)
            with QSignalBlocker(self._status_combo), QSignalBlocker(self._search_edit):
                self._status_combo.setCurrentIndex(0)
                self._search_edit.clear()
            self._set_kind_selection("all" if self._can_observe_direct else "group")
            self._begin_directory_navigation(refresh=refresh)
            return

        if refresh and (self._has_loaded_once or self.isVisible()):
            if not self._has_loaded_once:
                self.refresh_all()
            else:
                self._fetch_directory(silent=True)
                if self._active_chat_id:
                    self._refresh_detail_only(self._active_chat_id)
        else:
            self._rebuild_directory_items(preserve_id=self._active_chat_id)
            self._update_out_of_scope_notice()

    def _emit_project_scope_change(self, scope: ProjectScope) -> None:
        if self._on_project_scope_changed is not None:
            self._on_project_scope_changed(scope)
        else:
            self.set_project_context(scope, self._projects_snapshot, refresh=True)

    def _emit_create_project(self) -> None:
        if self._on_create_project_requested is not None:
            self._on_create_project_requested()

    def _emit_manage_projects(self) -> None:
        if self._on_manage_projects_requested is not None:
            self._on_manage_projects_requested()

    def _notify_projects_mutated(self, switch_to_project_id: str | None = None) -> None:
        if self._on_projects_mutated is not None:
            self._on_projects_mutated(switch_to_project_id)
        else:
            self._fetch_directory(silent=True)
            if self._active_chat_id:
                self._refresh_detail_only(self._active_chat_id)

    def _on_dir_filter_changed(self) -> None:
        self._begin_directory_navigation(refresh=True)

    def _begin_directory_navigation(self, *, refresh: bool) -> None:
        self._dir_search_timer.stop()
        self._list_seq += 1
        self._dir_page_index = 0
        self._groups = []
        self._rebuild_directory_items(preserve_id=None)
        self._dir_count_lbl.setText("…")
        if not self._batch_mode:
            self._reset_active_chat()
            self._chat_title_lbl.setText("正在加载会话…")
            self._render_empty_stage("正在加载会话…", "")
        if refresh:
            self.refresh_all()

    def set_urgent_badge(self, approval_count: int, interaction_count: int) -> None:
        total = max(0, approval_count) + max(0, interaction_count)
        if total > 0:
            self._urgent_badge.setText(str(total))
            self._urgent_badge.setToolTip(
                f"工作台待处理：审批 {approval_count} 条 · 运行交互 {interaction_count} 条"
            )
            self._urgent_badge.setVisible(True)
            self._btn_fallback_return.setText(f"← 工作台 ({total})")
        else:
            self._urgent_badge.setVisible(False)
            self._btn_fallback_return.setText("← 返回工作台")

    def set_chat_kind_filter(self, kind: str) -> None:
        if not self._can_observe_direct:
            kind = "group"
        if kind not in {"all", "group", "direct"}:
            return
        self._set_kind_selection(kind)
        self._on_dir_filter_changed()

    def _set_kind_selection(self, kind: str) -> None:
        self._chat_kind_filter = kind
        for k_val, btn in self._kind_buttons.items():
            btn.setProperty("selected", "true" if k_val == kind else "false")
            btn.style().unpolish(btn)
            btn.style().polish(btn)

    def on_activated(self) -> None:
        """Called when MainWindow switches into CollaborationSpace.

        Preserves current chat, historical page, and scroll position when already loaded;
        only performs a silent directory re-verification + incremental new-message check.
        """
        if not self._has_loaded_once or self._active_chat_id is None:
            self.refresh_all()
            return
        self._fetch_directory(silent=True)
        self._refresh_detail_only(self._active_chat_id)
        if self._latest_known_message_id:
            self._check_incremental_new_messages(self._active_chat_id)

    def capture_view_state(self) -> dict[str, Any]:
        return {
            "chat_id": self._active_chat_id,
            "scroll_value": self._scroll.verticalScrollBar().value(),
        }

    def restore_view_state(self, state: dict[str, Any] | None) -> bool:
        """Restore previously viewed chat and scroll position; returns False if chat is no longer available."""
        if not state:
            return False
        target_cid = state.get("chat_id")
        scroll_val = state.get("scroll_value")
        if not target_cid:
            return False
        if target_cid == self._active_chat_id and self._messages:
            if isinstance(scroll_val, int):
                self._scroll_tracker.set_value(scroll_val)
            self._fetch_directory(silent=True)
            self._refresh_detail_only(str(target_cid))
            if self._latest_known_message_id:
                self._check_incremental_new_messages(str(target_cid))
            return True
        idx = self._find_group_index(str(target_cid))
        if idx < 0:
            return False
        if isinstance(scroll_val, int):
            self._pending_restore_scroll = scroll_val
        if idx >= 0:
            self._dir_page_index = idx // _DIRECTORY_PAGE_SIZE
            self._rebuild_directory_items(preserve_id=str(target_cid))
            local_row = idx - self._dir_page_index * _DIRECTORY_PAGE_SIZE
            self._group_list.setCurrentRow(local_row)
            return True
        return False

    def clear_state(self) -> None:
        self._dir_search_timer.stop()
        self._has_loaded_once = False
        self._list_seq += 1
        self._detail_seq += 1
        self._msg_seq += 1
        self._incr_seq += 1
        self._scroll_tracker.cancel()
        self._groups = []
        self._dir_page_index = 0
        self._selected_chat_ids.clear()
        self.set_batch_mode(False)
        self._project_scope = ProjectScope.all_items()
        self._projects_snapshot = ProjectsSnapshot()
        self._project_picker.set_state(
            snapshot=self._projects_snapshot, scope=self._project_scope
        )
        self._external_notice_active = False
        self._scope_notice_bar.clear_notice()
        self._active_chat_id = None
        self._active_detail = None
        self._messages = []
        self._row_widgets.clear()
        self._unread_chats.clear()
        self._latest_known_message_id = None
        self._pending_new_count = 0
        self._hide_continuity_pill()
        self._group_list.clear()
        self._inspected_sessions = None
        self._drawer.clear_detail()
        self._render_empty_stage("连接已重置", "请刷新加载协作会话。")

    def refresh_all(self) -> None:
        self._has_loaded_once = True
        self._fetch_directory(silent=False)

    def handle_group_signal(self, chat_id: str) -> None:
        """Reconcile changes without treating a directory signal as a message."""
        self._fetch_directory(silent=True)
        if chat_id and self._active_chat_id and chat_id != self._active_chat_id:
            return

        if not self._active_chat_id:
            return
        self._refresh_detail_only(self._active_chat_id)
        if not self._latest_known_message_id:
            self._load_messages_page(
                self._active_chat_id,
                before_id=None,
                after_id=None,
                direction="latest",
                scroll_to_bottom=True,
            )
            return
        self._check_incremental_new_messages(self._active_chat_id)

    # ------------------------------------------------------------------
    # Directory Loading & Full Cursor Pagination (before_id -> next_before_id)
    # ------------------------------------------------------------------

    def _fetch_directory(self, *, silent: bool) -> None:
        self._list_seq += 1
        seq = self._list_seq
        kind_val = self._chat_kind_filter if self._can_observe_direct else "group"
        status_val = self._status_combo.currentData()
        keyword = self._search_edit.text().strip() or None
        scope_kwargs = self._project_scope.to_api_kwargs()

        def _work() -> list[dict[str, Any]]:
            return fetch_all_control_groups(
                self._api,
                chat_kind=kind_val,
                status=status_val,
                keyword=keyword,
                **scope_kwargs,
            )

        def _ok(groups: list[dict[str, Any]]) -> None:
            if seq != self._list_seq:
                return
            self._apply_groups_list(groups, silent=silent)

        def _err(exc: BaseException) -> None:
            if seq != self._list_seq:
                return
            if self._active_chat_id is None:
                self._dir_count_lbl.setText("—")
                self._chat_title_lbl.setText("会话列表加载失败")
                self._render_empty_stage(
                    "会话列表加载失败",
                    format_client_error(exc),
                    variant="error",
                    action_label="重试",
                    on_action=self.refresh_all,
                )
            elif not silent:
                self._chat_meta_lbl.setText(
                    f"加载会话列表失败：{format_client_error(exc)}"
                )

        self._dispatcher.submit(_work, on_success=_ok, on_error=_err)

    def _apply_groups_list(
        self,
        groups: list[dict[str, Any]],
        *,
        silent: bool = False,
    ) -> None:
        self._has_loaded_once = True
        if silent:
            previous = {
                item["chat"]["id"]: item.get("message_count") for item in self._groups
            }
            for item in groups:
                cid = item["chat"]["id"]
                prior_count = previous.get(cid)
                if (
                    cid != self._active_chat_id
                    and prior_count is not None
                    and item["message_count"] > prior_count
                ):
                    self._unread_chats.add(cid)
        self._groups = list(groups)
        default_kind = "all" if self._can_observe_direct else "group"
        if (
            self._batch_mode
            and self._selected_chat_ids
            and not self._search_edit.text().strip()
            and self._status_combo.currentData() is None
            and self._chat_kind_filter == default_kind
        ):
            valid_cids = {str(g["chat"]["id"]) for g in self._groups}
            self._selected_chat_ids &= valid_cids
        prev_id = self._active_chat_id
        prev_in_groups = bool(prev_id and self._find_group_index(prev_id) >= 0)
        self._rebuild_directory_items(preserve_id=prev_id)

        self._dir_count_lbl.setText(f"{len(self._groups)} 项")
        self._update_out_of_scope_notice()

        if prev_id is None:
            if not self._groups:
                self._handle_empty_directory()
            elif not self._batch_mode:
                self._group_list.setCurrentRow(0)
            return

        if silent:
            # A refresh may reorder the directory, move the selection to a
            # different page or remove a project link. It is not navigation.
            if not prev_in_groups:
                self._refresh_detail_only(prev_id)
            return

        if prev_in_groups:
            self._reload_active_group_latest()
        elif not self._batch_mode:
            if self._groups:
                self._group_list.setCurrentRow(0)
            else:
                self._handle_empty_directory()

    def _dir_total_pages(self) -> int:
        if not self._groups:
            return 1
        return (len(self._groups) + _DIRECTORY_PAGE_SIZE - 1) // _DIRECTORY_PAGE_SIZE

    def _current_dir_page_slice(self) -> list[dict[str, Any]]:
        total_pages = self._dir_total_pages()
        self._dir_page_index = max(0, min(self._dir_page_index, total_pages - 1))
        start = self._dir_page_index * _DIRECTORY_PAGE_SIZE
        end = min(len(self._groups), start + _DIRECTORY_PAGE_SIZE)
        return self._groups[start:end]

    def _rebuild_directory_items(self, *, preserve_id: str | None) -> int:
        total_pages = self._dir_total_pages()
        self._dir_page_index = max(0, min(self._dir_page_index, total_pages - 1))
        shown = self._current_dir_page_slice()
        restore_row = -1

        self._group_list.blockSignals(True)
        self._group_list.clear()
        for idx, g in enumerate(shown):
            item, cid = self._format_group_list_item(g)
            self._group_list.addItem(item)
            if preserve_id and cid == preserve_id:
                restore_row = idx
        if restore_row >= 0 and not self._batch_mode:
            self._group_list.setCurrentRow(restore_row)
        self._group_list.blockSignals(False)

        total = len(self._groups)
        if total == 0:
            info = "0 项"
        else:
            start = self._dir_page_index * _DIRECTORY_PAGE_SIZE + 1
            end = min(total, start + len(shown) - 1)
            info = (
                f"{start}–{end} / {total}（{self._dir_page_index + 1}/{total_pages}）"
            )
        self._dir_pager.set_state(
            info_text=info,
            can_prev=self._dir_page_index > 0,
            can_next=self._dir_page_index < total_pages - 1,
        )
        self._sync_batch_bar()
        return restore_row

    def _dir_prev_page(self) -> None:
        if self._dir_page_index > 0:
            self._dir_page_index -= 1
            self._rebuild_directory_items(preserve_id=self._active_chat_id)

    def _dir_next_page(self) -> None:
        if self._dir_page_index < self._dir_total_pages() - 1:
            self._dir_page_index += 1
            self._rebuild_directory_items(preserve_id=self._active_chat_id)

    def _find_group_index(self, chat_id: str) -> int:
        for idx, g in enumerate(self._groups):
            cid = str((g.get("chat") or {}).get("id") or "")
            if cid == chat_id:
                return idx
        return -1

    def _find_group_record(self, chat_id: str) -> dict[str, Any] | None:
        for g in self._groups:
            if str((g.get("chat") or {}).get("id") or "") == chat_id:
                return g
        return None

    def _format_group_list_item(self, g: dict[str, Any]) -> tuple[QListWidgetItem, str]:
        chat = g.get("chat") or {}
        cid = str(chat.get("id") or "")
        title = str(chat.get("name") or cid)
        is_direct = g.get("chat_kind") == "direct"
        kind_badge = "[单聊]" if is_direct else "[群聊]"
        m_cnt = int(g.get("member_count") or 0)
        inv_cnt = int(g.get("pending_invitation_count") or 0)
        msg_cnt = int(g.get("message_count") or 0)
        cool = " · 冷却中" if g.get("in_wakeup_cooldown") else ""
        status_tag = " · 已关闭" if g.get("status") == "closed" else ""
        inv_tag = f" · {inv_cnt} 个待处理邀请" if inv_cnt > 0 else ""
        unread_dot = "● " if cid in self._unread_chats else ""
        ts_short = format_short_ts_ms(g.get("last_message_at_ms"))
        ts_suffix = f"  {ts_short}" if ts_short else ""
        preview = str(g.get("last_message_preview") or "").replace("\n", " ").strip()
        if len(preview) > 42:
            preview = preview[:42] + "…"
        preview_line = f"\n{preview}" if preview else ""

        proj_refs = parse_project_refs(g, context=f"协作目录记录 ({cid})")
        proj_hint, proj_full_tip = format_project_hint(proj_refs, self._project_scope)
        proj_tag = f" · {proj_hint}" if proj_hint else ""
        if is_direct and g.get("participants"):
            parts = list(g.get("participants") or [])
            raw_names: list[str] = []
            for p in parts:
                sref = p.get("session")
                mref = p.get("member") or {}
                if isinstance(sref, dict) and sref.get("name"):
                    raw_names.append(str(sref["name"]))
                elif p.get("session_deleted"):
                    raw_names.append(f"{mref.get('name') or '会话'}[已删除]")
                else:
                    raw_names.append(str(mref.get("name") or p.get("principal") or "?"))
            same_names = len(raw_names) == 2 and raw_names[0] == raw_names[1]
            peer_labels: list[str] = []
            agent_labels: list[str] = []
            for p, base_nm in zip(parts, raw_names, strict=True):
                sref = p.get("session")
                if same_names and isinstance(sref, dict) and sref.get("id"):
                    tail = str(sref["id"])[-6:]
                    peer_labels.append(f"{base_nm} ({tail})")
                else:
                    peer_labels.append(base_nm)
                aref = p.get("agent")
                if isinstance(aref, dict) and aref.get("name"):
                    agent_labels.append(str(aref["name"]))
                elif p.get("session_deleted"):
                    agent_labels.append("已删除会话")
                else:
                    agent_labels.append("会话")
            disp_title = " ↔ ".join(peer_labels) if peer_labels else title
            agents_line = " · ".join(agent_labels)
            line = (
                f"{unread_dot}{kind_badge} {disp_title}{ts_suffix}\n"
                f"{agents_line} · {msg_cnt} 消息{proj_tag}{status_tag}{cool}{preview_line}"
            )
        else:
            line = (
                f"{unread_dot}{kind_badge} {title}{ts_suffix}\n"
                f"{m_cnt} 成员 · {msg_cnt} 消息{inv_tag}{proj_tag}{status_tag}{cool}{preview_line}"
            )

        item = QListWidgetItem(line)
        item.setToolTip(f"{title} ({cid})\n{proj_full_tip}")
        item.setData(Qt.ItemDataRole.UserRole, cid)
        if self._batch_mode:
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(
                Qt.CheckState.Checked
                if cid in self._selected_chat_ids
                else Qt.CheckState.Unchecked
            )
        return item, cid

    def _reset_active_chat(self) -> None:
        self._detail_seq += 1
        self._msg_seq += 1
        self._incr_seq += 1
        self._scroll_tracker.cancel()
        self._active_chat_id = None
        self._active_detail = None
        self._messages = []
        self._row_widgets.clear()
        self._has_more_before = False
        self._has_more_after = False
        self._total_count = 0
        self._page_start_idx = 0
        self._page_end_idx = 0
        self._current_page_num = 1
        self._is_latest_page = True
        self._latest_known_message_id = None
        self._pending_new_count = 0
        self._hide_continuity_pill()
        self._kind_pill.setVisible(False)
        self._cooldown_pill.setVisible(False)
        self._page_num_known = True
        self._pending_restore_scroll = None
        self._active_keyword = ""
        self._active_sender_name = ""
        with QSignalBlocker(self._sender_filter_combo):
            self._sender_filter_combo.clear()
            self._sender_filter_combo.addItem("全部发送者", "")
        self._msg_keyword_edit.clear()
        self._inspected_sessions = None
        self._drawer.clear_detail()
        self._btn_drawer.setText("成员与详情")
        self._chat_title_lbl.setToolTip("")
        self._chat_meta_lbl.clear()
        self._chat_meta_lbl.setToolTip("")
        if not self._external_notice_active:
            self._scope_notice_bar.clear_notice()
        self._update_pager_ui()

    def _handle_empty_directory(self) -> None:
        self._reset_active_chat()
        kind = {"group": "群聊", "direct": "单聊", "all": "聊天"}[
            self._chat_kind_filter
        ]
        title = f"没有符合条件的{kind}"
        self._chat_title_lbl.setText(title)
        self._render_empty_stage(title, "请切换项目或调整聊天类型、状态和搜索条件。")

    def _on_group_selected(self, row: int) -> None:
        if self._batch_mode:
            return
        item = self._group_list.item(row) if row >= 0 else None
        cid = str(item.data(Qt.ItemDataRole.UserRole) or "") if item else ""
        if not cid:
            self._handle_empty_directory()
            return
        if cid == self._active_chat_id:
            return
        self._external_notice_active = False
        self._reset_active_chat()
        self._active_chat_id = cid
        self._unread_chats.discard(cid)
        self._chat_title_lbl.setText("正在加载会话…")
        self._clear_msg_layout()
        self._reload_active_group_latest()

    def _reload_active_group_latest(self) -> None:
        cid = self._active_chat_id
        if not cid:
            return
        self._refresh_detail_only(cid)
        self._load_messages_page(
            cid,
            before_id=None,
            after_id=None,
            direction="latest",
            scroll_to_bottom=True,
        )

    def _refresh_detail_only(self, chat_id: str) -> None:
        self._detail_seq += 1
        seq = self._detail_seq

        def _work() -> dict[str, Any]:
            detail = self._api.get_control_group_detail(chat_id=chat_id)
            if not isinstance(detail, dict):
                raise RuntimeError(f"会话详情 ({chat_id}) 响应格式非法。")
            detail["projects"] = parse_project_refs(
                detail, context=f"会话详情 ({chat_id})"
            )
            validate_control_group_detail_members(
                detail, context=f"会话详情 ({chat_id})"
            )
            return detail

        def _ok(detail: dict[str, Any]) -> None:
            if seq != self._detail_seq or chat_id != self._active_chat_id:
                return
            self._active_detail = detail
            self._apply_detail_ui(detail)
            self._update_out_of_scope_notice()

        def _err(exc: BaseException) -> None:
            if seq != self._detail_seq or chat_id != self._active_chat_id:
                return
            if isinstance(exc, ApiClientError) and exc.status_code in {403, 404}:
                # Contract: out-of-scope or active chat failing re-authorization MUST be wiped immediately!
                self._active_chat_id = None
                self._active_detail = None
                self._messages = []
                self._row_widgets.clear()
                self._inspected_sessions = None
                self._drawer.clear_detail()
                self._cooldown_pill.setVisible(False)
                self._kind_pill.setVisible(False)
                self._chat_title_lbl.setText("会话已不可见或无权查看")
                self._chat_meta_lbl.setText(format_client_error(exc))
                self._update_pager_ui()
                self._render_empty_stage(
                    "原会话已不可见或已删除",
                    f"{format_client_error(exc)}\n旧内容已清空，请从左侧目录选择其他会话。",
                    variant="error",
                )
                return
            self._chat_meta_lbl.setText(f"加载详情失败：{format_client_error(exc)}")

        self._dispatcher.submit(_work, on_success=_ok, on_error=_err)

    def _apply_detail_ui(self, detail: dict[str, Any]) -> None:
        chat = detail.get("chat") or {}
        is_group = detail.get("chat_kind") != "direct"
        self._kind_pill.setText("群聊" if is_group else "单聊")
        self._kind_pill.setObjectName("StatusPillInfo" if is_group else "StatusPillOk")
        self._kind_pill.style().unpolish(self._kind_pill)
        self._kind_pill.style().polish(self._kind_pill)
        self._kind_pill.setVisible(True)

        cname = str(chat.get("name") or chat.get("id") or "")
        self._chat_title_lbl.setText(cname)
        self._chat_title_lbl.setToolTip(f"{cname} ({chat.get('id')})")

        status_zh = format_lifecycle_status(detail.get("status"))
        meta = (
            f"ID: {chat.get('id')} · 状态：{status_zh} · "
            f"序号：{detail.get('event_sequence')} · 只读观测（不推进已读水位）"
        )
        self._chat_meta_lbl.setText(meta)
        self._chat_meta_lbl.setToolTip(meta)

        ws = detail.get("wakeup_state") or {}
        in_cool = bool(ws.get("in_cooldown"))
        self._cooldown_pill.setVisible(in_cool)
        if in_cool:
            until_ms = ws.get("cooldown_until_ms")
            short_until = format_short_ts_ms(until_ms)
            self._cooldown_pill.setText(
                f"冷却中·{short_until}" if short_until else "冷却中"
            )
            self._cooldown_pill.setToolTip(
                f"唤醒冷却中，预计解除时间：{format_ts_ms(until_ms)}"
            )

        members = list(detail.get("members") or [])
        self._btn_drawer.setText(f"成员与详情 ({len(members)})")
        self._drawer.update_detail(detail)
        if self._shell.drawer_open:
            self._load_member_status()

        prev_sender = str(self._sender_filter_combo.currentData() or "")
        self._sender_filter_combo.blockSignals(True)
        self._sender_filter_combo.clear()
        self._sender_filter_combo.addItem("全部发送者", "")
        seen_names: set[str] = set()
        for m in members:
            mn = str((m.get("member") or {}).get("name") or "").strip()
            if mn and mn not in seen_names:
                seen_names.add(mn)
                self._sender_filter_combo.addItem(mn, mn)
        idx = self._sender_filter_combo.findData(prev_sender)
        self._sender_filter_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self._sender_filter_combo.blockSignals(False)

    def _load_messages_page(
        self,
        chat_id: str,
        *,
        before_id: str | None,
        after_id: str | None,
        direction: str,  # "latest" | "prev" | "next"
        scroll_to_bottom: bool,
    ) -> None:
        self._msg_seq += 1
        seq = self._msg_seq
        kw = self._active_keyword or None
        sender = self._active_sender_name or None
        limit = self._page_size
        prev_start = self._page_start_idx
        prev_end = self._page_end_idx
        prev_page = self._current_page_num
        was_page_num_known = self._page_num_known

        def _work() -> dict[str, Any]:
            return self._api.read_control_group_messages(
                chat_id=chat_id,
                before_message_id=before_id,
                after_message_id=after_id,
                sender_name=sender,
                keyword=kw,
                limit=limit,
            )

        def _ok(res: dict[str, Any]) -> None:
            if seq != self._msg_seq or chat_id != self._active_chat_id:
                return
            msgs = list(res.get("messages") or [])
            m_cnt = len(msgs)
            self._messages = msgs
            self._has_more_before = bool(res.get("has_more_before"))
            self._has_more_after = bool(res.get("has_more_after"))
            total = int(res.get("total_count") or m_cnt)
            self._total_count = total
            total_pages = max(1, (total + limit - 1) // limit) if total > 0 else 1

            # Compute exact 1-based range & real page number when provable; NEVER fabricate page numbers from a located slice!
            if m_cnt == 0 or total == 0:
                self._page_start_idx = 0
                self._page_end_idx = 0
                self._current_page_num = 1
                self._page_num_known = True
                self._is_latest_page = True
            elif direction == "latest" or not self._has_more_after:
                self._page_end_idx = total
                self._page_start_idx = max(1, total - m_cnt + 1)
                self._current_page_num = total_pages
                self._page_num_known = True
                self._is_latest_page = True
            elif not self._has_more_before:
                self._page_start_idx = 1
                self._page_end_idx = min(total, m_cnt)
                self._current_page_num = 1
                self._page_num_known = True
                self._is_latest_page = False
            elif not was_page_num_known:
                self._page_start_idx = 0
                self._page_end_idx = 0
                self._page_num_known = False
                self._is_latest_page = False
            elif direction == "prev":
                new_end = max(m_cnt, prev_start - 1) if prev_start > 1 else m_cnt
                new_start = max(1, new_end - m_cnt + 1)
                self._current_page_num = max(1, prev_page - 1)
                self._page_start_idx = new_start
                self._page_end_idx = min(total, new_end)
                self._page_num_known = True
                self._is_latest_page = False
            else:  # direction == "next"
                new_start = min(total, prev_end + 1) if prev_end > 0 else 1
                new_end = min(total, new_start + m_cnt - 1)
                self._page_start_idx = new_start
                self._page_end_idx = new_end
                self._current_page_num = min(total_pages, prev_page + 1)
                self._page_num_known = True
                self._is_latest_page = not self._has_more_after

            if self._is_latest_page and msgs:
                self._latest_known_message_id = str(msgs[-1].get("message_id") or "")
                self._pending_new_count = 0
                self._hide_continuity_pill()

            self._rebuild_message_rows()
            self._update_pager_ui()
            self._reapply_search_highlights()

            if self._pending_restore_scroll is not None:
                target_scroll = self._pending_restore_scroll
                self._pending_restore_scroll = None
                QTimer.singleShot(
                    0, lambda v=target_scroll: self._scroll_tracker.set_value(v)
                )
            elif scroll_to_bottom:
                self._scroll_tracker.scroll_to_bottom()
            else:
                self._scroll_tracker.scroll_to_top()

        def _err(exc: BaseException) -> None:
            if seq != self._msg_seq or chat_id != self._active_chat_id:
                return
            self._render_empty_stage(
                "消息加载失败",
                format_client_error(exc),
                variant="error",
                action_label="重试",
                on_action=self._reload_active_group_latest,
            )

        self._dispatcher.submit(_work, on_success=_ok, on_error=_err)

    # ------------------------------------------------------------------
    # Incremental Four-State Reading Continuity (Bounded Page + Complete Burst Fetch)
    # ------------------------------------------------------------------

    def _check_incremental_new_messages(self, chat_id: str) -> None:
        after_id = self._latest_known_message_id
        if not after_id:
            return
        self._incr_seq += 1
        seq = self._incr_seq
        kw = self._active_keyword or None
        sender = self._active_sender_name or None
        filter_snapshot = (self._active_keyword, self._active_sender_name)

        def _work() -> tuple[list[dict[str, Any]], int | None]:
            # Drain ALL merged burst messages via after_message_id so >50 arrivals never drop trailing items
            collected: list[dict[str, Any]] = []
            seen_ids: set[str] = {after_id}
            cursor_id = after_id
            latest_total: int | None = None
            while True:
                res = self._api.read_control_group_messages(
                    chat_id=chat_id,
                    after_message_id=cursor_id,
                    sender_name=sender,
                    keyword=kw,
                    limit=_INCREMENTAL_FETCH_BATCH,
                )
                if isinstance(res.get("total_count"), int):
                    latest_total = int(res["total_count"])
                batch = list(res.get("messages") or [])
                if not batch:
                    break
                added = 0
                next_cursor: str | None = None
                for msg in batch:
                    mid = str(msg.get("message_id") or "")
                    if mid:
                        next_cursor = mid
                        if mid not in seen_ids:
                            seen_ids.add(mid)
                            collected.append(msg)
                            added += 1
                if not res.get("has_more_after") or added == 0 or not next_cursor:
                    break
                cursor_id = next_cursor
            return collected, latest_total

        def _ok(pair: tuple[list[dict[str, Any]], int | None]) -> None:
            if (
                seq != self._incr_seq
                or chat_id != self._active_chat_id
                or filter_snapshot != (self._active_keyword, self._active_sender_name)
            ):
                return
            arrived, server_total = pair
            if not arrived:
                return

            existing_ids = {str(m.get("message_id") or "") for m in self._messages}
            truly_new = [
                m
                for m in arrived
                if str(m.get("message_id") or "")
                and str(m.get("message_id") or "") not in existing_ids
            ]
            if not truly_new:
                return

            self._latest_known_message_id = str(truly_new[-1].get("message_id") or "")
            if server_total is not None:
                self._total_count = max(server_total, self._total_count)
            else:
                self._total_count += len(truly_new)

            has_filter = bool(self._active_keyword or self._active_sender_name)
            is_latest = self._is_latest_page and not self._has_more_after

            if not is_latest or has_filter:
                # State C: Historical page or filtered view — strictly freeze timeline & raise verified pill!
                self._pending_new_count += len(truly_new)
                self._has_more_after = True
                self._show_continuity_pill()
                self._update_pager_ui()
                return

            near_bottom = self._scroll_tracker.is_near_bottom(48)
            if near_bottom:
                # State A: Near bottom on latest page — append bounded to `self._page_size` and follow settled bottom!
                self._append_bounded_rows(truly_new, mark_first_new=True)
                self._pending_new_count = 0
                self._hide_continuity_pill()
                self._page_end_idx = self._total_count
                self._page_start_idx = max(
                    1, self._total_count - len(self._messages) + 1
                )
                self._current_page_num = max(
                    1, (self._total_count + self._page_size - 1) // self._page_size
                )
                self._update_pager_ui()
                self._scroll_tracker.scroll_to_bottom()
            else:
                # State B: Scrolled up on latest page — freeze current bounded page & lock scroll; show verified pill!
                self._pending_new_count += len(truly_new)
                self._has_more_after = True
                self._show_continuity_pill()
                self._update_pager_ui()

        self._dispatcher.submit(_work, on_success=_ok)

    def _append_bounded_rows(
        self, new_msgs: list[dict[str, Any]], *, mark_first_new: bool
    ) -> None:
        if not self._messages and self._msg_layout.count() > 0:
            self._clear_msg_layout()
        for row in self._row_widgets.values():
            row.set_new_divider(False)

        for idx, msg in enumerate(new_msgs):
            mid = str(msg.get("message_id") or "")
            if mid and mid in self._row_widgets:
                continue
            self._messages.append(msg)
            row = self._create_message_row(
                msg, show_new_divider=(mark_first_new and idx == 0)
            )
            if mid:
                self._row_widgets[mid] = row
            self._msg_layout.addWidget(row)

        # Enforce `self._page_size` ceiling so single page never grows unboundedly on burst arrivals
        overflow = len(self._messages) - self._page_size
        if overflow > 0:
            self._scroll_tracker.cancel()
            trimmed = self._messages[:overflow]
            self._messages = self._messages[overflow:]
            for old_msg in trimmed:
                old_mid = str(old_msg.get("message_id") or "")
                old_row = self._row_widgets.pop(old_mid, None)
                if old_row is not None:
                    focus_safe_set_visible(old_row, False)
                    self._msg_layout.removeWidget(old_row)
                    old_row.deleteLater()
            self._has_more_before = True
            self._btn_top_prev.setVisible(True)

    def _rebuild_message_rows(self) -> None:
        self._clear_msg_layout()
        self._row_widgets.clear()
        self._btn_top_prev.setVisible(self._has_more_before)
        if not self._messages:
            if self._active_keyword or self._active_sender_name:
                self._render_empty_stage(
                    "未找到匹配消息",
                    "当前筛选条件下没有命中记录，请调整关键词或发送者筛选。",
                    action_label="清除筛选",
                    on_action=self._clear_message_search,
                )
            else:
                self._render_empty_stage(
                    "该会话暂无消息记录",
                    "当协作者在此会话中发送消息后，将以纯文本形式实时呈现在此。",
                )
            return

        for msg in self._messages:
            mid = str(msg.get("message_id") or "")
            row = self._create_message_row(msg, show_new_divider=False)
            if mid:
                self._row_widgets[mid] = row
            self._msg_layout.addWidget(row)

    def _create_message_row(
        self, msg: dict[str, Any], *, show_new_divider: bool
    ) -> CollabMessageRow:
        row = CollabMessageRow(
            msg, show_new_divider=show_new_divider, parent=self._msg_container
        )
        row.reply_clicked.connect(self._locate_reply_message)
        row.attachment_preview_requested.connect(self._preview_attachment)
        row.attachment_save_requested.connect(self._save_attachment)
        return row

    def _clear_msg_layout(self) -> None:
        self._matched_rows.clear()
        self._match_cursor = -1
        self._match_lbl.clear()
        self._btn_match_prev.setEnabled(False)
        self._btn_match_next.setEnabled(False)
        self._scroll_tracker.cancel()
        while self._msg_layout.count():
            child = self._msg_layout.takeAt(0)
            w = child.widget()
            if w is not None:
                focus_safe_set_visible(w, False)
                w.deleteLater()

    def _render_empty_stage(
        self,
        title: str,
        description: str,
        *,
        variant: str = "neutral",
        action_label: str | None = None,
        on_action: Callable[[], None] | None = None,
    ) -> None:
        self._clear_msg_layout()
        self._row_widgets.clear()
        self._btn_top_prev.setVisible(False)
        holder = QWidget(self._msg_container)
        hl = QHBoxLayout(holder)
        hl.setContentsMargins(0, 36, 0, 36)
        hl.addStretch(1)
        card = BoundaryStateCard(
            title=title,
            description=description,
            variant=variant,  # type: ignore[arg-type]
            action_label=action_label,
            on_action=on_action,
            parent=holder,
        )
        hl.addWidget(card)
        hl.addStretch(1)
        self._msg_layout.addWidget(holder)

    # ------------------------------------------------------------------
    # Pagination & Continuity Pill Handlers
    # ------------------------------------------------------------------

    def _go_prev_page(self) -> None:
        cid = self._active_chat_id
        if not cid or not self._messages or not self._has_more_before:
            return
        oldest_id = str(self._messages[0].get("message_id") or "")
        if not oldest_id:
            return
        self._load_messages_page(
            cid,
            before_id=oldest_id,
            after_id=None,
            direction="prev",
            scroll_to_bottom=False,
        )

    def _go_next_page(self) -> None:
        cid = self._active_chat_id
        if not cid or not self._messages or not self._has_more_after:
            return
        newest_id = str(self._messages[-1].get("message_id") or "")
        if not newest_id:
            return
        self._load_messages_page(
            cid,
            before_id=None,
            after_id=newest_id,
            direction="next",
            scroll_to_bottom=False,
        )

    def _jump_to_latest(self) -> None:
        cid = self._active_chat_id
        if not cid:
            return
        has_pending = self._pending_new_count > 0
        self._pending_new_count = 0
        self._hide_continuity_pill()
        if (
            self._is_latest_page
            and not self._has_more_after
            and not has_pending
            and not (self._active_keyword or self._active_sender_name)
        ):
            self._scroll_tracker.scroll_to_bottom()
            return
        self._load_messages_page(
            cid,
            before_id=None,
            after_id=None,
            direction="latest",
            scroll_to_bottom=True,
        )

    def _on_page_size_changed(self, new_size: int) -> None:
        self._page_size = max(1, min(200, new_size))
        if self._active_chat_id:
            self._load_messages_page(
                self._active_chat_id,
                before_id=None,
                after_id=None,
                direction="latest",
                scroll_to_bottom=True,
            )

    def _update_pager_ui(self) -> None:
        m_cnt = len(self._messages)
        total = max(self._total_count, m_cnt)
        if not self._active_chat_id or total == 0 or m_cnt == 0:
            self._pager.set_state(
                range_text="暂无消息",
                page_text="—",
                can_prev=False,
                can_next=False,
                can_latest=False,
            )
            return

        if self._page_num_known:
            total_pages = max(1, (total + self._page_size - 1) // self._page_size)
            cur_p = max(1, min(self._current_page_num, total_pages))
            start_i = max(1, self._page_start_idx or 1)
            end_i = min(total, self._page_end_idx or (start_i + m_cnt - 1))
            range_txt = f"第 {start_i}–{end_i} 条 / 共 {total} 条"
            page_txt = f"第 {cur_p} / {total_pages} 页"
        else:
            range_txt = f"定位窗口 {m_cnt} 条 / 共 {total} 条"
            page_txt = "定位视图"

        self._pager.set_state(
            range_text=range_txt,
            page_text=page_txt,
            can_prev=self._has_more_before,
            can_next=self._has_more_after,
            can_latest=(
                self._has_more_after
                or (not self._is_latest_page)
                or self._pending_new_count > 0
            ),
        )

    def _show_continuity_pill(self) -> None:
        if self._pending_new_count <= 0:
            self._hide_continuity_pill()
            return
        self._continuity_pill.setText(
            f"↓ {self._pending_new_count} 条新消息 · 跳至最新"
        )
        focus_safe_set_visible(self._continuity_pill, True)
        self._pill_pos.reposition()

    def _hide_continuity_pill(self) -> None:
        focus_safe_set_visible(
            self._continuity_pill, False, fallback_focus=self._scroll
        )

    def _on_scroll_changed(self, _value: int) -> None:
        if (
            self._pending_new_count > 0
            and self._is_latest_page
            and not self._has_more_after
            and self._scroll_tracker.is_near_bottom(24)
        ):
            self._pending_new_count = 0
            self._hide_continuity_pill()
            self._update_pager_ui()

    # ------------------------------------------------------------------
    # Search, Highlight & Reply Jump
    # ------------------------------------------------------------------

    def _open_search_bar(self) -> None:
        focus_safe_set_visible(self._search_bar, True)
        self._msg_keyword_edit.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self._msg_keyword_edit.selectAll()

    def _toggle_search_bar(self) -> None:
        if self._search_bar.isVisible():
            self._close_search_bar()
        else:
            self._open_search_bar()

    def _close_search_bar(self) -> None:
        focus_safe_set_visible(self._search_bar, False, fallback_focus=self._btn_find)
        if self._active_keyword or self._active_sender_name:
            self._clear_message_search()

    def _apply_message_search(self) -> None:
        self._active_keyword = self._msg_keyword_edit.text().strip()
        self._active_sender_name = str(self._sender_filter_combo.currentData() or "")
        if self._active_chat_id:
            self._load_messages_page(
                self._active_chat_id,
                before_id=None,
                after_id=None,
                direction="latest",
                scroll_to_bottom=False,
            )

    def _clear_message_search(self) -> None:
        self._msg_keyword_edit.clear()
        self._sender_filter_combo.setCurrentIndex(0)
        had_filter = bool(self._active_keyword or self._active_sender_name)
        self._active_keyword = ""
        self._active_sender_name = ""
        self._matched_rows = []
        self._match_cursor = -1
        self._match_lbl.setText("")
        self._btn_match_prev.setEnabled(False)
        self._btn_match_next.setEnabled(False)
        if had_filter and self._active_chat_id:
            self._load_messages_page(
                self._active_chat_id,
                before_id=None,
                after_id=None,
                direction="latest",
                scroll_to_bottom=True,
            )
        else:
            self._reapply_search_highlights()

    def _reapply_search_highlights(self) -> None:
        self._matched_rows = []
        self._match_cursor = -1
        total_hits = 0
        for row in self._row_widgets.values():
            hits = row.set_highlight(self._active_keyword)
            if hits > 0:
                self._matched_rows.append(row)
                total_hits += hits
        if self._active_keyword:
            self._match_lbl.setText(
                f"本页命中 {len(self._matched_rows)} 条（{total_hits} 处）"
            )
            has_matches = len(self._matched_rows) > 0
            self._btn_match_prev.setEnabled(has_matches)
            self._btn_match_next.setEnabled(has_matches)
            if has_matches:
                self._match_cursor = 0
        else:
            self._match_lbl.setText(
                f"按发送者筛选：共 {self._total_count} 条"
                if self._active_sender_name
                else ""
            )
            self._btn_match_prev.setEnabled(False)
            self._btn_match_next.setEnabled(False)

    def _step_match(self, delta: int) -> None:
        if not self._matched_rows:
            return
        self._match_cursor = (self._match_cursor + delta) % len(self._matched_rows)
        target = self._matched_rows[self._match_cursor]
        self._scroll_tracker.scroll_to_widget(target)
        target.flash_locate()
        self._match_lbl.setText(
            f"定位 {self._match_cursor + 1} / {len(self._matched_rows)} 条"
        )

    def _locate_reply_message(self, target_mid: str) -> None:
        """Locate a referenced message on the current page OR cross-page via read-only Control-Plane cursors.

        Algorithm (zero mutation of unread watermarks, never fabricates fake page numbers):
        1. If already rendered on current page -> scroll & highlight immediately.
        2. Otherwise probe `after_message_id=target_mid, limit=1` to find the immediate successor anchor;
           - if successor exists -> fetch `before_message_id=successor, limit=page_size`
           - if no successor -> fetch latest page (`limit=page_size`)
        3. Guarded by `_msg_seq`, active `chat_id`, and active filter snapshot so filter changes,
           page flips, or chat switches cancel stale locate results.
        """
        row = self._row_widgets.get(target_mid)
        if row is not None:
            self._scroll_tracker.scroll_to_widget(row)
            row.flash_locate()
            return

        cid = self._active_chat_id
        if not cid or not target_mid:
            return
        self._msg_seq += 1
        seq = self._msg_seq
        kw = self._active_keyword or None
        sender = self._active_sender_name or None
        filter_snapshot = (self._active_keyword, self._active_sender_name)
        limit = self._page_size

        def _work() -> dict[str, Any]:
            probe = self._api.read_control_group_messages(
                chat_id=cid,
                after_message_id=target_mid,
                sender_name=sender,
                keyword=kw,
                limit=1,
            )
            after_msgs = list(probe.get("messages") or [])
            if after_msgs:
                anchor_id = str(after_msgs[0].get("message_id") or "")
                if anchor_id:
                    return self._api.read_control_group_messages(
                        chat_id=cid,
                        before_message_id=anchor_id,
                        sender_name=sender,
                        keyword=kw,
                        limit=limit,
                    )
            return self._api.read_control_group_messages(
                chat_id=cid,
                sender_name=sender,
                keyword=kw,
                limit=limit,
            )

        def _ok(res: dict[str, Any]) -> None:
            if (
                seq != self._msg_seq
                or cid != self._active_chat_id
                or filter_snapshot != (self._active_keyword, self._active_sender_name)
            ):
                return
            msgs = list(res.get("messages") or [])
            if not any(str(m.get("message_id") or "") == target_mid for m in msgs):
                QMessageBox.information(
                    self,
                    "未找到原消息",
                    f"未能定位被引用的消息 ({target_mid})，可能不在当前筛选条件下或已不存在。",
                )
                return

            m_cnt = len(msgs)
            self._messages = msgs
            self._has_more_before = bool(res.get("has_more_before"))
            self._has_more_after = bool(res.get("has_more_after"))
            total = int(res.get("total_count") or m_cnt)
            self._total_count = total
            total_pages = max(1, (total + limit - 1) // limit) if total > 0 else 1

            # Only assign numeric page numbers when anchored to known boundary (earliest or latest);
            # middle located slices stay honestly labeled "定位视图" (never guess page numbers!).
            if not self._has_more_after:
                self._page_end_idx = total
                self._page_start_idx = max(1, total - m_cnt + 1)
                self._current_page_num = total_pages
                self._page_num_known = True
                self._is_latest_page = True
                if msgs:
                    self._latest_known_message_id = str(
                        msgs[-1].get("message_id") or ""
                    )
                    self._pending_new_count = 0
                    self._hide_continuity_pill()
            elif not self._has_more_before:
                self._page_start_idx = 1
                self._page_end_idx = min(total, m_cnt)
                self._current_page_num = 1
                self._page_num_known = True
                self._is_latest_page = False
            else:
                self._page_start_idx = 0
                self._page_end_idx = 0
                self._page_num_known = False
                self._is_latest_page = False

            self._rebuild_message_rows()
            self._update_pager_ui()
            self._reapply_search_highlights()

            target_row = self._row_widgets.get(target_mid)
            if target_row is not None:
                self._scroll_tracker.scroll_to_widget(target_row)
                target_row.flash_locate()

        def _err(exc: BaseException) -> None:
            if (
                seq != self._msg_seq
                or cid != self._active_chat_id
                or filter_snapshot != (self._active_keyword, self._active_sender_name)
            ):
                return
            QMessageBox.warning(self, "定位原消息失败", format_client_error(exc))

        self._dispatcher.submit(_work, on_success=_ok, on_error=_err)

    # ------------------------------------------------------------------
    # Attachments (Text Preview + Base64 Save) & Deep-Link / Governance
    # ------------------------------------------------------------------

    def _preview_attachment(self, message_id: str, attachment_id: str) -> None:
        cid = self._active_chat_id
        if not cid:
            return

        def _work() -> dict[str, Any]:
            return self._api.read_control_group_attachment(
                chat_id=cid,
                message_id=message_id,
                attachment_id=attachment_id,
                mode="text",
            )

        def _ok(res: dict[str, Any]) -> None:
            if cid != self._active_chat_id:
                return
            attachment = res["attachment"]
            dlg = AttachmentPreviewDialog(
                filename=attachment["filename"],
                mime_type=attachment["mime_type"],
                text_content=res["content_text"],
                on_save=lambda: self._save_attachment(
                    message_id, attachment_id, attachment["filename"]
                ),
                parent=self,
            )
            try:
                dlg.exec()
            finally:
                dlg.deleteLater()

        self._dispatcher.submit(
            _work,
            on_success=_ok,
            on_error=lambda e: QMessageBox.warning(
                self, "纯文本预览不可用", format_client_error(e)
            ),
        )

    def _save_attachment(
        self, message_id: str, attachment_id: str, filename: str
    ) -> None:
        cid = self._active_chat_id
        if not cid:
            return
        dest, _ = QFileDialog.getSaveFileName(self, "另存协作附件", filename)
        if not dest:
            return

        def _work() -> bytes:
            res = self._api.read_control_group_attachment(
                chat_id=cid,
                message_id=message_id,
                attachment_id=attachment_id,
                mode="base64",
            )
            return base64.b64decode(res["content_base64"], validate=True)

        def _ok(raw: bytes) -> None:
            Path(dest).write_bytes(raw)
            QMessageBox.information(self, "已保存", f"附件已保存到：\n{dest}")

        self._dispatcher.submit(
            _work,
            on_success=_ok,
            on_error=lambda e: QMessageBox.warning(
                self, "下载附件失败", format_client_error(e)
            ),
        )

    def _on_member_open_native(self, session_id: str) -> None:
        if session_id:
            self.open_native_conversation_requested.emit(
                session_id, self._active_chat_id or ""
            )

    def _on_directory_toggled(self, visible: bool) -> None:
        focus_safe_set_visible(
            self._btn_fallback_return,
            not visible,
            fallback_focus=self._btn_toggle_dir,
        )

    def _load_member_status(self) -> None:
        """Read a directory snapshot on opening or membership change, never once per member."""
        if (
            not self._active_chat_id
            or not self._active_detail
            or not self._caps.get("can_list_agents")
        ):
            return
        ids = frozenset(
            member["session"]["id"]
            for member in self._active_detail["members"]
            if member.get("session") and not member.get("session_deleted")
        )
        request = (self._active_chat_id, ids)
        if not ids or request == self._inspected_sessions:
            return
        self._inspected_sessions = request

        def _work() -> dict[str, str]:
            return {
                row["session"]["id"]: "  /  ".join(compact_session_status(row))
                for row in fetch_all_sessions(
                    self._api, active_only=False, project_scope="all"
                )
                if row["session"]["id"] in ids
            }

        def _ok(status: dict[str, str]) -> None:
            if (
                self._inspected_sessions is request
                and self._active_chat_id == request[0]
            ):
                self._drawer.show_session_status(status)

        self._dispatcher.submit(_work, on_success=_ok, on_error=lambda _: _ok({}))

    def _on_drawer_toggled(self, open_state: bool) -> None:
        self._inspected_sessions = None
        self._drawer.show_session_status({})
        if open_state:
            self._load_member_status()
        self._btn_drawer.setProperty("variant", "primary" if open_state else "subtle")
        self._btn_drawer.style().unpolish(self._btn_drawer)
        self._btn_drawer.style().polish(self._btn_drawer)

    def _handle_escape(self) -> None:
        if self._shell.drawer_open:
            self._shell.set_drawer_open(False)
            return
        if self._search_bar.isVisible():
            self._close_search_bar()
            return
        if self._batch_mode:
            self.set_batch_mode(False)

    # ------------------------------------------------------------------
    # Project Grouping: Batch Mode, Context Menu, Out-of-Scope Notice & Actions
    # ------------------------------------------------------------------

    def _toggle_batch_mode(self) -> None:
        self.set_batch_mode(not self._batch_mode)

    def set_batch_mode(self, enabled: bool) -> None:
        if not self._can_manage_projects:
            enabled = False
        if self._batch_mode == enabled:
            return
        self._batch_mode = enabled
        if not enabled:
            self._selected_chat_ids.clear()
        self._btn_batch_mode.setText("完成" if enabled else "整理")
        self._btn_batch_mode.setProperty("variant", "subtle" if enabled else "ghost")
        self._btn_batch_mode.style().unpolish(self._btn_batch_mode)
        self._btn_batch_mode.style().polish(self._btn_batch_mode)
        focus_safe_set_visible(
            self._dir_batch_bar, enabled, fallback_focus=self._btn_batch_mode
        )
        self._rebuild_directory_items(preserve_id=self._active_chat_id)

    def _on_group_item_changed(self, item: QListWidgetItem) -> None:
        if not self._batch_mode:
            return
        self._batch_click.mark_item_changed()
        cid = str(item.data(Qt.ItemDataRole.UserRole) or "")
        if not cid:
            return
        if item.checkState() == Qt.CheckState.Checked:
            self._selected_chat_ids.add(cid)
        else:
            self._selected_chat_ids.discard(cid)
        self._sync_batch_bar()

    def _on_group_item_clicked(self, item: QListWidgetItem) -> None:
        if not self._batch_mode:
            return
        cid = str(item.data(Qt.ItemDataRole.UserRole) or "")
        if not cid:
            return
        self._batch_click.toggle_on_click(
            lambda: item.setCheckState(
                Qt.CheckState.Unchecked
                if cid in self._selected_chat_ids
                else Qt.CheckState.Checked
            )
        )

    def _select_current_dir_page(self) -> None:
        if not self._batch_mode:
            return
        for g in self._current_dir_page_slice():
            cid = str((g.get("chat") or {}).get("id") or "")
            if cid:
                self._selected_chat_ids.add(cid)
        self._rebuild_directory_items(preserve_id=self._active_chat_id)

    def _clear_batch_selection(self) -> None:
        self._selected_chat_ids.clear()
        self._rebuild_directory_items(preserve_id=self._active_chat_id)

    def _sync_batch_bar(self) -> None:
        page_ids = {
            str((g.get("chat") or {}).get("id") or "")
            for g in self._current_dir_page_slice()
        }
        in_page = len(self._selected_chat_ids & page_ids)
        cur_proj = self._projects_snapshot.by_id(self._project_scope.project_id)
        self._dir_batch_bar.update_state(
            total_selected=len(self._selected_chat_ids),
            in_page_selected=in_page,
            in_single_project=(
                self._project_scope.kind == "project" and cur_proj is not None
            ),
            project_name=cur_proj.name if cur_proj else "",
        )

    def _update_out_of_scope_notice(self) -> None:
        if self._external_notice_active:
            return
        cid = self._active_chat_id
        if not cid or self._project_scope.kind == "all":
            self._scope_notice_bar.clear_notice()
            return

        # Determine membership using active_detail if loaded, else directory scan
        in_scope = False
        if self._active_detail is not None:
            proj_ids = {
                p["id"]
                for p in parse_project_refs(self._active_detail, context="会话详情")
            }
            if self._project_scope.kind == "unassigned":
                in_scope = len(proj_ids) == 0
            elif self._project_scope.kind == "project":
                in_scope = self._project_scope.project_id in proj_ids
        else:
            in_scope = self._find_group_index(cid) >= 0

        if in_scope:
            self._scope_notice_bar.clear_notice()
            return

        title = str(((self._active_detail or {}).get("chat") or {}).get("name") or cid)
        cur_proj = self._projects_snapshot.by_id(self._project_scope.project_id)
        scope_lbl = (
            "未分组"
            if self._project_scope.kind == "unassigned"
            else (cur_proj.name if cur_proj else str(self._project_scope.project_id))
        )
        actions: list[tuple[str, Callable[[], None]]] = [
            (
                "切回「全部」",
                lambda: self._emit_project_scope_change(ProjectScope.all_items()),
            )
        ]
        if self._can_manage_projects and cur_proj is not None:
            pid = cur_proj.id
            actions.append(
                (
                    f"加入「{cur_proj.name}」",
                    lambda target_pid=pid, target_cid=cid: (
                        self._quick_add_chat_to_project(target_cid, target_pid)
                    ),
                )
            )
        self._scope_notice_bar.show_notice(
            f"当前阅读的「{title}」不在「{scope_lbl}」范围内，阅读位置已保留。",
            tone="warn",
            actions=actions,
        )

    def _quick_add_chat_to_project(self, chat_id: str, project_id: str) -> None:
        op_id = generate_operation_id("op_prj_asg")
        self._dispatcher.submit(
            lambda: self._api.assign_control_projects(
                operation_id=op_id,
                add_project_ids=[project_id],
                chat_ids=[chat_id],
            ),
            on_success=lambda _r: self._notify_projects_mutated(None),
            on_error=lambda e: QMessageBox.warning(
                self, "加入项目失败", format_client_error(e)
            ),
        )

    def _show_group_context_menu(self, pos: QPoint) -> None:
        if not self._can_manage_projects:
            return
        item = self._group_list.itemAt(pos)
        if item is None:
            return
        cid = str(item.data(Qt.ItemDataRole.UserRole) or "")
        if not cid:
            return
        rec = self._find_group_record(cid)
        is_active_group = bool(
            rec and rec.get("chat_kind") != "direct" and rec.get("status") == "active"
        )
        menu = QMenu(self._group_list)

        act_join = QAction(
            "加入项目（可选群成员）…" if is_active_group else "加入项目…", menu
        )
        act_join.triggered.connect(
            lambda _c=False, c=cid: self._open_join_dialog_for_chats([c])
        )
        menu.addAction(act_join)

        act_manage = QAction("管理所属项目…", menu)
        act_manage.triggered.connect(
            lambda _c=False, c=cid: self._open_manage_projects_for_chat(c)
        )
        menu.addAction(act_manage)

        cur_proj = self._projects_snapshot.by_id(self._project_scope.project_id)
        if self._project_scope.kind == "project" and cur_proj is not None:
            menu.addSeparator()
            act_move = QAction(f"从「{cur_proj.name}」移至…", menu)
            act_move.triggered.connect(
                lambda _c=False, c=cid: self._open_move_dialog_for_chats([c])
            )
            menu.addAction(act_move)

            act_rem = QAction(f"移出「{cur_proj.name}」", menu)
            act_rem.triggered.connect(
                lambda _c=False, c=cid: self._remove_chats_from_current_project([c])
            )
            menu.addAction(act_rem)

        menu.exec(self._group_list.mapToGlobal(pos))

    def _open_manage_projects_for_active(self) -> None:
        if self._active_chat_id:
            self._open_manage_projects_for_chat(self._active_chat_id)

    def _open_join_active_group_with_members(self) -> None:
        if self._active_chat_id:
            self._open_join_dialog_for_chats([self._active_chat_id])

    def _open_manage_projects_for_chat(self, chat_id: str) -> None:
        if not self._can_manage_projects:
            return
        rec = (
            self._active_detail
            if self._active_detail
            and str((self._active_detail.get("chat") or {}).get("id") or "") == chat_id
            else self._find_group_record(chat_id)
        )
        if rec is None:
            return
        title = str((rec.get("chat") or {}).get("name") or chat_id)
        initial_ids = {
            p["id"] for p in parse_project_refs(rec, context=f"协作会话 ({chat_id})")
        }
        dlg = ManageMembershipsDialog(
            api=self._api,
            dispatcher=self._dispatcher,
            snapshot=self._projects_snapshot,
            target_kind="chat",
            target_id=chat_id,
            target_label=title,
            initial_project_ids=initial_ids,
            parent=self,
        )
        try:
            dlg.exec()
            if dlg.changed:
                self._notify_projects_mutated(None)
        finally:
            dlg.deleteLater()

    def _batch_join_selected(self) -> None:
        ids = sorted(self._selected_chat_ids)
        if not ids:
            return
        self._open_join_dialog_for_chats(ids)

    def _batch_move_selected(self) -> None:
        ids = sorted(self._selected_chat_ids)
        if not ids:
            return
        self._open_move_dialog_for_chats(ids)

    def _batch_remove_selected(self) -> None:
        ids = sorted(self._selected_chat_ids)
        if not ids:
            return
        self._remove_chats_from_current_project(ids)

    def _open_join_dialog_for_chats(self, chat_ids: list[str]) -> None:
        if not self._can_manage_projects or not chat_ids:
            return
        if len(chat_ids) == 1:
            cid = chat_ids[0]
            rec = (
                self._active_detail
                if self._active_detail
                and str((self._active_detail.get("chat") or {}).get("id") or "") == cid
                else self._find_group_record(cid)
            )
            title = str(((rec or {}).get("chat") or {}).get("name") or cid)
            is_active_group = bool(
                rec
                and rec.get("chat_kind") != "direct"
                and rec.get("status") == "active"
            )
            if is_active_group:
                # Fetch authoritative detail first so member_id + joined_after_sequence & projects are strictly validated
                def _fetch_validated_detail(target_cid: str) -> dict[str, Any]:
                    detail = self._api.get_control_group_detail(chat_id=target_cid)
                    if not isinstance(detail, dict):
                        raise RuntimeError(f"会话详情 ({target_cid}) 响应格式非法。")
                    detail["projects"] = parse_project_refs(
                        detail, context=f"会话详情 ({target_cid})"
                    )
                    validate_control_group_detail_members(
                        detail, context=f"会话详情 ({target_cid})"
                    )
                    return detail

                def _work() -> dict[str, Any]:
                    return _fetch_validated_detail(cid)

                def _ok(detail: dict[str, Any]) -> None:
                    members = eligible_group_members_for_project(detail)
                    self._exec_assign_chats_dialog(
                        chat_ids=[cid],
                        summary_text=f"将群聊「{title}」加入项目",
                        eligible_members=members,
                        on_refresh_members=lambda c=cid: (
                            eligible_group_members_for_project(
                                _fetch_validated_detail(c)
                            )
                        ),
                    )

                self._dispatcher.submit(
                    _work,
                    on_success=_ok,
                    on_error=lambda e: QMessageBox.warning(
                        self, "加载群成员失败", format_client_error(e)
                    ),
                )
                return
            self._exec_assign_chats_dialog(
                chat_ids=[cid],
                summary_text=f"将会话「{title}」加入项目",
            )
            return

        self._exec_assign_chats_dialog(
            chat_ids=chat_ids,
            summary_text=f"批量将已选的 {len(chat_ids)} 个协作会话加入项目",
        )

    def _exec_assign_chats_dialog(
        self,
        *,
        chat_ids: list[str],
        summary_text: str,
        eligible_members: list[dict[str, Any]] | None = None,
        on_refresh_members: Callable[[], list[dict[str, Any]]] | None = None,
    ) -> None:
        dlg = AssignToProjectDialog(
            api=self._api,
            dispatcher=self._dispatcher,
            snapshot=self._projects_snapshot,
            mode="add",
            chat_ids=chat_ids,
            summary_text=summary_text,
            eligible_group_members=eligible_members,
            on_refresh_group_members=on_refresh_members,
            parent=self,
        )
        try:
            if dlg.exec() == QDialog.DialogCode.Accepted:
                self._selected_chat_ids.clear()
                self._sync_batch_bar()
                switch_pid = dlg.target_project_id if dlg.switch_to_created else None
                self._notify_projects_mutated(switch_pid)
        finally:
            dlg.deleteLater()

    def _open_move_dialog_for_chats(self, chat_ids: list[str]) -> None:
        if not self._can_manage_projects or not chat_ids:
            return
        cur_proj = self._projects_snapshot.by_id(self._project_scope.project_id)
        if cur_proj is None:
            return
        summary = (
            f"将已选的 {len(chat_ids)} 个协作会话从「{cur_proj.name}」移至其他项目"
            if len(chat_ids) > 1
            else f"将所选协作会话从「{cur_proj.name}」移至其他项目"
        )
        dlg = AssignToProjectDialog(
            api=self._api,
            dispatcher=self._dispatcher,
            snapshot=self._projects_snapshot,
            mode="move",
            chat_ids=chat_ids,
            source_project=cur_proj,
            summary_text=summary,
            parent=self,
        )
        try:
            if dlg.exec() == QDialog.DialogCode.Accepted:
                self._selected_chat_ids.clear()
                self._sync_batch_bar()
                self._notify_projects_mutated(None)
        finally:
            dlg.deleteLater()

    def _remove_chats_from_current_project(self, chat_ids: list[str]) -> None:
        if not self._can_manage_projects or not chat_ids:
            return
        cur_proj = self._projects_snapshot.by_id(self._project_scope.project_id)
        if cur_proj is None:
            return
        only_this = 0
        for cid in chat_ids:
            rec = self._find_group_record(cid)
            if rec is not None:
                refs = parse_project_refs(rec, context=f"协作会话 ({cid})")
                if len(refs) <= 1:
                    only_this += 1
        note = (
            f"其中 {only_this} 个会话在移出后将无其他项目归属并回到「未分组」。"
            if only_this > 0
            else "所选会话仍保留在其他已加入的项目中。"
        )
        if (
            QMessageBox.question(
                self,
                f"移出项目「{cur_proj.name}」",
                f"确定将所选的 {len(chat_ids)} 个协作会话移出「{cur_proj.name}」吗？\n\n"
                f"{note}\n此操作仅解除项目关联，不会删除会话或历史消息。",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        op_id = generate_operation_id("op_prj_rem")
        self._dispatcher.submit(
            lambda: self._api.assign_control_projects(
                operation_id=op_id,
                remove_project_ids=[cur_proj.id],
                chat_ids=chat_ids,
            ),
            on_success=lambda _r: (
                self._selected_chat_ids.clear(),
                self._sync_batch_bar(),
                self._notify_projects_mutated(None),
            ),
            on_error=lambda e: QMessageBox.warning(
                self, "移出项目失败", format_client_error(e)
            ),
        )

    def _emergency_transfer_owner(self) -> None:
        cid = self._active_chat_id
        detail = self._active_detail
        if not cid or not detail:
            return
        candidates = [
            m for m in (detail.get("members") or []) if m.get("role") != "owner"
        ]
        if not candidates:
            QMessageBox.information(
                self,
                "无可转让成员",
                "群内目前没有其他活跃成员可接任群主；如需结束该群，请使用「强制解散群聊」。",
            )
            return
        labels = [
            f"{(m.get('member') or {}).get('name')} ({(m.get('member') or {}).get('id')})"
            for m in candidates
        ]
        chosen, ok = QInputDialog.getItem(
            self, "紧急转让群主", "选择接任群主的新成员：", labels, 0, False
        )
        if not ok or chosen not in labels:
            return
        target = candidates[labels.index(chosen)]
        target_mid = str((target.get("member") or {}).get("id") or "")
        self._dispatcher.submit(
            lambda: self._api.emergency_transfer_group_owner(
                chat_id=cid,
                target_member_id=target_mid,
                operation_id=generate_operation_id("op_emg_own"),
            ),
            on_success=lambda _r: self.refresh_all(),
            on_error=lambda e: QMessageBox.warning(
                self, "转让失败", format_client_error(e)
            ),
        )

    def _reset_wakeup_guard(self) -> None:
        cid = self._active_chat_id
        if not cid:
            return
        self._dispatcher.submit(
            lambda: self._api.reset_group_wakeup_guard(chat_id=cid),
            on_success=lambda res: (
                self.refresh_all(),
                QMessageBox.information(
                    self,
                    "已重置冷却",
                    f"群聊唤醒限流窗口已重置，已释放 {res.get('released_deferred_tasks', 0)} 条延迟投递任务。",
                ),
            ),
            on_error=lambda e: QMessageBox.warning(
                self, "重置失败", format_client_error(e)
            ),
        )

    def _emergency_dissolve(self) -> None:
        cid = self._active_chat_id
        detail = self._active_detail
        if not cid or not detail:
            return
        title = str((detail.get("chat") or {}).get("name") or cid)
        if (
            QMessageBox.question(
                self,
                "强制解散群聊",
                f"确定强制解散群聊「{title}」({cid}) 吗？\n\n"
                "此操作将立即取消全部待处理邀请与待投递任务、归档删除群聊，且不可撤销。",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        self._dispatcher.submit(
            lambda: self._api.emergency_dissolve_group(
                chat_id=cid,
                operation_id=generate_operation_id("op_emg_dis"),
            ),
            on_success=lambda _r: self.refresh_all(),
            on_error=lambda e: QMessageBox.warning(
                self, "解散失败", format_client_error(e)
            ),
        )
