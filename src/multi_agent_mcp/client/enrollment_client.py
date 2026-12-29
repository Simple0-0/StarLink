"""Native Python SDK for `mae1.` HTTP Streaming leases, protected v2 `mar1.` resume storage, pre-flight crash recovery, and singleflight handle pools.

Zero FastAPI, Starlette, SQLite, or PySide6 runtime imports: depends strictly on Python stdlib + `httpx`.
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import secrets
import threading
import time
import urllib.parse
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from multi_agent_mcp.domain.identity_canonical import (
    normalize_client_identity_key,
    normalize_host_namespace,
    normalize_identity_token,
)

ALLOWED_CLIENT_SESSION_MODES = frozenset(
    {"ephemeral", "conversation", "persistent", "workspace"}
)
NON_EPHEMERAL_SESSION_MODES = frozenset({"conversation", "persistent", "workspace"})
RESUME_STORE_VERSION = 2
DEFAULT_LEASE_WAIT_MS = 1000


# --- Structured Client Exceptions (never swallow corrupted state, closed handles, or conflicts silently) ---


class EnrollmentClientError(RuntimeError):
    """Base structured client error carrying server/client machine-readable `code` and `details`."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "enrollment_error",
        details: dict[str, Any] | None = None,
        http_status: int | None = None,
    ) -> None:
        self.code = code
        self.details = dict(details) if details is not None else None
        self.http_status = http_status
        super().__init__(message)


class HandleClosedError(EnrollmentClientError):
    """Raised whenever a permanently closed/evicted `EnrolledSessionHandle` reference is reused."""

    def __init__(self, message: str = "EnrolledSessionHandle is closed.") -> None:
        super().__init__(message, code="handle_closed")


class ResumeStateCorruptedError(EnrollmentClientError):
    """Local v2 protected resume state file exists but is unreadable, tampered, or undecryptable."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="resume_state_corrupted")


class ResumeCredentialRequiredError(EnrollmentClientError):
    """Server already holds an active AgentSession for this native identity, but no valid `mar1.` was supplied."""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
        http_status: int | None = 409,
    ) -> None:
        super().__init__(
            message,
            code="resume_credential_required",
            details=details,
            http_status=http_status,
        )


class AgentLiveSessionsFullError(EnrollmentClientError):
    """Target RegisteredAgent has reached its configured `max_live_sessions` capacity."""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
        http_status: int | None = 409,
    ) -> None:
        super().__init__(
            message,
            code="agent_live_sessions_full",
            details=details,
            http_status=http_status,
        )


class ConversationBindingMismatchError(EnrollmentClientError):
    """Presented `mar1.` does not match the presented `(session_mode, host_namespace, client_identity_key)`."""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
        http_status: int | None = 409,
    ) -> None:
        super().__init__(
            message,
            code="conversation_binding_mismatch",
            details=details,
            http_status=http_status,
        )


class LeaseStreamRequiredError(EnrollmentClientError):
    """Lease stream is inactive or monotonic challenge is invalid/already consumed."""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
        http_status: int | None = 409,
    ) -> None:
        super().__init__(
            message,
            code="lease_stream_required",
            details=details,
            http_status=http_status,
        )


class SessionLeaseConflictError(EnrollmentClientError):
    """Another client holds an active lease on this AgentSession."""

    def __init__(
        self,
        message: str,
        *,
        lease_expires_at_ms: int | None = None,
        retry_after_ms: int | None = None,
        details: dict[str, Any] | None = None,
        http_status: int | None = 409,
    ) -> None:
        self.lease_expires_at_ms = lease_expires_at_ms
        self.retry_after_ms = retry_after_ms
        merged = dict(details or {})
        if lease_expires_at_ms is not None:
            merged["lease_expires_at_ms"] = lease_expires_at_ms
        if retry_after_ms is not None:
            merged["retry_after_ms"] = retry_after_ms
        super().__init__(
            message,
            code="session_lease_active",
            details=merged or None,
            http_status=http_status,
        )


class SessionClosedError(EnrollmentClientError):
    """Target AgentSession was explicitly closed on the server."""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
        http_status: int | None = 409,
    ) -> None:
        super().__init__(
            message,
            code="session_closed",
            details=details,
            http_status=http_status,
        )


# --- Local Protected Storage Utilities (Windows DPAPI / POSIX 0600 + OS File Locks) ---


def default_bridge_state_dir() -> Path:
    """Default local directory for protected v2 resume state files."""
    if os.name == "nt":
        base = Path(
            os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")
        )
        return base / "MultiAgentMCP" / "bridge_sessions"
    xdg = os.environ.get("XDG_STATE_HOME")
    if xdg:
        return Path(xdg) / "multi-agent-mcp" / "bridge_sessions"
    return Path.home() / ".local" / "state" / "multi-agent-mcp" / "bridge_sessions"


def _is_loopback_url(url: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").strip().lower()
    return host in {"127.0.0.1", "localhost", "::1"}


def _normalize_api_base_url(url: str) -> str:
    cleaned = url.strip().rstrip("/")
    if not cleaned:
        raise ValueError("api_base_url must be non-empty.")
    if cleaned.endswith("/mcp"):
        return cleaned[: -len("/mcp")]
    return cleaned


def _mint_client_enroll_claim_secret() -> str:
    return f"macl1.{secrets.token_urlsafe(32)}"


class _ClientDataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.c_uint32),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _win_dpapi_handles() -> tuple[Any, Any]:
    crypt32 = ctypes.WinDLL("crypt32")  # type: ignore[attr-defined]
    kernel32 = ctypes.WinDLL("kernel32")  # type: ignore[attr-defined]
    blob_ptr = ctypes.POINTER(_ClientDataBlob)
    crypt32.CryptProtectData.argtypes = [
        blob_ptr,
        ctypes.c_wchar_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        blob_ptr,
    ]
    crypt32.CryptProtectData.restype = ctypes.c_int
    crypt32.CryptUnprotectData.argtypes = [
        blob_ptr,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        blob_ptr,
    ]
    crypt32.CryptUnprotectData.restype = ctypes.c_int
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    return crypt32, kernel32


def protect_secret(plaintext: str) -> tuple[str, str]:
    raw = plaintext.encode("utf-8")
    if os.name == "nt":
        crypt32, kernel32 = _win_dpapi_handles()
        buf = ctypes.create_string_buffer(raw, len(raw))
        in_blob = _ClientDataBlob(
            len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))
        )
        out_blob = _ClientDataBlob()
        ok = crypt32.CryptProtectData(
            ctypes.byref(in_blob),
            "MultiAgentMCP Client Protected Secret",
            None,
            None,
            None,
            0x01,  # CRYPTPROTECT_UI_FORBIDDEN
            ctypes.byref(out_blob),
        )
        if not ok:
            raise OSError("Windows DPAPI CryptProtectData failed.")
        try:
            protected = ctypes.string_at(out_blob.pbData, out_blob.cbData)
            return "dpapi_b64", base64.b64encode(protected).decode("ascii")
        finally:
            kernel32.LocalFree(out_blob.pbData)
    return "posix_0600_b64", base64.b64encode(raw).decode("ascii")


def unprotect_secret(encoding: str, payload: str) -> str:
    raw = base64.b64decode(payload.encode("ascii"))
    if encoding == "dpapi_b64":
        if os.name != "nt":
            raise OSError("DPAPI-protected file cannot be decrypted on non-Windows.")
        crypt32, kernel32 = _win_dpapi_handles()
        buf = ctypes.create_string_buffer(raw, len(raw))
        in_blob = _ClientDataBlob(
            len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))
        )
        out_blob = _ClientDataBlob()
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(in_blob),
            None,
            None,
            None,
            None,
            0x01,
            ctypes.byref(out_blob),
        )
        if not ok:
            raise OSError("Windows DPAPI CryptUnprotectData failed.")
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData).decode("utf-8")
        finally:
            kernel32.LocalFree(out_blob.pbData)
    if encoding == "posix_0600_b64":
        return raw.decode("utf-8")
    raise ValueError(f"Unsupported secret encoding: {encoding}")


@contextmanager
def exclusive_file_lock(lock_path: Path) -> Iterator[None]:
    """Cross-platform blocking advisory file lock protecting concurrent resume state updates."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            # A Windows byte-range lock can extend past EOF. Never write a
            # sentinel before locking: another opener can already own byte zero.
            while True:
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except PermissionError:
                    time.sleep(0.02)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@dataclass(frozen=True)
