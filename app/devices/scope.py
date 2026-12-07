"""Oscilloscopes: the device interface, the OWON VDS1022 / VDS1022I through the ``vds1022`` package, the Hantek 6022BE / 6022BL
(native, ``hantek6022.py``) and a simulated scope.

A scope delivers *frames*: 5000 samples per enabled channel around a trigger point (``acquire``), or, in roll mode, continuous
chunks of samples (``roll_read``). The application talks to a scope only through :class:`ScopeDevice`, so other scopes (SCPI /
VISA bench scopes) can be added next to the VDS1022 later. Only the worker thread of the source calls a device.

The VDS1022 is driven by the Python package ``vds1022`` by florentbr (https://github.com/florentbr/OWON-VDS1022, folder
``api/python``), installed by the user like ``otii-tcp-client`` for the Otii; it is imported when a scope connects and never
shipped with this application. :class:`Vds1022Device` uses only the package's public API: ``VDS1022(firmware=...)``, its
``set_channel``, ``set_sampling``, ``set_trigger``, ``set_multi``, ``fetch``, ``read_iter``, ``get_triggered``,
``force_trigger``, ``autoset``, ``calibrate``, ``read_flash``, ``stop`` and ``dispose`` methods, its channel state attributes
(``on``, ``probe``, ``voltrange``, ``voltoffset``, ``sampling_rate``, ``serial``, ``version``) and the module constants. The
flash memory is only ever read (``write_flash`` / ``sync_flash`` can destroy the factory calibration and are not used). None of
this has been tried on a real scope.
"""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, Optional, Protocol

import numpy as np

from ..core.clock import SessionClock
from ..core.errors import DeviceDisconnected, DeviceOpenError, DeviceProtocolError
from .assets import default_firmware
from .specs import SCOPE_ADC_COUNTS, SCOPE_CHANNELS, SCOPE_MODELS, SCOPE_SAMPLES, SCOPE_DIVS_X, ScopeParams, ScopeSettings, SourceSpec

INSTALL_HINT = ('Install the VDS1022 Python package: pip install "git+https://github.com/florentbr/OWON-VDS1022.git#subdirectory=api/python" '
                '(it needs pyusb and a libusb library).')
DRIVER_HINT = ("Connect the scope by USB. Windows needs a libusb-compatible driver for it: OWON's libusb0 driver from its installer, "
               "or WinUSB installed with Zadig. Only one program can use the scope at a time: close OWON's software.")
FIRMWARE_HINT = ("The scope needs OWON's FPGA firmware at every power-up. The application brings the files for the VDS1022 "
                 "(app/assets/firmware/owon); to use others choose a file or a folder in the scope's settings: from OWON's installer "
                 "(OWON_VDS_C2_Setup) the file fpga\\vds1022\\VDS1022_FPGAVx...bin, or the fwr folder of florentbr/OWON-VDS1022.")
USB_VID, USB_PID = 0x5345, 0x1234
FLASH_SIZE = 2002


# ================================================================================================= frames and the interface
@dataclass
class ScopeFrame:
    """One acquisition. ``t_ns`` is the session time of sample ``trigger_index`` (the trigger point; for a roll chunk the first
    sample, index 0); sample ``i`` is at ``t_ns + (i - trigger_index) / sample_rate``. ``channels`` maps "CH1" / "CH2" to float32
    volts at the probe tip (inverted channels already inverted). ``triggered`` is False for a frame taken without a trigger
    (auto sweep running free, a forced trigger) and for roll chunks. With ``peak`` the samples are (min, max) pairs."""
    t_ns: int
    sample_rate: float
    trigger_index: int
    channels: Dict[str, np.ndarray]
    clipped: Dict[str, bool] = field(default_factory=dict)
    triggered: bool = True
    roll: bool = False
    seq: int = 0
    peak: bool = False
    settings: Optional[dict] = None       # ScopeSettings.to_dict() in force (one shared dict until the settings change)

    @property
    def n(self) -> int:
        return max((len(v) for v in self.channels.values()), default=0)

    @property
    def dt_ns(self) -> float:
        return 1e9 / self.sample_rate

    @property
    def t0_ns(self) -> int:
        """Session time of sample 0."""
        return int(round(self.t_ns - self.trigger_index * 1e9 / self.sample_rate))

    @property
    def t_end_ns(self) -> int:
        """Session time just after the last sample."""
        return int(round(self.t0_ns + self.n * 1e9 / self.sample_rate))

    @property
    def nbytes(self) -> int:
        return sum(v.nbytes for v in self.channels.values())

    def times_s(self) -> np.ndarray:
        """Sample times in seconds relative to the trigger point (negative = before it)."""
        return (np.arange(self.n, dtype=np.float64) - self.trigger_index) / self.sample_rate

    def index_at(self, t_s: float) -> int:
        """The sample index nearest to ``t_s`` seconds after the trigger point (clipped to the frame)."""
        return int(min(max(round(self.trigger_index + t_s * self.sample_rate), 0), max(self.n - 1, 0)))


