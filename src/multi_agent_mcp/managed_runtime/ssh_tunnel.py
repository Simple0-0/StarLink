"""Managed OpenSSH reverse tunnel (`-R 127.0.0.1:<port>:127.0.0.1:<mcp_only_port>`) for remote SSH agents."""

from __future__ import annotations

import asyncio
import re
import subprocess
import sys
from collections import deque
from collections.abc import Iterable
from typing import Any

from multi_agent_mcp.domain.diagnostics import sanitize_diagnostic_text
from multi_agent_mcp.domain.errors import DriverExecutionError
from multi_agent_mcp.domain.model.agent import (
    McpCallbackSpec,
    SshHostKeyPolicy,
    SshProcessTransport,
)
from multi_agent_mcp.domain.ports.driver import SshTunnelEndpoint

_ALLOCATED_PORT_RE = re.compile(
    r"Allocated port\s+(\d+)\s+for remote forward", re.IGNORECASE
)


def win32_no_window_kwargs() -> dict[str, Any]:
    """Suppress transient Windows console windows when spawning CLI/SSH subprocesses from `pythonw.exe`."""
    if sys.platform == "win32":
        flag = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if flag:
            return {"creationflags": flag}
    return {}


def build_ssh_base_argv(
    *,
    ssh_binary: str,
    spec: SshProcessTransport,
    identity_path: str | None,
) -> list[str]:
    """Construct strict allowlisted OpenSSH client flags (NEVER permits StrictHostKeyChecking=no)."""
    strict_value = (
        "yes" if spec.host_key_policy is SshHostKeyPolicy.STRICT else "accept-new"
    )
    argv = [
        ssh_binary,
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={spec.connect_timeout_seconds}",
        "-o",
        f"ServerAliveInterval={spec.server_alive_interval_seconds}",
        "-o",
        "ServerAliveCountMax=3",
        "-o",
        f"StrictHostKeyChecking={strict_value}",
    ]
    if spec.known_hosts_path is not None:
        argv.extend(["-o", f"UserKnownHostsFile={spec.known_hosts_path}"])
    if identity_path is not None:
        argv.extend(["-i", identity_path])
    argv.extend(["-p", str(spec.port)])
    return argv


class SshReverseTunnelHandle:
    """Lifecycle-managed SSH reverse tunnel forwarding remote loopback to local MCP-only port."""

    def __init__(
        self,
        *,
        proc: asyncio.subprocess.Process,
        endpoint: SshTunnelEndpoint,
        stderr_lines: deque[str],
        stderr_task: asyncio.Task[None] | None,
    ) -> None:
        self._proc = proc
        self._endpoint = endpoint
        self._stderr_lines = stderr_lines
        self._stderr_task = stderr_task

    @property
    def endpoint(self) -> SshTunnelEndpoint:
        return self._endpoint

    @property
    def is_alive(self) -> bool:
        return self._proc.returncode is None

    def stderr_tail(self) -> str:
        return "\n".join(self._stderr_lines)

    async def close(self) -> None:
        if self._proc.returncode is None:
            self._proc.terminate()
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=3.0)
            except TimeoutError:
                self._proc.kill()
                await self._proc.wait()
        if self._stderr_task is not None:
            self._stderr_task.cancel()
            try:
                await self._stderr_task
            except asyncio.CancelledError:
                pass
        await asyncio.sleep(0)


