import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from photo_cleanup.apply import SafetyError, apply_moves, confirm_move, default_delete_dir, restore_moves
from photo_cleanup.constants import GENERATED_MARKER
from photo_cleanup.grouping import assign_clusters, build_decisions
from photo_cleanup.hashing import popcount_u64
from photo_cleanup.index import _fingerprint_pooled, _probe_task, index_library, iter_library_files
from photo_cleanup.models import ImageRecord
from photo_cleanup.pipeline import regroup
from photo_cleanup.report import write_report
from photo_cleanup.util import is_within, logical_path


def _record(**kwargs) -> ImageRecord:
    values = {
        "id": 1,
        "path": "a.jpg",
        "file_size": 1000,
        "width": 100,
        "height": 100,
        "sha256": None,
        "phash": f"{0:016x}",
    }
    values.update(kwargs)
    return ImageRecord(**values)


def _clusters(**kwargs):
    settings = {
        "global_threshold": 6,
        "near_threshold": 10,
        "time_window": 180,
        "use_mtime": False,
        "max_neighbors": 80,
        "max_shared_timestamp": 200,
    }
    settings.update(kwargs)
    records = settings.pop("records")
    return assign_clusters(records, **settings)


class PopcountTests(unittest.TestCase):
    def test_known_weights(self):
        values = np.array([0, 1, 255, 2**64 - 1], dtype=np.uint64)
        self.assertEqual(popcount_u64(values).tolist(), [0, 1, 8, 64])

    def test_matches_python_and_keeps_shape(self):
        rng = np.random.default_rng(0)
        values = rng.integers(0, np.iinfo(np.uint64).max, size=(4, 7), dtype=np.uint64)
        got = popcount_u64(values)
        self.assertEqual(got.shape, (4, 7))
        for row in range(4):
            for col in range(7):
                self.assertEqual(int(got[row, col]), int(values[row, col]).bit_count())


