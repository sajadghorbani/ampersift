"""Elan Digital Systems USBscope50, driven natively over its CP210x Virtual COM Port (no vendor library, no DLL).

A single-channel 8-bit USB DSO (75 MHz band, 50 MSa/s real-time, 3000 points): the host speaks a tiny
register protocol over the UART at 921600 8N1 (Silicon Labs ``10C4:F001`` -> ``COMn``, discovered by
VID/PID). The language was recovered from Elan's own ``USBscope50Drvr`` DLL (docs/protocols/usbscope50.md), run against a fake serial
layer and against the real scope, and checked at the bench on 2026-10-22 (frames, timebase, trigger, the scope's own 1 kHz reference output):

* registers are addressed in one byte of kind ``reg | opcode`` (``0x20`` = write single + payload byte,
  ``0x40`` = burst read, ``0x60`` = read single; no headers, no checksums);
* reg 0x00 is the run register and the library keeps a copy of it (the *shadow*): bit 7 = this unit is the master channel (``InitScope``),
  bit 6 = it supplies the trigger (``SetTrigMaster``), bit 5 = trigger enabled / free run, bit 4 = normal trigger, bit 0 = an acquisition
  is running (the hardware drops it when the buffer is full). **Without bits 7 and 6 the acquisition never finishes** and the sample
  memory is not refreshed, so the free-run shadow is 0xE0. Reg 0x02 is the front end (bits 0-2 range, 0x10, bit 3 = DC coupling,
  under the ``old & 0x90`` mask; its relays need about 30 ms to settle), 0x0C the clock (bits 2+ = ``ratio_code << 2``), reg 0x0B the
  sample stream, regs 5/6 its read pointer, regs 0x14/0x15 the halt pointer (where the acquisition stopped), reg 3 = 1 / reg 4 the offset DAC
  (about 1.6 codes per step; the unit powers up with the trace railed at 0 or 255), reg 0x0A bit 7 the reference (COMP) output, 1 kHz (the ``multi`` setting: comp_on / comp_off);
* the vendor arm (``AcquisitionStart``) is the 18-byte multiple write ``0x20 (shadow|0x08)``, pre-trigger depth ``0x16 0x17``,
  post-trigger depth ``0x27 0x28`` (the two add up to 0xBF6), then ``0x20`` + ``shadow|0x0C``, ``shadow|0x0F``,
  ``(shadow&0xDF)|0x0F``, ``shadow|0x0F``; free run is ``SetNormTrig(0)``;
* the sample memory is a ring of 3072 bytes (offset binary, 0x80 = 0 V). The vendor software waits for the run bit to drop, writes
  ``AcquisitionEnd``, then sets the read pointer to ``halt + 1`` (the oldest sample), writes the burst-length register 0x0F = 0 and
  reads six bursts of 512 bytes from reg 0x0B. A burst delivers ``2 * reg 0x0F`` bytes (0 means 512), so a shorter read must
  write the length first or the rest stays in the serial buffer.

The hardware edge trigger is used (``SetNormTrig(1)`` = run-register shadow 0xF0, ``SetTrigType`` = reg 1: 3 rising / 2 falling, ``SetPreTrigDepth`` =
the trigger position, ``SetTrigThresh`` = the threshold DAC, reg 3 = 2 / reg 4): the auto sweep free-runs when no trigger comes, the normal sweep
waits, ``force()`` gives a free-running frame. AC / GND coupling and the less/greater-than trigger types are not offered. The vendor's start-up
``CalibrateOffset`` / ``CalibrateTrig`` are replaced by calibrations of their own (:meth:`UsbScope50Device.calibrate`: input grounded, offset DAC
walked until the trace sits on 128, then the byte where the grounded trace flips the "less than" trigger gives the threshold DAC's zero).
"""
from __future__ import annotations

import threading
import time
from typing import Dict, List, Optional, Tuple

import numpy as np
import serial
from serial.tools.list_ports import comports

from ..core.clock import SessionClock
from ..core.errors import DeviceDisconnected, DeviceOpenError, DeviceProtocolError
from .scope import ScopeFrame, mid_level
from .specs import SCOPE_MODELS, ScopeParams, ScopeSettings

