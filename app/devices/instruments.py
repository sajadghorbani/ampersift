"""Bench instruments with SCPI over a USB serial port: the OWON XDM1041 multimeter and the OWON SPE6053 power supply; the factory
for every instrument driver (Keithley DMM6500 in keithley.py, Korad KD3005P in korad.py, East Tester ETP in east_tester.py, Mini-Circuits RC4DAT in attenuator.py, Vötsch VT 4002 in vt4002.py).

A *link* (scpi_links.py) carries text lines (``write`` / ``query``); a *driver* turns instrument commands into readings. The same
drivers run on a real link and on simulated links (``SimXdmLink`` / ``SimSpeLink`` ...) that answer the way the instruments do, so
the parsing and the command sequences are exercised without hardware.

Only the worker thread of a source talks to its driver.

Protocol sources (neither instrument has been tested on this project's hardware):

* XDM1041 - OWON "XDM1041 & XDM2041 Digital Multimeter Programming Manual": ``*IDN?``, ``CONFigure[:SCALar]...``, ``FUNCtion?``,
  ``RATE``, ``MEAS1?`` (a number in scientific notation). USB serial 115200 8N1, lines end with ``\\n``.
* SPE6053 - the command set (``VOLT``, ``CURR``, ``OUTP``, ``MEAS:ALL?`` ...) is the one reported working on the same-family
  SPE6103 at 115200 8N1; OWON's SP / SPE programming manual describes the family.
"""
from __future__ import annotations

import math
import time
from typing import Dict, List, Optional, Tuple

from ..core.errors import DeviceOpenError, DeviceProtocolError
from ..storage.series_stream import Channel
from .scpi_links import HttpLink, SerialScpi, SimLink, TcpScpi, VisaScpi, parse_bool, parse_number
from .specs import (KIND_ATT, KIND_AWG, KIND_CHAMBER, KIND_LUXPROBE, KIND_METER, KIND_PSU, PSU_MAX_A, PSU_MAX_V, MeterParams, PsuParams, SourceSpec, att_model)

_number, _onoff = parse_number, parse_bool

# the transports (serial / TCP / VISA / HTTP links, parsing helpers, the simulated link base) are in scpi_links.py


# ================================================================================================= multimeter
# key -> (CONFigure command, unit, short name, has a range argument)
XDM_FUNCTIONS: Dict[str, Tuple[str, str, str, bool]] = {
    "VOLT:DC": ("CONF:VOLT:DC", "V", "DCV", True),
    "VOLT:AC": ("CONF:VOLT:AC", "V", "ACV", True),
    "CURR:DC": ("CONF:CURR:DC", "A", "DCA", True),
    "CURR:AC": ("CONF:CURR:AC", "A", "ACA", True),
    "RES": ("CONF:RES", "Ω", "Ω", True),
    "FRES": ("CONF:FRES", "Ω", "4W Ω", True),
    "FREQ": ("CONF:FREQ", "Hz", "Hz", False),
    "PER": ("CONF:PER", "s", "Period", False),
    "CAP": ("CONF:CAP", "F", "Cap", True),
    "TEMP": ("CONF:TEMP:RTD", "°C", "Temp", False),
    "DIOD": ("CONF:DIOD", "V", "Diode", False),
    "CONT": ("CONF:CONT", "Ω", "Cont", False),
}
# what ``FUNCtion?`` answers -> our key
XDM_FUNC_REPLY = {"VOLT": "VOLT:DC", "VOLT AC": "VOLT:AC", "CURR": "CURR:DC", "CURR AC": "CURR:AC", "RES": "RES", "FRES": "FRES",
                  "FREQ": "FREQ", "PER": "PER", "CAP": "CAP", "TEMP": "TEMP", "DIOD": "DIOD", "CONT": "CONT"}