class GroupingTests(unittest.TestCase):
    def test_exact_bytes_group_even_when_the_image_could_not_be_decoded(self):
        records = [
            _record(id=1, path="a.jpg", sha256="same", phash=None, error="UnidentifiedImageError"),
            _record(id=2, path="b.jpg", sha256="same", phash=None, error="UnidentifiedImageError"),
        ]
        clusters = _clusters(records=records)
        self.assertEqual(clusters[1], clusters[2])
        decisions = {item.image_id: item for item in build_decisions(records, clusters, trust_distance=4)}
        self.assertEqual(decisions[1].action, "keep")
        self.assertEqual(decisions[2].reason, "exact_duplicate")

    def test_higher_resolution_is_kept(self):
        records = [
            _record(id=1, path="small.jpg", sha256="a", width=100, height=80, file_size=10),
            _record(id=2, path="large.jpg", sha256="b", width=400, height=300, file_size=50),
        ]
        clusters = _clusters(records=records)
        decisions = {item.image_id: item for item in build_decisions(records, clusters, trust_distance=4)}
        self.assertEqual(decisions[2].action, "keep")
        self.assertEqual(decisions[1].reason, "lower_resolution")

    def test_close_same_size_copy_is_similar(self):
        records = [
            _record(id=1, path="a.jpg", sha256="a", phash=f"{0:016x}"),
            _record(id=2, path="b.jpg", sha256="b", phash=f"{0x3:016x}"),
        ]
        decisions = {
            item.image_id: item
            for item in build_decisions(records, _clusters(records=records), trust_distance=4)
        }
        self.assertEqual(decisions[2].reason, "similar_duplicate")
        self.assertEqual(decisions[2].hamming, 2)

    def test_far_photos_stay_separate(self):
        records = [
            _record(id=1, path="a.jpg", sha256="a", phash=f"{0:016x}"),
            _record(id=2, path="b.jpg", sha256="b", phash=f"{(1 << 20) - 1:016x}"),
        ]
        self.assertEqual(_clusters(records=records), {})

    def test_burst_within_the_time_window_is_held_for_review(self):
        records = [
            _record(id=1, path="a.jpg", sha256="a", phash=f"{0:016x}", captured_at=1_000, width=200, height=200),
            _record(
                id=2,
                path="b.jpg",
                sha256="b",
                phash=f"{0xFF:016x}",
                captured_at=1_010,
                width=200,
                height=200,
            ),
        ]
        clusters = _clusters(records=records, global_threshold=5)
        decisions = {item.image_id: item for item in build_decisions(records, clusters, trust_distance=4)}
        self.assertEqual(clusters[1], clusters[2])
        self.assertEqual(decisions[2].reason, "near_duplicate")
        self.assertEqual(decisions[2].hamming, 8)

    def test_same_distance_hours_apart_is_not_a_burst(self):
        records = [
            _record(id=1, path="a.jpg", sha256="a", phash=f"{0:016x}", captured_at=1_000),
            _record(id=2, path="b.jpg", sha256="b", phash=f"{0xFF:016x}", captured_at=1_000 + 7200),
        ]
        self.assertEqual(_clusters(records=records, global_threshold=5), {})

    def test_modified_time_is_ignored_unless_requested(self):
        records = [
            _record(id=1, path="a.jpg", sha256="a", phash=f"{0:016x}", mtime=500.0),
            _record(id=2, path="b.jpg", sha256="b", phash=f"{0xFF:016x}", mtime=510.0),
        ]
        self.assertEqual(_clusters(records=records, global_threshold=5, use_mtime=False), {})
        clustered = _clusters(records=records, global_threshold=5, use_mtime=True)
        self.assertEqual(clustered[1], clustered[2])

    def test_bulk_copied_timestamps_do_not_glue_unrelated_photos(self):
        records = [
            _record(id=1, path="a.jpg", sha256="a", phash=f"{0:016x}", mtime=10.0),
            _record(id=2, path="b.jpg", sha256="b", phash=f"{0xFF:016x}", mtime=10.0),
            _record(id=3, path="c.jpg", sha256="c", phash=f"{(1 << 30) - 1:016x}", mtime=10.0),
        ]
        self.assertEqual(
            _clusters(records=records, global_threshold=5, use_mtime=True, max_shared_timestamp=2),
            {},
        )

    def test_loose_chain_is_not_auto_removed(self):
        # a-c is very close, a-b is only a loose global match.
        records = [
            _record(id=1, path="a.jpg", sha256="a", phash=f"{0:016x}", width=400, height=300),
            _record(id=2, path="b.jpg", sha256="b", phash=f"{0b111111:016x}", width=200, height=100),
            _record(id=3, path="c.jpg", sha256="c", phash=f"{0b11:016x}", width=200, height=100),
        ]
        clusters = _clusters(records=records, global_threshold=6)
        self.assertEqual(len(set(clusters.values())), 1)
        decisions = {item.image_id: item for item in build_decisions(records, clusters, trust_distance=3)}
        self.assertEqual(decisions[1].action, "keep")
        self.assertEqual(decisions[3].reason, "lower_resolution")
        self.assertEqual(decisions[2].reason, "near_duplicate")


