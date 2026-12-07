"""Sleep / active period identification and sleep/active current measurement.

The classification is a heuristic (two-level threshold with hysteresis, threshold
chosen automatically with Otsu's method on log-current unless supplied).  The
*currents* reported for each class are exact statistics of the samples inside the
periods, but *which* samples belong to which class is an estimate - every figure
here is therefore tagged ``Basis.ESTIMATED`` except the overall average.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, List, Optional, Tuple

import numpy as np

from ..core.units import Basis, Quantity
from ..storage.power_stream import PowerStream
from ..storage.pyramid import BLOCK_SIZES, NUM_LEVELS

MIN_SEPARATION_SIGMAS = 8.0      # class medians must differ by >= 8 robust sigmas to call it sleep/active
SLEEP = "sleep"
ACTIVE = "active"


@dataclass
class Period:
    state: str
    t_start_ns: int
    t_end_ns: int
    start_idx: int
    end_idx: int
    run: int
    n_valid: int
    mean_ua: float
    charge_uc: float
    duration_s: float
    exact: bool = True


@dataclass
class ActivityResult:
    threshold_ua: float
    auto_threshold: bool
    separation: float                    # ratio of class means in the auto-threshold fit (>1)
    periods: List[Period] = field(default_factory=list)
    clear_separation: bool = True
    note: str = ""

    def of(self, state: str) -> List[Period]:
        return [p for p in self.periods if p.state == state]

    def summary(self) -> List[Tuple[str, Quantity]]:
        sleep, active = self.of(SLEEP), self.of(ACTIVE)

        def agg(ps):
            n = sum(p.n_valid for p in ps)
            q = sum(p.charge_uc for p in ps)
            t = sum(p.duration_s for p in ps)
            return n, q, t

        out: List[Tuple[str, Quantity]] = []
        est = Basis.ESTIMATED
        out.append(("Threshold", Quantity(self.threshold_ua, "uA", est,
                                          "automatic (Otsu on log current)" if self.auto_threshold else "user-defined")))
        sn, sq, st = agg(sleep)
        an, aq, at = agg(active)
        if st > 0:
            out.append(("Sleep current (mean)", Quantity(sq / st, "uA", est, "mean of samples classified as sleep")))
            out.append(("Sleep current (lowest period mean)", Quantity(min(p.mean_ua for p in sleep), "uA", est)))
            out.append(("Sleep time", Quantity(st, "s", est)))
        if at > 0:
            out.append(("Active current (mean)", Quantity(aq / at, "uA", est, "mean of samples classified as active")))
            out.append(("Active peak period mean", Quantity(max(p.mean_ua for p in active), "uA", est)))
            out.append(("Active time", Quantity(at, "s", est)))
        if st + at > 0:
            out.append(("Duty cycle (active)", Quantity(100.0 * at / (st + at), "%", est)))
            out.append(("Average current", Quantity((sq + aq) / (st + at), "uA", Basis.MEASURED,
                                                    "total charge / total time over classified periods")))
        out.append(("Sleep periods", Quantity(len(sleep), "count", est)))
        out.append(("Active periods", Quantity(len(active), "count", est)))
        if len(active) >= 2:
            starts = np.array([p.t_start_ns for p in active], dtype=np.float64)
            out.append(("Mean wake interval", Quantity(float(np.mean(np.diff(starts))) / 1e9, "s", est)))
        return out


def otsu_log_threshold(values: np.ndarray, bins: int = 256) -> Tuple[Optional[float], float]:
    """Threshold (in the input units) separating two clusters of positive currents.

    Returns (threshold or None, ratio of the two class means). ``None`` if the
    data is a single cluster.
    """
    v = values[np.isfinite(values) & (values > 0)]
    if len(v) < 16:
        return None, 1.0
    lv = np.log10(v)
    lo, hi = float(lv.min()), float(lv.max())
    if hi - lo < 0.15:                      # < ~40 % spread: one cluster
        return None, 1.0
    hist, edges = np.histogram(lv, bins=bins, range=(lo, hi))
    p = hist.astype(np.float64) / hist.sum()
    centers = (edges[:-1] + edges[1:]) / 2
    w0 = np.cumsum(p)
    w1 = 1.0 - w0
    m0 = np.cumsum(p * centers) / np.where(w0 > 0, w0, 1)
    mt = (p * centers).sum()
    m1 = (mt - np.cumsum(p * centers)) / np.where(w1 > 0, w1, 1)
    var_b = w0 * w1 * (m0 - m1) ** 2
    # Every threshold inside an empty gap between the clusters scores identically; take the
    # middle of that maximal plateau (the geometric midpoint of the gap), not its first bin.
    best = float(var_b.max())
    plateau = np.flatnonzero(var_b >= best * (1 - 1e-9))
    k0 = int(plateau[0])
    run_end = k0
    for k in plateau[1:]:
        if int(k) == run_end + 1:
            run_end = int(k)
        else:
            break
    thr_log = centers[(k0 + run_end) // 2]
    below, above = lv[lv <= thr_log], lv[lv > thr_log]
    if len(below) == 0 or len(above) == 0:
        return None, 1.0
    ratio = 10 ** (float(above.mean()) - float(below.mean()))
    # A split of one noisy level also looks "bimodal" on a log axis (values near zero span decades).
    # Require the classes to be separated in the linear domain by many robust standard deviations.
    lo_v, hi_v = v[lv <= thr_log], v[lv > thr_log]
    mad = lambda a: 1.4826 * float(np.median(np.abs(a - np.median(a))))
    sep = (float(np.median(hi_v)) - float(np.median(lo_v))) / (mad(lo_v) + mad(hi_v) + 1e-12)
    if sep < MIN_SEPARATION_SIGMAS:
        return None, 1.0
    return float(10 ** thr_log), ratio


def _hysteresis(y: np.ndarray, lo: float, hi: float) -> np.ndarray:
    """Vectorised Schmitt trigger: 1 while 'active'. NaN keeps the previous state."""
    ev = np.full(len(y), -1, dtype=np.int8)
    ev[y > hi] = 1
    ev[y < lo] = 0
    idx = np.where(ev >= 0, np.arange(len(y)), 0)
    np.maximum.accumulate(idx, out=idx)
    state = ev[idx]
    first = int(np.argmax(ev >= 0)) if (ev >= 0).any() else 0
    state[:first] = ev[first] if (ev >= 0).any() else 0
    state[state < 0] = 0
    return state.astype(np.int8)


def _enforce_min_duration(state: np.ndarray, min_len: int) -> np.ndarray:
    """Flip runs shorter than ``min_len`` to their neighbours' state."""
    if min_len <= 1 or len(state) == 0:
        return state
    for _ in range(4):
        d = np.flatnonzero(np.diff(state)) + 1
        starts = np.concatenate(([0], d))
        ends = np.concatenate((d, [len(state)]))
        lens = ends - starts
        short = np.flatnonzero(lens < min_len)
        if len(short) == 0:
            break
        for r in short:
            # flip to the state of the longer neighbour
            left = lens[r - 1] if r > 0 else -1
            right = lens[r + 1] if r + 1 < len(lens) else -1
            if left < 0 and right < 0:
                continue
            state[starts[r]:ends[r]] = state[starts[r - 1]] if left >= right else state[starts[r + 1]]
    return state


