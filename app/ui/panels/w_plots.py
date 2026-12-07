"""Plot widgets: live line / step / scatter / area plots, a strip chart, a sweeping waveform display, an XY plot, bar and stacked bar
charts, a pie chart, a heatmap and a correlation matrix.

All of them draw the last ``Window`` seconds of the channels chosen in the card's menu. Channels with different units are drawn
*normalised* (each to its own range, 0 to 1) in the plots that overlay them; a plot of one unit keeps real values on an axis that
carries the unit and an SI prefix.
"""
from __future__ import annotations

import math
from typing import List, Tuple

import numpy as np
import pyqtgraph as pg
from PyQt6 import QtCore, QtGui, QtWidgets

from ..axes import _style_axis
from ..channels import ChannelData, list_channels, si_split
from ..chartkit import PlotSelectionMixin, StatRow, format_stats
from ..theme import PANEL, TEXT, TEXT_DIM, qcolor
from .power_chart import ChartViewBox
from .series_chart import SeriesAxis
from .w_base import ChannelPanel, channel_color, dot

Qt = QtCore.Qt
GRID = 220


# ------------------------------------------------------------------------------------------------------------- helpers
class SelectViewBox(ChartViewBox):
    """The view box of a plot that can select a window with Shift+drag (everything else is the plain view box: the wheel zooms both axes)."""

    def wheelEvent(self, ev, axis=None):
        pg.ViewBox.wheelEvent(self, ev, axis)


def new_plot(left_axis: bool = True, unit_bottom: bool = False, selectable: bool = False) -> pg.PlotWidget:
    """A plot in the application's look: no mouse interaction, a grid, a unit axis on the left (and the bottom).
    ``selectable``: Shift+drag selects a window (see ``PlotSelectionMixin``)."""
    axes = {"left": SeriesAxis("left")} if left_axis else {}
    if unit_bottom:
        axes["bottom"] = SeriesAxis("bottom")
    plot = pg.PlotWidget(axisItems=axes, background=PANEL, **({"viewBox": SelectViewBox()} if selectable else {}))
    plot.setMenuEnabled(False)
    plot.setMouseEnabled(False, False)
    plot.hideButtons()
    plot.showGrid(x=True, y=True, alpha=0.12)
    for name in ("left", "bottom"):
        _style_axis(plot.getAxis(name))
    plot.getAxis("left").setWidth(62)
    plot.getAxis("bottom").enableAutoSIPrefix(False)
    plot.setContentsMargins(0, 4, 6, 2)
    return plot


def set_axis_label(plot: pg.PlotWidget, axis: str, text: str) -> None:
    """An axis title in the quiet colour and size of the tick labels."""
    plot.setLabel(axis, text, color="#a9bde0", **{"font-size": "10pt", "font-family": "Segoe UI"})


class LegendBox(QtWidgets.QWidget):
    """The channel names with their colours, as a column at the right of a plot (the look of the mock-up)."""

    def __init__(self) -> None:
        super().__init__()
        self._lay = QtWidgets.QVBoxLayout(self)
        self._lay.setContentsMargins(8, 8, 4, 8)
        self._lay.setSpacing(8)
        self._sig: tuple = ()
        self.setMinimumWidth(64)
        self.setMaximumWidth(200)

    def set_items(self, items: List[Tuple[str, str]]) -> None:
        if tuple(items) == self._sig:
            return
        self._sig = tuple(items)
        while self._lay.count():
            it = self._lay.takeAt(0)
            if it.widget() is not None:
                it.widget().deleteLater()
        for label, color in items:
            row = QtWidgets.QWidget()
            rl = QtWidgets.QHBoxLayout(row)
            rl.setContentsMargins(0, 0, 0, 0)
            rl.setSpacing(7)
            rl.addWidget(dot(color, 9))
            lbl = QtWidgets.QLabel(label)
            lbl.setStyleSheet(f"color:{TEXT}; font-size:12px; background:transparent;")
            rl.addWidget(lbl, 1)
            self._lay.addWidget(row)
        self._lay.addStretch(1)


class YFit:
    """Keeps a plot's Y range steady: it widens at once and narrows only when the data needs much less."""

    def __init__(self) -> None:
        self.lo = self.hi = None

    def reset(self) -> None:
        self.lo = self.hi = None

    def fit(self, plot: pg.PlotWidget, lo: float, hi: float, pad: float = 0.08) -> None:
        if not (math.isfinite(lo) and math.isfinite(hi)):
            return
        if hi <= lo:
            d = abs(hi) * 0.1 or 1.0
            lo, hi = lo - d, hi + d
        span = hi - lo
        lo, hi = lo - span * pad, hi + span * pad
        if self.lo is None or lo < self.lo or hi > self.hi or (hi - lo) < 0.5 * (self.hi - self.lo):
            self.lo, self.hi = lo, hi
            plot.setYRange(lo, hi, padding=0)


def normalise(y: np.ndarray, lo: float, hi: float) -> np.ndarray:
    return (y - lo) / (hi - lo) if hi > lo else np.full_like(y, 0.5)