class LibraryTests(unittest.TestCase):
    def test_walk_reads_nested_photos_and_flags_other_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "album" / "trip").mkdir(parents=True)
            (root / "album" / "keep.jpg").write_bytes(b"jpg")
            (root / "album" / "trip" / "nested.jpg").write_bytes(b"jpg")
            (root / "album" / "trip" / "notes.txt").write_text("hello", encoding="utf-8")
            (root / "album" / "trip" / "clip.mp4").write_bytes(b"mp4")
            (root / "album" / "movie.MOV").write_bytes(b"mov")
            (root / "album" / ".hidden.jpg").write_bytes(b"jpg")
            (root / "album" / "camera.CR2").write_bytes(b"raw")
            report = root / "report"
            report.mkdir()
            (report / GENERATED_MARKER).write_text("generated\n", encoding="utf-8")
            (report / "thumb.jpg").write_bytes(b"jpg")
            entries = list(iter_library_files(str(root)))
            images = sorted(os.path.basename(path) for path, kind in entries if kind == "image")
            videos = sorted(os.path.basename(path) for path, kind in entries if kind == "video")
            others = sorted(os.path.basename(path) for path, kind in entries if kind == "other")
            self.assertEqual(images, ["keep.jpg", "nested.jpg"])
            self.assertEqual(videos, ["clip.mp4", "movie.MOV"])
            self.assertEqual(others, ["camera.CR2", "notes.txt"])

    def test_walk_skips_a_folder_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            photos = root / "photos"
            photos.mkdir()
            (photos / "keep.jpg").write_bytes(b"jpg")
            link = photos / "again"
            link.symlink_to(photos, target_is_directory=True)
            names = [os.path.basename(path) for path, _kind in iter_library_files(str(root))]
            self.assertEqual(names, ["keep.jpg"])

    def test_a_stuck_photo_is_skipped_and_later_photos_finish(self):
        started = time.monotonic()
        rows = list(
            _fingerprint_pooled(
                ["ok-a", "hang", "ok-b"],
                workers=2,
                timeout=12,
                notice=1,
                function=_probe_task,
            )
        )
        self.assertLess(time.monotonic() - started, 40)
        by_path = {row["path"]: row for row in rows}
        self.assertEqual(set(by_path), {"ok-a", "hang", "ok-b"})
        self.assertIsNone(by_path["ok-a"]["error"])
        self.assertIsNone(by_path["ok-b"]["error"])
        self.assertIn("TimeoutError", by_path["hang"]["error"])

    def test_confirmation_accepts_only_exact_yes(self):
        with patch("builtins.input", return_value="yes"):
            self.assertFalse(confirm_move(4, "/tmp/Delete", [("exact_duplicate", 4)]))
        with patch("builtins.input", return_value="YES"):
            self.assertTrue(confirm_move(4, "/tmp/Delete", [("exact_duplicate", 4)]))
        with patch("builtins.input", side_effect=EOFError):
            self.assertFalse(confirm_move(4, "/tmp/Delete", []))

    def test_index_group_move_and_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "library"
            nested = root / "2020" / "trip"
            nested.mkdir(parents=True)
            _write_scene(root / "scene_a.jpg", (640, 480), seed=1)
            shutil.copyfile(root / "scene_a.jpg", root / "scene_a_copy.jpg")
            shutil.copyfile(root / "scene_a.jpg", nested / "again.jpg")
            _write_resized(root / "scene_a.jpg", root / "scene_a_small.jpg", (320, 240))
            _write_scene(root / "scene_b.jpg", (640, 480), seed=9)
            (nested / "notes.txt").write_text("not a photo", encoding="utf-8")
            (nested / "clip.mp4").write_bytes(b"mp4")
            database = str(Path(tmp) / "catalog.sqlite")
            delete_dir = str(Path(tmp) / "Delete")

            index_library(str(root), database, workers=1)
            self.assertEqual(os.path.basename(default_delete_dir(str(root))), "Delete")
            flagged = _flagged_kinds(database)
            notes = next(path for path in flagged if path.endswith(os.path.join("2020", "trip", "notes.txt")))
            clip = next(path for path in flagged if path.endswith("clip.mp4"))
            self.assertEqual(flagged[notes], "other")
            self.assertEqual(flagged[clip], "video")
            self.assertFalse(any(path.endswith(".jpg") for path in flagged))
            with self.assertRaises(SafetyError):
                apply_moves(database, quarantine=delete_dir, include="trusted", yes=True)

            regroup(
                database,
                global_threshold=8,
                near_threshold=10,
                time_window=180,
                use_mtime=False,
                max_neighbors=80,
                max_shared_timestamp=200,
                trust_distance=6,
            )
            with self.assertRaises(SafetyError):
                apply_moves(database, delete_dir=str(root / "inside"), include="trusted", yes=True)
            reasons = _decision_reasons(database)
            self.assertEqual(reasons[str(root / "scene_a_copy.jpg")], "exact_duplicate")
            self.assertEqual(reasons[str(nested / "again.jpg")], "exact_duplicate")
            self.assertNotIn(str(root / "scene_b.jpg"), reasons)

            with patch("builtins.input", return_value="no"):
                preview = apply_moves(database, delete_dir=delete_dir, include="trusted", yes=False)
            self.assertEqual(preview["moved"], 0)
            self.assertTrue((root / "scene_a_copy.jpg").exists())
            self.assertTrue((nested / "again.jpg").exists())

            moved = apply_moves(database, delete_dir=delete_dir, include="trusted", yes=True)
            self.assertGreaterEqual(moved["moved"], 2)
            self.assertFalse((root / "scene_a_copy.jpg").exists())
            self.assertFalse((nested / "again.jpg").exists())
            self.assertTrue((delete_dir and (Path(delete_dir) / "2020" / "trip" / "again.jpg")).exists())
            self.assertTrue((root / "scene_a.jpg").exists())
            self.assertTrue((root / "scene_b.jpg").exists())
            self.assertTrue((nested / "notes.txt").exists())
            self.assertTrue((Path(delete_dir) / "_photoclean_manifest.csv").exists())

            restored = restore_moves(database, include="all", yes=True)
            self.assertGreaterEqual(restored["restored"], 1)
            self.assertTrue((root / "scene_a_copy.jpg").exists())
            self.assertTrue((nested / "again.jpg").exists())

            report = write_report(database, str(Path(tmp) / "report"), thumbs=False)
            self.assertTrue(os.path.exists(report["html"]))
            self.assertTrue(os.path.exists(report["csv"]))
            self.assertTrue(os.path.exists(report["flagged"]))
            self.assertTrue(os.path.exists(report["videos"]))
            html = Path(report["html"]).read_text(encoding="utf-8")
            self.assertIn("Nothing has been deleted", html)
            self.assertIn("Non-image files", html)
            self.assertIn("Video files", html)
            non_images = Path(report["flagged"]).read_text(encoding="utf-8")
            video_list = Path(report["videos"]).read_text(encoding="utf-8")
            self.assertIn("notes.txt", non_images)
            self.assertNotIn("clip.mp4", non_images)
            self.assertIn("clip.mp4", video_list)
            self.assertNotIn("notes.txt", video_list)


