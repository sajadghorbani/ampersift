"""Scope limit tests: measurements of oscilloscope frames against limits, with the statistics of a run of frames.

A ``Limit`` names a measurement (``freq``, ``pk2pk``, ``rms`` ... the keys of ``scope_measure.MEASUREMENTS``) of a channel and the window ``low`` ..
``high`` it must stay in (either bound may be left out). ``measure_limits`` measures one frame and checks every limit; ``LimitTest`` keeps a run:
frames seen and passed, and per limit the running statistics (mean, standard deviation, extremes), how often it failed and the margin to the nearest
limit - what a production go / no-go test of a signal needs. ``parse_limits`` turns what a user writes - tuples, dicts - into limits. Pure NumPy (the
measurements are ``scope_measure``'s); the card (``ui/panels/scope_test.py``) and the scripting module (``scripting/scopetest.py``) both use it.
"""
from __future__ import annotations

import math
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence

from . import scope_measure

KINDS = scope_measure.MEASUREMENTS
NAN = float("nan")


@dataclass
class Limit:
    kind: str                                # a key of scope_measure.MEASUREMENTS
    channel: str = "CH1"
    low: Optional[float] = None
    high: Optional[float] = None
    enabled: bool = True
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:6])

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @staticmethod
    def from_dict(d: Dict[str, Any]) -> "Limit":
        names = set(Limit.__dataclass_fields__)
        return Limit(**{k: v for k, v in d.items() if k in names})

    @property
    def unit(self) -> str:
        return KINDS.get(self.kind, ("", ""))[1]

    @property
    def label(self) -> str:
        """``"CH1 Frequency"``."""
        return f"{self.channel} {KINDS.get(self.kind, (self.kind, ''))[0]}"

    def problems(self) -> List[str]:
        out: List[str] = []
        if self.kind not in KINDS:
            out.append(f"unknown measurement {self.kind!r}; the measurements are {', '.join(KINDS)}")
        if not str(self.channel).strip():
            out.append("the limit needs a channel")
        if self.low is None and self.high is None:
            out.append("the limit needs a low or a high bound (or both)")
        for name, v in (("low", self.low), ("high", self.high)):
            if v is not None and not math.isfinite(float(v)):
                out.append(f"the {name} bound is not a number")
        if self.low is not None and self.high is not None and float(self.low) > float(self.high):
            out.append(f"the low bound ({self.low:g}) is above the high bound ({self.high:g})")
        return out

    def describe(self) -> str:
        """``"990 .. 1010 Hz"``, ``">= 3 V"``, ``"<= 0.5 V"``."""
        u = f" {self.unit}" if self.unit else ""
        if self.low is not None and self.high is not None:
            return f"{self.low:g} .. {self.high:g}{u}"
        return f">= {self.low:g}{u}" if self.low is not None else f"<= {self.high:g}{u}"

    def margin(self, value: float) -> Optional[float]:
        """How far ``value`` is inside the limits: the distance to the nearest bound (negative: outside); None when it has no value."""
        if value is None or not math.isfinite(value):
            return None
        gaps = []
        if self.low is not None:
            gaps.append(value - float(self.low))
        if self.high is not None:
            gaps.append(float(self.high) - value)
        return min(gaps) if gaps else None

    def holds(self, value: float) -> bool:
        """Whether ``value`` is a number inside the limits (a measurement that does not apply - NaN - never holds)."""
        m = self.margin(value)
        return m is not None and m >= 0


@dataclass
class LimitResult:
    """One limit against one frame: the ``value`` measured (NaN: it does not apply, ``reason`` says why), whether it ``passed`` and its ``margin``."""
    limit: Limit
    value: float
    passed: bool
    margin: Optional[float]
    reason: str = ""


