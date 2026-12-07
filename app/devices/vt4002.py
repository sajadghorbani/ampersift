"""Vötsch VT 4002 climate chamber (ASCII protocol over RS-232).

The chamber is a slave: it answers only a request, one reply per frame. A frame is ``$`` + the 2-digit chamber address + a command
letter + fields, ended by one ``<CR>``; a reply ends with ``<CR>`` as well. Serial 9600 baud, 8 data bits, 1 stop bit, no parity
(the controller's default, changeable on the chamber). Commands used (Vötsch "Operating instructions VT 4002, VT 4004, VT 7004",
Appendix A "ASCII protocol"):

    $00I<CR>  read     -> ``<nominal> <actual>`` pairs (temperature, Pt100 1-4, ...; numbers like ``0010.0`` / ``-005.2``),
                          then a block of digital bits (``0101010101010100`` in the manual; bit 1 start, bit 2 AL-ERROR input,
                          bit 3 Temper)
    $00E <nominal 0> ... <nominal n-1> <digital block><CR>   write -> ``0`` when accepted; one nominal per analog pair (the
                          unused ones ``0000.0``), then the digital outputs; input bits are not writable; setting a nominal
                          value needs the output of the same name (Temper, bit 3) on
    $00F<CR>  read the active error (``<number> <text>``);  $00Q<CR>  quit it

The replies of real chambers differ in length with their configuration (the manual's example has 5 analog pairs and 16 bits, the
VTSimple driver sees 7 pairs and 32 bits on a VT 4002), so a reply is parsed generically: whitespace separated tokens, the last
one of 0 / 1 characters (at least 16) is the digital block, the others are numbers in pairs. Sources: the manual above and the
community drivers Embida/pyVT4002 and t2ft/VTSimple (the latter written against a real VT 4002). Not tried on a real chamber here.

Safety: opening and polling only read. A setpoint write keeps the start bit as it was read; only ``set_run(True)`` sets it.
Errors are never quit automatically.
"""
from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from ..core.errors import DeviceDisconnected, DeviceOpenError, DeviceProtocolError
from ..storage.series_stream import Channel
from .scpi_links import SerialException, SimLink, serial
from .specs import KIND_CHAMBER, ChamberParams

GAP_S = 0.1                        # minimum pause between two frames
REPLY_TIMEOUT_S = 2.0
BIT_START, BIT_ALARM, BIT_TEMPER = 1, 2, 3
INPUT_BITS = (2, 8, 9, 10)         # digital inputs (AL-ERROR, free in 1-3): not writable
ERROR_REFRESH_EVERY = 15           # polls between two reads of the error text while the alarm bit stays set
_BITS_RE = re.compile(r"^[01]{16,}$")


# ================================================================================================= frames
def frame(address: int, command: str) -> str:
    """The text sent for ``command`` (``"I"``, ``"E 0025.0 ..."``): ``$`` + address + command + ``<CR>``."""
    return f"${int(address):02d}{command}\r"


def fmt_temp(value: float) -> str:
    """A temperature as the chamber writes it: 6 characters, one decimal (``0025.0``, ``-005.2``)."""
    return f"{round(float(value), 1) + 0.0:06.1f}"


@dataclass
class ChamberReading:
    """One parsed reply to ``I``: analog (nominal, actual) pairs and the digital bits (as a string of 0 / 1)."""
    raw: str
    pairs: List[Tuple[float, float]] = field(default_factory=list)
    bits: str = ""

    @property
    def nominal(self) -> float:
        return self.pairs[0][0]

    @property
    def actual(self) -> float:
        return self.pairs[0][1]

    def bit(self, i: int) -> bool:
        return i < len(self.bits) and self.bits[i] == "1"

    @property
    def running(self) -> bool:
        return self.bit(BIT_START)

    @property
    def alarm(self) -> bool:
        return self.bit(BIT_ALARM)


