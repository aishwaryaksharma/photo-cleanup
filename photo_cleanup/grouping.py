"""Group exact copies, resizes, and near-duplicate shots.

Three links are unioned:

1. Identical SHA-256. Same bytes, whatever the filename.
2. Perceptual hashes within the global threshold, at any capture time.
   This is the resize / recompress case.
3. Perceptual hashes within the near threshold, only when the capture times
   are close. This is the burst / blink case.

A photo is auto-removable only when its distance to the photo we keep is
within the trust distance. Looser links are kept in the group for review, so
a chain of mildly similar shots cannot mark a different scene for deletion.
"""

from __future__ import annotations

from collections import Counter, defaultdict

import numpy as np

from photo_cleanup.hashing import popcount_u64
from photo_cleanup.models import Decision, ImageRecord
from photo_cleanup.util import hamming_hex


class UnionFind:
    def __init__(self) -> None:
        self.parent: dict[int, int] = {}

    def add(self, item: int) -> None:
        self.parent.setdefault(item, item)

    def find(self, item: int) -> int:
        parent = self.parent
        root = item
        while parent[root] != root:
            root = parent[root]
        while parent[item] != root:
            parent[item], item = root, parent[item]
        return root

    def union(self, left: int, right: int) -> None:
        ra, rb = self.find(left), self.find(right)
        if ra == rb:
            return
        # The smaller id stays the root, so cluster ids are stable.
        if ra < rb:
            self.parent[rb] = ra
        else:
            self.parent[ra] = rb


def assign_clusters(
    records: list[ImageRecord],
    *,
    global_threshold: int,
    near_threshold: int,
    time_window: float,
    use_mtime: bool,
    max_neighbors: int,
    max_shared_timestamp: int,
    chunk_size: int = 48,
) -> dict[int, int]:
    """Return image id -> cluster id for groups of two or more."""
    uf = UnionFind()
    for record in records:
        uf.add(record.id)

    _link_identical_bytes(records, uf)
    _link_global_hashes(records, uf, global_threshold, chunk_size)
    if near_threshold > global_threshold and time_window > 0:
        _link_time_window(
            records,
            uf,
            near_threshold=near_threshold,
            time_window=time_window,
            use_mtime=use_mtime,
            max_neighbors=max_neighbors,
            max_shared_timestamp=max_shared_timestamp,
        )

    members: dict[int, list[int]] = defaultdict(list)
    for record in records:
        members[uf.find(record.id)].append(record.id)
    return {
        image_id: root
        for root, group in members.items()
        if len(group) > 1
        for image_id in group
    }


def build_decisions(
    records: list[ImageRecord],
    cluster_of: dict[int, int],
    *,
    trust_distance: int,
) -> list[Decision]:
    grouped: dict[int, list[ImageRecord]] = defaultdict(list)
    for record in records:
        cluster_id = cluster_of.get(record.id)
        if cluster_id is not None:
            grouped[cluster_id].append(record)

    decisions: list[Decision] = []
    for cluster_id, members in grouped.items():
        keeper = max(members, key=_keeper_rank)
        for member in members:
            distance = hamming_hex(member.usable_phash, keeper.usable_phash)
            if member.id == keeper.id:
                decisions.append(
                    Decision(
                        image_id=member.id,
                        cluster_id=cluster_id,
                        action="keep",
                        reason="keeper",
                        keeper_id=keeper.id,
                        hamming=0,
                    )
                )
                continue
            reason = _removal_reason(member, keeper, distance, trust_distance)
            decisions.append(
                Decision(
                    image_id=member.id,
                    cluster_id=cluster_id,
                    action="quarantine",
                    reason=reason,
                    keeper_id=keeper.id,
                    hamming=distance,
                )
            )
    decisions.sort(key=lambda item: (item.cluster_id, item.action != "keep", item.image_id))
    return decisions


def _keeper_rank(record: ImageRecord) -> tuple[int, int, int, float, int]:
    readable = 0 if record.error else 1
    return (
        readable,
        record.pixels,
        record.file_size or 0,
        record.sharpness or 0.0,
        -record.id,
    )


def _removal_reason(
    member: ImageRecord,
    keeper: ImageRecord,
    distance: int | None,
    trust_distance: int,
) -> str:
    if member.sha256 and member.sha256 == keeper.sha256:
        return "exact_duplicate"
    close = distance is not None and distance <= trust_distance
    if close and member.pixels < keeper.pixels:
        return "lower_resolution"
    if close:
        return "similar_duplicate"
    return "near_duplicate"


