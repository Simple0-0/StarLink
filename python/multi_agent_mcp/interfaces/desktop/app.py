"""Top-level PySide6 desktop application bootstrap, single-instance guard, system tray, and auto-connect flow."""

from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path
from typing import Any

from PySide6.QtCore import QTimer
from PySide6.QtGui import QAction
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication, QDialog, QMenu, QSystemTrayIcon

from multi_agent_mcp.interfaces.desktop.api_client import (
    ApiClientError,
    DesktopApiClient,
)
from multi_agent_mcp.interfaces.desktop.config_store import (
    ConnectionProfile,
    CredentialStore,
    DesktopConfig,
    DesktopConfigStore,
    build_default_credential_store,
)
from multi_agent_mcp.interfaces.desktop.dialogs.connection_dialog import (
    ConnectionDialog,
)
from multi_agent_mcp.interfaces.desktop.main_window import MainWindow
from multi_agent_mcp.interfaces.desktop.theme import apply_app_theme, build_app_icon

from .server_process import ServerProcess


def _single_instance_key(data_dir: Path, db_override: Path | None) -> str:
    raw = f"{data_dir.resolve()}::{db_override.resolve() if db_override else 'default'}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return f"multi_agent_mcp_desktop_{digest}"


def _try_notify_existing_instance(key: str) -> bool:
    sock = QLocalSocket()
    sock.connectToServer(key)
    if sock.waitForConnected(400):
        sock.write(b"RAISE\n")
        sock.flush()
        sock.waitForBytesWritten(300)
        sock.disconnectFromServer()
        return True
    return False