def finite_range(arrays: List[np.ndarray]) -> Tuple[float, float]:
    vals = [a[np.isfinite(a)] for a in arrays if len(a)]
    vals = [v for v in vals if len(v)]
    if not vals:
        return math.nan, math.nan
    return min(float(v.min()) for v in vals), max(float(v.max()) for v in vals)


def step_xy(t: np.ndarray, y: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """The staircase through readings (each value holds until the next one)."""
    if len(t) < 2:
        return t, y
    return np.repeat(t, 2)[1:], np.repeat(y, 2)[:-1]


def align(chans: List[ChannelData], seconds: float, n: int = GRID) -> Tuple[np.ndarray, List[np.ndarray]]:
    """Every channel on one time grid of ``n`` points over the last ``seconds`` (NaN where a channel has no data)."""
    grid = np.linspace(-seconds, 0.0, n)
    out = []
    for c in chans:
        t, v = c.window(seconds, 4000)
        ok = np.isfinite(v)
        t, v = t[ok], v[ok]
        if len(t) == 0:
            out.append(np.full(n, np.nan))
        elif len(t) == 1:
            out.append(np.where(np.abs(grid - t[0]) < seconds / n * 2, v[0], np.nan))
        else:
            y = np.interp(grid, t, v)
            y[(grid < t[0] - 1e-9) | (grid > t[-1] + 1e-9)] = np.nan
            out.append(y)
    return grid, out


def unit_of(chans: List[ChannelData]) -> str:
    units = {c.unit for c in chans}
    return units.pop() if len(units) == 1 else ""


class PlotHost(QtWidgets.QWidget):
    """A plot with an optional legend column."""

    def __init__(self, plot: QtWidgets.QWidget) -> None:
        super().__init__()
        lay = QtWidgets.QHBoxLayout(self)
        lay.setContentsMargins(6, 4, 4, 4)
        lay.setSpacing(0)
        self.plot = plot
        self.legend = LegendBox()
        lay.addWidget(plot, 1)
        lay.addWidget(self.legend)


class SelectablePlotPanel(PlotSelectionMixin, ChannelPanel):
    """A card of the widget library whose plots show the last seconds: Shift+drag selects a window and its statistics (min, mean, max, σ,
    pk-pk of every channel) appear under the plot. The plots are made with ``new_plot(selectable=True)`` and given to ``attach_selection``."""

    selectable = True
    refresh_div = 4
    stats_throttle = 7                                 # (about once a second at the cards' redraw rate)
    _plot_now = 0.0

    def __init__(self, ctx, panel_id=None) -> None:
        self._sel_abs = None
        self._regions: list = []
        super().__init__(ctx, panel_id)
        if self.selectable:
            self.init_selection_stats()

    def plot_clock(self) -> float:
        return self._plot_now

    def begin_draw(self, chans: List[ChannelData]) -> None:
        """First thing in ``update_view``: the clock the X axis is relative to."""
        self._plot_now = chans[0].now_s() if chans else 0.0

    def end_draw(self) -> None:
        """Last thing in ``update_view``: the selection moves with the data."""
        if self.selectable:
            self.advance_selection(self.window_s)
            self.tick_selection_stats(self._plot_now)

    def selection_stat_rows(self, a: float, b: float) -> List[StatRow]:
        return [(c.label, channel_color(i), format_stats(c.stats_between(a, b), c.unit)) for i, c in enumerate(self._chans)]

    def select_all_plot(self) -> None:
        self._select_drag(-self.window_s, 0.0, True)

    def to_config(self):
        cfg = super().to_config()
        return self.stats_to_config(cfg) if self.selectable else cfg

    def apply_config(self, cfg) -> None:
        super().apply_config(cfg)
        if self.selectable:
            self.stats_from_config(cfg)


# ============================================================================================ live line / step / scatter / area
class LinePlotPanel(SelectablePlotPanel):
    """Channels over the last seconds: a line, a staircase, dots or filled areas (one panel type per look, one class)."""
    panel_type = "w_plot"
    default_title = "Multi-Channel Plot"
    default_count = 4
    default_options = {"style": "line", "normalise": False, "legend": True, "band": True, "stacked": False}
    STYLES = (("line", "Line"), ("step", "Step"), ("scatter", "Scatter"), ("area", "Area"))
    sweep = False

    def build(self) -> QtWidgets.QWidget:
        self.selectable = not self.sweep                       # (a sweeping display wraps time: there is no window to select)
        self.plot = new_plot(selectable=self.selectable)
        if self.selectable:
            self.attach_selection(self.plot.getPlotItem())
        self.axis: SeriesAxis = self.plot.getAxis("left")
        set_axis_label(self.plot, "bottom", "seconds ago" if not self.sweep else "seconds")
        self.host = PlotHost(self.plot)
        self._items: List[dict] = []
        self._sig = None
        self.yfit = YFit()
        self.cursor = pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen("#ffffff", width=1.4))
        self.cursor.setVisible(False)
        self.plot.addItem(self.cursor, ignoreBounds=True)
        return self.host

    # ------------------------------------------------------------------------------------------------- menu
    def fill_extra_menu(self, menu: QtWidgets.QMenu) -> None:
        if not self.sweep:
            sm = menu.addMenu("Style")
            for key, label in self.STYLES:
                a = sm.addAction(label)
                a.setCheckable(True)
                a.setChecked(self.options.get("style") == key)
                a.triggered.connect(lambda _=False, k=key: self.set_option("style", k))
        for key, label in (("normalise", "Normalise channels (each to 0 - 1)"), ("legend", "Legend"), ("band", "Min / max band"),
                           ("stacked", "Stack the areas")):
            if key == "stacked" and self.options.get("style") != "area":
                continue
            a = menu.addAction(label)
            a.setCheckable(True)
            a.setChecked(bool(self.options.get(key)))
            a.toggled.connect(lambda on, k=key: self.set_option(k, bool(on)))

    def options_changed(self) -> None:
        self.yfit.reset()
        super().options_changed()

    def set_window(self, seconds: float) -> None:
        self.yfit.reset()
        super().set_window(seconds)

    # ----------------------------------------------------------------------------------------------- drawing
    def _ensure(self, n: int) -> None:
        sig = (n, self.options.get("style"), bool(self.options.get("band")), bool(self.options.get("stacked")))
        if sig == self._sig:
            return
        self._sig = sig
        for it in self._items:
            for k in ("curve", "scatter", "lo", "hi", "fill"):
                if it.get(k) is not None:
                    self.plot.removeItem(it[k])
        self._items = []
        for _ in range(n):
            it = {"curve": pg.PlotCurveItem(connect="finite"), "scatter": pg.ScatterPlotItem(size=5, pen=pg.mkPen(None)),
                  "lo": pg.PlotCurveItem(), "hi": pg.PlotCurveItem(), "fill": None}
            it["fill"] = pg.FillBetweenItem(it["lo"], it["hi"])
            it["curve"].setZValue(3)
            it["scatter"].setZValue(4)
            it["fill"].setZValue(1)
            for k in ("fill", "lo", "hi", "curve", "scatter"):
                self.plot.addItem(it[k], ignoreBounds=True)
            it["lo"].setVisible(False)
            it["hi"].setVisible(False)
            self._items.append(it)

    def transform(self, c: ChannelData, t: np.ndarray, arrays: List[np.ndarray]) -> Tuple[np.ndarray, List[np.ndarray]]:
        """Hook: where each point goes along X (the waveform display wraps time)."""
        return t, arrays

    def update_view(self, chans: List[ChannelData]) -> None:
        self.begin_draw(chans)
        opt = self.options
        style = "line" if self.sweep else str(opt.get("style", "line"))
        self._ensure(len(chans))
        full = [c.window_full(self.window_s, 500 if style == "scatter" else 1200) for c in chans]
        units = {c.unit for c in chans}
        norm = bool(opt.get("normalise")) or len(units) > 1
        stacked = style == "area" and bool(opt.get("stacked")) and not norm
        self.axis.set_unit("" if norm else (units.pop() if len(units) == 1 else ""))
        if stacked:
            grid, ys = align(chans, self.window_s)
            cum = np.zeros(len(grid))
            tops = []
            for y in ys:
                cum = cum + np.nan_to_num(y, nan=0.0)
                tops.append(cum.copy())
        legend = []
        all_y: List[np.ndarray] = []
        for i, (c, (t, m, lo, hi)) in enumerate(zip(chans, full)):
            it = self._items[i]
            color = channel_color(i)
            legend.append((c.label, color))
            if norm and len(m):
                a, b = finite_range([lo, hi, m])
                m, lo, hi = normalise(m, a, b), normalise(lo, a, b), normalise(hi, a, b)
            if stacked:
                t, m, lo, hi = grid, tops[i], tops[i], tops[i]
            tx, (m, lo, hi) = self.transform(c, t, [m, lo, hi])
            all_y += [m, lo, hi]
            pen = pg.mkPen(color, width=1.8)
            cu, sc = it["curve"], it["scatter"]
            sc.setVisible(style == "scatter")
            cu.setVisible(style != "scatter")
            band = bool(opt.get("band")) and style in ("line", "step", "area") and not stacked and len(m) and bool(np.any(lo != hi))
            it["fill"].setVisible(band)
            it["lo"].setData(tx, lo)
            it["hi"].setData(tx, hi)
            if band:
                it["fill"].setBrush(pg.mkBrush(qcolor(color, 55)))
            if style == "scatter":
                sc.setData(tx, m, brush=pg.mkBrush(color))
                cu.setData([], [])
            else:
                x, y = step_xy(tx, m) if style == "step" else (tx, m)
                cu.setPen(pen)
                if style == "area":
                    cu.setBrush(pg.mkBrush(qcolor(color, 70 if not stacked else 140)))
                    cu.setFillLevel(0.0)
                else:
                    cu.setBrush(pg.mkBrush(None))
                    cu.setFillLevel(None)
                cu.setData(x, y)
                sc.setData([], [])
        if stacked:                                                    # the top curve first so each lower one paints over it
            for i, it in enumerate(self._items):
                it["curve"].setZValue(3 + (len(chans) - i) * 0.1)
        self.host.legend.setVisible(bool(opt.get("legend", True)) and len(chans) > 0)
        self.host.legend.set_items(legend)
        lo_v, hi_v = finite_range(all_y)
        if style == "area" and math.isfinite(lo_v):
            lo_v = min(lo_v, 0.0)
        self.plot.setXRange(-self.window_s if not self.sweep else 0.0, 0.0 if not self.sweep else self.window_s, padding=0)
        self.yfit.fit(self.plot, lo_v, hi_v)
        self.end_draw()