class ScopeDevice(Protocol):
    """What the application needs from an oscilloscope. Every call is made from the source's worker thread."""

    info: Dict[str, str]                  # "device", "serial", ... shown in the health notes; "warning" when something is odd

    def open(self) -> None:
        """Connect and prepare the scope (raises DeviceOpenError with a hint)."""

    def close(self) -> None: ...

    def apply(self, settings: ScopeSettings) -> None:
        """Configure channels, timebase, acquisition mode, trigger and MULTI port (settings are normalised)."""

    def acquire(self, timeout_s: float) -> Optional[ScopeFrame]:
        """The next triggered (or, with auto sweep, free-running) frame, or None when none arrived within ``timeout_s``."""

    def roll_read(self) -> Optional[ScopeFrame]:
        """Roll mode: the samples acquired since the last call as one chunk (``roll`` True), or None when there are none yet."""

    def force(self) -> None:
        """Force a trigger."""

    def autoset(self) -> ScopeSettings:
        """Let the scope choose ranges, offsets, timebase and trigger level for the signals present; returns the settings it chose
        (already applied)."""

    def calibrate(self) -> None:
        """Zero-offset calibration (probes disconnected)."""

    def read_flash(self) -> bytes:
        """A copy of the scope's flash memory (factory calibration, serial number); read only."""

    def set_multi(self, state: str) -> None:
        """MULTI port as an output: "out_low" (0 V) or "out_high" (TTL high)."""


def apply_invert(frame: ScopeFrame, settings: ScopeSettings) -> ScopeFrame:
    """Invert the channels whose ``invert`` is set (in place) and return the frame."""
    for name, arr in frame.channels.items():
        ch = settings.channels.get(name)
        if ch is not None and ch.invert:
            np.negative(arr, out=arr)
    return frame


def mid_level(frame: ScopeFrame, channel: str) -> Optional[float]:
    """Half way between the lowest and highest sample of a channel (a trigger level that suits the signal)."""
    y = frame.channels.get(channel)
    if y is None or not len(y):
        return None
    return float((np.nanmin(y) + np.nanmax(y)) / 2.0)


def _digitise(v: np.ndarray, range_v: float, offset: float, adc_counts: int = SCOPE_ADC_COUNTS) -> tuple:
    """Volts at the probe tip -> the 8-bit screen grid (250 steps over ``range_v``, 0 V at ``offset`` of the height) and back;
    returns (float32 volts, clipped)."""
    vo = offset - 0.5
    counts = np.rint((v / range_v + vo) * adc_counts)
    half = adc_counts // 2
    clipped = bool(len(counts)) and (counts.max() >= half or counts.min() <= -half)
    np.clip(counts, -half, half, out=counts)
    return ((counts - vo * adc_counts) * (range_v / adc_counts)).astype(np.float32), clipped


# ================================================================================================= simulated VDS1022
def _edges(s: np.ndarray, lo: float, hi: float) -> tuple:
    """Hysteresis edges of ``s``: (indices where it reaches >= hi after being < lo, indices where it drops < lo after being >= hi)."""
    st = np.where(s >= hi, 1, np.where(s < lo, -1, 0))
    idx = np.flatnonzero(st)
    if len(idx) < 2:
        return np.empty(0, np.int64), np.empty(0, np.int64)
    sv = st[idx]
    ch = np.flatnonzero(sv[1:] != sv[:-1]) + 1
    pos, val = idx[ch], sv[ch]
    return pos[val == 1], pos[val == -1]


def _width_ok(width: float, want: float, compare: str) -> bool:
    if compare == ">":
        return width > want
    if compare == "<":
        return width < want
    return abs(width - want) <= 0.05 * want


