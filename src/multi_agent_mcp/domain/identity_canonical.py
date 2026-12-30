"""Pure-stdlib canonical identity normalization & cryptographic binding digests shared identically by Client SDK and Server Domain."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from typing import Any

_HOST_NAMESPACE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_FORBIDDEN_NAME_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp", "Cs"})


def _sha256_utf8(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical_json_sha256(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return _sha256_utf8(raw)


def normalize_identity_token(
    value: Any, *, field_name: str, max_length: int = 128
) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a non-empty string.")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must be a non-empty string.")
    if len(cleaned) > max_length:
        raise ValueError(f"{field_name} exceeds {max_length} characters.")
    if "\x00" in cleaned:
        raise ValueError(f"{field_name} must not contain NUL bytes.")
    for ch in cleaned:
        if 0xD800 <= ord(ch) <= 0xDFFF:
            raise ValueError(f"{field_name} must not contain Unicode surrogates.")
    return cleaned


def normalize_host_namespace(
    value: Any,
    *,
    field_name: str = "host_namespace",
) -> str:
    """Validate lowercase canonical host namespace (`codex`, `claude_code`, `native_sdk`, etc.)."""
    cleaned = normalize_identity_token(value, field_name=field_name, max_length=32)
    if not _HOST_NAMESPACE_RE.match(cleaned):
        raise ValueError(
            f"{field_name} '{cleaned}' must match ^[a-z0-9][a-z0-9_-]{{0,31}}$."
        )
    return cleaned


def normalize_client_identity_key(
    value: Any,
    *,
    field_name: str = "client_identity_key",
    max_length: int = 512,
) -> str:
    """Validate and NFC-normalize canonical single-line client identity key identically on client & server."""
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a non-empty string.")
    normalized = unicodedata.normalize("NFC", value).strip()
    if not normalized:
        raise ValueError(f"{field_name} must be a non-empty string.")
    if len(normalized) > max_length:
        raise ValueError(f"{field_name} exceeds {max_length} characters.")
    if "\x00" in normalized:
        raise ValueError(f"{field_name} must not contain NUL bytes.")
    for ch in normalized:
        if ch in ("\r", "\n", "\t"):
            raise ValueError(
                f"{field_name} must be a single line without CR/LF/TAB characters."
            )
        cat = unicodedata.category(ch)
        if cat in _FORBIDDEN_NAME_CATEGORIES:
            raise ValueError(
                f"{field_name} must not contain control, format/BiDi, or surrogate characters (U+{ord(ch):04X})."
            )
    return normalized


def normalize_native_conversation_id(host: str, value: str) -> str:
    """UUIDs use their canonical spelling. Opaque IDs retain byte case."""
    import uuid

    if host in {
        "codex",
        "claude_code",
        "antigravity_cli",
        "grok_build",
    } or host.startswith("remote_"):
        try:
            return str(uuid.UUID(value))
        except ValueError:
            return value
    return value


def compute_enrollment_identity_key_sha256_canonical(
    *,
    enrollment_id: str,
    session_mode: str,
    host_namespace: str,
    client_identity_key: str,
) -> str:
    """Authoritative SHA-256 binding key scoped strictly to (enrollment_id, mode, host_namespace, client_identity_key)."""
    enr_clean = normalize_identity_token(
        enrollment_id, field_name="enrollment_id", max_length=64
    )
    mode_clean = normalize_identity_token(
        session_mode, field_name="session_mode", max_length=32
    )
    ns_clean = normalize_host_namespace(host_namespace)
    key_clean = normalize_client_identity_key(client_identity_key)
    if mode_clean == "conversation":
        key_clean = normalize_native_conversation_id(ns_clean, key_clean)
    material = f"mam_id_v1\x00{enr_clean}\x00{mode_clean}\x00{ns_clean}\x00{key_clean}"
    return _sha256_utf8(material)


def compute_pending_enroll_claim_sha256_canonical(
    *,
    enrollment_id: str,
    request_id: str,
    bridge_instance_id: str,
    session_mode: str,
    identity_key_sha256: str | None,
    enroll_claim_secret_body: str,
) -> str:
    """6-dimensional domain-separated SHA-256 binding unacknowledged first-enroll recovery independent of active lease fields."""
    enr_clean = normalize_identity_token(
        enrollment_id, field_name="enrollment_id", max_length=64
    )
    req_clean = normalize_identity_token(
        request_id, field_name="request_id", max_length=128
    )
    brg_clean = normalize_identity_token(
        bridge_instance_id, field_name="bridge_instance_id", max_length=128
    )
    mode_clean = normalize_identity_token(
        session_mode, field_name="session_mode", max_length=32
    )
    sec_clean = normalize_identity_token(
        enroll_claim_secret_body, field_name="enroll_claim_secret", max_length=256
    )
    return _canonical_json_sha256(
        {
            "bridge_instance_id": brg_clean,
            "enrollment_id": enr_clean,
            "identity_key_sha256": identity_key_sha256,
            "request_id": req_clean,
            "secret_sha256": _sha256_utf8(sec_clean),
            "session_mode": mode_clean,
            "v": 2,
        }
    )
