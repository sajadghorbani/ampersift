"""Eye diagrams: a waveform of a digital signal folded on its unit interval (the time of one bit), many frames deep.

``EyeAccumulator`` takes oscilloscope frames one by one. For each it finds the two levels, the threshold crossings (with a hysteresis,
so noise does not make edges), the unit interval and the phase of the clock - from a bit rate given, or from the edges - and refines both
with a least-squares fit of the edge times (a software clock recovery, so a bit rate that is a little off, or a drifting transmitter,
still gives a still eye); then the trace is re-sampled on a grid locked to that clock - a whole number of points per histogram column, so a
flat rail fills evenly - and each point is put at its phase ``x`` (0 .. ``ui_span`` unit intervals) and its voltage into a 2-D histogram, the *density* a
scope draws in colour. The display starts and ends in the middle of an eye, as a scope's does: with 2 UI half an eye, a whole eye and half an eye, the crossings
at 0.5 and 1.5 (``centered=False``: the crossings at whole numbers; with 1 UI the crossings are at the edges either way). ``metrics()`` reads the eye height,
width, jitter and so on from what was gathered.

No Qt in here: the card (``ui/panels/eye.py``) and the scripting module (``scripting/eye.py``) both use it.
"""
from __future__ import annotations

import collections
import math
from typing import Deque, Dict, Iterable, List, Optional, Tuple

import numpy as np

TARGET_SAMPLES_PER_UI = 48            # the clock-locked grid has at least this many points per unit interval
MAX_FOLD_POINTS = 600_000             # a longer record is folded only as far as this many grid points reach
MIN_EDGES = 4                         # fewer threshold crossings than this cannot give a clock
HYSTERESIS = 0.25                     # a crossing counts when the signal went on to leave the band mid +- 25 % of the amplitude
MIN_LOCK = 0.35                       # the edges' agreement with the clock (0 .. 1) below which the bit rate is said not to fit
KEEP_EDGES = 40_000                   # timing errors / eye-centre samples kept for the measurements
LIMIT_RATIO = 0.05                    # the fitted unit interval may differ this much from the first estimate
CLOCK_TOLERANCE = 0.25                # a clock: every gap between edges within this share of the median gap (a square wave: all alike)
CLOCK_HINT_TOLERANCE = 0.15           # a bit rate given counts as the clock's own when its time is this close to the clock's period


class EyeError(ValueError):
    """A frame cannot make an eye (no two levels, too few edges, a bit rate that does not fit); the message says why."""


def levels(v: np.ndarray) -> Tuple[float, float]:
    """``(low, high)``: the two rails of a two-level signal - the medians of the samples below and above the middle of the 1 .. 99 percentile
    range (so overshoot, ringing and noise on the rails do not move them)."""
    v = np.asarray(v, dtype=np.float64)
    v = v[np.isfinite(v)]
    if len(v) < 8:
        raise EyeError("the frame has too few samples")
    p1, p99 = np.percentile(v, [1, 99])
    mid = 0.5 * (p1 + p99)
    lo, hi = v[v < mid], v[v >= mid]
    if len(lo) == 0 or len(hi) == 0:
        raise EyeError("the signal has no two levels (it is flat)")
    return float(np.median(lo)), float(np.median(hi))


