"""Function Generator card: full control of a function / arbitrary waveform generator (UNI-T UTG932E) - the channels side by side (waveform,
modulation and sweep, output and limits), the generator's own settings (phase mode, frequency counter, lock, beep, display), and a preview of
what the channels put out.

Built from the same pieces as the Oscilloscope card (``scope_controls``: ``SiBox``, ``card``, ``combo``, the tab look, the status pill and the
channel colours), so the two read alike. The widgets only show and report values: a change leaves through ``ChannelColumn.changed`` as a
partial settings dict and is sent by ``SourceManager.set_funcgen``; what the instrument answers (it may limit a value) is what the widget
then shows. Nothing is sent until the user changes something, and no output is switched on except by the user.
"""
from __future__ import annotations

import math
from typing import Dict, List, Optional, Tuple

import numpy as np
import pyqtgraph as pg
from PyQt6 import QtCore, QtWidgets

from ...devices.specs import AWG_MODELS, AWG_MODULATIONS, AWG_MOD_WAVES, AWG_UNITS, AWG_WAVES, KIND_AWG, SourceSpec
from ...devices.utg900e import HIGH_Z, describe, relevant
from .. import theme
from ..chartkit import fill_device_menu
from ..context import AppContext
from ..widgets import ToggleSwitch
from .base import Panel
from .scope_controls import (CAPTION_QSS, SETTINGS_QSS, TABS_QSS, Pill, SiBox, add_row, card, combo, plain_spin, set_combo)
from .scope_view import CH_COLORS, fmt_si
from .w_plots import new_plot, set_axis_label

Qt = QtCore.Qt

LOADS = ((HIGH_Z, "High Z"), (50.0, "50 Ω"), (75.0, "75 Ω"), (600.0, "600 Ω"))
BRIGHTNESS = (10, 30, 50, 70, 90, 100)
SLEEP = (("CLOSe", "Never"), ("1", "1 min"), ("5", "5 min"), ("15", "15 min"), ("30", "30 min"), ("60", "60 min"))
PHASE_MODES = (("INDependent", "Independent"), ("SYNChronization", "Synchronised"))
SOURCES = (("INTernal", "Internal"), ("EXTernal", "External"))
PREVIEW_POINTS = 480
POLL_EVERY = 3                                   # refresh() calls (the UI rate is about 30 Hz) between two looks at the instrument's state


# ================================================================================================= what a channel puts out
def amplitude_vpp(amplitude: float, unit: str, load: float = 50.0) -> float:
    """The peak-to-peak voltage of an amplitude given in Vpp, Vrms or dBm (the conversions are those of a sine wave)."""
    if unit == "VRMS":
        return amplitude * 2.0 * math.sqrt(2.0)
    if unit == "DBM":
        return math.sqrt(10.0 ** (amplitude / 10.0) * 1e-3 * min(load, HIGH_Z)) * 2.0 * math.sqrt(2.0)
    return amplitude


def shape(wave: str, x: np.ndarray, duty: float = 50.0, symmetry: float = 50.0, phase_deg: float = 0.0, seed: int = 1) -> Optional[np.ndarray]:
    """One waveform as numbers from -1 to 1 at ``x`` (in periods); None for an arbitrary waveform (its points are in the instrument)."""
    frac = (x + phase_deg / 360.0) % 1.0
    if wave == "SINe":
        return np.sin(2.0 * np.pi * frac)
    if wave in ("SQUare", "PULSe"):
        return np.where(frac < duty / 100.0, 1.0, -1.0)
    if wave == "RAMP":
        s = min(max(symmetry / 100.0, 1e-6), 1.0 - 1e-6)
        return np.where(frac < s, -1.0 + 2.0 * frac / s, 1.0 - 2.0 * (frac - s) / (1.0 - s))
    if wave == "NOISe":
        return np.random.default_rng(seed).uniform(-1.0, 1.0, len(x))
    if wave == "DC":
        return np.zeros(len(x))
    return None


