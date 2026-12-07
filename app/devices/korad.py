"""Korad KD3005P (KA3005P family) programmable power supply, 0-30 V / 0-5 A, on its USB serial port.

The KA series protocol is ASCII without line terminators: a command is sent as it is, a reply is whatever the supply sends back
within a few tens of milliseconds, and the supply needs a pause of about 50 ms between commands:
``*IDN?``, ``VSET1:12.00``, ``ISET1:1.000``, ``VSET1?``, ``ISET1?``, ``VOUT1?``, ``IOUT1?``, ``OUT1`` / ``OUT0``, ``STATUS?`` (one
byte; bit 6 = output on, bit 0 = constant-voltage mode). Baud rate 9600 8N1 on the units reported in the community's
"Korad KA3005P I/O commands" notes and the KA-series remote syntax document that Korad's KD3000/6000P manual refers to. Not tried
on a real KD3005P here.
"""
from __future__ import annotations

import time
from typing import Dict, Tuple

from ..core.errors import DeviceDisconnected, DeviceOpenError, DeviceProtocolError
from ..storage.series_stream import Channel
from .instruments import SimSpeLink, Spe6053
from .scpi_links import SerialException, parse_number, serial
from .specs import KIND_PSU, PSU_MODELS, PsuParams

GAP_S = 0.06                       # pause after every command
QUIET_S = 0.04                     # a reply is complete when nothing arrived for this long
REPLY_TIMEOUT_S = 0.7


class KoradLink:
    """The KA-series wire protocol: commands without terminator, replies without terminator."""

    def __init__(self, port: str, baudrate: int = 9600) -> None:
        self.port, self.baudrate = port, int(baudrate)
        self.ser = None

    def open(self) -> None:
        if serial is None:
            raise DeviceOpenError("pyserial is not installed", hint="pip install pyserial")
        if not self.port:
            raise DeviceOpenError("No serial port is set", hint="Choose the power supply's COM port in its settings.")
        try:
            self.ser = serial.Serial(port=self.port, baudrate=self.baudrate, bytesize=8, parity="N", stopbits=1,
                                     timeout=0.05, write_timeout=1.0)
        except (SerialException, OSError, ValueError) as exc:
            raise DeviceOpenError(f"Cannot open {self.port}: {exc}",
                                  hint="The port may be used by another program, or the supply is unplugged or switched off.")

    def write(self, cmd: str) -> None:
        try:
            self.ser.write(cmd.encode("ascii"))
        except (SerialException, OSError, AttributeError, TypeError) as exc:
            raise DeviceDisconnected(f"Serial write failed: {exc}", hint="The supply was unplugged or switched off.")
        time.sleep(GAP_S)

    def query(self, cmd: str) -> str:
        try:
            self.ser.reset_input_buffer()
            self.write(cmd)
            data, last = b"", time.monotonic()
            end = last + REPLY_TIMEOUT_S
            while time.monotonic() < end:
                chunk = self.ser.read(64)
                now = time.monotonic()
                if chunk:
                    data += chunk
                    last = now
                elif data and now - last > QUIET_S:
                    break
        except (SerialException, OSError, AttributeError, TypeError) as exc:
            raise DeviceDisconnected(f"Serial read failed: {exc}", hint="The supply was unplugged or switched off.")
        if not data:
            raise DeviceProtocolError(f"No answer to {cmd!r}",
                                      hint="Check the cable and the baud rate (usually 9600); some firmware does not answer *IDN?.")
        return data.decode("latin-1")

    def close(self) -> None:
        ser, self.ser = self.ser, None
        if ser is not None:
            try:
                ser.close()
            except Exception:
                pass


