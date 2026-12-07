"""OWON VDS1022 / VDS1022I driven natively over USB: no ``vds1022`` package, no pyusb (WinUSB through ``ctypes`` on Windows, libusb-1.0
elsewhere, ``usbnative.py``).

The scope (USB 5345:1234) speaks a small command protocol over one bulk OUT and one bulk IN endpoint on interface 0. A command is a
packet ``<I address><B size><value of 1, 2 or 4 bytes>`` (little endian) answered by 5 bytes ``<B status><I value>``; the exceptions are
``READ_FLASH`` (answered by the 2002 bytes of the flash), ``LOAD_FPGA`` (the FPGA image follows in numbered chunks, each acknowledged) and
``GET_DATA`` (answered by one 5211-byte block per enabled channel: an 11-byte header, a 100-byte trigger buffer and 5100 ADC samples
of signed 8 bit, -125 ... +125 over the full screen height; a 5-byte answer starting with ``E`` means "not ready").

The registers, their encodings and the data layout were taken from the public ``vds1022`` Python package of florentbr (no licence is
published for it, so none of its code is used: this module is a new implementation of the protocol), read through a summarising tool, so
details may be off. **It has been tested against a simulated scope only, never on a real VDS1022.** What is inferred rather than known is
listed in ``docs/protocols/owon-vds1022.md`` (frame alignment from the header cursor, the roll-mode ring, the byte order of the two-level
trigger registers, what "data finished" returns); ``tools/hw_owon.py --raw`` prints the raw headers to check them.
"""
from __future__ import annotations

import glob
import math
import os
import struct
import threading
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

import numpy as np

from ..core.clock import SessionClock
from ..core.errors import DeviceDisconnected, DeviceOpenError, DeviceProtocolError
from .assets import resolve_firmware_location
from .scope import ScopeFrame
from .specs import (SCOPE_CHANNELS, SCOPE_DIVS_X, SCOPE_MODELS, SCOPE_SAMPLES, SCOPE_VOLT_RANGES, ScopeParams, ScopeSettings)
from .usbnative import (UsbAccessError, UsbBackend, UsbDevice, UsbError, UsbInfo, UsbNoDevice, UsbStall, UsbTimeout, default_backend)

USB_IDS = (0x5345, 0x1234)
USB_TIMEOUT_MS = 200
FLASH_SIZE = 2002
FRAME_SIZE = 5211                    # 11 header + 100 trigger buffer + 5100 ADC
HEADER_SIZE = 11
ADC_SIZE = 5100                      # 50 pre samples + 5000 + 50 post samples
PRE_SAMPLES = 50
ADC_RANGE = 250.0                    # samples span -125 ... +125 over the full screen height
ADC_MAX = 125
HTP_ERR = 11                         # horizontal trigger position correction (the scope's own bias)
ROLL_SIZE = ADC_SIZE + 20            # circular memory in roll mode
KEEPALIVE_S = 3.0
BASE_RATE = 100e6
ATTENUATION_FROM = 6                 # range index 6 (5 V full screen) and up switch the input attenuator in
COUPLING = {"AC": 0, "DC": 1, "GND": 2}
MULTI_OUT, MULTI_PF, MULTI_IN = 0, 1, 2
STATUS_S = 83                        # 'S': a firmware chunk was accepted

DRIVER_HINT = ("Connect the scope by USB. Windows needs the WinUSB driver bound to it (USB 5345:1234): install it with Zadig "
               "(https://zadig.akeo.ie). That replaces OWON's libusb0 driver, which only OWON's own software and the vds1022 package "
               "can use. Only one program can use the scope at a time: close OWON's software.")
FIRMWARE_HINT = ("The scope needs OWON's FPGA firmware loaded at every power-up. The application brings the files for the VDS1022 "
                 "(app/assets/firmware/owon); to use another set choose a file or a folder holding VDS1022_FPGAV<n>_*.bin in the "
                 "scope's settings.")


@dataclass(frozen=True)
class Cmd:
    name: str
    address: int
    size: int                        # bytes of the value: 1, 2 or 4

    def pack(self, arg: int = 0) -> bytes:
        mask = (1 << (8 * self.size)) - 1
        return struct.pack("<IB", self.address, self.size) + (int(arg) & mask).to_bytes(self.size, "little")


def _c(name: str, address: int, size: int) -> Cmd:
    return Cmd(name, address, size)


