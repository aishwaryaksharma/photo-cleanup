"""Walk a photo folder and store a byte hash plus a perceptual hash."""

from __future__ import annotations

import hashlib
import os
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import FIRST_COMPLETED, Future, ProcessPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from datetime import datetime
from typing import Any

import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError

from photo_cleanup.constants import (
    FINGERPRINT_STALL_NOTICE_SECONDS,
    FINGERPRINT_TIMEOUT_SECONDS,
    GENERATED_MARKER,
    IMAGE_EXTENSIONS,
    SKIP_DIR_NAMES,
    VIDEO_EXTENSIONS,
)
from photo_cleanup.db import (
    count_readable,
    get_meta,
    invalidate_paths,
    load_existing,
    mark_presence,
    open_db,
    replace_flagged,
    set_meta,
    upsert_fingerprint,
)
from photo_cleanup.util import filesystem_path, logical_path, normalize_path

try:
    from tqdm import tqdm
except ImportError:  # pragma: no cover - tqdm is installed with the requirements
    def tqdm(iterable, **_kwargs):  # type: ignore[no-redef]
        return iterable


_HEIF_READY = False


def ensure_image_libraries() -> None:
    global _HEIF_READY
    if _HEIF_READY:
        return
    # Panoramas can exceed Pillow's default bomb limit. 300 megapixels still
    # rejects a decompression bomb and covers stitched photos.
    Image.MAX_IMAGE_PIXELS = 300_000_000
    try:
        import pillow_heif

        pillow_heif.register_heif_opener()
    except ImportError:
        pass
    _HEIF_READY = True


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(filesystem_path(path), "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def exif_timestamp(image: Image.Image) -> float | None:
    try:
        exif = image.getexif()
    except Exception:
        return None
    if not exif:
        return None
    raw = exif.get(36867) or exif.get(306)
    if not isinstance(raw, str):
        return None
    raw = raw.strip()
    for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            # EXIF has no timezone. Interpreting it as local time keeps
            # differences between photos correct on this machine.
            return datetime.strptime(raw[:19], fmt).timestamp()
        except ValueError:
            continue
    return None


def sharpness_score(image: Image.Image) -> float:
    gray = image.convert("L")
    gray.thumbnail((256, 256), Image.Resampling.BOX)
    values = np.asarray(gray, dtype=np.float32)
    if values.shape[0] < 3 or values.shape[1] < 3:
        return 0.0
    laplacian = (
        values[:-2, 1:-1]
        + values[2:, 1:-1]
        + values[1:-1, :-2]
        + values[1:-1, 2:]
        - 4.0 * values[1:-1, 1:-1]
    )
    return float(laplacian.var())


def fingerprint_file(path: str) -> dict[str, Any]:
    """Hash one photo. Safe to run in a worker process."""
    ensure_image_libraries()
    result: dict[str, Any] = {
        "path": path,
        "file_size": None,
        "mtime": None,
        "width": None,
        "height": None,
        "sha256": None,
        "phash": None,
        "captured_at": None,
        "sharpness": None,
        "error": None,
    }
    try:
        stat = os.stat(filesystem_path(path))
        result["file_size"] = stat.st_size
        result["mtime"] = stat.st_mtime
        if stat.st_size == 0:
            result["error"] = "empty file"
            return result
        result["sha256"] = sha256_file(path)
        with Image.open(filesystem_path(path)) as image:
            captured = exif_timestamp(image)
            try:
                oriented = ImageOps.exif_transpose(image) or image
            except Exception:
                oriented = image
            try:
                import imagehash

                width, height = oriented.size
                perceptual = imagehash.phash(oriented, hash_size=8)
                result["width"] = int(width)
                result["height"] = int(height)
                result["captured_at"] = captured
                result["sharpness"] = sharpness_score(oriented)
                result["phash"] = f"{int(str(perceptual), 16):016x}"
            finally:
                if oriented is not image:
                    oriented.close()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, ValueError) as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"[:500]
    except Exception as exc:  # keep a 125k run going past one bad file
        result["error"] = f"{type(exc).__name__}: {exc}"[:500]
    return result


def _skip_directory(path: str) -> bool:
    name = os.path.basename(path).casefold()
    if name.startswith(".") or name in SKIP_DIR_NAMES:
        return True
    return os.path.isfile(os.path.join(path, GENERATED_MARKER))


