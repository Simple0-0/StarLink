"""AgentSession directory with 7-column V2 table, three independent status dimensions, detail card, and NativeSpace deep-link."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QAction, QHideEvent, QResizeEvent, QShowEvent
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from multi_agent_mcp.interfaces.desktop.api_client import (
    ApiClientError,
    DesktopApiClient,
    generate_operation_id,
)
from multi_agent_mcp.interfaces.desktop.contracts import ExecutionStatus
from multi_agent_mcp.interfaces.desktop.dialogs.driver_options_widget import (
    format_session_runtime_summary,
)
from multi_agent_mcp.interfaces.desktop.dialogs.project_dialogs import (
    AssignToProjectDialog,
    ManageMembershipsDialog,
)
from multi_agent_mcp.interfaces.desktop.dialogs.resume_recovery_dialog import (
    ResumeRecoveryDialog,
)
from multi_agent_mcp.interfaces.desktop.dialogs.session_dialog import (
    ImportConversationsDialog,
    QuickSwitchModelModeDialog,
    SessionFormDialog,
)
from multi_agent_mcp.interfaces.desktop.dialogs.ticket_dialog import (
    IssueTicketDialog,
    TicketRevealDialog,
)
from multi_agent_mcp.interfaces.desktop.sse_worker import (
    AsyncTaskDispatcher,
    format_client_error,
)
from multi_agent_mcp.interfaces.desktop.theme import (
    FlowLayout,
    make_status_item,
    make_table_item,
    plain_label,
    style_table,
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
    focus_safe_set_visible,
)
from multi_agent_mcp.interfaces.desktop.views.session_presentation import (
    compact_session_status,
    fetch_all_sessions,
    format_execution_status,
    format_lifecycle_status,
    format_reachability,
    format_wakeup_mode,
)

EXECUTION_STATUS_COL = 3
_SESSIONS_PAGE_SIZE = 50
_ACTIVE_EXECUTION = frozenset(
    {
        ExecutionStatus.RUNNING.value,
        ExecutionStatus.WAITING_APPROVAL.value,
        ExecutionStatus.WAITING_INPUT.value,
        ExecutionStatus.WAITING_INTERACTION.value,
    }
)

_INTERACTION_KIND_SHORT: dict[str, str] = {
    "permission": "授权",
    "user_input": "提问",
}


def _format_runtime_interaction_cell(ri: dict[str, Any]) -> tuple[str, str, str | None]:
    """Return `(short_label, full_tooltip, status_tone_or_none)` sized for 980px 150% DPI."""
    pending = int(ri.get("pending_count", 0))
    static_kinds = [str(x) for x in (ri.get("static_interaction_kinds") or [])]
    active_kinds = [str(x) for x in (ri.get("active_interaction_kinds") or [])]

    def _zh_join(kinds: list[str]) -> str:
        return "/".join(_INTERACTION_KIND_SHORT.get(k, k) for k in kinds)

    if pending > 0:
        return f"待答 {pending}", f"当前有 {pending} 条待处理原生交互", "warn"
    if ri.get("runtime_active"):
        if active_kinds:
            return (
                f"激活·{_zh_join(active_kinds)}",
                "已激活原生交互：" + ", ".join(active_kinds),
                None,
            )
        return "已驻留", "已驻留（当前无活跃交互通道）", None
    if static_kinds:
        return (
            _zh_join(static_kinds),
            "支持原生交互：" + ", ".join(static_kinds),
            None,
        )
    return "-", "不支持原生交互", None


class SessionsView(QWidget):
    """Manages AgentSession principals with 3 independent status facts (wakeup_mode / reachability / execution_status) and technical detail card."""

    def __init__(
        self,
        *,
        api: DesktopApiClient,
        dispatcher: AsyncTaskDispatcher,
        capabilities: dict[str, bool],
        mcp_url: str = "http://127.0.0.1:8765/mcp/",
        on_open_native_conversation: Callable[[str], None] | None = None,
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
        self._mcp_url = mcp_url
        self._on_open_native = on_open_native_conversation
        self._on_project_scope_changed = on_project_scope_changed
        self._on_create_project_requested = on_create_project_requested
        self._on_manage_projects_requested = on_manage_projects_requested
        self._on_projects_mutated = on_projects_mutated

        self._sessions: list[dict[str, Any]] = []
        self._page_sessions: list[dict[str, Any]] = []
        self._agents: list[dict[str, Any]] = []
        self._pending_select_id: str | None = None
        self._out_of_scope_session: dict[str, Any] | None = None
        self._project_scope: ProjectScope = ProjectScope.all_items()
        self._projects_snapshot: ProjectsSnapshot = ProjectsSnapshot()
        self._dir_page_index: int = 0
        self._batch_mode: bool = False
        self._selected_session_ids: set[str] = set()
        self._load_seq: int = 0
        self._locate_seq: int = 0
        self._creating_session: bool = False

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(250)
        self._search_timer.timeout.connect(self._on_filter_changed)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(plain_label("协作者会话管理", object_name="PageTitle"))
        top.addStretch(1)

        self._btn_create = QPushButton("+ 创建会话", self)
        self._btn_create.setProperty("variant", "primary")
        self._btn_create.clicked.connect(self._create_session)
        top.addWidget(self._btn_create)
        self._btn_create.setVisible(bool(capabilities.get("can_manage_sessions")))

        self._btn_import = QPushButton("扫描并导入对话", self)
        self._btn_import.clicked.connect(self._import_conversation)
        top.addWidget(self._btn_import)
        self._btn_import.setVisible(bool(capabilities.get("can_inspect_conversations")))

        self._btn_connect = QPushButton("连接原生服务", self)
        self._btn_connect.clicked.connect(self._connect_native)
        top.addWidget(self._btn_connect)
        self._btn_connect.setVisible(bool(capabilities.get("can_operate_runtime")))

        btn_ref = QPushButton("刷新", self)
        btn_ref.clicked.connect(self.refresh)
        top.addWidget(btn_ref)
        root.addLayout(top)

        # Unified 36px Filter Strip: ProjectScopePicker + Keyword + Status + Batch Organize toggle
        filter_row = QHBoxLayout()
        filter_row.setSpacing(8)

        self._project_picker = ProjectScopePicker(
            count_kind="session",
            can_manage_projects=self._can_manage_projects,
            parent=self,
        )
        self._project_picker.setMinimumWidth(190)
        self._project_picker.setMaximumWidth(250)
        self._project_picker.scope_changed.connect(self._emit_project_scope_change)
        self._project_picker.create_project_requested.connect(self._emit_create_project)
        self._project_picker.manage_projects_requested.connect(
            self._emit_manage_projects
        )
        filter_row.addWidget(self._project_picker)
        self._project_picker.setVisible(self._can_manage_projects)

        self._search_edit = QLineEdit(self)
        self._search_edit.setPlaceholderText(
            "按名称、Session ID、执行环境、模型或外部对话搜索..."
        )
        self._search_edit.setClearButtonEnabled(True)
        self._search_edit.textChanged.connect(lambda _t: self._search_timer.start())
        self._search_edit.returnPressed.connect(self._on_filter_changed)
        filter_row.addWidget(self._search_edit, 1)

        self._status_combo = QComboBox(self)
        self._status_combo.addItem("全部状态", "all")
        self._status_combo.addItem("仅活跃", "busy")
        self._status_combo.addItem("未关闭", "open")
        self._status_combo.setToolTip(
            "仅活跃包含执行中和等待交互的会话。未关闭还包含空闲和离线会话。"
        )
        self._status_combo.currentIndexChanged.connect(self._reset_directory_page)
        filter_row.addWidget(self._status_combo)

        self._btn_batch_mode = QPushButton("批量整理", self)
        self._btn_batch_mode.setProperty("variant", "subtle")
        self._btn_batch_mode.setToolTip("批量勾选会话整理项目归属")
        self._btn_batch_mode.clicked.connect(self._toggle_batch_mode)
        filter_row.addWidget(self._btn_batch_mode)
        self._btn_batch_mode.setVisible(self._can_manage_projects)
        root.addLayout(filter_row)

        self._scope_notice_bar = ProjectScopeNoticeBar(self)
        root.addWidget(self._scope_notice_bar)

        self._actions_bar = QWidget(self)
        actions = FlowLayout(self._actions_bar, margin=0, h_spacing=8, v_spacing=6)
        actions.addWidget(plain_label("选中项操作：", object_name="Muted"))

        self._btn_issue_ticket = QPushButton("签发手工票据", self._actions_bar)
        self._btn_issue_ticket.clicked.connect(self._issue_ticket_for_selected)
        actions.addWidget(self._btn_issue_ticket)
        self._btn_issue_ticket.setVisible(bool(capabilities.get("can_manage_tickets")))

        self._btn_switch_model = QPushButton("模型 / 模式", self._actions_bar)
        self._btn_switch_model.clicked.connect(self._switch_model_mode_selected)
        actions.addWidget(self._btn_switch_model)
        self._btn_switch_model.setVisible(bool(capabilities.get("can_manage_sessions")))

        self._btn_edit = QPushButton("编辑 / 工作区", self._actions_bar)
        self._btn_edit.clicked.connect(self._edit_selected)
        actions.addWidget(self._btn_edit)
        self._btn_edit.setVisible(bool(capabilities.get("can_manage_sessions")))

        self._btn_probe_ws = QPushButton("探测工作目录", self._actions_bar)
        self._btn_probe_ws.clicked.connect(self._probe_selected_workspace)
        actions.addWidget(self._btn_probe_ws)
        self._btn_probe_ws.setVisible(bool(capabilities.get("can_operate_runtime")))

        self._btn_open_native = QPushButton("打开原生对话 ↗", self._actions_bar)
        self._btn_open_native.setProperty("variant", "native_subtle")
        self._btn_open_native.clicked.connect(self._open_native_conversation)
        actions.addWidget(self._btn_open_native)
        self._btn_open_native.setVisible(
            bool(capabilities.get("can_inspect_private_history"))
        )

        self._btn_reset_resume = QPushButton("关联 / 重置续接凭证", self._actions_bar)
        self._btn_reset_resume.clicked.connect(self._reset_resume_secret_selected)
        actions.addWidget(self._btn_reset_resume)
        self._btn_reset_resume.setVisible(
            bool(capabilities.get("can_recover_session_identity"))
        )

        self._btn_close = QPushButton("关闭会话", self._actions_bar)
        self._btn_close.clicked.connect(self._close_selected)
        actions.addWidget(self._btn_close)
        self._btn_close.setVisible(bool(capabilities.get("can_manage_sessions")))

        self._btn_delete = QPushButton("删除会话", self._actions_bar)
        self._btn_delete.setProperty("variant", "danger")
        self._btn_delete.clicked.connect(self._delete_selected)
        actions.addWidget(self._btn_delete)
        self._btn_delete.setVisible(bool(capabilities.get("can_manage_sessions")))
        root.addWidget(self._actions_bar)

        self._dir_batch_bar = DirBatchBar(parent=self)
        self._dir_batch_bar.select_page_clicked.connect(self._select_current_page)
        self._dir_batch_bar.clear_selection_clicked.connect(self._clear_batch_selection)
        self._dir_batch_bar.join_clicked.connect(self._batch_join_selected)
        self._dir_batch_bar.move_clicked.connect(self._batch_move_selected)
        self._dir_batch_bar.remove_clicked.connect(self._batch_remove_selected)
        self._dir_batch_bar.done_clicked.connect(lambda: self.set_batch_mode(False))
        root.addWidget(self._dir_batch_bar)

        # V2 7-column main table: dedicated responsive column sizing for 980-1360px at 100%-150% DPI
        self._table = QTableWidget(0, 7)
        self._table.setHorizontalHeaderLabels(
            [
                "协作者会话",
                "接收方式",
                "连接状态",
                "执行状态",
                "执行环境",
                "模型 / 模式",
                "运行交互",
            ]
        )
        style_table(self._table)
        self._table.setWordWrap(True)
        self._table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self._table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        row_h = max(48, self._table.fontMetrics().lineSpacing() * 2 + 14)
        self._table.verticalHeader().setDefaultSectionSize(row_h)
        header = self._table.horizontalHeader()
        header.setSectionsClickable(True)
        header.setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        header.setSortIndicatorShown(True)
        header.setCursor(Qt.CursorShape.PointingHandCursor)
        header.sortIndicatorChanged.connect(self._reset_directory_page)
        for col in range(self._table.columnCount()):
            item = self._table.horizontalHeaderItem(col)
            item.setToolTip(f"按{item.text()}排序，再次点击反向排序")
        header.setMinimumSectionSize(52)
        header.setStretchLastSection(False)
        for col in range(7):
            header.setSectionResizeMode(
                col,
                QHeaderView.ResizeMode.Stretch
                if col == 5
                else QHeaderView.ResizeMode.Interactive,
            )
        self._sync_table_column_widths()
        self._table.currentCellChanged.connect(self._on_row_changed)
        self._table.itemChanged.connect(self._on_table_item_changed)
        self._table.cellClicked.connect(self._on_table_cell_clicked)
        self._batch_click = BatchCheckClickCoordinator(self._table.viewport(), self)
        if self._can_manage_projects:
            self._table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            self._table.customContextMenuRequested.connect(
                self._show_session_context_menu
            )
        root.addWidget(self._table, 1)

        self._dir_pager = DirectoryPagerBar(self)
        self._dir_pager.prev_clicked.connect(self._dir_prev_page)
        self._dir_pager.next_clicked.connect(self._dir_next_page)
        root.addWidget(self._dir_pager)

        # Bottom Technical Detail Card for selected session
        self._detail_card = QFrame(self)
        self._detail_card.setObjectName("CardMuted")
        dc_lay = QVBoxLayout(self._detail_card)
        dc_lay.setContentsMargins(12, 10, 12, 10)
        dc_lay.setSpacing(4)

        dc_hdr = QHBoxLayout()
        dc_hdr.setSpacing(8)
        self._detail_title_lbl = plain_label(
            "选中会话技术详情", object_name="SectionTitle"
        )
        dc_hdr.addWidget(self._detail_title_lbl, 1)
        self._btn_detail_manage_projects = QPushButton("管理归属…", self._detail_card)
        self._btn_detail_manage_projects.setProperty("variant", "subtle")
        self._btn_detail_manage_projects.setProperty("compact", "true")
        self._btn_detail_manage_projects.setEnabled(False)
        self._btn_detail_manage_projects.setVisible(self._can_manage_projects)
        self._btn_detail_manage_projects.clicked.connect(
            self._manage_projects_for_selected
        )
        dc_hdr.addWidget(self._btn_detail_manage_projects)
        self._detail_status_pill = plain_label("", object_name="StatusPillMuted")
        self._detail_status_pill.setVisible(False)
        dc_hdr.addWidget(self._detail_status_pill)
        dc_lay.addLayout(dc_hdr)

        self._detail_meta_lbl = plain_label(
            "在上方列表选中一个协作者会话，以查看 Session ID、外部原生对话 ID、工作目录、公开策略与职责说明。",
            object_name="Muted",
            word_wrap=True,
            selectable=True,
        )
        dc_lay.addWidget(self._detail_meta_lbl)
        root.addWidget(self._detail_card)

        self._loading = False
        self._refresh_requested = False
        self._status_timer = QTimer(self)
        self._status_timer.setInterval(4000)
        self._status_timer.timeout.connect(self._poll_status)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._sync_table_column_widths()
        self._status_timer.start()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._sync_table_column_widths()

    def _sync_table_column_widths(self) -> None:
        """Keep all 7 columns strictly within the viewport width across 980px-1360px & 100%-150% DPI."""
        vp_w = self._table.viewport().width()
        if vp_w <= 0:
            vp_w = max(720, self.width() - 32)
        if vp_w <= 820:
            # Compact 980x620 (incl. 150% DPI where viewport ~762px): fixed sum 586px, col 5 stretches ~176px
            fixed = {0: 152, 1: 80, 2: 102, 3: 72, 4: 96, 6: 84}
        else:
            fixed = {0: 176, 1: 92, 2: 118, 3: 80, 4: 116, 6: 96}
        # Scale down gently if viewport is even narrower so sum + col5 never overflows
        fixed_sum = sum(fixed.values())
        min_model_w = 120
        if fixed_sum + min_model_w > vp_w and fixed_sum > 0:
            ratio = max(0.7, (vp_w - min_model_w) / float(fixed_sum))
            fixed = {c: max(54, int(w * ratio)) for c, w in fixed.items()}
        for col, width in fixed.items():
            self._table.setColumnWidth(col, width)

    def hideEvent(self, event: QHideEvent) -> None:
        self._status_timer.stop()
        super().hideEvent(event)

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

    def clear_state(self) -> None:
        self._load_seq += 1
        self._locate_seq += 1
        self._sessions = []
        self._page_sessions = []
        self._pending_select_id = None
        self._out_of_scope_session = None
        self._dir_page_index = 0
        self._selected_session_ids.clear()
        self.set_batch_mode(False)
        self._project_scope = ProjectScope.all_items()
        self._projects_snapshot = ProjectsSnapshot()
        self._project_picker.set_state(
            snapshot=self._projects_snapshot, scope=self._project_scope
        )
        self._scope_notice_bar.clear_notice()
        self._table.setRowCount(0)
        self._dir_pager.set_state(info_text="0 项", can_prev=False, can_next=False)
        self._update_detail_card(None)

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
            self._locate_seq += 1
            self._out_of_scope_session = None
            self._dir_page_index = 0
            self._selected_session_ids.clear()
            self._sync_batch_bar()
        if notice:
            self._scope_notice_bar.show_notice(notice, tone="info")
        elif scope_changed:
            self._scope_notice_bar.clear_notice()
        if refresh:
            self.refresh()
        else:
            self._render_current_page(preserve_id=self._current_selected_id())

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
            self.refresh()

    def _on_filter_changed(self) -> None:
        self._dir_page_index = 0
        self.refresh()

    def _reset_directory_page(self) -> None:
        self._dir_page_index = 0
        self._render_current_page(preserve_id=self._current_selected_id())

    def _directory_rows(self) -> list[dict[str, Any]]:
        """Apply the same projection to paging, deep links and the rows used by actions."""
        scope = self._status_combo.currentData()
        rows = self._sessions
        if scope != "all":
            rows = [
                s
                for s in rows
                if s.get("status") == "active"
                and (scope == "open" or s.get("execution_status") in _ACTIVE_EXECUTION)
            ]
        header = self._table.horizontalHeader()
        column = header.sortIndicatorSection()
        if column < 0:
            return rows

        def key(s: dict[str, Any]) -> str:
            if column == 0:
                return str((s.get("session") or {}).get("name") or "").casefold()
            if column in (1, 2, 3):
                return compact_session_status(s)[column - 1]
            if column == 4:
                agent = s.get("agent") or {}
                return str(
                    agent.get("name") or agent.get("id") or s.get("agent_id") or "-"
                ).casefold()
            if column == 5:
                return format_session_runtime_summary(
                    s.get("driver_kind"), s.get("model"), s.get("runtime_config")
                ).casefold()
            return _format_runtime_interaction_cell(s.get("runtime_interaction") or {})[
                0
            ]

        return sorted(
            rows,
            key=key,
            reverse=header.sortIndicatorOrder() == Qt.SortOrder.DescendingOrder,
        )

    def _locate_rows(self, session_id: str) -> list[dict[str, Any]]:
        rows = self._directory_rows()
        if (
            self._status_combo.currentData() != "all"
            and self._find_session_record(session_id) is not None
            and not any(s["session"]["id"] == session_id for s in rows)
        ):
            # An explicit deep link can clear a status filter, never the active project.
            self._status_combo.setCurrentIndex(0)
            return self._directory_rows()
        return rows

    def _current_selected_id(self) -> str | None:
        cur = self._selected()
        if cur is None:
            return None
        return str((cur.get("session") or {}).get("id") or "") or None

    def select_session_by_id(self, session_id: str) -> bool:
        """Locate a session by ID while STRICTLY preserving ActiveProjectScope on cross-scope deep-links.

        Contract & Design §3:
        - If in current scope: jump to its page and select it.
        - If outside current scope: NEVER auto-switch ActiveProjectScope! Clear table row selection
          (preventing accidental ops on unrelated rows), verify target via non-scoped `project_scope="all"`,
          display read-only verified details + explicit `[切至「全部」并定位]` / `[加入当前项目]` actions;
          if unverifiable/forbidden, wipe state cleanly.
        """
        self._pending_select_id = session_id
        for idx, s in enumerate(self._locate_rows(session_id)):
            if str((s.get("session") or {}).get("id") or "") == session_id:
                self._out_of_scope_session = None
                self._scope_notice_bar.clear_notice()
                self._dir_page_index = idx // _SESSIONS_PAGE_SIZE
                self._render_current_page(preserve_id=session_id)
                self._pending_select_id = None
                return True

        # Clear table selection so unrelated rows cannot be accidentally acted upon
        self._table.clearSelection()
        self._table.setCurrentCell(-1, -1)
        self._out_of_scope_session = None
        if self._project_scope.kind != "all" and not self._loading:
            self._verify_out_of_scope_session(session_id)
        return False

    def _verify_out_of_scope_session(self, session_id: str) -> None:
        self._locate_seq += 1
        seq = self._locate_seq
        scope_snapshot = self._project_scope

        def _work() -> dict[str, Any] | None:
            all_rows = fetch_all_sessions(
                self._api,
                active_only=False,
                project_scope="all",
                page_limit=200,
            )
            return next(
                (
                    s
                    for s in all_rows
                    if str((s.get("session") or {}).get("id") or "") == session_id
                ),
                None,
            )

        def _ok(found: dict[str, Any] | None) -> None:
            if seq != self._locate_seq or self._project_scope != scope_snapshot:
                return
            self._pending_select_id = None
            if found is None:
                self._out_of_scope_session = None
                self._update_detail_card(None)
                self._scope_notice_bar.show_notice(
                    f"未找到或无权访问目标会话 ({session_id})，已清空定位状态。",
                    tone="warn",
                )
                return

            self._out_of_scope_session = found
            self._table.clearSelection()
            self._table.setCurrentCell(-1, -1)
            self._update_detail_card(found, out_of_scope=True)

            sname = str((found.get("session") or {}).get("name") or session_id)
            cur_proj = self._projects_snapshot.by_id(scope_snapshot.project_id)
            scope_lbl = (
                "未分组"
                if scope_snapshot.kind == "unassigned"
                else (cur_proj.name if cur_proj else str(scope_snapshot.project_id))
            )
            actions: list[tuple[str, Callable[[], None]]] = [
                (
                    "切至「全部」并定位",
                    lambda sid=session_id: self._switch_to_all_and_locate(sid),
                )
            ]
            if self._can_manage_projects and cur_proj is not None:
                pid = cur_proj.id
                actions.append(
                    (
                        f"加入「{cur_proj.name}」",
                        lambda sid=session_id, p_id=pid: (
                            self._quick_add_located_session_to_project(sid, p_id)
                        ),
                    )
                )
            self._scope_notice_bar.show_notice(
                f"目标会话「{sname} ({session_id})」不在当前范围「{scope_lbl}」内（当前项目作用域未改变）。",
                tone="warn",
                actions=actions,
            )

        def _err(exc: BaseException) -> None:
            if seq != self._locate_seq:
                return
            self._pending_select_id = None
            self._out_of_scope_session = None
            self._update_detail_card(None)
            self._scope_notice_bar.show_notice(
                f"复核目标会话 ({session_id}) 失败：{format_client_error(exc)}，已清空定位状态。",
                tone="warn",
            )

        self._dispatcher.submit(_work, on_success=_ok, on_error=_err)

    def _switch_to_all_and_locate(self, session_id: str) -> None:
        self._out_of_scope_session = None
        self._pending_select_id = session_id
        self._scope_notice_bar.clear_notice()
        self._emit_project_scope_change(ProjectScope.all_items())

    def _quick_add_located_session_to_project(
        self, session_id: str, project_id: str
    ) -> None:
        op_id = generate_operation_id("op_prj_asg")

        def _ok(_res: dict[str, Any]) -> None:
            self._out_of_scope_session = None
            self._pending_select_id = session_id
            self._scope_notice_bar.clear_notice()
            self._notify_projects_mutated(None)

        self._dispatcher.submit(
            lambda: self._api.assign_control_projects(
                operation_id=op_id,
                add_project_ids=[project_id],
                session_ids=[session_id],
            ),
            on_success=_ok,
            on_error=lambda e: QMessageBox.warning(
                self, "加入项目失败", format_client_error(e)
            ),
        )

    def _poll_status(self) -> None:
        if self.isVisible() and not self._loading:
            self._load(background=True)

    def refresh(self) -> None:
        if self._loading:
            self._refresh_requested = True
            return
        self._load(background=False)

    def _load(self, *, background: bool) -> None:
        self._loading = True
        self._load_seq += 1
        seq = self._load_seq
        scope_kwargs = self._project_scope.to_api_kwargs()
        keyword = self._search_edit.text().strip() or None

        def _finish() -> bool:
            self._loading = False
            if self._refresh_requested:
                self._refresh_requested = False
                self.refresh()
                return False
            return True

        def _work() -> tuple[dict[str, Any], list[dict[str, Any]]]:
            collected = fetch_all_sessions(
                self._api,
                active_only=False,
                keyword=keyword,
                page_limit=200,
                **scope_kwargs,
            )
            ags: list[dict[str, Any]] = []
            if not background and self._caps.get("can_list_agents"):
                ags = list(
                    self._api.list_agents(include_disabled=True).get("agents") or []
                )
            return {"sessions": collected}, ags

        def _ok(pair: tuple[dict[str, Any], list[dict[str, Any]]]) -> None:
            if not _finish() or seq != self._load_seq:
                return
            selected = self._pending_select_id or self._current_selected_id()
            sess_res, ags = pair
            self._sessions = list(sess_res.get("sessions") or [])
            if (
                self._batch_mode
                and self._selected_session_ids
                and not self._search_edit.text().strip()
            ):
                valid_ids = {
                    str((s.get("session") or {}).get("id") or "")
                    for s in self._sessions
                }
                self._selected_session_ids &= valid_ids
            if not background:
                self._agents = ags

            unresolved_pending: str | None = None
            if self._pending_select_id:
                found_in_scope = False
                for idx, s in enumerate(self._locate_rows(self._pending_select_id)):
                    if (
                        str((s.get("session") or {}).get("id") or "")
                        == self._pending_select_id
                    ):
                        self._dir_page_index = idx // _SESSIONS_PAGE_SIZE
                        self._pending_select_id = None
                        self._out_of_scope_session = None
                        found_in_scope = True
                        break
                if not found_in_scope and self._project_scope.kind != "all":
                    unresolved_pending = self._pending_select_id
            self._render_current_page(preserve_id=selected)
            if unresolved_pending:
                self._verify_out_of_scope_session(unresolved_pending)

        def _err(exc: BaseException) -> None:
            if not _finish() or seq != self._load_seq:
                return
            for session in self._sessions:
                session["execution_status"] = ExecutionStatus.UNKNOWN.value
            self._render_current_page(preserve_id=self._current_selected_id())
            if not background:
                QMessageBox.warning(self, "加载会话失败", format_client_error(exc))

        self._dispatcher.submit(_work, on_success=_ok, on_error=_err)

    def _render_current_page(self, *, preserve_id: str | None) -> None:
        rows = self._directory_rows()
        total = len(rows)
        total_pages = max(1, (total + _SESSIONS_PAGE_SIZE - 1) // _SESSIONS_PAGE_SIZE)
        self._dir_page_index = max(0, min(self._dir_page_index, total_pages - 1))
        start = self._dir_page_index * _SESSIONS_PAGE_SIZE
        end = min(total, start + _SESSIONS_PAGE_SIZE)
        self._page_sessions = rows[start:end]

        current = -1
        self._table.blockSignals(True)
        self._table.setRowCount(len(self._page_sessions))
        for r, s in enumerate(self._page_sessions):
            sref = s.get("session") or {}
            aref = s.get("agent") or {}
            sid_txt = str(sref.get("id") or "")
            sname = str(sref.get("name") or "")
            if preserve_id and preserve_id == sid_txt:
                current = r

            proj_refs = (
                parse_project_refs(s, context=f"协作者会话 ({sid_txt})")
                if self._can_manage_projects
                else []
            )
            proj_hint, proj_full_tip = format_project_hint(
                proj_refs, self._project_scope
            )

            # Col 0: Session Name + ID (+ restrained project hint on line 2, keeping exact 7 columns)
            closed_tag = " [已关闭]" if s.get("status") == "closed" else ""
            sub_line = sid_txt
            if proj_hint:
                sub_line = f"{sid_txt} · {proj_hint}" if sid_txt else proj_hint
            disp_cell = (
                f"{sname}{closed_tag}\n{sub_line}"
                if sub_line
                else f"{sname}{closed_tag}"
            )
            item0 = make_table_item(
                disp_cell,
                tooltip=f"{sname}\nSession ID: {sid_txt}\n{proj_full_tip}",
            )
            item0.setData(Qt.ItemDataRole.UserRole, sid_txt)
            if self._batch_mode:
                item0.setFlags(item0.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item0.setCheckState(
                    Qt.CheckState.Checked
                    if sid_txt in self._selected_session_ids
                    else Qt.CheckState.Unchecked
                )
            self._table.setItem(r, 0, item0)

            # Col 1: Wakeup mode (接收方式) — compact Chinese label + full tooltip
            wmode_raw = str(s.get("wakeup_mode") or "").strip()
            full_w_lbl, w_tone = format_wakeup_mode(wmode_raw)
            short_w_lbl, short_reach_txt, _ = compact_session_status(s)
            self._table.setItem(
                r,
                1,
                make_status_item(short_w_lbl, w_tone, tooltip=full_w_lbl),
            )

            # Col 2: Reachability (连接状态) — compact Chinese label + full tooltip (NO guessed native port)
            reach_raw = str(s.get("reachability") or "").strip()
            full_reach_txt, reach_tone = format_reachability(
                reach_raw,
                is_auto_enrolled=bool(s.get("is_auto_enrolled")),
                enrollment_identity_kind=s.get("enrollment_identity_kind"),
            )
            self._table.setItem(
                r,
                2,
                make_status_item(
                    short_reach_txt,
                    reach_tone,
                    tooltip=full_reach_txt,
                    align=Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                ),
            )

            # Col 3: Execution status (执行状态) — independent fact #3
            exec_lbl, exec_tone = format_execution_status(s.get("execution_status"))
            self._table.setItem(
                r,
                EXECUTION_STATUS_COL,
                make_status_item(exec_lbl, exec_tone),
            )

            # Col 4: RegisteredAgent
            env_txt = str(
                aref.get("name") or aref.get("id") or s.get("agent_id") or "-"
            )
            self._table.setItem(r, 4, make_table_item(env_txt, tooltip=env_txt))

            # Col 5: Model / Mode
            rt_summary = format_session_runtime_summary(
                s.get("driver_kind"),
                s.get("model"),
                s.get("runtime_config"),
            )
            self._table.setItem(r, 5, make_table_item(rt_summary, tooltip=rt_summary))

            # Col 6: Runtime interaction summary (compact Chinese text, full detail in tooltip)
            ri = s.get("runtime_interaction") or {}
            ri_short, ri_tip, ri_tone = _format_runtime_interaction_cell(ri)
            if ri_tone is not None:
                ri_item = make_status_item(ri_short, ri_tone, tooltip=ri_tip)
            elif ri_short == "-":
                ri_item = make_table_item(
                    "-",
                    tooltip=ri_tip,
                    align=Qt.AlignmentFlag.AlignCenter,
                    muted=True,
                )
            else:
                ri_item = make_table_item(
                    ri_short,
                    tooltip=ri_tip,
                    align=Qt.AlignmentFlag.AlignCenter,
                    muted=not bool(ri.get("runtime_active")),
                )
            self._table.setItem(r, 6, ri_item)

        if self._table.currentRow() != current:
            self._table.setCurrentCell(current, 0 if current >= 0 else -1)
        self._table.blockSignals(False)

        if total == 0:
            info = "0 项"
        else:
            info = (
                f"第 {start + 1}–{end} 项 / 共 {total} 项"
                f"（第 {self._dir_page_index + 1}/{total_pages} 页）"
            )
        self._dir_pager.set_state(
            info_text=info,
            can_prev=self._dir_page_index > 0,
            can_next=self._dir_page_index < total_pages - 1,
        )
        self._sync_table_column_widths()
        self._sync_batch_bar()
        self._on_row_changed(self._table.currentRow(), 0, -1, 0)

    def _dir_prev_page(self) -> None:
        if self._dir_page_index > 0:
            self._dir_page_index -= 1
            self._render_current_page(preserve_id=self._current_selected_id())

    def _dir_next_page(self) -> None:
        if (self._dir_page_index + 1) * _SESSIONS_PAGE_SIZE < len(
            self._directory_rows()
        ):
            self._dir_page_index += 1
            self._render_current_page(preserve_id=self._current_selected_id())

    def _selected(self) -> dict[str, Any] | None:
        row = self._table.currentRow()
        if 0 <= row < len(self._page_sessions):
            return self._page_sessions[row]
        return None

    def _find_session_record(self, session_id: str) -> dict[str, Any] | None:
        for s in self._sessions:
            if str((s.get("session") or {}).get("id") or "") == session_id:
                return s
        return None

    def _on_row_changed(self, row: int, _col: int, _pr: int, _pc: int) -> None:
        item = self._page_sessions[row] if 0 <= row < len(self._page_sessions) else None
        has_row = item is not None
        if has_row:
            self._out_of_scope_session = None
        is_auto = bool(item and item.get("is_auto_enrolled"))
        is_sdk = bool(item and item.get("wakeup_mode") == "sdk_driver")
        can_manual_ticket = has_row and (not is_auto) and (not is_sdk)
        self._btn_issue_ticket.setEnabled(can_manual_ticket)
        self._btn_issue_ticket.setToolTip(
            "请先在上方表格选中一个协作者会话。"
            if not has_row
            else (
                "托管会话与自动接入会话的运行凭证由系统自动管理，禁止签发并行静态票据。"
                if not can_manual_ticket
                else "为手工创建的 pull_only / http_push 会话签发独立 AccessTicket (mam1.)。"
            )
        )
        self._btn_switch_model.setEnabled(has_row)
        self._btn_edit.setEnabled(has_row)
        self._btn_probe_ws.setEnabled(has_row)
        self._btn_open_native.setEnabled(has_row)
        self._btn_reset_resume.setEnabled(has_row)
        self._btn_close.setEnabled(has_row)
        self._btn_delete.setEnabled(has_row)
        self._btn_detail_manage_projects.setEnabled(
            self._can_manage_projects and has_row
        )
        if has_row:
            self._update_detail_card(item, out_of_scope=False)
        elif self._out_of_scope_session is not None:
            self._update_detail_card(self._out_of_scope_session, out_of_scope=True)
        else:
            self._update_detail_card(None)

    def _update_detail_card(
        self, item: dict[str, Any] | None, *, out_of_scope: bool = False
    ) -> None:
        if item is None:
            self._detail_title_lbl.setText("选中会话技术详情")
            self._detail_status_pill.setVisible(False)
            self._detail_meta_lbl.setText(
                "在上方列表选中一个协作者会话，以查看 Session ID、外部原生对话 ID、工作目录、所属项目、公开策略与职责说明。"
            )
            return

        sref = item.get("session") or {}
        sname = str(sref.get("name") or "-")
        sid = str(sref.get("id") or "-")
        sess_st = str(item.get("status") or "active")
        st_zh = format_lifecycle_status(sess_st)
        title_prefix = "范围外定位（只读复核）" if out_of_scope else "技术详情"
        self._detail_title_lbl.setText(f"{title_prefix} · {sname}")
        self._detail_status_pill.setText(st_zh)
        self._detail_status_pill.setObjectName(
            "StatusPillOk" if sess_st == "active" else "StatusPillMuted"
        )
        self._detail_status_pill.style().unpolish(self._detail_status_pill)
        self._detail_status_pill.style().polish(self._detail_status_pill)
        self._detail_status_pill.setVisible(True)

        ext_id = str(item.get("external_session_id") or "待懒绑定")
        disc = "公开可发现" if item.get("discoverable") else "仅受邀可见"
        primary_ws = str(item.get("workspace_root") or "未指定")
        extra_ws = [str(x) for x in (item.get("additional_workspaces") or [])]
        ws_line = (
            f"{primary_ws}  (+{len(extra_ws)} 附加: {', '.join(extra_ws)})"
            if extra_ws
            else primary_ws
        )
        proj_refs = (
            parse_project_refs(item, context=f"协作者会话 ({sid})")
            if self._can_manage_projects
            else []
        )
        proj_line = (
            " · ".join(p["name"] for p in proj_refs)
            if proj_refs
            else "未分组（暂未加入任何项目）"
        )
        lines = [
            f"Session ID: {sid}  ·  外部原生对话 ID: {ext_id}  ·  公开策略: {disc}",
            f"所属项目: {proj_line}  ·  工作目录: {ws_line}",
        ]
        desc = str(item.get("description") or "").strip()
        if desc:
            lines.append(f"职责说明: {desc}")
        self._detail_meta_lbl.setText("\n".join(lines))

    # ------------------------------------------------------------------
    # Project Grouping: Batch Organize Mode, Context Menu & Dialogs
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
        self._btn_batch_mode.setText("退出批量整理" if enabled else "批量整理")
        self._btn_batch_mode.setProperty("variant", "primary" if enabled else "subtle")
        self._btn_batch_mode.style().unpolish(self._btn_batch_mode)
        self._btn_batch_mode.style().polish(self._btn_batch_mode)
        # Physically isolate destructive session actions while bulk organizing projects
        focus_safe_set_visible(
            self._actions_bar, not enabled, fallback_focus=self._btn_batch_mode
        )
        focus_safe_set_visible(
            self._dir_batch_bar, enabled, fallback_focus=self._btn_batch_mode
        )
        self._render_current_page(preserve_id=self._current_selected_id())

    def _on_table_item_changed(self, item: QTableWidgetItem) -> None:
        if not self._batch_mode or item.column() != 0:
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

    def _on_table_cell_clicked(self, row: int, _col: int) -> None:
        if not self._batch_mode:
            return
        item0 = self._table.item(row, 0)
        if item0 is None:
            return
        sid = str(item0.data(Qt.ItemDataRole.UserRole) or "")
        if not sid:
            return
        self._batch_click.toggle_on_click(
            lambda: item0.setCheckState(
                Qt.CheckState.Unchecked
                if sid in self._selected_session_ids
                else Qt.CheckState.Checked
            )
        )

    def _select_current_page(self) -> None:
        if not self._batch_mode:
            return
        for s in self._page_sessions:
            sid = str((s.get("session") or {}).get("id") or "")
            if sid:
                self._selected_session_ids.add(sid)
        self._render_current_page(preserve_id=self._current_selected_id())

    def _clear_batch_selection(self) -> None:
        self._selected_session_ids.clear()
        self._render_current_page(preserve_id=self._current_selected_id())

    def _sync_batch_bar(self) -> None:
        page_ids = {
            str((s.get("session") or {}).get("id") or "") for s in self._page_sessions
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

    def _show_session_context_menu(self, pos: QPoint) -> None:
        if not self._can_manage_projects:
            return
        row = self._table.rowAt(pos.y())
        if not (0 <= row < len(self._page_sessions)):
            return
        rec = self._page_sessions[row]
        sid = str((rec.get("session") or {}).get("id") or "")
        if not sid:
            return
        menu = QMenu(self._table)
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

        menu.exec(self._table.viewport().mapToGlobal(pos))

    def _manage_projects_for_selected(self) -> None:
        sid = self._current_selected_id()
        if sid:
            self._open_manage_projects_for_session(sid)

    def _open_manage_projects_for_session(self, session_id: str) -> None:
        if not self._can_manage_projects:
            return
        rec = self._find_session_record(session_id)
        if rec is None:
            return
        title = str((rec.get("session") or {}).get("name") or session_id)
        initial_ids = {
            p["id"]
            for p in parse_project_refs(rec, context=f"协作者会话 ({session_id})")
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
            rec = self._find_session_record(sid)
            if (
                rec is not None
                and len(parse_project_refs(rec, context=f"协作者会话 ({sid})")) <= 1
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

    def _connect_native(self) -> None:
        from PySide6.QtWidgets import QInputDialog, QLineEdit

        item = self._selected()
        if (
            not item
            or item.get("native_host_namespace") not in ("codex", "opencode")
            or not item.get("external_session_id")
        ):
            QMessageBox.information(
                self,
                "连接原生服务",
                "请选择已关联本机 Codex 或 OpenCode 原生对话的会话。",
            )
            return
        sid = item["session"]["id"]
        port, ok = QInputDialog.getInt(
            self,
            "连接原生服务",
            "原窗口需已用本会话身份接入 MCP。仅连接已确认的本机服务。\n输入 127.0.0.1 端口，0 解除本次连接。",
            0,
            0,
            65535,
        )
        if not ok:
            return
        secret = ""
        if port:
            label = (
                "Codex WebSocket 访问令牌"
                if item["native_host_namespace"] == "codex"
                else "OpenCode Server 密码"
            )
            secret, ok = QInputDialog.getText(
                self,
                "仅当前在线租约有效",
                label + "（仅存内存）",
                QLineEdit.EchoMode.Password,
            )
            if not ok or not secret:
                return
        self._dispatcher.submit(
            lambda: self._api.native_connection(sid, port=port, secret=secret),
            on_success=lambda _: QMessageBox.information(
                self,
                "原生服务",
                "已登记，投递前核验原生对话及运行状态。"
                if port
                else "本次连接已解除。",
            ),
            on_error=lambda e: QMessageBox.warning(
                self, "连接失败", format_client_error(e)
            ),
        )

    def _submit_session(self, payload: dict[str, Any]) -> dict[str, Any]:
        if "external_session_id" in payload:
            return self._api.import_conversation(payload)
        return self._api.create_session(payload)

    def _submit_new_session_payload(
        self, payload: dict[str, Any], *, error_title: str
    ) -> None:
        if self._creating_session:
            return
        self._creating_session = True
        self._btn_create.setEnabled(False)
        self._btn_import.setEnabled(False)

        def _finish() -> None:
            self._creating_session = False
            self._btn_create.setEnabled(True)
            self._btn_import.setEnabled(True)

        def _ok(res: dict[str, Any]) -> None:
            _finish()
            session_detail = res.get("session_detail")
            if not isinstance(session_detail, dict) or not isinstance(
                session_detail.get("session"), dict
            ):
                QMessageBox.warning(
                    self,
                    error_title,
                    "创建会话响应缺少 session_detail.session，请刷新列表核实结果（未重复提交）。",
                )
                self.refresh()
                return
            sref = session_detail["session"]
            created_sid = str(sref.get("id") or "")
            created_name = str(sref.get("name") or created_sid)

            # Refresh authoritative project counts & active list without changing ActiveProjectScope
            if self._on_projects_mutated is not None:
                self._notify_projects_mutated(None)
            else:
                self.refresh()

            # Contract: creation response only guarantees `session_detail.session`.
            # Confirm authoritative project membership via `/sessions` (never guess from request payload;
            # read errors MUST NOT trigger creation retry!).
            if self._project_scope.kind != "all" and created_sid:
                self._verify_created_session_scope(created_sid, created_name)

        def _err(exc: BaseException) -> None:
            _finish()
            has_pids = bool(payload.get("project_ids"))
            if (
                isinstance(exc, ApiClientError)
                and exc.status_code in {400, 404, 409}
                and has_pids
            ):
                # Contract: deleted/invalid project fails atomically with no partial session -> refresh projects!
                self._notify_projects_mutated(None)
                QMessageBox.warning(
                    self,
                    error_title,
                    f"{format_client_error(exc)}\n\n所选项目可能已被删除或变更，本次未产生部分结果。已刷新项目列表，请重新确认后提交。",
                )
                return
            is_transient = (not isinstance(exc, ApiClientError)) or (
                exc.status_code is None or exc.status_code >= 500
            )
            if is_transient:
                choice = QMessageBox.warning(
                    self,
                    error_title,
                    f"{format_client_error(exc)}\n\n是否使用原操作号安全重试（避免重复创建）？",
                    QMessageBox.StandardButton.Retry
                    | QMessageBox.StandardButton.Cancel,
                    QMessageBox.StandardButton.Cancel,
                )
                if choice == QMessageBox.StandardButton.Retry:
                    self._submit_new_session_payload(payload, error_title=error_title)
                return
            QMessageBox.warning(self, error_title, format_client_error(exc))

        self._dispatcher.submit(
            lambda: self._submit_session(payload),
            on_success=_ok,
            on_error=_err,
        )

    def _verify_created_session_scope(
        self, created_sid: str, created_name: str
    ) -> None:
        """Read-only authoritative `/sessions` check after session creation (never retries creation on failure)."""
        self._locate_seq += 1
        seq = self._locate_seq
        scope_snapshot = self._project_scope

        def _work() -> dict[str, Any] | None:
            rows = fetch_all_sessions(
                self._api,
                active_only=False,
                keyword=created_sid,
                project_scope="all",
                page_limit=200,
            )
            return next(
                (
                    s
                    for s in rows
                    if str((s.get("session") or {}).get("id") or "") == created_sid
                ),
                None,
            )

        def _ok(found: dict[str, Any] | None) -> None:
            if seq != self._locate_seq or self._project_scope != scope_snapshot:
                return
            if found is None:
                self._scope_notice_bar.show_notice(
                    f"已提交创建会话「{created_name} ({created_sid})」，当前范围未显示；可切至「全部」核实。",
                    tone="info",
                    actions=[
                        (
                            "切至「全部」并定位",
                            lambda sid=created_sid: self._switch_to_all_and_locate(sid),
                        )
                    ],
                )
                return

            created_pids = {
                p["id"]
                for p in parse_project_refs(found, context=f"新建会话 ({created_sid})")
            }
            in_scope = (
                len(created_pids) == 0
                if scope_snapshot.kind == "unassigned"
                else scope_snapshot.project_id in created_pids
            )
            if in_scope:
                return

            actual_name = str((found.get("session") or {}).get("name") or created_name)
            cur_proj = self._projects_snapshot.by_id(scope_snapshot.project_id)
            scope_lbl = (
                "未分组"
                if scope_snapshot.kind == "unassigned"
                else (cur_proj.name if cur_proj else str(scope_snapshot.project_id))
            )
            actions: list[tuple[str, Callable[[], None]]] = [
                (
                    "切至「全部」并定位",
                    lambda sid=created_sid: self._switch_to_all_and_locate(sid),
                )
            ]
            if self._can_manage_projects and cur_proj is not None:
                pid = cur_proj.id
                actions.append(
                    (
                        f"加入「{cur_proj.name}」",
                        lambda sid=created_sid, p_id=pid: (
                            self._quick_add_located_session_to_project(sid, p_id)
                        ),
                    )
                )
            self._scope_notice_bar.show_notice(
                f"已创建会话「{actual_name}」，但不在当前「{scope_lbl}」范围内（当前筛选已保留）。",
                tone="info",
                actions=actions,
            )

        def _err(exc: BaseException) -> None:
            if seq != self._locate_seq or self._project_scope != scope_snapshot:
                return
            self._scope_notice_bar.show_notice(
                f"会话「{created_name} ({created_sid})」已创建，但读取归属失败：{format_client_error(exc)}（未重复提交创建）。",
                tone="warn",
                actions=[
                    (
                        "切至「全部」并定位",
                        lambda sid=created_sid: self._switch_to_all_and_locate(sid),
                    )
                ],
            )

        self._dispatcher.submit(_work, on_success=_ok, on_error=_err)

    def _create_session(self) -> None:
        if self._creating_session:
            return
        dlg = SessionFormDialog(
            agents=self._agents,
            api=self._api,
            dispatcher=self._dispatcher,
            projects_snapshot=(
                self._projects_snapshot if self._can_manage_projects else None
            ),
            parent=self,
        )
        try:
            if dlg.exec() == QDialog.DialogCode.Accepted and dlg.payload:
                self._submit_new_session_payload(dlg.payload, error_title="创建失败")
        finally:
            dlg.deleteLater()

    def _import_conversation(self) -> None:
        if self._creating_session:
            return
        imp = ImportConversationsDialog(
            api=self._api, dispatcher=self._dispatcher, agents=self._agents, parent=self
        )
        try:
            if (
                imp.exec() != QDialog.DialogCode.Accepted
                or not imp.selected_conversation
            ):
                return
            aid, ext_id, _title, ws_root = imp.selected_conversation
            adopt_session = imp.adopt_session
        finally:
            imp.deleteLater()

        dlg = SessionFormDialog(
            agents=self._agents,
            preset_agent_id=aid,
            api=self._api,
            dispatcher=self._dispatcher,
            preset_external_id=ext_id,
            adopt_session=adopt_session,
            preset_workspace_root=ws_root,
            projects_snapshot=(
                self._projects_snapshot
                if (self._can_manage_projects and adopt_session is None)
                else None
            ),
            parent=self,
        )
        try:
            if dlg.exec() == QDialog.DialogCode.Accepted and dlg.payload:
                self._submit_new_session_payload(
                    dlg.payload, error_title="导入创建失败"
                )
        finally:
            dlg.deleteLater()

    def _issue_ticket_for_selected(self) -> None:
        item = self._selected()
        if item is None:
            QMessageBox.information(
                self, "提示", "请先选中一个要签发凭证的 AgentSession。"
            )
            return
        if item.get("is_auto_enrolled") or item.get("wakeup_mode") == "sdk_driver":
            QMessageBox.information(
                self,
                "由系统自动管理凭证",
                "自动接入会话与托管 CLI 会话均由系统自动签发与轮换短期运行票据，禁止手工签发并行静态票据。",
            )
            return
        if item.get("status") != "active":
            QMessageBox.warning(
                self, "不可签发", "仅活跃状态的 AgentSession 可以签发手工票据。"
            )
            return
        ref = item.get("session") or {}
        sid = str(ref.get("id") or "")
        sname = str(ref.get("name") or "agent")
        active_sessions = [
            s
            for s in self._sessions
            if s.get("status") == "active"
            and not s.get("is_auto_enrolled")
            and s.get("wakeup_mode") != "sdk_driver"
        ]
        dlg = IssueTicketDialog(
            sessions=active_sessions, preset_session_id=sid, parent=self
        )
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.payload:
            payload = dlg.payload

            def _ok(res: dict[str, Any]) -> None:
                tok = res.get("bearer_token")
                tid = str((res.get("ticket") or {}).get("ticket_id") or "")
                if isinstance(tok, str) and tok:
                    rev = TicketRevealDialog(
                        ticket_id=tid,
                        access_token=tok,
                        mcp_url=self._mcp_url,
                        label_hint=sname,
                        parent=self,
                    )
                    rev.exec()

            self._dispatcher.submit(
                lambda: self._api.issue_ticket(payload),
                on_success=_ok,
                on_error=lambda e: QMessageBox.warning(
                    self, "签发失败", format_client_error(e)
                ),
            )

    def _switch_model_mode_selected(self) -> None:
        item = self._selected()
        if item is None:
            QMessageBox.information(self, "提示", "请先选中一个 AgentSession。")
            return
        aid = str(item.get("agent_id") or (item.get("agent") or {}).get("id") or "")
        parent_ag = next(
            (
                a
                for a in self._agents
                if str((a.get("agent") or {}).get("id") or "") == aid
            ),
            None,
        )
        if parent_ag is None or parent_ag.get("wakeup_mode") != "sdk_driver":
            QMessageBox.information(
                self,
                "不支持切换",
                "仅托管 CLI 驱动（sdk_driver）下的会话支持设置模型与运行模式。",
            )
            return
        sid = str((item.get("session") or {}).get("id") or "")
        dlg = QuickSwitchModelModeDialog(
            session=item, parent_agent=parent_ag, parent=self
        )
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.payload:
            self._dispatcher.submit(
                lambda: self._api.update_session(session_id=sid, payload=dlg.payload),  # type: ignore[arg-type]
                on_success=lambda _r: self.refresh(),
                on_error=lambda e: QMessageBox.warning(
                    self, "切换失败", format_client_error(e)
                ),
            )

    def _edit_selected(self) -> None:
        item = self._selected()
        if item is None:
            QMessageBox.information(self, "提示", "请先选中一个 AgentSession。")
            return
        sid = str((item.get("session") or {}).get("id") or "")
        dlg = SessionFormDialog(agents=self._agents, existing=item, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.payload:
            self._dispatcher.submit(
                lambda: self._api.update_session(session_id=sid, payload=dlg.payload),  # type: ignore[arg-type]
                on_success=lambda _r: self.refresh(),
                on_error=lambda e: QMessageBox.warning(
                    self, "更新失败", format_client_error(e)
                ),
            )

    def _close_selected(self) -> None:
        item = self._selected()
        if item is None:
            QMessageBox.information(self, "提示", "请先选中一个 AgentSession。")
            return
        ref = item.get("session") or {}
        sid = str(ref.get("id") or "")
        sname = str(ref.get("name") or "")
        if (
            QMessageBox.question(
                self,
                "关闭 AgentSession",
                f"关闭「{sname}」将取消其待投递任务、吊销运行票据并回收热进程，确认继续吗？",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        payload = {
            "operation_id": generate_operation_id("op_ses_cls"),
            "name": sname,
            "status": "closed",
        }
        self._dispatcher.submit(
            lambda: self._api.update_session(session_id=sid, payload=payload),
            on_success=lambda _r: self.refresh(),
            on_error=lambda e: QMessageBox.warning(
                self, "关闭失败", format_client_error(e)
            ),
        )

    def _delete_selected(self) -> None:
        item = self._selected()
        if item is None:
            QMessageBox.information(self, "提示", "请先选中一个要删除的 AgentSession。")
            return
        ref = item.get("session") or {}
        sid = str(ref.get("id") or "")
        sname = str(ref.get("name") or "")
        if (
            QMessageBox.question(
                self,
                "永久删除 AgentSession",
                f"确定永久删除会话「{sname}」({sid}) 吗？\n\n"
                "系统会删除该会话专属票据与投递任务并取消待处理邀请；"
                "若它仍在活跃聊天中将被安全拦截（已有历史聊天消息与审批审计会完整保留）。此操作不可恢复。",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        self._dispatcher.submit(
            lambda: self._api.delete_session(
                session_id=sid,
                name=sname,
                operation_id=generate_operation_id("op_ses_del"),
            ),
            on_success=lambda _r: self.refresh(),
            on_error=lambda e: QMessageBox.warning(
                self, "删除会话失败", format_client_error(e)
            ),
        )

    def _probe_selected_workspace(self) -> None:
        item = self._selected()
        if item is None:
            QMessageBox.information(self, "提示", "请先选中一个 AgentSession。")
            return
        ref = item.get("session") or {}
        sid = str(ref.get("id") or "")
        sname = str(ref.get("name") or sid)

        def _ok(res: dict[str, Any]) -> None:
            lines = [str(res.get("summary") or "")]
            for chk in res.get("checks") or []:
                mark = "✓" if chk.get("ok") else "✗"
                lines.append(f"{mark} [{chk.get('step')}] {chk.get('detail')}")
            QMessageBox.information(self, f"工作目录探测 · {sname}", "\n".join(lines))

        self._dispatcher.submit(
            lambda: self._api.probe_session(session_id=sid),
            on_success=_ok,
            on_error=lambda e: QMessageBox.warning(
                self, "工作目录探测失败", format_client_error(e)
            ),
        )

    def _open_native_conversation(self) -> None:
        item = self._selected()
        if item is None:
            QMessageBox.information(self, "提示", "请先选中一个 AgentSession。")
            return
        sid = str((item.get("session") or {}).get("id") or "")
        if sid and self._on_open_native is not None:
            self._on_open_native(sid)

    def _reset_resume_secret_selected(self) -> None:
        item = self._selected()
        if item is None:
            QMessageBox.information(
                self, "提示", "请先选中一个自动接入的 AgentSession。"
            )
            return
        if not item.get("is_auto_enrolled") and not (
            item.get("native_host_namespace") and item.get("external_session_id")
        ):
            QMessageBox.information(
                self,
                "无需重置",
                "仅通过 Agent 接入凭证（mae1.）自动建立的会话拥有续接凭证（mar1.）。",
            )
            return
        if item.get("status") != "active":
            QMessageBox.warning(self, "不可操作", "已关闭的会话无法重置续接凭证。")
            return
        if item.get("enrollment_identity_kind") == "ephemeral":
            QMessageBox.warning(
                self, "不可操作", "临时会话（ephemeral）不支持通过续接凭证恢复。"
            )
            return
        dlg = ResumeRecoveryDialog(
            api=self._api,
            session_item=item,
            parent=self,
        )
        dlg.exec()
        self.refresh()
