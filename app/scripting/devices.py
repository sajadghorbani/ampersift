"""Devices: the sources of the application as objects a script connects, configures and drives.

``devices()`` lists them, ``device(name)`` / ``scope(name)`` / ``psu(name)`` ... pick one, ``add_device(kind, ...)`` makes a new one. A
handle names its source by id, so it stays valid when the source is reconfigured. Everything goes through ``SourceManager`` (the same
calls the sidebar and the control cards make): voltages are in volts, currents in amperes, temperatures in degrees Celsius, times in
seconds. A call the device refuses raises ``DeviceError`` with the reason and what to try.
"""
from __future__ import annotations

import copy
import dataclasses
import functools
import math
import os
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from ..analysis import scope_measure as _scope_measure
from ..analysis.peaks import find_peaks, suggest_threshold
from ..analysis.segments import segment_activity
from ..core.errors import AcquisitionError, SourceState
from ..devices import specs as S
from ..devices.luxprobe import probe_config
from ..devices.scope import ScopeFrame
from ..luxprobe import ConfigError, ParamError, ProbeConfig, decoder_class
from ..devices.specs import SourceSpec
from ..storage.log_store import FLAG_NOTICE
from . import channels as _channels
from .runtime import DeviceError, Host, ScriptError, check_stop, current_host, options, wait_until

KIND_ALIASES = {"ppk": S.KIND_PPK2, "supply": S.KIND_PSU, "power supply": S.KIND_PSU, "dmm": S.KIND_METER, "multimeter": S.KIND_METER,
                "oscilloscope": S.KIND_SCOPE, "att": S.KIND_ATT, "rf attenuator": S.KIND_ATT, "climate chamber": S.KIND_CHAMBER, "camera": S.KIND_LUXPROBE,
                "function generator": S.KIND_AWG, "generator": S.KIND_AWG, "awg": S.KIND_AWG}
PARAMS_CLASS = {S.KIND_PPK2: S.Ppk2Params, S.KIND_UART: S.UartParams, S.KIND_OTII: S.OtiiParams, S.KIND_METER: S.MeterParams,
                S.KIND_PSU: S.PsuParams, S.KIND_ATT: S.AttParams, S.KIND_CHAMBER: S.ChamberParams, S.KIND_SCOPE: S.ScopeParams,
                S.KIND_LUXPROBE: S.LuxProbeParams, S.KIND_AWG: S.AwgParams}
DEFAULT_NAMES = {S.KIND_PPK2: "PPK2", S.KIND_OTII: "Otii", S.KIND_METER: "DMM", S.KIND_PSU: "PSU", S.KIND_ATT: "ATT",
                 S.KIND_CHAMBER: "Chamber", S.KIND_SCOPE: "Scope", S.KIND_UART: "UART", S.KIND_LUXPROBE: "LuxProbe",
                 S.KIND_AWG: "Generator"}
CONNECTED = (SourceState.RUNNING, SourceState.STALLED)
FIRST_READING_S = 5.0                                   # how long a call that connected the device waits for its first value

#: Calls that never connect a device: they look at what is known, or save settings that are applied when the device connects. Every public
#: method of a device class is here, ``@needs_connection`` (it connects first) or in ``DELEGATES`` (it calls one that does);
#: ``tests/test_scripting_coverage.py`` fails for a method that is none of them - decide which it is.
NEVER_CONNECTS = frozenset({
    "Device.info", "Device.errors", "Device.connect", "Device.wait_connected", "Device.disconnect", "Device.reconnect", "Device.remove",
    "Device.configure", "Device.rename", "Device.channels", "Device.channel", "Device.latest",
    "PowerSource.stats", "PowerSource.peaks", "PowerSource.activity", "PowerSource.voltage",
    "Uart.mark", "Uart.lines", "Uart.tail", "Uart.fields",
    "PowerSupply.status", "Attenuator.status", "Chamber.status",
    "Scope.status", "Scope.settings", "Scope.set", "Scope.channel_settings", "Scope.timebase", "Scope.trigger", "Scope.frame",
    "LuxProbe.status", "LuxProbe.properties", "LuxProbe.regions", "LuxProbe.profile", "LuxProbe.set_profile", "LuxProbe.save_profile",
    "LuxProbe.load_profile", "LuxProbe.set_corners", "LuxProbe.add_region", "LuxProbe.set_region", "LuxProbe.remove_region"})
DELEGATES = {"Scope.reference_output": "Scope.multi", "Scope.capture": "Scope.wait_frame", "Scope.eye": "Scope.capture",
             "Scope.measure": "Scope._hardware_measure (only with hardware=True)"}
NOT_CONNECTED_HINT = ("Call connect() on the device (device.connect(), or ap.connect_all()) first, or let calls connect it with "
                      "ap.auto_connect(True).")


def needs_connection(fn=None, *, ready=None):
    """Decorator of a device method that needs the device running: with auto-connect on (the default) it connects the device first and
    waits for it; off, it raises ``DeviceError`` saying how to connect. ``ready(self)`` (a reader) says when the first value is there after
    a connection made by this call."""
    def wrap(func):
        @functools.wraps(func)
        def wrapper(self, *args, **kwargs):
            self._need_connection(ready)
            return func(self, *args, **kwargs)
        wrapper._needs_connection = True
        return wrapper
    return wrap(fn) if fn is not None else wrap


def device_call(fn: Callable, *args, **kwargs):
    """Call into the manager / a worker; a refusal becomes a ``DeviceError`` carrying the device's reason and hint."""
    try:
        return fn(*args, **kwargs)
    except AcquisitionError as exc:
        raise DeviceError(str(exc), getattr(exc, "hint", "")) from None
    except ValueError as exc:                       # (a setting that is not possible, with the reasons)
        raise DeviceError(str(exc)) from None


def _announce(ctx) -> None:
    """Tell the application the source list changed and keep it (what the sidebar does after an add / edit / remove)."""
    ctx.sources_changed.emit()
    ctx.save_settings()


def _check_params(kind: str, params: Dict[str, Any]) -> None:
    cls = PARAMS_CLASS[kind]
    names = {f.name for f in dataclasses.fields(cls)}
    bad = sorted(set(params) - names)
    if bad:
        raise ScriptError(f"unknown {S.KIND_LABELS[kind]} setting(s): {', '.join(bad)}; the settings are {', '.join(sorted(names))}")


