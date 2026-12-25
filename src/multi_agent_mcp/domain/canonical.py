"""Canonical JSON encoding, SHA-256 fingerprinting, Unicode-safe validators, and time formatters."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import ntpath
import posixpath
import re
import time
import unicodedata
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

from multi_agent_mcp.domain.errors import ValidationError
from multi_agent_mcp.domain.identity_canonical import (
    compute_enrollment_identity_key_sha256_canonical,
    compute_pending_enroll_claim_sha256_canonical,
    normalize_client_identity_key,
    normalize_host_namespace,
)

_MAX_INT64 = (1 << 63) - 1
_FORBIDDEN_NAME_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp", "Cs"})
_FORBIDDEN_DISPLAY_SYNTAX_CHARS = frozenset({"@", "[", "]", "(", ")"})
_RESERVED_DISPLAY_NAMES = frozenset({"all", "everyone", "所有人", "全体成员"})
_MIME_TYPE_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,63}/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,63}"
    r"(?:\s*;\s*[A-Za-z0-9-]+=[A-Za-z0-9._-]+)*$"
)
_ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
ENTITY_ID_PREFIXES: dict[str, str] = {
    "agent": "agt_",
    "attachment": "att_",
    "chat": "cht_",
    "invitation": "inv_",
    "member": "mbr_",
    "message": "msg_",
    "session": "ses_",
}


def now_ms() -> int:
    return int(time.time() * 1000)


def format_iso_timestamp(ts_ms: int) -> str:
    """Format epoch milliseconds into deterministic UTC ISO-8601 string."""
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    return dt.isoformat(timespec="seconds").replace("+00:00", "Z")


def format_clock_time(ts_ms: int) -> str:
    """Format epoch milliseconds into concise HH:MM:SS UTC clock string for prompt headers."""
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    return dt.strftime("%H:%M:%S")


def canonical_json_str(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def canonical_json_bytes(value: Any) -> bytes:
    return canonical_json_str(value).encode("utf-8")


def canonical_sha256(value: Any) -> str:
    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def command_identity_sha256(
    *,
    actor_principal_key: str,
    command_name: str,
    operation_id: str,
) -> str:
    return canonical_sha256(
        {
            "actor_principal_key": actor_principal_key,
            "command_name": command_name,
            "operation_id": operation_id,
        }
    )


def _reject_surrogates(value: str, *, field_name: str) -> None:
    for ch in value:
        if unicodedata.category(ch) == "Cs":
            raise ValidationError(
                f"{field_name} must not contain unpaired surrogate code points."
            )


def require_non_empty_text(
    value: Any,
    *,
    field_name: str,
    max_length: int = 4096,
) -> str:
    if not isinstance(value, str):
        raise ValidationError(f"{field_name} must be a string.")
    cleaned = value.strip()
    if not cleaned:
        raise ValidationError(f"{field_name} must not be empty.")
    if "\x00" in cleaned:
        raise ValidationError(f"{field_name} must not contain NUL bytes.")
    _reject_surrogates(cleaned, field_name=field_name)
    if len(cleaned) > max_length:
        raise ValidationError(f"{field_name} exceeds {max_length} characters.")
    return cleaned


def require_message_text(
    value: Any,
    *,
    field_name: str = "text",
    max_length: int = 65536,
) -> str:
    """Validate message body without stripping indentation, trailing spaces, or newlines."""
    if not isinstance(value, str):
        raise ValidationError(f"{field_name} must be a string.")
    if "\x00" in value:
        raise ValidationError(f"{field_name} must not contain NUL bytes.")
    _reject_surrogates(value, field_name=field_name)
    if not value.strip():
        raise ValidationError(f"{field_name} must not be empty.")
    if len(value) > max_length:
        raise ValidationError(f"{field_name} exceeds {max_length} characters.")
    return value


def require_single_line_name(
    value: Any,
    *,
    field_name: str,
    max_length: int = 255,
) -> str:
    """Validate single-line display/entity/file names (rejects Cc, Cf, Zl, Zp, Cs)."""
    cleaned = require_non_empty_text(
        value, field_name=field_name, max_length=max_length
    )
    for ch in cleaned:
        cat = unicodedata.category(ch)
        if cat in _FORBIDDEN_NAME_CATEGORIES:
            raise ValidationError(
                f"{field_name} must not contain control, format, line/paragraph separator, or surrogate characters (U+{ord(ch):04X})."
            )
    return cleaned


def require_member_display_name(
    value: Any,
    *,
    field_name: str = "display_name",
    max_length: int = 128,
) -> str:
    """Validate member display name: single-line, no mention syntax chars (incl. fullwidth), no reserved @all aliases."""
    cleaned = require_single_line_name(
        value, field_name=field_name, max_length=max_length
    )
    nfkc = unicodedata.normalize("NFKC", cleaned)
    for ch in nfkc:
        if ch in _FORBIDDEN_DISPLAY_SYNTAX_CHARS:
            raise ValidationError(
                f"{field_name} must not contain mention syntax characters ('@', '[', ']', '(', ')' or fullwidth equivalents)."
            )
    if nfkc.casefold() in _RESERVED_DISPLAY_NAMES:
        raise ValidationError(
            f"{field_name} '{cleaned}' is a reserved broadcast alias and cannot be used as a member display name."
        )
    return cleaned


def derive_member_display_name(
    raw_name: str,
    *,
    field_name: str = "display_name",
    fallback_prefix: str = "session",
    fallback_id: str | None = None,
    max_length: int = 128,
) -> str:
    """Deterministically derive a valid ChatMember display_name from a general single-line name (e.g. AgentSession.name).

    If `raw_name` already satisfies `require_member_display_name`, it is returned verbatim.
    Otherwise mention-syntax characters (`@[]()`, incl. fullwidth equivalents) are deterministically
    stripped/normalized; if the result is empty or hits a reserved broadcast alias and `fallback_id`
    is provided, falls back to `{fallback_prefix}-{tail}`.
    """
    cleaned = require_single_line_name(
        raw_name, field_name=field_name, max_length=max_length
    )
    try:
        return require_member_display_name(
            cleaned, field_name=field_name, max_length=max_length
        )
    except ValidationError:
        pass

    pieces: list[str] = []
    for ch in cleaned:
        norm_ch = unicodedata.normalize("NFKC", ch)
        if any(c in _FORBIDDEN_DISPLAY_SYNTAX_CHARS for c in norm_ch):
            if norm_ch in {"(", "[", "@"}:
                pieces.append("-")
            # Closing delimiters ')' / ']' are dropped cleanly
            continue
        pieces.append(ch)
    candidate = re.sub(r"\s+", " ", "".join(pieces)).strip()
    candidate = re.sub(r"\s*-\s*", "-", candidate)
    candidate = re.sub(r"-{2,}", "-", candidate).strip("- ").strip()
    if len(candidate) > max_length:
        candidate = candidate[:max_length].rstrip("- ").strip()
    if candidate:
        try:
            return require_member_display_name(
                candidate, field_name=field_name, max_length=max_length
            )
        except ValidationError:
            pass

    if fallback_id:
        safe_tail = re.sub(r"[^A-Za-z0-9_-]", "", fallback_id)[-8:] or "member"
        safe_prefix = re.sub(r"[^A-Za-z0-9_-]", "", fallback_prefix) or "session"
        fallback = f"{safe_prefix}-{safe_tail}"[:max_length]
        return require_member_display_name(
            fallback, field_name=field_name, max_length=max_length
        )
    raise ValidationError(
        f"Cannot derive a valid {field_name} from '{raw_name}'; please specify an explicit {field_name}."
    )


def require_mime_type(
    value: Any,
    *,
    field_name: str = "mime_type",
    max_length: int = 128,
) -> str:
    cleaned = require_single_line_name(
        value, field_name=field_name, max_length=max_length
    )
    if not _MIME_TYPE_RE.match(cleaned):
        raise ValidationError(f"{field_name} '{cleaned}' is not a valid MIME type.")
    return cleaned


def sanitize_single_line_output(value: str) -> str:
    """Defensive single-line output sanitizer for rendered headers."""
    out: list[str] = []
    for ch in value:
        cat = unicodedata.category(ch)
        if cat == "Cf" or cat == "Cs":
            continue
        if cat in {"Cc", "Zl", "Zp"}:
            out.append(" ")
        else:
            out.append(ch)
    return "".join(out).strip()


def require_identity(
    value: Any,
    *,
    field_name: str,
    max_length: int = 255,
) -> str:
    cleaned = require_single_line_name(
        value,
        field_name=field_name,
        max_length=max_length,
    )
    if any(ch.isspace() for ch in cleaned):
        raise ValidationError(f"{field_name} must not contain whitespace.")
    return cleaned


def require_positive_int(value: Any, *, field_name: str) -> int:
    if type(value) is not int or value <= 0 or value > _MAX_INT64:
        raise ValidationError(f"{field_name} must be a positive 64-bit integer.")
    return value


def require_non_negative_int(value: Any, *, field_name: str) -> int:
    if type(value) is not int or value < 0 or value > _MAX_INT64:
        raise ValidationError(f"{field_name} must be a non-negative 64-bit integer.")
    return value


def require_sha256(value: Any, *, field_name: str) -> str:
    cleaned = require_identity(value, field_name=field_name, max_length=64)
    if len(cleaned) != 64 or any(c not in "0123456789abcdef" for c in cleaned):
        raise ValidationError(
            f"{field_name} must be a 64-character lowercase hex SHA-256 digest."
        )
    return cleaned


def require_absolute_path(value: Any, *, field_name: str) -> str:
    cleaned = require_single_line_name(value, field_name=field_name, max_length=1024)
    if not (posixpath.isabs(cleaned) or ntpath.isabs(cleaned)):
        raise ValidationError(f"{field_name} must be an absolute path.")
    return cleaned


def require_posix_absolute_path(value: Any, *, field_name: str) -> str:
    cleaned = require_single_line_name(value, field_name=field_name, max_length=1024)
    if not cleaned.startswith("/"):
        raise ValidationError(
            f"{field_name} must be a POSIX absolute path starting with '/'."
        )
    return cleaned


def _is_windows_drive_or_unc(path: str) -> bool:
    if len(path) >= 2 and path[0].isalpha() and path[1] == ":":
        return True
    return path.startswith("\\\\") or path.startswith("//")


def normalize_workspace_path(
    value: Any,
    *,
    field_name: str,
    require_posix: bool = False,
) -> str:
    """Validate and normalize an absolute workspace directory path, rejecting any `..` traversal segments."""
    if require_posix:
        cleaned = require_posix_absolute_path(value, field_name=field_name)
        segments = cleaned.split("/")
        if ".." in segments:
            raise ValidationError(
                f"{field_name} must not contain parent directory traversal segments ('..')."
            )
        normalized = posixpath.normpath(cleaned)
        if not normalized.startswith("/"):
            raise ValidationError(
                f"{field_name} must be a POSIX absolute path starting with '/'."
            )
        return normalized

    cleaned = require_absolute_path(value, field_name=field_name)
    raw_segments = re.split(r"[/\\]", cleaned)
    if ".." in raw_segments:
        raise ValidationError(
            f"{field_name} must not contain parent directory traversal segments ('..')."
        )
    if _is_windows_drive_or_unc(cleaned):
        # Require explicit root slash after drive letter (e.g. C:\foo, not drive-relative C:foo)
        if len(cleaned) >= 2 and cleaned[0].isalpha() and cleaned[1] == ":":
            if len(cleaned) == 2 or cleaned[2] not in ("\\", "/"):
                raise ValidationError(
                    f"{field_name} must be an absolute Windows path (e.g. C:\\workspace)."
                )
        return ntpath.normpath(cleaned)
    return posixpath.normpath(cleaned)


def workspace_path_compare_key(
    normalized_path: str,
    *,
    is_posix: bool = False,
) -> str:
    """Return a canonical comparison key for workspace deduplication & prefix allowlist checks."""
    if is_posix:
        stripped = normalized_path.rstrip("/")
        return stripped if stripped else "/"
    if _is_windows_drive_or_unc(normalized_path):
        slashed = normalized_path.replace("\\", "/")
        if len(slashed) == 3 and slashed[1:3] == ":/":
            return slashed.casefold()
        return slashed.rstrip("/").casefold()
    stripped = normalized_path.rstrip("/")
    return stripped if stripped else "/"


def require_env_var_name(value: Any, *, field_name: str = "env_var") -> str:
    cleaned = require_identity(value, field_name=field_name, max_length=128)
    if not _ENV_VAR_NAME_RE.match(cleaned):
        raise ValidationError(
            f"{field_name} '{cleaned}' must match ^[A-Za-z_][A-Za-z0-9_]*$."
        )
    return cleaned


def require_argv_token(
    value: Any,
    *,
    field_name: str,
    max_length: int = 1024,
    single_line: bool = False,
) -> str:
    if single_line:
        return require_single_line_name(
            value, field_name=field_name, max_length=max_length
        )
    return require_non_empty_text(value, field_name=field_name, max_length=max_length)


def is_loopback_host(hostname: str | None) -> bool:
    if not hostname:
        return False
    lowered = hostname.strip().lower().strip("[]")
    if lowered == "localhost" or lowered.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(lowered).is_loopback
    except ValueError:
        return False


def extract_url_hostname(url: str) -> str:
    parsed = urlparse(url)
    return (parsed.hostname or "").strip().lower()


def require_session_description(
    value: Any,
    *,
    field_name: str = "description",
    max_length: int = 512,
) -> str:
    """Validate AgentSession description (allows empty string to clear; blocks control/BiDi/format spoofing)."""
    if not isinstance(value, str):
        raise ValidationError(f"{field_name} must be a string.")
    if "\x00" in value:
        raise ValidationError(f"{field_name} must not contain NUL bytes.")
    normalized = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    _reject_surrogates(normalized, field_name=field_name)
    for ch in normalized:
        if ch in ("\n", "\t"):
            continue
        cat = unicodedata.category(ch)
        if cat in _FORBIDDEN_NAME_CATEGORIES:
            raise ValidationError(
                f"{field_name} must not contain control, format/BiDi, line/paragraph separator, or surrogate characters (U+{ord(ch):04X})."
            )
    if len(normalized) > max_length:
        raise ValidationError(f"{field_name} exceeds {max_length} characters.")
    return normalized


def require_host_namespace(
    value: Any,
    *,
    field_name: str = "host_namespace",
) -> str:
    """Validate lowercase canonical host namespace (`codex`, `claude_code`, `native_sdk`, etc.)."""
    try:
        return normalize_host_namespace(value, field_name=field_name)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc


def require_client_identity_key(
    value: Any,
    *,
    field_name: str = "client_identity_key",
    max_length: int = 512,
) -> str:
    """Validate canonical client identity key for non-ephemeral enrollment modes."""
    try:
        return normalize_client_identity_key(
            value, field_name=field_name, max_length=max_length
        )
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc


def compute_enrollment_identity_key_sha256(
    *,
    enrollment_id: str,
    session_mode: str,
    host_namespace: str,
    client_identity_key: str,
) -> str:
    """Authoritative SHA-256 binding key scoped strictly to (enrollment_id, mode, host_namespace, client_identity_key)."""
    try:
        return compute_enrollment_identity_key_sha256_canonical(
            enrollment_id=enrollment_id,
            session_mode=session_mode,
            host_namespace=host_namespace,
            client_identity_key=client_identity_key,
        )
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc


def compute_pending_enroll_claim_sha256(
    *,
    enrollment_id: str,
    request_id: str,
    bridge_instance_id: str,
    session_mode: str,
    identity_key_sha256: str | None,
    enroll_claim_secret_body: str,
) -> str:
    """6-dimensional SHA-256 binding unacknowledged first-enroll proof independent of active lease state."""
    try:
        return compute_pending_enroll_claim_sha256_canonical(
            enrollment_id=enrollment_id,
            request_id=request_id,
            bridge_instance_id=bridge_instance_id,
            session_mode=session_mode,
            identity_key_sha256=identity_key_sha256,
            enroll_claim_secret_body=enroll_claim_secret_body,
        )
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc


def require_prompt_text(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValidationError(f"{field_name} must be a string.")
    if "\x00" in value or len(value) > 16384:
        raise ValidationError(
            f"{field_name} must not contain NUL bytes or exceed 16384 characters."
        )
    _reject_surrogates(value, field_name=field_name)
    return value


def require_http_url(value: Any, *, field_name: str) -> str:
    cleaned = require_identity(value, field_name=field_name, max_length=512)
    if not (cleaned.startswith("http://") or cleaned.startswith("https://")):
        raise ValidationError(f"{field_name} must start with http:// or https://.")
    return cleaned


def format_entity_id(raw_id: int, *, entity_kind: str) -> str:
    """Format an internal positive 64-bit integer ID into its canonical typed-prefix wire string."""
    prefix = ENTITY_ID_PREFIXES.get(entity_kind)
    if prefix is None:
        raise ValidationError(f"Unknown entity_kind '{entity_kind}'.")
    validated = require_positive_int(raw_id, field_name=f"{entity_kind}_id")
    return f"{prefix}{validated}"


def parse_entity_id(raw: Any, *, entity_kind: str) -> int:
    """Strictly parse a typed-prefix wire ID (`msg_...`, `cht_...`, etc.) into its positive 64-bit integer."""
    prefix = ENTITY_ID_PREFIXES.get(entity_kind)
    if prefix is None:
        raise ValidationError(f"Unknown entity_kind '{entity_kind}'.")
    if not isinstance(raw, str):
        raise ValidationError(
            f"{entity_kind} id must be a string with prefix '{prefix}'."
        )
    text = raw.strip()
    if not text.startswith(prefix):
        raise ValidationError(
            f"{entity_kind} id '{raw}' must start with prefix '{prefix}'."
        )
    body = text[len(prefix) :]
    if not body or not body.isdigit() or body.startswith("0"):
        raise ValidationError(
            f"{entity_kind} id '{raw}' has an invalid numeric suffix after '{prefix}'."
        )
    return require_positive_int(int(body), field_name=f"{entity_kind}_id")


def parse_optional_after_id(raw: Any, *, entity_kind: str) -> int:
    """Parse an optional typed-prefix cursor ID (`None` -> `0`)."""
    if raw is None:
        return 0
    return parse_entity_id(raw, entity_kind=entity_kind)
