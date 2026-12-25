"""Pure-domain diagnostic redaction preventing secrets, Bearer tokens, or raw tracebacks from leaking into SQLite/REST/UI."""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

_BEARER_TOKEN_RE = re.compile(
    r"\b(?:ma[meo]1\.[A-Za-z0-9_-]+\.|ma[rc]1\.)[A-Za-z0-9_-]+"
)
_AUTH_HEADER_RE = re.compile(r"(?i)\b(authorization\s*[:=]\s*bearer\s+)\S+")
_BEARER_RAW_RE = re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{12,}")
_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_MAM_SECRET_ASSIGN_RE = re.compile(r"\b(MAM_SECRET_[A-Za-z0-9_]+\s*=\s*)\S+")
_GENERIC_SECRET_KV_RE = re.compile(
    r"(?i)\b((?:api_?key|secret|password|token|private_?key)['\"]?\s*[:=]\s*['\"]?)([^\s'\",;}{]{6,})"
)


@dataclass(frozen=True)
class SanitizedDiagnostic:
    """Structured, redacted error summary safe for SQLite persistence, REST responses, and browser UI."""

    stage: str
    code: str
    summary: str
    retryable: bool
    diagnostic_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "diagnostic_id": self.diagnostic_id,
            "retryable": self.retryable,
            "stage": self.stage,
            "summary": self.summary,
        }


def redact_secrets(
    raw_text: str,
    *,
    secret_values: Iterable[str] = (),
) -> str:
    """Redact credentials, Bearer tokens, PEM blocks, and registered secret values from diagnostic text."""
    text = str(raw_text or "")
    text = _PEM_BLOCK_RE.sub("[REDACTED_PRIVATE_KEY]", text)
    text = _BEARER_TOKEN_RE.sub("[REDACTED_BEARER_TOKEN]", text)
    text = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", text)
    text = _BEARER_RAW_RE.sub(r"\1[REDACTED]", text)
    text = _MAM_SECRET_ASSIGN_RE.sub(r"\1[REDACTED]", text)
    text = _GENERIC_SECRET_KV_RE.sub(r"\1[REDACTED]", text)
    for secret in secret_values:
        if isinstance(secret, str) and len(secret) >= 4 and secret in text:
            text = text.replace(secret, "[REDACTED_SECRET]")
    return text


def sanitize_diagnostic_text(
    raw_text: str, *, secret_values: Iterable[str] = (), max_length: int = 512
) -> str:
    """Produce a concise error summary. Never use this for authorization evidence."""
    text = redact_secrets(raw_text, secret_values=secret_values)
    # Collapse newlines / control whitespace into single spaces for concise single-line summaries
    collapsed = " ".join(text.replace("\x00", "").split())
    if len(collapsed) > max_length:
        collapsed = collapsed[: max_length - 3] + "..."
    return collapsed or "Execution error."


def sanitize_diagnostic_error(
    raw_message: str,
    *,
    secret_values: Iterable[str] = (),
    stage: str = "delivery",
    code: str = "execution_error",
    retryable: bool = False,
    diagnostic_id: str | None = None,
) -> SanitizedDiagnostic:
    return SanitizedDiagnostic(
        stage=stage,
        code=code,
        summary=sanitize_diagnostic_text(raw_message, secret_values=secret_values),
        retryable=bool(retryable),
        diagnostic_id=diagnostic_id or f"diag_{uuid.uuid4().hex[:12]}",
    )