class CanonicalIdentityKey:
    """Canonical client-side identity tuple normalized identically to Server Domain."""

    session_mode: str
    host_namespace: str | None
    client_identity_key: str | None

    def __post_init__(self) -> None:
        if self.session_mode not in ALLOWED_CLIENT_SESSION_MODES:
            raise ValueError(
                f"session_mode must be one of {sorted(ALLOWED_CLIENT_SESSION_MODES)}."
            )
        if self.session_mode == "ephemeral":
            if self.client_identity_key is not None:
                raise ValueError(
                    "client_identity_key must be None for session_mode='ephemeral'."
                )
            if self.host_namespace is not None:
                object.__setattr__(
                    self,
                    "host_namespace",
                    normalize_host_namespace(self.host_namespace),
                )
        else:
            if self.host_namespace is None:
                raise ValueError(
                    f"host_namespace is required for session_mode='{self.session_mode}'."
                )
            if self.client_identity_key is None:
                raise ValueError(
                    f"client_identity_key is required for session_mode='{self.session_mode}'."
                )
            object.__setattr__(
                self, "host_namespace", normalize_host_namespace(self.host_namespace)
            )
            object.__setattr__(
                self,
                "client_identity_key",
                normalize_client_identity_key(self.client_identity_key),
            )


def compute_local_store_key_hash(
    *,
    api_base_url: str,
    enrollment_id: str,
    session_mode: str,
    host_namespace: str,
    client_identity_key: str,
) -> str:
    """Deterministic v2 local store filename stem using server-identical canonical key normalization."""
    norm_url = _normalize_api_base_url(api_base_url)
    enr_clean = normalize_identity_token(
        enrollment_id, field_name="enrollment_id", max_length=64
    )
    mode_clean = normalize_identity_token(
        session_mode, field_name="session_mode", max_length=32
    )
    ns_clean = normalize_host_namespace(host_namespace)
    key_clean = normalize_client_identity_key(client_identity_key)
    material = (
        f"v2\x00{norm_url}\x00{enr_clean}\x00{mode_clean}\x00{ns_clean}\x00{key_clean}"
    )
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]
    return f"v2_{mode_clean}_{digest}"


@dataclass(frozen=True)
class PendingEnrollRecord:
    """Pre-flight protected record persisted BEFORE initial `/lease-stream` for crash recovery."""

    request_id: str
    bridge_instance_id: str
    enroll_claim_secret: str
    created_at_ms: int


@dataclass(frozen=True)
class FinalizedResumeRecord:
    """Durable protected v2 `(session_id, mar1.)` resume binding (NEVER stores `mam1.`)."""

    session_id: str
    resume_secret: str
    api_base_url: str
    enrollment_id: str
    session_mode: str
    host_namespace: str


class ProtectedResumeStore:
    """Fail-closed atomic v2 resume state store (zero v1 parser or fallback in runtime SDK)."""

    def __init__(self, *, state_dir: Path, key_hash: str) -> None:
        self._state_dir = state_dir
        self._state_path = state_dir / f"{key_hash}.resume.json"
        self._lock_path = state_dir / f"{key_hash}.lock"

    @property
    def state_path(self) -> Path:
        return self._state_path

    @contextmanager
    def locked(self) -> Iterator[None]:
        with exclusive_file_lock(self._lock_path):
            yield

    def read(self) -> FinalizedResumeRecord | PendingEnrollRecord | None:
        """Return `None` ONLY when the state file does not exist; raise `ResumeStateCorruptedError` on any corruption."""
        if not self._state_path.exists():
            return None
        try:
            raw_text = self._state_path.read_text(encoding="utf-8")
            data = json.loads(raw_text)
        except Exception as exc:
            raise ResumeStateCorruptedError(
                f"Local resume state file '{self._state_path}' is corrupted or unreadable ({type(exc).__name__}). "
                "Do not silently recreate a duplicate AgentSession; restore the file or recover via Control Plane."
            ) from exc

        if not isinstance(data, dict):
            raise ResumeStateCorruptedError(
                f"Local resume state file '{self._state_path}' must contain a JSON object."
            )
        ver = data.get("version")
        if ver != RESUME_STORE_VERSION:
            raise ResumeStateCorruptedError(
                f"Local resume state file '{self._state_path}' has unsupported version={ver!r} "
                f"(runtime SDK strictly requires version={RESUME_STORE_VERSION})."
            )

        state_kind = data.get("state")
        if state_kind == "finalized":
            sid = str(data.get("session_id") or "").strip()
            enc = str(data.get("secret_encoding") or "").strip()
            sec_b64 = str(data.get("resume_secret_protected") or "").strip()
            api_url = str(data.get("api_base_url") or "").strip()
            enr_id = str(data.get("enrollment_id") or "").strip()
            mode = str(data.get("session_mode") or "").strip()
            ns = str(data.get("host_namespace") or "").strip()
            if not all((sid, enc, sec_b64, api_url, enr_id, mode, ns)):
                raise ResumeStateCorruptedError(
                    f"Finalized v2 resume state file '{self._state_path}' is missing required fields."
                )
            try:
                secret = unprotect_secret(enc, sec_b64)
            except Exception as exc:
                raise ResumeStateCorruptedError(
                    f"Failed to decrypt protected resume secret in '{self._state_path}': {type(exc).__name__}"
                ) from exc
            if not secret.startswith("mar1."):
                raise ResumeStateCorruptedError(
                    f"Decrypted resume secret in '{self._state_path}' has invalid prefix."
                )
            return FinalizedResumeRecord(
                session_id=sid,
                resume_secret=secret,
                api_base_url=api_url,
                enrollment_id=enr_id,
                session_mode=mode,
                host_namespace=ns,
            )

        if state_kind == "pending_enroll":
            req_id = str(data.get("request_id") or "").strip()
            brg_id = str(data.get("bridge_instance_id") or "").strip()
            enc = str(data.get("secret_encoding") or "").strip()
            claim_b64 = str(data.get("enroll_claim_secret_protected") or "").strip()
            created_ms = data.get("created_at_ms")
            if not all((req_id, brg_id, enc, claim_b64)) or not isinstance(
                created_ms, int
            ):
                raise ResumeStateCorruptedError(
                    f"Pending-enroll v2 state file '{self._state_path}' is missing required fields."
                )
            try:
                claim_secret = unprotect_secret(enc, claim_b64)
            except Exception as exc:
                raise ResumeStateCorruptedError(
                    f"Failed to decrypt pending enroll claim secret in '{self._state_path}': {type(exc).__name__}"
                ) from exc
            if not claim_secret.startswith("macl1."):
                raise ResumeStateCorruptedError(
                    f"Decrypted pending enroll claim in '{self._state_path}' has invalid prefix."
                )
            return PendingEnrollRecord(
                request_id=req_id,
                bridge_instance_id=brg_id,
                enroll_claim_secret=claim_secret,
                created_at_ms=created_ms,
            )

        raise ResumeStateCorruptedError(
            f"Local resume state file '{self._state_path}' has unsupported state={state_kind!r}."
        )

    def _write_json_atomic(self, payload: dict[str, Any]) -> None:
        self._state_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = (
            self._state_dir / f".{self._state_path.name}.{uuid.uuid4().hex[:8]}.tmp"
        )
        fd = os.open(str(tmp_path), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, indent=2, ensure_ascii=False))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, self._state_path)
            if os.name != "nt":
                try:
                    os.chmod(self._state_path, 0o600)
                except OSError:
                    pass
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def write_pending_enroll_atomic(
        self,
        *,
        request_id: str,
        bridge_instance_id: str,
        enroll_claim_secret: str,
        api_base_url: str,
        enrollment_id: str,
        session_mode: str,
        host_namespace: str,
    ) -> None:
        enc_kind, enc_claim = protect_secret(enroll_claim_secret)
        payload = {
            "api_base_url": _normalize_api_base_url(api_base_url),
            "bridge_instance_id": bridge_instance_id,
            "created_at_ms": int(time.time() * 1000),
            "enroll_claim_secret_protected": enc_claim,
            "enrollment_id": enrollment_id,
            "host_namespace": normalize_host_namespace(host_namespace),
            "request_id": request_id,
            "secret_encoding": enc_kind,
            "session_mode": session_mode,
            "state": "pending_enroll",
            "version": RESUME_STORE_VERSION,
        }
        self._write_json_atomic(payload)

    def write_finalized_atomic(
        self,
        *,
        session_id: str,
        resume_secret: str,
        api_base_url: str,
        enrollment_id: str,
        session_mode: str,
        host_namespace: str,
    ) -> None:
        if not resume_secret.strip().startswith("mar1."):
            raise ValueError("resume_secret must start with 'mar1.'.")
        enc_kind, enc_secret = protect_secret(resume_secret.strip())
        payload = {
            "api_base_url": _normalize_api_base_url(api_base_url),
            "enrollment_id": enrollment_id,
            "host_namespace": normalize_host_namespace(host_namespace),
            "resume_secret_protected": enc_secret,
            "secret_encoding": enc_kind,
            "session_id": session_id.strip(),
            "session_mode": session_mode,
            "state": "finalized",
            "updated_at_ms": int(time.time() * 1000),
            "version": RESUME_STORE_VERSION,
        }
        self._write_json_atomic(payload)

    def delete_binding(self) -> bool:
        """Explicitly remove this single binding file (ONLY called by explicit user `forget-resume-binding`)."""
        if not self._state_path.exists():
            return False
        self._state_path.unlink(missing_ok=True)
        return True


