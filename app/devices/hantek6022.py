"""Hantek 6022BE / 6022BL oscilloscopes, driven natively over USB (no vendor library, no pyusb).

The 6022 family is a Cypress FX2 with a two-channel 8-bit ADC. It has no firmware of its own: the host loads the FX2's RAM at every
power-up (``fx2.py``), after which the device streams ADC samples over bulk endpoint 0x86, both channels interleaved (CH1, CH2, CH1,
CH2 ...), as fast as the host reads them. There is no hardware trigger, no deep memory and no MULTI port, so this driver

* sets the front end and the sample rate with five one-byte vendor requests,
* reads the stream continuously in a thread (a host that stops reading loses samples: the FX2 has only a few kB of FIFO),
* decimates it by averaging for the rates below what the hardware samples,
* finds the trigger in software on the newest samples and hands the application 5000-sample frames around it, and
* delivers the stream as it is in roll mode.

Protocol (from the sigrok ``hantek-6xxx`` and OpenHantek6022 sources, both GPL; written again here, no code copied):

    request  0xE0 / 0xE1  gain of CH1 / CH2          payload 1, 2, 5 or 10 (ADC span +-5, +-2.5, +-1, +-0.5 V)
             0xE2         sample rate code            payload: MS/s for 1..48, 100 kS/s = 10, 200 = 20, 500 = 50 (stock / sigrok firmware)
             0xE3         start (1) / stop (0) sampling
             0xE4 / 0xE5  channel count / coupling    not used (two channels always; DC only)
    all vendor OUT requests with wValue = wIndex = 0 and the value as a one-byte payload; 0xA0 loads RAM, 0xA2 reads the EEPROM.

Two firmware families exist and they use different sample-rate codes below 1 MS/s and at 10 MS/s: ``sigrok`` (sigrok's
fx2lafw-hantek-6022, which keeps the original Hantek codes) and ``openhantek`` (the OpenHantek6022 project's, which adds more). The
flavour comes from ``ScopeParams.firmware_flavour`` or, for "auto", from the firmware file's name; a rate the chosen firmware cannot do
exactly is replaced by the nearest one it can, and every frame states the rate it really has.

This driver has been written from the published protocol and tested against a simulated device only; it has not been run on a real
6022. Zero offset and gain of the analogue front end are nominal (a calibration of the zero is available; the factory values in the
EEPROM are not used): expect a few percent of gain error.
"""
from __future__ import annotations

import collections
import math
import threading
import time
from dataclasses import dataclass
from typing import Deque, Dict, Optional, Tuple

import numpy as np

from ..core.clock import SessionClock
from ..core.errors import DeviceDisconnected, DeviceOpenError, DeviceProtocolError
from .fx2 import FirmwareError, FirmwareImage, find_firmware, guess_flavour, load_firmware, upload_firmware
from .scope import ScopeFrame, _edges
from .specs import SCOPE_CHANNELS, SCOPE_DIVS_X, SCOPE_SAMPLES, ScopeParams, ScopeSettings
from .usbnative import (UsbAccessError, UsbBackend, UsbDevice, UsbError, UsbInfo, UsbNoDevice, UsbStall, UsbTimeout, UsbUnavailable,
                        default_backend)

EP_IN = 0x86
REG_GAIN = {"CH1": 0xE0, "CH2": 0xE1}
REG_RATE, REG_START, REG_CHANNELS, REG_COUPLING = 0xE2, 0xE3, 0xE4, 0xE5
EEPROM_REQUEST = 0xA2
FLUSH_BYTES = 1024                          # the first kilobyte after a start holds a glitch: it is discarded
ADC_ZERO = 128.0                            # code of 0 V (offset binary)
ADC_FULL = 255.0
MAX_USB_BYTES_PER_S = 33e6                  # USB 2.0 high speed streaming that is still reliable
RING_BYTES = 12 * 1024 * 1024
MAX_ROLL_SAMPLES = 400_000
WARM_SIGROK = (0x1D50, 0x608E)              # what sigrok's firmware calls itself after the upload