async def open_ssh_reverse_tunnel(
    *,
    ssh_binary: str,
    spec: SshProcessTransport,
    callback: McpCallbackSpec,
    identity_path: str | None,
    local_port: int,
    mcp_path: str = "/mcp/",
    secret_values: Iterable[str] = (),
) -> SshReverseTunnelHandle:
    """Open a loopback-only SSH reverse tunnel and resolve the allocated remote port."""
    bind_host = callback.tunnel_remote_bind_host
    requested_port = callback.tunnel_remote_port
    forward_bind = f"[{bind_host}]" if ":" in bind_host else bind_host
    forward_spec = f"{forward_bind}:{requested_port}:127.0.0.1:{local_port}"

    argv = [
        *build_ssh_base_argv(
            ssh_binary=ssh_binary, spec=spec, identity_path=identity_path
        ),
        "-N",
        "-T",
        "-o",
        "ExitOnForwardFailure=yes",
        "-R",
        forward_spec,
        f"{spec.username}@{spec.host}",
    ]

    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **win32_no_window_kwargs(),
        )
    except OSError as exc:
        raise DriverExecutionError(
            sanitize_diagnostic_text(
                f"Failed to launch SSH reverse tunnel: {exc}",
                secret_values=secret_values,
            ),
            stage="ssh_reverse_tunnel",
            retryable=True,
        ) from exc

    stderr_lines: deque[str] = deque(maxlen=64)
    allocated_port: int | None = requested_port if requested_port > 0 else None

    async def _terminate_quietly() -> None:
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except TimeoutError:
                proc.kill()
                await proc.wait()

    if allocated_port is None:
        assert proc.stderr is not None
        deadline = asyncio.get_running_loop().time() + float(
            spec.connect_timeout_seconds
        )
        while allocated_port is None:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                await _terminate_quietly()
                raise DriverExecutionError(
                    sanitize_diagnostic_text(
                        f"Timed out waiting for SSH remote forward port allocation. stderr={' | '.join(stderr_lines)}",
                        secret_values=secret_values,
                    ),
                    stage="ssh_reverse_tunnel",
                    retryable=True,
                )
            try:
                raw = await asyncio.wait_for(proc.stderr.readline(), timeout=remaining)
            except TimeoutError:
                await _terminate_quietly()
                raise DriverExecutionError(
                    sanitize_diagnostic_text(
                        f"Timed out waiting for SSH remote forward port allocation. stderr={' | '.join(stderr_lines)}",
                        secret_values=secret_values,
                    ),
                    stage="ssh_reverse_tunnel",
                    retryable=True,
                ) from None
            if not raw:
                await proc.wait()
                raise DriverExecutionError(
                    sanitize_diagnostic_text(
                        f"SSH reverse tunnel exited ({proc.returncode}) before allocating remote port. stderr={' | '.join(stderr_lines)}",
                        secret_values=secret_values,
                    ),
                    stage="ssh_reverse_tunnel",
                    retryable=True,
                )
            line = raw.decode("utf-8", errors="replace").rstrip()
            if line:
                stderr_lines.append(line)
            match = _ALLOCATED_PORT_RE.search(line)
            if match is not None:
                parsed_port = int(match.group(1))
                if not (1 <= parsed_port <= 65535):
                    await _terminate_quietly()
                    raise DriverExecutionError(
                        f"SSH allocated invalid remote port {parsed_port}.",
                        stage="ssh_reverse_tunnel",
                        retryable=False,
                    )
                allocated_port = parsed_port
    else:
        # Fixed remote port: confirm ExitOnForwardFailure does not immediately abort
        try:
            await asyncio.wait_for(proc.wait(), timeout=0.25)
            err_raw = await proc.stderr.read() if proc.stderr else b""
            err_txt = err_raw.decode("utf-8", errors="replace").strip()
            raise DriverExecutionError(
                sanitize_diagnostic_text(
                    f"SSH reverse tunnel failed to bind remote port {allocated_port} (exit={proc.returncode}): {err_txt}",
                    secret_values=secret_values,
                ),
                stage="ssh_reverse_tunnel",
                retryable=True,
            )
        except TimeoutError:
            pass

    async def _drain_stderr() -> None:
        if proc.stderr is None:
            return
        while True:
            raw = await proc.stderr.readline()
            if not raw:
                return
            stderr_lines.append(raw.decode("utf-8", errors="replace").rstrip())

    drain_task = asyncio.create_task(_drain_stderr())
    url_host = f"[{bind_host}]" if ":" in bind_host else bind_host
    normalized_path = mcp_path if mcp_path.startswith("/") else f"/{mcp_path}"
    endpoint = SshTunnelEndpoint(
        remote_mcp_url=f"http://{url_host}:{allocated_port}{normalized_path}",
        remote_bind_host=bind_host,
        remote_port=allocated_port,
    )
    return SshReverseTunnelHandle(
        proc=proc,
        endpoint=endpoint,
        stderr_lines=stderr_lines,
        stderr_task=drain_task,
    )
