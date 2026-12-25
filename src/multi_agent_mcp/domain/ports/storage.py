"""Per-attachment isolated physical Blob storage port."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable


@dataclass(frozen=True)
class BlobWriteResult:
    blob_locator: str
    content_sha256: str
    byte_size: int
    created: bool


@runtime_checkable
class BlobStorePort(Protocol):
    def write_for_attachment(
        self, *, attachment_id: int, data: bytes
    ) -> BlobWriteResult: ...

    def read_verified(self, *, blob_locator: str, expected_sha256: str) -> bytes: ...

    def delete(self, blob_locator: str) -> None: ...
