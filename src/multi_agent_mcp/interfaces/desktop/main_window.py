"""Main native PySide6 desktop console shell with Approvals badge, monitoring, dual-layer credentials, and zero-login local mode."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from multi_agent_mcp.interfaces.desktop.api_client import DesktopApiClient
from multi_agent_mcp.interfaces.desktop.config_store import (
    ConnectionProfile,
    CredentialStore,
    DesktopConfig,
    DesktopConfigStore,
)
from multi_agent_mcp.interfaces.desktop.icons import build_nav_icon
from multi_agent_mcp.interfaces.desktop.sse_worker import (
    AsyncTaskDispatcher,
    SseSignalThread,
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
from multi_agent_mcp.interfaces.desktop.views.outbox_view import OutboxView
from multi_agent_mcp.interfaces.desktop.views.runtime_interactions_view import (
    RuntimeInteractionsView,
)
from multi_agent_mcp.interfaces.desktop.views.sessions_view import SessionsView
from multi_agent_mcp.interfaces.desktop.views.settings_view import SettingsView
from multi_agent_mcp.interfaces.desktop.views.tickets_view import TicketsView


class MainWindow(QMainWindow):
    """Control-Plane native desktop console consuming `/api/v1` and `/api/v1/control/events/stream`."""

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

        self.setWindowTitle(f"Multi-Agent MCP 控制台 · {profile.name}")
        self.setWindowIcon(build_app_icon())
        self.resize(1260, 790)
        self.setMinimumSize(980, 620)

        self._dispatcher = AsyncTaskDispatcher(self)

        central = QWidget()
        self.setCentralWidget(central)
        outer = QHBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # === Left Navigation Rail ===
        nav_rail = QWidget()
        nav_rail.setObjectName("NavRail")
        nav_rail.setFixedWidth(192)
        nav_lay = QVBoxLayout(nav_rail)
        nav_lay.setContentsMargins(10, 12, 10, 12)
        nav_lay.setSpacing(4)

        brand = QWidget()
        brand.setObjectName("NavBrand")
        brand_lay = QHBoxLayout(brand)
        brand_lay.setContentsMargins(6, 4, 6, 12)
        brand_lay.setSpacing(10)
        logo_lbl = QLabel()
        logo_lbl.setPixmap(build_app_icon().pixmap(QSize(28, 28)))
        logo_lbl.setFixedSize(28, 28)
        brand_lay.addWidget(logo_lbl)
        brand_text = QVBoxLayout()
        brand_text.setContentsMargins(0, 0, 0, 0)
        brand_text.setSpacing(1)
        brand_text.addWidget(
            plain_label("Multi-Agent MCP", object_name="NavBrandTitle")
        )
        brand_text.addWidget(plain_label("控制面工作台", object_name="NavBrandSub"))
        brand_lay.addLayout(brand_text, 1)
        nav_lay.addWidget(brand)

        # === Right Workspace Area: Top Status Bar + Stacked Views ===
        right_shell = QWidget()
        right_lay = QVBoxLayout(right_shell)
        right_lay.setContentsMargins(0, 0, 0, 0)
        right_lay.setSpacing(0)

        top_bar = QWidget()
        top_bar.setObjectName("TopBar")
        top_bar.setFixedHeight(52)
        tb = QHBoxLayout(top_bar)
        tb.setContentsMargins(16, 8, 16, 8)
        tb.setSpacing(10)

        workspace_lbl = ElidedLabel(profile.name, object_name="SectionTitle")
        workspace_lbl.setToolTip(f"当前工作区：{profile.name}\nMCP 地址：{mcp_url}")
        workspace_lbl.setSizePolicy(
            QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred
        )
        workspace_lbl.setMinimumWidth(110)
        tb.addWidget(workspace_lbl)

        div = QFrame()
        div.setObjectName("TopBarDivider")
        div.setFixedHeight(18)
        tb.addWidget(div)

        tb.addWidget(plain_label(server_mode_label, object_name="StatusPillOk"))
        self._sse_pill = plain_label("实时连接中...", object_name="StatusPillInfo")
        tb.addWidget(self._sse_pill)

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
        actor_lbl.setMinimumWidth(68)
        tb.addWidget(actor_lbl, 1)

        btn_copy_mcp = QPushButton("复制 MCP 地址")
        btn_copy_mcp.setToolTip(mcp_url)
        btn_copy_mcp.clicked.connect(lambda: QApplication.clipboard().setText(mcp_url))
        tb.addWidget(btn_copy_mcp)

        btn_switch = QPushButton("切换连接")
        btn_switch.clicked.connect(on_switch_connection)
        tb.addWidget(btn_switch)
        right_lay.addWidget(top_bar)

        self._stack = QStackedWidget()
        self._nav_buttons: dict[str, QPushButton] = {}
        self._nav_indices: dict[str, int] = {}

        self.approvals_view: ApprovalsView | None = None
        self.runtime_interactions_view: RuntimeInteractionsView | None = None
        self.groups_view: GroupsMonitorView | None = None
        self.agents_view: AgentsView | None = None
        self.sessions_view: SessionsView | None = None
        self.tickets_view: TicketsView | None = None
        self.outbox_view: OutboxView | None = None

        def _add_tab(key: str, label: str, widget: QWidget) -> None:
            idx = self._stack.addWidget(widget)
            btn = QPushButton(label)
            btn.setObjectName("NavBtn")
            btn.setIcon(build_nav_icon(key, active=False))
            btn.setIconSize(QSize(16, 16))
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _checked=False, k=key: self.select_tab(k))
            nav_lay.addWidget(btn)
            self._nav_buttons[key] = btn
            self._nav_indices[key] = idx

        has_collab_section = any(
            (
                self._caps.get("can_manage_approvals", True),
                self._caps.get("can_respond_runtime_interactions"),
                self._caps.get("can_observe_groups"),
                self._caps.get("can_inspect_private_history"),
            )
        )
        if has_collab_section:
            nav_lay.addWidget(plain_label("审批与协作", object_name="NavSectionLabel"))

        if self._caps.get("can_manage_approvals", True):
            self.approvals_view = ApprovalsView(
                api=api,
                dispatcher=self._dispatcher,
                on_pending_count_changed=self._update_approval_badge,
            )
            _add_tab("approvals", "审批中心", self.approvals_view)

        if self._caps.get("can_respond_runtime_interactions"):
            self.runtime_interactions_view = RuntimeInteractionsView(
                api=api,
                dispatcher=self._dispatcher,
                on_pending_count_changed=self._update_interaction_badge,
            )
            _add_tab("runtime_interactions", "运行交互", self.runtime_interactions_view)

        if self._caps.get("can_observe_groups") or self._caps.get(
            "can_inspect_private_history"
        ):
            self.groups_view = GroupsMonitorView(
                api=api,
                dispatcher=self._dispatcher,
                capabilities=self._caps,
            )
            obs_label = (
                "协作观测" if self._caps.get("can_observe_direct_chats") else "群聊观测"
            )
            _add_tab("groups", obs_label, self.groups_view)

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
            _add_tab("agents", "执行环境 Agents", self.agents_view)

        if self._caps.get("can_manage_sessions") or self._caps.get("can_list_agents"):
            self.sessions_view = SessionsView(
                api=api,
                dispatcher=self._dispatcher,
                capabilities=self._caps,
                mcp_url=mcp_url,
            )
            _add_tab("sessions", "AgentSessions", self.sessions_view)

        if self._caps.get("can_manage_tickets"):
            self.tickets_view = TicketsView(
                api=api,
                dispatcher=self._dispatcher,
                mcp_url=mcp_url,
            )
            _add_tab("tickets", "协作凭证", self.tickets_view)

        if self._caps.get("can_list_agents"):
            self.outbox_view = OutboxView(
                api=api, dispatcher=self._dispatcher, capabilities=self._caps
            )
            _add_tab("outbox", "投递监控 Outbox", self.outbox_view)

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
        _add_tab("settings", "服务与设置", self.settings_view)

        right_lay.addWidget(self._stack, 1)
        outer.addWidget(nav_rail)
        outer.addWidget(right_shell, 1)

        self._fallback_timer = QTimer(self)
        self._fallback_timer.setInterval(5000)
        self._fallback_timer.timeout.connect(self._poll_active_tab)

        # Low-frequency summary reconciler active even while SSE is connected (protects against bounded SSE queue drops)
        self._interaction_reconcile_timer = QTimer(self)
        self._interaction_reconcile_timer.setInterval(15000)
        self._interaction_reconcile_timer.timeout.connect(
            self._reconcile_runtime_interactions_summary
        )

        self._sse_thread: SseSignalThread | None = None
        if start_sse:
            self._start_sse()
            if self.runtime_interactions_view is not None:
                self._interaction_reconcile_timer.start()

        default_tab = (
            "groups"
            if "groups" in self._nav_indices
            else next(iter(self._nav_indices.keys()))
        )
        self.select_tab(default_tab)
        self.refresh_pending_approvals_badge(notify_on_increase=False)
        self._reconcile_runtime_interactions_summary()

    def visible_nav_keys(self) -> list[str]:
        return list(self._nav_indices.keys())

    def select_tab(self, key: str) -> None:
        if key not in self._nav_indices:
            return
        self._stack.setCurrentIndex(self._nav_indices[key])
        for k, btn in self._nav_buttons.items():
            is_active = k == key
            btn.setProperty("active", "true" if is_active else "false")
            btn.setIcon(build_nav_icon(k, active=is_active))
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        self._refresh_tab(key)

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
        if (
            notify_on_increase
            and self._pending_approval_count > prev
            and self._on_approval_tray_notice is not None
        ):
            self._on_approval_tray_notice(self._pending_approval_count)

    def refresh_pending_approvals_badge(
        self, *, notify_on_increase: bool = False
    ) -> None:
        """Query authoritative server `pending_count` (NEVER blindly +1 on SSE signals)."""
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

    def _reconcile_runtime_interactions_summary(self) -> None:
        """Lightweight limit=1 summary check catching queue drops or same-count revision changes."""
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
                and self._stack.currentIndex()
                == self._nav_indices.get("runtime_interactions")
            ):
                self.runtime_interactions_view.refresh()

        self._dispatcher.submit(_work, on_success=_ok)

    def _refresh_tab(self, key: str) -> None:
        if key == "approvals" and self.approvals_view is not None:
            self.approvals_view.refresh()
        elif (
            key == "runtime_interactions" and self.runtime_interactions_view is not None
        ):
            self.runtime_interactions_view.refresh()
        elif key == "groups" and self.groups_view is not None:
            self.groups_view.refresh_all()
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
        cur_idx = self._stack.currentIndex()
        for k, idx in self._nav_indices.items():
            if idx == cur_idx:
                self._refresh_tab(k)
                break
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
        sse.session_invalidated.connect(self._handle_session_invalidated)
        self._sse_thread = sse
        sse.start()

    def stop_background_tasks(self) -> None:
        self._fallback_timer.stop()
        self._interaction_reconcile_timer.stop()
        if self._sse_thread is not None:
            self._sse_thread.request_stop()
            self._sse_thread.wait(3000)
            self._sse_thread = None
        self._api.close()

    def _on_sse_connected(self) -> None:
        self._fallback_timer.stop()
        self._sse_pill.setObjectName("StatusPillOk")
        self._sse_pill.setText("实时信号已连接")
        self._sse_pill.style().polish(self._sse_pill)
        self.refresh_pending_approvals_badge(notify_on_increase=False)
        self._reconcile_runtime_interactions_summary()

    def _on_sse_disconnected(self, _reason: str) -> None:
        if not self._fallback_timer.isActive():
            self._fallback_timer.start()
        self._sse_pill.setObjectName("StatusPillWarn")
        self._sse_pill.setText("重连中（轮询兜底）")
        self._sse_pill.style().polish(self._sse_pill)

    def _on_approval_updated(self, _request_id: str) -> None:
        self.refresh_pending_approvals_badge(notify_on_increase=True)
        if (
            self.approvals_view is not None
            and self._stack.currentIndex() == self._nav_indices.get("approvals")
        ):
            self.approvals_view.refresh()

    def _on_runtime_interaction_updated(self) -> None:
        self._reconcile_runtime_interactions_summary()
        if (
            self.runtime_interactions_view is not None
            and self._stack.currentIndex()
            == self._nav_indices.get("runtime_interactions")
        ):
            self.runtime_interactions_view.refresh()

    def _on_workspace_group_updated(self, chat_id: str) -> None:
        if (
            self.groups_view is not None
            and self._stack.currentIndex() == self._nav_indices.get("groups")
        ):
            self.groups_view.handle_group_signal(chat_id)

    def _on_directory_updated(self) -> None:
        cur_idx = self._stack.currentIndex()
        if self.groups_view is not None and cur_idx == self._nav_indices.get("groups"):
            self.groups_view.refresh_all()
        elif self.agents_view is not None and cur_idx == self._nav_indices.get(
            "agents"
        ):
            self.agents_view.refresh()
        elif self.sessions_view is not None and cur_idx == self._nav_indices.get(
            "sessions"
        ):
            self.sessions_view.refresh()
        elif self.tickets_view is not None and cur_idx == self._nav_indices.get(
            "tickets"
        ):
            self.tickets_view.refresh()

    def _on_delivery_updated(self) -> None:
        if (
            self.outbox_view is not None
            and self._stack.currentIndex() == self._nav_indices.get("outbox")
        ):
            self.outbox_view.refresh()

    def _handle_session_invalidated(self) -> None:
        self.stop_background_tasks()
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