class StepPlotPanel(LinePlotPanel):
    panel_type = "w_step"
    default_title = "Step Plot"
    default_options = {**LinePlotPanel.default_options, "style": "step"}


class ScatterPlotPanel(LinePlotPanel):
    panel_type = "w_scatter"
    default_title = "Scatter Plot"
    default_options = {**LinePlotPanel.default_options, "style": "scatter"}


class AreaChartPanel(LinePlotPanel):
    panel_type = "w_area"
    default_title = "Area Chart"
    default_options = {**LinePlotPanel.default_options, "style": "area", "band": False, "stacked": True}


class WaveformPanel(LinePlotPanel):
    """A sweeping display: the trace is drawn left to right and starts over at the left, the way an oscilloscope or an ECG monitor does."""
    panel_type = "w_waveform"
    default_title = "Waveform Display"
    default_count = 2
    default_window = 5.0
    default_options = {**LinePlotPanel.default_options, "band": False}
    sweep = True

    def transform(self, c: ChannelData, t: np.ndarray, arrays: List[np.ndarray]) -> Tuple[np.ndarray, List[np.ndarray]]:
        if not len(t):
            return t, arrays
        w = self.window_s
        now = c.now_s()
        x = np.mod(now + t, w)
        wrap = np.nonzero(np.diff(x) < 0)[0] + 1
        if len(wrap):
            x = np.insert(x, wrap, np.nan)
            arrays = [np.insert(a, wrap, np.nan) for a in arrays]
        self.cursor.setValue(float(now % w))
        self.cursor.setVisible(True)
        return x, arrays


