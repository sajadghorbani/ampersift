"""Instrument Chart: the readings of one bench instrument (multimeter, power supply, attenuator or climate chamber) on the
shared timeline.

One stacked plot per unit among the enabled channels, all X-linked, each with its own left axis in the unit in force. Channels
that share a unit (the four attenuator channels) are drawn in one plot, one line per channel in shades / dashes of the
source colour with a small legend; the supply's set voltage and the chamber's setpoint are dashed lines in the plot of the
measured voltage / temperature. A single line is the mean of
the readings in the visible window (decimated to the plot width) with a faint min / max band where several readings fall into
one pixel column; an overload reading (NaN) leaves a gap. Every plot carries a live readout in its corner: the value under
the shared hover cursor, else at the playhead, else the newest reading (a plot with several lines lists them in one compact
line), and min / mean / max of the selected window or, without one, of the visible range.
"""
from __future__ import annotations

import math
from typing import Dict, List, Optional, Tuple

import numpy as np
import pyqtgraph as pg
from PyQt6 import QtCore, QtGui, QtWidgets

from ...storage.export import export_series_csv
from ...storage.series_stream import SeriesStream, fmt_value
from ..axes import TimeAxis, _style_axis
from ..chartkit import StatRow, fill_device_menu, format_stats, series_stats_dict
from ..context import AppContext, Selection, SourceRef
from ..theme import FONT, PANEL, TEXT, TEXT_DIM, WARN, qcolor
from ..workers import run_task
from .power_chart import ChartViewBox
from .timebase import TimeAxisPanel

Qt = QtCore.Qt
AXIS_W = 72
MAX_BUCKETS = 6000
SYMBOL_BELOW = 150                  # readings in view up to which each one gets a dot
UNPREFIXED = ("°C", "°F", "K", "%", "dB", "")
PREFIXES = ((1e9, "G"), (1e6, "M"), (1e3, "k"), (1.0, ""), (1e-3, "m"), (1e-6, "µ"), (1e-9, "n"), (1e-12, "p"))
DEFAULT_PSU_CHANNELS = ("V", "I")
SETPOINTS = {"V": "Vset", "T": "Tset"}           # measured channel -> the channel of its setpoint, drawn dashed in the same plot
TEMPERATURE = "T"                                 # (a chamber's temperature is shown with one decimal)
LINE_LOOKS = ((1.0, Qt.PenStyle.SolidLine), (1.0, Qt.PenStyle.DashLine), (0.68, Qt.PenStyle.SolidLine),
              (1.3, Qt.PenStyle.DashDotLine))     # (lightness, dash) of the 1st .. 4th line of a plot, relative to the source colour


def fmt_reading(value: float, unit: str, digits: int = 5) -> str:
    """A reading with its unit (``fmt_value``)."""
    return fmt_value(value, unit, digits)


def line_pen(color: str, k: int, width: float = 1.7):
    """The pen of the k-th line of a plot."""
    light, style = LINE_LOOKS[k % len(LINE_LOOKS)]
    c = qcolor(color)
    c = c.lighter(int(round(light * 100))) if light >= 1.0 else c.darker(int(round(100 / light)))
    return pg.mkPen(c, width=width, style=style)


def si_prefix(top: float, unit: str) -> Tuple[float, str]:
    """Scale factor and prefix that show a magnitude of ``top`` ``unit`` with a readable number."""
    if unit in UNPREFIXED or not math.isfinite(top) or top <= 0:
        return 1.0, ""
    for scale, pre in PREFIXES:
        if top >= scale or scale == 1e-12:
            return scale, pre
    return 1.0, ""


class SeriesAxis(pg.AxisItem):
    """Left axis whose ticks carry the unit ("3.30 V", "820 mA"); the prefix follows the visible range."""

    def __init__(self, orientation: str = "left") -> None:
        super().__init__(orientation)
        self.unit = ""
        self.enableAutoSIPrefix(False)
        _style_axis(self)

    def set_unit(self, unit: str) -> None:
        if unit != self.unit:
            self.unit = unit
            self.picture = None
            self.update()

    def tickStrings(self, values, scale, spacing):
        lo, hi = self.range if self.range else (0.0, 1.0)
        f, pre = si_prefix(max(abs(lo), abs(hi)), self.unit)
        step = (spacing or 1.0) / f
        dec = 0 if step >= 1 else min(6, int(math.ceil(-math.log10(step))))
        return [f"{v / f:.{dec}f} {pre}{self.unit}".strip() for v in values]


