"""SQLite catalog of the photo library.

The grouping step does the threshold search in Python and writes a cluster id
back here. After that, ordinary SQL returns each group. A self-join of every
photo against every other photo is about 15 billion comparisons at this size,
which is the wrong place to do the work.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import Any

from photo_cleanup.models import Decision, ImageRecord

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS images (
    id INTEGER PRIMARY KEY,
    path TEXT NOT NULL UNIQUE,
    file_size INTEGER,
    mtime REAL,
    width INTEGER,
    height INTEGER,
    sha256 TEXT,
    phash TEXT,
    captured_at REAL,
    sharpness REAL,
    error TEXT,
    present INTEGER NOT NULL DEFAULT 1,
    cluster_id INTEGER
);

CREATE TABLE IF NOT EXISTS decisions (
    image_id INTEGER PRIMARY KEY REFERENCES images(id) ON DELETE CASCADE,
    cluster_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    reason TEXT NOT NULL,
    keeper_id INTEGER NOT NULL,
    hamming INTEGER,
    applied_at REAL,
    quarantine_path TEXT
);

CREATE TABLE IF NOT EXISTS flagged_files (
    path TEXT PRIMARY KEY,
    extension TEXT,
    file_size INTEGER,
    kind TEXT NOT NULL DEFAULT 'other'
);

CREATE INDEX IF NOT EXISTS idx_images_cluster ON images(cluster_id);
CREATE INDEX IF NOT EXISTS idx_images_sha ON images(sha256);
CREATE INDEX IF NOT EXISTS idx_decisions_reason ON decisions(reason);
"""


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA temp_store=MEMORY")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(flagged_files)")}
    if "kind" not in columns:
        conn.execute("ALTER TABLE flagged_files ADD COLUMN kind TEXT NOT NULL DEFAULT 'other'")


@contextmanager
def open_db(db_path: str) -> Iterator[sqlite3.Connection]:
    conn = connect(db_path)
    try:
        init_db(conn)
        yield conn
    except Exception:
        conn.rollback()
        raise
    else:
        conn.commit()
    finally:
        conn.close()