# ======================================================================================================== strip chart
class StripChartPanel(SelectablePlotPanel):
    """A strip chart: every channel in a lane of its own, all on one time axis, newest at the right."""
    panel_type = "w_strip"
    default_title = "Strip Chart"
    default_count = 3
    default_options = {"band": True}

    def build(self) -> QtWidgets.QWidget:
        self.gl = pg.GraphicsLayoutWidget()
        self.gl.setBackground(PANEL)
        self._lanes: List[dict] = []
        return self.gl

    def fill_extra_menu(self, menu: QtWidgets.QMenu) -> None:
        a = menu.addAction("Min / max band")
        a.setCheckable(True)
        a.setChecked(bool(self.options.get("band", True)))
        a.toggled.connect(lambda on: self.set_option("band", bool(on)))

    def _ensure(self, n: int) -> None:
        if len(self._lanes) == n:
            return
        self.gl.clear()
        self._lanes = []
        self.reset_regions()
        first = None
        for i in range(n):
            axis = SeriesAxis("left")
            lane = self.gl.addPlot(row=i, col=0, axisItems={"left": axis}, viewBox=SelectViewBox())
            self.attach_selection(lane)
            lane.setMenuEnabled(False)
            lane.setMouseEnabled(False, False)
            lane.hideButtons()
            lane.showGrid(x=True, y=True, alpha=0.12)
            _style_axis(lane.getAxis("bottom"))
            lane.getAxis("left").setWidth(62)
            if first is None:
                first = lane
            else:
                lane.setXLink(first)
            lane.getAxis("bottom").setStyle(showValues=(i == n - 1))
            lo, hi = pg.PlotCurveItem(), pg.PlotCurveItem()
            fill = pg.FillBetweenItem(lo, hi)
            curve = pg.PlotCurveItem(connect="finite")
            for it in (fill, lo, hi, curve):
                lane.addItem(it, ignoreBounds=True)
            lo.setVisible(False)
            hi.setVisible(False)
            self._lanes.append({"plot": lane, "axis": axis, "curve": curve, "lo": lo, "hi": hi, "fill": fill, "fit": YFit()})

    def update_view(self, chans: List[ChannelData]) -> None:
        self.begin_draw(chans)
        self._ensure(len(chans))
        for i, (c, lane) in enumerate(zip(chans, self._lanes)):
            t, m, lo, hi = c.window_full(self.window_s, 1200)
            color = channel_color(i)
            lane["axis"].set_unit(c.unit)
            lane["curve"].setPen(pg.mkPen(color, width=1.7))
            lane["curve"].setData(t, m)
            band = bool(self.options.get("band", True)) and len(m) and bool(np.any(lo != hi))
            lane["fill"].setVisible(band)
            lane["lo"].setData(t, lo)
            lane["hi"].setData(t, hi)
            if band:
                lane["fill"].setBrush(pg.mkBrush(qcolor(color, 55)))
            lane["plot"].setTitle(f'<span style="color:{color}; font-size:9pt; font-weight:600">{c.label}</span>')
            lane["plot"].setXRange(-self.window_s, 0.0, padding=0)
            a, b = finite_range([lo, hi, m])
            lane["fit"].fit(lane["plot"], a, b)
        self.end_draw()


