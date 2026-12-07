"""Temperature Chamber Control: program the temperature of a climate chamber as steps and ramps over time, edit it graphically,
run it on the chamber.

The card is a clean view like the Sweep card: the program drawn over time (a cold-blue to hot-red staircase over the chamber's
limits), the chamber's live actual temperature drawn over it as a line while a program runs, a Run / Pause button and a Config
button. Everything else (text line, table of steps, repeat, end action, waiting for the temperature, saved programs) is in the
configuration dialog. The text, the table and the graph are three views of one ``Program``; the graph can be edited by dragging a
step's top edge (temperature) or right edge (duration). A run is executed by ``ChamberRunner`` in its own thread. A program only
ever writes setpoints: it never starts the chamber (starting is a separate, confirmed choice before the run) and stopping the program
leaves the chamber as it is; only the end action "stop the chamber" switches it off.
"""
from __future__ import annotations

import json
import math
from typing import Dict, List, Optional, Tuple

import pyqtgraph as pg
from PyQt6 import QtCore, QtGui, QtWidgets

from ...core.errors import VoltageControlError
from ...devices.specs import KIND_CHAMBER, SourceSpec
from ...devices.temperature_program import (END_ACTIONS, MAX_C, MIN_C, MIN_STEP_S, SETTLE_TIMEOUT_S, ChamberRunner, Program,
                                            ProgramError, Segment, fmt_c, fmt_duration, format_text, parse_duration, parse_text)
from .. import theme
from ..context import AppContext
from ..widgets import ElidedLabel
from .base import Panel
from .voltage import ProgramViewBox, StepAxis

Qt = QtCore.Qt
Y_MARGIN = 0.4 / 4.2                                    # margin above / below the limits, as a fraction of their span
SCALES = (("compressed", "Compressed time"), ("equal", "Equal width"), ("true", "True time"))
NICE_S = [5, 10, 15, 20, 30, 45, 60, 90, 120, 180, 300, 600, 900, 1200, 1800, 2700, 3600, 5400, 7200, 10800, 14400, 21600, 28800,
          43200, 86400, 172800, 259200, 604800]
END_LABELS = {"keep": "Keep the last temperature", "initial": "Return to the first temperature", "stop": "Stop the chamber"}
DEFAULT_C, DEFAULT_S = 25.0, 600.0                      # a new step when the program is empty
TRACE_POINTS = 4000                                     # most points of the actual-temperature line / setpoint markers kept

EXAMPLES = {
    "Thermal cycling (-20 / 85 °C, repeat 5)": "ramp to 85C 30min, 85C 30min, ramp to -20C 60min, -20C 30min, repeat 5",
    "Hot soak (85 °C for 2 h, then stop)": "85C 2h, then stop",
    "Cold start and back to room temperature": "-20C 1h, 25C 30min",
    "Step through the operating range": "-20C 30min, 0C 30min, 25C 30min, 55C 30min, 85C 30min, settle 1C",
    "Requirement example": "85C 2h, -20C 30min, 25C 10min",
}
SYNTAX_TIP = ("One step: a temperature and how long to hold it: 85C 2h, -20 °C 30min, 25C 10m (at least 5 s).\n"
              "A ramp slides from the previous temperature: ramp to 60C over 45min.\n"
              "Options: settle 1C (a step's hold time starts when the actual temperature is that close), settle timeout 2h, "
              "repeat 3 | repeat forever, then stop | then return.\n"
              "Steps are separated by commas.")


def c_range(lo: float, hi: float) -> Tuple[float, float]:
    """The graph's temperature range (°C) for a chamber with limits ``lo``..``hi``: the limits plus a margin."""
    margin = (hi - lo) * Y_MARGIN
    return round(lo - margin, 3), round(hi + margin, 3)


def temp_color(c: float, alpha: int = 255, lo: float = MIN_C, hi: float = MAX_C) -> QtGui.QColor:
    """Blue (cold) → teal → green → amber → red (hot) over the chamber's limits."""
    f = max(0.0, min(1.0, (c - lo) / (hi - lo))) if hi > lo else 0.5
    col = QtGui.QColor.fromHslF((0.60 - 0.60 * f) % 1.0, 0.78, 0.55)
    col.setAlpha(alpha)
    return col


def snap_duration(s: float) -> float:
    """The nearest round duration (never below the shortest step)."""
    s = max(MIN_STEP_S, s)
    return float(min(NICE_S, key=lambda n: abs(math.log(n) - math.log(s))))


def parse_duration_safe(text: str) -> Optional[float]:
    try:
        return parse_duration(text)
    except ProgramError:
        return None


class Block:
    __slots__ = ("x0", "w", "c", "prev_c", "ramp", "d")

    def __init__(self, x0, w, c, prev_c, ramp, d):
        self.x0, self.w, self.c, self.prev_c, self.ramp, self.d = x0, w, c, prev_c, ramp, d