XDM_SPEEDS = {"F": "Fast", "M": "Middle", "L": "Slow"}
_XDM_CURRENT = [500e-6, 5e-3, 50e-3, 500e-3, 5.0, 10.0]
_XDM_OHM = [500.0, 5e3, 50e3, 500e3, 5e6, 50e6]
XDM_RANGES = {                           # ranges the XDM1041's CONFigure commands take, in base units (from the programming manual)
    "VOLT:DC": [0.5, 5.0, 50.0, 500.0, 1000.0], "VOLT:AC": [0.5, 5.0, 50.0, 500.0, 750.0],
    "CURR:DC": _XDM_CURRENT, "CURR:AC": _XDM_CURRENT,
    "RES": _XDM_OHM, "FRES": _XDM_OHM[:3],             # four-wire resistance goes up to 50 kΩ
    "CAP": [50e-9, 500e-9, 5e-6, 50e-6, 500e-6, 5e-3, 50e-3],
}


def range_value(value: float) -> str:
    """A range as the instrument is told: 500e-6 -> "0.0005", 5e6 -> "5E6"."""
    text = f"{value:g}"
    if "e" in text:
        mant, exp = text.split("e")
        text = f"{mant}E{int(exp)}"
    return text


def range_label(value: float, unit: str) -> str:
    """500e-6 + "A" -> "500 µA"."""
    for scale, prefix in ((1e6, "M"), (1e3, "k"), (1.0, ""), (1e-3, "m"), (1e-6, "µ"), (1e-9, "n")):
        if value >= scale * 0.999:
            return f"{value / scale:g} {prefix}{unit}"
    return f"{value:g} {unit}"


def meter_ranges(model: str, function: str) -> list:
    """``[(label, value handed to the instrument)]`` of a multimeter model's function; empty when it has no range setting."""
    if model == "dmm6500":
        from .keithley import DMM_RANGES
        table = DMM_RANGES
    else:
        table = XDM_RANGES
    unit = XDM_FUNCTIONS[function][1] if function in XDM_FUNCTIONS else ""
    return [(range_label(v, unit), range_value(v)) for v in table.get(function, [])]
FUNC_CHECK_EVERY = 8                      # readings between two ``FUNCtion?`` queries (the front panel can change it)


def meter_channel(function: str) -> Channel:
    _cmd, unit, name, _r = XDM_FUNCTIONS.get(function, XDM_FUNCTIONS["VOLT:DC"])
    return Channel(name, unit)


class Xdm1041:
    kind = KIND_METER

    def __init__(self, link, params: MeterParams) -> None:
        self.link, self.params = link, params
        self.function = params.function if params.function in XDM_FUNCTIONS else "VOLT:DC"
        self.info: Dict[str, str] = {}
        self._reads = 0

    def channels(self) -> List[Channel]:
        return [meter_channel(self.function)]

    def open(self) -> None:
        self.link.open()
        try:
            idn = self.link.query("*IDN?")
            if "XDM" not in idn.upper():
                raise DeviceProtocolError(f"{self.params.port} answered {idn!r}, which is not an OWON XDM multimeter",
                                          hint="Choose the COM port of the multimeter (not another device's port).")
            parts = [p.strip() for p in idn.split(",")]
            self.info = {"device": " ".join(parts[:2]), "serial": parts[2] if len(parts) > 2 else "",
                         "firmware": parts[3] if len(parts) > 3 else ""}
            self.apply_configuration()
        except Exception:
            self.link.close()
            raise

    def close(self) -> None:
        self.link.close()

    def apply_configuration(self) -> None:
        self.configure(self.function, self.params.range)
        self.link.write(f"RATE {self.params.speed if self.params.speed in XDM_SPEEDS else 'M'}")

    def configure(self, function: str, range_: str = "AUTO") -> None:
        cmd, unit, _name, ranged = XDM_FUNCTIONS[function]
        self.link.write(f"{cmd} {range_}".strip() if ranged else cmd)
        if function == "TEMP":
            self.link.write("TEMP:RTD:UNIT C")
        self.function = function

    def set_function(self, function: str, range_: str = "AUTO") -> None:
        if function not in XDM_FUNCTIONS:
            raise DeviceProtocolError(f"unknown multimeter function {function!r}")
        self.params.function, self.params.range = function, range_
        self.configure(function, range_)

    def set_speed(self, speed: str) -> None:
        if speed not in XDM_SPEEDS:
            raise DeviceProtocolError(f"unknown speed {speed!r}")
        self.params.speed = speed
        self.link.write(f"RATE {speed}")

    def read(self) -> Tuple[float, ...]:
        self._reads += 1
        if self._reads % FUNC_CHECK_EVERY == 0:
            self._sync_function()
        return (_number(self.link.query("MEAS1?")),)

    def _sync_function(self) -> None:
        """Follow the function chosen on the front panel (the unit of the readings depends on it)."""
        reply = self.link.query("FUNC?").strip().strip('"').upper()
        key = XDM_FUNC_REPLY.get(reply)
        if key is not None:
            self.function = key


