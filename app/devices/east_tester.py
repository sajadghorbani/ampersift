"""East Tester ETP3000A series programmable DC power supplies (ETP3005A: 0-30 V / 0-5 A), SCPI-like commands over RS-232.

The supplies have a DB9 RS-232 port (a USB-RS232 adapter on a PC): 9600 baud, 8 data bits, 1 stop bit, no parity; a command is
text without a frame header or checksum, ended by LF (or CRLF); a reply is one line. Commands used (the manufacturer's "Programmable
DC power supply SCPI communication protocol documentation" and the ETP3000A user manual)::

    *IDN?          identification
    SOUR:VOLT <v>  set the voltage            SOUR:VOLT?   the voltage setpoint
    SOUR:CURR <a>  set the current limit      SOUR:CURR?   the current limit
    READ:ALL?      measured voltage and current together
    READ:SPEV? / READ:SPEI?   the rated voltage / current

``SOUR:M1..M3`` / ``SOUR:APPLY`` (stored settings) and ``*RST`` (factory settings) change what the supply has stored, so they are
not used anywhere. The supplies have no output switch and no output command: the output is live while the supply is powered, so
``set_output`` refuses and ``state()["output"]`` is always True.

The documents give no examples of replies, the units of the numbers, or whether a set command is answered. Replies are therefore
parsed tolerantly: the first numbers in the line are taken (a unit suffix such as ``V`` / ``mA`` is understood, labels and separators
are ignored); a reply that does not contain the numbers asked for, or a value far outside the model's rating, is a
DeviceProtocolError that quotes the raw reply. The link reads and discards anything left in the input buffer before every query, so
an answer to a set command is never taken for the answer to the next query. The manufacturer asks for more than 200 ms between
commands on its other instruments; the same gap is kept here. Not tried on a real supply.
"""
from __future__ import annotations

import math
import re
import time
from typing import Callable, Dict, List, Optional, Tuple

from ..core.errors import DeviceDisconnected, DeviceOpenError, DeviceProtocolError
from ..storage.series_stream import Channel
from .instruments import SimSpeLink, Spe6053
from .scpi_links import SerialException, serial
from .specs import KIND_PSU, NO_OUTPUT_SWITCH, PSU_MODELS, PsuParams

GAP_S = 0.2                          # minimum pause between two commands
REPLY_TIMEOUT_S = 2.0
RATING_TOLERANCE = 0.05              # a reported rating this far from the model's limit is flagged
PLAUSIBLE_FACTOR = 2.0               # a reading above this multiple of the rating is not taken for a measurement
IDENTITY_WORDS = ("ETP", "EAST", "ZHONGCHUANG")
NUMBER_RE = re.compile(r"(?<![A-Za-z0-9_.])([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)(?:\s*(m)?[VAWvaw](?![A-Za-z]))?")
CABLE_HINT = "Check the cable (RS-232 DB9: a USB-RS232 adapter), 9600 baud, and that the supply is switched on"


def parse_numbers(reply: str, count: int, what: str) -> List[float]:
    """The first ``count`` numbers of a reply line in volts / amperes / watts: ``12.34,1.234``, ``12.34V,1.234A``,
    ``12340mV 1234mA`` and ``V=12.34 I=1.234`` all work. Fewer numbers than asked is a DeviceProtocolError quoting the reply."""
    out: List[float] = []
    for m in NUMBER_RE.finditer(reply):
        v = float(m.group(1))
        out.append(v * 1e-3 if m.group(2) else v)
        if len(out) == count:
            return out
    raise DeviceProtocolError(f"Unexpected reply to {what}: {reply!r} (expected {count} number{'s' if count > 1 else ''})",
                              hint="The reply format of this supply is not what the driver expects; note the reply above "
                                   "(tools/hw_instruments.py --etp COMx --show-frames prints every command and reply).")