def edge_times(v: np.ndarray, sample_rate: float, low: float, high: float, t0: float = 0.0, with_direction: bool = False):
    """Times (seconds, sample 0 at ``t0``) at which the signal crossed the middle between ``low`` and ``high``, rising or falling, found by
    linear interpolation. Crossings count only when the signal went on to leave a band of +-``HYSTERESIS`` of the amplitude around the
    middle (a Schmitt trigger): noise on a rail makes no edges. With ``with_direction`` the result is ``(times, rising)``, ``rising`` a boolean per edge."""
    v = np.asarray(v, dtype=np.float64)
    mid, band = 0.5 * (low + high), HYSTERESIS * (high - low)
    state = np.zeros(len(v), dtype=np.int8)
    state[v > mid + band] = 1
    state[v < mid - band] = -1
    last = np.maximum.accumulate(np.where(state != 0, np.arange(len(v)), 0))
    filled = state[last]
    change = np.nonzero((filled[1:] != filled[:-1]) & (filled[1:] != 0) & (filled[:-1] != 0))[0] + 1       # (first sample of the new state)
    raw = np.nonzero(np.signbit(v[1:] - mid) != np.signbit(v[:-1] - mid))[0] + 1                            # (sample after a raw crossing)
    if len(change) == 0 or len(raw) == 0:
        return (np.empty(0), np.empty(0, dtype=bool)) if with_direction else np.empty(0)
    pos = np.searchsorted(raw, change, side="right") - 1
    i = raw[pos[pos >= 0]]
    a, b = v[i - 1] - mid, v[i] - mid
    frac = np.where(a != b, a / np.where(a != b, a - b, 1.0), 0.0)
    t = t0 + (i - 1 + frac) / sample_rate
    return (t, b > a) if with_direction else t


def clock_gap(edges: np.ndarray, min_edges: int = MIN_EDGES) -> Optional[float]:
    """The gap between the edges of a *clock* - a square wave, a signal that changes at every unit interval: all the gaps between consecutive edges are alike
    (within ``CLOCK_TOLERANCE`` of their median) and there are at least ``min_edges`` edges. None for a signal that carries data (gaps of one, two, three ...
    bit times) or has too few edges."""
    edges = np.asarray(edges, dtype=np.float64)
    if len(edges) < min_edges:
        return None
    d = np.diff(edges)
    h = float(np.median(d))
    if not h > 0 or np.any(np.abs(d / h - 1.0) > CLOCK_TOLERANCE):
        return None
    return h


def clock_from_edges(edges: np.ndarray, hint: Optional[float] = None) -> Tuple[float, float, float]:
    """``(unit interval, phase, lock)`` of the edges (seconds). The interval comes from ``hint`` (a bit time) or, without one, from the
    shortest intervals between edges; it is then fitted: each edge is given the number of the bit it belongs to and a straight line
    ``time = phase + n * interval`` is fitted, which also follows a bit rate that is off by a few percent. ``phase`` is a time at which
    the clock has an edge (the circular mean of the edges modulo the interval); ``lock`` (0 .. 1) says how well the edges agree with the
    clock - near 1 for a signal on the clock, low when the bit rate does not fit."""
    edges = np.asarray(edges, dtype=np.float64)
    if len(edges) < MIN_EDGES:
        raise EyeError(f"only {len(edges)} edge(s) found in the frame: it needs at least {MIN_EDGES} (a signal that does not change, or a timebase "
                       "that shows too little)")
    if hint is None or not hint > 0:
        d = np.diff(edges)
        d = d[d > 0]
        t0 = float(np.percentile(d, 10))
        short = d[(d > 0.6 * t0) & (d < 1.5 * t0)]
        ui = float(np.median(short)) if len(short) else t0
    else:
        ui = float(hint)
    first = ui
    for _ in range(2):                                                       # (the second pass numbers the bits with the better interval)
        n = np.concatenate([[0.0], np.cumsum(np.maximum(np.round(np.diff(edges) / ui), 1.0))])   # bits between edges: whole intervals
        if len(np.unique(n)) < 3:
            break
        slope, _icpt = np.polyfit(n, edges, 1)
        if not (slope > 0 and abs(slope - first) <= LIMIT_RATIO * first):
            break
        ui = float(slope)
    z = np.mean(np.exp(2j * np.pi * edges / ui))
    lock = float(abs(z))
    phase = float((np.angle(z) / (2 * np.pi)) * ui)
    return ui, phase, lock


