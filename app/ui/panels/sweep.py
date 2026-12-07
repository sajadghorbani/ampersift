"""Sweep: step, ramp and repeat any quantity that can be swept - a supply's voltage or current limit, the attenuation of an RF
attenuator channel, a climate chamber's temperature - and watch it on a chart.

The card is a clean view: what the device has now, the program as a chart and Run / Pause / Stop. Which device and quantity it drives is
chosen in the card's menu (Device); everything else (the steps as text and table, repeat, end action, saved programs) is in the Config
button's dialog.

Three views of one program stay in step: a line of text ("2V 200min, 3V 10min, 1V 10s, repeat 3"), a table of steps and a graph you
can grab - drag a step's top edge up / down to change its value, drag its right edge to make it longer or shorter, double-click the
empty area to add a step, right-click for more. Because 10 seconds and 200 minutes cannot share a linear axis, the graph is
*compressed* by default (step width grows with the logarithm of its duration); *equal width* and *true time* are available. A run is
executed by ``SweepRunner`` in its own thread, so a busy UI cannot make a step late; every step is also drawn as an event on the charts
and remembered, so energy figures use the voltage each moment had. A device that reads back (a chamber, an attenuator channel) shows
what it really has as a dashed line over the program, and a program may wait for a chamber to reach each step.
"""
from __future__ import annotations

import json
import math
from typing import Dict, List, Optional, Tuple

import pyqtgraph as pg
from PyQt6 import QtCore, QtGui, QtWidgets

from ...devices.specs import KIND_ATT, KIND_CHAMBER, KIND_OTII, KIND_PPK2, KIND_PSU, SourceSpec
from ...devices.sweep import (END_ACTIONS, MAX_MV, MIN_MV, MIN_STEP_S, PPK2_PROFILE, SETTLE_TIMEOUT_S, Profile, Program, ProgramError,
                              Segment, SweepRunner, fmt_duration, format_text, parse_duration, parse_text)
from ...devices.sweep_targets import SweepTarget, find_target, list_targets
from .. import theme
from ..context import AppContext
from ..widgets import ElidedLabel
from ..workers import run_task
from .base import Panel

Qt = QtCore.Qt
Y_MARGIN = 0.4 / 4.2                                    # margin above / below the range, as a fraction of its span
SCALES = (("compressed", "Compressed time"), ("equal", "Equal width"), ("true", "True time"))
NICE_S = [0.1, 0.2, 0.5, 1, 2, 5, 10, 15, 20, 30, 45, 60, 90, 120, 180, 300, 600, 900, 1200, 1800, 2700, 3600, 5400, 7200,
          10800, 14400, 21600, 28800, 43200, 86400]
DIM = "#7e94c9"
DEFAULT_VALUE = {"voltage": 3300, "current": 500, "attenuation": 20000, "temperature": 25000}
DEFAULT_PAIR = {"voltage": (3300, 2500), "current": (500, 250), "attenuation": (0, 20000), "temperature": (25000, 85000)}
DEFAULT_STEP_S = {"voltage": 10.0, "current": 10.0, "attenuation": 10.0, "temperature": 600.0}

EXAMPLES_BY_KEY = {
    "voltage": {
        "Battery discharge (3.6 → 2.0 V in steps)": "3.6V 10min, 3.3V 10min, 3.0V 10min, 2.7V 10min, 2.4V 10min, 2.0V 10min",
        "Brown-out sweep (ramp down and back)": "3.3V 10s, ramp 1.8V 60s, 1.8V 10s, ramp 3.3V 60s",
        "Wake-up voltage ladder": "5V 1min, 4.2V 1min, 3.6V 1min, 3.3V 1min, 3V 1min, 2.5V 1min, 2V 1min, 1.8V 1min",
        "Hold and dip (repeat 10)": "3.3V 30s, 1.8V 2s, repeat 10",
        "Requirement example": "2V 200min, 3V 10min, 1V 10s",
    },
    "current": {
        "Current-limit ladder": "0.1A 1min, 0.25A 1min, 0.5A 1min, 1A 1min, 2A 1min",
        "Fold-back test (repeat 5)": "1A 30s, 0.05A 5s, repeat 5",
        "Slow limit ramp": "0.1A 10s, ramp 2A 5min, 2A 10s",
    },
    "attenuation": {
        "Fade-out (0 → 60 dB in steps)": "0 dB 30s, 10 dB 30s, 20 dB 30s, 30 dB 30s, 40 dB 30s, 50 dB 30s, 60 dB 30s",
        "Slow fade and back": "0 dB 10s, ramp 60 dB 5min, 60 dB 10s, ramp 0 dB 5min",
        "Hold and drop (repeat 10)": "10 dB 30s, 40 dB 2s, repeat 10",
        "Range sweep (1 dB steps, 5 s each)": ", ".join(f"{d} dB 5s" for d in range(0, 21)),
    },
    "temperature": {
        "Cold-hot cycle": "25C 10min, -20C 2h, 25C 30min, 85C 2h, 25C 10min, settle 1C",
        "Ramp up and soak": "25C 5min, ramp 85C 45min, 85C 2h, ramp 25C 45min",
        "Three-point check": "-20C 1h, 25C 1h, 85C 1h, settle 1C, then stop",
    },
}
EXAMPLES = EXAMPLES_BY_KEY["voltage"]                  # (the voltage examples, as before)


def default_program(profile: Profile) -> Program:
    """Two steps to start from, for the quantity (and inside the device's range)."""
    a, b = DEFAULT_PAIR.get(profile.key, (profile.hi, profile.lo))
    d = DEFAULT_STEP_S.get(profile.key, 10.0)
    return Program([Segment(profile.clamp(a), d), Segment(profile.clamp(b), d)], repeat=1)


def y_range(lo: int, hi: int) -> Tuple[float, float]:
    """The graph's range (in the unit) for a device that takes ``lo``..``hi`` (thousandths): the device range plus a margin."""
    span = (hi - lo) / 1000.0
    margin = span * Y_MARGIN
    return round(lo / 1000.0 - margin, 6), round(hi / 1000.0 + margin, 6)


def value_color(v: float, alpha: int = 255, lo: int = MIN_MV, hi: int = MAX_MV) -> QtGui.QColor:
    """Blue (low) → teal → green → amber → red (high) over the device range."""
    f = max(0.0, min(1.0, (v - lo) / max(1.0, hi - lo)))
    c = QtGui.QColor.fromHslF((0.60 - 0.60 * f) % 1.0, 0.78, 0.55)
    c.setAlpha(alpha)
    return c


volt_color = value_color


def snap_duration(s: float) -> float:
    s = max(MIN_STEP_S, s)
    return min(NICE_S, key=lambda n: abs(math.log(n) - math.log(s))) if s >= NICE_S[0] else s


class StepAxis(pg.AxisItem):
    """Bottom axis: a tick at every step boundary, labelled with the elapsed program time."""

    def __init__(self) -> None:
        super().__init__("bottom")
        self.marks: List[Tuple[float, str]] = []

    def tickValues(self, minVal, maxVal, size):
        """Every boundary that fits: neighbours whose labels would overlap are thinned out (the last boundary wins)."""
        span = max(1e-9, maxVal - minVal)
        px = lambda x: (x - minVal) / span * size
        kept: List[Tuple[float, str]] = []
        for x, lab in self.marks:
            if not (minVal - 1e-9 <= x <= maxVal + 1e-9):
                continue
            if kept:
                need = (len(kept[-1][1]) + len(lab)) * 3.7 + 12
                if px(x) - px(kept[-1][0]) < need:
                    continue
            kept.append((x, lab))
        if self.marks and kept and kept[-1][0] != self.marks[-1][0]:
            x, lab = self.marks[-1]
            need = (len(kept[-1][1]) + len(lab)) * 3.7 + 12
            if px(x) - px(kept[-1][0]) >= need:
                kept.append((x, lab))
            elif len(kept) > 1 and px(x) - px(kept[-2][0]) >= (len(kept[-2][1]) + len(lab)) * 3.7 + 12:
                kept[-1] = (x, lab)
        return [(1.0, [x for x, _ in kept])]

    def tickStrings(self, values, scale, spacing):
        out = []
        for v in values:
            out.append(next((s for x, s in self.marks if abs(x - v) < 1e-9), ""))
        return out


class Block:
    """One step of the staircase as drawn: ``mv`` / ``prev_mv`` are values in thousandths of the swept unit."""
    __slots__ = ("x0", "w", "mv", "prev_mv", "ramp", "d")

    def __init__(self, x0, w, mv, prev_mv, ramp, d):
        self.x0, self.w, self.mv, self.prev_mv, self.ramp, self.d = x0, w, mv, prev_mv, ramp, d