class SimScope:
    """A simulated VDS1022 that honours every setting: CH1 is a 1 kHz 0-3.3 V square wave with finite edges, ringing and noise,
    CH2 a 1 kHz sine of 1.8 Vpp, EXT a 1 kHz TTL pulse (100 µs high at every CH1 rising edge). It triggers for real on the
    selected source, level, edge / pulse width / slope time, position and holdoff; auto sweep runs free when no trigger comes
    within about two frame durations, normal waits, once delivers one frame; roll mode returns the samples of the time passed;
    peak detect returns (min, max) pairs; AC coupling removes the DC level, GND reads 0 V; samples are quantised to the 8-bit
    screen grid and clipped at its edges. Signal time is the session clock, so frames arrive in real time (a 5 s frame takes 5 s)."""

    FREQ_HZ = 1000.0
    CH1_HIGH_V = 3.3
    CH2_AMP_V = 0.9
    EXT_HIGH_V = 5.0
    EDGE_TAU_S = 1.5e-6
    RING_HZ = 120e3
    RING_TAU_S = 8e-6
    RING_V = 0.35
    NOISE_V = 0.004
    DC_V = {"CH1": 1.65, "CH2": 0.0, "CH3": 0.0, "CH4": 1.2}
    MAX_SEARCH = 1 << 18                  # samples examined per trigger search step
    MAX_ROLL_CHUNK = 200_000

    def __init__(self, seed: int = 1, clock: Optional[SessionClock] = None, model: str = "vds1022") -> None:
        self.clock = clock or SessionClock()
        self.rng = np.random.default_rng(int(seed))
        self.model = model if model in SCOPE_MODELS else "vds1022"
        self.info: Dict[str, str] = {}
        self.settings = ScopeSettings(model=self.model).normalised()
        self.opened = False
        self.calls: list = []             # (name, args) of the commands received (tests)
        self.multi_state: Optional[str] = None
        self.sample_rate = self.settings.sample_rate
        self._reset()

    # ------------------------------------------------------------------ lifecycle
    def _reset(self) -> None:
        self._arm = self._now_s()
        self._search_from: Optional[float] = None
        self._wait_from = 0.0
        self._pending: Optional[tuple] = None
        self._last_trig = -1e18
        self._force = False
        self._done_once = False
        self._roll_next: Optional[float] = self._arm             # roll data starts when the settings are applied

    def _now_s(self) -> float:
        return self.clock.now() / 1e9

    def open(self) -> None:
        self.opened = True
        label = SCOPE_MODELS[self.model]["label"]
        self.info = {"device": f"Simulated {label}", "serial": "SIM" + ("I" if self.model == "vds1022i" else "") + "0000001",
                     "firmware": "simulated (no firmware file needed)"}
        self._reset()

    def close(self) -> None:
        self.opened = False

    def _check(self) -> None:
        if not self.opened:
            raise DeviceDisconnected("the simulated scope is closed")

    # ------------------------------------------------------------------ signals
    def signal(self, name: str, t: np.ndarray) -> np.ndarray:
        """Noise-free input voltage at the probe tip of ``name`` ("CH1", "CH2", "EXT") at session times ``t`` (s)."""
        period = 1.0 / self.FREQ_HZ
        ph = np.mod(t, period)
        if name == "CH2":
            return self.CH2_AMP_V * np.sin(2 * np.pi * self.FREQ_HZ * t)
        if name == "CH3":                                       # a 1 kHz triangle of 1.2 Vpp
            return 0.6 * (4.0 * np.abs(ph / period - 0.5) - 1.0)
        if name == "CH4":                                       # 1.2 V of DC with a 2.5 kHz sine of 0.4 V amplitude
            return self.DC_V["CH4"] + 0.4 * np.sin(2 * np.pi * 2.5 * self.FREQ_HZ * t)
        if name == "EXT":
            return np.where(ph < 0.1 * period, self.EXT_HIGH_V, 0.0)
        high = ph < period / 2
        dt = np.where(high, ph, ph - period / 2)
        target = np.where(high, self.CH1_HIGH_V, 0.0)
        prev = self.CH1_HIGH_V - target
        ring = np.where(high, 1.0, -1.0) * self.RING_V * np.exp(-dt / self.RING_TAU_S) * np.sin(2 * np.pi * self.RING_HZ * dt)
        return target + (prev - target) * np.exp(-dt / self.EDGE_TAU_S) + ring

    def _coupled(self, name: str, t: np.ndarray) -> np.ndarray:
        if name == "EXT":
            return self.signal(name, t)
        c = self.settings.channels[name]
        if c.coupling == "GND":
            return np.zeros(len(t))
        v = self.signal(name, t)
        return v - self.DC_V[name] if c.coupling == "AC" else v

    def _channel(self, name: str, t0: float, n: int, rate: float) -> tuple:
        c = self.settings.channels[name]
        if self.settings.peak and n >= 2:
            k = max(1, min(16, int(1e8 / rate)))
            pairs = n // 2
            tt = t0 + np.arange(pairs * 2 * k) / (rate * k)
            v = (self._coupled(name, tt) + self.rng.normal(0.0, self.NOISE_V, len(tt))).reshape(pairs, 2 * k)
            out = np.empty(n)
            out[0:pairs * 2:2] = v.min(axis=1)
            out[1:pairs * 2:2] = v.max(axis=1)
            if n % 2:
                out[-1] = self._coupled(name, np.array([t0 + (n - 1) / rate]))[0]
        else:
            out = self._coupled(name, t0 + np.arange(n) / rate) + self.rng.normal(0.0, self.NOISE_V, n)
        return _digitise(out, c.range_v, c.offset, self.settings.hw.adc_counts)

    def _frame(self, t0: float, n: int, rate: float, trigger_index: int, triggered: bool, roll: bool) -> ScopeFrame:
        chans, clipped = {}, {}
        for name in self.settings.enabled():
            chans[name], clipped[name] = self._channel(name, t0, n, rate)
        return ScopeFrame(t_ns=int(round((t0 + trigger_index / rate) * 1e9)), sample_rate=rate, trigger_index=trigger_index,
                          channels=chans, clipped=clipped, triggered=triggered, roll=roll, peak=self.settings.peak)

    # ------------------------------------------------------------------ settings
    def apply(self, settings: ScopeSettings) -> None:
        self._check()
        self.settings = ScopeSettings.from_dict(dict(settings.to_dict(), model=self.model)).normalised()
        self.sample_rate = self.settings.sample_rate
        self.calls.append(("apply", self.settings.to_dict()))
        if self.settings.multi in ("out_low", "out_high"):
            self.multi_state = self.settings.multi
        self._reset()

    def set_multi(self, state: str) -> None:
        self._check()
        if not self.settings.hw.has_multi:
            raise DeviceProtocolError(f"the {SCOPE_MODELS[self.model]['label']} has no MULTI port")
        if state not in ("out_low", "out_high"):
            raise DeviceProtocolError(f"the MULTI port output is out_low or out_high, not {state!r}")
        self.multi_state = state
        self.calls.append(("set_multi", state))

    def force(self) -> None:
        self._check()
        self._force = True
        self.calls.append(("force",))

    # ------------------------------------------------------------------ triggering
    def _find_trigger(self, t_from: float, t_to: float, rate: float) -> Optional[float]:
        tr = self.settings.trigger
        n = int(min(self.MAX_SEARCH, max(2, np.ceil((t_to - t_from) * rate))))
        s = self._coupled(tr.source, t_from + np.arange(n) / rate)
        if tr.source == "EXT":
            level, h = 1.4, 0.4
        else:
            c = self.settings.channels[tr.source]
            level, h = tr.level, c.range_v * 10 / self.settings.hw.adc_counts
        hit = None
        if tr.mode == "edge":
            if tr.condition == "rise":
                r, _ = _edges(s, level - h, level)
            else:
                _, r = _edges(s, level, level + h)
            hit = r[0] if len(r) else None
        elif tr.mode == "pulse":
            rise, fall = _edges(s, level - h / 2, level + h / 2)
            first, second = (rise, fall) if tr.condition == "rise" else (fall, rise)
            for a in first:
                j = np.searchsorted(second, a, side="right")
                if j < len(second) and _width_ok((second[j] - a) / rate, tr.width_s, tr.compare):
                    hit = second[j]
                    break
        else:                                                   # slope: time between the low and the high level
            lo_v, hi_v = min(tr.level, tr.level_low), max(tr.level, tr.level_low)
            if tr.condition == "rise":
                start, _ = _edges(s, lo_v - h, lo_v)
                end, _ = _edges(s, hi_v - h, hi_v)
            else:
                _, start = _edges(s, hi_v, hi_v + h)
                _, end = _edges(s, lo_v, lo_v + h)
            for k, a in enumerate(start):
                j = np.searchsorted(end, a, side="right")
                if j < len(end) and (k + 1 >= len(start) or end[j] < start[k + 1]) \
                        and _width_ok((end[j] - a) / rate, tr.width_s, tr.compare):
                    hit = end[j]
                    break
        return None if hit is None else t_from + float(hit) / rate

    def acquire(self, timeout_s: float) -> Optional[ScopeFrame]:
        self._check()
        s = self.settings
        if s.roll_active:
            time.sleep(min(timeout_s, 0.05))
            return None
        rate = s.sample_rate
        frame_s = s.samples / rate
        ti = int(round(s.trigger.position * s.samples))
        pre = ti / rate
        deadline = self._now_s() + max(0.0, timeout_s)
        while True:
            now = self._now_s()
            if self._done_once:
                time.sleep(max(0.0, min(deadline - now, 0.05)))
                return None
            if self._pending is None:
                if self._search_from is None:
                    self._search_from = max(max(self._arm, now) + pre, self._last_trig + s.trigger.holdoff_s)
                    self._wait_from = self._search_from
                if self._force:
                    self._force = False
                    self._pending = (self._search_from - pre, False, None)
                else:
                    span_end = self._search_from + min(max(2 * frame_s, 2.5e-3), self.MAX_SEARCH / rate)
                    tt = self._find_trigger(self._search_from, span_end, rate)
                    if tt is not None:
                        self._pending = (tt - pre, True, tt)
                    elif s.trigger.sweep == "auto" and span_end - self._wait_from >= 2 * frame_s:
                        self._pending = (max(self._arm, span_end - frame_s), False, None)
                    else:
                        self._search_from = span_end
                        if span_end > now + 2 * frame_s + 0.05:            # searched ahead of the signal: wait for it
                            time.sleep(max(0.0, min(deadline - now, span_end - now - 2 * frame_s)))
                        if self._now_s() >= deadline:
                            return None
                        continue
            t0, triggered, tt = self._pending
            end = t0 + frame_s
            now = self._now_s()
            if now < end:
                if end > deadline:
                    time.sleep(max(0.0, deadline - now))
                    return None
                time.sleep(end - now)
            frame = self._frame(t0, s.samples, rate, ti, triggered, False)
            self._pending = None
            self._search_from = None
            self._arm = end
            if triggered:
                self._last_trig = tt
            if s.trigger.sweep == "once":
                self._done_once = True
            return frame

    def roll_read(self) -> Optional[ScopeFrame]:
        self._check()
        s = self.settings
        if not s.roll_active:
            time.sleep(0.02)
            return None
        rate = s.sample_rate
        now = self._now_s()
        if self._roll_next is None:
            self._roll_next = now
        n = int((now - self._roll_next) * rate)
        if n < 1:
            time.sleep(min(0.05, max(0.001, self._roll_next + 1.0 / rate - now)))
            return None
        if n > self.MAX_ROLL_CHUNK:                       # the reader fell far behind: keep the newest samples
            self._roll_next = now - self.MAX_ROLL_CHUNK / rate
            n = self.MAX_ROLL_CHUNK
        frame = self._frame(self._roll_next, n, rate, 0, False, True)
        self._roll_next += n / rate
        return frame

    # ------------------------------------------------------------------ device actions
    def autoset(self) -> ScopeSettings:
        self._check()
        self.calls.append(("autoset",))
        d = self.settings.to_dict()
        t = self._now_s() + np.arange(20000) / 2e6
        mid1 = 0.0
        for name in self.settings.hw.channels:
            v = self.signal(name, t)
            span, mid = float(v.max() - v.min()), float((v.max() + v.min()) / 2)
            cd = d["channels"][name]
            ranges = self.settings.hw.ranges_for(cd["probe"])
            rng = next((r for r in ranges if span <= 0.8 * r), ranges[-1])
            cd.update(enabled=True, coupling="DC", range_v=rng, offset=min(0.95, max(0.05, 0.5 - mid / rng)))
            if name == "CH1":
                mid1 = mid
        frame = next((tb * SCOPE_DIVS_X for tb in self.settings.hw.time_per_div(self.settings.samples) if tb * SCOPE_DIVS_X >= 3.0 / self.FREQ_HZ),
                     self.settings.hw.max_frame_s_for(self.settings.samples))
        d.update(timebase_s=frame, roll="auto", peak=False)
        d["trigger"].update(source="CH1", mode="edge", condition="rise", level=mid1, position=0.5, sweep="auto")
        if d["multi"] == "trigger_in":
            d["multi"] = "trigger_out"
        new = ScopeSettings.from_dict(d).normalised()
        self.apply(new)
        return new

    def calibrate(self) -> None:
        self._check()
        self.calls.append(("calibrate",))
        time.sleep(0.2)
        self._reset()

    def read_flash(self) -> bytes:
        self._check()
        self.calls.append(("read_flash",))
        body = b"\xaa\x55\x02\x00\x00\x00" + b"SIMULATED " + SCOPE_MODELS[self.model]["label"].upper().encode() + b" FLASH"
        return body + b"\xff" * (FLASH_SIZE - len(body))