def fold(v: np.ndarray, sample_rate: float, ui: float, phase: float, span: int = 2, t0: float = 0.0,
         per_ui: int = TARGET_SAMPLES_PER_UI) -> Tuple[np.ndarray, np.ndarray]:
    """``(x, y)``: the trace at its place in the eye - ``x`` in unit intervals, 0 .. ``span`` (the crossings at whole numbers), ``y`` the
    volts. The trace is re-sampled (linear interpolation, so a coarsely sampled one is drawn as lines) on a grid of exactly ``per_ui`` points
    per unit interval locked to the clock (``phase``), so ``x`` takes the same values for every frame and a flat rail puts the same number of
    points in every column that ``per_ui`` is a whole multiple of. A record longer than ``MAX_FOLD_POINTS`` grid points is folded as far as
    they reach."""
    v = np.asarray(v, dtype=np.float64)
    ok = np.isfinite(v)
    if not ok.all():
        v = np.where(ok, v, np.nanmean(v) if ok.any() else 0.0)
    n = len(v)
    per_ui = max(int(per_ui), 2)
    dt = ui / per_ui
    t_end = t0 + (n - 1) / sample_rate
    j0 = int(math.ceil((t0 - phase) / dt - 1e-9))
    j1 = int(math.floor((t_end - phase) / dt + 1e-9))
    j1 = min(j1, j0 + MAX_FOLD_POINTS - 1)
    if j1 < j0:
        return np.empty(0), np.empty(0)
    j = np.arange(j0, j1 + 1, dtype=np.int64)
    y = np.interp((phase + j * dt - t0) * sample_rate, np.arange(n), v)
    x = np.mod(j, per_ui * span).astype(np.float64) / per_ui
    return x, y


