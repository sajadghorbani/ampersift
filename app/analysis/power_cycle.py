"""The duty cycle of a device: how often it wakes, how steady that is, and what one average cycle looks like and costs.

A sensor node that reports every ten seconds draws a pattern that repeats - sleep, wake, listen, transmit, sleep. ``wakes_from_periods`` finds the
wake-ups in the stays of ``power_states.analyze`` (a run of stays above the lowest state, short gaps merged), or they are given (the times of events).
``cycle_intervals`` says how long the cycle is and how much it wanders (the spread of the intervals and a straight-line drift); ``analyze_cycles`` reads
the current of every cycle from its wake-up to the next, gives its charge, mean, peak and energy, the spread of those over the cycles, and the *average
cycle*: the current laid over itself on a common time axis, with the mean, the extremes and the standard deviation at each point. Pure NumPy.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence

import numpy as np

from ..storage.power_stream import PowerStream
from .power_states import StatePeriod

MIN_CYCLES = 3


@dataclass
class Wake:
    """One wake-up: when the current left the lowest state, and when it fell back (``end_ns``; equal to ``t_ns`` for a wake-up that was only given as a time)."""
    t_ns: int
    end_ns: int


def wakes_from_periods(periods: Sequence[StatePeriod], merge_s: float = 0.05) -> List[Wake]:
    """The wake-ups in a list of power-state stays: each run of stays above the lowest state (0) is one, and runs closer than ``merge_s`` seconds are
    joined (a burst inside a longer active stay is not a second wake-up)."""
    runs: List[List[int]] = []
    cur: Optional[List[int]] = None
    for p in sorted(periods, key=lambda p: p.t_start_ns):
        if p.state >= 1:
            if cur is None:
                cur = [p.t_start_ns, p.t_end_ns]
                runs.append(cur)
            else:
                cur[1] = max(cur[1], p.t_end_ns)
        else:
            cur = None
    merged: List[Wake] = []
    for a, b in runs:
        if merged and (a - merged[-1].end_ns) / 1e9 < merge_s:
            merged[-1].end_ns = max(merged[-1].end_ns, b)
        else:
            merged.append(Wake(int(a), int(b)))
    return merged


def cycle_intervals(starts_ns: Sequence[int]) -> Dict[str, Any]:
    """The cycle length from the times of the wake-ups: ``n`` wake-ups, ``period`` (the median interval, s), ``mean``, ``std``, ``min``, ``max`` of the intervals,
    ``jitter_pp`` (max - min), ``drift_ppm`` (how much the interval changes per cycle on a straight-line fit, in parts per million of the period) and the
    ``intervals`` themselves. ``period`` is None with fewer than two wake-ups."""
    t = np.sort(np.asarray(starts_ns, dtype=np.float64)) / 1e9
    out: Dict[str, Any] = {"n": int(len(t)), "period": None, "mean": None, "std": None, "min": None, "max": None, "jitter_pp": None, "drift_ppm": None, "intervals": []}
    if len(t) < 2:
        return out
    d = np.diff(t)
    out.update(period=float(np.median(d)), mean=float(d.mean()), std=float(d.std()), min=float(d.min()), max=float(d.max()), jitter_pp=float(np.ptp(d)), intervals=[float(x) for x in d])
    if len(d) >= 3 and out["period"] > 0:
        slope = np.polyfit(np.arange(len(d)), d, 1)[0]
        out["drift_ppm"] = float(slope / out["period"] * 1e6)
    return out


def _spread(values: List[float]) -> Dict[str, Optional[float]]:
    if not values:
        return {"mean": None, "std": None, "min": None, "max": None}
    a = np.asarray(values, dtype=np.float64)
    return {"mean": float(a.mean()), "std": float(a.std()), "min": float(a.min()), "max": float(a.max())}


def analyze_cycles(stream: PowerStream, wakes: Sequence[Wake], *, pre_s: float = 0.0, voltage_mv: Optional[float] = None, bins: int = 200,
                   limit_ns: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """The cycles between wake-ups (each from ``pre_s`` before one wake-up to ``pre_s`` before the next; the last one as long as the typical cycle, if the
    data reaches that far): per cycle ``t``, ``interval``, ``duration``, ``active`` (how long the device was awake, s), ``charge`` (C), ``mean`` / ``peak`` (A)
    and ``energy`` (J, with a supply voltage); the spread of them over the cycles; the ``interval`` statistics (``cycle_intervals``) and ``profile`` - the
    average cycle on ``bins`` points: ``t`` (s from the wake-up), ``mean``, ``low``, ``high`` (the extremes of the cycles' means), ``std`` (A). All in SI units.
    None with fewer than ``MIN_CYCLES`` wake-ups (there is no cycle to speak of) or without samples."""
    ws = sorted(wakes, key=lambda w: w.t_ns)
    if len(ws) < MIN_CYCLES:
        return None
    iv = cycle_intervals([w.t_ns for w in ws])
    period = iv["period"]
    if not period or period < 20.0 / stream.rate_hz:                                      # (wake-ups a few samples apart are not a cycle)
        return None
    pre = int(pre_s * 1e9)
    end_limit = limit_ns if limit_ns is not None else (stream.time_range() or (0, 0))[1]
    spans = []
    for i, w in enumerate(ws):
        a = w.t_ns - pre
        b = (ws[i + 1].t_ns - pre) if i + 1 < len(ws) else int(a + period * 1e9)
        if b > end_limit and i + 1 >= len(ws):
            continue                                                                    # (the last cycle is not over yet)
        spans.append((w, a, b))
    rows: List[Dict[str, Any]] = []
    grid = np.linspace(-pre_s, period - pre_s, int(bins), endpoint=False) + 0.5 * period / int(bins)
    stack: List[np.ndarray] = []
    for w, a, b in spans:
        ws_ = stream.stats(a, b, voltage_mv)
        if ws_ is None or ws_.n_valid == 0:
            continue
        rows.append({"t": w.t_ns / 1e9, "interval": (b - a) / 1e9, "duration": ws_.duration_s, "active": (w.end_ns - w.t_ns) / 1e9, "charge": ws_.charge_uc * 1e-6,
                     "mean": ws_.mean_ua * 1e-6, "peak": ws_.max_ua * 1e-6, "energy": None if ws_.energy_uj is None else ws_.energy_uj * 1e-6})
        envs = stream.query_envelope(a, b, max(int(bins) * 4, 400))
        if envs:
            t = np.concatenate([e.t_ns for e in envs]).astype(np.float64)
            m = np.concatenate([e.mean for e in envs]).astype(np.float64) * 1e-6
            ok = np.isfinite(m)
            if ok.sum() >= 2:
                stack.append(np.interp(grid, (t[ok] - w.t_ns) / 1e9, m[ok]))
    if len(rows) < MIN_CYCLES:
        return None
    prof = np.vstack(stack) if stack else np.empty((0, len(grid)))
    profile = {"t": [float(x) for x in grid], "mean": [float(x) for x in prof.mean(axis=0)] if len(prof) else [], "low": [float(x) for x in prof.min(axis=0)] if len(prof) else [],
               "high": [float(x) for x in prof.max(axis=0)] if len(prof) else [], "std": [float(x) for x in prof.std(axis=0)] if len(prof) else []}
    out: Dict[str, Any] = {"cycles": rows, "n": len(rows), "interval": {k: iv[k] for k in ("n", "period", "mean", "std", "min", "max", "jitter_pp", "drift_ppm")},
                           "profile": profile, "period": period}
    for key in ("charge", "mean", "peak", "active"):
        out[key] = _spread([r[key] for r in rows])
    energies = [r["energy"] for r in rows if r["energy"] is not None]
    out["energy"] = _spread(energies) if energies else None
    out["average_current"] = float(np.mean([r["mean"] for r in rows]))
    out["duty"] = float(np.mean([r["active"] for r in rows]) / period) if period > 0 else None
    return out
