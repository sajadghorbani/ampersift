"""Power States card: the distinct currents a PPK2 / Arc device runs in - sleep, listen, transmit ... - how long it stays in each, how often, and what
share of the charge and energy each costs; a battery life from the average; and an A / B comparison against a result pinned earlier.

The analysis is ``analysis/power_states.py`` (scripts: ``ampersift.power``); it runs on a worker thread (``run_task``) and the card follows a live
window - the last 10 s, 60 s or 10 min - re-analysing a couple of times a second at most, or the window selected in a chart, or everything retained.
"""
from __future__ import annotations

import time
from typing import Dict, List, Optional

import numpy as np
import pyqtgraph as pg
from PyQt6 import QtCore, QtGui, QtWidgets

from ...analysis import power_states as ps
from ...core.units import format_quantity
from ...storage.export import export_table_csv
from ..chartkit import fill_device_menu
from ..context import AppContext, SourceRef
from ..theme import BG, BLUE, ORANGE, mono_font
from ..workers import run_task
from .base import Panel

Qt = QtCore.Qt
WINDOWS = (("Last 10 s", "10s"), ("Last 60 s", "60s"), ("Last 10 min", "10min"), ("All data", "all"), ("Chart selection", "selection"))
WINDOW_S = {"10s": 10.0, "60s": 60.0, "10min": 600.0}
MAX_STATES = (2, 3, 4, 5, 6, 8)
MIN_STAYS_MS = (0.1, 0.5, 2.0, 10.0)
EVERY_S = 1.5                                   # a live window is analysed again at most this often
DEFAULTS = {"window": "60s", "max_states": 6, "min_stay_ms": 0.5, "capacity_mah": 220.0, "usable_pct": 85.0, "self_discharge_pct": 0.0, "voltage": 0.0}
STATE_COLORS = ("#4aa3ff", "#5ad17a", "#ffd23f", "#ff8a3d", "#ff5d73", "#e06cff", "#20c5c5", "#b0b0b0")


def _days(days: float) -> str:
    if days >= 730:
        return f"{days / 365.25:.3g} years"
    if days >= 2:
        return f"{days:.3g} days"
    return f"{days * 24:.3g} hours"


