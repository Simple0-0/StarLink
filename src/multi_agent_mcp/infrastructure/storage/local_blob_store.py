"""Per-attachment physically isolated local filesystem Blob store."""

from __future__ import annotations

import os
import uuid
from pathlib import Path

from multi_agent_mcp.domain.canonical import require_positive_int, sha256_bytes
from multi_agent_mcp.domain.errors import (
    DomainErrorCode,
    NotFoundError,
    PersistenceError,
    ValidationError,
)
from multi_agent_mcp.domain.ports.storage import BlobWriteResult


class LocalBlobStore:
    """Stores each attachment at its own isolated locator `attachments/<attachment_id>/<sha256>`."""

    def __init__(self, root_dir: Path) -> None:
        self._root = root_dir.resolve()
        self._root.mkdir(parents=True, exist_ok=True)

    def _resolve_locator(self, blob_locator: str) -> Path:
        if (
            not isinstance(blob_locator, str)
            or not blob_locator
            or blob_locator.startswith("/")
            or "\\" in blob_locator
            or ".." in Path(blob_locator).parts
        ):
            raise ValidationError(f"Invalid blob_locator '{blob_locator}'.")
        resolved = (self._root / blob_locator).resolve()
        if self._root not in resolved.parents:
            raise ValidationError(
                f"Blob locator escapes storage root: '{blob_locator}'."
            )
        return resolved

    def write_for_attachment(
        self, *, attachment_id: int, data: bytes
    ) -> BlobWriteResult:
        require_positive_int(attachment_id, field_name="attachment_id")
        if not isinstance(data, bytes):
            raise ValidationError("Blob data must be bytes.")
        digest = sha256_bytes(data)
        locator = f"attachments/{attachment_id}/{digest}"
        target = self._resolve_locator(locator)
        try:
            # One directory per attachment. A colliding allocation cannot overwrite
            # a file belonging to another publishing command.
            target.parent.mkdir(parents=True, exist_ok=False)
        except FileExistsError as exc:
            raise PersistenceError("Attachment already has a blob directory.") from exc
        tmp_path = target.parent / f".tmp-{uuid.uuid4().hex}"
        try:
            tmp_path.write_bytes(data)
            os.replace(tmp_path, target)
        except OSError as exc:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise PersistenceError(f"Failed writing attachment blob: {exc}") from exc
        return BlobWriteResult(
            blob_locator=locator,
            content_sha256=digest,
            byte_size=len(data),
            created=True,
        )

    def read_verified(self, *, blob_locator: str, expected_sha256: str) -> bytes:
        target = self._resolve_locator(blob_locator)
        if not target.is_file():
            raise NotFoundError(
                f"Attachment blob '{blob_locator}' is missing.",
                code=DomainErrorCode.ATTACHMENT_UNAVAILABLE,
            )
        raw = target.read_bytes()
        actual = sha256_bytes(raw)
        if actual != expected_sha256:
            raise PersistenceError(
                f"Attachment blob integrity mismatch for '{blob_locator}'."
            )
        return raw

    def delete(self, blob_locator: str) -> None:
        target = self._resolve_locator(blob_locator)
        if target.exists():
            target.unlink()
        # Clean up empty per-attachment parent directory if empty
        parent = target.parent
        if parent != self._root and parent.is_dir():
            try:
                parent.rmdir()
            except OSError:
                pass