DRIVER_HINT = ("Connect the scope by USB. Windows needs the WinUSB driver bound to it - install it with Zadig (https://zadig.akeo.ie) "
               "for BOTH the scope without firmware (04B4:6022 / 04B4:602A) and after the firmware has loaded (04B5:6022 / 04B5:602A, "
               "or 1D50:608E with sigrok's firmware). Only one program can use the scope at a time: close OpenHantek, PulseView and "
               "Hantek's own software. On Linux add a udev rule for the device.")
FIRMWARE_HINT = ("The scope needs its firmware loaded at every power-up. The application brings sigrok's fx2lafw-hantek-6022be.fw / "
                 "fx2lafw-hantek-6022bl.fw (app/assets/firmware/hantek, GPL); to use another one choose a firmware file (or its folder) in "
                 "the scope's settings, e.g. the .hex firmware of the OpenHantek6022 project.")


@dataclass(frozen=True)
class HantekModel:
    key: str
    label: str
    cold: Tuple[int, int]                   # ids of the scope without firmware
    warm: Tuple[int, int]                   # ids after the original / OpenHantek firmware has loaded
    tokens: Tuple[str, ...]                 # what its firmware file names contain


MODELS = {
    "hantek6022be": HantekModel("hantek6022be", "Hantek 6022BE", (0x04B4, 0x6022), (0x04B5, 0x6022), ("6022be", "dso6022be")),
    "hantek6022bl": HantekModel("hantek6022bl", "Hantek 6022BL", (0x04B4, 0x602A), (0x04B5, 0x602A), ("6022bl", "dso6022bl")),
}

#: x1 full-screen range (V) -> (gain register value, ADC span in volts). The two smallest ranges are the +-0.5 V span zoomed in software.
GAINS = {0.2: (10, 1.0), 0.5: (10, 1.0), 1.0: (10, 1.0), 2.0: (5, 2.0), 5.0: (2, 5.0), 10.0: (1, 10.0)}


def _sigrok_rates() -> Dict[float, Tuple[int, int]]:
    t = {16e6: (16, 1), 8e6: (8, 1), 4e6: (4, 1), 2e6: (4, 2), 1e6: (1, 1), 500e3: (50, 1), 200e3: (20, 1), 100e3: (10, 1)}
    for r in (50e3, 20e3, 10e3, 5e3, 2e3, 1e3, 500.0, 200.0, 100.0, 50.0, 20.0, 10.0):
        t[r] = (10, int(round(100e3 / r)))          # averages of the 100 kSa/s stream
    return t


def _open_rates() -> Dict[float, Tuple[int, int]]:
    return {15e6: (15, 1), 10e6: (10, 1), 5e6: (10, 2), 2e6: (10, 5), 1e6: (10, 10), 500e3: (10, 20), 200e3: (10, 50), 100e3: (10, 100),
            50e3: (5, 100), 20e3: (2, 100), 10e3: (1, 100), 5e3: (1, 200), 2e3: (140, 200), 1e3: (120, 200), 500.0: (110, 200),
            200.0: (104, 200), 100.0: (102, 200), 50.0: (102, 400), 20.0: (102, 1000), 10.0: (102, 2000)}


RATE_TABLES = {"sigrok": _sigrok_rates(), "openhantek": _open_rates()}


def raw_rate_of(code: int) -> float:
    """The ADC rate a sample-rate code selects (1..48: MS/s; 100 + n: n x 10 kS/s on the OpenHantek firmware; 10 / 20 / 50: 100 /
    200 / 500 kS/s on the stock and sigrok firmware, decided by the caller through the table)."""
    return float(code) * 1e6 if code <= 48 else (code - 100) * 10e3


@dataclass(frozen=True)
class RateConfig:
    rate: float                            # the sample rate the application gets (after decimation)
    code: int                              # value of register 0xE2
    decim: int                             # averaging factor
    raw_rate: float                        # what the ADC delivers

    @property
    def bytes_per_s(self) -> float:
        return self.raw_rate * 2.0


def resolve_rate(flavour: str, requested: float) -> RateConfig:
    """The nearest sample rate the firmware flavour can produce (exactly, by a code and an integer averaging factor)."""
    table = RATE_TABLES.get(flavour, RATE_TABLES["sigrok"])
    best = min(table, key=lambda r: abs(math.log(r / max(float(requested), 1e-9))))
    code, decim = table[best]
    if flavour == "openhantek":
        raw = raw_rate_of(code)
    else:
        raw = {10: 100e3, 20: 200e3, 50: 500e3}.get(code) or float(code) * 1e6
    return RateConfig(rate=raw / decim, code=code, decim=decim, raw_rate=raw)