class ProgramItem(pg.GraphicsObject):
    """Paints the staircase (blocks, ramps, labels, selection / hover / executed shading)."""

    def __init__(self) -> None:
        super().__init__()
        self.blocks: List[Block] = []
        self.selected = -1
        self.hover = -1
        self.hover_zone = ""
        self.done_x = 0.0                                   # blocks left of this x are shaded as executed
        self.total_w = 1.0
        self.profile = PPK2_PROFILE
        self.lo_mv, self.hi_mv = PPK2_PROFILE.lo, PPK2_PROFILE.hi        # the device range the graph frames (thousandths)
        self.y_lo, self.y_hi = y_range(self.lo_mv, self.hi_mv)
        self.setZValue(5)
        self._font = QtGui.QFont(theme.FONT)
        self._font.setPointSizeF(8.5)

    def set_blocks(self, blocks: List[Block]) -> None:
        self.prepareGeometryChange()
        self.blocks = blocks
        self.total_w = max(1e-6, blocks[-1].x0 + blocks[-1].w) if blocks else 1.0
        self.update()

    def _vc(self, mv: float, alpha: int = 255) -> QtGui.QColor:
        return value_color(mv, alpha, self.lo_mv, self.hi_mv)

    def set_range(self, lo_mv: int, hi_mv: int) -> None:
        self.prepareGeometryChange()
        self.lo_mv, self.hi_mv = lo_mv, hi_mv
        self.y_lo, self.y_hi = y_range(lo_mv, hi_mv)
        self.update()

    def boundingRect(self) -> QtCore.QRectF:
        return QtCore.QRectF(-0.5, self.y_lo, self.total_w + 2.0, self.y_hi - self.y_lo)

    def paint(self, p: QtGui.QPainter, *_a) -> None:
        inv, ok = self.sceneTransform().inverted()
        tr = self.sceneTransform()
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        floor = self.y_lo + 0.01 * (self.y_hi - self.y_lo)
        for i, b in enumerate(self.blocks):
            v, pv = b.mv / 1000.0, b.prev_mv / 1000.0
            col = self._vc(b.mv)
            done = b.x0 + b.w <= self.done_x + 1e-9
            fill = self._vc(b.mv, 70 if not done else 28)
            poly = QtGui.QPolygonF()
            if b.ramp:
                for pt in ((b.x0, floor), (b.x0, pv), (b.x0 + b.w, v), (b.x0 + b.w, floor)):
                    poly.append(QtCore.QPointF(*pt))
            else:
                for pt in ((b.x0, floor), (b.x0, v), (b.x0 + b.w, v), (b.x0 + b.w, floor)):
                    poly.append(QtCore.QPointF(*pt))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(fill)
            p.drawPolygon(poly)
            if i == self.selected:
                p.setBrush(QtGui.QColor(255, 255, 255, 26))
                p.drawPolygon(poly)
            pen = QtGui.QPen(col if not done else self._vc(b.mv, 120), 2.2 if i != self.hover else 3.4)
            pen.setCosmetic(True)
            p.setPen(pen)
            if b.ramp:
                p.drawLine(QtCore.QPointF(b.x0, pv), QtCore.QPointF(b.x0 + b.w, v))
            else:
                p.drawLine(QtCore.QPointF(b.x0, v), QtCore.QPointF(b.x0 + b.w, v))
            sep = QtGui.QPen(QtGui.QColor(255, 255, 255, 40), 1.0)
            sep.setCosmetic(True)
            p.setPen(sep)
            p.drawLine(QtCore.QPointF(b.x0 + b.w, floor), QtCore.QPointF(b.x0 + b.w, max(v, pv if b.ramp else v)))
            if i == self.selected or (i == self.hover and self.hover_zone == "right"):
                hp = QtGui.QPen(QtGui.QColor("#ffffff"), 2.6 if self.hover_zone == "right" and i == self.hover else 1.4)
                hp.setCosmetic(True)
                p.setPen(hp)
                p.drawLine(QtCore.QPointF(b.x0 + b.w, floor), QtCore.QPointF(b.x0 + b.w, v))
        # text in scene units (stays crisp and the same size whatever the zoom)
        p.save()
        p.setTransform(inv, True)
        p.setFont(self._font)
        pr = self.profile
        for i, b in enumerate(self.blocks):
            xm = tr.map(QtCore.QPointF(b.x0 + b.w / 2, b.mv / 1000.0))
            xl = tr.map(QtCore.QPointF(b.x0, floor))
            xr = tr.map(QtCore.QPointF(b.x0 + b.w, floor))
            width_px = abs(xr.x() - xl.x())
            fm = QtGui.QFontMetricsF(self._font)
            label = pr.fmt(b.mv, decimals=pr.decimals) + (" ↘" if b.ramp and b.mv < b.prev_mv else " ↗" if b.ramp and b.mv > b.prev_mv else "")
            dur = fmt_duration(b.d)
            col = QtGui.QColor("#e8eefa")
            if width_px > fm.horizontalAdvance(label) + 8:
                p.setPen(col)
                p.drawText(QtCore.QPointF(xm.x() - fm.horizontalAdvance(label) / 2, xm.y() - 6), label)
            if width_px > fm.horizontalAdvance(dur) + 8:
                p.setPen(QtGui.QColor("#a9b8d4"))
                p.drawText(QtCore.QPointF(xm.x() - fm.horizontalAdvance(dur) / 2, xl.y() - 8), dur)
        p.restore()


class ProgramViewBox(pg.ViewBox):
    sigGrab = QtCore.pyqtSignal(int, str, float, float, bool)      # block, zone, view x, view y, finished
    sigAddAt = QtCore.pyqtSignal(float)
    sigMenu = QtCore.pyqtSignal(object, float)

    def __init__(self) -> None:
        super().__init__()
        self.hit = None                                             # callable(view_x, view_y, px_x, px_y) -> (block, zone)
        self._drag: Optional[Tuple[int, str]] = None
        self.setMouseEnabled(False, False)
        self.setMenuEnabled(False)

    def mouseDragEvent(self, ev, axis=None):
        if ev.button() != Qt.MouseButton.LeftButton:
            ev.ignore()
            return
        ev.accept()
        pos = self.mapToView(ev.pos())
        if ev.isStart():
            down = self.mapToView(ev.buttonDownPos())
            self._drag = self.hit(down.x(), down.y(), ev.buttonDownPos().x(), ev.buttonDownPos().y()) if self.hit else None
        if self._drag is None or self._drag[0] < 0:
            return
        i, zone = self._drag
        self.sigGrab.emit(i, zone, pos.x(), pos.y(), bool(ev.isFinish()))
        if ev.isFinish():
            self._drag = None

    def mouseClickEvent(self, ev):
        pos = self.mapToView(ev.pos())
        i, zone = self.hit(pos.x(), pos.y(), ev.pos().x(), ev.pos().y()) if self.hit else (-1, "")
        if ev.button() == Qt.MouseButton.LeftButton:
            ev.accept()
            if ev.double() and i < 0:
                self.sigAddAt.emit(pos.x())
            else:
                self.sigGrab.emit(i, "select", pos.x(), pos.y(), True)
        elif ev.button() == Qt.MouseButton.RightButton:
            ev.accept()
            self.sigMenu.emit(ev.screenPos(), pos.x())
            self.sigGrab.emit(i, "select", pos.x(), pos.y(), True)