class ProgramItem(pg.GraphicsObject):
    """Paints the temperature staircase (blocks, ramps, labels, selection / hover / executed shading)."""

    def __init__(self) -> None:
        super().__init__()
        self.blocks: List[Block] = []
        self.selected = -1
        self.hover = -1
        self.hover_zone = ""
        self.done_x = 0.0                                   # blocks left of this x are shaded as executed
        self.total_w = 1.0
        self.lo, self.hi = MIN_C, MAX_C                     # the chamber's limits (°C) and the range drawn around them
        self.y_lo, self.y_hi = c_range(self.lo, self.hi)
        self.setZValue(5)
        self._font = QtGui.QFont(theme.FONT)
        self._font.setPointSizeF(8.5)

    def set_blocks(self, blocks: List[Block]) -> None:
        self.prepareGeometryChange()
        self.blocks = blocks
        self.total_w = max(1e-6, blocks[-1].x0 + blocks[-1].w) if blocks else 1.0
        self.update()

    def set_range(self, lo: float, hi: float) -> None:
        self.prepareGeometryChange()
        self.lo, self.hi = lo, hi
        self.y_lo, self.y_hi = c_range(lo, hi)
        self.update()

    def _tc(self, c: float, alpha: int = 255) -> QtGui.QColor:
        return temp_color(c, alpha, self.lo, self.hi)

    def boundingRect(self) -> QtCore.QRectF:
        return QtCore.QRectF(-0.5, self.y_lo, self.total_w + 2.0, self.y_hi - self.y_lo)

    def paint(self, p: QtGui.QPainter, *_a) -> None:
        inv, _ok = self.sceneTransform().inverted()
        tr = self.sceneTransform()
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        floor = self.y_lo + 0.01 * (self.y_hi - self.y_lo)
        for i, b in enumerate(self.blocks):
            col = self._tc(b.c)
            done = b.x0 + b.w <= self.done_x + 1e-9
            y0 = b.prev_c if b.ramp else b.c
            poly = QtGui.QPolygonF()
            for pt in ((b.x0, floor), (b.x0, y0), (b.x0 + b.w, b.c), (b.x0 + b.w, floor)):
                poly.append(QtCore.QPointF(*pt))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(self._tc(b.c, 70 if not done else 28))
            p.drawPolygon(poly)
            if i == self.selected:
                p.setBrush(QtGui.QColor(255, 255, 255, 26))
                p.drawPolygon(poly)
            pen = QtGui.QPen(col if not done else self._tc(b.c, 120), 2.2 if i != self.hover else 3.4)
            pen.setCosmetic(True)
            p.setPen(pen)
            p.drawLine(QtCore.QPointF(b.x0, y0), QtCore.QPointF(b.x0 + b.w, b.c))
            sep = QtGui.QPen(QtGui.QColor(255, 255, 255, 40), 1.0)
            sep.setCosmetic(True)
            p.setPen(sep)
            p.drawLine(QtCore.QPointF(b.x0 + b.w, floor), QtCore.QPointF(b.x0 + b.w, max(b.c, y0)))
            if i == self.selected or (i == self.hover and self.hover_zone == "right"):
                hp = QtGui.QPen(QtGui.QColor("#ffffff"), 2.6 if self.hover_zone == "right" and i == self.hover else 1.4)
                hp.setCosmetic(True)
                p.setPen(hp)
                p.drawLine(QtCore.QPointF(b.x0 + b.w, floor), QtCore.QPointF(b.x0 + b.w, b.c))
        # text in scene units (stays crisp and the same size whatever the zoom)
        p.save()
        p.setTransform(inv, True)
        p.setFont(self._font)
        fm = QtGui.QFontMetricsF(self._font)
        for b in self.blocks:
            xm = tr.map(QtCore.QPointF(b.x0 + b.w / 2, b.c))
            xl = tr.map(QtCore.QPointF(b.x0, floor))
            xr = tr.map(QtCore.QPointF(b.x0 + b.w, floor))
            width_px = abs(xr.x() - xl.x())
            label = f"{fmt_c(b.c)} °C" + (" ↘" if b.ramp and b.c < b.prev_c else " ↗" if b.ramp and b.c > b.prev_c else "")
            dur = fmt_duration(b.d)
            if width_px > fm.horizontalAdvance(label) + 8:
                p.setPen(QtGui.QColor("#e8eefa"))
                p.drawText(QtCore.QPointF(xm.x() - fm.horizontalAdvance(label) / 2, xm.y() - 6), label)
            if width_px > fm.horizontalAdvance(dur) + 8:
                p.setPen(QtGui.QColor("#a9b8d4"))
                p.drawText(QtCore.QPointF(xm.x() - fm.horizontalAdvance(dur) / 2, xl.y() - 8), dur)
        p.restore()