# -------------------------------------------------------------------------------------------------------- the base
class Device:
    """One source. ``connect()`` / ``disconnect()`` its lifecycle, ``state`` where it is, ``channels()`` what it measures; the subclasses
    (``PowerSource``, ``Uart``, ``Meter``, ``PowerSupply``, ``Attenuator``, ``Chamber``, ``Scope``) add what the kind can do."""

    kind = ""

    def __init__(self, host: Host, source_id: str) -> None:
        self._host, self.id = host, source_id

    def __repr__(self) -> str:
        try:
            return f"<{type(self).__name__} {self.name!r} {self.id} {self.state}>"
        except DeviceError:
            return f"<{type(self).__name__} {self.id} (removed)>"

    def __eq__(self, other) -> bool:
        return isinstance(other, Device) and other.id == self.id

    def __hash__(self) -> int:
        return hash(self.id)

    @property
    def _mgr(self):
        return self._host.ctx.manager

    @property
    def spec(self) -> SourceSpec:
        """The source's configuration (``SourceSpec``). Read it; change it with ``configure``."""
        spec = self._mgr.specs.get(self.id)
        if spec is None:
            raise DeviceError(f"The device {self.id} was removed.")
        return spec

    # ---- identity
    @property
    def name(self) -> str:
        return self.spec.name

    @property
    def kind_label(self) -> str:
        return S.KIND_LABELS.get(self.spec.kind, self.spec.kind)

    @property
    def color(self) -> str:
        return self.spec.color

    @property
    def simulated(self) -> bool:
        return self.spec.simulated

    @property
    def params(self) -> Dict[str, Any]:
        """A copy of the kind's settings (port, model, mode ...)."""
        return copy.deepcopy(self.spec.params)

    # ---- state
    def _health(self):
        self.spec                                          # (raises when removed)
        return self._mgr.session.health_for(self.id).snapshot(self._mgr.clock.now())

    @property
    def state(self) -> str:
        """``idle``, ``connecting``, ``running``, ``stalled``, ``reconnecting``, ``error`` or ``stopping``."""
        return self._health().state.value

    @property
    def connected(self) -> bool:
        return self._health().state in CONNECTED

    def info(self) -> Dict[str, Any]:
        """``state``, ``samples`` (readings, frames or lines received), ``rate_hz``, ``dropped``, ``reconnects``, ``last_error``, ``notes``."""
        h = self._health()
        return {"state": h.state.value, "samples": h.samples_total, "lines": h.lines_total, "rate_hz": h.rate_hz,
                "dropped": h.dropped_exact + h.dropped_estimated, "reconnects": h.reconnects, "last_error": h.last_error,
                "notes": dict(h.notes)}

    def errors(self) -> List[Dict[str, Any]]:
        """The messages and errors of this source: ``t`` (s), ``level``, ``code``, ``message``, ``hint``."""
        self.spec
        return [{"t": r.t_ns / 1e9, "level": r.level, "code": r.code, "message": r.message, "hint": r.hint}
                for r in self._mgr.session.errors.snapshot() if r.source_id == self.id]

    # ---- lifecycle
    def connect(self, wait: bool = True, timeout: float = 10.0) -> "Device":
        """Connect (a connected source stays so). With ``wait`` the call returns when the device runs and raises ``DeviceError`` with
        the device's reason and hint when it cannot connect. Connecting only reads: it never switches an output."""
        self.spec
        self._mgr.connect(self.id)
        if wait:
            self.wait_connected(timeout)
        return self

    def wait_connected(self, timeout: float = 10.0) -> "Device":
        """Wait until the device runs (a stop request ends the wait). ``DeviceError`` with its reason and hint when it cannot connect,
        or has not within ``timeout`` seconds."""
        def ready():
            h = self._health()
            if h.state in CONNECTED:
                return True
            if h.state in (SourceState.ERROR, SourceState.RECONNECTING) and h.last_error:
                recs = [r for r in self.errors() if r["level"] == "error"]
                reason = (recs[-1]["message"] if recs else h.last_error)
                reason = reason[len(self.name) + 2:] if reason.startswith(f"{self.name}: ") else reason
                raise DeviceError(f"{self.name} could not connect: {reason}", recs[-1]["hint"] if recs else "")
            return False
        if not wait_until(ready, timeout):
            raise DeviceError(f"{self.name} did not connect within {timeout:g} s (state: {self.state}).",
                              "Check that it is powered and plugged in; see its errors().")
        return self

    def _need_connection(self, ready: Optional[Callable[["Device"], bool]] = None) -> bool:
        """The one place that decides what a call does with a device that is not connected: with auto-connect on, connect it and wait
        (``ready(self)`` - the first reading - for at most a few seconds more); off, raise ``DeviceError`` saying how to connect. Returns
        whether this call connected it."""
        if self.connected:
            return False
        opts = options()
        if not opts.auto_connect:
            raise DeviceError(f"{self.name} is not connected.", NOT_CONNECTED_HINT)
        self.connect(wait=True, timeout=opts.connect_timeout)
        if ready is not None:
            wait_until(lambda: ready(self), FIRST_READING_S)
        return True

    def disconnect(self) -> "Device":
        self.spec
        self._mgr.disconnect(self.id)
        return self

    def reconnect(self) -> "Device":
        self.spec
        self._mgr.reconnect(self.id)
        return self

    def remove(self) -> None:
        """Disconnect and delete the source (its recorded data in a running recording stays)."""
        self.spec
        self._mgr.remove(self.id)
        self._host.call_gui(_announce, self._host.ctx)

    def configure(self, name: Optional[str] = None, color: Optional[str] = None, auto_connect: Optional[bool] = None,
                  auto_reconnect: Optional[bool] = None, **params) -> "Device":
        """Change the name, colour, auto-connect / auto-reconnect flags or settings of the kind (``port=``, ``model=``, ``mode=`` ...);
        a connected source is restarted to apply them. Unknown settings raise ``ScriptError`` naming the valid ones."""
        old = self.spec
        _check_params(old.kind, params)
        new = SourceSpec.from_dict(copy.deepcopy(old.to_dict()))
        for key, value in (("name", name), ("color", color), ("auto_connect", auto_connect), ("auto_reconnect", auto_reconnect)):
            if value is not None:
                setattr(new, key, value)
        new.params.update(params)
        self._mgr.update_spec(new)
        self._host.call_gui(_announce, self._host.ctx)
        return self

    def rename(self, name: str) -> "Device":
        return self.configure(name=name)

    # ---- data
    def channels(self) -> List[_channels.Channel]:
        """The channels this source produces (see ``ampersift.channels``)."""
        return _channels.channels(source=self.id, session="live")

    def channel(self, name: str) -> _channels.Channel:
        return _channels.channel(self, name)

    def latest(self) -> Dict[str, Optional[float]]:
        """The newest value of every channel: ``{"V": 3.3, "I": 0.012, ...}``."""
        return {c.name: c.latest() for c in self.channels()}