# ================================================================================================= power supply
class Spe6053:
    kind = KIND_PSU
    CHANNELS = [Channel("V", "V"), Channel("I", "A"), Channel("P", "W"), Channel("Vset", "V")]
    SETPOINT_EVERY = 3                    # measurement cycles between two reads of the setpoints and the output state

    def __init__(self, link, params: PsuParams) -> None:
        self.link, self.params = link, params
        self.info: Dict[str, str] = {}
        self.vset = math.nan
        self.iset = math.nan
        self.output = False
        self._cycle = 0

    def channels(self) -> List[Channel]:
        return list(self.CHANNELS)

    def open(self) -> None:
        """Identify and read the state. Nothing is written: connecting never changes the output."""
        self.link.open()
        try:
            idn = self.link.query("*IDN?")
            if "SPE" not in idn.upper() and "OWON" not in idn.upper():
                raise DeviceProtocolError(f"{self.params.port} answered {idn!r}, which is not an OWON SPE power supply",
                                          hint="Choose the COM port of the power supply (not another device's port).")
            parts = [p.strip() for p in idn.split(",")]
            self.info = {"device": " ".join(parts[:2]), "serial": parts[2] if len(parts) > 2 else "",
                         "firmware": parts[3] if len(parts) > 3 else ""}
            if "SPE6053" not in idn.upper():
                self.info["note"] = "not an SPE6053: limits are those of the SPE6053 (60 V / 5 A)"
            self._read_setpoints()
        except Exception:
            self.link.close()
            raise

    def close(self) -> None:
        self.link.close()

    def _read_setpoints(self) -> None:
        self.vset = _number(self.link.query("VOLT?"))
        self.iset = _number(self.link.query("CURR?"))
        self.output = _onoff(self.link.query("OUTP?"))

    def read(self) -> Tuple[float, ...]:
        v, i = (_number(x) for x in (self.link.query("MEAS:ALL?").split(",") + ["nan", "nan"])[:2])
        self._cycle += 1
        if self._cycle % self.SETPOINT_EVERY == 1:
            self._read_setpoints()
        return (v, i, v * i if not (math.isnan(v) or math.isnan(i)) else math.nan, self.vset)

    # ------------------------------------------------------------------ control (user actions only)
    def set_voltage(self, volts: float) -> float:
        if not 0.0 <= volts <= PSU_MAX_V:
            raise DeviceProtocolError(f"{volts:g} V is outside 0-{PSU_MAX_V:g} V")
        self.link.write(f"VOLT {volts:.3f}")
        self.vset = round(volts, 3)
        return self.vset

    def set_current(self, amps: float) -> float:
        if not 0.0 <= amps <= PSU_MAX_A:
            raise DeviceProtocolError(f"{amps:g} A is outside 0-{PSU_MAX_A:g} A")
        self.link.write(f"CURR {amps:.3f}")
        self.iset = round(amps, 3)
        return self.iset

    def set_output(self, on: bool) -> bool:
        self.link.write("OUTP ON" if on else "OUTP OFF")
        self.output = bool(on)
        return self.output

    def state(self) -> Dict[str, object]:
        return {"vset": self.vset, "iset": self.iset, "output": self.output}