class CMD:
    READ_FLASH = _c("READ_FLASH", 0x01B0, 1)
    QUERY_FPGA = _c("QUERY_FPGA", 0x0223, 1)
    LOAD_FPGA = _c("LOAD_FPGA", 0x4000, 4)
    GET_MACHINE = _c("GET_MACHINE", 0x4001, 1)
    GET_DATA = _c("GET_DATA", 0x1000, 2)
    GET_TRIGGERED = _c("GET_TRIGGERED", 0x01, 1)
    SET_MULTI = _c("SET_MULTI", 0x06, 2)
    SET_PEAKMODE = _c("SET_PEAKMODE", 0x09, 1)
    SET_ROLLMODE = _c("SET_ROLLMODE", 0x0A, 1)
    SET_CHL_ON = _c("SET_CHL_ON", 0x0B, 1)
    SET_FORCETRG = _c("SET_FORCETRG", 0x0C, 1)
    SET_PHASEFINE = _c("SET_PHASEFINE", 0x18, 2)
    SET_TRIGGER = _c("SET_TRIGGER", 0x24, 2)
    SET_TIMEBASE = _c("SET_TIMEBASE", 0x52, 4)
    SET_SUF_TRG = _c("SET_SUF_TRG", 0x56, 4)
    SET_PRE_TRG = _c("SET_PRE_TRG", 0x5A, 2)
    SET_DEEPMEMORY = _c("SET_DEEPMEMORY", 0x5C, 2)
    SET_RUNSTOP = _c("SET_RUNSTOP", 0x61, 1)
    GET_DATAFINISHED = _c("GET_DATAFINISHED", 0x7A, 1)
    # per channel: (CH1, CH2)
    SET_CHANNEL = (_c("SET_CHANNEL_CH1", 0x0111, 1), _c("SET_CHANNEL_CH2", 0x0110, 1))
    SET_ZERO_OFF = (_c("SET_ZERO_OFF_CH1", 0x010A, 2), _c("SET_ZERO_OFF_CH2", 0x0108, 2))
    SET_VOLT_GAIN = (_c("SET_VOLT_GAIN_CH1", 0x0116, 2), _c("SET_VOLT_GAIN_CH2", 0x0114, 2))
    SET_SLOPE_THRED = (_c("SET_SLOPE_THRED_CH1", 0x10, 2), _c("SET_SLOPE_THRED_CH2", 0x12, 2))
    SET_EDGE_LEVEL = (_c("SET_EDGE_LEVEL_CH1", 0x2E, 2), _c("SET_EDGE_LEVEL_CH2", 0x30, 2))
    SET_TRG_HOLDOFF = (_c("SET_TRG_HOLDOFF_CH1", 0x26, 2), _c("SET_TRG_HOLDOFF_CH2", 0x2A, 2))
    SET_TRG_CDT_EQU_H = (_c("SET_TRG_CDT_EQU_H_CH1", 0x32, 2), _c("SET_TRG_CDT_EQU_H_CH2", 0x3A, 2))    # FPGA <= V2
    SET_TRG_CDT_EQU_L = (_c("SET_TRG_CDT_EQU_L_CH1", 0x36, 2), _c("SET_TRG_CDT_EQU_L_CH2", 0x3E, 2))    # FPGA <= V2
    SET_TRG_CDT_GL = (_c("SET_TRG_CDT_GL_CH1", 0x42, 2), _c("SET_TRG_CDT_GL_CH2", 0x46, 2))
    SET_TRG_CDT_HL = (_c("SET_TRG_CDT_HL_CH1", 0x44, 2), _c("SET_TRG_CDT_HL_CH2", 0x48, 2))            # FPGA >= V3
    SET_FREQREF = (_c("SET_FREQREF_CH1", 0x4A, 1), _c("SET_FREQREF_CH2", 0x4B, 1))


# ------------------------------------------------------------------------------------------------ small encodings
def _u8(x: int) -> int:
    return int(x) & 0xFF


def _u16(high: int, low: int) -> int:
    """Two signed levels in one register: the first in the high byte (assumed; the disable value 127 / -128 is symmetric)."""
    return ((int(high) & 0xFF) << 8) | (int(low) & 0xFF)


def _swap16(x: int) -> int:
    return ((x & 0xFF) << 8) | ((x >> 8) & 0xFF)


def _clip(x: float, lo: int, hi: int) -> int:
    return int(max(lo, min(hi, x)))


def _iexp10(x: float, limit: int = 1023) -> Tuple[int, int]:
    """``x`` as mantissa x 10**exponent with the mantissa at most ``limit``."""
    e = 0
    x = max(0.0, float(x))
    while round(x) > limit and e < 7:
        x /= 10.0
        e += 1
    return int(round(x)), e


# ------------------------------------------------------------------------------------------------ flash and firmware
@dataclass
class FlashInfo:
    version: str = ""                # hardware version string, e.g. "V2.7.0"
    serial: str = ""
    oem: int = 0
    gain: Optional[List[List[int]]] = None    # [channel][range] 16-bit calibration values
    ampl: Optional[List[List[int]]] = None
    comp: Optional[List[List[int]]] = None
    phase_fine: int = 0

    @property
    def vfpga(self) -> int:
        """The FPGA generation the hardware version needs."""
        v = self.version
        if v == "V2.7.0":
            return 3
        if v in ("V2.4.623", "V2.6.0"):
            return 2
        if v.startswith("V2.") or v.startswith("V1."):
            return 1
        try:
            return int(v[1:v.index(".")])
        except ValueError:
            raise ValueError(f"unknown hardware version {v!r}")