VID, PID = 0x10C4, 0xF001
BAUD = 921600                          # the 0xE1000 constant of the vendor DLL's DCB
SAMPLES = 3000                         # fixed record length (GetSampleDepth)
RING = 3072                            # the sample memory: six 512-byte blocks, pointers wrap modulo 3 * 1024
ADC_ZERO = 128.0                       # offset-binary code of 0 V
ADC_SPAN = 254.0                       # codes of the full screen height: the vendor shows (code - 128) * range / 127, range = +-peak
BURST = 512                            # the sample stream is delivered in 512-byte blocks from reg 0x0B
REG_RUN = 0x00                         # run / arm register (bit 0 = an acquisition is running; the hardware drops it when done)
REG_FRONT = 0x02                       # front end (SetUpFrontEnd: old & 0x90 | (1 << range) | 0x10 | 0x08 for DC coupling)
REG_DAC_SEL, REG_DAC_DATA = 3, 4       # offset DAC: reg 3 = 1 selects it (2 = the trigger threshold DAC), reg 4 = the byte
REG_STATUS = 0x09                      # bit 7 detect line, bit 1 triggered
REG_LED = 0x0A                         # bits 5-6 LED mode (the vendor sets 1), bit 7 = the reference (COMP) output, 1 kHz; bit 4 must stay alone
REG_STREAM = 0x0B                      # the sample stream
REG_CLOCK = 0x0C                       # bits 0-1 ADC clock, bits 2-6 the ratio code << 2
REG_RIS = 0x10                         # RIS / equivalent-time mode (the app runs real-time only)
REG_TRIG_DELAY = (0x12, 0x13)          # trigger delay (SetTriggerDelay), zero in free run
REG_PTR = 5                            # read pointer of the sample stream: reg 5 = low byte, reg 6 = high byte (SetPtr n = 0)
REG_HALT = (0x14, 0x15)                # where the acquisition stopped (GetHaltPtr), little-endian, 15 bits
REG_FETCH = 0x0F                       # burst length of reg 0x0B in 2-byte units, 0 = 256 units = 512 bytes
REG_TRIGPTR = (0x18, 0x19)             # 15-bit trigger position, little-endian pair
REV_REGISTER = 0x0E                    # controller revision (0x22 on the tested unit)
FRONT_DC = 0x08                        # reg 0x02 bit 3: DC coupling (clear = AC coupling, a 3.4 Hz high-pass)
FRONT_GND = 0x04                       # reg 0x02 with the input switch open: the input is grounded inside the scope (vendor GND coupling)
FRONT_SETTLE_S = 0.05                  # the front end switches relays: the trace is not stable for ~30 ms after a write to reg 0x02
DAC_SETTLE_S = 0.01                    # the offset DAC needs a moment before the zero calibration reads the trace
APPLY_SETTLE_S = 0.1                   # the first acquisition after new settings waits until this long after them: a trigger armed sooner
                                       # can fire on a settling transient (bench: 2..5 of 10 first frames after a connect, none from 0.1 s)
RUN_MASTER = 0x80                      # run register bit 7: this unit is the master channel (InitScope writes it for the master)
RUN_TRIG_MASTER = 0x40                 # bit 6: this unit supplies the trigger (SetTrigMaster); an acquisition never finishes without it
RUN_FREE = 0x20                        # bit 5: SetNormTrig(0) = (old & 0xEF) | 0x20, free run
RUN_SHADOW = RUN_MASTER | RUN_TRIG_MASTER | RUN_FREE      # the library's copy of the run register in free run: 0xE0
RUN_NORMAL = 0x10                      # bit 4: SetNormTrig(1) = |= 0x30: wait for the trigger (shadow 0xF0)
DEPTH_SUM = 0xBF6                      # pre-trigger depth + post-trigger depth, as written in the arm packet
REG_TRIG_TYPE = 1                      # bits 0-1: trigger type (SetTrigType)
TRIG_TYPES = {"rise": 3, "fall": 2}    # measured: 0 = less than, 1 = greater than, 2 = falling edge, 3 = rising edge
#: threshold DAC (reg 3 = 2, reg 4): the comparator follows the offset DAC at one byte per byte on every range, i.e. a byte is DAC_CODES_PER_STEP
#: ADC codes whatever the range is (the vendor's SetTrigThreshJava has other scales and per-range shifts that do not fit the tested unit);
#: the byte of 0 V is calibrated at connect (see ``_calibrate_trigger``)
TRIG_CODES_PER_BYTE = 1.6
TRIG_OFFSET = 145.0                    # the byte of 0 V on the tested unit, until calibrated (the vendor's default is 100)
TRIG_PRE_MIN = 16                      # fewest pre-trigger samples: the trigger index then stays inside the frame
TRIG_LATENCY = 1                       # the trigger pointer is this many samples after the first sample past the threshold
TRIG_CAL_WAIT_S = 0.02                 # calibrating the threshold DAC: a flat trace fires within a frame (about a millisecond) or never
DAC_START = 138                        # offset DAC byte that puts the trace near mid-scale on the tested unit (a start for the search)
DAC_CODES_PER_STEP = 1.6               # measured response of the trace to the offset DAC byte (the trace rails at 0 / 255 outside ~96..224)
CAL_TIMEOUT_S = 0.5                    # a frame at 50 MSa/s takes 60 us: the calibration waits this long for the run bit to drop
CAL_TOLERANCE = 0.7                    # codes: the zero calibration stops when the grounded trace is this close to mid-scale

#: decimation ratio codes (SetDecimationRatio), sample rate = 50 MSa/s / ratio; the table of the vendor DLL (there is no ratio 60), the
#: codes 0..22 were confirmed at the bench by the time one frame takes
RATIO_CODES: Tuple[int, ...] = (1, 2, 4, 10, 20, 40, 100, 200, 400, 1000, 2000, 4000, 10000, 20000, 40000,
                                100000, 200000, 400000)
