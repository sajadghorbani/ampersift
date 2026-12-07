"""PowerStream: raw current samples + multiresolution pyramid + time map.

One stream per PPK2 (or simulated) device.  The same class serves live data
(bounded ring buffers - memory never grows) and recorded data (read-only
memory-mapped files), so charts and analysis do not care where data lives.

Index space
    Samples are numbered 0,1,2,... in arrival order for the lifetime of the
    stream.  Samples the hardware/driver dropped *with a known count* are
    represented by NaN samples so the index <-> time grid stays uniform.

Runs
    A stream is a sequence of *runs*: contiguous stretches with one continuous
    time map.  A new run starts on (re)connect, when a time-uncertain loss is
    detected, or when a recording is resumed.  Between runs there is a time gap
    that charts render as a break.

Time map
    Within a run, sample ``i`` is at ``t(i)`` obtained by interpolating a sparse
    table of (index, time) anchors; between/after anchors the nominal sample
    period is used.  Anchors come from the clock-synchronisation layer so
    device-clock drift against the host monotonic clock is tracked.
"""
from __future__ import annotations

import math
import threading
from collections import deque
from dataclasses import dataclass
from typing import Deque, Iterator, List, Optional, Tuple

import numpy as np

from ..core.ringarray import GrowArray, RingArray
from ..core.units import Basis, Quantity
from .levels import RingLevel
from .pyramid import (BASE_BLOCK, BLOCK_SIZES, NUM_LEVELS, PyramidBuilder, combine_stats,
                      decompose, raw_stats)

ANCHOR_TOL_NS = 20_000          # add an anchor when the time map deviates by > 20 us
ANCHOR_MAX_SPAN_S = 1.0         # ...or at least once per second


class Run:
    """A contiguous stretch of samples sharing one continuous time map."""

    def __init__(self, first_idx: int, reason: str = "start") -> None:
        self.first_idx = int(first_idx)
        self.end_idx: Optional[int] = None   # exclusive; None while the run is open
        self.reason = reason
        self.a_idx = GrowArray(np.int64, 64)
        self.a_t = GrowArray(np.int64, 64)
        self._f64_cache: Optional[tuple] = None   # ((offset, len_idx, len_t), idx float64, t float64)

    def _anchors_f64(self) -> Tuple[np.ndarray, np.ndarray]:
        """Anchor tables as float64, converted once per change (anchors are append-only / head-trimmed)."""
        iv, tv = self.a_idx.view(), self.a_t.view()
        key = (self.a_idx.offset, len(iv), len(tv))
        c = self._f64_cache
        if c is not None and c[0] == key:
            return c[1], c[2]
        ia, ta = iv.astype(np.float64), tv.astype(np.float64)
        self._f64_cache = (key, ia, ta)
        return ia, ta

    def add_anchor(self, idx: int, t_ns: int, dt_ns: float, rate_hz: float) -> None:
        n = len(self.a_idx)
        if n == 0:
            self.a_idx.append(np.int64(idx))
            self.a_t.append(np.int64(t_ns))
            return
        last_i = int(self.a_idx.view()[-1])
        last_t = int(self.a_t.view()[-1])
        if idx <= last_i:
            return
        t_ns = max(int(t_ns), last_t + 1)
        predicted = last_t + (idx - last_i) * dt_ns
        if abs(t_ns - predicted) > ANCHOR_TOL_NS or (idx - last_i) >= rate_hz * ANCHOR_MAX_SPAN_S:
            self.a_idx.append(np.int64(idx))
            self.a_t.append(np.int64(t_ns))

    def trim(self, earliest_idx: int) -> None:
        """Drop anchors that can no longer influence retained samples."""
        ia = self.a_idx.view()
        if len(ia) < 3:
            return
        k = int(np.searchsorted(ia, earliest_idx, side="right")) - 1
        if k > 0:
            self.a_idx.trim_head(k)
            self.a_t.trim_head(k)

    @property
    def has_time(self) -> bool:
        return len(self.a_idx) > 0

    def index_to_time(self, idx, dt_ns: float) -> np.ndarray:
        ia, ta = self._anchors_f64()
        x = np.asarray(idx, dtype=np.float64)
        scalar = x.ndim == 0
        x = np.atleast_1d(x)
        t = np.interp(x, ia, ta)
        left = x < ia[0]
        if left.any():
            t[left] = ta[0] + (x[left] - ia[0]) * dt_ns
        right = x > ia[-1]
        if right.any():
            t[right] = ta[-1] + (x[right] - ia[-1]) * dt_ns
        return t[0] if scalar else t

    def time_to_index(self, t_ns, dt_ns: float) -> np.ndarray:
        ia, ta = self._anchors_f64()
        x = np.asarray(t_ns, dtype=np.float64)
        scalar = x.ndim == 0
        x = np.atleast_1d(x)
        i = np.interp(x, ta, ia)
        left = x < ta[0]
        if left.any():
            i[left] = ia[0] + (x[left] - ta[0]) / dt_ns
        right = x > ta[-1]
        if right.any():
            i[right] = ia[-1] + (x[right] - ta[-1]) / dt_ns
        return i[0] if scalar else i

    def to_dict(self) -> dict:
        return {
            "first_idx": self.first_idx, "end_idx": self.end_idx, "reason": self.reason,
            "a_idx": self.a_idx.view().tolist(), "a_t": self.a_t.view().tolist(),
        }

    @staticmethod
    def from_dict(d: dict) -> "Run":
        r = Run(d["first_idx"], d.get("reason", ""))
        r.end_idx = d.get("end_idx")
        if d.get("a_idx"):
            r.a_idx.append(np.asarray(d["a_idx"], dtype=np.int64))
            r.a_t.append(np.asarray(d["a_t"], dtype=np.int64))
        return r