class SweepPanel(Panel):
    panel_type = "sweep"
    default_title = "Sweep"
    has_header = False

    COLS = ["#", "Value", "Duration", "Ramp", "Note"]

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        self.target_key: Optional[str] = None
        self.source_id: Optional[str] = None                # the source of the target
        self.pinned = False
        self._profile: Profile = PPK2_PROFILE
        self._synced = False
        self._kind: Optional[str] = None                    # the kind of source the target belongs to
        self._programs: Dict[str, Program] = {}             # the program of each quantity (switching target brings its own back)
        self.program = default_program(self._profile)
        self._no_switch_note = ""
        self.scale_mode = "compressed"
        self.time_scale = 1.0                          # >1 plays faster than real time (tests)
        self.runner: Optional[SweepRunner] = None
        self._confirmed: set = set()
        self._selected = -1
        self._loading = False
        self._last_state = "idle"
        self._tick = 0
        self._last_marked: Optional[int] = None
        self._error_shown = ""
        self._drag_d0 = None
        self._actual_xy: Tuple[List[float], List[float]] = ([], [])
        self._result: Optional[Tuple[str, Optional[str]]] = None       # how the last run ended (shown until the next edit / run)

        # ================= the card: a clean view - readout, chart, Run / Pause, Config =================
        lay = QtWidgets.QVBoxLayout()
        lay.setContentsMargins(12, 6, 12, 8)
        lay.setSpacing(6)
        self._root.addLayout(lay, 1)
        top = QtWidgets.QHBoxLayout()
        top.addStretch(1)
        self.actual_lbl = QtWidgets.QLabel("")
        self.actual_lbl.setStyleSheet(f"font-size:9pt; color:{DIM};")
        self.actual_lbl.setToolTip("What the device reports for itself")
        self.output_lbl = QtWidgets.QLabel("")                # (empty while the device has no value: no "— V" placeholder)
        self.output_lbl.setMinimumHeight(26)                  # ... but the row keeps its height, so the chart does not jump
        self.output_lbl.setStyleSheet("font-size:13pt; font-weight:700;")
        self.output_lbl.setToolTip("The value most recently commanded to the device")
        top.addWidget(self.actual_lbl)
        top.addWidget(self.output_lbl)
        lay.addLayout(top)

        # ---- graph (the staircase; its edges can be dragged when no program is running)
        self.axis = StepAxis()
        self.vb = ProgramViewBox()
        self.plot = pg.PlotWidget(viewBox=self.vb, axisItems={"bottom": self.axis})
        self.plot.setBackground(theme.PANEL)
        self.plot.setMinimumHeight(120)
        self.plot.showGrid(x=False, y=True, alpha=0.12)
        self.plot.hideButtons()
        self.plot.getPlotItem().setMenuEnabled(False)
        self.plot.setLabel("left", "V")
        from ..axes import _style_axis
        _style_axis(self.plot.getAxis("left"))
        _style_axis(self.axis)
        self.plot.getAxis("left").setWidth(40)
        self.item = ProgramItem()
        self.plot.setYRange(self.item.y_lo, self.item.y_hi, padding=0)
        self.plot.addItem(self.item)
        self.actual_curve = pg.PlotCurveItem(pen=pg.mkPen("#ffffff", width=1.6, style=Qt.PenStyle.DashLine))
        self.actual_curve.setZValue(15)
        self.plot.addItem(self.actual_curve, ignoreBounds=True)
        self.playhead = pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen("#ffffff", width=1.6))
        self.playhead.setZValue(20)
        self.playhead.setVisible(False)
        self.plot.addItem(self.playhead, ignoreBounds=True)
        self.vb.hit = self._hit
        self.vb.sigGrab.connect(self._grab)
        self.vb.sigAddAt.connect(self._add_at)
        self.vb.sigMenu.connect(self._context_menu)
        self.plot.scene().sigMouseMoved.connect(self._hover)
        lay.addWidget(self.plot, 1)

        self.progress = QtWidgets.QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(4)
        self.progress.setStyleSheet(f"QProgressBar{{background:{theme.BORDER}; border:none; border-radius:2px;}}"
                                    f"QProgressBar::chunk{{background:{theme.ACCENT}; border-radius:2px;}}")
        lay.addWidget(self.progress)

        bar = QtWidgets.QHBoxLayout()
        self.b_run = QtWidgets.QPushButton("▶  Run")
        self.b_run.setProperty("kind", "start")
        self.b_stop = QtWidgets.QPushButton("■")
        self.b_stop.setToolTip("Stop the program (the device stays at its current value)")
        self.b_stop.setFixedWidth(36)
        self.b_stop.setVisible(False)
        self.b_cfg = QtWidgets.QPushButton("⚙  Config")
        self.b_cfg.setToolTip("Edit the program: steps, repeat, end action, saved programs, device")
        self.run_lbl = ElidedLabel("")
        self.run_lbl.setProperty("dim", True)
        for w in (self.b_run, self.b_stop, self.b_cfg):
            bar.addWidget(w)
        bar.addWidget(self.run_lbl, 1)
        lay.addLayout(bar)

        # ================= the configuration modal: everything else =================
        self.config_dialog = QtWidgets.QDialog(self)
        self.config_dialog.setWindowTitle("Sweep program")
        self.config_dialog.setMinimumSize(560, 640)
        self.config_dialog.resize(640, 780)
        dl = QtWidgets.QVBoxLayout(self.config_dialog)
        dl.setContentsMargins(14, 10, 14, 12)
        dl.setSpacing(8)

        # ---- device / mode
        self.combo = QtWidgets.QComboBox(self.config_dialog)     # everything sweepable (chosen through the card's menu)
        self.combo.hide()
        self.mode_row = QtWidgets.QHBoxLayout()
        self.mode_lbl = QtWidgets.QLabel("")
        self.mode_lbl.setWordWrap(True)
        self.mode_btn = QtWidgets.QPushButton("Switch to Source mode")
        self.mode_btn.clicked.connect(self._switch_to_source)
        self.mode_row.addWidget(self.mode_lbl, 1)
        self.mode_row.addWidget(self.mode_btn)
        dl.addLayout(self.mode_row)

        # ---- the program as text (+ programs menu)
        row = QtWidgets.QHBoxLayout()
        self.text = QtWidgets.QLineEdit()
        self.text.setPlaceholderText("2V 200min, 3V 10min, 1V 10s, repeat 3, then off")
        self.text.setFont(theme.mono_font(9))
        self.text.setClearButtonEnabled(True)
        self.programs_btn = QtWidgets.QToolButton()
        self.programs_btn.setText("Programs ▾")
        self.programs_btn.setPopupMode(QtWidgets.QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QtWidgets.QMenu(self.programs_btn)
        menu.aboutToShow.connect(lambda m=menu: (m.clear(), self._fill_programs_menu(m)))
        self.programs_btn.setMenu(menu)
        row.addWidget(self.text, 1)
        row.addWidget(self.programs_btn)
        dl.addLayout(row)
        self.status = QtWidgets.QLabel("")
        self.status.setWordWrap(True)
        self.status.setStyleSheet("font-size:8.5pt;")
        dl.addWidget(self.status)

        # ---- scale + table of steps
        srow = QtWidgets.QHBoxLayout()
        srow.addWidget(QtWidgets.QLabel("Time axis of the chart"))
        self.scale_combo = QtWidgets.QComboBox()
        for key, label in SCALES:
            self.scale_combo.addItem(label, key)
        self.scale_combo.setToolTip("Compressed: a step's width grows with the logarithm of its duration, so 10 s and "
                                    "200 min fit on one screen.")
        srow.addWidget(self.scale_combo)
        srow.addStretch(1)
        self.total_lbl = QtWidgets.QLabel("")
        self.total_lbl.setProperty("dim", True)
        srow.addWidget(self.total_lbl)
        dl.addLayout(srow)

        self.table = QtWidgets.QTableWidget(0, len(self.COLS))
        self.table.setHorizontalHeaderLabels(self.COLS)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setDefaultSectionSize(30)
        self.table.setMinimumHeight(150)
        hh = self.table.horizontalHeader()
        hh.setStretchLastSection(True)
        for c, w in ((0, 30), (1, 110), (2, 110), (3, 46)):
            hh.setSectionResizeMode(c, QtWidgets.QHeaderView.ResizeMode.Fixed)
            self.table.setColumnWidth(c, w)
        dl.addWidget(self.table, 1)

        edit = QtWidgets.QHBoxLayout()
        self.b_add = QtWidgets.QToolButton()
        self.b_add.setText("+ Step")
        self.b_dup = QtWidgets.QToolButton()
        self.b_dup.setText("Duplicate")
        self.b_del = QtWidgets.QToolButton()
        self.b_del.setText("Delete")
        self.b_up = QtWidgets.QToolButton()
        self.b_up.setText("↑")
        self.b_down = QtWidgets.QToolButton()
        self.b_down.setText("↓")
        for b in (self.b_add, self.b_dup, self.b_del, self.b_up, self.b_down):
            edit.addWidget(b)
        edit.addStretch(1)
        dl.addLayout(edit)

        self.opt = QtWidgets.QFormLayout()
        opt = self.opt
        opt.setContentsMargins(0, 0, 0, 0)
        opt.setRowWrapPolicy(QtWidgets.QFormLayout.RowWrapPolicy.WrapLongRows)
        self.repeat = QtWidgets.QSpinBox()
        self.repeat.setRange(0, 100000)
        self.repeat.setSpecialValueText("forever")
        self.repeat.setValue(1)
        self.end = QtWidgets.QComboBox()
        for a_ in END_ACTIONS:
            self.end.addItem(self._profile.end_label(a_), a_)
        self.start_at = QtWidgets.QComboBox()
        self.start_at.setToolTip("Start the program at this step")
        self.settle_row = QtWidgets.QWidget()
        sl = QtWidgets.QHBoxLayout(self.settle_row)
        sl.setContentsMargins(0, 0, 0, 0)
        self.settle_tol = QtWidgets.QDoubleSpinBox()
        self.settle_tol.setRange(0.0, 1000.0)
        self.settle_tol.setDecimals(1)
        self.settle_tol.setSingleStep(0.5)
        self.settle_tol.setSpecialValueText("don't wait")
        self.settle_tol.setToolTip("Start counting a step's time only once the device reports a value this close to the step's. "
                                   "0: do not wait.")
        self.settle_timeout = QtWidgets.QLineEdit(fmt_duration(SETTLE_TIMEOUT_S))
        self.settle_timeout.setMaximumWidth(110)
        self.settle_timeout.setToolTip("Give up (the run ends with an error) when a step has not been reached in this time: 30min, 4h …")
        sl.addWidget(self.settle_tol)
        sl.addWidget(QtWidgets.QLabel("give up after"))
        sl.addWidget(self.settle_timeout)
        sl.addStretch(1)
        self.mark = QtWidgets.QCheckBox("Mark every step on the charts")
        self.mark.setChecked(True)
        opt.addRow("Repeat", self.repeat)
        opt.addRow("When finished", self.end)
        opt.addRow("Start at", self.start_at)
        opt.addRow("Wait until reached ±", self.settle_row)
        opt.addRow("", self.mark)
        dl.addLayout(opt)
        opt.setRowVisible(self.settle_row, False)
        foot = QtWidgets.QDialogButtonBox()
        self.dlg_close = foot.addButton("Close", QtWidgets.QDialogButtonBox.ButtonRole.RejectRole)
        self.dlg_run = foot.addButton("▶  Run", QtWidgets.QDialogButtonBox.ButtonRole.AcceptRole)
        foot.rejected.connect(self.config_dialog.reject)
        foot.accepted.connect(self._dialog_run)
        dl.addWidget(foot)

        # ---- wiring
        self.combo.currentIndexChanged.connect(self._combo_changed)
        self.text.editingFinished.connect(self._text_committed)
        self.text.textEdited.connect(self._text_live)
        self.scale_combo.currentIndexChanged.connect(self._scale_changed)
        self.table.itemChanged.connect(self._table_edited)
        self.table.itemSelectionChanged.connect(self._table_selected)
        self.b_add.clicked.connect(lambda: self._add_step())
        self.b_dup.clicked.connect(self._duplicate)
        self.b_del.clicked.connect(self._delete)
        self.b_up.clicked.connect(lambda: self._move(-1))
        self.b_down.clicked.connect(lambda: self._move(1))
        self.repeat.valueChanged.connect(self._opts_changed)
        self.end.currentIndexChanged.connect(self._opts_changed)
        self.settle_tol.valueChanged.connect(self._opts_changed)
        self.settle_timeout.editingFinished.connect(self._opts_changed)
        self.b_run.clicked.connect(self._run_clicked)
        self.b_stop.clicked.connect(self.stop)
        self.b_cfg.clicked.connect(self.open_config)
        ctx.sources_changed.connect(self._fill)
        ctx.focus_source_changed.connect(self._focus)
        self._fill()
        self._refresh_all()

    # ------------------------------------------------------------------ target
    def target(self) -> Optional[SweepTarget]:
        return find_target(self.ctx.manager, self.target_key)

    def spec(self) -> Optional[SourceSpec]:
        return self.ctx.manager.specs.get(self.source_id) if self.source_id else None

    def _fmt(self, v: float, unit: bool = True) -> str:
        return self._profile.fmt(v, unit, self._profile.decimals)

    def _problems(self) -> List[str]:
        probs = self.program.problems(profile=self._profile)
        p = self._profile
        if self.program.end_action == "off" and not p.off_label:
            probs.append(f"{p.device} has no output switch: “{self._end_label('off')}” is not possible, choose another end action."
                         if self._kind == KIND_PSU else
                         f"{p.device} cannot be switched off: “off” is not possible, choose another end action.")
        return probs

    def _color(self, v: float, alpha: int = 255) -> QtGui.QColor:
        return value_color(v, alpha, self._profile.lo, self._profile.hi)

    def _end_label(self, action: str) -> str:
        return self._profile.end_label(action) or "Switch off"

    def _hint_text(self, t: Optional[SweepTarget]) -> str:
        if t is None:
            return "Type the steps: a value and a duration each, e.g. 3V 10min, ramp 1V 30s, repeat 3."
        sp = self.spec()
        if t.kind == KIND_PSU:
            if not sp.psu().output_switch():
                return ("The supply outputs these values onto whatever is connected to its terminals. It has no output switch: the "
                        "output is on while the supply is powered.")
            return ("The supply outputs these values onto whatever is connected to its terminals. Switch its output on in its "
                    "Device Control card.")
        if t.kind == KIND_OTII:
            return "The Arc outputs these voltages onto whatever is connected to its output. Switch its output on in its Device Control card."
        if t.kind == KIND_ATT:
            return "The attenuation of the channel changes with each step; the attenuator itself keeps the value after the sweep."
        if t.kind == KIND_CHAMBER:
            return ("The chamber's setpoint follows the steps. The sweep never starts the chamber: start it in its Device Control "
                    "card. “settle 1C” makes a step wait until the chamber is within 1 °C.")
        return "Source Voltage mode only: the PPK2 drives these voltages onto whatever is connected to its output pins."

    def _sync_target(self) -> None:
        """Adopt the quantity, range and limits of the chosen target in the graph, the table and the checks."""
        t = self.target()
        p = t.profile if t is not None else self._profile
        if p == self._profile and getattr(self, "_synced", False):
            return
        self._synced = True
        if p.key != self._profile.key:
            self._programs[self._profile.key] = self.program
            self.program = self._programs.get(p.key) or default_program(p)
            self._selected = -1
            self._actual_xy = ([], [])
            self.actual_curve.setData([], [])
        self._profile = p
        self._kind = t.kind if t is not None else None
        self.item.profile = p
        self.item.set_range(p.lo, p.hi)
        self.plot.setLabel("left", p.unit)
        for i, a_ in enumerate(END_ACTIONS):
            self.end.setItemText(i, self._end_label(a_))
            allowed = not (a_ == "off" and not p.off_label)
            self.end.model().item(i).setEnabled(allowed)
            self.end.setItemData(i, "" if allowed else (f"{p.device} has no output switch: its output is on while it is powered."
                                                        if self._kind == KIND_PSU else f"{p.device} cannot be switched off from here."),
                                 Qt.ItemDataRole.ToolTipRole)
        self.opt.setRowVisible(self.settle_row, p.settle)
        self.settle_tol.setSuffix(f" {p.unit}")
        self.text.setToolTip(self._hint_text(t))
        self.output_lbl.setText("")
        self._refresh_all()

    def _fill(self) -> None:
        targets = list_targets(self.ctx.manager)
        self.combo.blockSignals(True)
        self.combo.clear()
        for t in targets:
            self.combo.addItem(t.title, t.key)
        i = self.combo.findData(self.target_key)
        if i < 0 and targets:                                    # the target is gone (or none chosen yet): same device, else the focus, else first
            fs = self.ctx.focus_source
            same = self.source_id if self.source_id in {t.source_id for t in targets} else None
            want = same or (fs if fs in {t.source_id for t in targets} else None)
            i = next((k for k, t in enumerate(targets) if t.source_id == want), 0)
        self.combo.setCurrentIndex(max(0, i))
        self.combo.blockSignals(False)
        self.target_key = self.combo.currentData() if targets else None
        self.source_id = self.target_key.partition("|")[0] if self.target_key else None
        self._update_mode_row()

    def on_sessions_changed(self) -> None:
        self._fill()

    def _running(self) -> bool:
        return self.runner is not None and self.runner.active

    def _fill_target_menu(self, menu: QtWidgets.QMenu) -> None:
        """One entry per device (a device with several things to sweep, a supply or an attenuator, one per thing), the chosen one ticked."""
        targets = list_targets(self.ctx.manager)
        if not targets:
            menu.addAction("(no PPK2, Arc, supply, attenuator or chamber yet)").setEnabled(False)
            return
        per_source: Dict[str, int] = {}
        for t in targets:
            per_source[t.source_id] = per_source.get(t.source_id, 0) + 1
        last = None
        for t in targets:
            if last is not None and t.source_id != last:
                menu.addSeparator()
            last = t.source_id
            act = menu.addAction(t.source_name if per_source[t.source_id] == 1 else t.title)
            act.setCheckable(True)
            act.setChecked(t.key == self.target_key)
            act.setEnabled(not self._running() or act.isChecked())
            if t.note:
                act.setToolTip(t.note)
            act.triggered.connect(lambda _=False, k=t.key: self.set_target(k))

    def fill_card_menu(self, menu: QtWidgets.QMenu) -> None:
        """The card's title-bar menu chooses what the program drives (locked while a program runs)."""
        self._fill_target_menu(menu.addMenu("Device"))

    def set_target(self, key: str) -> None:
        i = self.combo.findData(key)
        if i >= 0:
            self.combo.setCurrentIndex(i)

    def _combo_changed(self) -> None:
        if self._running():
            self.combo.blockSignals(True)
            self.combo.setCurrentIndex(max(0, self.combo.findData(self.target_key)))     # a run belongs to its target
            self.combo.blockSignals(False)
            return
        self.target_key = self.combo.currentData()
        self.source_id = self.target_key.partition("|")[0] if self.target_key else None
        self._update_mode_row()

    def _focus(self, sid: str) -> None:
        if self.pinned or self._running() or sid == self.source_id:
            return
        for i in range(self.combo.count()):
            if str(self.combo.itemData(i)).partition("|")[0] == sid:
                self.combo.setCurrentIndex(i)
                return

    def _update_mode_row(self) -> None:
        t = self.target()
        sp = self.spec()
        self.auto_title("Sweep", t.short if t is not None else "")
        self._sync_target()
        self._idle_hint()
        self.mode_btn.setVisible(False)
        if t is None or sp is None:
            self.mode_lbl.setText("Nothing to sweep yet. Add a PPK2, Otii Arc, power supply, RF attenuator or climate chamber in the sidebar.")
            self.mode_lbl.setStyleSheet(f"color:{theme.ORANGE};")
            return
        green = f"color:{theme.GREEN};"
        if t.kind == KIND_PSU:
            hi = t.profile.hi / 1000
            if t.param == "voltage":
                self.mode_lbl.setText(f"✔ {sp.name} is a power supply ({t.profile.device}, 0-{hi:g} V). The program "
                                      + ("changes its voltage; it has no output switch (the output is on while it is powered)."
                                         if not t.profile.off_label else "changes its voltage; its output is switched on in Device Control."))
            else:
                self.mode_lbl.setText(f"✔ {sp.name} is a power supply ({t.profile.device}). The program changes its current limit "
                                      f"(0-{hi:g} A).")
            self.mode_lbl.setStyleSheet(green)
        elif t.kind == KIND_OTII:
            self.mode_lbl.setText(f"✔ {sp.name} is an Otii Arc ({t.profile.range_text()}). The program changes its output voltage; "
                                  "its output is switched on in Device Control.")
            self.mode_lbl.setStyleSheet(green)
        elif t.kind == KIND_ATT:
            self.mode_lbl.setText(f"✔ {sp.name} is an RF attenuator ({t.profile.device}, {t.profile.range_text()}). The program changes "
                                  f"{'the attenuation of ' + t.label.split(' ')[0] if t.channel is not None else 'the attenuation of every channel'}.")
            self.mode_lbl.setStyleSheet(green)
        elif t.kind == KIND_CHAMBER:
            self.mode_lbl.setText(f"✔ {sp.name} is a climate chamber ({t.profile.range_text()}). The program changes its setpoint; the "
                                  "chamber is started in Device Control.")
            self.mode_lbl.setStyleSheet(green)
        else:
            src = sp.ppk2().mode == "source"
            self.mode_btn.setVisible(not src)
            if src:
                self.mode_lbl.setText(f"✔ {sp.name} is in Source Voltage mode - it can drive the programmed voltage.")
                self.mode_lbl.setStyleSheet(green)
            else:
                self.mode_lbl.setText(f"{sp.name} is in Ampere Meter mode: it measures an external supply and cannot set a voltage.")
                self.mode_lbl.setStyleSheet(f"color:{theme.ORANGE};")

    def _switch_to_source(self) -> None:
        sp = self.spec()
        if sp is None or sp.kind != KIND_PPK2:
            return
        r = QtWidgets.QMessageBox.question(
            self, "Switch to Source Voltage mode",
            f"Restart {sp.name} in Source Voltage mode?\n\nThe PPK2 will then power whatever is connected to its output "
            f"pins (start voltage {sp.ppk2().source_mv / 1000:.2f} V). Disconnect anything that must not be powered first.")
        if r != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        new = SourceSpec.from_dict(sp.to_dict())
        p = new.ppk2()
        p.mode = "source"
        new.params = p.to_dict()

        def work(cancel, prog):
            self.ctx.manager.update_spec(new)

        def done(_):
            self.ctx.sources_changed.emit()
            self.ctx.save_settings()
        run_task(work, on_done=done, on_fail=lambda e: QtWidgets.QMessageBox.warning(self, "Switch failed", e))

    # --------------------------------------------------------------- the device's own buttons (refresh, connect)
    def _connected(self) -> bool:
        h = self.ctx.manager.snapshot().get(self.source_id) if self.source_id else None
        return h is not None and h.state.value == "running"

    # --------------------------------------------------------------- program <-> views
    def set_program(self, prog: Program, source: str = "") -> None:
        self.program = prog
        self._refresh_all(source)

    def _format(self) -> str:
        return format_text(self.program, self._profile)

    def _refresh_all(self, source: str = "") -> None:
        self._result = None
        self._loading = True
        try:
            prog = self.program
            if source != "text":
                self.text.setText(self._format())
            self._fill_table()
            self.repeat.setValue(prog.repeat)
            self.end.setCurrentIndex(max(0, self.end.findData(prog.end_action)))
            self.settle_tol.setValue(prog.settle_tol / 1000.0)
            self.settle_timeout.setText(fmt_duration(prog.settle_timeout_s))
            self.start_at.blockSignals(True)
            cur = self.start_at.currentIndex()
            self.start_at.clear()
            for i, s in enumerate(prog.segments):
                self.start_at.addItem(f"Start at step {i + 1} ({self._fmt(s.value)})", i)
            self.start_at.setCurrentIndex(min(max(0, cur), max(0, self.start_at.count() - 1)))
            self.start_at.blockSignals(False)
        finally:
            self._loading = False
        self._rebuild_graph()
        self._update_status()

    def _update_status(self) -> None:
        probs = self._problems()
        n = len(self.program.segments)
        if probs:
            self.status.setText("✗ " + " ".join(probs))
            self.status.setStyleSheet(f"color:{theme.ERR}; font-size:8.5pt;")
        else:
            tot = self.program.total_s
            self.status.setText(f"✔ {n} step{'s' if n != 1 else ''} · cycle {fmt_duration(self.program.cycle_s)}"
                                + (f" · {self.program.repeat}× = {fmt_duration(tot)}" if self.program.repeat > 1 else
                                   " · repeats until stopped" if self.program.repeat == 0 else ""))
            self.status.setStyleSheet(f"color:{theme.GREEN}; font-size:8.5pt;")
        self.total_lbl.setText(f"{fmt_duration(self.program.cycle_s)} per cycle")
        self._update_buttons()
        self._idle_hint()

    # ---- text
    def open_config(self) -> None:
        """The configuration modal (everything but the chart and Run / Pause)."""
        self._update_mode_row()
        self.config_dialog.exec()
        self._update_buttons()

    def _dialog_run(self) -> None:
        self.config_dialog.accept()
        QtCore.QTimer.singleShot(0, self.run)

    def _run_clicked(self) -> None:
        if self._running():
            self.pause_resume()
        else:
            self.run()

    def _update_buttons(self) -> None:
        r = self.runner
        active = self._running()
        if active:
            self.b_run.setText("Resume" if r.state == r.PAUSED else "Pause")
            self.b_run.setEnabled(True)
        else:
            self.b_run.setText("▶  Run")
            self.b_run.setEnabled(not self._problems() and self.target() is not None)
        self.b_stop.setVisible(active)
        self.dlg_run.setEnabled(not active and not self._problems() and self.target() is not None)

    def _idle_hint(self) -> None:
        """What the status line says when nothing runs: why it cannot run, or what the program is."""
        if self._running():
            return
        if self._result is not None:
            text, color = self._result
            self.run_lbl.setText(text)
            self.run_lbl.setToolTip(text)
            self.run_lbl.setStyleSheet(f"color:{color};" if color else "")
            return
        t = self.target()
        sp = self.spec()
        probs = self._problems()
        n = len(self.program.segments)
        if t is None:
            text, color = "Nothing to sweep: add a device in the sidebar", theme.ORANGE
        elif t.kind == KIND_PPK2 and sp is not None and sp.ppk2().mode != "source":
            text, color = "Ampere mode - open Config to switch to Source mode", theme.ORANGE
        elif probs:
            text, color = "✗ " + probs[0], theme.ERR
        else:
            rep_txt = ("" if self.program.repeat == 1 else " · forever" if self.program.repeat == 0 else f" · ×{self.program.repeat}")
            text, color = f"{n} step{'s' if n != 1 else ''} · {fmt_duration(self.program.cycle_s)}{rep_txt}", None
        self.run_lbl.setText(text)
        self.run_lbl.setToolTip(text)
        self.run_lbl.setStyleSheet(f"color:{color};" if color else "")

    def _text_live(self, text: str) -> None:
        try:
            parse_text(text, self._profile)
            self.status.setText("…")
            self.status.setStyleSheet(f"color:{theme.TEXT_DIM}; font-size:8.5pt;")
        except ProgramError as exc:
            self.status.setText(f"✗ {exc}")
            self.status.setStyleSheet(f"color:{theme.ERR}; font-size:8.5pt;")

    def _text_committed(self) -> None:
        if self._loading or self._locked():
            return
        try:
            prog = parse_text(self.text.text(), self._profile)
        except ProgramError as exc:
            self.status.setText(f"✗ {exc}")
            self.status.setStyleSheet(f"color:{theme.ERR}; font-size:8.5pt;")
            return
        if prog.to_dict() != self.program.to_dict():
            # keep the options typed in the box; text without them keeps the current ones
            txt = self.text.text().lower()
            if "repeat" not in txt and "loop" not in txt and "forever" not in txt and " x" not in txt:
                prog.repeat = self.program.repeat
            if "then" not in txt and "off" not in txt and "return" not in txt and "stop" not in txt:
                prog.end_action = self.program.end_action
            if "settle" not in txt and "wait" not in txt:
                prog.settle_tol, prog.settle_timeout_s = self.program.settle_tol, self.program.settle_timeout_s
            self.set_program(prog, "text")

    # ---- table
    def _fill_table(self) -> None:
        t = self.table
        p = self._profile
        t.blockSignals(True)
        t.setRowCount(0)
        for i, s in enumerate(self.program.segments):
            t.insertRow(i)
            n = QtWidgets.QTableWidgetItem(str(i + 1))
            n.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            n.setForeground(QtGui.QBrush(self._color(s.value)))
            t.setItem(i, 0, n)
            v = QtWidgets.QDoubleSpinBox()
            v.setRange(min(p.lo, s.value) / 1000, max(p.hi, s.value) / 1000)       # (a step outside the range is shown, and flagged)
            v.setDecimals(p.decimals)
            v.setSingleStep(p.drag_snap / 1000.0)
            v.setSuffix(f" {p.unit}")
            v.setValue(s.value / 1000.0)
            v.valueChanged.connect(lambda val, k=i: self._row_value(k, val))
            t.setCellWidget(i, 1, v)
            d = QtWidgets.QTableWidgetItem(fmt_duration(s.duration_s))
            d.setToolTip("10s, 5min, 1h30m, 250ms …")
            t.setItem(i, 2, d)
            r = QtWidgets.QCheckBox()
            r.setChecked(s.ramp)
            r.setToolTip(f"Slide to this {p.noun} over the step instead of jumping")
            r.toggled.connect(lambda on, k=i: self._row_ramp(k, on))
            w = QtWidgets.QWidget()
            hl = QtWidgets.QHBoxLayout(w)
            hl.setContentsMargins(0, 0, 0, 0)
            hl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            hl.addWidget(r)
            t.setCellWidget(i, 3, w)
            note = QtWidgets.QTableWidgetItem(s.label)
            t.setItem(i, 4, note)
        t.blockSignals(False)
        if 0 <= self._selected < t.rowCount():
            t.selectRow(self._selected)

    def _locked(self) -> bool:
        return self._running()

    def _row_value(self, k: int, val: float) -> None:
        if self._loading or self._locked() or not 0 <= k < len(self.program.segments):
            return
        self.program.segments[k].value = self._profile.snap(val * 1000)
        self._after_edit()

    def _row_ramp(self, k: int, on: bool) -> None:
        if self._loading or self._locked() or not 0 <= k < len(self.program.segments):
            return
        self.program.segments[k].ramp = bool(on)
        self._after_edit()

    def _table_edited(self, item: QtWidgets.QTableWidgetItem) -> None:
        if self._loading or self._locked():
            return
        k, c = item.row(), item.column()
        if not 0 <= k < len(self.program.segments):
            return
        seg = self.program.segments[k]
        if c == 2:
            try:
                seg.duration_s = parse_duration(item.text())
            except ProgramError as exc:
                self.status.setText(f"✗ {exc}")
                self.status.setStyleSheet(f"color:{theme.ERR}; font-size:8.5pt;")
                self.table.blockSignals(True)
                item.setText(fmt_duration(seg.duration_s))
                self.table.blockSignals(False)
                return
        elif c == 4:
            seg.label = item.text()
        self._after_edit()

    def _table_selected(self) -> None:
        if self._loading:
            return
        rows = self.table.selectionModel().selectedRows()
        self._selected = rows[0].row() if rows else -1
        self.item.selected = self._selected
        self.item.update()

    def _after_edit(self) -> None:
        """A step changed through the table or the graph: refresh the text, the graph, the status."""
        self._result = None
        self._loading = True
        try:
            self.text.setText(self._format())
            for i, s in enumerate(self.program.segments):
                it = self.table.item(i, 2)
                if it is not None and parse_duration_safe(it.text()) != s.duration_s:
                    self.table.blockSignals(True)
                    it.setText(fmt_duration(s.duration_s))
                    self.table.blockSignals(False)
                w = self.table.cellWidget(i, 1)
                if w is not None and abs(w.value() * 1000 - s.value) > 0.5:
                    w.blockSignals(True)
                    w.setValue(s.value / 1000.0)
                    w.blockSignals(False)
                n = self.table.item(i, 0)
                if n is not None:
                    n.setForeground(QtGui.QBrush(self._color(s.value)))
        finally:
            self._loading = False
        self._rebuild_graph()
        self._update_status()

    def _opts_changed(self, *_a) -> None:
        if self._loading or self._locked():
            return
        self.program.repeat = int(self.repeat.value())
        self.program.end_action = self.end.currentData()
        if self._profile.settle:
            self.program.settle_tol = int(round(self.settle_tol.value() * 1000))
            try:
                self.program.settle_timeout_s = parse_duration(self.settle_timeout.text())
            except ProgramError:
                self.settle_timeout.setText(fmt_duration(self.program.settle_timeout_s))
        self._loading = True
        self.text.setText(self._format())
        self._loading = False
        self._update_status()

    # ---- step editing
    def _add_step(self, index: Optional[int] = None, value: Optional[int] = None, dur: Optional[float] = None) -> None:
        if self._locked():
            return
        segs = self.program.segments
        last = segs[-1] if segs else None
        p = self._profile
        seg = Segment(value if value is not None else (last.value if last else p.clamp(DEFAULT_VALUE.get(p.key, p.hi))),
                      dur if dur is not None else (last.duration_s if last else DEFAULT_STEP_S.get(p.key, 10.0)))
        i = len(segs) if index is None else index
        segs.insert(i, seg)
        self._selected = i
        self.set_program(self.program)

    def _duplicate(self) -> None:
        k = self._selected
        if self._locked() or not 0 <= k < len(self.program.segments):
            return
        s = self.program.segments[k]
        self.program.segments.insert(k + 1, Segment(s.value, s.duration_s, s.ramp, s.label))
        self._selected = k + 1
        self.set_program(self.program)

    def _delete(self) -> None:
        k = self._selected
        if self._locked() or not 0 <= k < len(self.program.segments):
            return
        self.program.segments.pop(k)
        self._selected = min(k, len(self.program.segments) - 1)
        self.set_program(self.program)

    def _move(self, d: int) -> None:
        k = self._selected
        segs = self.program.segments
        j = k + d
        if self._locked() or not (0 <= k < len(segs) and 0 <= j < len(segs)):
            return
        segs[k], segs[j] = segs[j], segs[k]
        self._selected = j
        self.set_program(self.program)

    # --------------------------------------------------------------- graph
    def _width(self, d: float) -> float:
        if self.scale_mode == "equal":
            return 1.0
        if self.scale_mode == "true":
            return max(d, 1e-6)
        return max(0.6, 1.0 + math.log10(max(d, 0.1)))             # compressed: 0.1 s -> 0.6, 10 s -> 2, 200 min -> 5.1

    def _blocks(self) -> List[Block]:
        out, x = [], 0.0
        segs = self.program.segments
        for i, s in enumerate(segs):
            w = self._width(s.duration_s)
            prev = segs[i - 1].value if i > 0 else s.value
            out.append(Block(x, w, s.value, prev, s.ramp, s.duration_s))
            x += w
        return out

    def _rebuild_graph(self) -> None:
        blocks = self._blocks()
        self.item.set_blocks(blocks)
        self.item.selected = self._selected
        total = blocks[-1].x0 + blocks[-1].w if blocks else 1.0
        marks, t = [], 0.0
        for b, s in zip(blocks, self.program.segments):
            marks.append((b.x0, fmt_duration(t) if t > 0 else "0"))
            t += s.duration_s
        if blocks:
            marks.append((total, fmt_duration(t)))
        self.axis.marks = marks
        self.axis.picture = None
        self.axis.update()
        self.plot.setXRange(-0.05 * total, total * 1.05 + 0.01, padding=0)
        self.plot.setYRange(self.item.y_lo, self.item.y_hi, padding=0)

    def _scale_changed(self) -> None:
        self.scale_mode = self.scale_combo.currentData()
        self._rebuild_graph()

    def _hit(self, x: float, y: float, px: float, py: float) -> Tuple[int, str]:
        """(block index, zone) under a view position: 'right' edge, 'top' edge, 'body', or (-1, '')."""
        px_per_x = self.vb.width() / max(1e-9, self.vb.viewRange()[0][1] - self.vb.viewRange()[0][0])
        px_per_y = self.vb.height() / (self.item.y_hi - self.item.y_lo)
        for i, b in enumerate(self.item.blocks):
            v = b.mv / 1000.0
            if b.x0 - 1e-9 <= x <= b.x0 + b.w + 1e-9:
                top = v if not b.ramp else b.prev_mv / 1000.0 + (v - b.prev_mv / 1000.0) * ((x - b.x0) / b.w if b.w else 1)
                if abs(x - (b.x0 + b.w)) * px_per_x <= 7:
                    return i, "right"
                if abs(y - top) * px_per_y <= 8:
                    return i, "top"
                if y <= top:
                    return i, "body"
        # just beyond the last block's right edge still grabs it
        if self.item.blocks:
            b = self.item.blocks[-1]
            if abs(x - (b.x0 + b.w)) * px_per_x <= 7:
                return len(self.item.blocks) - 1, "right"
        return -1, ""

    def _hover(self, scene_pos) -> None:
        if not self.plot.sceneBoundingRect().contains(scene_pos):
            return
        p = self.vb.mapSceneToView(scene_pos)
        pt = self.vb.mapFromView(p)
        i, zone = self._hit(p.x(), p.y(), pt.x(), pt.y())
        if (i, zone) != (self.item.hover, self.item.hover_zone):
            self.item.hover, self.item.hover_zone = i, zone
            self.item.update()
        locked = self._locked()
        cur = Qt.CursorShape.ArrowCursor
        if i >= 0 and not locked:
            cur = {"right": Qt.CursorShape.SizeHorCursor, "top": Qt.CursorShape.SizeVerCursor}.get(zone, Qt.CursorShape.PointingHandCursor)
        self.plot.setCursor(cur)
        if i >= 0:
            s = self.program.segments[i]
            self.plot.setToolTip(f"Step {i + 1}: {self._fmt(s.value)} for {fmt_duration(s.duration_s)}"
                                 + (" (ramp)" if s.ramp else "") + ("" if locked else
                                    f"\nDrag the top edge: {self._profile.noun} · drag the right edge: duration"))
        else:
            self.plot.setToolTip("Double-click to add a step")

    def _grab(self, i: int, zone: str, x: float, y: float, finished: bool) -> None:
        if zone == "select":
            self._select(i)
            return
        if self._locked() or not 0 <= i < len(self.program.segments):
            return
        seg = self.program.segments[i]
        p = self._profile
        if i != self._selected:
            self._select(i)
        if zone == "top":
            snap = float(p.drag_snap)
            v = int(round(max(p.lo, min(p.hi, y * 1000)) / snap) * snap)
            seg.value = p.clamp(max(p.lo, min(p.hi, v)))
        elif zone == "right":
            b = self.item.blocks[i]
            if self.scale_mode == "true":
                d = max(p.min_step_s, x - b.x0)
            elif self.scale_mode == "equal":
                d0 = getattr(self, "_drag_d0", None)
                if d0 is None or d0[0] != i:
                    self._drag_d0 = (i, seg.duration_s, x)
                    d0 = self._drag_d0
                d = d0[1] * math.exp((x - d0[2]) * 1.2)
            else:                                       # compressed: invert the width function
                d = 10 ** max(-1.0, (x - b.x0) - 1.0)
            d = max(p.min_step_s, d)
            seg.duration_s = max(p.min_step_s, d if QtWidgets.QApplication.keyboardModifiers() & Qt.KeyboardModifier.ShiftModifier
                                 else snap_duration(d))
        else:
            return
        if finished:
            self._drag_d0 = None
        self._after_edit()

    def _select(self, i: int) -> None:
        self._selected = i
        self.item.selected = i
        self.item.update()
        self.table.blockSignals(True)
        if 0 <= i < self.table.rowCount():
            self.table.selectRow(i)
        else:
            self.table.clearSelection()
        self.table.blockSignals(False)

    def _add_at(self, x: float) -> None:
        if not self._locked():
            self._add_step()

    def _context_menu(self, screen_pos, x: float) -> None:
        i = self._selected_at(x)
        m = QtWidgets.QMenu(self)
        locked = self._locked()
        a = m.addAction("Add a step at the end", lambda: self._add_step())
        a.setEnabled(not locked)
        if i >= 0:
            segs = self.program.segments
            m.addSeparator()
            m.addAction(f"Step {i + 1}: {self._fmt(segs[i].value)}, {fmt_duration(segs[i].duration_s)}").setEnabled(False)
            r = m.addAction(f"Ramp to this {self._profile.noun}")
            r.setCheckable(True)
            r.setChecked(segs[i].ramp)
            r.setEnabled(not locked)
            r.toggled.connect(lambda on, k=i: self._row_ramp(k, on) or self._fill_table())
            for text, fn in (("Insert a step before", lambda k=i: self._add_step(k, segs[k].value, segs[k].duration_s)),
                             ("Duplicate", self._duplicate), ("Delete", self._delete),
                             ("Move earlier", lambda: self._move(-1)), ("Move later", lambda: self._move(1))):
                act = m.addAction(text, fn)
                act.setEnabled(not locked)
            m.addAction("Start the program at this step", lambda k=i: (self.start_at.setCurrentIndex(k), self.run())).setEnabled(not locked)
        m.exec(screen_pos.toPoint() if hasattr(screen_pos, "toPoint") else QtGui.QCursor.pos())

    def _selected_at(self, x: float) -> int:
        for i, b in enumerate(self.item.blocks):
            if b.x0 <= x <= b.x0 + b.w:
                return i
        return self._selected

    # --------------------------------------------------------------- programs library
    def _library_key(self) -> str:
        return "voltage_programs" if self._profile.key == "voltage" else f"sweep_{self._profile.key}_programs"

    def _saved(self) -> Dict[str, dict]:
        return self.ctx.settings.data.setdefault(self._library_key(), {})

    def _fill_programs_menu(self, m: QtWidgets.QMenu) -> None:
        ex = m.addMenu("Examples")
        for name, text in EXAMPLES_BY_KEY.get(self._profile.key, {}).items():
            ex.addAction(name, lambda t=text: self.load_text(t))
        saved = self._saved()
        sm = m.addMenu("My programs")
        if not saved:
            sm.addAction("(none saved yet)").setEnabled(False)
        for name in sorted(saved):
            sm.addAction(name, lambda n=name: self.set_program(Program.from_dict(self._saved()[n])))
        m.addSeparator()
        m.addAction("Save as…", self._save_as)
        d = m.addMenu("Delete saved")
        for name in sorted(saved):
            d.addAction(name, lambda n=name: (self._saved().pop(n, None), self.ctx.save_settings()))
        d.setEnabled(bool(saved))
        m.addSeparator()
        m.addAction("Import from file…", self._import)
        m.addAction("Export to file…", self._export)

    def load_text(self, text: str) -> None:
        if self._locked():
            return
        self.set_program(parse_text(text, self._profile))

    def _save_as(self) -> None:
        name, ok = QtWidgets.QInputDialog.getText(self, "Save sweep program", "Name:")
        if ok and name.strip():
            self._saved()[name.strip()] = self.program.to_dict()
            self.ctx.save_settings()

    def _export(self) -> None:
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Export sweep program", f"{self._profile.key}_sweep.json", "JSON (*.json)")
        if path:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(self.program.to_dict(), fh, indent=2)

    def _import(self) -> None:
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Import sweep program", "", "JSON (*.json)")
        if not path or self._locked():
            return
        try:
            with open(path, encoding="utf-8") as fh:
                prog = Program.from_dict(json.load(fh))
            prog.validate(profile=self._profile)
        except (OSError, ValueError, KeyError, ProgramError) as exc:
            QtWidgets.QMessageBox.warning(self, "Import failed", str(exc))
            return
        self.set_program(prog)

    # --------------------------------------------------------------- running
    def run(self) -> None:
        t = self.target()
        sp = self.spec()
        if t is None or sp is None or self._locked():
            return
        self._sync_target()
        probs = self._problems()
        if probs:
            QtWidgets.QMessageBox.warning(self, "Sweep", "\n".join(probs))
            return
        if t.kind == KIND_PPK2 and sp.ppk2().mode != "source":
            QtWidgets.QMessageBox.information(self, "Source Voltage mode needed",
                                              f"{sp.name} is in Ampere Meter mode and cannot drive a voltage. Use "
                                              "“Switch to Source mode” first.")
            return
        if not self._connected():
            QtWidgets.QMessageBox.information(self, "Device not connected", f"Connect {sp.name} first (Start in Device Control).")
            return
        if t.key not in self._confirmed:
            r = QtWidgets.QMessageBox.question(self, "Run sweep", t.confirm_text(self.ctx.manager, self.program))
            if r != QtWidgets.QMessageBox.StandardButton.Yes:
                return
            self._confirmed.add(t.key)
        mgr = self.ctx.manager
        self._last_marked = None
        marker = self.mark
        prof = t.profile
        prog_copy = Program.from_dict(self.program.to_dict())
        mark_step = 2 * prof.drag_snap

        def apply(v: int) -> None:
            seg = prog_copy.segments[min(self.runner.segment, len(prog_copy.segments) - 1)]
            # a ramp is many small steps: mark it every few steps; ordinary steps are always marked
            do_mark = marker.isChecked() and (not seg.ramp or self._last_marked is None or abs(v - self._last_marked) >= mark_step)
            t.apply(mgr, v, mark=bool(do_mark))
            if do_mark:
                self._last_marked = v

        def finished(action: str) -> None:
            t.finish(mgr, prog_copy, action, mark=marker.isChecked())

        self.runner = SweepRunner(apply, on_finish=finished, time_scale=self.time_scale,
                                  get_actual=(lambda: t.actual(mgr)) if prof.settle else None)
        self._error_shown = ""
        self._result = None
        self._actual_xy = ([], [])
        self.actual_curve.setData([], [])
        try:
            self.runner.start(prog_copy, start_segment=max(0, self.start_at.currentIndex()), profile=prof)
        except ProgramError as exc:
            QtWidgets.QMessageBox.warning(self, "Sweep", str(exc))
            self.runner = None
            return
        self._set_running_ui(True)
        if t.kind in (KIND_PSU, KIND_OTII) and not t.state(mgr).get("output"):
            self.ctx.status_message.emit(f"{sp.name}: its output is OFF - the program sets the setpoint only; switch the output on "
                                         "in Device Control")

    def pause_resume(self) -> None:
        r = self.runner
        if r is None:
            return
        if r.state == r.RUNNING:
            r.pause()
        elif r.state == r.PAUSED:
            r.resume()
        self._update_buttons()                          # immediate feedback, not at the next refresh

    def stop(self) -> None:
        if self._running():
            self.runner.stop(join=False)

    def _set_running_ui(self, running: bool) -> None:
        for w in (self.text, self.table, self.b_add, self.b_dup, self.b_del, self.b_up, self.b_down, self.repeat, self.end,
                  self.start_at, self.combo, self.programs_btn, self.settle_tol, self.settle_timeout):
            w.setEnabled(not running)
        self._update_buttons()
        self.playhead.setVisible(running)
        if not running:
            self.item.done_x = 0.0
            self.item.update()

    # --------------------------------------------------------------- refresh
    def _x_of_elapsed(self, t: float) -> float:
        """Graph x of program time ``t`` (position within the current cycle)."""
        prog = self.program
        if not prog.segments or prog.cycle_s <= 0:
            return 0.0
        cyc = prog.cycle_s
        tc = t % cyc if (prog.repeat != 1 and t < prog.total_s) else min(t, cyc)
        for b, s in zip(self.item.blocks, prog.segments):
            if tc <= s.duration_s:
                return b.x0 + b.w * (tc / s.duration_s if s.duration_s else 1.0)
            tc -= s.duration_s
        return self.item.total_w

    def _paint_readout(self) -> None:
        t = self.target()
        p = self._profile
        if t is None:
            self.output_lbl.setText("")
            self.actual_lbl.setText("")
            return
        val, out = t.read(self.ctx)
        text = "" if val is None else self._fmt(val)
        if val is None and t.kind == KIND_ATT and t.channel is None and any(
                x == x for x in (self.ctx.manager.instrument_state(t.source_id).get("att") or [])):
            text = "mixed"                                 # (all channels, not all the same)
        if out is False and text:
            text += " · off"
        self.output_lbl.setText(text)
        self.output_lbl.setToolTip("The value set on the device; “off” when its output is switched off" if out is not None else
                                   "The value most recently commanded to the device")
        a = t.actual(self.ctx.manager) if t.has_actual() else None
        self.actual_lbl.setText("" if a is None else f"actual {p.fmt(a, decimals=1 if p.key == 'temperature' else p.decimals)}")

    def refresh(self) -> None:
        self._tick += 1
        if self._tick % 3 or not self.isVisible():
            return
        self._paint_readout()
        if self._tick % 12 == 0:
            self._update_mode_row()
        r = self.runner
        if r is None:
            return
        pr = r.progress()
        state = pr["state"]
        if r.active:
            x = self._x_of_elapsed(pr["elapsed_s"])
            self.playhead.setValue(x)
            self.playhead.setVisible(True)
            self.item.done_x = x if (self.program.repeat == 1) else 0.0
            self.item.update()
            total = pr["total_s"]
            self.progress.setValue(int(1000 * pr["elapsed_s"] / total) if math.isfinite(total) and total > 0 else 0)
            seg_n = max(1, len(self.program.segments))
            self.progress.setToolTip(f"{fmt_duration(pr['elapsed_s'])} / {fmt_duration(total)}" if math.isfinite(total)
                                     else f"{fmt_duration(pr['elapsed_s'])} (until stopped)")
            if pr["actual"] is not None and len(self._actual_xy[0]) < 20000:
                self._actual_xy[0].append(x)
                self._actual_xy[1].append(pr["actual"] / 1000.0)
                self.actual_curve.setData(self._actual_xy[0], self._actual_xy[1])
            wait = f" · waiting for {self._fmt(pr['value'])} ({fmt_duration(pr['settle_waited_s'])})" if pr["settling"] and pr["value"] is not None else ""
            self.run_lbl.setText(f"{'Paused · ' if state == 'paused' else ''}step {pr['segment'] + 1}/{seg_n}"
                                 + (f" · cycle {pr['cycle'] + 1}" + (f"/{self.program.repeat}" if self.program.repeat else "")
                                    if self.program.repeat != 1 else "")
                                 + (f" · {self._fmt(pr['value'])}" if pr["value"] is not None else "") + wait
                                 + (f" · {fmt_duration(math.ceil(pr['remaining_s']))} left" if math.isfinite(pr["remaining_s"]) else ""))
            self._update_buttons()
        if state != self._last_state and not r.active:
            self._last_state = state
            self._set_running_ui(False)
            if state == "finished":
                self.progress.setValue(1000)
                self._result = ("Finished" + (f" · {self._end_label(self.program.end_action).lower()}" if self.program.end_action != "keep" else ""), None)
                self.ctx.status_message.emit("Sweep finished")
            elif state == "error":
                self._result = (f"✗ Stopped: {pr['error']}", theme.ERR)
                self.ctx.status_message.emit(f"Sweep stopped: {pr['error']}")
            else:
                self._result = ("Stopped", None)
            self._idle_hint()
        elif r.active:
            self._last_state = state
            self.run_lbl.setStyleSheet("")

    # --------------------------------------------------------------- config
    def to_config(self) -> Dict:
        cfg = super().to_config()
        programs = {k: v.to_dict() for k, v in self._programs.items() if k != self._profile.key}
        cfg.update(source=self.source_id, target=self.target_key, pinned=self.pinned, program=self.program.to_dict(),
                   programs=programs, quantity=self._profile.key, scale=self.scale_mode, mark=self.mark.isChecked())
        return cfg

    def apply_config(self, cfg: Dict) -> None:
        super().apply_config(cfg)
        if self.title == "Voltage Control" or self.title.endswith(" - Voltage"):       # (a title of the days of Voltage Control follows the target)
            self.set_title(self.default_title)
        key = cfg.get("target") or cfg.get("source")
        t = find_target(self.ctx.manager, key)
        if t is not None:
            self.set_target(t.key)
        self.pinned = bool(cfg.get("pinned", False))
        self.scale_combo.setCurrentIndex(max(0, self.scale_combo.findData(cfg.get("scale", "compressed"))))
        self.mark.setChecked(bool(cfg.get("mark", True)))
        saved: Dict[str, Program] = {}
        for k, d in (cfg.get("programs") or {}).items():           # the programs of the other quantities (the target's own comes next)
            try:
                saved[k] = Program.from_dict(d)
            except (KeyError, ValueError, TypeError):
                pass
        self._programs.update(saved)
        quantity = cfg.get("quantity", "voltage")
        if cfg.get("program"):
            try:
                prog = Program.from_dict(cfg["program"])
                if quantity == self._profile.key:
                    self.set_program(prog)
                else:                                   # saved under another quantity than the target's now: keep it for when that returns
                    self._programs[quantity] = prog
            except (KeyError, ValueError, TypeError):
                pass
        if quantity != self._profile.key and self._profile.key in saved:
            self.set_program(saved[self._profile.key])
        self._update_mode_row()                          # (the title follows the target)

    def cleanup(self) -> None:
        super().cleanup()
        if self._running():
            self.runner.stop(join=False)                # closing the card ends its program (the device stays as it is)
        for sig, slot in ((self.ctx.sources_changed, self._fill), (self.ctx.focus_source_changed, self._focus)):
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass


def parse_duration_safe(text: str) -> Optional[float]:
    try:
        return parse_duration(text)
    except ProgramError:
        return None