# ============================================================================================================== XY plot
class XYPlotPanel(ChannelPanel):
    """One channel against another: a trail of the last seconds that fades with age, the newest point marked."""
    panel_type = "w_xy"
    default_title = "XY Plot"
    default_count = 2
    max_channels = 2
    default_options = {"trail": True, "lines": False}

    def build(self) -> QtWidgets.QWidget:
        self.plot = new_plot(unit_bottom=True)
        self.axis_x: SeriesAxis = self.plot.getAxis("bottom")
        self.axis_y: SeriesAxis = self.plot.getAxis("left")
        self.line = pg.PlotCurveItem(connect="finite", pen=pg.mkPen(qcolor("#2ecc71", 70), width=1.0))
        self.dots = pg.ScatterPlotItem(size=5, pen=pg.mkPen(None))
        self.head = pg.ScatterPlotItem(size=11, pen=pg.mkPen("#ffffff", width=1.5), brush=pg.mkBrush("#2ecc71"))
        for it in (self.line, self.dots, self.head):
            self.plot.addItem(it, ignoreBounds=True)
        self.fit_x, self.fit_y = YFit(), YFit()
        return self.plot

    def fill_extra_menu(self, menu: QtWidgets.QMenu) -> None:
        for key, label in (("trail", "Fade the trail with age"), ("lines", "Join the points with a line")):
            a = menu.addAction(label)
            a.setCheckable(True)
            a.setChecked(bool(self.options.get(key)))
            a.toggled.connect(lambda on, k=key: self.set_option(k, bool(on)))
        infos = list_channels(self.ctx)
        keys = self.current_keys()
        for slot, title in ((0, "X channel"), (1, "Y channel")):
            sm = menu.addMenu(title)
            for ci in infos:
                a = sm.addAction(f"{ci.label} [{ci.unit}]" if ci.unit else ci.label)
                a.setCheckable(True)
                a.setChecked(slot < len(keys) and keys[slot] == ci.key)
                a.triggered.connect(lambda _=False, s=slot, k=ci.key: self._set_slot(s, k))

    def _set_slot(self, slot: int, key: str) -> None:
        keys = self.current_keys()
        while len(keys) <= slot:
            keys.append(key)
        keys[slot] = key
        self.fit_x.reset()
        self.fit_y.reset()
        self.set_keys(keys[:2])

    def update_view(self, chans: List[ChannelData]) -> None:
        if len(chans) < 2:
            chans = chans + chans[:1]
        cx, cy = chans[0], chans[1]
        grid, (x, y) = align([cx, cy], self.window_s, 400)
        ok = np.isfinite(x) & np.isfinite(y)
        x, y = x[ok], y[ok]
        self.axis_x.set_unit(cx.unit)
        self.axis_y.set_unit(cy.unit)
        set_axis_label(self.plot, "bottom", cx.label)
        set_axis_label(self.plot, "left", cy.label)
        if not len(x):
            self.line.setData([], [])
            self.dots.setData([], [])
            self.head.setData([], [])
            return
        if self.options.get("lines"):
            self.line.setData(x, y)
        else:
            self.line.setData([], [])
        n = len(x)
        if self.options.get("trail", True):                         # three ages (a brush per point is slow, three shared ones are not)
            palette = [pg.mkBrush(qcolor("#2ecc71", a)) for a in (50, 110, 220)]
            tier = np.minimum(2, (np.arange(n) * 3) // max(1, n))
            self.dots.setData(x, y, brush=[palette[int(t)] for t in tier])
        else:
            self.dots.setData(x, y, brush=pg.mkBrush("#2ecc71"))
        self.head.setData([x[-1]], [y[-1]])
        self.fit_x.fit(_XAxisFit(self.plot), float(x.min()), float(x.max()))
        self.fit_y.fit(self.plot, float(y.min()), float(y.max()))


class _XAxisFit:
    """Adapter so ``YFit`` can steer the X range of a plot."""

    def __init__(self, plot: pg.PlotWidget) -> None:
        self.plot = plot

    def setYRange(self, lo: float, hi: float, padding: float = 0) -> None:
        self.plot.setXRange(lo, hi, padding=padding)


# ====================================================================================================== bar charts
class BarChartPanel(ChannelPanel):
    """The newest value of every channel (or the mean of the window) as bars with their numbers."""
    panel_type = "w_bar"
    default_title = "Bar Chart"
    default_count = 4
    default_options = {"mean": False, "normalise": False}

    def build(self) -> QtWidgets.QWidget:
        self.plot = new_plot()
        self.axis: SeriesAxis = self.plot.getAxis("left")
        self.bars = pg.BarGraphItem(x=[0], height=[0], width=0.6)
        self.plot.addItem(self.bars)
        self._labels: List[pg.TextItem] = []
        self.yfit = YFit()
        self.plot.getAxis("bottom").setTickFont(QtGui.QFont("Segoe UI", 8))
        return self.plot

    def fill_extra_menu(self, menu: QtWidgets.QMenu) -> None:
        for key, label in (("mean", "Mean of the window (not the newest value)"), ("normalise", "Normalise channels (percent of their range)")):
            a = menu.addAction(label)
            a.setCheckable(True)
            a.setChecked(bool(self.options.get(key)))
            a.toggled.connect(lambda on, k=key: self.set_option(k, bool(on)))

    def options_changed(self) -> None:
        self.yfit.reset()
        super().options_changed()

    def update_view(self, chans: List[ChannelData]) -> None:
        values, texts = [], []
        for c in chans:
            if self.options.get("mean"):
                st = c.stats(self.window_s)
                v = st["mean"] if st else math.nan
            else:
                last = c.latest()
                v = last[1] if last else math.nan
            values.append(v)
        units = {c.unit for c in chans}
        norm = bool(self.options.get("normalise")) or len(units) > 1
        plotted = []
        for c, v in zip(chans, values):
            if norm:
                t, m, lo, hi = c.window_full(self.window_s, 400)
                a, b = finite_range([lo, hi, m])
                plotted.append(float((v - a) / (b - a) * 100) if b > a and math.isfinite(v) else (50.0 if math.isfinite(v) else 0.0))
            else:
                plotted.append(v if math.isfinite(v) else 0.0)
            n, u = si_split(v, c.unit)
            texts.append(f"{n} {u}".strip())
        self.axis.set_unit("%" if norm else (units.pop() if len(units) == 1 else ""))
        n = len(chans)
        self.bars.setOpts(x=np.arange(n), height=plotted, width=0.62, brushes=[pg.mkBrush(channel_color(i)) for i in range(n)])
        self.plot.getAxis("bottom").setTicks([[(i, c.name) for i, c in enumerate(chans)]])
        while len(self._labels) < n:
            lbl = pg.TextItem(anchor=(0.5, 1.0), color=TEXT)
            lbl.setFont(QtGui.QFont("Segoe UI", 9))
            self.plot.addItem(lbl, ignoreBounds=True)
            self._labels.append(lbl)
        while len(self._labels) > n:
            self.plot.removeItem(self._labels.pop())
        for i, (lbl, txt, v) in enumerate(zip(self._labels, texts, plotted)):
            lbl.setText(txt)
            lbl.setPos(i, max(v, 0.0))
        self.plot.setXRange(-0.7, n - 0.3, padding=0)
        top = max([v for v in plotted] + [0.0])
        bot = min([v for v in plotted] + [0.0])
        self.yfit.fit(self.plot, bot, top * 1.12 if top > 0 else top, pad=0.04)


class StackedBarPanel(ChannelPanel):
    """Bars over time: the window is cut into buckets; each bucket stacks the mean of every channel."""
    panel_type = "w_stacked"
    default_title = "Stacked Bars"
    default_count = 4
    refresh_div = 8
    default_options = {"buckets": 20, "legend": True}

    def build(self) -> QtWidgets.QWidget:
        self.plot = new_plot()
        self.axis: SeriesAxis = self.plot.getAxis("left")
        set_axis_label(self.plot, "bottom", "seconds ago")
        self.host = PlotHost(self.plot)
        self._bars: List[pg.BarGraphItem] = []
        self.yfit = YFit()
        return self.host

    def fill_extra_menu(self, menu: QtWidgets.QMenu) -> None:
        sm = menu.addMenu("Buckets")
        for n in (10, 20, 30, 60):
            a = sm.addAction(str(n))
            a.setCheckable(True)
            a.setChecked(int(self.options.get("buckets", 20)) == n)
            a.triggered.connect(lambda _=False, v=n: self.set_option("buckets", v))

    def options_changed(self) -> None:
        self.yfit.reset()
        super().options_changed()

    def update_view(self, chans: List[ChannelData]) -> None:
        nb = int(self.options.get("buckets", 20))
        w = self.window_s
        edges = np.linspace(-w, 0.0, nb + 1)
        centers = (edges[:-1] + edges[1:]) / 2
        width = w / nb * 0.82
        cum = np.zeros(nb)
        while len(self._bars) < len(chans):
            b = pg.BarGraphItem(x=[0], height=[0], width=1)
            self.plot.addItem(b)
            self._bars.append(b)
        while len(self._bars) > len(chans):
            self.plot.removeItem(self._bars.pop())
        legend = []
        for i, c in enumerate(chans):
            t, v = c.values(w)
            ok = np.isfinite(v)
            t, v = t[ok], v[ok]
            means = np.zeros(nb)
            if len(t):
                idx = np.clip(np.searchsorted(edges, t, side="right") - 1, 0, nb - 1)
                sums = np.bincount(idx, weights=np.abs(v), minlength=nb)
                cnt = np.bincount(idx, minlength=nb)
                means = np.where(cnt > 0, sums / np.maximum(cnt, 1), 0.0)
            self._bars[i].setOpts(x=centers, y0=cum.copy(), height=means, width=width, brush=pg.mkBrush(channel_color(i)))
            cum = cum + means
            legend.append((c.label, channel_color(i)))
        units = {c.unit for c in chans}
        self.axis.set_unit(units.pop() if len(units) == 1 else "")
        self.host.legend.setVisible(bool(self.options.get("legend", True)))
        self.host.legend.set_items(legend)
        self.plot.setXRange(-w, 0.0, padding=0.01)
        self.yfit.fit(self.plot, 0.0, float(cum.max()) if len(cum) else 1.0, pad=0.05)


# =========================================================================================================== pie chart
class PieWidget(QtWidgets.QWidget):
    """A pie (or donut) of positive shares with a percentage on each slice and a column of names."""

    def __init__(self) -> None:
        super().__init__()
        self.items: List[Tuple[str, str, float, str]] = []         # (name, colour, value, value text)
        self.donut = True
        self.setMinimumSize(160, 120)

    def set_items(self, items: List[Tuple[str, str, float, str]], donut: bool) -> None:
        self.items, self.donut = items, donut
        self.update()

    def paintEvent(self, _ev) -> None:
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        total = sum(max(0.0, v) for _n, _c, v, _t in self.items)
        legend_w = min(190, max(110, int(w * 0.38)))
        side = max(60.0, min(w - legend_w - 16, h - 16))
        cx, cy = 8 + side / 2, h / 2.0
        rect = QtCore.QRectF(cx - side / 2, cy - side / 2, side, side)
        f = QtGui.QFont(self.font())
        f.setPixelSize(11)
        p.setFont(f)
        if total <= 0:
            p.setPen(QtGui.QColor(TEXT_DIM))
            p.drawText(rect, int(Qt.AlignmentFlag.AlignCenter), "no data")
        else:
            start = 90.0
            for _name, color, v, _txt in self.items:
                frac = max(0.0, v) / total
                if frac <= 0:
                    continue
                span = -360.0 * frac
                p.setPen(QtGui.QPen(QtGui.QColor(PANEL), 2))
                p.setBrush(QtGui.QColor(color))
                p.drawPie(rect, int(start * 16), int(span * 16))
                if frac >= 0.06:
                    mid = math.radians(start + span / 2)
                    rr = side * (0.36 if not self.donut else 0.40)
                    p.setPen(QtGui.QColor("#ffffff"))
                    p.drawText(QtCore.QRectF(cx + rr * math.cos(mid) - 22, cy - rr * math.sin(mid) - 9, 44, 18),
                               int(Qt.AlignmentFlag.AlignCenter), f"{frac * 100:.0f}%")
                start += span
            if self.donut:
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QtGui.QColor(PANEL))
                p.drawEllipse(rect.center(), side * 0.24, side * 0.24)
        # legend
        y = max(8.0, cy - len(self.items) * 11.0)
        for name, color, _v, txt in self.items:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QtGui.QColor(color))
            p.drawEllipse(QtCore.QPointF(w - legend_w + 6, y + 8), 4.5, 4.5)
            p.setPen(QtGui.QColor(TEXT))
            p.drawText(QtCore.QRectF(w - legend_w + 16, y, legend_w - 18, 16), int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                       p.fontMetrics().elidedText(f"{name}  {txt}", Qt.TextElideMode.ElideRight, legend_w - 20))
            y += 22