def parse_limits(spec: Any, channel: str = "CH1") -> List[Limit]:
    """Limits from what a user writes: a list of ``Limit`` / dicts (``{"kind": "freq", "low": 990, "high": 1010, "channel": "CH2"}``, ``min`` / ``max`` are
    accepted for ``low`` / ``high``) / tuples (``("freq", 990, 1010)`` or ``("CH2", "rms", None, 0.5)``), or a dict ``{"freq": (990, 1010), "pk2pk": (3, None),
    ("CH2", "rms"): (None, 0.5)}``. ``channel`` is the one a limit that names none belongs to. ``ValueError`` says what is wrong."""
    items: List[Any] = []
    if isinstance(spec, dict) and not ({"kind", "measure"} & set(spec)):
        for key, bounds in spec.items():
            ch, kind = key if isinstance(key, tuple) else (channel, key)
            if not isinstance(bounds, (tuple, list)) or len(bounds) != 2:
                raise ValueError(f"the limits of {kind!r} are (low, high), not {bounds!r}")
            items.append(Limit(str(kind), str(ch), bounds[0], bounds[1]))
    elif isinstance(spec, (Limit, dict)):
        items.append(spec)
    else:
        items.extend(spec)
    out: List[Limit] = []
    for it in items:
        if isinstance(it, Limit):
            lim = Limit.from_dict(it.to_dict())
        elif isinstance(it, dict):
            d = dict(it)
            d["kind"] = d.pop("measure", d.get("kind"))
            for a, b in (("min", "low"), ("max", "high")):
                if a in d:
                    d[b] = d.pop(a)
            d.setdefault("channel", channel)
            if d["kind"] is None:
                raise ValueError(f"a limit needs a 'kind' (a measurement): {it!r}")
            lim = Limit.from_dict(d)
        elif isinstance(it, (tuple, list)):
            t = list(it)
            if len(t) == 3:
                t = [channel] + t
            if len(t) != 4:
                raise ValueError(f"a limit is (kind, low, high) or (channel, kind, low, high), not {tuple(it)!r}")
            lim = Limit(str(t[1]), str(t[0]), t[2], t[3])
        else:
            raise ValueError(f"a limit is a Limit, a dict or a tuple, not {it!r}")
        lim.low = None if lim.low is None else float(lim.low)
        lim.high = None if lim.high is None else float(lim.high)
        problems = lim.problems()
        if problems:
            raise ValueError(f"the limit on {lim.label} cannot work: " + "; ".join(problems))
        out.append(lim)
    if not out:
        raise ValueError("there are no limits to check")
    return out


def measure_limits(frame, limits: Sequence[Limit]) -> List[LimitResult]:
    """Measure one frame and check every enabled limit; a channel the frame lacks, or a measurement that does not apply, fails with the reason."""
    by_channel: Dict[str, List[str]] = {}
    for lim in limits:
        if lim.enabled:
            by_channel.setdefault(lim.channel, []).append(lim.kind)
    measured: Dict[str, Dict[str, float]] = {}
    for ch, kinds in by_channel.items():
        if ch in frame.channels:
            measured[ch] = scope_measure.measure_frame(frame, ch, sorted(set(kinds)))
    out: List[LimitResult] = []
    for lim in limits:
        if not lim.enabled:
            continue
        if lim.channel not in measured:
            out.append(LimitResult(lim, NAN, False, None, f"the frame has no channel {lim.channel} (it has {', '.join(frame.channels) or 'none'})"))
            continue
        v = measured[lim.channel].get(lim.kind, NAN)
        if not math.isfinite(v):
            out.append(LimitResult(lim, NAN, False, None, "the measurement does not apply to this signal (no edges, or a flat line)"))
        else:
            out.append(LimitResult(lim, v, lim.holds(v), lim.margin(v)))
    return out


class Series:
    """Running count, mean, standard deviation and extremes of the values added (Welford)."""

    def __init__(self) -> None:
        self.n, self.mean, self.m2 = 0, 0.0, 0.0
        self.min, self.max = math.inf, -math.inf

    def add(self, x: float) -> None:
        self.n += 1
        d = x - self.mean
        self.mean += d / self.n
        self.m2 += d * (x - self.mean)
        self.min, self.max = min(self.min, x), max(self.max, x)

    @property
    def std(self) -> float:
        return math.sqrt(self.m2 / self.n) if self.n > 1 else 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {"n": self.n, "mean": self.mean if self.n else None, "std": self.std if self.n else None, "min": self.min if self.n else None,
                "max": self.max if self.n else None}


