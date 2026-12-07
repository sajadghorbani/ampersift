"""Controls of the Oscilloscope card: the top bar (Run / Stop / Single, timebase, readouts), the settings tabs on the right
(Channel / Trigger / Acquisition / Math) and the tabs below the waveform (Measurements / Cursors / Channels / Decode).

The widgets only show and report values: settings that belong to the instrument leave through ``SettingsPanel.changed`` as a
partial ``ScopeSettings`` dict, options that only change the display are kept in the shared ``disp`` dict and announced through
``display_changed``.
"""
from __future__ import annotations

import math
import time
from typing import Callable, Dict, List, Optional, Tuple

from PyQt6 import QtCore, QtGui, QtWidgets

from ...analysis import scope_measure as sm
from ...devices.specs import (SCOPE_COUPLINGS, SCOPE_DIVS_Y, SCOPE_HOLDOFF_RANGE, SCOPE_PROBES, SCOPE_TIME_PER_DIV, SCOPE_WIDTH_RANGE,
                              ScopeSettings, scope_rate, scope_ranges)
from .. import theme
from ..icons import icon
from ..widgets import SegmentedControl, ToggleSwitch
from .scope_view import CH_COLORS, fmt_si, parse_si

Qt = QtCore.Qt

STATUS_LOOK = {"trig'd": ("TRIG'D", theme.GREEN), "auto": ("AUTO", theme.ORANGE), "wait": ("WAIT", theme.BLUE), "stop": ("STOP", theme.ERR),
               "roll": ("ROLL", "#c58bff"), "offline": ("OFFLINE", "#6e82a6"), "busy": ("CALIBRATING", theme.ORANGE),
               "output on": ("OUTPUT ON", theme.GREEN), "outputs off": ("OUTPUTS OFF", "#6e82a6")}               # (the last two: the Function Generator card)
AVERAGES = (1, 2, 4, 8, 16, 32, 64, 128)
PERSISTENCE = ((0.0, "Off"), (0.5, "0.5 s"), (1.0, "1 s"), (2.0, "2 s"), (-1.0, "Infinite"))
MULTI_LABELS = {"trigger_out": "Trigger output", "trigger_in": "Trigger input (EXT)", "out_low": "Output low (0 V)", "out_high": "Output high (TTL)",
                "comp_off": "Off", "comp_on": "On (1 kHz square wave)"}
MULTI_TIPS = {"multi": "The MULTI connector: a trigger output (TTL pulse at every trigger) or a fixed TTL output level. With the trigger source EXT it is "
                       "the trigger input.",
              "comp": "The probe-compensation output (the scope's COMP pad): a 1 kHz square wave of about 0 to 3 V for compensating a probe or for "
                      "checking a connection. It stays on until it is switched off here or the scope loses power."}
TRIGGER_LABELS = {"edge": "Edge", "slope": "Slope", "pulse": "Pulse"}
PARITY = (("N", "None"), ("E", "Even"), ("O", "Odd"), ("M", "Mark"), ("S", "Space"))
BAUDS = (1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600)
DEFAULT_MEASURES = ("freq", "period", "pk2pk", "rms", "mean")
PAIR_MEASURES = {"phase": ("Phase CH1→CH2", "°"), "delay": ("Delay CH1→CH2", "s")}
MATH_SCALES = tuple(float(f"{m}e{e}") for e in range(-3, 3) for m in (1, 2, 5))
FFT_SPANS = ((1.0, "Full"), (0.5, "1/2"), (0.2, "1/5"), (0.1, "1/10"), (0.05, "1/20"), (0.02, "1/50"))

TABS_QSS = f"""
QTabWidget::pane {{ border: none; background: transparent; top: 0px; }}
QTabBar {{ background: transparent; }}
QTabBar::tab {{ background: transparent; color: {theme.TEXT_DIM}; padding: 6px 14px; margin: 0; border: none;
    border-bottom: 2px solid transparent; font-size: 9pt; border-radius: 0; }}
QTabBar::tab:hover {{ color: {theme.TEXT}; }}
QTabBar::tab:selected {{ color: #6aa8ff; background: transparent; border-bottom: 2px solid {theme.ACCENT}; border-radius: 0; }}
"""
CARD_QSS = f"QFrame#scopeCard {{ background: {theme.PANEL_ALT}; border: 1px solid {theme.BORDER}; border-radius: 8px; }}"
GROUP_QSS = (f"QFrame#scopeGroup {{ border: none; border-left: 1px solid {theme.BORDER}; background: transparent; }}"
             "QFrame#scopeGroup QLabel { border: none; background: transparent; }")
CTRL_H = 28                                              # height of every control in the top bar: they share one centre line
CAPTION_QSS = f"color:{theme.TEXT_DIM}; font-size:7.5pt; letter-spacing:0.4px;"
VALUE_QSS = f"color:{theme.TEXT}; font-size:10.5pt; font-weight:600;"
STEP_QSS = (f"QToolButton {{ background: {theme.INPUT}; border: 1px solid {theme.BORDER}; border-radius: 5px; padding: 0px; }}"
            f"QToolButton:hover {{ border-color: {theme.BLUE}; }} QToolButton:pressed {{ background: {theme.PANEL_ALT}; }}")
SETTINGS_QSS = (f"QToolButton {{ background: transparent; border: 1px solid {theme.BORDER}; border-radius: 6px; padding: 4px 10px; "
                f"color: {theme.TEXT_DIM}; }} QToolButton:hover {{ border-color: {theme.BLUE}; color: {theme.TEXT}; }} "
                f"QToolButton:checked {{ background: rgba(74,163,255,28); border-color: {theme.BLUE}; color: {theme.TEXT}; }}")


# ================================================================================================= small widgets
def next125(v: float, up: bool) -> float:
    """The next value of the 1-2-5 series above / below ``v``."""
    if v <= 0:
        return 1e-9
    decade = 10 ** math.floor(math.log10(v * (1 + 1e-9)))
    m = v / decade
    seq = (1.0, 2.0, 5.0, 10.0)
    if up:
        return next(s for s in seq if s > m * (1 + 1e-6)) * decade
    prev = [s for s in seq if s < m * (1 - 1e-6)]
    return (prev[-1] * decade) if prev else 5.0 * decade / 10


class SiBox(QtWidgets.QDoubleSpinBox):
    """A number with an SI prefix ("1.5 ms", "3.30 V"); the arrows step through 1-2-5 (or by ``linear`` units); typed
    prefixes (m, u, n, k, M) are understood."""

    def __init__(self, unit: str, lo: float, hi: float, sig: int = 3, linear: float = 0.0) -> None:
        super().__init__()
        self.unit, self.sig, self.linear = unit, sig, linear
        self.setDecimals(12)
        self.setRange(lo, hi)
        self.setKeyboardTracking(False)
        self.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.setButtonSymbols(QtWidgets.QAbstractSpinBox.ButtonSymbols.UpDownArrows)

    def textFromValue(self, v: float) -> str:
        return fmt_si(v, self.unit, self.sig)

    def valueFromText(self, text: str) -> float:
        v = parse_si(text, self.unit)
        return self.value() if v is None else v

    def validate(self, text: str, pos: int):
        ok = parse_si(text, self.unit) is not None or text.strip() in ("", "-", ".")
        return (QtGui.QValidator.State.Acceptable if ok else QtGui.QValidator.State.Invalid), text, pos

    def stepBy(self, steps: int) -> None:
        v = self.value()
        if self.linear:
            v += steps * self.linear
        else:
            for _ in range(abs(steps)):
                v = next125(abs(v) if v else self.minimum() if self.minimum() > 0 else 1e-3, steps > 0)
        self.setValue(v)


def plain_spin(lo: float, hi: float, decimals: int, step: float, suffix: str = "") -> QtWidgets.QDoubleSpinBox:
    """A right-aligned decimal box that shows "." whatever the system locale is (the SI boxes do the same)."""
    b = QtWidgets.QDoubleSpinBox()
    b.setLocale(QtCore.QLocale(QtCore.QLocale.Language.C))
    b.setRange(lo, hi)
    b.setDecimals(decimals)
    b.setSingleStep(step)
    if suffix:
        b.setSuffix(suffix)
    b.setAlignment(Qt.AlignmentFlag.AlignRight)
    b.setKeyboardTracking(False)
    return b


class Pill(QtWidgets.QLabel):
    def __init__(self) -> None:
        super().__init__("")
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setMinimumWidth(64)
        self.setFixedHeight(22)
        self.set_status("offline")

    def set_status(self, key: str) -> None:
        text, col = STATUS_LOOK.get(key, STATUS_LOOK["offline"])
        c = QtGui.QColor(col)
        self.setText(text)
        self.setStyleSheet(f"QLabel{{background: rgba({c.red()},{c.green()},{c.blue()},40); color:{col}; border:1px solid {col}; "
                           "border-radius: 9px; padding: 1px 8px; font-weight: 700; font-size: 8pt;}")