# --------------------------------------------------------------------------------------------- PPK2 / Otii Arc
class PowerSource(Device):
    """A PPK2 or an Otii Arc: a current sample train (100 kSa/s) that can also drive the supply of the device under test."""

    kind = S.KIND_PPK2

    @property
    def mode(self) -> str:
        """``"ampere"`` (the PPK2 measures an external supply) or ``"source"`` (it supplies the device under test)."""
        return self.spec.ppk2().mode if self.spec.kind == S.KIND_PPK2 else "source"

    def _stream(self):
        st = self._host.ctx.stream(("live", self.id))
        if st is None:
            raise DeviceError(f"{self.name} has no sample stream.")
        return st

    @needs_connection(ready=lambda self: self.channel("I").latest() is not None)
    def current(self) -> Optional[float]:
        """The newest current in amperes, None before the first sample (connects the device first)."""
        return self.channel("I").latest()

    def _span(self, seconds: Optional[float], t0: Optional[float], t1: Optional[float]):
        """(stream, t0_ns, t1_ns) of a window: the last ``seconds`` of samples, ``t0`` .. ``t1`` s, or all retained data."""
        st = self._stream()
        rng = st.time_range()
        if rng is None:
            return st, None, None
        if seconds is not None:
            return st, rng[1] - int(float(seconds) * 1e9), rng[1]
        return st, (rng[0] if t0 is None else int(float(t0) * 1e9)), (rng[1] if t1 is None else int(float(t1) * 1e9))

    def stats(self, seconds: Optional[float] = None, t0: Optional[float] = None, t1: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """Exact statistics of the last ``seconds`` of samples, or of the window ``t0`` .. ``t1`` (seconds on the session timeline,
        see ``ampersift.now``); the whole retained data by default. ``mean`` / ``min`` / ``max`` / ``std`` in A, ``charge`` in C,
        ``energy`` in J (None without a known supply voltage), ``duration`` in s, ``samples``, ``lost``, ``voltage`` in V, ``t0``, ``t1``.
        None without samples."""
        st, a, b = self._span(seconds, t0, t1)
        if a is None:
            return None
        ws = st.stats(a, b)
        if ws is None:
            return None
        return {"mean": ws.mean_ua * 1e-6, "min": ws.min_ua * 1e-6, "max": ws.max_ua * 1e-6, "std": ws.std_ua * 1e-6,
                "charge": ws.charge_uc * 1e-6, "energy": None if ws.energy_uj is None else ws.energy_uj * 1e-6,
                "duration": ws.duration_s, "samples": ws.n_valid, "lost": ws.n_lost,
                "voltage": None if ws.voltage_mv is None else ws.voltage_mv / 1000.0, "t0": ws.t0_ns / 1e9, "t1": ws.t1_ns / 1e9}

    def peaks(self, threshold: Optional[float] = None, seconds: Optional[float] = None, t0: Optional[float] = None,
              t1: Optional[float] = None, min_gap: float = 0.0, min_duration: float = 0.0) -> List[Dict[str, Any]]:
        """The events where the current rises above ``threshold`` (amperes; default: a suggestion from the window) in a window (see
        ``stats``), oldest first. Each: ``t`` (start, s), ``t_peak``, ``end``, ``peak`` / ``mean`` (A), ``charge`` (C), ``duration`` (s).
        Events closer than ``min_gap`` s merge; events shorter than ``min_duration`` s are dropped."""
        st, a, b = self._span(seconds, t0, t1)
        if a is None:
            return []
        thr_ua = suggest_threshold(st, a, b) if threshold is None else float(threshold) * 1e6
        if thr_ua is None:
            return []
        return [{"t": p.t_start_ns / 1e9, "t_peak": p.t_peak_ns / 1e9, "end": p.t_end_ns / 1e9, "peak": p.peak_ua * 1e-6,
                 "mean": p.mean_ua * 1e-6, "charge": p.charge_uc * 1e-6, "duration": p.duration_s}
                for p in find_peaks(st, a, b, thr_ua, min_gap_s=float(min_gap), min_duration_s=float(min_duration))]

    def activity(self, seconds: Optional[float] = None, t0: Optional[float] = None, t1: Optional[float] = None,
                 threshold: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """Split a window (see ``stats``) into sleep and active periods. Returns ``threshold`` (A; automatic unless given), ``summary``
        (``{name: (value, unit)}`` as the Analysis card lists: sleep / active current, times, duty cycle ...) and ``periods`` (each:
        ``state``, ``t``, ``end`` (s), ``mean`` (A), ``charge`` (C), ``duration`` (s)); None without samples."""
        st, a, b = self._span(seconds, t0, t1)
        if a is None:
            return None
        res = segment_activity(st, a, b, threshold_ua=None if threshold is None else float(threshold) * 1e6)
        if res is None:
            return None
        return {"threshold": res.threshold_ua * 1e-6, "auto_threshold": res.auto_threshold, "note": res.note,
                "summary": {name: (q.value, q.unit) for name, q in res.summary()},
                "periods": [{"state": p.state, "t": p.t_start_ns / 1e9, "end": p.t_end_ns / 1e9, "mean": p.mean_ua * 1e-6,
                             "charge": p.charge_uc * 1e-6, "duration": p.duration_s} for p in res.periods]}

    @needs_connection
    def set_voltage(self, volts: float, mark: bool = True) -> float:
        """Set the supply voltage of the device under test (PPK2 in source mode: 0.8 .. 5 V; Arc: its range); the change is an event
        on the charts unless ``mark`` is False. Returns the voltage requested."""
        return device_call(self._mgr.set_source_voltage, self.id, float(volts) * 1000.0, mark) / 1000.0

    def voltage(self) -> Optional[float]:
        """The supply voltage last set, in volts (None when the device does not supply)."""
        v = self._stream().voltage_mv
        return None if v is None or self.mode != "source" else float(v) / 1000.0

    @needs_connection
    def power(self, on: bool) -> None:
        """Switch the supply of the device under test on or off (source mode)."""
        device_call(self._mgr.set_dut_power, self.id, bool(on))


# ------------------------------------------------------------------------------------------------------- UART
@dataclass(frozen=True)
class Line:
    """One line a UART received: ``seq`` (its number in the log), ``t`` (seconds on the session timeline), ``source`` (id), ``text``."""
    seq: int
    t: float
    source: str
    text: str
    flags: int = 0

    @property
    def notice(self) -> bool:
        """True for the application's own notices (``[connected: ...]``), not target output."""
        return bool(self.flags & FLAG_NOTICE)


class Uart(Device):
    """A UART log source: the lines of the target. The application only listens (it never writes to a UART)."""

    kind = S.KIND_UART

    def _log(self):
        log = self._host.ctx.live.log
        if log is None:
            raise DeviceError("There is no live log.")
        return log

    def mark(self) -> int:
        """A position in the log: pass it as ``since`` later to see only the lines that came after."""
        return int(self._log().end)

    def lines(self, since: Optional[int] = None, n: Optional[int] = None, notices: bool = False) -> List[Line]:
        """Lines of this UART, oldest first: from position ``since`` (see ``mark``) or the start of the retained log, at most the newest
        ``n``. ``notices`` adds the application's connect / disconnect notices."""
        self.spec
        log = self._log()
        mine = log.source_name_index(self.id)
        if mine < 0:
            return []
        out: List[Line] = []
        end = log.end
        lo = max(log.start, 0 if since is None else int(since))
        step = 4000
        hi = end
        while hi > lo:                                         # newest first, in blocks, until ``n`` lines are found
            a = max(lo, hi - step)
            t, s, f, tx = log.times(a, hi), log.source_indices(a, hi), log.flag_values(a, hi), log.texts(a, hi)
            block = [Line(a + k, int(t[k]) / 1e9, self.id, tx[k], int(f[k])) for k in range(len(tx)) if int(s[k]) == mine
                     and (notices or not int(f[k]) & FLAG_NOTICE)]
            out = block + out
            hi = a
            if n is not None and len(out) >= n:
                break
        return out[-n:] if n is not None else out

    def tail(self, n: int = 20) -> List[str]:
        """The text of the newest ``n`` lines."""
        return [ln.text for ln in self.lines(n=n)]

    @needs_connection
    def wait_for(self, pattern: str, timeout: Optional[float] = 10.0, regex: bool = False, since: Optional[int] = None) -> Line:
        """Wait for a line containing ``pattern`` (or matching it with ``regex``) among the lines that arrive from now on - or from
        position ``since``. Connects the UART first. Returns the line; raises ``TimeoutError``."""
        rx = re.compile(pattern if regex else re.escape(pattern))
        pos = self.mark() if since is None else int(since)

        def found():
            nonlocal pos
            end = self._log().end
            for ln in self.lines(since=pos):
                if rx.search(ln.text):
                    return ln
            pos = max(pos, end)
            return None
        return wait_until(found, timeout, raise_on_timeout=True, what=f"{pattern!r} on {self.name}")

    def fields(self) -> Dict[str, Optional[float]]:
        """The numbers found in this UART's lines (``temp=23.5``, JSON, CSV): the newest value of each field."""
        return {c.name: c.latest() for c in _channels.channels(kind="field", source=self.id)}


# --------------------------------------------------------------------------------------------- instruments
class Meter(Device):
    """A multimeter (OWON XDM1041, Keithley DMM6500): one channel, named after the function."""

    kind = S.KIND_METER

    def _command(self, name: str, *args):
        return device_call(self._mgr.instrument_command, self.id, name, *args)

    @property
    def functions(self) -> List[str]:
        """The measuring functions of this model (``VOLT:DC``, ``CURR:DC``, ``RES`` ...)."""
        if self.spec.meter().model == "dmm6500":
            from ..devices.keithley import DMM_FUNCTIONS
            return list(DMM_FUNCTIONS)
        from ..devices.instruments import XDM_FUNCTIONS
        return list(XDM_FUNCTIONS)

    @property
    def function(self) -> str:
        return str(self._mgr.instrument_state(self.id).get("function") or self.spec.meter().function)

    @needs_connection
    def set_function(self, function: str, range: str = "AUTO") -> None:
        """Choose what to measure (see ``functions``) and the range (``"AUTO"`` or the range value in the function's base unit)."""
        self._command("set_function", function, range)

    @needs_connection
    def set_speed(self, speed: str) -> None:
        """Reading speed: ``"F"`` fast, ``"M"`` middle, ``"L"`` slow."""
        self._command("set_speed", speed)

    def _latest(self):
        """(session ns, value) of the newest reading, whatever the channel is called now (its name follows the function)."""
        series = self._host.ctx.series(("live", self.id))
        last = series.latest() if series is not None else None
        return None if last is None else (int(last[0]), float(last[1][0]))

    @needs_connection(ready=lambda self: self._latest() is not None)
    def read(self) -> Optional[float]:
        """The newest reading (in the unit of the function), None before the first (connects the meter first)."""
        last = self._latest()
        return None if last is None else last[1]

    @needs_connection
    def measure(self, timeout: float = 5.0) -> float:
        """The next reading the meter delivers - one taken after the call, so a changed function is in it (connects the meter first).
        Raises ``TimeoutError``."""
        t_call = self._mgr.clock.now()

        def fresh():
            last = self._latest()
            return (last[1],) if last is not None and last[0] > t_call else None
        return wait_until(fresh, timeout, raise_on_timeout=True, what=f"a reading of {self.name}")[0]


class PowerSupply(Device):
    """A programmable power supply (OWON SPE6053, Korad KD3005P, East Tester ETP3000A series)."""

    kind = S.KIND_PSU

    @property
    def max_voltage(self) -> float:
        return float(self.spec.psu().limits()[0])

    @property
    def max_current(self) -> float:
        return float(self.spec.psu().limits()[1])

    @property
    def has_output_switch(self) -> bool:
        """False for the ETP supplies: their output is on while they are powered."""
        return self.spec.psu().output_switch()

    def status(self) -> Dict[str, Any]:
        """The last settings read from the supply: ``vset``, ``iset`` (setpoints), ``output`` (on / off) ..."""
        return self._mgr.instrument_state(self.id)

    @needs_connection
    def set_voltage(self, volts: float, mark: bool = True) -> float:
        """Set the output voltage (0 V .. the model's maximum); returns the voltage requested. An event on the charts unless ``mark`` is False."""
        return device_call(self._mgr.set_source_voltage, self.id, float(volts) * 1000.0, mark) / 1000.0

    @needs_connection
    def set_current_limit(self, amps: float, mark: bool = True) -> float:
        """Set the current limit (0 A .. the model's maximum); returns the limit as the supply took it."""
        return device_call(self._mgr.set_current_limit, self.id, float(amps), mark)

    @needs_connection
    def output(self, on: bool = True) -> None:
        """Switch the output on or off. A supply without an output switch refuses, with the reason."""
        device_call(self._mgr.set_dut_power, self.id, bool(on))

    @needs_connection(ready=lambda self: self.channel("V").latest() is not None)
    def voltage(self) -> Optional[float]:
        """The voltage the supply measures at its output, in volts (connects the supply first)."""
        return self.channel("V").latest()

    @needs_connection(ready=lambda self: self.channel("I").latest() is not None)
    def current(self) -> Optional[float]:
        """The current the supply measures, in amperes (connects the supply first)."""
        return self.channel("I").latest()

    @needs_connection(ready=lambda self: self.channel("P").latest() is not None)
    def power(self) -> Optional[float]:
        """The power the supply measures, in watts (connects the supply first)."""
        return self.channel("P").latest()


class Attenuator(Device):
    """A Mini-Circuits RC4DAT / RC8DAT programmable RF attenuator (4 or 8 channels, numbered from 1)."""

    kind = S.KIND_ATT

    def status(self) -> Dict[str, Any]:
        """``att`` (dB of every channel), ``channels``, ``max_db``, ``step_db``, ``model`` as the attenuator reported them."""
        return self._mgr.instrument_state(self.id)

    @property
    def channel_count(self) -> int:
        return int(self.status().get("channels") or S.att_model(self.spec.att().model).channels)

    @needs_connection
    def set(self, channel: int, db: float, mark: bool = True) -> float:
        """Set one channel (1 .. ``channel_count``) to ``db``; returns the attenuation the device took (snapped to its step)."""
        return device_call(self._mgr.set_attenuation, self.id, int(channel), float(db), mark)

    @needs_connection
    def set_all(self, db: float, mark: bool = True) -> float:
        """Set every channel to ``db``."""
        return device_call(self._mgr.set_attenuation, self.id, None, float(db), mark)

    @needs_connection
    def set_many(self, values: Dict[int, float]) -> Dict[int, float]:
        """Set several channels to different values in one command: ``set_many({1: 10, 2: 20.5})``; returns what each took."""
        return device_call(self._mgr.set_attenuations, self.id, dict(values))

    @needs_connection(ready=lambda self: bool(self.status().get("att")))
    def get(self) -> List[float]:
        """The attenuation of every channel in dB, as last read (connects the attenuator first)."""
        return [float(x) for x in (self.status().get("att") or [])]


class Chamber(Device):
    """A Vötsch VT 4002 climate chamber."""

    kind = S.KIND_CHAMBER

    def status(self) -> Dict[str, Any]:
        """``setpoint``, ``actual`` (°C), ``running``, ``error``, ``error_text``."""
        return self._mgr.instrument_state(self.id)

    @needs_connection(ready=lambda self: self.status().get("actual", math.nan) == self.status().get("actual", math.nan))
    def temperature(self) -> Optional[float]:
        """The chamber's actual temperature in °C (connects the chamber first)."""
        v = self.status().get("actual", math.nan)
        return None if v != v else float(v)

    @property
    def setpoint(self) -> Optional[float]:
        v = self.status().get("setpoint", math.nan)
        return None if v != v else float(v)

    @needs_connection
    def set_setpoint(self, celsius: float, mark: bool = True) -> float:
        """Write the setpoint (0.1 °C steps). A stopped chamber stays stopped: only ``start()`` starts it."""
        return device_call(self._mgr.set_chamber_setpoint, self.id, float(celsius), mark)

    @needs_connection
    def start(self) -> Dict[str, Any]:
        """Start the chamber (it then works towards its setpoint)."""
        return device_call(self._mgr.set_chamber, self.id, None, True)

    @needs_connection
    def stop(self) -> Dict[str, Any]:
        """Stop the chamber."""
        return device_call(self._mgr.set_chamber, self.id, None, False)

    @needs_connection
    def quit_error(self) -> None:
        """Acknowledge the chamber's active alarm."""
        device_call(self._mgr.instrument_command, self.id, "quit_error")


# ------------------------------------------------------------------------------------------------- function generators
class FuncGen(Device):
    """A function / arbitrary waveform generator (UNI-T UTG932E; channels numbered from 1). Connecting only reads: an output is switched on only
    by ``output(channel, True)`` or ``set(channel, output=True)``. The settings are keyword arguments of ``set`` (``wave``, ``frequency`` in Hz,
    ``amplitude``, ``offset``, ``phase``, ``duty``, ``mode`` ...: ``funcgen_settings`` lists them)."""

    kind = S.KIND_AWG

    def status(self) -> Dict[str, Any]:
        """What the generator reports: ``channels`` ({1: {...settings}, 2: ...}), ``system`` and ``info``, as last read."""
        return self._mgr.instrument_state(self.id)

    @property
    def channel_count(self) -> int:
        return int(self.status().get("count") or S.AWG_MODELS.get(self.spec.awg().model, {"channels": 2})["channels"])

    @needs_connection(ready=lambda self: bool(self.status().get("channels")))
    def channel(self, number: int) -> Dict[str, Any]:
        """The settings of one channel as last read (``wave``, ``frequency``, ``amplitude``, ``offset``, ``output`` ...; only the ones its
        waveform and mode use are kept up to date)."""
        ch = (self.status().get("channels") or {}).get(int(number))
        if ch is None:
            raise DeviceError(f"{self.name} has no channel {number} (it has 1 to {self.channel_count}).")
        return dict(ch)

    @needs_connection
    def set(self, channel: int, mark: bool = True, **settings) -> Dict[str, Any]:
        """Change settings of a channel in one go - ``set(1, wave="square", frequency=2500, amplitude=2.5, duty=30, output=True)`` - and return
        what the generator reports for them (it may limit a value). Waveforms: sine, square, pulse, ramp, arb, noise, dc; ``mode``: continue,
        am, fm, pm, fsk, line, log (a sweep). Switching an output and changing the waveform or frequency of a running channel are events
        (``mark=False`` leaves them out)."""
        return device_call(self._mgr.set_funcgen, self.id, int(channel), settings, mark)

    def output(self, channel: int, on: bool = True) -> bool:
        """Switch the output of a channel on or off; returns the state the generator reports."""
        return bool(self.set(channel, output=bool(on))["output"])

    def outputs_off(self) -> None:
        """Switch every output off."""
        for n in range(1, self.channel_count + 1):
            self.set(n, output=False)

    @needs_connection
    def system(self, **settings) -> Dict[str, Any]:
        """Settings of the generator itself: ``phase_mode`` (independent / synchronisation), ``counter`` (the frequency counter), ``lock``, ``beep``,
        ``brightness`` (10, 30, 50, 70, 90 or 100) and ``sleep``."""
        return device_call(self._mgr.set_funcgen_system, self.id, settings)

    def counter(self, timeout: float = 5.0) -> Optional[float]:
        """The frequency counter's reading in Hz (it is switched on first); None when there is no reading within ``timeout`` seconds."""
        self.system(counter=True)

        def have() -> bool:
            sysd = self.status().get("system") or {}
            return "counter_hz" in sysd and sysd["counter_hz"] == sysd["counter_hz"]
        wait_until(have, timeout=timeout)
        v = (self.status().get("system") or {}).get("counter_hz", math.nan)
        return None if v != v else float(v)

    @needs_connection
    def reset(self) -> Dict[str, Any]:
        """Factory settings (``*RST``): every output goes off and every setting returns to its default."""
        return device_call(self._mgr.reset_funcgen, self.id)


def funcgen_settings() -> Dict[str, str]:
    """The settings ``FuncGen.set`` takes: ``{name: the generator command it sends}``."""
    from ..devices.utg900e import CH_SETTINGS
    return {k: f":CHANnel<n>{cmd}" for k, (cmd, _t) in CH_SETTINGS.items()}


# ------------------------------------------------------------------------------------------------- oscilloscopes
class Scope(Device):
    """An oscilloscope (OWON VDS1022, Hantek 6022, Elan USBscope50, Tektronix DPO4034): settings, trigger, run control and frames."""

    kind = S.KIND_SCOPE

    def _command(self, name: str, *args):
        if name in ("run", "single", "force", "autoset"):          # (a frame the command brings may arrive before the script waits for it)
            store = self._host.ctx.live.scopes.get(self.id)
            last = store.latest() if store is not None else None
            if store is not None:
                store.script_frame_mark = -1 if last is None else last.seq
        return device_call(self._mgr.scope_command, self.id, name, *args)

    # ---- settings
    def status(self) -> Dict[str, Any]:
        """``run`` (run / stop / single), ``settings``, ``triggered``, ``status`` (trig'd / auto / wait / stop / roll), ``fps``,
        ``sample_rate``, ``roll``, ``frames``, ``seq``, ``busy``, ``connected``."""
        self.spec
        return self._mgr.scope_state(self.id)

    def settings(self) -> Dict[str, Any]:
        """The settings in force (``ScopeSettings.to_dict()``: ``channels``, ``timebase_s``, ``trigger``, ``multi`` ...)."""
        return copy.deepcopy(self.status()["settings"])

    @property
    def hardware(self) -> S.ScopeHardware:
        """What this scope model has: ``channels``, ``ranges``, ``rates``, ``couplings``, ``trigger_modes``, ``multi_modes`` ..."""
        return self.spec.scope().hw

    def set(self, **changes) -> Dict[str, Any]:
        """Change settings: a partial settings dict as keywords - ``set(timebase_s=1e-3)``, ``set(channels={"CH1": {"range_v": 5}})``,
        ``set(sample_rate=1e6)``. Works while disconnected too (saved, applied when the scope connects) and never connects it.
        Impossible settings raise ``DeviceError`` listing the reasons. Returns the settings in force."""
        return self._command("set_settings", changes)

    def channel_settings(self, channel: str = "CH1", **fields) -> Dict[str, Any]:
        """One channel's ``enabled``, ``coupling``, ``probe``, ``range_v``, ``offset``, ``invert``, ``label``, ``bandwidth``."""
        return self.set(channels={channel: fields})

    def timebase(self, per_div: Optional[float] = None, frame: Optional[float] = None, sample_rate: Optional[float] = None) -> Dict[str, Any]:
        """Seconds per division, the duration of a frame, or the sample rate (one of them)."""
        given = {k: v for k, v in (("time_per_div", per_div), ("timebase_s", frame), ("sample_rate", sample_rate)) if v is not None}
        if len(given) != 1:
            raise ScriptError("timebase() takes exactly one of per_div, frame, sample_rate")
        return self.set(**given)

    def trigger(self, source: Optional[str] = None, mode: Optional[str] = None, edge: Optional[str] = None, level: Optional[float] = None,
                level_low: Optional[float] = None, position: Optional[float] = None, sweep: Optional[str] = None,
                holdoff: Optional[float] = None, width: Optional[float] = None, compare: Optional[str] = None) -> Dict[str, Any]:
        """Trigger: ``source`` (CH1 / CH2 / EXT), ``mode`` (edge / slope / pulse), ``edge`` (``"rise"`` / ``"fall"``), ``level`` in V at the
        probe tip, ``position`` 0 .. 1 on the frame, ``sweep`` (auto / normal / once), ``holdoff`` and ``width`` in s, ``compare``
        (``">"`` / ``"="`` / ``"<"``). Only what is given changes."""
        given = {"source": source, "mode": mode, "condition": edge, "level": level, "level_low": level_low, "position": position,
                 "sweep": sweep, "holdoff_s": holdoff, "width_s": width, "compare": compare}
        return self.set(trigger={k: v for k, v in given.items() if v is not None})

    @needs_connection
    def multi(self, mode: str) -> Dict[str, Any]:
        """The MULTI port / reference output mode (``multi_modes`` of the hardware: ``trigger_out``, ``out_low``, ``out_high``,
        ``comp_off``, ``comp_on``)."""
        self._command("set_multi", mode)
        return self.settings()

    def reference_output(self, on: bool = True) -> Dict[str, Any]:
        """Switch the reference (COMP) square-wave output of a scope that has one (the USBscope50, 1 kHz) on or off."""
        if "comp_on" not in self.hardware.multi_modes:
            raise DeviceError(f"{self.name} has no reference output.", f"Its MULTI modes are: {', '.join(self.hardware.multi_modes) or 'none'}.")
        return self.multi("comp_on" if on else "comp_off")

    # ---- run control
    @needs_connection
    def run(self) -> str:
        """Start acquiring continuously (connects the scope first)."""
        return self._command("run")

    @needs_connection
    def stop(self) -> str:
        """Stop acquiring."""
        return self._command("stop")

    @needs_connection
    def single(self) -> str:
        """Acquire the next triggered frame, then stop."""
        return self._command("single")

    @needs_connection
    def force(self) -> None:
        """Force a trigger now."""
        self._command("force")

    @needs_connection
    def autoset(self) -> Dict[str, Any]:
        """Let the scope choose ranges, timebase and trigger for the signal; returns the settings it chose."""
        return self._command("autoset")

    @needs_connection
    def calibrate(self) -> bool:
        """The zero calibration (probes disconnected; takes up to minutes). It changes the scope's calibration: call it deliberately."""
        return self._command("calibrate")

    @needs_connection
    def read_flash(self) -> bytes:
        """The scope's flash contents (read only; scopes that have a flash)."""
        return self._command("read_flash")

    # ---- frames
    def _store(self):
        store = self._host.ctx.live.scopes.get(self.id)
        if store is None:
            raise DeviceError(f"{self.name} has no frame store.")
        return store

    def frame(self) -> Optional[ScopeFrame]:
        """The newest frame (a ``ScopeFrame``: ``channels`` = volts per channel, ``sample_rate``, ``trigger_index``, ``triggered``,
        ``times_s()``), None before the first."""
        return self._store().latest()

    @needs_connection
    def wait_frame(self, timeout: Optional[float] = 5.0, triggered: Optional[bool] = None) -> ScopeFrame:
        """Wait for a frame that arrives from now on - or that arrived since the last ``run()`` / ``single()`` / ``force()`` / ``autoset()``,
        so that ``single()`` then ``wait_frame()`` never misses the frame - (a ``triggered`` one when ``triggered`` is True); connects the
        scope first. Raises ``TimeoutError``."""
        store = self._store()
        last = store.latest()
        seq0 = -1 if last is None else last.seq
        mark = getattr(store, "script_frame_mark", None)
        if mark is not None:
            seq0 = min(seq0, mark)

        def got():
            f = store.latest()
            if f is not None and f.seq > seq0 and (triggered is None or f.triggered == triggered):
                store.script_frame_mark = None
                return f
            return None
        return wait_until(got, timeout, raise_on_timeout=True, what=f"a frame of {self.name}")

    def capture(self, n: int = 1, timeout: Optional[float] = 10.0) -> List[ScopeFrame]:
        """The next ``n`` frames."""
        return [self.wait_frame(timeout) for _ in range(int(n))]

    def eye(self, n: int = 20, channel: str = "CH1", bit_rate: Optional[float] = None, ui: int = 2, timeout: Optional[float] = 10.0, **options):
        """Capture the next ``n`` frames and return the eye diagram of ``channel`` - an ``ampersift.Eye``: its ``metrics()`` (eye height, width,
        jitter ...), ``density()`` and axes. ``bit_rate`` in bits per second is found from the edges when None; ``ui`` is how many unit intervals
        to draw; ``options`` are those of ``ampersift.eye`` (``x_bins``, ``y_bins``, ``voltage_range``, ``persistence``). Connects the scope first."""
        from .eyes import eye as _eye
        return _eye(self.capture(n, timeout), channel, bit_rate, ui, **options)

    def measure(self, channel: str = "CH1", kinds=None, frame: Optional[ScopeFrame] = None, hardware: bool = False) -> Dict[str, Any]:
        """Measurements of a channel of ``frame`` (default the newest): ``freq``, ``period``, ``pk2pk``, ``amplitude``, ``mean``, ``rms``,
        ``max``, ``min``, ... ``kinds`` selects some. With ``hardware`` the scope measures itself (models that can)."""
        if hardware:
            return self._hardware_measure(channel, kinds)
        f = frame or self.frame()
        if f is None:
            raise DeviceError(f"{self.name} has not delivered a frame yet.", "Run it first and wait_frame().")
        if channel not in f.channels:
            raise ScriptError(f"the frame has no channel {channel!r} (it has {', '.join(f.channels)})")
        return _scope_measure.measure_frame(f, channel, kinds)

    @needs_connection
    def _hardware_measure(self, channel: str, kinds) -> Dict[str, Any]:
        return self._command("measure", channel, list(kinds) if kinds else None)


# ------------------------------------------------------------------------------------------------------------------ LuxProbe
class LuxProbe(Device):
    """A LuxProbe: a camera that reads displays, lamps, dials, counters and clocks and publishes what it reads as *properties*.

    The profile says where the hardware plane is in the picture (four corners) and which regions of it are read by which decoder
    (``vision.decoders()``). Every numeric property is also a channel (``channels()``, ``channel(name)``), so recordings, widgets,
    sweeps and publishers see it like an instrument's reading; ``properties()`` has all of them with their text, unit, confidence and
    age. A region's rectangle is ``[x, y, w, h]`` in 0..1 of the plane."""

    kind = S.KIND_LUXPROBE

    # ---- what it reads
    def status(self) -> Dict[str, Any]:
        """``connected``, ``fps`` (pictures per second from the camera), ``process_fps``, ``latency_ms`` (analysis time of one picture),
        ``frames`` / ``analysed`` / ``dropped``, ``frame`` (picture size), ``plane``, ``source`` (the camera's name), ``error``,
        ``properties`` and ``rois`` (what each region read last)."""
        self.spec
        return copy.deepcopy(self._mgr.luxprobe_state(self.id))

    def properties(self) -> Dict[str, Dict[str, Any]]:
        """Every property as ``{name: {"value", "text", "unit", "type", "choices", "confidence", "valid", "t", "age", "message", "roi", "output"}}``:
        a region's primary reading is named after it, other outputs ``region.output`` (``"fault_led.color"``). ``valid`` says whether the newest picture
        gave a usable reading; ``value`` stays at the last good one, and ``age`` (seconds) says how old it is (None before the first good one). Empty while nothing has been read."""
        st = self.status()
        now = self._mgr.clock.now() / 1e9
        out = {}
        for name, p in (st.get("properties") or {}).items():
            q = dict(p)
            q["age"] = now - p["t"] if p.get("t") else None
            out[name] = q
        return out

    def regions(self) -> List[str]:
        """The names of the regions of the profile."""
        return [r["name"] for r in self.profile()["rois"]]

    @needs_connection(ready=lambda self: bool(self.status().get("properties")))
    def value(self, name: str):
        """The newest good value of a property (a number, a text, ``"on"`` / ``"off"`` / ``"blink"`` ...), None when it has never been read
        (connects the probe first). ``DeviceError`` when there is no such property."""
        props = self.status().get("properties") or {}
        if not props:                                                              # (connected a moment ago, no picture analysed yet)
            wait_until(lambda: self.status().get("properties"), FIRST_READING_S)
            props = self.status().get("properties") or {}
        if name not in props:
            raise DeviceError(f"{self.name} has no property {name!r}.", f"The properties are: {', '.join(props) or 'none yet (connect it and wait for a picture)'}.")
        return props[name]["value"]

    def _wait_property(self, name: str, ready: Callable[[Dict[str, Any]], bool], timeout: float, what: str) -> Dict[str, Any]:
        def check():
            p = (self.status().get("properties") or {}).get(name)
            return p if p is not None and ready(p) else None
        return wait_until(check, timeout, raise_on_timeout=True, what=what)

    @needs_connection
    def wait_for(self, name: str, value=None, timeout: float = 10.0) -> Dict[str, Any]:
        """Wait until a property has a usable reading and, with ``value``, until it equals it (a number, a text such as ``"on"``, or a function
        that takes the value and returns True); returns the property's dict (see ``properties``). Raises ``TimeoutError`` (connects the probe first)."""
        def ready(p):
            if not p["valid"]:
                return False
            if value is None:
                return True
            if callable(value):
                return bool(value(p["value"]))
            v = p["value"]
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                try:
                    return abs(float(v) - float(value)) < 1e-9
                except (TypeError, ValueError):
                    return False
            return str(v).lower() == str(value).lower() or p["text"].lower() == str(value).lower()
        return self._wait_property(name, ready, timeout, f"{name} of {self.name}" + ("" if value is None else f" to be {value!r}"))

    @needs_connection
    def wait_change(self, name: str, timeout: float = 10.0) -> Dict[str, Any]:
        """Wait until a property's reading differs from what it is now; returns its dict (connects the probe first). Raises ``TimeoutError``."""
        first = (self.status().get("properties") or {}).get(name)
        if first is None:
            raise DeviceError(f"{self.name} has no property {name!r} yet.", "Connect it and wait for a picture.")
        text = first["text"]
        return self._wait_property(name, lambda p: p["valid"] and p["text"] != text, timeout, f"{name} of {self.name} to change")

    # ---- the picture
    def _view(self):
        """``((sequence number, picture, time), newest result)``; waits a few seconds for the first picture of a probe that has only just connected."""
        wait_until(lambda: self._mgr.luxprobe_view(self.id)[0] is not None, FIRST_READING_S)
        return self._mgr.luxprobe_view(self.id)

    @needs_connection
    def frame(self):
        """The newest camera picture as a ``uint8`` array of shape ``(height, width, 3)`` (RGB), None when none came (connects the probe first and waits a few
        seconds for the first picture)."""
        latest, _result = self._view()
        return None if latest is None else latest[1]

    @needs_connection
    def snapshot(self, path=None, overlay: bool = False):
        """The newest picture, as an array (no ``path``) or saved as a PNG file at ``path`` (returns the path); with ``overlay`` the regions and the
        values read are drawn over it as they are on the panel in RUN mode (60 % opaque). Connects the probe first."""
        latest, result = self._view()
        if latest is None:
            raise DeviceError(f"{self.name} has not delivered a picture yet.", "Wait for it to run.")
        img = latest[1]
        if overlay or path is not None:
            from ..ui.luxprobe_overlay import render_picture
            cfg = probe_config(self.spec)
            qimg = self._host.call_gui(render_picture, img, result, cfg, overlay)
            if path is not None:
                from .paths import resolve_path, writing
                target = resolve_path(path)
                with writing(target):
                    if not self._host.call_gui(qimg.save, str(target), "PNG"):
                        raise ScriptError(f"cannot write the picture {target}")
                return str(target)
            from ..devices.luxprobe_sources import qimage_to_rgb
            return qimage_to_rgb(qimg)
        return img

    # ---- the profile
    def profile(self) -> Dict[str, Any]:
        """The profile as a dict (``ProbeConfig.to_dict()``): ``quad`` (the plane's four corners as shares of the picture, top-left, top-right,
        bottom-right, bottom-left, or None for the whole picture), ``plane`` (its size in pixels, or None), ``process_hz`` and ``rois`` (the regions)."""
        return probe_config(self.spec).to_dict()

    def set_profile(self, profile) -> Dict[str, Any]:
        """Use a whole profile: a dict as ``profile()`` gives it, a ``ProbeConfig`` or the path of a ``.luxprobe.json`` file. It is saved with the
        source and used at once by a running probe. ``DeviceError`` says what is wrong with a profile that cannot be used. Returns the profile as stored."""
        return device_call(self._mgr.luxprobe_command, self.id, "set_config", self._profile_dict(profile))

    def _profile_dict(self, profile) -> Dict[str, Any]:
        if isinstance(profile, ProbeConfig):
            return profile.to_dict()
        if isinstance(profile, (str, os.PathLike)):
            from .paths import resolve_path
            try:
                return ProbeConfig.load(resolve_path(profile)).to_dict()
            except ConfigError as exc:
                raise DeviceError(str(exc)) from None
        if isinstance(profile, dict):
            return copy.deepcopy(profile)
        raise ScriptError(f"a profile is a dict, a ProbeConfig or a path, not {type(profile).__name__}")

    def save_profile(self, path) -> str:
        """Write the profile to a ``.luxprobe.json`` file (it can be loaded into another probe, or on another computer); returns the path."""
        from .paths import resolve_path, writing
        target = resolve_path(path)
        with writing(target):
            probe_config(self.spec).save(target)
        return str(target)

    def load_profile(self, path) -> Dict[str, Any]:
        """Read a ``.luxprobe.json`` file and use it (``set_profile`` with its path)."""
        return self.set_profile(path)

    def _edit(self, change: Callable[[ProbeConfig], Any]):
        cfg = probe_config(self.spec)
        try:
            result = change(cfg)
            cfg.validate()
        except (ConfigError, ParamError) as exc:
            raise DeviceError(str(exc)) from None
        device_call(self._mgr.luxprobe_command, self.id, "set_config", cfg.to_dict())
        return result

    def set_corners(self, corners=None, plane=None) -> None:
        """Say where the hardware plane is in the picture: ``corners`` are four ``(x, y)`` points as shares of the picture (0..1), top-left,
        top-right, bottom-right, bottom-left (None: the whole picture). ``plane`` is the size ``(width, height)`` in pixels the plane is straightened
        to - give the real proportions of the front panel, a camera cannot tell them from the picture (None: from the corners)."""
        def change(cfg: ProbeConfig):
            cfg.quad = None if corners is None else [[float(x), float(y)] for x, y in corners]
            cfg.plane = None if plane is None else [int(plane[0]), int(plane[1])]
        self._edit(change)

    def add_region(self, name: str, rect, decoder: str = "seven_segment", params: Optional[Dict[str, Any]] = None, **settings) -> Dict[str, Any]:
        """Add a region: ``rect`` is ``[x, y, w, h]`` in 0..1 of the plane, ``decoder`` one of ``vision.decoders()`` with its settings in ``params``
        (``{"digits": 4}`` ...); ``settings`` are the region's own (``unit=``, ``scale=``, ``offset=``, ``polarity=``, ``threshold=``, ``accumulate=``, ``window_s=``,
        ``smoothing=``, ``on_change=``). Returns the region as stored (a mistake raises ``DeviceError`` naming the setting)."""
        def change(cfg: ProbeConfig):
            return cfg.add_roi(name, rect, decoder, params, **settings).to_dict()
        return self._edit(change)

    def set_region(self, name: str, rect=None, params: Optional[Dict[str, Any]] = None, **settings) -> Dict[str, Any]:
        """Change a region: a new ``rect``, decoder settings in ``params`` (merged into the old ones) and / or its own ``settings`` (see ``add_region``;
        ``decoder=`` and ``name=`` change them too). Returns the region as stored."""
        def change(cfg: ProbeConfig):
            roi = cfg.roi(name)
            if rect is not None:
                roi.rect = [float(v) for v in rect]
            for key, val in settings.items():
                if not hasattr(roi, key) or key in ("id", "params", "rect"):
                    raise ConfigError(f"a region has no setting {key!r}")
                setattr(roi, key, val)
            if params:
                roi.params = dict(roi.params, **params)
            roi.params = decoder_class(roi.decoder).resolve_params(roi.params)
            return roi.to_dict()
        return self._edit(change)

    def remove_region(self, name: str) -> None:
        """Delete a region."""
        self._edit(lambda cfg: cfg.remove_roi(name))

    @needs_connection
    def teach(self, region: str, **hint) -> Dict[str, Any]:
        """Teach a region's decoder from what the camera sees now (connects the probe first, which must have analysed a picture): the characters of
        an LCD (``text="12.34"``), the digits of a counter (``text="012345"``), a lamp's states (``state="on"``, ``color="green"``) or a dial's end
        stops (``point="min"`` / ``"max"``, or ``point="mark", value=5.0``). Returns what was learnt; it is stored in the profile."""
        return device_call(self._mgr.luxprobe_command, self.id, "teach", region, hint)

    # ---- the camera
    @needs_connection
    def controls(self) -> Dict[str, Any]:
        """The camera settings the source can change, with their values (none for most sources)."""
        return device_call(self._mgr.luxprobe_command, self.id, "set_controls", {})

    @needs_connection
    def set_controls(self, **values) -> Dict[str, Any]:
        """Change camera settings (exposure, gain ...) where the source supports them; returns the settings after the change."""
        return device_call(self._mgr.luxprobe_command, self.id, "set_controls", values)


CLASS_FOR_KIND = {S.KIND_PPK2: PowerSource, S.KIND_OTII: PowerSource, S.KIND_UART: Uart, S.KIND_METER: Meter, S.KIND_PSU: PowerSupply,
                  S.KIND_ATT: Attenuator, S.KIND_CHAMBER: Chamber, S.KIND_SCOPE: Scope, S.KIND_LUXPROBE: LuxProbe,
                  S.KIND_AWG: FuncGen}


# ------------------------------------------------------------------------------------------------ the lists
def _wrap(host: Host, spec: SourceSpec) -> Device:
    return CLASS_FOR_KIND[spec.kind](host, spec.id)


def _canon_kind(kind: str) -> str:
    k = str(kind).strip().lower()
    k = KIND_ALIASES.get(k, k)
    if k not in S.KIND_LABELS:
        raise ScriptError(f"unknown device kind {kind!r}; the kinds are {', '.join(S.KIND_LABELS)}")
    return k


def devices(kind: Optional[str] = None) -> List[Device]:
    """Every source, in the order of the source list; ``kind`` (``"ppk2"``, ``"uart"``, ``"meter"``, ``"psu"``, ``"attenuator"``,
    ``"chamber"``, ``"scope"``, ``"otii"``, ``"luxprobe"``) narrows it."""
    host = current_host()
    want = None if kind is None else _canon_kind(kind)
    return [_wrap(host, s) for s in list(host.ctx.manager.specs.values()) if want is None or s.kind == want]


def device(name=None, kind: Optional[str] = None) -> Device:
    """One source by name or id (``device("PPK A")``); with no name, the only one of ``kind`` (an error when there are none or several)."""
    if isinstance(name, Device):
        return name
    pool = devices(kind)
    label = S.KIND_LABELS[_canon_kind(kind)].lower() if kind else "device"
    listing = ", ".join(f"{d.name!r} ({d.kind_label.lower()})" for d in devices()) or "none"
    if name is None:
        if len(pool) == 1:
            return pool[0]
        if not pool:
            hint = f"Add one with add_device({kind!r}, simulated=True)." if kind else "Add one with add_device()."
            raise DeviceError(f"There is no {label} (the devices are: {listing}).", hint)
        raise DeviceError(f"There are {len(pool)} {label}s: {', '.join(repr(d.name) for d in pool)}.", "Give the name.")
    for d in pool:
        if d.id == name or d.name == name:
            return d
    low = [d for d in pool if d.name.lower() == str(name).lower()]
    if len(low) == 1:
        return low[0]
    raise DeviceError(f"There is no {label} named {name!r} (the devices are: {listing}).")


def _typed(kind: str, cls):
    def pick(name=None):
        d = device(name, kind)
        if not isinstance(d, cls):
            raise DeviceError(f"{d.name} is not a {S.KIND_LABELS[kind].lower()}.")
        return d
    pick.__name__ = {S.KIND_PPK2: "ppk2", S.KIND_OTII: "otii", S.KIND_UART: "uart", S.KIND_METER: "meter", S.KIND_PSU: "psu",
                     S.KIND_ATT: "attenuator", S.KIND_CHAMBER: "chamber", S.KIND_SCOPE: "scope", S.KIND_LUXPROBE: "luxprobe",
                     S.KIND_AWG: "funcgen"}[kind]
    pick.__doc__ = (f"The {S.KIND_LABELS[kind]} called ``name`` (or the only one) as a ``{cls.__name__}``; ``DeviceError`` when there is "
                    "none, several, or ``name`` is not one.")
    return pick


ppk2 = _typed(S.KIND_PPK2, PowerSource)
otii = _typed(S.KIND_OTII, PowerSource)
uart = _typed(S.KIND_UART, Uart)
meter = _typed(S.KIND_METER, Meter)
psu = _typed(S.KIND_PSU, PowerSupply)
attenuator = _typed(S.KIND_ATT, Attenuator)
chamber = _typed(S.KIND_CHAMBER, Chamber)
scope = _typed(S.KIND_SCOPE, Scope)
luxprobe = _typed(S.KIND_LUXPROBE, LuxProbe)
funcgen = _typed(S.KIND_AWG, FuncGen)


def _unique_name(mgr, base: str) -> str:
    taken = {s.name for s in mgr.specs.values()}
    if base not in taken:
        return base
    n = 2
    while f"{base} {n}" in taken:
        n += 1
    return f"{base} {n}"


def add_device(kind: str, name: Optional[str] = None, simulated: bool = False, connect: bool = False, sim: Optional[dict] = None,
               reuse: bool = False, **params) -> Device:
    """Add a source (nothing is connected unless ``connect``). ``kind`` as in ``devices``; ``simulated`` makes a simulated device that
    needs no hardware; ``sim`` overrides the simulation's scenario (``sleep_ua``, ``period_s``, ``seed`` ... of ``SimParams``); the other
    keywords are the kind's settings (``port=``, ``model=``, ``host=`` ...; unknown ones raise ``ScriptError`` naming the valid ones).
    The new source appears in the sidebar. Returns its handle. ``reuse=True`` is for a script that runs again and again: a source of this
    kind that is already there is returned - its settings untouched, and connected when ``connect`` - instead of a second one being made.
    With a ``name`` that is the source of that name; without one it is the one with the default name (``"Sim Scope"``), else the first
    source of this kind that is simulated like the one asked for (so a renamed one, or one of several left by earlier runs, is found).
    A name taken by a source of another kind still raises."""
    host = current_host()
    mgr = host.ctx.manager
    k = _canon_kind(kind)
    _check_params(k, params)
    base = name or ("Sim " if simulated else "") + DEFAULT_NAMES[k]
    if reuse:
        specs = [s for s in mgr.specs.values() if s.kind == k]
        have = next((s for s in specs if s.name == base), None)
        if have is None and not name:
            have = next((s for s in specs if bool(s.simulated) == bool(simulated)), None)
        if have is not None:
            dev = _wrap(host, have)
            if connect:
                dev.connect()
            return dev
    if name and name in {s.name for s in mgr.specs.values()}:
        raise ScriptError(f"there is already a device named {name!r}")
    used = [s.color for s in mgr.specs.values()]
    spec = SourceSpec.new(k, name or _unique_name(mgr, base), S.next_color(k, used), bool(simulated), **params)
    if simulated and k == S.KIND_OTII:
        spec.params.setdefault("power_on_start", True)
    if simulated and k in (S.KIND_PPK2, S.KIND_UART):
        n = len(mgr.specs)
        spec.sim = S.SimParams(seed=n + 1, sleep_ua=3.2 * (1 + 6 * (n % 3)), period_s=1.0 + 0.4 * (n % 3)).to_dict()
    if sim:
        unknown = sorted(set(sim) - {f.name for f in dataclasses.fields(S.SimParams)})
        if unknown:
            raise ScriptError(f"unknown simulation setting(s): {', '.join(unknown)}")
        spec.sim = dict(spec.sim, **sim)
    host.call_gui(_add_spec, host.ctx, spec)
    dev = _wrap(host, spec)
    if connect:
        dev.connect()
    return dev


def _add_spec(ctx, spec: SourceSpec) -> None:
    ctx.manager.add(spec)
    _announce(ctx)


def remove_device(dev) -> None:
    """Disconnect and delete a source (a handle, a name or an id)."""
    device(dev).remove()


def connect_all(wait: bool = False, timeout: float = 10.0) -> List[Device]:
    """Connect every source. With ``wait`` the call returns when all run (``DeviceError`` for the first that cannot)."""
    devs = devices()
    for d in devs:
        d._mgr.connect(d.id)
    if wait:
        for d in devs:
            d.wait_connected(timeout)
    return devs


def disconnect_all() -> None:
    """Disconnect every source."""
    current_host().ctx.manager.disconnect_all()
    check_stop()
