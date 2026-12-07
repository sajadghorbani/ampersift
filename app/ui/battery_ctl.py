"""``BatteryController``: the one battery simulation of the application, shared by all the Battery panels.

It owns what the panels have in common - the library, the selected model, the setup (which instrument is the battery, where the
temperature comes from, the initial state) and the running simulation - and connects the Qt-free simulator (``app/battery``) to
the application's devices: the supply is driven through ``SourceManager.set_source_voltage``, the load current comes from the
instrument's own current stream, the temperature from any instrument channel that measures °C.
"""
from __future__ import annotations

import math
from collections import deque
from pathlib import Path
from typing import Callable, Deque, Dict, List, Optional, Tuple

import numpy as np
from PyQt6 import QtCore

from ..battery.engine import BatteryEngine, BatteryState
from ..battery.library import Library
from ..battery.model import BatteryModel
from ..battery.runner import BatterySimRunner, InstrumentLimits, LoadSample
from ..core.errors import VoltageControlError
from ..core.events import KIND_EXTERNAL, Event
from ..devices.manager import SourceManager
from ..devices.otii import OTII_MAX_A, OTII_MAX_V, OTII_MIN_V
from ..devices.specs import KIND_OTII, KIND_PPK2, KIND_PSU, SourceSpec
from .context import AppContext

SETTINGS_KEY = "battery_sim"
DEFAULTS: Dict[str, object] = {
    "model": "hcb-cp502440", "source": "", "temp": "manual", "temp_manual_c": 23.0,
    "initial_mode": "soc", "initial_value": 100.0,          # soc: %, used: mAh already drawn, voltage: open-circuit volts
    "load_mode": "current", "dut_min_v": 0.0, "time_scale": 1.0, "end_action": "off", "power_on_start": True,
    "est_window_s": 300.0,
}
TEMP_STALE_S = 15.0
MARK_EVERY_MV = 50.0
INITIAL_MODES = (("soc", "State of charge (%)"), ("used", "Capacity already used (mAh)"), ("voltage", "Open-circuit voltage (V)"))


class BatteryStartError(RuntimeError):
    pass


def format_duration(s: float) -> str:
    """Compact duration for a runtime read-out: ``mm:ss``, ``h:mm:ss`` or ``N d hh h``."""
    if s is None or not math.isfinite(s):
        return "—"
    s = max(0.0, s)
    if s > 3650 * 86400:
        return "> 10 years"
    if s >= 48 * 3600:
        d, rem = divmod(int(s), 86400)
        return f"{d} d {rem // 3600:02d} h"
    if s >= 3600:
        h, rem = divmod(int(s), 3600)
        return f"{h}:{rem // 60:02d}:{rem % 60:02d}"
    return f"{int(s) // 60:02d}:{int(s) % 60:02d}"


