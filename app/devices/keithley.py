"""Keithley DMM6500 6½-digit multimeter (LAN raw socket on port 5025, or VISA / USB-TMC) in either of its command sets.

``*LANG?`` tells which one the meter uses (MENU > System > Settings > Command Set; it is the TSP set as delivered), and the driver follows it:
SCPI - ``:SENS:FUNC "<function>"``, ``:SENS:<fn>:RANG:AUTO ON`` / ``:SENS:<fn>:RANG <value>``, ``:SENS:<fn>:NPLC <n>``, ``:SENS:FUNC?``,
``:READ?``, ``:SYST:ERR?``; TSP - ``dmm.measure.func = dmm.FUNC_...``, ``dmm.measure.autorange = dmm.ON`` / ``dmm.measure.range = <value>``,
``dmm.measure.nplc = <n>``, ``print(dmm.measure.func)``, ``print(dmm.measure.read())``, ``print(errorqueue.next())``. Settings the meter
rejects are reported in the device info instead of ending the connection. The TSP commands were tried on a real DMM6500 (firmware
1.7.11b, over LAN): reading, function, range, NPLC and the error queue; the SCPI spellings follow the reference manual and were not.
"""
from __future__ import annotations

import math
import time
from typing import Dict, List, Tuple

from ..core.errors import DeviceProtocolError
from ..storage.series_stream import Channel
from .instruments import XDM_SPEEDS, meter_channel
from .scpi_links import SimLink, parse_number
from .specs import KIND_METER, MeterParams

# key -> (":SENS:FUNC" argument, path of the function's settings, has a range, has NPLC)
DMM_FUNCTIONS: Dict[str, Tuple[str, str, bool, bool]] = {
    "VOLT:DC": ("VOLT:DC", "VOLT", True, True),
    "VOLT:AC": ("VOLT:AC", "VOLT:AC", True, False),
    "CURR:DC": ("CURR:DC", "CURR", True, True),
    "CURR:AC": ("CURR:AC", "CURR:AC", True, False),
    "RES": ("RES", "RES", True, True),
    "FRES": ("FRES", "FRES", True, True),
    "FREQ": ("FREQ", "FREQ", False, False),
    "PER": ("PER", "PER", False, False),
    "CAP": ("CAP", "CAP", True, False),
    "TEMP": ("TEMP", "TEMP", False, False),
    "DIOD": ("DIOD", "DIOD", False, False),
    "CONT": ("CONT", "CONT", False, False),
}
# key -> the TSP constant of ``dmm.measure.func`` (``FREQ`` / ``PER`` are the ones of the voltage input, as ``:SENS:FUNC "FREQ"`` is)
TSP_FUNCTIONS: Dict[str, str] = {
    "VOLT:DC": "dmm.FUNC_DC_VOLTAGE", "VOLT:AC": "dmm.FUNC_AC_VOLTAGE", "CURR:DC": "dmm.FUNC_DC_CURRENT", "CURR:AC": "dmm.FUNC_AC_CURRENT",
    "RES": "dmm.FUNC_RESISTANCE", "FRES": "dmm.FUNC_4W_RESISTANCE", "FREQ": "dmm.FUNC_ACV_FREQUENCY", "PER": "dmm.FUNC_ACV_PERIOD",
    "CAP": "dmm.FUNC_CAPACITANCE", "TEMP": "dmm.FUNC_TEMPERATURE", "DIOD": "dmm.FUNC_DIODE", "CONT": "dmm.FUNC_CONTINUITY",
}
NPLC_OF_SPEED = {"F": 0.01, "M": 1.0, "L": 10.0}
FUNC_CHECK_EVERY = 8
_OHMS = [10.0, 100.0, 1e3, 10e3, 100e3, 1e6, 10e6, 100e6]
DMM_RANGES: Dict[str, List[float]] = {          # ranges in base units (volts, amperes, ohms, farads)
    "VOLT:DC": [0.1, 1.0, 10.0, 100.0, 1000.0], "VOLT:AC": [0.1, 1.0, 10.0, 100.0, 750.0],
    "CURR:DC": [10e-6, 100e-6, 1e-3, 10e-3, 100e-3, 1.0, 3.0, 10.0],
    "CURR:AC": [100e-6, 1e-3, 10e-3, 100e-3, 1.0, 3.0, 10.0],
    "RES": _OHMS, "FRES": _OHMS[:7], "CAP": [1e-9, 10e-9, 100e-9, 1e-6, 10e-6, 100e-6, 1e-3],
}