def _parse_server_error_payload(
    *, status_code: int, raw_text: str, path: str
) -> EnrollmentClientError:
    err_code = f"http_{status_code}"
    err_msg = f"HTTP {status_code} from {path}"
    details: dict[str, Any] | None = None
    try:
        parsed = json.loads(raw_text)
        if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
            err = parsed["error"]
            err_code = str(err.get("code") or err_code)
            err_msg = str(err.get("message") or err_msg)
            if isinstance(err.get("details"), dict):
                details = dict(err["details"])
    except Exception:
        if raw_text.strip():
            err_msg = f"{err_msg}: {raw_text.strip()[:300]}"

    if err_code == "session_lease_active":
        return SessionLeaseConflictError(
            err_msg,
            lease_expires_at_ms=(
                int(details["lease_expires_at_ms"])
                if details and isinstance(details.get("lease_expires_at_ms"), int)
                else None
            ),
            retry_after_ms=(
                int(details["retry_after_ms"])
                if details and isinstance(details.get("retry_after_ms"), int)
                else None
            ),
            details=details,
            http_status=status_code,
        )
    if err_code == "lease_stream_required":
        return LeaseStreamRequiredError(
            err_msg, details=details, http_status=status_code
        )
    if err_code == "agent_live_sessions_full":
        return AgentLiveSessionsFullError(
            err_msg, details=details, http_status=status_code
        )
    if err_code == "resume_credential_required":
        return ResumeCredentialRequiredError(
            err_msg, details=details, http_status=status_code
        )
    if err_code == "conversation_binding_mismatch":
        return ConversationBindingMismatchError(
            err_msg, details=details, http_status=status_code
        )
    if err_code == "conflict" and "closed" in err_msg.lower():
        return SessionClosedError(err_msg, details=details, http_status=status_code)
    return EnrollmentClientError(
        err_msg, code=err_code, details=details, http_status=status_code
    )


def _parse_server_error(resp: httpx.Response, *, path: str) -> EnrollmentClientError:
    return _parse_server_error_payload(
        status_code=resp.status_code,
        raw_text=resp.text,
        path=path,
    )


def verified_import_resume_secret(
    *,
    api_base_url: str,
    enrollment_id: str,
    session_id: str,
    resume_secret: str,
    session_mode: str,
    host_namespace: str,
    client_identity_key: str,
    verify_fn: Callable[[], dict[str, Any]],
    state_dir: Path | None = None,
) -> Path:
    """Single authoritative safe import entry shared by SDK, CLI, and Desktop Console.

    Acquires the target key's OS file lock FIRST, calls `verify_fn()` against the server
    (strictly read-only), validates returned `(enrollment_id, session_id, session_mode, host_namespace)`
    match the exact local destination, and ONLY THEN atomically writes the v2 file.
    Any verification failure leaves existing local state 100% untouched.
    """
    if session_mode not in NON_EPHEMERAL_SESSION_MODES:
        raise ValueError(
            f"session_mode must be one of {sorted(NON_EPHEMERAL_SESSION_MODES)}."
        )
    norm_url = _normalize_api_base_url(api_base_url)
    norm_enr = normalize_identity_token(
        enrollment_id, field_name="enrollment_id", max_length=64
    )
    norm_sid = normalize_identity_token(
        session_id, field_name="session_id", max_length=64
    )
    norm_ns = normalize_host_namespace(host_namespace)
    norm_key = normalize_client_identity_key(client_identity_key)
    cleaned_secret = resume_secret.strip()
    if not cleaned_secret.startswith("mar1."):
        raise ValueError("resume_secret must start with 'mar1.'.")

    key_hash = compute_local_store_key_hash(
        api_base_url=norm_url,
        enrollment_id=norm_enr,
        session_mode=session_mode,
        host_namespace=norm_ns,
        client_identity_key=norm_key,
    )
    store = ProtectedResumeStore(
        state_dir=state_dir or default_bridge_state_dir(),
        key_hash=key_hash,
    )
    with store.locked():
        verified = verify_fn()
        if not isinstance(verified, dict) or not verified.get("verified"):
            raise EnrollmentClientError(
                "Server verification failed for resume binding.",
                code="resume_verification_failed",
            )
        srv_enr = str(verified.get("enrollment_id") or "").strip()
        srv_sid = str(verified.get("session_id") or "").strip()
        srv_mode = str(verified.get("session_mode") or "").strip()
        srv_ns = str(verified.get("host_namespace") or "").strip()
        if (
            srv_enr != norm_enr
            or srv_sid != norm_sid
            or srv_mode != session_mode
            or srv_ns != norm_ns
        ):
            raise ConversationBindingMismatchError(
                f"Server verification target mismatch (expected {norm_enr}/{norm_sid}/{session_mode}/{norm_ns}, "
                f"got {srv_enr}/{srv_sid}/{srv_mode}/{srv_ns}); local binding untouched."
            )
        store.write_finalized_atomic(
            session_id=norm_sid,
            resume_secret=cleaned_secret,
            api_base_url=norm_url,
            enrollment_id=norm_enr,
            session_mode=session_mode,
            host_namespace=norm_ns,
        )
    return store.state_path


def _try_tighten_response_socket_timeout(
    resp: httpx.Response, timeout_seconds: float
) -> None:
    """Best-effort tighten underlying socket read timeout after Frame 1 reports `heartbeat_interval_seconds`."""
    try:
        raw = resp.stream
        inner = getattr(raw, "_httpcore_stream", None) or raw
        conn = getattr(inner, "_connection", None)
        net_stream = getattr(conn, "_network_stream", None)
        sock = getattr(net_stream, "_sock", None)
        if sock is not None and hasattr(sock, "settimeout"):
            sock.settimeout(float(timeout_seconds))
    except Exception:
        pass


