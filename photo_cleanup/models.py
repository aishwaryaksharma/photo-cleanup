"""Records the grouping step reads and the decisions it writes."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class ImageRecord:
    id: int
    path: str
    file_size: int | None = None
    mtime: float | None = None
    width: int | None = None
    height: int | None = None
    sha256: str | None = None
    phash: str | None = None
    captured_at: float | None = None
    sharpness: float | None = None
    error: str | None = None

    @property
    def pixels(self) -> int:
        return (self.width or 0) * (self.height or 0)

    @property
    def usable_phash(self) -> str | None:
        # A decode error means the fingerprint may be incomplete. Exact byte
        # matches still use sha256.
        if self.error:
            return None
        return self.phash


@dataclass(frozen=True)
class Decision:
    image_id: int
    cluster_id: int
    action: str
    reason: str
    keeper_id: int
    hamming: int | None
