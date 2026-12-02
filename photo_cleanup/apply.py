"""Move duplicate photos into a Delete folder, and move them back."""

from __future__ import annotations

import csv
import os
import shutil
import time
from collections import Counter

from photo_cleanup.constants import REVIEW_REASONS, TRUSTED_REASONS
from photo_cleanup.db import connect, get_meta, init_db, open_db
from photo_cleanup.util import filesystem_path, format_bytes, is_within, normalize_path

MANIFEST_NAME = "_photoclean_manifest.csv"


class SafetyError(ValueError):
    """Raised when a move would put the Delete folder inside the library."""


def default_delete_dir(library_root: str) -> str:
    """A folder named Delete next to the photo library."""
    normalized = os.path.normpath(library_root)
    parent = os.path.dirname(normalized) or normalized
    return os.path.join(parent, "Delete")


def default_quarantine(library_root: str) -> str:
    return default_delete_dir(library_root)


def reasons_for(include: str) -> tuple[str, ...]:
    if include == "trusted":
        return TRUSTED_REASONS
    if include == "review":
        return REVIEW_REASONS
    if include == "all":
        return TRUSTED_REASONS + REVIEW_REASONS
    raise ValueError("include must be trusted, review, or all")


def apply_moves(
    db_path: str,
    *,
    delete_dir: str | None = None,
    quarantine: str | None = None,
    include: str,
    yes: bool = False,
) -> dict[str, int]:
    with open_db(db_path) as conn:
        library = get_meta(conn, "library_root")
        if not library:
            raise SafetyError("No library is indexed yet. Run the scan before moving files.")
        if get_meta(conn, "groups_stale") == "1":
            raise SafetyError(
                "Photos were added, changed, or removed after the last grouping. "
                "Run cluster again before moving files."
            )
        chosen = delete_dir if delete_dir is not None else quarantine
        destination = normalize_path(chosen or default_delete_dir(library))
        if is_within(destination, library):
            raise SafetyError(
                f"The Delete folder {destination} is inside the library {library}. "
                "Choose a folder next to the library so a later scan does not pick the files up again."
            )
        selected = reasons_for(include)
        placeholders = ",".join("?" for _ in selected)
        rows = list(
            conn.execute(
                f"""
                SELECT d.image_id, d.reason, d.hamming, i.path, i.file_size, k.path AS keeper_path
                FROM decisions d
                JOIN images i ON i.id = d.image_id
                LEFT JOIN images k ON k.id = d.keeper_id
                WHERE d.action = 'quarantine'
                  AND d.applied_at IS NULL
                  AND i.present = 1
                  AND d.reason IN ({placeholders})
                ORDER BY i.path
                """,
                selected,
            )
        )

    file_count = len(rows)
    total_bytes = sum(int(row["file_size"] or 0) for row in rows)
    breakdown = Counter(row["reason"] for row in rows)
    print(f"Total photos to move: {file_count:,} ({format_bytes(total_bytes)})", flush=True)
    print(f"Destination folder: {destination}", flush=True)
    for reason, count in sorted(breakdown.items()):
        print(f"  {reason}: {count:,}", flush=True)
    if file_count == 0:
        print("No photos to move.", flush=True)
        return {"moved": 0, "missing": 0, "failed": 0}
    if not yes and not confirm_move(file_count, destination, breakdown):
        return {"moved": 0, "missing": 0, "failed": 0}

    os.makedirs(filesystem_path(destination), exist_ok=True)
    manifest = os.path.join(destination, MANIFEST_NAME)
    moved = 0
    missing = 0
    failed = 0
    new_manifest = not os.path.exists(manifest)
    conn = connect(db_path)
    init_db(conn)
    try:
        with open(manifest, "a", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            if new_manifest:
                writer.writerow(
                    [
                        "original_path",
                        "quarantine_path",
                        "reason",
                        "hamming",
                        "keeper_path",
                        "moved_at",
                    ]
                )
            for row in rows:
                source = row["path"]
                keeper_path = row["keeper_path"] or ""
                if keeper_path and os.path.normcase(source) == os.path.normcase(keeper_path):
                    failed += 1
                    print(f"Refusing to move the photo chosen to keep: {source}", flush=True)
                    continue
                if not os.path.isfile(filesystem_path(source)):
                    missing += 1
                    continue
                target = _destination_for(library, destination, source)
                try:
                    os.makedirs(filesystem_path(os.path.dirname(target)), exist_ok=True)
                    shutil.move(filesystem_path(source), filesystem_path(target))
                except OSError as exc:
                    failed += 1
                    print(f"Could not move {source}: {exc}", flush=True)
                    continue
                moved_at = time.time()
                writer.writerow(
                    [source, target, row["reason"], row["hamming"], keeper_path, f"{moved_at:.0f}"]
                )
                handle.flush()
                conn.execute(
                    """
                    UPDATE decisions
                    SET applied_at = ?, quarantine_path = ?
                    WHERE image_id = ?
                    """,
                    (moved_at, target, row["image_id"]),
                )
                conn.execute(
                    "UPDATE images SET present = 0 WHERE id = ?",
                    (row["image_id"],),
                )
                conn.commit()
                moved += 1
    finally:
        conn.close()
    print(f"Moved {moved:,} photos into {destination}. Missing {missing:,}. Failed {failed:,}.", flush=True)
    print("Nothing was permanently deleted.", flush=True)
    print(f"Manifest: {manifest}", flush=True)
    return {"moved": moved, "missing": missing, "failed": failed}


def restore_moves(db_path: str, *, include: str, yes: bool) -> dict[str, int]:
    selected = reasons_for(include)
    placeholders = ",".join("?" for _ in selected)
    with open_db(db_path) as conn:
        rows = list(
            conn.execute(
                f"""
                SELECT d.image_id, d.reason, d.quarantine_path, i.path
                FROM decisions d
                JOIN images i ON i.id = d.image_id
                WHERE d.applied_at IS NOT NULL
                  AND d.quarantine_path IS NOT NULL
                  AND d.reason IN ({placeholders})
                ORDER BY i.path
                """,
                selected,
            )
        )
    print(f"{len(rows):,} photos can be moved back from the Delete folder.", flush=True)
    if not rows:
        return {"restored": 0, "missing": 0, "blocked": 0, "failed": 0}
    if not yes and not confirm_move(len(rows), "their original folders", Counter(row["reason"] for row in rows), restoring=True):
        return {"restored": 0, "missing": 0, "blocked": 0, "failed": 0}

    restored = 0
    missing = 0
    blocked = 0
    failed = 0
    conn = connect(db_path)
    init_db(conn)
    try:
        for row in rows:
            source = row["quarantine_path"]
            target = row["path"]
            if not source or not os.path.isfile(filesystem_path(source)):
                missing += 1
                continue
            if os.path.exists(filesystem_path(target)):
                blocked += 1
                print(f"Left in the Delete folder because the original path is occupied: {target}", flush=True)
                continue
            try:
                os.makedirs(filesystem_path(os.path.dirname(target)), exist_ok=True)
                shutil.move(filesystem_path(source), filesystem_path(target))
            except OSError as exc:
                failed += 1
                print(f"Could not restore {source}: {exc}", flush=True)
                continue
            conn.execute(
                """
                UPDATE decisions
                SET applied_at = NULL, quarantine_path = NULL
                WHERE image_id = ?
                """,
                (row["image_id"],),
            )
            conn.execute("UPDATE images SET present = 1 WHERE id = ?", (row["image_id"],))
            conn.commit()
            restored += 1
    finally:
        conn.close()
    print(
        f"Restored {restored:,}. Missing {missing:,}. Blocked {blocked:,}. Failed {failed:,}.",
        flush=True,
    )
    return {"restored": restored, "missing": missing, "blocked": blocked, "failed": failed}


def confirm_move(
    count: int,
    destination: str,
    breakdown: Counter[str] | list[tuple[str, int]],
    *,
    restoring: bool = False,
) -> bool:
    """Show the total and wait until the user types YES."""
    action = "moved back to their original folders" if restoring else f"moved to {destination}"
    print(flush=True)
    print(f"{count:,} photos will be {action}.", flush=True)
    print("This does not permanently delete them.", flush=True)
    items = breakdown.items() if isinstance(breakdown, Counter) else breakdown
    for reason, reason_count in items:
        print(f"  {reason}: {reason_count:,}", flush=True)
    try:
        answer = input(f"Type YES to move these {count:,} photos: ")
    except EOFError:
        print(flush=True)
        print("No confirmation received. No files were moved.", flush=True)
        return False
    if answer.strip() != "YES":
        print("Confirmation was not YES. No files were moved.", flush=True)
        return False
    return True


def _destination_for(library: str, quarantine: str, source: str) -> str:
    try:
        relative = os.path.relpath(source, library)
    except ValueError:
        relative = os.path.basename(source)
    if relative.startswith("..") or os.path.isabs(relative):
        relative = os.path.basename(source)
    target = os.path.join(quarantine, relative)
    return _unique_path(target)


def _unique_path(path: str) -> str:
    if not os.path.exists(filesystem_path(path)):
        return path
    base, ext = os.path.splitext(path)
    number = 1
    while True:
        candidate = f"{base}__dup{number}{ext}"
        if not os.path.exists(filesystem_path(candidate)):
            return candidate
        number += 1
