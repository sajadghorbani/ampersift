"""Multiresolution aggregation pyramid over a uniformly sampled stream.

Level ``k`` summarises blocks of ``BLOCK_SIZES[k]`` consecutive samples
(64, 512, 4096, 32768, 262144).  Each block stores everything needed for exact
statistics *and* peak-preserving display:

    mn, mx   float32  minimum / maximum (NaN-aware; NaN = lost sample)
    n        uint32   number of valid (finite) samples
    mean     float64  mean of valid samples
    m2       float64  sum of squared deviations from ``mean`` (Chan et al.)
    lo, hi   uint8    optional logic summary: AND / OR of the logic bits

Higher levels are derived by exactly combining 8 child blocks, so statistics
over any window are exact up to the two partial edge blocks, which are read
from raw samples.  Display decimation never alters raw data - it only reads it.
"""
from __future__ import annotations

from typing import Dict, List, Optional, Sequence

import numpy as np

BASE_BLOCK = 64
FACTOR = 8
NUM_LEVELS = 5
BLOCK_SIZES: List[int] = [BASE_BLOCK * FACTOR ** k for k in range(NUM_LEVELS)]

POWER_FIELDS = ("mn", "mx", "n", "mean", "m2")
LOGIC_FIELDS = ("lo", "hi")
FIELD_DTYPES = {
    "mn": np.float32, "mx": np.float32, "n": np.uint32,
    "mean": np.float64, "m2": np.float64, "lo": np.uint8, "hi": np.uint8,
}

Blocks = Dict[str, np.ndarray]


def blocks_from_raw(x: np.ndarray, logic: Optional[np.ndarray] = None) -> Blocks:
    """Level-0 summaries for ``x`` (float32, length a multiple of BASE_BLOCK)."""
    x2 = np.asarray(x, dtype=np.float32).reshape(-1, BASE_BLOCK)
    finite = np.isfinite(x2)
    all_finite = bool(finite.all())
    if all_finite:
        n = np.full(len(x2), BASE_BLOCK, dtype=np.uint32)
        mn = x2.min(axis=1)
        mx = x2.max(axis=1)
        mean = x2.mean(axis=1, dtype=np.float64)
        d = x2 - mean[:, None]
        m2 = np.einsum("ij,ij->i", d, d)
    else:
        n = finite.sum(axis=1).astype(np.uint32)
        mn = np.fmin.reduce(x2, axis=1)
        mx = np.fmax.reduce(x2, axis=1)
        xz = np.where(finite, x2, 0.0).astype(np.float64)
        denom = np.maximum(n, 1).astype(np.float64)
        mean = xz.sum(axis=1) / denom
        d = np.where(finite, x2.astype(np.float64) - mean[:, None], 0.0)
        m2 = np.einsum("ij,ij->i", d, d)
        mean = np.where(n > 0, mean, 0.0)
    out: Blocks = {
        "mn": mn.astype(np.float32, copy=False), "mx": mx.astype(np.float32, copy=False),
        "n": n, "mean": mean, "m2": m2,
    }
    if logic is not None:
        l2 = np.asarray(logic, dtype=np.uint8).reshape(-1, BASE_BLOCK)
        out["lo"] = np.bitwise_and.reduce(l2, axis=1)
        out["hi"] = np.bitwise_or.reduce(l2, axis=1)
    return out


def combine_groups(f: Blocks) -> Blocks:
    """Combine groups of FACTOR child blocks (arrays shaped (k, FACTOR))."""
    n = f["n"].astype(np.float64)
    total = n.sum(axis=1)
    mn = np.fmin.reduce(f["mn"], axis=1)
    mx = np.fmax.reduce(f["mx"], axis=1)
    safe = np.where(total > 0, total, 1.0)
    mean = (n * f["mean"]).sum(axis=1) / safe
    mean = np.where(total > 0, mean, 0.0)
    m2 = (f["m2"] + n * (f["mean"] - mean[:, None]) ** 2).sum(axis=1)
    out: Blocks = {
        "mn": mn.astype(np.float32, copy=False), "mx": mx.astype(np.float32, copy=False),
        "n": total.astype(np.uint32), "mean": mean, "m2": m2,
    }
    if "lo" in f:
        out["lo"] = np.bitwise_and.reduce(f["lo"], axis=1)
        out["hi"] = np.bitwise_or.reduce(f["hi"], axis=1)
    return out


