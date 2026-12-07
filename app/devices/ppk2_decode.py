"""Vectorised PPK2 sample decoder.

The wire format is the one implemented by ``ppk2_api.PPK2_API.get_samples``:
a stream of little-endian ``uint32`` frames

    bits  0..13  ADC value (x4 to get counts)
    bits 14..16  measurement range (0..4; larger values are clamped to 4)
    bits 18..23  6-bit sample counter   (see below)
    bits 24..31  logic input levels D0..D7

and the conversion from ADC counts to current uses the calibration
``modifiers`` that the library reads from the device (R, GS, GI, O, S, I, UG)
plus the spike filter applied on range changes.

Why not call the library per sample?  ``get_samples`` evaluates a Python
function per sample (~0.8 MSa/s single-threaded, holding the GIL).  This module
reproduces the same arithmetic with numpy and is verified sample-for-sample
against the installed library by ``tests/test_ppk2_decode.py``.

Sample counter
    The library does not expose bits 18..23.  Nordic's own PPK app uses them as
    a rolling sample counter to detect dropped samples (present on the tested PPK2,
    see docs/HARDWARE_VALIDATION.md).  The decoder only trusts the
    counter after observing that it increments by exactly one between
    consecutive samples; otherwise ``counter_status`` stays ``"unavailable"`` and no
    drops are inferred from it (timing-based loss detection still applies).
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import numpy as np

ADC_MASK = 0x3FFF
RANGE_SHIFT = 14
RANGE_MASK = 0x7
COUNTER_SHIFT = 18
COUNTER_MASK = 0x3F
LOGIC_SHIFT = 24
FRAME_BYTES = 4
NUM_RANGES = 5

ALPHA = 0.18
ALPHA5 = 0.06
SPIKE_SAMPLES = 3


# Factory defaults used when the device reports a calibration value that is missing, "-nan" or zero. This is the rule of
# Nordic's own Power Profiler app (a value that is null / 0 falls back to the default), and the same defaults the
# library starts with.
DEFAULT_MODIFIERS: Dict[str, List[float]] = {
    "R": [1031.64, 101.65, 10.15, 0.94, 0.043], "GS": [1.0] * 5, "GI": [1.0] * 5,
    "O": [0.0] * 5, "S": [0.0] * 5, "I": [0.0] * 5, "UG": [1.0] * 5,
}
_METADATA_KEY = re.compile(r"^(R|GS|GI|O|S|I|UG)([0-4])$", re.I)


@dataclass
class Calibration:
    R: np.ndarray
    GS: np.ndarray
    GI: np.ndarray
    O: np.ndarray
    S: np.ndarray
    I: np.ndarray
    UG: np.ndarray
    adc_mult: float = 1.8 / 163840
    vdd_mv: float = 3300.0
    substituted: List[str] = field(default_factory=list)      # modifiers replaced by defaults (e.g. "GS3 (-nan)")

    def set_vdd(self, mv: float) -> None:
        """The supply voltage changed (source mode): the calibration's S term depends on it, as in Nordic's app, which updates
        its ``currentVdd`` with every regulator command."""
        self.vdd_mv = float(mv)

    @staticmethod
    def _arr(d, key: str, subs: List[str]) -> np.ndarray:
        out = np.empty(NUM_RANGES, dtype=np.float64)
        for i in range(NUM_RANGES):
            try:
                v = float(d[str(i)])
            except (KeyError, TypeError, ValueError):
                v = math.nan
            if not math.isfinite(v) or v == 0.0:
                if not (v == 0.0 and DEFAULT_MODIFIERS[key][i] == 0.0):      # a zero that equals the default is not a substitution
                    subs.append(f"{key}{i} ({'-nan' if not math.isfinite(v) else '0'})")
                v = DEFAULT_MODIFIERS[key][i]
            out[i] = v
        return out

    @classmethod
    def from_modifiers(cls, modifiers: dict, adc_mult: float, vdd_mv: float) -> "Calibration":
        subs: List[str] = []
        a = {k: cls._arr(modifiers[k], k, subs) for k in DEFAULT_MODIFIERS}
        return cls(R=a["R"], GS=a["GS"], GI=a["GI"], O=a["O"], S=a["S"], I=a["I"], UG=a["UG"],
                   adc_mult=float(adc_mult), vdd_mv=float(vdd_mv), substituted=subs)

    @classmethod
    def from_metadata_text(cls, text: str, adc_mult: float = 1.8 / 163840, vdd_mv: float = 3300.0) -> "Calibration":
        """Parse the device's metadata text ("R0: 1003.89...\nGS0: ...\n...END") without the library."""
        mods: Dict[str, Dict[str, float]] = {k: {} for k in DEFAULT_MODIFIERS}
        for line in text.splitlines():
            key, sep, val = line.partition(":")
            m = _METADATA_KEY.match(key.strip())
            if not (m and sep):
                continue
            try:
                v = float(val.strip().lower().replace("-nan", "nan"))
            except ValueError:
                v = math.nan
            mods[m.group(1).upper()][m.group(2)] = v
        return cls.from_modifiers(mods, adc_mult, vdd_mv)

    @classmethod
    def from_api(cls, api) -> "Calibration":
        return cls.from_modifiers(api.modifiers, api.adc_mult, api.current_vdd)

    @classmethod
    def ideal(cls, vdd_mv: float = 3300.0) -> "Calibration":
        """Nominal ranges, no gain/offset errors. Used by the simulator."""
        r = np.array([1031.64, 101.65, 10.15, 0.94, 0.043])
        z, o = np.zeros(NUM_RANGES), np.ones(NUM_RANGES)
        return cls(R=r, GS=z.copy(), GI=o.copy(), O=z.copy(), S=z.copy(), I=z.copy(), UG=o.copy(), vdd_mv=vdd_mv)

    def max_current_ua(self, rng: int) -> float:
        """Largest current representable in range ``rng`` (ADC full scale)."""
        counts = ADC_MASK * 4
        return counts * self.adc_mult / self.R[rng] * 1e6


