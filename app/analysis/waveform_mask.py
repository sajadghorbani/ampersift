"""Waveform mask test: does a captured waveform stay inside a band around a reference shape?

A mask is two curves over time - an upper and a lower limit in volts, against the time from the trigger point - and optionally *keep-out* polygons
in (time, volts) the waveform must not enter. It is made from a *golden* waveform (the reference, widened by a tolerance in volts and in time, or by a
number of standard deviations of the frames the reference was averaged from), from points, or from a constant band. ``evaluate`` checks one frame: how
many samples are outside, by how much, where, and the margin to the nearest limit; ``MaskRun`` keeps a run of frames. Pure NumPy; the scripting module
(``scripting/scopetest.py``) and the Scope Limit Test card use it.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from .eye_mask import inside as _inside

MAX_POINTS = 600                          # a mask made from a waveform keeps at most this many points (the band is the envelope of each stretch)
BIG = 1e30                                # stands for "no limit" while interpolating
Point = Tuple[float, float]


@dataclass
class WaveformMask:
    """``t`` (seconds from the trigger point, ascending) with the ``upper`` and ``lower`` limits (volts) at each; outside ``t[0]`` .. ``t[-1]`` there is
    no limit. ``keepouts`` are polygons of ``(t, volts)``. ``name`` says where it came from."""
    t: List[float] = field(default_factory=list)
    upper: List[float] = field(default_factory=list)
    lower: List[float] = field(default_factory=list)
    keepouts: List[List[Point]] = field(default_factory=list)
    name: str = "mask"

    def problems(self) -> List[str]:
        out: List[str] = []
        n = len(self.t)
        if len(self.upper) != n or len(self.lower) != n:
            out.append("t, upper and lower must have the same number of points")
        elif n:
            if n < 2:
                out.append("a band needs at least two points")
            a = np.asarray(self.t, dtype=float)
            if not np.all(np.isfinite(a)) or np.any(np.diff(a) <= 0):
                out.append("the times of the band must be increasing numbers")
            u, l = np.asarray(self.upper, dtype=float), np.asarray(self.lower, dtype=float)
            if not (np.all(np.isfinite(u)) or np.all(np.isfinite(l))):
                out.append("the band has no limits that are numbers")
            elif np.any(l > u):
                out.append("the lower limit is above the upper limit somewhere")
        for i, poly in enumerate(self.keepouts):
            if len(poly) < 3:
                out.append(f"keep-out polygon {i + 1} has {len(poly)} point(s); it needs at least 3")
        if not n and not self.keepouts:
            out.append("the mask has no band and no keep-out polygon: there is nothing to test")
        return out

    def to_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "t": [float(x) for x in self.t], "upper": [None if not math.isfinite(x) else float(x) for x in self.upper],
                "lower": [None if not math.isfinite(x) else float(x) for x in self.lower], "keepouts": [[[float(a), float(b)] for a, b in p] for p in self.keepouts]}

    @staticmethod
    def from_dict(d: Dict[str, Any]) -> "WaveformMask":
        def limits(vals, empty):
            return [empty if v is None else float(v) for v in vals]
        mask = WaveformMask([float(x) for x in d.get("t", [])], limits(d.get("upper", []), math.inf), limits(d.get("lower", []), -math.inf),
                            [[(float(a), float(b)) for a, b in p] for p in d.get("keepouts", [])], str(d.get("name", "mask")))
        problems = mask.problems()
        if problems:
            raise ValueError("the mask cannot work: " + "; ".join(problems))
        return mask

    def to_json(self) -> str:
        return json.dumps(self.to_dict())

    @staticmethod
    def from_json(text: str) -> "WaveformMask":
        try:
            return WaveformMask.from_dict(json.loads(text))
        except (TypeError, AttributeError) as exc:
            raise ValueError(f"not a waveform mask: {exc}") from None

    def describe(self) -> str:
        parts = []
        if len(self.t):
            u, l = np.asarray(self.upper, dtype=float), np.asarray(self.lower, dtype=float)
            width = float(np.nanmedian((u - l)[np.isfinite(u) & np.isfinite(l)])) if np.any(np.isfinite(u) & np.isfinite(l)) else math.nan
            span = self.t[-1] - self.t[0]
            parts.append(f"band over {span * 1e3:.4g} ms" + (f", {width:.3g} V wide" if math.isfinite(width) else ""))
        if self.keepouts:
            parts.append(f"{len(self.keepouts)} keep-out area{'s' if len(self.keepouts) != 1 else ''}")
        return ", ".join(parts) or "empty mask"


def _decimate(t: np.ndarray, upper: np.ndarray, lower: np.ndarray, points: int) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """At most ``points`` points: each stretch of samples becomes one point at its middle time with the largest upper and the smallest lower limit in it."""
    n = len(t)
    if n <= points:
        return t, upper, lower
    edges = np.linspace(0, n, points + 1).astype(int)
    tt, uu, ll = [], [], []
    for a, b in zip(edges[:-1], edges[1:]):
        if b > a:
            tt.append(float(t[a:b].mean()))
            uu.append(float(upper[a:b].max()))
            ll.append(float(lower[a:b].min()))
    return np.asarray(tt), np.asarray(uu), np.asarray(ll)


def _dilate(y: np.ndarray, half: int, how) -> np.ndarray:
    """The maximum (or minimum) of ``y`` within ``half`` samples either side."""
    if half <= 0:
        return y
    pad = np.pad(y, half, mode="edge")
    return how(np.lib.stride_tricks.sliding_window_view(pad, 2 * half + 1), axis=1)


def from_reference(frames: Sequence, channel: str = "CH1", tolerance: float = 0.1, time_tolerance: float = 0.0, relative: float = 0.0,
                   sigma: Optional[float] = None, name: str = "reference") -> WaveformMask:
    """A mask around a golden waveform: the mean of the ``frames`` (all of one channel, the same sample rate and length), widened by ``tolerance`` volts, by
    ``relative`` of the signal's own size (a fraction of its peak-to-peak), by ``sigma`` standard deviations of the frames at each sample when there are
    several, and in time by ``time_tolerance`` seconds (the band follows the signal shifted that much either way). ``ValueError`` for frames that do not fit."""
    frames = list(frames)
    if not frames:
        raise ValueError("there are no frames to take the reference from")
    for f in frames:
        if channel not in f.channels:
            raise ValueError(f"the frame has no channel {channel!r} (it has {', '.join(f.channels) or 'none'})")
    rate, n, trig = frames[0].sample_rate, len(frames[0].channels[channel]), frames[0].trigger_index
    if any(f.sample_rate != rate or len(f.channels[channel]) != n for f in frames):
        raise ValueError("the frames of a reference must have the same sample rate and length")
    if tolerance < 0 or time_tolerance < 0 or relative < 0 or (sigma is not None and sigma < 0):
        raise ValueError("the tolerances cannot be negative")
    stack = np.vstack([np.asarray(f.channels[channel], dtype=np.float64) for f in frames])
    ref = stack.mean(axis=0)
    width = tolerance + relative * float(np.ptp(ref))
    if sigma and len(frames) > 1:
        spread = stack.std(axis=0)
        widen = width + sigma * spread
    else:
        widen = np.full(n, width)
    upper, lower = ref + widen, ref - widen
    half = int(round(time_tolerance * rate))
    upper, lower = _dilate(upper, half, np.max), _dilate(lower, half, np.min)
    t = (np.arange(n) - trig) / rate
    if half > 0 and n > 2 * half + 2:
        t, upper, lower = t[half:n - half], upper[half:n - half], lower[half:n - half]              # (the first and last stretch of a shifted waveform has no reference to compare with)
    t, upper, lower = _decimate(t, upper, lower, MAX_POINTS)
    return WaveformMask([float(x) for x in t], [float(x) for x in upper], [float(x) for x in lower], [], name)


def from_points(upper: Optional[Sequence[Point]] = None, lower: Optional[Sequence[Point]] = None, keepouts: Sequence[Sequence[Point]] = (),
                name: str = "mask") -> WaveformMask:
    """A mask from limit curves given as points ``(t, volts)`` (piecewise linear between them; a curve that is left out is no limit on that side) and keep-out
    polygons."""
    ts = sorted({float(p[0]) for p in (upper or ())} | {float(p[0]) for p in (lower or ())})
    if upper or lower:
        up = np.interp(ts, [p[0] for p in sorted(upper)], [p[1] for p in sorted(upper)]) if upper else np.full(len(ts), math.inf)
        lo = np.interp(ts, [p[0] for p in sorted(lower)], [p[1] for p in sorted(lower)]) if lower else np.full(len(ts), -math.inf)
    else:
        up = lo = np.empty(0)
    mask = WaveformMask(ts, [float(x) for x in up], [float(x) for x in lo], [[(float(a), float(b)) for a, b in p] for p in keepouts], name)
    problems = mask.problems()
    if problems:
        raise ValueError("the mask cannot work: " + "; ".join(problems))
    return mask


def band(t0: float, t1: float, low: Optional[float] = None, high: Optional[float] = None, name: str = "band") -> WaveformMask:
    """A constant band: the waveform must stay between ``low`` and ``high`` volts from ``t0`` to ``t1`` seconds after the trigger point (either limit may be left out)."""
    if low is None and high is None:
        raise ValueError("a band needs a low or a high limit")
    if not t1 > t0:
        raise ValueError("t1 must be after t0")
    return from_points([(t0, high), (t1, high)] if high is not None else None, [(t0, low), (t1, low)] if low is not None else None, name=name)


@dataclass
class MaskResult:
    """One frame against a mask: ``passed``; ``violations`` (samples outside), ``points`` (samples the mask covers), ``ratio`` of them, ``worst_excess`` (V, how far
    beyond a limit the worst sample is; 0 when none), ``worst_t`` (s from the trigger point, None when none), ``first_t`` (the first violation), ``margin`` (V, the
    distance of the nearest sample to a limit: negative when one is outside; None without a band) and ``reason`` when the frame could not be tested."""
    passed: bool
    violations: int = 0
    points: int = 0
    ratio: float = 0.0
    worst_excess: float = 0.0
    worst_t: Optional[float] = None
    first_t: Optional[float] = None
    margin: Optional[float] = None
    reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return dict(self.__dict__)


def evaluate(mask: WaveformMask, frame, channel: str = "CH1") -> MaskResult:
    """Check one frame of ``channel`` against ``mask``."""
    y = frame.channels.get(channel)
    if y is None:
        return MaskResult(False, reason=f"the frame has no channel {channel!r} (it has {', '.join(frame.channels) or 'none'})")
    y = np.asarray(y, dtype=np.float64)
    t = (np.arange(len(y)) - frame.trigger_index) / frame.sample_rate
    over = np.zeros(len(y), dtype=bool)
    excess = np.zeros(len(y))
    covered = np.zeros(len(y), dtype=bool)
    margin: Optional[float] = None
    if len(mask.t):
        mt = np.asarray(mask.t, dtype=float)
        covered = (t >= mt[0]) & (t <= mt[-1])
        up = np.interp(t, mt, np.nan_to_num(np.asarray(mask.upper, dtype=float), nan=BIG, posinf=BIG))
        lo = np.interp(t, mt, np.nan_to_num(np.asarray(mask.lower, dtype=float), nan=-BIG, neginf=-BIG))
        with np.errstate(invalid="ignore"):
            above, below = covered & (y > up), covered & (y < lo)
            over |= above | below
            excess = np.where(above, y - up, 0.0) + np.where(below, lo - y, 0.0)
            gap = np.minimum(np.where(up < BIG / 2, up - y, np.inf), np.where(lo > -BIG / 2, y - lo, np.inf))
        gap = gap[covered & np.isfinite(gap)]
        margin = float(gap.min()) if len(gap) else None
    points = int(covered.sum())
    for poly in mask.keepouts:
        hit = _inside(poly, t, y)
        over |= hit
        covered |= (t >= min(p[0] for p in poly)) & (t <= max(p[0] for p in poly))
        points = int(covered.sum())
    n_over = int(over.sum())
    if not n_over:
        return MaskResult(True, 0, points, 0.0, 0.0, None, None, margin)
    worst = int(np.argmax(np.where(over, excess if excess.any() else 1.0, -1.0)))
    first = int(np.flatnonzero(over)[0])
    return MaskResult(False, n_over, points, n_over / max(points, 1), float(excess[worst]), float(t[worst]), float(t[first]), margin)


class MaskRun:
    """A run of frames against one mask: frames seen and passed, the violations in all, the worst excess and the smallest margin."""

    def __init__(self, mask: Optional[WaveformMask] = None, channel: str = "CH1") -> None:
        self.mask, self.channel = mask, channel
        self.reset()

    def reset(self) -> None:
        self.frames = 0
        self.frames_passed = 0
        self.violations = 0
        self.worst_excess = 0.0
        self.min_margin: Optional[float] = None
        self.last: Optional[MaskResult] = None

    def add_frame(self, frame) -> Optional[bool]:
        """Test a frame; True / False, or None when there is no mask."""
        if self.mask is None:
            return None
        r = evaluate(self.mask, frame, self.channel)
        self.frames += 1
        self.frames_passed += 1 if r.passed else 0
        self.violations += r.violations
        self.worst_excess = max(self.worst_excess, r.worst_excess)
        if r.margin is not None:
            self.min_margin = r.margin if self.min_margin is None else min(self.min_margin, r.margin)
        self.last = r
        return r.passed

    @property
    def ok(self) -> Optional[bool]:
        return None if not self.frames else self.frames_passed == self.frames

    def summary(self) -> Dict[str, Any]:
        return {"frames": self.frames, "passed": self.frames_passed, "failed": self.frames - self.frames_passed, "ok": self.ok, "violations": self.violations,
                "worst_excess": self.worst_excess, "min_margin": self.min_margin}
