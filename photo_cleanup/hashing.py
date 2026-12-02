"""Perceptual-hash popcount used by the global grouping pass."""

from __future__ import annotations

import numpy as np

# Popcount of every byte value. Indexing this is easier to verify than a
# bit-twiddling implementation, and 125k photos still group in a few minutes.
_BYTE_BITS = np.array([int(i).bit_count() for i in range(256)], dtype=np.uint8)


def popcount_u64(values: np.ndarray) -> np.ndarray:
    """Hamming weight of each uint64 value. Shape is preserved."""
    array = np.ascontiguousarray(values, dtype=np.uint64)
    bytes_view = array.view(np.uint8).reshape(array.shape + (8,))
    return _BYTE_BITS[bytes_view].sum(axis=-1, dtype=np.uint16)