RATIO_OF_CODE = {0: 1, 1: 2, 2: 4, 4: 10, 5: 20, 6: 40, 8: 100, 9: 200, 10: 400, 12: 1000, 13: 2000, 14: 4000,
                 16: 10000, 17: 20000, 18: 40000, 20: 100000, 21: 200000, 22: 400000}
RANGES = (0.6, 6.0, 60.0)              # full-screen volts at the input with a x1 probe: the hardware ranges are +-0.3 / +-3 / +-30 V
BASE_RATE = 50e6                       # the real-time rate at decimation ratio 1

OPEN_HINT = ("Connect the scope by USB. Windows needs a Silicon Labs CP210x driver for it (VCP: the port shows up as "
             "\"Silicon Labs CP210x USB to UART Bridge (COMx)\"); Linux needs the VCP ports group. Only one program can "
             "use the scope at a time: close Elan's own software.")
WARNINGS = ("Recovered from the vendor driver and checked at the bench; the hardware edge trigger (rising / falling, level, position) "
            "works. AC/GND coupling and the less/greater-than triggers are not offered, so the input is DC coupled, and the volts scale "
            "is the nominal one (the zero level is calibrated at connect, within about a code).")


def find_ports() -> List[str]:
    """All serial ports currently bound to a USBscope50 (VID/PID ``10C4:F001``)."""
    out = []
    for p in comports():
        if (getattr(p, "vid", 0) or 0, getattr(p, "pid", 0) or 0) == (VID, PID):
            out.append(p.device)
    return sorted(out, key=lambda s: (len(s), s))


def ports_info() -> List[Tuple[str, str]]:
    """(port, description) pairs bound to a USBscope50, for the settings panel."""
    out = []
    for p in comports():
        if (getattr(p, "vid", 0) or 0, getattr(p, "pid", 0) or 0) == (VID, PID):
            out.append((p.device, f"{p.device}  {p.description}"))
    return out


class UsbScope50Link:
    """The raw register language of the scope over one serial port (nothing more)."""

    def __init__(self, port: str, baud: int = BAUD, factory=None, timeout_s: float = 1.0) -> None:
        self.port = port
        self.baud = baud
        self._factory = factory or serial.Serial
        self._timeout = timeout_s
        self.s: Optional[serial.Serial] = None

    def open(self) -> None:
        try:
            self.s = self._factory(port=self.port, baudrate=self.baud, bytesize=8, parity="N", stopbits=1,
                                   timeout=self._timeout, write_timeout=self._timeout, xonxoff=False, rtscts=False)
        except serial.SerialException as exc:
            raise DeviceOpenError(f"Cannot open {self.port} at {self.baud} Baud: {exc}", hint=OPEN_HINT)
        self.s.reset_input_buffer()

    def close(self) -> None:
        s, self.s = self.s, None
        if s is not None:
            try:
                s.close()
            except Exception:
                pass

    def flush(self) -> None:
        try:
            self.s.reset_input_buffer()
        except Exception:
            pass

    # ------------------------------------------------------------------ the register language
    def write_reg(self, reg: int, value: int) -> None:
        self.s.write(bytes((reg | 0x20, value & 0xFF)))
        self._check_written(2)

    def read_reg(self, reg: int) -> int:
        self.s.write(bytes((reg | 0x60,)))
        return self._read(1)[0]

    def read_burst(self, reg: int, count: int) -> bytes:
        self.s.write(bytes((reg | 0x40,)))
        return self._read(count)

    def read_stream(self, reg: int, count: int) -> bytes:
        """``count`` bytes of a burst register the way the vendor library reads them: blocks of 512 (length register 0x0F = 0), then
        one shorter burst (0x0F = remainder / 2) and a single read for an odd byte. A burst delivers exactly what 0x0F says, so
        nothing stays in the serial buffer to be taken for the answer of the next register read."""
        out = bytearray()
        blocks, rest = divmod(count, BURST)
        if blocks:
            self.write_reg(REG_FETCH, 0)
            for _ in range(blocks):
                out += self.read_burst(reg, BURST)
        pairs = rest // 2
        if pairs:
            self.write_reg(REG_FETCH, pairs)
            out += self.read_burst(reg, 2 * pairs)
        if rest % 2:
            out.append(self.read_reg(reg))
        return bytes(out)

    def write_multi(self, buf: bytes) -> None:
        """A bag of complete ``reg|0x20, value`` pairs goes out as one burst (the vendor arm packet)."""
        self.s.write(bytes(buf))
        self._check_written(len(buf))

    def set_pointer(self, lo_reg: int, value: int) -> None:
        """A 16-bit register pair (little-endian) at ``lo_reg`` / ``lo_reg + 1``."""
        self.write_reg(lo_reg, value & 0xFF)
        self.write_reg(lo_reg + 1, (value >> 8) & 0xFF)

    # ------------------------------------------------------------------ plumbing
    def _check_written(self, n: int) -> None:
        try:
            self.s.flush()
        except (serial.SerialException, OSError) as exc:
            raise DeviceDisconnected(f"The USBscope50 stopped accepting bytes: {exc!r}", hint=OPEN_HINT)

    def _read(self, n: int) -> bytes:
        try:
            data = self.s.read(n)
        except (serial.SerialException, OSError) as exc:
            raise DeviceDisconnected(f"The USBscope50 stopped answering: {exc!r}", hint=OPEN_HINT)
        if len(data) < n:
            raise DeviceDisconnected(f"The USBscope50 answered {len(data)} of {n} byte(s)", hint=OPEN_HINT)
        return data