def parse_flash(raw: bytes) -> FlashInfo:
    """Header 0x55AA / 0xAA55, version 2, six tables of ten 16-bit values (gain, amplitude, compensation of CH1 and CH2) at offset 6,
    the OEM byte at 206 followed by the null-terminated hardware version and serial, then the phase-fine value."""
    if len(raw) < 210:
        raise DeviceProtocolError(f"the scope's flash is too short ({len(raw)} bytes)")
    head = struct.unpack_from("<H", raw, 0)[0]
    if head not in (0x55AA, 0xAA55):
        raise DeviceProtocolError(f"the scope's flash has an unknown header 0x{head:04X}")
    if struct.unpack_from("<I", raw, 2)[0] != 2:
        raise DeviceProtocolError("the scope's flash has an unsupported version")
    tables = []
    at = 6
    for _kind in range(3):
        tables.append([list(struct.unpack_from("<10H", raw, at + 20 * ch)) for ch in range(2)])
        at += 40
    # the order in the flash is gain CH1, gain CH2, amplitude CH1, amplitude CH2, compensation CH1, compensation CH2
    oem = raw[206]
    p = 207
    strings = []
    for _ in range(2):
        end = raw.index(0, p) if 0 in raw[p:] else len(raw)
        strings.append(raw[p:end].decode("ascii", "replace"))
        p = end + 1
    phase = struct.unpack_from("<H", raw, p + 100)[0] if p + 102 <= len(raw) else 0
    return FlashInfo(version=strings[0], serial=strings[1], oem=oem, gain=tables[0], ampl=tables[1], comp=tables[2], phase_fine=phase)


def find_fpga_image(location: str, vfpga: int) -> str:
    """The FPGA image for a generation: ``location`` itself when it is a file, else the last ``VDS1022_FPGAV<n>_*.bin`` of that folder."""
    if os.path.isfile(location):
        return location
    found = sorted(glob.glob(os.path.join(location, f"VDS1022_FPGAV{vfpga}_*.bin")))
    if not found:
        raise DeviceOpenError(f"No FPGA firmware VDS1022_FPGAV{vfpga}_*.bin in {location}", hint=FIRMWARE_HINT)
    return found[-1]


# ------------------------------------------------------------------------------------------------ the link
class _Link:
    """Command transport: one lock, retries, and the error taxonomy of ``usbnative`` turned into the application's errors."""

    def __init__(self, dev: UsbDevice, ep_out: int, ep_in: int) -> None:
        self.dev, self.ep_out, self.ep_in = dev, ep_out, ep_in
        self.lock = threading.RLock()
        self.failures = 0
        self.last_io = time.monotonic()

    def _fail(self, exc: UsbError, what: str):
        if isinstance(exc, UsbNoDevice):
            raise DeviceDisconnected(f"the scope was unplugged ({exc})", hint=DRIVER_HINT)
        if isinstance(exc, UsbStall):
            raise DeviceProtocolError(f"the scope refused {what}: {exc}")
        raise DeviceDisconnected(f"USB {what} failed: {exc}", hint=DRIVER_HINT)

    def write(self, data: bytes, timeout_ms: int = USB_TIMEOUT_MS) -> None:
        with self.lock:
            try:
                self.dev.bulk_out(self.ep_out, data, timeout_ms)
            except UsbTimeout as exc:
                self.failures += 1
                if self.failures > 2:
                    self._fail(exc, "write")
                time.sleep(0.01 * self.failures)
                return self.write(data, timeout_ms)
            except UsbError as exc:
                self._fail(exc, "write")
            self.last_io = time.monotonic()

    def read(self, size: int, timeout_ms: int = USB_TIMEOUT_MS) -> bytes:
        """Up to ``size`` bytes (a short answer such as the 5-byte "not ready" is returned as it is)."""
        with self.lock:
            try:
                data = self.dev.bulk_in(self.ep_in, size, timeout_ms)
            except UsbTimeout as exc:
                self.failures += 1
                self._fail(exc, "read") if self.failures > 2 else None
                raise
            except UsbError as exc:
                self._fail(exc, "read")
            self.failures = 0
            self.last_io = time.monotonic()
            return data

    def read_exact(self, size: int, timeout_ms: int = USB_TIMEOUT_MS) -> bytes:
        out = b""
        end = time.monotonic() + max(0.5, 4 * timeout_ms / 1000.0)
        while len(out) < size:
            out += self.read(size - len(out), timeout_ms)
            if time.monotonic() > end and len(out) < size:
                raise DeviceDisconnected(f"the scope sent {len(out)} of {size} bytes", hint=DRIVER_HINT)
        return out

    def send(self, cmd: Cmd, arg: int = 0) -> int:
        """A command and its 5-byte answer; the value of the answer."""
        with self.lock:
            for attempt in range(3):
                self.write(cmd.pack(arg))
                try:
                    ans = self.read(5)
                except UsbTimeout:
                    time.sleep(0.01 * (attempt + 1))
                    continue
                if len(ans) == 5:
                    return struct.unpack("<BI", ans)[1]
            raise DeviceDisconnected(f"the scope did not answer {cmd.name}", hint=DRIVER_HINT)

    def send_no_answer(self, cmd: Cmd, arg: int = 0) -> None:
        self.write(cmd.pack(arg))