def set_meta(conn: sqlite3.Connection, key: str, value: object) -> None:
    conn.execute(
        """
        INSERT INTO meta(key, value) VALUES(?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (key, str(value)),
    )


def get_meta(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    if row is None:
        return default
    return str(row["value"])


def replace_flagged(
    conn: sqlite3.Connection,
    rows: Iterable[tuple[str, str, int | None, str]],
) -> None:
    """Replace the non-image and video lists from the latest walk of the library."""
    conn.execute("DELETE FROM flagged_files")
    conn.executemany(
        "INSERT INTO flagged_files(path, extension, file_size, kind) VALUES (?, ?, ?, ?)",
        rows,
    )


def load_existing(conn: sqlite3.Connection) -> dict[str, tuple[Any, ...]]:
    rows = conn.execute(
        "SELECT path, file_size, mtime, sha256, phash, error FROM images"
    )
    return {
        row["path"]: (
            row["file_size"],
            row["mtime"],
            row["sha256"],
            row["phash"],
            row["error"],
        )
        for row in rows
    }


def mark_presence(conn: sqlite3.Connection, seen_paths: Iterable[str], *, full_scan: bool) -> int:
    """Mark files from this walk present. Return how many previously present files disappeared."""
    conn.execute("CREATE TEMP TABLE seen_paths (path TEXT PRIMARY KEY)")
    chunk: list[tuple[str]] = []
    for path in seen_paths:
        chunk.append((path,))
        if len(chunk) >= 1000:
            conn.executemany("INSERT OR IGNORE INTO seen_paths(path) VALUES (?)", chunk)
            chunk.clear()
    if chunk:
        conn.executemany("INSERT OR IGNORE INTO seen_paths(path) VALUES (?)", chunk)
    conn.execute(
        """
        UPDATE images SET present = 1
        WHERE path IN (SELECT path FROM seen_paths)
        """
    )
    removed = 0
    if full_scan:
        cursor = conn.execute(
            """
            UPDATE images SET present = 0
            WHERE present = 1
              AND path NOT IN (SELECT path FROM seen_paths)
            """
        )
        removed = int(cursor.rowcount)
    conn.execute("DROP TABLE seen_paths")
    return removed


def invalidate_paths(conn: sqlite3.Connection, paths: Iterable[str]) -> None:
    chunk: list[tuple[str]] = []
    for path in paths:
        chunk.append((path,))
        if len(chunk) >= 500:
            _invalidate_chunk(conn, chunk)
            chunk.clear()
    if chunk:
        _invalidate_chunk(conn, chunk)


def _invalidate_chunk(conn: sqlite3.Connection, chunk: list[tuple[str]]) -> None:
    conn.executemany(
        """
        UPDATE images SET
            sha256 = NULL,
            phash = NULL,
            width = NULL,
            height = NULL,
            captured_at = NULL,
            sharpness = NULL,
            error = NULL,
            cluster_id = NULL,
            present = 1
        WHERE path = ?
        """,
        chunk,
    )
    conn.executemany(
        """
        DELETE FROM decisions
        WHERE applied_at IS NULL
          AND image_id = (SELECT id FROM images WHERE path = ?)
        """,
        chunk,
    )


def upsert_fingerprint(conn: sqlite3.Connection, row: dict[str, Any]) -> None:
    conn.execute(
        """
        INSERT INTO images (
            path, file_size, mtime, width, height, sha256, phash,
            captured_at, sharpness, error, present, cluster_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL)
        ON CONFLICT(path) DO UPDATE SET
            file_size = excluded.file_size,
            mtime = excluded.mtime,
            width = excluded.width,
            height = excluded.height,
            sha256 = excluded.sha256,
            phash = excluded.phash,
            captured_at = excluded.captured_at,
            sharpness = excluded.sharpness,
            error = excluded.error,
            present = 1,
            cluster_id = NULL
        """,
        (
            row["path"],
            row["file_size"],
            row["mtime"],
            row["width"],
            row["height"],
            row["sha256"],
            row["phash"],
            row["captured_at"],
            row["sharpness"],
            row["error"],
        ),
    )


def load_records(conn: sqlite3.Connection) -> list[ImageRecord]:
    rows = conn.execute(
        """
        SELECT id, path, file_size, mtime, width, height, sha256, phash,
               captured_at, sharpness, error
        FROM images
        WHERE present = 1
          AND (sha256 IS NOT NULL OR phash IS NOT NULL)
        ORDER BY id
        """
    )
    return [
        ImageRecord(
            id=row["id"],
            path=row["path"],
            file_size=row["file_size"],
            mtime=row["mtime"],
            width=row["width"],
            height=row["height"],
            sha256=row["sha256"],
            phash=row["phash"],
            captured_at=row["captured_at"],
            sharpness=row["sharpness"],
            error=row["error"],
        )
        for row in rows
    ]


def replace_cluster_ids(conn: sqlite3.Connection, cluster_of: dict[int, int]) -> None:
    conn.execute("UPDATE images SET cluster_id = NULL WHERE present = 1")
    conn.executemany(
        "UPDATE images SET cluster_id = ? WHERE id = ?",
        ((cluster_id, image_id) for image_id, cluster_id in cluster_of.items()),
    )


def replace_decisions(conn: sqlite3.Connection, decisions: Iterable[Decision]) -> None:
    conn.execute("DELETE FROM decisions WHERE applied_at IS NULL")
    conn.executemany(
        """
        INSERT OR IGNORE INTO decisions (
            image_id, cluster_id, action, reason, keeper_id, hamming
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            (
                item.image_id,
                item.cluster_id,
                item.action,
                item.reason,
                item.keeper_id,
                item.hamming,
            )
            for item in decisions
        ),
    )


def load_cluster_map(conn: sqlite3.Connection) -> dict[int, int]:
    rows = conn.execute(
        """
        SELECT id, cluster_id FROM images
        WHERE present = 1 AND cluster_id IS NOT NULL
        """
    )
    return {int(row["id"]): int(row["cluster_id"]) for row in rows}


def count_present(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COUNT(*) AS n FROM images WHERE present = 1").fetchone()
    return int(row["n"])


def count_readable(conn: sqlite3.Connection) -> tuple[int, int, int]:
    """Return (with phash, with exif time, with errors) among present files."""
    row = conn.execute(
        """
        SELECT
            SUM(CASE WHEN phash IS NOT NULL AND error IS NULL THEN 1 ELSE 0 END) AS hashed,
            SUM(CASE WHEN captured_at IS NOT NULL AND error IS NULL THEN 1 ELSE 0 END) AS exif,
            SUM(CASE WHEN error IS NOT NULL THEN 1 ELSE 0 END) AS errors
        FROM images
        WHERE present = 1
        """
    ).fetchone()
    return (int(row["hashed"] or 0), int(row["exif"] or 0), int(row["errors"] or 0))