class EyeAccumulator:
    """The density of many frames folded on the unit interval. ``counts`` has ``y_bins`` rows (volts, ``y_range`` low to high) and ``x_bins``
    columns (0 .. ``span`` unit intervals); every sample is drawn in every unit interval of the display, the windows sliding by one unit interval as a scope's eye
    does, so that a signal that alternates (a square wave: 0 1 0 1) shows both of its phases - high, low, high and low, high, low - crossing in an X. A *clock* (a square
    wave: an edge at every gap of the same length) is folded on its bit time, half its period, like any data signal - unless the bit rate given is the clock's own
    frequency: then ``clock`` is True, the unit interval is its whole period and the phase that of its rising edges, so the picture shows the rising edge, the high, the
    falling edge and the low. ``decay`` < 1 fades older frames (persistence): ``decay = 1 - 1 / frames_kept``. With ``centered`` (default) and
    a ``span`` of 2 or more the columns start in the middle of an eye - ``shift`` is 0.5 unit interval: the crossings are at 0.5, 1.5 ... and the middle of the
    whole eyes at 1, 2 ... - otherwise ``shift`` is 0 and the crossings are at 0, 1, 2 ..."""

    def __init__(self, span: int = 2, x_bins: int = 240, y_bins: int = 180, y_range: Optional[Tuple[float, float]] = None,
                 decay: float = 1.0, centered: bool = True) -> None:
        self.span, self.x_bins, self.y_bins = int(span), int(x_bins), int(y_bins)
        self.shift = 0.5 if centered and self.span >= 2 else 0.0
        self.y_range = None if y_range is None else (float(y_range[0]), float(y_range[1]))
        self.decay = float(decay)
        self.fixed_range = y_range is not None
        self.clock = False
        self.clear()

    def clear(self) -> None:
        self.counts = np.zeros((self.y_bins, self.x_bins), dtype=np.float64)
        self.frames = 0
        self.skipped = 0
        self.last_error = ""
        self._ui: Deque[float] = collections.deque(maxlen=200)
        self._lock: Deque[float] = collections.deque(maxlen=200)
        self._levels: Deque[Tuple[float, float]] = collections.deque(maxlen=200)
        self._tie: Deque[np.ndarray] = collections.deque()
        self._centre: Deque[np.ndarray] = collections.deque()
        self._cross: Deque[np.ndarray] = collections.deque()
        self._n_tie = self._n_centre = self._n_cross = 0
        if not self.fixed_range:
            self.y_range = None

    # ---------------------------------------------------------------------------------------------------- one frame
    def add_frame(self, v: np.ndarray, sample_rate: float, trigger_index: int = 0, bit_rate: Optional[float] = None) -> None:
        """Fold one frame in (``bit_rate`` in bits per second, or None to find it). Raises ``EyeError`` for a frame that cannot make an eye."""
        v = np.asarray(v, dtype=np.float64)
        low, high = levels(v)
        amp = high - low
        if amp <= 0 or not math.isfinite(amp):
            raise EyeError("the signal has no two levels")
        t0 = -trigger_index / sample_rate
        edges, rising = edge_times(v, sample_rate, low, high, t0, True)
        clock = False
        half = clock_gap(edges) if bit_rate else None
        if half is not None and abs(1.0 / float(bit_rate) / (2.0 * half) - 1.0) <= CLOCK_HINT_TOLERANCE and rising.any():
            bit_ui, _p, lock = clock_from_edges(edges, 0.5 / float(bit_rate))           # (the rate given is a clock's own: its bit time from every edge ...)
            ui = 2.0 * bit_ui                                                           # (... folded on the whole period, the phase that of the rising edges)
            z = np.mean(np.exp(2j * np.pi * edges[rising] / ui))
            phase = float(np.angle(z) / (2 * np.pi) * ui)
            clock = lock >= MIN_LOCK
        if not clock:
            ui, phase, lock = clock_from_edges(edges, None if not bit_rate else 1.0 / float(bit_rate))
            if lock < MIN_LOCK:
                raise EyeError(("the bit rate given does not fit the edges of the signal" if bit_rate else
                                "the edges do not line up on a bit rate (the signal is not a clean digital signal or the frame holds too few bits)")
                               + f" (agreement {lock:.2f})")
        if self.frames and clock != self.clock:                                      # (a clock became data or the other way: the old density means something else)
            keep = self.y_range
            self.clear()
            self.y_range = keep
        self.clock = clock
        bins_per_ui = max(1, int(round(self.x_bins / self.span)))
        per_ui = bins_per_ui * max(2, int(math.ceil(TARGET_SAMPLES_PER_UI / bins_per_ui)))       # (a whole number of grid points per column)
        x, y = fold(v, sample_rate, ui, phase, self.span, t0, per_ui)
        if len(x) == 0:
            raise EyeError("the frame is too short to fold")
        if self.y_range is None:
            self.y_range = (low - 0.35 * amp, high + 0.35 * amp)
        elif not self.fixed_range:
            span_v = self.y_range[1] - self.y_range[0]
            if not (0.25 * span_v <= amp <= 0.8 * span_v) or low < self.y_range[0] or high > self.y_range[1]:
                self.counts[:] = 0.0                                            # the signal changed size: a new scale, the density starts again
                self.y_range = (low - 0.35 * amp, high + 0.35 * amp)
        y0, y1 = self.y_range
        iy = np.floor((y - y0) / (y1 - y0) * self.y_bins).astype(np.int64)
        keep = (iy >= 0) & (iy < self.y_bins)
        hist = np.zeros(self.y_bins * self.x_bins, dtype=np.float64)
        for c in range(self.span):                                              # (every sample in every unit interval of the display: the windows slide by one, as on a scope)
            xd = np.mod(x + self.shift + c, float(self.span))                   # (and the middle of an eye at the left edge: ``shift``)
            ix = np.minimum((xd / self.span * self.x_bins + 1e-9).astype(np.int64), self.x_bins - 1)
            hist += np.bincount(iy[keep] * self.x_bins + ix[keep], minlength=self.y_bins * self.x_bins)
        total = hist.sum()
        if total > 0:
            hist *= 1e5 / total                                                 # (every frame weighs the same, whatever its length)
        self.counts = self.counts * self.decay + hist.reshape(self.y_bins, self.x_bins)
        self.frames += 1
        self._ui.append(ui)
        self._lock.append(lock)
        self._levels.append((low, high))
        fx = np.mod(x, 1.0)
        if clock:                                                               # (rising edges against the clock, falling edges against their own mean: the duty cycle is not jitter)
            fall = edges[~rising]
            zf = np.mean(np.exp(2j * np.pi * fall / ui)) if len(fall) else 1.0
            pf = float(np.angle(zf) / (2 * np.pi) * ui)
            tie = np.concatenate([np.mod((edges[rising] - phase) / ui + 0.5, 1.0) - 0.5, np.mod((fall - pf) / ui + 0.5, 1.0) - 0.5])
            near = (np.abs(fx - 0.25) < 0.05) | (np.abs(fx - 0.75) < 0.05)     # the middle of the high and of the low: where the height is read
            half_x = np.mod(x, 0.5)
            cross = np.minimum(half_x, 0.5 - half_x) < 0.015                    # the crossings: the rising and the falling edge
        else:
            tie = np.mod((edges - phase) / ui + 0.5, 1.0) - 0.5                 # timing error of each edge, in unit intervals
            near = np.abs(fx - 0.5) < 0.05                                      # the middle of each eye: where its height is read
            cross = np.minimum(fx, 1.0 - fx) < 0.03                             # the crossings: where they are between the rails
        self._keep(self._tie, tie, "_n_tie")
        self._keep(self._centre, y[near][:: max(1, int(near.sum() // 4000))], "_n_centre")
        self._keep(self._cross, y[cross][:: max(1, int(cross.sum() // 2000))], "_n_cross")

    def _keep(self, dq: Deque[np.ndarray], arr: np.ndarray, counter: str) -> None:
        dq.append(np.asarray(arr, dtype=np.float64))
        setattr(self, counter, getattr(self, counter) + len(arr))
        while len(dq) > 1 and getattr(self, counter) - len(dq[0]) >= KEEP_EDGES:
            setattr(self, counter, getattr(self, counter) - len(dq.popleft()))

    # ------------------------------------------------------------------------------------------------------ results
    def try_add(self, v: np.ndarray, sample_rate: float, trigger_index: int = 0, bit_rate: Optional[float] = None) -> bool:
        """``add_frame``, but a frame that cannot make an eye is counted (``skipped``, ``last_error``) instead of raised."""
        try:
            self.add_frame(v, sample_rate, trigger_index, bit_rate)
            self.last_error = ""
            return True
        except EyeError as exc:
            self.skipped += 1
            self.last_error = str(exc)
            return False

    @property
    def unit_interval(self) -> float:
        """The unit interval in seconds (the median over the frames), 0 before the first frame; for a clock its period."""
        return float(np.median(self._ui)) if self._ui else 0.0

    @property
    def bit_rate(self) -> float:
        ui = self.unit_interval
        return 1.0 / ui if ui > 0 else 0.0

    def x_centres(self) -> np.ndarray:
        return (np.arange(self.x_bins) + 0.5) * self.span / self.x_bins

    def y_centres(self) -> np.ndarray:
        y0, y1 = self.y_range or (0.0, 1.0)
        return y0 + (np.arange(self.y_bins) + 0.5) * (y1 - y0) / self.y_bins

    def image(self, gamma: float = 0.5) -> np.ndarray:
        """The density scaled to 0 .. 1 (``counts / max`` to the power ``gamma``: below 1 shows the faint tails), the first row at the lowest voltage."""
        m = float(self.counts.max())
        return (self.counts / m) ** gamma if m > 0 else np.zeros_like(self.counts)

    def metrics(self) -> Dict[str, float]:
        """What the eye shows: ``clock`` (1 for a clock folded on its period, else 0), ``bit_rate``, ``ui_s``, ``low_v`` / ``high_v`` / ``amplitude_v`` (the rails), ``eye_height_v`` (the statistical
        height in the middle of the eye, (mean1 - 3 sigma1) - (mean0 + 3 sigma0); 0 when the eye is closed), ``eye_width_ui`` / ``eye_width_s``
        (1 minus six sigma of the edge timing; for a clock, whose unit interval is its period, 0.5 minus six sigma), ``jitter_rms_ui`` / ``jitter_pp_ui`` / ``jitter_rms_s`` / ``jitter_pp_s`` (the edges against the
        recovered clock), ``snr`` (amplitude over the sum of the rail sigmas), ``crossing_pct`` (where the crossings are between the rails, 50 for
        a symmetric eye), ``lock`` (the edges' agreement with the clock) and ``frames``. Empty before the first frame."""
        if not self.frames:
            return {}
        low = float(np.median([a for a, _b in self._levels]))
        high = float(np.median([b for _a, b in self._levels]))
        mid = 0.5 * (low + high)
        out: Dict[str, float] = {"frames": float(self.frames), "bit_rate": self.bit_rate, "ui_s": self.unit_interval, "low_v": low, "high_v": high,
                                 "amplitude_v": high - low, "lock": float(np.median(self._lock)), "clock": 1.0 if self.clock else 0.0}
        yc = np.concatenate(list(self._centre)) if self._centre else np.empty(0)
        hi, lo = yc[yc > mid], yc[yc <= mid]
        if len(hi) > 3 and len(lo) > 3:
            m1, s1, m0, s0 = hi.mean(), hi.std(), lo.mean(), lo.std()
            out["eye_height_v"] = float(max(0.0, (m1 - 3 * s1) - (m0 + 3 * s0)))
            out["snr"] = float((m1 - m0) / (s1 + s0)) if (s1 + s0) > 0 else math.inf
        tie = np.concatenate(list(self._tie)) if self._tie else np.empty(0)
        if len(tie) > 3:
            ui = self.unit_interval
            rms, pp = float(tie.std()), float(np.ptp(tie))
            widest = 0.5 if self.clock else 1.0                                  # (a clock's period holds two bit times: its widest eye is half of it)
            out.update(jitter_rms_ui=rms, jitter_pp_ui=pp, jitter_rms_s=rms * ui, jitter_pp_s=pp * ui,
                       eye_width_ui=float(max(0.0, widest - 6.0 * rms)), eye_width_s=float(max(0.0, widest - 6.0 * rms) * ui))
        yx = np.concatenate(list(self._cross)) if self._cross else np.empty(0)
        if len(yx) > 3 and high > low:
            out["crossing_pct"] = float(100.0 * (np.median(yx) - low) / (high - low))
        return out


def compute_eye(frames: Iterable, channel: str = "CH1", bit_rate: Optional[float] = None, span: int = 2, x_bins: int = 240,
                y_bins: int = 180, y_range: Optional[Tuple[float, float]] = None, decay: float = 1.0, centered: bool = True) -> EyeAccumulator:
    """An eye from oscilloscope frames (``ScopeFrame``: ``channels``, ``sample_rate``, ``trigger_index``; roll chunks and peak-detect frames
    are skipped). Raises ``EyeError`` when no frame could make one (the reason of the last is in the message)."""
    eye = EyeAccumulator(span, x_bins, y_bins, y_range, decay, centered)
    n = 0
    missing: Optional[List[str]] = None
    for f in frames:
        n += 1
        if getattr(f, "roll", False) or getattr(f, "peak", False):
            eye.skipped += 1
            eye.last_error = "roll chunks and peak-detect frames have no waveform to fold" if not getattr(f, "peak", False) else \
                "peak-detect frames hold (min, max) pairs: switch the acquisition to Sample"
            continue
        if channel not in f.channels:
            missing = list(f.channels)
            continue
        eye.try_add(f.channels[channel], f.sample_rate, f.trigger_index, bit_rate)
    if missing is not None and eye.frames == 0 and not eye.last_error:
        raise EyeError(f"the frames have no channel {channel!r} (they have {', '.join(missing)})")
    if eye.frames == 0:
        raise EyeError(eye.last_error or ("there are no frames" if n == 0 else "no frame could make an eye"))
    return eye