class DesktopAppController:
    """Coordinates local service ownership, DPAPI credentials, tray icon, and MainWindow swaps."""

    def __init__(
        self,
        *,
        qt_app: QApplication,
        config_store: DesktopConfigStore,
        credential_store: CredentialStore,
        initial_token_override: str | None = None,
    ) -> None:
        self._qt_app = qt_app
        self._config_store = config_store
        self._credential_store = credential_store
        self._config: DesktopConfig = config_store.load()
        self._initial_token_override = initial_token_override

        self._server = ServerProcess()
        self._generation = 0
        self._watch = QTimer(qt_app)
        self._watch.setInterval(250)
        self._watch.timeout.connect(self._observe_service)
        self._watch.start()
        self._window: MainWindow | None = None
        self._tray: QSystemTrayIcon | None = None
        self._local_ipc: QLocalServer | None = None
        self._mcp_url_current: str = ""
        self._setup_tray()

    def _observe_service(self) -> None:
        if self._window is not None and self._server.failed:
            self._teardown_active_window()
            self._server.stop()
            self._on_session_invalidated()

    def _setup_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            self._tray = None
            return
        tray = QSystemTrayIcon(build_app_icon(), self._qt_app)
        tray.setToolTip("Multi-Agent MCP 协作工作台")
        menu = QMenu()
        act_show = QAction("显示主窗口", menu)
        act_show.triggered.connect(self.raise_window)
        menu.addAction(act_show)

        act_copy = QAction("复制 MCP 服务地址", menu)
        act_copy.triggered.connect(self._copy_mcp_url)
        menu.addAction(act_copy)

        menu.addSeparator()
        act_quit = QAction("彻底退出（停止本机 MCP 服务）", menu)
        act_quit.triggered.connect(self.quit_application)
        menu.addAction(act_quit)

        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        self._tray = tray

    def attach_single_instance_server(self, key: str) -> None:
        QLocalServer.removeServer(key)
        srv = QLocalServer(self._qt_app)
        if srv.listen(key):
            srv.newConnection.connect(self._on_ipc_connection)
            self._local_ipc = srv

    def _on_ipc_connection(self) -> None:
        if self._local_ipc is None:
            return
        sock = self._local_ipc.nextPendingConnection()
        if sock is not None:
            sock.waitForReadyRead(200)
            sock.close()
            self.raise_window()

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.raise_window()

    def _copy_mcp_url(self) -> None:
        if self._mcp_url_current:
            QApplication.clipboard().setText(self._mcp_url_current)

    def raise_window(self) -> None:
        if self._window is not None:
            self._window.showNormal()
            self._window.raise_()
            self._window.activateWindow()

    def _notify_tray_minimized(self) -> None:
        if self._tray is not None:
            self._tray.showMessage(
                "Multi-Agent MCP 仍在后台运行",
                f"本机 MCP 服务持续在线（{self._mcp_url_current}），右键托盘图标可彻底退出。",
                QSystemTrayIcon.MessageIcon.Information,
                3500,
            )

    def _notify_tray_pending_approvals(self, pending_count: int) -> None:
        if self._tray is not None and pending_count > 0:
            self._tray.showMessage(
                "收到新的 Agent 审批申请",
                f"当前有 {pending_count} 条待审批申请，请打开「审批中心」一键核准或拒绝。",
                QSystemTrayIcon.MessageIcon.Information,
                4000,
            )

    def start(self, *, override_profile: ConnectionProfile | None = None) -> bool:
        if override_profile is not None:
            self._config.upsert_profile(override_profile)
            self._config.active_profile_id = override_profile.profile_id
            self._config_store.save(self._config)

        profile = self._config.get_active_profile()
        token = self._initial_token_override or self._credential_store.load_token(
            profile.profile_id
        )
        self._initial_token_override = None
        return self._connect_with_fallback(
            profile=profile,
            token=token,
            remember_token=True,
            auto_attempt=True,
        )

    def _connect_with_fallback(
        self,
        *,
        profile: ConnectionProfile,
        token: str | None,
        remember_token: bool,
        auto_attempt: bool,
    ) -> bool:
        banner: str | None = None
        cur_profile = profile
        cur_token = token
        cur_remember = remember_token

        while True:
            if auto_attempt:
                auto_attempt = False
                ok, err_msg = self._try_activate(
                    cur_profile, cur_token, remember_token=cur_remember
                )
                if ok:
                    return True
                banner = err_msg

            dlg = ConnectionDialog(
                config_store=self._config_store,
                config=self._config,
                credential_store=self._credential_store,
                error_banner=banner,
                parent=self._window,
            )
            accepted = (
                dlg.exec() == QDialog.DialogCode.Accepted
                and dlg.selected_profile is not None
            )
            picked_profile = dlg.selected_profile
            picked_token = dlg.entered_token
            picked_remember = dlg.remember_token
            dlg.deleteLater()
            self._qt_app.processEvents()
            if not accepted or picked_profile is None:
                return self._window is not None
            cur_profile = picked_profile
            cur_token = picked_token or self._credential_store.load_token(
                cur_profile.profile_id
            )
            cur_remember = picked_remember
            ok, err_msg = self._try_activate(
                cur_profile, cur_token, remember_token=cur_remember
            )
            if ok:
                return True
            banner = err_msg

    def _try_activate(
        self,
        profile: ConnectionProfile,
        token: str | None,
        *,
        remember_token: bool,
    ) -> tuple[bool, str | None]:
        self._generation += 1
        generation = self._generation
        authority = None
        self._teardown_active_window()
        self._server.stop()

        server_mode_label = "远端服务"
        base_url = profile.effective_base_url
        mcp_url = profile.effective_mcp_url
        active_token = (token or "").strip()

        if profile.mode == "local_embedded":
            # Ensure local embedded mode never reuses a stored remote token; local console uses ephemeral memory-only mac1.
            self._credential_store.delete_token(profile.profile_id)
            try:
                srv_status = self._server.start(
                    profile, credential_store=self._credential_store
                )
            except Exception as exc:
                return False, f"启动本机服务失败：{exc}"
            authority = srv_status.authority
            base_url = srv_status.base_url
            mcp_url = srv_status.mcp_url
            server_mode_label = "本机自托管 · 免登录"
            active_token = (srv_status.local_console_secret or "").strip()
            remember_token = False

        if not active_token:
            return (
                False,
                "缺少远端维护凭证，请粘贴有效的控制面维护凭证 (mao1.*)。",
            )

        api = DesktopApiClient(
            base_url=base_url,
            bearer_token=active_token,
            authority=authority,
            allow_system_proxy=profile.allow_system_proxy,
        )
        try:
            me: dict[str, Any] = api.verify_console_me()
        except ApiClientError as exc:
            api.close()
            self._server.stop()
            if exc.is_auth_failure and profile.mode == "remote":
                self._credential_store.delete_token(profile.profile_id)
            return False, f"身份认证失败 [{exc.code}]：{exc.message}"
        except Exception as exc:
            api.close()
            self._server.stop()
            return False, f"连接服务失败：{exc}"

        if remember_token and profile.mode == "remote":
            self._credential_store.save_token(profile.profile_id, active_token)

        self._mcp_url_current = mcp_url
        if self._tray is not None:
            self._tray.setToolTip(f"Multi-Agent MCP · {profile.name} ({mcp_url})")

        win = MainWindow(
            api=api,
            profile=profile,
            me_payload=me,
            server_mode_label=server_mode_label,
            mcp_url=mcp_url,
            config_store=self._config_store,
            config=self._config,
            credential_store=self._credential_store,
            tray_available=self._tray is not None,
            on_switch_connection=self._open_connection_switcher,
            on_restart_local_server=self._restart_local_server,
            on_session_invalidated=lambda: (
                self._on_session_invalidated()
                if generation == self._generation
                else None
            ),
            on_minimized_to_tray=self._notify_tray_minimized,
            on_approval_tray_notice=self._notify_tray_pending_approvals,
            on_final_close=self.quit_application,
        )
        self._window = win
        win.show()
        return True, None

    def _teardown_active_window(self) -> None:
        if self._window is not None:
            win = self._window
            self._window = None
            win.force_close()
            win.deleteLater()
            self._qt_app.processEvents()

    def _open_connection_switcher(self) -> None:
        prof = self._config.get_active_profile()
        tok = self._credential_store.load_token(prof.profile_id)
        self._connect_with_fallback(
            profile=prof, token=tok, remember_token=True, auto_attempt=False
        )

    def _restart_local_server(self) -> None:
        prof = self._config.get_active_profile()
        tok = self._credential_store.load_token(prof.profile_id)
        self._connect_with_fallback(
            profile=prof, token=tok, remember_token=True, auto_attempt=True
        )

    def _on_session_invalidated(self) -> None:
        prof = self._config.get_active_profile()
        self._credential_store.delete_token(prof.profile_id)
        if not self._connect_with_fallback(
            profile=prof, token=None, remember_token=True, auto_attempt=False
        ):
            self.quit_application()

    def quit_application(self) -> None:
        self._generation += 1
        self._watch.stop()
        self._teardown_active_window()
        self._server.stop()
        if self._local_ipc is not None:
            self._local_ipc.close()
            self._local_ipc = None
        if self._tray is not None:
            self._tray.hide()
            self._tray = None
        self._qt_app.quit()