# ================================================================================================= link
class EtpLink:
    """The supply's serial line: ``\\n`` terminated commands, one reply line per query, at least ``GAP_S`` between commands."""

    def __init__(self, port: str, baudrate: int = 9600) -> None:
        self.port, self.baudrate = port, int(baudrate)
        self.ser = None
        self._last = 0.0
        self.trace: Optional[Callable[[str, str], None]] = None      # called with ("tx" | "rx", text) for every command / reply

    def open(self) -> None:
        if serial is None:
            raise DeviceOpenError("pyserial is not installed", hint="pip install pyserial")
        if not self.port:
            raise DeviceOpenError("No serial port is set", hint="Choose the power supply's COM port in its settings.")
        try:
            self.ser = serial.Serial(port=self.port, baudrate=self.baudrate, bytesize=8, parity="N", stopbits=1,
                                     timeout=0.1, write_timeout=1.0)
        except (SerialException, OSError, ValueError) as exc:
            raise DeviceOpenError(f"Cannot open {self.port}: {exc}",
                                  hint="The port may be used by another program, or the adapter is unplugged.")

    def _send(self, cmd: str, clear: bool) -> None:
        wait = self._last + GAP_S - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        try:
            if clear:
                self.ser.reset_input_buffer()
            self.ser.write(cmd.encode("ascii") + b"\n")
        except (SerialException, OSError, AttributeError, TypeError) as exc:
            raise DeviceDisconnected(f"Serial write failed: {exc}", hint="The adapter was unplugged or the supply switched off.")
        self._last = time.monotonic()
        if self.trace:
            self.trace("tx", cmd + "\n")

    def write(self, cmd: str) -> None:
        """Send a command that is not queried; an answer to it (if the supply sends one) is discarded by the next query."""
        self._send(cmd, clear=False)

    def query(self, cmd: str) -> str:
        self._send(cmd, clear=True)
        data, end = b"", time.monotonic() + REPLY_TIMEOUT_S
        try:
            while time.monotonic() < end and not data.endswith(b"\n"):
                data += self.ser.read(256)
        except (SerialException, OSError, AttributeError, TypeError) as exc:
            raise DeviceDisconnected(f"Serial read failed: {exc}", hint="The adapter was unplugged or the supply switched off.")
        self._last = time.monotonic()
        reply = data.decode("latin-1")
        if self.trace:
            self.trace("rx", reply)
        text = reply.strip()
        if not data.endswith(b"\n") or not text:
            raise DeviceProtocolError(f"No answer to {cmd!r} within {REPLY_TIMEOUT_S:.0f} s" +
                                      (f" (received {reply!r})" if data else ""), hint=CABLE_HINT)
        return text

    def close(self) -> None:
        ser, self.ser = self.ser, None
        if ser is not None:
            try:
                ser.close()
            except Exception:
                pass


# ================================================================================================= driver
class EtpSupply:
    """An ETP3000A-series supply: the interface of ``Spe6053`` / ``Kd3005p`` (channels V, I, P, Vset) without an output switch."""

    kind = KIND_PSU
    CHANNELS = Spe6053.CHANNELS
    SETPOINT_EVERY = 3                    # measurement cycles between two reads of the setpoints

    def __init__(self, link, params: PsuParams) -> None:
        self.link, self.params = link, params
        model = PSU_MODELS.get(params.model, PSU_MODELS["etp3005a"])
        self.max_v, self.max_a = model["max_v"], model["max_a"]
        self.info: Dict[str, str] = {}
        self.vset = math.nan
        self.iset = math.nan
        self._cycle = 0

    def channels(self) -> List[Channel]:
        return [Channel(c.name, c.unit) for c in self.CHANNELS]

    # ------------------------------------------------------------------ reading
    def _number(self, command: str, limit: float) -> float:
        """One value (V or A) from a query; a value beyond ``PLAUSIBLE_FACTOR`` times the rating is refused."""
        reply = self.link.query(command)
        (v,) = parse_numbers(reply, 1, command)
        if abs(v) > PLAUSIBLE_FACTOR * limit + 1e-9:
            raise DeviceProtocolError(f"Implausible reply to {command}: {reply!r} (rating {limit:g})",
                                      hint="The supply may report in other units than volts / amperes; note the reply above.")
        return v

    def open(self) -> None:
        """Identify and read the settings. Nothing is written: connecting never changes the supply."""
        self.link.open()
        try:
            idn = self.link.query("*IDN?").strip()
            if not idn:
                raise DeviceProtocolError(f"{self.params.port} did not answer *IDN?", hint=CABLE_HINT)
            self.info = {"device": idn}
            if not any(w in idn.upper() for w in IDENTITY_WORDS):
                self.info["note"] = "the answer does not look like an East Tester ETP supply"
            self._read_setpoints()
            self._read_rating()
        except Exception:
            self.link.close()
            raise

    def close(self) -> None:
        self.link.close()

    def _read_setpoints(self) -> None:
        self.vset = self._number("SOUR:VOLT?", self.max_v)
        self.iset = self._number("SOUR:CURR?", self.max_a)

    def _read_rating(self) -> None:
        """Compare the rated voltage / current the supply reports with the model's limits (informational: a rating that cannot be
        read is noted, not an error)."""
        found, problems = {}, []
        for key, command, limit, unit in (("V", "READ:SPEV?", self.max_v, "V"), ("A", "READ:SPEI?", self.max_a, "A")):
            try:
                (value,) = parse_numbers(self.link.query(command), 1, command)
            except DeviceProtocolError as exc:
                problems.append(f"{command}: {exc}")
                continue
            found[key] = value
            if abs(value - limit) > RATING_TOLERANCE * limit:
                problems.append(f"the supply reports a rating of {value:g} {unit}, the model {self.params.model.upper()} has {limit:g} {unit}")
        if found:
            self.info["rating"] = " / ".join(f"{found[k]:g} {k}" for k in ("V", "A") if k in found)
        if problems:
            self.info["warning"] = "; ".join(problems)

    def read(self) -> Tuple[float, ...]:
        reply = self.link.query("READ:ALL?")
        v, i = parse_numbers(reply, 2, "READ:ALL?")
        if abs(v) > PLAUSIBLE_FACTOR * self.max_v or abs(i) > PLAUSIBLE_FACTOR * self.max_a:
            raise DeviceProtocolError(f"Implausible reply to READ:ALL?: {reply!r} (rating {self.max_v:g} V / {self.max_a:g} A)",
                                      hint="The supply may report in other units than volts / amperes; note the reply above.")
        self._cycle += 1
        if self._cycle % self.SETPOINT_EVERY == 1:
            self._read_setpoints()
        return (v, i, v * i, self.vset)

    # ------------------------------------------------------------------ control (user actions only)
    def set_voltage(self, volts: float) -> float:
        if not 0.0 <= volts <= self.max_v:
            raise DeviceProtocolError(f"{volts:g} V is outside 0-{self.max_v:g} V")
        self.link.write(f"SOUR:VOLT {volts:.2f}")
        self.vset = round(volts, 2)
        return self.vset

    def set_current(self, amps: float) -> float:
        if not 0.0 <= amps <= self.max_a:
            raise DeviceProtocolError(f"{amps:g} A is outside 0-{self.max_a:g} A")
        self.link.write(f"SOUR:CURR {amps:.3f}")
        self.iset = round(amps, 3)
        return self.iset

    def set_output(self, on: bool) -> bool:
        raise DeviceProtocolError(NO_OUTPUT_SWITCH)

    def state(self) -> Dict[str, object]:
        return {"vset": self.vset, "iset": self.iset, "output": True}