class LimitTest:
    """A run of frames against limits: ``add_frame`` measures a frame and counts it as passed when every enabled limit held; per limit the statistics of
    the values, the fails and the worst margin are kept. ``passed`` is the verdict of the newest frame, ``ok`` that of the whole run."""

    def __init__(self, limits: Iterable[Limit] = ()) -> None:
        self.limits: List[Limit] = list(limits)
        self.reset()

    def set_limits(self, limits: Iterable[Limit]) -> None:
        """Replace the limits; the statistics of a limit that is unchanged are kept, the others start again."""
        new = list(limits)
        keep = {l.id: (l, self._series.get(l.id), self.fails.get(l.id, 0), self.worst.get(l.id)) for l in self.limits}
        self.limits = new
        self._series, self.fails, self.worst = {}, {}, {}
        for lim in new:
            old = keep.get(lim.id)
            if old is not None and old[0].to_dict() == lim.to_dict() and old[1] is not None:
                self._series[lim.id], self.fails[lim.id], self.worst[lim.id] = old[1], old[2], old[3]
        self.last = []

    def reset(self) -> None:
        self.frames = 0
        self.frames_passed = 0
        self.last: List[LimitResult] = []
        self.passed: Optional[bool] = None
        self._series: Dict[str, Series] = {}
        self.fails: Dict[str, int] = {}
        self.worst: Dict[str, Optional[float]] = {}

    def add_frame(self, frame) -> Optional[bool]:
        """Measure ``frame`` against the limits; True when every enabled limit held, False when one did not, None when there is nothing to check."""
        results = measure_limits(frame, self.limits)
        if not results:
            return None
        self.frames += 1
        self.last = results
        for r in results:
            s = self._series.setdefault(r.limit.id, Series())
            if math.isfinite(r.value):
                s.add(r.value)
            if not r.passed:
                self.fails[r.limit.id] = self.fails.get(r.limit.id, 0) + 1
            if r.margin is not None:
                w = self.worst.get(r.limit.id)
                self.worst[r.limit.id] = r.margin if w is None else min(w, r.margin)
        self.passed = all(r.passed for r in results)
        self.frames_passed += 1 if self.passed else 0
        return self.passed

    @property
    def ok(self) -> Optional[bool]:
        """True when every frame of the run passed, False when one failed, None before the first."""
        return None if not self.frames else self.frames_passed == self.frames

    def series(self, limit: Limit) -> Series:
        return self._series.get(limit.id) or Series()

    def summary(self) -> Dict[str, Any]:
        """The run in plain numbers: ``frames``, ``passed`` (frames), ``failed``, ``ok`` and per limit its bounds, the statistics of the values, ``fails``
        and ``worst_margin``."""
        rows = []
        for lim in self.limits:
            if not lim.enabled:
                continue
            s = self.series(lim)
            rows.append({"channel": lim.channel, "kind": lim.kind, "label": lim.label, "unit": lim.unit, "low": lim.low, "high": lim.high, **s.to_dict(),
                         "fails": self.fails.get(lim.id, 0), "worst_margin": self.worst.get(lim.id)})
        return {"frames": self.frames, "passed": self.frames_passed, "failed": self.frames - self.frames_passed, "ok": self.ok, "limits": rows}


def statistics(frames: Iterable, channel: str, kinds: Iterable[str]) -> Dict[str, Dict[str, Any]]:
    """The statistics of measurements over frames: ``{kind: {"n", "mean", "std", "min", "max", "unit"}}`` (frames where a measurement does not apply are
    left out of its count)."""
    kinds = list(kinds)
    unknown = [k for k in kinds if k not in KINDS]
    if unknown:
        raise ValueError(f"unknown measurement(s) {', '.join(map(repr, unknown))}; the measurements are {', '.join(KINDS)}")
    series = {k: Series() for k in kinds}
    for f in frames:
        if channel not in f.channels:
            raise ValueError(f"the frame has no channel {channel!r} (it has {', '.join(f.channels) or 'none'})")
        for k, v in scope_measure.measure_frame(f, channel, kinds).items():
            if math.isfinite(v):
                series[k].add(v)
    return {k: {**s.to_dict(), "unit": KINDS[k][1]} for k, s in series.items()}
