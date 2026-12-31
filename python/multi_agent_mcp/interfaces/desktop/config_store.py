"""Non-secret desktop connection profiles and OS-protected credential storage (Windows DPAPI / POSIX 0600)."""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import json
import os
import re
import sys
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

ProfileMode = Literal["local_embedded", "remote"]

_SAFE_PROFILE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def default_desktop_data_dir() -> Path:
    """Resolve OS-conventional per-user data directory for the desktop app."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        if base:
            return Path(base) / "MultiAgentMCP"
        return Path.home() / "AppData" / "Local" / "MultiAgentMCP"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg) / "multi-agent-mcp"
    return Path.home() / ".config" / "multi-agent-mcp"


def _sanitize_profile_id(profile_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", profile_id.strip())[:64]
    if not cleaned or not _SAFE_PROFILE_ID_RE.match(cleaned):
        raise ValueError(f"Invalid profile_id: {profile_id!r}")
    return cleaned


def _clean_str_tuple(raw: Any) -> tuple[str, ...]:
    if not raw:
        return ()
    return tuple(str(x).strip() for x in raw if str(x).strip())


@dataclass
class ConnectionProfile:
    """Non-secret desktop connection profile (NEVER stores Bearer tokens or secret values)."""

    profile_id: str
    name: str
    mode: ProfileMode = "local_embedded"
    # Local self-hosted fields
    db_path: str = ""
    blob_dir: str = ""
    host: str = "127.0.0.1"
    port: int = 8765
    public_mcp_url: str | None = None
    mcp_only_port: int = 0
    allowed_hosts: tuple[str, ...] = ()
    pull_only: bool = False
    no_managed_runtime: bool = False
    # Configurable Agent auto-wakeup sliding-window guard
    wakeup_guard_enabled: bool = True
    wakeup_window_seconds: int = 300
    max_agent_wakeups_per_window: int = 12
    wakeup_cooldown_seconds: int = 60
    # Configurable Control-Plane DirectChat observation
    allow_direct_chat_audit: bool = True
    # Pending approval TTL (hours)
    approval_request_ttl_hours: int = 72
    # All 4 instance outer-frame allowlists (empty = unrestricted outer frame)
    allowed_workspace_roots: tuple[str, ...] = ()
    allowed_ssh_hosts: tuple[str, ...] = ()
    allowed_launch_executables: tuple[str, ...] = ()
    allowed_mcp_callback_urls: tuple[str, ...] = ()
    # Managed runtime warm-process idle reclamation TTL in seconds
    runtime_idle_ttl_seconds: int = 1800
    # Remote mode fields
    base_url: str = ""
    allow_system_proxy: bool = False
    # Common desktop preferences
    minimize_to_tray_on_close: bool = True

    @property
    def effective_base_url(self) -> str:
        if self.mode == "remote":
            return self.base_url.strip().rstrip("/")
        return f"http://{self.host}:{self.port}"

    @property
    def effective_mcp_url(self) -> str:
        if self.public_mcp_url and self.public_mcp_url.strip():
            return self.public_mcp_url.strip()
        return f"{self.effective_base_url}/mcp/"

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "name": self.name,
            "mode": self.mode,
            "db_path": self.db_path,
            "blob_dir": self.blob_dir,
            "host": self.host,
            "port": int(self.port),
            "public_mcp_url": self.public_mcp_url,
            "mcp_only_port": int(self.mcp_only_port),
            "allowed_hosts": list(self.allowed_hosts),
            "pull_only": bool(self.pull_only),
            "no_managed_runtime": bool(self.no_managed_runtime),
            "wakeup_guard_enabled": bool(self.wakeup_guard_enabled),
            "wakeup_window_seconds": int(self.wakeup_window_seconds),
            "max_agent_wakeups_per_window": int(self.max_agent_wakeups_per_window),
            "wakeup_cooldown_seconds": int(self.wakeup_cooldown_seconds),
            "allow_direct_chat_audit": bool(self.allow_direct_chat_audit),
            "approval_request_ttl_hours": int(self.approval_request_ttl_hours),
            "allowed_workspace_roots": list(self.allowed_workspace_roots),
            "allowed_ssh_hosts": list(self.allowed_ssh_hosts),
            "allowed_launch_executables": list(self.allowed_launch_executables),
            "allowed_mcp_callback_urls": list(self.allowed_mcp_callback_urls),
            "runtime_idle_ttl_seconds": int(self.runtime_idle_ttl_seconds),
            "base_url": self.base_url,
            "allow_system_proxy": bool(self.allow_system_proxy),
            "minimize_to_tray_on_close": bool(self.minimize_to_tray_on_close),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ConnectionProfile:
        mode_val = raw.get("mode", "local_embedded")
        if mode_val not in ("local_embedded", "remote"):
            mode_val = "local_embedded"
        return cls(
            profile_id=str(raw.get("profile_id") or f"prof_{uuid.uuid4().hex[:8]}"),
            name=str(raw.get("name") or "本机工作区"),
            mode=mode_val,
            db_path=str(raw.get("db_path") or ""),
            blob_dir=str(raw.get("blob_dir") or ""),
            host=str(raw.get("host") or "127.0.0.1"),
            port=int(raw.get("port") or 8765),
            public_mcp_url=(
                str(raw["public_mcp_url"]) if raw.get("public_mcp_url") else None
            ),
            mcp_only_port=int(raw.get("mcp_only_port", 0)),
            allowed_hosts=_clean_str_tuple(raw.get("allowed_hosts")),
            pull_only=bool(raw.get("pull_only", False)),
            no_managed_runtime=bool(raw.get("no_managed_runtime", False)),
            wakeup_guard_enabled=bool(raw.get("wakeup_guard_enabled", True)),
            wakeup_window_seconds=max(10, int(raw.get("wakeup_window_seconds") or 300)),
            max_agent_wakeups_per_window=max(
                1, int(raw.get("max_agent_wakeups_per_window") or 12)
            ),
            wakeup_cooldown_seconds=max(
                5, int(raw.get("wakeup_cooldown_seconds") or 60)
            ),
            allow_direct_chat_audit=bool(raw.get("allow_direct_chat_audit", True)),
            approval_request_ttl_hours=max(
                1, int(raw.get("approval_request_ttl_hours") or 72)
            ),
            allowed_workspace_roots=_clean_str_tuple(
                raw.get("allowed_workspace_roots")
            ),
            allowed_ssh_hosts=_clean_str_tuple(raw.get("allowed_ssh_hosts")),
            allowed_launch_executables=_clean_str_tuple(
                raw.get("allowed_launch_executables")
            ),
            allowed_mcp_callback_urls=_clean_str_tuple(
                raw.get("allowed_mcp_callback_urls")
            ),
            runtime_idle_ttl_seconds=max(
                10, int(raw.get("runtime_idle_ttl_seconds") or 1800)
            ),
            base_url=str(raw.get("base_url") or ""),
            allow_system_proxy=bool(raw.get("allow_system_proxy", False)),
            minimize_to_tray_on_close=bool(raw.get("minimize_to_tray_on_close", True)),
        )


@dataclass
class DesktopConfig:
    active_profile_id: str
    profiles: list[ConnectionProfile] = field(default_factory=list)

    def get_active_profile(self) -> ConnectionProfile:
        for p in self.profiles:
            if p.profile_id == self.active_profile_id:
                return p
        if self.profiles:
            self.active_profile_id = self.profiles[0].profile_id
            return self.profiles[0]
        raise ValueError("DesktopConfig contains no profiles.")

    def upsert_profile(self, profile: ConnectionProfile) -> None:
        for idx, existing in enumerate(self.profiles):
            if existing.profile_id == profile.profile_id:
                self.profiles[idx] = profile
                return
        self.profiles.append(profile)

    def remove_profile(self, profile_id: str) -> None:
        self.profiles = [p for p in self.profiles if p.profile_id != profile_id]
        if self.profiles and self.active_profile_id == profile_id:
            self.active_profile_id = self.profiles[0].profile_id


class DesktopConfigStore:
    """Persists non-secret desktop connection profiles atomically to JSON."""

    def __init__(self, data_dir: Path | None = None) -> None:
        self._data_dir = (data_dir or default_desktop_data_dir()).resolve()
        self._config_path = self._data_dir / "desktop_config.json"

    @property
    def data_dir(self) -> Path:
        return self._data_dir

    @property
    def config_path(self) -> Path:
        return self._config_path

    def make_default_local_profile(
        self,
        *,
        db_path: Path | None = None,
        blob_dir: Path | None = None,
        host: str = "127.0.0.1",
        port: int = 8765,
        profile_id: str = "local_default",
        name: str = "本机工作区",
    ) -> ConnectionProfile:
        resolved_db = (db_path or (self._data_dir / "workspace.sqlite")).resolve()
        resolved_blobs = (
            blob_dir or (resolved_db.parent / f"{resolved_db.stem}_blobs")
        ).resolve()
        return ConnectionProfile(
            profile_id=profile_id,
            name=name,
            mode="local_embedded",
            db_path=str(resolved_db),
            blob_dir=str(resolved_blobs),
            host=host,
            port=port,
            minimize_to_tray_on_close=True,
        )

    def load(self) -> DesktopConfig:
        self._data_dir.mkdir(parents=True, exist_ok=True)
        if not self._config_path.is_file():
            default_prof = self.make_default_local_profile()
            cfg = DesktopConfig(
                active_profile_id=default_prof.profile_id,
                profiles=[default_prof],
            )
            self.save(cfg)
            return cfg
        raw = json.loads(self._config_path.read_text(encoding="utf-8"))
        profiles = [
            ConnectionProfile.from_dict(item)
            for item in raw.get("profiles", [])
            if isinstance(item, dict)
        ]
        if not profiles:
            profiles = [self.make_default_local_profile()]
        active_id = str(raw.get("active_profile_id") or profiles[0].profile_id)
        if not any(p.profile_id == active_id for p in profiles):
            active_id = profiles[0].profile_id
        return DesktopConfig(active_profile_id=active_id, profiles=profiles)

    def save(self, config: DesktopConfig) -> None:
        self._data_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "active_profile_id": config.active_profile_id,
            "profiles": [p.to_dict() for p in config.profiles],
        }
        tmp = self._config_path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, self._config_path)


class CredentialStore(ABC):
    """Port for encrypted per-profile desktop operator tokens and optional local secret references."""

    @abstractmethod
    def save_token(self, profile_id: str, token: str) -> None:
        raise NotImplementedError

    @abstractmethod
    def load_token(self, profile_id: str) -> str | None:
        raise NotImplementedError

    @abstractmethod
    def delete_token(self, profile_id: str) -> None:
        raise NotImplementedError

    @abstractmethod
    def save_secret_references(
        self, profile_id: str, references: dict[str, str]
    ) -> None:
        raise NotImplementedError

    @abstractmethod
    def load_secret_references(self, profile_id: str) -> dict[str, str]:
        raise NotImplementedError


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_byte)),
    ]


_CRYPTPROTECT_UI_FORBIDDEN = 0x1


def _dpapi_protect(plaintext: bytes) -> bytes:
    if sys.platform != "win32":
        raise RuntimeError("Windows DPAPI is only available on Windows.")
    crypt32 = ctypes.windll.crypt32  # type: ignore[attr-defined]
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        ctypes.wintypes.LPCWSTR,
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptProtectData.restype = ctypes.wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    buf = ctypes.create_string_buffer(plaintext, len(plaintext))
    blob_in = _DataBlob(
        len(plaintext),
        ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)),
    )
    blob_out = _DataBlob()
    ok = crypt32.CryptProtectData(
        ctypes.byref(blob_in),
        "MultiAgentMCP",
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out),
    )
    if not ok:
        raise OSError(
            f"CryptProtectData failed with Win32 error {ctypes.GetLastError()}"
        )
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def _dpapi_unprotect(ciphertext: bytes) -> bytes:
    if sys.platform != "win32":
        raise RuntimeError("Windows DPAPI is only available on Windows.")
    crypt32 = ctypes.windll.crypt32  # type: ignore[attr-defined]
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        ctypes.POINTER(ctypes.wintypes.LPWSTR),
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptUnprotectData.restype = ctypes.wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    buf = ctypes.create_string_buffer(ciphertext, len(ciphertext))
    blob_in = _DataBlob(
        len(ciphertext),
        ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)),
    )
    blob_out = _DataBlob()
    desc_out = ctypes.wintypes.LPWSTR()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(blob_in),
        ctypes.byref(desc_out),
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out),
    )
    if not ok:
        raise OSError(
            f"CryptUnprotectData failed with Win32 error {ctypes.GetLastError()}"
        )
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)
        if desc_out.value is not None:
            kernel32.LocalFree(desc_out)


class WindowsDpapiCredentialStore(CredentialStore):
    """Stores operator tokens & secret references encrypted via Windows CurrentUser DPAPI."""

    def __init__(self, data_dir: Path) -> None:
        self._cred_dir = data_dir.resolve() / "credentials"

    def _token_path(self, profile_id: str) -> Path:
        safe = _sanitize_profile_id(profile_id)
        return self._cred_dir / f"{safe}.token.dpapi"

    def _secrets_path(self, profile_id: str) -> Path:
        safe = _sanitize_profile_id(profile_id)
        return self._cred_dir / f"{safe}.secrets.dpapi"

    def _write_protected(self, path: Path, raw: bytes) -> None:
        self._cred_dir.mkdir(parents=True, exist_ok=True)
        cipher = _dpapi_protect(raw)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_bytes(cipher)
        os.replace(tmp, path)

    def _read_protected(self, path: Path) -> bytes | None:
        if not path.is_file():
            return None
        try:
            return _dpapi_unprotect(path.read_bytes())
        except OSError:
            return None

    def save_token(self, profile_id: str, token: str) -> None:
        self._write_protected(
            self._token_path(profile_id), token.strip().encode("utf-8")
        )

    def load_token(self, profile_id: str) -> str | None:
        raw = self._read_protected(self._token_path(profile_id))
        if raw is None:
            return None
        text = raw.decode("utf-8", errors="ignore").strip()
        return text or None

    def delete_token(self, profile_id: str) -> None:
        p = self._token_path(profile_id)
        if p.is_file():
            p.unlink()

    def save_secret_references(
        self, profile_id: str, references: dict[str, str]
    ) -> None:
        cleaned = {
            k.strip(): v for k, v in references.items() if k.strip() and v is not None
        }
        payload = json.dumps(cleaned, ensure_ascii=False).encode("utf-8")
        self._write_protected(self._secrets_path(profile_id), payload)

    def load_secret_references(self, profile_id: str) -> dict[str, str]:
        raw = self._read_protected(self._secrets_path(profile_id))
        if raw is None:
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception:
            return {}
        if not isinstance(parsed, dict):
            return {}
        return {str(k): str(v) for k, v in parsed.items() if str(k).strip()}


class PosixFileCredentialStore(CredentialStore):
    """Owner-only 0700/0600 credential storage for non-Windows environments."""

    def __init__(self, data_dir: Path) -> None:
        self._cred_dir = data_dir.resolve() / "credentials"

    def _ensure_dir(self) -> None:
        self._cred_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self._cred_dir, 0o700)
        except OSError:
            pass

    def _write_0600(self, path: Path, content: bytes) -> None:
        self._ensure_dir()
        tmp = path.with_suffix(path.suffix + ".tmp")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, content)
        finally:
            os.close(fd)
        os.replace(tmp, path)

    def _token_path(self, profile_id: str) -> Path:
        return self._cred_dir / f"{_sanitize_profile_id(profile_id)}.token"

    def _secrets_path(self, profile_id: str) -> Path:
        return self._cred_dir / f"{_sanitize_profile_id(profile_id)}.secrets.json"

    def save_token(self, profile_id: str, token: str) -> None:
        self._write_0600(self._token_path(profile_id), token.strip().encode("utf-8"))

    def load_token(self, profile_id: str) -> str | None:
        p = self._token_path(profile_id)
        if not p.is_file():
            return None
        text = p.read_text(encoding="utf-8").strip()
        return text or None

    def delete_token(self, profile_id: str) -> None:
        p = self._token_path(profile_id)
        if p.is_file():
            p.unlink()

    def save_secret_references(
        self, profile_id: str, references: dict[str, str]
    ) -> None:
        cleaned = {k.strip(): v for k, v in references.items() if k.strip()}
        self._write_0600(
            self._secrets_path(profile_id),
            json.dumps(cleaned, ensure_ascii=False).encode("utf-8"),
        )

    def load_secret_references(self, profile_id: str) -> dict[str, str]:
        p = self._secrets_path(profile_id)
        if not p.is_file():
            return {}
        try:
            parsed = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return {}
        return (
            {str(k): str(v) for k, v in parsed.items() if str(k).strip()}
            if isinstance(parsed, dict)
            else {}
        )


class InMemoryCredentialStore(CredentialStore):
    """Test-only in-memory credential store."""

    def __init__(self) -> None:
        self._tokens: dict[str, str] = {}
        self._secrets: dict[str, dict[str, str]] = {}

    def save_token(self, profile_id: str, token: str) -> None:
        self._tokens[profile_id] = token.strip()

    def load_token(self, profile_id: str) -> str | None:
        return self._tokens.get(profile_id)

    def delete_token(self, profile_id: str) -> None:
        self._tokens.pop(profile_id, None)

    def save_secret_references(
        self, profile_id: str, references: dict[str, str]
    ) -> None:
        self._secrets[profile_id] = dict(references)

    def load_secret_references(self, profile_id: str) -> dict[str, str]:
        return dict(self._secrets.get(profile_id, {}))


def build_default_credential_store(data_dir: Path) -> CredentialStore:
    if sys.platform == "win32":
        return WindowsDpapiCredentialStore(data_dir)
    return PosixFileCredentialStore(data_dir)
