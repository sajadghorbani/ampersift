"""The oscilloscope's waveform view: a 10 x 10 division graticule with the channel traces, the draggable channel offset, trigger
level and trigger position markers, X / Y cursors, an optional persistence layer, decoded-packet labels and the FFT plot.

Screen geometry. The horizontal axis is time in seconds from the trigger point (a frame of ``T`` seconds spans ``-position * T``
to ``(1 - position) * T``; roll mode spans ``-T`` to 0). The vertical axis is measured in screen divisions from the bottom
(0 ... 10): the scope's ADC span ``range_v`` is exactly 10 divisions, so a channel with ``range_v`` volts full screen shows
``range_v / 10`` volts per division and a sample of ``v`` volts is drawn at ``offset * 10 + v / (range_v / 10)`` divisions, where
``offset`` is the screen fraction of the 0 V line. The graticule is therefore square-ish (10 x 10) instead of the mockup's 10 x 8.
Markers are drawn in pixels as children of the view box and re-positioned whenever the view or a value changes.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

import numpy as np
import pyqtgraph as pg
from PyQt6 import QtCore, QtGui, QtWidgets

from ...devices.specs import SCOPE_DIVS_X, SCOPE_DIVS_Y
from .. import theme
from ..axes import _style_axis
from ..exportimg import paint_graphics_layout

Qt = QtCore.Qt

CH_COLORS = {"CH1": "#ffd23f", "CH2": "#22d3ee", "CH3": "#ff6b9d", "CH4": "#7ddf64", "MATH": "#e06cff"}
CHANNEL_NAMES = ("CH1", "CH2", "CH3", "CH4")
TRIG_COLOR = theme.ORANGE
SCREEN_BG = "#050b19"
GRID = "#15294d"
GRID_CENTRE = "#294874"
GRID_TICK = "#3a5b8e"
CURSOR_COLOR = "#dfe8fa"
MARGIN_L, MARGIN_R, MARGIN_T, MARGIN_B = 22, 22, 15, 4        # pixels around the graticule inside the plot (marker room)
LEFT_AXIS_W = 62
FONT_PT = 9
MAX_LABELS = 64                                              # decoded-packet labels drawn at most
PERSIST_W, PERSIST_H = 560, 340                              # resolution of the persistence layer
SI = ((1e9, "G"), (1e6, "M"), (1e3, "k"), (1.0, ""), (1e-3, "m"), (1e-6, "µ"), (1e-9, "n"), (1e-12, "p"))


# ================================================================================================= number formatting
def si_scale(a: float) -> Tuple[float, str]:
    """Scale and prefix that show magnitude ``a`` as a number of one to three integer digits."""
    for scale, pre in SI:
        if a >= scale * (1 - 1e-9):
            return scale, pre
    return SI[-1]


def fmt_si(value: float, unit: str, sig: int = 3) -> str:
    """``value`` with an SI prefix and about ``sig`` significant digits ("1.00 kHz", "200 µs", "-2.10 mV"); NaN -> "—"."""
    if value is None or isinstance(value, float) and math.isnan(value):
        return "—"
    if math.isinf(value):
        return "∞ " + unit if value > 0 else "-∞ " + unit
    if value == 0:
        return f"0 {unit}".strip()
    value = float(f"{value:.{sig - 1}e}")                       # round first: 999.7 is "1.00 k", not "1000"
    scale, pre = si_scale(abs(value))
    x = value / scale
    text = f"{x:.{max(0, sig - 1 - int(math.floor(math.log10(abs(x)))))}f}"
    return f"{text} {pre}{unit}".strip()


def parse_si(text: str, unit: str = "") -> Optional[float]:
    """The number in "1.5 ms", "200u", "3.3" or "10 kHz" (``unit`` is optional); None when it does not parse."""
    t = text.strip().replace(",", ".").replace("µ", "u").replace("μ", "u")
    if unit and t.endswith(unit):
        t = t[:-len(unit)].strip()
    if not t:
        return None
    mult = {"G": 1e9, "M": 1e6, "k": 1e3, "K": 1e3, "m": 1e-3, "u": 1e-6, "n": 1e-9, "p": 1e-12}
    f = 1.0
    if t[-1] in mult and not t[-1].isdigit():
        f = mult[t[-1]]
        t = t[:-1].strip()
    try:
        return float(t) * f
    except ValueError:
        return None


def axis_strings(values, spacing: float, unit: str) -> List[str]:
    """Tick labels that share one prefix chosen from the tick spacing ("-400 µs", "0 µs", "200 µs")."""
    sp = abs(spacing) if spacing and math.isfinite(spacing) else 0.0
    top = max([abs(v) for v in values] + [sp])
    scale, pre = si_scale(top if top > 0 else 1.0)
    m = f"{sp / scale:.3g}"
    dec = min(6, len(m.split(".")[1])) if "." in m and "e" not in m else 0
    out = []
    for v in values:
        x = v / scale
        out.append(f"{0.0:.{dec}f} {pre}{unit}" if abs(x) < 10 ** -(dec + 1) else f"{x:.{dec}f} {pre}{unit}")
    return out


# ================================================================================================= display model
@dataclass
class TraceMap:
    """How one trace sits on the screen: colour, ``offset_div`` (the 0 V line, in divisions from the bottom), volts per division."""
    color: str
    offset_div: float
    vdiv: float
    label: str = ""

    def to_div(self, volts):
        return self.offset_div + np.asarray(volts, dtype=np.float64) / self.vdiv

    def to_volts(self, div: float) -> float:
        return (div - self.offset_div) * self.vdiv


class ScopeViewBox(pg.ViewBox):
    """No mouse panning or zooming; the wheel turns the timebase (the selected channel's scale with Ctrl)."""
    wheel_turned = QtCore.pyqtSignal(int, bool)

    def __init__(self) -> None:
        super().__init__(enableMenu=False)
        self.setMouseEnabled(False, False)
        self.disableAutoRange()
        self._acc = 0

    def wheelEvent(self, ev, axis=None):
        self._acc += ev.delta()
        steps = int(self._acc / 120)
        if steps:
            self._acc -= steps * 120
            self.wheel_turned.emit(steps, bool(ev.modifiers() & Qt.KeyboardModifier.ControlModifier))
        ev.accept()

    def mouseDragEvent(self, ev, axis=None):
        ev.ignore()


class TimeAxis(pg.AxisItem):
    """Bottom axis with explicit ticks on the division lines."""

    def __init__(self) -> None:
        super().__init__("bottom")
        _style_axis(self)
        self.setHeight(24)

    def set_divisions(self, x0: float, x1: float) -> None:
        dx = (x1 - x0) / SCOPE_DIVS_X
        vals = [x0 + i * dx for i in range(SCOPE_DIVS_X + 1)]
        # a division line that is the trigger point (0) reads exactly 0
        vals = [0.0 if abs(v) < dx * 1e-6 else v for v in vals]
        txt = axis_strings(vals, dx, "s")
        step = 1 if self.width() <= 0 or self.width() / (SCOPE_DIVS_X + 1) > 62 else 2
        self.setTicks([[(v, t if i % step == 0 else "") for i, (v, t) in enumerate(zip(vals, txt))]])


class VoltAxis(pg.AxisItem):
    """Left axis: the volt value of every division line of the selected channel."""

    def __init__(self) -> None:
        super().__init__("left")
        _style_axis(self)
        self.setWidth(LEFT_AXIS_W)
        self._key = None

    def set_channel(self, tmap: Optional[TraceMap], height_px: float) -> None:
        key = (None if tmap is None else (tmap.offset_div, tmap.vdiv, tmap.color), int(height_px // 20))
        if key == self._key:
            return
        self._key = key
        if tmap is None:
            self.setTicks([[]])
            return
        every = 1 if height_px / SCOPE_DIVS_Y >= 20 else 2
        divs = list(range(SCOPE_DIVS_Y + 1))
        vals = [tmap.to_volts(d) for d in divs]
        txt = axis_strings(vals, tmap.vdiv, "V")
        self.setTicks([[(d, t if d % every == 0 else "") for d, t in zip(divs, txt)]])
        self.setTextPen(pg.mkPen(tmap.color))


class FreqAxis(pg.AxisItem):
    def __init__(self, unit: str = "Hz", orientation: str = "bottom") -> None:
        super().__init__(orientation)
        self.unit = unit
        _style_axis(self)

    def tickStrings(self, values, scale, spacing):
        return axis_strings(values, spacing, self.unit)


# ================================================================================================= graticule
class Graticule(pg.GraphicsObject):
    """The screen: dark background, 10 x 10 division lines (``nx`` x ``ny``), brighter centre axes with five minor ticks per division, a border. The scope's view
    counts y in divisions (0 .. ``ny``); another plot - the eye diagram - gives its own y range with ``set_extent(x0, x1, y0, y1)`` and its own number of divisions."""

    def __init__(self, nx: int = SCOPE_DIVS_X, ny: int = SCOPE_DIVS_Y) -> None:
        super().__init__()
        self.nx, self.ny = int(nx), int(ny)
        self.x0, self.x1 = -5e-3, 5e-3
        self.y0, self.y1 = 0.0, float(self.ny)
        self.setZValue(-20)

    def set_extent(self, x0: float, x1: float, y0: Optional[float] = None, y1: Optional[float] = None) -> None:
        y0 = self.y0 if y0 is None else float(y0)
        y1 = self.y1 if y1 is None else float(y1)
        if (x0, x1, y0, y1) != (self.x0, self.x1, self.y0, self.y1):
            self.prepareGeometryChange()
            self.x0, self.x1, self.y0, self.y1 = x0, x1, y0, y1
            self.update()

    def boundingRect(self) -> QtCore.QRectF:
        return QtCore.QRectF(self.x0, self.y0, self.x1 - self.x0, self.y1 - self.y0)

    @staticmethod
    def _pen(color: str, width: float = 1.0) -> QtGui.QPen:
        pen = QtGui.QPen(QtGui.QColor(color), width)
        pen.setCosmetic(True)
        return pen

    def paint(self, p: QtGui.QPainter, *_a) -> None:
        x0, x1, y0, y1, nx, ny = self.x0, self.x1, self.y0, self.y1, self.nx, self.ny
        p.fillRect(self.boundingRect(), QtGui.QColor(SCREEN_BG))
        dx, dy = (x1 - x0) / nx, (y1 - y0) / ny
        p.setPen(self._pen(GRID))
        p.drawLines([QtCore.QLineF(x0 + i * dx, y0, x0 + i * dx, y1) for i in range(1, nx) if i != nx // 2]
                    + [QtCore.QLineF(x0, y0 + j * dy, x1, y0 + j * dy) for j in range(1, ny) if j != ny // 2])
        p.setPen(self._pen(GRID_CENTRE))
        xc, yc = x0 + nx // 2 * dx, y0 + ny // 2 * dy
        p.drawLines([QtCore.QLineF(xc, y0, xc, y1), QtCore.QLineF(x0, yc, x1, yc)])
        pw, ph = self.pixelWidth(), self.pixelHeight()
        p.setPen(self._pen(GRID_TICK))
        p.drawLines([QtCore.QLineF(x0 + k * dx / 5, yc - 3 * ph, x0 + k * dx / 5, yc + 3 * ph) for k in range(nx * 5 + 1)]
                    + [QtCore.QLineF(xc - 3 * pw, y0 + k * dy / 5, xc + 3 * pw, y0 + k * dy / 5) for k in range(ny * 5 + 1)])
        p.setPen(self._pen(theme.BORDER_HI))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRect(self.boundingRect())


# ================================================================================================= markers
class MarkerHandle(pg.GraphicsObject):
    """A tag at the edge of the graticule that is dragged along one axis. ``edge`` is "left" (a channel's 0 V line, pointing
    right), "right" (the trigger level, pointing left) or "top" (the trigger position, pointing down). ``value`` is the
    position along the drag axis in view units (y: divisions, x: seconds)."""
    dragged = QtCore.pyqtSignal(float)
    released = QtCore.pyqtSignal()
    activated = QtCore.pyqtSignal()

    def __init__(self, vb: ScopeViewBox, edge: str, text: str, color: str) -> None:
        super().__init__()
        self._vb = vb
        self.edge, self.text, self.color = edge, text, color
        self.value = 0.0
        self.lo, self.hi = -1e18, 1e18
        self.fixed = 0.0                                    # the coordinate on the other axis (the edge of the graticule)
        self.selected = False
        self.setParentItem(vb)
        self.setZValue(60)
        self.setAcceptHoverEvents(True)
        self.setCursor(Qt.CursorShape.SizeVerCursor if edge in ("left", "right") else Qt.CursorShape.SizeHorCursor)
        self._grab = 0.0
        self._font = QtGui.QFont(theme.FONT)
        self._font.setPixelSize(10)
        self._font.setBold(True)

    @property
    def axis(self) -> str:
        return "y" if self.edge in ("left", "right") else "x"

    def set_value(self, v: float) -> None:
        self.value = min(self.hi, max(self.lo, v))
        self.place()

    def place(self) -> None:
        x, y = (self.fixed, self.value) if self.axis == "y" else (self.value, self.fixed)
        pt = self._vb.mapFromView(QtCore.QPointF(x, y))
        self.setPos(pt)

    def boundingRect(self) -> QtCore.QRectF:
        return {"left": QtCore.QRectF(-21, -9, 22, 18), "right": QtCore.QRectF(-1, -9, 22, 18),
                "top": QtCore.QRectF(-9, -13, 18, 14)}[self.edge]

    def paint(self, p: QtGui.QPainter, *_a) -> None:
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        col = QtGui.QColor(self.color)
        path = QtGui.QPainterPath()
        if self.edge == "left":
            path.addRoundedRect(QtCore.QRectF(-19, -7.5, 14, 15), 3, 3)
            path.addPolygon(QtGui.QPolygonF([QtCore.QPointF(-6, -5.5), QtCore.QPointF(-0.5, 0), QtCore.QPointF(-6, 5.5)]))
            text_rect = QtCore.QRectF(-19, -7.5, 14, 15)
        elif self.edge == "right":
            path.addRoundedRect(QtCore.QRectF(5, -7.5, 14, 15), 3, 3)
            path.addPolygon(QtGui.QPolygonF([QtCore.QPointF(6, -5.5), QtCore.QPointF(0.5, 0), QtCore.QPointF(6, 5.5)]))
            text_rect = QtCore.QRectF(5, -7.5, 14, 15)
        else:
            path.addPolygon(QtGui.QPolygonF([QtCore.QPointF(-6.5, -10), QtCore.QPointF(6.5, -10), QtCore.QPointF(0, -0.5)]))
            text_rect = None
        p.setPen(QtGui.QPen(QtGui.QColor("white"), 1.4) if self.selected else Qt.PenStyle.NoPen)
        p.setBrush(col)
        p.drawPath(path.simplified())
        if text_rect is not None and self.text:
            p.setPen(QtGui.QColor("#07101f"))
            p.setFont(self._font)
            p.drawText(text_rect, int(Qt.AlignmentFlag.AlignCenter), self.text)

    def mouseDragEvent(self, ev) -> None:
        if ev.button() != Qt.MouseButton.LeftButton:
            ev.ignore()
            return
        ev.accept()
        pt = self._vb.mapSceneToView(ev.scenePos())
        v = pt.y() if self.axis == "y" else pt.x()
        if ev.isStart():
            self._grab = self.value - v
            self.activated.emit()
        self.set_value(v + self._grab)
        self.dragged.emit(self.value)
        if ev.isFinish():
            self.released.emit()

    def mouseClickEvent(self, ev) -> None:
        if ev.button() == Qt.MouseButton.LeftButton:
            ev.accept()
            self.activated.emit()


# ================================================================================================= persistence
class Persistence:
    """A phosphor-like layer: every frame adds its trace to a decaying intensity image per channel (vectorised, no per-point
    Python)."""

    def __init__(self) -> None:
        self.acc: Dict[str, np.ndarray] = {}
        self.t_last = time.monotonic()
        self.key = None

    def clear(self) -> None:
        self.acc.clear()

    def add(self, name: str, t: np.ndarray, y_div: np.ndarray, x0: float, x1: float, tau: Optional[float], dt: float) -> None:
        w, h = PERSIST_W, PERSIST_H
        acc = self.acc.get(name)
        if acc is None:
            acc = self.acc[name] = np.zeros((h, w), np.float32)
        if tau:
            acc *= math.exp(-dt / tau)
        n = len(t)
        if n < 2 or x1 <= x0:
            return
        with np.errstate(invalid="ignore"):
            col = np.floor((t - x0) / (x1 - x0) * w).astype(np.int64)
            row = np.floor(y_div / SCOPE_DIVS_Y * h)
        ok = np.isfinite(row)
        row = np.where(ok, row, 0).astype(np.int64)
        a, b = row[:-1], row[1:]
        keep = ok[:-1] & ok[1:] & (col[:-1] >= 0) & (col[:-1] < w) & ~((a >= h) & (b >= h)) & ~((a < 0) & (b < 0))
        if not keep.any():
            return
        c = col[:-1][keep]
        lo = np.clip(np.minimum(a, b)[keep], 0, h - 1)
        hi = np.clip(np.maximum(a, b)[keep], 0, h - 1)
        diff = np.zeros((h + 1, w), np.int32)
        np.add.at(diff, (lo, c), 1)
        np.add.at(diff, (hi + 1, c), -1)
        hit = np.cumsum(diff, axis=0)[:h] > 0
        np.minimum(acc + 0.55 * hit, 1.0, out=acc)

    def rgba(self, colors: Dict[str, str]) -> Optional[np.ndarray]:
        if not self.acc:
            return None
        h, w = PERSIST_H, PERSIST_W
        rgb = np.zeros((h, w, 3), np.float32)
        alpha_keep = np.ones((h, w), np.float32)
        wsum = np.zeros((h, w), np.float32)
        for name, acc in self.acc.items():
            c = QtGui.QColor(colors.get(name, "#ffffff"))
            a = np.power(acc, 0.75) * 0.62
            rgb += a[..., None] * np.array([c.red(), c.green(), c.blue()], np.float32)
            wsum += a
            alpha_keep *= 1.0 - a
        out = np.empty((h, w, 4), np.uint8)
        out[..., :3] = (rgb / np.maximum(wsum, 1e-6)[..., None]).astype(np.uint8)
        out[..., 3] = ((1.0 - alpha_keep) * 255).astype(np.uint8)
        return out


# ================================================================================================= the view
class ScopeView(QtWidgets.QWidget):
    """Time plot above an optional FFT plot. All values the user drags are reported through signals; the panel decides what to
    send to the scope."""
    offset_changed = QtCore.pyqtSignal(str, float)            # channel ("CH1" / "CH2" / "MATH"), 0 V position as a screen fraction
    offset_released = QtCore.pyqtSignal(str)
    level_changed = QtCore.pyqtSignal(float)                  # trigger level in volts of the trigger source
    position_changed = QtCore.pyqtSignal(float)               # trigger position 0 ... 1
    trigger_released = QtCore.pyqtSignal()
    cursors_changed = QtCore.pyqtSignal()
    channel_clicked = QtCore.pyqtSignal(str)
    wheel_turned = QtCore.pyqtSignal(int, bool)

    def __init__(self) -> None:
        super().__init__()
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        self.split = QtWidgets.QSplitter(Qt.Orientation.Vertical)
        self.split.setChildrenCollapsible(False)
        lay.addWidget(self.split)

        # ---- the time plot
        self.vb = ScopeViewBox()
        self.axis_x = TimeAxis()
        self.axis_y = VoltAxis()
        self.plot = pg.PlotWidget(viewBox=self.vb, axisItems={"bottom": self.axis_x, "left": self.axis_y})
        self.plot.setBackground(theme.PANEL)
        self.plot.setMinimumHeight(110)
        self.plot.hideButtons()
        self.plot.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.plot.getPlotItem().setMenuEnabled(False)
        self.plot.getPlotItem().layout.setContentsMargins(0, 0, 4, 0)
        self.vb.wheel_turned.connect(self.wheel_turned)
        self.vb.sigResized.connect(self._on_resized)
        self.split.addWidget(self.plot)

        self.grid = Graticule()
        self.plot.addItem(self.grid, ignoreBounds=True)
        self.persist = Persistence()
        self.persist_image = pg.ImageItem()
        self.persist_image.setZValue(-10)
        self.persist_image.setVisible(False)
        self.plot.addItem(self.persist_image, ignoreBounds=True)
        self.curves: Dict[str, pg.PlotCurveItem] = {}
        for z, name in ((12, "CH1"), (11, "CH2"), (10.5, "CH3"), (10.2, "CH4"), (13, "MATH")):
            c = pg.PlotCurveItem(pen=pg.mkPen(CH_COLORS[name], width=1.6), connect="all", skipFiniteCheck=False)
            c.setZValue(z)
            c.setVisible(False)
            self.plot.addItem(c, ignoreBounds=True)
            self.curves[name] = c

        # trigger guide lines (the handles are the draggable parts)
        self.trig_h = pg.InfiniteLine(angle=0, movable=False, pen=pg.mkPen(QtGui.QColor(TRIG_COLOR), width=1,
                                                                            style=Qt.PenStyle.DashLine))
        self.trig_v = pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen(QtGui.QColor(34, 211, 238, 150), width=1,
                                                                            style=Qt.PenStyle.DotLine))
        for ln in (self.trig_h, self.trig_v):
            ln.setZValue(5)
            self.plot.addItem(ln, ignoreBounds=True)
            ln.setVisible(False)
        self.trig_h.pen.setColor(QtGui.QColor(245, 165, 36, 120))

        # cursors
        self.cursor_lines: Dict[str, pg.InfiniteLine] = {}
        for name, angle in (("x1", 90), ("x2", 90), ("y1", 0), ("y2", 0)):
            ln = pg.InfiniteLine(angle=angle, movable=True, pen=pg.mkPen(QtGui.QColor(CURSOR_COLOR), width=1.2,
                                                                         style=Qt.PenStyle.DashLine),
                                 hoverPen=pg.mkPen("#ffffff", width=2.2), label=name.upper(),
                                 labelOpts={"position": 0.035 if angle == 90 else 0.07, "color": CURSOR_COLOR, "movable": False,
                                            "anchors": [(0.5, 1.0), (0.5, 1.0)] if angle == 90 else [(0.0, 1.0), (0.0, 1.0)]})
            ln.setZValue(30)
            ln.setVisible(False)
            ln.label.setFont(self._font())
            ln.sigPositionChanged.connect(lambda _l, n=name: self._cursor_moved(n))
            ln.sigClicked.connect(lambda _l, _e, n=name: self._activate(n))
            ln.sigDragged.connect(lambda _l, n=name: self._activate(n))
            self.plot.addItem(ln, ignoreBounds=True)
            self.cursor_lines[name] = ln

        # marker handles
        self.handles: Dict[str, MarkerHandle] = {}
        for ch in (*CHANNEL_NAMES, "MATH"):
            h = MarkerHandle(self.vb, "left", {"CH1": "1", "CH2": "2", "CH3": "3", "CH4": "4", "MATH": "M"}[ch], CH_COLORS[ch])
            h.lo, h.hi = 0.0, float(SCOPE_DIVS_Y)
            h.dragged.connect(lambda v, c=ch: self._offset_dragged(c, v))
            h.released.connect(lambda c=ch: self.offset_released.emit(c))
            h.activated.connect(lambda c=ch: self._channel_activated(c))
            h.setVisible(False)
            self.handles[ch] = h
        self.level_handle = MarkerHandle(self.vb, "right", "T", TRIG_COLOR)
        self.level_handle.lo, self.level_handle.hi = 0.0, float(SCOPE_DIVS_Y)
        self.level_handle.dragged.connect(self._level_dragged)
        self.level_handle.released.connect(self.trigger_released)
        self.level_handle.activated.connect(lambda: self._activate("level"))
        self.pos_handle = MarkerHandle(self.vb, "top", "", TRIG_COLOR)
        self.pos_handle.dragged.connect(self._position_dragged)
        self.pos_handle.released.connect(self.trigger_released)
        self.pos_handle.activated.connect(lambda: self._activate("position"))
        for h in (self.level_handle, self.pos_handle):
            h.setVisible(False)

        # texts: clipped / message overlay, decoded packets
        self.hud = pg.TextItem(anchor=(0, 0))
        self.hud.setFont(self._font())
        self.hud.setParentItem(self.vb)
        self.hud.setPos(MARGIN_L + 10, MARGIN_T + 6)
        self.hud.setZValue(70)
        self.message = pg.TextItem(anchor=(0.5, 0.5), color=theme.TEXT_DIM)
        self.message.setFont(self._font(10))
        self.message.setParentItem(self.vb)
        self.message.setZValue(70)
        self.decode_lines = pg.PlotCurveItem(pen=pg.mkPen("#ffffff", width=1.2), connect="pairs")
        self.decode_lines.setZValue(40)
        self.plot.addItem(self.decode_lines, ignoreBounds=True)
        self.decode_texts: List[pg.TextItem] = []

        # ---- the FFT plot
        self.fft_axis_x = FreqAxis("Hz", "bottom")
        self.fft_axis_y = pg.AxisItem("left")
        _style_axis(self.fft_axis_y)
        self.fft_axis_y.setWidth(LEFT_AXIS_W)
        self.fft_plot = pg.PlotWidget(axisItems={"bottom": self.fft_axis_x, "left": self.fft_axis_y})
        self.fft_plot.setBackground(theme.PANEL)
        self.fft_plot.setMinimumHeight(80)
        self.fft_plot.hideButtons()
        self.fft_plot.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.fft_plot.setMouseEnabled(False, False)
        self.fft_plot.getPlotItem().setMenuEnabled(False)
        self.fft_plot.getPlotItem().layout.setContentsMargins(0, 0, 4, 0)
        self.fft_plot.showGrid(x=True, y=True, alpha=0.14)
        self.fft_curve = pg.PlotCurveItem(pen=pg.mkPen(CH_COLORS["MATH"], width=1.3))
        self.fft_plot.addItem(self.fft_curve)
        self.fft_peaks = pg.ScatterPlotItem(size=7, symbol="t1", pen=pg.mkPen(None), brush=pg.mkBrush("#ffffff"))
        self.fft_plot.addItem(self.fft_peaks)
        self.fft_text = pg.TextItem(anchor=(1, 0), color=theme.TEXT)
        self.fft_text.setFont(self._font())
        self.fft_text.setParentItem(self.fft_plot.getPlotItem().vb)
        self.fft_text.setZValue(50)
        self.fft_plot.setVisible(False)
        self.fft_plot.getPlotItem().vb.sigResized.connect(self._place_fft_text)
        self.split.addWidget(self.fft_plot)

        # ---- state
        self.maps: Dict[str, TraceMap] = {}
        self.selected = "CH1"
        self.x0, self.x1 = -5e-3, 5e-3
        self.roll = False
        self.trigger_source = "CH1"
        self.trigger_visible = True
        self.traces: Dict[str, Tuple[np.ndarray, np.ndarray]] = {}
        self.clipped: Dict[str, bool] = {}
        self.persist_s: Optional[float] = 0.0                  # 0 = off, None = infinite
        self.active = ""
        self.fft_span = 1.0
        self._map_sig: tuple = ()
        self._level_volts: Optional[float] = None
        self._position = 0.5

    @staticmethod
    def _font(pt: float = FONT_PT) -> QtGui.QFont:
        f = QtGui.QFont(theme.FONT)
        f.setPointSizeF(pt)
        return f

    # ------------------------------------------------------------------ geometry
    def _on_resized(self, *_a) -> None:
        self._apply_range()

    def _apply_range(self) -> None:
        """View range = the graticule plus room (in pixels) for the markers around it."""
        w, h = max(1.0, self.vb.width()), max(1.0, self.vb.height())
        gw, gh = max(20.0, w - MARGIN_L - MARGIN_R), max(20.0, h - MARGIN_T - MARGIN_B)
        sx = (self.x1 - self.x0) / gw
        sy = SCOPE_DIVS_Y / gh
        self.vb.setRange(xRange=(self.x0 - MARGIN_L * sx, self.x1 + MARGIN_R * sx),
                         yRange=(-MARGIN_B * sy, SCOPE_DIVS_Y + MARGIN_T * sy), padding=0, update=True, disableAutoRange=True)
        self._retick()
        self._place_handles()

    def _retick(self) -> None:
        self.axis_x.set_divisions(self.x0, self.x1)
        self.axis_y.set_channel(self.maps.get(self.selected), self.vb.height())

    def set_extent(self, x0: float, x1: float, roll: bool) -> None:
        """The time span of the graticule (seconds from the trigger point)."""
        if (x0, x1, roll) != (self.x0, self.x1, self.roll):
            self.x0, self.x1, self.roll = x0, x1, roll
            self.clear_persistence()
            self.grid.set_extent(x0, x1)
            for h in (self.handles.values()):
                h.fixed = x0
            self.level_handle.fixed = x1
            self.pos_handle.fixed = SCOPE_DIVS_Y
            self._apply_range()
            self._update_trigger_lines()

    def _place_handles(self) -> None:
        for h in (*self.handles.values(), self.level_handle, self.pos_handle):
            h.place()
        self.message.setPos(self.vb.width() / 2, self.vb.height() / 2)

    # ------------------------------------------------------------------ channels
    def set_maps(self, maps: Dict[str, TraceMap], selected: str) -> None:
        """The screen mapping of every channel that is on (CH1, CH2, MATH); the selected one owns the volt axis."""
        self.maps, self.selected = maps, selected if selected in maps else (next(iter(maps)) if maps else "CH1")
        sig = tuple((n, round(m.offset_div, 6), m.vdiv) for n, m in maps.items() if n != "MATH")
        if sig != self._map_sig:                                  # the persistence image is in screen coordinates
            self._map_sig = sig
            self.clear_persistence()
        for name, h in self.handles.items():
            m = maps.get(name)
            h.setVisible(m is not None)
            if m is not None:
                h.color = m.color
                h.fixed = self.x0
                h.selected = name == self.selected
                h.set_value(m.offset_div)
                h.update()
        for name, c in self.curves.items():
            m = maps.get(name)
            c.setVisible(m is not None and name in self.traces)
            if m is not None:
                c.setPen(pg.mkPen(m.color, width=1.6))
        self._retick()
        self._redraw()
        self._update_trigger_lines()

    def set_trigger(self, source: str, level_volts: Optional[float], position: float, visible: bool) -> None:
        """Trigger marker positions: ``level_volts`` on the source channel (None: EXT, no level marker), ``position`` 0 ... 1."""
        self.trigger_source = source
        self.trigger_visible = visible
        self._level_volts = level_volts
        self._position = position
        self._update_trigger_lines()

    def _update_trigger_lines(self) -> None:
        vis = self.trigger_visible and not self.roll
        m = self.maps.get(self.trigger_source)
        level, pos = self._level_volts, self._position
        show_level = vis and m is not None and level is not None
        self.level_handle.setVisible(show_level)
        self.trig_h.setVisible(show_level)
        if show_level:
            d = float(m.to_div(level))
            self.level_handle.fixed = self.x1
            self.level_handle.set_value(d)
            self.trig_h.setPos(d)
        self.pos_handle.setVisible(vis)
        self.trig_v.setVisible(vis)
        if vis:
            x = self.x0 + pos * (self.x1 - self.x0)
            self.pos_handle.lo, self.pos_handle.hi = self.x0, self.x1
            self.pos_handle.set_value(x)
            self.trig_v.setPos(x)

    # ------------------------------------------------------------------ marker callbacks
    def _activate(self, name: str) -> None:
        self.active = name
        for key, h in (("level", self.level_handle), ("position", self.pos_handle)):
            h.selected = name == key
            h.update()
        self.setFocus()

    def _channel_activated(self, ch: str) -> None:
        self._activate("offset:" + ch)
        if ch != "MATH":
            self.channel_clicked.emit(ch)

    def _offset_dragged(self, ch: str, div: float) -> None:
        m = self.maps.get(ch)
        if m is None:
            return
        m.offset_div = div
        self._redraw()
        self._retick() if ch == self.selected else None
        self._update_trigger_lines()
        self.offset_changed.emit(ch, div / SCOPE_DIVS_Y)

    def _level_dragged(self, div: float) -> None:
        m = self.maps.get(self.trigger_source)
        if m is None:
            return
        volts = m.to_volts(div)
        self._level_volts = volts
        self.trig_h.setPos(div)
        self.level_changed.emit(volts)

    def _position_dragged(self, x: float) -> None:
        span = self.x1 - self.x0
        pos = min(1.0, max(0.0, (x - self.x0) / span)) if span > 0 else 0.5
        self._position = pos
        self.trig_v.setPos(x)
        self.position_changed.emit(pos)

    # ------------------------------------------------------------------ cursors
    def show_cursors(self, x_on: bool, y_on: bool) -> None:
        for n, ln in self.cursor_lines.items():
            ln.setVisible(x_on if n[0] == "x" else y_on)

    def set_cursor_bounds(self) -> None:
        for n, ln in self.cursor_lines.items():
            ln.setBounds((self.x0, self.x1) if n[0] == "x" else (0.0, float(SCOPE_DIVS_Y)))

    def cursor_value(self, name: str) -> float:
        return float(self.cursor_lines[name].value())

    def set_cursor(self, name: str, value: float, silent: bool = True) -> None:
        ln = self.cursor_lines[name]
        if silent:
            ln.blockSignals(True)
        ln.setValue(value)
        if silent:
            ln.blockSignals(False)

    def _cursor_moved(self, name: str) -> None:
        self.cursors_changed.emit()

    # ------------------------------------------------------------------ traces
    def set_traces(self, traces: Dict[str, Tuple[np.ndarray, np.ndarray]], clipped: Optional[Dict[str, bool]] = None) -> None:
        """New data: ``{name: (t_seconds, volts)}``; persistence collects them."""
        self.traces = traces
        self.clipped = clipped or {}
        now = time.monotonic()
        dt, self.persist.t_last = now - self.persist.t_last, now
        if self.persist_s != 0.0 and not self.roll:
            for name, (t, v) in traces.items():
                m = self.maps.get(name)
                if m is not None and name != "MATH":
                    self.persist.add(name, t, m.to_div(v), self.x0, self.x1, self.persist_s, dt)
            rgba = self.persist.rgba({n: m.color for n, m in self.maps.items()})
            if rgba is not None:
                self.persist_image.setImage(rgba, axisOrder="row-major", autoLevels=False)
                self.persist_image.setRect(QtCore.QRectF(self.x0, 0, self.x1 - self.x0, SCOPE_DIVS_Y))
                self.persist_image.setVisible(True)
        else:
            self.persist_image.setVisible(False)
        self._redraw()
        self._update_hud()

    def set_persistence(self, seconds: Optional[float]) -> None:
        if seconds != self.persist_s:
            self.persist_s = seconds
            self.persist.clear()
            self.persist_image.setVisible(False)

    def clear_persistence(self) -> None:
        self.persist.clear()
        self.persist_image.setVisible(False)

    def _redraw(self) -> None:
        for name, c in self.curves.items():
            m, tr = self.maps.get(name), self.traces.get(name)
            if m is None or tr is None:
                c.setVisible(False)
                continue
            t, v = tr
            c.setData(t, m.to_div(v))
            c.setVisible(True)

    def _update_hud(self) -> None:
        bad = [f'<span style="color:{CH_COLORS.get(n, "#fff")}">{n} clipped</span>' for n, on in self.clipped.items() if on]
        self.hud.setHtml('<div style="background:rgba(5,11,25,170); padding:2px 5px;">' + " &nbsp; ".join(bad) + "</div>"
                         if bad else "")
        self.hud.setVisible(bool(bad))

    def set_message(self, text: str) -> None:
        self.message.setText(text)
        self.message.setVisible(bool(text))
        self.message.setPos(self.vb.width() / 2, self.vb.height() / 2)

    # ------------------------------------------------------------------ decoded packets
    def set_decoded(self, items: List[Tuple[float, float, str, str]], channel: str) -> None:
        """Brackets with a label over the trace: ``(t0, t1, text, colour)`` per packet."""
        m = self.maps.get(channel)
        if not items or m is None or channel not in self.traces:
            self.decode_lines.setData([], [])
            for t in self.decode_texts:
                t.setVisible(False)
            return
        v = self.traces[channel][1]
        top = float(m.to_div(np.nanmax(v))) if len(v) else 5.0
        y = min(SCOPE_DIVS_Y - 0.55, max(0.6, top + 0.5))
        shown = items[:MAX_LABELS * 8]
        xs, ys = [], []
        for t0, t1, _txt, _col in shown:
            xs += [t0, t1]
            ys += [y, y]
        self.decode_lines.setData(np.array(xs), np.array(ys))
        px = self.vb.width() / max(1e-12, (self.x1 - self.x0))               # pixels per second (approximately)
        k = 0
        for t0, t1, txt, col in shown:
            if (t1 - t0) * px < 7 * max(1, len(txt)) * 0.6 or k >= MAX_LABELS:
                continue
            if k >= len(self.decode_texts):
                ti = pg.TextItem(anchor=(0.5, 1.0))
                ti.setFont(self._font())
                ti.setZValue(45)
                self.plot.addItem(ti, ignoreBounds=True)
                self.decode_texts.append(ti)
            ti = self.decode_texts[k]
            ti.setHtml(f'<span style="color:{col}; background:rgba(5,11,25,150)">{txt}</span>')
            ti.setPos((t0 + t1) / 2, y)
            ti.setVisible(True)
            k += 1
        for ti in self.decode_texts[k:]:
            ti.setVisible(False)

    # ------------------------------------------------------------------ FFT
    def set_fft_visible(self, on: bool) -> None:
        self.fft_plot.setVisible(on)
        if on:
            self.split.setSizes([max(200, int(self.height() * 0.64)), max(100, int(self.height() * 0.36))])

    def set_fft(self, freqs: np.ndarray, mags: np.ndarray, unit: str, peaks: List[dict], label: str) -> None:
        db = unit == "dBV"
        self.fft_axis_y.setLabel(unit, **{"color": theme.TEXT_DIM})
        if not len(freqs):
            self.fft_curve.setData([], [])
            return
        self.fft_curve.setData(freqs, mags)
        fmax = float(freqs[-1]) * self.fft_span
        self.fft_plot.setXRange(0.0, fmax, padding=0)
        peak_v = float(np.nanmax(mags)) if len(mags) else 0.0
        if db:
            top = math.ceil((peak_v + 6) / 10.0) * 10.0
            self.fft_plot.setYRange(top - 100.0, top, padding=0)
        else:
            self.fft_plot.setYRange(0.0, max(1e-6, peak_v * 1.15), padding=0)
        shown = [p for p in peaks if p["freq"] <= fmax]
        self.fft_peaks.setData([p["freq"] for p in shown], [p["value"] for p in shown])
        lines = [f"{label}  {unit}"] + [f"{fmt_si(p['freq'], 'Hz')}   {p['value']:.1f} dBV" if db else
                                         f"{fmt_si(p['freq'], 'Hz')}   {fmt_si(p['value'], 'V')}" for p in shown[:3]]
        self.fft_text.setHtml('<div style="background:rgba(14,26,49,190); padding:2px 6px;">' + "<br>".join(lines) + "</div>")
        self._place_fft_text()

    def _place_fft_text(self, *_a) -> None:
        self.fft_text.setPos(self.fft_plot.getPlotItem().vb.width() - 8, 6)

    # ------------------------------------------------------------------ keyboard
    def keyPressEvent(self, ev) -> None:
        step = {Qt.Key.Key_Left: (-1, 0), Qt.Key.Key_Right: (1, 0), Qt.Key.Key_Up: (0, 1), Qt.Key.Key_Down: (0, -1)}.get(ev.key())
        if step is None or not self.active:
            super().keyPressEvent(ev)
            return
        big = 10 if ev.modifiers() & Qt.KeyboardModifier.ShiftModifier else 1
        if self.nudge(step[0] * big, step[1] * big):
            ev.accept()
        else:
            super().keyPressEvent(ev)

    def nudge(self, dx: int, dy: int) -> bool:
        """Move the active cursor / marker by ``dx`` / ``dy`` steps (a step is 1/50 division); True if it moved."""
        a = self.active
        sx = (self.x1 - self.x0) / SCOPE_DIVS_X / 50.0
        sy = 1.0 / 50.0
        if a in self.cursor_lines:
            ln = self.cursor_lines[a]
            if a[0] == "x" and dx:
                ln.setValue(ln.value() + dx * sx)
            elif a[0] == "y" and dy:
                ln.setValue(ln.value() + dy * sy)
            else:
                return False
            return True
        if a == "level" and dy:
            self.level_handle.set_value(self.level_handle.value + dy * sy)
            self._level_dragged(self.level_handle.value)
            self.trigger_released.emit()
            return True
        if a == "position" and dx:
            self.pos_handle.set_value(self.pos_handle.value + dx * sx)
            self._position_dragged(self.pos_handle.value)
            self.trigger_released.emit()
            return True
        if a.startswith("offset:") and dy:
            ch = a.split(":", 1)[1]
            h = self.handles.get(ch)
            if h is None:
                return False
            h.set_value(h.value + dy * sy)
            self._offset_dragged(ch, h.value)
            self.offset_released.emit(ch)
            return True
        return False

    # ------------------------------------------------------------------ image export
    def paint_image(self, p: QtGui.QPainter, scale: float) -> None:
        """Draw the visible plots (the scene, markers included) one under the other at ``scale`` x."""
        for w in (self.plot, self.fft_plot):
            if not w.isVisible():
                continue
            p.save()
            p.translate(w.x() * scale, w.y() * scale)
            paint_graphics_layout(p, w, scale)
            p.restore()