def _refine_boundary(stream: PowerStream, b: int, unit: int, rising: bool, thr: float) -> int:
    """Snap a block-resolution state change at sample ``b`` to the exact threshold crossing."""
    a0, a1 = b - unit, b + unit
    if a0 < stream.raw.start:
        return b
    x = stream.read_raw_idx(a0, a1)
    if len(x) == 0:
        return b
    above = np.flatnonzero(x > thr)
    if len(above) == 0:
        return b
    return int(a0 + (above[0] if rising else above[-1] + 1))


def window_series(stream: PowerStream, t0_ns: float, t1_ns: float, max_points: int = 3_000_000,
                  cancel: Optional[Callable[[], bool]] = None) -> Optional[List[tuple]]:
    """The current of [t0, t1] as one series per run of the stream: ``(run_index, run, first_sample_index, unit, y, n)`` - ``y`` the current in uA at
    one value per ``unit`` samples (raw samples when the window has at most ``max_points``, else block means of one pyramid level chosen for the whole
    window) and ``n`` the valid samples behind each value. None when the window holds nothing (or ``cancel`` said stop)."""
    with stream.lock:
        ranges = list(stream._runs_in(t0_ns, t1_ns))
    if not ranges:
        return None
    # one level for the whole window so the threshold fit is global
    total = sum(i1 - i0 for _, _, i0, i1 in ranges)
    level = -1
    for k in range(NUM_LEVELS):
        if total / BLOCK_SIZES[k] <= max_points:
            level = k
            break
    if total <= max_points:
        level = -1
    series = []
    for ri, run, i0, i1 in ranges:
        if cancel is not None and cancel():
            return None
        if level < 0:
            x = stream.read_raw_idx(i0, i1)
            series.append((ri, run, max(i0, stream.raw.start), 1, x.astype(np.float64), np.isfinite(x).astype(np.float64)))
        else:
            B = BLOCK_SIZES[level]
            a, f = stream.read_level_fields(level, ("mean", "n"), -(-i0 // B), i1 // B)
            if len(f["n"]) == 0:
                continue
            m = f["mean"].astype(np.float64)
            n = f["n"].astype(np.float64)
            m = np.where(n > 0, m, np.nan)
            series.append((ri, run, a * B, B, m, n))
    return series or None


def segment_activity(stream: PowerStream, t0_ns: float, t1_ns: float, *, threshold_ua: Optional[float] = None,
                     hysteresis: float = 0.25, min_duration_s: float = 0.0005, max_points: int = 3_000_000,
                     cancel: Optional[Callable[[], bool]] = None) -> Optional[ActivityResult]:
    """Classify [t0, t1] into sleep/active periods."""
    series = window_series(stream, t0_ns, t1_ns, max_points, cancel)
    if not series:
        return None
    allv = np.concatenate([s[4] for s in series])
    auto = threshold_ua is None
    ratio = 1.0
    clear = True
    note = ""
    if auto:
        thr, ratio = otsu_log_threshold(allv)
        if thr is None or ratio < 3.0:
            clear = False
            thr = float(np.nanmax(allv)) * 1.01 if np.isfinite(allv).any() else 0.0
            note = "No clear sleep/active separation (one current level); everything is classed as sleep."
        threshold_ua = thr
    lo, hi = threshold_ua * (1 - hysteresis), threshold_ua * (1 + hysteresis)
    min_len_s = min_duration_s
    periods: List[Period] = []
    dt_s = 1.0 / stream.rate_hz
    for ri, run, base_idx, unit, y, n in series:
        state = _hysteresis(y, lo, hi)
        state = _enforce_min_duration(state, max(1, int(round(min_len_s * stream.rate_hz / unit))))
        d = np.flatnonzero(np.diff(state)) + 1
        starts = np.concatenate(([0], d))
        ends = np.concatenate((d, [len(state)]))
        exact_ok = len(starts) <= 3000
        # boundaries in sample units; refine block-resolution edges to the exact sample where raw is retained
        bounds = [base_idx + int(s) * unit for s in starts] + [base_idx + int(ends[-1]) * unit]
        if unit > 1 and exact_ok:
            for j in range(1, len(starts)):
                bounds[j] = _refine_boundary(stream, bounds[j], unit, bool(state[starts[j]]), threshold_ua)
        for j, (s, e) in enumerate(zip(starts, ends)):
            a_idx = bounds[j]
            b_idx = bounds[j + 1]
            if b_idx <= a_idx:
                continue
            if exact_ok:
                nv, mean, _m2, _mn, _mx, _nt, _tr = stream.stats_idx(a_idx, b_idx)
            else:
                seg = y[s:e]
                w = n[s:e] if unit > 1 else np.isfinite(seg).astype(np.float64)
                nv = float(w.sum())
                mean = float(np.nansum(seg * w) / nv) if nv else float("nan")
            if nv <= 0:
                continue
            periods.append(Period(
                state=ACTIVE if state[s] else SLEEP,
                t_start_ns=int(run.index_to_time(a_idx, stream.dt_ns)),
                t_end_ns=int(run.index_to_time(max(a_idx, b_idx - 1), stream.dt_ns)),
                start_idx=a_idx, end_idx=b_idx, run=ri, n_valid=int(nv), mean_ua=float(mean),
                charge_uc=float(mean * nv * dt_s), duration_s=(b_idx - a_idx) * dt_s, exact=exact_ok))
    periods.sort(key=lambda p: p.t_start_ns)
    return ActivityResult(threshold_ua=float(threshold_ua), auto_threshold=auto, separation=ratio,
                          periods=periods, clear_separation=clear, note=note)