def _ensure_windowless_stdio(data_dir: Path) -> None:
    """Under Windows pythonw.exe, sys.stdout/sys.stderr are None; bind them safely to desktop.log."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        stream = open(data_dir / "desktop.log", "a", encoding="utf-8", buffering=1)
    except OSError:
        stream = open(os.devnull, "w", encoding="utf-8")
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream


def launch_desktop_app(
    *,
    data_dir: Path | None = None,
    db_path: Path | None = None,
    blob_dir: Path | None = None,
    host: str = "127.0.0.1",
    port: int = 8765,
    token_file: Path | None = None,
    remote_url: str | None = None,
    pull_only: bool = False,
    no_managed_runtime: bool = False,
    disable_wakeup_guard: bool = False,
    wakeup_window_seconds: int | None = None,
    max_agent_wakeups: int | None = None,
    wakeup_cooldown_seconds: int | None = None,
    runtime_idle_ttl_seconds: int | None = None,
    hide_direct_chats: bool = False,
) -> int:
    """Launch the standalone PySide6 Multi-Agent MCP desktop application."""
    config_store = DesktopConfigStore(data_dir=data_dir)
    _ensure_windowless_stdio(config_store.data_dir)
    cred_store = build_default_credential_store(config_store.data_dir)

    qt_app = QApplication.instance() or QApplication(sys.argv[:1])
    assert isinstance(qt_app, QApplication)
    qt_app.setApplicationName("Multi-Agent MCP")
    qt_app.setQuitOnLastWindowClosed(False)
    apply_app_theme(qt_app)

    inst_key = _single_instance_key(config_store.data_dir, db_path)
    if _try_notify_existing_instance(inst_key):
        return 0

    override_prof: ConnectionProfile | None = None
    if remote_url:
        override_prof = ConnectionProfile(
            profile_id="cli_remote",
            name=f"远端 ({remote_url})",
            mode="remote",
            base_url=remote_url.strip().rstrip("/"),
        )
    elif db_path is not None:
        override_prof = config_store.make_default_local_profile(
            db_path=db_path,
            blob_dir=blob_dir,
            host=host,
            port=port,
            profile_id="cli_local",
            name=f"本机 ({db_path.stem})",
        )
        override_prof.pull_only = pull_only
        override_prof.no_managed_runtime = no_managed_runtime
        if disable_wakeup_guard:
            override_prof.wakeup_guard_enabled = False
        if wakeup_window_seconds is not None:
            override_prof.wakeup_window_seconds = int(wakeup_window_seconds)
        if max_agent_wakeups is not None:
            override_prof.max_agent_wakeups_per_window = int(max_agent_wakeups)
        if wakeup_cooldown_seconds is not None:
            override_prof.wakeup_cooldown_seconds = int(wakeup_cooldown_seconds)
        if runtime_idle_ttl_seconds is not None:
            override_prof.runtime_idle_ttl_seconds = max(
                10, int(runtime_idle_ttl_seconds)
            )
        if hide_direct_chats:
            override_prof.allow_direct_chat_audit = False

    token_override: str | None = None
    if token_file is not None:
        token_override = token_file.read_text(encoding="utf-8").strip()

    controller = DesktopAppController(
        qt_app=qt_app,
        config_store=config_store,
        credential_store=cred_store,
        initial_token_override=token_override,
    )
    controller.attach_single_instance_server(inst_key)

    if not controller.start(override_profile=override_prof):
        controller.quit_application()
        return 0

    return int(qt_app.exec())