def parse_reading(reply: str) -> ChamberReading:
    """Parse the reply to ``$00I``; anything that does not fit is a DeviceProtocolError carrying the raw reply."""
    text = reply.strip()
    tokens = text.split()
    hint = "Check the baud rate, the chamber address and that the port is the chamber's RS-232 (not another device)."
    if len(tokens) < 3 or not _BITS_RE.match(tokens[-1]):
        raise DeviceProtocolError(f"Unexpected answer from the chamber: {text!r}", hint=hint)
    try:
        numbers = [float(t) for t in tokens[:-1]]
    except ValueError:
        raise DeviceProtocolError(f"Unexpected answer from the chamber: {text!r}", hint=hint)
    if len(numbers) % 2 or not all(math.isfinite(v) for v in numbers):
        raise DeviceProtocolError(f"Unexpected answer from the chamber (the analog values are not pairs): {text!r}", hint=hint)
    pairs = [(numbers[i], numbers[i + 1]) for i in range(0, len(numbers), 2)]
    return ChamberReading(text, pairs, tokens[-1])


def write_command(reading: ChamberReading, setpoint: Optional[float] = None, run: Optional[bool] = None) -> str:
    """The ``E`` command (without address and ``<CR>``) built from the last reading: as many nominals as the chamber reported
    (the first is ``setpoint``, or the nominal as read; the others ``0000.0``), then the digital block as read with the input
    bits zeroed, Temper (bit 3) on and the start bit as read unless ``run`` says otherwise."""
    nominals = [fmt_temp(reading.nominal if setpoint is None else setpoint)] + [fmt_temp(0.0)] * (len(reading.pairs) - 1)
    bits = list(reading.bits)
    for i in INPUT_BITS:
        if i < len(bits):
            bits[i] = "0"
    bits[BIT_TEMPER] = "1"
    if run is not None:
        bits[BIT_START] = "1" if run else "0"
    return "E " + " ".join(nominals) + " " + "".join(bits)


# ================================================================================================= link
class Vt4002Link:
    """The chamber's serial line: one frame out, one ``<CR>`` terminated reply in, at least ``GAP_S`` between frames."""

    def __init__(self, port: str, baudrate: int = 9600, address: int = 0) -> None:
        self.port, self.baudrate, self.address = port, int(baudrate), int(address)
        self.ser = None
        self._last = 0.0
        self.trace: Optional[Callable[[str, str], None]] = None      # called with ("tx" | "rx", text) for every frame

    def open(self) -> None:
        if serial is None:
            raise DeviceOpenError("pyserial is not installed", hint="pip install pyserial")
        if not self.port:
            raise DeviceOpenError("No serial port is set", hint="Choose the chamber's COM port in its settings.")
        if not 0 <= self.address <= 99:
            raise DeviceOpenError(f"The chamber address {self.address} is not between 00 and 99")
        try:
            self.ser = serial.Serial(port=self.port, baudrate=self.baudrate, bytesize=8, parity="N", stopbits=1,
                                     timeout=0.1, write_timeout=1.0)
        except (SerialException, OSError, ValueError) as exc:
            raise DeviceOpenError(f"Cannot open {self.port}: {exc}",
                                  hint="The port may be used by another program, or the cable is unplugged.")

    def query(self, command: str) -> str:
        wait = self._last + GAP_S - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        text = frame(self.address, command)
        try:
            self.ser.reset_input_buffer()
            self.ser.write(text.encode("ascii"))
        except (SerialException, OSError, AttributeError, TypeError) as exc:
            raise DeviceDisconnected(f"Serial write failed: {exc}", hint="The cable was unplugged or the chamber switched off.")
        if self.trace:
            self.trace("tx", text)
        data, end = b"", time.monotonic() + REPLY_TIMEOUT_S
        try:
            while time.monotonic() < end and not data.endswith(b"\r"):
                data += self.ser.read(256)
        except (SerialException, OSError, AttributeError, TypeError) as exc:
            raise DeviceDisconnected(f"Serial read failed: {exc}", hint="The cable was unplugged or the chamber switched off.")
        self._last = time.monotonic()
        reply = data.decode("latin-1")
        if self.trace:
            self.trace("rx", reply)
        if not data.endswith(b"\r"):
            raise DeviceProtocolError(f"No complete answer to {text.strip()!r} within {REPLY_TIMEOUT_S:.0f} s" +
                                      (f" (received {reply!r})" if data else ""),
                                      hint="Check the cable, the baud rate and the chamber address (00 unless changed).")
        return reply.strip()

    def close(self) -> None:
        ser, self.ser = self.ser, None
        if ser is not None:
            try:
                ser.close()
            except Exception:
                pass


