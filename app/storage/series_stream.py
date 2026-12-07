"""SeriesStream: timestamped scalar readings of a slow instrument (multimeter, power supply).

A power stream (PPK2) is a fixed-rate sample train; an instrument delivers a few readings per second with irregular time
stamps. A series stream stores ``(t_ns, v0, v1, ...)`` rows - one value per *channel* (a multimeter has one channel in the unit
of its current function; a power supply has voltage, current, power and the voltage setpoint) - in growing numpy arrays.

Live streams keep the last ``retention_s`` seconds; a stream opened from a recording keeps everything. Readers get
snapshots through ``window`` (decimated to a point budget with min / max per bucket of a fixed time grid, so spikes survive and old buckets do not change) and exact statistics
through ``stats``; writers call ``append`` from the acquisition thread. Everything is thread-safe.
"""
from __future__ import annotations

import math
import threading
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np


def bucket_ns(wanted_ns: float) -> int:
    """The width in ns of the cells ``SeriesStream.window`` groups readings into: at least ``wanted_ns``, in steps of 2^(1/4) (19 %) so that it
    stays the same while a window of a fixed length slides along the readings."""
    return max(1, math.ceil(2.0 ** (math.ceil(4.0 * math.log2(max(wanted_ns, 1.0))) / 4.0)))


@dataclass
class Channel:
    name: str                 # "V", "I", "P", "Vset", "DCV" ...
    unit: str                 # "V", "A", "W", "Ω" ...

    def to_dict(self) -> Dict[str, str]:
        return {"name": self.name, "unit": self.unit}


@dataclass
class SeriesStats:
    n: int
    min: float
    max: float
    mean: float
    std: float
    t0_ns: int
    t1_ns: int


