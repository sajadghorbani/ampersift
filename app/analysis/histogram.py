"""Current-distribution heatmap: for each time column, the percentage of samples in each current bin.

Small windows are computed from raw samples and are exact.  Long windows (or live data whose raw ring no
longer holds the window) use pyramid blocks: each block contributes its mean, weighted by its valid sample
count, plus its *maximum* at a reduced weight - so a one-sample spike still lights up the high-current bins
even though the 64+ sample block it lives in has a low mean.  The result says which source was used.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import numpy as np

from ..storage.power_stream import PowerStream
from ..storage.pyramid import BLOCK_SIZES, NUM_LEVELS

LOG_FLOOR_UA = 1e-3
MAX_WEIGHT_FRACTION = 1.0 / 16.0


@dataclass
class Histogram:
    percent: np.ndarray          # (n_cols, n_bins) float32; each non-empty column sums to 100
    counts: np.ndarray           # (n_cols, n_bins) float64 weights
    t_edges_ns: np.ndarray       # (n_cols + 1,)
    y_edges: np.ndarray          # (n_bins + 1,) in uA (log-spaced when ``log``)
    log: bool
    exact: bool
    n_samples: int
    source: str                  # "raw samples" | "pyramid blocks (mean + max)"


def _bin_index(values: np.ndarray, y_edges: np.ndarray, log: bool) -> np.ndarray:
    n_bins = len(y_edges) - 1
    if log:
        v = np.log10(np.maximum(values, LOG_FLOOR_UA))
        lo, hi = np.log10(y_edges[0]), np.log10(y_edges[-1])
    else:
        v, lo, hi = values, y_edges[0], y_edges[-1]
    idx = np.floor((v - lo) * (n_bins / max(hi - lo, 1e-12))).astype(np.int64)
    return np.clip(idx, 0, n_bins - 1)


def current_histogram(stream: PowerStream, t0_ns: float, t1_ns: float, *, n_cols: int = 240, n_bins: int = 96,
                      y_lo: Optional[float] = None, y_hi: Optional[float] = None, log: bool = False,
                      raw_limit: int = 4_000_000) -> Optional[Histogram]:
    with stream.lock:
        ranges = list(stream._runs_in(t0_ns, t1_ns))
    if not ranges or t1_ns <= t0_ns:
        return None
    if y_lo is None or y_hi is None:
        st = stream.stats(t0_ns, t1_ns)
        if st is None or st.n_valid == 0:
            return None
        lo, hi = st.min_ua, st.max_ua
        if log:
            y_lo = max(lo, LOG_FLOOR_UA) if lo > 0 else LOG_FLOOR_UA
            y_hi = max(hi, y_lo * 10)
        else:
            y_lo = min(0.0, lo)
            y_hi = hi + 0.02 * (hi - y_lo) if hi > y_lo else y_lo + 1.0
    if log:
        y_edges = np.logspace(np.log10(max(y_lo, LOG_FLOOR_UA)), np.log10(y_hi), n_bins + 1)
    else:
        y_edges = np.linspace(y_lo, y_hi, n_bins + 1)
    t_edges = np.linspace(t0_ns, t1_ns, n_cols + 1)
    total = sum(i1 - i0 for _ri, _r, i0, i1 in ranges)
    raw_ok = total <= raw_limit and all(i0 >= stream.raw.start for _ri, _r, i0, _i1 in ranges)
    counts = np.zeros(n_cols * n_bins, dtype=np.float64)
    n_used = 0
    for _ri, run, i0, i1 in ranges:
        edge_idx = np.clip(np.rint(run.time_to_index(t_edges, stream.dt_ns)).astype(np.int64), i0, i1)
        if edge_idx[-1] <= edge_idx[0]:
            continue
        if raw_ok:
            x = stream.read_raw_idx(int(edge_idx[0]), int(edge_idx[-1]))
            col = np.repeat(np.arange(n_cols, dtype=np.int64), np.diff(edge_idx))[: len(x)]
            ok = np.isfinite(x)
            b = _bin_index(x[ok], y_edges, log)
            counts += np.bincount(col[ok] * n_bins + b, minlength=n_cols * n_bins)
            n_used += int(ok.sum())
        else:
            span = int(edge_idx[-1] - edge_idx[0])
            level = next((k for k in range(NUM_LEVELS) if span / BLOCK_SIZES[k] <= raw_limit), NUM_LEVELS - 1)
            B = BLOCK_SIZES[level]
            b0, f = stream.read_level_fields(level, ("mean", "mx", "n"), -(-int(edge_idx[0]) // B),
                                             int(edge_idx[-1]) // B)
            if len(f["n"]) == 0:
                continue
            mean, mx, nv = f["mean"], f["mx"], f["n"].astype(np.float64)
            centers = (np.arange(b0, b0 + len(nv)) + 0.5) * B
            col = np.clip(np.searchsorted(edge_idx, centers, side="right") - 1, 0, n_cols - 1)
            ok = nv > 0
            bm = _bin_index(mean[ok], y_edges, log)
            counts += np.bincount(col[ok] * n_bins + bm, weights=nv[ok], minlength=n_cols * n_bins)
            bx = _bin_index(mx[ok], y_edges, log)
            counts += np.bincount(col[ok] * n_bins + bx, weights=nv[ok] * MAX_WEIGHT_FRACTION, minlength=n_cols * n_bins)
            n_used += int(nv[ok].sum())
    counts = counts.reshape(n_cols, n_bins)
    sums = counts.sum(axis=1, keepdims=True)
    percent = np.where(sums > 0, counts / np.where(sums > 0, sums, 1) * 100.0, 0.0).astype(np.float32)
    return Histogram(percent, counts, t_edges, y_edges, log, raw_ok, n_used,
                     "raw samples" if raw_ok else "pyramid blocks (mean + max)")