class EnrolledSessionHandle:
    """Single AgentSession lease-stream runtime handle with strict closed terminal state.

    Once closed (explicitly or due to stream termination/revocation), this handle permanently
    enters terminal state (`is_closed == True`) and rejects all subsequent `start()`,
    `get_bearer_token()`, `get_auth_headers()`, and `renew_now()` calls with `HandleClosedError`.
    """

    def __init__(
        self,
        *,
        api_base_url: str,
        enrollment_token: str,
        http_client: httpx.Client,
        identity_key: CanonicalIdentityKey,
        session_name: str | None = None,
        role_description: str = "",
        initial_prompt: str = "",
        workspace_root: str | None = None,
        model: str | None = None,
        state_dir: Path | None = None,
        lease_wait_ms: int = DEFAULT_LEASE_WAIT_MS,
        enable_background_renew: bool = True,
        send_explicit_release: bool = True,
        stream_read_timeout_override: float | None = None,
        on_closed: Callable[[EnrolledSessionHandle], None] | None = None,
    ) -> None:
        segments = enrollment_token.strip().split(".", 2)
        if len(segments) != 3 or segments[0] != "mae1" or not segments[1]:
            raise ValueError("Invalid AgentEnrollmentToken format (expected mae1.*).")
        self._enrollment_id = segments[1]
        self._enrollment_token = enrollment_token.strip()
        self._api_base_url = _normalize_api_base_url(api_base_url)
        self._client = http_client
        self._identity_key = identity_key
        self._session_name = session_name
        self._role_description = role_description
        self._initial_prompt = initial_prompt
        self._workspace_root = workspace_root
        self._model = model
        self._bridge_instance_id = f"brg_{uuid.uuid4().hex[:20]}"
        self._lease_wait_ms = max(0, int(lease_wait_ms))
        self._enable_background_renew = enable_background_renew
        self._send_explicit_release = send_explicit_release
        self._stream_read_timeout_override = stream_read_timeout_override
        self._on_closed = on_closed

        self._resume_store: ProtectedResumeStore | None = None
        if identity_key.session_mode != "ephemeral":
            assert identity_key.host_namespace is not None
            assert identity_key.client_identity_key is not None
            key_hash = compute_local_store_key_hash(
                api_base_url=self._api_base_url,
                enrollment_id=self._enrollment_id,
                session_mode=identity_key.session_mode,
                host_namespace=identity_key.host_namespace,
                client_identity_key=identity_key.client_identity_key,
            )
            self._resume_store = ProtectedResumeStore(
                state_dir=state_dir or default_bridge_state_dir(),
                key_hash=key_hash,
            )

        self._lock = threading.Lock()
        self._renew_lock = threading.Lock()
        self._closed: bool = False
        self._started: bool = False
        self._session_id: str | None = None
        self._resume_secret: str | None = None
        self._lease_id: str | None = None
        self._lease_ttl_seconds: int = 180
        self._lease_expires_at_ms: int | None = None
        self._heartbeat_interval_seconds: float = 15.0
        self._latest_seq: int = 0
        self._latest_challenge: str | None = None
        self._bearer_token: str | None = None
        self._ticket_expires_at_ms: int | None = None
        self._ticket_ttl_ms: int = 1800_000
        self._in_flight: int = 0
        self._last_used_monotonic: float = time.monotonic()
        self._stop_event = threading.Event()
        self._stream_client: httpx.Client | None = None
        self._stream_thread: threading.Thread | None = None
        self._on_closed_fired: bool = False

    @property
    def identity_key(self) -> CanonicalIdentityKey:
        return self._identity_key

    @property
    def resume_store(self) -> ProtectedResumeStore | None:
        return self._resume_store

    @property
    def session_id(self) -> str | None:
        with self._lock:
            return self._session_id

    @property
    def lease_id(self) -> str | None:
        with self._lock:
            return self._lease_id

    @property
    def is_closed(self) -> bool:
        with self._lock:
            return self._closed

    @property
    def in_flight_count(self) -> int:
        with self._lock:
            return self._in_flight

    @property
    def last_used_monotonic(self) -> float:
        with self._lock:
            return self._last_used_monotonic

    def begin_request(self) -> None:
        with self._lock:
            if self._closed:
                raise HandleClosedError(
                    "Cannot begin request on a closed EnrolledSessionHandle."
                )
            self._in_flight += 1
            self._last_used_monotonic = time.monotonic()

    def end_request(self) -> None:
        with self._lock:
            self._in_flight = max(0, self._in_flight - 1)
            self._last_used_monotonic = time.monotonic()

    def try_mark_closed_if_idle(self, *, cutoff_monotonic: float) -> bool:
        """Atomically transition handle to closed ONLY if 0 requests are in flight and idle beyond cutoff."""
        with self._lock:
            if self._closed:
                return False
            if self._in_flight > 0 or self._last_used_monotonic >= cutoff_monotonic:
                return False
            self._closed = True
            self._stop_event.set()
            return True

    def _auth_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._enrollment_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _post_agent_auth(
        self,
        path: str,
        body: dict[str, Any],
        *,
        retries: int = 0,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        url = f"{self._api_base_url}{path}"
        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            try:
                kwargs: dict[str, Any] = {
                    "headers": self._auth_headers(),
                    "json": body,
                }
                if timeout is not None:
                    kwargs["timeout"] = timeout
                resp = self._client.post(url, **kwargs)
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt < retries:
                    time.sleep(0.15 * (attempt + 1))
                    continue
                raise EnrollmentClientError(
                    f"Agent auth request {path} failed: {type(exc).__name__}",
                    code="transport_error",
                ) from exc
            if resp.status_code >= 400:
                raise _parse_server_error(resp, path=path)
            try:
                parsed = resp.json()
            except Exception as exc:
                raise EnrollmentClientError(
                    f"Invalid JSON response from {path}.",
                    code="invalid_response",
                ) from exc
            if not isinstance(parsed, dict):
                raise EnrollmentClientError(
                    f"Unexpected non-object response from {path}.",
                    code="invalid_response",
                )
            return parsed
        raise EnrollmentClientError(
            f"Agent auth request {path} failed: {last_exc}",
            code="transport_error",
        )

    def _notify_closed_once(self) -> None:
        cb: Callable[[EnrolledSessionHandle], None] | None = None
        with self._lock:
            if not self._on_closed_fired and self._on_closed is not None:
                self._on_closed_fired = True
                cb = self._on_closed
        if cb is not None:
            try:
                cb(self)
            except Exception:
                pass

    def _terminate_local_state(self) -> tuple[str | None, str | None, str | None]:
        with self._lock:
            self._closed = True
            self._stop_event.set()
            sid = self._session_id
            lid = self._lease_id
            mar = self._resume_secret
            self._bearer_token = None
            self._lease_id = None
            self._latest_challenge = None
            sc = self._stream_client
            self._stream_client = None
        if sc is not None:
            try:
                sc.close()
            except Exception:
                pass
        self._notify_closed_once()
        return sid, lid, mar

    def _lease_request(self) -> dict[str, Any]:
        """Build a fresh request for this bridge, without a claim or resume secret."""
        mode = self._identity_key.session_mode
        ns = self._identity_key.host_namespace
        key = self._identity_key.client_identity_key
        body: dict[str, Any] = {
            "bridge_instance_id": self._bridge_instance_id,
            "role_description": self._role_description,
            "initial_prompt": self._initial_prompt,
            "request_id": f"enr_{uuid.uuid4().hex[:20]}",
            "session_mode": mode,
            "session_name": self._session_name,
            "wait_timeout_ms": self._lease_wait_ms,
        }
        if self._workspace_root is not None:
            body["workspace_root"] = self._workspace_root
        if self._model is not None:
            body["model"] = self._model
        if mode != "ephemeral":
            body["host_namespace"] = ns
            body["client_identity_key"] = key

        return body

    def _resume_request(self, stored: FinalizedResumeRecord) -> dict[str, Any]:
        body = self._lease_request()
        body["resume_session_id"] = stored.session_id
        body["resume_secret"] = stored.resume_secret
        return body

    def _prepare_enroll_request(self) -> dict[str, Any]:
        """Persist a claim before a first request, or use the finalized binding."""
        if self._resume_store is None:
            return self._lease_request()
        with self._resume_store.locked():
            stored = self._resume_store.read()
            if isinstance(stored, FinalizedResumeRecord):
                return self._resume_request(stored)
            body = self._lease_request()
            if isinstance(stored, PendingEnrollRecord):
                body["request_id"] = stored.request_id
                body["bridge_instance_id"] = stored.bridge_instance_id
                body["enroll_claim_secret"] = stored.enroll_claim_secret
                return body

            # A nameless request can only resume or receive a diagnostic. Do not reserve a new local identity.
            if not self._session_name or not self._session_name.strip():
                return body
            ns = self._identity_key.host_namespace
            assert ns is not None
            claim_secret = _mint_client_enroll_claim_secret()
            self._resume_store.write_pending_enroll_atomic(
                request_id=body["request_id"],
                bridge_instance_id=self._bridge_instance_id,
                enroll_claim_secret=claim_secret,
                api_base_url=self._api_base_url,
                enrollment_id=self._enrollment_id,
                session_mode=self._identity_key.session_mode,
                host_namespace=ns,
            )
            body["enroll_claim_secret"] = claim_secret
            return body

    @contextmanager
    def _open_lease_stream(
        self, client: httpx.Client, body: dict[str, Any]
    ) -> Iterator[tuple[httpx.Response, bool]]:
        """Follow a concurrent pending → finalized transition once, before Frame 1.

        Two processes can read the same pending claim. After the winner has
        persisted the resume record and acknowledged it, the claim is spent.
        Only the server can decide whether the finalized lease is available.
        """
        path = "/api/v1/agent-auth/lease-stream"
        deadline = time.monotonic() + self._lease_wait_ms / 1000
        headers = {
            "Authorization": f"Bearer {self._enrollment_token}",
            "Content-Type": "application/json",
            "Accept": "application/x-ndjson, application/json",
        }
        while True:
            with client.stream(
                "POST", self._api_base_url + path, headers=headers, json=body
            ) as resp:
                if resp.status_code < 400:
                    yield resp, "resume_session_id" in body
                    return
                error = _parse_server_error_payload(
                    status_code=resp.status_code,
                    raw_text=resp.read().decode("utf-8", errors="replace"),
                    path=path,
                )
            if (
                not isinstance(error, ResumeCredentialRequiredError)
                or error.http_status != 409
                or "enroll_claim_secret" not in body
                or self._resume_store is None
                or self._stop_event.is_set()
            ):
                raise error
            with self._resume_store.locked():
                stored = self._resume_store.read()
            if (
                not isinstance(stored, FinalizedResumeRecord)
                or self._stop_event.is_set()
            ):
                raise error
            # A resume request carries no pre-flight claim, so it cannot retry.
            body = self._resume_request(stored)
            body["wait_timeout_ms"] = max(0, int((deadline - time.monotonic()) * 1000))

    def start(
        self,
        *,
        lease_wait_ms: int | None = None,
        cancel_event: threading.Event | None = None,
    ) -> str:
        """Open the dedicated HTTP Streaming lease connection, complete Frame 1 (+ v2 persist & ack), and return in-memory `mam1.`."""
        with self._lock:
            if self._closed:
                raise HandleClosedError(
                    "Cannot start a closed EnrolledSessionHandle; request a fresh handle from AgentEnrollmentClient."
                )
            if self._started and self._bearer_token:
                return self._bearer_token
            if lease_wait_ms is not None:
                self._lease_wait_ms = max(0, int(lease_wait_ms))
            self._started = True

        try:
            body = self._prepare_enroll_request()
        except Exception:
            self._terminate_local_state()
            raise

        ready_ev = threading.Event()
        ready_result: dict[str, Any] = {}
        ready_error: list[BaseException] = []

        open_timeout = max(10.0, (self._lease_wait_ms / 1000.0) + 5.0)
        initial_read_timeout = (
            float(self._stream_read_timeout_override)
            if self._stream_read_timeout_override is not None
            else max(40.0, open_timeout)
        )
        stream_client = httpx.Client(
            timeout=httpx.Timeout(
                connect=10.0,
                read=initial_read_timeout,
                write=10.0,
                pool=10.0,
            ),
            follow_redirects=True,
            trust_env=not _is_loopback_url(self._api_base_url),
        )
        with self._lock:
            if self._closed:
                stream_client.close()
                raise HandleClosedError("EnrolledSessionHandle closed before start.")
            self._stream_client = stream_client

        def _stream_loop() -> None:
            frame1_done = False
            try:
                with self._open_lease_stream(stream_client, body) as (resp, is_resume):
                    for raw_line in resp.iter_lines():
                        if self._stop_event.is_set():
                            return
                        line = raw_line.strip()
                        if not line:
                            continue
                        try:
                            frame = json.loads(line)
                        except Exception as exc:
                            if not frame1_done:
                                raise EnrollmentClientError(
                                    f"Invalid NDJSON Frame 1 from /lease-stream: {type(exc).__name__}",
                                    code="invalid_response",
                                ) from exc
                            return
                        if not isinstance(frame, dict):
                            if not frame1_done:
                                raise EnrollmentClientError(
                                    "Unexpected non-object Frame 1 from /lease-stream.",
                                    code="invalid_response",
                                )
                            return

                        ev_name = str(frame.get("event") or "")
                        if not frame1_done:
                            if ev_name != "enrolled":
                                raise EnrollmentClientError(
                                    f"Expected 'enrolled' Frame 1 from /lease-stream, got {ev_name!r}.",
                                    code="invalid_response",
                                )
                            self._finalize_frame1(frame=frame, is_resume=is_resume)
                            frame1_done = True
                            # Tighten read timeout based on server's actual heartbeat interval if custom override not set
                            eff_hb = float(
                                frame.get("heartbeat_interval_seconds") or 15.0
                            )
                            dyn_read = (
                                float(self._stream_read_timeout_override)
                                if self._stream_read_timeout_override is not None
                                else max(5.0 if eff_hb >= 1.0 else 1.5, eff_hb * 2.5)
                            )
                            _try_tighten_response_socket_timeout(resp, dyn_read)
                            ready_result["bearer_token"] = str(frame["bearer_token"])
                            ready_ev.set()
                            continue

                        if ev_name == "heartbeat":
                            seq = frame.get("seq")
                            ch = frame.get("challenge")
                            if isinstance(seq, int) and isinstance(ch, str) and ch:
                                self._on_heartbeat_frame(seq=seq, challenge=ch)
                            continue

                        if ev_name in ("lease_revoked", "lease_expired"):
                            return

                    if not frame1_done:
                        raise EnrollmentClientError(
                            "Lease stream closed before delivering Frame 1.",
                            code="transport_error",
                        )
            except BaseException as exc:
                if not frame1_done:
                    ready_error.append(exc)
                    ready_ev.set()
            finally:
                if not frame1_done and not ready_ev.is_set():
                    ready_error.append(
                        EnrollmentClientError(
                            "Lease stream exited before Frame 1.",
                            code="transport_error",
                        )
                    )
                    ready_ev.set()
                self._terminate_local_state()

        t = threading.Thread(
            target=_stream_loop,
            name=f"mam-lease-stream-{self._bridge_instance_id[-8:]}",
            daemon=True,
        )
        with self._lock:
            self._stream_thread = t
        t.start()

        # Wait for Frame 1 (respecting optional cancel_event & open_timeout)
        wait_deadline = time.monotonic() + open_timeout
        while not ready_ev.wait(timeout=0.05):
            if cancel_event is not None and cancel_event.is_set():
                self.close()
                raise EnrollmentClientError(
                    "Cancelled while opening lease stream.",
                    code="cancelled",
                )
            if time.monotonic() >= wait_deadline:
                self.close()
                raise EnrollmentClientError(
                    "Timed out waiting for /lease-stream Frame 1.",
                    code="transport_error",
                )

        if ready_error:
            err = ready_error[0]
            if isinstance(err, EnrollmentClientError):
                raise err
            raise EnrollmentClientError(
                f"Failed to open /lease-stream: {type(err).__name__}: {err}",
                code="transport_error",
            ) from err

        tok = ready_result.get("bearer_token")
        if not isinstance(tok, str) or not tok:
            raise EnrollmentClientError(
                "Missing bearer_token in Frame 1.", code="invalid_response"
            )
        return tok

    def _finalize_frame1(self, *, frame: dict[str, Any], is_resume: bool) -> None:
        session_obj = frame.get("session") or {}
        sess_ref = session_obj.get("session") or {}
        session_id = str(sess_ref.get("id") or "").strip()
        lease_id = str(frame.get("lease_id") or "").strip()
        bearer_token = str(frame.get("bearer_token") or "").strip()
        lease_ttl = int(frame.get("lease_ttl_seconds") or 180)
        lease_exp_ms = int(frame.get("lease_expires_at_ms") or 0)
        hb_interval = float(frame.get("heartbeat_interval_seconds") or 15.0)
        hb_seq = int(frame.get("heartbeat_seq") or 0)
        hb_challenge = str(frame.get("heartbeat_challenge") or "").strip()
        returned_mar = frame.get("resume_secret")
        if not session_id or not lease_id or not bearer_token or not hb_challenge:
            raise EnrollmentClientError(
                "Incomplete Frame 1 from /api/v1/agent-auth/lease-stream.",
                code="invalid_response",
            )

        if is_resume:
            assert self._resume_store is not None
            with self._resume_store.locked():
                stored = self._resume_store.read()
                if (
                    not isinstance(stored, FinalizedResumeRecord)
                    or stored.session_id != session_id
                ):
                    raise ResumeStateCorruptedError(
                        "Expected finalized resume record during resume finalization."
                    )
                resume_secret = stored.resume_secret
        else:
            if not isinstance(returned_mar, str) or not returned_mar.startswith(
                "mar1."
            ):
                raise EnrollmentClientError(
                    "Initial /lease-stream Frame 1 did not return a valid mar1. resume_secret.",
                    code="invalid_response",
                )
            resume_secret = returned_mar
            # Persist protected v2 file atomically BEFORE ack-enroll and BEFORE exposing handle.
            if self._resume_store is not None:
                ns = self._identity_key.host_namespace
                assert ns is not None
                with self._resume_store.locked():
                    self._resume_store.write_finalized_atomic(
                        session_id=session_id,
                        resume_secret=resume_secret,
                        api_base_url=self._api_base_url,
                        enrollment_id=self._enrollment_id,
                        session_mode=self._identity_key.session_mode,
                        host_namespace=ns,
                    )
                # Immediately burn server-side pending_enroll_claim now that local v2 file is durable on disk!
                try:
                    self._post_agent_auth(
                        "/api/v1/agent-auth/ack-enroll",
                        {
                            "lease_id": lease_id,
                            "resume_secret": resume_secret,
                            "session_id": session_id,
                        },
                        retries=0,
                        timeout=5.0,
                    )
                except Exception:
                    pass

        ticket_obj = frame.get("ticket") or {}
        expires_at = ticket_obj.get("expires_at_ms")
        created_at = ticket_obj.get("created_at_ms")
        ttl_ms = (
            max(60_000, int(expires_at) - int(created_at))
            if isinstance(expires_at, int) and isinstance(created_at, int)
            else 1800_000
        )

        with self._lock:
            self._session_id = session_id
            self._resume_secret = resume_secret
            self._lease_id = lease_id
            self._lease_ttl_seconds = max(1, lease_ttl)
            self._lease_expires_at_ms = (
                lease_exp_ms
                if lease_exp_ms > 0
                else int(time.time() * 1000) + self._lease_ttl_seconds * 1000
            )
            self._heartbeat_interval_seconds = max(0.05, hb_interval)
            self._latest_seq = hb_seq
            self._latest_challenge = hb_challenge
            self._bearer_token = bearer_token
            self._ticket_expires_at_ms = (
                int(expires_at) if isinstance(expires_at, int) else None
            )
            self._ticket_ttl_ms = ttl_ms
            self._last_used_monotonic = time.monotonic()

    def _on_heartbeat_frame(self, *, seq: int, challenge: str) -> None:
        with self._lock:
            if self._closed:
                return
            if seq > self._latest_seq:
                self._latest_seq = seq
                self._latest_challenge = challenge
            should_renew = False
            rotate_ticket = False
            if self._enable_background_renew and self._lease_expires_at_ms is not None:
                now_epoch_ms = int(time.time() * 1000)
                rem_lease_ms = self._lease_expires_at_ms - now_epoch_ms
                if rem_lease_ms <= int(self._lease_ttl_seconds * 1000 * 0.6):
                    should_renew = True
                if self._ticket_expires_at_ms is not None:
                    rem_tk_ms = self._ticket_expires_at_ms - now_epoch_ms
                    if rem_tk_ms < int(self._ticket_ttl_ms * 0.4):
                        should_renew = True
                        rotate_ticket = True

        if should_renew:
            try:
                self.renew_now(rotate_ticket=rotate_ticket)
            except Exception:
                # Stream-bound renew failed (e.g. lease revoked/expired): terminate local state cleanly!
                self._terminate_local_state()

    def get_bearer_token(self) -> str:
        with self._lock:
            if self._closed:
                raise HandleClosedError(
                    "EnrolledSessionHandle is closed and cannot provide a bearer token."
                )
            if self._bearer_token:
                self._last_used_monotonic = time.monotonic()
                return self._bearer_token
        return self.start()

    def get_auth_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.get_bearer_token()}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }

    def renew_now(self, *, rotate_ticket: bool = False) -> str:
        """Renew active lease bound strictly to the latest stream `(seq, challenge)` (serialized per handle; NEVER zombie re-enrolls!)."""
        with self._renew_lock:
            with self._lock:
                if self._closed:
                    raise HandleClosedError("EnrolledSessionHandle is closed.")
                session_id = self._session_id
                lease_id = self._lease_id
                resume_secret = self._resume_secret
                current_token = self._bearer_token
                expires_at = self._ticket_expires_at_ms
                ttl_ms = self._ticket_ttl_ms
                seq = self._latest_seq
                challenge = self._latest_challenge

            if not session_id or not lease_id or not resume_secret or not challenge:
                raise HandleClosedError(
                    "EnrolledSessionHandle has no active lease stream to renew."
                )

            now_epoch_ms = int(time.time() * 1000)
            should_rotate = bool(rotate_ticket) or (
                expires_at is not None
                and (expires_at - now_epoch_ms) < int(ttl_ms * 0.4)
            )
            try:
                data = self._post_agent_auth(
                    "/api/v1/agent-auth/renew",
                    {
                        "lease_challenge": challenge,
                        "lease_id": lease_id,
                        "lease_seq": seq,
                        "resume_secret": resume_secret,
                        "rotate_ticket": should_rotate,
                        "session_id": session_id,
                    },
                    retries=1,
                    timeout=10.0,
                )
            except EnrollmentClientError:
                self._terminate_local_state()
                raise

            new_bearer = data.get("bearer_token")
            new_lease_exp = data.get("lease_expires_at_ms")
            ticket_obj = data.get("ticket") or {}
            new_exp = ticket_obj.get("expires_at_ms")
            with self._lock:
                if self._closed:
                    raise HandleClosedError(
                        "EnrolledSessionHandle closed during renew."
                    )
                if isinstance(new_bearer, str) and new_bearer:
                    self._bearer_token = new_bearer
                    current_token = new_bearer
                if isinstance(new_lease_exp, int) and new_lease_exp > 0:
                    self._lease_expires_at_ms = new_lease_exp
                if isinstance(new_exp, int):
                    self._ticket_expires_at_ms = new_exp
            assert current_token is not None
            return current_token

    def close(self) -> None:
        """Permanently close this handle, send optional explicit `/release`, close stream socket, and unregister."""
        sid, lid, mar = self._terminate_local_state()
        if self._send_explicit_release and sid and lid and mar:
            try:
                self._post_agent_auth(
                    "/api/v1/agent-auth/release",
                    {
                        "lease_id": lid,
                        "resume_secret": mar,
                        "session_id": sid,
                    },
                    retries=0,
                    timeout=2.0,
                )
            except Exception:
                pass
        with self._lock:
            thread = self._stream_thread
        if (
            thread is not None
            and thread.is_alive()
            and threading.current_thread() is not thread
        ):
            thread.join(timeout=2.0)


