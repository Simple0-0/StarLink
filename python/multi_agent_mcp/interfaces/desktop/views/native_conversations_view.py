"""StarLink V2 NativeSpace: isolated read-only Agent native conversation viewer.

Strictly separated from CollaborationSpace in data, permissions, and visual language:
- Single left directory (privacy-neutral — NEVER exposes direct-chat participation before 403)
- Cross-message unique `tool_call_id` pairing across the loaded window (incl. assistant tool_use + user tool_result)
- Honest window selector (50 / 100 / 200) + client-side paging over loaded window (NEVER invents native total counts)
- Exact case-insensitive `direct_chat_privacy_protected` 403 shield vs generic 403 permission error
- Immediate state wipe on missing deep-link target / 403 / identity switch + stale async callback discard
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QPoint, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QAction, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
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
from multi_agent_mcp.interfaces.desktop.theme import ElidedLabel, plain_label
from multi_agent_mcp.interfaces.desktop.views.native_widgets import (
    NativeContextDrawer,
    NativeTurnWidget,
    build_native_window_entries,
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
    format_project_hint,
    parse_project_refs,
)
from multi_agent_mcp.interfaces.desktop.views.reader_primitives import (
    READING_MAX_WIDTH_PX,
    BoundaryStateCard,
    ExplicitPagerBar,
    FloatingOverlayPositioner,
    ResponsiveDrawerShell,
    ReturnOrigin,
    ScrollPositionTracker,
    focus_safe_set_visible,
)
from multi_agent_mcp.interfaces.desktop.views.session_presentation import (
    compact_session_status,
    fetch_all_sessions,
    format_driver_kind,
    format_wakeup_mode,
)

_NATIVE_DIR_PAGE_SIZE = 50


def _message_signature(msg: dict[str, Any]) -> tuple[Any, ...]:
    blocks = tuple(
        (
            str(b.get("kind") or ""),
            str(b.get("tool_name") or ""),
            str(b.get("tool_call_id") or ""),
            str(b.get("content") or ""),
        )
        for b in (msg.get("blocks") or [])
        if isinstance(b, dict)
    )
    return (
        str(msg.get("message_id") or ""),
        str(msg.get("role") or ""),
        msg.get("created_at_ms"),
        blocks,
    )


def _count_new_tail_items(
    prev_sigs: list[tuple[Any, ...]], new_sigs: list[tuple[Any, ...]]
) -> int:
    """Count newly appended tail items safely even when message IDs repeat (e.g. `step-1`)."""
    if not new_sigs or prev_sigs == new_sigs:
        return 0
    if not prev_sigs:
        return len(new_sigs)
    max_overlap = min(len(prev_sigs), len(new_sigs))
    for k in range(max_overlap, 0, -1):
        if prev_sigs[len(prev_sigs) - k :] == new_sigs[:k]:
            return len(new_sigs) - k
    return len(new_sigs)


class NativeConversationsView(QWidget):
    """V2 NativeSpace — dedicated read-only viewer for managed AgentSession native transcripts."""

    return_requested = Signal(object)  # ReturnOrigin
    return_to_workbench_requested = Signal()
    open_session_manage_requested = Signal(str)
    open_settings_requested = Signal()

    def __init__(
        self,
        *,
        api: DesktopApiClient,
        dispatcher: AsyncTaskDispatcher,
        capabilities: dict[str, bool],
        on_return: Callable[[ReturnOrigin], None] | None = None,
        on_return_to_workbench: Callable[[], None] | None = None,
        on_open_session_manage: Callable[[str], None] | None = None,
        on_open_settings: Callable[[], None] | None = None,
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
        self._can_manage_projects = bool(capabilities.get("can_manage_projects"))
        self._on_project_scope_changed = on_project_scope_changed
        self._on_create_project_requested = on_create_project_requested
        self._on_manage_projects_requested = on_manage_projects_requested
        self._on_projects_mutated = on_projects_mutated

        if on_return is not None:
            self.return_requested.connect(on_return)
        if on_return_to_workbench is not None:
            self.return_to_workbench_requested.connect(on_return_to_workbench)
        if on_open_session_manage is not None:
            self.open_session_manage_requested.connect(on_open_session_manage)
        if on_open_settings is not None:
            self.open_settings_requested.connect(on_open_settings)

        self._return_origin = ReturnOrigin(root="workbench", label="工作台")
        self._urgent_total: int = 0
        self._urgent_tooltip: str = ""

        # Directory & project scope state
        self._has_loaded_once: bool = False
        self._all_sessions: list[dict[str, Any]] = []
        self._filtered_sessions: list[dict[str, Any]] = []
        self._active_session_id: str | None = None
        self._active_session_item: dict[str, Any] | None = None
        self._explicit_target_session_id: str | None = None
        self._project_scope: ProjectScope = ProjectScope.all_items()
        self._projects_snapshot: ProjectsSnapshot = ProjectsSnapshot()
        self._dir_page_index: int = 0
        self._batch_mode: bool = False
        self._selected_session_ids: set[str] = set()
        self._external_notice_active: bool = False

        # Loaded native transcript window state (client-paged inside explicit `limit` window)
        self._window_limit: int = 100
        self._loaded_messages: list[dict[str, Any]] = []
        self._loaded_sigs: list[tuple[Any, ...]] = []
        self._window_entries: list[dict[str, Any]] = []
        self._staged_refresh: (
            tuple[list[dict[str, Any]], list[tuple[Any, ...]], list[dict[str, Any]]]
            | None
        ) = None
        self._page_size: int = 20
        self._current_page_index: int = 0  # 0-based; latest page is total_pages - 1
        self._turn_widgets: dict[str, NativeTurnWidget] = {}
        self._block_filter: str = "all"
        self._accordions_expanded: bool = False
        self._active_keyword: str = ""
        self._matched_turns: list[NativeTurnWidget] = []
        self._match_cursor: int = -1
        self._pending_new_count: int = 0
        self._last_boundary_kind: str | None = None

        # Async sequence guards (prevent stale responses from overwriting active session/view)
        self._list_seq: int = 0
        self._load_seq: int = 0

        self._dir_pane = self._build_directory_pane()
        self._reading_stage = self._build_reading_stage()
        self._drawer = NativeContextDrawer(
            can_manage_projects=self._can_manage_projects,
            parent=self,
        )
        self._drawer.close_requested.connect(lambda: self._shell.set_drawer_open(False))
        self._drawer.open_session_manage_requested.connect(
            self.open_session_manage_requested.emit
        )
        self._drawer.manage_projects_requested.connect(
            self._open_manage_projects_for_session
        )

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

        self._sync_return_buttons()
        self._render_boundary(
            "请选择左侧协作者查看原生对话",
            "原生对话空间仅以只读方式展示单个托管协作者的私有执行轨迹，与协作群聊/单聊完全隔离。",
            kind="idle",
        )

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------

    def _build_directory_pane(self) -> QFrame:
        pane = QFrame(self)
        pane.setObjectName("NativeDirPane")
        lay = QVBoxLayout(pane)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        ret_bar = QFrame()
        ret_bar.setObjectName("NativeDirReturnBar")
        rb = QHBoxLayout(ret_bar)
        rb.setContentsMargins(10, 8, 10, 8)
        rb.setSpacing(6)

        self._btn_return = QPushButton("← 返回工作台")
        self._btn_return.setObjectName("BtnReturnNative")
        self._btn_return.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_return.clicked.connect(
            lambda: self.return_requested.emit(self._return_origin)
        )
        rb.addWidget(self._btn_return)

        self._btn_return_wb_quick = QPushButton("工作台")
        self._btn_return_wb_quick.setProperty("variant", "ghost")
        self._btn_return_wb_quick.setProperty("compact", "true")
        self._btn_return_wb_quick.setVisible(False)
        self._btn_return_wb_quick.clicked.connect(
            self.return_to_workbench_requested.emit
        )
        rb.addWidget(self._btn_return_wb_quick)

        self._urgent_badge = plain_label("", object_name="UrgentBadge")
        self._urgent_badge.setVisible(False)
        rb.addWidget(self._urgent_badge)

        rb.addStretch(1)

        btn_ref = QPushButton("刷新")
        btn_ref.setProperty("variant", "ghost")
        btn_ref.setProperty("compact", "true")
        btn_ref.setToolTip("刷新协作者目录")
        btn_ref.clicked.connect(self.refresh_directory)
        rb.addWidget(btn_ref)
        lay.addWidget(ret_bar)

        body = QWidget()
        bl = QVBoxLayout(body)
        bl.setContentsMargins(10, 10, 10, 10)
        bl.setSpacing(8)

        trow = QHBoxLayout()
        trow.setSpacing(6)
        trow.addWidget(plain_label("原生对话", object_name="SectionTitle"))
        trow.addWidget(plain_label("只读隔离", object_name="StatusPillNative"))
        trow.addStretch(1)
        self._dir_count_lbl = plain_label("", object_name="Muted")
        trow.addWidget(self._dir_count_lbl)
        self._btn_batch_mode = QPushButton("整理", body)
        self._btn_batch_mode.setProperty("variant", "ghost")
        self._btn_batch_mode.setProperty("compact", "true")
        self._btn_batch_mode.setToolTip("批量勾选协作者会话进行项目分组整理")
        self._btn_batch_mode.clicked.connect(self._toggle_batch_mode)
        trow.addWidget(self._btn_batch_mode)
        self._btn_batch_mode.setVisible(self._can_manage_projects)
        bl.addLayout(trow)

        self._project_picker = ProjectScopePicker(
            count_kind="session",
            tone="native",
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

        self._search_edit = QLineEdit(body)
        self._search_edit.setPlaceholderText("按协作者名称、ID 或环境筛选...")
        self._search_edit.setClearButtonEnabled(True)
        self._search_edit.textChanged.connect(
            lambda _t: self._on_local_filter_changed()
        )
        bl.addWidget(self._search_edit)

        self._driver_combo = QComboBox(body)
        self._driver_combo.addItem("全部宿主驱动", "all")
        self._driver_combo.addItem("Claude Code", "claude_code")
        self._driver_combo.addItem("Antigravity CLI", "antigravity_cli")
        self._driver_combo.addItem("Codex", "codex")
        self._driver_combo.addItem("OpenCode", "opencode")
        self._driver_combo.addItem("Grok Build CLI", "grok_build")
        self._driver_combo.addItem("DeepSeek Harness", "deepseek_harness")
        self._driver_combo.addItem("非托管外部接入", "unmanaged")
        self._driver_combo.currentIndexChanged.connect(
            lambda _i: self._on_local_filter_changed()
        )
        bl.addWidget(self._driver_combo)

        self._session_list = QListWidget(body)
        self._session_list.setWordWrap(True)
        self._session_list.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self._session_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self._session_list.currentRowChanged.connect(self._on_session_selected)
        self._session_list.itemChanged.connect(self._on_session_item_changed)
        self._session_list.itemClicked.connect(self._on_session_item_clicked)
        self._batch_click = BatchCheckClickCoordinator(
            self._session_list.viewport(), self
        )
        if self._can_manage_projects:
            self._session_list.setContextMenuPolicy(
                Qt.ContextMenuPolicy.CustomContextMenu
            )
            self._session_list.customContextMenuRequested.connect(
                self._show_session_context_menu
            )
        bl.addWidget(self._session_list, 1)

        self._dir_batch_bar = DirBatchBar(tone="native", parent=body)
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

        # Single-line Purple-Slate Isolation Strip
        iso = QFrame()
        iso.setObjectName("IsolationStrip")
        il = QHBoxLayout(iso)
        il.setContentsMargins(14, 5, 14, 5)
        il.addWidget(
            plain_label(
                "原生执行记录 · 只读隔离空间 · 与协作群聊/单聊消息及权限完全隔离",
                object_name="Muted",
            )
        )
        lay.addWidget(iso)

        # Stage Header
        hdr = QFrame()
        hdr.setObjectName("StageHeader")
        hl = QVBoxLayout(hdr)
        hl.setContentsMargins(14, 9, 14, 9)
        hl.setSpacing(6)

        row1 = QHBoxLayout()
        row1.setSpacing(8)

        self._btn_toggle_dir = QPushButton("目录")
        self._btn_toggle_dir.setProperty("variant", "ghost")
        self._btn_toggle_dir.setProperty("compact", "true")
        self._btn_toggle_dir.setToolTip("收起或展开左侧协作者目录")
        self._btn_toggle_dir.clicked.connect(lambda: self._shell.toggle_directory())
        row1.addWidget(self._btn_toggle_dir)

        self._btn_fallback_return = QPushButton("← 返回工作台")
        self._btn_fallback_return.setObjectName("BtnReturnNative")
        self._btn_fallback_return.setVisible(False)
        self._btn_fallback_return.clicked.connect(
            lambda: self.return_requested.emit(self._return_origin)
        )
        row1.addWidget(self._btn_fallback_return)

        self._btn_fallback_wb = QPushButton("工作台")
        self._btn_fallback_wb.setProperty("variant", "ghost")
        self._btn_fallback_wb.setProperty("compact", "true")
        self._btn_fallback_wb.setVisible(False)
        self._btn_fallback_wb.clicked.connect(self.return_to_workbench_requested.emit)
        row1.addWidget(self._btn_fallback_wb)

        self._session_title_lbl = ElidedLabel(
            "请选择左侧协作者", object_name="PageTitle"
        )
        self._session_title_lbl.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        self._session_title_lbl.setMinimumWidth(100)
        row1.addWidget(self._session_title_lbl, 1)

        self._driver_pill = plain_label("", object_name="StatusPillNative")
        self._driver_pill.setVisible(False)
        row1.addWidget(self._driver_pill)

        self._btn_find = QPushButton("查找")
        self._btn_find.setToolTip("在当前已载入窗口内搜索 (Ctrl+F)")
        self._btn_find.clicked.connect(self._toggle_search_bar)
        row1.addWidget(self._btn_find)

        self._btn_refresh_active = QPushButton("刷新窗口")
        self._btn_refresh_active.setToolTip("重新拉取当前协作者的原生历史窗口")
        self._btn_refresh_active.clicked.connect(
            lambda: self._load_active_history(incremental=True)
        )
        row1.addWidget(self._btn_refresh_active)

        self._btn_drawer = QPushButton("会话上下文")
        self._btn_drawer.setProperty("variant", "native_subtle")
        self._btn_drawer.clicked.connect(lambda: self._shell.toggle_drawer())
        row1.addWidget(self._btn_drawer)
        hl.addLayout(row1)

        # Filter & Window Limit Toolbar
        row2 = QHBoxLayout()
        row2.setSpacing(6)
        self._filter_buttons: dict[str, QPushButton] = {}
        for f_key, f_lbl in (
            ("all", "全部块"),
            ("text_only", "仅正文"),
            ("with_thinking", "含思考"),
            ("with_tools", "含工具"),
        ):
            fb = QPushButton(f_lbl)
            fb.setProperty("variant", "seg_native")
            fb.setProperty("selected", "true" if f_key == "all" else "false")
            fb.setCursor(Qt.CursorShape.PointingHandCursor)
            fb.clicked.connect(lambda _c=False, fk=f_key: self._set_block_filter(fk))
            row2.addWidget(fb)
            self._filter_buttons[f_key] = fb

        self._btn_toggle_accordions = QPushButton("全部展开折叠块")
        self._btn_toggle_accordions.setProperty("variant", "ghost")
        self._btn_toggle_accordions.setProperty("compact", "true")
        self._btn_toggle_accordions.clicked.connect(self._toggle_all_accordions)
        row2.addWidget(self._btn_toggle_accordions)

        row2.addStretch(1)

        row2.addWidget(plain_label("拉取窗口：", object_name="Muted"))
        self._window_combo = QComboBox()
        for lim in (50, 100, 200):
            self._window_combo.addItem(f"最近 {lim} 条", lim)
        self._window_combo.setCurrentIndex(1)  # default 100
        self._window_combo.currentIndexChanged.connect(self._on_window_limit_changed)
        row2.addWidget(self._window_combo)
        hl.addLayout(row2)
        lay.addWidget(hdr)

        # Observed Capability Summary Strip (honest window-observed facts, ZERO hardcoded driver guesses)
        cap_bar = QFrame()
        cap_bar.setObjectName("CapStrip")
        cl = QHBoxLayout(cap_bar)
        cl.setContentsMargins(14, 5, 14, 5)
        self._cap_summary_lbl = ElidedLabel(
            "选择协作者后，将基于当前实际载入窗口展示真实内容块类型统计。",
            object_name="Muted",
        )
        cl.addWidget(self._cap_summary_lbl, 1)
        lay.addWidget(cap_bar)

        self._scope_notice_bar = ProjectScopeNoticeBar(stage)
        lay.addWidget(self._scope_notice_bar)

        # Collapsible Search Bar
        self._search_bar = QFrame()
        self._search_bar.setObjectName("SearchBarStrip")
        sb = QHBoxLayout(self._search_bar)
        sb.setContentsMargins(14, 7, 14, 7)
        sb.setSpacing(8)
        self._keyword_edit = QLineEdit()
        self._keyword_edit.setPlaceholderText(
            "在当前页正文、思考与工具入参/结果中查找..."
        )
        self._keyword_edit.textChanged.connect(self._apply_search_highlight)
        sb.addWidget(self._keyword_edit, 1)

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

        reading_col = QWidget()
        reading_col.setMaximumWidth(READING_MAX_WIDTH_PX)
        reading_col.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        col_lay = QVBoxLayout(reading_col)
        col_lay.setContentsMargins(0, 0, 0, 0)
        col_lay.setSpacing(10)
        col_lay.setAlignment(Qt.AlignmentFlag.AlignTop)

        self._turns_container = QWidget()
        self._turns_layout = QVBoxLayout(self._turns_container)
        self._turns_layout.setContentsMargins(0, 0, 0, 0)
        self._turns_layout.setSpacing(10)
        self._turns_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        col_lay.addWidget(self._turns_container)

        oc_lay.addWidget(reading_col, 10)
        oc_lay.addStretch(1)
        self._scroll.setWidget(outer_center)
        self._scroll.verticalScrollBar().valueChanged.connect(self._on_scroll_changed)
        lay.addWidget(self._scroll, 1)

        self._scroll_tracker = ScrollPositionTracker(self._scroll)

        # Floating Continuity Pill
        self._continuity_pill = QPushButton("", self._scroll.viewport())
        self._continuity_pill.setObjectName("ContinuityPillNative")
        self._continuity_pill.setCursor(Qt.CursorShape.PointingHandCursor)
        self._continuity_pill.setVisible(False)
        self._continuity_pill.clicked.connect(self._jump_to_latest_page)
        self._pill_pos = FloatingOverlayPositioner(
            self._scroll.viewport(), self._continuity_pill
        )

        # Bottom Explicit Window Pagination Bar
        self._pager = ExplicitPagerBar(page_sizes=(10, 20, 50), default_size=20)
        self._pager.prev_clicked.connect(self._go_prev_page)
        self._pager.next_clicked.connect(self._go_next_page)
        self._pager.latest_clicked.connect(self._jump_to_latest_page)
        self._pager.page_size_changed.connect(self._on_page_size_changed)
        lay.addWidget(self._pager)

        return stage

    # ------------------------------------------------------------------
    # Public Coordination API
    # ------------------------------------------------------------------

    @property
    def shell(self) -> ResponsiveDrawerShell:
        return self._shell

    @property
    def active_session_id(self) -> str | None:
        return self._active_session_id

    @property
    def return_origin(self) -> ReturnOrigin:
        return self._return_origin

    @property
    def last_boundary_kind(self) -> str | None:
        return self._last_boundary_kind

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
    def selected_session_ids(self) -> set[str]:
        return set(self._selected_session_ids)

    def set_project_context(
        self,
        scope: ProjectScope,
        snapshot: ProjectsSnapshot,
        *,
        refresh: bool = True,
        notice: str | None = None,
    ) -> None:
        scope_changed = scope != self._project_scope
        self._project_scope = scope
        self._projects_snapshot = snapshot
        self._project_picker.set_state(snapshot=snapshot, scope=scope)
        if scope_changed:
            self._dir_page_index = 0
            self._selected_session_ids.clear()
            self._sync_batch_bar()
        if notice:
            self._external_notice_active = True
            self._scope_notice_bar.show_notice(notice, tone="info")
        elif scope_changed:
            self._external_notice_active = False
            self._scope_notice_bar.clear_notice()

        if refresh and (self._has_loaded_once or self.isVisible()):
            # Contract: pure project refresh updates directory & drawer tags only — NEVER reads private history!
            # Entering NativeSpace (`on_activated`), permission or binding changes still trigger full re-verification.
            self.refresh_directory(
                preserve_selection=self._active_session_id,
                preserve_out_of_scope=True,
            )
        else:
            self._render_directory_page(preserve_id=self._active_session_id)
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
            self.refresh_directory(
                preserve_selection=self._active_session_id,
                preserve_out_of_scope=True,
            )

    def _on_local_filter_changed(self) -> None:
        self._dir_page_index = 0
        self._apply_directory_filter()

    def set_return_origin(self, origin: ReturnOrigin) -> None:
        self._return_origin = origin
        self._sync_return_buttons()

    def set_urgent_badge(self, approval_count: int, interaction_count: int) -> None:
        self._urgent_total = max(0, approval_count) + max(0, interaction_count)
        self._urgent_tooltip = (
            f"工作台待处理：审批 {approval_count} 条 · 运行交互 {interaction_count} 条"
            if self._urgent_total > 0
            else ""
        )
        self._sync_return_buttons()

    def on_activated(self) -> None:
        """Called when MainWindow enters NativeSpace without changing target session.

        Preserves current session, page, scroll position, search, and accordion states;
        still verifies directory presence and permissions in the background.
        """
        if not self._has_loaded_once or self._active_session_id is None:
            self.refresh_directory()
            return
        if self._window_entries:
            # The same session may have gained a protected direct chat since we left.
            # Keep the widget tree for scroll/fold restoration, but never paint it before reauthorization.
            self._scroll.hide()
            self._pager.hide()
            self._cap_summary_lbl.setText("正在重新核验原生对话的查看权限…")
        self.refresh_directory(
            preserve_selection=self._active_session_id,
            preserve_out_of_scope=True,
        )
        if self._window_entries or self._last_boundary_kind in {
            "privacy_protected",
            "forbidden",
            "empty",
            "error",
        }:
            self._load_active_history(incremental=True)

    def open_session(
        self,
        session_id: str,
        *,
        return_origin: ReturnOrigin | None = None,
    ) -> None:
        """Deep-link into a specific session, immediately clearing any prior session's private content.

        Contract: cross-project deep-link MUST NOT change ActiveProjectScope!
        """
        if return_origin is not None:
            self.set_return_origin(return_origin)

        # Immediately invalidate in-flight loads and wipe previous session transcript so stale private data never lingers
        self._load_seq += 1
        self._clear_active_transcript_ui()
        self._active_session_id = None
        self._active_session_item = None
        self._explicit_target_session_id = session_id
        self._external_notice_active = False
        self._scope_notice_bar.clear_notice()
        self._session_title_lbl.setText(f"正在定位协作者 ({session_id})…")
        self._driver_pill.setVisible(False)
        self._drawer.clear_session()
        self._render_boundary(
            "正在加载目标协作者",
            f"正在校验协作者会话 ({session_id}) 的目录状态…",
            kind="loading",
        )

        # Do not auto-select an unrelated session while clearing the two filters.
        with QSignalBlocker(self._search_edit), QSignalBlocker(self._driver_combo):
            self._search_edit.clear()
            self._driver_combo.setCurrentIndex(0)

        self.refresh_directory(
            preserve_selection=session_id,
            explicit_target=True,
            preserve_out_of_scope=True,
        )

    def clear_state(self) -> None:
        """Wipe all cached transcripts, selection, and in-flight sequence tokens on identity/connection change."""
        self._has_loaded_once = False
        self._list_seq += 1
        self._load_seq += 1
        self._all_sessions = []
        self._filtered_sessions = []
        self._dir_page_index = 0
        self._selected_session_ids.clear()
        self.set_batch_mode(False)
        self._project_scope = ProjectScope.all_items()
        self._projects_snapshot = ProjectsSnapshot()
        self._project_picker.set_state(
            snapshot=self._projects_snapshot, scope=self._project_scope
        )
        self._external_notice_active = False
        self._scope_notice_bar.clear_notice()
        self._active_session_id = None
        self._active_session_item = None
        self._explicit_target_session_id = None
        self._clear_active_transcript_ui()
        self._session_list.clear()
        self._dir_pager.set_state(info_text="0 项", can_prev=False, can_next=False)
        self._drawer.clear_session()
        self._driver_pill.setVisible(False)
        self._session_title_lbl.setText("请选择左侧协作者")
        self._cap_summary_lbl.setText("连接已重置，请刷新加载协作者列表。")
        self._update_pager_ui()
        self._render_boundary(
            "连接状态已重置",
            "旧会话的原生记录缓存已清空，请重新选择协作者加载。",
            kind="reset",
        )

    def _clear_active_transcript_ui(self) -> None:
        self._loaded_messages = []
        self._loaded_sigs = []
        self._window_entries = []
        self._staged_refresh = None
        self._turn_widgets.clear()
        self._pending_new_count = 0
        self._hide_continuity_pill()
        self._clear_turns_layout()
        self._update_pager_ui()

    def refresh_directory(
        self,
        *,
        preserve_selection: str | None = None,
        explicit_target: bool = False,
        preserve_out_of_scope: bool = False,
    ) -> None:
        self._list_seq += 1
        seq = self._list_seq
        target_sid = preserve_selection or self._active_session_id
        if explicit_target and preserve_selection:
            self._explicit_target_session_id = preserve_selection
        scope = self._project_scope
        scope_kwargs = scope.to_api_kwargs()
        need_out_of_scope_lookup = bool(
            target_sid
            and scope.kind != "all"
            and (explicit_target or preserve_out_of_scope)
        )

        def _work() -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
            scoped = fetch_all_sessions(
                self._api,
                active_only=False,
                page_limit=200,
                **scope_kwargs,
            )
            fallback_item: dict[str, Any] | None = None
            if need_out_of_scope_lookup and target_sid:
                in_scoped = any(
                    str((s.get("session") or {}).get("id") or "") == target_sid
                    for s in scoped
                )
                if not in_scoped:
                    all_list = fetch_all_sessions(
                        self._api,
                        active_only=False,
                        project_scope="all",
                        page_limit=200,
                    )
                    fallback_item = next(
                        (
                            s
                            for s in all_list
                            if str((s.get("session") or {}).get("id") or "")
                            == target_sid
                        ),
                        None,
                    )
            return scoped, fallback_item

        def _ok(pair: tuple[list[dict[str, Any]], dict[str, Any] | None]) -> None:
            if seq != self._list_seq:
                return
            sessions, fallback_item = pair
            self._has_loaded_once = True
            # A newer user selection supersedes the one captured by the directory request.
            selected = (
                self._explicit_target_session_id
                or self._active_session_id
                or target_sid
            )
            previous = self._find_session_item(selected)
            self._all_sessions = sessions
            if self._batch_mode and self._selected_session_ids:
                valid_ids = {
                    str((s.get("session") or {}).get("id") or "")
                    for s in self._all_sessions
                }
                self._selected_session_ids &= valid_ids
            current = self._find_session_item(selected) or fallback_item
            if (
                previous
                and current
                and any(
                    previous.get(field) != current.get(field)
                    for field in (
                        "agent_id",
                        "wakeup_mode",
                        "driver_kind",
                        "external_session_id",
                        "workspace_root",
                    )
                )
            ):
                self._load_seq += 1
                self._clear_active_transcript_ui()
                self._last_boundary_kind = "loading"
            self._apply_directory_filter(
                select_id=selected,
                explicit_target=bool(self._explicit_target_session_id),
                out_of_scope_item=fallback_item,
                preserve_out_of_scope=preserve_out_of_scope,
            )

        def _err(exc: BaseException) -> None:
            if seq != self._list_seq:
                return
            self._cap_summary_lbl.setText(
                f"加载协作者目录失败：{format_client_error(exc)}"
            )
            if explicit_target:
                self._render_boundary(
                    "加载协作者目录失败",
                    format_client_error(exc),
                    variant="error",
                    kind="error",
                    action_label="重试",
                    on_action=lambda: self.refresh_directory(
                        preserve_selection=target_sid, explicit_target=True
                    ),
                )

        self._dispatcher.submit(_work, on_success=_ok, on_error=_err)

    # ------------------------------------------------------------------
    # Directory Rendering (Strictly Privacy-Neutral + Pagination + Batch Mode)
    # ------------------------------------------------------------------

    def _dir_total_pages(self) -> int:
        if not self._filtered_sessions:
            return 1
        return (
            len(self._filtered_sessions) + _NATIVE_DIR_PAGE_SIZE - 1
        ) // _NATIVE_DIR_PAGE_SIZE

    def _current_dir_page_slice(self) -> list[dict[str, Any]]:
        total_pages = self._dir_total_pages()
        self._dir_page_index = max(0, min(self._dir_page_index, total_pages - 1))
        start = self._dir_page_index * _NATIVE_DIR_PAGE_SIZE
        end = min(len(self._filtered_sessions), start + _NATIVE_DIR_PAGE_SIZE)
        return self._filtered_sessions[start:end]

    def _render_directory_page(self, *, preserve_id: str | None) -> int:
        name_counts: Counter[str] = Counter(
            str((s.get("session") or {}).get("name") or "") for s in self._all_sessions
        )
        shown = self._current_dir_page_slice()
        restore_row = -1

        # Only show known /sessions facts — NEVER reveal direct-chat privacy participation!
        self._session_list.blockSignals(True)
        self._session_list.clear()
        for idx, s in enumerate(shown):
            sref = s.get("session") or {}
            aref = s.get("agent") or {}
            sid = str(sref.get("id") or "")
            sname = str(sref.get("name") or sid)
            aname = str(aref.get("name") or s.get("agent_id") or "-")
            drv_lbl = format_driver_kind(s.get("driver_kind"))
            wmode = str(s.get("wakeup_mode") or "")
            ext_id = s.get("external_session_id")

            disp_name = (
                f"{sname} ({sid[-6:]})" if name_counts[sname] > 1 and sid else sname
            )
            proj_refs = parse_project_refs(s, context=f"原生目录记录 ({sid})")
            proj_hint, proj_full_tip = format_project_hint(
                proj_refs, self._project_scope
            )
            sub_parts = [aname]
            if drv_lbl and drv_lbl != aname:
                sub_parts.append(drv_lbl)
            if proj_hint:
                sub_parts.append(proj_hint)
            if wmode != "sdk_driver":
                sub_parts.append("不支持直读")
            elif not ext_id:
                sub_parts.append("未绑定")
            if s.get("status") == "closed":
                sub_parts.append("已关闭")

            receive, connection, execution = compact_session_status(s)
            item = QListWidgetItem(
                f"{disp_name}  ·  {execution}\n{' · '.join(sub_parts)}\n{receive} / {connection}"
            )
            item.setData(Qt.ItemDataRole.UserRole, sid)
            item.setToolTip(
                f"{sname} ({sid})\n执行环境：{aname}"
                + (f" ({drv_lbl})" if drv_lbl else "")
                + f"\n{proj_full_tip}"
            )
            if self._batch_mode:
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(
                    Qt.CheckState.Checked
                    if sid in self._selected_session_ids
                    else Qt.CheckState.Unchecked
                )
            self._session_list.addItem(item)
            if preserve_id and sid == preserve_id:
                restore_row = idx
        if restore_row >= 0 and not self._batch_mode:
            self._session_list.setCurrentRow(restore_row)
        self._session_list.blockSignals(False)

        total = len(self._filtered_sessions)
        total_pages = self._dir_total_pages()
        if total == 0:
            info = "0 项"
        else:
            start = self._dir_page_index * _NATIVE_DIR_PAGE_SIZE + 1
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
            self._render_directory_page(preserve_id=self._active_session_id)

    def _dir_next_page(self) -> None:
        if self._dir_page_index < self._dir_total_pages() - 1:
            self._dir_page_index += 1
            self._render_directory_page(preserve_id=self._active_session_id)

    def _apply_directory_filter(
        self,
        *,
        select_id: str | None = None,
        explicit_target: bool = False,
        out_of_scope_item: dict[str, Any] | None = None,
        preserve_out_of_scope: bool = False,
    ) -> None:
        kw = self._search_edit.text().strip().casefold()
        drv = str(self._driver_combo.currentData() or "all")
        keep_id = select_id or self._active_session_id

        filtered: list[dict[str, Any]] = []
        for s in self._all_sessions:
            sref = s.get("session") or {}
            aref = s.get("agent") or {}
            sid = str(sref.get("id") or "")
            sname = str(sref.get("name") or "")
            aname = str(aref.get("name") or s.get("agent_id") or "")
            dkind = str(s.get("driver_kind") or "")
            wmode = str(s.get("wakeup_mode") or "")

            if drv == "unmanaged":
                if wmode == "sdk_driver":
                    continue
            elif drv != "all" and dkind != drv:
                continue

            if kw and not (
                kw in sname.casefold()
                or kw in sid.casefold()
                or kw in aname.casefold()
                or kw in dkind.casefold()
                or kw in str(s.get("external_session_id") or "").casefold()
            ):
                continue
            filtered.append(s)

        self._filtered_sessions = filtered
        self._dir_count_lbl.setText(f"{len(filtered)} 个")

        full_idx = -1
        if keep_id:
            for idx, s in enumerate(filtered):
                if str((s.get("session") or {}).get("id") or "") == keep_id:
                    full_idx = idx
                    break
        # Only jump directory page to `keep_id` on explicit deep-link or newly selected session;
        # NEVER yank the user back to page 1 when they are browsing page 2/3 during a silent refresh!
        if full_idx >= 0 and (explicit_target or keep_id != self._active_session_id):
            self._dir_page_index = full_idx // _NATIVE_DIR_PAGE_SIZE

        self._render_directory_page(preserve_id=keep_id)

        if full_idx >= 0:
            self._explicit_target_session_id = None
            prev_active = self._active_session_id
            item = filtered[full_idx]
            self._active_session_item = item
            if prev_active != keep_id or (
                not self._loaded_messages
                and self._last_boundary_kind in {None, "idle", "loading"}
            ):
                self._activate_session_item(item)
            else:
                # Session unchanged & already loaded: update drawer metadata only without resetting page/scroll
                self._drawer.update_session(item)
                title = item["session"]["name"]
                self._session_title_lbl.setText(title)
                self._session_title_lbl.setToolTip(f"{title} ({keep_id})")
            self._update_out_of_scope_notice()
            return

        # Cross-project deep-link OR active session lives outside current project scope:
        # Keep ActiveProjectScope unchanged, keep/load target session with full authorization re-check,
        # and show non-blocking out-of-scope notice bar!
        if out_of_scope_item is not None and keep_id:
            out_sid = str((out_of_scope_item.get("session") or {}).get("id") or "")
            if out_sid == keep_id:
                self._explicit_target_session_id = None
                prev_active = self._active_session_id
                self._active_session_item = out_of_scope_item
                if prev_active != keep_id or (
                    not self._loaded_messages
                    and self._last_boundary_kind in {None, "idle", "loading"}
                ):
                    self._activate_session_item(out_of_scope_item)
                else:
                    self._drawer.update_session(out_of_scope_item)
                    title = str(
                        (out_of_scope_item.get("session") or {}).get("name") or out_sid
                    )
                    self._session_title_lbl.setText(title)
                    self._session_title_lbl.setToolTip(f"{title} ({out_sid})")
                self._update_out_of_scope_notice()
                return

        # If an explicit deep-link target or previously active session disappeared, NEVER open another person's private history!
        missing_id = (
            self._explicit_target_session_id
            if explicit_target
            else (keep_id if keep_id else None)
        )
        if missing_id and not any(
            str((s.get("session") or {}).get("id") or "") == missing_id
            for s in self._all_sessions
        ):
            self._explicit_target_session_id = None
            self._load_seq += 1
            self._active_session_id = None
            self._active_session_item = None
            self._clear_active_transcript_ui()
            self._drawer.clear_session()
            self._driver_pill.setVisible(False)
            self._scope_notice_bar.clear_notice()
            self._session_title_lbl.setText("未找到目标协作者")
            self._cap_summary_lbl.setText(
                f"目标会话 ({missing_id}) 不存在或已删除；已清空旧记录且不会自动打开其他协作者的私有对话。"
            )
            self._render_boundary(
                "未找到目标协作者会话",
                f"目标会话 ({missing_id}) 不在当前目录中（可能已删除或无访问权限）。\n"
                "为防止信息串扰，已清空先前展示的原生记录，请从左侧目录显式选择其他协作者。",
                variant="neutral",
                kind="missing_target",
            )
            return

        if (
            filtered
            and self._active_session_id is None
            and not explicit_target
            and not preserve_out_of_scope
        ):
            self._session_list.setCurrentRow(0)

    def _find_session_item(self, session_id: str | None) -> dict[str, Any] | None:
        if not session_id:
            return None
        for s in self._all_sessions:
            if str((s.get("session") or {}).get("id") or "") == session_id:
                return s
        if (
            self._active_session_item is not None
            and str((self._active_session_item.get("session") or {}).get("id") or "")
            == session_id
        ):
            return self._active_session_item
        return None

    # ------------------------------------------------------------------
    # Active Session Selection & Private History Loading (Boundary States)
    # ------------------------------------------------------------------

    def _on_session_selected(self, row: int) -> None:
        if self._batch_mode:
            return
        list_item = self._session_list.item(row) if row >= 0 else None
        sid = str(list_item.data(Qt.ItemDataRole.UserRole) or "") if list_item else ""
        session_item = self._find_session_item(sid)
        if session_item is None:
            return
        self._external_notice_active = False
        self._activate_session_item(session_item)

    def _activate_session_item(self, session_item: dict[str, Any]) -> None:
        sref = session_item.get("session") or {}
        sid = str(sref.get("id") or "")
        sname = str(sref.get("name") or sid)
        drv_lbl = format_driver_kind(session_item.get("driver_kind"))
        wmode = str(session_item.get("wakeup_mode") or "")
        wakeup_lbl, _ = format_wakeup_mode(wmode)
        ext_id = session_item.get("external_session_id")

        self._explicit_target_session_id = None
        self._active_session_id = sid
        self._active_session_item = session_item
        self._clear_active_transcript_ui()
        self._drawer.update_session(session_item)

        self._session_title_lbl.setText(sname)
        self._session_title_lbl.setToolTip(f"{sname} ({sid})")
        self._driver_pill.setText(drv_lbl or wakeup_lbl)
        self._driver_pill.setVisible(True)
        self._update_out_of_scope_notice()

        # Boundary 1: Non-managed (`pull_only` / `http_push`)
        if wmode != "sdk_driver":
            self._load_seq += 1
            self._cap_summary_lbl.setText(
                f"接收方式：{wakeup_lbl} · 非托管驱动，控制面无法直接读取外部宿主原生记录。"
            )
            self._render_boundary(
                "当前会话不支持原生记录直读",
                f"「{sname}」采用「{wakeup_lbl}」方式，其本地对话文件不受本控制面托管驱动管理；"
                "如需查看协作消息，请前往协作观测空间。",
                kind="unsupported",
                action_label="前往协作者会话管理",
                on_action=lambda: self.open_session_manage_requested.emit(sid),
            )
            return

        if session_item.get("driver_kind") == "deepseek_harness":
            self._load_seq += 1
            self._cap_summary_lbl.setText("DeepSeek Harness · 原生历史仅在宿主内可见")
            self._render_boundary(
                "此驱动不提供原生历史回放",
                "DeepSeek Harness 支持恢复原对话。查看私有记录请使用原生客户端，查看协作消息请前往「协作观测」。",
                kind="unsupported_history",
            )
            return

        # Boundary 2: Managed sdk_driver but not bound yet
        if not ext_id:
            self._load_seq += 1
            self._cap_summary_lbl.setText(
                f"宿主驱动：{drv_lbl or '托管驱动'} · 尚未绑定外部原生对话 ID（首次唤醒或导入后自动绑定）。"
            )
            self._render_boundary(
                "该协作者尚未绑定原生对话",
                f"「{sname}」目前处于待懒绑定状态（外部原生对话 ID 为空），"
                "在首次收到托管唤醒消息或导入已有对话后，即可在此阅读原生执行轨迹。",
                kind="unbound",
                action_label="前往协作者会话管理",
                on_action=lambda: self.open_session_manage_requested.emit(sid),
            )
            return

        self._load_active_history(incremental=False)

    def _load_active_history(self, *, incremental: bool) -> None:
        sid = self._active_session_id
        if not sid:
            return
        session_item = self._find_session_item(sid)
        if session_item is not None and (
            session_item.get("wakeup_mode") != "sdk_driver"
            or session_item.get("driver_kind") == "deepseek_harness"
            or not session_item.get("external_session_id")
        ):
            return

        self._load_seq += 1
        seq = self._load_seq
        limit = self._window_limit
        prev_sigs = list(self._loaded_sigs) if incremental else []
        was_near_bottom = self._scroll_tracker.is_near_bottom(48)
        was_on_latest = (
            self._current_page_index >= max(0, self._total_pages() - 1)
            if self._window_entries
            else True
        )

        if not incremental:
            self._cap_summary_lbl.setText(f"正在加载最近 {limit} 条原生执行记录…")

        def _work() -> dict[str, Any]:
            return self._api.read_private_history(session_id=sid, limit=limit)

        def _ok(res: dict[str, Any]) -> None:
            if seq != self._load_seq or sid != self._active_session_id:
                return
            msgs = list(res["messages"])
            self._scroll.show()
            self._pager.show()
            new_sigs = [_message_signature(m) for m in msgs]
            self._last_boundary_kind = None

            if incremental and prev_sigs == new_sigs and self._window_entries:
                # Zero new messages arrived on refresh -> keep exact page, scroll, search & fold states untouched!
                self._staged_refresh = None
                self._update_observed_capability_strip(msgs, limit)
                return

            new_entries = build_native_window_entries(msgs)
            new_arrivals = (
                _count_new_tail_items(prev_sigs, new_sigs) if incremental else 0
            )

            # When user is reading an older page or scrolled up away from bottom, FREEZE the active reading window
            # (exact items, scroll position, search highlight, accordion fold states) and stage the new window
            # until the user explicitly clicks "跳至最新"!
            if (
                incremental
                and self._window_entries
                and new_arrivals > 0
                and (not was_on_latest or not was_near_bottom)
            ):
                self._staged_refresh = (msgs, new_sigs, new_entries)
                self._pending_new_count = new_arrivals
                self._show_continuity_pill()
                self._update_pager_ui()
                return

            self._staged_refresh = None
            self._loaded_messages = msgs
            self._loaded_sigs = new_sigs
            self._window_entries = new_entries
            self._update_observed_capability_strip(msgs, limit)

            if not self._window_entries:
                self._turn_widgets.clear()
                self._update_pager_ui()
                self._render_boundary(
                    "暂无原生对话记录",
                    "本次未读到可展示的内容，请确认当前绑定或稍后刷新。",
                    kind="empty",
                )
                return

            total_p = self._total_pages()
            self._current_page_index = max(0, total_p - 1)
            self._pending_new_count = 0
            self._hide_continuity_pill()
            self._render_current_page(scroll_to_bottom=True)

        def _err(exc: BaseException) -> None:
            if seq != self._load_seq or sid != self._active_session_id:
                return
            # Immediately wipe any stale content on 403 or failure!
            self._clear_active_transcript_ui()

            if isinstance(exc, ApiClientError) and (
                str(exc.code or "").lower() == "direct_chat_privacy_protected"
            ):
                self._cap_summary_lbl.setText(
                    "隐私隔离生效：该协作者受单聊隐私保护策略限制，原生记录已拦截。"
                )
                self._render_boundary(
                    "单聊隐私隔离保护已生效",
                    "当前工作区已开启单聊隐私保护，该协作者参与过单聊，控制面已禁止读取其原生私有轨迹以防旁路泄露。\n"
                    "旧画面已清空。",
                    variant="shield",
                    kind="privacy_protected",
                    action_label="查看服务与设置",
                    on_action=self.open_settings_requested.emit,
                )
                return

            if isinstance(exc, ApiClientError) and exc.status_code == 403:
                self._cap_summary_lbl.setText(f"权限不足：{format_client_error(exc)}")
                self._render_boundary(
                    "无权读取原生记录",
                    f"服务端拒绝了当前读取请求：{format_client_error(exc)}\n旧画面已清空。",
                    variant="error",
                    kind="forbidden",
                    action_label="查看服务与设置",
                    on_action=self.open_settings_requested.emit,
                )
                return

            self._cap_summary_lbl.setText(
                f"加载原生记录失败：{format_client_error(exc)}"
            )
            self._render_boundary(
                "读取原生记录失败",
                format_client_error(exc),
                variant="error",
                kind="error",
                action_label="重试加载",
                on_action=lambda: self._load_active_history(incremental=False),
            )

        self._dispatcher.submit(_work, on_success=_ok, on_error=_err)

    def _update_observed_capability_strip(
        self, msgs: list[dict[str, Any]], limit: int
    ) -> None:
        text_cnt = 0
        think_cnt = 0
        use_cnt = 0
        res_cnt = 0
        ts_cnt = 0
        for m in msgs:
            if m.get("created_at_ms"):
                ts_cnt += 1
            for b in m.get("blocks") or []:
                if not isinstance(b, dict):
                    continue
                k = str(b.get("kind") or "text")
                if k == "thinking":
                    think_cnt += 1
                elif k == "tool_use":
                    use_cnt += 1
                elif k == "tool_result":
                    res_cnt += 1
                else:
                    text_cnt += 1
        summary = (
            f"最近 {len(msgs)} 条记录（窗口上限 {limit}） · 正文 {text_cnt} · 思考 {think_cnt} · "
            f"工具调用 {use_cnt} · 工具结果 {res_cnt} · 时间戳 {ts_cnt}/{len(msgs)}"
        )
        self._cap_summary_lbl.setText(summary)
        self._cap_summary_lbl.setToolTip(summary)

    # ------------------------------------------------------------------
    # Client-Side Window Paging, Block Filtering & Search Highlighting
    # ------------------------------------------------------------------

    def _total_pages(self) -> int:
        if not self._window_entries:
            return 0
        return (len(self._window_entries) + self._page_size - 1) // self._page_size

    def _render_current_page(self, *, scroll_to_bottom: bool) -> None:
        self._clear_turns_layout()
        self._turn_widgets.clear()
        total = len(self._window_entries)
        if total == 0:
            self._update_pager_ui()
            return

        total_p = self._total_pages()
        self._current_page_index = max(0, min(self._current_page_index, total_p - 1))
        start = self._current_page_index * self._page_size
        end = min(total, start + self._page_size)
        page_entries = self._window_entries[start:end]

        for entry in page_entries:
            ekey = str(entry["entry_key"])
            # Always parent to `_turns_container` and insert into layout BEFORE calling apply_block_filter / setVisible
            # so Qt NEVER briefly shows an unparented top-level window!
            w = NativeTurnWidget(entry, parent=self._turns_container)
            self._turns_layout.addWidget(w)
            w.apply_block_filter(self._block_filter)
            if self._accordions_expanded:
                w.set_all_accordions_expanded(True)
            self._turn_widgets[ekey] = w

        self._update_pager_ui()
        if self._active_keyword:
            self._apply_search_highlight(self._active_keyword)

        if scroll_to_bottom:
            self._scroll_tracker.scroll_to_bottom()
        else:
            self._scroll_tracker.scroll_to_top()

    def _update_pager_ui(self) -> None:
        total = len(self._window_entries)
        total_p = self._total_pages()
        if total == 0 or total_p == 0:
            self._pager.set_state(
                range_text=f"当前窗口 0 项（上限 {self._window_limit}）",
                page_text="—",
                can_prev=False,
                can_next=False,
                can_latest=False,
            )
            return
        start = self._current_page_index * self._page_size + 1
        end = min(total, (self._current_page_index + 1) * self._page_size)
        is_last = self._current_page_index >= total_p - 1
        self._pager.set_state(
            range_text=f"窗口内第 {start}–{end} 项 / 共 {total} 项",
            page_text=f"第 {self._current_page_index + 1} / {total_p} 页",
            can_prev=self._current_page_index > 0,
            can_next=not is_last,
            can_latest=(not is_last) or (self._pending_new_count > 0),
        )

    def _go_prev_page(self) -> None:
        if self._current_page_index > 0:
            self._current_page_index -= 1
            self._render_current_page(scroll_to_bottom=False)

    def _go_next_page(self) -> None:
        if self._current_page_index < self._total_pages() - 1:
            self._current_page_index += 1
            self._render_current_page(scroll_to_bottom=False)

    def _jump_to_latest_page(self) -> None:
        self._pending_new_count = 0
        self._hide_continuity_pill()
        if self._staged_refresh is not None:
            msgs, new_sigs, new_entries = self._staged_refresh
            self._staged_refresh = None
            self._loaded_messages = msgs
            self._loaded_sigs = new_sigs
            self._window_entries = new_entries
            self._update_observed_capability_strip(msgs, self._window_limit)
        if self._window_entries:
            self._current_page_index = max(0, self._total_pages() - 1)
            self._render_current_page(scroll_to_bottom=True)

    def _on_page_size_changed(self, new_size: int) -> None:
        self._page_size = max(1, new_size)
        if self._window_entries:
            self._current_page_index = max(0, self._total_pages() - 1)
            self._render_current_page(scroll_to_bottom=True)

    def _on_window_limit_changed(self) -> None:
        self._window_limit = int(self._window_combo.currentData() or 100)
        if self._active_session_id:
            self._load_active_history(incremental=False)

    def _set_block_filter(self, mode: str) -> None:
        self._block_filter = mode
        for f_key, btn in self._filter_buttons.items():
            btn.setProperty("selected", "true" if f_key == mode else "false")
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        for w in self._turn_widgets.values():
            w.apply_block_filter(mode)

    def _toggle_all_accordions(self) -> None:
        self._accordions_expanded = not self._accordions_expanded
        self._btn_toggle_accordions.setText(
            "全部折叠思考/工具" if self._accordions_expanded else "全部展开折叠块"
        )
        for w in self._turn_widgets.values():
            w.set_all_accordions_expanded(self._accordions_expanded)

    # ------------------------------------------------------------------
    # Search, Continuity Pill, Boundary Rendering & Focus Isolation
    # ------------------------------------------------------------------

    def _open_search_bar(self) -> None:
        focus_safe_set_visible(self._search_bar, True)
        self._keyword_edit.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self._keyword_edit.selectAll()

    def _toggle_search_bar(self) -> None:
        if self._search_bar.isVisible():
            self._close_search_bar()
        else:
            self._open_search_bar()

    def _close_search_bar(self) -> None:
        focus_safe_set_visible(self._search_bar, False, fallback_focus=self._btn_find)
        if self._keyword_edit.text():
            self._keyword_edit.clear()

    def _apply_search_highlight(self, text: str) -> None:
        self._active_keyword = text.strip()
        self._matched_turns = []
        self._match_cursor = -1
        total_hits = 0
        for w in self._turn_widgets.values():
            hits = w.set_highlight(self._active_keyword)
            if hits > 0:
                self._matched_turns.append(w)
                total_hits += hits
        if self._active_keyword:
            self._match_lbl.setText(
                f"本页命中 {len(self._matched_turns)} 轮（{total_hits} 处）"
            )
            has_m = len(self._matched_turns) > 0
            self._btn_match_prev.setEnabled(has_m)
            self._btn_match_next.setEnabled(has_m)
            if has_m:
                self._match_cursor = 0
        else:
            self._match_lbl.setText("")
            self._btn_match_prev.setEnabled(False)
            self._btn_match_next.setEnabled(False)

    def _step_match(self, delta: int) -> None:
        if not self._matched_turns:
            return
        self._match_cursor = (self._match_cursor + delta) % len(self._matched_turns)
        target = self._matched_turns[self._match_cursor]
        self._scroll_tracker.scroll_to_widget(target)
        self._match_lbl.setText(
            f"定位 {self._match_cursor + 1} / {len(self._matched_turns)} 轮"
        )

    def _show_continuity_pill(self) -> None:
        if self._pending_new_count <= 0:
            self._hide_continuity_pill()
            return
        self._continuity_pill.setText(
            f"↓ {self._pending_new_count} 条新记录 · 跳至最新"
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
            and self._staged_refresh is None
            and self._current_page_index >= max(0, self._total_pages() - 1)
            and self._scroll_tracker.is_near_bottom(24)
        ):
            self._pending_new_count = 0
            self._hide_continuity_pill()
            self._update_pager_ui()

    def _render_boundary(
        self,
        title: str,
        description: str,
        *,
        variant: str = "neutral",
        kind: str = "neutral",
        action_label: str | None = None,
        on_action: Callable[[], None] | None = None,
    ) -> None:
        self._last_boundary_kind = kind
        self._clear_turns_layout()
        self._turn_widgets.clear()
        holder = QWidget(self._turns_container)
        hl = QHBoxLayout(holder)
        hl.setContentsMargins(0, 42, 0, 42)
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
        self._turns_layout.addWidget(holder)
        self._scroll.show()
        self._pager.show()

    def _clear_turns_layout(self) -> None:
        self._matched_turns.clear()
        self._match_cursor = -1
        self._match_lbl.clear()
        self._btn_match_prev.setEnabled(False)
        self._btn_match_next.setEnabled(False)
        self._scroll_tracker.cancel()
        while self._turns_layout.count():
            child = self._turns_layout.takeAt(0)
            w = child.widget()
            if w is not None:
                focus_safe_set_visible(w, False)
                w.deleteLater()

    def _sync_return_buttons(self) -> None:
        label = f"← 返回{self._return_origin.label}"
        show_quick_wb = self._return_origin.root == "collab"
        self._btn_return.setText(label)
        self._btn_return_wb_quick.setVisible(show_quick_wb)

        if self._urgent_total > 0:
            self._urgent_badge.setText(str(self._urgent_total))
            self._urgent_badge.setToolTip(self._urgent_tooltip)
            self._urgent_badge.setVisible(True)
            self._btn_fallback_return.setText(
                label if show_quick_wb else f"{label} ({self._urgent_total})"
            )
            self._btn_fallback_wb.setText(f"工作台 ({self._urgent_total})")
        else:
            self._urgent_badge.setVisible(False)
            self._btn_fallback_return.setText(label)
            self._btn_fallback_wb.setText("工作台")

        dir_collapsed = not self._shell.directory_visible
        focus_safe_set_visible(
            self._btn_fallback_return,
            dir_collapsed,
            fallback_focus=self._btn_toggle_dir,
        )
        focus_safe_set_visible(
            self._btn_fallback_wb,
            dir_collapsed and show_quick_wb,
            fallback_focus=self._btn_toggle_dir,
        )

    def _on_directory_toggled(self, _visible: bool) -> None:
        self._sync_return_buttons()

    def _on_drawer_toggled(self, open_state: bool) -> None:
        self._btn_drawer.setProperty(
            "variant", "primary" if open_state else "native_subtle"
        )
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
    # Project Grouping: Batch Mode, Context Menu, Out-of-Scope Notice & Dialogs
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
            self._selected_session_ids.clear()
        self._btn_batch_mode.setText("完成" if enabled else "整理")
        self._btn_batch_mode.setProperty(
            "variant", "native_subtle" if enabled else "ghost"
        )
        self._btn_batch_mode.style().unpolish(self._btn_batch_mode)
        self._btn_batch_mode.style().polish(self._btn_batch_mode)
        focus_safe_set_visible(
            self._dir_batch_bar, enabled, fallback_focus=self._btn_batch_mode
        )
        self._render_directory_page(preserve_id=self._active_session_id)

    def _on_session_item_changed(self, item: QListWidgetItem) -> None:
        if not self._batch_mode:
            return
        self._batch_click.mark_item_changed()
        sid = str(item.data(Qt.ItemDataRole.UserRole) or "")
        if not sid:
            return
        if item.checkState() == Qt.CheckState.Checked:
            self._selected_session_ids.add(sid)
        else:
            self._selected_session_ids.discard(sid)
        self._sync_batch_bar()

    def _on_session_item_clicked(self, item: QListWidgetItem) -> None:
        if not self._batch_mode:
            return
        sid = str(item.data(Qt.ItemDataRole.UserRole) or "")
        if not sid:
            return
        self._batch_click.toggle_on_click(
            lambda: item.setCheckState(
                Qt.CheckState.Unchecked
                if sid in self._selected_session_ids
                else Qt.CheckState.Checked
            )
        )

    def _select_current_dir_page(self) -> None:
        if not self._batch_mode:
            return
        for s in self._current_dir_page_slice():
            sid = str((s.get("session") or {}).get("id") or "")
            if sid:
                self._selected_session_ids.add(sid)
        self._render_directory_page(preserve_id=self._active_session_id)

    def _clear_batch_selection(self) -> None:
        self._selected_session_ids.clear()
        self._render_directory_page(preserve_id=self._active_session_id)

    def _sync_batch_bar(self) -> None:
        page_ids = {
            str((s.get("session") or {}).get("id") or "")
            for s in self._current_dir_page_slice()
        }
        in_page = len(self._selected_session_ids & page_ids)
        cur_proj = self._projects_snapshot.by_id(self._project_scope.project_id)
        self._dir_batch_bar.update_state(
            total_selected=len(self._selected_session_ids),
            in_page_selected=in_page,
            in_single_project=(
                self._project_scope.kind == "project" and cur_proj is not None
            ),
            project_name=cur_proj.name if cur_proj else "",
        )

    def _update_out_of_scope_notice(self) -> None:
        if self._external_notice_active:
            return
        sid = self._active_session_id
        item = self._active_session_item
        if not sid or item is None or self._project_scope.kind == "all":
            self._scope_notice_bar.clear_notice()
            return

        proj_ids = {
            p["id"] for p in parse_project_refs(item, context=f"原生会话 ({sid})")
        }
        if self._project_scope.kind == "unassigned":
            in_scope = len(proj_ids) == 0
        else:
            in_scope = self._project_scope.project_id in proj_ids
        if in_scope:
            self._scope_notice_bar.clear_notice()
            return

        sname = str((item.get("session") or {}).get("name") or sid)
        cur_proj = self._projects_snapshot.by_id(self._project_scope.project_id)
        scope_lbl = (
            "未分组"
            if self._project_scope.kind == "unassigned"
            else (cur_proj.name if cur_proj else str(self._project_scope.project_id))
        )
        actions: list[tuple[str, Callable[[], None]]] = [
            (
                "切至「全部」",
                lambda: self._emit_project_scope_change(ProjectScope.all_items()),
            )
        ]
        if self._can_manage_projects and cur_proj is not None:
            pid = cur_proj.id
            actions.append(
                (
                    f"加入「{cur_proj.name}」",
                    lambda target_pid=pid, target_sid=sid: (
                        self._quick_add_session_to_project(target_sid, target_pid)
                    ),
                )
            )
        self._scope_notice_bar.show_notice(
            f"当前查看的「{sname}」不在「{scope_lbl}」范围内（当前项目作用域未改变）。",
            tone="warn",
            actions=actions,
        )

    def _quick_add_session_to_project(self, session_id: str, project_id: str) -> None:
        op_id = generate_operation_id("op_prj_asg")
        self._dispatcher.submit(
            lambda: self._api.assign_control_projects(
                operation_id=op_id,
                add_project_ids=[project_id],
                session_ids=[session_id],
            ),
            on_success=lambda _r: self._notify_projects_mutated(None),
            on_error=lambda e: QMessageBox.warning(
                self, "加入项目失败", format_client_error(e)
            ),
        )

    def _show_session_context_menu(self, pos: QPoint) -> None:
        if not self._can_manage_projects:
            return
        item = self._session_list.itemAt(pos)
        if item is None:
            return
        sid = str(item.data(Qt.ItemDataRole.UserRole) or "")
        if not sid:
            return
        menu = QMenu(self._session_list)
        act_join = QAction("加入项目…", menu)
        act_join.triggered.connect(
            lambda _c=False, s_id=sid: self._open_join_dialog_for_sessions([s_id])
        )
        menu.addAction(act_join)

        act_manage = QAction("管理所属项目…", menu)
        act_manage.triggered.connect(
            lambda _c=False, s_id=sid: self._open_manage_projects_for_session(s_id)
        )
        menu.addAction(act_manage)

        cur_proj = self._projects_snapshot.by_id(self._project_scope.project_id)
        if self._project_scope.kind == "project" and cur_proj is not None:
            menu.addSeparator()
            act_move = QAction(f"从「{cur_proj.name}」移至…", menu)
            act_move.triggered.connect(
                lambda _c=False, s_id=sid: self._open_move_dialog_for_sessions([s_id])
            )
            menu.addAction(act_move)

            act_rem = QAction(f"移出「{cur_proj.name}」", menu)
            act_rem.triggered.connect(
                lambda _c=False, s_id=sid: self._remove_sessions_from_current_project(
                    [s_id]
                )
            )
            menu.addAction(act_rem)

        menu.exec(self._session_list.mapToGlobal(pos))

    def _open_manage_projects_for_session(self, session_id: str) -> None:
        if not self._can_manage_projects:
            return
        rec = self._find_session_item(session_id)
        if rec is None:
            return
        title = str((rec.get("session") or {}).get("name") or session_id)
        initial_ids = {
            p["id"] for p in parse_project_refs(rec, context=f"原生会话 ({session_id})")
        }
        dlg = ManageMembershipsDialog(
            api=self._api,
            dispatcher=self._dispatcher,
            snapshot=self._projects_snapshot,
            target_kind="session",
            target_id=session_id,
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
        ids = sorted(self._selected_session_ids)
        if ids:
            self._open_join_dialog_for_sessions(ids)

    def _batch_move_selected(self) -> None:
        ids = sorted(self._selected_session_ids)
        if ids:
            self._open_move_dialog_for_sessions(ids)

    def _batch_remove_selected(self) -> None:
        ids = sorted(self._selected_session_ids)
        if ids:
            self._remove_sessions_from_current_project(ids)

    def _open_join_dialog_for_sessions(self, session_ids: list[str]) -> None:
        if not self._can_manage_projects or not session_ids:
            return
        summary = (
            f"批量将已选的 {len(session_ids)} 个协作者会话加入项目"
            if len(session_ids) > 1
            else f"将协作者会话 ({session_ids[0]}) 加入项目"
        )
        dlg = AssignToProjectDialog(
            api=self._api,
            dispatcher=self._dispatcher,
            snapshot=self._projects_snapshot,
            mode="add",
            session_ids=session_ids,
            summary_text=summary,
            parent=self,
        )
        try:
            if dlg.exec() == QDialog.DialogCode.Accepted:
                self._selected_session_ids.clear()
                self._sync_batch_bar()
                switch_pid = dlg.target_project_id if dlg.switch_to_created else None
                self._notify_projects_mutated(switch_pid)
        finally:
            dlg.deleteLater()

    def _open_move_dialog_for_sessions(self, session_ids: list[str]) -> None:
        if not self._can_manage_projects or not session_ids:
            return
        cur_proj = self._projects_snapshot.by_id(self._project_scope.project_id)
        if cur_proj is None:
            return
        summary = (
            f"将已选的 {len(session_ids)} 个协作者会话从「{cur_proj.name}」移至其他项目"
            if len(session_ids) > 1
            else f"将所选协作者会话从「{cur_proj.name}」移至其他项目"
        )
        dlg = AssignToProjectDialog(
            api=self._api,
            dispatcher=self._dispatcher,
            snapshot=self._projects_snapshot,
            mode="move",
            session_ids=session_ids,
            source_project=cur_proj,
            summary_text=summary,
            parent=self,
        )
        try:
            if dlg.exec() == QDialog.DialogCode.Accepted:
                self._selected_session_ids.clear()
                self._sync_batch_bar()
                self._notify_projects_mutated(None)
        finally:
            dlg.deleteLater()

    def _remove_sessions_from_current_project(self, session_ids: list[str]) -> None:
        if not self._can_manage_projects or not session_ids:
            return
        cur_proj = self._projects_snapshot.by_id(self._project_scope.project_id)
        if cur_proj is None:
            return
        only_this = 0
        for sid in session_ids:
            rec = self._find_session_item(sid)
            if (
                rec is not None
                and len(parse_project_refs(rec, context=f"原生会话 ({sid})")) <= 1
            ):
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
                f"确定将所选的 {len(session_ids)} 个协作者会话移出「{cur_proj.name}」吗？\n\n"
                f"{note}\n此操作仅解除项目关联，不会关闭或删除会话。",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        op_id = generate_operation_id("op_prj_rem")
        self._dispatcher.submit(
            lambda: self._api.assign_control_projects(
                operation_id=op_id,
                remove_project_ids=[cur_proj.id],
                session_ids=session_ids,
            ),
            on_success=lambda _r: (
                self._selected_session_ids.clear(),
                self._sync_batch_bar(),
                self._notify_projects_mutated(None),
            ),
            on_error=lambda e: QMessageBox.warning(
                self, "移出项目失败", format_client_error(e)
            ),
        )