# ================================================================================================= simulated links
class SimXdmLink(SimLink):
    """An XDM1041: answers ``*IDN?``, takes CONF / RATE, returns readings of a plausible signal for the chosen function."""

    PERIOD = {"F": 0.02, "M": 0.1, "L": 0.33}

    def __init__(self, seed: int = 1) -> None:
        super().__init__(seed)
        self.function, self.rate = "VOLT:DC", "M"

    def _signal(self) -> float:
        t = time.monotonic() - self.t0
        n = self.rng.gauss(0, 1)
        f = self.function
        if f == "VOLT:DC":
            return 3.3 + 0.05 * math.sin(t * 0.7) + 0.0004 * n
        if f == "VOLT:AC":
            return 0.707 + 0.002 * n
        if f == "CURR:DC":
            return 0.0123 + 0.003 * math.sin(t * 1.3) + 0.00002 * n
        if f == "CURR:AC":
            return 0.005 + 0.00005 * n
        if f in ("RES", "FRES", "CONT"):
            return 1000.0 + 0.5 * n
        if f == "FREQ":
            return 1000.0 + 0.05 * n
        if f == "PER":
            return 0.001 + 1e-8 * n
        if f == "CAP":
            return 4.7e-7 + 1e-10 * n
        if f == "TEMP":
            return 23.0 + 0.05 * math.sin(t * 0.1) + 0.01 * n
        return 0.6 + 0.0005 * n                                     # diode

    def _exec(self, cmd: str) -> Optional[str]:
        c = cmd.upper()
        if c == "*IDN?":
            return "OWON,XDM1041,SIM00001,V1.0.0,3"
        if c.startswith("CONF:"):
            body = c[5:].split(" ")[0]
            for key, (conf, _u, _n, _r) in XDM_FUNCTIONS.items():
                if conf.upper() == "CONF:" + body:
                    self.function = key
            return None
        if c.startswith("RATE ") and len(c) == 6:
            self.rate = c[5]
            return None
        if c == "FUNC?":
            rev = {v: k for k, v in XDM_FUNC_REPLY.items()}
            return '"' + rev[self.function] + '"'
        if c in ("MEAS?", "MEAS1?"):
            time.sleep(self.PERIOD[self.rate])
            return f"{self._signal():.6E}"
        return None


class SimSpeLink(SimLink):
    """An SPE6053 driving a resistive load: output off reads 0 V, constant-current limiting pulls the voltage down."""

    def __init__(self, seed: int = 1, load_ohm: float = 20.0) -> None:
        super().__init__(seed)
        self.vset, self.iset, self.out = 5.0, 1.0, False
        self.load = load_ohm
        self._v = 0.0
        self._t_last = time.monotonic()

    def _advance(self) -> None:
        now = time.monotonic()
        dt = now - self._t_last
        self._t_last = now
        target = self.vset if self.out else 0.0
        target = min(target, self.iset * self.load)                # constant-current mode
        self._v += (target - self._v) * (1.0 - math.exp(-dt / 0.15))

    def _exec(self, cmd: str) -> Optional[str]:
        c = cmd.upper()
        if c == "*IDN?":
            return "OWON,SPE6053,SIM00002,FV:V1.0.0"
        if c.startswith("VOLT "):
            self.vset = max(0.0, min(PSU_MAX_V, float(c[5:])))
            return None
        if c.startswith("CURR "):
            self.iset = max(0.0, min(PSU_MAX_A, float(c[5:])))
            return None
        if c in ("OUTP ON", "OUTP OFF"):
            self.out = c.endswith("ON")
            return None
        if c == "VOLT?":
            return f"{self.vset:.3f}"
        if c == "CURR?":
            return f"{self.iset:.3f}"
        if c == "OUTP?":
            return "ON" if self.out else "OFF"
        if c in ("MEAS:ALL?", "MEAS:VOLT?", "MEAS:CURR?"):
            time.sleep(0.02)
            self._advance()
            v = max(0.0, self._v + self.rng.gauss(0, 0.002) * (1 if self.out else 0))
            i = max(0.0, v / self.load)
            return {"MEAS:ALL?": f"{v:.3f},{i:.3f}", "MEAS:VOLT?": f"{v:.3f}", "MEAS:CURR?": f"{i:.3f}"}[c]
        return None