class Dmm6500:
    kind = KIND_METER

    def __init__(self, link, params: MeterParams) -> None:
        self.link, self.params = link, params
        self.function = params.function if params.function in DMM_FUNCTIONS else "VOLT:DC"
        self.info: Dict[str, str] = {}
        self.tsp = False                 # the meter's command set (found at open)
        self._reads = 0

    def channels(self) -> List[Channel]:
        return [meter_channel(self.function)]

    def open(self) -> None:
        self.link.open()
        try:
            idn = self.link.query("*IDN?")
            if "6500" not in idn and "KEITHLEY" not in idn.upper():
                raise DeviceProtocolError(f"The instrument answered {idn!r}, which is not a Keithley DMM6500",
                                          hint="Check the address (or the VISA resource) of the multimeter.")
            parts = [p.strip() for p in idn.split(",")]
            self.info = {"device": parts[1].replace("MODEL ", "") if len(parts) > 1 else idn,
                         "serial": parts[2] if len(parts) > 2 else "", "firmware": parts[3] if len(parts) > 3 else ""}
            try:
                lang = self.link.query("*LANG?").upper()
            except DeviceProtocolError:
                lang = ""
            self.tsp = "TSP" in lang
            self.info["command set"] = "TSP" if self.tsp else "SCPI"
            self.apply_configuration()
            errors = self.drain_errors()
            if errors:
                self.info["warning"] = "; ".join(errors[:3])
        except Exception:
            self.link.close()
            raise

    def close(self) -> None:
        self.link.close()

    def apply_configuration(self) -> None:
        self.configure(self.function, self.params.range)
        self.set_speed(self.params.speed if self.params.speed in XDM_SPEEDS else "M")

    def configure(self, function: str, range_: str = "AUTO") -> None:
        fn, path, ranged, _nplc = DMM_FUNCTIONS[function]
        if self.tsp:
            self.link.write(f"dmm.measure.func = {TSP_FUNCTIONS[function]}")
            if ranged:
                self.link.write("dmm.measure.autorange = dmm.ON" if range_.upper() == "AUTO" else f"dmm.measure.range = {range_}")
        else:
            self.link.write(f':SENS:FUNC "{fn}"')
            if ranged:
                self.link.write(f":SENS:{path}:RANG:AUTO ON" if range_.upper() == "AUTO" else f":SENS:{path}:RANG {range_}")
        self.function = function

    def set_function(self, function: str, range_: str = "AUTO") -> None:
        if function not in DMM_FUNCTIONS:
            raise DeviceProtocolError(f"unknown multimeter function {function!r}")
        self.params.function, self.params.range = function, range_
        self.configure(function, range_)
        self.set_speed(self.params.speed)

    def set_speed(self, speed: str) -> None:
        if speed not in XDM_SPEEDS:
            raise DeviceProtocolError(f"unknown speed {speed!r}")
        self.params.speed = speed
        _fn, path, _ranged, nplc = DMM_FUNCTIONS[self.function]
        if nplc:
            self.link.write(f"dmm.measure.nplc = {NPLC_OF_SPEED[speed]:g}" if self.tsp else f":SENS:{path}:NPLC {NPLC_OF_SPEED[speed]:g}")

    def read(self) -> Tuple[float, ...]:
        self._reads += 1
        if self._reads % FUNC_CHECK_EVERY == 0:
            self._sync_function()
        return (parse_number(self.link.query("print(dmm.measure.read())" if self.tsp else ":READ?")),)

    def _sync_function(self) -> None:
        """Follow the function chosen on the front panel."""
        if self.tsp:
            reply = self.link.query("print(dmm.measure.func)").strip()
            for key, constant in TSP_FUNCTIONS.items():
                if constant == reply:
                    self.function = key
                    return
            return
        reply = self.link.query(":SENS:FUNC?").strip().strip('"').upper()
        for key, (fn, _path, _r, _n) in DMM_FUNCTIONS.items():
            if fn == reply:
                self.function = key
                return

    def drain_errors(self) -> List[str]:
        out = []
        for _ in range(8):
            try:
                reply = self.link.query("print(errorqueue.next())" if self.tsp else ":SYST:ERR?").strip()
            except DeviceProtocolError:
                break
            if self.tsp:                                     # "code<TAB>message<TAB>severity<TAB>node ...": the queue also holds notices (positive codes)
                code, _, rest = reply.partition("\t")
                if not reply or code.strip() in ("0", "nil"):
                    break
                if code.strip().lstrip("-").isdigit() and int(code) < 0:
                    out.append(f'{code.strip()},"{rest.split(chr(9))[0]}"')
                continue
            if not reply or reply.startswith("0,") or reply == "0":
                break
            out.append(reply)
        return out