class _Lane:
    """One plot: the line (and band, dots) of each of its channels, the optional setpoint line, overlay lines, the corner
    readout and, for several lines, a legend. ``members`` are the channel indices drawn; the first is the lead."""

    def __init__(self, name: str, members: Tuple[int, ...], plot: pg.PlotItem, vb: ChartViewBox, axis_y: SeriesAxis,
                 axis_x: TimeAxis, overlays: tuple, owned: bool) -> None:
        self.name, self.members = name, members
        self.plot, self.vb, self.axis_y, self.axis_x = plot, vb, axis_y, axis_x
        self.overlays = overlays                    # cursor, selected time, playhead, selected window
        self.owned = owned                          # False: the panel's base plot (its overlays are the master copies)
        self.color = ""
        self.band = pg.PlotCurveItem(connect="pairs")
        self.curve = pg.PlotCurveItem(connect="finite")
        self.setpoint = pg.PlotCurveItem(connect="finite")
        self.dots = pg.ScatterPlotItem(size=4, pen=pg.mkPen(None))
        self.hit = pg.ScatterPlotItem(size=8, pen=pg.mkPen("white", width=1.5))
        self.text = pg.TextItem(anchor=(0, 0), fill=pg.mkBrush(qcolor(PANEL, 175)))
        self.html = ""
        self.extra: List[Tuple[pg.PlotCurveItem, pg.ScatterPlotItem]] = []      # lines and dots of the 2nd, 3rd ... channel
        self.legend = pg.LegendItem(labelTextSize="9pt", labelTextColor=TEXT_DIM, brush=pg.mkBrush(qcolor(PANEL, 200)),
                                    pen=pg.mkPen(None), verSpacing=-2)
        self.legend.setParentItem(vb)
        self.legend.anchor(itemPos=(1, 1), parentPos=(1, 1), offset=(-8, -8))
        self.legend.setZValue(100)
        self.legend.setVisible(False)
        self._looks = None
        for z, it in ((1, self.band), (2, self.setpoint), (3, self.curve), (4, self.dots), (60, self.hit)):
            it.setZValue(z)
            plot.addItem(it, ignoreBounds=True)
        self.text.setFont(QtGui.QFont(FONT, 9))
        self.text.setParentItem(vb)
        self.text.setPos(8, 5)
        self.text.setZValue(100)

    @property
    def index(self) -> int:
        return self.members[0]

    @property
    def unit(self) -> str:
        return self.axis_y.unit

    def set_lines(self, names: List[str], color: str, setpoint: str = "") -> None:
        """One line per channel name (the lead's is ``curve``); a plot with more than one line gets a legend."""
        looks = (tuple(names), color, setpoint)
        if looks == self._looks:
            return
        self._looks = looks
        self.legend.clear()
        while len(self.extra) > max(0, len(names) - 1):
            curve, dots = self.extra.pop()
            self.plot.removeItem(curve)
            self.plot.removeItem(dots)
        if not names:
            self.legend.setVisible(False)
            return
        while len(self.extra) < len(names) - 1:
            curve, dots = pg.PlotCurveItem(connect="finite"), pg.ScatterPlotItem(size=4, pen=pg.mkPen(None))
            curve.setZValue(3)
            dots.setZValue(4)
            self.plot.addItem(curve, ignoreBounds=True)
            self.plot.addItem(dots, ignoreBounds=True)
            self.extra.append((curve, dots))
        for k, (curve, dots) in enumerate(self.extra, start=1):
            curve.setPen(line_pen(color, k))
            dots.setBrush(pg.mkBrush(line_pen(color, k).color()))
        self.curve.setPen(line_pen(color, 0))
        if len(names) > 1 or setpoint:
            for k, name in enumerate(names):
                self.legend.addItem(self.curve if k == 0 else self.extra[k - 1][0], name)
            if setpoint:
                self.legend.addItem(self.setpoint, setpoint)
            for _sample, label in self.legend.items:
                label.item.setFont(QtGui.QFont(FONT, 9))
        self.legend.setVisible(len(names) > 1 or bool(setpoint))

    def line(self, k: int) -> Tuple[pg.PlotCurveItem, pg.ScatterPlotItem]:
        return (self.curve, self.dots) if k == 0 else self.extra[k - 1]

    def set_color(self, color: str) -> None:
        if color == self.color:
            return
        self.color = color
        self.curve.setPen(pg.mkPen(color, width=1.7))
        # (one pixel wide: a two pixel pen made Qt stroke the ~1000 overlapping lines as one heavy shape, 100+ ms per paint at 765 readings/s;
        #  the stronger alpha gives the same density as the old two-pixel lines)
        self.band.setPen(pg.mkPen(qcolor(color, 110), width=1))
        self.setpoint.setPen(pg.mkPen(qcolor(color, 190), width=1, style=Qt.PenStyle.DashLine))
        self.dots.setBrush(pg.mkBrush(color))

    def clear(self) -> None:
        for it in (self.band, self.curve, self.setpoint):
            it.setData([], [])
        self.dots.setData([], [])
        self.hit.setData([], [])
        for curve, dots in self.extra:
            curve.setData([], [])
            dots.setData([], [])