@dataclass
class LossNote:
    t_start_ns: int
    t_end_ns: int
    n_samples: int
    exact: bool          # True: sample count and position known; False: estimated from timing
    reason: str = ""


@dataclass
class Envelope:
    """Decimated view of one run: peak-preserving min/max plus mean per column."""
    t_ns: np.ndarray
    mn: np.ndarray
    mx: np.ndarray
    mean: np.ndarray
    level: int                  # -1 = raw samples (no reduction), 0.. = pyramid level
    run_index: int
    samples_per_point: float


@dataclass
class WindowStats:
    t0_ns: int
    t1_ns: int
    n_total: int                # samples spanned (valid + lost)
    n_valid: int
    n_lost: int
    rate_hz: float
    min_ua: float
    max_ua: float
    mean_ua: float
    std_ua: float
    duration_s: float           # sample-clock duration (n_total / rate)
    charge_uc: float            # mean * valid duration
    voltage_mv: Optional[float]
    voltage_basis: Optional[str]    # "set" | "assumed" | None
    energy_uj: Optional[float]
    truncated: bool             # part of the window was outside retained live data

    def quantities(self) -> List[Tuple[str, Quantity]]:
        q = [
            ("Duration", Quantity(self.duration_s, "s", Basis.MEASURED, "sample count / sample rate")),
            ("Samples", Quantity(self.n_valid, "count", Basis.MEASURED)),
            ("Lost samples", Quantity(self.n_lost, "count", Basis.MEASURED)),
            ("Min", Quantity(self.min_ua, "uA", Basis.MEASURED)),
            ("Max", Quantity(self.max_ua, "uA", Basis.MEASURED)),
            ("Mean", Quantity(self.mean_ua, "uA", Basis.MEASURED)),
            ("Std dev", Quantity(self.std_ua, "uA", Basis.MEASURED, "population standard deviation")),
            ("Charge", Quantity(self.charge_uc, "uC", Basis.COMPUTED, "mean current x valid duration")),
        ]
        if self.energy_uj is not None:
            note = {"set": "assumes the configured source voltage is applied to the DUT",
                    "assumed": "assumes the user-entered supply voltage"}.get(self.voltage_basis or "", "")
            q.append(("Energy", Quantity(self.energy_uj, "uJ", Basis.ESTIMATED,
                                         f"charge x {self.voltage_mv:.0f} mV; {note}")))
        return q