def preview(ch: Dict[str, object], periods: float = 2.0, n: int = PREVIEW_POINTS) -> Tuple[np.ndarray, Optional[np.ndarray]]:
    """``(periods, volts)`` of a channel's carrier as set (modulation is not drawn); volts None for an arbitrary waveform."""
    x = np.linspace(0.0, periods, n)
    wave = str(ch.get("wave", "SINe"))
    offset = float(ch.get("offset", 0.0) or 0.0)
    if wave == "DC":
        return x, np.full(n, offset)
    unit = str(ch.get("amp_unit", "VPP"))
    vpp = amplitude_vpp(float(ch.get("amplitude", 1.0) or 0.0), unit, float(ch.get("load", 50.0) or 50.0))
    s = shape(wave, x, float(ch.get("duty", 50.0) or 50.0), float(ch.get("symmetry", 50.0) or 50.0), float(ch.get("phase", 0.0) or 0.0))
    return x, None if s is None else offset + 0.5 * vpp * s


# ================================================================================================= one channel
def _hz_box(lo: float = 1e-6, hi: float = 30e6) -> SiBox:
    return SiBox("Hz", lo, hi, 7)


def _v_box(lo: float = -10.0, hi: float = 10.0) -> SiBox:
    return SiBox("V", lo, hi, 4)