class SeriesChartPanel(TimeAxisPanel):
    panel_type = "series"
    default_title = "Instrument Chart"
    show_sync_state = True

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        self.ref: Optional[SourceRef] = None
        self.pinned = False                       # a card that belongs to one instrument ignores the sidebar's focus changes
        self._pending: Optional[SourceRef] = None
        self._enabled: Optional[List[str]] = None  # channel names chosen by the user; None: the defaults of the instrument
        self._lanes: List[_Lane] = []
        self._cursor_t: Optional[float] = None
        self._draw_key = None
        self._stat_cache: Dict[tuple, object] = {}
        self._last_play = None
        self._export_task = None
        super().__init__(ctx, panel_id, y_axis_class=SeriesAxis)
        self.axis_y.setWidth(AXIS_W)
        self.plot.setMenuEnabled(False)
        self.vb.sigTouched.connect(lambda: setattr(self.ctx, "active_chart", self))
        self._lanes.append(_Lane("", (0,), self.plot, self.vb, self.axis_y, self.axis_x,
                                 (self.cursor_line, self.sel_line, self.play_line, self.region), owned=False))
        self.add_action("Export CSV…", "Write the readings of the selected window (or the visible range) to a CSV file",
                        lambda: self.export_csv())
        self.header.setVisible(False)
        ctx.sources_changed.connect(self._pick_default)
        ctx.sessions_changed.connect(self._pick_default)
        ctx.focus_source_changed.connect(self._focus_changed)
        self._pick_default()

    # ---------------------------------------------------------------------- device
    def stream(self) -> Optional[SeriesStream]:
        return self.ctx.series(self.ref) if self.ref else None

    def _refs(self) -> List[SourceRef]:
        return self.ctx.all_series_refs()

    def _pick_default(self) -> None:
        refs = self._refs()
        if self._pending is not None and self._pending in refs:
            self.ref, self._pending = self._pending, None
        elif self.ref not in refs:
            if self._pending is not None:             # the saved instrument is not there (yet): stay empty until it appears
                self.ref = None
            else:
                focus = ("live", self.ctx.focus_source)
                self.ref = focus if focus in refs else (refs[0] if refs else None)
        self._retitle()
        self._invalidate()

    def _retitle(self) -> None:
        self.auto_title("Chart", self.ctx.source_name(self.ref) if self.ref else "")

    def _invalidate(self) -> None:
        self._last_sig = None
        self._draw_key = None
        self._dirty = True

    def _focus_changed(self, source_id: str) -> None:
        ref = ("live", source_id)
        if not self.pinned and ref in self._refs() and ref != self.ref:
            self.set_device(ref)

    def set_device(self, ref: SourceRef) -> None:
        if ref != self.ref:
            self._enabled = None
            self._cursor_t = None
        self.ref, self._pending = ref, None
        self._retitle()
        self._invalidate()

    def on_sessions_changed(self) -> None:
        self._pick_default()

    # -------------------------------------------------------------------- channels
    def channel_names(self) -> List[str]:
        st = self.stream()
        return [c.name for c in st.channels] if st else []

    def enabled_channels(self) -> List[str]:
        """Names of the channels with a plot (a single-channel instrument always shows its channel)."""
        names = self.channel_names()
        if len(names) <= 1:
            return names
        if self._enabled is not None:
            return [n for n in names if n in self._enabled]
        pick = [n for n in names if n in DEFAULT_PSU_CHANNELS]
        if pick:
            return pick
        units = {c.unit for c in self.stream().channels}
        return names if len(units) == 1 else names[:2]               # channels of one unit share a plot: all of them

    def set_channel(self, name: str, on: bool) -> None:
        cur = self.enabled_channels()
        if on and name not in cur:
            cur.append(name)
        elif not on and name in cur:
            cur.remove(name)
        self._enabled = [n for n in self.channel_names() if n in cur]
        self._invalidate()

    def _lane_spec(self) -> List[Tuple[str, Tuple[int, ...]]]:
        """(lead channel name, channel indices) per plot: the enabled channels grouped by unit; a setpoint is drawn inside
        the plot of its measured channel (V / Vset, T / Tset) when both are enabled."""
        st = self.stream()
        if st is None:
            return []
        on = self.enabled_channels()
        drawn_with = set(self._setpoints().values())
        groups: Dict[str, List[int]] = {}
        for i, c in enumerate(st.channels):
            if c.name in on and i not in drawn_with:
                groups.setdefault(c.unit, []).append(i)
        return [(st.channels[ix[0]].name, tuple(ix)) for ix in groups.values()]

    def _setpoints(self) -> Dict[str, int]:
        """Measured channel name -> index of its setpoint channel, for the pairs of which both are enabled."""
        names, on = self.channel_names(), self.enabled_channels()
        return {lead: names.index(sp) for lead, sp in SETPOINTS.items() if lead in names and lead in on and sp in names and sp in on}

    # ----------------------------------------------------------------------- menu
    def fill_card_menu(self, menu: QtWidgets.QMenu) -> None:
        """The card's title-bar menu chooses the instrument and its channels; the time axis, selection and export entries are the card's
        options (``fill_options_menu``)."""
        fill_device_menu(menu.addMenu("Device"), self._refs(), self.ref, self.ctx.source_name, self.set_device, "(no instruments yet)")
        ch = menu.addMenu("Channels")
        st = self.stream()
        on = self.enabled_channels()
        for c in (st.channels if st else []):
            a = ch.addAction(f"{c.name} [{c.unit}]" if len(st.channels) > 1 else c.name)
            a.setCheckable(True)
            a.setChecked(c.name in on)
            a.setEnabled(len(st.channels) > 1)
            a.toggled.connect(lambda checked, n=c.name: self.set_channel(n, checked))

    # ---------------------------------------------------------------------- export
    def _window_s(self) -> Tuple[float, float]:
        return tuple(self.region.getRegion()) if self.region.isVisible() else tuple(self.vb.viewRange()[0])

    def export_csv(self, path: Optional[str] = None):
        """CSV of the readings in the selected window (or the visible range); asks for the file unless ``path`` is given."""
        st = self.stream()
        sess = self.ctx.session(self.ref[0]) if self.ref else None
        if st is None or sess is None:
            return None
        a, b = self._window_s()
        t0, t1 = int(self.ctx.session_ns(self.ref[0], a)), int(self.ctx.session_ns(self.ref[0], b))
        if not path:
            path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Export readings", f"{st.name}.csv", "CSV (*.csv)")
        if not path:
            return None
        wall0 = sess.clock.t0_wall_ns / 1e9
        self._export_task = run_task(
            lambda cancel, prog: export_series_csv(st, path, t0, t1, wall0),
            on_done=lambda n: self.ctx.status_message.emit(f"Exported {n:,} readings to {path}"),
            on_fail=lambda e: QtWidgets.QMessageBox.warning(self, "Export failed", e))
        return self._export_task

    # ------------------------------------------------------------------ hooks
    def session_ids(self) -> List[str]:
        return [self.ref[0]] if self.ref else ["live"]

    def data_version(self) -> tuple:
        st = self.stream()
        return (self.ref, st.version if st else 0, tuple(self._lane_spec()), tuple(sorted(self._setpoints().items())))

    def _in_plot(self, scene_pos) -> bool:
        return any(l.vb.sceneBoundingRect().contains(scene_pos) for l in self._lanes)

    # ------------------------------------------------------------------- lanes
    def _make_lane(self, name: str, members: Tuple[int, ...]) -> _Lane:
        vb = ChartViewBox()
        vb.setMenuEnabled(False)
        vb.setMouseEnabled(x=True, y=False)
        axis_y, axis_x = SeriesAxis("left"), TimeAxis("bottom")
        plot = pg.PlotItem(viewBox=vb, axisItems={"left": axis_y, "bottom": axis_x})
        plot.hideButtons()
        plot.showGrid(x=True, y=True, alpha=0.10)
        plot.setMenuEnabled(False)
        axis_y.setWidth(AXIS_W)
        overlays = (
            pg.InfiniteLine(angle=90, movable=False, pen=self.cursor_line.pen),
            pg.InfiniteLine(angle=90, movable=False, pen=self.sel_line.pen),
            pg.InfiniteLine(angle=90, movable=False, pen=self.play_line.pen),
            pg.LinearRegionItem(movable=False, brush=self.region.brush, pen=self.region.lines[0].pen))
        for it in overlays:
            it.setZValue(50)
            it.setVisible(False)
            plot.addItem(it, ignoreBounds=True)
        vb.sigRangeChangedManually.connect(self._manual_range)
        vb.sigSelectDrag.connect(self._select_drag)
        vb.sigTouched.connect(lambda: setattr(self.ctx, "active_chart", self))
        plot.setXLink(self.plot)
        return _Lane(name, members, plot, vb, axis_y, axis_x, overlays, owned=True)

    def _set_lanes(self, spec: List[Tuple[str, Tuple[int, ...]]]) -> None:
        """Make the stack match ``spec`` (an empty spec keeps one blank plot)."""
        want = spec or [("", (0,))]
        if [(l.name, l.members) for l in self._lanes] == want:
            return
        for lane in self._lanes[1:]:
            self.glw.ci.removeItem(lane.plot)
            lane.plot.setXLink(None)
            lane.plot.deleteLater()
        del self._lanes[1:]
        base = self._lanes[0]
        base.name, base.members = want[0]
        base.clear()
        base.set_lines([], "")
        for i, (name, ci) in enumerate(want[1:], start=1):
            lane = self._make_lane(name, ci)
            self.glw.ci.addItem(lane.plot, row=i, col=0)
            self._lanes.append(lane)
        n = len(self._lanes)
        for i, lane in enumerate(self._lanes):
            lane.plot.showAxis("bottom", i == n - 1)
            self.glw.ci.layout.setRowStretchFactor(i, 1)
        self._sync_overlays()

    # ---------------------------------------------------------------- overlays
    def _sync_overlays(self) -> None:
        """Copy the cursor, selected time, playhead and selected window of the base plot onto the other plots."""
        src = self._lanes[0].overlays
        for lane in self._lanes[1:]:
            for s, d in zip(src[:3], lane.overlays[:3]):
                d.setVisible(s.isVisible())
                if s.isVisible():
                    d.setPos(s.value())
            d = lane.overlays[3]
            d.setVisible(src[3].isVisible())
            if src[3].isVisible():
                d.setRegion(src[3].getRegion())

    def _show_cursor(self, t: Optional[float]) -> None:
        super()._show_cursor(t)
        self._cursor_t = None if t is None or t != t else float(t)
        self._sync_overlays()
        self._update_readouts()

    def _show_selected(self, t: float) -> None:
        super()._show_selected(t)
        self._sync_overlays()

    def _on_window(self, group: str, a: float, b: float, origin) -> None:
        super()._on_window(group, a, b, origin)
        self._sync_overlays()
        self._update_readouts()

    def _select_drag(self, a: float, b: float, finished: bool) -> None:
        super()._select_drag(a, b, finished)
        self._sync_overlays()
        self._update_readouts()

    def refresh(self) -> None:
        super().refresh()
        if not self.isVisible():
            return
        if self.ctx.selection is None:                       # (a selection was cleared: show the view again)
            self._publish_view(*self.vb.viewRange()[0])
        self._sync_overlays()
        play = self.ctx.playhead_s if self.ctx.playback_session in self.session_ids() else None
        if play != self._last_play:
            self._last_play = play
            self._update_readouts()

    # ------------------------------------------------------------------ drawing
    @staticmethod
    def _unit_run_start(stream: SeriesStream, ci: int, t_ns: int) -> Optional[int]:
        """Start of the stretch of readings ending at ``t_ns`` that share the unit in force at ``t_ns`` (None: all of them)."""
        history = list(stream.channel_history)
        if not history:
            return None
        unit = stream.channels_at(t_ns)[ci].unit
        for t, _chans in reversed(history):
            if t <= t_ns and stream.channels_at(t - 1)[ci].unit != unit:
                return int(t)
        return None

    @staticmethod
    def _unit_run_end(stream: SeriesStream, ci: int, t_ns: int) -> Optional[int]:
        """Last instant before the next unit change after ``t_ns`` (None: the unit holds to the end)."""
        unit = stream.channels_at(t_ns)[ci].unit
        for t, chans in stream.channel_history:
            if t > t_ns and chans[ci].unit != unit:
                return int(t) - 1
        return None

    def redraw(self, x0: float, x1: float) -> None:
        st = self.stream()
        key = (round(x0, 6), round(x1, 6), self.vb.width() // 6, self.vb.height() // 8, self.data_version(), self.time_mode,
               self.ctx.session(self.ref[0]).time_offset_ns if self.ref and self.ctx.session(self.ref[0]) else 0)
        if key == self._draw_key:
            return
        self._draw_key = key
        self._stat_cache.clear()
        self._set_lanes(self._lane_spec())
        wall0 = self.wall0()
        for lane in self._lanes:
            lane.axis_x.set_clock(self.time_mode, wall0)
        if st is None or not (math.isfinite(x0) and math.isfinite(x1)):
            for lane in self._lanes:
                lane.clear()
            self._update_readouts()
            return
        off = self.ctx.session(self.ref[0]).time_offset_ns
        color = self.ctx.source_color(self.ref)
        w = max(x1 - x0, 1e-9)
        margin = max(0.02 * w, 5.0)
        v0, v1 = int(x0 * 1e9 - off), int(x1 * 1e9 - off)               # the visible range, session ns
        e0, e1 = int((x0 - margin) * 1e9 - off), int((x1 + margin) * 1e9 - off)
        buckets = int(min(MAX_BUCKETS, max(100, self.vb.width()) * (w + 2 * margin) / w))
        tr = st.time_range()
        end = min(v1, tr[1]) if tr else v1                                # the instant whose unit labels the axis
        setpoints = self._setpoints()
        for lane in self._lanes:
            members = [m for m in lane.members if m < len(st.channels)]
            if not lane.name or not members:
                lane.clear()
                continue
            ci = members[0]
            lane.set_color(color)
            sp_index = setpoints.get(lane.name)
            lane.set_lines([st.channels[m].name for m in members], color, st.channels[sp_index].name if sp_index is not None else "")
            lane.axis_y.set_unit(st.channels_at(end)[ci].unit)
            ymin = ymax = None
            for k, m in enumerate(members):
                curve, dots = lane.line(k)
                run = self._unit_run_start(st, m, end)
                lo_ns = e0 if run is None else max(e0, run)
                stop = self._unit_run_end(st, m, end)
                hi_ns = e1 if stop is None else min(e1, stop)
                t, mean, lo, hi = st.window(lo_ns, hi_ns, m, buckets)
                xs = (t + off) / 1e9
                curve.setData(xs, mean)
                if len(members) == 1:
                    self._draw_band(lane, xs, lo, hi)
                elif k == 0:
                    lane.band.setData([], [])
                fin = np.isfinite(mean)
                if len(xs) <= SYMBOL_BELOW:
                    dots.setData(xs[fin], mean[fin])
                else:
                    dots.setData([], [])
                a, b = self._fit_range(st, m, lo_ns, v0, v1, lo, hi)
                if a is not None:
                    ymin, ymax = (a, b) if ymin is None else (min(ymin, a), max(ymax, b))
            if sp_index is not None:
                ts, ms, _l, _h = st.window(lo_ns, hi_ns, sp_index, buckets)
                lane.setpoint.setData((ts + off) / 1e9, ms)
                f2 = ms[np.isfinite(ms)]
                if len(f2):
                    a2, b2 = float(f2.min()), float(f2.max())
                    ymin, ymax = (a2, b2) if ymin is None else (min(ymin, a2), max(ymax, b2))
            else:
                lane.setpoint.setData([], [])
            if ymin is not None:
                self._set_y(lane, ymin, ymax)
        self._update_readouts()
        self._publish_view(x0, x1)

    def _publish_view(self, x0: float, x1: float) -> None:
        """The chart in use feeds the Statistics and Time Selection cards with what it shows, until a window is selected on it."""
        if self.ctx.active_chart is None:
            self.ctx.active_chart = self
        sel = self.ctx.selection
        if self.ctx.active_chart is self and not (sel and sel.explicit and sel.origin is self):
            self.ctx.update_view_selection(Selection([], x0, x1, explicit=False, origin=self))

    @staticmethod
    def _draw_band(lane: _Lane, xs: np.ndarray, lo: np.ndarray, hi: np.ndarray) -> None:
        ok = np.isfinite(lo) & np.isfinite(hi)
        if len(xs) < 3 or not np.any(ok & (hi > lo)):
            lane.band.setData([], [])
            return
        x, a, b = xs[ok], lo[ok], hi[ok]
        px = np.repeat(x, 2)
        py = np.empty(2 * len(x))
        py[0::2], py[1::2] = a, b
        lane.band.setData(px, py)

    def _fit_range(self, st: SeriesStream, ci: int, lo_ns: int, v0: int, v1: int, lo, hi):
        """Y extent of what is visible (exact statistics of the visible readings, else of the drawn data)."""
        s = st.stats(max(v0, lo_ns), v1, ci)
        if s is not None:
            return s.min, s.max
        ok = np.isfinite(lo) & np.isfinite(hi)
        return (float(lo[ok].min()), float(hi[ok].max())) if np.any(ok) else (None, None)

    @staticmethod
    def _set_y(lane: _Lane, ymin: float, ymax: float) -> None:
        span = ymax - ymin
        mid = (ymax + ymin) / 2
        pad = span * 0.14 if span > 1e-12 * max(1.0, abs(mid)) else max(abs(mid) * 0.01, 1e-3)
        lane.vb.setYRange(ymin - pad, ymax + pad, padding=0)

    # ----------------------------------------------------------------- readouts
    def _stats_for(self, st: SeriesStream, ci: int, a_s: float, b_s: float):
        off = self.ctx.session(self.ref[0]).time_offset_ns
        t0, t1 = int(a_s * 1e9 - off), int(b_s * 1e9 - off)
        key = (ci, t0, t1, st.version)
        if key not in self._stat_cache:
            tr = st.time_range()
            run = self._unit_run_start(st, ci, min(t1, tr[1])) if tr else None
            self._stat_cache[key] = st.stats(t0 if run is None else max(t0, run), t1, ci)
        return self._stat_cache[key]

    def _reading(self, st: SeriesStream, off: float) -> Tuple[Optional[Tuple[int, np.ndarray]], str]:
        """The reading the readouts show and what picked it: ("cursor" | "playhead" | "")."""
        tr = st.time_range()
        if tr is None:
            return None, ""
        if self._cursor_t is not None:
            t = self._cursor_t * 1e9 - off
            if tr[0] - 2e9 <= t <= tr[1] + 2e9:
                return st.sample_near(int(t)), "cursor"
        if self.ctx.playhead_s is not None and self.ctx.playback_session == self.ref[0]:
            return st.sample_near(int(self.ctx.playhead_s * 1e9 - off)), "playhead"
        return st.latest(), ""

    def _update_readouts(self) -> None:
        st = self.stream()
        sess = self.ctx.session(self.ref[0]) if self.ref else None
        if st is None or sess is None:
            for lane in self._lanes:
                lane.text.setVisible(False)
                lane.hit.setData([], [])
            return
        off = sess.time_offset_ns
        reading, tag = self._reading(st, off)
        v0, v1 = self.vb.viewRange()[0]
        win = self.selection_window() if self.show_selection_stats else None
        if win is not None and not (win[1] > v0 and win[0] < v1):
            win = None                                       # (a window selected earlier that has scrolled out of the chart)
        for lane in self._lanes:
            members = [m for m in lane.members if m < len(st.channels)]
            if not lane.name or not members:
                lane.text.setVisible(False)
                continue
            ci = members[0]
            multi = len(members) > 1
            digits = 4 if lane.name == TEMPERATURE else 5
            lane.text.setVisible(True)
            warn = False
            size, label = (14, tag) if multi else (21, f"{lane.name}{' · ' + tag if tag else ''}")
            if reading is None:
                big = "—"
            else:
                t_ns, vals = reading
                values = [float(vals[m]) for m in members]
                unit = st.channels_at(t_ns)[ci].unit
                if multi:
                    big = " · ".join(f"{st.channels[m].name} {'—' if v != v else f'{v:.5g}'}" for m, v in zip(members, values)) + f" {unit}"
                else:
                    big = fmt_reading(values[0], unit, digits)
                warn = any(v != v for v in values)
                shown = [(m, v) for m, v in zip(members, values) if math.isfinite(v)]
                if tag == "cursor" and shown:
                    lane.hit.setData([(t_ns + off) / 1e9] * len(shown), [v for _m, v in shown])
                else:
                    lane.hit.setData([], [])
            if reading is None:
                lane.hit.setData([], [])
            html = (f'<span style="color:{TEXT_DIM};font-size:11px">{label}&nbsp;&nbsp;</span>'
                    f'<span style="color:{WARN if warn else TEXT};font-size:{size}px;font-weight:600">{big}</span>')
            if lane.vb.height() >= 90 and not multi:
                unit = st.channels[ci].unit
                s = self._stats_for(st, ci, v0, v1)                                  # what the chart shows ...
                if s is not None:
                    html += (f'<br><span style="color:{TEXT_DIM};font-size:11px">view · min {fmt_reading(s.min, unit, digits)}'
                             f' · mean {fmt_reading(s.mean, unit, digits)} · max {fmt_reading(s.max, unit, digits)}</span>')
                if win is not None and lane.vb.height() >= 120:                      # ... and the window selected in it, when it is on screen
                    s = self._stats_for(st, ci, win[0], win[1])
                    if s is not None:
                        html += (f'<br><span style="color:{TEXT_DIM};font-size:11px">sel · min {fmt_reading(s.min, unit, digits)}'
                                 f' · mean {fmt_reading(s.mean, unit, digits)} · max {fmt_reading(s.max, unit, digits)}'
                                 f' · σ {fmt_reading(s.std, unit, digits)} · pk-pk {fmt_reading(s.max - s.min, unit, digits)}</span>')
            if html != lane.html:
                lane.html = html
                lane.text.setHtml(html)

    # --------------------------------------------------------- selection statistics
    def update_selection_stats(self) -> None:
        """The chart shows its statistics inside the plot (the value, then the view's and the selected window's numbers), not in a bar."""
        self.stats_bar.clear()
        self._update_readouts()

    def selection_stat_rows(self, a: float, b: float) -> List[StatRow]:
        st = self.stream()
        if st is None:
            return []
        color = self.ctx.source_color(self.ref)
        rows = []
        for lane in self._lanes:
            for m in (m for m in lane.members if m < len(st.channels)):
                if not lane.name:
                    continue
                s = self._stats_for(st, m, a, b)
                tr = st.time_range()
                unit = st.channels_at(tr[1])[m].unit if tr else st.channels[m].unit
                rows.append((st.channels[m].name, color, format_stats(series_stats_dict(s), unit)))
        return rows

    # -------------------------------------------------------------- persistence
    def to_config(self) -> Dict:
        cfg = super().to_config()
        cfg.update(device=list(self.ref) if self.ref else (list(self._pending) if self._pending else None),
                   channels=list(self._enabled) if self._enabled is not None else None, pinned=self.pinned)
        return cfg

    def apply_config(self, cfg: Dict) -> None:
        super().apply_config(cfg)
        self.pinned = bool(cfg.get("pinned", False))
        d = cfg.get("device")
        if d:
            want = (str(d[0]), str(d[1]))
            if want != self.ref:
                self._pending = want
                self.ref = None
                self._enabled = None
        if cfg.get("channels") is not None:
            self._enabled = [str(n) for n in cfg["channels"]]
        self._pick_default()

    def cleanup(self) -> None:
        super().cleanup()
        if self.ctx.active_chart is self:
            self.ctx.active_chart = None
        for sig, slot in ((self.ctx.sources_changed, self._pick_default), (self.ctx.sessions_changed, self._pick_default),
                          (self.ctx.focus_source_changed, self._focus_changed)):
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