@dataclass
class DecodeResult:
    current_ua: np.ndarray                  # float32
    logic: np.ndarray                       # uint8, one byte per sample (D0..D7)
    ranges: np.ndarray                      # uint8
    gaps: List[Tuple[int, int]] = field(default_factory=list)   # (position in this chunk, missing samples before it)


class Ppk2Decoder:
    def __init__(self, cal: Calibration, spike_filter: bool = True) -> None:
        self.cal = cal
        self.spike_filter = spike_filter
        # spike-filter state (mirrors PPK2_API attributes)
        self._ra: Optional[float] = None
        self._ra4: Optional[float] = None
        self._prev_range: Optional[int] = None
        self._after_spike = 0
        self._consecutive = 0
        # sample counter state
        self.counter_status = "unknown"       # unknown -> verified | unavailable
        self._ctr_last: Optional[int] = None
        self._ctr_total = 0
        self._ctr_ok = 0
        self.counter_probe_samples = 512

    # ------------------------------------------------------------------ main
    def decode(self, buf) -> DecodeResult:
        """Decode a buffer holding a whole number of 4-byte frames."""
        nbytes = len(buf)
        if nbytes % FRAME_BYTES:
            raise ValueError("decode() needs whole 4-byte frames; align in the reader")
        raw = np.frombuffer(buf, dtype="<u4")
        n = len(raw)
        if n == 0:
            return DecodeResult(np.empty(0, np.float32), np.empty(0, np.uint8), np.empty(0, np.uint8))
        cal = self.cal
        rng = np.minimum((raw >> RANGE_SHIFT) & RANGE_MASK, NUM_RANGES - 1).astype(np.intp)
        adc = ((raw & ADC_MASK).astype(np.float64)) * 4.0
        rwg = (adc - cal.O[rng]) * (cal.adc_mult / cal.R[rng])
        amps = cal.UG[rng] * (rwg * (cal.GS[rng] * rwg + cal.GI[rng])
                              + (cal.S[rng] * (cal.vdd_mv / 1000.0) + cal.I[rng]))
        if self.spike_filter:
            amps = self._apply_spike_filter(amps, rng)
        else:
            self._prev_range = int(rng[-1])
        logic = (raw >> LOGIC_SHIFT).astype(np.uint8)
        counter = ((raw >> COUNTER_SHIFT) & COUNTER_MASK).astype(np.uint8)
        gaps = self._check_counter(counter)
        return DecodeResult((amps * 1e6).astype(np.float32), logic, rng.astype(np.uint8), gaps)

    # ----------------------------------------------------------- spike filter
    def _apply_spike_filter(self, a: np.ndarray, rng: np.ndarray) -> np.ndarray:
        """Exact vectorised equivalent of the per-sample filter in PPK2_API.get_adc_result."""
        n = len(a)
        out = a.copy()
        prev = np.empty(n, dtype=np.intp)
        prev[0] = rng[0] if self._prev_range is None else self._prev_range
        prev[1:] = rng[:-1]
        change = prev != rng
        special = np.zeros(n, dtype=bool)
        carry = min(self._after_spike, n)
        if carry:
            special[:carry] = True
        for j in np.flatnonzero(change):
            special[j:j + SPIKE_SAMPLES] = True
        idx = np.flatnonzero(special)

        ra, ra4 = self._ra, self._ra4
        cursor = 0
        after_spike, consecutive = self._after_spike, self._consecutive

        def advance(ra_v, ra4_v, seg):
            if len(seg) == 0:
                return ra_v, ra4_v
            if ra_v is None:
                ra_v = ra4_v = float(seg[0])
                seg = seg[1:]
                if len(seg) == 0:
                    return ra_v, ra4_v
            return _iir_end(ra_v, seg, ALPHA), _iir_end(ra4_v, seg, ALPHA5)

        pos = 0
        while pos < len(idx):
            # contiguous group of special samples [g0, g1]
            g0 = int(idx[pos])
            g1 = g0
            pos += 1
            while pos < len(idx) and int(idx[pos]) == g1 + 1:
                g1 = int(idx[pos])
                pos += 1
            ra, ra4 = advance(ra, ra4, a[cursor:g0])
            for i in range(g0, g1 + 1):
                ai = float(a[i])
                c = int(rng[i])
                p = int(prev[i])
                prev_ra, prev_ra4 = ra, ra4
                ra = ai if ra is None else ALPHA * ai + (1 - ALPHA) * ra
                ra4 = ai if ra4 is None else ALPHA5 * ai + (1 - ALPHA5) * ra4
                val = ai
                if p != c or after_spike > 0:
                    if p != c:
                        consecutive = 0
                        after_spike = SPIKE_SAMPLES
                    else:
                        consecutive += 1
                    if c == 4:
                        if consecutive < 2:
                            ra, ra4 = prev_ra, prev_ra4
                        val = ra4
                    else:
                        val = ra
                    after_spike -= 1
                out[i] = val
            cursor = g1 + 1
        ra, ra4 = advance(ra, ra4, a[cursor:])
        self._ra, self._ra4 = ra, ra4
        self._prev_range = int(rng[-1])
        self._after_spike = after_spike
        self._consecutive = consecutive
        return out

    # ---------------------------------------------------------------- counter
    def resync_counter(self) -> None:
        """Forget the previous counter value: samples were dropped upstream (and already accounted for), so the
        next counter jump must not be reported as a second loss."""
        self._ctr_last = None

    def _check_counter(self, counter: np.ndarray) -> List[Tuple[int, int]]:
        n = len(counter)
        if self.counter_status == "unavailable" or n == 0:
            return []
        c = counter.astype(np.int16)
        prev_all = np.empty(n, dtype=np.int16)
        has_prev = self._ctr_last is not None
        prev_all[0] = self._ctr_last if has_prev else c[0]
        prev_all[1:] = c[:-1]
        d = (c - prev_all) & COUNTER_MASK
        start = 0 if has_prev else 1
        self._ctr_last = int(c[-1])
        if self.counter_status == "unknown":
            dd = d[start:]
            self._ctr_total += len(dd)
            self._ctr_ok += int((dd == 1).sum())
            if self._ctr_total >= self.counter_probe_samples:
                self.counter_status = "verified" if self._ctr_ok >= 0.995 * self._ctr_total else "unavailable"
            return []
        bad = np.flatnonzero(d[start:] != 1) + start
        return [(int(i), int((d[i] - 1) & COUNTER_MASK)) for i in bad]