class ChannelColumn(QtWidgets.QFrame):
    """One channel: a header with its output switch, then the Waveform, Modulation and Output pages."""

    changed = QtCore.pyqtSignal(int, dict)

    def __init__(self, n: int, max_hz: Dict[str, float]) -> None:
        super().__init__()
        self.n = n
        self.color = CH_COLORS.get(f"CH{n}", theme.ACCENT)
        self.values: Dict[str, object] = {}
        self.rows: Dict[str, Tuple[QtWidgets.QLabel, QtWidgets.QWidget]] = {}
        self.widgets: Dict[str, QtWidgets.QWidget] = {}
        self.max_hz = max_hz
        self.setObjectName("scopeCard")
        self.setStyleSheet(f"QFrame#scopeCard {{ background: {theme.PANEL_ALT}; border: 1px solid {theme.BORDER}; border-radius: 8px; }}")
        outer = QtWidgets.QVBoxLayout(self)
        outer.setContentsMargins(10, 8, 10, 10)
        outer.setSpacing(6)
        head = QtWidgets.QHBoxLayout()
        dot = QtWidgets.QLabel()
        dot.setFixedSize(12, 12)
        dot.setStyleSheet(f"background:{self.color}; border-radius:6px; border:none;")
        title = QtWidgets.QLabel(f"CH{n}")
        title.setStyleSheet("font-weight:600; font-size:10pt; background:transparent;")
        self.summary = QtWidgets.QLabel("")
        self.summary.setStyleSheet(CAPTION_QSS + " background:transparent;")
        self.out = ToggleSwitch(False)
        self.out.setToolTip(f"Output of channel {n}: on only when you switch it on")
        head.addWidget(dot)
        head.addWidget(title)
        head.addWidget(self.summary, 1)
        head.addWidget(QtWidgets.QLabel("Output"))
        head.addWidget(self.out)
        outer.addLayout(head)
        self.out.clicked.connect(lambda on: self.changed.emit(self.n, {"output": bool(on)}))
        self.tabs = QtWidgets.QTabWidget()
        self.tabs.setStyleSheet(TABS_QSS)
        outer.addWidget(self.tabs)
        self._build_waveform()
        self._build_modulation()
        self._build_output()
        self.setEnabled(False)

    # ------------------------------------------------------------------------------------------------ building
    def _page(self, title: str) -> QtWidgets.QGridLayout:
        frame, grid = card()
        frame.setStyleSheet("QFrame#scopeCard { background: transparent; border: none; }")
        frame.layout().addStretch(1)                                  # (the rows sit at the top of the page)
        self.tabs.addTab(frame, title)
        return grid

    def _add(self, grid: QtWidgets.QGridLayout, key: str, label: str, widget: QtWidgets.QWidget, tip: str = "") -> None:
        lab = add_row(grid, label, widget, tip)
        self.rows[key] = (lab, widget)
        self.widgets[key] = widget

    def _number(self, key: str, widget: QtWidgets.QAbstractSpinBox) -> QtWidgets.QAbstractSpinBox:
        widget.editingFinished.connect(lambda k=key, w=widget: self._commit_number(k, w))
        return widget

    def _commit_number(self, key: str, widget) -> None:
        v = float(widget.value())
        old = self.values.get(key)
        if old is None or abs(float(old) - v) > 1e-12 * max(1.0, abs(v)):
            self.changed.emit(self.n, {key: int(round(v)) if key.endswith("_index") else v})

    def _choice(self, key: str, items) -> QtWidgets.QComboBox:
        cb = combo([(label, k) for k, label in items])
        cb.activated.connect(lambda _i, k=key, w=cb: self.changed.emit(self.n, {k: w.currentData()}))
        return cb

    def _switch(self, key: str) -> ToggleSwitch:
        sw = ToggleSwitch(False)
        sw.clicked.connect(lambda on, k=key: self.changed.emit(self.n, {k: bool(on)}))
        return sw

    def _build_waveform(self) -> None:
        grid = self._page("Waveform")
        wrap = QtWidgets.QWidget()
        wl = QtWidgets.QGridLayout(wrap)
        wl.setContentsMargins(0, 0, 0, 0)
        wl.setSpacing(4)
        self.wave_group = QtWidgets.QButtonGroup(self)
        self.wave_buttons: Dict[str, QtWidgets.QToolButton] = {}
        for i, (key, label) in enumerate(AWG_WAVES):
            b = QtWidgets.QToolButton()
            b.setText(label)
            b.setCheckable(True)
            b.setStyleSheet(SETTINGS_QSS)
            b.setToolTip({"ARB": "An arbitrary waveform stored in the instrument (choose which below)", "DC": "A constant voltage: the offset",
                          "PULSe": "A pulse with its own duty cycle and edge times", "NOISe": "Noise"}.get(key, label))
            b.clicked.connect(lambda _c=False, k=key: self.changed.emit(self.n, {"wave": k}))
            b.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Fixed)
            self.wave_group.addButton(b)
            self.wave_buttons[key] = b
            wl.addWidget(b, i // 4, i % 4)
        for col in range(4):
            wl.setColumnStretch(col, 1)
        r = grid.rowCount()
        grid.addWidget(wrap, r, 0, 1, 2)
        self._add(grid, "frequency", "Frequency", self._number("frequency", _hz_box(1e-6, 30e6)), "Output frequency (the highest depends on the waveform)")
        self._add(grid, "amplitude", "Amplitude", self._number("amplitude", SiBox("V", 1e-3, 20.0, 4)),
                  "Amplitude in the unit chosen on the Output page (Vpp, Vrms or dBm), for the load set there")
        self._add(grid, "offset", "Offset", self._number("offset", _v_box()), "DC offset (for a DC waveform: the output voltage)")
        self._add(grid, "high", "High level", self._number("high", _v_box()), "Upper level (offset + amplitude / 2)")
        self._add(grid, "low", "Low level", self._number("low", _v_box()), "Lower level (offset - amplitude / 2)")
        self._add(grid, "phase", "Phase", self._number("phase", plain_spin(-360.0, 360.0, 2, 1.0, " °")), "Start phase")
        self._add(grid, "duty", "Duty cycle", self._number("duty", plain_spin(0.0, 100.0, 2, 1.0, " %")), "Share of the period at the high level")
        self._add(grid, "symmetry", "Symmetry", self._number("symmetry", plain_spin(0.0, 100.0, 2, 1.0, " %")), "Share of the period the ramp rises")
        self._add(grid, "rise", "Rise time", self._number("rise", SiBox("s", 0.0, 1e3, 3)), "Pulse rising edge")
        self._add(grid, "fall", "Fall time", self._number("fall", SiBox("s", 0.0, 1e3, 3)), "Pulse falling edge")
        idx = QtWidgets.QSpinBox()
        idx.setRange(1, 99)
        idx.setAlignment(Qt.AlignmentFlag.AlignRight)
        idx.setKeyboardTracking(False)
        self._add(grid, "arb_index", "Arbitrary wave no.", self._number("arb_index", idx), "Which stored arbitrary waveform is played")
        self._add(grid, "arb_source", "Arbitrary source", self._choice("arb_source", SOURCES), "Stored in the instrument, or on an external memory")

    def _build_modulation(self) -> None:
        grid = self._page("Modulation")
        self._add(grid, "mode", "Mode", self._choice("mode", AWG_MODULATIONS), "Continuous, AM / FM / PM / FSK modulation, or a linear / logarithmic frequency sweep")
        self._add(grid, "mod_wave", "Modulating wave", self._choice("mod_wave", AWG_MOD_WAVES), "The wave that modulates the carrier")
        self._add(grid, "mod_frequency", "Modulating frequency", self._number("mod_frequency", _hz_box(1e-6, 1e6)), "Rate of the modulating wave (FSK: the hop rate)")
        self._add(grid, "mod_depth", "AM depth", self._number("mod_depth", plain_spin(0.0, 100.0, 1, 1.0, " %")), "Depth of the amplitude modulation")
        self._add(grid, "fm_deviation", "FM deviation", self._number("fm_deviation", _hz_box(0.0, 30e6)), "Peak frequency deviation")
        self._add(grid, "pm_deviation", "PM deviation", self._number("pm_deviation", plain_spin(0.0, 360.0, 1, 1.0, " °")), "Peak phase deviation")
        self._add(grid, "fsk_hop", "FSK hop frequency", self._number("fsk_hop", _hz_box()), "The second frequency the output hops to")
        self._add(grid, "sweep_start", "Sweep start", self._number("sweep_start", _hz_box()), "Frequency the sweep starts at")
        self._add(grid, "sweep_stop", "Sweep stop", self._number("sweep_stop", _hz_box()), "Frequency the sweep ends at")
        self._add(grid, "sweep_time", "Sweep time", self._number("sweep_time", SiBox("s", 1e-3, 500.0, 3)), "Time of one sweep (1 ms to 500 s)")
        midx = QtWidgets.QSpinBox()
        midx.setRange(1, 99)
        midx.setAlignment(Qt.AlignmentFlag.AlignRight)
        midx.setKeyboardTracking(False)
        self._add(grid, "mod_arb_index", "Modulating arbitrary no.", self._number("mod_arb_index", midx), "Which stored waveform modulates")
        self._add(grid, "mod_arb_source", "Modulating arb. source", self._choice("mod_arb_source", SOURCES), "")

    def _build_output(self) -> None:
        grid = self._page("Output")
        self._add(grid, "load", "Load", self._choice("load", LOADS), "The impedance the output drives (the voltages are right for this load)")
        self._add(grid, "amp_unit", "Amplitude unit", self._choice("amp_unit", AWG_UNITS), "Vpp, Vrms or dBm")
        self._add(grid, "invert", "Invert", self._switch("invert"), "Invert the signal")
        self._add(grid, "sync", "Sync output", self._switch("sync"), "The SYNC connector follows this channel (only one channel at a time)")
        self._add(grid, "limit_enabled", "Limit the voltage", self._switch("limit_enabled"), "Keep the output between the two limits below")
        self._add(grid, "limit_low", "Lower limit", self._number("limit_low", _v_box()), "")
        self._add(grid, "limit_high", "Upper limit", self._number("limit_high", _v_box()), "")

    # ------------------------------------------------------------------------------------------------ showing values
    def set_values(self, ch: Dict[str, object]) -> None:
        """Show a channel's settings (what the instrument reports); the field being edited is left alone."""
        self.values = dict(ch)
        want = set(relevant(ch)) | {"mode", "load", "amp_unit"}
        for key, (lab, w) in self.rows.items():
            show = key in want
            lab.setVisible(show)
            w.setVisible(show)
            if key not in ch or not show or w.hasFocus() or (hasattr(w, "lineEdit") and w.lineEdit() is not None and w.lineEdit().hasFocus()):
                continue
            v = ch[key]
            w.blockSignals(True)
            if isinstance(w, ToggleSwitch):
                w.setChecked(bool(v))
            elif isinstance(w, QtWidgets.QComboBox):
                set_combo(w, float(v) if key == "load" else v, f"{float(v):g} Ω" if key == "load" else "")
            elif isinstance(w, QtWidgets.QAbstractSpinBox):
                w.setValue(float(v) if isinstance(w, QtWidgets.QDoubleSpinBox) else int(v))
            w.blockSignals(False)
        unit = str(ch.get("amp_unit", "VPP"))
        amp = self.widgets["amplitude"]
        amp.unit = {"VPP": "V", "VRMS": "V", "DBM": "dB"}.get(unit, "V")
        amp.setRange(-100.0 if unit == "DBM" else 1e-3, 30.0 if unit == "DBM" else 20.0)
        self.rows["amplitude"][0].setText({"VPP": "Amplitude (Vpp)", "VRMS": "Amplitude (Vrms)", "DBM": "Amplitude (dBm)"}.get(unit, "Amplitude"))
        amp.blockSignals(True)
        if "amplitude" in ch and not amp.hasFocus():
            amp.setValue(float(ch["amplitude"]))
        amp.blockSignals(False)
        top = self.max_hz.get(str(ch.get("wave", "SINe")), 30e6)
        self.widgets["frequency"].setMaximum(top if top else 30e6)
        for key, b in self.wave_buttons.items():
            b.blockSignals(True)
            b.setChecked(key == ch.get("wave"))
            b.blockSignals(False)
        self.out.blockSignals(True)
        self.out.setChecked(bool(ch.get("output")))
        self.out.blockSignals(False)
        self.summary.setText(describe({**ch, "output": True}))

    def set_connected(self, on: bool) -> None:
        self.setEnabled(on)


# ================================================================================================= the card
class FuncGenPanel(Panel):
    panel_type = "funcgen"
    default_title = "Function Generator"
    has_header = False

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        self.source_id: Optional[str] = None
        self.pinned = False
        self.show_preview = True
        self._tick = 0
        self._sig = None
        self.columns: Dict[int, ChannelColumn] = {}
        self._state: dict = {}
        self.connected = False

        body = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(body)
        lay.setContentsMargins(10, 8, 10, 10)
        lay.setSpacing(8)
        # ---- top bar
        bar = QtWidgets.QHBoxLayout()
        self.pill = Pill()
        self.b_alloff = QtWidgets.QPushButton("All outputs off")
        self.b_alloff.setToolTip("Switch every output off now")
        self.b_refresh = QtWidgets.QPushButton("Read settings")
        self.b_refresh.setToolTip("Read every setting from the instrument again (a change made on its own panel shows up by itself within seconds)")
        self.note = QtWidgets.QLabel("")
        self.note.setProperty("dim", True)
        self.note.setWordWrap(True)
        bar.addWidget(self.pill)
        bar.addWidget(self.b_alloff)
        bar.addWidget(self.b_refresh)
        bar.addWidget(self.note, 1)
        lay.addLayout(bar)
        self.b_alloff.clicked.connect(self.all_off)
        self.b_refresh.clicked.connect(self.read_settings)
        # ---- preview
        self.plot = new_plot()
        self.plot.setMinimumHeight(110)
        self.plot.setMaximumHeight(220)
        set_axis_label(self.plot, "bottom", "periods")
        set_axis_label(self.plot, "left", "volts")
        self.plot.getAxis("left").enableAutoSIPrefix(False)
        self.curves: Dict[int, pg.PlotCurveItem] = {}
        self.arb_text: Dict[int, pg.TextItem] = {}
        lay.addWidget(self.plot)
        # ---- the channels
        self.cols = QtWidgets.QHBoxLayout()
        self.cols.setSpacing(8)
        lay.addLayout(self.cols)
        # ---- the generator itself
        sysf, sg = card("Generator")
        self.sys_widgets: Dict[str, QtWidgets.QWidget] = {}
        self.phase_mode = combo([(label, k) for k, label in PHASE_MODES])
        self.phase_mode.activated.connect(lambda _i: self._system({"phase_mode": self.phase_mode.currentData()}))
        add_row(sg, "Channel phase", self.phase_mode, "Independent: the channels start whenever they are switched on. Synchronised: both start with the phase "
                                                      "set on each channel at the same instant.")
        counter_row = QtWidgets.QWidget()
        cr = QtWidgets.QHBoxLayout(counter_row)
        cr.setContentsMargins(0, 0, 0, 0)
        self.counter = ToggleSwitch(False)
        self.counter.clicked.connect(lambda on: self._system({"counter": bool(on)}))
        self.counter_value = QtWidgets.QLabel("—")
        self.counter_value.setStyleSheet("font-weight:600;")
        cr.addWidget(self.counter)
        cr.addWidget(self.counter_value, 1)
        add_row(sg, "Frequency counter", counter_row, "Measures the signal on the instrument's counter input (it turns the sync output off while it is on)")
        self.lock = ToggleSwitch(False)
        self.lock.clicked.connect(lambda on: self._system({"lock": bool(on)}))
        add_row(sg, "Lock the keys", self.lock, "Lock the instrument's own keys")
        self.beep = ToggleSwitch(False)
        self.beep.clicked.connect(lambda on: self._system({"beep": bool(on)}))
        add_row(sg, "Key beep", self.beep)
        self.bright = combo([(f"{b} %", b) for b in BRIGHTNESS])
        self.bright.activated.connect(lambda _i: self._system({"brightness": int(self.bright.currentData())}))
        add_row(sg, "Backlight", self.bright)
        self.sleep = combo([(label, k) for k, label in SLEEP])
        self.sleep.activated.connect(lambda _i: self._system({"sleep": self.sleep.currentData()}))
        add_row(sg, "Screen sleep", self.sleep)
        self.b_reset = QtWidgets.QPushButton("Factory settings…")
        self.b_reset.setToolTip("Restore the instrument's factory settings (*RST): every output goes off and every setting returns to its default")
        self.b_reset.clicked.connect(self.reset)
        add_row(sg, "", self.b_reset)
        lay.addWidget(sysf)
        lay.addStretch(1)
        self._root.addWidget(self.scroll_body(body), 1)

        # the card's own options (also in its menu): see Panel.add_toggle
        self.add_state_toggle("Waveform preview", "Draw what the channels put out above the settings", lambda: self.show_preview, self.set_preview)
        self.add_action("All outputs off", "Switch every output off now", self.all_off, toolbar=False)
        self.add_action("Read settings", "Read every setting from the instrument again", self.read_settings, toolbar=False)
        self.add_action("Factory settings…", "Restore the instrument's factory settings (*RST)", self.reset, toolbar=False)

        ctx.sources_changed.connect(self._fill)
        ctx.focus_source_changed.connect(self._focus)
        self._fill()

    # ------------------------------------------------------------------------------------------------ the source
    def _specs(self) -> List[SourceSpec]:
        return [s for s in self.ctx.manager.specs.values() if s.kind == KIND_AWG]

    def spec(self) -> Optional[SourceSpec]:
        return self.ctx.manager.specs.get(self.source_id) if self.source_id else None

    def _fill(self) -> None:
        ids = [s.id for s in self._specs()]
        if self.source_id not in ids:
            fs = self.ctx.focus_source
            self.source_id = fs if fs in ids else (ids[0] if ids else None)
        self._adopt()

    def _adopt(self) -> None:
        sp = self.spec()
        self.auto_title("Function Generator", sp.name if sp is not None else "")
        model = AWG_MODELS.get(sp.awg().model if sp is not None else "utg932e") or next(iter(AWG_MODELS.values()))
        n = int(model["channels"])
        if sorted(self.columns) != list(range(1, n + 1)):
            for col in self.columns.values():
                self.cols.removeWidget(col)
                col.setParent(None)
                col.deleteLater()
            self.columns = {}
            for i in range(1, n + 1):
                col = ChannelColumn(i, model["max_hz"])
                col.changed.connect(self._channel_changed)
                self.cols.addWidget(col, 1)
                self.columns[i] = col
        self._sig = None
        self._state = {}
        self.connected = False
        self._apply_connected()

    def on_sessions_changed(self) -> None:
        self._fill()

    def fill_card_menu(self, menu: QtWidgets.QMenu) -> None:
        specs = self._specs()
        fill_device_menu(menu.addMenu("Generator"), [s.id for s in specs], self.source_id, lambda sid: self.ctx.manager.specs[sid].name,
                         self._choose, "(no function generator yet)")

    def _choose(self, sid: str) -> None:
        self.source_id = sid
        self.pinned = True
        self._adopt()

    def _focus(self, sid: str) -> None:
        if not self.pinned and sid != self.source_id and sid in [s.id for s in self._specs()]:
            self.source_id = sid
            self._adopt()

    # ------------------------------------------------------------------------------------------------ commands
    def _fail(self, exc: Exception) -> None:
        text = str(exc)
        hint = getattr(exc, "hint", "")
        self.note.setText(f"{text}  {hint}".strip())
        self.note.setStyleSheet(f"color:{theme.ORANGE};")
        self.ctx.status_message.emit(text)

    def _ok(self) -> None:
        self.note.setText("")
        self.note.setStyleSheet("")

    def _channel_changed(self, n: int, changes: dict) -> None:
        if not self.source_id or not self.connected:
            return
        try:
            self.ctx.manager.set_funcgen(self.source_id, n, changes)
            self._ok()
        except Exception as exc:                                                   # (the instrument refused it, or is gone)
            self._fail(exc)
        self.poll(force=True)

    def _system(self, changes: dict) -> None:
        if not self.source_id or not self.connected:
            return
        try:
            self.ctx.manager.set_funcgen_system(self.source_id, changes)
            self._ok()
        except Exception as exc:
            self._fail(exc)
        self.poll(force=True)

    def all_off(self) -> None:
        """Switch every output off (one command per channel that is on)."""
        if not self.source_id or not self.connected:
            return
        for n, ch in sorted((self._state.get("channels") or {}).items()):
            if ch.get("output"):
                self._channel_changed(int(n), {"output": False})

    def read_settings(self) -> None:
        if not self.source_id or not self.connected:
            return
        try:
            self.ctx.manager.instrument_command(self.source_id, "refresh")
            self._ok()
        except Exception as exc:
            self._fail(exc)
        self.poll(force=True)

    def reset(self) -> None:
        if not self.source_id or not self.connected:
            return
        ask = QtWidgets.QMessageBox.question(self, "Factory settings", "Restore the generator's factory settings?\n\nEvery output goes off and every "
                                             "setting returns to its default.")
        if ask != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        try:
            self.ctx.manager.reset_funcgen(self.source_id)
            self._ok()
        except Exception as exc:
            self._fail(exc)
        self.poll(force=True)

    def set_preview(self, on: bool) -> None:
        self.show_preview = bool(on)
        self.plot.setVisible(self.show_preview)

    # ------------------------------------------------------------------------------------------------ showing the instrument
    def _apply_connected(self) -> None:
        for col in self.columns.values():
            col.set_connected(self.connected)
        for w in (self.phase_mode, self.counter, self.lock, self.beep, self.bright, self.sleep, self.b_reset, self.b_alloff, self.b_refresh):
            w.setEnabled(self.connected)
        if not self.connected:
            self.pill.set_status("offline")
            if self.spec() is None:
                self.note.setText("No function generator yet: add one from the sidebar (Add source ▸ Function generator).")
            else:
                self.note.setText("Not connected: connect the generator from its card in the sidebar.")
            self.note.setStyleSheet("")

    def poll(self, force: bool = False) -> None:
        """Look at the instrument's state (the worker keeps it current) and show it."""
        sp = self.spec()
        h = self.ctx.manager.snapshot().get(sp.id) if sp is not None else None
        connected = h is not None and h.state.value == "running"
        state = self.ctx.manager.instrument_state(sp.id) if connected else {}
        if connected != self.connected:
            self.connected = connected
            self._apply_connected()
            if connected:
                self._ok()
        if not connected:
            return
        chans = state.get("channels") or {}
        sig = repr((sorted((n, sorted(c.items())) for n, c in chans.items()), sorted((state.get("system") or {}).items())))
        if sig == self._sig and not force:
            return
        self._sig = sig
        self._state = state
        for n, col in self.columns.items():
            if n in chans:
                col.set_values(chans[n])
        sysd = state.get("system") or {}
        for w, key in ((self.phase_mode, "phase_mode"), (self.bright, "brightness"), (self.sleep, "sleep")):
            if key in sysd and not w.hasFocus():
                set_combo(w, sysd[key], "" if key != "brightness" else f"{sysd[key]} %")
        for sw, key in ((self.counter, "counter"), (self.lock, "lock"), (self.beep, "beep")):
            if key in sysd:
                sw.blockSignals(True)
                sw.setChecked(bool(sysd[key]))
                sw.blockSignals(False)
        hz = sysd.get("counter_hz")
        self.counter_value.setText("off" if not sysd.get("counter") else "—" if hz is None or hz != hz else _fmt_hz(hz))
        any_on = any(c.get("output") for c in chans.values())
        self.pill.set_status("output on" if any_on else "outputs off")
        self._draw(chans)

    def _draw(self, chans: Dict[int, dict]) -> None:
        if not self.show_preview:
            return
        for n, ch in sorted(chans.items()):
            x, y = preview(ch)
            color = CH_COLORS.get(f"CH{n}", theme.ACCENT)
            curve = self.curves.get(n)
            if curve is None:
                curve = pg.PlotCurveItem(connect="finite")
                self.plot.addItem(curve)
                self.curves[n] = curve
            pen = pg.mkPen(color if ch.get("output") else theme.TEXT_DIM, width=1.8, style=Qt.PenStyle.SolidLine if ch.get("output") else Qt.PenStyle.DashLine)
            curve.setPen(pen)
            curve.setData(x, y if y is not None else np.full(len(x), np.nan))
            curve.setVisible(True)
        self.plot.setXRange(0.0, 2.0, padding=0)
        tops = [preview(c) for c in chans.values()]
        ys = [y for _x, y in tops if y is not None]
        if ys:
            lo, hi = float(min(np.min(y) for y in ys)), float(max(np.max(y) for y in ys))
            pad = max(0.1, (hi - lo) * 0.12)
            self.plot.setYRange(lo - pad, hi + pad, padding=0)

    def refresh(self) -> None:
        self._tick += 1
        if self._tick % POLL_EVERY or not self.isVisible():
            return
        self.poll()

    # ------------------------------------------------------------------------------------------------ saving
    def to_config(self) -> Dict:
        cfg = super().to_config()
        cfg.update(source=self.source_id, pinned=self.pinned, preview=self.show_preview)
        return cfg

    def apply_config(self, cfg: Dict) -> None:
        super().apply_config(cfg)
        sid = cfg.get("source")
        if sid and sid in self.ctx.manager.specs:
            self.source_id = sid
        self.pinned = bool(cfg.get("pinned", False))
        self.set_preview(bool(cfg.get("preview", True)))
        self._adopt()

    def cleanup(self) -> None:
        super().cleanup()
        for sig, slot in ((self.ctx.sources_changed, self._fill), (self.ctx.focus_source_changed, self._focus)):
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass


def _fmt_hz(f: float) -> str:
    return fmt_si(float(f), "Hz", 6)