def iter_library_files(root: str) -> Iterator[tuple[str, str]]:
    """Walk every nested folder. Yield (path, 'image'), (path, 'video'), or (path, 'other')."""
    walk_root = filesystem_path(root)
    seen_dirs: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(walk_root):
        current = _directory_key(dirpath)
        if current in seen_dirs:
            dirnames[:] = []
            continue
        seen_dirs.add(current)
        kept_dirs: list[str] = []
        for name in sorted(dirnames):
            child = os.path.join(dirpath, name)
            if _skip_directory(child):
                continue
            if _is_reparse_point(child):
                print(f"Skipping linked folder {logical_path(child)}", flush=True)
                continue
            child_key = _directory_key(child)
            if child_key in seen_dirs:
                print(f"Skipping folder already visited {logical_path(child)}", flush=True)
                continue
            kept_dirs.append(name)
        dirnames[:] = kept_dirs
        for name in sorted(filenames):
            if name.startswith(".") or name == GENERATED_MARKER:
                continue
            path = logical_path(os.path.join(dirpath, name))
            yield path, _file_kind(name)


def _file_kind(name: str) -> str:
    extension = os.path.splitext(name)[1].lower()
    if extension in IMAGE_EXTENSIONS:
        return "image"
    if extension in VIDEO_EXTENSIONS:
        return "video"
    return "other"


def _directory_key(path: str) -> str:
    logical = logical_path(path)
    try:
        resolved = os.path.realpath(logical)
    except OSError:
        resolved = os.path.abspath(logical)
    return os.path.normcase(resolved)


def _is_reparse_point(path: str) -> bool:
    """True for symlinks and Windows junctions, which can loop a scan forever."""
    try:
        if os.path.islink(path):
            return True
        if os.name != "nt":
            return False
        stat = os.lstat(path)
    except OSError:
        return False
    return bool(getattr(stat, "st_file_attributes", 0) & 0x400)


def iter_image_paths(root: str) -> Iterator[str]:
    for path, kind in iter_library_files(root):
        if kind == "image":
            yield path


def _unchanged(previous: tuple[Any, ...], size: int, mtime: float) -> bool:
    prev_size, prev_mtime, sha256, phash, error = previous
    if prev_size != size or prev_mtime is None or abs(float(prev_mtime) - mtime) >= 1e-3:
        return False
    if error:
        return False
    return bool(sha256) and bool(phash)


def _same_failed(previous: tuple[Any, ...], size: int, mtime: float) -> bool:
    prev_size, prev_mtime, _sha256, _phash, error = previous
    if not error:
        return False
    if prev_size != size or prev_mtime is None:
        return False
    return abs(float(prev_mtime) - mtime) < 1e-3