# ================================================================================================= factory
def make_instrument(spec: SourceSpec):
    """The driver for a meter / power-supply / attenuator / climate-chamber / function-generator source: real link, or the simulated instrument."""
    seed = spec.sim_params().seed
    if spec.kind == KIND_METER:
        p = spec.meter()
        if p.model == "dmm6500":
            from .keithley import Dmm6500, SimDmmLink
            if spec.simulated:
                link = SimDmmLink(seed=seed)
            elif p.connection == "visa":
                link = VisaScpi(p.visa_resource)
            elif p.connection == "tcp":
                link = TcpScpi(p.host, p.tcp_port)
            else:
                raise DeviceOpenError("The DMM6500 is reached over the network or VISA, not a serial port",
                                      hint="Choose LAN (its IP address) or VISA / USB in the multimeter's settings.")
            return Dmm6500(link, p)
        link = SimXdmLink(seed=seed) if spec.simulated else SerialScpi(p.port, p.baudrate)
        return Xdm1041(link, p)
    if spec.kind == KIND_PSU:
        p = spec.psu()
        if p.model == "kd3005p":
            from .korad import Kd3005p, KoradLink, SimKoradLink
            return Kd3005p(SimKoradLink(seed=seed) if spec.simulated else KoradLink(p.port, p.baudrate), p)
        if p.model.startswith("etp"):
            from .east_tester import EtpLink, EtpSupply, SimEtpLink
            link = (SimEtpLink(seed=seed, model=p.model, layout=str(spec.sim.get("layout", "plain"))) if spec.simulated
                    else EtpLink(p.port, p.baudrate))
            return EtpSupply(link, p)
        link = SimSpeLink(seed=seed) if spec.simulated else SerialScpi(p.port, p.baudrate)
        return Spe6053(link, p)
    if spec.kind == KIND_ATT:
        from .attenuator import Rc4dat, SimAttLink
        p = spec.att()
        return Rc4dat(SimAttLink(seed=seed, model=att_model(p.model).label) if spec.simulated else HttpLink(p.host, p.http_port), p)
    if spec.kind == KIND_AWG:
        from .utg900e import SimUtgLink, Utg900e
        p = spec.awg()
        if spec.simulated:
            link = SimUtgLink(seed=seed, model=p.model)
        elif p.connection == "tcp":
            link = TcpScpi(p.host, p.tcp_port)
        elif p.connection == "visa":
            link = VisaScpi(p.visa_resource)
        else:
            link = SerialScpi(p.port, p.baudrate)
        return Utg900e(link, p)
    if spec.kind == KIND_CHAMBER:
        from .vt4002 import SimVt4002Link, Vt4002, Vt4002Link
        p = spec.chamber()
        if spec.simulated:
            link = SimVt4002Link(seed=seed, address=p.address, variant=str(spec.sim.get("variant", "16")),
                                 time_scale=float(spec.sim.get("time_scale", 1.0)))
        else:
            link = Vt4002Link(p.port, p.baudrate, p.address)
        return Vt4002(link, p)
    raise ValueError(f"{spec.kind} is not an instrument")


def instrument_channels(spec: SourceSpec) -> List[Channel]:
    """The channels a source of one of the instrument kinds (or a LuxProbe: its numeric properties) records (before it is connected)."""
    if spec.kind == KIND_LUXPROBE:
        from .luxprobe import property_channels
        return property_channels(spec)
    if spec.kind == KIND_METER:
        return [meter_channel(spec.meter().function)]
    if spec.kind == KIND_ATT:
        from .attenuator import Rc4dat
        return Rc4dat.channels_for(spec.att())
    if spec.kind == KIND_AWG:
        from .utg900e import Utg900e
        return Utg900e.channels_for(spec.awg())
    if spec.kind == KIND_CHAMBER:
        from .vt4002 import Vt4002
        return Vt4002.CHANNELS
    return Spe6053.CHANNELS