def _iir_end(state: float, seg: np.ndarray, alpha: float) -> float:
    """Final value of y[k] = alpha*seg[k] + (1-alpha)*y[k-1] after consuming ``seg``."""
    m = len(seg)
    beta = 1.0 - alpha
    w = beta ** np.arange(m - 1, -1, -1, dtype=np.float64)
    return float(beta ** m * state + alpha * np.dot(w, seg))


def encode_frames(current_ua: np.ndarray, logic: Optional[np.ndarray], cal: Calibration,
                  counter_start: int = 0, with_counter: bool = True) -> Tuple[bytes, int]:
    """Inverse of the decoder for an *ideal* calibration (used by the simulator).

    Picks the finest range that can represent each sample, quantises it like the
    14-bit ADC does, and packs frames in the real wire format.
    """
    n = len(current_ua)
    amps = np.asarray(current_ua, dtype=np.float64) * 1e-6
    rng = np.full(n, NUM_RANGES - 1, dtype=np.intp)
    limits = [cal.max_current_ua(r) * 0.95 * 1e-6 for r in range(NUM_RANGES)]
    for r in range(NUM_RANGES - 1, -1, -1):
        rng[np.abs(amps) <= limits[r]] = r
    counts = amps * cal.R[rng] / cal.adc_mult           # ideal: GS=0, GI=1, UG=1, O=0, S=I=0
    adc = np.clip(np.rint(counts / 4.0), 0, ADC_MASK).astype(np.uint32)
    frame = adc | (rng.astype(np.uint32) << RANGE_SHIFT)
    if with_counter:
        ctr = ((counter_start + np.arange(n)) & COUNTER_MASK).astype(np.uint32)
        frame |= ctr << COUNTER_SHIFT
    if logic is not None:
        frame |= logic.astype(np.uint32) << LOGIC_SHIFT
    return frame.astype("<u4").tobytes(), (counter_start + n) & COUNTER_MASK
