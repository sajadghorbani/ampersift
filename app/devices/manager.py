"""SourceManager: owns source configs and workers; per-source lifecycle control.

Any source can be connected, disconnected, reconfigured or removed at any time
without touching the others.
"""
from __future__ import annotations

import threading
from typing import Dict, List, Optional

from ..analysis.rules import PatternRule, RuleEngine
from ..core.errors import AcquisitionError, ErrorRecord, HealthSnapshot, SourceState, VoltageControlError
from ..core.events import KIND_EXTERNAL, Event
from ..storage.power_stream import PowerStream
from ..storage.scope_store import ScopeStore
from ..storage.series_stream import SeriesStream
from ..storage.session import Session, SourceInfo
from .log_hub import LogHub
from .instruments import instrument_channels
from .otii import OTII_MAX_V, OTII_MIN_V
from .luxprobe import LuxProbeWorker
from .specs import (INSTRUMENT_KINDS, KIND_ATT, KIND_AWG, KIND_CHAMBER, KIND_OTII, KIND_PPK2, KIND_PSU, KIND_UART, NO_OUTPUT_SWITCH,
                    POWER_KINDS, SCOPE_KINDS, VISION_KINDS, SourceSpec)
from .workers import OtiiWorker, PowerWorker, ScalarWorker, ScopeWorker, SourceWorker, UartWorker

WATCHDOG_PERIOD_S = 1.0
UNRESPONSIVE_S = 8.0

SCOPE_COMMANDS = ("set_settings", "run", "stop", "single", "force", "autoset", "calibrate", "set_multi", "read_flash", "measure")
LUXPROBE_COMMANDS = ("set_config", "teach", "set_controls")
SCOPE_COMMAND_TIMEOUT_S = {"autoset": 30.0, "calibrate": 300.0, "read_flash": 10.0, "measure": 30.0}
_SCOPE_EVENTS = {"run": ("Run", "#35d07f"), "stop": ("Stop", "#ff5d73"), "single": ("Single", "#3b8bff"),
                 "autoset": ("Autoset", "#ffd23f"), "calibrate": ("Calibrated", "#a66cff")}