def combine_stats(parts: Sequence[tuple]) -> tuple:
    """Combine (n, mean, m2) triples (Chan's parallel algorithm)."""
    n_tot = 0.0
    mean_tot = 0.0
    m2_tot = 0.0
    for n, mean, m2 in parts:
        if n <= 0:
            continue
        if n_tot == 0:
            n_tot, mean_tot, m2_tot = float(n), float(mean), float(m2)
            continue
        delta = mean - mean_tot
        n_new = n_tot + n
        mean_tot += delta * n / n_new
        m2_tot += m2 + delta * delta * n_tot * n / n_new
        n_tot = n_new
    return n_tot, mean_tot, m2_tot


def raw_stats(x: np.ndarray) -> tuple:
    """(n_valid, mean, m2, min, max) of a raw float array, ignoring NaN."""
    if len(x) == 0:
        return 0, 0.0, 0.0, float("nan"), float("nan")
    f = np.isfinite(x)
    if not f.all():
        x = x[f]
    n = len(x)
    if n == 0:
        return 0, 0.0, 0.0, float("nan"), float("nan")
    xd = x.astype(np.float64)
    mean = float(xd.mean())
    m2 = float(((xd - mean) ** 2).sum())
    return n, mean, m2, float(x.min()), float(x.max())


class PyramidBuilder:
    """Streaming builder: ``feed`` raw samples, complete blocks go to ``sinks``.

    ``sinks[k].append(blocks)`` receives level-k blocks as they complete.
    """

    def __init__(self, sinks: Sequence, with_logic: bool = False) -> None:
        self.sinks = list(sinks)
        self.with_logic = with_logic
        self._tail = np.empty(0, dtype=np.float32)
        self._ltail = np.empty(0, dtype=np.uint8)
        self._carry: List[Optional[Blocks]] = [None] * NUM_LEVELS
        self.samples_fed = 0

    def feed(self, raw: np.ndarray, logic: Optional[np.ndarray] = None) -> None:
        raw = np.asarray(raw, dtype=np.float32)
        if len(raw) == 0:
            return
        self.samples_fed += len(raw)
        if len(self._tail):
            x = np.concatenate((self._tail, raw))
        else:
            x = raw
        lg = None
        if self.with_logic:
            if logic is None:
                logic = np.zeros(len(raw), dtype=np.uint8)
            lg = np.concatenate((self._ltail, logic)) if len(self._ltail) else np.asarray(logic, dtype=np.uint8)
        nb = len(x) // BASE_BLOCK
        cut = nb * BASE_BLOCK
        if nb == 0:
            self._tail = x.copy() if x is raw else x
            if lg is not None:
                self._ltail = lg.copy() if lg is logic else lg
            return
        blocks = blocks_from_raw(x[:cut], lg[:cut] if lg is not None else None)
        self._tail = x[cut:].copy()
        if lg is not None:
            self._ltail = lg[cut:].copy()
        self._push(0, blocks)

    def _push(self, level: int, blocks: Blocks) -> None:
        self.sinks[level].append(blocks)
        if level + 1 >= NUM_LEVELS:
            return
        carry = self._carry[level]
        if carry is not None:
            blocks = {k: np.concatenate((carry[k], blocks[k])) for k in blocks}
        m = len(blocks["mn"]) // FACTOR
        if m:
            grouped = {k: v[: m * FACTOR].reshape(m, FACTOR) for k, v in blocks.items()}
            self._push(level + 1, combine_groups(grouped))
        rest = {k: v[m * FACTOR:].copy() for k, v in blocks.items()}
        self._carry[level] = rest if len(rest["mn"]) else None


def decompose(i0: int, i1: int, num_levels: int = NUM_LEVELS) -> List[tuple]:
    """Split the sample range [i0, i1) into pieces at the coarsest aligned levels.

    Returns ``(level, a, b)`` where ``level == -1`` means raw samples [a, b) and
    ``level >= 0`` means the level-``level`` blocks covering samples [a, b)
    (``a`` and ``b`` are multiples of that level's block size).  At most 7 blocks
    per side per level are needed, so the cost is O(levels), independent of the
    window length.
    """
    pieces: List[tuple] = []
    lo, hi = int(i0), int(i1)
    if hi <= lo:
        return pieces
    lvl = -1
    while lvl + 1 < num_levels:
        bn = BLOCK_SIZES[lvl + 1]
        lo_a = -(-lo // bn) * bn
        hi_a = (hi // bn) * bn
        if lo_a >= hi_a:
            break
        if lo < lo_a:
            pieces.append((lvl, lo, lo_a))
        if hi_a < hi:
            pieces.append((lvl, hi_a, hi))
        lo, hi = lo_a, hi_a
        lvl += 1
    if hi > lo:
        pieces.append((lvl, lo, hi))
    return pieces