# ================================================================================================= driver
class Vt4002:
    kind = KIND_CHAMBER
    CHANNELS = [Channel("T", "°C"), Channel("Tset", "°C")]

    def __init__(self, link, params: ChamberParams) -> None:
        self.link, self.params = link, params
        self.info: Dict[str, str] = {}
        self.reading: Optional[ChamberReading] = None         # the last reply to ``I``
        self.error_text = ""
        self._polls = 0

    def channels(self) -> List[Channel]:
        return [Channel(c.name, c.unit) for c in self.CHANNELS]

    def open(self) -> None:
        """Read the chamber once and describe it. Nothing is written: connecting never starts or changes the chamber."""
        self.link.open()
        try:
            r = self._poll()
            self.info = {"device": self.params.label, "address": f"{self.params.address:02d}",
                         "layout": f"{len(r.pairs)} analog values, {len(r.bits)} digital bits"}
            if r.alarm and self.error_text:
                self.info["warning"] = self.error_text
        except Exception:
            self.link.close()
            raise

    def close(self) -> None:
        self.link.close()

    def _poll(self) -> ChamberReading:
        self.reading = r = parse_reading(self.link.query("I"))
        self._polls += 1
        if not r.alarm:
            self.error_text = ""
        elif not self.error_text or self._polls % ERROR_REFRESH_EVERY == 0:
            try:
                self.read_error()
            except DeviceProtocolError:
                self.error_text = self.error_text or "alarm (the error text could not be read)"
            self.error_text = self.error_text or "alarm (the chamber reports no error text)"
        return r

    def read(self) -> Tuple[float, float]:
        """(actual, nominal) temperature in °C."""
        r = self._poll()
        return (r.actual, r.nominal)

    # ------------------------------------------------------------------ control (user actions only)
    def _write(self, setpoint: Optional[float], run: Optional[bool]) -> None:
        """One ``E`` frame built from a fresh reading (the last one before the write)."""
        r = self._poll()
        lo, hi = self.params.limits()
        if setpoint is not None:
            if not math.isfinite(setpoint) or not lo <= setpoint <= hi:
                raise DeviceProtocolError(f"{setpoint:g} °C is outside the allowed range {lo:g} to {hi:g} °C",
                                          hint="The limits are set in the chamber's settings in this application.")
        elif run and not lo <= r.nominal <= hi:
            raise DeviceProtocolError(f"The chamber's setpoint {r.nominal:g} °C is outside the allowed range {lo:g} to {hi:g} °C",
                                      hint="Set a setpoint inside the range first.")
        reply = self.link.query(write_command(r, None if setpoint is None else round(setpoint, 1), run))
        if reply != "0":
            raise DeviceProtocolError(f"The chamber answered {reply!r} to the write (expected 0)",
                                      hint="The chamber's frame layout may differ from the one this application builds.")
        self._poll()

    def set_setpoint(self, c: float) -> float:
        """Write the setpoint; the chamber's start bit stays as it is. Returns the setpoint as written (0.1 °C steps)."""
        self._write(float(c), None)
        return round(float(c), 1)

    def set_run(self, on: bool) -> bool:
        """Start (``True``) or stop the chamber with the setpoint it already has. The only call that sets the start bit."""
        self._write(None, bool(on))
        return bool(on)

    def apply(self, setpoint: Optional[float] = None, run: Optional[bool] = None) -> Dict[str, object]:
        """Setpoint and / or start bit in one frame; returns ``state()``."""
        if setpoint is None and run is None:
            raise DeviceProtocolError("Nothing to set")
        self._write(None if setpoint is None else float(setpoint), run)
        return self.state()

    def read_error(self) -> Tuple[str, str]:
        """(error number, text) of the active error (``F``); read only."""
        reply = self.link.query("F").strip()
        no, _, text = reply.partition(" ")
        self.error_text = (f"error {no}: {text.strip()}" if text.strip() else f"error {no}") if reply else ""
        return no, text.strip()

    def quit_error(self) -> str:
        """Quit the active error (``Q``); only ever called by a user action. Returns the chamber's error counter."""
        counter = self.link.query("Q").strip()
        self._poll()
        return counter

    def state(self) -> Dict[str, object]:
        r = self.reading
        if r is None:
            return {"setpoint": math.nan, "actual": math.nan, "running": False, "error": False, "error_text": ""}
        return {"setpoint": r.nominal, "actual": r.actual, "running": r.running, "error": r.alarm,
                "error_text": self.error_text if r.alarm else ""}