class PowerStatesPanel(Panel):
    panel_type = "power_states"
    default_title = "Power States"

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        self.ref: Optional[SourceRef] = None
        self._pending_ref: Optional[SourceRef] = None
        self.pinned = False
        self.opts: Dict = dict(DEFAULTS)
        self.result: Optional[ps.PowerStates] = None
        self.reference: Optional[Dict] = None            # the result pinned as A (a dict in SI units, as ``ampersift.power.states`` returns it)
        self.reference_label = ""
        self.reference_of: Optional[ps.PowerStates] = None   # the result that was pinned (it is not compared with itself)
        self.comparison: Optional[Dict] = None
        self._task = None
        self._key = None
        self._t_last = 0.0
        self._message = ""

        self.btn_device = self.add_menu_button("Device ▾", self._device_menu, "Which PPK2 / Otii Arc (or recording) is analysed")
        self.btn_window = self.add_menu_button("Window ▾", self._window_menu, "The stretch of data analysed: a live window, everything, or the window selected in a chart")
        self.btn_states = self.add_menu_button("States ▾", self._states_menu, "The most states to look for")
        self.btn_stay = self.add_menu_button("Minimum stay ▾", self._stay_menu, "A stay in a state shorter than this is absorbed by its neighbours")
        self.add_action("Battery…", "Battery capacity, usable share, self-discharge and the supply voltage for energies", self._battery_dialog)
        self.add_action("Pin as A", "Keep this result as the reference A; what the card shows afterwards is compared with it (B)", self.pin_reference)
        self.act_clear = self.add_action("Clear A", "Forget the reference", self.clear_reference)
        self.add_action("Export CSV…", "Export the states table", self.export_csv)

        self.plot = pg.PlotWidget()
        self.plot.setBackground(BG)
        self.plot.showGrid(x=False, y=True, alpha=0.15)
        self.plot.setMouseEnabled(False, False)
        self.plot.setMenuEnabled(False)
        self.plot.hideButtons()
        self.plot.setLabel("left", "share of the total (%)")
        self.plot.getAxis("left").enableAutoSIPrefix(False)
        self.plot.setYRange(0, 100, padding=0.02)
        self.bars: List[pg.BarGraphItem] = []
        self.table = QtWidgets.QTableWidget(0, 7)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(20)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setFont(mono_font(8))
        split = QtWidgets.QSplitter(Qt.Orientation.Vertical)
        split.addWidget(self.plot)
        split.addWidget(self.table)
        split.setSizes([170, 190])
        self._root.addWidget(split, 1)
        self.summary = QtWidgets.QLabel("")
        self.summary.setWordWrap(True)
        self.summary.setContentsMargins(10, 3, 10, 5)
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self._root.addWidget(self.summary)

        ctx.sources_changed.connect(self._pick_default)
        ctx.sessions_changed.connect(self._pick_default)
        ctx.focus_source_changed.connect(self._focus_changed)
        ctx.selection_changed.connect(self._invalidate)
        self._pick_default()
        self._update_buttons()
        self._show_message()

    # ================================================================== the device
    def _refs(self) -> List[SourceRef]:
        return [r for r in self.ctx.all_power_refs() if self.ctx.stream(r) is not None]

    def stream(self):
        return self.ctx.stream(self.ref) if self.ref is not None else None

    def _live(self) -> bool:
        return self.ref is not None and self.ref[0] == "live"

    def _pick_default(self, *_a) -> None:
        refs = self._refs()
        if self._pending_ref is not None and self._pending_ref in refs:
            self.ref, self._pending_ref = self._pending_ref, None
        elif self.ref not in refs:
            if self._pending_ref is not None:
                self.ref = None
            else:
                focus = ("live", self.ctx.focus_source)
                self.ref = focus if focus in refs else (refs[0] if refs else None)
        self.auto_title("Power States", self.ctx.source_name(self.ref) if self.ref else "")
        self._invalidate()

    def _focus_changed(self, source_id: str) -> None:
        ref = ("live", source_id)
        if not self.pinned and ref in self._refs() and ref != self.ref:
            self.set_device(ref)

    def set_device(self, ref: SourceRef, pin: bool = False) -> None:
        if pin:
            self.pinned = True
        if ref != self.ref:
            self.ref, self._pending_ref = ref, None
            self.auto_title("Power States", self.ctx.source_name(ref))
            self.result = None
            self._invalidate()

    def on_sessions_changed(self) -> None:
        self._pick_default()

    def _invalidate(self, *_a) -> None:
        self._key = None
        self._t_last = 0.0

    # ================================================================== the menus and options
    def _device_menu(self, menu: QtWidgets.QMenu) -> None:
        fill_device_menu(menu, self._refs(), self.ref, self.ctx.source_name, lambda r: self.set_device(r, pin=True),
                         "(no PPK2, Arc or recording)")

    def _window_menu(self, menu: QtWidgets.QMenu) -> None:
        for label, key in WINDOWS:
            act = menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(key == self.opts["window"])
            act.triggered.connect(lambda _c=False, k=key: self.set_option("window", k))

    def _states_menu(self, menu: QtWidgets.QMenu) -> None:
        for n in MAX_STATES:
            act = menu.addAction(f"Up to {n} states")
            act.setCheckable(True)
            act.setChecked(n == self.opts["max_states"])
            act.triggered.connect(lambda _c=False, k=n: self.set_option("max_states", k))

    def _stay_menu(self, menu: QtWidgets.QMenu) -> None:
        for ms in MIN_STAYS_MS:
            act = menu.addAction(f"{ms:g} ms")
            act.setCheckable(True)
            act.setChecked(ms == self.opts["min_stay_ms"])
            act.triggered.connect(lambda _c=False, k=ms: self.set_option("min_stay_ms", k))

    def set_option(self, name: str, value) -> None:
        """Change an option (``window``, ``max_states``, ``min_stay_ms``, ``capacity_mah``, ``usable_pct``, ``self_discharge_pct``, ``voltage``);
        the card analyses again."""
        if name not in DEFAULTS:
            raise KeyError(name)
        value = type(DEFAULTS[name])(value) if name != "window" else str(value)
        problem = None
        if name == "window" and value not in [k for _l, k in WINDOWS]:
            problem = f"unknown window {value!r}; the windows are {', '.join(k for _l, k in WINDOWS)}"
        elif name == "max_states" and not 2 <= value <= ps.MAX_STATES:
            problem = f"the number of states is between 2 and {ps.MAX_STATES}"
        elif name in ("min_stay_ms", "capacity_mah") and not value > 0:
            problem = f"{name} is a number above 0"
        elif name == "usable_pct" and not 0 < value <= 100:
            problem = "the usable share of the capacity is above 0 and at most 100 percent"
        elif name in ("self_discharge_pct", "voltage") and value < 0:
            problem = f"{name} cannot be negative"
        if problem:
            raise ValueError(problem)
        if value == self.opts[name]:
            return
        self.opts[name] = value
        self._update_buttons()
        if name in ("capacity_mah", "usable_pct", "self_discharge_pct"):
            self._paint()                                          # (only the battery life changes)
        else:
            self._invalidate()

    def _update_buttons(self) -> None:
        self.btn_window.setText(f"{dict((k, l) for l, k in WINDOWS)[self.opts['window']]} ▾")
        self.btn_states.setText(f"Up to {self.opts['max_states']} ▾")
        self.btn_stay.setText(f"Stay ≥ {self.opts['min_stay_ms']:g} ms ▾")

    def _battery_dialog(self) -> None:
        dlg = QtWidgets.QDialog(self)
        dlg.setWindowTitle("Battery and supply")
        form = QtWidgets.QFormLayout(dlg)
        boxes = {}
        for key, label, lo, hi, suffix, dec, tip in (
                ("capacity_mah", "Capacity", 0.001, 1e7, " mAh", 3, "The rated capacity of the battery"),
                ("usable_pct", "Usable", 1.0, 100.0, " %", 1, "The share of the capacity that can be drawn before the device stops (cut-off voltage, derating)"),
                ("self_discharge_pct", "Self-discharge", 0.0, 100.0, " % / year", 2, "The capacity the battery loses by itself in a year (counted as a constant extra current)"),
                ("voltage", "Supply voltage", 0.0, 60.0, " V", 3, "The voltage the energies are computed with; 0 = the one the source is known to supply (none: no energies)")):
            box = QtWidgets.QDoubleSpinBox()
            box.setRange(lo, hi)
            box.setDecimals(dec)
            box.setSuffix(suffix)
            box.setValue(float(self.opts[key]))
            box.setToolTip(tip)
            form.addRow(label, box)
            boxes[key] = box
        bb = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(dlg.accept)
        bb.rejected.connect(dlg.reject)
        form.addRow(bb)
        if dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            for key, box in boxes.items():
                self.set_option(key, box.value())

    # ================================================================== analysing
    def _window_ns(self):
        st = self.stream()
        if st is None:
            return None
        key = self.opts["window"]
        if key == "selection":
            sel = self.ctx.selection
            if sel is None:
                return None
            return self.ctx.session_ns(self.ref[0], sel.t0_s), self.ctx.session_ns(self.ref[0], sel.t1_s)
        rng = st.time_range()
        if rng is None:
            return None
        return (rng[1] - int(WINDOW_S[key] * 1e9), rng[1]) if key in WINDOW_S else (rng[0], rng[1])

    def refresh(self) -> None:
        if not self.isVisible() or self.ctx.display_paused or self.ref is None:
            return
        st = self.stream()
        if st is None:
            return
        live_window = self._live() and self.opts["window"] != "selection"
        sel = self.ctx.selection
        key = (self.ref, self.opts["window"], self.opts["max_states"], self.opts["min_stay_ms"], self.opts["voltage"],
               st.version // 40 if live_window else (st.version, (sel.t0_s, sel.t1_s) if sel is not None and self.opts["window"] == "selection" else None))
        now = time.monotonic()
        if key == self._key or now - self._t_last < (EVERY_S if self.result is not None else 0.2):
            return
        self.analyse()
        self._key, self._t_last = key, now

    def analyse(self) -> bool:
        """Start the analysis of the current window on a worker thread; False when there is nothing to analyse (the card says why)."""
        win = self._window_ns()
        st = self.stream()
        if win is None or st is None:
            self.result = None
            self._message = ("Select a window in a chart (Shift+drag) first." if self.opts["window"] == "selection" and st is not None
                             else "No PPK2 or Otii Arc: add one in the sidebar (or open a recording that holds current).")
            self._paint()
            return False
        if self._task is not None:
            self._task.cancel()
        volt = float(self.opts["voltage"]) * 1000.0 or None
        ms = float(self.opts["min_stay_ms"]) * 1e-3
        n = int(self.opts["max_states"])
        self._task = run_task(lambda cancel, prog: ps.analyze(st, win[0], win[1], max_states=n, min_duration_s=ms, voltage_mv=volt, cancel=cancel),
                              on_done=self._done, on_fail=self._failed)
        return True

    def _done(self, res) -> None:
        self.result = res
        self._message = "" if res is not None else "No samples in the window."
        self._paint()

    def _failed(self, why: str) -> None:
        self.result = None
        self._message = f"The analysis failed: {why}"
        self._paint()

    # ================================================================== reference and comparison
    def pin_reference(self) -> None:
        """Keep the result on show as the reference A."""
        if self.result is None:
            return
        self.reference, self.reference_of = self.result.to_dict(periods=False), self.result
        self.reference_label = f"{self.ctx.source_name(self.ref)}, {self.result.duration_s:.3g} s" if self.ref else ""
        self._paint()

    def clear_reference(self) -> None:
        self.reference, self.reference_label, self.reference_of = None, "", None
        self._paint()

    def _battery(self, mean_a: float) -> Optional[Dict]:
        try:
            return ps.battery_life(mean_a, float(self.opts["capacity_mah"]), float(self.opts["usable_pct"]) / 100.0, float(self.opts["self_discharge_pct"]))
        except ValueError:
            return None

    # ================================================================== showing it
    def _show_message(self) -> None:
        if self.ref is None:
            self._message = "No PPK2 or Otii Arc: add one in the sidebar (or open a recording that holds current)."
        self.summary.setText(self._message)

    def _paint(self) -> None:
        for bar in self.bars:
            self.plot.removeItem(bar)
        self.bars = []
        res = self.result
        self.act_clear.setEnabled(self.reference is not None)
        self.comparison = None
        if res is None:
            self.table.setRowCount(0)
            self.plot.getAxis("bottom").setTicks([[]])
            self._show_message()
            return
        d = res.to_dict(periods=False)
        if self.reference is not None and res is not self.reference_of:
            try:
                self.comparison = ps.compare(self.reference, d, capacity_mah=float(self.opts["capacity_mah"]), usable=float(self.opts["usable_pct"]) / 100.0,
                                             self_discharge_pct_year=float(self.opts["self_discharge_pct"]))
            except (ValueError, KeyError):
                self.comparison = None
        k = len(res.states)
        xs = np.arange(k, dtype=float)
        time_pct = np.array([s.time_share * 100.0 for s in res.states])
        charge_pct = np.array([s.charge_share * 100.0 for s in res.states])
        self.bars = [pg.BarGraphItem(x=xs - 0.2, height=time_pct, width=0.36, brush=pg.mkBrush(BLUE)),
                     pg.BarGraphItem(x=xs + 0.2, height=charge_pct, width=0.36, brush=pg.mkBrush(ORANGE))]
        for bar in self.bars:
            self.plot.addItem(bar)
        self.plot.getAxis("bottom").setTicks([[(float(i), s.name) for i, s in enumerate(res.states)]])
        self.plot.setXRange(-0.7, k - 0.3, padding=0)
        self.plot.setTitle("<span style='color:%s'>■ time</span>  <span style='color:%s'>■ charge</span>" % (BLUE, ORANGE), size="8pt")
        self._fill_table(res, d)
        self._fill_summary(res, d)

    def _fill_table(self, res: ps.PowerStates, d: Dict) -> None:
        has_energy = res.energy_uj is not None
        vs = self.comparison is not None
        heads = ["State", "Current", "Time", "Visits", "Charge", "Energy" if has_energy else "—"] + (["vs A"] if vs else [])
        self.table.setColumnCount(len(heads))
        self.table.setHorizontalHeaderLabels(heads)
        self.table.setRowCount(len(res.states))
        rows_b = {r["b"]: r for r in self.comparison["rows"] if r["b"] is not None} if vs else {}
        for i, s in enumerate(res.states):
            cells = [s.name, format_quantity(s.mean_ua, "uA", 4), f"{s.time_share * 100:.2f} %", f"{s.visits} × {format_quantity(s.dwell_mean_s, 's', 3)}",
                     f"{s.charge_share * 100:.2f} %", f"{s.energy_share * 100:.2f} %" if has_energy and s.energy_share is not None else "—"]
            if vs:
                row = rows_b.get(s.name)
                cells.append("new" if row is None or row["a"] is None else
                             ("—" if row["mean_change_pct"] is None else f"{row['mean_change_pct']:+.1f} % current, {row['contribution_change'] * 1e6:+.3g} µA of the average"))
            for c, text in enumerate(cells):
                item = QtWidgets.QTableWidgetItem(text)
                if c in (1, 2, 3, 4, 5):
                    item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                if c == 0:
                    item.setForeground(QtGui.QBrush(QtGui.QColor(STATE_COLORS[i % len(STATE_COLORS)])))
                self.table.setItem(i, c, item)
        self.table.resizeColumnsToContents()

    def _fill_summary(self, res: ps.PowerStates, d: Dict) -> None:
        parts = [f"{len(res.states)} state{'s' if len(res.states) != 1 else ''}", f"average {format_quantity(res.mean_ua, 'uA', 4)} over {format_quantity(res.duration_s, 's', 3)}"]
        if res.energy_uj is not None:
            parts.append(f"{format_quantity(res.energy_uj, 'uJ', 4)} at {res.voltage_mv / 1000.0:.3g} V")
        life = self._battery(res.mean_ua * 1e-6)
        if life is not None:
            parts.append(f"{self.opts['capacity_mah']:g} mAh lasts {_days(life['days'])}")
        text = "   ·   ".join(parts)
        if res.note:
            text += f"\n{res.note}"
        if self.comparison is not None:
            text += f"\nA ({self.reference_label}) → B: {self.comparison['headline']}"
        self.summary.setText(text)

    def states_result(self) -> Optional[Dict]:
        """The analysis on show as ``ampersift.power.states`` returns it (SI units, no periods); None before there is one."""
        return None if self.result is None else self.result.to_dict(periods=False)

    def export_csv(self) -> None:
        if self.result is None:
            return
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Export power states", "power_states.csv", "CSV (*.csv)")
        if not path:
            return
        rows = [[s.name, f"{s.low_ua:.9g}", "" if s.high_ua == float("inf") else f"{s.high_ua:.9g}", f"{s.mean_ua:.9g}", f"{s.min_ua:.9g}", f"{s.max_ua:.9g}",
                 f"{s.std_ua:.9g}", f"{s.time_s:.9g}", f"{s.time_share:.6f}", f"{s.charge_uc:.9g}", f"{s.charge_share:.6f}",
                 "" if s.energy_uj is None else f"{s.energy_uj:.9g}", s.visits, f"{s.dwell_mean_s:.9g}"] for s in self.result.states]
        export_table_csv(["state", "from_uA", "to_uA", "mean_uA", "min_uA", "max_uA", "std_uA", "time_s", "time_share", "charge_uC", "charge_share", "energy_uJ",
                          "visits", "dwell_mean_s"], rows, path)
        self.ctx.status_message.emit(f"Exported {len(rows)} states to {path}")

    # ================================================================== config
    def to_config(self) -> Dict:
        cfg = super().to_config()
        cfg.update(device=list(self.ref) if self.ref else (list(self._pending_ref) if self._pending_ref else None), pinned=self.pinned, **self.opts)
        return cfg

    def apply_config(self, cfg: Dict) -> None:
        super().apply_config(cfg)
        self.pinned = bool(cfg.get("pinned", self.pinned))
        for k, default in DEFAULTS.items():
            if k in cfg and cfg[k] is not None:
                try:
                    self.set_option(k, cfg[k])
                except (TypeError, ValueError):
                    pass                                         # (what does not fit is ignored: the default stays)
        want = None
        if cfg.get("device"):
            want = (str(cfg["device"][0]), str(cfg["device"][1]))
        elif cfg.get("source"):                                  # (a script: source=<the id of a PPK2>)
            want = ("live", str(cfg["source"]))
            self.pinned = True
        if want is not None and want != self.ref:
            self._pending_ref, self.ref = want, None
            self.pinned = True
        self._pick_default()
        self._update_buttons()

    def cleanup(self) -> None:
        super().cleanup()
        if self._task is not None:
            self._task.cancel()
        for sig, slot in ((self.ctx.sources_changed, self._pick_default), (self.ctx.sessions_changed, self._pick_default),
                          (self.ctx.focus_source_changed, self._focus_changed), (self.ctx.selection_changed, self._invalidate)):
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