# ================================================================================================= simulated link
class SimEtpLink(SimSpeLink):
    """An ETP supply driving a resistive load (the physics of the simulated SPE, the ETP command set). The output is always on.

    ``layout`` selects how measurements and settings are written: ``"plain"`` (``12.34,1.234`` / ``12.34``) or ``"units"``
    (``12.34V,1.234A`` / ``12.34V``). Set commands are not answered. ``rating`` is what ``READ:SPEV?`` / ``READ:SPEI?`` report."""

    def __init__(self, seed: int = 1, load_ohm: float = 10.0, model: str = "etp3005a", layout: str = "plain") -> None:
        super().__init__(seed, load_ohm)
        m = PSU_MODELS[model]
        self.model, self.layout = model, layout
        self.max_v, self.max_a = m["max_v"], m["max_a"]
        self.rating = (self.max_v, self.max_a)
        self.out = True
        self.vset, self.iset = min(5.0, self.max_v), min(1.0, self.max_a)
        self.commands: List[str] = []             # every command received (tests)
        self.trace: Optional[Callable[[str, str], None]] = None      # like EtpLink.trace

    def _fmt(self, value: float, unit: str, digits: int) -> str:
        return f"{value:.{digits}f}" + (unit if self.layout == "units" else "")

    def _exec(self, cmd: str) -> Optional[str]:
        self.commands.append(cmd)
        if self.trace:
            self.trace("tx", cmd + "\n")
        reply = self._reply(cmd.upper())
        if self.trace and reply is not None:
            self.trace("rx", reply + "\r\n")
        return reply

    def _reply(self, c: str) -> Optional[str]:
        if c == "*IDN?":
            return f"EAST TESTER,{self.model.upper()},SIM00005,V1.0"
        if c.startswith("SOUR:VOLT "):
            self.vset = max(0.0, min(self.max_v, float(c[10:])))
            return None
        if c.startswith("SOUR:CURR "):
            self.iset = max(0.0, min(self.max_a, float(c[10:])))
            return None
        if c == "SOUR:VOLT?":
            return self._fmt(self.vset, "V", 2)
        if c == "SOUR:CURR?":
            return self._fmt(self.iset, "A", 3)
        if c == "READ:SPEV?":
            return self._fmt(self.rating[0], "V", 2)
        if c == "READ:SPEI?":
            return self._fmt(self.rating[1], "A", 3)
        if c in ("READ:ALL?", "READ:REV?", "READ:REI?", "READ:REP?"):
            time.sleep(0.02)
            self._advance()
            v = max(0.0, self._v + self.rng.gauss(0, 0.002))
            i = max(0.0, v / self.load)
            if c == "READ:ALL?":
                return self._fmt(v, "V", 2) + "," + self._fmt(i, "A", 3)
            return {"READ:REV?": self._fmt(v, "V", 2), "READ:REI?": self._fmt(i, "A", 3), "READ:REP?": self._fmt(v * i, "W", 2)}[c]
        return None