# ================================================================================================= simulated chamber
class SimVt4002Link(SimLink):
    """A chamber that answers ``I``, ``E``, ``F`` and ``Q`` in the real frame format. First-order thermal model: while running the
    temperature approaches the setpoint at no more than ``rate_k_min`` K/min, otherwise it drifts to ``ambient``.

    ``variant`` "16" answers like the manual's example (5 analog pairs, 16 bits), "130" like the VTSimple driver's chamber
    (7 pairs, 32 bits). ``time_scale`` speeds the thermal model up; ``inject_error`` raises the alarm bit."""

    def __init__(self, seed: int = 1, address: int = 0, variant: str = "16", time_scale: float = 1.0, ambient: float = 22.0,
                 rate_k_min: float = 3.0, tau_s: float = 120.0, clock: Callable[[], float] = time.monotonic) -> None:
        super().__init__(seed)
        self.address, self.variant = int(address), variant
        self.n_pairs, self.n_bits = (7, 32) if variant == "130" else (5, 16)
        self.time_scale, self.ambient, self.rate_k_min, self.tau_s = float(time_scale), float(ambient), float(rate_k_min), float(tau_s)
        self.clock = clock
        self.setpoint, self.temp, self.running, self.temper_on = 25.0, float(ambient), False, True
        self.error: Optional[Tuple[int, str]] = None
        self.quit_enabled = True
        self.writes: List[str] = []                          # every E command received
        self.trace: Optional[Callable[[str, str], None]] = None
        self._t_last = clock()

    def inject_error(self, number: int = 1, text: str = "temp.limit.test space / fan") -> None:
        self.error = (number, text)

    def _advance(self) -> None:
        now = self.clock()
        dt = (now - self._t_last) * self.time_scale
        self._t_last = now
        target = self.setpoint if self.running else self.ambient
        tau = self.tau_s if self.running else 5 * self.tau_s
        step = (target - self.temp) * (1.0 - math.exp(-dt / tau))
        limit = self.rate_k_min * dt / 60.0 if self.running else math.inf
        self.temp += max(-limit, min(limit, step))

    def query(self, cmd: str) -> str:
        text = frame(self.address, cmd.strip())
        if self.trace:
            self.trace("tx", text)
        reply = super().query(cmd)
        if self.trace:
            self.trace("rx", reply + "\r")
        return reply

    def _exec(self, cmd: str) -> Optional[str]:
        c = cmd.strip()
        if c == "I":
            self._advance()
            actual = fmt_temp(self.temp)
            pairs = [(fmt_temp(self.setpoint), actual)] + [(fmt_temp(0.0), actual)] * (self.n_pairs - 1)
            bits = ["0"] * self.n_bits
            bits[BIT_START] = "1" if self.running else "0"
            bits[BIT_ALARM] = "1" if self.error else "0"
            bits[BIT_TEMPER] = "1" if self.temper_on else "0"
            return " ".join(f"{n} {a}" for n, a in pairs) + " " + "".join(bits)
        if c.startswith("E"):
            self.writes.append(c)
            tokens = c[1:].split()
            if len(tokens) != self.n_pairs + 1 or len(tokens[-1]) != self.n_bits or any(len(t) != 6 for t in tokens[:-1]):
                return "1"
            self._advance()
            bits = tokens[-1]
            if bits[BIT_TEMPER] == "1":
                self.setpoint = float(tokens[0])
            self.running = bits[BIT_START] == "1"
            return "0"
        if c == "F":
            return f"{self.error[0]:02d} {self.error[1]}" if self.error else ""
        if c == "Q":
            if self.error and self.quit_enabled:
                self.error = None
            return "1" if self.error else "0"
        return None