def _flagged_kinds(database: str) -> dict[str, str]:
    import sqlite3

    conn = sqlite3.connect(database)
    try:
        return {row[0]: row[1] for row in conn.execute("SELECT path, kind FROM flagged_files")}
    finally:
        conn.close()


def _decision_reasons(database: str) -> dict[str, str]:
    import sqlite3

    conn = sqlite3.connect(database)
    try:
        rows = conn.execute(
            """
            SELECT i.path, d.reason
            FROM decisions d
            JOIN images i ON i.id = d.image_id
            WHERE d.action = 'quarantine'
            """
        )
        return {path: reason for path, reason in rows}
    finally:
        conn.close()


def _write_scene(path: Path, size: tuple[int, int], seed: int) -> None:
    from PIL import Image

    width, height = size
    x = np.linspace(0, 1, width, dtype=np.float32)[None, :]
    y = np.linspace(0, 1, height, dtype=np.float32)[:, None]
    phase = (seed % 5) / 5
    pixels = np.zeros((height, width, 3), dtype=np.uint8)
    pixels[..., 0] = np.clip(np.sin((x * (3 + seed) + phase) * np.pi) * 127 + 128, 0, 255)
    pixels[..., 1] = np.clip(np.cos((y * (2 + seed) + phase) * np.pi) * 127 + 128, 0, 255)
    pixels[..., 2] = np.clip((x * 200 + y * 40) * 255, 0, 255)
    # A hard-edged block survives a resize, so the small copy stays near the original.
    pixels[20:120, 30:160] = (20 * seed % 255, 80, 200)
    Image.fromarray(pixels, "RGB").save(path, quality=95)


def _write_resized(source: Path, dest: Path, size: tuple[int, int]) -> None:
    from PIL import Image

    with Image.open(source) as image:
        image.resize(size, Image.Resampling.LANCZOS).save(dest, quality=90)


class PathTests(unittest.TestCase):
    def test_strips_windows_long_path_prefix(self):
        self.assertEqual(logical_path(r"\\?\C:\Photos\a.jpg"), r"C:\Photos\a.jpg")
        self.assertEqual(logical_path(r"\\?\UNC\server\share\a.jpg"), r"\\server\share\a.jpg")
        self.assertEqual(logical_path("/tmp/a.jpg"), "/tmp/a.jpg")

    def test_directory_contains_itself_and_children(self):
        with tempfile.TemporaryDirectory() as tmp:
            child = os.path.join(tmp, "photos")
            os.makedirs(child)
            self.assertTrue(is_within(tmp, tmp))
            self.assertTrue(is_within(child, tmp))
            self.assertFalse(is_within(tmp, child))


if __name__ == "__main__":
    unittest.main()