def index_library(
    library: str,
    db_path: str,
    *,
    workers: int = 4,
    limit: int | None = None,
    retry_errors: bool = False,
) -> dict[str, int]:
    print(f"Opening catalog {db_path}", flush=True)
    root = normalize_path(library)
    print(f"Checking that the folder exists: {root}", flush=True)
    if not os.path.isdir(root):
        raise ValueError(f"Library folder does not exist: {root}")

    with open_db(db_path) as conn:
        stored_root = get_meta(conn, "library_root")
        if stored_root and os.path.normcase(stored_root) != os.path.normcase(root):
            raise ValueError(
                f"This database already indexes {stored_root}. "
                f"Use a different --db to index {root}."
            )
        set_meta(conn, "library_root", root)
        existing = load_existing(conn)

    seen: list[str] = []
    to_hash: list[str] = []
    flagged: list[tuple[str, str, int | None, str]] = []
    videos: list[tuple[str, str, int | None, str]] = []
    unchanged = 0
    skipped_errors = 0
    fingerprint_limited = False
    scanned = 0
    print(f"Scanning nested folders under {root}", flush=True)
    print(
        "Progress prints every few seconds. Photos, videos, and other files are counted separately.",
        flush=True,
    )
    started = time.monotonic()
    last_report = started
    for path, kind in iter_library_files(root):
        scanned += 1
        if kind == "video":
            videos.append(_flagged_row(path, "video"))
        elif kind == "other":
            flagged.append(_flagged_row(path, "other"))
        elif limit is not None and len(seen) >= limit:
            fingerprint_limited = True
        else:
            seen.append(path)
            try:
                stat = os.stat(filesystem_path(path))
            except OSError:
                to_hash.append(path)
            else:
                previous = existing.get(path)
                if previous and _unchanged(previous, stat.st_size, stat.st_mtime):
                    unchanged += 1
                elif previous and not retry_errors and _same_failed(previous, stat.st_size, stat.st_mtime):
                    skipped_errors += 1
                else:
                    to_hash.append(path)
        now = time.monotonic()
        if scanned == 1 or scanned % 2000 == 0 or now - last_report >= 5:
            print(
                f"  scanned {scanned:,} files "
                f"({len(seen):,} photos, {len(videos):,} videos, {len(flagged):,} other) "
                f"after {now - started:.0f}s",
                flush=True,
            )
            last_report = now
    print(
        f"Scan of folder names finished: {scanned:,} files, "
        f"{len(seen):,} photos, {len(videos):,} videos, {len(flagged):,} other.",
        flush=True,
    )
    if fingerprint_limited:
        print(
            f"Fingerprinting is limited to {limit} photos. "
            "The rest of the tree was still scanned for non-image files.",
            flush=True,
        )

    existing_to_rehash = [path for path in to_hash if path in existing]
    with open_db(db_path) as conn:
        removed = mark_presence(conn, seen, full_scan=limit is None)
        invalidate_paths(conn, existing_to_rehash)
        replace_flagged(conn, [*flagged, *videos])
        if to_hash or removed:
            set_meta(conn, "groups_stale", "1")

    hashed = 0
    errors = 0
    error_kinds: Counter[str] = Counter()
    if to_hash:
        print("Loading image libraries...", flush=True)
        ensure_image_libraries()
        print(
            f"Fingerprinting {len(to_hash):,} photos with {workers} workers. "
            "The first results can take a minute while each worker loads its libraries.",
            flush=True,
        )
        print(
            "If one photo is still open after "
            f"{FINGERPRINT_TIMEOUT_SECONDS:.0f} seconds, its name is printed and the scan moves on.",
            flush=True,
        )
        results = _fingerprint_many(to_hash, workers)
        pending = 0
        with open_db(db_path) as conn:
            for result in tqdm(results, total=len(to_hash), unit="photo", mininterval=0.5, file=sys.stdout):
                upsert_fingerprint(conn, result)
                hashed += 1
                pending += 1
                if result["error"]:
                    errors += 1
                    error_kinds[result["error"].split(":", 1)[0]] += 1
                if hashed == 1 or hashed % 100 == 0:
                    print(f"  fingerprinted {hashed:,} / {len(to_hash):,}", flush=True)
                if pending >= 20:
                    conn.commit()
                    pending = 0
            conn.commit()

    with open_db(db_path) as conn:
        with_hash, with_exif, stored_errors = count_readable(conn)

    print()
    print(f"Photos in this scan: {len(seen):,}")
    print(f"  already fingerprinted: {unchanged:,}")
    print(f"  fingerprinted now:     {hashed:,}")
    print(f"  unreadable, skipped:   {skipped_errors:,}")
    print(f"  unreadable this run:   {errors:,}")
    print(f"Readable photos in the database: {with_hash:,}")
    if with_hash:
        print(f"Photos with EXIF capture time: {with_exif:,} ({with_exif / with_hash:.0%})")
    if stored_errors:
        print(f"Photos stored with a read error: {stored_errors:,}")
        if error_kinds:
            print("  " + ", ".join(f"{name} x{count}" for name, count in error_kinds.most_common(5)))
        print("Install pillow-heif for iPhone HEIC, then rerun with --retry-errors.")
    _print_flagged(flagged, videos)
    return {
        "seen": len(seen),
        "unchanged": unchanged,
        "hashed": hashed,
        "errors": errors,
        "skipped_errors": skipped_errors,
        "with_hash": with_hash,
        "with_exif": with_exif,
        "flagged": len(flagged),
        "videos": len(videos),
    }


def _flagged_row(path: str, kind: str) -> tuple[str, str, int | None, str]:
    extension = os.path.splitext(path)[1].lower() or "(none)"
    try:
        size: int | None = os.stat(filesystem_path(path)).st_size
    except OSError:
        size = None
    return path, extension, size, kind


def _print_flagged(
    flagged: list[tuple[str, str, int | None, str]],
    videos: list[tuple[str, str, int | None, str]],
) -> None:
    print(f"Video files listed separately: {len(videos):,}", flush=True)
    print("  They stay where they are. The report lists them in videos.csv.", flush=True)
    print(f"Other non-image files flagged: {len(flagged):,}", flush=True)
    if not flagged:
        print("  None found. Hidden files (names starting with .) are not listed.", flush=True)
        return
    counts = Counter(extension for _path, extension, _size, _kind in flagged)
    for extension, count in counts.most_common(8):
        print(f"  {extension}: {count:,}", flush=True)
    print("  These files stay where they are. The report lists them in non_images.csv.", flush=True)
    print("  Hidden files (names starting with .) are not listed.", flush=True)