class BatteryController(QtCore.QObject):
    changed = QtCore.pyqtSignal()                 # the model or the setup changed
    run_state_changed = QtCore.pyqtSignal(str)    # idle / running / paused / depleted / error

    def __init__(self, ctx: AppContext, library: Optional[Library] = None) -> None:
        super().__init__()
        self.ctx = ctx
        # the user's models live next to the settings file (so a test or a portable install keeps its own library)
        self.library = library or Library(user_path=Path(ctx.settings.path).parent / "batteries")
        saved = ctx.settings.data.get(SETTINGS_KEY)
        self.cfg: Dict[str, object] = dict(DEFAULTS)
        if isinstance(saved, dict):
            self.cfg.update({k: v for k, v in saved.items() if k in DEFAULTS})
        self.runner: Optional[BatterySimRunner] = None
        self._preview: Optional[BatteryEngine] = None
        self._preview_key: tuple = ()
        self._last_state = "idle"
        self._last_marked_mv: Optional[float] = None
        self.error_text = ""
        self.events: Deque[Tuple[float, str, str, str]] = deque(maxlen=300)     # (run time s, kind, text, source)
        self._ev_state: Dict[str, object] = {}
        self.events_changed_n = 0
        if self.library.get(str(self.cfg["model"])) is None and self.library.all():
            self.cfg["model"] = self.library.all()[0].id

    # ------------------------------------------------------------------ model and setup
    def model(self) -> Optional[BatteryModel]:
        return self.library.get(str(self.cfg["model"]))

    def select_model(self, mid: str) -> None:
        if mid != self.cfg["model"] and self.library.get(mid) is not None and not self.running:
            self.cfg["model"] = mid
            self._persist()

    def set_config(self, **kw) -> None:
        changed = False
        for k, v in kw.items():
            if k in DEFAULTS and self.cfg.get(k) != v:
                self.cfg[k] = v
                changed = True
        if changed:
            self._persist()
            if self.runner is not None and self.runner.active:           # the settings that may change while running
                self.runner.set_manual_temp(float(self.cfg["temp_manual_c"]))
                self.runner.set_load_mode(str(self.cfg["load_mode"]))

    def _persist(self) -> None:
        self.ctx.settings.data[SETTINGS_KEY] = dict(self.cfg)
        try:
            self.ctx.settings.save()
        except OSError:
            pass
        self._preview = None
        self.changed.emit()

    def library_changed(self) -> None:
        if self.library.get(str(self.cfg["model"])) is None and self.library.all():
            self.cfg["model"] = self.library.all()[0].id
        self._preview = None
        self.changed.emit()

    # ------------------------------------------------------------------ devices
    @property
    def manager(self) -> SourceManager:
        return self.ctx.manager

    def instruments(self) -> List[Tuple[str, str, str]]:
        """(id, name, kind) of every source that can act as a battery."""
        return [(s.id, s.name, s.kind) for s in self.manager.specs.values() if s.kind in (KIND_PPK2, KIND_OTII, KIND_PSU)]

    def spec(self) -> Optional[SourceSpec]:
        return self.manager.specs.get(str(self.cfg["source"]))

    def limits_for(self, spec: SourceSpec) -> InstrumentLimits:
        if spec.kind == KIND_PSU:
            v, a = spec.psu().limits()
            return InstrumentLimits(spec.name, 0.0, float(v), float(a), 1.0, "bench supply")
        if spec.kind == KIND_OTII:
            return InstrumentLimits(spec.name, OTII_MIN_V, OTII_MAX_V, float(min(OTII_MAX_A, spec.otii().max_current_a)), 1.0, "Otii Arc")
        return InstrumentLimits(spec.name, 0.8, 5.0, 1.0, 1.0, "PPK2 source mode")

    def temperature_sources(self) -> List[Tuple[str, str]]:
        """(id, label): the manual value and every instrument channel that measures °C."""
        out = [("manual", "Manual temperature")]
        live = self.ctx.live
        for sid in live.series_ids():
            st = live.series.get(sid)
            if st is None:
                continue
            for i, ch in enumerate(st.channels):
                if ch.unit == "°C":
                    out.append((f"series:{sid}:{i}", f"{live.source_name(sid)} · {ch.name}"))
        return out

    def temperature_reading(self) -> Tuple[Optional[float], str]:
        """(°C or None, where it came from) for the selected temperature input."""
        tid = str(self.cfg["temp"])
        manual = float(self.cfg["temp_manual_c"])
        if tid == "manual" or not tid.startswith("series:"):
            return manual, "manual"
        try:
            _kind, sid, idx = tid.split(":")
            st = self.ctx.live.series.get(sid)
            name = self.ctx.live.source_name(sid)
            if st is None:
                return None, f"{name}: not available"
            latest = st.latest()
            if latest is None:
                return None, f"{name}: no reading yet"
            t_ns, row = latest
            age = (self.manager.clock.now() - t_ns) / 1e9
            v = float(row[int(idx)])
            if not math.isfinite(v):
                return None, f"{name}: no value"
            if age > TEMP_STALE_S:
                return None, f"{name}: last reading {age:.0f} s ago"
            return v, name
        except (ValueError, IndexError):
            return None, "temperature source not available"

    # ------------------------------------------------------------------ initial state
    def initial_soc(self, eng: BatteryEngine, temp_c: float) -> Tuple[float, str]:
        """(state of charge 0..1, note) from the configured initial state."""
        mode, val = str(self.cfg["initial_mode"]), float(self.cfg["initial_value"])
        if mode == "used":
            q = eng.q_ref_mah(float(eng.model.get("capacity_ref_ma", 1.0)), temp_c)
            return max(0.0, min(1.0, 1.0 - val / q)), ""
        if mode == "voltage":
            lo, hi = 0.0, 1.0
            if val >= eng.open_voltage(0.0, temp_c):
                return 1.0, "the voltage is at or above the fresh cell's: starting full"
            if val <= eng.open_voltage(1.0, temp_c):
                return 0.0, "the voltage is at or below the empty cell's: starting empty"
            for _ in range(40):
                mid = 0.5 * (lo + hi)
                if eng.open_voltage(mid, temp_c) > val:
                    lo = mid
                else:
                    hi = mid
            return 1.0 - 0.5 * (lo + hi), ""
        return max(0.0, min(1.0, val / 100.0)), ""

    def make_engine(self, temp_c: float) -> BatteryEngine:
        model = self.model()
        if model is None:
            raise BatteryStartError("No battery model is selected.")
        eng = BatteryEngine(model, 1.0, temp_c, dut_min_v=float(self.cfg["dut_min_v"]))
        soc, _note = self.initial_soc(eng, temp_c)
        eng.reset(soc, temp_c)
        return eng

    def preview(self) -> Optional[BatteryState]:
        """The state a run would start from (shown while idle)."""
        key = (str(self.cfg["model"]), self.cfg["initial_mode"], self.cfg["initial_value"], self.cfg["dut_min_v"], self.cfg["temp_manual_c"],
               id(self.model()))
        if self._preview is None or key != self._preview_key:
            try:
                temp, _ = self.temperature_reading()
                self._preview = self.make_engine(temp if temp is not None else float(self.cfg["temp_manual_c"]))
            except (ValueError, BatteryStartError):
                self._preview = None
            self._preview_key = key
        return self._preview.state if self._preview is not None else None

    # ------------------------------------------------------------------ running
    @property
    def running(self) -> bool:
        return self.runner is not None and self.runner.active

    @property
    def state(self) -> str:
        return self.runner.state if self.runner is not None else "idle"

    def problems(self) -> List[str]:
        """What stops a run from starting."""
        out: List[str] = []
        model = self.model()
        if model is None:
            return ["No battery model is selected."]
        out += model.problems()
        sp = self.spec()
        if sp is None:
            out.append("Choose the instrument that will act as the battery.")
            return out
        if sp.kind == KIND_PPK2 and sp.ppk2().mode != "source":
            out.append(f"{sp.name} is in Ampere Meter mode; it must be in Source Voltage mode to act as a battery "
                       "(Device Control ▸ Settings).")
        h = self.manager.snapshot().get(sp.id)
        if h is None or h.state.value != "running":
            out.append(f"{sp.name} is not connected: start it in Device Control first.")
        lim = self.limits_for(sp)
        if model.get("cutoff_v") is not None and model.get("v_nominal") is not None and model.get("v_nominal") > lim.max_v:
            out.append(f"The battery's {model.get('v_nominal'):g} V is above what {sp.name} can output ({lim.max_v:g} V).")
        return out

    def start(self) -> None:
        if self.running:
            return
        bad = self.problems()
        if bad:
            raise BatteryStartError("\n".join(bad))
        sp = self.spec()
        assert sp is not None
        temp, _src = self.temperature_reading()
        if temp is None:
            temp = float(self.cfg["temp_manual_c"])
        eng = self.make_engine(temp)
        lim = self.limits_for(sp)
        mgr, sid = self.manager, sp.id
        self._last_marked_mv = None
        self.error_text = ""
        holder: Dict[str, object] = {}

        def apply(mv: int) -> None:
            mark = self._last_marked_mv is None or abs(mv - self._last_marked_mv) >= MARK_EVERY_MV
            mgr.set_source_voltage(sid, mv, mark=bool(mark))
            if mark:
                self._last_marked_mv = float(mv)

        def depleted() -> None:
            now = mgr.clock.now()
            st = eng.state
            mgr.session.events.add(Event(t_ns=now, kind=KIND_EXTERNAL, label=f"Battery empty ({st.v_term:.2f} V)", source_id=sid,
                                         color="#f0506e", data={"battery": {"depleted": True, "used_mah": st.used_mah}}))
            if str(self.cfg["end_action"]) == "off":
                mgr.set_dut_power(sid, False)

        read_load = self._load_reader(sp, holder)
        runner = BatterySimRunner(eng, read_load, lambda: self.temperature_reading()[0], apply, lim, on_depleted=depleted,
                                  update_s=0.25, lag_s=self._lag_for(sp), time_scale=float(self.cfg["time_scale"]),
                                  load_mode=str(self.cfg["load_mode"]), est_window_s=float(self.cfg["est_window_s"]),
                                  manual_temp_c=float(self.cfg["temp_manual_c"]))
        holder["runner"] = runner
        holder["base_ns"] = mgr.clock.now()
        # the cell's no-load voltage goes on the pins before the DUT is powered
        try:
            apply(int(round(max(lim.min_v, min(lim.max_v, eng.state.v_term)) * 1000)))
            if bool(self.cfg["power_on_start"]):
                mgr.set_dut_power(sid, True)
        except VoltageControlError as exc:
            hint = getattr(exc, "hint", "")
            raise BatteryStartError(f"{exc}\n{hint}" if hint else str(exc)) from exc
        mgr.session.events.add(Event(t_ns=mgr.clock.now(), kind=KIND_EXTERNAL, source_id=sid, color="#35d07f",
                                     label=f"Battery simulation: {self.model().name}",
                                     data={"battery": {"model": self.model().id, "soc": eng.state.soc}}))
        self.runner = runner
        self.events.clear()
        self._ev_state = {"soc_step": int(eng.state.soc * 20), "temp": temp, "load": None, "flags": ()}
        self.log("start", f"Simulation started: {self.model().name} on {sp.name}", "Simulator")
        runner.start()
        self._last_state = "running"
        self.run_state_changed.emit("running")

    @staticmethod
    def _lag_for(sp: SourceSpec) -> float:
        return 0.7 if sp.kind == KIND_PSU else 0.5 if sp.kind == KIND_OTII else 0.15

    def _load_reader(self, sp: SourceSpec, holder: Dict[str, object]) -> Callable[[float, float], Optional[LoadSample]]:

        def ns_of(t: float) -> int:
            r = holder.get("runner")
            paused = r.paused_total_s if r is not None else 0.0
            return int(holder["base_ns"] + (t + paused) * 1e9)                  # type: ignore[operator]

        if sp.kind == KIND_PSU:
            def read_psu(a: float, b: float) -> Optional[LoadSample]:
                st = self.ctx.live.series.get(sp.id)
                if st is None:
                    return None
                idx = next((i for i, c in enumerate(st.channels) if c.name == "I"), None)
                if idx is None:
                    return None
                _t, mean, lo, hi = st.window(ns_of(a), ns_of(b), idx, max_points=100000)
                ok = mean[~np.isnan(mean)]
                if len(ok) == 0:
                    return None
                return LoadSample(float(np.mean(ok)), float(np.nanmax(hi)), len(ok))
            return read_psu

        def read_power(a: float, b: float) -> Optional[LoadSample]:
            stream = self.ctx.live.streams.get(sp.id)
            if stream is None:
                return None
            w = stream.stats(ns_of(a), ns_of(b))
            if w is None or w.n_valid <= 0 or not math.isfinite(w.mean_ua):
                return None
            return LoadSample(max(0.0, w.mean_ua) * 1e-6, max(0.0, w.max_ua) * 1e-6, int(w.n_valid))
        return read_power

    def stop(self) -> None:
        if self.runner is not None and self.runner.active:
            self.runner.stop(join=False)
            self.log("stop", "Simulation stopped (the supply keeps its voltage)", "Simulator")

    def reset(self) -> None:
        """Stop and forget the run: the panels show the initial state again."""
        if self.runner is not None and self.runner.active:
            self.runner.stop(join=True)
        self.runner = None
        self._last_state = "idle"
        self.events.clear()
        self.events_changed_n += 1
        self.run_state_changed.emit("idle")
        self.changed.emit()

    def log(self, kind: str, text: str, source: str = "") -> None:
        t = self.runner.engine.elapsed_s if self.runner is not None else 0.0
        self.events.appendleft((t, kind, text, source))
        self.events_changed_n += 1

    def pause_resume(self) -> None:
        r = self.runner
        if r is None:
            return
        if r.state == r.RUNNING:
            r.pause()
            self.log("pause", "Simulation paused", "Simulator")
        elif r.state == r.PAUSED:
            r.resume()
            self.log("start", "Simulation resumed", "Simulator")

    def progress(self) -> Optional[dict]:
        return self.runner.progress() if self.runner is not None else None

    def poll(self) -> None:
        """Called by the panels' refresh: announces a change of the run state (a finished or failed run)."""
        st = self.state
        if st != self._last_state:
            self._last_state = st
            if st == "error" and self.runner is not None:
                self.error_text = self.runner.error
                self.log("error", f"Stopped by an error: {self.error_text}", "Simulator")
            elif st == "depleted":
                self.log("warn", "Battery empty: the DUT supply was " + ("switched off" if self.cfg["end_action"] == "off" else "left as it is"), "Simulator")
            self.run_state_changed.emit(st)
        if self.runner is not None and self.runner.state == "running":
            self._log_changes(self.runner.progress())

    def _log_changes(self, p: dict) -> None:
        """Turn what changed since the last look into events: temperature, load, state of charge, new warnings."""
        s = self._ev_state
        temp = p["temp_c"]
        if abs(temp - float(s.get("temp", temp))) >= 1.0:
            s["temp"] = temp
            self.log("temp", f"Temperature updated {temp:.1f} °C", "Sensor" if str(self.cfg["temp"]) != "manual" else "Manual")
        load = p["mean_a"]
        last = s.get("load")
        if p["span_s"] >= 5.0:
            if last is None:
                s["load"] = load
            elif abs(load - last) > max(0.4 * last, 5e-6):
                s["load"] = load
                self.log("load", f"Average load changed to {load * 1e3:.3g} mA", "DUT")
        step = int(p["soc"] * 20)                       # every 5 % of charge
        if step < int(s.get("soc_step", step)):
            s["soc_step"] = step
            est = p["estimate"]
            rem = f" | Est. runtime: {format_duration(est.seconds)}" if est is not None else ""
            self.log("soc", f"SoC: {p['soc'] * 100:.0f}% | Remaining: {p['remaining_mah']:.0f} mAh{rem}", "Battery")
        flags = tuple(p["flags"])
        for f in flags:
            if f not in s.get("flags", ()):
                self.log("warn", f, "Simulator")
        s["flags"] = flags

    def history(self) -> List[Tuple[float, float, float, float, float, float]]:
        return list(self.runner.history) if self.runner is not None else []

    def shutdown(self) -> None:
        self.stop()


def controller(ctx: AppContext) -> BatteryController:
    """The application's battery controller (created on first use, one per context)."""
    ctl = getattr(ctx, "_battery_controller", None)
    if ctl is None:
        ctl = BatteryController(ctx)
        ctx._battery_controller = ctl            # type: ignore[attr-defined]
    return ctl