def _link_identical_bytes(records: list[ImageRecord], uf: UnionFind) -> None:
    groups: dict[str, list[int]] = defaultdict(list)
    for record in records:
        if record.sha256:
            groups[record.sha256].append(record.id)
    for members in groups.values():
        head = members[0]
        for other in members[1:]:
            uf.union(head, other)


def _link_global_hashes(
    records: list[ImageRecord],
    uf: UnionFind,
    threshold: int,
    chunk_size: int,
) -> None:
    if threshold < 0:
        return
    by_hash: dict[str, list[int]] = defaultdict(list)
    for record in records:
        digest = record.usable_phash
        if digest:
            by_hash[digest].append(record.id)

    rep_ids: list[int] = []
    rep_hashes: list[int] = []
    for digest, members in by_hash.items():
        head = members[0]
        for other in members[1:]:
            uf.union(head, other)
        rep_ids.append(head)
        rep_hashes.append(int(digest, 16))

    count = len(rep_ids)
    if count < 2 or threshold == 0:
        return

    ids = np.asarray(rep_ids, dtype=np.int64)
    hashes = np.asarray(rep_hashes, dtype=np.uint64)
    report_every = max(chunk_size * 100, chunk_size)
    for start in range(0, count, chunk_size):
        if count > 5000 and start % report_every == 0:
            print(f"  comparing fingerprints {start:,} / {count:,}", flush=True)
        end = min(start + chunk_size, count)
        distances = popcount_u64(np.bitwise_xor(hashes[start:end, None], hashes[None, :]))
        for local, global_index in enumerate(range(start, end)):
            row = distances[local, global_index + 1 :]
            hits = np.flatnonzero(row <= threshold)
            left_id = int(ids[global_index])
            for hit in hits:
                right_id = int(ids[global_index + 1 + int(hit)])
                uf.union(left_id, right_id)


def _link_time_window(
    records: list[ImageRecord],
    uf: UnionFind,
    *,
    near_threshold: int,
    time_window: float,
    use_mtime: bool,
    max_neighbors: int,
    max_shared_timestamp: int,
) -> None:
    exif_times, mtime_times = _time_maps(records, use_mtime, max_shared_timestamp)
    _link_sorted_times(records, uf, exif_times, near_threshold, time_window, max_neighbors)
    if use_mtime:
        _link_sorted_times(records, uf, mtime_times, near_threshold, time_window, max_neighbors)


def _time_maps(
    records: list[ImageRecord],
    use_mtime: bool,
    max_shared_timestamp: int,
) -> tuple[dict[int, float], dict[int, float]]:
    exif_counts: Counter[int] = Counter()
    mtime_counts: Counter[int] = Counter()
    for record in records:
        if record.captured_at is not None:
            exif_counts[int(round(record.captured_at))] += 1
        elif use_mtime and record.mtime is not None:
            mtime_counts[int(round(record.mtime))] += 1

    exif_times: dict[int, float] = {}
    mtime_times: dict[int, float] = {}
    for record in records:
        if record.usable_phash is None:
            continue
        if record.captured_at is not None:
            if exif_counts[int(round(record.captured_at))] <= max_shared_timestamp:
                exif_times[record.id] = record.captured_at
        elif use_mtime and record.mtime is not None:
            if mtime_counts[int(round(record.mtime))] <= max_shared_timestamp:
                mtime_times[record.id] = record.mtime
    return exif_times, mtime_times


def _link_sorted_times(
    records: list[ImageRecord],
    uf: UnionFind,
    times: dict[int, float],
    near_threshold: int,
    time_window: float,
    max_neighbors: int,
) -> None:
    ordered = [record for record in records if record.id in times and record.usable_phash]
    ordered.sort(key=lambda record: (times[record.id], record.id))
    count = len(ordered)
    far = 1
    for index, left in enumerate(ordered):
        if far < index + 1:
            far = index + 1
        left_time = times[left.id]
        while far < count and times[ordered[far].id] - left_time <= time_window:
            far += 1
        stop = min(far, index + 1 + max_neighbors)
        left_hash = int(left.usable_phash or "0", 16)
        for right in ordered[index + 1 : stop]:
            distance = (left_hash ^ int(right.usable_phash or "0", 16)).bit_count()
            if distance <= near_threshold:
                uf.union(left.id, right.id)