class SeriesStream:
    def __init__(self, source_id: str, name: str, channels: List[Channel], color: str = "#4aa3ff", retention_s: float = 600.0,
                 meta: Optional[Dict] = None, keep_all: bool = False) -> None:
        self.source_id = source_id
        self.name = name
        self.color = color
        self.channels = list(channels)
        self._initial_channels = list(channels)
        self.retention_s = float(retention_s)
        self.meta: Dict = dict(meta or {})
        self.keep_all = keep_all                           # a recording: never trim
        self.channel_history: List[Tuple[int, List[Channel]]] = []     # (t_ns, channels from then on): a meter changing function
        self.version = 0                                   # bumps on every change (cheap "did it change" test for charts)
        self._lock = threading.RLock()
        self._cap = 1024
        self._t = np.empty(self._cap, dtype=np.int64)
        self._v = np.empty((self._cap, len(self.channels)), dtype=np.float64)
        self._n = 0
        self._listeners: List[Callable[["SeriesStream", int, np.ndarray, np.ndarray], None]] = []

    # ------------------------------------------------------------------ writing
    def add_listener(self, fn) -> None:
        self._listeners.append(fn)

    def remove_listener(self, fn) -> None:
        if fn in self._listeners:
            self._listeners.remove(fn)

    def set_channels(self, channels: List[Channel], t_ns: Optional[int] = None) -> None:
        """Rename / re-unit channels (a multimeter changing function); the number of channels is fixed. ``t_ns`` is when the
        change took effect; it is remembered so that older readings keep their own unit."""
        if len(channels) != len(self.channels):
            raise ValueError("the number of channels cannot change")
        with self._lock:
            if self._n and t_ns is not None:
                self.channel_history.append((int(t_ns), list(channels)))
            self.channels = list(channels)
            self.version += 1

    def restore_channels(self, initial: List[Channel], history: List[Tuple[int, List[Channel]]]) -> None:
        """Set the channel history of a stream loaded from a recording."""
        with self._lock:
            self._initial_channels = list(initial)
            self.channel_history = [(int(t), list(c)) for t, c in history]
            self.channels = list(history[-1][1]) if history else list(initial)
            self.version += 1

    def channels_at(self, t_ns: int) -> List[Channel]:
        """The channels (names, units) that applied at ``t_ns``."""
        with self._lock:
            cur = self._initial_channels
            for t, chans in self.channel_history:
                if t > t_ns:
                    break
                cur = chans
            return list(cur)

    def append(self, t_ns: int, values) -> None:
        row = np.asarray(values, dtype=np.float64).reshape(-1)
        if row.size != len(self.channels):
            raise ValueError(f"expected {len(self.channels)} values, got {row.size}")
        with self._lock:
            if self._n and t_ns < self._t[self._n - 1]:
                t_ns = int(self._t[self._n - 1])           # time never runs backwards inside a stream
            if self._n == self._cap:
                self._cap *= 2
                self._t = np.resize(self._t, self._cap)
                self._v = np.resize(self._v, (self._cap, len(self.channels)))
            self._t[self._n] = t_ns
            self._v[self._n] = row
            idx = self._n
            self._n += 1
            self.version += 1
            self._trim_locked(t_ns)
            listeners = list(self._listeners)
        for fn in listeners:
            fn(self, idx, np.array([t_ns], dtype=np.int64), row.reshape(1, -1))

    def extend(self, t_ns: np.ndarray, values: np.ndarray) -> None:
        """Bulk load (opening a recording)."""
        t = np.asarray(t_ns, dtype=np.int64).reshape(-1)
        v = np.asarray(values, dtype=np.float64).reshape(len(t), len(self.channels))
        with self._lock:
            self._t, self._v = t.copy(), v.copy()
            self._n = self._cap = len(t)
            if self._cap == 0:
                self._cap = 1024
                self._t = np.empty(self._cap, dtype=np.int64)
                self._v = np.empty((self._cap, len(self.channels)), dtype=np.float64)
            self.version += 1

    def _trim_locked(self, now_ns: int) -> None:
        if self.keep_all or self._n < 64:
            return
        horizon = now_ns - int(self.retention_s * 1e9)
        if self._t[0] >= horizon:
            return
        cut = int(np.searchsorted(self._t[: self._n], horizon, side="left"))
        if cut < max(32, self._n // 8):                     # trim in chunks, not on every reading
            return
        keep = self._n - cut
        self._t[:keep] = self._t[cut: self._n]
        self._v[:keep] = self._v[cut: self._n]
        self._n = keep

    # ------------------------------------------------------------------ reading
    @property
    def n(self) -> int:
        return self._n

    def time_range(self) -> Optional[Tuple[int, int]]:
        with self._lock:
            return (int(self._t[0]), int(self._t[self._n - 1])) if self._n else None

    def latest(self) -> Optional[Tuple[int, np.ndarray]]:
        with self._lock:
            return (int(self._t[self._n - 1]), self._v[self._n - 1].copy()) if self._n else None

    def _slice(self, t0_ns: int, t1_ns: int) -> Tuple[int, int]:
        t = self._t[: self._n]
        return int(np.searchsorted(t, t0_ns, side="left")), int(np.searchsorted(t, t1_ns, side="right"))

    def window(self, t0_ns: int, t1_ns: int, channel: int, max_points: int = 2000
               ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """``(t_ns, mean, lo, hi)`` of one channel over [t0, t1]. Up to ``max_points`` buckets; with fewer readings than that
        every reading is returned as it is (lo == hi == mean). NaN readings (overload, no value) stay NaN."""
        with self._lock:
            a, b = self._slice(t0_ns, t1_ns)
            t = self._t[a:b].copy()
            v = self._v[a:b, channel].copy()
        n = len(t)
        if n <= max_points or max_points < 2:
            return t, v, v, v
        # Buckets are cells of a fixed time grid (a width in 2^(1/4) steps, edges at multiples of it), not a share of the readings: a reading
        # stays in the same bucket as new readings arrive and the window slides, so a chart that redraws does not reshuffle the old part.
        width = bucket_ns(max(t1_ns - t0_ns, 1) / max(max_points - 2, 1))
        cell = t // width
        starts = np.concatenate(([0], np.flatnonzero(cell[1:] != cell[:-1]) + 1))
        with np.errstate(all="ignore"):
            lo = np.fmin.reduceat(v, starts)
            hi = np.fmax.reduceat(v, starts)
            cnt = np.add.reduceat(~np.isnan(v), starts)
            mean = np.add.reduceat(np.where(np.isnan(v), 0.0, v), starts) / np.maximum(cnt, 1)
        mean[cnt == 0] = np.nan
        return t[starts], mean, lo, hi

    def stats(self, t0_ns: int, t1_ns: int, channel: int) -> Optional[SeriesStats]:
        with self._lock:
            a, b = self._slice(t0_ns, t1_ns)
            v = self._v[a:b, channel]
            t = self._t[a:b]
            ok = v[~np.isnan(v)]
            if not len(ok):
                return None
            return SeriesStats(len(ok), float(ok.min()), float(ok.max()), float(ok.mean()),
                               float(ok.std()), int(t[0]), int(t[-1]))

    def rows(self, t0_ns: Optional[int] = None, t1_ns: Optional[int] = None) -> Tuple[np.ndarray, np.ndarray]:
        """Raw readings (copies) in a time range - everything when no range is given."""
        with self._lock:
            if t0_ns is None or t1_ns is None:
                return self._t[: self._n].copy(), self._v[: self._n].copy()
            a, b = self._slice(t0_ns, t1_ns)
            return self._t[a:b].copy(), self._v[a:b].copy()

    def sample_near(self, t_ns: int) -> Optional[Tuple[int, np.ndarray]]:
        """The reading closest to ``t_ns`` (for the shared cursor), or None when the stream is empty."""
        with self._lock:
            if not self._n:
                return None
            t = self._t[: self._n]
            i = int(np.searchsorted(t, t_ns))
            cands = [j for j in (i - 1, i) if 0 <= j < self._n]
            j = min(cands, key=lambda k: abs(int(t[k]) - t_ns))
            return int(t[j]), self._v[j].copy()

    def close(self) -> None:
        self._listeners.clear()


def fmt_value(value: float, unit: str, digits: int = 5) -> str:
    """"12.345 V", "820.0 mA" ... with an SI prefix chosen from the magnitude; NaN reads "overload"."""
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return "overload"
    if unit == "dB":
        return f"{value:.2f} dB"
    if unit in ("°C", "°F", "K", "%", ""):
        return f"{value:.{max(1, digits - 3)}f} {unit}".strip()
    a = abs(value)
    if a == 0:
        return f"{0.0:.{max(0, digits - 1)}f} {unit}"
    for scale, prefix in ((1e9, "G"), (1e6, "M"), (1e3, "k"), (1.0, ""), (1e-3, "m"), (1e-6, "µ"), (1e-9, "n"), (1e-12, "p")):
        if a >= scale or scale == 1e-12:
            v = value / scale
            whole = len(str(int(abs(v)))) if abs(v) >= 1 else 1
            return f"{v:.{max(0, digits - whole)}f} {prefix}{unit}"
    return f"{value} {unit}"