def _probe_task(path: str) -> dict[str, Any]:
    """Test double. The path ``hang`` blocks so the timeout can be checked."""
    if path == "hang":
        time.sleep(120)
    return {"path": path, "error": None}


def _failed_fingerprint(path: str, message: str) -> dict[str, Any]:
    result: dict[str, Any] = {
        "path": path,
        "file_size": None,
        "mtime": None,
        "width": None,
        "height": None,
        "sha256": None,
        "phash": None,
        "captured_at": None,
        "sharpness": None,
        "error": message[:500],
    }
    try:
        stat = os.stat(filesystem_path(path))
    except OSError:
        return result
    result["file_size"] = stat.st_size
    result["mtime"] = stat.st_mtime
    return result


def _new_pool(workers: int) -> ProcessPoolExecutor:
    kwargs: dict[str, Any] = {"max_workers": workers, "initializer": ensure_image_libraries}
    if sys.version_info >= (3, 11):
        kwargs["max_tasks_per_child"] = 32
    return ProcessPoolExecutor(**kwargs)


def _stop_pool(pool: ProcessPoolExecutor, *, kill: bool) -> None:
    processes = list(getattr(pool, "_processes", {}).values())
    if kill:
        for process in processes:
            if process.is_alive():
                process.kill()
    try:
        pool.shutdown(wait=not kill, cancel_futures=True)
    except Exception:
        pass
    if kill:
        for process in processes:
            try:
                process.join(timeout=2)
            except Exception:
                pass


def _fingerprint_many(paths: list[str], workers: int) -> Iterator[dict[str, Any]]:
    # pool.map returns results in order. One photo that never finishes then
    # freezes the progress bar even after every later photo is done.
    yield from _fingerprint_pooled(paths, max(1, workers))


def _fingerprint_pooled(
    paths: list[str],
    workers: int,
    *,
    timeout: float = FINGERPRINT_TIMEOUT_SECONDS,
    notice: float = FINGERPRINT_STALL_NOTICE_SECONDS,
    function: Callable[[str], dict[str, Any]] = fingerprint_file,
) -> Iterator[dict[str, Any]]:
    pending = list(paths)
    index = 0
    pool = _new_pool(workers)
    in_flight: dict[Future[dict[str, Any]], tuple[str, float]] = {}
    announced: set[str] = set()

    def fill() -> None:
        nonlocal index
        while len(in_flight) < workers and index < len(pending):
            path = pending[index]
            index += 1
            in_flight[pool.submit(function, path)] = (path, time.monotonic())

    def restart(retry: list[str]) -> None:
        nonlocal pool, index, pending
        _stop_pool(pool, kill=True)
        pool = _new_pool(workers)
        in_flight.clear()
        announced.clear()
        pending = retry + pending[index:]
        index = 0
        fill()

    try:
        fill()
        while in_flight:
            done, _waiting = wait(set(in_flight), timeout=5, return_when=FIRST_COMPLETED)
            now = time.monotonic()
            broken = False
            for future in done:
                path, _started = in_flight.pop(future)
                try:
                    yield future.result()
                except BrokenProcessPool:
                    print(
                        f"\nWorker crashed while reading {path}. "
                        "It stays in the library and is recorded as unreadable.",
                        flush=True,
                    )
                    yield _failed_fingerprint(
                        path,
                        "BrokenProcessPool: worker crashed while reading this file",
                    )
                    restart([other for other, _other_started in in_flight.values()])
                    broken = True
                    break
                except Exception as exc:
                    yield _failed_fingerprint(path, f"{type(exc).__name__}: {exc}")
            if broken:
                continue

            stalled: list[Future[dict[str, Any]]] = []
            for future, (path, started) in in_flight.items():
                elapsed = now - started
                if elapsed >= timeout:
                    stalled.append(future)
                elif elapsed >= notice and path not in announced:
                    print(f"\n  still reading {path} ({elapsed:.0f}s)", flush=True)
                    announced.add(path)
            if stalled:
                abandoned = [in_flight[future][0] for future in stalled]
                retry = [path for future, (path, _started) in in_flight.items() if future not in set(stalled)]
                for path in abandoned:
                    print(
                        f"\nGave up on {path} after {timeout:.0f}s. "
                        "It stays in the library and is recorded as unreadable.",
                        flush=True,
                    )
                    yield _failed_fingerprint(
                        path,
                        f"TimeoutError: no result after {timeout:.0f}s",
                    )
                # The stuck worker will not take another photo. Drop it and
                # finish the photos that were running beside it.
                restart(retry)
                continue
            fill()
    finally:
        _stop_pool(pool, kill=bool(in_flight))