class PieChartPanel(ChannelPanel):
    """The share of every channel in the sum of their magnitudes (channels of one unit), newest value or window mean."""
    panel_type = "w_pie"
    default_title = "Pie Chart"
    default_count = 4
    default_options = {"mean": False, "donut": True}

    def build(self) -> QtWidgets.QWidget:
        self.pie = PieWidget()
        return self.pie

    def fill_extra_menu(self, menu: QtWidgets.QMenu) -> None:
        for key, label in (("mean", "Mean of the window (not the newest value)"), ("donut", "Donut")):
            a = menu.addAction(label)
            a.setCheckable(True)
            a.setChecked(bool(self.options.get(key)))
            a.toggled.connect(lambda on, k=key: self.set_option(k, bool(on)))

    def update_view(self, chans: List[ChannelData]) -> None:
        items = []
        for i, c in enumerate(chans):
            if self.options.get("mean"):
                st = c.stats(self.window_s)
                v = st["mean"] if st else math.nan
            else:
                last = c.latest()
                v = last[1] if last else math.nan
            n, u = si_split(v, c.unit)
            items.append((c.name, channel_color(i), abs(v) if math.isfinite(v) else 0.0, f"{n} {u}".strip()))
        self.pie.set_items(items, bool(self.options.get("donut", True)))


