"""Combined headless ASGI application factory, approval sweeper, and dedicated MCP-Only loopback tunnel listener."""

from __future__ import annotations

import asyncio
import logging
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI
from starlette.applications import Starlette
from starlette.routing import Mount

from multi_agent_mcp.bootstrap.container import ApplicationContainer
from multi_agent_mcp.bootstrap.settings import ServiceSettings
from multi_agent_mcp.domain.model.agent import TransportKind
from multi_agent_mcp.infrastructure.persistence.sqlite.server_lock import (
    SingleInstanceServerLock,
)
from multi_agent_mcp.interfaces.http.control_router import build_control_plane_app
from multi_agent_mcp.interfaces.mcp.server import (
    build_mcp_http_app,
    create_multi_agent_mcp_server,
)

logger = logging.getLogger("multi_agent_mcp.app_factory")


class _McpOnlyLoopbackServer:
    """Dedicated loopback-only Uvicorn instance mounting ONLY `/mcp` (zero `/api/v1`, zero `/ui`) for SSH reverse tunnels."""

    def __init__(self, container: ApplicationContainer, *, bind_port: int = 0) -> None:
        self._container = container
        self._requested_port = bind_port
        self._sock: socket.socket | None = None
        self._bound_port: int | None = None
        self._server: uvicorn.Server | None = None
        self._task: asyncio.Task[None] | None = None

    @property
    def port(self) -> int | None:
        return self._bound_port

    async def start(self) -> int:
        if self._bound_port is not None:
            return self._bound_port
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", self._requested_port))
        sock.listen(64)
        sock.setblocking(False)
        self._sock = sock
        self._bound_port = int(sock.getsockname()[1])

        mcp_sub_app = build_mcp_http_app(self._container, path="/")
        mcp_only_app = Starlette(
            routes=[Mount("/mcp", app=mcp_sub_app)],
            lifespan=mcp_sub_app.router.lifespan_context,
        )
        config = uvicorn.Config(
            mcp_only_app,
            host="127.0.0.1",
            port=self._bound_port,
            log_config=None,
            log_level="warning",
            access_log=False,
        )
        server = uvicorn.Server(config)
        # Prevent uvicorn from installing signal handlers that conflict with main server
        server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        self._server = server
        self._task = asyncio.create_task(server.serve(sockets=[sock]))
        for _ in range(100):
            if server.started or self._task.done():
                break
            await asyncio.sleep(0.02)
        return self._bound_port

    async def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except TimeoutError:
                self._task.cancel()
                try:
                    await self._task
                except BaseException:
                    pass
            self._task = None
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        self._bound_port = None
        self._server = None


def build_application_container(settings: ServiceSettings) -> ApplicationContainer:
    """Assemble ApplicationContainer with optional Layer-2 Delivery and Layer-3 Managed Runtime."""
    container = ApplicationContainer(settings)

    if settings.enable_delivery_orchestrator:
        from multi_agent_mcp.delivery.http_push import HttpPushDeliveryAdapter
        from multi_agent_mcp.delivery.orchestrator import DeliveryOrchestrator

        container.driver_registry.register(
            HttpPushDeliveryAdapter(secret_references=settings.secret_references)
        )

        if settings.enable_managed_runtime:
            from multi_agent_mcp.managed_runtime.antigravity_cli_driver import (
                AntigravityCliDriver,
            )
            from multi_agent_mcp.managed_runtime.claude_code_driver import (
                ClaudeCodeDriver,
            )
            from multi_agent_mcp.managed_runtime.codex_app_server_driver import (
                CodexAppServerDriver,
            )
            from multi_agent_mcp.managed_runtime.grok_build_driver import (
                GrokBuildDriver,
            )
            from multi_agent_mcp.managed_runtime.opencode_driver import (
                OpenCodeDriver,
            )
            from multi_agent_mcp.managed_runtime.transports import (
                LocalProcessExecutionTransport,
                SshProcessExecutionTransport,
            )

            local_transport = LocalProcessExecutionTransport()
            ssh_transport = SshProcessExecutionTransport(
                secret_references=settings.secret_references
            )
            transports = {
                TransportKind.LOCAL_PROCESS: local_transport,
                TransportKind.SSH_PROCESS: ssh_transport,
            }
            container.probe_agent_runtime.register_transport(local_transport)
            container.probe_agent_runtime.register_transport(ssh_transport)
            container.probe_session_workspace.register_transport(local_transport)
            container.probe_session_workspace.register_transport(ssh_transport)
            container.driver_registry.register(
                ClaudeCodeDriver(
                    transports=transports,
                    secret_references=settings.secret_references,
                )
            )
            container.driver_registry.register(
                AntigravityCliDriver(
                    transports=transports,
                    secret_references=settings.secret_references,
                )
            )
            container.driver_registry.register(
                CodexAppServerDriver(
                    transports=transports,
                    secret_references=settings.secret_references,
                )
            )
            container.driver_registry.register(
                GrokBuildDriver(
                    transports=transports, secret_references=settings.secret_references
                )
            )
            container.driver_registry.register(
                OpenCodeDriver(
                    transports=transports,
                    secret_references=settings.secret_references,
                )
            )

        orchestrator = DeliveryOrchestrator(
            tx=container.tx,
            drivers=container.driver_registry,
            bind_session=container.bind_external_session,
            visibility=container.visibility_policy,
            policy=container.policy,
            mcp_url=settings.public_mcp_url,
            mcp_server_name=settings.mcp_server_name,
            secret_references=settings.secret_references,
            poll_interval_seconds=settings.delivery_poll_interval_seconds,
            runtime_interactions=container.runtime_interactions,
        )
        container.attach_delivery_orchestrator(orchestrator)

    return container


