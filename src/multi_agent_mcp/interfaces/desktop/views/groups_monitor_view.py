"""StarLink V2 CollaborationSpace: single-nav left chat directory, wide PlainText reading stage,
explicit cursor pagination with real page numbers, four-state reading continuity, and on-demand right inspector drawer."""

from __future__ import annotations

import base64
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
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
    ElidedLabel,
    format_ts_ms,
    plain_label,
)
from multi_agent_mcp.interfaces.desktop.views.collab_widgets import (
    AttachmentPreviewDialog,
    CollabInspectorDrawer,
    CollabMessageRow,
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

_DIRECTORY_FETCH_LIMIT = 200
_DIRECTORY_BATCH_STEP = 30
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

        if on_return_to_workbench is not None:
            self.return_to_workbench_requested.connect(on_return_to_workbench)
        if on_open_native_conversation is not None:
            self.open_native_conversation_requested.connect(on_open_native_conversation)

        # Directory state (single limit=200 fetch + batch display; NEVER uses /control/groups after_id!)
        self._has_loaded_once: bool = False
        self._groups: list[dict[str, Any]] = []
        self._visible_batch_size: int = _DIRECTORY_BATCH_STEP
        self._chat_kind_filter: str = "all" if self._can_observe_direct else "group"
        self._unread_chats: set[str] = set()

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
            parent=self,
        )
        self._drawer.close_requested.connect(lambda: self._shell.set_drawer_open(False))
        self._drawer.open_native_requested.connect(self._on_member_open_native)
        self._drawer.transfer_owner_requested.connect(self._emergency_transfer_owner)
        self._drawer.reset_wakeup_requested.connect(self._reset_wakeup_guard)
        self._drawer.dissolve_group_requested.connect(self._emergency_dissolve)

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
        bl.addLayout(title_row)

        if not self._can_observe_direct:
            bl.addWidget(
                plain_label(
                    "单聊隐私模式已启用：仅展示群聊，单聊不可见。",
                    object_name="Muted",
                    word_wrap=True,
                )
            )

        self._search_edit = QLineEdit()
        self._search_edit.setPlaceholderText(
            "搜索聊天名称..." if self._can_observe_direct else "搜索群名称..."
        )
        self._search_edit.setClearButtonEnabled(True)
        self._search_edit.returnPressed.connect(self.refresh_all)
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

        self._status_combo = QComboBox()
        self._status_combo.addItem("全部状态", None)
        self._status_combo.addItem("活跃", "active")
        self._status_combo.addItem("已关闭", "closed")
        self._status_combo.currentIndexChanged.connect(lambda _i: self.refresh_all())
        bl.addWidget(self._status_combo)

        self._group_list = QListWidget()
        self._group_list.setWordWrap(True)
        self._group_list.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self._group_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self._group_list.currentRowChanged.connect(self._on_group_selected)
        bl.addWidget(self._group_list, 1)

        self._btn_more_groups = QPushButton("显示更多会话")
        self._btn_more_groups.setProperty("variant", "subtle")
        self._btn_more_groups.setVisible(False)
        self._btn_more_groups.clicked.connect(self._reveal_more_groups)
        bl.addWidget(self._btn_more_groups)

        self._ceiling_lbl = plain_label(
            "已达单次服务端检索上限 200 条；如需查找更早会话，请使用搜索或类型/状态筛选。",
            object_name="WarningBanner",
            word_wrap=True,
        )
        self._ceiling_lbl.setVisible(False)
        bl.addWidget(self._ceiling_lbl)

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
        self._chat_kind_filter = kind
        for k_val, btn in self._kind_buttons.items():
            btn.setProperty("selected", "true" if k_val == kind else "false")
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        self.refresh_all()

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
        if idx >= self._visible_batch_size:
            self._visible_batch_size = idx + 1
            self._rebuild_directory_items(preserve_id=str(target_cid))
        self._group_list.setCurrentRow(idx)
        return True

    def clear_state(self) -> None:
        self._has_loaded_once = False
        self._list_seq += 1
        self._detail_seq += 1
        self._msg_seq += 1
        self._incr_seq += 1
        self._scroll_tracker.cancel()
        self._groups = []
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
    # Directory Loading & Batch Reveal (Single limit=200 Fetch, NO after_id)
    # ------------------------------------------------------------------

    def _fetch_directory(self, *, silent: bool) -> None:
        self._list_seq += 1
        seq = self._list_seq
        kind_val = self._chat_kind_filter if self._can_observe_direct else "group"
        status_val = self._status_combo.currentData()
        keyword = self._search_edit.text().strip() or None

        def _work() -> dict[str, Any]:
            return self._api.list_control_groups(
                chat_kind=kind_val,
                status=status_val,
                keyword=keyword,
                limit=_DIRECTORY_FETCH_LIMIT,
            )

        def _ok(res: dict[str, Any]) -> None:
            if seq != self._list_seq:
                return
            self._apply_groups_list(res, silent=silent)

        def _err(exc: BaseException) -> None:
            if seq != self._list_seq:
                return
            if not silent:
                self._chat_meta_lbl.setText(
                    f"加载会话列表失败：{format_client_error(exc)}"
                )

        self._dispatcher.submit(_work, on_success=_ok, on_error=_err)

    def _apply_groups_list(self, res: dict[str, Any], *, silent: bool = False) -> None:
        self._has_loaded_once = True
        if silent:
            previous = {
                item["chat"]["id"]: item.get("message_count") for item in self._groups
            }
            for item in res["groups"]:
                cid = item["chat"]["id"]
                prior_count = previous.get(cid)
                if (
                    cid != self._active_chat_id
                    and prior_count is not None
                    and item["message_count"] > prior_count
                ):
                    self._unread_chats.add(cid)
        self._groups = list(res.get("groups") or [])
        if not silent:
            self._visible_batch_size = max(
                _DIRECTORY_BATCH_STEP, self._visible_batch_size
            )
        prev_id = self._active_chat_id
        restore_row = self._rebuild_directory_items(preserve_id=prev_id)

        fetched_count = len(self._groups)
        self._dir_count_lbl.setText(
            f"{fetched_count}+"
            if fetched_count >= _DIRECTORY_FETCH_LIMIT
            else f"{fetched_count} 项"
        )
        self._ceiling_lbl.setVisible(fetched_count >= _DIRECTORY_FETCH_LIMIT)

        if silent:
            if prev_id and restore_row < 0:
                # Active chat disappeared (e.g. dissolved or filtered out)
                if self._groups:
                    self._group_list.setCurrentRow(0)
                else:
                    self._handle_empty_directory()
            elif prev_id is None and self._groups:
                # Previously empty directory now has a newly created chat -> enter it cleanly!
                self._group_list.setCurrentRow(0)
            return

        if restore_row >= 0:
            self._group_list.setCurrentRow(restore_row)
            self._reload_active_group_latest()
        elif self._groups:
            self._group_list.setCurrentRow(0)
        else:
            self._handle_empty_directory()

    def _rebuild_directory_items(self, *, preserve_id: str | None) -> int:
        shown = self._groups[: self._visible_batch_size]
        restore_row = -1
        if preserve_id:
            full_idx = self._find_group_index(preserve_id)
            if full_idx >= len(shown) and full_idx >= 0:
                self._visible_batch_size = full_idx + 1
                shown = self._groups[: self._visible_batch_size]

        self._group_list.blockSignals(True)
        self._group_list.clear()
        for idx, g in enumerate(shown):
            item, cid = self._format_group_list_item(g)
            self._group_list.addItem(item)
            if preserve_id and cid == preserve_id:
                restore_row = idx
        if restore_row >= 0:
            self._group_list.setCurrentRow(restore_row)
        self._group_list.blockSignals(False)

        remaining = len(self._groups) - len(shown)
        if remaining > 0:
            self._btn_more_groups.setText(
                f"显示更多会话（已显示 {len(shown)} / 已取 {len(self._groups)}）"
            )
            self._btn_more_groups.setVisible(True)
        else:
            self._btn_more_groups.setVisible(False)
        return restore_row

    def _reveal_more_groups(self) -> None:
        self._visible_batch_size += _DIRECTORY_BATCH_STEP
        self._rebuild_directory_items(preserve_id=self._active_chat_id)

    def _find_group_index(self, chat_id: str) -> int:
        for idx, g in enumerate(self._groups):
            cid = str((g.get("chat") or {}).get("id") or "")
            if cid == chat_id:
                return idx
        return -1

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
                f"{agents_line} · {msg_cnt} 消息{status_tag}{cool}{preview_line}"
            )
        else:
            line = (
                f"{unread_dot}{kind_badge} {title}{ts_suffix}\n"
                f"{m_cnt} 成员 · {msg_cnt} 消息{inv_tag}{status_tag}{cool}{preview_line}"
            )

        item = QListWidgetItem(line)
        item.setToolTip(f"{title} ({cid})")
        item.setData(Qt.ItemDataRole.UserRole, cid)
        return item, cid

    def _handle_empty_directory(self) -> None:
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
        self._chat_title_lbl.setText(
            "当前尚无协作会话" if self._can_observe_direct else "当前尚无群聊"
        )
        self._chat_meta_lbl.setText(
            "当任意 Agent 通过 MCP 创建单聊或群聊后，将自动出现在这里。"
            if self._can_observe_direct
            else "当任意 Agent 通过 MCP 建群后，将自动出现在这里。"
        )
        self._inspected_sessions = None
        self._drawer.clear_detail()
        self._update_pager_ui()
        self._render_empty_stage(
            "当前暂无可观测会话",
            "调整筛选条件，或等待协作 Agent 创建群聊/单聊后刷新查看。",
        )

    # ------------------------------------------------------------------
    # Active Chat Selection, Detail & Explicit Cursor Pagination
    # ------------------------------------------------------------------

    def _on_group_selected(self, row: int) -> None:
        if 0 <= row < len(self._groups):
            cid = str((self._groups[row].get("chat") or {}).get("id") or "")
            if cid:
                changed = cid != self._active_chat_id
                self._active_chat_id = cid
                self._unread_chats.discard(cid)
                if changed:
                    # Immediately cancel in-flight callbacks & wipe old chat content/actions so slow switches never leak
                    self._detail_seq += 1
                    self._msg_seq += 1
                    self._incr_seq += 1
                    self._scroll_tracker.cancel()
                    self._active_detail = None
                    self._messages = []
                    self._row_widgets.clear()
                    self._clear_msg_layout()
                    self._inspected_sessions = None
                    self._drawer.clear_detail()
                    self._cooldown_pill.setVisible(False)
                    self._has_more_before = False
                    self._has_more_after = False
                    self._total_count = 0
                    self._page_start_idx = 0
                    self._page_end_idx = 0
                    self._current_page_num = 1
                    self._page_num_known = True
                    self._is_latest_page = True
                    self._latest_known_message_id = None
                    self._pending_restore_scroll = None
                    self._btn_drawer.setText("成员与详情")
                    self._update_pager_ui()
                self._active_keyword = ""
                self._active_sender_name = ""
                with QSignalBlocker(self._sender_filter_combo):
                    self._sender_filter_combo.setCurrentIndex(0)
                self._msg_keyword_edit.clear()
                self._pending_new_count = 0
                self._hide_continuity_pill()
                self._reload_active_group_latest()
                return
        self._handle_empty_directory()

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
            return self._api.get_control_group_detail(chat_id=chat_id)

        def _ok(detail: dict[str, Any]) -> None:
            if seq != self._detail_seq or chat_id != self._active_chat_id:
                return
            self._active_detail = detail
            self._apply_detail_ui(detail)

        def _err(exc: BaseException) -> None:
            if seq != self._detail_seq or chat_id != self._active_chat_id:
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
                for row in fetch_all_sessions(self._api, active_only=False)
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