# ============================================================================================ heatmap and correlation
def _colormap(name: str):
    return pg.colormap.get(name).getLookupTable(nPts=256)


class HeatmapPanel(ChannelPanel):
    """Channels (rows) against time (columns), coloured by value - each row to its own range unless told otherwise."""
    panel_type = "w_heatmap"
    default_title = "Heatmap"
    default_count = 6
    refresh_div = 8
    default_options = {"global": False, "cells": 60}

    def build(self) -> QtWidgets.QWidget:
        self.plot = new_plot(left_axis=False)
        set_axis_label(self.plot, "bottom", "seconds ago")
        self.plot.showGrid(False, False)
        self.plot.invertY(True)                                     # (the first channel at the top)
        self.img = pg.ImageItem(axisOrder="row-major")
        self.img.setLookupTable(_colormap("viridis"))
        self.plot.addItem(self.img)
        self.plot.getAxis("left").setWidth(110)
        return self.plot

    def fill_extra_menu(self, menu: QtWidgets.QMenu) -> None:
        a = menu.addAction("One colour scale for all channels")
        a.setCheckable(True)
        a.setChecked(bool(self.options.get("global")))
        a.toggled.connect(lambda on: self.set_option("global", bool(on)))

    def update_view(self, chans: List[ChannelData]) -> None:
        cells = int(self.options.get("cells", 60))
        grid, ys = align(chans, self.window_s, cells)
        m = np.vstack(ys) if ys else np.zeros((1, cells))
        if self.options.get("global"):
            lo, hi = finite_range([m])
            norm = normalise(m, lo, hi) if math.isfinite(lo) else m
        else:
            norm = np.vstack([normalise(r, *finite_range([r])) if np.isfinite(r).any() else r for r in m])
        norm = np.where(np.isfinite(norm), norm, np.nan)
        n = len(chans)
        self.img.setImage(norm, levels=(0.0, 1.0), autoLevels=False)
        self.img.setRect(QtCore.QRectF(-self.window_s, 0.0, self.window_s, float(n)))
        self.plot.getAxis("left").setTicks([[(i + 0.5, c.label) for i, c in enumerate(chans)]])
        self.plot.setXRange(-self.window_s, 0.0, padding=0)
        self.plot.setYRange(0.0, float(n), padding=0)


