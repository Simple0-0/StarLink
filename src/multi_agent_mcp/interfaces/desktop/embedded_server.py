"""Background-thread embedded Multi-Agent MCP server controller for self-hosted desktop mode."""

from __future__ import annotations

import asyncio
import os
import socket
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import httpx
import uvicorn

from multi_agent_mcp.application.common.caller import mint_local_console_secret
from multi_agent_mcp.application.common.security_policy import ServerSecurityPolicy
from multi_agent_mcp.bootstrap.app_factory import (
    build_application_container,
    create_combined_asgi_app,
)
from multi_agent_mcp.bootstrap.settings import ServiceSettings
from multi_agent_mcp.bootstrap.uvicorn_server import MultiAgentUvicornServer
from multi_agent_mcp.interfaces.desktop.config_store import (
    ConnectionProfile,
    CredentialStore,
)

ServerLaunchMode = Literal["embedded_started", "external_port_occupied"]


@dataclass(frozen=True)
class EmbeddedServerStatus:
    mode: ServerLaunchMode
    base_url: str
    mcp_url: str
    mcp_only_port: int | None
    local_console_secret: str | None
    db_path: Path


def _load_env_secret_references() -> dict[str, str]:
    prefix = "MAM_SECRET_"
    return {
        k[len(prefix) :]: v for k, v in os.environ.items() if k.startswith(prefix) and v
    }


def _probe_existing_healthz(
    base_url: str,
) -> Literal["multi_agent_mcp", "other_http", "free"]:
    try:
        with httpx.Client(trust_env=False, timeout=1.5) as client:
            resp = client.get(f"{base_url.rstrip('/')}/healthz")
            if resp.status_code == 200:
                try:
                    data = resp.json()
                    if (
                        isinstance(data, dict)
                        and data.get("ok") is True
                        and data.get("service") == "multi-agent-mcp"
                    ):
                        return "multi_agent_mcp"
                except Exception:
                    pass
            return "other_http"
    except httpx.HTTPError:
        return "free"


