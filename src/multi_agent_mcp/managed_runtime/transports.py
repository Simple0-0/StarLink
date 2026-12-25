"""Orthogonal ExecutionTransport implementations (`LocalProcess` and `SshProcess` with 0700/0600 ephemeral dirs, env scrubbing, and tunnel probing)."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import posixpath
import shlex
import shutil
import sys
import tempfile
from collections import deque
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path

from multi_agent_mcp.domain.diagnostics import sanitize_diagnostic_text
from multi_agent_mcp.domain.errors import (
    DeliveryOutcomeUnknownError,
    DriverExecutionError,
    TransportFileNotFoundError,
)
from multi_agent_mcp.domain.model.agent import (
    McpCallbackMode,
    RegisteredAgent,
    SshProcessTransport,
    TransportKind,
)
from multi_agent_mcp.domain.model.delivery import ScannedFileEntry
from multi_agent_mcp.domain.ports.driver import (
    EphemeralWorkspaceDir,
    ManagedTunnelHandle,
)
from multi_agent_mcp.managed_runtime.ssh_tunnel import (
    build_ssh_base_argv,
    open_ssh_reverse_tunnel,
    win32_no_window_kwargs,
)


def _validate_ephemeral_filename(filename: str) -> str:
    if (
        not isinstance(filename, str)
        or not filename
        or "/" in filename
        or "\\" in filename
        or ".." in filename
        or "\x00" in filename
        or len(filename) > 128
    ):
        raise DriverExecutionError(
            f"Invalid ephemeral filename '{filename}'.",
            stage="ephemeral_file",
            retryable=False,
        )
    return filename


class _ProcessWriteSlot:
    """Scoped exclusive stdin writer; cannot be reused after slot exit or pipe corruption."""

    def __init__(self, handle: _AsyncSubprocessHandle) -> None:
        self._handle = handle
        self._active = True

    def _deactivate(self) -> None:
        self._active = False

    async def write_line(self, line: str, *, timeout: float | None = None) -> None:
        if not self._active:
            raise RuntimeError(
                "ProcessWriteSlot cannot be used after exiting acquire_write_slot()."
            )
        await self._handle._write_line_holding_slot(line, timeout=timeout)


class _AsyncSubprocessHandle:
    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self._proc = proc
        self._stderr_lines: deque[str] = deque(maxlen=64)
        self._stderr_task: asyncio.Task[None] | None = None
        self._write_lock = asyncio.Lock()
        self._write_corrupted = False
        self._cleanup_task: asyncio.Task[None] | None = None
        if proc.stderr is not None:
            self._stderr_task = asyncio.create_task(self._drain_stderr())

    async def _drain_stderr(self) -> None:
        assert self._proc.stderr is not None
        while True:
            raw = await self._proc.stderr.readline()
            if not raw:
                return
            self._stderr_lines.append(raw.decode("utf-8", errors="replace").rstrip())

    @property
    def is_running(self) -> bool:
        return self._proc.returncode is None

    @property
    def is_write_corrupted(self) -> bool:
        return self._write_corrupted

    @asynccontextmanager
    async def acquire_write_slot(
        self, *, timeout: float | None = None
    ) -> AsyncIterator[_ProcessWriteSlot]:
        """Serialize all writes to process stdin; pre-slot timeout never touches or corrupts the pipe."""
        if timeout is not None:
            try:
                await asyncio.wait_for(self._write_lock.acquire(), timeout=timeout)
            except TimeoutError as exc:
                raise DriverExecutionError(
                    "Timed out waiting for process stdin write slot before touching pipe.",
                    stage="process_stdin_slot_timeout",
                    retryable=True,
                ) from exc
        else:
            await self._write_lock.acquire()

        slot: _ProcessWriteSlot | None = None
        try:
            if self._write_corrupted:
                raise DriverExecutionError(
                    "Managed agent process stdin is permanently corrupted and closed.",
                    stage="process_stdin_corrupted",
                    retryable=False,
                )
            slot = _ProcessWriteSlot(self)
            yield slot
        finally:
            if slot is not None:
                slot._deactivate()
            self._write_lock.release()

    async def _write_line_holding_slot(
        self, line: str, *, timeout: float | None = None
    ) -> None:
        if self._write_corrupted:
            raise DriverExecutionError(
                "Managed agent process stdin is permanently corrupted and closed.",
                stage="process_stdin_corrupted",
                retryable=False,
            )
        if (
            self._proc.stdin is None
            or not self.is_running
            or self._proc.stdin.is_closing()
        ):
            raise DriverExecutionError(
                "Managed agent process stdin is closed before write.",
                stage="process_stdin_not_written",
                retryable=True,
            )
        payload = (line if line.endswith("\n") else line + "\n").encode("utf-8")
        try:
            self._proc.stdin.write(payload)
            if timeout is not None:
                await asyncio.wait_for(self._proc.stdin.drain(), timeout=timeout)
            else:
                await self._proc.stdin.drain()
        except BaseException as exc:
            # Pipe has been touched: mark permanently corrupted BEFORE releasing write lock!
            self._write_corrupted = True
            try:
                if self._proc.stdin is not None and not self._proc.stdin.is_closing():
                    self._proc.stdin.close()
            except Exception:
                pass
            if self._cleanup_task is None or self._cleanup_task.done():
                try:
                    self._cleanup_task = asyncio.create_task(self.terminate())
                except RuntimeError:
                    pass
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise DeliveryOutcomeUnknownError(
                f"Process stdin write failed or timed out after touching pipe; handle closed: {exc}",
                stage="process_stdin_write_unknown",
            ) from exc

    async def close_stdin(self) -> None:
        if self._proc.stdin is not None and not self._proc.stdin.is_closing():
            self._proc.stdin.close()

    async def read_line(self) -> str | None:
        if self._proc.stdout is None:
            return None
        raw = await self._proc.stdout.readline()
        if not raw:
            return None
        return raw.decode("utf-8", errors="replace")

    async def read_stderr_tail(self) -> str:
        return "\n".join(self._stderr_lines)

    async def terminate(self) -> None:
        self._write_corrupted = True
        await self.close_stdin()
        if self._proc.returncode is None:
            try:
                self._proc.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=3.0)
            except TimeoutError:
                try:
                    self._proc.kill()
                except ProcessLookupError:
                    pass
                await self._proc.wait()
        if self._stderr_task is not None:
            self._stderr_task.cancel()
            try:
                await self._stderr_task
            except asyncio.CancelledError:
                pass
        await asyncio.sleep(0)


class LocalProcessExecutionTransport:
    """Executes managed CLI processes locally, scrubbing service `MAM_*` secrets while preserving normal CLI env."""

    @property
    def transport_kind(self) -> TransportKind:
        return TransportKind.LOCAL_PROCESS

    async def resolve_home_dir(self, *, agent: RegisteredAgent) -> str:
        _ = agent
        return str(Path.home())

    async def create_ephemeral_dir(
        self, *, agent: RegisteredAgent, prefix: str = "mam_"
    ) -> EphemeralWorkspaceDir:
        _ = agent
        path = tempfile.mkdtemp(prefix=prefix)
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
        return EphemeralWorkspaceDir(dir_path=path, is_remote=False)

    async def write_ephemeral_file(
        self,
        *,
        agent: RegisteredAgent,
        directory: EphemeralWorkspaceDir,
        filename: str,
        content: str,
    ) -> str:
        _ = agent
        safe_name = _validate_ephemeral_filename(filename)
        target = Path(directory.dir_path) / safe_name
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        fd = os.open(str(target), flags, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(content)
        except Exception:
            target.unlink(missing_ok=True)
            raise
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
        return str(target)

    async def remove_ephemeral_dir(
        self, *, agent: RegisteredAgent, directory: EphemeralWorkspaceDir
    ) -> None:
        _ = agent
        base = Path(directory.dir_path).name
        if not base.startswith("mam_"):
            return
        shutil.rmtree(directory.dir_path, ignore_errors=True)

    async def spawn_process(
        self,
        *,
        agent: RegisteredAgent,
        argv: tuple[str, ...],
        cwd: str,
        env_overrides: dict[str, str] | None = None,
        secret_env: dict[str, str] | None = None,
        ephemeral_dir: EphemeralWorkspaceDir | None = None,
    ) -> _AsyncSubprocessHandle:
        _ = agent, ephemeral_dir
        if not argv:
            raise DriverExecutionError(
                "argv must not be empty.", stage="spawn", retryable=False
            )
        # Scrub ALL service-owned MAM_* env vars (including MAM_SECRET_*) while preserving normal CLI/billing env.
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("MAM_")}

        def _merge_env_map(src: Mapping[str, str]) -> None:
            if sys.platform == "win32":
                # Windows process env blocks are case-insensitive; remove case-colliding keys before applying override.
                for k, v in src.items():
                    ku = k.upper()
                    for existing_k in [ek for ek in env if ek.upper() == ku]:
                        env.pop(existing_k, None)
                    env[k] = v
            else:
                env.update(src)

        if env_overrides:
            _merge_env_map(env_overrides)
        if secret_env:
            _merge_env_map(secret_env)
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=cwd,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=8 * 1024 * 1024,
                **win32_no_window_kwargs(),
            )
        except OSError as exc:
            raise DriverExecutionError(
                f"Failed to spawn local agent process '{argv[0]}': {exc}",
                stage="spawn",
                retryable=True,
            ) from exc
        return _AsyncSubprocessHandle(proc)

    async def open_reverse_tunnel(
        self,
        *,
        agent: RegisteredAgent,
        local_port: int,
        mcp_path: str = "/mcp/",
    ) -> ManagedTunnelHandle:
        _ = agent, local_port, mcp_path
        raise DriverExecutionError(
            "LocalProcessExecutionTransport does not support ssh_reverse_tunnel.",
            stage="ssh_reverse_tunnel",
            retryable=False,
        )

    async def probe_connection(
        self,
        *,
        agent: RegisteredAgent,
        local_mcp_port: int | None = None,
        mcp_path: str = "/mcp/",
    ) -> list[dict[str, object]]:
        _ = local_mcp_port, mcp_path
        checks: list[dict[str, object]] = []
        exe = agent.launch_spec.command[0] if agent.launch_spec else ""
        exe_path = Path(exe)
        resolved = str(exe_path) if exe_path.is_file() else shutil.which(exe)
        checks.append(
            {
                "detail": (
                    f"Executable resolved: {resolved}"
                    if resolved
                    else f"Executable not found on local host: {exe}"
                ),
                "ok": bool(resolved),
                "step": "executable_exists",
            }
        )
        eph_dir: EphemeralWorkspaceDir | None = None
        try:
            eph_dir = await self.create_ephemeral_dir(agent=agent, prefix="mam_probe_")
            probe_file = await self.write_ephemeral_file(
                agent=agent,
                directory=eph_dir,
                filename="probe.txt",
                content="ok",
            )
            ok_rw = Path(probe_file).read_text(encoding="utf-8") == "ok"
            checks.append(
                {
                    "detail": "Local 0700/0600 ephemeral directory write/read verified.",
                    "ok": ok_rw,
                    "step": "ephemeral_dir_roundtrip",
                }
            )
        finally:
            if eph_dir is not None:
                await self.remove_ephemeral_dir(agent=agent, directory=eph_dir)
                checks.append(
                    {
                        "detail": "Temporary probe directory cleaned up.",
                        "ok": not Path(eph_dir.dir_path).exists(),
                        "step": "ephemeral_cleaned",
                    }
                )
        return checks

    async def probe_directories(
        self,
        *,
        agent: RegisteredAgent,
        directories: tuple[str, ...],
    ) -> list[dict[str, object]]:
        _ = agent
        checks: list[dict[str, object]] = []
        for idx, dpath in enumerate(directories):
            ok = Path(dpath).is_dir()
            role = "primary" if idx == 0 else "additional"
            checks.append(
                {
                    "detail": (
                        f"Local {role} workspace exists: {dpath}"
                        if ok
                        else f"Local {role} workspace not found: {dpath}"
                    ),
                    "ok": ok,
                    "path": dpath,
                    "role": role,
                    "step": f"workspace_dir_{idx}",
                }
            )
        return checks

    async def read_text_file(self, *, agent: RegisteredAgent, path: str) -> str:
        _ = agent
        target = Path(path)
        try:
            return target.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError as exc:
            if target.is_symlink():
                raise DriverExecutionError(
                    "File link has no readable target.",
                    stage="read_file",
                    retryable=False,
                ) from exc
            raise TransportFileNotFoundError(
                f"File not found: '{path}'.", stage="read_file", retryable=False
            ) from exc
        except OSError as exc:
            raise DriverExecutionError(
                "File read failed.", stage="read_file", retryable=False
            ) from exc

    async def list_files(
        self,
        *,
        agent: RegisteredAgent,
        directory: str,
        suffix: str = ".jsonl",
    ) -> tuple[tuple[str, int], ...]:
        entries = await self.scan_files(
            agent=agent,
            directory=directory,
            suffix=suffix,
            max_depth=1,
            max_files=500,
            read_head_bytes=0,
        )
        return tuple((e.path, e.mtime_ms) for e in entries)

    async def scan_files(
        self,
        *,
        agent: RegisteredAgent,
        directory: str,
        suffix: str = ".jsonl",
        max_depth: int = 1,
        max_files: int = 200,
        read_head_bytes: int = 0,
    ) -> tuple[ScannedFileEntry, ...]:
        _ = agent
        root = Path(directory)
        if not root.is_dir():
            return ()
        collected: list[tuple[Path, int]] = []

        def _walk(cur: Path, depth: int) -> None:
            try:
                it = list(cur.iterdir())
            except OSError:
                return
            for item in it:
                try:
                    if item.is_file() and item.name.endswith(suffix):
                        collected.append((item, int(item.stat().st_mtime * 1000)))
                    elif depth < max_depth and item.is_dir() and not item.is_symlink():
                        _walk(item, depth + 1)
                except OSError:
                    continue

        _walk(root, 1)
        collected.sort(key=lambda pair: pair[1], reverse=True)
        out: list[ScannedFileEntry] = []
        for path_obj, mtime_ms in collected[:max_files]:
            head_txt = ""
            if read_head_bytes > 0:
                try:
                    with path_obj.open("rb") as fh:
                        head_txt = fh.read(read_head_bytes).decode(
                            "utf-8", errors="replace"
                        )
                except OSError:
                    head_txt = ""
            out.append(
                ScannedFileEntry(
                    path=str(path_obj), mtime_ms=mtime_ms, head_text=head_txt
                )
            )
        return tuple(out)


class SshProcessExecutionTransport:
    """Executes managed CLI processes on a trusted remote POSIX host via OpenSSH with stdin 0700/0600 temp files and managed reverse tunnels."""

    def __init__(
        self,
        *,
        ssh_binary: str = "ssh",
        secret_references: Mapping[str, str] | None = None,
    ) -> None:
        self._ssh_binary = ssh_binary
        self._secrets = dict(secret_references or {})
        self._home_cache: dict[tuple[str, int, str], str] = {}

    @property
    def transport_kind(self) -> TransportKind:
        return TransportKind.SSH_PROCESS

    def _require_ssh_spec(self, agent: RegisteredAgent) -> SshProcessTransport:
        if not isinstance(agent.transport, SshProcessTransport):
            raise DriverExecutionError(
                "SshProcessExecutionTransport requires SshProcessTransport.",
                stage="ssh_config",
                retryable=False,
            )
        return agent.transport

    def _resolve_identity_path(self, spec: SshProcessTransport) -> str | None:
        if spec.credential_ref is None:
            return None
        identity_path = self._secrets.get(spec.credential_ref)
        if not identity_path:
            # NEVER silently fall back to default SSH keys when credential_ref was explicitly specified.
            raise DriverExecutionError(
                f"Missing SSH credential_ref '{spec.credential_ref}' in server secret_references (MAM_SECRET_{spec.credential_ref}).",
                stage="ssh_auth",
                retryable=False,
            )
        return identity_path

    def _build_ssh_prefix(self, spec: SshProcessTransport) -> list[str]:
        identity_path = self._resolve_identity_path(spec)
        return [
            *build_ssh_base_argv(
                ssh_binary=self._ssh_binary,
                spec=spec,
                identity_path=identity_path,
            ),
            f"{spec.username}@{spec.host}",
        ]

    async def _run_remote_command(
        self,
        *,
        spec: SshProcessTransport,
        remote_cmd: str,
        stdin_bytes: bytes | None = None,
        timeout_seconds: float | None = None,
        stage: str = "ssh_exec",
    ) -> tuple[int, str, str]:
        full_argv = [*self._build_ssh_prefix(spec), remote_cmd]
        try:
            proc = await asyncio.create_subprocess_exec(
                *full_argv,
                stdin=(
                    asyncio.subprocess.PIPE
                    if stdin_bytes is not None
                    else asyncio.subprocess.DEVNULL
                ),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **win32_no_window_kwargs(),
            )
        except OSError as exc:
            raise DriverExecutionError(
                sanitize_diagnostic_text(
                    f"SSH execution failed to start: {exc}",
                    secret_values=self._secrets.values(),
                ),
                stage=stage,
                retryable=True,
            ) from exc

        eff_timeout = (
            timeout_seconds
            if timeout_seconds is not None
            else float(spec.connect_timeout_seconds + 15)
        )
        try:
            out, err = await asyncio.wait_for(
                proc.communicate(input=stdin_bytes), timeout=eff_timeout
            )
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise DriverExecutionError(
                f"Remote SSH command timed out after {eff_timeout:.0f}s.",
                stage=stage,
                retryable=True,
            ) from None
        return (
            int(proc.returncode or 0),
            out.decode("utf-8", errors="replace"),
            err.decode("utf-8", errors="replace"),
        )

    async def resolve_home_dir(self, *, agent: RegisteredAgent) -> str:
        spec = self._require_ssh_spec(agent)
        cache_key = (spec.host, spec.port, spec.username)
        cached = self._home_cache.get(cache_key)
        if cached is not None:
            return cached
        rc, out, err = await self._run_remote_command(
            spec=spec,
            remote_cmd='printf "%s\\n" "$HOME"',
            stage="ssh_resolve_home",
        )
        if rc != 0:
            raise DriverExecutionError(
                sanitize_diagnostic_text(
                    f"Failed to resolve remote $HOME (exit={rc}): {err}",
                    secret_values=self._secrets.values(),
                ),
                stage="ssh_resolve_home",
                retryable=True,
            )
        home = out.strip().splitlines()[-1].strip() if out.strip() else ""
        if not home.startswith("/"):
            raise DriverExecutionError(
                f"Remote $HOME returned invalid POSIX path: '{home}'.",
                stage="ssh_resolve_home",
                retryable=False,
            )
        self._home_cache[cache_key] = home
        return home

    async def create_ephemeral_dir(
        self, *, agent: RegisteredAgent, prefix: str = "mam_"
    ) -> EphemeralWorkspaceDir:
        spec = self._require_ssh_spec(agent)
        if not prefix.startswith("mam_") or any(
            not (ch.isalnum() or ch == "_") for ch in prefix
        ):
            raise DriverExecutionError(
                f"Invalid ephemeral dir prefix '{prefix}'.",
                stage="ssh_ephemeral",
                retryable=False,
            )
        # Portable across GNU Linux, macOS BSD, and Alpine BusyBox; creates 0700 dir immediately!
        remote_cmd = f'umask 077 && mktemp -d "${{TMPDIR:-/tmp}}/{prefix}XXXXXX"'
        rc, out, err = await self._run_remote_command(
            spec=spec,
            remote_cmd=remote_cmd,
            stage="ssh_ephemeral",
        )
        if rc != 0:
            raise DriverExecutionError(
                sanitize_diagnostic_text(
                    f"Failed to create remote 0700 ephemeral dir (exit={rc}): {err}",
                    secret_values=self._secrets.values(),
                ),
                stage="ssh_ephemeral",
                retryable=True,
            )
        dir_path = out.strip().splitlines()[-1].strip() if out.strip() else ""
        if not dir_path.startswith("/") or not posixpath.basename(dir_path).startswith(
            prefix
        ):
            raise DriverExecutionError(
                f"Unexpected remote ephemeral dir path: '{dir_path}'.",
                stage="ssh_ephemeral",
                retryable=False,
            )
        return EphemeralWorkspaceDir(dir_path=dir_path, is_remote=True)

    async def write_ephemeral_file(
        self,
        *,
        agent: RegisteredAgent,
        directory: EphemeralWorkspaceDir,
        filename: str,
        content: str,
    ) -> str:
        spec = self._require_ssh_spec(agent)
        safe_name = _validate_ephemeral_filename(filename)
        if not directory.dir_path.startswith("/") or not posixpath.basename(
            directory.dir_path
        ).startswith("mam_"):
            raise DriverExecutionError(
                "Refusing to write outside validated mam_ ephemeral directory.",
                stage="ssh_ephemeral",
                retryable=False,
            )
        target = posixpath.join(directory.dir_path, safe_name)
        # Write via stdin under umask 077 -> mode 0600, ZERO secret exposure on remote argv!
        remote_cmd = f"umask 077 && cat > {shlex.quote(target)}"
        rc, _, err = await self._run_remote_command(
            spec=spec,
            remote_cmd=remote_cmd,
            stdin_bytes=content.encode("utf-8"),
            stage="ssh_ephemeral",
        )
        if rc != 0:
            raise DriverExecutionError(
                sanitize_diagnostic_text(
                    f"Failed to write remote 0600 file (exit={rc}): {err}",
                    secret_values=self._secrets.values(),
                ),
                stage="ssh_ephemeral",
                retryable=True,
            )
        return target

    async def remove_ephemeral_dir(
        self, *, agent: RegisteredAgent, directory: EphemeralWorkspaceDir
    ) -> None:
        spec = self._require_ssh_spec(agent)
        norm = posixpath.normpath(directory.dir_path)
        base = posixpath.basename(norm)
        if not norm.startswith("/") or norm == "/" or not base.startswith("mam_"):
            return
        try:
            await self._run_remote_command(
                spec=spec,
                remote_cmd=f"rm -rf -- {shlex.quote(norm)}",
                timeout_seconds=10.0,
                stage="ssh_ephemeral_cleanup",
            )
        except Exception:
            pass

    async def spawn_process(
        self,
        *,
        agent: RegisteredAgent,
        argv: tuple[str, ...],
        cwd: str,
        env_overrides: dict[str, str] | None = None,
        secret_env: dict[str, str] | None = None,
        ephemeral_dir: EphemeralWorkspaceDir | None = None,
    ) -> _AsyncSubprocessHandle:
        spec = self._require_ssh_spec(agent)
        if not argv:
            raise DriverExecutionError(
                "argv must not be empty.", stage="ssh_spawn", retryable=False
            )

        merged_env: dict[str, str] = {}
        if env_overrides:
            merged_env.update(env_overrides)
        if secret_env:
            merged_env.update(secret_env)

        env_file_path: str | None = None
        if merged_env:
            if ephemeral_dir is None:
                ephemeral_dir = await self.create_ephemeral_dir(agent=agent)
            lines = [
                f"export {k}={shlex.quote(v)}" for k, v in sorted(merged_env.items())
            ]
            env_file_path = await self.write_ephemeral_file(
                agent=agent,
                directory=ephemeral_dir,
                filename="env.sh",
                content="\n".join(lines) + "\n",
            )

        shell_parts: list[str] = []
        if ephemeral_dir is not None:
            quoted_dir = shlex.quote(ephemeral_dir.dir_path)
            shell_parts.append(f"trap 'rm -rf -- {quoted_dir}' EXIT HUP INT TERM")
        if env_file_path is not None:
            q_env = shlex.quote(env_file_path)
            # Load 0600 env.sh then IMMEDIATELY delete it before launching CLI.
            shell_parts.append(f". {q_env} && rm -f -- {q_env}")
        quoted_argv = " ".join(shlex.quote(arg) for arg in argv)
        shell_parts.append(f"cd {shlex.quote(cwd)} && {quoted_argv}")
        remote_cmd = "; ".join(shell_parts)

        full_argv = [*self._build_ssh_prefix(spec), remote_cmd]
        try:
            proc = await asyncio.create_subprocess_exec(
                *full_argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=8 * 1024 * 1024,
                **win32_no_window_kwargs(),
            )
        except OSError as exc:
            raise DriverExecutionError(
                sanitize_diagnostic_text(
                    f"SSH spawn failed: {exc}", secret_values=self._secrets.values()
                ),
                stage="ssh_spawn",
                retryable=True,
            ) from exc
        return _AsyncSubprocessHandle(proc)

    async def open_reverse_tunnel(
        self,
        *,
        agent: RegisteredAgent,
        local_port: int,
        mcp_path: str = "/mcp/",
    ) -> ManagedTunnelHandle:
        spec = self._require_ssh_spec(agent)
        if (
            agent.mcp_callback is None
            or agent.mcp_callback.mode is not McpCallbackMode.SSH_REVERSE_TUNNEL
        ):
            raise DriverExecutionError(
                "Agent is not configured with mcp_callback.mode='ssh_reverse_tunnel'.",
                stage="ssh_reverse_tunnel",
                retryable=False,
            )
        identity_path = self._resolve_identity_path(spec)
        return await open_ssh_reverse_tunnel(
            ssh_binary=self._ssh_binary,
            spec=spec,
            callback=agent.mcp_callback,
            identity_path=identity_path,
            local_port=local_port,
            mcp_path=mcp_path,
            secret_values=self._secrets.values(),
        )

    async def probe_connection(
        self,
        *,
        agent: RegisteredAgent,
        local_mcp_port: int | None = None,
        mcp_path: str = "/mcp/",
    ) -> list[dict[str, object]]:
        spec = self._require_ssh_spec(agent)
        checks: list[dict[str, object]] = []

        # 1. SSH handshake & remote $HOME
        try:
            home = await self.resolve_home_dir(agent=agent)
            checks.append(
                {
                    "detail": f"SSH connected to {spec.username}@{spec.host}:{spec.port} (host_key_policy={spec.host_key_policy.value}).",
                    "ok": True,
                    "step": "ssh_connected",
                }
            )
            checks.append(
                {
                    "detail": f"Resolved remote $HOME: {home}",
                    "ok": True,
                    "step": "remote_home_resolved",
                }
            )
        except Exception as exc:
            checks.append(
                {
                    "detail": sanitize_diagnostic_text(
                        str(exc), secret_values=self._secrets.values()
                    ),
                    "ok": False,
                    "step": "ssh_connected",
                }
            )
            return checks

        # 2. Remote executable exists
        exe = agent.launch_spec.command[0] if agent.launch_spec else ""
        rc_exe, out_exe, _ = await self._run_remote_command(
            spec=spec,
            remote_cmd=f"command -v -- {shlex.quote(exe)} || test -x {shlex.quote(exe)}",
            stage="probe_executable",
        )
        checks.append(
            {
                "detail": (
                    f"Remote executable resolved: {out_exe.strip() or exe}"
                    if rc_exe == 0
                    else f"Remote executable not found: {exe}"
                ),
                "ok": rc_exe == 0,
                "step": "executable_exists",
            }
        )

        # 4. Ephemeral 0700/0600 dir write & cleanup
        eph: EphemeralWorkspaceDir | None = None
        try:
            eph = await self.create_ephemeral_dir(agent=agent, prefix="mam_probe_")
            pfile = await self.write_ephemeral_file(
                agent=agent,
                directory=eph,
                filename="probe.txt",
                content="probe_ok",
            )
            rb = await self.read_text_file(agent=agent, path=pfile)
            checks.append(
                {
                    "detail": "Remote 0700/0600 ephemeral file write/read verified via stdin.",
                    "ok": rb == "probe_ok",
                    "step": "ephemeral_dir_roundtrip",
                }
            )
        finally:
            if eph is not None:
                await self.remove_ephemeral_dir(agent=agent, directory=eph)
                rc_chk, _, _ = await self._run_remote_command(
                    spec=spec,
                    remote_cmd=f"test ! -e {shlex.quote(eph.dir_path)}",
                    stage="probe_cleanup",
                )
                checks.append(
                    {
                        "detail": "Remote ephemeral directory removed cleanly.",
                        "ok": rc_chk == 0,
                        "step": "ephemeral_cleaned",
                    }
                )

        # 5. If ssh_reverse_tunnel: allocate tunnel, verify loopback-only bind, verify MCP /mcp/ reachable AND /api/v1 isolated.
        if (
            agent.mcp_callback is not None
            and agent.mcp_callback.mode is McpCallbackMode.SSH_REVERSE_TUNNEL
        ):
            if local_mcp_port is None:
                checks.append(
                    {
                        "detail": "Dedicated local MCP-only tunnel port is not active in this server instance.",
                        "ok": False,
                        "step": "tunnel_allocated",
                    }
                )
                return checks
            tunnel: ManagedTunnelHandle | None = None
            try:
                tunnel = await self.open_reverse_tunnel(
                    agent=agent, local_port=local_mcp_port, mcp_path=mcp_path
                )
                ep = tunnel.endpoint
                checks.append(
                    {
                        "detail": f"SSH reverse tunnel allocated remote endpoint {ep.remote_mcp_url}",
                        "ok": True,
                        "step": "tunnel_allocated",
                    }
                )

                # Best-effort listener scope check (detect remote sshd GatewayPorts=yes binding 0.0.0.0 / ::)
                rc_ls, out_ls, _ = await self._run_remote_command(
                    spec=spec,
                    remote_cmd=(
                        f"(ss -lnt 2>/dev/null || netstat -lnt 2>/dev/null || true) "
                        f"| grep -E '[:.]{ep.remote_port}\\b' || true"
                    ),
                    stage="probe_tunnel_bind",
                )
                wildcard_exposed = False
                for line in out_ls.splitlines():
                    if (
                        f"0.0.0.0:{ep.remote_port}" in line
                        or f"*:{ep.remote_port}" in line
                        or f"[::]:{ep.remote_port}" in line
                        or f":::{ep.remote_port}" in line
                    ):
                        wildcard_exposed = True
                        break
                checks.append(
                    {
                        "detail": (
                            f"Remote tunnel port {ep.remote_port} bound to wildcard address (check sshd GatewayPorts)!"
                            if wildcard_exposed
                            else f"Remote tunnel port {ep.remote_port} verified loopback-only."
                        ),
                        "ok": not wildcard_exposed,
                        "step": "tunnel_loopback_check",
                    }
                )

                # Verify real end-to-end MCP reachability (unauthenticated tools/list -> 200 {"result":{"tools":[]}})
                # AND control-plane isolation (GET /api/v1/system/info -> 404)!
                probe_py = (
                    "import json, sys, urllib.error, urllib.request\n"
                    "mcp_url = sys.argv[1]\n"
                    "ctrl_url = sys.argv[2]\n"
                    "opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))\n"
                    "res = {'mcp_status': 0, 'mcp_tools_empty': False, 'ctrl_status': 0}\n"
                    "try:\n"
                    "  req = urllib.request.Request(\n"
                    "    mcp_url,\n"
                    "    data=json.dumps({'jsonrpc':'2.0','id':1,'method':'tools/list'}).encode('utf-8'),\n"
                    "    headers={'Content-Type':'application/json','Accept':'application/json, text/event-stream'},\n"
                    "    method='POST',\n"
                    "  )\n"
                    "  with opener.open(req, timeout=8) as r:\n"
                    "    res['mcp_status'] = r.status\n"
                    "    body = json.loads(r.read().decode('utf-8'))\n"
                    "    res['mcp_tools_empty'] = body.get('result', {}).get('tools') == []\n"
                    "except urllib.error.HTTPError as e:\n"
                    "  res['mcp_status'] = e.code\n"
                    "except Exception as e:\n"
                    "  res['mcp_error'] = str(e)\n"
                    "try:\n"
                    "  with opener.open(ctrl_url, timeout=8) as r:\n"
                    "    res['ctrl_status'] = r.status\n"
                    "except urllib.error.HTTPError as e:\n"
                    "  res['ctrl_status'] = e.code\n"
                    "except Exception as e:\n"
                    "  res['ctrl_error'] = str(e)\n"
                    "print(json.dumps(res))\n"
                )
                probe_b64 = base64.b64encode(probe_py.encode("utf-8")).decode("ascii")
                url_host = (
                    f"[{ep.remote_bind_host}]"
                    if ":" in ep.remote_bind_host
                    else ep.remote_bind_host
                )
                ctrl_probe_url = (
                    f"http://{url_host}:{ep.remote_port}/api/v1/system/info"
                )
                rc_http, out_http, err_http = await self._run_remote_command(
                    spec=spec,
                    remote_cmd=(
                        f"python3 -c {shlex.quote(f'import base64;exec(base64.b64decode({probe_b64!r}).decode())')} "
                        f"{shlex.quote(ep.remote_mcp_url)} {shlex.quote(ctrl_probe_url)}"
                    ),
                    stage="probe_tunnel_http",
                )
                mcp_ok = False
                ctrl_isolated = False
                detail_mcp = (
                    f"Tunnel HTTP probe failed (exit={rc_http}): {err_http.strip()}"
                )
                detail_ctrl = "Control-plane isolation could not be verified."
                if rc_http == 0 and out_http.strip():
                    try:
                        parsed = json.loads(out_http.strip().splitlines()[-1])
                        mcp_ok = (
                            parsed.get("mcp_status") == 200
                            and parsed.get("mcp_tools_empty") is True
                        )
                        detail_mcp = (
                            f"MCP endpoint reachable through tunnel (HTTP {parsed.get('mcp_status')})."
                            if mcp_ok
                            else f"MCP endpoint unreachable through tunnel: {parsed}"
                        )
                        ctrl_isolated = parsed.get("ctrl_status") == 404
                        detail_ctrl = (
                            "Control Plane /api/v1 returned 404 through tunnel (isolated)."
                            if ctrl_isolated
                            else f"Control Plane exposed through tunnel (HTTP {parsed.get('ctrl_status')})!"
                        )
                    except json.JSONDecodeError:
                        pass
                checks.append(
                    {
                        "detail": detail_mcp,
                        "ok": mcp_ok,
                        "step": "tunnel_mcp_reachable",
                    }
                )
                checks.append(
                    {
                        "detail": detail_ctrl,
                        "ok": ctrl_isolated,
                        "step": "tunnel_control_plane_isolated",
                    }
                )
            except Exception as exc:
                checks.append(
                    {
                        "detail": sanitize_diagnostic_text(
                            str(exc), secret_values=self._secrets.values()
                        ),
                        "ok": False,
                        "step": "tunnel_allocated",
                    }
                )
            finally:
                if tunnel is not None:
                    await tunnel.close()
        return checks

    async def probe_directories(
        self,
        *,
        agent: RegisteredAgent,
        directories: tuple[str, ...],
    ) -> list[dict[str, object]]:
        """Verify multiple remote POSIX directories in a single SSH roundtrip."""
        spec = self._require_ssh_spec(agent)
        if not directories:
            return []
        lines_cmd = [
            f'if [ -d {shlex.quote(d)} ]; then printf "%d\\t1\\n" {idx}; else printf "%d\\t0\\n" {idx}; fi'
            for idx, d in enumerate(directories)
        ]
        rc, out, err = await self._run_remote_command(
            spec=spec,
            remote_cmd="; ".join(lines_cmd),
            stage="ssh_probe_directories",
        )
        if rc != 0 and not out.strip():
            raise DriverExecutionError(
                sanitize_diagnostic_text(
                    f"Remote directory probe failed (exit={rc}): {err}",
                    secret_values=self._secrets.values(),
                ),
                stage="ssh_probe_directories",
                retryable=True,
            )
        results_map: dict[int, bool] = {}
        for line in out.splitlines():
            if "\t" not in line:
                continue
            idx_s, ok_s = line.split("\t", 1)
            try:
                results_map[int(idx_s.strip())] = ok_s.strip() == "1"
            except ValueError:
                continue
        checks: list[dict[str, object]] = []
        for idx, dpath in enumerate(directories):
            ok = bool(results_map.get(idx, False))
            role = "primary" if idx == 0 else "additional"
            checks.append(
                {
                    "detail": (
                        f"Remote {role} workspace exists: {dpath}"
                        if ok
                        else f"Remote {role} workspace missing: {dpath}"
                    ),
                    "ok": ok,
                    "path": dpath,
                    "role": role,
                    "step": f"workspace_dir_{idx}",
                }
            )
        return checks

    async def read_text_file(self, *, agent: RegisteredAgent, path: str) -> str:
        spec = self._require_ssh_spec(agent)
        rc, out, err = await self._run_remote_command(
            spec=spec,
            remote_cmd=(
                f"p={shlex.quote(path)}; "
                'if [ -x "$(dirname -- "$p")" ] && [ ! -e "$p" ] && [ ! -L "$p" ]; then exit 44; fi; '
                'cat -- "$p"'
            ),
            stage="ssh_read_file",
        )
        if rc == 44:
            raise TransportFileNotFoundError(
                "Remote file not found.", stage="ssh_read_file", retryable=False
            )
        if rc != 0:
            raise DriverExecutionError(
                sanitize_diagnostic_text(
                    f"Remote read failed ({rc}): {err}",
                    secret_values=self._secrets.values(),
                ),
                stage="ssh_read_file",
                retryable=False,
            )
        return out

    async def list_files(
        self,
        *,
        agent: RegisteredAgent,
        directory: str,
        suffix: str = ".jsonl",
    ) -> tuple[tuple[str, int], ...]:
        entries = await self.scan_files(
            agent=agent,
            directory=directory,
            suffix=suffix,
            max_depth=1,
            max_files=500,
            read_head_bytes=0,
        )
        return tuple((e.path, e.mtime_ms) for e in entries)

    async def scan_files(
        self,
        *,
        agent: RegisteredAgent,
        directory: str,
        suffix: str = ".jsonl",
        max_depth: int = 1,
        max_files: int = 200,
        read_head_bytes: int = 0,
    ) -> tuple[ScannedFileEntry, ...]:
        """Single-roundtrip portable POSIX file scanner supporting nested depth & head snippets."""
        spec = self._require_ssh_spec(agent)
        py_script = (
            "import json, os, sys\n"
            "root, suf = sys.argv[1], sys.argv[2]\n"
            "max_depth, max_files, head_bytes = int(sys.argv[3]), int(sys.argv[4]), int(sys.argv[5])\n"
            "found = []\n"
            "def walk(cur, depth):\n"
            "  try:\n"
            "    names = os.listdir(cur)\n"
            "  except OSError:\n"
            "    return\n"
            "  for name in names:\n"
            "    p = os.path.join(cur, name)\n"
            "    try:\n"
            "      if name.endswith(suf) and os.path.isfile(p):\n"
            "        found.append((p, int(os.stat(p).st_mtime * 1000)))\n"
            "      elif depth < max_depth and os.path.isdir(p) and not os.path.islink(p):\n"
            "        walk(p, depth + 1)\n"
            "    except OSError:\n"
            "      continue\n"
            "if os.path.isdir(root):\n"
            "  walk(root, 1)\n"
            "found.sort(key=lambda x: x[1], reverse=True)\n"
            "out = []\n"
            "for p, mt in found[:max_files]:\n"
            "  head = ''\n"
            "  if head_bytes > 0:\n"
            "    try:\n"
            "      with open(p, 'rb') as fh:\n"
            "        head = fh.read(head_bytes).decode('utf-8', 'replace')\n"
            "    except OSError:\n"
            "      head = ''\n"
            "  out.append([p, mt, head])\n"
            "print(json.dumps(out))\n"
        )
        py_b64 = base64.b64encode(py_script.encode("utf-8")).decode("ascii")
        # Pure POSIX sh fallback for minimal hosts without python3
        if max_depth <= 1:
            fallback_sh = (
                f"if [ -d {shlex.quote(directory)} ]; then "
                f"for f in {shlex.quote(directory)}/*{shlex.quote(suffix)}; do "
                '[ -f "$f" ] && printf "%s\\t0\\n" "$f"; done; fi'
            )
        else:
            fallback_sh = (
                f"if [ -d {shlex.quote(directory)} ]; then "
                f"for f in {shlex.quote(directory)}/*{shlex.quote(suffix)} {shlex.quote(directory)}/*/*{shlex.quote(suffix)}; do "
                '[ -f "$f" ] && printf "%s\\t0\\n" "$f"; done; fi'
            )
        remote_cmd = (
            f"if command -v python3 >/dev/null 2>&1; then "
            f"python3 -c {shlex.quote(f'import base64;exec(base64.b64decode({py_b64!r}).decode())')} "
            f"{shlex.quote(directory)} {shlex.quote(suffix)} {int(max_depth)} {int(max_files)} {int(read_head_bytes)}; "
            f"else {fallback_sh}; fi"
        )
        rc, out, _ = await self._run_remote_command(
            spec=spec, remote_cmd=remote_cmd, stage="ssh_scan_files"
        )
        if rc != 0 or not out.strip():
            return ()
        stripped = out.strip()
        if stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
                return tuple(
                    ScannedFileEntry(
                        path=str(item[0]),
                        mtime_ms=int(item[1]),
                        head_text=str(item[2]) if len(item) > 2 else "",
                    )
                    for item in parsed
                )
            except (ValueError, IndexError, TypeError):
                return ()
        results: list[ScannedFileEntry] = []
        for line in stripped.splitlines()[:max_files]:
            if "\t" not in line:
                continue
            path_part, ts_part = line.rsplit("\t", 1)
            try:
                ms = int(float(ts_part))
            except ValueError:
                ms = 0
            results.append(ScannedFileEntry(path=path_part, mtime_ms=ms, head_text=""))
        results.sort(key=lambda e: e.mtime_ms, reverse=True)
        return tuple(results)
