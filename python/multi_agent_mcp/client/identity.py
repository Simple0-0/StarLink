"""Canonical, local v2 session identity validation. No server or storage imports."""

from __future__ import annotations

import re
import unicodedata
from typing import Any

_HOST_NAMESPACE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_FORBIDDEN_NAME_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp", "Cs"})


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
