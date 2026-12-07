"""Oscilloscope measurements, cursors, math channels, FFT and protocol decoding on waveform samples (numpy only).

Everything works on a plain array of volts ``y`` sampled at ``rate`` samples per second - a whole frame or the part between two
cursors (``frame_slice``). Conventions:

* **Top / base** come from a 100-bin histogram of the samples: the most populated level in the upper and in the lower half of
  the span (the flat parts of a pulse, unaffected by overshoot and ringing). When that level holds less than 5 % of the samples
  (a triangle) or is the extreme itself (a sine, a pulse without overshoot) they are the maximum / minimum. Amplitude = top - base.
* **Edges** are crossings of the 50 % level (``(top + base) / 2``) with a hysteresis of 10 % of the amplitude: a rising edge
  needs the signal to come from below 45 % and to reach 55 %; the crossing time is interpolated between the two samples around
  the 50 % level, so periods are resolved far below one sample.
* **Frequency / period** use the mean spacing of the rising edges (the falling edges when there are fewer than two rising ones).
  **Cycle mean / cycle RMS** use the samples from the first to the last rising edge (a whole number of periods).
* **+Width / -width** are the mean times from a rising to the next falling edge (and back); **+duty / -duty** divide them by the
  period. **Rise / fall time** are the mean 10 %-90 % (90 %-10 %) transition times of the edges, interpolated.
* **Overshoot** = (max - top) / amplitude, **preshoot** = (base - min) / amplitude, in percent.
* **Phase / delay** (CH1 -> CH2): the time from a CH1 rising edge to the nearest CH2 rising edge, wrapped into half a period
  each way; phase = 360 deg x delay / period (positive = CH2 lags).

A measurement that does not apply (no edges, a flat line) is NaN. FFT magnitudes are corrected for the window's coherent gain,
so a sine of amplitude A reads A / sqrt(2) Vrms (-3.01 dB re A dBV) at its frequency.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Tuple

import numpy as np

# key -> (label, unit)
MEASUREMENTS: Dict[str, Tuple[str, str]] = {
    "freq": ("Frequency", "Hz"), "period": ("Period", "s"), "pk2pk": ("Peak-to-peak", "V"), "amplitude": ("Amplitude", "V"),
    "max": ("Max", "V"), "min": ("Min", "V"), "top": ("Top", "V"), "base": ("Base", "V"), "mean": ("Mean", "V"),
    "cycle_mean": ("Cycle mean", "V"), "rms": ("RMS", "V"), "cycle_rms": ("Cycle RMS", "V"), "ac_rms": ("AC RMS", "V"),
    "pos_duty": ("+Duty", "%"), "neg_duty": ("-Duty", "%"), "pos_width": ("+Width", "s"), "neg_width": ("-Width", "s"),
    "rise": ("Rise time", "s"), "fall": ("Fall time", "s"), "overshoot": ("Overshoot", "%"), "preshoot": ("Preshoot", "%"),
}
MATH_OPS = ("CH1+CH2", "CH1-CH2", "CH2-CH1", "CH1*CH2", "CH1/CH2")
FFT_WINDOWS = ("rect", "hann", "hamming", "blackman")
FFT_UNITS = ("dBV", "Vrms")

NAN = float("nan")
HYSTERESIS = 0.10                    # of the amplitude, around the 50 % level
MODE_MIN_SHARE = 0.05                # a histogram level must hold this share of the samples to be top / base


# ================================================================================================= levels and edges
def levels(y: np.ndarray, bins: int = 100) -> Tuple[float, float]:
    """(top, base) of a waveform from its histogram (see the module text); NaNs are ignored."""
    v = np.asarray(y, dtype=np.float64)
    v = v[np.isfinite(v)]
    if not len(v):
        return NAN, NAN
    lo, hi = float(v.min()), float(v.max())
    if hi - lo <= 0:
        return hi, lo
    counts, edges = np.histogram(v, bins=bins, range=(lo, hi))
    half = bins // 2

    def mode(first: int, last: int, extreme: int, fallback: float) -> float:
        k = first + int(np.argmax(counts[first:last]))
        if counts[k] < MODE_MIN_SHARE * len(v) or abs(k - extreme) < 2:      # no flat level, or it is the extreme itself
            return fallback
        a, b = edges[max(0, k - 1)], edges[min(bins, k + 2)]                 # the mode bin and its neighbours
        near = v[(v >= a) & (v <= b)]
        return float(near.mean()) if len(near) else fallback

    return mode(half, bins, bins - 1, hi), mode(0, half, 0, lo)


def crossings(y: np.ndarray, level: float, hysteresis: float) -> Tuple[np.ndarray, np.ndarray]:
    """Fractional sample positions of the rising and falling crossings of ``level``; a crossing counts only when the signal
    comes from beyond ``level -/+ hysteresis / 2`` and reaches ``level +/- hysteresis / 2``."""
    v = np.asarray(y, dtype=np.float64)
    h = abs(hysteresis) / 2.0
    st = np.where(v > level + h, 1, np.where(v < level - h, -1, 0))
    idx = np.flatnonzero(st)
    rising: List[float] = []
    falling: List[float] = []
    if len(idx) < 2:
        return np.empty(0), np.empty(0)
    sv = st[idx]
    for k in np.flatnonzero(sv[1:] != sv[:-1]) + 1:
        a, b = int(idx[k - 1]), int(idx[k])
        seg = v[a:b + 1]
        if sv[k] == 1:
            j = np.flatnonzero((seg[:-1] < level) & (seg[1:] >= level))
        else:
            j = np.flatnonzero((seg[:-1] > level) & (seg[1:] <= level))
        if not len(j):
            continue
        j = int(j[-1])
        y0, y1 = seg[j], seg[j + 1]
        pos = a + j + ((level - y0) / (y1 - y0) if y1 != y0 else 0.0)
        (rising if sv[k] == 1 else falling).append(pos)
    return np.asarray(rising), np.asarray(falling)


def _edges_of(v: np.ndarray, top: float, base: float) -> Tuple[np.ndarray, np.ndarray]:
    amp = top - base
    if not (amp > 0):
        return np.empty(0), np.empty(0)
    return crossings(v, (top + base) / 2.0, HYSTERESIS * amp)


def _period(r: np.ndarray, f: np.ndarray) -> float:
    e = r if len(r) >= 2 else f
    return float((e[-1] - e[0]) / (len(e) - 1)) if len(e) >= 2 else NAN


def _cross_back(v: np.ndarray, start: int, level: float, stop: int, rising: bool) -> float:
    """Going back from ``start`` (not below ``stop``): the fractional position where ``v`` last crossed ``level``."""
    seg = v[stop:start + 1]
    j = np.flatnonzero(seg <= level) if rising else np.flatnonzero(seg >= level)
    if not len(j) or j[-1] + 1 >= len(seg):
        return NAN
    k = int(j[-1])
    y0, y1 = seg[k], seg[k + 1]
    return stop + k + ((level - y0) / (y1 - y0) if y1 != y0 else 0.0)


def _cross_fwd(v: np.ndarray, start: int, level: float, stop: int, rising: bool) -> float:
    """Going forward from ``start`` (not beyond ``stop``): the fractional position where ``v`` first reaches ``level``."""
    seg = v[start:stop + 1]
    j = np.flatnonzero(seg >= level) if rising else np.flatnonzero(seg <= level)
    if not len(j) or j[0] == 0:
        return NAN
    k = int(j[0])
    y0, y1 = seg[k - 1], seg[k]
    return start + k - 1 + ((level - y0) / (y1 - y0) if y1 != y0 else 0.0)


def _transition_times(v: np.ndarray, edges: np.ndarray, others: np.ndarray, lo_ref: float, hi_ref: float, rising: bool) -> float:
    """Mean 10-90 % (rising) or 90-10 % (falling) time in samples of the given 50 % crossings."""
    out = []
    n = len(v)
    for c in edges:
        before = others[others < c]
        after = others[others > c]
        a = int(math.ceil(before[-1])) if len(before) else 0
        b = int(math.floor(after[0])) if len(after) else n - 1
        j = int(math.floor(c))
        if rising:
            t0 = _cross_back(v, j, lo_ref, a, True)
            t1 = _cross_fwd(v, j + 1, hi_ref, b, True)
        else:
            t0 = _cross_back(v, j, hi_ref, a, False)
            t1 = _cross_fwd(v, j + 1, lo_ref, b, False)
        if np.isfinite(t0) and np.isfinite(t1) and t1 >= t0:
            out.append(t1 - t0)
    return float(np.mean(out)) if out else NAN


def _widths(first: np.ndarray, second: np.ndarray) -> float:
    w = []
    for a in first:
        j = np.searchsorted(second, a, side="right")
        if j < len(second):
            w.append(second[j] - a)
    return float(np.mean(w)) if w else NAN


# ================================================================================================= measurements
def measure(y: np.ndarray, rate: float, keys: Optional[Iterable[str]] = None) -> Dict[str, float]:
    """The measurements ``keys`` (default: all of ``MEASUREMENTS``) of the samples ``y`` taken at ``rate`` Sa/s, in the units of
    ``MEASUREMENTS`` (V, s, Hz, %). Not applicable -> NaN."""
    keys = list(MEASUREMENTS) if keys is None else list(keys)
    v = np.asarray(y, dtype=np.float64)
    v = v[np.isfinite(v)] if not np.isfinite(v).all() else v
    out = {k: NAN for k in keys}
    if not len(v) or rate <= 0:
        return out
    vmax, vmin, mean = float(v.max()), float(v.min()), float(v.mean())
    top, base = levels(v)
    amp = top - base
    need_edges = any(k in keys for k in ("freq", "period", "cycle_mean", "cycle_rms", "pos_duty", "neg_duty", "pos_width",
                                          "neg_width", "rise", "fall"))
    r, f = _edges_of(v, top, base) if need_edges else (np.empty(0), np.empty(0))
    per = _period(r, f)
    vals = {"max": vmax, "min": vmin, "pk2pk": vmax - vmin, "top": top, "base": base, "amplitude": amp, "mean": mean,
            "rms": float(np.sqrt(np.mean(v * v))), "ac_rms": float(np.std(v))}
    if np.isfinite(per) and per > 0:
        vals["period"] = per / rate
        vals["freq"] = rate / per
        if len(r) >= 2:
            seg = v[int(math.ceil(r[0])):int(math.ceil(r[-1]))]
            if len(seg):
                vals["cycle_mean"] = float(seg.mean())
                vals["cycle_rms"] = float(np.sqrt(np.mean(seg * seg)))
        pw, nw = _widths(r, f), _widths(f, r)
        vals["pos_width"], vals["neg_width"] = pw / rate, nw / rate
        vals["pos_duty"], vals["neg_duty"] = 100.0 * pw / per, 100.0 * nw / per
    if amp > 0:
        vals["overshoot"] = 100.0 * (vmax - top) / amp
        vals["preshoot"] = 100.0 * (base - vmin) / amp
        lo_ref, hi_ref = base + 0.1 * amp, base + 0.9 * amp
        if "rise" in keys and len(r):
            vals["rise"] = _transition_times(v, r, f, lo_ref, hi_ref, True) / rate
        if "fall" in keys and len(f):
            vals["fall"] = _transition_times(v, f, r, lo_ref, hi_ref, False) / rate
    for k in keys:
        if k in vals:
            out[k] = float(vals[k])
    return out


def phase_delay(a: np.ndarray, b: np.ndarray, rate: float) -> Tuple[float, float]:
    """(phase in degrees, delay in s) of ``b`` against ``a`` from their rising 50 % crossings (see the module text); NaNs when
    either has no edges."""
    va, vb = np.asarray(a, dtype=np.float64), np.asarray(b, dtype=np.float64)
    ra, fa = _edges_of(va, *levels(va))
    rb, _ = _edges_of(vb, *levels(vb))
    per = _period(ra, fa)
    if not len(ra) or not len(rb) or not np.isfinite(per) or per <= 0:
        return NAN, NAN
    d = []
    for e in ra:
        k = int(np.argmin(np.abs(rb - e)))
        x = (rb[k] - e + per / 2) % per - per / 2           # wrapped into (-T/2, T/2]
        d.append(x if x != -per / 2 else per / 2)
    delay = float(np.median(d))
    return 360.0 * delay / per, delay / rate


# ================================================================================================= frames, cursors, math
def frame_slice(frame, channel: str, t0_s: Optional[float] = None, t1_s: Optional[float] = None) -> np.ndarray:
    """The samples of ``channel`` of a ScopeFrame between ``t0_s`` and ``t1_s`` seconds from the trigger point (None = the
    frame's start / end)."""
    y = frame.channels.get(channel)
    if y is None:
        return np.empty(0, dtype=np.float32)
    i0 = 0 if t0_s is None else frame.index_at(t0_s)
    i1 = len(y) - 1 if t1_s is None else frame.index_at(t1_s)
    i0, i1 = min(i0, i1), max(i0, i1)
    return y[i0:i1 + 1]


def measure_frame(frame, channel: str, keys: Optional[Iterable[str]] = None, t0_s: Optional[float] = None,
                  t1_s: Optional[float] = None) -> Dict[str, float]:
    """``measure`` of one channel of a ScopeFrame, the whole frame or between two cursor times (s from the trigger point)."""
    return measure(frame_slice(frame, channel, t0_s, t1_s), frame.sample_rate, keys)


def value_at(frame, channel: str, t_s: float) -> float:
    """The (linearly interpolated) value of a channel ``t_s`` seconds from the trigger point; NaN outside the frame."""
    y = frame.channels.get(channel)
    if y is None or not len(y):
        return NAN
    x = frame.trigger_index + t_s * frame.sample_rate
    if x < 0 or x > len(y) - 1:
        return NAN
    return float(np.interp(x, np.arange(len(y)), y))


def cursor_values(frame, x1: Optional[float] = None, x2: Optional[float] = None, y1: Optional[float] = None,
                  y2: Optional[float] = None) -> dict:
    """Cursor readouts. Times ``x1`` / ``x2`` in s from the trigger point, levels ``y1`` / ``y2`` in V (None = not shown).
    Returns ``{"x1", "x2", "dx", "inv_dx", "y1", "y2", "dy", "channels": {name: {"x1": V, "x2": V, "dv": V}}}`` with NaN for
    what is not defined (``inv_dx`` = 1 / dx in Hz)."""
    def num(v):
        return NAN if v is None else float(v)
    dx = num(x2) - num(x1)
    out = {"x1": num(x1), "x2": num(x2), "dx": dx, "inv_dx": 1.0 / dx if dx and np.isfinite(dx) else NAN,
           "y1": num(y1), "y2": num(y2), "dy": num(y2) - num(y1), "channels": {}}
    if frame is not None:
        for name in frame.channels:
            a = value_at(frame, name, x1) if x1 is not None else NAN
            b = value_at(frame, name, x2) if x2 is not None else NAN
            out["channels"][name] = {"x1": a, "x2": b, "dv": b - a}
    return out


def math_channel(op: str, ch1: np.ndarray, ch2: np.ndarray) -> np.ndarray:
    """``op`` (one of ``MATH_OPS``) sample by sample; the result has the shorter length; a division by (almost) 0 is NaN."""
    if op not in MATH_OPS:
        raise ValueError(f"unknown math operation {op!r} (one of {', '.join(MATH_OPS)})")
    n = min(len(ch1), len(ch2))
    a, b = np.asarray(ch1[:n], dtype=np.float64), np.asarray(ch2[:n], dtype=np.float64)
    if op == "CH1+CH2":
        r = a + b
    elif op == "CH1-CH2":
        r = a - b
    elif op == "CH2-CH1":
        r = b - a
    elif op == "CH1*CH2":
        r = a * b
    else:
        with np.errstate(divide="ignore", invalid="ignore"):
            r = np.where(np.abs(b) > 1e-12, a / np.where(np.abs(b) > 1e-12, b, 1.0), np.nan)
    return r.astype(np.float32)


def math_frame(frame, op: str) -> Optional[np.ndarray]:
    """``math_channel`` of a ScopeFrame's CH1 and CH2 (None when one of them is off)."""
    if "CH1" not in frame.channels or "CH2" not in frame.channels:
        return None
    return math_channel(op, frame.channels["CH1"], frame.channels["CH2"])


# ================================================================================================= FFT
def _window(name: str, n: int) -> np.ndarray:
    if name == "rect":
        return np.ones(n)
    if name == "hann":
        return np.hanning(n)
    if name == "hamming":
        return np.hamming(n)
    if name == "blackman":
        return np.blackman(n)
    raise ValueError(f"unknown FFT window {name!r} (one of {', '.join(FFT_WINDOWS)})")


def fft_spectrum(y: np.ndarray, rate: float, window: str = "hann", unit: str = "dBV") -> Tuple[np.ndarray, np.ndarray]:
    """(frequencies in Hz, magnitudes) of the single-sided spectrum of ``y``: RMS volts per component (``unit`` "Vrms") or
    dB re 1 Vrms ("dBV"), corrected for the window's coherent gain. NaN samples count as 0."""
    if unit not in FFT_UNITS:
        raise ValueError(f"unknown FFT unit {unit!r} (one of {', '.join(FFT_UNITS)})")
    v = np.nan_to_num(np.asarray(y, dtype=np.float64))
    n = len(v)
    if n < 2:
        return np.empty(0), np.empty(0)
    w = _window(window, n)
    spec = np.abs(np.fft.rfft(v * w)) / w.sum()
    spec[1:] *= 2.0                                          # single-sided: peak amplitude of each component
    if n % 2 == 0:
        spec[-1] /= 2.0                                      # the Nyquist bin has no mirror
    vrms = spec.copy()
    vrms[1:] /= math.sqrt(2.0)                               # a sine's RMS; DC is its own RMS
    if n % 2 == 0:
        vrms[-1] = spec[-1]
    freqs = np.fft.rfftfreq(n, 1.0 / rate)
    if unit == "Vrms":
        return freqs, vrms
    return freqs, 20.0 * np.log10(np.maximum(vrms, 1e-12))


def fft_peaks(freqs: np.ndarray, mags: np.ndarray, count: int = 5, unit: str = "dBV", min_separation_bins: int = 3,
              include_dc: bool = False) -> List[dict]:
    """The ``count`` largest local maxima of a spectrum from ``fft_spectrum`` as ``[{"freq": Hz, "value": magnitude}]``,
    largest first. Frequency and value are refined by a parabola through the peak bin and its neighbours (on the dB scale)."""
    m = np.asarray(mags, dtype=np.float64)
    if len(m) < 3:
        return []
    db = m if unit == "dBV" else 20.0 * np.log10(np.maximum(m, 1e-12))
    cand = np.flatnonzero((db[1:-1] >= db[:-2]) & (db[1:-1] > db[2:])) + 1
    if not include_dc:
        cand = cand[cand > 1]
    cand = cand[np.argsort(db[cand])[::-1]]
    chosen: List[int] = []
    for c in cand:
        if all(abs(int(c) - k) >= min_separation_bins for k in chosen):
            chosen.append(int(c))
        if len(chosen) >= count:
            break
    df = float(freqs[1] - freqs[0]) if len(freqs) > 1 else 0.0
    out = []
    for k in chosen:
        a, b, c = db[k - 1], db[k], db[k + 1]
        den = a - 2 * b + c
        p = 0.5 * (a - c) / den if den != 0 else 0.0
        p = max(-0.5, min(0.5, p))
        peak_db = b - 0.25 * (a - c) * p
        value = peak_db if unit == "dBV" else 10 ** (peak_db / 20.0)
        out.append({"freq": float(freqs[k] + p * df), "value": float(value)})
    return out


# ================================================================================================= decoders
def _threshold(v: np.ndarray, threshold: Optional[float]) -> float:
    if threshold is not None:
        return float(threshold)
    top, base = levels(v)
    return (top + base) / 2.0


def _digital(y: np.ndarray, threshold: Optional[float]) -> np.ndarray:
    """Logic levels of an analog trace with a hysteresis of 10 % of the swing around the threshold."""
    v = np.nan_to_num(np.asarray(y, dtype=np.float64))
    if not len(v):
        return np.zeros(0, dtype=bool)
    thr = _threshold(v, threshold)
    top, base = levels(v)
    h = 0.05 * abs(top - base)
    st = np.where(v > thr + h, 1, np.where(v < thr - h, -1, 0))
    decided = np.flatnonzero(st)
    if not len(decided):
        return v > thr
    last = np.maximum.accumulate(np.where(st != 0, np.arange(len(v)), -1))    # the last decided sample (holds through the band)
    last[last < 0] = decided[0]
    return st[last] == 1


@dataclass
class UartPacket:
    """One decoded character: samples ``start`` (the falling edge of the start bit) to ``end`` (the end of the stop bits)."""
    start: int
    end: int
    value: int
    parity_error: bool = False
    frame_error: bool = False

    @property
    def text(self) -> str:
        c = chr(self.value)
        return c if c.isprintable() else f"\\x{self.value:02x}"


def decode_uart(y: np.ndarray, rate: float, baud: float, bits: int = 8, parity: str = "N", stop: float = 1.0,
                idle_high: bool = True, threshold: Optional[float] = None, msb_first: bool = False) -> List[UartPacket]:
    """Asynchronous serial on an analog trace (TTL / CMOS levels; RS-232 levels with ``idle_high=False``). ``threshold`` V
    (None = half way between the levels), ``parity`` "N" | "E" | "O" | "M" (mark) | "S" (space). Needs >= 4 samples per bit."""
    if baud <= 0 or rate / baud < 4.0:
        raise ValueError(f"{baud:g} baud needs at least {4 * baud:g} Sa/s (the trace has {rate:g} Sa/s)")
    if parity not in ("N", "E", "O", "M", "S") or not 5 <= int(bits) <= 9:
        raise ValueError("bits must be 5-9 and parity one of N, E, O, M, S")
    d = _digital(y, threshold)
    if not idle_high:
        d = ~d
    spb = rate / baud
    nb = int(bits) + (0 if parity == "N" else 1)
    length = (1 + nb + float(stop)) * spb
    falls = np.flatnonzero(d[:-1] & ~d[1:]) + 1
    out: List[UartPacket] = []
    pos = 0.0
    n = len(d)
    for f in falls:
        if f < pos:
            continue
        if f - 0.5 + length > n:
            break
        centre = f - 0.5 + spb / 2
        if d[int(round(centre))]:                         # a glitch, not a start bit
            continue
        samples = [bool(d[min(n - 1, int(round(f - 0.5 + spb * (1.5 + k))))]) for k in range(nb)]
        data = samples[: int(bits)]
        value = 0
        for k, b in enumerate(data):
            value |= int(b) << (int(bits) - 1 - k if msb_first else k)
        perr = False
        if parity != "N":
            pb = samples[-1]
            ones = sum(data)
            want = {"E": ones % 2 == 1, "O": ones % 2 == 0, "M": True, "S": False}[parity]
            perr = pb != want
        stop_at = int(round(f - 0.5 + spb * (1.5 + nb)))
        ferr = not bool(d[min(n - 1, stop_at)])
        end = int(round(f - 0.5 + length))
        out.append(UartPacket(int(f), min(end, n), value, perr, ferr))
        pos = f - 0.5 + (1 + nb + 0.5) * spb              # the next start bit cannot begin inside this stop bit's first half
    return out


@dataclass
class I2cPacket:
    """One I2C item between samples ``start`` and ``end``: ``kind`` "start" | "restart" | "stop" | "address" | "data";
    ``value`` = the 7-bit address or the data byte; ``read`` = the R/W bit of an address; ``ack`` = acknowledged (SDA low on
    the ninth clock)."""
    kind: str
    start: int
    end: int
    value: int = 0
    read: bool = False
    ack: bool = False
    extra: dict = field(default_factory=dict)


def decode_i2c(scl: np.ndarray, sda: np.ndarray, rate: float, threshold_scl: Optional[float] = None,
               threshold_sda: Optional[float] = None) -> List[I2cPacket]:
    """I2C from SCL and SDA traces (7-bit addresses; a 10-bit address shows as its two bytes). Needs >= 4 samples per clock
    period. Bits are read at the rising edges of SCL; START / STOP are SDA edges while SCL is high."""
    n = min(len(scl), len(sda))
    c = _digital(np.asarray(scl[:n]), threshold_scl)
    d = _digital(np.asarray(sda[:n]), threshold_sda)
    if n < 4:
        return []
    c_rise = np.flatnonzero(~c[:-1] & c[1:]) + 1
    c_fall = np.flatnonzero(c[:-1] & ~c[1:]) + 1
    d_fall = np.flatnonzero(d[:-1] & ~d[1:]) + 1
    d_rise = np.flatnonzero(~d[:-1] & d[1:]) + 1
    events = [(int(i), 0, "start") for i in d_fall if c[i] and c[i - 1]]
    events += [(int(i), 0, "stop") for i in d_rise if c[i] and c[i - 1]]
    events += [(int(i), 1, "bit") for i in c_rise]
    events.sort()
    out: List[I2cPacket] = []
    active = False
    bits: List[Tuple[int, bool]] = []
    first_byte = True
    for i, _order, kind in events:
        if kind == "start":
            out.append(I2cPacket("restart" if active else "start", i, i))
            active, bits, first_byte = True, [], True
        elif kind == "stop":
            if active:
                out.append(I2cPacket("stop", i, i))
            active, bits = False, []
        elif active:
            bits.append((i, bool(d[i])))
            if len(bits) == 9:
                value = 0
                for _, b in bits[:8]:
                    value = (value << 1) | int(b)
                ack = not bits[8][1]
                j = np.searchsorted(c_fall, bits[8][0], side="right")
                end = int(c_fall[j]) if j < len(c_fall) else bits[8][0]
                if first_byte:
                    out.append(I2cPacket("address", bits[0][0], end, value >> 1, bool(value & 1), ack))
                    first_byte = False
                else:
                    out.append(I2cPacket("data", bits[0][0], end, value, False, ack))
                bits = []
    return out