def _arm_packet(pre_depth: int = 0, shadow: int = RUN_SHADOW) -> bytes:
    """The 18-byte multiple write of the vendor's ``AcquisitionStart`` (real-time acquisition): the run register in five steps around
    the pre-trigger depth (regs 0x16 / 0x17) and the post-trigger depth (the pointer-pair bytes 0x27 / 0x28), which add up to 0xBF6.
    ``shadow`` is the library's copy of the run register: 0xE0 in free run (master, trigger master, free run), 0xF0 with a hardware trigger."""
    post = DEPTH_SUM - pre_depth
    run = REG_RUN | 0x20
    return bytes((run, shadow | 0x08,
                  0x16, pre_depth & 0xFF, 0x17, (pre_depth >> 8) & 0xFF,
                  0x27, post & 0xFF, 0x28, (post >> 8) & 0xFF,
                  run, shadow | 0x0C, run, shadow | 0x0F, run, (shadow & 0xDF) | 0x0F, run, shadow | 0x0F))


class UsbScope50Device:
    """A USBscope50 for the application's :class:`ScopeDevice` protocol (``factory`` / ``comports`` replaced by tests)."""

    def __init__(self, params: ScopeParams, clock: Optional[SessionClock] = None, port: str = "",
                 factory=None) -> None:
        self.p = params
        self.clock = clock or SessionClock()
        self.info: Dict[str, str] = {}
        self.settings = params.acquisition()
        self.sample_rate = self.settings.sample_rate
        self._factory = factory
        self._link: Optional[UsbScope50Link] = None
        self._maintain_lock = threading.Lock()
        self._chosen_port = ((params.settings or {}).get("port") or port or "").strip()
        self._rev = 0
        self._seq = 0
        self._timebase_ratio = 1
        self._armed = False                               # an acquisition was started and its frame has not been read yet
        self._shadow = RUN_SHADOW                         # the vendor library's copy of the run register (free run)
        self._front_code = 0
        self._dac_zero: Optional[int] = None              # offset DAC byte that puts 0 V on code 128 (from calibrate())
        self._t_done = 0                                  # session time when the run bit dropped
        self._armed_shadow = RUN_SHADOW                   # the shadow the running acquisition was armed with
        self._kind = ""                                   # how it was armed: "trig" (waits for the trigger) or "free" (free run)
        self._done_kind = ""                              # how the acquisition that delivered the last frame was armed
        self._armed_at = 0.0                              # monotonic time of the arm (the auto sweep gives up on the trigger after a while)
        self._pre = SAMPLES // 2                          # pre-trigger samples (the trigger position)
        self._auto_wait_s = 0.1
        self._settled_at = 0.0                            # monotonic time from which the analog parts are settled after the last apply
        self._trig_off: Optional[float] = None            # threshold-DAC offset (from calibrate())
        self._halt = 0                                    # pointers of the last frame (regs 0x14/0x15, 0x18/0x19)
        self._trig = 0

    # ------------------------------------------------------------------ lifecycle
    def open(self) -> None:
        port = self._chosen_port or (find_ports() or [""])[0]
        if not port:
            raise DeviceOpenError("No USBscope50 found (USB 10C4:F001, Silicon Labs CP210x VCP)", hint=OPEN_HINT)
        link = UsbScope50Link(port, factory=self._factory)
        link.open()
        with self._maintain_lock:
            self._link = link
        try:
            rev = link.read_reg(REV_REGISTER)
            status = link.read_reg(REG_STATUS)
        except DeviceDisconnected as exc:
            self.close()
            raise DeviceOpenError(f"{port} does not answer like a USBscope50 ({exc})", hint=OPEN_HINT)
        if rev == 0 or (status & 0x80) == 0:
            self.close()
            raise DeviceOpenError(f"{port} is not a USBscope50 (revision 0x{rev:02x}, status 0x{status:02x})",
                                  hint=OPEN_HINT)
        self._rev = rev
        self.info = {"device": SCOPE_MODELS.get(self.p.model, {}).get("label", "Elan USBscope50"),
                     "port": port, "controller": f"0x{rev:02x}", "warning": WARNINGS}
        self._init_scope()
        try:
            self.calibrate()
        except DeviceProtocolError as exc:                # the unit still opens: the trace is just not zeroed
            self.info = dict(self.info, calibration=f"failed: {exc}")

    def _init_scope(self) -> None:
        """What the vendor's ``InitScope`` + ``SetTrigMaster`` + ``SetNormTrig(0)`` leave in the run register (this unit is the master
        channel and supplies the trigger; free run) and the LED mode 1 of ``SetLEDMode``; the shadow is the library's copy."""
        link = self._alive()
        self._armed = False
        self._shadow = RUN_MASTER
        link.write_reg(REG_RUN, self._shadow)
        link.write_reg(REG_CLOCK, link.read_reg(REG_CLOCK) & 0xFC)       # SetBaseAdcClk: base clock index 0, ratio code 0
        self._shadow |= RUN_TRIG_MASTER
        link.write_reg(REG_RUN, self._shadow)
        self._shadow = (self._shadow & 0xEF) | RUN_FREE
        link.write_reg(REG_RUN, self._shadow)
        # LED mode 1 (bits 5-6); bit 7 is the reference (COMP) output: off until ``apply`` sets it as the settings say, whatever an earlier
        # program left behind (the register keeps its value across a close)
        link.write_reg(REG_LED, (link.read_reg(REG_LED) & 0x1F) | (1 << 5))

    def close(self) -> None:
        with self._maintain_lock:
            link, self._link = self._link, None
        if link is None:
            return
        try:
            link.write_reg(REG_RUN, 0x00)
        except Exception:
            pass
        link.close()

    def _alive(self) -> UsbScope50Link:
        with self._maintain_lock:
            link = self._link
        if link is None:
            raise DeviceDisconnected("the USBscope50 is not open")
        return link

    # ------------------------------------------------------------------ settings
    def apply(self, settings: ScopeSettings) -> None:
        link = self._alive()
        self._end_acquisition()                           # the vendor ends a running acquisition before it touches the front end
        link.flush()                                      # and no byte of an earlier answer may be taken for a register value
        s = self.settings = ScopeSettings.from_dict(settings.to_dict()).normalised()
        self.sample_rate = s.sample_rate
        enabled = s.enabled()
        if enabled != ["CH1"]:
            raise DeviceProtocolError("the USBscope50 needs exactly CH1 enabled"
                                      f" (got {', '.join(enabled) if enabled else 'none'})")
        c = s.channels["CH1"]
        mode = self._range_index(c.range_v / max(c.probe, 1e-9))
        self._front_code = self._write_front(mode)
        ratio = min(RATIO_CODES, key=lambda r: abs(np.log((BASE_RATE / r) / max(s.sample_rate, 1e-3))))
        self._timebase_ratio = ratio
        old = link.read_reg(REG_CLOCK)
        link.write_reg(REG_CLOCK, (old & 0x03) | (self._ratio_code(ratio) << 2))
        if self._dac_zero is not None:                    # the calibrated byte that puts 0 V on code 128
            self._write_dac(self._dac_zero)
        self._write_trigger(mode, c.probe)
        self._write_comp(s.multi == "comp_on")
        self._settled_at = time.monotonic() + APPLY_SETTLE_S
        self.info = dict(self.info, warning=WARNINGS)

    def _trigger_byte(self, level_v: float, probe: float, mode: int) -> int:
        """The threshold DAC byte of a trigger level (V at the probe tip) on a range: the level in ADC codes above mid-scale (127 codes are
        the half range) at ``TRIG_CODES_PER_BYTE`` codes per byte from the byte of 0 V."""
        frac = max(-1.0, min(1.0, (level_v / max(probe, 1e-9)) / (RANGES[mode] / 2.0)))
        off = TRIG_OFFSET if self._trig_off is None else self._trig_off
        return int(max(0, min(255, round(off + frac * (ADC_SPAN / 2.0) / TRIG_CODES_PER_BYTE))))

    def _write_threshold(self, byte: int) -> None:
        """The trigger DAC (reg 3 = 2, reg 4). Its output has a hysteresis of about 3 bytes that depends on the direction it was approached from
        (bench: the byte where a grounded trace flips "less than" is 145 coming from 0 and 142 coming from 255), so every level is written
        after a 0: it is always approached from below, and the calibration does the same."""
        link = self._alive()
        link.write_reg(REG_DAC_SEL, 2)
        link.write_reg(REG_DAC_DATA, 0)
        link.write_reg(REG_DAC_DATA, byte)

    def _write_trigger(self, mode: int, probe: float) -> None:
        """The trigger of the settings: type (edge direction) in reg 1, threshold in the trigger DAC (reg 3 = 2, reg 4), and the pre-trigger depth
        of the trigger position, which goes out with the next arm packet."""
        link = self._alive()
        tr = self.settings.trigger
        link.write_reg(REG_TRIG_TYPE, (link.read_reg(REG_TRIG_TYPE) & 0xFC) | TRIG_TYPES.get(tr.condition, TRIG_TYPES["rise"]))
        self._write_threshold(self._trigger_byte(tr.level, probe, mode))
        self._pre = int(max(TRIG_PRE_MIN, min(SAMPLES, round(float(tr.position) * SAMPLES))))
        # the auto sweep waits for the pre-trigger samples and then about a frame (at most a second) for a trigger before it free-runs
        self._auto_wait_s = self._pre * self._timebase_ratio / BASE_RATE + max(0.1, min(self._frame_s(), 1.0))

    def _write_front(self, mode: int) -> int:
        """The front-end register switch of the vendor's ``SetUpFrontEnd`` (DC coupled): the range bit, 0x10 and the DC bit are written
        with the low three bits cleared, then the final value; the relays then need a moment (``FRONT_SETTLE_S``)."""
        old = self._alive().read_reg(REG_FRONT)
        return self._set_front((old & 0x90) | (1 << mode) | 0x10 | FRONT_DC, old)

    def _set_front(self, new: int, old: Optional[int] = None) -> int:
        """Write reg 0x02 as the vendor does (low three bits cleared first) and wait for the relays unless it did not change."""
        link = self._alive()
        if old is None:
            old = link.read_reg(REG_FRONT)
        link.write_reg(REG_FRONT, new & 0xF8)
        link.write_reg(REG_FRONT, new)
        if new != old:
            time.sleep(FRONT_SETTLE_S)
        return new

    @staticmethod
    def _range_index(range_v: float) -> int:
        """Front-end register bit of the full-screen range: the vendor software's VoltageGain 0 / 1 / 2 (+-0.3 / +-3 / +-30 V) is
        SetUpFrontEnd's mode, which sets bit ``mode`` of reg 0x02."""
        for i, r in enumerate(RANGES):
            if r >= range_v * (1 - 1e-6):
                return i
        return len(RANGES) - 1

    @staticmethod
    def _ratio_code(ratio: int) -> int:
        return next(code for code, r in RATIO_OF_CODE.items() if r == int(ratio))

    # ------------------------------------------------------------------ acquisition
    def _frame_s(self) -> float:
        return SAMPLES * self._timebase_ratio / BASE_RATE

    def _arm(self, triggered: bool = False) -> None:
        """One vendor ``AcquisitionStart``. Free run (``SetNormTrig(0)``: shadow 0xE0, no pre-trigger samples) or, with ``triggered``, the normal
        trigger (``SetNormTrig(1)``: shadow 0xF0, the pre-trigger depth of the trigger position): the run register back to its shadow, trigger
        delay 0, then the 18-byte arm packet. The acquisition then runs by itself and drops the run bit of reg 0x00 when it is done: a free-running
        one when its buffer is full, a triggered one when the trigger came and its post-trigger samples are in."""
        link = self._alive()
        wait = self._settled_at - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        link.flush()
        shadow = (self._shadow | RUN_NORMAL) if triggered else self._shadow
        self._armed_shadow = shadow
        link.write_reg(REG_RUN, shadow & 0xF0)
        for reg in REG_TRIG_DELAY:
            link.write_reg(reg, 0)
        link.write_multi(_arm_packet(self._pre if triggered else 0, shadow))
        self._armed = True
        self._kind = "trig" if triggered else "free"
        self._armed_at = time.monotonic()

    def _end_acquisition(self) -> None:
        """The vendor's ``AcquisitionEnd``: the run register back to its shadow without the run bits."""
        if not self._armed or self._link is None:
            return
        self._armed = False
        try:
            self._link.write_reg(REG_RUN, self._armed_shadow & 0xF0)
        except DeviceDisconnected:
            pass

    def _read_ring(self, with_trigger: bool = False) -> bytes:
        """The vendor's ``GetBufferBlocks(6)``: burst length 512, the read pointer just after the halt pointer (the oldest sample),
        then the whole ring of 3072 bytes in six bursts. Returns the first (oldest) 3000 offset-binary codes in time order; the halt (and
        for a triggered acquisition the trigger) pointer stay in ``_halt`` / ``_trig``."""
        link = self._alive()
        link.write_reg(REG_FETCH, 0)
        self._halt = (link.read_reg(REG_HALT[0]) | (link.read_reg(REG_HALT[1]) << 8)) & 0x7FFF
        if with_trigger:
            self._trig = (link.read_reg(REG_TRIGPTR[0]) | (link.read_reg(REG_TRIGPTR[1]) << 8)) & 0x7FFF
        link.set_pointer(REG_PTR, (self._halt + 1) % RING)
        data = b"".join(link.read_burst(REG_STREAM, BURST) for _ in range(RING // BURST))
        return data[:SAMPLES]

    def _grab(self, timeout_s: float, frame_s: Optional[float] = None, free: bool = False) -> Optional[bytes]:
        """One acquisition: arm it unless it is already running (with the trigger, or free-running for ``free``), wait for the run bit to drop
        (``GetAcquisitionState``), end it and read the ring. None while it is still running after ``timeout_s`` (the scope stays armed, the
        next call keeps waiting). The auto sweep gives up on a trigger that does not come and free-runs instead."""
        link = self._alive()
        if not self._armed:
            self._arm(triggered=not free)
        deadline = time.monotonic() + max(0.0, timeout_s)
        pause = min(0.01, max(0.0005, (self._frame_s() if frame_s is None else frame_s) / 20.0))
        auto = self.settings.trigger.sweep == "auto"
        while link.read_reg(REG_RUN) & 1:                 # the run bit stays set until the acquisition is done
            now = time.monotonic()
            if self._kind == "trig" and auto and now - self._armed_at > self._auto_wait_s:
                self._end_acquisition()
                self._arm(triggered=False)
                continue
            if now >= deadline:
                return None
            time.sleep(pause)
        self._t_done = self.clock.now()
        self._done_kind = self._kind
        self._end_acquisition()
        return self._read_ring(self._done_kind == "trig")

    def acquire(self, timeout_s: float) -> Optional[ScopeFrame]:
        """The next frame: triggered (the hardware edge trigger, ``trigger_index`` where it fired) or, when the auto sweep saw no trigger or
        after ``force()``, free-running. None while nothing is done after ``timeout_s`` (a slow timebase, a trigger that does not come under
        the normal sweep: the scope stays armed and the next call keeps waiting, it is never re-armed)."""
        return self._acquire(timeout_s)

    def _acquire(self, timeout_s: float, free: bool = False) -> Optional[ScopeFrame]:
        s = self.settings
        if s.roll_active:
            time.sleep(min(timeout_s, 0.05))
            return None
        codes = self._grab(timeout_s, free=free)
        if codes is None:
            return None
        triggered = self._done_kind == "trig"
        ti = 0
        if triggered:                                     # sample ``ti`` is the first one past the threshold, as the vendor's trigger pointer says
            ti = max(0, min(SAMPLES - 1, (self._trig - (self._halt + 1)) % RING - TRIG_LATENCY))
        arr = np.frombuffer(codes, dtype=np.uint8).astype(np.float32)
        c = s.channels["CH1"]
        volts = (arr - ADC_ZERO) * (c.range_v / ADC_SPAN)
        rate = BASE_RATE / self._timebase_ratio
        self._seq += 1
        # sample i of the 3072 in the ring is (RING - 1 - i) sample periods older than the newest, which was written just before the run bit dropped
        return ScopeFrame(t_ns=self._t_done - int(round((RING - 1 - ti) * 1e9 / rate)), sample_rate=rate, trigger_index=ti,
                          channels={"CH1": volts}, triggered=triggered, seq=self._seq)

    def roll_read(self) -> Optional[ScopeFrame]:
        time.sleep(0.02)
        return None

    def force(self) -> None:
        """Force a trigger: the running acquisition is replaced by a free-running one, whose frame is not triggered."""
        self._alive()
        self._end_acquisition()
        self._arm(triggered=False)

    # ------------------------------------------------------------------ other device actions
    def autoset(self) -> ScopeSettings:
        if self._link is None:
            raise DeviceProtocolError("autoset needs the scope connected")
        self._end_acquisition()                           # whatever was armed (a trigger that may never come): look at the signal free-running
        frame = self._frame(max(2.0, 3.0 * self._frame_s() + 1.0), free=True)
        d = self.settings.to_dict()
        v = frame.channels["CH1"]
        mid = mid_level(frame, "CH1") or 0.0
        span = float(np.max(v) - np.min(v))
        probe = float(d["channels"]["CH1"].get("probe", 1.0))
        rng = next((r * probe for r in RANGES if span <= 0.8 * r * probe), RANGES[-1] * probe)
        d["channels"]["CH1"].update(enabled=True, range_v=rng, offset=0.5)
        d["trigger"].update(source="CH1", mode="edge", condition="rise", level=mid, sweep="auto")
        d.update(roll="off", peak=False)
        new = ScopeSettings.from_dict(d).normalised()
        self.apply(new)
        return new

    def _frame(self, timeout_s: float, free: bool = False) -> ScopeFrame:
        """The next frame, waiting up to ``timeout_s`` for a slow timebase."""
        end = time.monotonic() + timeout_s
        while True:
            frame = self._acquire(min(0.25, max(0.0, end - time.monotonic())), free=free)
            if frame is not None:
                return frame
            if time.monotonic() >= end:
                raise DeviceProtocolError(f"the USBscope50 delivered no frame within {timeout_s:.1f} s",
                                          hint="Choose a faster timebase.")

    def calibrate(self) -> None:
        """Zero the trace: the vendor does it at every start (``CalibrateOffset``); this is the same idea measured on the real unit.

        The input is grounded inside the scope (reg 0x02 = 0x04, the vendor's GND coupling) and the offset DAC (reg 3 = 1 selects it, reg 4
        takes the byte) is walked until a free-run frame at 50 MSa/s sits on mid-scale (code 128). The unit powers up with the trace railed
        at 0 or 255, the DAC moves it by about 1.6 codes per step between ~96 and ~224, and the grounded trace is the same within about a code
        on all three ranges, so one byte serves them all. It is kept and written by ``apply()``."""
        link = self._alive()
        self._end_acquisition()
        link.flush()
        link.write_reg(REG_CLOCK, link.read_reg(REG_CLOCK) & 0x03)        # ratio 1: a frame is over in 60 us
        self._set_front(FRONT_GND)
        dac = self._dac_zero if self._dac_zero is not None else DAC_START
        best: Tuple[int, Optional[float]] = (dac, None)
        for _ in range(12):
            self._write_dac(dac)
            time.sleep(DAC_SETTLE_S)
            codes = self._grab(CAL_TIMEOUT_S, frame_s=SAMPLES / BASE_RATE, free=True)
            if codes is None:
                self._end_acquisition()
                raise DeviceProtocolError("the USBscope50 does not finish an acquisition",
                                          hint="Close Elan's own software, unplug the scope for a moment and connect it again.")
            err = ADC_ZERO - float(np.mean(np.frombuffer(codes, dtype=np.uint8)[:1000]))
            if best[1] is None or abs(err) < abs(best[1]):
                best = (dac, err)
            if abs(err) <= CAL_TOLERANCE:
                break
            if abs(err) >= ADC_ZERO - 1.0:                                # railed at 0 or 255: the DAC response is unknown, jump
                step = 24 if err > 0 else -24
            else:
                step = int(round(err / DAC_CODES_PER_STEP)) or (1 if err > 0 else -1)
            nxt = max(0, min(255, dac + step))
            if nxt == dac:
                break
            dac = nxt
        self._dac_zero = best[0]
        self._write_dac(best[0])
        self._trig_off = self._calibrate_trigger()                        # (still grounded and zeroed)
        self.apply(self.settings)                                         # the app's front end, rate, trigger and the found DAC bytes again
        self.info = dict(self.info, warning=WARNINGS, zero_dac=str(best[0]), zero_error=f"{best[1]:+.1f} codes")
        if self._trig_off is not None:
            self.info["trigger_offset"] = f"{self._trig_off:g}"

    def _calibrate_trigger(self) -> Optional[float]:
        """The byte of 0 V of the threshold DAC: the byte at which the grounded, flat trace (code 128) flips the "less than" trigger - below it
        nothing fires, from it on every arm fires at once, approached from below. None when no byte flips it. Needs the grounded front end and
        the zeroed trace, as ``calibrate`` has them."""
        link = self._alive()
        link.write_reg(REG_TRIG_TYPE, link.read_reg(REG_TRIG_TYPE) & 0xFC)       # type 0: less than
        keep, self._pre = self._pre, TRIG_PRE_MIN

        def fires(byte: int) -> bool:
            self._write_threshold(byte)
            self._arm(triggered=True)
            deadline = time.monotonic() + TRIG_CAL_WAIT_S
            done = False
            while not done and time.monotonic() < deadline:
                done = not link.read_reg(REG_RUN) & 1
                if not done:
                    time.sleep(0.0005)
            self._end_acquisition()
            return done

        try:
            if fires(0) or not fires(255):
                return None
            lo, hi = 0, 255
            while hi - lo > 1:
                mid = (lo + hi) // 2
                lo, hi = (lo, mid) if fires(mid) else (mid, hi)
            return float(hi)
        finally:
            self._pre = keep

    def _write_dac(self, value: int) -> None:
        """The DAC register interface of the vendor (SetOffset): reg 3 = latch select, reg 4 = data byte."""
        link = self._alive()
        link.write_reg(REG_DAC_SEL, 0x01)
        link.write_reg(REG_DAC_DATA, value & 0xFF)

    def read_flash(self) -> bytes:
        raise DeviceProtocolError("the USBscope50 has no readable flash in the confirmed protocol",
                                  hint="Its calibration lives in the scope's controller (reg 0x0E revision data).")

    def _write_comp(self, on: bool) -> None:
        """The probe-compensation (reference) output, the vendor software's COMP button (``SetCalSource``): reg 0x0A bit 7 switches a 1 kHz square
        wave onto the COMP pad (bench: a Hantek on the pad sees it exactly while the bit is set), leaving the LED bits alone."""
        link = self._alive()
        link.write_reg(REG_LED, (link.read_reg(REG_LED) & 0x7F) | (0x80 if on else 0))

    def set_multi(self, state: str) -> None:
        """The reference (COMP) output: "comp_on" / "comp_off" (the USBscope50 has no MULTI port)."""
        if state not in ("comp_on", "comp_off"):
            raise DeviceProtocolError(f"the USBscope50's reference output is comp_on or comp_off, not {state!r}")
        self._write_comp(state == "comp_on")