def create_combined_asgi_app(
    container: ApplicationContainer,
    *,
    sse_heartbeat_seconds: float = 10.0,
) -> FastAPI:
    """Mount stateless JSON MCP at `/mcp`, pure-Bearer Control+Collab REST at `/api/v1`, and dedicated MCP-Only tunnel listener."""
    mcp_server = create_multi_agent_mcp_server(container)
    mcp_app = build_mcp_http_app(container, path="/", mcp_server=mcp_server)
    control_app = build_control_plane_app(
        container,
        sse_heartbeat_seconds=sse_heartbeat_seconds,
        mcp_server=mcp_server,
    )

    mcp_only_server: _McpOnlyLoopbackServer | None = None
    if (
        container.settings.enable_managed_runtime
        and container.settings.mcp_only_port is not None
    ):
        mcp_only_server = _McpOnlyLoopbackServer(
            container, bind_port=container.settings.mcp_only_port
        )
        control_app.state.mcp_only_server = mcp_only_server
        container.probe_agent_runtime.bind_mcp_only_port_resolver(
            lambda: mcp_only_server.port
        )
        if container.delivery_orchestrator is not None:
            container.delivery_orchestrator.bind_mcp_only_port_resolver(
                lambda: mcp_only_server.port
            )

    server_lock = SingleInstanceServerLock(container.settings.database_path)
    bg_refresh_tasks: set[asyncio.Task[None]] = set()
    active_loop: list[asyncio.AbstractEventLoop | None] = [None]

    def _schedule_post_approve_model_refresh(agent_id: int) -> None:
        """Schedule post-commit model catalog refresh ONLY on first commit of approved register_agent."""
        loop = active_loop[0]
        if loop is None or loop.is_closed():
            return

        async def _run_refresh() -> None:
            try:
                await container.model_catalog.refresh_internal(agent_id=agent_id)
                if container.ui_event_broker is not None:
                    container.ui_event_broker.publish_directory_updated()
            except Exception as exc:
                logger.warning(
                    "post_approve_model_refresh.failed agent_id=%s err=%s",
                    agent_id,
                    type(exc).__name__,
                )

        def _spawn() -> None:
            t = loop.create_task(_run_refresh())
            bg_refresh_tasks.add(t)
            t.add_done_callback(bg_refresh_tasks.discard)

        try:
            loop.call_soon_threadsafe(_spawn)
        except RuntimeError:
            pass

    container.approve_request.bind_notifiers(
        on_approval_updated=container._approval_updated_callback,
        on_outbox_enqueued=(
            container.delivery_orchestrator.notify_new_work
            if container.delivery_orchestrator is not None
            else None
        ),
        on_post_approve_model_refresh=_schedule_post_approve_model_refresh,
    )

    @asynccontextmanager
    async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
        _ = app
        # Acquire strict fail-closed single-instance exclusive OS lock BEFORE traffic/reclaim/orchestrator.
        try:
            server_lock.acquire()
        except BaseException:
            await container.aclose()
            raise
        sweep_stop = asyncio.Event()
        sweep_task: asyncio.Task[None] | None = None
        try:
            loop = asyncio.get_running_loop()
            active_loop[0] = loop
            container.execution_status.bind_event_loop(loop)
            container.lease_stream_registry.bind_event_loop(loop)
            container.lease_waiter_hub.bind_event_loop(loop)

            def verify_incoming_pages() -> None:
                with container.tx.read() as uow:
                    uow.delivery_tasks.check_frozen_recipients()

            await container.tx.run(verify_incoming_pages)
            # Reclaim orphaned enrollment leases from a dead prior server instance (preserves unexpired pending claims!)
            await container.tx.run(container.reclaim_orphaned_enrollment_leases.handle)
            await container.tx.run(container.reconcile_pending_blob_cleanups)
            # Run initial approval TTL expiration sweep + periodic background task in ALL server modes (including --pull-only!).
            await container.tx.run(container.approval_sweeper.sweep_once)

            async def _approval_sweep_loop() -> None:
                interval = max(
                    0.5, float(container.settings.approval_sweep_interval_seconds)
                )
                while not sweep_stop.is_set():
                    try:
                        await asyncio.wait_for(sweep_stop.wait(), timeout=interval)
                        break
                    except TimeoutError:
                        try:
                            await container.tx.run(
                                container.approval_sweeper.sweep_once
                            )
                        except Exception as exc:
                            logger.warning(
                                "approval_sweeper.tick_error err=%s",
                                type(exc).__name__,
                            )

            sweep_task = asyncio.create_task(_approval_sweep_loop())
            if mcp_only_server is not None:
                await mcp_only_server.start()
            if container.delivery_orchestrator is not None:
                await container.delivery_orchestrator.start()
            try:
                async with mcp_app.router.lifespan_context(mcp_app):
                    yield
            finally:
                sweep_stop.set()
                if sweep_task is not None:
                    sweep_task.cancel()
                    try:
                        await sweep_task
                    except BaseException:
                        pass
                for bg in list(bg_refresh_tasks):
                    bg.cancel()
                if bg_refresh_tasks:
                    await asyncio.gather(*bg_refresh_tasks, return_exceptions=True)
                if mcp_only_server is not None:
                    await mcp_only_server.stop()
        finally:
            active_loop[0] = None
            try:
                await container.aclose()
            finally:
                server_lock.release()

    control_app.state.container = container
    control_app.state.server_lock = server_lock
    control_app.router.lifespan_context = _lifespan
    control_app.mount("/mcp", mcp_app)
    return control_app
