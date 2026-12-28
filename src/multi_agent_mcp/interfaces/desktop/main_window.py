"""StarLink V2 MainWindow: 44px pure TopStatusBar + strictly mutually exclusive 3-page RootStage.

Hard navigation invariants:
- Page 0 (`WorkbenchShell`): sole global NavRail (204px / 184px narrow) + 7 management views
- Page 1 (`CollaborationSpace`): global NavRail completely absent; sole left chat directory + reading stage + on-demand right drawer
- Page 2 (`NativeSpace`): global NavRail completely absent; sole left purple-slate directory + isolated reading stage + on-demand right drawer
- Zero dual-nav, zero collapsed icon rail, zero horizontal module tabs in TopStatusBar.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtGui import QCloseEvent, QKeySequence, QResizeEvent, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from multi_agent_mcp.interfaces.desktop.api_client import (
    DesktopApiClient,
    generate_operation_id,
)
from multi_agent_mcp.interfaces.desktop.config_store import (
    ConnectionProfile,
    CredentialStore,
    DesktopConfig,
    DesktopConfigStore,
)
from multi_agent_mcp.interfaces.desktop.dialogs.project_dialogs import (
    ProjectManagementDialog,
    validate_project_name,
)
from multi_agent_mcp.interfaces.desktop.icons import build_nav_icon
from multi_agent_mcp.interfaces.desktop.sse_worker import (
    AsyncTaskDispatcher,
    SseSignalThread,
    format_client_error,
)
from multi_agent_mcp.interfaces.desktop.theme import (
    ElidedLabel,
    build_app_icon,
    plain_label,
)
from multi_agent_mcp.interfaces.desktop.views.agents_view import AgentsView
from multi_agent_mcp.interfaces.desktop.views.approvals_view import ApprovalsView
from multi_agent_mcp.interfaces.desktop.views.groups_monitor_view import (
    GroupsMonitorView,
)
from multi_agent_mcp.interfaces.desktop.views.native_conversations_view import (
    NativeConversationsView,
)
from multi_agent_mcp.interfaces.desktop.views.outbox_view import OutboxView
from multi_agent_mcp.interfaces.desktop.views.project_state import (
    ProjectScope,
    ProjectsSnapshot,
)
from multi_agent_mcp.interfaces.desktop.views.reader_primitives import (
    NARROW_BREAKPOINT_PX,
    ReturnOrigin,
)
from multi_agent_mcp.interfaces.desktop.views.runtime_interactions_view import (
    RuntimeInteractionsView,
)
from multi_agent_mcp.interfaces.desktop.views.sessions_view import SessionsView
from multi_agent_mcp.interfaces.desktop.views.settings_view import SettingsView
from multi_agent_mcp.interfaces.desktop.views.tickets_view import TicketsView

_NAV_WIDTH_WIDE_PX = 204
_NAV_WIDTH_NARROW_PX = 184


class MainWindow(QMainWindow):
    """Control-Plane native desktop console with mutually exclusive 3-stage navigation and strict focus isolation."""

    def __init__(
        self,
        *,
        api: DesktopApiClient,
        profile: ConnectionProfile,
        me_payload: dict[str, Any],
        server_mode_label: str,
        mcp_url: str,
        config_store: DesktopConfigStore,
        config: DesktopConfig,
        credential_store: CredentialStore,
        tray_available: bool,
        on_switch_connection: Callable[[], None],
        on_restart_local_server: Callable[[], None],
        on_session_invalidated: Callable[[], None],
        on_minimized_to_tray: Callable[[], None] | None = None,
        on_approval_tray_notice: Callable[[int], None] | None = None,
        on_final_close: Callable[[], None] | None = None,
        start_sse: bool = True,
    ) -> None:
        super().__init__()
        self._api = api
        self._profile = profile
        self._me = me_payload
        self._caps: dict[str, bool] = dict(me_payload.get("capabilities") or {})
        self._tray_available = tray_available
        self._on_session_invalidated = on_session_invalidated
        self._on_minimized_to_tray = on_minimized_to_tray
        self._on_approval_tray_notice = on_approval_tray_notice
        self._on_final_close = on_final_close
        self._force_quit = False
        self._tray_notified_once = False
        self._pending_approval_count: int = 0
        self._pending_interaction_count: int = 0
        self._last_interaction_revision: int = -1
        self._active_workbench_tab: str = "settings"
        self._saved_collab_state: dict[str, Any] | None = None
        self._can_manage_projects: bool = bool(self._caps.get("can_manage_projects"))
        self._project_scope: ProjectScope = ProjectScope.all_items()
        self._projects_snapshot: ProjectsSnapshot = ProjectsSnapshot()
        self._projects_seq: int = 0
        self._project_dirty_views: set[str] = set()
        self._pending_switch_project_id: str | None = None

        self.setWindowTitle(f"StarLink · Multi-Agent MCP 控制台 · {profile.name}")
        self.setWindowIcon(build_app_icon())
        self.resize(1260, 790)
        self.setMinimumSize(980, 620)

        self._dispatcher = AsyncTaskDispatcher(self)

        central = QWidget()
        self.setCentralWidget(central)
        root_col = QVBoxLayout(central)
        root_col.setContentsMargins(0, 0, 0, 0)
        root_col.setSpacing(0)

        # === 44px Pure Top Status Bar (ZERO module navigation tabs) ===
        top_bar = QWidget()
        top_bar.setObjectName("TopBar")
        top_bar.setFixedHeight(44)
        tb = QHBoxLayout(top_bar)
        tb.setContentsMargins(14, 6, 14, 6)
        tb.setSpacing(8)

        mark_lbl = QLabel()
        mark_lbl.setPixmap(build_app_icon().pixmap(QSize(20, 20)))
        mark_lbl.setFixedSize(20, 20)
        tb.addWidget(mark_lbl)

        tb.addWidget(plain_label("StarLink", object_name="SectionTitle"))

        div = QFrame()
        div.setObjectName("TopBarDivider")
        div.setFixedHeight(16)
        tb.addWidget(div)

        workspace_lbl = ElidedLabel(profile.name, object_name="SectionTitle")
        workspace_lbl.setToolTip(f"当前工作区：{profile.name}\nMCP 地址：{mcp_url}")
        workspace_lbl.setSizePolicy(
            QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred
        )
        workspace_lbl.setMinimumWidth(96)
        tb.addWidget(workspace_lbl)

        tb.addWidget(plain_label(server_mode_label, object_name="StatusPillOk"))
        self._sse_pill = plain_label("实时连接中...", object_name="StatusPillInfo")
        tb.addWidget(self._sse_pill)

        if self._caps.get("can_observe_groups") and not self._caps.get(
            "can_observe_direct_chats"
        ):
            priv_pill = plain_label("单聊隐私隔离", object_name="StatusPillNative")
            priv_pill.setToolTip(
                "已关闭单聊观测：单聊消息及参与单聊者的原生轨迹均受隐私保护。"
            )
            tb.addWidget(priv_pill)

        auth_mode = me_payload.get("auth_mode")
        if auth_mode == "local_console":
            actor_text = "本机控制台（免登录 · 内存密钥）"
        elif auth_mode == "operator":
            op_obj = me_payload.get("operator") or {}
            op_name = str(op_obj.get("name") or me_payload.get("actor") or "operator")
            actor_text = f"远端维护者: {op_name}"
        else:
            actor_text = str(me_payload.get("actor") or "")
        actor_lbl = ElidedLabel(actor_text, object_name="Muted")
        actor_lbl.setToolTip(actor_text)
        actor_lbl.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        actor_lbl.setMinimumWidth(64)
        tb.addWidget(actor_lbl, 1)

        btn_copy_mcp = QPushButton("复制 MCP 地址")
        btn_copy_mcp.setToolTip(mcp_url)
        btn_copy_mcp.clicked.connect(lambda: QApplication.clipboard().setText(mcp_url))
        tb.addWidget(btn_copy_mcp)

        btn_switch = QPushButton("切换连接")
        btn_switch.clicked.connect(on_switch_connection)
        tb.addWidget(btn_switch)
        root_col.addWidget(top_bar)

        # === Mutually Exclusive 3-Page RootStage ===
        self._root_stage = QStackedWidget()
        root_col.addWidget(self._root_stage, 1)

        # Page 0: WorkbenchShell (Global NavRail + 7 management views)
        self._workbench_shell = QWidget()
        wb_row = QHBoxLayout(self._workbench_shell)
        wb_row.setContentsMargins(0, 0, 0, 0)
        wb_row.setSpacing(0)

        self._nav_rail = QWidget()
        self._nav_rail.setObjectName("NavRail")
        self._nav_rail.setFixedWidth(_NAV_WIDTH_WIDE_PX)
        nav_lay = QVBoxLayout(self._nav_rail)
        nav_lay.setContentsMargins(10, 12, 10, 12)
        nav_lay.setSpacing(4)

        brand = QWidget()
        brand.setObjectName("NavBrand")
        brand_lay = QHBoxLayout(brand)
        brand_lay.setContentsMargins(6, 4, 6, 10)
        brand_lay.setSpacing(10)
        logo_lbl = QLabel()
        logo_lbl.setPixmap(build_app_icon().pixmap(QSize(26, 26)))
        logo_lbl.setFixedSize(26, 26)
        brand_lay.addWidget(logo_lbl)
        brand_text = QVBoxLayout()
        brand_text.setContentsMargins(0, 0, 0, 0)
        brand_text.setSpacing(1)
        brand_text.addWidget(plain_label("StarLink", object_name="NavBrandTitle"))
        brand_text.addWidget(plain_label("控制面工作台", object_name="NavBrandSub"))
        brand_lay.addLayout(brand_text, 1)
        nav_lay.addWidget(brand)

        self._workbench_stack = QStackedWidget()
        self._nav_buttons: dict[str, QPushButton] = {}
        self._workbench_indices: dict[str, int] = {}
        self._root_indices: dict[str, int] = {}

        self.approvals_view: ApprovalsView | None = None
        self.runtime_interactions_view: RuntimeInteractionsView | None = None
        self.groups_view: GroupsMonitorView | None = None
        self.native_view: NativeConversationsView | None = None
        self.agents_view: AgentsView | None = None
        self.sessions_view: SessionsView | None = None
        self.tickets_view: TicketsView | None = None
        self.outbox_view: OutboxView | None = None

        def _add_space_entry(key: str, label: str, space_kind: str) -> None:
            btn = QPushButton(f"{label}  ›")
            btn.setObjectName("NavBtn")
            btn.setProperty("spaceEntry", space_kind)
            btn.setIcon(build_nav_icon(key, active=False))
            btn.setIconSize(QSize(16, 16))
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _c=False, k=key: self.select_tab(k))
            nav_lay.addWidget(btn)
            self._nav_buttons[key] = btn

        def _add_workbench_tab(key: str, label: str, widget: QWidget) -> None:
            idx = self._workbench_stack.addWidget(widget)
            btn = QPushButton(label)
            btn.setObjectName("NavBtn")
            btn.setIcon(build_nav_icon(key, active=False))
            btn.setIconSize(QSize(16, 16))
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _c=False, k=key: self.select_tab(k))
            nav_lay.addWidget(btn)
            self._nav_buttons[key] = btn
            self._workbench_indices[key] = idx

        # Space Entries in Global Nav (entering them hides WorkbenchShell/NavRail completely!)
        can_groups = bool(self._caps.get("can_observe_groups"))
        can_native = bool(self._caps.get("can_inspect_private_history"))
        if can_groups or can_native:
            nav_lay.addWidget(
                plain_label("阅读与观测空间", object_name="NavSectionLabel")
            )
        if can_groups:
            obs_label = (
                "协作观测" if self._caps.get("can_observe_direct_chats") else "群聊观测"
            )
            _add_space_entry("groups", obs_label, "collab")
        if can_native:
            _add_space_entry("native_conversations", "原生对话", "native")

        # Approvals & Runtime Interactions
        has_ops_section = any(
            (
                self._caps.get("can_manage_approvals", True),
                self._caps.get("can_respond_runtime_interactions"),
            )
        )
        if has_ops_section:
            nav_lay.addSpacing(4)
            nav_lay.addWidget(plain_label("审批与交互", object_name="NavSectionLabel"))

        if self._caps.get("can_manage_approvals", True):
            self.approvals_view = ApprovalsView(
                api=api,
                dispatcher=self._dispatcher,
                on_pending_count_changed=self._update_approval_badge,
                on_approval_decided=lambda: self.refresh_projects(
                    refresh_active_view=False
                ),
            )
            _add_workbench_tab("approvals", "审批中心", self.approvals_view)

        if self._caps.get("can_respond_runtime_interactions"):
            self.runtime_interactions_view = RuntimeInteractionsView(
                api=api,
                dispatcher=self._dispatcher,
                on_pending_count_changed=self._update_interaction_badge,
                on_open_native_conversation=(
                    self._open_native_from_runtime_interactions if can_native else None
                ),
            )
            _add_workbench_tab(
                "runtime_interactions", "运行交互", self.runtime_interactions_view
            )

        # Runtime & Credentials
        has_runtime_section = any(
            (
                self._caps.get("can_list_agents"),
                self._caps.get("can_manage_sessions"),
                self._caps.get("can_manage_tickets"),
            )
        )
        if has_runtime_section:
            nav_lay.addSpacing(4)
            nav_lay.addWidget(plain_label("运行与凭证", object_name="NavSectionLabel"))

        if self._caps.get("can_list_agents"):
            self.agents_view = AgentsView(
                api=api,
                dispatcher=self._dispatcher,
                capabilities=self._caps,
                mcp_url=mcp_url,
            )
            _add_workbench_tab("agents", "执行环境 Agents", self.agents_view)

        if self._caps.get("can_manage_sessions") or self._caps.get("can_list_agents"):
            self.sessions_view = SessionsView(
                api=api,
                dispatcher=self._dispatcher,
                capabilities=self._caps,
                mcp_url=mcp_url,
                on_open_native_conversation=(
                    self._open_native_from_sessions if can_native else None
                ),
                on_project_scope_changed=self.set_project_scope,
                on_create_project_requested=self._open_create_project_dialog,
                on_manage_projects_requested=self._open_manage_projects_dialog,
                on_projects_mutated=self._on_projects_mutated,
            )
            _add_workbench_tab("sessions", "协作者会话", self.sessions_view)

        if self._caps.get("can_manage_tickets"):
            self.tickets_view = TicketsView(
                api=api,
                dispatcher=self._dispatcher,
                mcp_url=mcp_url,
            )
            _add_workbench_tab("tickets", "协作凭证", self.tickets_view)

        if self._caps.get("can_list_agents"):
            self.outbox_view = OutboxView(
                api=api, dispatcher=self._dispatcher, capabilities=self._caps
            )
            _add_workbench_tab("outbox", "投递监控 Outbox", self.outbox_view)

        nav_lay.addStretch(1)
        nav_sep = QFrame()
        nav_sep.setFixedHeight(1)
        nav_sep.setStyleSheet("background-color: #1F2937;")
        nav_lay.addWidget(nav_sep)
        nav_lay.addSpacing(4)

        self.settings_view = SettingsView(
            api=api,
            dispatcher=self._dispatcher,
            profile=profile,
            config_store=config_store,
            config=config,
            credential_store=credential_store,
            server_mode_label=server_mode_label,
            mcp_url=mcp_url,
            can_read_system_info=bool(self._caps.get("can_list_agents")),
            on_switch_connection=on_switch_connection,
            on_restart_local_server=on_restart_local_server,
        )
        _add_workbench_tab("settings", "服务与设置", self.settings_view)

        wb_row.addWidget(self._nav_rail)
        wb_row.addWidget(self._workbench_stack, 1)

        self._root_indices["workbench"] = self._root_stage.addWidget(
            self._workbench_shell
        )

        # Page 1: CollaborationSpace (strictly mutually exclusive with WorkbenchShell)
        if can_groups:
            self.groups_view = GroupsMonitorView(
                api=api,
                dispatcher=self._dispatcher,
                capabilities=self._caps,
                on_return_to_workbench=self._return_to_workbench,
                on_open_native_conversation=(
                    self._open_native_from_collab if can_native else None
                ),
                on_project_scope_changed=self.set_project_scope,
                on_create_project_requested=self._open_create_project_dialog,
                on_manage_projects_requested=self._open_manage_projects_dialog,
                on_projects_mutated=self._on_projects_mutated,
            )
            self._root_indices["collab"] = self._root_stage.addWidget(self.groups_view)

        # Page 2: NativeSpace (strictly mutually exclusive with WorkbenchShell & CollaborationSpace)
        if can_native:
            self.native_view = NativeConversationsView(
                api=api,
                dispatcher=self._dispatcher,
                capabilities=self._caps,
                on_return=self._handle_native_return,
                on_return_to_workbench=self._return_to_workbench,
                on_open_session_manage=self._open_session_in_workbench,
                on_open_settings=lambda: self.select_tab("settings"),
                on_project_scope_changed=self.set_project_scope,
                on_create_project_requested=self._open_create_project_dialog,
                on_manage_projects_requested=self._open_manage_projects_dialog,
                on_projects_mutated=self._on_projects_mutated,
            )
            self._root_indices["native"] = self._root_stage.addWidget(self.native_view)

        # Global window shortcuts for quick return
        sc_home = QShortcut(QKeySequence("Alt+Home"), self)
        sc_home.activated.connect(self._return_to_workbench)
        sc_back = QShortcut(QKeySequence("Alt+Backspace"), self)
        sc_back.activated.connect(self._handle_alt_back)

        self._fallback_timer = QTimer(self)
        self._fallback_timer.setInterval(5000)
        self._fallback_timer.timeout.connect(self._poll_active_tab)

        self._interaction_reconcile_timer = QTimer(self)
        self._interaction_reconcile_timer.setInterval(15000)
        self._interaction_reconcile_timer.timeout.connect(
            self._reconcile_runtime_interactions_summary
        )

        # Coalesce bursty SSE `projects_updated` signals (e.g. concurrent Agent autonomous grouping)
        self._projects_sse_timer = QTimer(self)
        self._projects_sse_timer.setSingleShot(True)
        self._projects_sse_timer.setInterval(150)
        self._projects_sse_timer.timeout.connect(
            lambda: self.refresh_projects(refresh_active_view=True)
        )

        self._sse_thread: SseSignalThread | None = None
        if start_sse:
            self._start_sse()
            if self.runtime_interactions_view is not None:
                self._interaction_reconcile_timer.start()

        # V2 default workbench tab when returning from CollaborationSpace: 协作者会话 ("sessions")
        if "sessions" in self._workbench_indices:
            self._active_workbench_tab = "sessions"
        elif "approvals" in self._workbench_indices:
            self._active_workbench_tab = "approvals"
        else:
            self._active_workbench_tab = next(iter(self._workbench_indices.keys()))

        # V2 default landing page: CollaborationSpace when observable, otherwise WorkbenchShell
        if self.groups_view is not None:
            self.select_tab("groups")
        else:
            self.select_tab(self._active_workbench_tab)

        self.refresh_pending_approvals_badge(notify_on_increase=False)
        self._reconcile_runtime_interactions_summary()
        self.refresh_projects(refresh_active_view=False)

    # ------------------------------------------------------------------
    # Unified Project Scope & Projects Snapshot Coordination (3 Views)
    # ------------------------------------------------------------------

    @property
    def project_scope(self) -> ProjectScope:
        return self._project_scope

    @property
    def projects_snapshot(self) -> ProjectsSnapshot:
        return self._projects_snapshot

    def set_project_scope(
        self, scope: ProjectScope, *, notice: str | None = None
    ) -> None:
        self._pending_switch_project_id = None
        self._project_scope = scope
        root = self.active_root_page()
        sessions_active = (
            root == "workbench"
            and self.sessions_view is not None
            and self._workbench_stack.currentIndex()
            == self._workbench_indices.get("sessions")
        )
        if self.groups_view is not None:
            if root == "collab":
                self._project_dirty_views.discard("collab")
                self.groups_view.set_project_context(
                    scope, self._projects_snapshot, refresh=True, notice=notice
                )
            else:
                self._project_dirty_views.add("collab")
                self.groups_view.set_project_context(
                    scope, self._projects_snapshot, refresh=False, notice=notice
                )
        if self.sessions_view is not None:
            if sessions_active:
                self._project_dirty_views.discard("sessions")
                self.sessions_view.set_project_context(
                    scope, self._projects_snapshot, refresh=True, notice=notice
                )
            else:
                self._project_dirty_views.add("sessions")
                self.sessions_view.set_project_context(
                    scope, self._projects_snapshot, refresh=False, notice=notice
                )
        if self.native_view is not None:
            if root == "native":
                self._project_dirty_views.discard("native")
                self.native_view.set_project_context(
                    scope, self._projects_snapshot, refresh=True, notice=notice
                )
            else:
                self._project_dirty_views.add("native")
                self.native_view.set_project_context(
                    scope, self._projects_snapshot, refresh=False, notice=notice
                )

    def refresh_projects(
        self,
        *,
        refresh_active_view: bool = False,
        switch_to_project_id: str | None = None,
    ) -> None:
        if not self._can_manage_projects:
            return
        if switch_to_project_id:
            self._pending_switch_project_id = switch_to_project_id
        self._projects_seq += 1
        seq = self._projects_seq

        def _work() -> dict[str, Any]:
            return self._api.list_control_projects()

        def _ok(res: dict[str, Any]) -> None:
            if seq != self._projects_seq:
                return
            prev_snapshot = self._projects_snapshot
            snapshot = ProjectsSnapshot.from_api_payload(res)
            self._projects_snapshot = snapshot

            target_switch_pid = self._pending_switch_project_id
            if target_switch_pid and snapshot.by_id(target_switch_pid) is not None:
                self._pending_switch_project_id = None
                self.set_project_scope(ProjectScope.for_project(target_switch_pid))
                return

            # Deleted-project auto-fallback: switch cleanly to `all` with non-blocking notice,
            # preserving any currently open chat or native transcript scroll position!
            if (
                self._project_scope.kind == "project"
                and snapshot.by_id(self._project_scope.project_id) is None
            ):
                old_rec = prev_snapshot.by_id(self._project_scope.project_id)
                old_name = (
                    old_rec.name
                    if old_rec is not None
                    else str(self._project_scope.project_id)
                )
                self.set_project_scope(
                    ProjectScope.all_items(),
                    notice=f"原项目「{old_name}」已被删除，作用域已自动切回「全部」，当前阅读位置已保留。",
                )
                return

            root = self.active_root_page()
            sessions_active = (
                root == "workbench"
                and self.sessions_view is not None
                and self._workbench_stack.currentIndex()
                == self._workbench_indices.get("sessions")
            )
            if self.groups_view is not None:
                if refresh_active_view and root != "collab":
                    self._project_dirty_views.add("collab")
                elif refresh_active_view and root == "collab":
                    self._project_dirty_views.discard("collab")
                self.groups_view.set_project_context(
                    self._project_scope,
                    snapshot,
                    refresh=(refresh_active_view and root == "collab"),
                )
            if self.sessions_view is not None:
                if refresh_active_view and not sessions_active:
                    self._project_dirty_views.add("sessions")
                elif refresh_active_view and sessions_active:
                    self._project_dirty_views.discard("sessions")
                self.sessions_view.set_project_context(
                    self._project_scope,
                    snapshot,
                    refresh=(refresh_active_view and sessions_active),
                )
            if self.native_view is not None:
                if refresh_active_view and root != "native":
                    self._project_dirty_views.add("native")
                elif refresh_active_view and root == "native":
                    self._project_dirty_views.discard("native")
                self.native_view.set_project_context(
                    self._project_scope,
                    snapshot,
                    refresh=(refresh_active_view and root == "native"),
                )

        self._dispatcher.submit(_work, on_success=_ok)

    def _on_projects_mutated(self, switch_to_project_id: str | None = None) -> None:
        self.refresh_projects(
            refresh_active_view=True,
            switch_to_project_id=switch_to_project_id,
        )

    def _open_create_project_dialog(self) -> None:
        if not self._can_manage_projects:
            return
        raw_name, ok = QInputDialog.getText(
            self,
            "新建项目",
            "输入新项目名称（单行，最多 64 字符；项目为公共辅助组织，不影响权限、上下文与投递）：",
        )
        if not ok:
            return
        name = validate_project_name(raw_name)
        if name is None:
            QMessageBox.warning(
                self, "名称无效", "项目名称不能为空，且须为单行、最多 64 字符。"
            )
            return
        op_id = generate_operation_id("op_prj_new")
        self._dispatcher.submit(
            lambda: self._api.create_control_project(operation_id=op_id, name=name),
            on_success=lambda res: self._on_projects_mutated(
                str(res.get("project_id") or "") or None
            ),
            on_error=lambda e: QMessageBox.warning(
                self, "新建项目失败", format_client_error(e)
            ),
        )

    def _open_manage_projects_dialog(self) -> None:
        if not self._can_manage_projects:
            return
        dlg = ProjectManagementDialog(
            api=self._api,
            dispatcher=self._dispatcher,
            snapshot=self._projects_snapshot,
            on_projects_changed=lambda: self.refresh_projects(refresh_active_view=True),
            parent=self,
        )
        try:
            dlg.exec()
        finally:
            dlg.deleteLater()

    # ------------------------------------------------------------------
    # Public Navigation & RootStage API
    # ------------------------------------------------------------------

    def visible_nav_keys(self) -> list[str]:
        return list(self._nav_buttons.keys())

    def active_root_page(self) -> str:
        cur_idx = self._root_stage.currentIndex()
        for name, idx in self._root_indices.items():
            if idx == cur_idx:
                return name
        return "workbench"

    def select_tab(self, key: str) -> None:
        if key == "groups" and self.groups_view is not None:
            self._switch_root("collab")
            if "collab" in self._project_dirty_views:
                self._project_dirty_views.discard("collab")
                self.groups_view.set_project_context(
                    self._project_scope, self._projects_snapshot, refresh=False
                )
            self.groups_view.on_activated()
            return
        if key == "native_conversations" and self.native_view is not None:
            self.native_view.set_return_origin(
                ReturnOrigin(
                    root="workbench",
                    tab=self._active_workbench_tab,
                    label="工作台",
                )
            )
            self._switch_root("native")
            if "native" in self._project_dirty_views:
                self._project_dirty_views.discard("native")
                self.native_view.set_project_context(
                    self._project_scope, self._projects_snapshot, refresh=False
                )
            self.native_view.on_activated()
            return
        if key not in self._workbench_indices:
            return
        self._active_workbench_tab = key
        self._switch_root("workbench")
        self._workbench_stack.setCurrentIndex(self._workbench_indices[key])
        for k, btn in self._nav_buttons.items():
            is_active = k == key
            btn.setProperty("active", "true" if is_active else "false")
            btn.setIcon(build_nav_icon(k, active=is_active))
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        if key == "sessions":
            self._project_dirty_views.discard("sessions")
        self._refresh_workbench_tab(key)

    def open_native_conversation(
        self,
        session_id: str,
        *,
        origin: ReturnOrigin,
    ) -> None:
        if self.native_view is None:
            return
        if origin.root == "collab" and self.groups_view is not None:
            self._saved_collab_state = self.groups_view.capture_view_state()
        self._switch_root("native")
        self.native_view.open_session(session_id, return_origin=origin)

    def _switch_root(self, target: str) -> None:
        idx = self._root_indices.get(target)
        if idx is None:
            return
        # Clear focus if it currently lives inside an outgoing root page
        focused = QApplication.focusWidget()
        current_page = self._root_stage.currentWidget()
        if (
            focused is not None
            and current_page is not None
            and (focused is current_page or current_page.isAncestorOf(focused))
        ):
            focused.clearFocus()
        self._root_stage.setCurrentIndex(idx)

    def _return_to_workbench(self) -> None:
        self.select_tab(self._active_workbench_tab)

    def _handle_alt_back(self) -> None:
        root = self.active_root_page()
        if root == "native" and self.native_view is not None:
            self._handle_native_return(self.native_view.return_origin)
        elif root == "collab":
            self._return_to_workbench()

    def _open_native_from_sessions(self, session_id: str) -> None:
        self.open_native_conversation(
            session_id,
            origin=ReturnOrigin(root="workbench", tab="sessions", label="协作者会话"),
        )

    def _open_native_from_runtime_interactions(self, session_id: str) -> None:
        self.open_native_conversation(
            session_id,
            origin=ReturnOrigin(
                root="workbench", tab="runtime_interactions", label="运行交互"
            ),
        )

    def _open_native_from_collab(self, session_id: str, source_chat_id: str) -> None:
        self.open_native_conversation(
            session_id,
            origin=ReturnOrigin(
                root="collab",
                chat_id=source_chat_id or None,
                label="协作观测",
            ),
        )

    def _handle_native_return(self, origin: ReturnOrigin) -> None:
        if origin.root == "collab" and self.groups_view is not None:
            self._switch_root("collab")
            dirty_collab = "collab" in self._project_dirty_views
            if dirty_collab:
                self._project_dirty_views.discard("collab")
                self.groups_view.set_project_context(
                    self._project_scope, self._projects_snapshot, refresh=False
                )
            restored = self.groups_view.restore_view_state(self._saved_collab_state)
            if not restored:
                # Chat may have been dissolved or hidden by privacy toggle — safe fallback refresh
                self.groups_view.refresh_all()
            elif dirty_collab:
                # Silently refresh directory & detail tags without disturbing restored page/scroll
                self.groups_view.on_activated()
            return
        target_tab = (
            origin.tab
            if origin.tab and origin.tab in self._workbench_indices
            else self._active_workbench_tab
        )
        self.select_tab(target_tab)

    def _open_session_in_workbench(self, session_id: str) -> None:
        if "sessions" not in self._workbench_indices or self.sessions_view is None:
            self._return_to_workbench()
            return
        self.select_tab("sessions")
        self.sessions_view.select_session_by_id(session_id)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        target_w = (
            _NAV_WIDTH_NARROW_PX
            if self.width() <= NARROW_BREAKPOINT_PX
            else _NAV_WIDTH_WIDE_PX
        )
        if self._nav_rail.width() != target_w:
            self._nav_rail.setFixedWidth(target_w)

    # ------------------------------------------------------------------
    # Badges, Polling, SSE & Lifecycle
    # ------------------------------------------------------------------

    def _sync_space_urgent_badges(self) -> None:
        if self.groups_view is not None:
            self.groups_view.set_urgent_badge(
                self._pending_approval_count, self._pending_interaction_count
            )
        if self.native_view is not None:
            self.native_view.set_urgent_badge(
                self._pending_approval_count, self._pending_interaction_count
            )

    def _update_approval_badge(
        self, pending_count: int, *, notify_on_increase: bool = False
    ) -> None:
        prev = self._pending_approval_count
        self._pending_approval_count = max(0, int(pending_count))
        btn = self._nav_buttons.get("approvals")
        if btn is not None:
            btn.setText(
                f"审批中心 ({self._pending_approval_count})"
                if self._pending_approval_count > 0
                else "审批中心"
            )
        self._sync_space_urgent_badges()
        if (
            notify_on_increase
            and self._pending_approval_count > prev
            and self._on_approval_tray_notice is not None
        ):
            self._on_approval_tray_notice(self._pending_approval_count)

    def refresh_pending_approvals_badge(
        self, *, notify_on_increase: bool = False
    ) -> None:
        if "approvals" not in self._nav_buttons:
            return

        def _work() -> dict[str, Any]:
            return self._api.list_control_approvals(status="pending", limit=1)

        def _ok(res: dict[str, Any]) -> None:
            cnt = int(res.get("pending_count", 0))
            self._update_approval_badge(cnt, notify_on_increase=notify_on_increase)

        self._dispatcher.submit(_work, on_success=_ok)

    def _update_interaction_badge(self, pending_count: int) -> None:
        self._pending_interaction_count = max(0, int(pending_count))
        btn = self._nav_buttons.get("runtime_interactions")
        if btn is not None:
            btn.setText(
                f"运行交互 ({self._pending_interaction_count})"
                if self._pending_interaction_count > 0
                else "运行交互"
            )
        self._sync_space_urgent_badges()

    def _reconcile_runtime_interactions_summary(self) -> None:
        if "runtime_interactions" not in self._nav_buttons:
            return

        def _work() -> dict[str, Any]:
            return self._api.list_runtime_interactions(limit=1)

        def _ok(res: dict[str, Any]) -> None:
            cnt = int(res.get("pending_count", 0))
            rev = int(res.get("revision", 0))
            changed = (
                rev != self._last_interaction_revision
                or cnt != self._pending_interaction_count
            )
            self._last_interaction_revision = rev
            self._update_interaction_badge(cnt)
            if (
                changed
                and self.runtime_interactions_view is not None
                and self.active_root_page() == "workbench"
                and self._workbench_stack.currentIndex()
                == self._workbench_indices.get("runtime_interactions")
            ):
                self.runtime_interactions_view.refresh()

        self._dispatcher.submit(_work, on_success=_ok)

    def _refresh_workbench_tab(self, key: str) -> None:
        if key == "approvals" and self.approvals_view is not None:
            self.approvals_view.refresh()
        elif (
            key == "runtime_interactions" and self.runtime_interactions_view is not None
        ):
            self.runtime_interactions_view.refresh()
        elif key == "agents" and self.agents_view is not None:
            self.agents_view.refresh()
        elif key == "sessions" and self.sessions_view is not None:
            self.sessions_view.refresh()
        elif key == "tickets" and self.tickets_view is not None:
            self.tickets_view.refresh()
        elif key == "outbox" and self.outbox_view is not None:
            self.outbox_view.refresh()
        elif key == "settings":
            self.settings_view.refresh()

    def _poll_active_tab(self) -> None:
        root = self.active_root_page()
        if root == "collab" and self.groups_view is not None:
            self.groups_view.handle_group_signal("")
        elif root == "workbench":
            cur_idx = self._workbench_stack.currentIndex()
            for k, idx in self._workbench_indices.items():
                if idx == cur_idx:
                    self._refresh_workbench_tab(k)
                    break
        # Note: NativeSpace intentionally does NOT poll all native sources in the background
        self.refresh_pending_approvals_badge(notify_on_increase=False)

    def _start_sse(self) -> None:
        sse = SseSignalThread(self._api, parent=self)
        sse.connected.connect(self._on_sse_connected)
        sse.disconnected.connect(self._on_sse_disconnected)
        sse.workspace_group_updated.connect(self._on_workspace_group_updated)
        sse.directory_updated.connect(self._on_directory_updated)
        sse.delivery_updated.connect(self._on_delivery_updated)
        sse.approval_updated.connect(self._on_approval_updated)
        sse.runtime_interaction_updated.connect(self._on_runtime_interaction_updated)
        sse.projects_updated.connect(self._on_projects_updated)
        sse.session_invalidated.connect(self._handle_session_invalidated)
        self._sse_thread = sse
        sse.start()

    def stop_background_tasks(self) -> None:
        self._fallback_timer.stop()
        self._interaction_reconcile_timer.stop()
        self._projects_sse_timer.stop()
        if self._sse_thread is not None:
            self._sse_thread.request_stop()
            self._sse_thread.wait(3000)
            self._sse_thread = None
        self._api.close()

    def _on_sse_connected(self) -> None:
        reconnecting = self._fallback_timer.isActive()
        self._fallback_timer.stop()
        self._sse_pill.setObjectName("StatusPillOk")
        self._sse_pill.setText("实时信号已连接")
        self._sse_pill.style().unpolish(self._sse_pill)
        self._sse_pill.style().polish(self._sse_pill)
        if (
            reconnecting
            and self.groups_view is not None
            and self.active_root_page() == "collab"
        ):
            self.groups_view.handle_group_signal("")
        self.refresh_pending_approvals_badge(notify_on_increase=False)
        self._reconcile_runtime_interactions_summary()
        self.refresh_projects(refresh_active_view=reconnecting)

    def _on_sse_disconnected(self, _reason: str) -> None:
        if not self._fallback_timer.isActive():
            self._fallback_timer.start()
        self._sse_pill.setObjectName("StatusPillWarn")
        self._sse_pill.setText("重连中（轮询兜底）")
        self._sse_pill.style().unpolish(self._sse_pill)
        self._sse_pill.style().polish(self._sse_pill)

    def _on_approval_updated(self, _request_id: str) -> None:
        self.refresh_pending_approvals_badge(notify_on_increase=True)
        if (
            self.approvals_view is not None
            and self.active_root_page() == "workbench"
            and self._workbench_stack.currentIndex()
            == self._workbench_indices.get("approvals")
        ):
            self.approvals_view.refresh()

    def _on_runtime_interaction_updated(self) -> None:
        self._reconcile_runtime_interactions_summary()
        if (
            self.runtime_interactions_view is not None
            and self.active_root_page() == "workbench"
            and self._workbench_stack.currentIndex()
            == self._workbench_indices.get("runtime_interactions")
        ):
            self.runtime_interactions_view.refresh()

    def _on_projects_updated(self) -> None:
        self._projects_sse_timer.start()

    def _on_workspace_group_updated(self, chat_id: str) -> None:
        self.refresh_projects(refresh_active_view=False)
        if self.groups_view is not None and self.active_root_page() == "collab":
            self.groups_view.handle_group_signal(chat_id)

    def _on_directory_updated(self) -> None:
        self.refresh_projects(refresh_active_view=False)
        root = self.active_root_page()
        if root == "collab" and self.groups_view is not None:
            self.groups_view.handle_group_signal("")
            return
        if root == "native" and self.native_view is not None:
            self.native_view.refresh_directory()
            return
        cur_idx = self._workbench_stack.currentIndex()
        if self.agents_view is not None and cur_idx == self._workbench_indices.get(
            "agents"
        ):
            self.agents_view.refresh()
        elif self.sessions_view is not None and cur_idx == self._workbench_indices.get(
            "sessions"
        ):
            self.sessions_view.refresh()
        elif self.tickets_view is not None and cur_idx == self._workbench_indices.get(
            "tickets"
        ):
            self.tickets_view.refresh()

    def _on_delivery_updated(self) -> None:
        if (
            self.outbox_view is not None
            and self.active_root_page() == "workbench"
            and self._workbench_stack.currentIndex()
            == self._workbench_indices.get("outbox")
        ):
            self.outbox_view.refresh()

    def _handle_session_invalidated(self) -> None:
        self.stop_background_tasks()
        self._projects_seq += 1
        self._project_scope = ProjectScope.all_items()
        self._projects_snapshot = ProjectsSnapshot()
        self._project_dirty_views.clear()
        self._pending_switch_project_id = None
        if self.groups_view is not None:
            self.groups_view.clear_state()
        if self.sessions_view is not None:
            self.sessions_view.clear_state()
        if self.native_view is not None:
            self.native_view.clear_state()
        if self.runtime_interactions_view is not None:
            self.runtime_interactions_view.clear_state()
        QMessageBox.warning(
            self,
            "维护凭证已失效",
            "当前控制面维护凭证 (mao1.) 已被吊销或已失效，实时连接已断开，请重新连接。",
        )
        self._on_session_invalidated()

    def force_close(self) -> None:
        self._force_quit = True
        self.stop_background_tasks()
        self.close()

    def closeEvent(self, event: QCloseEvent) -> None:
        if (
            not self._force_quit
            and self._profile.mode == "local_embedded"
            and self._profile.minimize_to_tray_on_close
            and self._tray_available
        ):
            event.ignore()
            self.hide()
            if not self._tray_notified_once and self._on_minimized_to_tray is not None:
                self._tray_notified_once = True
                self._on_minimized_to_tray()
            return
        self.stop_background_tasks()
        if not self._force_quit and self._on_final_close is not None:
            self._on_final_close()
        event.accept()