def glyph(kind: str, color: str, size: int = 16) -> QtGui.QIcon:
    """Small drawn icons for the run controls."""
    pm = QtGui.QPixmap(size * 2, size * 2)
    pm.fill(Qt.GlobalColor.transparent)
    p = QtGui.QPainter(pm)
    p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
    s = size * 2
    c = QtGui.QColor(color)
    if kind == "stop":
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(c)
        p.drawRoundedRect(QtCore.QRectF(s * .26, s * .26, s * .48, s * .48), 3, 3)
    elif kind == "single":
        pen = QtGui.QPen(c, s * .09, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        path = QtGui.QPainterPath()
        pts = [(.10, .62), (.26, .62), (.26, .30), (.48, .30), (.48, .62), (.66, .62)]
        path.moveTo(s * pts[0][0], s * pts[0][1])
        for x, y in pts[1:]:
            path.lineTo(s * x, s * y)
        p.drawPath(path)
        p.setBrush(c)
        p.drawPolygon(QtGui.QPolygonF([QtCore.QPointF(s * .62, s * .44), QtCore.QPointF(s * .62, s * .80), QtCore.QPointF(s * .90, s * .62)]))
    p.end()
    return QtGui.QIcon(pm)


def card(title: str = "", dot: str = "", toggle: Optional[ToggleSwitch] = None) -> Tuple[QtWidgets.QFrame, QtWidgets.QGridLayout]:
    """A rounded settings card with an optional coloured dot, title and on / off switch; returns the card and its row grid."""
    f = QtWidgets.QFrame()
    f.setObjectName("scopeCard")
    f.setStyleSheet(CARD_QSS)
    outer = QtWidgets.QVBoxLayout(f)
    outer.setContentsMargins(10, 8, 10, 10)
    outer.setSpacing(6)
    if title or toggle is not None:
        head = QtWidgets.QHBoxLayout()
        head.setSpacing(8)
        if dot:
            d = QtWidgets.QLabel()
            d.setFixedSize(12, 12)
            d.setStyleSheet(f"background:{dot}; border-radius:6px; border:none;")
            head.addWidget(d)
        t = QtWidgets.QLabel(title)
        t.setStyleSheet("font-weight:600; font-size:10pt; background:transparent;")
        head.addWidget(t)
        head.addStretch(1)
        if toggle is not None:
            head.addWidget(toggle)
        outer.addLayout(head)
    grid = QtWidgets.QGridLayout()
    grid.setContentsMargins(0, 0, 0, 0)
    grid.setHorizontalSpacing(8)
    grid.setVerticalSpacing(5)
    grid.setColumnStretch(1, 1)
    outer.addLayout(grid)
    return f, grid


def add_row(grid: QtWidgets.QGridLayout, label: str, widget: QtWidgets.QWidget, tip: str = "") -> QtWidgets.QLabel:
    r = grid.rowCount()
    lab = QtWidgets.QLabel(label)
    lab.setProperty("dim", True)
    if tip:
        lab.setToolTip(tip)
        widget.setToolTip(tip)
    grid.addWidget(lab, r, 0)
    grid.addWidget(widget, r, 1)
    return lab


class ChevronCombo(QtWidgets.QComboBox):
    """A combo box that draws a small down chevron in its drop-down area (the application theme leaves the arrow out)."""

    def __init__(self) -> None:
        super().__init__()
        self.setStyleSheet("QComboBox { padding-right: 20px; }")

    def paintEvent(self, ev) -> None:
        super().paintEvent(ev)
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        c = QtGui.QColor(theme.TEXT if self.isEnabled() else theme.TEXT_DIM)
        c.setAlpha(190 if self.isEnabled() else 110)
        p.setPen(QtGui.QPen(c, 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        x, y = self.width() - 13.0, self.height() / 2.0
        p.drawPolyline(QtGui.QPolygonF([QtCore.QPointF(x - 3.5, y - 1.5), QtCore.QPointF(x, y + 2.0), QtCore.QPointF(x + 3.5, y - 1.5)]))
        p.end()


def combo(items, current=None) -> QtWidgets.QComboBox:
    cb = ChevronCombo()
    cb.setSizeAdjustPolicy(QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    cb.setMinimumContentsLength(6)
    for label, data in items:
        cb.addItem(label, data)
    if current is not None:
        cb.setCurrentIndex(max(0, cb.findData(current)))
    return cb


ACQ_LABELS = {"sample": "Sample", "peak": "Peak detect", "hires": "Hi-res", "average": "Average", "envelope": "Envelope"}


def fmt_points(n: int) -> str:
    """1000 -> "1 k points", 10000000 -> "10 M points"."""
    for scale, unit in ((1_000_000, "M"), (1_000, "k")):
        if n >= scale and n % scale == 0:
            return f"{n // scale} {unit} points"
    return f"{n} points"


def fmt_per_div(volts_full_screen: float) -> str:
    return fmt_si(volts_full_screen / SCOPE_DIVS_Y, "V") + "/div"


def fmt_time_div(t: float) -> str:
    return fmt_si(t, "s") + "/div"


def set_combo(cb: QtWidgets.QComboBox, data, add_label: str = "") -> None:
    """Select the item with ``data`` (adding it when the list lacks it) without emitting a signal."""
    i = cb.findData(data)
    if i < 0 and add_label:
        cb.addItem(add_label, data)
        i = cb.count() - 1
    cb.blockSignals(True)
    cb.setCurrentIndex(max(0, i))
    cb.blockSignals(False)


# ================================================================================================= top bar
class TopBar(QtWidgets.QWidget):
    run = QtCore.pyqtSignal()
    stop = QtCore.pyqtSignal()
    single = QtCore.pyqtSignal()
    force = QtCore.pyqtSignal()
    autoset = QtCore.pyqtSignal()
    timebase = QtCore.pyqtSignal(float)                  # chosen time per division
    settings_toggled = QtCore.pyqtSignal(bool)

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("scopeTop")
        lay = QtWidgets.QHBoxLayout(self)
        lay.setContentsMargins(10, 6, 10, 6)
        lay.setSpacing(6)
        self.b_run = QtWidgets.QPushButton(" Run")
        self.b_stop = QtWidgets.QPushButton(" Stop")
        self.b_single = QtWidgets.QPushButton(" Single")
        self.b_force = QtWidgets.QPushButton(" Force")
        self.b_auto = QtWidgets.QPushButton(" Autoset")
        tips = {self.b_run: "Run: acquire continuously  (Space)", self.b_stop: "Stop: freeze the display  (Space)",
                self.b_single: "Single: acquire one frame, then stop  (S)", self.b_force: "Force a trigger now  (F)",
                self.b_auto: "Autoset: let the scope choose ranges, timebase and trigger for the signals present  (A)"}
        self.b_run.setIcon(icon("play", "#ffffff", 14))
        self.b_stop.setIcon(glyph("stop", theme.TEXT, 14))
        self.b_single.setIcon(glyph("single", theme.TEXT, 14))
        self.b_force.setIcon(icon("bolt", theme.TEXT, 14))
        self.b_auto.setIcon(icon("refresh", theme.TEXT, 14))
        for b, sig in ((self.b_run, self.run), (self.b_stop, self.stop), (self.b_single, self.single), (self.b_force, self.force),
                       (self.b_auto, self.autoset)):
            b.setToolTip(tips[b])
            b.setIconSize(QtCore.QSize(14, 14))
            b.setFixedHeight(CTRL_H)
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.clicked.connect(lambda _=False, s=sig: s.emit())
            lay.addWidget(b)
        self.buttons = [self.b_run, self.b_stop, self.b_single, self.b_force, self.b_auto]
        lay.addStretch(1)

        self.tb_box, self.tb_combo = self._timebase_field()
        self.rate_box, self.rate_lbl = self._readout("Sample rate")
        self.rate_lbl.setToolTip("Samples per second: 5000 samples cover the 10 divisions")
        self.mem_box, self.mem_lbl = self._readout("Memory")
        self.mem_lbl.setToolTip("Points per channel in a frame; in roll mode the roll samples held")
        lay.addWidget(self.tb_box)
        lay.addWidget(self.rate_box)
        lay.addWidget(self.mem_box)
        self.pill = Pill()
        self.pill.setToolTip("Trig'd: triggered frames. Auto: free-running without a trigger. Wait: normal sweep waiting for a trigger. "
                             "Stop: frozen. Roll: continuous slow-timebase data.")
        self.fps = QtWidgets.QLabel("")
        self.fps.setStyleSheet(f"color:{theme.TEXT_DIM}; font-size:8.5pt;")
        self.fps.setMinimumWidth(48)
        self.fps.setToolTip("Frames per second delivered by the scope")
        self.status_box = QtWidgets.QFrame()
        self.status_box.setObjectName("scopeGroup")
        self.status_box.setStyleSheet(GROUP_QSS)
        sv = QtWidgets.QVBoxLayout(self.status_box)
        sv.setContentsMargins(10, 0, 2, 0)
        sv.setSpacing(1)
        cap = self.status_cap = QtWidgets.QLabel("STATUS")
        cap.setStyleSheet(CAPTION_QSS)
        row_w = QtWidgets.QWidget()
        row_w.setFixedHeight(CTRL_H)
        row = QtWidgets.QHBoxLayout(row_w)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        row.addWidget(self.pill, 0, Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(self.fps, 0, Qt.AlignmentFlag.AlignVCenter)
        sv.addWidget(cap)
        sv.addWidget(row_w)
        lay.addWidget(self.status_box)
        self.b_settings = QtWidgets.QToolButton()
        self.b_settings.setText(" Settings")
        self.b_settings.setIcon(icon("gear", theme.TEXT_DIM, 14))
        self.b_settings.setIconSize(QtCore.QSize(14, 14))
        self.b_settings.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.b_settings.setStyleSheet(SETTINGS_QSS)
        self.b_settings.setCheckable(True)
        self.b_settings.setChecked(True)
        self.b_settings.setFixedHeight(CTRL_H)
        self.b_settings.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.b_settings.setToolTip("Show / hide the settings tabs (Channel, Trigger, Acquisition, Math)")
        self.b_settings.toggled.connect(self.settings_toggled)
        lay.addSpacing(4)
        lay.addWidget(self.b_settings)
        for i in range(lay.count()):
            w = lay.itemAt(i).widget()
            if w is not None:
                lay.setAlignment(w, Qt.AlignmentFlag.AlignBottom)
        self._groups = [(self.mem_box,), (self.rate_box,), (self.fps, self.status_cap)]
        self._run = "stop"

    def _timebase_field(self) -> Tuple[QtWidgets.QWidget, QtWidgets.QComboBox]:
        """Caption, then [-] [time per division v] [+]: the arrows step the 1-2-5 series, the combo lists it."""
        w = QtWidgets.QWidget()
        v = QtWidgets.QVBoxLayout(w)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(1)
        cap = QtWidgets.QLabel("TIMEBASE")
        cap.setStyleSheet(CAPTION_QSS)
        row = QtWidgets.QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(3)
        self.tb_down = QtWidgets.QToolButton()
        self.tb_up = QtWidgets.QToolButton()
        for b, arrow, tip, step in ((self.tb_down, Qt.ArrowType.LeftArrow, "Shorter time per division: zoom in on the signal", -1),
                                    (self.tb_up, Qt.ArrowType.RightArrow, "Longer time per division: zoom out", 1)):
            b.setArrowType(arrow)
            b.setFixedSize(24, CTRL_H)
            b.setStyleSheet(STEP_QSS)
            b.setAutoRepeat(True)
            b.setAutoRepeatDelay(350)
            b.setAutoRepeatInterval(120)
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.setToolTip(tip)
            b.clicked.connect(lambda _=False, d=step: self._step_timebase(d))
        cb = ChevronCombo()
        cb.setMinimumWidth(122)
        cb.setFixedHeight(CTRL_H)
        cb.setStyleSheet("QComboBox { font-size:10.5pt; font-weight:600; padding-right: 20px; }")
        for t in SCOPE_TIME_PER_DIV:
            cb.addItem(fmt_time_div(t), t)
        cb.activated.connect(lambda i: self.timebase.emit(float(cb.itemData(i))))
        cb.setToolTip("Time per division (the mouse wheel over the waveform steps it)")
        row.addWidget(self.tb_down)
        row.addWidget(cb)
        row.addWidget(self.tb_up)
        v.addWidget(cap)
        v.addLayout(row)
        return w, cb

    def _step_timebase(self, delta: int) -> None:
        i = max(0, min(self.tb_combo.count() - 1, self.tb_combo.currentIndex() + delta))
        if i != self.tb_combo.currentIndex():
            self.tb_combo.setCurrentIndex(i)                    # shown at once, so repeated clicks keep stepping
            self.timebase.emit(float(self.tb_combo.itemData(i)))

    def _readout(self, caption: str) -> Tuple[QtWidgets.QWidget, QtWidgets.QLabel]:
        """A read-only value with a caption and a divider on its left: plain text, so it does not look like an input."""
        w = QtWidgets.QFrame()
        w.setObjectName("scopeGroup")
        w.setStyleSheet(GROUP_QSS)
        v = QtWidgets.QVBoxLayout(w)
        v.setContentsMargins(10, 0, 8, 0)
        v.setSpacing(1)
        c = QtWidgets.QLabel(caption.upper())
        c.setStyleSheet(CAPTION_QSS)
        val = QtWidgets.QLabel("—")
        val.setStyleSheet(VALUE_QSS)
        val.setMinimumWidth(84)
        val.setFixedHeight(CTRL_H)
        val.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
        v.addWidget(c)
        v.addWidget(val)
        return w, val

    def set_run(self, state: str, enabled: bool) -> None:
        """Mark the button of the current run state (Run green, Stop red, Single amber)."""
        self._run = state
        look = {"run": (self.b_run, "#12b866"), "stop": (self.b_stop, "#d8445e"), "single": (self.b_single, "#d99a1d")}
        for st, (b, col) in look.items():
            on = st == state
            b.setStyleSheet(f"QPushButton{{background:{col}; border-color:{col}; color:white; font-weight:600;}}" if on else "")
        for b in self.buttons:
            b.setEnabled(enabled)

    def set_timebase(self, per_div: float) -> None:
        set_combo(self.tb_combo, per_div, fmt_time_div(per_div))

    def set_hw(self, hw) -> None:
        """List the time-per-division choices of this scope hardware (a Hantek has fixed sample rates, an OWON a 1-2-5 series)."""
        if getattr(self, "_hw_key", None) == hw.key:
            return
        self._hw_key = hw.key
        cb = self.tb_combo
        cb.blockSignals(True)
        cb.clear()
        for t in hw.time_per_div():
            cb.addItem(fmt_time_div(t), t)
        cb.blockSignals(False)

    def set_readouts(self, rate: float, memory: str, status: str, fps: float) -> None:
        self.rate_lbl.setText(fmt_si(rate, "Sa/s"))
        self.mem_lbl.setText(memory)
        self.pill.set_status(status)
        self.fps.setText(f"{fps:.0f} fps" if fps >= 9.5 else f"{fps:.1f} fps" if fps > 0 else "")

    def resizeEvent(self, ev) -> None:
        super().resizeEvent(ev)
        self._fit()

    def _fit(self) -> None:
        """Drop the least important parts when the card is narrow: memory, sample rate, fps, then the button texts."""
        for g in self._groups:
            for w in g:
                w.setVisible(True)
        for b, t in zip(self.buttons, (" Run", " Stop", " Single", " Force", " Autoset")):
            b.setText(t)
        self.b_settings.setText(" Settings")
        for b in (self.tb_down, self.tb_up):
            b.setVisible(True)
        lay = self.layout()

        def need() -> int:
            return lay.minimumSize().width()

        for g in self._groups:
            if need() <= self.width():
                break
            for w in g:
                w.setVisible(False)
        if need() > self.width():
            self.b_settings.setText("")
        if need() > self.width():
            for b in (self.tb_down, self.tb_up):
                b.setVisible(False)
        if need() > self.width():
            for b in self.buttons[1:]:
                b.setText("")
        if need() > self.width():
            self.b_run.setText("")
        for b in (self.b_auto, self.b_force):
            b.setVisible(True)
        for b in (self.b_auto, self.b_force):
            if need() > self.width():
                b.setVisible(False)


# ================================================================================================= right settings tabs
class SettingsPanel(QtWidgets.QTabWidget):
    """Channel / Trigger / Acquisition / Math. ``load`` shows a ScopeSettings; user edits leave as ``changed(partial dict)`` or,
    for display options, as ``display_changed(key)`` with the value stored in ``disp``."""
    changed = QtCore.pyqtSignal(dict)
    display_changed = QtCore.pyqtSignal(str)
    calibrate_requested = QtCore.pyqtSignal()
    flash_requested = QtCore.pyqtSignal()
    clear_persistence = QtCore.pyqtSignal()
    select_channel = QtCore.pyqtSignal(str)

    def __init__(self, disp: Dict) -> None:
        super().__init__()
        self.disp = disp
        self.setStyleSheet(TABS_QSS)
        self.setDocumentMode(True)
        self.tabBar().setDrawBase(False)
        self.s: Optional[ScopeSettings] = None
        self._edit: Dict[QtWidgets.QWidget, float] = {}          # widget -> time of the user's last edit
        self._loading = False
        self._skipped = False
        self.ch: Dict[str, Dict[str, QtWidgets.QWidget]] = {}
        self.addTab(self._scroll(self._build_channels()), "Channel")
        self.addTab(self._scroll(self._build_trigger()), "Trigger")
        self.addTab(self._scroll(self._build_acquisition()), "Acquisition")
        self.addTab(self._scroll(self._build_math()), "Math")

    @staticmethod
    def _scroll(body: QtWidgets.QWidget) -> QtWidgets.QScrollArea:
        sa = QtWidgets.QScrollArea()
        sa.setWidgetResizable(True)
        sa.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        sa.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        sa.setStyleSheet("QScrollArea{background:transparent;} QScrollArea > QWidget > QWidget{background:transparent;}")
        sa.setWidget(body)
        return sa

    @staticmethod
    def _page() -> Tuple[QtWidgets.QWidget, QtWidgets.QVBoxLayout]:
        w = QtWidgets.QWidget()
        v = QtWidgets.QVBoxLayout(w)
        v.setContentsMargins(8, 10, 8, 10)
        v.setSpacing(10)
        return w, v

    def _touch(self, w: QtWidgets.QWidget) -> None:
        self._edit[w] = time.monotonic()

    def _busy(self, w: QtWidgets.QWidget) -> bool:
        """True while the user is editing ``w`` (a recent edit, a popup, half-typed text): ``load`` leaves it alone."""
        busy = time.monotonic() - self._edit.get(w, 0.0) < 1.0
        if isinstance(w, QtWidgets.QComboBox) and w.view().isVisible():
            busy = True
        elif isinstance(w, QtWidgets.QAbstractSpinBox):
            le = w.lineEdit()
            busy = busy or (le is not None and le.hasFocus() and le.isModified())
        elif isinstance(w, QtWidgets.QLineEdit):
            busy = busy or w.hasFocus()
        self._skipped = self._skipped or busy
        return busy

    def _emit(self, w: QtWidgets.QWidget, changes: dict) -> None:
        if self._loading:
            return
        self._touch(w)
        self.changed.emit(changes)

    def _wire_combo(self, cb: QtWidgets.QComboBox, make: Callable[[object], dict]) -> None:
        cb.activated.connect(lambda i, c=cb: self._emit(c, make(c.itemData(i))))

    # ------------------------------------------------------------------ Channel tab
    def _build_channels(self) -> QtWidgets.QWidget:
        page, v = self._page()
        for name in ("CH1", "CH2", "CH3", "CH4"):
            w: Dict[str, QtWidgets.QWidget] = {}
            sw = ToggleSwitch(True)
            f, g = card(name, CH_COLORS[name], sw)
            f.setProperty("channel", name)
            w["card"] = f
            w["on"] = sw
            sw.toggled.connect(lambda on, n=name, s=sw: self._emit(s, {"channels": {n: {"enabled": bool(on)}}}))
            w["coupling"] = combo([(c, c) for c in SCOPE_COUPLINGS])
            w["coupling_lbl"] = add_row(g, "Coupling", w["coupling"], "DC passes everything, AC blocks the DC level, GND connects the input to ground")
            w["probe"] = combo([(f"{p:g}×", p) for p in SCOPE_PROBES])
            add_row(g, "Probe", w["probe"], "The attenuation of the probe; the scale follows it")
            w["scale"] = combo([(fmt_per_div(r), r) for r in scope_ranges(10.0)])
            add_row(g, "Scale", w["scale"], "Volts per division at the probe tip (10 divisions = the full ADC range)")
            w["offset"] = plain_spin(-5.0, 5.0, 2, 0.1, " div")
            add_row(g, "Offset", w["offset"], "Where 0 V sits on the screen, in divisions from the centre (drag the numbered marker "
                                              "at the left edge of the waveform)")
            w["bw"] = combo([("Full", "full"), ("250 MHz", "250m"), ("20 MHz", "20m")])
            w["bw_lbl"] = add_row(g, "Bandwidth", w["bw"], "Low-pass filter of the input: 20 MHz or 250 MHz instead of the full bandwidth "
                                                           "removes high-frequency noise")
            w["invert"] = QtWidgets.QCheckBox("Invert")
            w["invert"].setToolTip("Turn the trace upside down in software (the trigger still sees the real signal)")
            w["label"] = QtWidgets.QLineEdit()
            w["label"].setPlaceholderText("Label")
            w["label"].setMaxLength(24)
            row = QtWidgets.QHBoxLayout()
            row.addWidget(w["invert"])
            row.addWidget(w["label"], 1)
            g.addLayout(row, g.rowCount(), 0, 1, 2)
            w["coupling"].activated.connect(lambda i, n=name: self._emit(self.ch[n]["coupling"], {"channels": {n: {"coupling": self.ch[n]["coupling"].itemData(i)}}}))
            w["probe"].activated.connect(lambda i, n=name: self._probe_chosen(n, float(self.ch[n]["probe"].itemData(i))))
            w["scale"].activated.connect(lambda i, n=name: self._emit(self.ch[n]["scale"], {"channels": {n: {"range_v": float(self.ch[n]["scale"].itemData(i))}}}))
            w["offset"].valueChanged.connect(lambda val, n=name: self._emit(self.ch[n]["offset"], {"channels": {n: {"offset": 0.5 + val / SCOPE_DIVS_Y}}}))
            w["bw"].activated.connect(lambda i, n=name: self._emit(self.ch[n]["bw"], {"channels": {n: {"bandwidth": self.ch[n]["bw"].itemData(i)}}}))
            w["invert"].toggled.connect(lambda on, n=name: self._emit(self.ch[n]["invert"], {"channels": {n: {"invert": bool(on)}}}))
            w["label"].editingFinished.connect(lambda n=name: self._emit(self.ch[n]["label"], {"channels": {n: {"label": self.ch[n]["label"].text().strip()}}}))
            f.mousePressEvent = lambda ev, n=name: self.select_channel.emit(n)         # clicking a card selects the channel
            self.ch[name] = w
            v.addWidget(f)
        v.addStretch(1)
        return page

    def _probe_chosen(self, name: str, probe: float) -> None:
        cur = self.s.channels[name] if self.s is not None else None
        changes: dict = {"probe": probe}
        if cur is not None:                                    # the input range stays: the scale in probe-tip volts follows the ratio
            changes["range_v"] = cur.range_v / cur.probe * probe
        self._emit(self.ch[name]["probe"], {"channels": {name: changes}})

    # ------------------------------------------------------------------ Trigger tab
    def _build_trigger(self) -> QtWidgets.QWidget:
        page, v = self._page()
        self.trig_on = ToggleSwitch(True)
        self.trig_on.setEnabled(False)
        self.trig_on.setToolTip("An oscilloscope always triggers; use the sweep mode Auto to run without waiting for one")
        f, g = card("Trigger", theme.GREEN, self.trig_on)
        self.t: Dict[str, QtWidgets.QWidget] = {}
        t = self.t
        t["mode"] = combo([(lab, k) for k, lab in TRIGGER_LABELS.items()])
        self.t_mode_lbl = add_row(g, "Mode", t["mode"], "Edge: a rising or falling edge. Slope: an edge whose duration between two levels is "
                                                       "compared with a time. Pulse: a pulse whose width is compared with a time.")
        t["source"] = combo([("CH1", "CH1"), ("CH2", "CH2"), ("EXT", "EXT")])
        self.t_src_lbl = add_row(g, "Source", t["source"], "EXT is the MULTI port as a TTL trigger input")
        t["condition"] = combo([("↗  Rising", "rise"), ("↘  Falling", "fall")])
        self.t_cond_lbl = add_row(g, "Slope", t["condition"])
        t["compare"] = combo([("Longer than", ">"), ("Equal to", "="), ("Shorter than", "<")])
        self.t_cmp_lbl = add_row(g, "When", t["compare"], "How the pulse width / slope time must compare with the set time (equal = within 5 %)")
        t["width"] = SiBox("s", SCOPE_WIDTH_RANGE[0], SCOPE_WIDTH_RANGE[1])
        self.t_width_lbl = add_row(g, "Time", t["width"], "Pulse width / slope time")
        t["level"] = SiBox("V", -500.0, 500.0, linear=0.01)
        self.t_level_lbl = add_row(g, "Level", t["level"], "Trigger level at the probe tip (drag the T marker at the right edge)")
        t["level_low"] = SiBox("V", -500.0, 500.0, linear=0.01)
        self.t_low_lbl = add_row(g, "Low level", t["level_low"], "Slope trigger: the lower of the two levels")
        t["position"] = plain_spin(0.0, 100.0, 0, 5.0, " %")
        add_row(g, "Position", t["position"], "Where the trigger point sits on the screen width (drag the marker at the top edge)")
        t["holdoff"] = SiBox("s", SCOPE_HOLDOFF_RANGE[0], SCOPE_HOLDOFF_RANGE[1])
        add_row(g, "Holdoff", t["holdoff"], "The shortest time between two triggers")
        t["sweep"] = SegmentedControl([("auto", "Auto"), ("normal", "Normal"), ("once", "Single")])
        add_row(g, "Sweep", t["sweep"], "Auto free-runs when no trigger arrives, Normal waits for one, Single takes one frame and stops")
        self._wire_combo(t["mode"], lambda d: {"trigger": {"mode": d}})
        self._wire_combo(t["source"], lambda d: {"trigger": {"source": d}})
        self._wire_combo(t["condition"], lambda d: {"trigger": {"condition": d}})
        self._wire_combo(t["compare"], lambda d: {"trigger": {"compare": d}})
        t["width"].valueChanged.connect(lambda val: self._emit(t["width"], {"trigger": {"width_s": val}}))
        t["level"].valueChanged.connect(lambda val: self._emit(t["level"], {"trigger": {"level": val}}))
        t["level_low"].valueChanged.connect(lambda val: self._emit(t["level_low"], {"trigger": {"level_low": val}}))
        t["position"].valueChanged.connect(lambda val: self._emit(t["position"], {"trigger": {"position": val / 100.0}}))
        t["holdoff"].valueChanged.connect(lambda val: self._emit(t["holdoff"], {"trigger": {"holdoff_s": val}}))
        t["sweep"].changed.connect(lambda k: self._emit(t["sweep"], {"trigger": {"sweep": k}}))
        v.addWidget(f)
        v.addStretch(1)
        return page

    # ------------------------------------------------------------------ Acquisition tab
    def _build_acquisition(self) -> QtWidgets.QWidget:
        page, v = self._page()
        f, g = card("Acquisition", theme.BLUE)
        self.a: Dict[str, QtWidgets.QWidget] = {}
        a = self.a
        a["tb"] = combo([(fmt_time_div(t), t) for t in SCOPE_TIME_PER_DIV])
        add_row(g, "Timebase", a["tb"], "Time per division; 5000 samples cover the 10 divisions")
        a["rate"] = combo([(fmt_si(scope_rate(5000 / (t * 10)), "Sa/s"), scope_rate(5000 / (t * 10))) for t in SCOPE_TIME_PER_DIV])
        add_row(g, "Sample rate", a["rate"], "The sample rate follows the timebase: choosing one sets the other")
        a["rl"] = combo([(fmt_points(n), n) for n in (1000, 10000, 100000, 1000000, 5000000, 10000000)])
        self.a_rl_lbl = add_row(g, "Record length", a["rl"], "Points per channel and frame. The sample rate is the record length divided by the "
                                                              "timebase; a long record takes longer to transfer.")
        a["acq"] = combo([(lab, k) for k, lab in ACQ_LABELS.items()])
        self.a_acq_lbl = add_row(g, "Acquire mode", a["acq"], "Sample: one value per interval. Peak detect: the extremes of each interval. Hi-res: the "
                                                             "average of each interval (more bits). Average: several acquisitions averaged. "
                                                             "Envelope: the extremes over several acquisitions.")
        a["navg"] = combo([(str(n), n) for n in (2, 4, 8, 16, 32, 64, 128, 256, 512)])
        self.a_navg_lbl = add_row(g, "Acquisitions", a["navg"], "Acquisitions averaged by the scope in the Average mode")
        a["roll"] = combo([("Auto (slow timebases)", "auto"), ("On", "on"), ("Off", "off")])
        self.a_roll_lbl = add_row(g, "Roll mode", a["roll"], "Roll: continuous data that scrolls right to left, instead of triggered frames. Auto switches to it at "
                                           "2.5 kSa/s and below.")
        a["peak"] = QtWidgets.QCheckBox("Peak detect")
        a["peak"].setToolTip("Every sample pair is the minimum and maximum of its interval, so narrow glitches are not missed")
        g.addWidget(a["peak"], g.rowCount(), 0, 1, 2)
        a["avg"] = combo([("Off" if n == 1 else f"{n} frames", n) for n in AVERAGES])
        add_row(g, "Averaging", a["avg"], "Average this many frames in the display and in the measurements (reduces noise on repetitive signals)")
        a["persist"] = combo([(lab, s) for s, lab in PERSISTENCE])
        add_row(g, "Persistence", a["persist"], "Keep earlier traces on the screen, fading out over this time")
        a["clear"] = QtWidgets.QPushButton("Clear persistence")
        a["clear"].setProperty("kind", "ghost")
        g.addWidget(a["clear"], g.rowCount(), 0, 1, 2)
        a["multi"] = combo([(lab, k) for k, lab in MULTI_LABELS.items() if k != "trigger_in"])
        self.a_multi_lbl = add_row(g, "MULTI port", a["multi"], "The MULTI connector: a trigger output (TTL pulse at every trigger) or a fixed TTL output level. "
                                              "With the trigger source EXT it is the trigger input.")
        self._wire_combo(a["tb"], lambda d: {"time_per_div": d})
        self._wire_combo(a["rate"], lambda d: {"sample_rate": d})
        self._wire_combo(a["roll"], lambda d: {"roll": d})
        self._wire_combo(a["rl"], lambda d: {"record_length": int(d)})
        self._wire_combo(a["acq"], lambda d: {"acq_mode": d})
        self._wire_combo(a["navg"], lambda d: {"averages": int(d)})
        a["peak"].toggled.connect(lambda on: self._emit(a["peak"], {"peak": bool(on)}))
        self._wire_combo(a["multi"], lambda d: {"multi": d})
        a["avg"].activated.connect(lambda i: self._set_disp("average", int(a["avg"].itemData(i))))
        a["persist"].activated.connect(lambda i: self._set_disp("persist", float(a["persist"].itemData(i))))
        a["clear"].clicked.connect(lambda: self.clear_persistence.emit())
        v.addWidget(f)
        f2, g2 = card("Device")
        self.dev_card = f2
        self.b_cal = QtWidgets.QPushButton("Calibrate…")
        self.b_cal.setToolTip("Zero-offset calibration of the inputs: disconnect the probes first. It saves a calibration file next to the "
                              "scope package and takes a minute or so.")
        self.b_flash = QtWidgets.QPushButton("Save flash backup…")
        self.b_flash.setToolTip("Read the scope's calibration flash and save it to a file. Nothing is ever written to the flash.")
        g2.addWidget(self.b_cal, 0, 0, 1, 2)
        g2.addWidget(self.b_flash, 1, 0, 1, 2)
        self.b_cal.clicked.connect(lambda: self.calibrate_requested.emit())
        self.b_flash.clicked.connect(lambda: self.flash_requested.emit())
        v.addWidget(f2)
        v.addStretch(1)
        return page

    # ------------------------------------------------------------------ Math tab
    def _build_math(self) -> QtWidgets.QWidget:
        page, v = self._page()
        sw = ToggleSwitch(False)
        f, g = card("Math", CH_COLORS["MATH"], sw)
        self.m: Dict[str, QtWidgets.QWidget] = {"on": sw}
        m = self.m
        m["op"] = combo([(op, op) for op in sm.MATH_OPS], self.disp["math_op"])
        add_row(g, "Operation", m["op"], "Computed sample by sample from CH1 and CH2")
        m["scale"] = combo([(fmt_per_div(s * SCOPE_DIVS_Y), s) for s in MATH_SCALES])
        add_row(g, "Scale", m["scale"], "Volts per division of the math trace")
        m["offset"] = plain_spin(-5.0, 5.0, 2, 0.1, " div")
        add_row(g, "Offset", m["offset"], "Where 0 V of the math trace sits, in divisions from the centre (drag the M marker)")
        sw.toggled.connect(lambda on: self._set_disp("math_on", bool(on)))
        m["op"].activated.connect(lambda i: self._set_disp("math_op", m["op"].itemData(i)))
        m["scale"].activated.connect(lambda i: self._set_disp("math_scale", float(m["scale"].itemData(i))))
        m["offset"].valueChanged.connect(lambda val: self._set_disp("math_pos", 0.5 + val / SCOPE_DIVS_Y))
        v.addWidget(f)

        sw2 = ToggleSwitch(False)
        f2, g2 = card("FFT", "#7ee0c3", sw2)
        self.m["fft_on"] = sw2
        m["fft_src"] = combo([("CH1", "CH1"), ("CH2", "CH2"), ("Math", "MATH")])
        add_row(g2, "Source", m["fft_src"])
        m["fft_win"] = combo([(w.capitalize(), w) for w in sm.FFT_WINDOWS], self.disp["fft_window"])
        add_row(g2, "Window", m["fft_win"], "The window reduces spectral leakage: Hann is a good default, rectangular suits whole periods")
        m["fft_unit"] = combo([(u, u) for u in sm.FFT_UNITS], self.disp["fft_unit"])
        add_row(g2, "Unit", m["fft_unit"], "dBV: decibels relative to 1 V rms. Vrms: volts rms per component.")
        m["fft_span"] = combo([(lab, s) for s, lab in FFT_SPANS], self.disp["fft_span"])
        add_row(g2, "Span", m["fft_span"], "The part of 0 ... half the sample rate that the plot shows")
        sw2.toggled.connect(lambda on: self._set_disp("fft_on", bool(on)))
        m["fft_src"].activated.connect(lambda i: self._set_disp("fft_source", m["fft_src"].itemData(i)))
        m["fft_win"].activated.connect(lambda i: self._set_disp("fft_window", m["fft_win"].itemData(i)))
        m["fft_unit"].activated.connect(lambda i: self._set_disp("fft_unit", m["fft_unit"].itemData(i)))
        m["fft_span"].activated.connect(lambda i: self._set_disp("fft_span", float(m["fft_span"].itemData(i))))
        v.addWidget(f2)
        v.addStretch(1)
        return page

    def _set_disp(self, key: str, value) -> None:
        if self._loading:
            return
        self.disp[key] = value
        self.display_changed.emit(key)

    # ------------------------------------------------------------------ show values
    def load(self, s: ScopeSettings, editable: bool = True) -> bool:
        """Show ``s`` in the instrument controls (a control the user is editing is left alone); False when one was skipped."""
        self.s = s
        self._loading = True
        self._skipped = False
        try:
            hw = s.hw
            self._apply_hw(hw)
            for name, w in self.ch.items():
                if name not in s.channels:
                    continue
                c = s.channels[name]
                self._set(w["on"], c.enabled, lambda x, v: x.setChecked(v))
                set_combo(w["bw"], c.bandwidth) if not self._busy(w["bw"]) else None
                set_combo(w["coupling"], c.coupling) if not self._busy(w["coupling"]) else None
                if not self._busy(w["probe"]):
                    set_combo(w["probe"], c.probe, f"{c.probe:g}×")
                if not self._busy(w["scale"]):
                    cb = w["scale"]
                    cb.blockSignals(True)
                    cb.clear()
                    for r in hw.ranges_for(c.probe):
                        cb.addItem(fmt_per_div(r), r)
                    cb.blockSignals(False)
                    set_combo(cb, min(hw.ranges_for(c.probe), key=lambda r: abs(r - c.range_v)))
                self._set(w["offset"], round((c.offset - 0.5) * SCOPE_DIVS_Y, 2), lambda x, v: x.setValue(v))
                self._set(w["invert"], c.invert, lambda x, v: x.setChecked(v))
                if not self._busy(w["label"]):
                    w["label"].setText(c.label)
                for key in ("coupling", "probe", "scale", "offset", "invert", "label", "bw"):
                    w[key].setEnabled(editable and c.enabled or key == "on")
                w["on"].setEnabled(editable)
            tr = s.trigger
            t = self.t
            for key, val in (("mode", tr.mode), ("source", tr.source), ("condition", tr.condition), ("compare", tr.compare)):
                if not self._busy(t[key]):
                    set_combo(t[key], val)
            self._set(t["width"], tr.width_s, lambda x, v: x.setValue(v))
            ch = s.channels.get(tr.source)
            if ch is not None:
                lo, hi = ch.ylim()
                for key in ("level", "level_low"):
                    t[key].blockSignals(True)
                    t[key].setRange(lo, hi)
                    t[key].blockSignals(False)
                    t[key].linear = (hi - lo) / 100.0
            self._set(t["level"], tr.level, lambda x, v: x.setValue(v))
            self._set(t["level_low"], tr.level_low, lambda x, v: x.setValue(v))
            self._set(t["position"], round(tr.position * 100), lambda x, v: x.setValue(v))
            self._set(t["holdoff"], tr.holdoff_s, lambda x, v: x.setValue(v))
            if not self._busy(t["sweep"]):
                t["sweep"].set_current(tr.sweep)
            ext = tr.source == "EXT"
            pulse, slope = tr.mode == "pulse", tr.mode == "slope"
            t["mode"].setEnabled(editable and not ext)
            self.t_cond_lbl.setText("Polarity" if pulse else "Slope")
            t["condition"].setItemText(0, "+  Positive" if pulse else "↗  Rising")
            t["condition"].setItemText(1, "−  Negative" if pulse else "↘  Falling")
            for wdg in (t["compare"], self.t_cmp_lbl, t["width"], self.t_width_lbl):
                wdg.setVisible((pulse or slope) and not ext)
            for wdg in (t["level"], self.t_level_lbl):
                wdg.setVisible(not ext)
            self.t_level_lbl.setText("High level" if slope else "Level")
            for wdg in (t["level_low"], self.t_low_lbl):
                wdg.setVisible(slope and not ext)
            a = self.a
            if hw.tpd_list and getattr(self, "_rate_samples", None) != s.samples:           # the rates follow the record length
                self._rate_samples = s.samples
                a["rate"].blockSignals(True)
                a["rate"].clear()
                for r in self._rates(hw, s.samples):
                    a["rate"].addItem(fmt_si(r, "Sa/s"), r)
                a["rate"].blockSignals(False)
            if not self._busy(a["tb"]):
                set_combo(a["tb"], min(hw.time_per_div(), key=lambda x: abs(math.log(x / s.time_per_div))))
            if not self._busy(a["rate"]):
                set_combo(a["rate"], min((a["rate"].itemData(i) for i in range(a["rate"].count())), key=lambda r: abs(math.log(r / s.sample_rate))))
            if not self._busy(a["roll"]):
                set_combo(a["roll"], s.roll)
            for key, val in (("rl", s.record_length), ("acq", s.acq_mode), ("navg", s.averages)):
                if not self._busy(a[key]):
                    set_combo(a[key], val)
                a[key].setEnabled(editable)
            show_avg = s.acq_mode == "average" and "average" in hw.acq_modes
            for x in (a["navg"], self.a_navg_lbl):
                x.setVisible(show_avg)
            self._set(a["peak"], s.peak, lambda x, v: x.setChecked(v))
            if not self._busy(a["multi"]):
                multi = "trigger_out" if s.multi == "trigger_in" else s.multi
                set_combo(a["multi"], multi)
            a["multi"].setEnabled(editable and not ext and hw.has_multi)
            for key in ("tb", "rate", "roll", "peak", "multi"):
                if key != "multi":
                    a[key].setEnabled(editable)
            self.b_cal.setEnabled(editable)
            self.b_flash.setEnabled(editable)
            for key in self.t:
                if key not in ("mode",):
                    self.t[key].setEnabled(editable)
        finally:
            self._loading = False
        return not self._skipped

    def _apply_hw(self, hw) -> None:
        """Offer only what this scope hardware has: its sample rates, ranges, couplings, trigger sources and modes, and the MULTI port,
        peak detect and roll mode when it has them (a Hantek 6022 has no MULTI port, no peak detect, DC coupling only, edge trigger)."""
        if getattr(self, "_hw_key", None) == hw.key:
            return
        self._hw_key = hw.key
        for cb, items in ((self.a["tb"], [(fmt_time_div(t), t) for t in hw.time_per_div()]),
                          (self.a["rate"], [(fmt_si(r, "Sa/s"), r) for r in self._rates(hw)]),
                          (self.t["source"], [(k, k) for k in hw.trigger_sources]),
                          (self.t["mode"], [(lab, k) for k, lab in TRIGGER_LABELS.items() if k in hw.trigger_modes])):
            cb.blockSignals(True)
            cb.clear()
            for label, data in items:
                cb.addItem(label, data)
            cb.blockSignals(False)
        for w in self.ch.values():
            cb = w["coupling"]
            cb.blockSignals(True)
            cb.clear()
            for c in hw.couplings:
                cb.addItem(c, c)
            cb.blockSignals(False)
            for x in (cb, w["coupling_lbl"]):
                x.setVisible(len(hw.couplings) > 1)
        for x in (self.a["multi"], self.a_multi_lbl):
            x.setVisible(hw.has_multi)
        cb = self.a["multi"]                                          # the modes of this scope: a MULTI port, or the USBscope50's COMP output
        cb.blockSignals(True)
        cb.clear()
        for key in hw.multi_modes:
            if key != "trigger_in":
                cb.addItem(MULTI_LABELS.get(key, key), key)
        cb.blockSignals(False)
        comp = "comp_on" in hw.multi_modes
        self.a_multi_lbl.setText("Reference output" if comp else "MULTI port")
        for x in (cb, self.a_multi_lbl):
            x.setToolTip(MULTI_TIPS["comp" if comp else "multi"])
        self.a["peak"].setVisible(hw.peak)
        for name, w in self.ch.items():
            w["card"].setVisible(name in hw.channels)
            bw = w["bw"]
            bw.blockSignals(True)
            bw.clear()
            for key in hw.bandwidth_limits:
                bw.addItem({"full": "Full", "250m": "250 MHz", "20m": "20 MHz"}.get(key, key), key)
            bw.blockSignals(False)
            for x in (bw, w["bw_lbl"]):
                x.setVisible(len(hw.bandwidth_limits) > 1)
        rl = self.a["rl"]
        rl.blockSignals(True)
        rl.clear()
        for n in hw.record_lengths:
            rl.addItem(fmt_points(n), n)
        rl.blockSignals(False)
        acq = self.a["acq"]
        acq.blockSignals(True)
        acq.clear()
        for key in hw.acq_modes:
            acq.addItem(ACQ_LABELS.get(key, key), key)
        acq.blockSignals(False)
        for x in (rl, self.a_rl_lbl):
            x.setVisible(len(hw.record_lengths) > 1)
        for x in (acq, self.a_acq_lbl):
            x.setVisible(len(hw.acq_modes) > 1)
        for x in (self.a["roll"], self.a_roll_lbl):
            x.setVisible(hw.has_roll)
        self.b_cal.setVisible(hw.has_calibrate)
        self.b_flash.setVisible(hw.has_flash)
        self.dev_card.setVisible(hw.has_calibrate or hw.has_flash)
        fft = self.m["fft_src"]
        fft.blockSignals(True)
        fft.clear()
        for n in hw.channels:
            fft.addItem(n, n)
        fft.addItem("Math", "MATH")
        fft.blockSignals(False)
        self.t["holdoff"].setRange(*hw.holdoff_range)
        self.t["width"].setRange(*hw.width_range)
        hantek = hw.key == "hantek6022"
        self.b_cal.setText("Measure zero offset…" if hantek else "Calibrate…")
        self.b_cal.setToolTip("Measure the zero offset of both inputs at every gain, with the probes disconnected or the inputs shorted. "
                              "The result is kept while the scope is connected." if hantek else
                              "Zero-offset calibration of the inputs: disconnect the probes first. It saves a calibration file next to the "
                              "scope package and takes a minute or so.")
        self.b_flash.setText("Save EEPROM backup…" if hantek else "Save flash backup…")
        self.b_flash.setToolTip("Read the scope's EEPROM (its calibration values) and save it to a file. Nothing is ever written to it."
                                if hantek else "Read the scope's calibration flash and save it to a file. Nothing is ever written to the flash.")
        self.a["roll"].setToolTip(f"Roll: continuous data that scrolls right to left, instead of triggered frames. Auto switches to it at "
                                  f"{fmt_si(hw.roll_rate, 'Sa/s')} and below.")

    @staticmethod
    def _rates(hw, samples: int = 5000) -> list:
        if hw.tpd_list:
            return [samples / (t * 10) for t in hw.time_per_div()]
        return sorted(hw.rates, reverse=True) if hw.rates else [scope_rate(5000 / (t * 10)) for t in hw.time_per_div()]

    def load_display(self) -> None:
        """Show the display options (``disp``)."""
        self._loading = True
        try:
            d = self.disp
            set_combo(self.a["avg"], d["average"])
            set_combo(self.a["persist"], d["persist"])
            m = self.m
            m["on"].setChecked(d["math_on"])
            set_combo(m["op"], d["math_op"])
            set_combo(m["scale"], min(MATH_SCALES, key=lambda x: abs(math.log(x / d["math_scale"]))))
            m["offset"].setValue(round((d["math_pos"] - 0.5) * SCOPE_DIVS_Y, 2))
            m["fft_on"].setChecked(d["fft_on"])
            set_combo(m["fft_src"], d["fft_source"])
            set_combo(m["fft_win"], d["fft_window"])
            set_combo(m["fft_unit"], d["fft_unit"])
            set_combo(m["fft_span"], d["fft_span"])
        finally:
            self._loading = False

    def _set(self, w: QtWidgets.QWidget, value, apply: Callable) -> None:
        if self._busy(w):
            return
        w.blockSignals(True)
        apply(w, value)
        w.blockSignals(False)


# ================================================================================================= bottom tabs
def _table(columns: List[str], stretch_first: bool = False) -> QtWidgets.QTableWidget:
    t = QtWidgets.QTableWidget(0, len(columns))
    t.setHorizontalHeaderLabels(columns)
    t.verticalHeader().setVisible(False)
    t.verticalHeader().setDefaultSectionSize(24)
    t.setShowGrid(False)
    t.setAlternatingRowColors(False)
    t.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.NoSelection)
    t.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
    t.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    hh = t.horizontalHeader()
    hh.setStretchLastSection(False)
    hh.setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.Stretch)
    if stretch_first:
        hh.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
    t.setStyleSheet(f"QTableWidget{{background:{theme.INPUT}; border:1px solid {theme.BORDER}; border-radius:6px;}}"
                    f"QTableWidget::item{{padding:1px 8px;}}")
    return t


def _cell(text: str, color: str = "", align=Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft) -> QtWidgets.QTableWidgetItem:
    it = QtWidgets.QTableWidgetItem(text)
    it.setTextAlignment(int(align))
    if color:
        it.setForeground(QtGui.QColor(color))
    return it


def fmt_measure(key: str, value: float) -> str:
    if value is None or isinstance(value, float) and math.isnan(value):
        return "—"
    unit = PAIR_MEASURES[key][1] if key in PAIR_MEASURES else sm.MEASUREMENTS[key][1]
    if unit == "%":
        return f"{value:.1f} %"
    if unit == "°":
        return f"{value:.1f} °"
    return fmt_si(value, unit)


class MeasurePage(QtWidgets.QWidget):
    changed = QtCore.pyqtSignal()

    def __init__(self, disp: Dict) -> None:
        super().__init__()
        self.disp = disp
        v = QtWidgets.QVBoxLayout(self)
        v.setContentsMargins(0, 6, 0, 0)
        v.setSpacing(6)
        bar = QtWidgets.QHBoxLayout()
        self.b_params = QtWidgets.QToolButton()
        self.b_params.setText("Parameters ▾")
        self.b_params.setToolTip("Choose the measurements in the table")
        self.b_params.setPopupMode(QtWidgets.QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QtWidgets.QMenu(self.b_params)
        menu.aboutToShow.connect(lambda m=menu: (m.clear(), self._fill_menu(m)))
        self.b_params.setMenu(menu)
        self.b_params.setStyleSheet(f"QToolButton{{border:1px solid {theme.BORDER_HI}; border-radius:5px; padding:3px 10px;}}"
                                    f"QToolButton:hover{{border-color:{theme.ACCENT};}}")
        self.window_combo = combo([("Whole frame", "frame"), ("Between cursors", "cursors")])
        self.window_combo.setToolTip("Measure the whole frame, or only the part between the X cursors")
        self.window_combo.activated.connect(lambda i: self._window(self.window_combo.itemData(i)))
        self.source_combo = combo([("In the app", "app"), ("By the scope", "scope")])
        self.source_combo.setToolTip("The application measures the samples it has, or the scope measures with its own measurement engine "
                                     "(on the full acquisition; read about once a second)")
        self.source_combo.activated.connect(lambda i: self._source(self.source_combo.itemData(i)))
        self.source_combo.setVisible(False)
        bar.addWidget(self.b_params)
        bar.addWidget(self.window_combo)
        bar.addWidget(self.source_combo)
        bar.addStretch(1)
        self.note = QtWidgets.QLabel("")
        self.note.setProperty("dim", True)
        bar.addWidget(self.note)
        v.addLayout(bar)
        self.table = _table(["Parameter", "CH1", "CH2"], stretch_first=True)
        self.table.horizontalHeader().setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        v.addWidget(self.table, 1)
        self.columns: List[str] = ["CH1", "CH2"]

    def _window(self, key: str) -> None:
        self.disp["measure_window"] = key
        self.changed.emit()

    def _source(self, key: str) -> None:
        self.disp["measure_source"] = key
        self.window_combo.setEnabled(key == "app")
        self.changed.emit()

    def set_scope_source(self, available: bool) -> None:
        """The choice "Measured by the scope" exists for scopes that have measurements of their own."""
        self.source_combo.setVisible(available)
        if not available and self.disp.get("measure_source") == "scope":
            self.disp["measure_source"] = "app"
        set_combo(self.source_combo, self.disp.get("measure_source", "app"))
        self.window_combo.setEnabled(self.disp.get("measure_source", "app") == "app")

    def _fill_menu(self, m: QtWidgets.QMenu) -> None:
        keys = self.disp["measures"]
        for key, (label, unit) in sm.MEASUREMENTS.items():
            a = m.addAction(f"{label}  [{unit}]")
            a.setCheckable(True)
            a.setChecked(key in keys)
            a.toggled.connect(lambda on, k=key: self._toggle(k, on))
        m.addSeparator()
        for key, (label, unit) in PAIR_MEASURES.items():
            a = m.addAction(f"{label}  [{unit}]")
            a.setCheckable(True)
            a.setChecked(key in keys)
            a.toggled.connect(lambda on, k=key: self._toggle(k, on))
        m.addSeparator()
        m.addAction("Reset to the basic set", lambda: self._reset())

    def _toggle(self, key: str, on: bool) -> None:
        keys = [k for k in self.disp["measures"] if k != key]
        if on:
            order = list(sm.MEASUREMENTS) + list(PAIR_MEASURES)
            keys = sorted(keys + [key], key=order.index)
        self.disp["measures"] = keys
        self.changed.emit()

    def _reset(self) -> None:
        self.disp["measures"] = list(DEFAULT_MEASURES)
        self.changed.emit()

    def set_values(self, columns: List[Tuple[str, str]], values: Dict[str, Dict[str, float]], note: str = "") -> None:
        """``columns`` = (name, colour) per source; ``values[source][key]``."""
        keys = [k for k in self.disp["measures"] if k in sm.MEASUREMENTS or k in PAIR_MEASURES]
        self.note.setText(note)
        t = self.table
        if self.columns != [c[0] for c in columns] or t.columnCount() != len(columns) + 1:
            t.setColumnCount(len(columns) + 1)
            t.setHorizontalHeaderLabels(["Parameter"] + [c[0] for c in columns])
            for i, (n, col) in enumerate(columns, start=1):
                t.horizontalHeaderItem(i).setForeground(QtGui.QColor(col))
            self.columns = [c[0] for c in columns]
        t.setRowCount(len(keys))
        for r, key in enumerate(keys):
            label = PAIR_MEASURES[key][0] if key in PAIR_MEASURES else sm.MEASUREMENTS[key][0]
            t.setItem(r, 0, _cell(label))
            for c, (name, _col) in enumerate(columns, start=1):
                val = values.get(name, {}).get(key)
                t.setItem(r, c, _cell("—" if val is None else fmt_measure(key, val)))


class CursorsPage(QtWidgets.QWidget):
    changed = QtCore.pyqtSignal(str)                   # which value the user edited: x1 x2 y1 y2 or the enable flags

    def __init__(self, disp: Dict) -> None:
        super().__init__()
        self.disp = disp
        h = QtWidgets.QHBoxLayout(self)
        h.setContentsMargins(0, 6, 0, 0)
        h.setSpacing(8)
        self.x_on = QtWidgets.QCheckBox("X cursors")
        self.y_on = QtWidgets.QCheckBox("Y cursors")
        self.x_on.setToolTip("Two vertical cursors: time and frequency between them (drag them or type the times)")
        self.y_on.setToolTip("Two horizontal cursors: the voltage difference on the selected channel")
        self.x1 = SiBox("s", -1e4, 1e4)
        self.x2 = SiBox("s", -1e4, 1e4)
        self.dx = QtWidgets.QLabel("—")
        self.inv_dx = QtWidgets.QLabel("—")
        self.y1 = SiBox("V", -1e3, 1e3, linear=0.01)
        self.y2 = SiBox("V", -1e3, 1e3, linear=0.01)
        self.dy = QtWidgets.QLabel("—")
        self.y_src = QtWidgets.QLabel("")
        self.y_src.setProperty("dim", True)
        for w in (self.dx, self.inv_dx, self.dy):
            w.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        for check, rows in ((self.x_on, (("X1", self.x1), ("X2", self.x2), ("ΔX", self.dx), ("1/ΔX", self.inv_dx))),
                            (self.y_on, (("Y1", self.y1), ("Y2", self.y2), ("ΔY", self.dy)))):
            f, g = card()
            g.addWidget(check, 0, 0, 1, 2)
            for lab, w in rows:
                add_row(g, lab, w)
            if check is self.y_on:
                g.addWidget(self.y_src, g.rowCount(), 0, 1, 2)
            f.setMinimumWidth(170)
            h.addWidget(f, 1)
        self.table = _table(["Channel", "at X1", "at X2", "ΔV"], stretch_first=True)
        h.addWidget(self.table, 2)
        self._loading = False
        self.x_on.toggled.connect(lambda on: self._flag("cursors_x", on))
        self.y_on.toggled.connect(lambda on: self._flag("cursors_y", on))
        for k in ("x1", "x2", "y1", "y2"):
            getattr(self, k).valueChanged.connect(lambda val, key=k: self._edited(key, val))

    def _flag(self, key: str, on: bool) -> None:
        if not self._loading:
            self.disp[key] = bool(on)
            self.changed.emit(key)

    def _edited(self, key: str, val: float) -> None:
        if not self._loading:
            self.changed.emit(key)

    def show_values(self, cv: dict, y1: float, y2: float, channel: str, rows: List[Tuple[str, str, dict]]) -> None:
        """``cv`` = ``cursor_values``; ``y1`` / ``y2`` are volts of ``channel``; ``rows`` = (name, colour, {x1, x2, dv})."""
        self._loading = True
        try:
            self.x_on.setChecked(self.disp["cursors_x"])
            self.y_on.setChecked(self.disp["cursors_y"])
            for key, val in (("x1", cv["x1"]), ("x2", cv["x2"]), ("y1", y1), ("y2", y2)):
                w = getattr(self, key)
                if not (w.lineEdit().hasFocus() and w.lineEdit().isModified()) and math.isfinite(val):
                    w.blockSignals(True)
                    w.setValue(val)
                    w.blockSignals(False)
            self.dx.setText(fmt_si(cv["dx"], "s"))
            self.inv_dx.setText(fmt_si(cv["inv_dx"], "Hz"))
            self.dy.setText(fmt_si(y2 - y1, "V"))
            self.y_src.setText(f"Y cursors read on {channel}")
            t = self.table
            t.setRowCount(len(rows))
            for r, (name, col, d) in enumerate(rows):
                t.setItem(r, 0, _cell(name, col))
                for c, k in enumerate(("x1", "x2", "dv"), start=1):
                    t.setItem(r, c, _cell(fmt_si(d.get(k, float("nan")), "V")))
        finally:
            self._loading = False


class ChannelsPage(QtWidgets.QWidget):
    def __init__(self) -> None:
        super().__init__()
        v = QtWidgets.QVBoxLayout(self)
        v.setContentsMargins(0, 6, 0, 0)
        self.table = _table(["Channel", "State", "Coupling", "Probe", "Scale", "Offset", "Peak-peak", "Clipped"], stretch_first=True)
        v.addWidget(self.table)

    def set_rows(self, rows: List[Tuple[str, str, List[str]]]) -> None:
        t = self.table
        t.setRowCount(len(rows))
        for r, (name, col, cells) in enumerate(rows):
            t.setItem(r, 0, _cell(name, col))
            for c, txt in enumerate(cells, start=1):
                t.setItem(r, c, _cell(txt, theme.ERR if (c == 7 and txt == "yes") else ""))


class DecodePage(QtWidgets.QWidget):
    changed = QtCore.pyqtSignal()

    def __init__(self, disp: Dict) -> None:
        super().__init__()
        self.disp = disp
        h = QtWidgets.QHBoxLayout(self)
        h.setContentsMargins(0, 6, 0, 0)
        h.setSpacing(8)
        f = QtWidgets.QFrame()
        f.setObjectName("scopeCard")
        f.setStyleSheet(CARD_QSS)
        g = QtWidgets.QGridLayout(f)
        g.setContentsMargins(10, 8, 10, 8)
        g.setHorizontalSpacing(8)
        g.setVerticalSpacing(5)
        self.proto = combo([("Off", ""), ("UART", "uart"), ("I2C", "i2c")], disp["decode"]["protocol"])
        self.proto.setToolTip("Decode serial data on the displayed frame; the decoded bytes are drawn over the trace")
        self.w: Dict[str, QtWidgets.QWidget] = {}
        self.labels: Dict[str, QtWidgets.QLabel] = {}
        w, lb = self.w, self.labels
        w["source"] = combo([("CH1", "CH1"), ("CH2", "CH2"), ("CH3", "CH3"), ("CH4", "CH4")])
        w["sda"] = combo([("CH2", "CH2"), ("CH1", "CH1"), ("CH3", "CH3"), ("CH4", "CH4")])
        w["baud"] = ChevronCombo()
        w["baud"].setEditable(True)
        for b_ in BAUDS:
            w["baud"].addItem(str(b_), b_)
        w["baud"].setValidator(QtGui.QIntValidator(50, 5_000_000))
        w["baud"].setToolTip("The scope needs at least 4 samples per bit")
        w["bits"] = combo([(str(n), n) for n in range(5, 10)])
        w["parity"] = combo([(lab, k) for k, lab in PARITY])
        w["stop"] = combo([("1", 1.0), ("1.5", 1.5), ("2", 2.0)])
        w["idle"] = combo([("High (TTL / CMOS)", True), ("Low (RS-232 levels)", False)])
        w["idle"].setToolTip("RS-232 lines idle at a negative voltage: choose Low for them")
        w["msb"] = combo([("LSB first", False), ("MSB first", True)])
        w["source"].setToolTip("The channel with the serial line (UART) / SCL (I2C)")
        w["sda"].setToolTip("The channel with SDA")
        cells = [("Protocol", self.proto, "proto"), ("Source", w["source"], "source"), ("SDA", w["sda"], "sda"),
                 ("Baud rate", w["baud"], "baud"), ("Data bits", w["bits"], "bits"), ("Parity", w["parity"], "parity"),
                 ("Stop bits", w["stop"], "stop"), ("Idle level", w["idle"], "idle"), ("Bit order", w["msb"], "msb")]
        for i, (text, wd, key) in enumerate(cells):
            row, col = divmod(i, 2)
            lab = QtWidgets.QLabel(text)
            lab.setProperty("dim", True)
            lb[key] = lab
            g.addWidget(lab, row, col * 2)
            g.addWidget(wd, row, col * 2 + 1)
        g.setColumnStretch(1, 1)
        g.setColumnStretch(3, 1)
        g.setRowStretch(5, 1)
        wrap = QtWidgets.QScrollArea()
        wrap.setWidgetResizable(True)
        wrap.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        wrap.setWidget(f)
        wrap.setStyleSheet("QScrollArea{background:transparent;} QScrollArea > QWidget > QWidget{background:transparent;}")
        wrap.setMinimumWidth(380)
        h.addWidget(wrap, 3)
        right = QtWidgets.QVBoxLayout()
        self.info = QtWidgets.QLabel("")
        self.info.setProperty("dim", True)
        self.info.setWordWrap(True)
        self.table = _table(["#", "Time", "Item", "Value", "Flags"])
        self.table.horizontalHeader().setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        right.addWidget(self.info)
        right.addWidget(self.table, 1)
        h.addLayout(right, 3)
        self._loading = False
        self.proto.activated.connect(lambda _i: self._edited())
        for k, wd in w.items():
            if isinstance(wd, QtWidgets.QComboBox):
                (wd.activated if not wd.isEditable() else wd.currentTextChanged).connect(lambda *_a: self._edited())
        self.load()

    def load(self) -> None:
        self._loading = True
        try:
            d = self.disp["decode"]
            set_combo(self.proto, d["protocol"])
            set_combo(self.w["source"], d["source"])
            set_combo(self.w["sda"], d["sda"])
            self.w["baud"].setEditText(str(int(d["baud"])))
            set_combo(self.w["bits"], d["bits"])
            set_combo(self.w["parity"], d["parity"])
            set_combo(self.w["stop"], d["stop"])
            set_combo(self.w["idle"], d["idle_high"])
            set_combo(self.w["msb"], d["msb"])
            self._show_for(d["protocol"])
        finally:
            self._loading = False

    def _show_for(self, proto: str) -> None:
        uart, i2c = proto == "uart", proto == "i2c"
        for k in ("source", "baud", "bits", "parity", "stop", "idle", "msb"):
            vis = (uart or (i2c and k == "source"))
            self.w[k].setVisible(vis)
            self.labels[k].setVisible(vis)
        self.w["sda"].setVisible(i2c)
        self.labels["sda"].setVisible(i2c)
        self.labels["source"].setText("SCL" if i2c else "Source")
        self.table.setHorizontalHeaderLabels(["#", "Time", "Item" if i2c else "Char", "Value", "Flags"])

    def _edited(self) -> None:
        if self._loading:
            return
        d = self.disp["decode"]
        w = self.w
        d["protocol"] = self.proto.currentData()
        d["source"] = w["source"].currentData()
        d["sda"] = w["sda"].currentData()
        try:
            d["baud"] = max(50, int(w["baud"].currentText() or 9600))
        except ValueError:
            pass
        d["bits"] = w["bits"].currentData()
        d["parity"] = w["parity"].currentData()
        d["stop"] = w["stop"].currentData()
        d["idle_high"] = bool(w["idle"].currentData())
        d["msb"] = bool(w["msb"].currentData())
        if d["protocol"] == "i2c" and d["sda"] == d["source"]:
            d["sda"] = "CH2" if d["source"] == "CH1" else "CH1"
            set_combo(w["sda"], d["sda"])
        self._show_for(d["protocol"])
        self.changed.emit()

    def set_packets(self, rows: List[Tuple[str, str, str, str]], info: str) -> None:
        """``rows`` = (time text, item, value text, flags)."""
        self.info.setText(info)
        self.info.setVisible(bool(info))
        t = self.table
        shown = rows[:600]
        t.setRowCount(len(shown))
        for r, (tm, item, val, flags) in enumerate(shown):
            t.setItem(r, 0, _cell(str(r + 1)))
            t.setItem(r, 1, _cell(tm))
            t.setItem(r, 2, _cell(item))
            t.setItem(r, 3, _cell(val))
            t.setItem(r, 4, _cell(flags, theme.ERR if flags else ""))


class BottomTabs(QtWidgets.QTabWidget):
    def __init__(self, disp: Dict) -> None:
        super().__init__()
        self.setStyleSheet(TABS_QSS)
        self.setDocumentMode(True)
        self.tabBar().setDrawBase(False)
        self.measure = MeasurePage(disp)
        self.cursors = CursorsPage(disp)
        self.channels = ChannelsPage()
        self.decode = DecodePage(disp)
        self.addTab(self.measure, icon("wave", theme.TEXT_DIM, 14), "Measurements")
        self.addTab(self.cursors, icon("chart", theme.TEXT_DIM, 14), "Cursors")
        self.addTab(self.channels, icon("scope", theme.TEXT_DIM, 14), "Channels")
        self.addTab(self.decode, icon("uart", theme.TEXT_DIM, 14), "Decode")
        self.setIconSize(QtCore.QSize(14, 14))