# ------------------------------------------------------------------------------------------------ the device
class OwonNativeDevice:
    """An OWON VDS1022 / VDS1022I on USB without any vendor library. ``backend`` is a ``usbnative`` backend (tests pass a simulated one)."""

    def __init__(self, params: ScopeParams, clock: Optional[SessionClock] = None, backend: Optional[UsbBackend] = None) -> None:
        self.p = params
        self.clock = clock or SessionClock()
        self._backend = backend
        self.usb: Optional[UsbDevice] = None
        self.link: Optional[_Link] = None
        self.info: Dict[str, str] = {}
        self.flash = FlashInfo()
        self.settings = params.acquisition()
        self.sample_rate = self.settings.sample_rate
        self._roll_last: Dict[str, int] = {}
        self._roll_next_ns: Optional[int] = None
        self._roll_on = False
        self._zero: Dict[Tuple[str, int], float] = {}
        self._stop_keep = threading.Event()
        self._keep: Optional[threading.Thread] = None
        self._abort = False

    # ------------------------------------------------------------------ lifecycle
    def open(self) -> None:
        backend = self._backend
        if backend is None:
            try:
                backend = self._backend = default_backend()
            except UsbError as exc:
                raise DeviceOpenError(f"The USB layer is unavailable: {exc}", hint=DRIVER_HINT)
        try:
            found = backend.list_devices([USB_IDS])
        except UsbError as exc:
            raise DeviceOpenError(f"Cannot look for USB devices: {exc}", hint=DRIVER_HINT)
        if not found:
            raise DeviceOpenError(f"No OWON VDS1022 found at USB {USB_IDS[0]:04X}:{USB_IDS[1]:04X}, or another program is using it",
                                  hint=DRIVER_HINT)
        try:
            usb = backend.open(found[0])
        except UsbAccessError as exc:
            raise DeviceOpenError(f"Cannot open the scope: {exc}", hint=DRIVER_HINT)
        except UsbError as exc:
            raise DeviceOpenError(f"Cannot open the scope: {exc}", hint=DRIVER_HINT)
        try:
            self._start(usb, found[0], backend)
        except Exception:
            try:
                usb.close()
            except Exception:
                pass
            self.usb = self.link = None
            raise

    def _start(self, usb: UsbDevice, found: UsbInfo, backend: UsbBackend) -> None:
        try:
            eps = usb.endpoints(0)
        except UsbError as exc:
            raise DeviceOpenError(f"Cannot read the scope's USB descriptors: {exc}", hint=DRIVER_HINT)
        ep_out = next((e for e in eps if not e & 0x80), None)
        ep_in = next((e for e in eps if e & 0x80), None)
        if ep_out is None or ep_in is None:
            raise DeviceOpenError("The scope has no bulk endpoints (is it a VDS1022 in its normal mode?)", hint=DRIVER_HINT)
        self.usb = usb
        self.link = link = _Link(usb, ep_out, ep_in)
        try:
            machine = link.send(CMD.GET_MACHINE)
        except (DeviceDisconnected, DeviceProtocolError) as exc:
            raise DeviceOpenError(f"The scope does not answer: {exc}", hint=DRIVER_HINT)
        if machine == 3:
            raise DeviceOpenError("This is an OWON VDS2052, not a VDS1022", hint="Choose the right model.")
        if machine != 1:
            raise DeviceOpenError(f"The device answered {machine} to the machine query: not a VDS1022", hint=DRIVER_HINT)
        link.write(CMD.READ_FLASH.pack(1))
        self.flash = parse_flash(link.read_exact(FLASH_SIZE, 1000))
        try:
            vfpga = self.flash.vfpga
        except ValueError as exc:
            raise DeviceOpenError(str(exc))
        fw_note = "already loaded"
        if link.send(CMD.QUERY_FPGA) != 1:
            fw_note = self._load_fpga(vfpga)
        serial = self.flash.serial
        isolated = serial.upper().startswith("VDS1022I")
        self.info = {"device": "OWON VDS1022I" if isolated else "OWON VDS1022", "serial": serial, "hardware": self.flash.version,
                     "fpga": f"v{vfpga}", "firmware": fw_note, "usb": f"{USB_IDS[0]:04X}:{USB_IDS[1]:04X}", "driver": backend.name,
                     "link": "native USB"}
        if serial and self.p.model == "vds1022i" and not isolated:
            self.info["warning"] = (f"Serial {serial} is not a VDS1022I: the inputs are NOT isolated and take at most "
                                    f"{SCOPE_MODELS['vds1022']['max_input_v']:g} V")
        elif isolated and self.p.model == "vds1022":
            self.info["warning"] = f"Serial {serial} is a VDS1022I; the settings say VDS1022"
        self._initialize()
        self._stop_keep.clear()
        self._keep = threading.Thread(target=self._keepalive, name="owon-keepalive", daemon=True)
        self._keep.start()

    def _load_fpga(self, vfpga: int) -> str:
        link = self.link
        location = resolve_firmware_location(self.p.firmware, "owon")
        if not location or not os.path.exists(location):
            raise DeviceOpenError(f"The FPGA firmware {location or '(none)'} does not exist", hint=FIRMWARE_HINT)
        path = find_fpga_image(location, vfpga)
        try:
            with open(path, "rb") as fh:
                image = fh.read()
        except OSError as exc:
            raise DeviceOpenError(f"Cannot read the FPGA firmware {path}: {exc}", hint=FIRMWARE_HINT)
        if not image:
            raise DeviceOpenError(f"The FPGA firmware {path} is empty", hint=FIRMWARE_HINT)
        frame = link.send(CMD.LOAD_FPGA, len(image))
        if frame <= 4:
            raise DeviceOpenError(f"The scope refused the FPGA firmware (frame size {frame})", hint=FIRMWARE_HINT)
        payload = frame - 4
        parts = math.ceil(len(image) / payload)
        for i in range(parts):
            link.write(struct.pack("<I", i) + image[i * payload:(i + 1) * payload], 2000)
            ans = link.read_exact(5, 2000)
            status, value = struct.unpack("<BI", ans)
            if status != STATUS_S or value != i:
                raise DeviceOpenError(f"The scope rejected part {i + 1} of {parts} of the FPGA firmware", hint=FIRMWARE_HINT)
        if link.send(CMD.QUERY_FPGA) != 1:
            raise DeviceOpenError("The FPGA firmware was sent but the scope does not report it as loaded", hint=FIRMWARE_HINT)
        return os.path.basename(path)

    def _initialize(self) -> None:
        link = self.link
        link.send(CMD.SET_CHL_ON, 0)
        link.send(CMD.SET_PHASEFINE, self.flash.phase_fine)
        link.send(CMD.SET_PEAKMODE, 0)
        link.send(CMD.SET_DEEPMEMORY, ADC_SIZE)
        link.send(CMD.SET_PRE_TRG, ADC_SIZE)
        link.send(CMD.SET_SUF_TRG, 0)
        link.send(CMD.SET_MULTI, MULTI_OUT)
        link.send(CMD.SET_TRIGGER, 0)
        for chl in range(2):
            link.send(CMD.SET_TRG_HOLDOFF[chl], 0x8002)
            link.send(CMD.SET_EDGE_LEVEL[chl], _u16(127, -128))
            link.send(CMD.SET_FREQREF[chl], 20)

    def _keepalive(self) -> None:
        while not self._stop_keep.wait(1.0):
            link = self.link
            if link is None:
                return
            if time.monotonic() - link.last_io >= KEEPALIVE_S:
                try:
                    link.send(CMD.SET_RUNSTOP, 1)
                except Exception:
                    return

    def close(self) -> None:
        self._stop_keep.set()
        keep, self._keep = self._keep, None
        if keep is not None and keep is not threading.current_thread():
            keep.join(timeout=2.0)
        link, self.link = self.link, None
        usb, self.usb = self.usb, None
        try:
            if link is not None:
                link.send(CMD.SET_RUNSTOP, 1)
        except Exception:
            pass
        finally:
            if usb is not None:
                try:
                    usb.close()
                except Exception:
                    pass

    def _alive(self) -> _Link:
        if self.link is None:
            raise DeviceDisconnected("the scope is not open")
        return self.link

    # ------------------------------------------------------------------ settings
    @staticmethod
    def _range_index(range_v: float, probe: float) -> int:
        x1 = round(float(range_v) / float(probe), 3)
        for i, r in enumerate(SCOPE_VOLT_RANGES):
            if r >= x1 * (1 - 1e-6):
                return i
        return len(SCOPE_VOLT_RANGES) - 1

    def _cal(self, table: Optional[List[List[int]]], chl: int, vb: int) -> int:
        if not table:
            raise DeviceProtocolError("the scope's flash holds no calibration table")
        return int(table[chl][vb])

    def _channel_registers(self, chl: int, c, coupling: Optional[int] = None, on: Optional[bool] = None) -> None:
        link = self._alive()
        vb = self._range_index(c.range_v, c.probe)
        vo = float(c.offset) - 0.5
        pos0 = ADC_RANGE * vo
        zero = _clip(round(self._cal(self.flash.comp, chl, vb) - pos0 * self._cal(self.flash.ampl, chl, vb) / 100.0), 0, 4095)
        gain = _clip(self._cal(self.flash.gain, chl, vb), 0, 4095)
        cpl = COUPLING[c.coupling] if coupling is None else coupling
        enabled = c.enabled if on is None else on
        link.send(CMD.SET_ZERO_OFF[chl], zero)
        link.send(CMD.SET_VOLT_GAIN[chl], gain)
        link.send(CMD.SET_CHANNEL[chl], (vb >= ATTENUATION_FROM) << 1 | (cpl & 3) << 5 | bool(enabled) << 7)

    def _sampling_registers(self, rate: float, roll: bool, peak: bool) -> float:
        link = self._alive()
        prescaler = max(1, round(BASE_RATE / max(3.0, float(rate))))
        sr = BASE_RATE / prescaler
        link.send(CMD.SET_TIMEBASE, prescaler)
        link.send(CMD.SET_ROLLMODE, 1 if roll else 0)
        link.send(CMD.SET_DEEPMEMORY, ADC_SIZE + (3 if roll else 0))
        link.send(CMD.SET_PEAKMODE, 1 if peak else 0)
        return sr

    def _trigger_registers(self, s: ScopeSettings) -> None:
        link = self._alive()
        tr = s.trigger
        ext = tr.source == "EXT"
        chl = {"CH1": 0, "CH2": 1, "EXT": 2}[tr.source]
        idx = min(chl, 1)
        mode = {"edge": 0, "slope": 2, "pulse": 3}[tr.mode if not ext else "edge"]
        fall = tr.condition == "fall"
        if mode == 0:
            cond = (3 - 128) if fall else 0
        else:
            cond = {">": 0, "=": 1, "<": 2}[tr.compare] + ((3 - 128) if fall else 0)
        sweep = {"auto": 0, "normal": 1, "once": 2}[tr.sweep]
        position = 1.0 if s.roll_active else float(tr.position)
        htp = round(SCOPE_SAMPLES * _clip_f(0.5 - position, -0.5, 0.5))
        link.send(CMD.SET_PRE_TRG, (ADC_SIZE >> 1) - htp - HTP_ERR)
        link.send(CMD.SET_SUF_TRG, (ADC_SIZE >> 1) + htp + HTP_ERR)
        if not ext:
            c = s.channels[tr.source]
            vo = float(c.offset) - 0.5
            vr = float(c.range_v)

            def level(v: float) -> int:
                return int(round((float(v) / vr + vo) * ADC_RANGE))
            if mode == 2:
                lv = (level(tr.level), level(tr.level_low))
                link.send(CMD.SET_SLOPE_THRED[idx], _u16(max(lv), min(lv)))
                link.send(CMD.SET_FREQREF[idx], _u8(sum(lv) // 2))
            else:
                v = level(tr.level) + (10 if cond < 0 else 0)
                link.send(CMD.SET_EDGE_LEVEL[idx], _u16(v, v - 10))
                link.send(CMD.SET_FREQREF[idx], _u8(v - 5))
            if mode == 3 or mode == 2:
                self._width_registers(idx, cond, float(tr.width_s))
        m, e = _iexp10(float(tr.holdoff_s) * 1e8, 1023)
        link.send(CMD.SET_TRG_HOLDOFF[idx], _swap16(m << 6 | e & 7))
        trg = int(ext) & 1 | (chl & 1) << 13 | (mode & 2) << 13 | (mode & 1) << 8 | (sweep & 3) << 10
        if mode == 0:
            trg |= (cond < 0) << 12
        else:
            trg |= (cond & 7) << 5
        link.send(CMD.SET_TRIGGER, trg)

    def _width_registers(self, idx: int, cond: int, width: float) -> None:
        link = self.link
        if self.flash.vfpga < 3:
            m, e = _iexp10(width * 1e8, 975)                           # (975 x 1.05 x 64 still fits the 16-bit register)
            if (cond & 7) == 1:                                        # equal: a window of +-5 %
                link.send(CMD.SET_TRG_CDT_EQU_H[idx], int(m * 1.05) << 6 | e & 7)
                link.send(CMD.SET_TRG_CDT_EQU_L[idx], int(m * 0.95))
            else:
                link.send(CMD.SET_TRG_CDT_GL[idx], m)
                link.send(CMD.SET_TRG_CDT_EQU_H[idx], e)
        else:
            m = width * 1e8
            link.send(CMD.SET_TRG_CDT_GL[idx], int(m % 65536))
            link.send(CMD.SET_TRG_CDT_HL[idx], int(m / 65536))

    def _multi_register(self, s: ScopeSettings) -> None:
        link = self._alive()
        if s.trigger.source == "EXT":
            link.send(CMD.SET_MULTI, MULTI_IN)
        elif s.multi in ("out_low", "out_high"):
            link.send(CMD.SET_MULTI, MULTI_PF | (1 if s.multi == "out_high" else 0) << 8)
        else:
            link.send(CMD.SET_MULTI, MULTI_OUT)

    def apply(self, settings: ScopeSettings) -> None:
        self._alive()
        s = self.settings = ScopeSettings.from_dict(dict(settings.to_dict(), model=self.p.model)).normalised()
        self._close_roll()
        try:
            for i, name in enumerate(SCOPE_CHANNELS):
                self._channel_registers(i, s.channels[name])
            roll = bool(s.roll_active)
            self.sample_rate = self._sampling_registers(s.sample_rate, roll, bool(s.peak))
            self._roll_on = roll
            self._trigger_registers(s)
            self._multi_register(s)
        except (KeyError, ValueError) as exc:
            raise DeviceProtocolError(f"the scope refused the settings: {exc}")
        self._abort = False

    def set_multi(self, state: str) -> None:
        link = self._alive()
        if state not in ("out_low", "out_high"):
            raise DeviceProtocolError(f"the MULTI port output is out_low or out_high, not {state!r}")
        link.send(CMD.SET_MULTI, MULTI_PF | (1 if state == "out_high" else 0) << 8)

    # ------------------------------------------------------------------ acquisition
    def force(self) -> None:
        self._alive().send(CMD.SET_FORCETRG, 0x3)

    def _mask(self) -> int:
        s = self.settings
        return sum(1 << i for i, n in enumerate(SCOPE_CHANNELS) if s.channels[n].enabled)

    def _get_blocks(self, deadline: float, roll_ok: bool = False) -> Optional[Dict[str, bytes]]:
        """GET_DATA for the enabled channels; None while the scope is not ready before ``deadline``."""
        link = self._alive()
        s = self.settings
        chans = [(i, n) for i, n in enumerate(SCOPE_CHANNELS) if s.channels[n].enabled]
        if not chans:
            return None
        arg = int.from_bytes(bytes((5 if s.channels[n].enabled else 4) for n in SCOPE_CHANNELS), "little")
        while True:
            if self._abort:
                return None
            with link.lock:
                link.write(CMD.GET_DATA.pack(arg))
                try:
                    first = link.read(FRAME_SIZE, 500)
                except UsbTimeout:
                    first = b""
                if len(first) > 5:                                      # a 5-byte answer starting with 'E' means "not ready"
                    first += link.read_exact(FRAME_SIZE - len(first), 500) if len(first) < FRAME_SIZE else b""
                    blocks = {chans[0][1]: first}
                    for _i, n in chans[1:]:
                        blocks[n] = link.read_exact(FRAME_SIZE, 500)
                    return blocks
            if time.monotonic() >= deadline:
                return None
            time.sleep(min(0.06, max(0.0, deadline - time.monotonic())))

    def _ready(self) -> bool:
        """Both "data finished" and "triggered" are set (the scope answers a non-zero value for each when it is)."""
        link = self._alive()
        if not link.send(CMD.GET_DATAFINISHED):
            return False
        v = link.send(CMD.GET_TRIGGERED)
        return bool(v) if self.settings.trigger.source == "EXT" else bool(v & self._mask())

    def _triggered(self) -> bool:
        try:
            v = self._alive().send(CMD.GET_TRIGGERED)
        except (DeviceDisconnected, DeviceProtocolError):
            return False
        return bool(v & self._mask()) if self.settings.trigger.source != "EXT" else bool(v)

    def acquire(self, timeout_s: float) -> Optional[ScopeFrame]:
        self._alive()
        s = self.settings
        if s.roll_active:
            time.sleep(min(timeout_s, 0.05))
            return None
        deadline = time.monotonic() + max(0.01, timeout_s)
        if s.trigger.sweep in ("normal", "once"):
            while not self._ready():
                if self._abort or time.monotonic() >= deadline:
                    return None
                time.sleep(0.06)
        blocks = self._get_blocks(deadline)
        if blocks is None:
            return None
        frame = self._frame_from_blocks(blocks)
        if frame is not None:
            frame.triggered = self._triggered() if s.trigger.sweep == "auto" else True
        return frame

    @staticmethod
    def _parse_block(block: bytes) -> Tuple[int, int, int, int]:
        if len(block) < FRAME_SIZE:
            raise DeviceProtocolError(f"a data block of {len(block)} bytes (expected {FRAME_SIZE})")
        return struct.unpack_from("<BIIH", block)

    def _scale(self, name: str, raw: np.ndarray) -> Tuple[np.ndarray, bool]:
        c = self.settings.channels[name]
        vb = self._range_index(c.range_v, c.probe)
        vo = float(c.offset) - 0.5
        codes = np.clip(raw.astype(np.float32), -ADC_MAX, ADC_MAX)
        clipped = bool(len(raw)) and bool(np.any(raw >= ADC_MAX) or np.any(raw <= -ADC_MAX))
        codes = codes - np.float32(self._zero.get((name, vb), 0.0))
        return (codes * np.float32(c.range_v / ADC_RANGE) - np.float32(vo * c.range_v)).astype(np.float32), clipped

    def _frame_from_blocks(self, blocks: Dict[str, bytes]) -> Optional[ScopeFrame]:
        s = self.settings
        chans: Dict[str, np.ndarray] = {}
        clipped: Dict[str, bool] = {}
        fine = 0
        for name, block in blocks.items():
            _ch, _ts, _pn, cursor = self._parse_block(block)
            fine = SCOPE_SAMPLES - _clip(cursor, 0, SCOPE_SAMPLES)               # samples the window starts after its nominal start
            begin = _clip(HEADER_SIZE + 100 + PRE_SAMPLES + fine, 0, FRAME_SIZE - SCOPE_SAMPLES)
            raw = np.frombuffer(block, dtype=np.int8, count=SCOPE_SAMPLES, offset=begin)
            chans[name], clipped[name] = self._scale(name, raw)
        if not chans:
            return None
        rate = self.sample_rate
        idx = _clip(round(SCOPE_SAMPLES * float(s.trigger.position) - fine), 0, SCOPE_SAMPLES - 1)
        t_end = self.clock.now()
        t_trig = t_end - int(round((SCOPE_SAMPLES - idx) * 1e9 / rate))
        return ScopeFrame(t_ns=t_trig, sample_rate=rate, trigger_index=idx, channels=chans, clipped=clipped, peak=bool(s.peak))

    # ------------------------------------------------------------------ roll mode
    def _close_roll(self) -> None:
        self._roll_last = {}
        self._roll_next_ns = None

    def _start_roll(self) -> None:
        link = self._alive()
        link.send(CMD.SET_SUF_TRG, 0)
        link.send(CMD.SET_PRE_TRG, ROLL_SIZE)
        link.send(CMD.SET_DEEPMEMORY, ROLL_SIZE)
        link.send(CMD.SET_ROLLMODE, 1)
        end = time.monotonic() + 0.6
        while time.monotonic() < end and link.send(CMD.GET_TRIGGERED):          # the trigger clears itself
            time.sleep(0.1)
        self._roll_last = {}

    def roll_read(self) -> Optional[ScopeFrame]:
        self._alive()
        s = self.settings
        if not s.roll_active:
            time.sleep(0.02)
            return None
        if not self._roll_last and self._roll_next_ns is None:
            self._start_roll()
        blocks = self._get_blocks(time.monotonic() + 0.5)
        if blocks is None:
            return None
        rate = self.sample_rate
        chans: Dict[str, np.ndarray] = {}
        clipped: Dict[str, bool] = {}
        fresh = None
        for name, block in blocks.items():
            _ch, _ts, _pn, cursor = self._parse_block(block)
            cursor %= ROLL_SIZE
            ring = np.frombuffer(block, dtype=np.int8, count=ROLL_SIZE, offset=FRAME_SIZE - ROLL_SIZE)
            last = self._roll_last.get(name)
            self._roll_last[name] = cursor
            if last is None:
                continue                                                      # the first read only marks where the stream is
            size = (cursor - last) % ROLL_SIZE
            if size == 0:
                continue
            idx = (np.arange(last, last + size)) % ROLL_SIZE
            chans[name], clipped[name] = self._scale(name, ring[idx])
            fresh = size if fresh is None else min(fresh, size)
        if not chans:
            return None
        n = min(len(v) for v in chans.values())
        chans = {k: v[:n] for k, v in chans.items()}
        t_end = self.clock.now()
        t_first = t_end - int(round(n * 1e9 / rate))
        if self._roll_next_ns is not None and abs(t_first - self._roll_next_ns) < 0.25e9:
            t_first = self._roll_next_ns
        self._roll_next_ns = t_first + int(round(n * 1e9 / rate))
        return ScopeFrame(t_ns=t_first, sample_rate=rate, trigger_index=0, channels=chans, clipped=clipped, triggered=False, roll=True,
                          peak=bool(s.peak))

    # ------------------------------------------------------------------ device actions
    def autoset(self) -> ScopeSettings:
        self._alive()
        self._close_roll()
        base = self.settings.to_dict()
        wide = ScopeSettings.from_dict(base)
        for name in SCOPE_CHANNELS:
            c = wide.channels[name]
            c.enabled = True
            c.range_v = wide.hw.ranges_for(c.probe)[-1]
            c.offset = 0.5
        wide.roll, wide.peak = "off", False
        wide.trigger.source, wide.trigger.sweep, wide.trigger.mode = "CH1", "auto", "edge"
        frame = None
        for rate in (1e6, 1e5, 1e4):
            wide.timebase_s = SCOPE_SAMPLES / rate
            wide = wide.normalised()
            self.apply(wide)
            frame = self.acquire(max(2.0, 2 * SCOPE_SAMPLES / rate))
            if frame is None:
                continue
            y = frame.channels.get("CH1")
            z = frame.channels.get("CH2")
            if any(v is not None and len(v) and float(np.ptp(v)) > 0 for v in (y, z)) and any(
                    self._crossings(v) >= 2 for v in (y, z) if v is not None):
                break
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
        cross = np.flatnonzero((y[:-1] < mid) & (y[1:] >= mid))
        if len(cross) >= 2 and best > 0:
            period = float(np.median(np.diff(cross))) / frame.sample_rate
            want = 3.0 * period
            d["timebase_s"] = next((t * SCOPE_DIVS_X for t in wide.hw.time_per_div() if t * SCOPE_DIVS_X >= want), wide.hw.max_frame_s)
        else:
            d["timebase_s"] = 5e-3
        d["roll"], d["peak"] = "off", False
        if d["multi"] == "trigger_in":
            d["multi"] = "trigger_out"
        d["trigger"].update(source=strongest, mode="edge", condition="rise", level=mid, position=0.5, sweep="auto")
        new = ScopeSettings.from_dict(d).normalised()
        self.apply(new)
        return new

    @staticmethod
    def _crossings(v: np.ndarray) -> int:
        if v is None or len(v) < 3 or float(np.ptp(v)) <= 0:
            return 0
        mid = float((np.max(v) + np.min(v)) / 2)
        return int(np.count_nonzero((v[:-1] < mid) & (v[1:] >= mid)))

    def calibrate(self) -> None:
        """Measure the zero code of both channels in every range with the inputs coupled to ground inside the scope (no probe handling
        needed) and keep it while the scope is open: the scope's own zero registers from its flash stay as they are. Nothing is written
        to the scope's flash."""
        self._alive()
        saved = self.settings
        self._close_roll()
        found: Dict[Tuple[str, int], float] = {}
        try:
            probe = ScopeSettings.from_dict(saved.to_dict())
            probe.roll, probe.peak = "off", False
            for n in SCOPE_CHANNELS:
                probe.channels[n].enabled = True
            probe.timebase_s = SCOPE_SAMPLES / 1e6
            probe.trigger.sweep = "auto"
            probe = probe.normalised()
            self._sampling_registers(1e6, False, False)
            for vb in range(len(SCOPE_VOLT_RANGES)):
                for i, name in enumerate(SCOPE_CHANNELS):
                    c = ScopeSettings.from_dict(saved.to_dict()).channels[name]
                    c.enabled, c.offset, c.probe = True, 0.5, 1.0
                    c.range_v = SCOPE_VOLT_RANGES[vb]
                    self._channel_registers(i, c, coupling=COUPLING["GND"], on=True)
                self.sample_rate = 1e6
                self.settings = probe
                blocks = None
                for _try in range(3):
                    blocks = self._get_blocks(time.monotonic() + 1.5)
                    if blocks is not None:
                        break
                if blocks is None:
                    raise DeviceProtocolError("calibration: the scope delivered no samples", hint="Check the USB connection and retry.")
                for name, block in blocks.items():
                    raw = np.frombuffer(block, dtype=np.int8, count=SCOPE_SAMPLES, offset=HEADER_SIZE + 100 + PRE_SAMPLES)
                    found[(name, vb)] = float(np.mean(raw))
        finally:
            self.settings = saved
            self._zero = found or self._zero
            self.apply(saved)

    def read_flash(self) -> bytes:
        link = self._alive()
        self._close_roll()
        with link.lock:
            link.write(CMD.READ_FLASH.pack(1))
            return bytes(link.read_exact(FLASH_SIZE, 1000))


def _clip_f(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))