class PowerStream:
    def __init__(
        self,
        source_id: str,
        name: str,
        rate_hz: float,
        *,
        retention_s: float = 120.0,
        overview_s: float = 8 * 3600.0,
        with_logic: bool = False,
        voltage_mv: Optional[float] = None,
        voltage_basis: Optional[str] = None,
        color: str = "#4aa3ff",
        raw=None,
        logic=None,
        levels: Optional[list] = None,
        runs: Optional[List[Run]] = None,
        losses: Optional[List[LossNote]] = None,
        meta: Optional[dict] = None,
    ) -> None:
        self.source_id = source_id
        self.name = name
        self.rate_hz = float(rate_hz)
        self.dt_ns = 1e9 / self.rate_hz
        self.color = color
        self.with_logic = with_logic
        self.voltage_mv = voltage_mv
        self.voltage_basis = voltage_basis
        self.voltage_initial_mv = voltage_mv                     # the supply before any programmed step
        self.voltage_steps: List[Tuple[int, float]] = []       # (session ns, mV) every time the output voltage was set
        self.meta = meta or {}
        self.lock = threading.RLock()
        self.version = 0
        self.read_only = raw is not None
        self.losses: Deque[LossNote] = deque(maxlen=10_000)
        if losses:
            self.losses.extend(losses)
        self._listeners: list = []
        self._trim_counter = 0

        if raw is not None:
            self.raw = raw
            self.logic = logic
            self.levels = levels or []
            self.runs: List[Run] = runs or []
            self.builder = None
        else:
            cap = max(BASE_BLOCK * 4, int(retention_s * self.rate_hz))
            self.raw = RingArray(cap, np.float32)
            self.logic = RingArray(cap, np.uint8) if with_logic else None
            self.levels = []
            for k in range(NUM_LEVELS):
                ret_k = min(retention_s * (8 ** k), max(overview_s, retention_s))
                blocks = max(512, int(math.ceil(ret_k * self.rate_hz / BLOCK_SIZES[k])))
                self.levels.append(RingLevel(blocks, with_logic))
            self.builder = PyramidBuilder(self.levels, with_logic)
            self.runs = []

    # ------------------------------------------------------------------ writer
    def add_listener(self, listener) -> None:
        self._listeners.append(listener)

    def remove_listener(self, listener) -> None:
        if listener in self._listeners:
            self._listeners.remove(listener)

    def _notify(self, name: str, *args) -> None:
        """Call listeners; one that fails must never break acquisition or skip the caller's bookkeeping."""
        for lst in list(self._listeners):
            try:
                getattr(lst, name)(self, *args)
            except Exception:
                pass

    def begin_run(self, t_ns: int, reason: str = "connect") -> None:
        """Start a new run at the current write position."""
        if self.read_only:
            raise RuntimeError("stream is read-only")
        with self.lock:
            end = self.raw.end
            if self.runs and self.runs[-1].first_idx == end and not self.runs[-1].has_time:
                self.runs[-1].reason = reason     # previous run is still empty: reuse it
            else:
                if self.runs:
                    self.runs[-1].end_idx = end
                self.runs.append(Run(end, reason))
            self.version += 1
        self._notify("on_run_begin", t_ns, reason)

    def append(self, current: np.ndarray, logic: Optional[np.ndarray], t_first_ns: int) -> None:
        """Append decoded samples; ``t_first_ns`` is the time of the first sample."""
        if self.read_only:
            raise RuntimeError("stream is read-only")
        n = len(current)
        if n == 0:
            return
        current = np.ascontiguousarray(current, dtype=np.float32)
        if self.with_logic:
            logic = np.zeros(n, dtype=np.uint8) if logic is None else np.ascontiguousarray(logic, dtype=np.uint8)
        else:
            logic = None
        if not self.runs:
            self.begin_run(t_first_ns, "start")
        with self.lock:
            idx0 = self.raw.end
            self.runs[-1].add_anchor(idx0, t_first_ns, self.dt_ns, self.rate_hz)
            self.raw.append(current)
            if logic is not None:
                self.logic.append(logic)
            self.builder.feed(current, logic)
            self.version += 1
            self._trim_counter += 1
            if self._trim_counter >= 64:
                self._trim_counter = 0
                self._trim_locked()
        self._notify("on_samples", idx0, current, logic, t_first_ns)

    def append_gap(self, n: int, t_ns: int = 0, exact: bool = True, reason: str = "") -> None:
        """Insert ``n`` lost samples (NaN) so the uniform time grid is preserved."""
        if n <= 0 or self.read_only:
            return
        if not self.runs:
            self.begin_run(t_ns, "start")
        with self.lock:
            idx0 = self.raw.end
            step = 1 << 18
            remaining = n
            while remaining > 0:
                m = min(remaining, step)
                nan = np.full(m, np.nan, dtype=np.float32)
                lg = np.zeros(m, dtype=np.uint8) if self.with_logic else None
                self.raw.append(nan)
                if lg is not None:
                    self.logic.append(lg)
                self.builder.feed(nan, lg)
                remaining -= m
            t_start = int(self.runs[-1].index_to_time(idx0, self.dt_ns)) if self.runs[-1].has_time else t_ns
            note = LossNote(t_start, int(t_start + n * self.dt_ns), int(n), exact, reason)
            self.losses.append(note)
            self.version += 1
        self._notify("on_gap", idx0, n)
        self._notify("on_loss", note)

    def note_loss(self, t_start_ns: int, t_end_ns: int, n: int, exact: bool, reason: str = "") -> None:
        """Record a loss that did not insert samples (e.g. estimated from timing)."""
        note = LossNote(int(t_start_ns), int(t_end_ns), int(n), exact, reason)
        with self.lock:
            self.losses.append(note)
            self.version += 1
        self._notify("on_loss", note)

    def _earliest_locked(self) -> int:
        e = self.raw.start
        for k, lvl in enumerate(self.levels):
            if lvl.end > lvl.start:
                e = min(e, lvl.start * BLOCK_SIZES[k])
        return e

    def _trim_locked(self) -> None:
        earliest = self._earliest_locked()
        while self.runs and self.runs[0].end_idx is not None and self.runs[0].end_idx <= earliest:
            self.runs.pop(0)
        for r in self.runs:
            r.trim(earliest)

    # ------------------------------------------------------------- properties
    @property
    def total_samples(self) -> int:
        return self.raw.end

    def _run_range(self, run: Run) -> Tuple[int, int]:
        end = run.end_idx if run.end_idx is not None else self.raw.end
        return run.first_idx, end

    def time_range(self) -> Optional[Tuple[int, int]]:
        """(first, last) sample time in session ns over retained data, or None."""
        with self.lock:
            runs = [r for r in self.runs if r.has_time and self._run_range(r)[1] > self._run_range(r)[0]]
            if not runs:
                return None
            earliest = self._earliest_locked()
            r0, r1 = runs[0], runs[-1]
            a = max(self._run_range(r0)[0], earliest)
            b = self._run_range(r1)[1] - 1
            return int(r0.index_to_time(a, self.dt_ns)), int(r1.index_to_time(b, self.dt_ns))

    def run_time_spans(self) -> List[Tuple[int, int, str]]:
        with self.lock:
            out = []
            earliest = self._earliest_locked()
            for r in self.runs:
                if not r.has_time:
                    continue
                a, b = self._run_range(r)
                a = max(a, earliest)
                if b <= a:
                    continue
                out.append((int(r.index_to_time(a, self.dt_ns)), int(r.index_to_time(b - 1, self.dt_ns)), r.reason))
            return out

    def locate(self, t_ns: float) -> Optional[Tuple[Run, float]]:
        """Run and (fractional) sample index nearest to ``t_ns``."""
        with self.lock:
            best = None
            earliest = self._earliest_locked()
            for r in self.runs:
                if not r.has_time:
                    continue
                a, b = self._run_range(r)
                a = max(a, earliest)
                if b <= a:
                    continue
                ta = float(r.index_to_time(a, self.dt_ns))
                tb = float(r.index_to_time(b - 1, self.dt_ns))
                if ta <= t_ns <= tb:
                    return r, float(r.time_to_index(t_ns, self.dt_ns))
                d = min(abs(t_ns - ta), abs(t_ns - tb))
                if best is None or d < best[0]:
                    idx = a if abs(t_ns - ta) <= abs(t_ns - tb) else b - 1
                    best = (d, r, float(idx))
            return None if best is None else (best[1], best[2])

    def index_at(self, t_ns: float) -> Optional[int]:
        loc = self.locate(t_ns)
        return None if loc is None else int(round(loc[1]))

    def time_at(self, idx: int) -> Optional[float]:
        with self.lock:
            for r in self.runs:
                a, b = self._run_range(r)
                if a <= idx < max(b, a + 1) and r.has_time:
                    return float(r.index_to_time(idx, self.dt_ns))
            return None

    # -------------------------------------------------------------- reading
    def _runs_in(self, t0_ns: float, t1_ns: float) -> List[Tuple[int, Run, int, int]]:
        """(run_number, run, i0, i1) with sample ranges clipped to run & retained data."""
        out = []
        earliest = self._earliest_locked() if not self.read_only else 0
        for ri, r in enumerate(self.runs):
            if not r.has_time:
                continue
            a, b = self._run_range(r)
            a = max(a, earliest)
            if b <= a:
                continue
            ta = float(r.index_to_time(a, self.dt_ns))
            tb = float(r.index_to_time(b - 1, self.dt_ns))
            if tb < t0_ns or ta > t1_ns:
                continue
            # samples whose time lies inside [t0, t1]: no extra sample at either edge (1/1000 sample tolerance
            # absorbs float rounding of exactly-aligned windows)
            lo = int(max(a, math.ceil(float(r.time_to_index(max(t0_ns, ta), self.dt_ns)) - 1e-3)))
            hi = int(min(b, math.floor(float(r.time_to_index(min(t1_ns, tb), self.dt_ns)) + 1e-3) + 1))
            if hi > lo:
                out.append((ri, r, lo, hi))
        return out

    def query_envelope(self, t0_ns: float, t1_ns: float, max_points: int = 2000) -> List[Envelope]:
        """Peak-preserving decimated view of [t0, t1]; one Envelope per run."""
        max_points = max(8, int(max_points))
        out: List[Envelope] = []
        with self.lock:
            for ri, run, i0, i1 in self._runs_in(t0_ns, t1_ns):
                env = self._envelope_range(ri, run, i0, i1, max_points)
                if env is not None and len(env.t_ns):
                    out.append(env)
        return out

    def _envelope_range(self, ri: int, run: Run, i0: int, i1: int, max_points: int) -> Optional[Envelope]:
        n = i1 - i0
        # coarsest level whose block is not larger than one display column
        level = -1
        for k in range(NUM_LEVELS - 1, -1, -1):
            if BLOCK_SIZES[k] <= n / max_points:
                level = k
                break
        if level >= 0:
            lvl = self.levels[level]
            B = BLOCK_SIZES[level]
            b0 = max(-(-i0 // B), lvl.start)
            b1 = min(i1 // B, lvl.end)
            if b1 > b0:
                mn = lvl.read("mn", b0, b1).astype(np.float32)
                mx = lvl.read("mx", b0, b1).astype(np.float32)
                cnt = lvl.read("n", b0, b1)
                mean = lvl.read("mean", b0, b1).astype(np.float32)
                mean = np.where(cnt > 0, mean, np.float32(np.nan))
                centers = (np.arange(b0, b1, dtype=np.float64) + 0.5) * B
                t = run.index_to_time(centers, self.dt_ns)
                return Envelope(t, mn, mx, mean, level, ri, float(B))
            level = -1
        # raw path
        x = self.raw.read(i0, i1)
        if len(x) == 0:
            return None
        i0 = max(i0, self.raw.start)
        m = len(x)
        if m <= max_points:
            t = run.index_to_time(np.arange(i0, i0 + m, dtype=np.float64), self.dt_ns)
            return Envelope(t, x.copy(), x.copy(), x.copy(), -1, ri, 1.0)
        k = int(math.ceil(m / max_points))
        cols = m // k
        head = np.asarray(x[: cols * k]).reshape(cols, k)
        mn = np.fmin.reduce(head, axis=1)
        mx = np.fmax.reduce(head, axis=1)
        fin = np.isfinite(head)
        cnt = fin.sum(axis=1)
        mean = np.where(fin, head, 0.0).sum(axis=1, dtype=np.float64) / np.maximum(cnt, 1)
        mean = np.where(cnt > 0, mean, np.nan).astype(np.float32)
        centers = i0 + np.arange(cols, dtype=np.float64) * k + k / 2.0
        if m - cols * k >= max(1, k // 2):
            tail = np.asarray(x[cols * k:])
            tmn = np.fmin.reduce(tail) if len(tail) else np.nan
            tmx = np.fmax.reduce(tail) if len(tail) else np.nan
            ft = np.isfinite(tail)
            tmean = float(tail[ft].mean()) if ft.any() else np.nan
            mn = np.append(mn, np.float32(tmn))
            mx = np.append(mx, np.float32(tmx))
            mean = np.append(mean, np.float32(tmean))
            centers = np.append(centers, i0 + cols * k + (m - cols * k) / 2.0)
        t = run.index_to_time(centers, self.dt_ns)
        return Envelope(t, mn.astype(np.float32), mx.astype(np.float32), mean, -1, ri, float(k))

    def logic_columns(self, t0_ns: float, t1_ns: float, max_points: int = 2000) -> List[dict]:
        """Per-run logic summary: {'t': ns, 'lo': AND bits, 'hi': OR bits, 'raw': bool}."""
        if not self.with_logic:
            return []
        out = []
        with self.lock:
            for ri, run, i0, i1 in self._runs_in(t0_ns, t1_ns):
                n = i1 - i0
                level = -1
                for k in range(NUM_LEVELS - 1, -1, -1):
                    if BLOCK_SIZES[k] <= n / max_points:
                        level = k
                        break
                if level >= 0:
                    lvl = self.levels[level]
                    B = BLOCK_SIZES[level]
                    b0 = max(-(-i0 // B), lvl.start)
                    b1 = min(i1 // B, lvl.end)
                    if b1 > b0:
                        centers = (np.arange(b0, b1, dtype=np.float64) + 0.5) * B
                        out.append({"t": run.index_to_time(centers, self.dt_ns),
                                    "lo": lvl.read("lo", b0, b1).copy(), "hi": lvl.read("hi", b0, b1).copy(),
                                    "raw": False, "run": ri})
                        continue
                lg = self.logic.read(i0, i1)
                if len(lg) == 0:
                    continue
                i0c = max(i0, self.logic.start)
                if len(lg) > max_points:
                    k = int(math.ceil(len(lg) / max_points))
                    cols = len(lg) // k
                    head = np.asarray(lg[: cols * k]).reshape(cols, k)
                    lo = np.bitwise_and.reduce(head, axis=1)
                    hi = np.bitwise_or.reduce(head, axis=1)
                    centers = i0c + np.arange(cols, dtype=np.float64) * k + k / 2.0
                    out.append({"t": run.index_to_time(centers, self.dt_ns), "lo": lo, "hi": hi,
                                "raw": False, "run": ri})
                else:
                    t = run.index_to_time(np.arange(i0c, i0c + len(lg), dtype=np.float64), self.dt_ns)
                    out.append({"t": t, "lo": np.asarray(lg).copy(), "hi": np.asarray(lg).copy(),
                                "raw": True, "run": ri})
        return out

    def read_raw_idx(self, i0: int, i1: int) -> np.ndarray:
        with self.lock:
            return np.asarray(self.raw.read(i0, i1))

    def read_logic_idx(self, i0: int, i1: int) -> Optional[np.ndarray]:
        if not self.with_logic:
            return None
        with self.lock:
            return np.asarray(self.logic.read(i0, i1))

    def read_level_fields(self, level: int, fields, b0: int, b1: int):
        """Several fields of one level as a consistent snapshot: ``(effective_b0, {field: array})``.

        All arrays have the same length and start at ``effective_b0`` (``b0`` clipped to the retained blocks).
        Reading fields with separate calls races with the writer on live rings (the head moves between calls).
        """
        with self.lock:
            lvl = self.levels[level]
            a, b = max(int(b0), lvl.start), min(int(b1), lvl.end)
            if b <= a:
                return a, {f: np.empty(0) for f in fields}
            return a, {f: np.array(lvl.read(f, a, b)) for f in fields}

    def read_level(self, level: int, field: str, b0: int, b1: int) -> np.ndarray:
        with self.lock:
            return np.asarray(self.levels[level].read(field, b0, b1))

    def level_range(self, level: int) -> Tuple[int, int]:
        lvl = self.levels[level]
        return lvl.start, lvl.end

    def iter_raw(self, t0_ns: float, t1_ns: float, chunk: int = 1 << 20
                 ) -> Iterator[Tuple[np.ndarray, np.ndarray, Optional[np.ndarray], int]]:
        """Yield (t_ns, current_uA, logic|None, run_number) chunks of raw samples."""
        with self.lock:
            ranges = [(ri, r, a, b) for ri, r, a, b in self._runs_in(t0_ns, t1_ns)]
        for ri, run, a, b in ranges:
            pos = a
            while pos < b:
                end = min(b, pos + chunk)
                with self.lock:
                    x = np.asarray(self.raw.read(pos, end)).copy()
                    lg = np.asarray(self.logic.read(pos, end)).copy() if self.with_logic else None
                    p0 = max(pos, self.raw.start)
                    t = run.index_to_time(np.arange(p0, p0 + len(x), dtype=np.float64), self.dt_ns)
                if len(x):
                    # trim to the exact requested time window
                    sel = (t >= t0_ns) & (t <= t1_ns)
                    if not sel.all():
                        x, t = x[sel], t[sel]
                        lg = lg[sel] if lg is not None else None
                    if len(x):
                        yield t, x, lg, ri
                pos = end

    def sample_near(self, t_ns: float) -> Optional[Tuple[float, float, float, float]]:
        """(t_ns, mean_uA, min_uA, max_uA) around ``t_ns`` (raw sample or pyramid block)."""
        with self.lock:
            loc = self.locate(t_ns)
            if loc is None:
                return None
            run, idx = loc
            i = int(round(idx))
            if self.raw.start <= i < self.raw.end:
                v = float(self.raw.read(i, i + 1)[0])
                return float(run.index_to_time(i, self.dt_ns)), v, v, v
            for k in range(NUM_LEVELS):
                lvl = self.levels[k]
                b = i // BLOCK_SIZES[k]
                if lvl.start <= b < lvl.end:
                    ctr = (b + 0.5) * BLOCK_SIZES[k]
                    return (float(run.index_to_time(ctr, self.dt_ns)), float(lvl.read("mean", b, b + 1)[0]),
                            float(lvl.read("mn", b, b + 1)[0]), float(lvl.read("mx", b, b + 1)[0]))
            return None

    # -------------------------------------------------------------- statistics
    def stats_idx(self, i0: int, i1: int) -> Tuple[float, float, float, float, float, int, bool]:
        """(n_valid, mean, m2, min, max, n_total, truncated) over samples [i0, i1)."""
        parts = []
        mn_all, mx_all = float("inf"), float("-inf")
        n_total = 0
        truncated = False
        with self.lock:
            for lvl_i, a, b in decompose(i0, i1):
                if lvl_i < 0:
                    x = np.asarray(self.raw.read(a, b))
                    if len(x) < b - a:
                        truncated = True
                    n_total += len(x)
                    n, mean, m2, mn, mx = raw_stats(x)
                    if n:
                        parts.append((n, mean, m2))
                        mn_all, mx_all = min(mn_all, mn), max(mx_all, mx)
                else:
                    B = BLOCK_SIZES[lvl_i]
                    lvl = self.levels[lvl_i]
                    b0, b1 = a // B, b // B
                    c0, c1 = max(b0, lvl.start), min(b1, lvl.end)
                    if c0 > b0 or c1 < b1:
                        truncated = True
                    if c1 <= c0:
                        continue
                    n_total += (c1 - c0) * B
                    cnt = np.asarray(lvl.read("n", c0, c1)).astype(np.float64)
                    tot = float(cnt.sum())
                    if tot <= 0:
                        continue
                    means = np.asarray(lvl.read("mean", c0, c1))
                    m2s = np.asarray(lvl.read("m2", c0, c1))
                    mean = float((cnt * means).sum() / tot)
                    m2 = float((m2s + cnt * (means - mean) ** 2).sum())
                    mn = float(np.fmin.reduce(np.asarray(lvl.read("mn", c0, c1))))
                    mx = float(np.fmax.reduce(np.asarray(lvl.read("mx", c0, c1))))
                    parts.append((tot, mean, m2))
                    mn_all, mx_all = min(mn_all, mn), max(mx_all, mx)
        n_tot, mean, m2 = combine_stats(parts)
        if n_tot == 0:
            mn_all = mx_all = float("nan")
        return n_tot, mean, m2, mn_all, mx_all, n_total, truncated

    def note_voltage(self, t_ns: int, mv: float) -> None:
        """The PPK2 output voltage was set to ``mv`` at ``t_ns`` (source mode): later energy figures use the right voltage."""
        self.voltage_steps.append((int(t_ns), float(mv)))
        self.voltage_mv, self.voltage_basis = float(mv), "set"

    def voltage_segments(self, t0_ns: float, t1_ns: float) -> List[Tuple[float, float, Optional[float]]]:
        """[(t0, t1, mV)] pieces of [t0_ns, t1_ns) with a constant supply voltage (None = unknown before the first step)."""
        steps = sorted(self.voltage_steps)
        if not steps:
            return [(t0_ns, t1_ns, self.voltage_mv)]
        cuts = [t0_ns] + [t for t, _ in steps if t0_ns < t < t1_ns] + [t1_ns]
        out = []
        for a, b in zip(cuts, cuts[1:]):
            mv = None
            for t, v in steps:
                if t <= a:
                    mv = v
                else:
                    break
            out.append((a, b, mv if mv is not None else self.voltage_initial_mv))
        return out

    def stats(self, t0_ns: float, t1_ns: float, voltage_mv: Optional[float] = None,
              voltage_basis: Optional[str] = None) -> Optional[WindowStats]:
        """Exact statistics of the samples in [t0, t1] (all runs combined)."""
        parts = []
        mn_all, mx_all = float("inf"), float("-inf")
        n_total = 0
        trunc = False
        with self.lock:
            spans = self._runs_in(t0_ns, t1_ns)
        for _ri, _run, a, b in spans:
            n, mean, m2, mn, mx, nt, tr = self.stats_idx(a, b)
            n_total += nt
            trunc = trunc or tr
            if n:
                parts.append((n, mean, m2))
                mn_all, mx_all = min(mn_all, mn), max(mx_all, mx)
        if not spans:
            return None
        n_valid, mean, m2 = combine_stats(parts)
        if n_valid == 0:
            mn_all = mx_all = float("nan")
            mean = float("nan")
        std = math.sqrt(m2 / n_valid) if n_valid > 0 else float("nan")
        valid_dur = n_valid / self.rate_hz
        charge = mean * valid_dur if n_valid else float("nan")
        v = voltage_mv if voltage_mv is not None else self.voltage_mv
        vb = voltage_basis if voltage_mv is not None else self.voltage_basis
        energy = charge * (v / 1000.0) if (v is not None and n_valid) else None
        if self.voltage_steps and n_valid and vb in (None, "set") and (voltage_mv is None or voltage_basis == "set"):
            # the supply was programmed: integrate piece by piece so every part of the window uses the voltage it had
            segs = self.voltage_segments(t0_ns, t1_ns)
            if len(segs) == 1 and segs[0][2] is not None:
                v, vb, energy = segs[0][2], "set", charge * segs[0][2] / 1000.0
            elif len(segs) > 1:
                e_uj, q_uc = 0.0, 0.0
                for a, b, mv in segs:
                    if mv is None or b <= a:
                        continue
                    part = self.stats(a, b, mv, "set") if (a, b) != (t0_ns, t1_ns) else None
                    if part is not None and part.n_valid:
                        e_uj += part.charge_uc * mv / 1000.0
                        q_uc += part.charge_uc
                if q_uc > 0:
                    energy, v, vb = e_uj, e_uj / q_uc * 1000.0, "set"      # v = charge-weighted mean supply voltage
        return WindowStats(
            t0_ns=int(t0_ns), t1_ns=int(t1_ns), n_total=int(n_total), n_valid=int(n_valid),
            n_lost=int(n_total - n_valid), rate_hz=self.rate_hz, min_ua=mn_all, max_ua=mx_all,
            mean_ua=mean, std_ua=std, duration_s=n_total / self.rate_hz, charge_uc=charge,
            voltage_mv=v if energy is not None else None, voltage_basis=vb if energy is not None else None,
            energy_uj=energy, truncated=trunc,
        )

    def close(self) -> None:
        for lvl in self.levels:
            if hasattr(lvl, "close"):
                lvl.close()
        for arr in (self.raw, self.logic):
            if arr is not None and hasattr(arr, "close"):
                arr.close()
