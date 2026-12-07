"""Channels: every number the application receives, as one list the widget panels pick from.

A *channel* is a stream of ``(time, value)`` pairs with a name and a unit:

* ``p`` - the current of a PPK2 / Otii Arc (amperes; 100 kSa/s, read through the envelope pyramid),
* ``s`` - a channel of a bench instrument (a multimeter's reading, a supply's V / I / P, an attenuator channel, a chamber's
  temperature),
* ``v`` - a number a *script* publishes (``ampersift.signal``: a measurement it computed, a level it tracks),
* ``u`` - a *field* found in the lines of a UART: ``temp=23.5`` pairs, JSON objects (``{"t": 23.5, "v": 3.3}``), comma /
  space separated numbers (``1.2, 3.4, 5.6``) or a label followed by numbers (``MEAS,3.286,124.5,32.4``).

``ChannelData`` is a handle to one channel with what the widgets need: the newest value, a window of the recent past
(decimated to a point budget), the raw values of the window for statistics and spectra. Times are returned in seconds relative
to *now* (the newest moment of the session), so a window is ``[-10, 0]``.
"""
from __future__ import annotations

import json
import math
import re
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Deque, Dict, List, Optional, Tuple

import numpy as np

from ..analysis.window_stats import window_stats

if TYPE_CHECKING:                                   # (the context owns the field tracker; the import runs one way only)
    from .context import AppContext

KIND_POWER, KIND_SERIES, KIND_FIELD, KIND_VIRTUAL = "p", "s", "u", "v"
SIGNAL_SOURCE, SIGNAL_SOURCE_NAME = "script", "Script"     # the pseudo source the published numbers belong to
SIGNAL_POINTS = 50000                              # readings kept per published number
WIDGET_COLORS = ["#2f7bff", "#2ecc71", "#ff9a1f", "#9b6bff", "#22d3ee", "#ff6b9d", "#ffd23f", "#ff5d73"]
FIELD_POINTS = 20000                                # readings kept per UART field


# ------------------------------------------------------------------------------------------------ numbers in text lines
_NUM = r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?"
_KV_RE = re.compile(rf"(?P<k>[A-Za-z_][A-Za-z0-9_.\-/]{{0,31}})\s*[:=]\s*(?P<v>{_NUM})(?![\w.])")
_SPLIT_RE = re.compile(r"[,;\s]+")
_NUM_RE = re.compile(rf"^{_NUM}$")
_HEX_RE = re.compile(r"^(?:0x[0-9a-fA-F]{1,2}|[0-9a-fA-F]{2})$")


def _flatten(obj, prefix: str, out: List[Tuple[str, float]]) -> None:
    if isinstance(obj, bool):
        return
    if isinstance(obj, (int, float)):
        if math.isfinite(obj):
            out.append((prefix or "value", float(obj)))
    elif isinstance(obj, dict):
        for k, v in obj.items():
            _flatten(v, f"{prefix}.{k}" if prefix else str(k), out)
    elif isinstance(obj, list):
        for i, v in enumerate(obj, 1):
            _flatten(v, f"{prefix}[{i}]" if prefix else f"v{i}", out)


def parse_line(text: str) -> Tuple[str, List[Tuple[str, float]]]:
    """``(type, [(field name, value)])`` of one line: type is JSON, KV, CSV, HEX or TEXT (no numbers worth plotting)."""
    s = text.strip()
    if not s:
        return "TEXT", []
    if s[0] in "{[" and s[-1] in "}]":
        try:
            fields: List[Tuple[str, float]] = []
            _flatten(json.loads(s), "", fields)
            return "JSON", fields
        except ValueError:
            pass
    pairs = [(m.group("k"), float(m.group("v"))) for m in _KV_RE.finditer(s)]
    if pairs:
        return "KV", pairs
    tokens = [t for t in _SPLIT_RE.split(s) if t]
    if tokens and all(_HEX_RE.match(t) for t in tokens) and any(t.lower().startswith("0x") or any(c in "abcdefABCDEF" for c in t)
                                                                  for t in tokens) and len(tokens) > 1:
        return "HEX", []
    nums = [bool(_NUM_RE.match(t)) for t in tokens]
    if tokens and all(nums):
        return "CSV", [(f"v{i}", float(t)) for i, t in enumerate(tokens, 1)]
    if len(tokens) > 1 and not nums[0] and all(nums[1:]):                        # MEAS,3.286,124.5 : a label and its values
        label = re.split(r"[:=]", tokens[0])[-1] or tokens[0]
        return "CSV", [(f"{label}.{i}", float(t)) for i, t in enumerate(tokens[1:], 1)]
    if len(tokens) >= 2 and len(tokens) % 2 == 0 and all(not nums[i] and nums[i + 1] for i in range(0, len(tokens), 2)):
        return "CSV", [(tokens[i], float(tokens[i + 1])) for i in range(0, len(tokens), 2)]
    return "TEXT", []