@dataclass
class _PendingHandleOpen:
    event: threading.Event = field(default_factory=threading.Event)
    handle: EnrolledSessionHandle | None = None
    error: BaseException | None = None


class AgentEnrollmentClient:
    """Multi-conversation client SDK managing read-only tool discovery, singleflight handle pool, and active idle eviction."""

    def __init__(
        self,
        *,
        api_base_url: str,
        enrollment_token: str,
        state_dir: Path | None = None,
        timeout_seconds: float = 60.0,
        http_client: httpx.Client | None = None,
        lease_wait_ms: int = DEFAULT_LEASE_WAIT_MS,
        idle_release_seconds: float = 0.0,
        enable_background_renew: bool = True,
        send_explicit_release: bool = True,
        stream_read_timeout_override: float | None = None,
    ) -> None:
        cleaned_token = enrollment_token.strip()
        segments = cleaned_token.split(".", 2)
        if len(segments) != 3 or segments[0] != "mae1" or not segments[1]:
            raise ValueError("Invalid AgentEnrollmentToken format (expected mae1.*).")
        self._enrollment_id = segments[1]
        self._enrollment_token = cleaned_token
        self._api_base_url = _normalize_api_base_url(api_base_url)
        self._state_dir = state_dir or default_bridge_state_dir()
        self._lease_wait_ms = max(0, int(lease_wait_ms))
        self._idle_release_seconds = max(0.0, float(idle_release_seconds))
        self._enable_background_renew = enable_background_renew
        self._send_explicit_release = send_explicit_release
        self._stream_read_timeout_override = stream_read_timeout_override
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(
            timeout=timeout_seconds,
            follow_redirects=True,
            trust_env=not _is_loopback_url(self._api_base_url),
        )
        self._pool_lock = threading.Lock()
        self._closing: bool = False
        self._handles: dict[CanonicalIdentityKey, EnrolledSessionHandle] = {}
        self._opening: dict[CanonicalIdentityKey, _PendingHandleOpen] = {}
        self._idle_stop = threading.Event()
        self._idle_thread: threading.Thread | None = None
        if self._idle_release_seconds > 0:
            self._start_idle_sweeper()

    def _start_idle_sweeper(self) -> None:
        interval = min(5.0, max(0.03, self._idle_release_seconds / 2.0))

        def _sweep() -> None:
            while not self._idle_stop.wait(timeout=interval):
                try:
                    self.evict_idle_handles(idle_seconds=self._idle_release_seconds)
                except Exception:
                    pass

        t = threading.Thread(
            target=_sweep,
            name=f"mam-idle-sweeper-{self._enrollment_id[-8:]}",
            daemon=True,
        )
        self._idle_thread = t
        t.start()

    @property
    def enrollment_id(self) -> str:
        return self._enrollment_id

    @property
    def api_base_url(self) -> str:
        return self._api_base_url

    @property
    def state_dir(self) -> Path:
        return self._state_dir

    def discover_tools(self) -> dict[str, Any]:
        """Read-only `GET /api/v1/agent-auth/tools`: discovers authorized MCP tools with 0 sessions/leases/quota."""
        url = f"{self._api_base_url}/api/v1/agent-auth/tools"
        try:
            resp = self._client.get(
                url,
                headers={
                    "Authorization": f"Bearer {self._enrollment_token}",
                    "Accept": "application/json",
                },
            )
        except httpx.HTTPError as exc:
            raise EnrollmentClientError(
                f"Failed to query /api/v1/agent-auth/tools: {type(exc).__name__}",
                code="transport_error",
            ) from exc
        if resp.status_code >= 400:
            raise _parse_server_error(resp, path="/api/v1/agent-auth/tools")
        parsed = resp.json()
        if not isinstance(parsed, dict) or not isinstance(parsed.get("tools"), list):
            raise EnrollmentClientError(
                "Invalid response from /api/v1/agent-auth/tools.",
                code="invalid_response",
            )
        return parsed

    def _on_handle_closed(self, handle: EnrolledSessionHandle) -> None:
        # Remove ONLY if the pool still points to THIS exact handle instance (never evict a newer replacement!)
        with self._pool_lock:
            current = self._handles.get(handle.identity_key)
            if current is handle:
                self._handles.pop(handle.identity_key, None)

    def get_or_open_handle(
        self,
        identity_key: CanonicalIdentityKey,
        *,
        session_name: str | None = None,
        role_description: str = "",
        initial_prompt: str = "",
        workspace_root: str | None = None,
        model: str | None = None,
        lease_wait_ms: int | None = None,
        cancel_event: threading.Event | None = None,
    ) -> EnrolledSessionHandle:
        """Singleflight handle acquisition per `CanonicalIdentityKey` (different keys open in parallel)."""
        while True:
            with self._pool_lock:
                if self._closing:
                    raise HandleClosedError("AgentEnrollmentClient is closing.")
                existing = self._handles.get(identity_key)
                if existing is not None:
                    if not existing.is_closed:
                        return existing
                    self._handles.pop(identity_key, None)

                pending = self._opening.get(identity_key)
                if pending is None:
                    pending = _PendingHandleOpen()
                    self._opening[identity_key] = pending
                    is_leader = True
                else:
                    is_leader = False

            if not is_leader:
                # Follower waits on leader's singleflight event (respecting THIS caller's cancel_event only!)
                while not pending.event.wait(timeout=0.05):
                    if cancel_event is not None and cancel_event.is_set():
                        raise EnrollmentClientError(
                            "Cancelled while waiting for in-flight handle open.",
                            code="cancelled",
                        )
                if pending.error is not None:
                    raise pending.error
                if pending.handle is not None and not pending.handle.is_closed:
                    return pending.handle
                # Leader succeeded then handle immediately closed -> retry loop cleanly
                continue

            # Leader opens the lease stream outside `_pool_lock` so other keys remain completely parallel!
            handle = EnrolledSessionHandle(
                api_base_url=self._api_base_url,
                enrollment_token=self._enrollment_token,
                http_client=self._client,
                identity_key=identity_key,
                session_name=session_name,
                role_description=role_description,
                initial_prompt=initial_prompt,
                workspace_root=workspace_root,
                model=model,
                state_dir=self._state_dir,
                lease_wait_ms=(
                    self._lease_wait_ms
                    if lease_wait_ms is None
                    else max(0, int(lease_wait_ms))
                ),
                enable_background_renew=self._enable_background_renew,
                send_explicit_release=self._send_explicit_release,
                stream_read_timeout_override=self._stream_read_timeout_override,
                on_closed=self._on_handle_closed,
            )
            try:
                handle.start(cancel_event=cancel_event)
            except BaseException as exc:
                with self._pool_lock:
                    pending.error = exc
                    if self._opening.get(identity_key) is pending:
                        self._opening.pop(identity_key, None)
                    pending.event.set()
                raise

            should_close_after_race = False
            with self._pool_lock:
                if self._closing or handle.is_closed:
                    should_close_after_race = True
                    pending.error = HandleClosedError(
                        "AgentEnrollmentClient closed while handle was opening."
                    )
                else:
                    self._handles[identity_key] = handle
                    pending.handle = handle
                if self._opening.get(identity_key) is pending:
                    self._opening.pop(identity_key, None)
                pending.event.set()

            if should_close_after_race:
                handle.close()
                assert pending.error is not None
                raise pending.error
            return handle

    @contextmanager
    def use_handle(
        self,
        identity_key: CanonicalIdentityKey,
        *,
        session_name: str | None = None,
        role_description: str = "",
        initial_prompt: str = "",
        workspace_root: str | None = None,
        model: str | None = None,
        lease_wait_ms: int | None = None,
        cancel_event: threading.Event | None = None,
    ) -> Iterator[EnrolledSessionHandle]:
        """Atomically acquire and pin an active handle across a caller request, protected from idle eviction."""
        for attempt in range(2):
            handle = self.get_or_open_handle(
                identity_key,
                session_name=session_name,
                role_description=role_description,
                initial_prompt=initial_prompt,
                workspace_root=workspace_root,
                model=model,
                lease_wait_ms=lease_wait_ms,
                cancel_event=cancel_event,
            )
            try:
                handle.begin_request()
                break
            except HandleClosedError:
                if attempt == 1:
                    raise
        try:
            yield handle
        finally:
            handle.end_request()

    def open_conversation(
        self,
        conversation_id: str,
        *,
        host_namespace: str = "native_sdk",
        session_name: str | None = None,
        role_description: str = "",
        initial_prompt: str = "",
        lease_wait_ms: int | None = None,
        cancel_event: threading.Event | None = None,
    ) -> EnrolledSessionHandle:
        return self.get_or_open_handle(
            CanonicalIdentityKey(
                session_mode="conversation",
                host_namespace=host_namespace,
                client_identity_key=conversation_id,
            ),
            session_name=session_name,
            role_description=role_description,
            initial_prompt=initial_prompt,
            lease_wait_ms=lease_wait_ms,
            cancel_event=cancel_event,
        )

    def open_persistent(
        self,
        identity_key: str,
        *,
        host_namespace: str = "client",
        session_name: str | None = None,
        role_description: str = "",
        initial_prompt: str = "",
        lease_wait_ms: int | None = None,
        cancel_event: threading.Event | None = None,
    ) -> EnrolledSessionHandle:
        return self.get_or_open_handle(
            CanonicalIdentityKey(
                session_mode="persistent",
                host_namespace=host_namespace,
                client_identity_key=identity_key,
            ),
            session_name=session_name,
            role_description=role_description,
            initial_prompt=initial_prompt,
            lease_wait_ms=lease_wait_ms,
            cancel_event=cancel_event,
        )

    def open_workspace(
        self,
        *,
        cwd: Path | str | None = None,
        host_namespace: str = "workspace",
        session_name: str | None = None,
        role_description: str = "",
        initial_prompt: str = "",
        lease_wait_ms: int | None = None,
        cancel_event: threading.Event | None = None,
    ) -> EnrolledSessionHandle:
        resolved = os.path.realpath(str(cwd or Path.cwd()))
        return self.get_or_open_handle(
            CanonicalIdentityKey(
                session_mode="workspace",
                host_namespace=host_namespace,
                client_identity_key=resolved,
            ),
            session_name=session_name,
            role_description=role_description,
            initial_prompt=initial_prompt,
            lease_wait_ms=lease_wait_ms,
            cancel_event=cancel_event,
        )

    def open_ephemeral(
        self,
        *,
        session_name: str | None = None,
        role_description: str = "",
        initial_prompt: str = "",
    ) -> EnrolledSessionHandle:
        return self.get_or_open_handle(
            CanonicalIdentityKey(
                session_mode="ephemeral",
                host_namespace=None,
                client_identity_key=None,
            ),
            session_name=session_name,
            role_description=role_description,
            initial_prompt=initial_prompt,
        )

    def active_handles_snapshot(
        self,
    ) -> dict[CanonicalIdentityKey, EnrolledSessionHandle]:
        with self._pool_lock:
            return {k: h for k, h in self._handles.items() if not h.is_closed}

    def close_handle(self, identity_key: CanonicalIdentityKey) -> bool:
        with self._pool_lock:
            handle = self._handles.pop(identity_key, None)
        if handle is None:
            return False
        handle.close()
        return True

    def evict_idle_handles(self, *, idle_seconds: float) -> int:
        """Atomically evict handles with 0 in-flight requests idle beyond `idle_seconds` (preserves server AgentSession)."""
        if idle_seconds <= 0:
            return 0
        cutoff = time.monotonic() - idle_seconds
        to_close: list[EnrolledSessionHandle] = []
        with self._pool_lock:
            for key, handle in list(self._handles.items()):
                if key.session_mode == "ephemeral":
                    continue
                if handle.try_mark_closed_if_idle(cutoff_monotonic=cutoff):
                    self._handles.pop(key, None)
                    to_close.append(handle)
        for handle in to_close:
            handle.close()
        return len(to_close)

    def verify_resume_binding(
        self,
        *,
        session_id: str,
        resume_secret: str,
        session_mode: str,
        host_namespace: str,
        client_identity_key: str,
    ) -> dict[str, Any]:
        """Read-only server verification of `(session_id, mar1., mode, ns, key)` via `POST /api/v1/agent-auth/verify-resume`."""
        url = f"{self._api_base_url}/api/v1/agent-auth/verify-resume"
        try:
            resp = self._client.post(
                url,
                headers={
                    "Authorization": f"Bearer {self._enrollment_token}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                json={
                    "client_identity_key": normalize_client_identity_key(
                        client_identity_key
                    ),
                    "host_namespace": normalize_host_namespace(host_namespace),
                    "resume_secret": resume_secret.strip(),
                    "session_id": session_id.strip(),
                    "session_mode": session_mode,
                },
            )
        except httpx.HTTPError as exc:
            raise EnrollmentClientError(
                f"Failed to verify resume binding: {type(exc).__name__}",
                code="transport_error",
            ) from exc
        if resp.status_code >= 400:
            raise _parse_server_error(resp, path="/api/v1/agent-auth/verify-resume")
        return dict(resp.json())

    def import_resume_secret(
        self,
        *,
        session_id: str,
        resume_secret: str,
        session_mode: str,
        host_namespace: str,
        client_identity_key: str,
    ) -> Path:
        """Verify target binding against the server under file lock BEFORE atomically replacing local v2 file."""
        return verified_import_resume_secret(
            api_base_url=self._api_base_url,
            enrollment_id=self._enrollment_id,
            session_id=session_id,
            resume_secret=resume_secret,
            session_mode=session_mode,
            host_namespace=host_namespace,
            client_identity_key=client_identity_key,
            verify_fn=lambda: self.verify_resume_binding(
                session_id=session_id,
                resume_secret=resume_secret,
                session_mode=session_mode,
                host_namespace=host_namespace,
                client_identity_key=client_identity_key,
            ),
            state_dir=self._state_dir,
        )

    def forget_binding(
        self,
        *,
        session_mode: str,
        host_namespace: str,
        client_identity_key: str,
    ) -> bool:
        """Explicitly remove ONLY one local resume binding file (used after user explicitly abandons a closed session)."""
        if session_mode not in NON_EPHEMERAL_SESSION_MODES:
            raise ValueError(
                f"session_mode must be one of {sorted(NON_EPHEMERAL_SESSION_MODES)}."
            )
        key = CanonicalIdentityKey(
            session_mode=session_mode,
            host_namespace=host_namespace,
            client_identity_key=client_identity_key,
        )
        self.close_handle(key)
        assert key.host_namespace is not None and key.client_identity_key is not None
        key_hash = compute_local_store_key_hash(
            api_base_url=self._api_base_url,
            enrollment_id=self._enrollment_id,
            session_mode=session_mode,
            host_namespace=key.host_namespace,
            client_identity_key=key.client_identity_key,
        )
        store = ProtectedResumeStore(state_dir=self._state_dir, key_hash=key_hash)
        with store.locked():
            return store.delete_binding()

    def close_all(self) -> None:
        self._idle_stop.set()
        if self._idle_thread is not None and self._idle_thread.is_alive():
            self._idle_thread.join(timeout=1.5)
        self._idle_thread = None

        with self._pool_lock:
            self._closing = True
            handles = list(self._handles.values())
            self._handles.clear()
        for handle in handles:
            handle.close()
        if self._owns_client:
            try:
                self._client.close()
            except Exception:
                pass
