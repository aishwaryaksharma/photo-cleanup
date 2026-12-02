"""Group the catalog and describe what would be removed."""

from __future__ import annotations

from collections import Counter

from photo_cleanup.constants import TRUSTED_REASONS
from photo_cleanup.db import (
    get_meta,
    load_cluster_map,
    load_records,
    open_db,
    replace_cluster_ids,
    replace_decisions,
    set_meta,
)
from photo_cleanup.grouping import assign_clusters, build_decisions
from photo_cleanup.models import Decision, ImageRecord
from photo_cleanup.util import format_bytes


def regroup(
    db_path: str,
    *,
    global_threshold: int,
    near_threshold: int,
    time_window: float,
    use_mtime: bool,
    max_neighbors: int,
    max_shared_timestamp: int,
    trust_distance: int,
) -> list[Decision]:
    with open_db(db_path) as conn:
        records = load_records(conn)
    print(f"Grouping {len(records):,} photos.", flush=True)
    cluster_of = assign_clusters(
        records,
        global_threshold=global_threshold,
        near_threshold=near_threshold,
        time_window=time_window,
        use_mtime=use_mtime,
        max_neighbors=max_neighbors,
        max_shared_timestamp=max_shared_timestamp,
    )
    decisions = build_decisions(records, cluster_of, trust_distance=trust_distance)
    _store(
        db_path,
        records,
        cluster_of,
        decisions,
        global_threshold=global_threshold,
        near_threshold=near_threshold,
        time_window=time_window,
        use_mtime=use_mtime,
        trust_distance=trust_distance,
    )
    return decisions


def replan(db_path: str, *, trust_distance: int) -> list[Decision]:
    with open_db(db_path) as conn:
        records = load_records(conn)
        cluster_of = load_cluster_map(conn)
        global_threshold = conn.execute(
            "SELECT value FROM meta WHERE key = 'global_threshold'"
        ).fetchone()
    if global_threshold is None:
        raise ValueError("No groups exist yet. Run cluster before changing the trust distance.")
    with open_db(db_path) as conn:
        if get_meta(conn, "groups_stale") == "1":
            raise ValueError("Photos changed since the last grouping. Run cluster again.")
    decisions = build_decisions(records, cluster_of, trust_distance=trust_distance)
    with open_db(db_path) as conn:
        replace_decisions(conn, decisions)
        set_meta(conn, "trust_distance", trust_distance)
    _announce(records, decisions)
    return decisions


def _store(
    db_path: str,
    records: list[ImageRecord],
    cluster_of: dict[int, int],
    decisions: list[Decision],
    *,
    global_threshold: int,
    near_threshold: int,
    time_window: float,
    use_mtime: bool,
    trust_distance: int,
) -> None:
    with open_db(db_path) as conn:
        replace_cluster_ids(conn, cluster_of)
        replace_decisions(conn, decisions)
        set_meta(conn, "global_threshold", global_threshold)
        set_meta(conn, "near_threshold", near_threshold)
        set_meta(conn, "time_window", int(time_window))
        set_meta(conn, "use_mtime", int(use_mtime))
        set_meta(conn, "trust_distance", trust_distance)
        set_meta(conn, "groups_stale", "0")
    _announce(records, decisions)


def _announce(records: list[ImageRecord], decisions: list[Decision]) -> None:
    by_id = {record.id: record for record in records}
    reasons: Counter[str] = Counter()
    trusted_bytes = 0
    review_bytes = 0
    sizes: Counter[int] = Counter()
    for decision in decisions:
        sizes[decision.cluster_id] += 1
        if decision.action != "quarantine":
            continue
        reasons[decision.reason] += 1
        size = by_id[decision.image_id].file_size or 0
        if decision.reason in TRUSTED_REASONS:
            trusted_bytes += size
        else:
            review_bytes += size

    groups = len(sizes)
    print(f"Groups with more than one photo: {groups:,}", flush=True)
    labels = (
        ("exact_duplicate", "Exact copies"),
        ("lower_resolution", "Lower resolution"),
        ("similar_duplicate", "Same scene, very close fingerprint"),
        ("near_duplicate", "Near duplicates to review"),
    )
    for reason, label in labels:
        print(f"  {label}: {reasons[reason]:,}", flush=True)
    print(f"Trusted files that can be moved: {format_bytes(trusted_bytes)}", flush=True)
    print(f"Review files held back: {format_bytes(review_bytes)}", flush=True)
    large = sorted((size for size in sizes.values() if size >= 30), reverse=True)
    if large:
        preview = ", ".join(str(size) for size in large[:8])
        print(
            f"{len(large)} groups contain 30 or more photos (largest sizes: {preview}).",
            flush=True,
        )
        print(
            "Open the report. If a group mixes different scenes, rerun cluster with a lower --near-threshold.",
            flush=True,
        )
    removals = sum(reasons.values())
    if records and removals > len(records) * 0.5:
        print(
            "More than half of the indexed photos are marked for removal. "
            "Read the report before moving anything.",
            flush=True,
        )