class TemperatureChamberPanel(Panel):
    panel_type = "chamber"
    default_title = "Temperature Chamber Control"
    has_header = False

    COLS = ["#", "Temperature (°C)", "Duration", "Ramp", "Note"]

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        self.source_id: Optional[str] = None
        self.pinned = False
        self.program = Program([Segment(25.0, 600.0), Segment(40.0, 600.0)], repeat=1)
        self._lo, self._hi = MIN_C, MAX_C                   # the chosen chamber's limits (°C)
        self._dev = "chamber"                               # how the chamber is named in range messages
        self.scale_mode = "compressed"
        self.time_scale = 1.0                               # >1 plays faster than real time (tests)
        self.runner: Optional[ChamberRunner] = None
        self._selected = -1
        self._loading = False
        self._last_state = "idle"
        self._tick = 0
        self._last_marked_c: Optional[float] = None
        self._drag_d0 = None
        self._result: Optional[Tuple[str, Optional[str]]] = None       # how the last run ended (shown until the next edit / run)
        self._trace_x: List[float] = []                     # the actual temperature over the program: graph x, °C
        self._trace_y: List[float] = []
        self._trace_t = -1                                  # time stamp of the newest reading drawn
        self._sp_events: List[Tuple[float, float]] = []     # (program time, °C) of every setpoint the runner wrote

        # ================= the card: a clean view - chart, Run / Pause, Config =================
        lay = QtWidgets.QVBoxLayout()
        lay.setContentsMargins(12, 6, 12, 8)
        lay.setSpacing(6)
        self._root.addLayout(lay, 1)
        top = QtWidgets.QHBoxLayout()
        self.name_lbl = ElidedLabel("")
        self.name_lbl.setProperty("dim", True)
        top.addWidget(self.name_lbl, 1)
        self.actual_lbl = QtWidgets.QLabel("— °C")
        self.actual_lbl.setStyleSheet("font-size:13pt; font-weight:700;")
        self.actual_lbl.setToolTip("The chamber's actual temperature")
        self.state_lbl = QtWidgets.QLabel("")
        self.state_lbl.setProperty("dim", True)
        top.addWidget(self.actual_lbl)
        top.addWidget(self.state_lbl)
        lay.addLayout(top)

        # ---- graph (the program over time; its edges can be dragged when no program is running)
        self.axis = StepAxis()
        self.vb = ProgramViewBox()
        self.plot = pg.PlotWidget(viewBox=self.vb, axisItems={"bottom": self.axis})
        self.plot.setBackground(theme.PANEL)
        self.plot.setMinimumHeight(120)
        self.plot.showGrid(x=False, y=True, alpha=0.12)
        self.plot.hideButtons()
        self.plot.getPlotItem().setMenuEnabled(False)
        self.plot.setLabel("left", "°C")
        from ..axes import _style_axis
        _style_axis(self.plot.getAxis("left"))
        _style_axis(self.axis)
        self.plot.getAxis("left").setWidth(40)
        self.item = ProgramItem()
        self.plot.addItem(self.item)
        self.live_line = pg.PlotDataItem(pen=pg.mkPen("#f4f7ff", width=2.0))
        self.live_line.setZValue(12)
        self.plot.addItem(self.live_line, ignoreBounds=True)
        self.sp_marks = pg.ScatterPlotItem(size=7, symbol="d", pen=pg.mkPen(theme.PANEL, width=1), brush=pg.mkBrush("#ff9f43"))
        self.sp_marks.setZValue(14)
        self.plot.addItem(self.sp_marks, ignoreBounds=True)
        self.playhead = pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen("#ffffff", width=1.6))
        self.playhead.setZValue(20)
        self.playhead.setVisible(False)
        self.plot.addItem(self.playhead, ignoreBounds=True)
        self.plot.setYRange(self.item.y_lo, self.item.y_hi, padding=0)
        self.vb.hit = self._hit
        self.vb.sigGrab.connect(self._grab)
        self.vb.sigAddAt.connect(self._add_at)
        self.vb.sigMenu.connect(self._context_menu)
        self.plot.scene().sigMouseMoved.connect(self._hover)
        lay.addWidget(self.plot, 1)

        self.note_lbl = QtWidgets.QLabel("")                # waiting for the temperature / why a run stopped
        self.note_lbl.setWordWrap(True)
        self.note_lbl.setVisible(False)
        lay.addWidget(self.note_lbl)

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
        self.b_stop.setToolTip("Stop the program (the chamber stays as it is: same setpoint, still running)")
        self.b_stop.setFixedWidth(36)
        self.b_stop.setVisible(False)
        self.b_cfg = QtWidgets.QPushButton("⚙  Config")
        self.b_cfg.setToolTip("Edit the program: steps, repeat, end action, waiting for the temperature, saved programs, chamber")
        self.run_lbl = ElidedLabel("")
        self.run_lbl.setProperty("dim", True)
        for w in (self.b_run, self.b_stop, self.b_cfg):
            bar.addWidget(w)
        bar.addWidget(self.run_lbl, 1)
        lay.addLayout(bar)

        # ================= the configuration modal: everything else =================
        self.config_dialog = QtWidgets.QDialog(self)
        self.config_dialog.setWindowTitle("Temperature program")
        self.config_dialog.setMinimumSize(560, 680)
        self.config_dialog.resize(640, 780)
        dl = QtWidgets.QVBoxLayout(self.config_dialog)
        dl.setContentsMargins(14, 10, 14, 12)
        dl.setSpacing(8)

        self.combo = QtWidgets.QComboBox(self.config_dialog)     # the list of chambers (chosen through the card's menu)
        self.combo.hide()
        self.mode_lbl = QtWidgets.QLabel("")
        self.mode_lbl.setWordWrap(True)
        dl.addWidget(self.mode_lbl)

        # ---- the program as text (+ programs menu)
        row = QtWidgets.QHBoxLayout()
        self.text = QtWidgets.QLineEdit()
        self.text.setPlaceholderText("85C 2h, -20C 30min, ramp to 25C over 10min, repeat 3, then stop")
        self.text.setFont(theme.mono_font(9))
        self.text.setClearButtonEnabled(True)
        self.text.setToolTip(SYNTAX_TIP)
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
                                    "10 h fit on one screen.")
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
        for c, w in ((0, 30), (1, 120), (2, 110), (3, 46)):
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

        opt = QtWidgets.QFormLayout()
        opt.setContentsMargins(0, 0, 0, 0)
        opt.setRowWrapPolicy(QtWidgets.QFormLayout.RowWrapPolicy.WrapLongRows)
        self.repeat = QtWidgets.QSpinBox()
        self.repeat.setRange(0, 100000)
        self.repeat.setSpecialValueText("forever")
        self.repeat.setValue(1)
        self.end = QtWidgets.QComboBox()
        for a_ in END_ACTIONS:
            self.end.addItem(END_LABELS[a_], a_)
        self.end.setToolTip("What the program does after its last step. \"Stop the chamber\" switches the chamber off; it is the only "
                            "thing a program ever switches off, and a program never switches the chamber on.")
        self.start_at = QtWidgets.QComboBox()
        self.start_at.setToolTip("Start the program at this step")
        self.wait_temp = QtWidgets.QCheckBox("Wait for the temperature")
        self.wait_temp.setToolTip("A step's hold time only starts when the chamber's actual temperature is within the tolerance of the "
                                  "step's temperature (ramps are not waited for). The program's clock stands still while waiting.")
        self.tol = QtWidgets.QDoubleSpinBox()
        self.tol.setRange(0.1, 50.0)
        self.tol.setDecimals(1)
        self.tol.setSingleStep(0.5)
        self.tol.setPrefix("± ")
        self.tol.setSuffix(" °C")
        self.tol.setValue(1.0)
        self._tol_shown = self.tol.value()                  # what the box showed when the program last set it
        self.max_wait = QtWidgets.QLineEdit(fmt_duration(SETTLE_TIMEOUT_S))
        self.max_wait.setPlaceholderText("4h")
        self.max_wait.setToolTip("The longest the program waits for one step's temperature (10min, 2h, …); then it stops with an error.")
        wrow = QtWidgets.QHBoxLayout()
        wrow.addWidget(self.wait_temp)
        wrow.addWidget(self.tol)
        wrow.addWidget(QtWidgets.QLabel("at most"))
        wrow.addWidget(self.max_wait, 1)
        self.mark = QtWidgets.QCheckBox("Mark setpoint changes on the charts")
        self.mark.setChecked(True)
        opt.addRow("Repeat", self.repeat)
        opt.addRow("When finished", self.end)
        opt.addRow("Start at", self.start_at)
        opt.addRow("Reaching a step", wrow)
        opt.addRow("", self.mark)
        dl.addLayout(opt)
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
        self.wait_temp.toggled.connect(self._opts_changed)
        self.tol.valueChanged.connect(self._opts_changed)
        self.max_wait.editingFinished.connect(self._max_wait_committed)
        self.b_run.clicked.connect(self._run_clicked)
        self.b_stop.clicked.connect(self.stop)
        self.b_cfg.clicked.connect(self.open_config)
        ctx.sources_changed.connect(self._fill)
        ctx.focus_source_changed.connect(self._focus)
        self._fill()
        self._refresh_all()

    # ------------------------------------------------------------------ device
    def _device_specs(self) -> List[SourceSpec]:
        return [s for s in self.ctx.manager.specs.values() if s.kind == KIND_CHAMBER]

    def spec(self) -> Optional[SourceSpec]:
        return self.ctx.manager.specs.get(self.source_id) if self.source_id else None

    def _problems(self) -> List[str]:
        return self.program.problems(self._lo, self._hi, self._dev)

    def _color(self, c: float, alpha: int = 255) -> QtGui.QColor:
        return temp_color(c, alpha, self._lo, self._hi)

    def _sync_device(self) -> None:
        """Adopt the limits of the chosen chamber in the graph, the table and the checks."""
        sp = self.spec()
        if sp is not None:
            lo, hi = sp.chamber().limits()
            dev = sp.chamber().label
        else:
            lo, hi, dev = MIN_C, MAX_C, "chamber"
        if (lo, hi, dev) == (self._lo, self._hi, self._dev):
            return
        self._lo, self._hi, self._dev = lo, hi, dev
        self.item.set_range(lo, hi)
        self._fill_table()
        self._rebuild_graph()
        self._update_status()

    def _fill(self) -> None:
        specs = self._device_specs()
        self.combo.blockSignals(True)
        self.combo.clear()
        for s in specs:
            self.combo.addItem(s.name, s.id)
        i = self.combo.findData(self.source_id)
        if i < 0:
            fs = self.ctx.focus_source
            i = self.combo.findData(fs) if fs else 0
        self.combo.setCurrentIndex(max(0, i))
        self.combo.blockSignals(False)
        self.source_id = self.combo.currentData() if specs else None
        self._update_mode_row()

    def on_sessions_changed(self) -> None:
        self._fill()

    def fill_card_menu(self, menu: QtWidgets.QMenu) -> None:
        """The card's title-bar menu chooses which climate chamber the program drives (locked while a program runs)."""
        sub = menu.addMenu("Device")
        if self.combo.count() == 0:
            sub.addAction("(no climate chamber yet)").setEnabled(False)
        for i in range(self.combo.count()):
            act = sub.addAction(self.combo.itemText(i))
            act.setCheckable(True)
            act.setChecked(self.combo.itemData(i) == self.source_id)
            act.setEnabled(not self._locked() or act.isChecked())
            act.triggered.connect(lambda _=False, k=i: self.combo.setCurrentIndex(k))

    def _combo_changed(self) -> None:
        if self._locked():
            self.combo.blockSignals(True)
            self.combo.setCurrentIndex(max(0, self.combo.findData(self.source_id)))     # a run belongs to its chamber
            self.combo.blockSignals(False)
            return
        self.source_id = self.combo.currentData()
        self._clear_trace()
        self._update_mode_row()

    def _focus(self, sid: str) -> None:
        if self.pinned or self._locked():
            return
        i = self.combo.findData(sid)
        if i >= 0 and sid != self.source_id:
            self.combo.setCurrentIndex(i)

    def _update_mode_row(self) -> None:
        sp = self.spec()
        self.name_lbl.setText(sp.name if sp is not None else "")
        self._sync_device()
        self._idle_hint()
        if sp is None:
            self.mode_lbl.setText("No climate chamber configured. Add one in the sidebar.")
            self.mode_lbl.setStyleSheet(f"color:{theme.ORANGE};")
            return
        self.mode_lbl.setText(f"✔ {sp.name} is a climate chamber ({self._dev}, {self._lo:g} to {self._hi:g} °C). The program changes its "
                              "setpoint; the chamber itself is started and stopped in Device Control (or from the question before a "
                              "run).")
        self.mode_lbl.setStyleSheet(f"color:{theme.GREEN};")

    # --------------------------------------------------------------- program <-> views
    def set_program(self, prog: Program, source: str = "") -> None:
        self.program = prog
        self._refresh_all(source)

    def _refresh_all(self, source: str = "") -> None:
        self._result = None
        self._clear_trace()
        self._loading = True
        try:
            prog = self.program
            if source != "text":
                self.text.setText(format_text(prog))
            self._fill_table()
            self.repeat.setValue(prog.repeat)
            self.end.setCurrentIndex(max(0, self.end.findData(prog.end_action)))
            self.wait_temp.setChecked(prog.settle_tol_c > 0)
            if prog.settle_tol_c > 0:
                self.tol.setValue(prog.settle_tol_c)
                self._tol_shown = self.tol.value()
            self.tol.setEnabled(prog.settle_tol_c > 0)
            self.max_wait.setEnabled(prog.settle_tol_c > 0)
            self.max_wait.setText(fmt_duration(prog.settle_timeout_s))
            self.start_at.blockSignals(True)
            cur = self.start_at.currentIndex()
            self.start_at.clear()
            for i, s in enumerate(prog.segments):
                self.start_at.addItem(f"Start at step {i + 1} ({fmt_c(s.c)} °C)", i)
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

    def open_config(self) -> None:
        """The configuration modal (everything but the chart and Run / Pause)."""
        self._update_mode_row()
        self.config_dialog.exec()
        self._update_buttons()

    def _dialog_run(self) -> None:
        self.config_dialog.accept()
        QtCore.QTimer.singleShot(0, self.run)

    def _run_clicked(self) -> None:
        if self._locked():
            self.pause_resume()
        else:
            self.run()

    def _locked(self) -> bool:
        return self.runner is not None and self.runner.active

    def _update_buttons(self) -> None:
        r = self.runner
        active = r is not None and r.active
        if active:
            self.b_run.setText("Resume" if r.state == r.PAUSED else "Pause")
            self.b_run.setEnabled(True)
        else:
            self.b_run.setText("▶  Run")
            self.b_run.setEnabled(not self._problems() and self.source_id is not None)
        self.b_stop.setVisible(active)
        self.dlg_run.setEnabled(not active and not self._problems() and self.source_id is not None)

    def _set_note(self, text: str, color: str = "") -> None:
        self.note_lbl.setText(text)
        self.note_lbl.setStyleSheet(f"color:{color}; font-size:8.5pt;" if color else "font-size:8.5pt;")
        self.note_lbl.setVisible(bool(text))

    def _idle_hint(self) -> None:
        """What the status line says when nothing runs: why it cannot run, or what the program is."""
        if self._locked():
            return
        if self._result is not None:
            text, color = self._result
        else:
            probs = self._problems()
            p = self.program
            n = len(p.segments)
            if self.spec() is None:
                text, color = "No climate chamber configured", theme.ORANGE
            elif probs:
                text, color = "✗ " + probs[0], theme.ERR
            else:
                text, color = (f"{n} step{'s' if n != 1 else ''} · {fmt_duration(p.cycle_s)}"
                               + ("" if p.repeat == 1 else " · forever" if p.repeat == 0 else f" · ×{p.repeat}")
                               + (f" · waits for ±{p.settle_tol_c:g} °C" if p.settle_tol_c > 0 else "")
                               + (" · then stops the chamber" if p.end_action == "stop" else ""), None)
        self.run_lbl.setText(text)
        self.run_lbl.setToolTip(text)
        self.run_lbl.setStyleSheet(f"color:{color};" if color else "")

    # ---- text
    def _text_live(self, text: str) -> None:
        try:
            parse_text(text)
            self.status.setText("…")
            self.status.setStyleSheet(f"color:{theme.TEXT_DIM}; font-size:8.5pt;")
        except ProgramError as exc:
            self.status.setText(f"✗ {exc}")
            self.status.setStyleSheet(f"color:{theme.ERR}; font-size:8.5pt;")

    def _text_committed(self) -> None:
        """The text describes the whole program (steps and options): what it does not say takes the defaults."""
        if self._loading or self._locked():
            return
        try:
            prog = parse_text(self.text.text())
        except ProgramError as exc:
            self.status.setText(f"✗ {exc}")
            self.status.setStyleSheet(f"color:{theme.ERR}; font-size:8.5pt;")
            return
        if prog.to_dict() != self.program.to_dict():
            self.set_program(prog)

    def _max_wait_committed(self) -> None:
        if self._loading or self._locked():
            return
        try:
            self.program.settle_timeout_s = parse_duration(self.max_wait.text())
        except ProgramError as exc:
            self.status.setText(f"✗ {exc}")
            self.status.setStyleSheet(f"color:{theme.ERR}; font-size:8.5pt;")
            self.max_wait.setText(fmt_duration(self.program.settle_timeout_s))
            return
        self._after_edit()

    # ---- table
    def _fill_table(self) -> None:
        t = self.table
        t.blockSignals(True)
        t.setRowCount(0)
        for i, s in enumerate(self.program.segments):
            t.insertRow(i)
            n = QtWidgets.QTableWidgetItem(str(i + 1))
            n.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            n.setForeground(QtGui.QBrush(self._color(s.c)))
            t.setItem(i, 0, n)
            v = QtWidgets.QDoubleSpinBox()
            v.setRange(min(self._lo, s.c), max(self._hi, s.c))       # (a step outside the limits is shown, and flagged)
            v.setDecimals(1)
            v.setSingleStep(0.5)
            v.setSuffix(" °C")
            v.setValue(s.c)
            v.valueChanged.connect(lambda val, k=i: self._row_temperature(k, val))
            t.setCellWidget(i, 1, v)
            d = QtWidgets.QTableWidgetItem(fmt_duration(s.duration_s))
            d.setToolTip("30s, 5min, 1h30m, 2h …")
            t.setItem(i, 2, d)
            r = QtWidgets.QCheckBox()
            r.setChecked(s.ramp)
            r.setToolTip("Slide to this temperature over the step instead of jumping")
            r.toggled.connect(lambda on, k=i: self._row_ramp(k, on))
            w = QtWidgets.QWidget()
            hl = QtWidgets.QHBoxLayout(w)
            hl.setContentsMargins(0, 0, 0, 0)
            hl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            hl.addWidget(r)
            t.setCellWidget(i, 3, w)
            t.setItem(i, 4, QtWidgets.QTableWidgetItem(s.label))
        t.blockSignals(False)
        if 0 <= self._selected < t.rowCount():
            t.selectRow(self._selected)

    def _row_temperature(self, k: int, val: float) -> None:
        if self._loading or self._locked() or not 0 <= k < len(self.program.segments):
            return
        self.program.segments[k].c = round(float(val), 1)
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
        """A step or option changed through the table or the graph: refresh the text, the graph, the status."""
        self._result = None
        self._clear_trace()
        self._loading = True
        try:
            self.text.setText(format_text(self.program))
            for i, s in enumerate(self.program.segments):
                it = self.table.item(i, 2)
                if it is not None and parse_duration_safe(it.text()) != s.duration_s:
                    self.table.blockSignals(True)
                    it.setText(fmt_duration(s.duration_s))
                    self.table.blockSignals(False)
                w = self.table.cellWidget(i, 1)
                if w is not None and abs(w.value() - s.c) > 0.05:
                    w.blockSignals(True)
                    w.setValue(s.c)
                    w.blockSignals(False)
                n = self.table.item(i, 0)
                if n is not None:
                    n.setForeground(QtGui.QBrush(self._color(s.c)))
            self.max_wait.setText(fmt_duration(self.program.settle_timeout_s))
        finally:
            self._loading = False
        self._rebuild_graph()
        self._update_status()

    def _opts_changed(self, *_a) -> None:
        """Repeat, end action and waiting changed in the dialog."""
        if self._loading or self._locked():
            return
        p = self.program
        p.repeat = int(self.repeat.value())
        p.end_action = self.end.currentData()
        on = self.wait_temp.isChecked()
        if not on:
            p.settle_tol_c = 0.0
        elif p.settle_tol_c <= 0 or abs(self.tol.value() - self._tol_shown) > 1e-9:         # (the box shows 0.1 °C steps)
            p.settle_tol_c = self._tol_shown = round(self.tol.value(), 1)
        self.tol.setEnabled(on)
        self.max_wait.setEnabled(on)
        self._after_edit()

    # ---- step editing
    def _add_step(self, index: Optional[int] = None, c: Optional[float] = None, dur: Optional[float] = None) -> None:
        if self._locked():
            return
        segs = self.program.segments
        last = segs[-1] if segs else None
        seg = Segment(c if c is not None else (last.c if last else DEFAULT_C), dur if dur is not None else (last.duration_s if last else DEFAULT_S))
        i = len(segs) if index is None else index
        segs.insert(i, seg)
        self._selected = i
        self.set_program(self.program)

    def _duplicate(self) -> None:
        k = self._selected
        if self._locked() or not 0 <= k < len(self.program.segments):
            return
        s = self.program.segments[k]
        self.program.segments.insert(k + 1, Segment(s.c, s.duration_s, s.ramp, s.label))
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
        return max(0.6, 1.0 + math.log10(max(d, 0.1)))             # compressed: 5 s -> 1.7, 10 min -> 3.8, 10 h -> 5.6

    def _blocks(self) -> List[Block]:
        out, x = [], 0.0
        segs = self.program.segments
        for i, s in enumerate(segs):
            w = self._width(s.duration_s)
            out.append(Block(x, w, s.c, segs[i - 1].c if i > 0 else s.c, s.ramp, s.duration_s))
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
        self._clear_trace()
        self._rebuild_graph()

    def _hit(self, x: float, y: float, px: float, py: float) -> Tuple[int, str]:
        """(block index, zone) under a view position: 'right' edge, 'top' edge, 'body', or (-1, '')."""
        px_per_x = self.vb.width() / max(1e-9, self.vb.viewRange()[0][1] - self.vb.viewRange()[0][0])
        px_per_y = self.vb.height() / (self.item.y_hi - self.item.y_lo)
        for i, b in enumerate(self.item.blocks):
            if b.x0 - 1e-9 <= x <= b.x0 + b.w + 1e-9:
                top = b.c if not b.ramp else b.prev_c + (b.c - b.prev_c) * ((x - b.x0) / b.w if b.w else 1)
                if abs(x - (b.x0 + b.w)) * px_per_x <= 7:
                    return i, "right"
                if abs(y - top) * px_per_y <= 8:
                    return i, "top"
                if y <= top:
                    return i, "body"
        if self.item.blocks:                            # just beyond the last block's right edge still grabs it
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
            self.plot.setToolTip(f"Step {i + 1}: {fmt_c(s.c)} °C for {fmt_duration(s.duration_s)}"
                                 + (" (ramp)" if s.ramp else "") + ("" if locked else
                                    "\nDrag the top edge: temperature · drag the right edge: duration"))
        else:
            self.plot.setToolTip("Double-click to add a step")

    def _grab(self, i: int, zone: str, x: float, y: float, finished: bool) -> None:
        if zone == "select":
            self._select(i)
            return
        if self._locked() or not 0 <= i < len(self.program.segments):
            return
        seg = self.program.segments[i]
        if i != self._selected:
            self._select(i)
        if zone == "top":
            snap = 1.0 if self._hi - self._lo > 100 else 0.5
            seg.c = float(max(self._lo, min(self._hi, round(max(self._lo, min(self._hi, y)) / snap) * snap)))
        elif zone == "right":
            b = self.item.blocks[i]
            if self.scale_mode == "true":
                d = max(MIN_STEP_S, x - b.x0)
            elif self.scale_mode == "equal":
                d0 = self._drag_d0
                if d0 is None or d0[0] != i:
                    self._drag_d0 = (i, seg.duration_s, x)
                    d0 = self._drag_d0
                d = d0[1] * math.exp((x - d0[2]) * 1.2)
            else:                                       # compressed: invert the width function
                d = 10 ** max(-1.0, (x - b.x0) - 1.0)
            seg.duration_s = max(MIN_STEP_S, d) if QtWidgets.QApplication.keyboardModifiers() & Qt.KeyboardModifier.ShiftModifier \
                else snap_duration(d)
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
        m.addAction("Add a step at the end", lambda: self._add_step()).setEnabled(not locked)
        if i >= 0:
            segs = self.program.segments
            m.addSeparator()
            m.addAction(f"Step {i + 1}: {fmt_c(segs[i].c)} °C, {fmt_duration(segs[i].duration_s)}").setEnabled(False)
            r = m.addAction("Ramp to this temperature")
            r.setCheckable(True)
            r.setChecked(segs[i].ramp)
            r.setEnabled(not locked)
            r.toggled.connect(lambda on, k=i: self._row_ramp(k, on) or self._fill_table())
            for text, fn in (("Insert a step before", lambda k=i: self._add_step(k, segs[k].c, segs[k].duration_s)),
                             ("Duplicate", self._duplicate), ("Delete", self._delete),
                             ("Move earlier", lambda: self._move(-1)), ("Move later", lambda: self._move(1))):
                m.addAction(text, fn).setEnabled(not locked)
            m.addAction("Start the program at this step", lambda k=i: (self.start_at.setCurrentIndex(k), self.run())).setEnabled(not locked)
        m.exec(screen_pos.toPoint() if hasattr(screen_pos, "toPoint") else QtGui.QCursor.pos())

    def _selected_at(self, x: float) -> int:
        for i, b in enumerate(self.item.blocks):
            if b.x0 <= x <= b.x0 + b.w:
                return i
        return self._selected

    # --------------------------------------------------------------- programs library
    def _saved(self) -> Dict[str, dict]:
        return self.ctx.settings.data.setdefault("temperature_programs", {})

    def _fill_programs_menu(self, m: QtWidgets.QMenu) -> None:
        ex = m.addMenu("Examples")
        for name, text in EXAMPLES.items():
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
        self.set_program(parse_text(text))

    def _save_as(self) -> None:
        name, ok = QtWidgets.QInputDialog.getText(self, "Save temperature program", "Name:")
        if ok and name.strip():
            self._saved()[name.strip()] = self.program.to_dict()
            self.ctx.save_settings()

    def _export(self) -> None:
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Export temperature program", "temperature_program.json", "JSON (*.json)")
        if path:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(self.program.to_dict(), fh, indent=2)

    def _import(self) -> None:
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Import temperature program", "", "JSON (*.json)")
        if not path or self._locked():
            return
        try:
            with open(path, encoding="utf-8") as fh:
                prog = Program.from_dict(json.load(fh))
            prog.validate(self._lo, self._hi, self._dev)
        except (OSError, ValueError, KeyError, TypeError, ProgramError) as exc:
            QtWidgets.QMessageBox.warning(self, "Import failed", str(exc))
            return
        self.set_program(prog)

    # --------------------------------------------------------------- running
    def _summary_text(self, sp: SourceSpec, state: dict) -> str:
        """The question before a run: what will happen on which chamber."""
        p = self.program
        cs = [s.c for s in p.segments]
        total = "until it is stopped" if p.repeat == 0 else f"for {fmt_duration(p.total_s)}"
        text = (f"Run this program on {sp.name} ({self._dev}, limits {self._lo:g} to {self._hi:g} °C)?\n\n{format_text(p)}\n\n"
                f"The chamber's setpoint will be changed between {fmt_c(min(cs))} and {fmt_c(max(cs))} °C {total}"
                + (", plus the time it takes to reach each step's temperature" if p.settle_tol_c > 0 and p.repeat != 0 else "") + ".\n")
        text += {"keep": "When it finishes, the chamber keeps the last setpoint.",
                 "initial": f"When it finishes, the setpoint returns to {fmt_c(p.first_c)} °C.",
                 "stop": "When it finishes, the program STOPS the chamber (switches it off)."}[p.end_action]
        if not state.get("running"):
            text += (f"\n\n{sp.name} is NOT running: the program would only change its setpoint, and nothing heats or cools until the "
                     "chamber is started. “Start chamber and run” starts it together with the first setpoint; “Run program only” "
                     "leaves it stopped.")
            if p.settle_tol_c > 0:
                text += " Waiting for the temperature ends with an error unless the chamber is started."
        return text

    def _ask_run(self, sp: SourceSpec, state: dict) -> str:
        """The question before every run: ``"start"`` (start the chamber, then run), ``"program"`` (run, the chamber keeps
        its run state) or ``"cancel"``."""
        box = QtWidgets.QMessageBox(QtWidgets.QMessageBox.Icon.Question, "Run temperature program", self._summary_text(sp, state), parent=self)
        Accept = QtWidgets.QMessageBox.ButtonRole.AcceptRole
        b_start = None if state.get("running") else box.addButton("Start chamber and run", Accept)
        b_prog = box.addButton("Run program" if state.get("running") else "Run program only", Accept)
        cancel = box.addButton(QtWidgets.QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.exec()
        clicked = box.clickedButton()
        return "start" if clicked is b_start and b_start is not None else "program" if clicked is b_prog else "cancel"

    def run(self) -> None:
        sp = self.spec()
        if sp is None or self._locked():
            return
        self._sync_device()
        probs = self._problems()
        if probs:
            QtWidgets.QMessageBox.warning(self, "Temperature program", "\n".join(probs))
            return
        mgr = self.ctx.manager
        h = mgr.snapshot().get(sp.id)
        if h is None or h.state.value != "running":
            QtWidgets.QMessageBox.information(self, "Chamber not connected", f"Connect {sp.name} first (Start in Device Control).")
            return
        state = mgr.instrument_state(sp.id)
        choice = self._ask_run(sp, state)
        if choice == "cancel":
            return
        sid = sp.id
        prog = Program.from_dict(self.program.to_dict())
        start_seg = max(0, self.start_at.currentIndex())
        actual = state.get("actual")
        actual = float(actual) if isinstance(actual, (int, float)) and math.isfinite(actual) else None
        if choice == "start":                           # one frame: the first setpoint and the start bit, so it never starts on an old setpoint
            first = next(iter(prog.schedule(start_seg, actual if start_seg == 0 else None)), None)
            try:
                mgr.set_chamber(sid, setpoint_c=first[1] if first else prog.first_c, run=True, mark=False)
            except VoltageControlError as exc:
                QtWidgets.QMessageBox.warning(self, "Start chamber", f"{exc}" + (f"\n\n{exc.hint}" if getattr(exc, "hint", "") else ""))
                return
        marker = self.mark
        self._last_marked_c = None
        self._sp_events = []

        def apply(c: float) -> None:
            seg = prog.segments[min(runner.segment, len(prog.segments) - 1)]
            at = runner.elapsed_s()
            # a ramp is many small steps: mark it every 2 °C; ordinary steps are always marked
            do_mark = marker.isChecked() and (not seg.ramp or self._last_marked_c is None or abs(c - self._last_marked_c) >= 2.0)
            mgr.set_chamber_setpoint(sid, c, mark=bool(do_mark))
            if do_mark:
                self._last_marked_c = c
            if not seg.ramp or not self._sp_events or abs(c - self._sp_events[-1][1]) >= 2.0:
                self._sp_events.append((at, c))         # (ramps are drawn every 2 °C, not every step)

        runner = ChamberRunner(apply, get_actual=lambda: mgr.instrument_state(sid).get("actual"),
                               set_run=lambda on: mgr.set_chamber(sid, run=on), time_scale=self.time_scale)
        self._result = None
        self._clear_trace()
        self._set_note("")
        try:
            runner.start(prog, start_segment=start_seg, lo_c=self._lo, hi_c=self._hi, device=self._dev)
        except ProgramError as exc:
            QtWidgets.QMessageBox.warning(self, "Temperature program", str(exc))
            return
        self.runner = runner
        self._last_state = "running"
        self._set_running_ui(True)
        if not state.get("running") and choice == "program":
            self.ctx.status_message.emit(f"{sp.name} is not running - the program sets its setpoint only; start the chamber in Device Control")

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
        """Stop the program; the chamber stays as it is."""
        if self._locked():
            self.runner.stop(join=False)

    def _set_running_ui(self, running: bool) -> None:
        for w in (self.text, self.table, self.b_add, self.b_dup, self.b_del, self.b_up, self.b_down, self.repeat, self.end,
                  self.start_at, self.combo, self.programs_btn, self.wait_temp, self.tol, self.max_wait):
            w.setEnabled(not running)
        if not running:
            on = self.program.settle_tol_c > 0
            self.tol.setEnabled(on)
            self.max_wait.setEnabled(on)
        self._update_buttons()
        self.playhead.setVisible(running)
        if not running:
            self.item.done_x = 0.0
            self.item.update()

    # --------------------------------------------------------------- live trace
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

    def _clear_trace(self) -> None:
        self._trace_x, self._trace_y, self._trace_t = [], [], -1
        self._sp_events = []
        self.live_line.setData([], [])
        self.sp_marks.setData([], [])

    def _actual_series(self) -> Optional[Tuple[int, float]]:
        """(time stamp, °C) of the chamber's newest recorded actual temperature."""
        ser = self.ctx.live.series.get(self.source_id) if self.source_id else None
        last = ser.latest() if ser is not None else None
        if last is None:
            return None
        names = [c.name for c in ser.channels]
        v = float(last[1][names.index("T")]) if "T" in names else math.nan
        return (last[0], v) if math.isfinite(v) else None

    def _update_trace(self, elapsed: float) -> None:
        """Add the newest actual temperature at the program position it was read, redraw the setpoint markers of this cycle."""
        x_now = self._x_of_elapsed(elapsed)
        got = self._actual_series()
        if got is not None and got[0] > self._trace_t:
            self._trace_t = got[0]
            if self._trace_x and x_now < self._trace_x[-1] - 1e-9:          # a new cycle starts the line again
                self._trace_x, self._trace_y = [], []
            self._trace_x.append(x_now)
            self._trace_y.append(got[1])
            del self._trace_x[:-TRACE_POINTS], self._trace_y[:-TRACE_POINTS]
            self.live_line.setData(self._trace_x, self._trace_y)
        prog = self.program
        cyc0 = (elapsed // prog.cycle_s) * prog.cycle_s if prog.repeat != 1 and prog.cycle_s > 0 and elapsed < prog.total_s else 0.0
        pts = [(self._x_of_elapsed(t), c) for t, c in self._sp_events[-TRACE_POINTS:] if t >= cyc0 - 1e-9]
        self.sp_marks.setData([p[0] for p in pts], [p[1] for p in pts])

    # --------------------------------------------------------------- refresh
    def _refresh_chamber_labels(self) -> None:
        sp = self.spec()
        st = self.ctx.manager.instrument_state(sp.id) if sp is not None else {}
        actual, setpoint = st.get("actual"), st.get("setpoint")
        ok = isinstance(actual, (int, float)) and math.isfinite(actual)
        self.actual_lbl.setText(f"{actual:.1f} °C" if ok else "— °C")
        if sp is None or not st:
            text, color = "", ""
        elif st.get("error"):
            text, color = f"ALARM · {st.get('error_text') or 'chamber error'}", theme.ERR
        else:
            text = (f"→ {setpoint:.1f} °C · " if isinstance(setpoint, (int, float)) and math.isfinite(setpoint) else "") \
                + ("running" if st.get("running") else "stopped")
            color = "" if st.get("running") else theme.ORANGE
        self.state_lbl.setText(text)
        self.state_lbl.setStyleSheet(f"color:{color};" if color else "")
        self.state_lbl.setToolTip("The chamber's setpoint and whether it is running (a stopped chamber does not heat or cool)")

    def refresh(self) -> None:
        self._tick += 1
        if self._tick % 3 or not self.isVisible():
            return
        self._refresh_chamber_labels()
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
            self.item.done_x = x if self.program.repeat == 1 else 0.0
            self.item.update()
            self._update_trace(pr["elapsed_s"])
            total = pr["total_s"]
            self.progress.setValue(int(1000 * pr["elapsed_s"] / total) if math.isfinite(total) and total > 0 else 0)
            seg_n = max(1, len(self.program.segments))
            el = round(pr["elapsed_s"])
            self.progress.setToolTip(f"{fmt_duration(el)} / {fmt_duration(total)}" if math.isfinite(total) else f"{fmt_duration(el)} (until stopped)")
            self.run_lbl.setText(f"{'Paused · ' if state == 'paused' else ''}step {pr['segment'] + 1}/{seg_n}"
                                 + (f" · cycle {pr['cycle'] + 1}" + (f"/{self.program.repeat}" if self.program.repeat else "")
                                    if self.program.repeat != 1 else "")
                                 + (f" · {fmt_c(pr['c'])} °C" if pr["c"] is not None else "")
                                 + (f" · {fmt_duration(round(pr['remaining_s']))} left" if math.isfinite(pr["remaining_s"]) else ""))
            if pr["settling"]:
                a = pr["actual"]
                self._set_note(f"settling… waiting for {fmt_c(pr['c'])} °C ±{pr['settle_tol_c']:g}"
                               + (f" (now {a:.1f} °C)" if a is not None else "") + f" · waited {fmt_duration(round(pr['settle_waited_s']))}",
                               theme.ORANGE)
            else:
                self._set_note("")
            self._update_buttons()
        if state != self._last_state and not r.active:
            self._last_state = state
            self._set_running_ui(False)
            self._set_note("")
            if state == "finished":
                self.progress.setValue(1000)
                self._update_trace(pr["elapsed_s"])
                end = self.program.end_action
                self._result = ("Finished" + (f" · {END_LABELS[end].lower()}" if end != "keep" else ""), None)
                self.ctx.status_message.emit("Temperature program finished")
            elif state == "error":
                self._result = ("✗ Stopped", theme.ERR)
                self._set_note(f"✗ {pr['error']}", theme.ERR)
                self.ctx.status_message.emit(f"Temperature program stopped: {pr['error']}")
            else:
                self._result = ("Stopped", None)
            self._idle_hint()
        elif r.active:
            self._last_state = state
            self.run_lbl.setStyleSheet("")

    # --------------------------------------------------------------- config
    def to_config(self) -> Dict:
        cfg = super().to_config()
        cfg.update(source=self.source_id, pinned=self.pinned, program=self.program.to_dict(), scale=self.scale_mode,
                   mark=self.mark.isChecked())
        return cfg

    def apply_config(self, cfg: Dict) -> None:
        super().apply_config(cfg)
        sid = cfg.get("source")
        if sid and self.combo.findData(sid) >= 0:
            self.combo.setCurrentIndex(self.combo.findData(sid))
        self.pinned = bool(cfg.get("pinned", False))
        self.scale_combo.setCurrentIndex(max(0, self.scale_combo.findData(cfg.get("scale", "compressed"))))
        self.mark.setChecked(bool(cfg.get("mark", True)))
        if cfg.get("program"):
            try:
                self.set_program(Program.from_dict(cfg["program"]))
            except (KeyError, ValueError, TypeError):
                pass

    def cleanup(self) -> None:
        super().cleanup()
        if self._locked():
            self.runner.stop(join=False)                # closing the card ends its program (the chamber stays as it is)
        for sig, slot in ((self.ctx.sources_changed, self._fill), (self.ctx.focus_source_changed, self._focus)):
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
