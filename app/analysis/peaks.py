"""Threshold crossing / peak detection with hierarchical block skipping.

The pyramid stores each block's maximum, so a search for samples above a
threshold only descends into blocks whose maximum exceeds it.  Cost is
proportional to the number of peaks, not to the length of the recording, and the
result is sample-exact wherever raw samples are still retained (live ring
buffers keep a bounded raw window; recordings keep everything).  Where only the
pyramid remains the event is reported at block resolution and flagged
``exact=False``.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

import numpy as np

from ..storage.power_stream import PowerStream
from ..storage.pyramid import BLOCK_SIZES, NUM_LEVELS


@dataclass
class Peak:
    t_start_ns: int
    t_end_ns: int
    t_peak_ns: int
    peak_ua: float
    mean_ua: float
    charge_uc: float             # computed: sum of samples above/inside the event x dt
    duration_s: float
    start_idx: int
    end_idx: int
    run: int
    exact: bool = True           # False: located at pyramid block resolution only


def _clip_levels(stream: PowerStream, level: int, b0: int, b1: int) -> Tuple[int, int]:
    s, e = stream.level_range(level)
    return max(b0, s), min(b1, e)


def _descend(stream: PowerStream, level: int, b0: int, b1: int, thr: float,
             cancel: Optional[Callable[[], bool]], out: List[Tuple[int, int, bool]],
             chunk: int = 1 << 20) -> None:
    """Append sample spans (a, b, coarse) that may contain samples > thr.

    ``coarse=True`` means the finer levels for this region have been trimmed from
    a live buffer, so the span is reported at this level's block resolution.
    """
    B = BLOCK_SIZES[level]
    for c0 in range(b0, b1, chunk):
        if cancel is not None and cancel():
            return
        c1 = min(b1, c0 + chunk)
        _s, level_end = stream.level_range(level)
        if c1 > level_end:                                  # not-yet-complete tail: examine at finer resolution
            t0 = max(c0, level_end)
            if level == 0:
                out.append((t0 * B, c1 * B, False))
            else:
                _descend(stream, level - 1, t0 * 8, c1 * 8, thr, cancel, out)
        a, f = stream.read_level_fields(level, ("mx",), c0, c1)     # one consistent snapshot (live rings move)
        mx = f["mx"]
        if len(mx) == 0:
            continue
        cand = np.flatnonzero(mx > thr)
        if len(cand) == 0:
            continue
        brk = np.flatnonzero(np.diff(cand) > 1) + 1
        for grp in np.split(cand, brk):
            g0, g1 = a + int(grp[0]), a + int(grp[-1]) + 1
            if level == 0:
                out.append((g0 * B, g1 * B, False))
                continue
            child_start, _ = stream.level_range(level - 1)
            if g1 * 8 <= child_start:                       # no finer data left for any of these blocks
                out.append((g0 * B, g1 * B, True))
                continue
            split = g0
            if g0 * 8 < child_start:                        # some blocks lost their children
                split = min(g1, -(-child_start // 8))
                out.append((g0 * B, split * B, True))
            if split < g1:
                _descend(stream, level - 1, split * 8, g1 * 8, thr, cancel, out)


def _candidate_spans(stream: PowerStream, i0: int, i1: int, thr: float,
                     cancel: Optional[Callable[[], bool]]) -> List[Tuple[int, int, bool]]:
    """Ordered, merged (start, end, coarse) sample spans of [i0, i1) that might exceed ``thr``."""
    top = NUM_LEVELS - 1
    B = BLOCK_SIZES[top]
    spans: List[Tuple[int, int, bool]] = []
    _descend(stream, top, i0 // B, -(-i1 // B), thr, cancel, spans)
    spans.sort()
    merged: List[List] = []
    for a, b, coarse in spans:
        a, b = max(a, i0), min(b, i1)
        if b <= a:
            continue
        if merged and a <= merged[-1][1] and merged[-1][2] == coarse:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b, coarse])
    return [(a, b, c) for a, b, c in merged]


def _intervals_above(x: np.ndarray, thr: float, base: int) -> List[Tuple[int, int]]:
    m = x > thr                      # NaN compares False
    if not m.any():
        return []
    d = np.diff(m.astype(np.int8), prepend=0, append=0)
    starts = np.flatnonzero(d == 1)
    ends = np.flatnonzero(d == -1)
    return [(base + int(s), base + int(e)) for s, e in zip(starts, ends)]


def find_peaks(stream: PowerStream, t0_ns: float, t1_ns: float, threshold_ua: float, *,
               min_gap_s: float = 0.0, min_duration_s: float = 0.0, max_peaks: int = 100_000,
               cancel: Optional[Callable[[], bool]] = None) -> List[Peak]:
    """Events where current exceeds ``threshold_ua`` inside [t0, t1].

    Consecutive threshold crossings closer than ``min_gap_s`` are merged into one
    event; events shorter than ``min_duration_s`` are dropped.
    """
    dt_s = 1.0 / stream.rate_hz
    gap_samples = int(round(min_gap_s * stream.rate_hz))
    min_samples = int(math.ceil(min_duration_s * stream.rate_hz))
    out: List[Peak] = []
    with stream.lock:
        ranges = list(stream._runs_in(t0_ns, t1_ns))
    for ri, run, i0, i1 in ranges:
        intervals: List[Tuple[int, int, bool]] = []      # (start, end, exact)
        for a, b, coarse in _candidate_spans(stream, i0, i1, threshold_ua, cancel):
            if cancel is not None and cancel():
                return out
            a, b = max(a, i0), min(b, i1)
            if coarse:
                intervals.append((a, b, False))
                continue
            pos = a
            step = 1 << 22
            raw_lo = stream.raw.start
            while pos < b:
                e = min(b, pos + step)
                if e <= raw_lo:
                    # only the pyramid remains here: block resolution, flagged inexact
                    intervals.append((pos, e, False))
                else:
                    s = max(pos, raw_lo)
                    if s > pos:
                        intervals.append((pos, s, False))
                    x = stream.read_raw_idx(s, e)
                    for ia, ib in _intervals_above(x, threshold_ua, s):
                        intervals.append((ia, ib, True))
                pos = e
        # merge touching/near intervals
        merged: List[List] = []
        for a, b, ex in sorted(intervals):
            if merged and a - merged[-1][1] <= max(gap_samples, 0):
                merged[-1][1] = max(merged[-1][1], b)
                merged[-1][2] = merged[-1][2] and ex
            else:
                merged.append([a, b, ex])
        for a, b, ex in merged:
            if (b - a) < max(min_samples, 1):
                continue
            n, mean, m2, mn, mx, n_total, _ = stream.stats_idx(a, b)
            if n == 0:
                continue
            x = stream.read_raw_idx(a, b) if ex and (b - a) <= (1 << 24) else None
            if x is not None and len(x):
                k = int(np.nanargmax(x))
                t_peak = float(run.index_to_time(a + k, stream.dt_ns))
            else:
                t_peak = float(run.index_to_time((a + b) / 2.0, stream.dt_ns))
            out.append(Peak(
                t_start_ns=int(run.index_to_time(a, stream.dt_ns)), t_end_ns=int(run.index_to_time(b - 1, stream.dt_ns)),
                t_peak_ns=int(t_peak), peak_ua=float(mx), mean_ua=float(mean),
                charge_uc=float(mean * n * dt_s), duration_s=(b - a) * dt_s, start_idx=a, end_idx=b, run=ri, exact=ex))
            if len(out) >= max_peaks:
                return out
    return out


def suggest_threshold(stream: PowerStream, t0_ns: float, t1_ns: float) -> Optional[float]:
    """A starting threshold: baseline + a robust spread.  *Estimated*, meant to be edited.

    Uses level-0 block means (<= 2 M blocks) so it is fast on any window.
    """
    with stream.lock:
        ranges = list(stream._runs_in(t0_ns, t1_ns))
    vals = []
    for _ri, _run, i0, i1 in ranges:
        a, b = _clip_levels(stream, 0, -(-i0 // BLOCK_SIZES[0]), i1 // BLOCK_SIZES[0])
        if b > a:
            step = max(1, (b - a) // 2_000_000)
            vals.append(stream.read_level(0, "mean", a, b)[::step])
    if not vals:
        return None
    v = np.concatenate(vals)
    v = v[np.isfinite(v) & (v > 0)]
    if len(v) < 8:
        return None
    med = float(np.median(v))
    mad = float(np.median(np.abs(v - med))) * 1.4826
    hi = float(np.percentile(v, 99.5))
    return med + max(8 * mad, 0.2 * (hi - med), 0.05 * med)