class SourceManager:
    def __init__(self, session: Session, rules: Optional[List[PatternRule]] = None) -> None:
        self.session = session
        self.clock = session.clock
        self.specs: Dict[str, SourceSpec] = {}
        self.workers: Dict[str, SourceWorker] = {}
        self._lock = threading.RLock()
        self.rule_engine = RuleEngine(rules or [])
        self.hub = LogHub(session.log, session.events, self.clock, session.errors, self.rule_engine)  # type: ignore[arg-type]
        self.hub.start()
        self._wd_stop = threading.Event()
        self._wd = threading.Thread(target=self._watchdog, name="watchdog", daemon=True)
        self._wd.start()
        self._unresponsive: set = set()

    # ------------------------------------------------------------------ specs
    def set_rules(self, rules: List[PatternRule]) -> None:
        self.rule_engine.set_rules(rules)

    @staticmethod
    def _has_log(spec: SourceSpec) -> bool:
        """Whether this source feeds the session's log store (a UART source or an Otii capturing its UART log).

        The Otii UART log is only available on the native paths (direct Arc serial, or ``otii_core.exe``); the Otii
        application's automation API exposes no log read, so ``connection = app`` never yields log lines."""
        if spec.kind == KIND_UART:
            return True
        if spec.kind != KIND_OTII or spec.simulated:
            return False
        from .otii_direct import CONNECTION_APP
        p = spec.otii()
        return bool(p.uart_log) and p.connection != CONNECTION_APP

    def add(self, spec: SourceSpec) -> SourceSpec:
        with self._lock:
            if spec.id in self.specs:
                raise ValueError(f"duplicate source id {spec.id}")
            self.specs[spec.id] = spec
            self.session.register_source(SourceInfo(spec.id, spec.kind, spec.name, spec.color, logs=self._has_log(spec)))
            self.session.health_for(spec.id, spec.nominal_rate_hz)
            if spec.kind in POWER_KINDS:
                self._ensure_stream(spec)
            elif spec.kind in INSTRUMENT_KINDS + VISION_KINDS:
                self._ensure_series(spec)
            elif spec.kind in SCOPE_KINDS:
                self._ensure_scope(spec)
        return spec

    def _ensure_scope(self, spec: SourceSpec) -> ScopeStore:
        """The frame store of an oscilloscope source (kept when the source is reconfigured)."""
        p = spec.scope()
        meta = {"kind": spec.kind, "model": p.model, "simulated": spec.simulated, "record_frames": p.record_frames,
                "record_fps": p.record_fps}
        existing = self.session.scopes.get(spec.id)
        if existing is not None:
            existing.name, existing.color = spec.name, spec.color
            existing.meta.update(meta)
            return existing
        store = ScopeStore(spec.id, spec.name, color=spec.color, meta=meta)
        self.session.add_scope(store)
        return store

    def _ensure_series(self, spec: SourceSpec, channels: Optional[List] = None) -> SeriesStream:
        """The reading store of a multimeter / power supply / LuxProbe source (kept when the source is reconfigured). ``channels`` are the ones the
        source will record (default: what its settings say); a LuxProbe whose regions changed gets its channels renamed, or a new store when
        their number changed."""
        existing = self.session.series.get(spec.id)
        channels = instrument_channels(spec) if channels is None else channels
        if existing is not None and len(existing.channels) == len(channels):
            existing.name, existing.color = spec.name, spec.color
            if spec.kind in VISION_KINDS and [c.to_dict() for c in existing.channels] != [c.to_dict() for c in channels]:
                existing.set_channels(channels, self.clock.now())
            return existing
        series = SeriesStream(spec.id, spec.name, channels, color=spec.color, retention_s=self.session.retention_s * 5,
                              meta={"kind": spec.kind, "simulated": spec.simulated})
        self.session.add_series(series)
        return series

    def _ensure_stream(self, spec: SourceSpec) -> PowerStream:
        existing = self.session.streams.get(spec.id)
        rate = spec.nominal_rate_hz
        v_mv, basis = (None, None)
        if spec.kind == KIND_PPK2:
            v_mv, basis = spec.ppk2().energy_basis()
        elif spec.kind == KIND_OTII:
            v_mv, basis = spec.otii().main_voltage_v * 1000.0, "set"
        if existing is not None and abs(existing.rate_hz - rate) < 1e-6:
            existing.voltage_mv, existing.voltage_basis = v_mv, basis
            existing.voltage_initial_mv = v_mv
            existing.name, existing.color = spec.name, spec.color
            if spec.kind == KIND_PPK2:
                existing.meta.update(mode=spec.ppk2().mode, simulated=spec.simulated)
            return existing
        stream = PowerStream(spec.id, spec.name, rate, retention_s=self.session.retention_s, with_logic=spec.kind == KIND_PPK2,
                             voltage_mv=v_mv, voltage_basis=basis, color=spec.color,
                             meta={"mode": spec.ppk2().mode if spec.kind == KIND_PPK2 else "source", "simulated": spec.simulated})
        self.session.add_stream(stream)
        return stream

    def update_spec(self, spec: SourceSpec) -> None:
        """Apply new settings. A running source is restarted; other sources are untouched."""
        with self._lock:
            old = self.specs.get(spec.id)
            if old is None:
                raise KeyError(spec.id)
            was_running = spec.id in self.workers and self.workers[spec.id].is_alive()
        if was_running:
            self.disconnect(spec.id)
        with self._lock:
            self.specs[spec.id] = spec
            has_log = self._has_log(spec)
            self.session.update_source(spec.id, name=spec.name, color=spec.color, logs=has_log)
            if has_log and self.session.log is not None:
                self.session.log.register_source(spec.id)
            self.session.health_for(spec.id).nominal_rate_hz = spec.nominal_rate_hz
            if spec.kind in POWER_KINDS:
                self._ensure_stream(spec)
            elif spec.kind in INSTRUMENT_KINDS + VISION_KINDS:
                self._ensure_series(spec)
            elif spec.kind in SCOPE_KINDS:
                self._ensure_scope(spec)
        if was_running:
            self.connect(spec.id)

    def remove(self, source_id: str) -> None:
        self.disconnect(source_id)
        with self._lock:
            self.specs.pop(source_id, None)
        self.session.remove_source(source_id)

    # ------------------------------------------------------------- lifecycle
    def connect(self, source_id: str) -> None:
        with self._lock:
            spec = self.specs[source_id]
            w = self.workers.get(source_id)
            if w is not None and w.is_alive():
                return
            health = self.session.health_for(source_id, spec.nominal_rate_hz)
            if spec.kind == KIND_PPK2:
                stream = self._ensure_stream(spec)
                worker: SourceWorker = PowerWorker(spec, self.clock, self.session.errors, health, stream)
            elif spec.kind == KIND_OTII:
                worker = OtiiWorker(spec, self.clock, self.session.errors, health, self._ensure_stream(spec), self.hub)
            elif spec.kind in INSTRUMENT_KINDS:
                worker = ScalarWorker(spec, self.clock, self.session.errors, health, self._ensure_series(spec))
            elif spec.kind in VISION_KINDS:
                worker = LuxProbeWorker(spec, self.clock, self.session.errors, health, self._ensure_series(spec), self.session.events,
                                        lambda chans, spec=spec: self._ensure_series(spec, chans))
            elif spec.kind in SCOPE_KINDS:
                worker = ScopeWorker(spec, self.clock, self.session.errors, health, self._ensure_scope(spec))
            else:
                self.session.log.register_source(spec.id)       # type: ignore[union-attr]
                worker = UartWorker(spec, self.clock, self.session.errors, health, self.hub)
            self.workers[source_id] = worker
            health.set_state(SourceState.CONNECTING, self.clock.now())
            worker.start()

    def disconnect(self, source_id: str, timeout: float = 15.0) -> None:
        with self._lock:
            w = self.workers.pop(source_id, None)
        if w is None:
            return
        w.request_stop()
        w.join(timeout)
        if w.is_alive():
            self.session.errors.record(ErrorRecord(self.clock.now(), source_id, "error", "stop_timeout",
                                                   "Worker did not stop in time", "It will be abandoned."))
        self.session.health_for(source_id).set_state(SourceState.IDLE, self.clock.now())

    # ------------------------------------------------------------- supply control (source mode)
    def _power_worker(self, source_id: str):
        """(spec, worker) of a source that can drive a voltage and is connected: a PPK2 in source mode or a power supply."""
        spec = self.specs.get(source_id)
        if spec is None or spec.kind not in (KIND_PPK2, KIND_PSU, KIND_OTII):
            raise VoltageControlError("Only a PPK2, an Otii Arc or a power supply can drive a supply voltage.")
        if spec.kind == KIND_PPK2 and spec.ppk2().mode != "source":
            raise VoltageControlError(f"{spec.name} is in ampere mode and does not drive a voltage.",
                                      hint="Switch it to Source Voltage mode in Device Control ▸ Settings (Apply restarts it).")
        w = self.workers.get(source_id)
        if w is None or not w.is_alive() or self.session.health_for(source_id).state != SourceState.RUNNING:
            raise VoltageControlError(f"{spec.name} is not connected.", hint="Connect the device first.")
        return spec, w

    def set_source_voltage(self, source_id: str, mv: float, mark: bool = True) -> int:
        """Set the PPK2 output voltage now (800-5000 mV). The step is remembered for energy figures and, with ``mark``,
        drawn as an event on every chart. Returns the voltage actually requested (integer mV)."""
        spec, w = self._power_worker(source_id)
        mv = int(round(mv))
        psu = spec.kind == KIND_PSU
        if psu:
            lo, hi = 0, int(spec.psu().limits()[0] * 1000)
        elif spec.kind == KIND_OTII:
            lo, hi = int(OTII_MIN_V * 1000), int(OTII_MAX_V * 1000)
        else:
            lo, hi = 800, 5000
        if not lo <= mv <= hi:
            raise VoltageControlError(f"{mv / 1000:.2f} V is outside the range of {spec.name} "
                                      f"({lo / 1000:g}-{hi / 1000:g} V).")
        try:
            if psu:
                w.command("set_voltage", mv / 1000.0)
            elif spec.kind == KIND_OTII:
                w.command("set_main_voltage", mv / 1000.0)
            else:
                w.command("set_source_voltage", mv)
        except VoltageControlError:
            raise
        except AcquisitionError as exc:
            raise VoltageControlError(str(exc), hint=getattr(exc, "hint", ""))
        now = self.clock.now()
        stream = self.session.streams.get(source_id)
        if stream is not None:
            stream.note_voltage(now, mv)
        if mark:
            self.session.events.add(Event(t_ns=now, kind=KIND_EXTERNAL, label=f"{mv / 1000:.2f} V", source_id=source_id,
                                          color="#ff9f43", data={"voltage_mv": mv, "voltage_step": True}))
        return mv

    def set_dut_power(self, source_id: str, on: bool) -> None:
        """Switch a PPK2's / Arc's DUT supply or a power supply's output. A supply model without an output switch is never
        asked to switch: the call is refused with the reason."""
        sp = self.specs.get(source_id)
        if sp is not None and sp.kind == KIND_PSU and not sp.psu().output_switch():
            raise VoltageControlError(NO_OUTPUT_SWITCH)
        spec, w = self._power_worker(source_id)
        try:
            w.command("set_output" if spec.kind == KIND_PSU else "set_dut_power", bool(on))
        except AcquisitionError as exc:
            raise VoltageControlError(str(exc), hint=getattr(exc, "hint", ""))
        if spec.kind == KIND_PSU:
            self.session.events.add(Event(t_ns=self.clock.now(), kind=KIND_EXTERNAL, label="Output on" if on else "Output off",
                                          source_id=source_id, color="#35d07f" if on else "#ff5d73",
                                          data={"output": bool(on)}))
        elif self.session.streams.get(source_id) is not None and not on:
            self.session.events.add(Event(t_ns=self.clock.now(), kind=KIND_EXTERNAL, label="DUT off", source_id=source_id,
                                          color="#ff5d73", data={"dut_power": False}))
        elif on:
            self.session.events.add(Event(t_ns=self.clock.now(), kind=KIND_EXTERNAL, label="DUT on", source_id=source_id,
                                          color="#35d07f", data={"dut_power": True}))

    # ------------------------------------------------------------- bench instruments
    def instrument_command(self, source_id: str, name: str, *args):
        """Run a command of a connected instrument (``set_function``, ``set_speed``, ``set_voltage``, ``set_current``,
        ``set_output`` (refused by a supply without an output switch); a chamber's ``set_setpoint``, ``set_run``, ``quit_error``)
        on its worker thread and return the driver's answer."""
        spec = self.specs.get(source_id)
        if spec is None or spec.kind not in INSTRUMENT_KINDS + (KIND_OTII,):
            raise VoltageControlError("This source is not a bench instrument.")
        w = self.workers.get(source_id)
        if w is None or not w.is_alive() or self.session.health_for(source_id).state != SourceState.RUNNING:
            raise VoltageControlError(f"{spec.name} is not connected.", hint="Connect the instrument first.")
        try:
            return w.command(name, *args)
        except AcquisitionError as exc:
            raise VoltageControlError(str(exc), hint=getattr(exc, "hint", ""))

    def set_attenuation(self, source_id: str, channel: Optional[int], db: float, mark: bool = True) -> float:
        """Set one channel (``channel`` 1 to the model's channel count) or, with ``channel`` None, all channels of an attenuator; the
        change is an event (``mark`` False leaves it out, e.g. for the steps of a ramp)."""
        spec = self.specs.get(source_id)
        if spec is None or spec.kind != KIND_ATT:
            raise VoltageControlError("This source is not an attenuator.")
        if channel is None:
            got = self.instrument_command(source_id, "set_all", float(db))
            label = f"all {got:g} dB"
        else:
            got = self.instrument_command(source_id, "set_attenuation", int(channel), float(db))
            label = f"CH{channel} {got:g} dB"
        if mark:
            self.session.events.add(Event(t_ns=self.clock.now(), kind=KIND_EXTERNAL, label=label, source_id=source_id,
                                          color="#a66cff", data={"attenuation_db": got, "channel": channel}))
        return got

    def set_funcgen(self, source_id: str, channel: int, changes: Dict[str, object], mark: bool = True) -> Dict[str, object]:
        """Change settings of one channel of a function generator in one go (``changes``: ``{"wave": "sine", "frequency": 1e3, "amplitude": 2,
        "output": True ...}``, the keys of ``devices.utg900e.CH_SETTINGS``); returns what the instrument reports for them afterwards.
        Switching an output and changing the waveform or frequency are events (``mark`` False leaves them out, e.g. for the steps of a ramp)."""
        spec = self.specs.get(source_id)
        if spec is None or spec.kind != KIND_AWG:
            raise VoltageControlError("This source is not a function generator.")
        if not changes:
            raise VoltageControlError("Nothing to set: give at least one setting.")
        from .utg900e import describe
        got = self.instrument_command(source_id, "set_channel", int(channel), dict(changes))
        state = {**self.instrument_state(source_id).get("channels", {}).get(int(channel), {}), **got}      # (the answer is newer than the published state)
        on = bool(state.get("output"))
        if mark and ("output" in changes or (on and any(k in changes for k in ("wave", "frequency", "amplitude", "mode")))):
            label = f"CH{channel} {'on' if on else 'off'}: {describe({**state, 'output': True})}" if on else f"CH{channel} off"
            self.session.events.add(Event(t_ns=self.clock.now(), kind=KIND_EXTERNAL, label=label, source_id=source_id,
                                          color="#35d07f" if on else "#ff5d73", data={"funcgen": {"channel": int(channel), **{k: got[k] for k in got if k in changes}}}))
        return got

    def set_funcgen_system(self, source_id: str, changes: Dict[str, object]) -> Dict[str, object]:
        """Change settings of the generator itself (``phase_mode``, ``counter``, ``lock``, ``beep``, ``brightness``, ``sleep``)."""
        spec = self.specs.get(source_id)
        if spec is None or spec.kind != KIND_AWG:
            raise VoltageControlError("This source is not a function generator.")
        if not changes:
            raise VoltageControlError("Nothing to set: give at least one setting.")
        return self.instrument_command(source_id, "set_system", dict(changes))

    def reset_funcgen(self, source_id: str) -> dict:
        """Factory settings for a function generator (``*RST``: the outputs go off). An event."""
        spec = self.specs.get(source_id)
        if spec is None or spec.kind != KIND_AWG:
            raise VoltageControlError("This source is not a function generator.")
        got = self.instrument_command(source_id, "reset")
        self.session.events.add(Event(t_ns=self.clock.now(), kind=KIND_EXTERNAL, label="Generator reset", source_id=source_id, color="#ff9f43",
                                      data={"funcgen": {"reset": True}}))
        return got

    def set_current_limit(self, source_id: str, amps: float, mark: bool = True) -> float:
        """Set a power supply's current limit now (0 A to its model's maximum); returns the limit as the supply took it. With ``mark``
        the change is an event."""
        spec = self.specs.get(source_id)
        if spec is None or spec.kind != KIND_PSU:
            raise VoltageControlError("Only a power supply has a current limit.")
        hi = spec.psu().limits()[1]
        if not 0.0 <= float(amps) <= hi:
            raise VoltageControlError(f"{float(amps):g} A is outside the range of {spec.name} (0-{hi:g} A).")
        got = float(self.instrument_command(source_id, "set_current", float(amps)))
        if mark:
            self.session.events.add(Event(t_ns=self.clock.now(), kind=KIND_EXTERNAL, label=f"Limit {got:.3f} A", source_id=source_id,
                                          color="#ff9f43", data={"current_limit_a": got}))
        return got

    def set_attenuations(self, source_id: str, values: Dict[int, float]) -> Dict[int, float]:
        """Set several channels of an attenuator to different values in one command; returns {channel: dB taken}. One event."""
        spec = self.specs.get(source_id)
        if spec is None or spec.kind != KIND_ATT:
            raise VoltageControlError("This source is not an attenuator.")
        if not values:
            raise VoltageControlError("Nothing to set: give at least one channel.")
        got = self.instrument_command(source_id, "set_many", {int(k): float(v) for k, v in values.items()})
        label = ", ".join(f"CH{c} {v:g}" for c, v in sorted(got.items())) + " dB"
        self.session.events.add(Event(t_ns=self.clock.now(), kind=KIND_EXTERNAL, label=label, source_id=source_id, color="#a66cff",
                                      data={"attenuation_db": got}))
        return got

    def set_chamber(self, source_id: str, setpoint_c: Optional[float] = None, run: Optional[bool] = None, mark: bool = True) -> dict:
        """Set the setpoint and / or start (``run`` True) or stop (False) a climate chamber, in one frame; returns its state
        (``setpoint``, ``actual``, ``running``, ``error``, ``error_text``). A setpoint alone keeps the chamber's start bit; only
        ``run=True`` starts it. The changes are events (``mark`` False leaves out the setpoint event, e.g. for the steps of a ramp)."""
        spec = self.specs.get(source_id)
        if spec is None or spec.kind != KIND_CHAMBER:
            raise VoltageControlError("This source is not a climate chamber.")
        if setpoint_c is None and run is None:
            raise VoltageControlError("Nothing to set: give a setpoint or run / stop.")
        lo, hi = spec.chamber().limits()
        if setpoint_c is not None and not lo <= float(setpoint_c) <= hi:
            raise VoltageControlError(f"{float(setpoint_c):g} °C is outside the range of {spec.name} ({lo:g} to {hi:g} °C).",
                                      hint="The limits are set in the chamber's settings.")
        state = self.instrument_command(source_id, "apply", None if setpoint_c is None else float(setpoint_c), run)
        now = self.clock.now()
        if setpoint_c is not None and mark:
            self.session.events.add(Event(t_ns=now, kind=KIND_EXTERNAL, label=f"Setpoint {round(float(setpoint_c), 1):.1f} °C",
                                          source_id=source_id, color="#ff9f43",
                                          data={"chamber": {"setpoint_c": round(float(setpoint_c), 1)}}))
        if run is not None:
            self.session.events.add(Event(t_ns=now, kind=KIND_EXTERNAL, label="Chamber started" if run else "Chamber stopped",
                                          source_id=source_id, color="#35d07f" if run else "#ff5d73", data={"chamber": {"run": bool(run)}}))
        return state

    def set_chamber_setpoint(self, source_id: str, c: float, mark: bool = True) -> float:
        """Write a chamber's setpoint only (the start bit stays as it is, so a stopped chamber stays stopped); returns the
        setpoint as written (0.1 °C steps). This is what a temperature program calls for every step."""
        self.set_chamber(source_id, setpoint_c=c, mark=mark)
        return round(float(c), 1)

    def instrument_state(self, source_id: str) -> dict:
        """The last known settings of an instrument (function / speed, set voltage / current limit / output state, a chamber's
        setpoint / actual / running / error)."""
        w = self.workers.get(source_id)
        return dict(getattr(w, "state", {}) or {}) if w is not None else {}

    # ------------------------------------------------------------- oscilloscopes
    def scope_command(self, source_id: str, name: str, *args):
        """Run an oscilloscope command on its worker thread and return the answer:

        * ``set_settings(changes: dict)`` -> the full settings dict (a partial ``ScopeSettings.to_dict()``; also ``sample_rate``
          or ``time_per_div``); works while disconnected too (the settings are saved in the spec and applied on connect);
        * ``run()`` / ``stop()`` / ``single()`` -> the run state; ``force()``; ``autoset()`` -> the settings dict it chose;
        * ``calibrate()`` -> True (probes disconnected; takes up to a few minutes); ``set_multi(mode)`` -> the MULTI mode
          ("trigger_out", "out_low", "out_high"); ``read_flash()`` -> the flash contents (bytes; the flash is never written);
          ``measure(source, kinds)`` -> ``{kind: (value or None, unit)}`` measured by the scope itself (scopes that have measurements).

        The settings that result are saved in the source's spec. Run / Stop / Single / Autoset / Calibrate and a change of
        the MULTI output are events; other setting changes are not. Raises ``VoltageControlError`` (message + ``hint``) when
        the source is not a connected scope or the command is refused."""
        spec = self.specs.get(source_id)
        if spec is None or spec.kind not in SCOPE_KINDS:
            raise VoltageControlError("This source is not an oscilloscope.")
        if name not in SCOPE_COMMANDS:
            raise VoltageControlError(f"Unknown oscilloscope command {name!r}.")
        w = self.workers.get(source_id)
        connected = w is not None and w.is_alive() and self.session.health_for(source_id).state in (SourceState.RUNNING,
                                                                                                     SourceState.STALLED)
        if name == "set_settings" and not connected:
            try:
                new = spec.scope().acquisition().merge(args[0] if args else {})
            except ValueError as exc:
                raise VoltageControlError(str(exc))
            spec.params["settings"] = new.to_dict()
            return new.to_dict()
        if not connected:
            raise VoltageControlError(f"{spec.name} is not connected.", hint="Connect the oscilloscope first.")
        old_multi = w.settings.multi
        try:
            result = w.command(name, *args, timeout=SCOPE_COMMAND_TIMEOUT_S.get(name, 6.0))
        except ValueError as exc:
            raise VoltageControlError(str(exc))
        except AcquisitionError as exc:
            raise VoltageControlError(str(exc), hint=getattr(exc, "hint", ""))
        finally:
            spec.params["settings"] = w.settings.to_dict()
        now = self.clock.now()
        ev = _SCOPE_EVENTS.get(name)
        if ev is not None:
            self.session.events.add(Event(t_ns=now, kind=KIND_EXTERNAL, label=ev[0], source_id=source_id, color=ev[1],
                                          data={"scope": {"command": name}}))
        new_multi = w.settings.multi
        if new_multi != old_multi and new_multi in ("out_low", "out_high"):
            self.session.events.add(Event(t_ns=now, kind=KIND_EXTERNAL, label="MULTI high" if new_multi == "out_high" else "MULTI low",
                                          source_id=source_id, color="#ff9f43", data={"scope": {"multi": new_multi}}))
        return result

    def scope_state(self, source_id: str) -> dict:
        """An oscilloscope's state: ``run`` ("run" | "stop" | "single"), ``settings`` (ScopeSettings dict), ``triggered`` (last frame
        triggered: True / False, None before the first frame and in roll mode), ``status`` ("trig'd" | "auto" | "wait" | "stop" |
        "roll"), ``fps`` (frames per second measured), ``sample_rate`` (Sa/s), ``roll`` (roll mode active), ``frames`` (frames
        acquired), ``seq`` (number of the last frame), ``busy`` (a calibration runs), ``connected``. A source that is not
        connected reports its saved settings with ``run`` "stop"."""
        spec = self.specs.get(source_id)
        w = self.workers.get(source_id)
        if isinstance(w, ScopeWorker) and w.is_alive():
            return dict(w.state)
        if spec is None or spec.kind not in SCOPE_KINDS:
            return {}
        s = spec.scope().acquisition()
        store = self.session.scopes.get(source_id)
        return {"run": "stop", "settings": s.to_dict(), "triggered": None, "status": "stop", "fps": 0.0, "sample_rate": s.sample_rate,
                "roll": s.roll_active, "frames": store.frames_total if store is not None else 0, "seq": 0, "busy": False,
                "connected": False}

    # ------------------------------------------------------------- LuxProbe (camera)
    def luxprobe_command(self, source_id: str, name: str, *args):
        """Run a LuxProbe command and return the answer:

        * ``set_config(profile: dict)`` -> the profile as stored: the four corners of the hardware plane and the regions (``luxprobe.ProbeConfig``
          as a dict); works while disconnected too (it is saved in the source's settings and used at connect), and a connected probe uses it at once;
        * ``teach(region: str, hint: dict)`` -> the settings the region's decoder learnt (``{"text": "12.5"}``, ``{"state": "on"}``, ``{"point": "min"}``),
          stored in the profile; needs a connected probe that has analysed a picture;
        * ``set_controls(values: dict)`` -> the camera's settings after the change (exposure ...), when the source has any.

        Raises ``VoltageControlError`` (message + ``hint``) when the source is not a LuxProbe, the command is not known, the profile or the teaching is
        refused or the probe is not connected."""
        spec = self.specs.get(source_id)
        if spec is None or spec.kind not in VISION_KINDS:
            raise VoltageControlError("This source is not a LuxProbe.")
        if name not in LUXPROBE_COMMANDS:
            raise VoltageControlError(f"Unknown LuxProbe command {name!r}.")
        w = self.workers.get(source_id)
        connected = isinstance(w, LuxProbeWorker) and w.is_alive() and self.session.health_for(source_id).state in (SourceState.RUNNING, SourceState.STALLED)
        if name == "set_config":
            from ..luxprobe import ConfigError, ProbeConfig
            try:
                stored = ProbeConfig.from_dict(args[0] if args else {}).to_dict()
            except ConfigError as exc:
                raise VoltageControlError(str(exc), hint="See docs/LUXPROBE.md for the profile.")
            spec.params["probe"] = stored
            if connected:
                try:
                    w.command("set_config", stored)
                except (ValueError, RuntimeError) as exc:
                    raise VoltageControlError(str(exc))
            else:
                self._ensure_series(spec)
            return stored
        if not connected:
            raise VoltageControlError(f"{spec.name} is not connected.", hint="Connect the LuxProbe first.")
        try:
            result = w.command(name, *args, timeout=10.0)
        except (ValueError, RuntimeError) as exc:                      # (a teaching or a camera setting that was refused)
            raise VoltageControlError(str(exc))
        except AcquisitionError as exc:
            raise VoltageControlError(str(exc), hint=getattr(exc, "hint", ""))
        if name == "teach":
            spec.params["probe"] = result["probe"]
            return result["updates"]
        return result

    def luxprobe_state(self, source_id: str) -> dict:
        """A LuxProbe's state: ``connected``, ``fps`` (pictures per second from the camera), ``process_fps``, ``latency_ms`` (analysis time of a picture),
        ``frames`` / ``analysed`` / ``dropped``, ``frame`` (picture size), ``plane``, ``source`` (the camera's name ...), ``properties`` (name -> value,
        text, unit, type, confidence, valid, t, message) and ``rois`` (name -> reading); a probe that is not connected reports empty properties."""
        spec = self.specs.get(source_id)
        w = self.workers.get(source_id)
        if isinstance(w, LuxProbeWorker) and w.is_alive() and w.state:
            return {**w.state, "connected": True}
        if spec is None or spec.kind not in VISION_KINDS:
            return {}
        return {"connected": False, "fps": 0.0, "process_fps": 0.0, "latency_ms": 0.0, "frames": 0, "analysed": 0, "dropped": 0, "frame": None, "plane": None,
                "source": {}, "properties": {}, "rois": {}, "seq": 0, "t": 0.0, "error": ""}

    def luxprobe_view(self, source_id: str):
        """``((sequence number, picture, session time ns), newest result)`` of a connected LuxProbe - what its panel draws; ``(None, None)`` before
        the first picture or when it is not connected. The picture is a read-only ``uint8`` RGB array."""
        w = self.workers.get(source_id)
        return w.view() if isinstance(w, LuxProbeWorker) and w.is_alive() else (None, None)

    def reconnect(self, source_id: str) -> None:
        with self._lock:
            w = self.workers.get(source_id)
        if w is not None and w.is_alive():
            w.request_reconnect()
        else:
            self.connect(source_id)

    def connect_all(self) -> None:
        for sid in list(self.specs):
            self.connect(sid)

    def disconnect_all(self) -> None:
        ids = list(self.workers)
        for sid in ids:                       # signal all first so they stop in parallel
            w = self.workers.get(sid)
            if w:
                w.request_stop()
        for sid in ids:
            self.disconnect(sid)

    def is_active(self, source_id: str) -> bool:
        w = self.workers.get(source_id)
        return w is not None and w.is_alive()

    # --------------------------------------------------------------- status
    def snapshot(self) -> Dict[str, HealthSnapshot]:
        now = self.clock.now()
        return {sid: self.session.health_for(sid).snapshot(now) for sid in list(self.specs)}

    def _watchdog(self) -> None:
        while not self._wd_stop.wait(WATCHDOG_PERIOD_S):
            now = self.clock.now()
            for sid, w in list(self.workers.items()):
                if not w.is_alive() or getattr(w, "busy", False):
                    continue
                age = (now - w.heartbeat_ns) / 1e9
                if age > UNRESPONSIVE_S and sid not in self._unresponsive:
                    self._unresponsive.add(sid)
                    self.session.errors.record(ErrorRecord(
                        now, sid, "error", "unresponsive",
                        f"{self.specs[sid].name}: worker has not responded for {age:.0f} s",
                        "A driver call may be blocked. Unplug the device or disconnect this source."))
                elif age <= UNRESPONSIVE_S and sid in self._unresponsive:
                    self._unresponsive.discard(sid)

    def shutdown(self) -> None:
        self.disconnect_all()
        self._wd_stop.set()
        self.hub.stop()