class SimDmmLink(SimLink):
    """A DMM6500 in SCPI mode: reads a plausible signal for the chosen function."""

    def __init__(self, seed: int = 1, language: str = "SCPI") -> None:
        super().__init__(seed)
        self.function = "VOLT:DC"
        self.language = language                 # "SCPI" or "TSP": the command set the simulated meter understands
        self.errors: List[str] = []              # TSP: what ``errorqueue.next()`` hands out, then "0<TAB>No error"

    def _signal(self) -> float:
        t = time.monotonic() - self.t0
        n = self.rng.gauss(0, 1)
        f = self.function
        if f == "VOLT:DC":
            return 3.3 + 0.05 * math.sin(t * 0.7) + 0.0002 * n
        if f == "CURR:DC":
            return 0.0123 + 0.003 * math.sin(t * 1.3) + 0.00001 * n
        if f in ("RES", "FRES"):
            return 1000.0 + 0.2 * n
        if f == "VOLT:AC":
            return 0.707 + 0.001 * n
        if f == "CURR:AC":
            return 0.005 + 0.00002 * n
        if f == "FREQ":
            return 1000.0 + 0.02 * n
        if f == "CAP":
            return 4.7e-7 + 5e-11 * n
        return 0.6 + 0.0003 * n

    def _exec_tsp(self, c: str):
        if c.startswith("dmm.measure.func = "):
            constant = c.split("=", 1)[1].strip()
            for key, name in TSP_FUNCTIONS.items():
                if name == constant:
                    self.function = key
                    return None
        elif c == "print(dmm.measure.func)":
            return TSP_FUNCTIONS[self.function]
        elif c == "print(dmm.measure.read())":
            time.sleep(0.05)
            return f"{self._signal():.10e}"
        elif c == "print(errorqueue.next())":
            return self.errors.pop(0) if self.errors else "0\tNo error\t0\t0\t0\t0"
        elif c.startswith(("dmm.measure.autorange = ", "dmm.measure.range = ", "dmm.measure.nplc = ")):
            return None
        else:                                    # what the real meter does with a command it does not know
            self.errors.append(f"-285\tTSP Syntax error at line 1: unexpected symbol near `{c[:1]}'\t1\t2\t0\t0")
        return None

    def _exec(self, cmd: str):
        c = cmd.strip()
        u = c.upper()
        if u == "*IDN?":
            return "KEITHLEY INSTRUMENTS,MODEL DMM6500,SIM0004,1.7.0b"
        if u == "*LANG?":
            return self.language
        if self.language == "TSP":
            return self._exec_tsp(c)
        if u.startswith(":SENS:FUNC "):
            arg = c.split(" ", 1)[1].strip().strip('"').upper()
            for key, (fn, _p, _r, _n) in DMM_FUNCTIONS.items():
                if fn == arg:
                    self.function = key
            return None
        if u == ":SENS:FUNC?":
            return '"' + DMM_FUNCTIONS[self.function][0] + '"'
        if u == ":READ?":
            time.sleep(0.05)
            return f"{self._signal():+.6E}"
        if u == ":SYST:ERR?":
            return '0,"No error"'
        return None