def parse_numbers(text: str) -> List[Tuple[str, float]]:
    return parse_line(text)[1]


class _FieldSeries:
    __slots__ = ("t", "v")

    def __init__(self) -> None:
        self.t: Deque[int] = deque(maxlen=FIELD_POINTS)
        self.v: Deque[float] = deque(maxlen=FIELD_POINTS)


class UartFields:
    """The numbers found in the lines of the live UART sources, as growing series (one per field name and source).

    Every widget asks ``update()`` before it draws; the lines are read once, whoever asks, at most about 7 times a second."""

    def __init__(self, ctx: "AppContext") -> None:
        self.ctx = ctx
        self._pos: Dict[str, int] = {}
        self._series: Dict[Tuple[str, str, str], _FieldSeries] = {}
        self._names: Dict[Tuple[str, str], List[str]] = {}
        self._last = 0.0

    def update(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last < 0.15:
            return
        self._last = now
        for sid, sess in list(self.ctx.sessions.items()):
            log = sess.log
            if log is None or sess.kind != "live":
                continue
            start, end = log.start, log.end
            pos = self._pos.get(sid)
            if pos is None:
                pos = max(start, end - 4000)                       # the first look: the recent lines only
            if end < pos:                                          # the log was cleared
                pos = start
            pos = max(pos, start)
            if end <= pos:
                self._pos[sid] = pos
                continue
            stop = min(end, pos + 20000)
            texts, times, srcs = log.texts(pos, stop), log.times(pos, stop), log.source_indices(pos, stop)
            ids = list(log.source_ids)
            for text, t, si in zip(texts, times, srcs):
                if not (0 <= int(si) < len(ids)):
                    continue
                for name, value in parse_numbers(text):
                    self._add(sid, ids[int(si)], name, int(t), value)
            self._pos[sid] = stop

    def _add(self, session: str, source: str, name: str, t_ns: int, value: float) -> None:
        key = (session, source, name)
        s = self._series.get(key)
        if s is None:
            s = self._series[key] = _FieldSeries()
            self._names.setdefault((session, source), []).append(name)
        s.t.append(t_ns)
        s.v.append(value)

    def sources(self) -> List[Tuple[str, str]]:
        return [k for k, names in self._names.items() if names]

    def names(self, session: str, source: str) -> List[str]:
        return list(self._names.get((session, source), []))

    def arrays(self, session: str, source: str, name: str) -> Optional[Tuple[np.ndarray, np.ndarray]]:
        s = self._series.get((session, source, name))
        if s is None or not s.t:
            return None
        n = min(len(s.t), len(s.v))
        return (np.fromiter(s.t, dtype=np.int64, count=n), np.fromiter(s.v, dtype=np.float64, count=n))

    def clear(self) -> None:
        self._series.clear()
        self._names.clear()
        self._pos.clear()


class _Published:
    __slots__ = ("unit", "color", "t", "v")

    def __init__(self, unit: str, color: str) -> None:
        self.unit, self.color = unit, color
        self.t: Deque[int] = deque(maxlen=SIGNAL_POINTS)
        self.v: Deque[float] = deque(maxlen=SIGNAL_POINTS)


class ScriptSignals:
    """The numbers scripts publish (``ampersift.signal``) as growing series, one per name: channels of kind ``v`` that every widget card can
    show, like the numbers found in UART lines. Thread safe: a script appends while the cards read."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._signals: Dict[str, _Published] = {}

    def define(self, name: str, unit: str = "", color: str = "") -> None:
        """Make the channel ``name`` (or change the unit / colour of the existing one; a colour not given is the next of the library's)."""
        with self._lock:
            sig = self._signals.get(name)
            if sig is None:
                sig = self._signals[name] = _Published(unit, color or WIDGET_COLORS[len(self._signals) % len(WIDGET_COLORS)])
            else:
                sig.unit = unit or sig.unit
                sig.color = color or sig.color

    def names(self) -> List[str]:
        with self._lock:
            return list(self._signals)

    def has(self, name: str) -> bool:
        with self._lock:
            return name in self._signals

    def style(self, name: str) -> Tuple[str, str]:
        """``(unit, colour)`` of a channel."""
        with self._lock:
            sig = self._signals.get(name)
            return (sig.unit, sig.color) if sig is not None else ("", "")

    def append(self, name: str, t_ns: int, value: float) -> None:
        """A reading at session time ``t_ns``; a time earlier than the last reading is taken as the last one's (the series stay in order)."""
        with self._lock:
            sig = self._signals[name]
            if sig.t and t_ns < sig.t[-1]:
                t_ns = sig.t[-1]
            sig.t.append(int(t_ns))
            sig.v.append(float(value))

    def extend(self, name: str, t_ns, values) -> None:
        for t, v in zip(t_ns, values):
            self.append(name, int(t), float(v))

    def arrays(self, name: str) -> Optional[Tuple[np.ndarray, np.ndarray]]:
        with self._lock:
            sig = self._signals.get(name)
            if sig is None or not sig.t:
                return None
            n = min(len(sig.t), len(sig.v))
            return (np.fromiter(sig.t, dtype=np.int64, count=n), np.fromiter(sig.v, dtype=np.float64, count=n))

    def last(self, name: str) -> Optional[Tuple[int, float]]:
        """``(t_ns, value)`` of the newest reading, None before the first."""
        with self._lock:
            sig = self._signals.get(name)
            return (sig.t[-1], sig.v[-1]) if sig is not None and sig.t and sig.v else None

    def clear(self, name: str) -> None:
        with self._lock:
            sig = self._signals.get(name)
            if sig is not None:
                sig.t.clear()
                sig.v.clear()

    def remove(self, name: str) -> bool:
        with self._lock:
            return self._signals.pop(name, None) is not None


# ------------------------------------------------------------------------------------------------------ the channel list
@dataclass(frozen=True)
class ChannelInfo:
    key: str                      # "<kind>|<session>|<source>|<name>"
    kind: str
    session: str
    source: str
    name: str                     # "I", "V", "CH2", "temp"
    unit: str                     # "A", "V", "dB", "°C", "" (a UART field has none)
    label: str                    # "PPK A · I"
    source_name: str
    color: str                    # the colour of its device


def channel_key(kind: str, session: str, source: str, name: str) -> str:
    return f"{kind}|{session}|{source}|{name}"


def split_key(key: str) -> Tuple[str, str, str, str]:
    parts = key.split("|", 3)
    return (parts[0], parts[1], parts[2], parts[3]) if len(parts) == 4 else ("", "", "", "")


def list_channels(ctx: "AppContext") -> List[ChannelInfo]:
    """Everything a widget can show now: PPK2 / Arc current, instrument channels, UART fields - live session first."""
    out: List[ChannelInfo] = []
    ctx.uart_fields.update(force=True)
    for sid, sess in ctx.sessions.items():
        tag = "" if sess.kind == "live" else f" [{sess.name}]"
        for src in sess.stream_ids():
            name = sess.source_name(src) + tag
            out.append(ChannelInfo(channel_key(KIND_POWER, sid, src, "I"), KIND_POWER, sid, src, "I", "A", f"{name} · I", name,
                                   sess.source_color(src)))
        for src in sess.series_ids():
            st = sess.series[src]
            name = sess.source_name(src) + tag
            for c in st.channels:
                out.append(ChannelInfo(channel_key(KIND_SERIES, sid, src, c.name), KIND_SERIES, sid, src, c.name, c.unit,
                                       f"{name} · {c.name}", name, sess.source_color(src)))
        if sess.kind == "live":
            for (fsid, src) in ctx.uart_fields.sources():
                if fsid != sid:
                    continue
                name = sess.source_name(src)
                for field in ctx.uart_fields.names(sid, src):
                    out.append(ChannelInfo(channel_key(KIND_FIELD, sid, src, field), KIND_FIELD, sid, src, field, "",
                                           f"{name} · {field}", name, sess.source_color(src)))
    for name in ctx.script_signals.names():
        unit, color = ctx.script_signals.style(name)
        out.append(ChannelInfo(channel_key(KIND_VIRTUAL, "live", SIGNAL_SOURCE, name), KIND_VIRTUAL, "live", SIGNAL_SOURCE, name, unit,
                               f"{SIGNAL_SOURCE_NAME} · {name}", SIGNAL_SOURCE_NAME, color))
    return out


def default_keys(ctx: "AppContext", count: int = 4) -> List[str]:
    """What a widget shows before its channels are chosen: the first ``count`` channels, those of the focused device first."""
    chans = list_channels(ctx)
    focus = ctx.focus_source
    chans.sort(key=lambda c: 0 if c.source == focus else 1)
    return [c.key for c in chans[:count]]


# --------------------------------------------------------------------------------------------------------- the handle
class ChannelData:
    """One channel: the newest value, windows of the recent past, raw values for analysis."""

    def __init__(self, ctx: "AppContext", info: ChannelInfo) -> None:
        self.ctx, self.info = ctx, info

    # ---- identity
    @property
    def key(self) -> str:
        return self.info.key

    @property
    def label(self) -> str:
        return self.info.label

    @property
    def name(self) -> str:
        return self.info.name

    @property
    def unit(self) -> str:
        return self.info.unit

    # ---- underlying data
    def _stream(self):
        i = self.info
        if i.kind == KIND_POWER:
            return self.ctx.stream((i.session, i.source))
        if i.kind == KIND_SERIES:
            return self.ctx.series((i.session, i.source))
        return None

    def _channel_index(self, st) -> int:
        for k, c in enumerate(st.channels):
            if c.name == self.info.name:
                return k
        return -1

    def _field_arrays(self):
        """The readings of a channel that is not a stream: a field of a UART line or a number a script published."""
        i = self.info
        if i.kind == KIND_VIRTUAL:
            return self.ctx.script_signals.arrays(i.name)
        return self.ctx.uart_fields.arrays(i.session, i.source, i.name)

    def alive(self) -> bool:
        """Whether the channel still exists (its device was not removed, its field still appears)."""
        i = self.info
        if i.kind == KIND_VIRTUAL:
            return self.ctx.script_signals.has(i.name)
        if i.kind == KIND_FIELD:
            return self.ctx.uart_fields.arrays(i.session, i.source, i.name) is not None
        st = self._stream()
        return st is not None and (i.kind == KIND_POWER or self._channel_index(st) >= 0)

    def anchor_ns(self) -> int:
        """Session time of "now": the clock for a live session, the end of the data for a recording."""
        sess = self.ctx.sessions.get(self.info.session)
        if sess is None:
            return 0
        if sess.kind == "live":
            return int(sess.clock.now())
        ext = sess.time_extent()
        return int(ext[1]) if ext else 0

    def now_s(self) -> float:
        return self.anchor_ns() / 1e9

    def wall_s(self, t_rel_s: float = 0.0) -> float:
        """Wall-clock time (epoch seconds) of a time relative to now."""
        sess = self.ctx.sessions.get(self.info.session)
        base = sess.clock.t0_wall_ns / 1e9 if sess is not None else 0.0
        return base + self.now_s() + float(t_rel_s)

    # ---- reading
    def window_full(self, seconds: float, max_points: int = 1200
                    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """``(t_rel_s, mean, lo, hi)`` of the last ``seconds`` (t_rel in [-seconds, 0])."""
        empty = np.empty(0)
        anchor = self.anchor_ns()
        t0, t1 = anchor - int(seconds * 1e9), anchor
        i = self.info
        if i.kind == KIND_POWER:
            st = self._stream()
            if st is None:
                return empty, empty, empty, empty
            envs = st.query_envelope(t0, t1, max_points)
            if not envs:
                return empty, empty, empty, empty
            t = np.concatenate([e.t_ns for e in envs]).astype(np.float64)
            return ((t - anchor) / 1e9, np.concatenate([e.mean for e in envs]).astype(np.float64) * 1e-6,
                    np.concatenate([e.mn for e in envs]).astype(np.float64) * 1e-6,
                    np.concatenate([e.mx for e in envs]).astype(np.float64) * 1e-6)
        if i.kind == KIND_SERIES:
            st = self._stream()
            k = self._channel_index(st) if st is not None else -1
            if k < 0:
                return empty, empty, empty, empty
            t, mean, lo, hi = st.window(t0, t1, k, max_points)
            return (t.astype(np.float64) - anchor) / 1e9, mean, lo, hi
        arr = self._field_arrays()
        if arr is None:
            return empty, empty, empty, empty
        t, v = arr
        a = int(np.searchsorted(t, t0, side="left"))
        t, v = t[a:], v[a:]
        if len(t) > max_points > 1:
            step = len(t) / max_points
            idx = (np.arange(max_points) * step).astype(np.int64)
            t, v = t[idx], v[idx]
        return (t.astype(np.float64) - anchor) / 1e9, v, v, v

    def window(self, seconds: float, max_points: int = 1200) -> Tuple[np.ndarray, np.ndarray]:
        t, mean, _lo, _hi = self.window_full(seconds, max_points)
        return t, mean

    def latest(self) -> Optional[Tuple[float, float]]:
        """``(age_s, value)`` of the newest reading (value NaN: an overload), None before the first one."""
        i = self.info
        anchor = self.anchor_ns()
        if i.kind == KIND_POWER:
            t, mean, _lo, _hi = self.window_full(0.5, 24)
            ok = np.nonzero(np.isfinite(mean))[0]
            if not len(ok):
                return None
            return float(-t[ok[-1]]), float(mean[ok[-1]])
        if i.kind == KIND_SERIES:
            st = self._stream()
            k = self._channel_index(st) if st is not None else -1
            last = st.latest() if st is not None and k >= 0 else None
            if last is None:
                return None
            return max(0.0, (anchor - last[0]) / 1e9), float(last[1][k])
        arr = self._field_arrays()
        if arr is None:
            return None
        return max(0.0, (anchor - int(arr[0][-1])) / 1e9), float(arr[1][-1])

    def values(self, seconds: float, max_points: int = 20000) -> Tuple[np.ndarray, np.ndarray]:
        """``(t_rel_s, value)`` of the readings of the last ``seconds`` as they are (a PPK2 as a 20000 point envelope)."""
        i = self.info
        if i.kind == KIND_SERIES:
            st = self._stream()
            k = self._channel_index(st) if st is not None else -1
            if k < 0:
                return np.empty(0), np.empty(0)
            anchor = self.anchor_ns()
            t, v = st.rows(anchor - int(seconds * 1e9), anchor)
            return (t.astype(np.float64) - anchor) / 1e9, v[:, k].astype(np.float64) if len(v) else np.empty(0)
        return self.window(seconds, max_points)

    def stats(self, seconds: float) -> Optional[Dict[str, float]]:
        """n, last, min, max, mean, std, rms, median, pk-pk, rate of the last ``seconds`` (a PPK2's rms / median from the envelope)."""
        return self.stats_between(-float(seconds), math.inf)

    def stats_between(self, a_rel: float, b_rel: float) -> Optional[Dict[str, float]]:
        """The same for the readings between ``a_rel`` and ``b_rel`` seconds, relative to now (the X of a plot of the last seconds)."""
        seconds = max(1e-6, -float(a_rel))
        if self.info.kind == KIND_POWER:
            t, v, lo, hi = self.window_full(seconds, 20000)             # (one read: the stream keeps growing)
        else:
            t, v = self.values(seconds)
            lo = hi = None
        if not len(v):
            return None
        keep = (t >= a_rel) & (t <= b_rel)
        return window_stats(t[keep], v[keep], None if lo is None else lo[keep], None if hi is None else hi[keep])

    def uniform(self, n: int, seconds: float) -> Tuple[np.ndarray, float]:
        """``(values, rate_hz)``: the last ``n`` readings on an even time grid, for spectra. A PPK2 is read at its sample rate
        (raw samples); an instrument or a field is interpolated onto ``n`` points of the last ``seconds``."""
        i = self.info
        if i.kind == KIND_POWER:
            st = self._stream()
            if st is None:
                return np.empty(0), 0.0
            rng = st.time_range()                                    # (from the newest sample: it arrives in bursts, a little behind the clock)
            if rng is None:
                return np.empty(0), st.rate_hz
            span = n / st.rate_hz * 1.05
            parts = [x for _t, x, _lg, _r in st.iter_raw(rng[1] - int(span * 1e9), rng[1])]
            if not parts:
                return np.empty(0), st.rate_hz
            x = np.concatenate(parts).astype(np.float64) * 1e-6
            return x[-n:], float(st.rate_hz)
        t, v = self.values(seconds)
        ok = np.isfinite(v)
        t, v = t[ok], v[ok]
        if len(t) < 4 or t[-1] - t[0] <= 0:
            return np.empty(0), 0.0
        m = int(min(n, max(8, len(t))))
        grid = np.linspace(t[0], t[-1], m)
        return np.interp(grid, t, v), (m - 1) / float(t[-1] - t[0])


def resolve(ctx: "AppContext", key: str) -> Optional[ChannelData]:
    """The handle of a channel key (None when its device or field is not there now)."""
    kind, session, source, name = split_key(key)
    if not kind:
        return None
    sess = ctx.sessions.get(session)
    if sess is None:
        return None
    if kind == KIND_POWER:
        if source not in sess.streams:
            return None
        info = ChannelInfo(key, kind, session, source, "I", "A", f"{sess.source_name(source)} · I", sess.source_name(source),
                           sess.source_color(source))
    elif kind == KIND_SERIES:
        st = sess.series.get(source)
        ch = next((c for c in (st.channels if st else []) if c.name == name), None)
        if ch is None:
            return None
        info = ChannelInfo(key, kind, session, source, name, ch.unit, f"{sess.source_name(source)} · {name}",
                           sess.source_name(source), sess.source_color(source))
    elif kind == KIND_VIRTUAL:
        if session != "live" or not ctx.script_signals.has(name):
            return None
        unit, color = ctx.script_signals.style(name)
        info = ChannelInfo(key, kind, session, SIGNAL_SOURCE, name, unit, f"{SIGNAL_SOURCE_NAME} · {name}", SIGNAL_SOURCE_NAME, color)
    else:
        info = ChannelInfo(key, kind, session, source, name, "", f"{sess.source_name(source)} · {name}",
                           sess.source_name(source), sess.source_color(source))
    return ChannelData(ctx, info)


# ------------------------------------------------------------------------------------------------------------ formatting
PREFIXES = ((1e9, "G"), (1e6, "M"), (1e3, "k"), (1.0, ""), (1e-3, "m"), (1e-6, "µ"), (1e-9, "n"), (1e-12, "p"))
UNPREFIXED = ("°C", "°F", "K", "%", "dB", "", "Hz", "s")


def si_split(value: float, unit: str, digits: int = 4) -> Tuple[str, str]:
    """``("820.0", "mA")``: the number and the unit with an SI prefix chosen from the magnitude (NaN: ``("—", unit)``)."""
    if value is None or not math.isfinite(value):
        return "—", unit
    if unit in UNPREFIXED:
        decimals = {"°C": 1, "°F": 1, "K": 1, "%": 1, "dB": 2, "Hz": 2, "s": 3}.get(unit)
        return (f"{value:.{decimals}f}" if decimals is not None else f"{value:.4g}"), unit
    a = abs(value)
    if a == 0:
        return f"{0.0:.{max(0, digits - 1)}f}", unit
    for scale, pre in PREFIXES:
        if a >= scale or scale == 1e-12:
            v = value / scale
            whole = len(str(int(abs(v)))) if abs(v) >= 1 else 1
            return f"{v:.{max(0, digits - whole)}f}", f"{pre}{unit}"
    return f"{value:g}", unit


def si_scale(top: float, unit: str) -> Tuple[float, str]:
    """Factor and prefix that show magnitudes up to ``top`` of ``unit`` readably (axes)."""
    if unit in UNPREFIXED or not math.isfinite(top) or top <= 0:
        return 1.0, ""
    for scale, pre in PREFIXES:
        if top >= scale or scale == 1e-12:
            return scale, pre
    return 1.0, ""
