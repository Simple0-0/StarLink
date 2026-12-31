"""Supervise only the child started by this desktop, using private pipes."""

from __future__ import annotations

import ctypes
import ipaddress
import json
import os
import queue
import secrets
import signal
import subprocess
import sysconfig
import threading
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from .config_store import ConnectionProfile, CredentialStore
from .local_transport import ConsoleAuthority, LocalTransport


def installed_server() -> Path:
    name = "starlink-server.exe" if os.name == "nt" else "starlink-server"
    server = Path(sysconfig.get_path("scripts")) / name
    if not server.is_file():
        raise RuntimeError("当前安装环境中缺少 StarLink 服务程序。")
    return server


class _WindowsJob:
    """The service blocks on its hello pipe until this job owns the child."""

    def __init__(self, pid: int) -> None:
        from ctypes import wintypes as w

        class Basic(ctypes.Structure):
            _fields_ = [
                ("process_time", ctypes.c_int64),
                ("job_time", ctypes.c_int64),
                ("flags", w.DWORD),
                ("min_working", ctypes.c_size_t),
                ("max_working", ctypes.c_size_t),
                ("active", w.DWORD),
                ("affinity", ctypes.c_size_t),
                ("priority", w.DWORD),
                ("schedule", w.DWORD),
            ]

        class Limits(ctypes.Structure):
            _fields_ = [
                ("basic", Basic),
                ("io", ctypes.c_uint64 * 6),
                ("memory", ctypes.c_size_t * 4),
            ]

        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.CreateJobObjectW.argtypes = [w.LPVOID, w.LPCWSTR]
        api.CreateJobObjectW.restype = w.HANDLE
        api.SetInformationJobObject.argtypes = [
            w.HANDLE,
            ctypes.c_int,
            w.LPVOID,
            w.DWORD,
        ]
        api.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
        api.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        api.OpenProcess.restype = w.HANDLE
        api.CloseHandle.argtypes = [w.HANDLE]
        self.api = api
        self.handle = api.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            limits = Limits()
            limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not api.SetInformationJobObject(
                self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            child = api.OpenProcess(
                0x100 | 0x001, False, pid
            )  # SET_QUOTA and TERMINATE
            if not child:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                if not api.AssignProcessToJobObject(self.handle, child):
                    raise ctypes.WinError(ctypes.get_last_error())
            finally:
                api.CloseHandle(child)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self.handle:
            self.api.CloseHandle(self.handle)
            self.handle = None


@dataclass(frozen=True)
class LocalService:
    base_url: str
    mcp_url: str
    mcp_only_port: int | None
    authority: ConsoleAuthority = field(repr=False)
    local_console_secret: str = field(repr=False)


def _arguments(profile: ConnectionProfile) -> list[str]:
    db = Path(profile.db_path).resolve()
    db.parent.mkdir(parents=True, exist_ok=True)
    blobs = (
        Path(profile.blob_dir).resolve()
        if profile.blob_dir
        else db.parent / f"{db.stem}_blobs"
    )
    args = [
        str(installed_server()),
        "serve",
        "--parent-channel",
        "--db",
        str(db),
        "--blobs",
        str(blobs),
        "--host",
        profile.host,
        "--port",
        str(profile.port),
        "--mcp-only-port",
        str(profile.mcp_only_port),
        "--approval-ttl-hours",
        str(max(1, profile.approval_request_ttl_hours)),
        "--runtime-idle-ttl-seconds",
        str(max(10, profile.runtime_idle_ttl_seconds)),
        "--wakeup-window-seconds",
        str(profile.wakeup_window_seconds),
        "--max-agent-wakeups",
        str(profile.max_agent_wakeups_per_window),
        "--wakeup-cooldown-seconds",
        str(profile.wakeup_cooldown_seconds),
    ]
    if profile.public_mcp_url:
        args.extend(["--public-mcp-url", profile.public_mcp_url])
    if profile.pull_only:
        args.append("--pull-only")
    elif profile.no_managed_runtime:
        args.append("--no-managed-runtime")
    if not profile.wakeup_guard_enabled:
        args.append("--disable-wakeup-guard")
    if not profile.allow_direct_chat_audit:
        args.append("--hide-direct-chats-in-control-plane")
    for opt, items in [
        ("--allowed-host", profile.allowed_hosts),
        ("--allowed-workspace-root", profile.allowed_workspace_roots),
        ("--allowed-ssh-host", profile.allowed_ssh_hosts),
        ("--allowed-launch-executable", profile.allowed_launch_executables),
        ("--allowed-mcp-callback-url", profile.allowed_mcp_callback_urls),
    ]:
        for value in items:
            args.extend([opt, value])
    return args


def _receive(source, mail):
    with source:
        for line in iter(lambda: source.readline(65536), b""):
            if not line.endswith(b"\n"):
                break
            try:
                payload = json.loads(line)
            except ValueError:
                break
            if not isinstance(payload, dict):
                break
            mail.put(payload)
    mail.put(None)


def _diagnostics(source, reason):
    # Only preselected classifications may leave the private child pipe.
    with source:
        for line in iter(lambda: source.readline(8192), b""):
            if b"Cannot bind" in line:
                reason[:] = ["本机监听端口已占用或地址不可用，请检查连接设置。"]
            elif b"schema_version_mismatch" in line:
                reason[:] = ["工作库版本不符，需要先完成离线核验。"]
            elif b"server_instance_locked" in line:
                reason[:] = ["另一个服务正在使用此工作库。"]


class ServerProcess:
    def __init__(self) -> None:
        self._process: subprocess.Popen | None = None
        self._job: _WindowsJob | None = None
        self._status: LocalService | None = None
        self._instance = ""
        self._mail: queue.SimpleQueue = queue.SimpleQueue()
        self._reason: list[str] = []

    @property
    def failed(self) -> bool:
        return self._status is not None and (
            self._process is None or self._process.poll() is not None
        )

    def _send(self, **frame) -> None:
        if self._process is None or self._process.stdin is None:
            raise RuntimeError("本机引导通道已关闭。")
        pipe = self._process.stdin
        pipe.write(
            (
                json.dumps(dict(instance=self._instance, **frame), ensure_ascii=False)
                + "\n"
            ).encode()
        )
        pipe.flush()

    def _expect(self, event: str, timeout: float = 20) -> dict:
        try:
            msg = self._mail.get(timeout=timeout)
        except queue.Empty as exc:
            raise RuntimeError("等待本机服务应答超时。") from exc
        if (
            not msg
            or msg.get("instance") != self._instance
            or msg.get("event") != event
        ):
            raise RuntimeError(
                self._reason[0]
                if self._reason
                else "本机服务引导失败，未获得匹配的实例应答。"
            )
        return msg

    def start(
        self,
        profile: ConnectionProfile,
        *,
        credential_store: CredentialStore,
        extra_secret_references: dict[str, str] | None = None,
    ) -> LocalService:
        if profile.mode != "local_embedded":
            raise ValueError("只有本机配置可以创建服务进程。")
        self.stop()
        references = {
            k[11:]: v
            for k, v in os.environ.items()
            if k.startswith("MAM_SECRET_") and v
        }
        references.update(credential_store.load_secret_references(profile.profile_id))
        references.update(extra_secret_references or {})
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.upper().startswith(("MAM_", "MULTI_AGENT_MCP_"))
        }
        args = _arguments(profile)
        self._mail = queue.SimpleQueue()
        self._instance = secrets.token_hex(24)
        self._reason = []
        proc = subprocess.Popen(
            args,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            close_fds=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            start_new_session=os.name != "nt",
        )
        self._process = proc
        try:
            for source, target, value in [
                (proc.stdout, _receive, self._mail),
                (proc.stderr, _diagnostics, self._reason),
            ]:
                threading.Thread(
                    target=target, args=(source, value), daemon=True
                ).start()
            if os.name == "nt":
                self._job = _WindowsJob(proc.pid)
            self._send()
            bound = self._expect("bound")
            host = ipaddress.ip_address(bound["host"])
            port = bound["port"]
            if not host.is_loopback or type(port) is not int or not 1 <= port <= 65535:
                raise RuntimeError("本机服务未返回合法的回环地址。")
            key = "mac1." + secrets.token_urlsafe(32)
            self._send(console=key, references=references)
            ready = self._expect("ready", 40)
            if (ready.get("host"), ready.get("port")) != (str(host), port):
                raise RuntimeError("本机服务在启动时更换了监听地址。")
            authority = ConsoleAuthority(
                str(host), port, key, lambda: proc.poll() is None
            )
            url = (
                f"http://[{host}]:{port}"
                if host.version == 6
                else f"http://{host}:{port}"
            )
            with httpx.Client(
                base_url=url,
                trust_env=False,
                transport=LocalTransport(authority),
                timeout=5,
            ) as client:
                reply = client.get(
                    "/api/v1/system/info", headers={"Authorization": "Bearer " + key}
                )
                reply.raise_for_status()
                data = reply.json()
            self._status = LocalService(
                url, data["public_mcp_url"], data["mcp_only_port"], authority, key
            )
            return self._status
        except BaseException:
            self._shutdown(False)
            raise

    def stop(self) -> None:
        self._shutdown(True)

    def _shutdown(self, verify: bool) -> None:
        proc, self._process = self._process, None
        status, self._status = self._status, None
        if status is not None:
            status.authority.revoke()
        if proc is None:
            return
        previously_dead = proc.poll() is not None
        try:
            if proc.stdin is not None:
                try:
                    if not previously_dead and status is not None:
                        self._write_stop(proc)
                except OSError:
                    pass
                finally:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
            try:
                proc.wait(42 if status else 5)
            except subprocess.TimeoutExpired:
                if os.name == "nt":
                    if self._job:
                        self._job.close()
                    else:
                        proc.kill()
                else:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                proc.wait(5)
                if verify:
                    raise RuntimeError(
                        "未收到正常停机确认，已终止自有进程组。下次启动时需核对回收状态。"
                    ) from None
            if verify and status and not previously_dead:
                if proc.returncode != 0:
                    raise RuntimeError("服务未能正常退出。")
                self._expect("stopped", 3)
        finally:
            if self._job:
                self._job.close()
            self._job = None
            self._instance = ""

    def _write_stop(self, proc: subprocess.Popen) -> None:
        if proc.stdin:
            proc.stdin.write(
                (
                    json.dumps(dict(instance=self._instance, event="stop")) + "\n"
                ).encode()
            )
            proc.stdin.flush()