class Kd3005p:
    kind = KIND_PSU
    CHANNELS = Spe6053.CHANNELS
    SETPOINT_EVERY = 3

    def __init__(self, link, params: PsuParams) -> None:
        self.link, self.params = link, params
        self.max_v, self.max_a = PSU_MODELS["kd3005p"]["max_v"], PSU_MODELS["kd3005p"]["max_a"]
        self.info: Dict[str, str] = {}
        self.vset = float("nan")
        self.iset = float("nan")
        self.output = False
        self._cycle = 0

    def channels(self):
        return [Channel(c.name, c.unit) for c in self.CHANNELS]

    def open(self) -> None:
        """Identify and read the state. Nothing is written: connecting never changes the output."""
        self.link.open()
        try:
            idn = self.link.query("*IDN?").strip()
            if not any(k in idn.upper() for k in ("KORAD", "KD3", "KA3", "RND")):
                raise DeviceProtocolError(f"{self.params.port} answered {idn!r}, which is not a Korad power supply",
                                          hint="Choose the COM port of the power supply (not another device's port).")
            self.info = {"device": idn.split(" SN:")[0], "serial": idn.split("SN:")[1].strip() if "SN:" in idn else ""}
            self._read_setpoints()
        except Exception:
            self.link.close()
            raise

    def close(self) -> None:
        self.link.close()

    def _read_setpoints(self) -> None:
        self.vset = parse_number(self.link.query("VSET1?"))
        self.iset = parse_number(self.link.query("ISET1?"))
        status = self.link.query("STATUS?")
        self.output = bool(ord(status[0]) & 0x40) if status else False

    def read(self) -> Tuple[float, ...]:
        v = parse_number(self.link.query("VOUT1?"))
        i = parse_number(self.link.query("IOUT1?"))
        self._cycle += 1
        if self._cycle % self.SETPOINT_EVERY == 1:
            self._read_setpoints()
        return (v, i, v * i if v == v and i == i else float("nan"), self.vset)

    # ------------------------------------------------------------------ control (user actions only)
    def set_voltage(self, volts: float) -> float:
        if not 0.0 <= volts <= self.max_v:
            raise DeviceProtocolError(f"{volts:g} V is outside 0-{self.max_v:g} V")
        self.link.write(f"VSET1:{volts:.2f}")
        self.vset = round(volts, 2)
        return self.vset

    def set_current(self, amps: float) -> float:
        if not 0.0 <= amps <= self.max_a:
            raise DeviceProtocolError(f"{amps:g} A is outside 0-{self.max_a:g} A")
        self.link.write(f"ISET1:{amps:.3f}")
        self.iset = round(amps, 3)
        return self.iset

    def set_output(self, on: bool) -> bool:
        self.link.write("OUT1" if on else "OUT0")
        self.output = bool(on)
        return self.output

    def state(self) -> Dict[str, object]:
        return {"vset": self.vset, "iset": self.iset, "output": self.output}


class SimKoradLink(SimSpeLink):
    """A KD3005P driving a resistive load (the physics of the simulated SPE, the KA command set)."""

    def __init__(self, seed: int = 1, load_ohm: float = 10.0) -> None:
        super().__init__(seed, load_ohm)
        self.vset, self.iset = 5.0, 1.0

    def _exec(self, cmd: str):
        c = cmd.upper()
        if c == "*IDN?":
            return "KORAD KD3005P V6.8 SN:SIM00003"
        if c.startswith("VSET1:"):
            self.vset = max(0.0, min(30.0, float(c[6:])))
            return None
        if c.startswith("ISET1:"):
            self.iset = max(0.0, min(5.0, float(c[6:])))
            return None
        if c in ("OUT1", "OUT0"):
            self.out = c == "OUT1"
            return None
        if c == "VSET1?":
            return f"{self.vset:.2f}"
        if c == "ISET1?":
            return f"{self.iset:.3f}"
        if c == "STATUS?":
            return chr((0x40 if self.out else 0) | 0x01)
        if c in ("VOUT1?", "IOUT1?"):
            time.sleep(0.02)
            self._advance()
            v = max(0.0, self._v + self.rng.gauss(0, 0.002) * (1 if self.out else 0))
            return f"{v:.2f}" if c == "VOUT1?" else f"{max(0.0, v / self.load):.3f}"
        return None