# ================================================================================================= OWON VDS1022 through ``vds1022``
_OPEN_LOCK = threading.Lock()
_OPEN_OWNER: list = []                    # the Vds1022Device that holds the package's single scope


def _import_vds1022():
    try:
        import vds1022                                  # the user-installed package
    except ImportError as exc:
        raise DeviceOpenError(f"The VDS1022 Python package is not installed ({exc})", hint=INSTALL_HINT)
    return getattr(vds1022, "vds1022", vds1022) if not hasattr(vds1022, "VDS1022") else vds1022


class Vds1022Device:
    """An OWON VDS1022 / VDS1022I through the ``vds1022`` package (``module`` = that module; tests pass a stand-in). The package
    drives one scope per process, so only one of these can be open at a time."""

    ACQ_ABORT_GRACE_S = 0.05

    def __init__(self, params: ScopeParams, clock: Optional[SessionClock] = None, module=None) -> None:
        self.p = params
        self.clock = clock or SessionClock()
        self._module = module
        self.m = None
        self.dev = None
        self.info: Dict[str, str] = {}
        self.settings = params.acquisition()
        self.sample_rate = self.settings.sample_rate
        self._roll_iter = None
        self._roll_next_ns: Optional[int] = None
        self._abort_hit = False
        self._needs_apply = False

    # ------------------------------------------------------------------ lifecycle
    def open(self) -> None:
        self.m = m = self._module or _import_vds1022()
        fw = (self.p.firmware or "").strip() or default_firmware("owon")        # empty = the firmware bundled with the application
        if fw and not os.path.exists(fw):
            raise DeviceOpenError(f"The FPGA firmware {fw} does not exist", hint=FIRMWARE_HINT)
        with _OPEN_LOCK:
            if _OPEN_OWNER and _OPEN_OWNER[0] is not self:
                raise DeviceOpenError("Another OWON VDS1022 source is connected; the vds1022 package drives one scope per program",
                                      hint="Disconnect the other oscilloscope source first.")
            _OPEN_OWNER[:] = [self]
        try:
            self.dev = m.VDS1022(firmware=fw or None)
        except AssertionError as exc:
            self._release_owner()
            if "irmware" in str(exc):
                raise DeviceOpenError(f"FPGA firmware not found: {exc}", hint=FIRMWARE_HINT)
            raise DeviceOpenError(f"The scope refused to start: {exc}", hint=DRIVER_HINT)
        except ImportError as exc:
            self._release_owner()
            raise DeviceOpenError(f"The VDS1022 package cannot load its dependencies ({exc})", hint=INSTALL_HINT)
        except Exception as exc:
            self._release_owner()
            text = str(exc)
            if "not found" in text or "locked" in text:
                raise DeviceOpenError(f"No OWON VDS1022 found at USB {USB_VID:04X}:{USB_PID:04X}, or another program is using it",
                                      hint=DRIVER_HINT)
            if isinstance(exc, (AttributeError, TypeError)) or "backend" in text.lower():
                raise DeviceOpenError(f"No libusb library is available to reach the scope ({exc!r})", hint=DRIVER_HINT)
            raise DeviceOpenError(f"Cannot open the scope: {exc!r}", hint=DRIVER_HINT)
        dev = self.dev
        serial = str(getattr(dev, "serial", "") or "")
        isolated = serial.upper().startswith("VDS1022I")
        self.info = {"device": "OWON VDS1022I" if isolated else "OWON VDS1022", "serial": serial,
                     "hardware": str(getattr(dev, "version", "") or ""), "fpga": f"v{getattr(dev, 'vfpga', '?')}",
                     "firmware": fw or "the package's fwr folder"}
        if serial and self.p.model == "vds1022i" and not isolated:
            self.info["warning"] = (f"Serial {serial} is not a VDS1022I: the inputs are NOT isolated and take at most "
                                    f"{SCOPE_MODELS['vds1022']['max_input_v']:g} V")
        elif isolated and self.p.model == "vds1022":
            self.info["warning"] = f"Serial {serial} is a VDS1022I; the settings say VDS1022"

    def _release_owner(self) -> None:
        with _OPEN_LOCK:
            if _OPEN_OWNER and _OPEN_OWNER[0] is self:
                _OPEN_OWNER.clear()

    def close(self) -> None:
        self._close_roll()
        dev, self.dev = self.dev, None
        try:
            if dev is not None:
                try:
                    dev.stop()
                finally:
                    dev.dispose()
        except Exception:
            pass
        finally:
            self._release_owner()

    def _alive(self):
        if self.dev is None:
            raise DeviceDisconnected("the scope is not open")
        return self.dev

    # ------------------------------------------------------------------ settings
    def _const(self, name: str, default):
        return getattr(self.m, name, default)

    def apply(self, settings: ScopeSettings) -> None:
        dev = self._alive()
        m = self.m
        s = self.settings = settings
        self._close_roll()
        try:
            for i, name in enumerate(SCOPE_CHANNELS):
                c = s.channels[name]
                chl = self._const(name, i)
                if c.enabled:
                    dev.set_channel(chl, range=float(c.range_v), offset=float(c.offset), probe=float(c.probe),
                                    coupling=self._const(c.coupling, {"AC": 0, "DC": 1, "GND": 2}[c.coupling]))
                else:
                    dev.on[i] = False                       # not fetched any more (the package has no call to switch it off)
            dev.set_sampling(s.sample_rate, roll=bool(s.roll_active), peak=bool(s.peak))
            self._apply_trigger(dev, m, s)
            if s.multi in ("out_low", "out_high") and s.trigger.source != "EXT":
                dev.set_multi(1 if s.multi == "out_high" else 0)
        except (AssertionError, ValueError) as exc:
            raise DeviceProtocolError(f"the scope refused the settings: {exc}")
        except Exception as exc:
            raise DeviceDisconnected(f"the scope stopped answering: {exc!r}", hint=DRIVER_HINT)
        self.sample_rate = float(getattr(dev, "sampling_rate", None) or s.sample_rate)
        self._needs_apply = False

    def _apply_trigger(self, dev, m, s: ScopeSettings) -> None:
        tr = s.trigger
        source = self._const(tr.source, {"CH1": 0, "CH2": 1, "EXT": 2}[tr.source])
        mode = self._const(tr.mode.upper(), {"edge": 0, "slope": 2, "pulse": 3}[tr.mode])
        if tr.mode == "edge":
            cond = self._const("RISE" if tr.condition == "rise" else "FALL", 0 if tr.condition == "rise" else 3 - 128)
        else:
            suffix = {">": "SUP", "=": "EQU", "<": "INF"}[tr.compare]
            fallback = {"SUP": 0, "EQU": 1, "INF": 2}[suffix] + (0 if tr.condition == "rise" else 3 - 128)
            cond = self._const(f"{tr.condition.upper()}_{suffix}", fallback)
        level = (float(tr.level), float(tr.level_low)) if tr.mode == "slope" else float(tr.level)
        sweep = self._const(tr.sweep.upper(), {"auto": 0, "normal": 1, "once": 2}[tr.sweep])
        dev.set_trigger(source, mode=mode, condition=cond, position=float(tr.position), level=level, width=float(tr.width_s),
                        holdoff=float(tr.holdoff_s), sweep=sweep)

    def set_multi(self, state: str) -> None:
        dev = self._alive()
        if state not in ("out_low", "out_high"):
            raise DeviceProtocolError(f"the MULTI port output is out_low or out_high, not {state!r}")
        dev.set_multi(1 if state == "out_high" else 0)

    # ------------------------------------------------------------------ acquisition
    def _session_end_ns(self, frames) -> int:
        """Session time of the end of a ``Frames`` read: its ``clock`` (perf counter, s), else its ``time`` (epoch, s)."""
        clk = getattr(frames, "clock", None)
        if isinstance(clk, (int, float)) and clk > 0:
            return int(round(clk * 1e9)) - self.clock.t0_perf_ns
        t = getattr(frames, "time", None)
        t = t() if callable(t) else t
        if isinstance(t, (int, float)) and t > 0:
            return int(round(t * 1e9)) - self.clock.t0_wall_ns
        return self.clock.now()

    def _convert(self, frames, rate: float, roll: bool) -> Optional[ScopeFrame]:
        chans, clipped = {}, {}
        trig_idx = 0
        for f in frames:                                   # Frames iterates the channels it holds
            name = str(getattr(f, "name", "") or f"CH{getattr(f, 'channel', 0) + 1}")
            if name not in SCOPE_CHANNELS or not self.settings.channels[name].enabled:
                continue
            y = np.array(f.y(), dtype=np.float32)
            chans[name] = y
            try:
                clipped[name] = bool(f.clipped())
            except Exception:
                clipped[name] = False
            xl = getattr(f, "xlim", None)
            x0 = xl[0] if isinstance(xl, tuple) else (float(f.x()[0]) if len(y) else 0.0)
            trig_idx = int(round(-x0 * rate))
        if not chans:
            return None
        n = max(len(v) for v in chans.values())
        t_end = self._session_end_ns(frames)
        if roll:
            t_first = t_end - int(round(n * 1e9 / rate))
            if self._roll_next_ns is not None and abs(t_first - self._roll_next_ns) < 0.25e9:
                t_first = self._roll_next_ns                 # continuous with the previous chunk
            self._roll_next_ns = t_first + int(round(n * 1e9 / rate))
            return ScopeFrame(t_ns=t_first, sample_rate=rate, trigger_index=0, channels=chans, clipped=clipped, triggered=False,
                              roll=True, peak=self.settings.peak)
        t_trig = t_end - int(round((n - trig_idx) * 1e9 / rate))
        return ScopeFrame(t_ns=t_trig, sample_rate=rate, trigger_index=trig_idx, channels=chans, clipped=clipped, peak=self.settings.peak)

    def _abort(self) -> None:
        self._abort_hit = True
        try:
            dev = self.dev
            if dev is not None:
                dev.stop()
        except Exception:
            pass

    def acquire(self, timeout_s: float) -> Optional[ScopeFrame]:
        dev = self._alive()
        if self.settings.roll_active:
            time.sleep(min(timeout_s, 0.05))
            return None
        if self._needs_apply:
            self.apply(self.settings)
        self._abort_hit = False
        timer = threading.Timer(max(0.01, timeout_s) + self.ACQ_ABORT_GRACE_S, self._abort)
        timer.daemon = True
        timer.start()
        try:
            frames = dev.fetch()
        except StopIteration:
            frames = None
        except AssertionError as exc:
            raise DeviceProtocolError(f"bad data from the scope: {exc}")
        except Exception as exc:
            if self._abort_hit:
                frames = None
            else:
                raise DeviceDisconnected(f"the scope stopped answering: {exc!r}", hint=DRIVER_HINT)
        finally:
            timer.cancel()
        if self._abort_hit:                  # ``stop`` dropped queued commands: send the settings again before the next frame
            self._needs_apply = True
            return None
        if frames is None:
            return None
        rate = float(getattr(dev, "sampling_rate", None) or self.settings.sample_rate)
        frame = self._convert(frames, rate, False)
        if frame is None:
            return None
        try:
            frame.triggered = bool(dev.get_triggered()) if self.settings.trigger.sweep == "auto" else True
        except Exception:
            frame.triggered = False
        return frame

    def _close_roll(self) -> None:
        it, self._roll_iter = self._roll_iter, None
        self._roll_next_ns = None
        if it is not None:
            try:
                it.close()
            except Exception:
                pass

    def roll_read(self) -> Optional[ScopeFrame]:
        dev = self._alive()
        if not self.settings.roll_active:
            time.sleep(0.02)
            return None
        if self._roll_iter is None:
            self._roll_iter = dev.read_iter()
        try:
            frames = next(self._roll_iter)
        except StopIteration:
            self._roll_iter = None
            return None
        except AssertionError as exc:
            self._close_roll()
            raise DeviceProtocolError(f"roll mode lost samples: {exc}", hint="Choose a lower sample rate (a longer timebase).")
        except Exception as exc:
            self._close_roll()
            raise DeviceDisconnected(f"the scope stopped answering: {exc!r}", hint=DRIVER_HINT)
        rate = float(getattr(dev, "sampling_rate", None) or self.settings.sample_rate)
        return self._convert(frames, rate, True)

    def force(self) -> None:
        self._alive().force_trigger()

    # ------------------------------------------------------------------ device actions
    def autoset(self) -> ScopeSettings:
        dev = self._alive()
        self._close_roll()
        try:
            dev.autoset()
        except Exception as exc:
            raise DeviceProtocolError(f"autoset failed: {exc}")
        d = self.settings.to_dict()
        for i, name in enumerate(SCOPE_CHANNELS):
            cd = d["channels"][name]
            try:
                probe = float(dev.probe[i])
                cd.update(enabled=bool(dev.on[i]), probe=probe, range_v=float(dev.voltrange[i]) * probe,
                          offset=float(dev.voltoffset[i]) + 0.5)
            except (AttributeError, IndexError, TypeError):
                pass
        rate = float(getattr(dev, "sampling_rate", 0) or 0)
        if rate > 0:
            d["timebase_s"] = SCOPE_SAMPLES / rate
        d.update(roll="off", peak=False)
        first = next((n for n in SCOPE_CHANNELS if d["channels"][n]["enabled"]), "CH1")
        d["channels"][first]["enabled"] = True
        d["trigger"].update(source=first, mode="edge", condition="rise", position=0.5, sweep="auto")
        if d["multi"] == "trigger_in":
            d["multi"] = "trigger_out"
        new = ScopeSettings.from_dict(d).normalised()
        self.apply(new)
        frame = self.acquire(1.0)
        level = mid_level(frame, first) if frame is not None else None
        if level is not None:
            d = new.to_dict()
            d["trigger"]["level"] = level
            new = ScopeSettings.from_dict(d).normalised()
            self.apply(new)
        return new

    def calibrate(self) -> None:
        dev = self._alive()
        self._close_roll()
        try:
            ok = dev.calibrate()
        except Exception as exc:
            raise DeviceProtocolError(f"calibration failed: {exc}", hint="Disconnect the probes from both inputs and try again.")
        finally:
            self._needs_apply = True
        if ok is False:
            raise DeviceProtocolError("calibration was interrupted")
        self.apply(self.settings)

    def read_flash(self) -> bytes:
        dev = self._alive()
        self._close_roll()
        try:
            data = bytes(dev.read_flash())
        except Exception as exc:
            raise DeviceProtocolError(f"reading the flash failed: {exc}")
        finally:
            self._needs_apply = True
        return data


def make_scope(spec: SourceSpec, clock: Optional[SessionClock] = None) -> ScopeDevice:
    """The device of an oscilloscope source: the simulated scope, a Hantek 6022 or a VDS1022 on native USB, or a VDS1022 through the
    user-installed package (``link="package"``)."""
    p = spec.scope()
    if spec.simulated:
        return SimScope(seed=int((spec.sim or {}).get("seed", 1)), clock=clock, model=p.model)
    if p.family == "hantek":
        from .hantek6022 import Hantek6022Device          # imported here: it imports this module
        return Hantek6022Device(p, clock=clock)
    if p.family == "usbscope50":
        from .usbscope50 import UsbScope50Device          # imported here: it imports this module
        return UsbScope50Device(p, clock=clock)
    if p.family == "visa":
        from .tek_dpo4000 import TekDpo4000Device
        return TekDpo4000Device(p, clock=clock)
    if p.link != "package":
        from .owon_native import OwonNativeDevice
        return OwonNativeDevice(p, clock=clock)
    return Vds1022Device(p, clock=clock)
