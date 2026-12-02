"""Command line for the local photo cleanup tool."""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys

from photo_cleanup import __version__
from photo_cleanup.apply import SafetyError, apply_moves, default_delete_dir, restore_moves
from photo_cleanup.constants import (
    DEFAULT_GLOBAL_THRESHOLD,
    DEFAULT_MAX_NEIGHBORS,
    DEFAULT_MAX_SHARED_TIMESTAMP,
    DEFAULT_NEAR_THRESHOLD,
    DEFAULT_TIME_WINDOW,
    DEFAULT_TRUST_DISTANCE,
    GLOBAL_THRESHOLD_LIMIT,
    NEAR_THRESHOLD_LIMIT,
)
from photo_cleanup.db import connect, get_meta, init_db, open_db
from photo_cleanup.index import fingerprint_file, index_library
from photo_cleanup.pipeline import regroup, replan
from photo_cleanup.report import default_report_dir, write_report
from photo_cleanup.util import format_bytes, hamming_hex, launcher_name, normalize_path

EPILOG = """
examples:
  py -3 -m photo_cleanup run D:\\Photos
  py -3 -m photo_cleanup run D:\\Photos --limit 2000
  py -3 -m photo_cleanup apply --include trusted
  py -3 -m photo_cleanup apply --include review
  py -3 -m photo_cleanup restore

Nested folders are scanned. Videos are listed in videos.csv. Other files are listed in non_images.csv. Both stay in place.
apply moves photos into a folder named Delete after you type YES.
Nothing is permanently deleted.
""".strip()