class EmbeddedServerController:
    """Manages an in-process background uvicorn Multi-Agent MCP server for local desktop workspaces."""

    def __init__(self) -> None:
        self._thread: threading.Thread | None = None
        self._server: uvicorn.Server | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._sock: socket.socket | None = None
        self._container: object | None = None
        self._status: EmbeddedServerStatus | None = None
        self._startup_error: BaseException | None = None

    @staticmethod
    def _close_container_sync(container: object) -> None:
        aclose = getattr(container, "aclose", None)
        if not callable(aclose):
            return
        loop = (
            asyncio.ProactorEventLoop()
            if sys.platform == "win32"
            else asyncio.new_event_loop()
        )
        try:
            loop.run_until_complete(aclose())
        except Exception:
            pass
        finally:
            try:
                loop.close()
            except Exception:
                pass

    @property
    def status(self) -> EmbeddedServerStatus | None:
        return self._status

    @property
    def is_running_embedded(self) -> bool:
        return (
            self._status is not None
            and self._status.mode == "embedded_started"
            and self._thread is not None
            and self._thread.is_alive()
        )

    def start(
        self,
        profile: ConnectionProfile,
        *,
        credential_store: CredentialStore,
        extra_secret_references: dict[str, str] | None = None,
        sse_heartbeat_seconds: float = 10.0,
    ) -> EmbeddedServerStatus:
        """Start embedded server or attach cleanly to an already-running local Multi-Agent MCP instance."""
        if profile.mode != "local_embedded":
            raise ValueError(
                "EmbeddedServerController only starts local_embedded profiles."
            )
        if self.is_running_embedded:
            self.stop()

        base_url = profile.effective_base_url
        existing = _probe_existing_healthz(base_url)
        if existing == "multi_agent_mcp":
            # Never impersonate local mac1. authority against an already-running external process.
            st = EmbeddedServerStatus(
                mode="external_port_occupied",
                base_url=base_url,
                mcp_url=profile.effective_mcp_url,
                mcp_only_port=None,
                local_console_secret=None,
                db_path=Path(profile.db_path).resolve(),
            )
            self._status = st
            return st
        if existing == "other_http":
            raise RuntimeError(
                f"端口 {profile.host}:{profile.port} 已被其他 HTTP 程序占用，请在连接设置中更换端口。"
            )

        db_path = Path(profile.db_path).resolve()
        blob_dir = (
            Path(profile.blob_dir).resolve()
            if profile.blob_dir
            else db_path.parent / f"{db_path.stem}_blobs"
        )
        db_path.parent.mkdir(parents=True, exist_ok=True)
        blob_dir.mkdir(parents=True, exist_ok=True)

        merged_secrets = _load_env_secret_references()
        merged_secrets.update(
            credential_store.load_secret_references(profile.profile_id)
        )
        if extra_secret_references:
            merged_secrets.update(extra_secret_references)

        base_hosts = ServiceSettings(
            database_path=db_path, blob_root_dir=blob_dir
        ).allowed_hosts
        merged_hosts = tuple(dict.fromkeys([*base_hosts, *profile.allowed_hosts]))
        mcp_only_port = (
            None
            if (
                profile.pull_only
                or profile.no_managed_runtime
                or profile.mcp_only_port < 0
            )
            else int(profile.mcp_only_port)
        )

        # Bind socket synchronously so port conflicts surface immediately
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((profile.host, profile.port))
            sock.listen(128)
            sock.setblocking(False)
        except OSError as exc:
            sock.close()
            raise RuntimeError(
                f"无法绑定本地监听地址 {profile.host}:{profile.port}：{exc}"
            ) from exc

        actual_port = int(sock.getsockname()[1])
        actual_base_url = f"http://{profile.host}:{actual_port}"
        actual_mcp_url = (
            profile.public_mcp_url.strip()
            if profile.public_mcp_url and profile.public_mcp_url.strip()
            else f"{actual_base_url}/mcp/"
        )

        local_console_secret = mint_local_console_secret()
        settings = ServiceSettings(
            database_path=db_path,
            blob_root_dir=blob_dir,
            host=profile.host,
            port=actual_port,
            public_mcp_url=actual_mcp_url,
            allowed_hosts=merged_hosts,
            mcp_only_port=mcp_only_port,
            enable_delivery_orchestrator=not profile.pull_only,
            enable_managed_runtime=(not profile.pull_only)
            and (not profile.no_managed_runtime),
            security_policy=ServerSecurityPolicy(
                approval_request_ttl_hours=max(
                    1, int(profile.approval_request_ttl_hours)
                ),
                wakeup_guard_enabled=bool(profile.wakeup_guard_enabled),
                wakeup_window_seconds=int(profile.wakeup_window_seconds),
                max_agent_wakeups_per_window=int(profile.max_agent_wakeups_per_window),
                wakeup_cooldown_seconds=int(profile.wakeup_cooldown_seconds),
                allow_control_plane_direct_chat_audit=bool(
                    profile.allow_direct_chat_audit
                ),
                allowed_workspace_roots=tuple(profile.allowed_workspace_roots),
                allowed_ssh_hosts=tuple(profile.allowed_ssh_hosts),
                allowed_launch_executables=tuple(profile.allowed_launch_executables),
                allowed_mcp_callback_urls=tuple(profile.allowed_mcp_callback_urls),
                runtime_idle_ttl_seconds=max(10, int(profile.runtime_idle_ttl_seconds)),
            ),
            secret_references=merged_secrets,
            local_console_secret=local_console_secret,
        )

        container = None
        try:
            container = build_application_container(settings)
            app = create_combined_asgi_app(
                container, sse_heartbeat_seconds=sse_heartbeat_seconds
            )
        except Exception:
            if container is not None:
                self._close_container_sync(container)
            sock.close()
            raise

        config = uvicorn.Config(
            app,
            host=profile.host,
            port=actual_port,
            log_config=None,
            log_level="warning",
            access_log=False,
        )
        server = MultiAgentUvicornServer(
            config, on_begin_shutdown=container.begin_shutdown
        )
        server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

        self._startup_error = None
        self._container = container
        self._server = server
        self._sock = sock
        ready_ev = threading.Event()

        def _serve_thread() -> None:
            loop = (
                asyncio.ProactorEventLoop()
                if sys.platform == "win32"
                else asyncio.new_event_loop()
            )
            asyncio.set_event_loop(loop)
            self._loop = loop
            try:
                loop.run_until_complete(server.serve(sockets=[sock]))
            except BaseException as exc:
                self._startup_error = exc
            finally:
                ready_ev.set()
                try:
                    pending = asyncio.all_tasks(loop)
                    for task in pending:
                        task.cancel()
                    if pending:
                        loop.run_until_complete(
                            asyncio.gather(*pending, return_exceptions=True)
                        )
                except Exception:
                    pass
                # Guarantee idempotent container.aclose() on early startup failure or exit
                try:
                    loop.run_until_complete(container.aclose())
                except Exception:
                    pass
                try:
                    loop.close()
                except Exception:
                    pass
                try:
                    sock.close()
                except OSError:
                    pass

        thread = threading.Thread(
            target=_serve_thread,
            name=f"mam-embedded-srv-{actual_port}",
            daemon=True,
        )
        self._thread = thread
        thread.start()

        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if self._startup_error is not None:
                err = self._startup_error
                self.stop(timeout=5.0)
                raise RuntimeError(f"内嵌 MCP 服务启动失败：{err}") from err
            if server.started:
                break
            if not thread.is_alive():
                break
            time.sleep(0.03)

        if not server.started:
            err = self._startup_error
            self.stop(timeout=5.0)
            raise RuntimeError(f"内嵌 MCP 服务启动超时：{err or 'unknown error'}")

        mcp_only_srv = getattr(app.state, "mcp_only_server", None)
        st = EmbeddedServerStatus(
            mode="embedded_started",
            base_url=actual_base_url,
            mcp_url=actual_mcp_url,
            mcp_only_port=getattr(mcp_only_srv, "port", None),
            local_console_secret=local_console_secret,
            db_path=db_path,
        )
        self._status = st
        return st

    def stop(self, timeout: float = 6.0) -> None:
        """Gracefully stop the embedded server (no-op if port was occupied externally)."""
        if self._status is not None and self._status.mode == "external_port_occupied":
            self._status = None
            return
        container = getattr(self, "_container", None)
        if container is not None:
            try:
                container.begin_shutdown(reason="desktop_server_stop")
            except Exception:
                pass
        server = self._server
        thread = self._thread
        if server is not None:
            server.should_exit = True
        if thread is not None and thread.is_alive():
            thread.join(timeout=min(2.0, timeout))
        if thread is not None and thread.is_alive() and server is not None:
            # Force-close open SSE keep-alive streams if graceful wait timed out
            server.force_exit = True
            thread.join(timeout=max(1.0, timeout - 2.0))
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        self._container = None
        self._server = None
        self._thread = None
        self._loop = None
        self._sock = None
        self._status = None
