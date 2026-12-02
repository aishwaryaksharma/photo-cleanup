"""Small helpers shared across the tool."""

from __future__ import annotations

import os
from pathlib import Path


def normalize_path(path: str | os.PathLike[str]) -> str:
    return os.path.abspath(os.fspath(path))


def is_within(child: str | os.PathLike[str], parent: str | os.PathLike[str]) -> bool:
    """True when child is the parent directory or a path inside it."""
    child_path = Path(child).resolve()
    parent_path = Path(parent).resolve()
    try:
        child_path.relative_to(parent_path)
    except ValueError:
        return False
    return True


def format_bytes(size: int | None) -> str:
    if size is None:
        return "unknown size"
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def hamming_hex(left: str | None, right: str | None) -> int | None:
    if not left or not right:
        return None
    return (int(left, 16) ^ int(right, 16)).bit_count()


def file_uri(path: str) -> str | None:
    try:
        return Path(os.path.abspath(path)).as_uri()
    except (OSError, ValueError):
        return None


def launcher_name() -> str:
    return "py -3" if os.name == "nt" else "python3"


def filesystem_path(path: str) -> str:
    """Path for opening files. On Windows this uses the long-path prefix."""
    if os.name != "nt":
        return path
    if path.startswith("\\\\?\\"):
        return path
    absolute = os.path.abspath(path)
    if absolute.startswith("\\\\"):
        return "\\\\?\\UNC\\" + absolute[2:]
    return "\\\\?\\" + absolute


def logical_path(path: str) -> str:
    """Drop the Windows long-path prefix so stored paths stay readable."""
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\"):
        return path[4:]
    return path