def main(argv: list[str] | None = None) -> int:
    if sys.version_info < (3, 10):
        print("Python 3.10 or newer is required.", file=sys.stderr)
        return 2
    parser = _parser()
    args = parser.parse_args(argv)
    if getattr(args, "command", None) is None:
        parser.print_help()
        return 0
    try:
        _validate(args)
        if args.command == "run":
            return _cmd_run(args)
        if args.command == "index":
            return _cmd_index(args)
        if args.command == "cluster":
            return _cmd_cluster(args)
        if args.command == "plan":
            return _cmd_plan(args)
        if args.command == "report":
            return _cmd_report(args)
        if args.command == "apply":
            return _cmd_apply(args)
        if args.command == "restore":
            return _cmd_restore(args)
        if args.command == "similar":
            return _cmd_similar(args)
        if args.command == "query":
            return _cmd_query(args)
        if args.command == "stats":
            return _cmd_stats(args)
    except (ValueError, SafetyError, sqlite3.Error, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nStopped. Run the same command again to resume indexing.", file=sys.stderr)
        return 130
    parser.print_help()
    return 2


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="photo_cleanup",
        description=(
            "Group exact copies, lower-resolution copies, and near-duplicate "
            f"photos in a local folder. Version {__version__}."
        ),
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command")

    run = sub.add_parser("run", help="Scan, group, and write the review report")
    _add_db(run)
    run.add_argument("library", help="Folder of photos")
    _add_index_flags(run)
    _add_group_flags(run)
    run.add_argument("--report-dir", help="Where to write index.html and decisions.csv")
    run.add_argument("--no-thumbs", action="store_true", help="Skip review thumbnail files")

    index = sub.add_parser("index", help="Scan the folder and fingerprint new or changed photos")
    _add_db(index)
    index.add_argument("library", help="Folder of photos")
    _add_index_flags(index)

    cluster = sub.add_parser("cluster", help="Group fingerprints already stored in the database")
    _add_db(cluster)
    _add_group_flags(cluster)

    plan = sub.add_parser("plan", help="Rebuild keep/remove labels from existing groups")
    _add_db(plan)
    plan.add_argument("--trust-distance", type=int, default=DEFAULT_TRUST_DISTANCE)

    report = sub.add_parser("report", help="Write decisions.csv and the HTML review")
    _add_db(report)
    report.add_argument("--report-dir")
    report.add_argument("--no-thumbs", action="store_true")

    apply = sub.add_parser("apply", help="Move duplicate photos into a folder named Delete")
    _add_db(apply)
    apply.add_argument(
        "--delete-dir",
        help="Folder that receives moved photos. Default: a folder named Delete next to the library",
    )
    apply.add_argument("--quarantine", help=argparse.SUPPRESS)
    apply.add_argument("--include", choices=("trusted", "review", "all"), default="trusted")

    restore = sub.add_parser("restore", help="Move photos back from the Delete folder")
    _add_db(restore)
    restore.add_argument("--include", choices=("trusted", "review", "all"), default="all")

    similar = sub.add_parser("similar", help="List photos within a fingerprint distance of one image")
    _add_db(similar)
    similar.add_argument("--image", required=True, help="Path of the photo to compare")
    similar.add_argument("--threshold", type=int, default=DEFAULT_NEAR_THRESHOLD)
    similar.add_argument("--limit", type=int, default=40)

    query = sub.add_parser("query", help="Run one read-only SQL statement against the catalog")
    _add_db(query)
    query.add_argument("sql")
    query.add_argument("--limit", type=int, default=50)

    stats = sub.add_parser("stats", help="Print catalog counts")
    _add_db(stats)
    return parser


def _add_db(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--db", default="photoclean.sqlite", help="SQLite catalog. Default: ./photoclean.sqlite")


def _add_index_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--workers", type=int, default=min(4, os.cpu_count() or 1))
    parser.add_argument("--limit", type=int, help="Fingerprint at most this many photos, for a trial run")
    parser.add_argument(
        "--retry-errors",
        action="store_true",
        help="Open files that failed last time (use after installing pillow-heif)",
    )


def _add_group_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--global-threshold", type=int, default=DEFAULT_GLOBAL_THRESHOLD)
    parser.add_argument("--near-threshold", type=int, default=DEFAULT_NEAR_THRESHOLD)
    parser.add_argument("--time-window", type=int, default=DEFAULT_TIME_WINDOW)
    parser.add_argument("--trust-distance", type=int, default=DEFAULT_TRUST_DISTANCE)
    parser.add_argument(
        "--use-mtime",
        action="store_true",
        help="Also group by file modified time when EXIF capture time is missing",
    )
    parser.add_argument("--max-neighbors", type=int, default=DEFAULT_MAX_NEIGHBORS)
    parser.add_argument("--max-shared-timestamp", type=int, default=DEFAULT_MAX_SHARED_TIMESTAMP)


def _validate(args: argparse.Namespace) -> None:
    for name, limit in (
        ("global_threshold", GLOBAL_THRESHOLD_LIMIT),
        ("near_threshold", NEAR_THRESHOLD_LIMIT),
        ("trust_distance", 64),
        ("threshold", 64),
    ):
        if hasattr(args, name):
            value = getattr(args, name)
            if value is not None and not 0 <= value <= limit:
                raise ValueError(f"{name.replace('_', '-')} must be between 0 and {limit}.")
    if hasattr(args, "time_window") and args.time_window < 0:
        raise ValueError("time-window must be 0 or greater.")
    if hasattr(args, "workers") and args.workers < 1:
        raise ValueError("workers must be at least 1.")
    if args.command in {"index", "run"} and getattr(args, "limit", None) is not None and args.limit < 1:
        raise ValueError("limit must be at least 1.")
    if args.command == "query" and args.limit < 0:
        raise ValueError("limit must be 0 or greater.")


def _cmd_run(args: argparse.Namespace) -> int:
    _cmd_index(args)
    _cmd_cluster(args)
    paths = write_report(args.db, args.report_dir, thumbs=not args.no_thumbs)
    _print_next_steps(args.db, paths)
    return 0


def _cmd_index(args: argparse.Namespace) -> int:
    index_library(
        args.library,
        args.db,
        workers=args.workers,
        limit=args.limit,
        retry_errors=args.retry_errors,
    )
    return 0


def _cmd_cluster(args: argparse.Namespace) -> int:
    regroup(
        args.db,
        global_threshold=args.global_threshold,
        near_threshold=args.near_threshold,
        time_window=args.time_window,
        use_mtime=args.use_mtime,
        max_neighbors=args.max_neighbors,
        max_shared_timestamp=args.max_shared_timestamp,
        trust_distance=args.trust_distance,
    )
    _maybe_warn_exif(args)
    return 0


def _cmd_plan(args: argparse.Namespace) -> int:
    replan(args.db, trust_distance=args.trust_distance)
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    paths = write_report(args.db, args.report_dir, thumbs=not args.no_thumbs)
    print(f"Report: {paths['html']}")
    print(f"Audit:  {paths['csv']}")
    print(f"Non-image files: {paths['flagged']}")
    print(f"Video files: {paths['videos']}")
    return 0


def _cmd_apply(args: argparse.Namespace) -> int:
    delete_dir = args.delete_dir or args.quarantine
    apply_moves(args.db, delete_dir=delete_dir, include=args.include, yes=False)
    return 0


def _cmd_restore(args: argparse.Namespace) -> int:
    restore_moves(args.db, include=args.include, yes=False)
    return 0


def _cmd_similar(args: argparse.Namespace) -> int:
    target = normalize_path(args.image)
    with open_db(args.db) as conn:
        row = conn.execute(
            "SELECT id, path, phash, error FROM images WHERE path = ?",
            (target,),
        ).fetchone()
        others = list(
            conn.execute(
                """
                SELECT id, path, width, height, file_size, phash
                FROM images
                WHERE present = 1 AND phash IS NOT NULL AND error IS NULL
                """
            )
        )
    if row and row["phash"] and not row["error"]:
        digest = row["phash"]
        target_id = row["id"]
    elif os.path.isfile(target):
        finger = fingerprint_file(target)
        if not finger["phash"]:
            raise ValueError(finger["error"] or "Could not fingerprint that image.")
        digest = finger["phash"]
        target_id = None
        print("That file is not in the catalog. Compared a one-off fingerprint against the database.")
    else:
        raise ValueError(f"Image is not in the catalog and was not found on disk: {target}")

    matches = []
    for other in others:
        if target_id is not None and other["id"] == target_id:
            continue
        if os.path.normcase(other["path"]) == os.path.normcase(target):
            continue
        distance = hamming_hex(digest, other["phash"])
        if distance is not None and distance <= args.threshold:
            matches.append((distance, other))
    matches.sort(key=lambda item: (item[0], -(item[1]["file_size"] or 0)))
    print(f"{len(matches)} photos within distance {args.threshold}.")
    for distance, other in matches[: args.limit]:
        dims = f"{other['width']}x{other['height']}" if other["width"] else "?"
        print(f"{distance:3}  {dims:>11}  {format_bytes(other['file_size']):>10}  {other['path']}")
    if len(matches) > args.limit:
        print(f"Showing {args.limit} of {len(matches)}. Raise --limit to see the rest.")
    return 0


def _cmd_query(args: argparse.Namespace) -> int:
    if not os.path.exists(args.db):
        raise ValueError(f"Database does not exist yet: {args.db}")
    conn = connect(args.db)
    try:
        conn.execute("PRAGMA query_only = ON")
        cursor = conn.execute(args.sql)
        columns = [item[0] for item in cursor.description or []]
        if columns:
            print("\t".join(columns))
        shown = 0
        for row in cursor:
            print("\t".join("" if value is None else str(value) for value in row))
            shown += 1
            if args.limit and shown >= args.limit:
                print(f"Stopped after {args.limit} rows. Pass --limit 0 to print all.")
                break
    finally:
        conn.close()
    return 0


def _cmd_stats(args: argparse.Namespace) -> int:
    if not os.path.exists(args.db):
        raise ValueError(f"Database does not exist yet: {args.db}")
    conn = connect(args.db)
    init_db(conn)
    try:
        present, hashed, exif, errors = conn.execute(
            """
            SELECT
                SUM(CASE WHEN present = 1 THEN 1 ELSE 0 END),
                SUM(CASE WHEN present = 1 AND phash IS NOT NULL AND error IS NULL THEN 1 ELSE 0 END),
                SUM(CASE WHEN present = 1 AND captured_at IS NOT NULL THEN 1 ELSE 0 END),
                SUM(CASE WHEN present = 1 AND error IS NOT NULL THEN 1 ELSE 0 END)
            FROM images
            """
        ).fetchone()
        print(f"Library: {get_meta(conn, 'library_root') or '(not set)'}")
        print(f"Present photos: {present or 0:,}")
        print(f"Fingerprinted:  {hashed or 0:,}")
        print(f"With EXIF time: {exif or 0:,}")
        print(f"Read errors:    {errors or 0:,}")
        print("Removal plan:")
        rows = conn.execute(
            """
            SELECT reason, COUNT(*) AS n, COALESCE(SUM(i.file_size), 0) AS bytes
            FROM decisions d
            JOIN images i ON i.id = d.image_id
            WHERE d.action = 'quarantine' AND d.applied_at IS NULL
            GROUP BY reason
            ORDER BY n DESC
            """
        )
        any_rows = False
        for row in rows:
            any_rows = True
            print(f"  {row['reason']}: {row['n']:,} ({format_bytes(row['bytes'])})")
        if not any_rows:
            print("  (none)")
        moved = conn.execute(
            "SELECT COUNT(*) AS n FROM decisions WHERE applied_at IS NOT NULL"
        ).fetchone()
        print(f"Already moved to the Delete folder: {moved['n']:,}")
        other = conn.execute(
            "SELECT COUNT(*) AS n FROM flagged_files WHERE kind != 'video'"
        ).fetchone()
        videos = conn.execute(
            "SELECT COUNT(*) AS n FROM flagged_files WHERE kind = 'video'"
        ).fetchone()
        print(f"Video files listed separately: {videos['n']:,}")
        print(f"Other non-image files flagged: {other['n']:,}")
        kinds = conn.execute(
            """
            SELECT extension, COUNT(*) AS n
            FROM flagged_files
            WHERE kind != 'video'
            GROUP BY extension
            ORDER BY n DESC
            LIMIT 8
            """
        )
        for row in kinds:
            print(f"  {row['extension']}: {row['n']:,}")
    finally:
        conn.close()
    return 0


def _maybe_warn_exif(args: argparse.Namespace) -> None:
    if args.use_mtime:
        return
    with open_db(args.db) as conn:
        row = conn.execute(
            """
            SELECT
                SUM(CASE WHEN phash IS NOT NULL AND error IS NULL THEN 1 ELSE 0 END) AS hashed,
                SUM(CASE WHEN captured_at IS NOT NULL AND error IS NULL THEN 1 ELSE 0 END) AS exif
            FROM images
            WHERE present = 1
            """
        ).fetchone()
    hashed = int(row["hashed"] or 0)
    exif = int(row["exif"] or 0)
    if hashed and exif < hashed * 0.5:
        launch = launcher_name()
        print(
            f"Only {exif / hashed:.0%} of readable photos have an EXIF capture time. "
            "Burst grouping ran on those photos only."
        )
        print(f"If file modified times are trustworthy, rerun: {launch} -m photo_cleanup cluster --use-mtime")


def _print_next_steps(db_path: str, paths: dict[str, str]) -> None:
    with open_db(db_path) as conn:
        library = get_meta(conn, "library_root") or ""
    delete_dir = default_delete_dir(library) if library else "a folder named Delete next to the library"
    launch = launcher_name()
    print()
    print("Nothing was deleted. The originals are still in place.")
    print(f"Review: {paths['html']}")
    print(f"Audit:  {paths['csv']}")
    if paths.get("flagged"):
        print(f"Non-image files: {paths['flagged']}")
    if paths.get("videos"):
        print(f"Video files: {paths['videos']}")
    print()
    print("Trusted groups are exact copies and very close fingerprints. Spot-check the sample")
    print("at the bottom of the report. Near-duplicate groups (bursts, blinks) are the pictures")
    print("on the page. The kept photo is the highest resolution, then the largest file.")
    print()
    print(f"Moving a photo puts it in {delete_dir} and keeps the nested folder path.")
    print("The command shows the total, then waits until you type YES.")
    print(f'  {launch} -m photo_cleanup apply --db "{db_path}" --include trusted')
    print("After the review page looks right, move the near-duplicates too:")
    print(f'  {launch} -m photo_cleanup apply --db "{db_path}" --include review')
    print("Put everything back:")
    print(f'  {launch} -m photo_cleanup restore --db "{db_path}"')
    print()
    print("The Delete folder should be on the same drive as the photos, outside the library.")
    print("A same-drive move is a rename. Delete that folder yourself only after you are sure.")
    print(f"Report folder: {paths['dir'] or default_report_dir(db_path)}")
