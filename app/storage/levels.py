"""Storage backends for pyramid levels and raw arrays.

All backends expose the same read protocol (``start``, ``end``, ``read``) so
analysis and rendering code is identical for live (ring) and recorded
(memory-mapped) data.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, Optional

import numpy as np

from ..core.ringarray import RingArray
from .pyramid import FIELD_DTYPES, LOGIC_FIELDS, POWER_FIELDS, Blocks


class RingLevel:
    """Bounded in-memory level: constant memory, newest blocks win."""

    def __init__(self, capacity_blocks: int, with_logic: bool) -> None:
        names = POWER_FIELDS + (LOGIC_FIELDS if with_logic else ())
        self.arrays: Dict[str, RingArray] = {
            f: RingArray(capacity_blocks, FIELD_DTYPES[f]) for f in names
        }
        self.has_logic = with_logic

    @property
    def start(self) -> int:
        return self.arrays["mn"].start

    @property
    def end(self) -> int:
        return self.arrays["mn"].end

    def append(self, blocks: Blocks) -> None:
        for f, arr in self.arrays.items():
            arr.append(blocks[f])

    def read(self, field: str, b0: int, b1: int) -> np.ndarray:
        return self.arrays[field].read(b0, b1)


class MemmapLevel:
    """Read-only level backed by memory-mapped files."""

    def __init__(self, directory: Path, prefix: str, level: int, with_logic: bool,
                 count: Optional[int] = None) -> None:
        names = POWER_FIELDS + (LOGIC_FIELDS if with_logic else ())
        self.has_logic = with_logic
        self._maps: Dict[str, np.ndarray] = {}
        lengths = []
        for f in names:
            path = level_path(directory, prefix, level, f)
            lengths.append(_file_items(path, FIELD_DTYPES[f]))
        n = min(lengths) if lengths else 0
        if count is not None:
            n = min(n, count)
        self._n = n
        for f in names:
            path = level_path(directory, prefix, level, f)
            self._maps[f] = open_memmap(path, FIELD_DTYPES[f], n)

    @property
    def start(self) -> int:
        return 0

    @property
    def end(self) -> int:
        return self._n

    def read(self, field: str, b0: int, b1: int) -> np.ndarray:
        b0 = max(0, int(b0))
        b1 = min(self._n, int(b1))
        if b1 <= b0:
            return self._maps[field][:0]
        return self._maps[field][b0:b1]

    def close(self) -> None:
        self._maps.clear()


class FileLevelWriter:
    """Append-only on-disk level used by the recorder."""

    def __init__(self, directory: Path, prefix: str, level: int, with_logic: bool) -> None:
        names = POWER_FIELDS + (LOGIC_FIELDS if with_logic else ())
        self._fh = {}
        self.count = 0
        try:
            for f in names:
                self._fh[f] = open(level_path(directory, prefix, level, f), "wb")
        except BaseException:
            self.close()                     # do not leak the handles opened so far
            raise

    def append(self, blocks: Blocks) -> None:
        for f, fh in self._fh.items():
            fh.write(np.ascontiguousarray(blocks[f], dtype=FIELD_DTYPES[f]).tobytes())
        self.count += len(blocks["mn"])

    def flush(self) -> None:
        for fh in self._fh.values():
            fh.flush()

    def close(self) -> None:
        for fh in self._fh.values():
            try:
                fh.close()
            except OSError:
                pass
        self._fh.clear()


def level_path(directory: Path, prefix: str, level: int, field: str) -> Path:
    return Path(directory) / f"{prefix}.L{level + 1}.{field}.bin"


def _file_items(path: Path, dtype) -> int:
    try:
        return os.path.getsize(path) // np.dtype(dtype).itemsize
    except OSError:
        return 0


def open_memmap(path: Path, dtype, count: Optional[int] = None) -> np.ndarray:
    """Read-only memmap; returns an empty array for empty/missing files."""
    size = _file_items(path, dtype)
    n = size if count is None else min(size, count)
    if n <= 0:
        return np.empty(0, dtype=dtype)
    return np.memmap(path, dtype=dtype, mode="r", shape=(n,))


class MemmapArray:
    """Read-only memory-mapped raw array (same protocol as RingArray)."""

    def __init__(self, path: Path, dtype, count: Optional[int] = None) -> None:
        self._a = open_memmap(path, dtype, count)

    @property
    def start(self) -> int:
        return 0

    @property
    def end(self) -> int:
        return len(self._a)

    def __len__(self) -> int:
        return len(self._a)

    def read(self, i0: int, i1: int) -> np.ndarray:
        i0 = max(0, int(i0))
        i1 = min(len(self._a), int(i1))
        if i1 <= i0:
            return self._a[:0]
        return self._a[i0:i1]

    def close(self) -> None:
        self._a = np.empty(0, dtype=self._a.dtype)