class CorrelationPanel(ChannelPanel):
    """How much channels move together: the Pearson correlation of every pair over the window, -1 to +1."""
    panel_type = "w_corr"
    default_title = "Correlation Matrix"
    default_count = 5
    refresh_div = 12

    def build(self) -> QtWidgets.QWidget:
        self.plot = new_plot(left_axis=False)
        self.plot.showGrid(False, False)
        self.img = pg.ImageItem(axisOrder="row-major")
        diverging = pg.ColorMap([0.0, 0.5, 1.0], [(59, 139, 255), (17, 33, 64), (255, 154, 31)])       # blue - dark - orange
        self.img.setLookupTable(diverging.getLookupTable(nPts=256))
        self.plot.invertY(True)
        self.plot.addItem(self.img)
        self.plot.getAxis("left").setWidth(110)
        self._texts: List[pg.TextItem] = []
        return self.plot

    def matrix(self, chans: List[ChannelData]) -> np.ndarray:
        _grid, ys = align(chans, self.window_s, 200)
        n = len(chans)
        out = np.full((n, n), np.nan)
        for i in range(n):
            for j in range(n):
                ok = np.isfinite(ys[i]) & np.isfinite(ys[j])
                if ok.sum() < 5:
                    continue
                a, b = ys[i][ok], ys[j][ok]
                sa, sb = a.std(), b.std()
                if sa > 0 and sb > 0:
                    out[i, j] = 1.0 if i == j else float(np.mean((a - a.mean()) * (b - b.mean())) / (sa * sb))
        return out

    def update_view(self, chans: List[ChannelData]) -> None:
        n = len(chans)
        m = self.matrix(chans)
        self.img.setImage(np.nan_to_num(m, nan=0.0), levels=(-1.0, 1.0), autoLevels=False)
        self.img.setRect(QtCore.QRectF(0.0, 0.0, float(n), float(n)))
        ticks = [(i + 0.5, c.name) for i, c in enumerate(chans)]
        self.plot.getAxis("bottom").setTicks([ticks])
        self.plot.getAxis("left").setTicks([[(i + 0.5, c.label) for i, c in enumerate(chans)]])
        self.plot.setXRange(0.0, float(n), padding=0)
        self.plot.setYRange(0.0, float(n), padding=0)
        want = n * n if n <= 8 else 0
        while len(self._texts) > want:
            self.plot.removeItem(self._texts.pop())
        while len(self._texts) < want:
            t = pg.TextItem(anchor=(0.5, 0.5), color="#ffffff")
            t.setFont(QtGui.QFont("Segoe UI", 9))
            self.plot.addItem(t, ignoreBounds=True)
            self._texts.append(t)
        for k, t in enumerate(self._texts):
            i, j = divmod(k, n)
            v = m[i, j]
            t.setText("" if not math.isfinite(v) else f"{v:+.2f}")
            t.setPos(j + 0.5, i + 0.5)