# ================================================================================================= the continuous reader
class _Stream:
    """Reads bulk endpoint 0x86 in a thread so that the FX2's small FIFO never overflows while the application is busy elsewhere.
    ``take`` hands over the newest bytes with the time the last chunk completed."""

    def __init__(self, dev: UsbDevice, clock: SessionClock, bytes_per_s: float) -> None:
        self.dev, self.clock = dev, clock
        packets = max(1, min(2048, int(bytes_per_s * 0.02 / 512)))          # about 20 ms per read, 512 B ... 1 MiB
        self.chunk = packets * 512
        self.timeout_ms = int(max(300, 6000.0 * self.chunk / max(bytes_per_s, 1.0)))
        self._chunks: Deque[Tuple[bytes, int]] = collections.deque()
        self._size = 0
        self._lost = False
        self._flush = FLUSH_BYTES
        self._cv = threading.Condition()
        self._stop = False
        self.error: Optional[Exception] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        self._stop = False
        self._thread = threading.Thread(target=self._run, name="hantek-stream", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop = True
        t, self._thread = self._thread, None
        if t is not None and t is not threading.current_thread():
            t.join(timeout=3.0)

    def _run(self) -> None:
        silent = 0
        while not self._stop:
            try:
                data = self.dev.bulk_in(EP_IN, self.chunk, self.timeout_ms)
            except UsbTimeout:
                silent += 1
                if silent >= 4:
                    self._fail(DeviceDisconnected("the scope stopped sending samples", hint=DRIVER_HINT))
                    return
                continue
            except UsbNoDevice as exc:
                self._fail(DeviceDisconnected(f"the scope was unplugged ({exc})", hint=DRIVER_HINT))
                return
            except UsbError as exc:
                self._fail(DeviceDisconnected(f"USB read failed: {exc}", hint=DRIVER_HINT))
                return
            silent = 0
            if self._flush:
                cut = min(self._flush, len(data))
                self._flush -= cut
                data = data[cut:]
                if not data:
                    continue
            now = self.clock.now()
            with self._cv:
                self._chunks.append((data, now))
                self._size += len(data)
                while self._size > RING_BYTES and len(self._chunks) > 1:
                    old, _t = self._chunks.popleft()
                    self._size -= len(old)
                    self._lost = True
                self._cv.notify_all()

    def _fail(self, exc: Exception) -> None:
        with self._cv:
            self.error = exc
            self._cv.notify_all()

    def raise_if_failed(self) -> None:
        if self.error is not None:
            raise self.error

    def wait_for(self, nbytes: int, timeout_s: float) -> int:
        """Block until ``nbytes`` are buffered, the reader failed or the timeout passed; returns what is buffered."""
        end = time.monotonic() + max(0.0, timeout_s)
        with self._cv:
            while self._size < nbytes and self.error is None:
                left = end - time.monotonic()
                if left <= 0:
                    break
                self._cv.wait(min(left, 0.05))
            return self._size

    def take(self, max_bytes: Optional[int] = None) -> Tuple[bytes, int, bool]:
        """(bytes, session time of the end of the last of them, True when samples were lost before them). With ``max_bytes`` only the
        newest ones are returned (an even number: whole sample pairs)."""
        with self._cv:
            chunks = list(self._chunks)
            self._chunks.clear()
            self._size = 0
            lost, self._lost = self._lost, False
        if not chunks:
            return b"", 0, lost
        t_end = chunks[-1][1]
        if max_bytes is not None:
            keep, total = [], 0
            for data, _t in reversed(chunks):
                keep.append(data)
                total += len(data)
                if total >= max_bytes:
                    break
            keep.reverse()
            joined = b"".join(keep)
            if len(joined) > max_bytes:
                joined = joined[len(joined) - max_bytes:]
            if total < sum(len(c[0]) for c in chunks):
                lost = True                                   # older data was dropped on purpose: the caller must not splice
            joined = joined[len(joined) % 2:]
            return joined, t_end, lost
        return b"".join(c[0] for c in chunks), t_end, lost


# ================================================================================================= the device
class Hantek6022Device:
    """A Hantek 6022BE / 6022BL as an application ``ScopeDevice``."""

    def __init__(self, params: ScopeParams, clock: Optional[SessionClock] = None, backend: Optional[UsbBackend] = None,
                 renumerate_s: float = 5.0) -> None:
        self.p = params
        self.clock = clock or SessionClock()
        self.model = MODELS.get(params.model, MODELS["hantek6022be"])
        self._backend = backend
        self._renumerate_s = renumerate_s
        self.usb: Optional[UsbDevice] = None
        self.info: Dict[str, str] = {}
        self.settings: ScopeSettings = params.acquisition()
        self.flavour = "sigrok"
        self.rate_cfg = resolve_rate(self.flavour, self.settings.sample_rate)
        self.sample_rate = self.rate_cfg.rate
        self._stream: Optional[_Stream] = None
        self._zero: Dict[Tuple[str, int], float] = {}
        self._reset_acq()

    # ------------------------------------------------------------------ lifecycle
    def open(self) -> None:
        try:
            backend = self._backend or default_backend()
        except UsbUnavailable as exc:
            raise DeviceOpenError(str(exc), hint=DRIVER_HINT)
        self._backend = backend
        m = self.model
        warm_ids = [m.warm, WARM_SIGROK]
        try:
            found = backend.list_devices([m.cold] + warm_ids)
        except UsbError as exc:
            raise DeviceOpenError(f"Cannot look for USB devices: {exc}", hint=DRIVER_HINT)
        warm = next((i for i in found if i.ids in warm_ids), None)
        cold = next((i for i in found if i.ids == m.cold), None)
        if warm is None and cold is None:
            other = [i for i in backend.list_devices([x.cold for x in MODELS.values()] + [x.warm for x in MODELS.values()]) if i.ids not in
                     [m.cold, m.warm]]
            what = ""
            if other:
                mdl = next((x for x in MODELS.values() if other[0].ids in (x.cold, x.warm)), None)
                what = f" (a {mdl.label if mdl else other[0]} is connected: choose that model)"
            raise DeviceOpenError(f"No {m.label} found on USB{what}", hint=DRIVER_HINT)
        fw_path = ""
        image: Optional[FirmwareImage] = None
        wanted = (self.p.firmware_flavour or "auto").lower()
        if warm is None:                                                    # cold: it needs its firmware first
            fw_path, image = self._firmware(cold)
            self._upload(cold, image)
            warm = self._wait_warm(warm_ids)
        elif (self.p.firmware or "").strip():
            files = find_firmware(self.p.firmware, m.tokens, search_default=False)
            fw_path = files[0] if files else ""
        self.flavour = wanted if wanted in RATE_TABLES else (guess_flavour(fw_path) if fw_path else "sigrok")
        try:
            self.usb = backend.open(warm)
        except UsbAccessError as exc:
            raise DeviceOpenError(f"Cannot open the {m.label}: {exc}", hint=DRIVER_HINT)
        except UsbError as exc:
            raise DeviceOpenError(f"Cannot open the {m.label}: {exc}", hint=DRIVER_HINT)
        self.info = {"device": m.label, "usb": f"{warm.vid:04X}:{warm.pid:04X}", "driver": backend.name,
                     "firmware": (f"{image.name} ({image.size} bytes)" if image else fw_path and fw_path.split("\\")[-1].split("/")[-1])
                                 or "already running", "firmware family": self.flavour}
        self._check_identity(warm)
        self.rate_cfg = resolve_rate(self.flavour, self.settings.sample_rate)
        self.sample_rate = self.rate_cfg.rate

    def _firmware(self, cold: UsbInfo) -> Tuple[str, FirmwareImage]:
        files = find_firmware(self.p.firmware, self.model.tokens)
        if not files:
            raise DeviceOpenError(f"The {self.model.label} needs its firmware and none was found"
                                  + (f" in {self.p.firmware}" if (self.p.firmware or "").strip() else ""), hint=FIRMWARE_HINT)
        last = ""
        for path in files:
            try:
                return path, load_firmware(path)
            except FirmwareError as exc:
                last = str(exc)
        raise DeviceOpenError(f"The firmware cannot be used: {last}", hint=FIRMWARE_HINT)

    def _upload(self, cold: UsbInfo, image: FirmwareImage) -> None:
        try:
            dev = self._backend.open(cold)
        except UsbError as exc:
            raise DeviceOpenError(f"Cannot open the {self.model.label} to load its firmware: {exc}", hint=DRIVER_HINT)
        try:
            upload_firmware(dev, image, verify=True)
        except UsbError as exc:
            raise DeviceOpenError(f"Loading the firmware failed: {exc}", hint=DRIVER_HINT)
        finally:
            dev.close()

    def _wait_warm(self, warm_ids) -> UsbInfo:
        """The FX2 leaves the bus and returns with the instrument's ids after the firmware has started (about 0.3 - 3 s)."""
        end = time.monotonic() + self._renumerate_s
        time.sleep(min(0.3, self._renumerate_s))
        while time.monotonic() < end:
            try:
                found = self._backend.list_devices(warm_ids)
                if found:
                    return found[0]
            except UsbError:
                pass
            time.sleep(0.1)
        raise DeviceOpenError(f"The {self.model.label} did not come back after loading the firmware",
                              hint="Check that WinUSB is bound to the scope's ids after the firmware has loaded too (" + DRIVER_HINT + ")")

    def _check_identity(self, warm: UsbInfo) -> None:
        if warm.ids == self.model.warm:
            return
        try:
            bcd = self.usb.bcd_device
        except UsbError:
            return
        want = {"hantek6022be": 0x0001, "hantek6022bl": 0x0003}.get(self.model.key)
        if want is not None and bcd and bcd != want and bcd in (0x0001, 0x0003):
            other = "6022BL" if bcd == 0x0003 else "6022BE"
            self.info["warning"] = f"This is a Hantek {other}; the settings say {self.model.label}"

    def close(self) -> None:
        self._stop_stream()
        dev, self.usb = self.usb, None
        if dev is not None:
            try:
                dev.control_out(REG_START, 0, 0, b"\x00", 200)
            except UsbError:
                pass
            dev.close()

    def _alive(self) -> UsbDevice:
        if self.usb is None:
            raise DeviceDisconnected("the scope is not open")
        if self._stream is not None:
            self._stream.raise_if_failed()
        return self.usb

    # ------------------------------------------------------------------ low level
    def _write(self, reg: int, value: int) -> None:
        dev = self.usb
        try:
            dev.control_out(reg, 0, 0, bytes([value & 0xFF]), 500)
        except UsbStall as exc:
            raise DeviceProtocolError(f"the scope refused request 0x{reg:02X}={value}: {exc}", hint="Is the firmware the right one for this model?")
        except UsbNoDevice as exc:
            raise DeviceDisconnected(f"the scope stopped answering: {exc}", hint=DRIVER_HINT)
        except UsbError as exc:
            raise DeviceDisconnected(f"USB request 0x{reg:02X} failed: {exc}", hint=DRIVER_HINT)

    def _gain(self, name: str) -> Tuple[int, float]:
        c = self.settings.channels[name]
        x1 = float(c.range_v) / float(c.probe)
        key = min(GAINS, key=lambda r: abs(math.log(r / max(x1, 1e-9))))
        return GAINS[key]

    def _stop_stream(self) -> None:
        st, self._stream = self._stream, None
        if st is not None:
            st.stop()
        if self.usb is not None:
            try:
                self.usb.control_out(REG_START, 0, 0, b"\x00", 200)
            except UsbError:
                pass

    def _start_stream(self) -> None:
        if self._stream is not None:
            return
        dev = self._alive()
        pending_force = self._force               # force() may have been called on a stopped stream: keep it
        self._reset_acq()
        self._force = pending_force
        self._write(REG_START, 0)
        self._write(REG_START, 1)
        self._stream = _Stream(dev, self.clock, self.rate_cfg.bytes_per_s)
        self._stream.start()
        self._arm_t = time.monotonic()

    # ------------------------------------------------------------------ settings
    def _reset_acq(self) -> None:
        self._bufs: Dict[str, np.ndarray] = {n: np.empty(0, np.float32) for n in SCOPE_CHANNELS}
        self._clip: Dict[str, np.ndarray] = {n: np.empty(0, bool) for n in SCOPE_CHANNELS}
        self._carry = b""
        self._t_last_ns = 0
        self._wait_since = time.monotonic()
        self._arm_t = time.monotonic()
        self._force = False
        self._done_once = False
        self._roll_next_ns: Optional[int] = None

    def apply(self, settings: ScopeSettings) -> None:
        self._alive()                                                             # (raises when the scope is not open)
        self._stop_stream()
        self.settings = ScopeSettings.from_dict(settings.to_dict()).normalised()
        s = self.settings
        self.rate_cfg = resolve_rate(self.flavour, s.sample_rate)
        if self.rate_cfg.bytes_per_s > MAX_USB_BYTES_PER_S:
            raise DeviceProtocolError(f"{self.rate_cfg.raw_rate / 1e6:g} MSa/s on two channels is more than USB 2.0 can carry",
                                      hint="Choose a longer timebase.")
        for name in SCOPE_CHANNELS:
            self._write(REG_GAIN[name], self._gain(name)[0])
        self._write(REG_RATE, self.rate_cfg.code)
        self.sample_rate = self.rate_cfg.rate
        self._reset_acq()
        if abs(self.rate_cfg.rate - s.sample_rate) > 1e-6 * s.sample_rate:
            self.info["note"] = (f"{s.sample_rate:.0f} Sa/s is not available with this firmware: using {self.rate_cfg.rate:.0f} Sa/s")
        else:
            self.info.pop("note", None)

    def set_multi(self, state: str) -> None:
        raise DeviceProtocolError("the Hantek 6022 has no MULTI port")

    def force(self) -> None:
        self._alive()
        self._force = True
    # ------------------------------------------------------------------ the stream -> samples
    def _volts(self, name: str, codes: np.ndarray) -> np.ndarray:
        reg, span = self._gain(name)
        zero = self._zero.get((name, reg), ADC_ZERO)
        return ((codes - zero) * (span / ADC_FULL) * float(self.settings.channels[name].probe)).astype(np.float32)

    def _pull(self, keep_samples: Optional[int]) -> int:
        """Take what the reader has, average it down to the sample rate and append it to the buffers (keeping the newest
        ``keep_samples``); returns the number of new samples."""
        st = self._stream
        cfg = self.rate_cfg
        max_bytes = None if keep_samples is None else keep_samples * cfg.decim * 2 + 2 * cfg.decim * 2
        data, t_end, lost = st.take(max_bytes)
        if lost:
            for n in SCOPE_CHANNELS:
                self._bufs[n] = self._bufs[n][:0]
                self._clip[n] = self._clip[n][:0]
            self._carry = b""
            self._roll_next_ns = None
        if not data:
            return 0
        data = self._carry + data
        block = 2 * cfg.decim
        usable = len(data) // block * block
        self._carry = data[usable:]
        if not usable:
            return 0
        arr = np.frombuffer(data, dtype=np.uint8, count=usable).reshape(-1, cfg.decim, 2)
        mean = arr.astype(np.float32).mean(axis=1) if cfg.decim > 1 else arr[:, 0, :].astype(np.float32)
        rails = ((arr == 255) | (arr == 0)).any(axis=1)
        n_new = len(mean)
        for i, name in enumerate(SCOPE_CHANNELS):
            self._bufs[name] = np.concatenate([self._bufs[name], self._volts(name, mean[:, i])])
            self._clip[name] = np.concatenate([self._clip[name], rails[:, i]])
        cap = keep_samples if keep_samples is not None else MAX_ROLL_SAMPLES
        for name in SCOPE_CHANNELS:
            if len(self._bufs[name]) > cap:
                self._bufs[name] = self._bufs[name][-cap:]
                self._clip[name] = self._clip[name][-cap:]
        self._t_last_ns = t_end - int(round(len(self._carry) / 2 / cfg.raw_rate * 1e9))
        return n_new

    def _buf_len(self) -> int:
        return len(self._bufs[SCOPE_CHANNELS[0]])

    def _sample_ns(self, index: int, length: int) -> int:
        """Session time of sample ``index`` of a buffer of ``length`` samples."""
        return int(round(self._t_last_ns - (length - 1 - index) * 1e9 / self.sample_rate))

    # ------------------------------------------------------------------ triggering and frames
    def _find_trigger(self, lo: int, hi: int) -> Optional[int]:
        """Index of the first trigger in [lo, hi] (the sample that crosses the level), or None."""
        s = self.settings
        tr = s.trigger
        sig = self._bufs[tr.source]
        reg, span = self._gain(tr.source)
        h = 8.0 * span * float(s.channels[tr.source].probe) / ADC_FULL            # eight ADC steps of hysteresis
        start = max(lo - 1, 0)
        seg = sig[start:hi + 2]
        if len(seg) < 2:
            return None
        if tr.condition == "rise":
            hits, _ = _edges(seg, tr.level - h, tr.level)
        else:
            _, hits = _edges(seg, tr.level, tr.level + h)
        for k in hits:
            idx = start + int(k)
            if lo <= idx <= hi:
                return idx
        return None

    def _make_frame(self, begin: int, ti: int, triggered: bool, length: int) -> ScopeFrame:
        n = SCOPE_SAMPLES
        chans, clipped = {}, {}
        for name in self.settings.enabled():
            chans[name] = self._bufs[name][begin:begin + n].copy()
            clipped[name] = bool(self._clip[name][begin:begin + n].any())
        return ScopeFrame(t_ns=self._sample_ns(begin + ti, length), sample_rate=self.sample_rate, trigger_index=ti, channels=chans,
                          clipped=clipped, triggered=triggered, roll=False)

    def _consume(self, upto: int) -> None:
        for name in SCOPE_CHANNELS:
            self._bufs[name] = self._bufs[name][upto:]
            self._clip[name] = self._clip[name][upto:]

    def acquire(self, timeout_s: float) -> Optional[ScopeFrame]:
        self._alive()
        s = self.settings
        if s.roll_active:
            time.sleep(min(timeout_s, 0.05))
            return None
        if self._done_once:
            time.sleep(min(timeout_s, 0.05))
            return None
        self._start_stream()
        N = SCOPE_SAMPLES
        ti = int(round(s.trigger.position * N))
        frame_s = N / self.sample_rate
        deadline = time.monotonic() + max(0.0, timeout_s)
        cfg = self.rate_cfg
        while True:
            self._stream.raise_if_failed()
            self._pull(3 * N)
            L = self._buf_len()
            if L >= N:
                lo, hi = ti, L - (N - ti)
                hit = self._find_trigger(lo, hi) if hi >= lo and not self._force else None
                if hit is not None:
                    frame = self._make_frame(hit - ti, ti, True, L)
                    self._consume(hit - ti + N)
                    return self._delivered(frame)
                waited = time.monotonic() - self._wait_since
                if self._force or (s.trigger.sweep == "auto" and waited >= max(2 * frame_s, 0.05)):
                    frame = self._make_frame(L - N, ti, False, L)
                    self._consume(L)
                    self._force = False
                    return self._delivered(frame)
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            want = max(0, (N - L)) * cfg.decim * 2 if L < N else N // 4 * cfg.decim * 2
            self._stream.wait_for(max(512, want), min(left, 0.2))

    def _delivered(self, frame: ScopeFrame) -> ScopeFrame:
        self._wait_since = time.monotonic()
        if self.settings.trigger.sweep == "once":
            self._done_once = True
        return frame

    def roll_read(self) -> Optional[ScopeFrame]:
        self._alive()
        s = self.settings
        if not s.roll_active:
            time.sleep(0.02)
            return None
        self._start_stream()
        self._stream.wait_for(512, 0.05)
        n = self._pull(None)
        if n <= 0:
            return None
        L = self._buf_len()
        chans = {name: self._bufs[name][L - n:].copy() for name in s.enabled()}
        clipped = {name: bool(self._clip[name][L - n:].any()) for name in s.enabled()}
        for name in SCOPE_CHANNELS:                                   # a roll chunk is handed over once
            self._bufs[name] = self._bufs[name][:0]
            self._clip[name] = self._clip[name][:0]
        dt = 1e9 / self.sample_rate
        t_first = int(round(self._t_last_ns - (n - 1) * dt))
        if self._roll_next_ns is not None and abs(t_first - self._roll_next_ns) < 0.25e9:
            t_first = self._roll_next_ns                              # continuous with the previous chunk
        self._roll_next_ns = t_first + int(round(n * dt))
        return ScopeFrame(t_ns=t_first, sample_rate=self.sample_rate, trigger_index=0, channels=chans, clipped=clipped,
                          triggered=False, roll=True)

    # ------------------------------------------------------------------ device actions
    def autoset(self) -> ScopeSettings:
        self._alive()
        base = self.settings.to_dict()
        wide = ScopeSettings.from_dict(base)
        for name in SCOPE_CHANNELS:
            c = wide.channels[name]
            c.enabled = True
            c.range_v = wide.hw.ranges_for(c.probe)[-1]
            c.offset = 0.5
        wide.timebase_s = SCOPE_SAMPLES / 1e6
        wide.roll = "off"
        wide.trigger.source, wide.trigger.sweep = "CH1", "auto"
        wide = wide.normalised()
        self.apply(wide)
        frame = self.acquire(2.0)
        if frame is None:
            raise DeviceProtocolError("autoset: the scope delivered no samples")
        d = wide.to_dict()
        strongest, best = "CH1", -1.0
        for name in SCOPE_CHANNELS:
            y = frame.channels.get(name)
            if y is None or not len(y):
                continue
            lo, hi = float(np.min(y)), float(np.max(y))
            span, mid = hi - lo, 0.5 * (hi + lo)
            ranges = wide.hw.ranges_for(d["channels"][name]["probe"])
            rng = next((r for r in ranges if 1.25 * span <= r), ranges[-1])
            d["channels"][name].update(enabled=True, range_v=rng, offset=min(0.95, max(0.05, 0.5 - mid / rng)))
            if span > best:
                strongest, best = name, span
        y = frame.channels[strongest]
        mid = float((np.max(y) + np.min(y)) / 2)
        crossings = np.flatnonzero((y[:-1] < mid) & (y[1:] >= mid))
        if len(crossings) >= 2 and best > 0:
            period = float(np.median(np.diff(crossings))) / frame.sample_rate
            want = 3.0 * period
            d["timebase_s"] = next((t * SCOPE_DIVS_X for t in wide.hw.time_per_div() if t * SCOPE_DIVS_X >= want),
                                   wide.hw.max_frame_s)
        else:
            d["timebase_s"] = 5e-3
        d["roll"], d["peak"] = "off", False
        d["trigger"].update(source=strongest, mode="edge", condition="rise", level=mid, position=0.5, sweep="auto")
        new = ScopeSettings.from_dict(d).normalised()
        self.apply(new)
        return new

    def calibrate(self) -> None:
        """Measure the zero code of both channels at every gain, with both inputs shorted (probes disconnected and the tips
        connected to ground). The result is used until the scope is closed; nothing is written to the scope."""
        self._alive()
        saved = self.settings
        self._stop_stream()
        found: Dict[Tuple[str, int], float] = {}
        try:
            for reg in sorted({v[0] for v in GAINS.values()}):
                for name in SCOPE_CHANNELS:
                    self._write(REG_GAIN[name], reg)
                self._write(REG_RATE, resolve_rate(self.flavour, 1e6).code)
                cfg = resolve_rate(self.flavour, 1e6)
                self._write(REG_START, 0)
                self._write(REG_START, 1)
                st = _Stream(self.usb, self.clock, cfg.bytes_per_s)
                st.start()
                try:
                    need = 20000 * cfg.decim * 2
                    if st.wait_for(need + FLUSH_BYTES, 2.0) < need:
                        st.raise_if_failed()
                        raise DeviceProtocolError("calibration: the scope delivered too few samples")
                    data, _t, _lost = st.take()
                finally:
                    st.stop()
                    self._write(REG_START, 0)
                codes = np.frombuffer(data[: len(data) // 2 * 2], dtype=np.uint8).reshape(-1, 2)
                for i, name in enumerate(SCOPE_CHANNELS):
                    found[(name, reg)] = float(codes[:, i].mean())
        except DeviceProtocolError:
            raise
        self._zero = found
        self.apply(saved)

    def read_flash(self) -> bytes:
        """A copy of the first 256 bytes of the scope's EEPROM (read only)."""
        dev = self._alive()
        self._stop_stream()
        out = bytearray()
        try:
            for off in range(0, 256, 64):
                out += dev.control_in(EEPROM_REQUEST, off, 0, 64, 1000)
        except UsbStall:
            raise DeviceProtocolError("this firmware does not give access to the EEPROM")
        except UsbError as exc:
            raise DeviceProtocolError(f"reading the EEPROM failed: {exc}")
        return bytes(out)
