"""Power chart panel: real-time and recorded current traces with synchronised interaction.

Rendering never touches raw samples directly.  For the visible window the stream
returns a peak-preserving decimated envelope (min / max / mean per display column,
at most ~1 column per pixel), so redraw cost is O(pixels) however long the
recording is, and one-sample spikes stay visible at any zoom level.
"""
from __future__ import annotations

import math
import time
from typing import Dict, List, Optional, Tuple

import numpy as np
import pyqtgraph as pg
from PyQt6 import QtCore, QtGui, QtWidgets

from ...analysis.decoders import KIND_DECODED
from ...core.clock import wall_text
from ...core.events import (KIND_ANNOTATION, KIND_EXTERNAL, KIND_MARKER, KIND_PATTERN, Event)
from ...core.units import format_quantity
from ...storage.export import export_power_csv
from ..axes import CurrentAxis, TimeAxis
from ..chartkit import (SelectionStatsMixin, StatRow, fill_time_axis_menu, fill_window_menu, power_window_text)
from ..context import AppContext, Selection, SourceRef
from .. import theme
from ..theme import ACCENT, BORDER_HI, ERR, OK, PANEL, TEXT, TEXT_DIM, WARN, mono_font, qcolor
from ..annotations import AnnotationLayer
from ..exportimg import paint_graphics_layout
from ..icons import icon
from ..trace_style import DEFAULT_WIDTH, Legend, TraceStyleDialog, pen_style
from ..widgets import LeaveFilter
from ..workers import run_task
from .base import Panel

Qt = QtCore.Qt
LOG_FLOOR_UA = 1e-3          # 1 nA floor for the log axis
MIN_SPAN_S = 2e-5            # narrowest zoom: 20 us (two samples at 100 kSa/s)


class ChartViewBox(pg.ViewBox):
    sigContextMenu = QtCore.pyqtSignal(object)
    sigSelectDrag = QtCore.pyqtSignal(float, float, bool)
    sigTouched = QtCore.pyqtSignal()
    sigToolDrag = QtCore.pyqtSignal(float, float, float, float, bool)     # t0, y0, t1, y1 (view units), finished

    def __init__(self, *a, **k) -> None:
        super().__init__(*a, **k)
        self.select_mode = False
        self.tool = ""                    # annotation tool: "", "text", "arrow", "ruler"

    def mouseDragEvent(self, ev, axis=None):
        self.sigTouched.emit()
        shift = bool(ev.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        if ev.button() == Qt.MouseButton.LeftButton and self.tool in ("arrow", "ruler"):
            ev.accept()
            a, b = self.mapToView(ev.buttonDownPos()), self.mapToView(ev.pos())
            self.sigToolDrag.emit(a.x(), a.y(), b.x(), b.y(), bool(ev.isFinish()))
            return
        if ev.button() == Qt.MouseButton.LeftButton and (shift or self.select_mode):
            ev.accept()
            a = self.mapToView(ev.buttonDownPos()).x()
            b = self.mapToView(ev.pos()).x()
            self.sigSelectDrag.emit(min(a, b), max(a, b), bool(ev.isFinish()))
            return
        super().mouseDragEvent(ev, axis)

    def wheelEvent(self, ev, axis=None):
        self.sigTouched.emit()
        ctrl = bool(ev.modifiers() & Qt.KeyboardModifier.ControlModifier)
        super().wheelEvent(ev, 1 if ctrl else 0)

    def raiseContextMenu(self, ev):
        self.sigContextMenu.emit(ev)


def _fmt_t(t: float) -> str:
    return f"{t:.6f} s"


class PowerChartPanel(SelectionStatsMixin, Panel):
    panel_type = "power_chart"
    default_title = "Current Consumption"
    show_sync_state = True

    EVENT_KINDS = (KIND_MARKER, KIND_ANNOTATION, KIND_PATTERN, KIND_EXTERNAL, KIND_DECODED)

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        self.traces: List[SourceRef] = []
        self.hidden: set = set()
        self.follow = True
        self.follow_window_s = ctx.live_window_s
        self.time_mode = "wall"
        self.auto_y = True
        self.log_y = False
        self.paused = False
        self.show_logic = False
        self.logic_channels: List[Tuple[str, str, int]] = []      # (session, source, channel)
        self.event_kinds = set(self.EVENT_KINDS)
        self.show_peaks = True
        self._view_dirty = True
        self._last_sig = None
        self._applying = False
        self._items: Dict[SourceRef, dict] = {}
        self.trace_styles: Dict[str, dict] = {}                 # "session|source" -> colour / width / dash / band overrides
        self._event_items: Dict[int, list] = {}
        self._event_sig: Dict[int, tuple] = {}                  # (colour, label) an event was drawn with
        self._loss_items: List[pg.LinearRegionItem] = []
        self._cursor_t: Optional[float] = None
        self._sel_t: Optional[float] = None
        self._last_nearest_html = ""
        self._popup_expire = 0.0
        self._status_n = 0

        # ---- header
        self.act_follow = self.add_toggle("Follow", "Follow the newest data (live) or the playhead (playback), at the zoom the chart has now", True,
                                          self._follow_toggled, menu_text="Follow live")
        self.act_follow.triggered.connect(lambda on: self._keep_zoom() if on else None)      # (a click, not a setChecked of the program)
        self.act_auto_y = self.add_toggle("Auto-Y", "Fit the vertical axis to the visible data", True, self._auto_y_toggled)
        self.act_log = self.add_toggle("Log", "Logarithmic current axis (sleep µA and active mA on one screen)", False, self._log_toggled)
        self.act_logic = self.add_toggle("Logic", "Show digital logic lanes aligned with the chart", False, self._logic_toggled)
        self.act_select = self.add_toggle("Select", "Left-drag selects a time window (or hold Shift while dragging)", False, self._select_mode_toggled)
        self.act_pause = self.add_toggle("Freeze", "Freeze the display (acquisition continues)", False, lambda on: setattr(self, "paused", on))
        self.add_action("Fit", "Fit all data in view (F)", self.fit_all)
        self.add_menu_button("Window ▾", self._build_window_menu, "Live follow window length", menu_text="Window")
        self.header.addSeparator()
        self.add_menu_button("⋯", self._build_misc_menu, "More chart options", flat=True)       # (flat: its entries are the card menu's)

        # ---- plot
        self.glw = pg.GraphicsLayoutWidget()
        self.glw.setBackground(PANEL)
        self._root.addWidget(self.glw, 1)
        self.vb = ChartViewBox()
        self.axis_y = CurrentAxis("left")
        self.axis_x = TimeAxis("bottom")
        self.plot = self.glw.addPlot(row=0, col=0, viewBox=self.vb, axisItems={"left": self.axis_y, "bottom": self.axis_x})
        self.plot.showGrid(x=True, y=True, alpha=0.12)
        self.axis_y.setWidth(58)
        self.plot.hideButtons()
        self.vb.setMenuEnabled(True)
        self.vb.setMouseEnabled(x=True, y=False)
        self.vb.setXRange(0, 10, padding=0)
        self.axis_x2 = TimeAxis("bottom")
        self.logic_plot = self.glw.addPlot(row=1, col=0, axisItems={"bottom": self.axis_x2})
        self.logic_plot.setXLink(self.plot)
        self.logic_plot.hideAxis("left")
        self.logic_plot.showGrid(x=True, y=False, alpha=0.12)
        self.logic_plot.hideButtons()
        self.logic_plot.setMouseEnabled(x=True, y=False)
        self.logic_plot.setMenuEnabled(False)
        self.logic_plot.setVisible(False)
        self.glw.ci.layout.setRowStretchFactor(0, 4)
        self._set_logic_row(False)
        self._logic_items: List = []

        # overlays (cursor, selection, playhead)
        pen_c = pg.mkPen(qcolor("#9aa4b2", 160), width=1, style=Qt.PenStyle.DashLine)
        self.cursor_line = pg.InfiniteLine(angle=90, movable=False, pen=pen_c)
        self.sel_line = pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen("#ffffff", width=1.4))
        self.play_line = pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen(OK, width=1.6))
        self.region = pg.LinearRegionItem(movable=True, brush=qcolor(ACCENT, 45), pen=pg.mkPen(ACCENT, width=1.2))
        for it in (self.cursor_line, self.sel_line, self.play_line, self.region):
            it.setZValue(50)
            it.setVisible(False)
            self.plot.addItem(it, ignoreBounds=True)
        self.peak_scatter = pg.ScatterPlotItem(symbol="t", size=9, pen=pg.mkPen(None), brush=pg.mkBrush(WARN))
        self.peak_scatter.setZValue(40)
        self.plot.addItem(self.peak_scatter, ignoreBounds=True)

        self.readout = QtWidgets.QLabel(self.glw)          # tooltip following the cursor: timestamp + value per device
        self.readout.setTextFormat(Qt.TextFormat.RichText)
        self.readout.setStyleSheet(f"background: rgba(14,26,49,238); color: {TEXT}; padding: 6px 10px; "
                                   f"border: 1px solid {BORDER_HI}; border-radius: 6px;")
        self.readout.hide()
        self.legend = Legend(self.glw)                     # colour squares + names, top right; a square opens the trace style
        self.legend.swatch_clicked.connect(self.edit_trace_style)
        self.cursor_dots = pg.ScatterPlotItem(size=8, pen=pg.mkPen("white", width=1.5))
        self.cursor_dots.setZValue(60)
        self.plot.addItem(self.cursor_dots, ignoreBounds=True)
        self.popup = QtWidgets.QLabel(self.glw)
        self.popup.setStyleSheet(f"background: rgba(27,31,38,235); color: {TEXT}; padding: 4px 8px; border: 1px solid {ACCENT};")
        self.popup.setFont(mono_font(8))
        self.popup.setTextFormat(Qt.TextFormat.RichText)
        self.popup.hide()
        self.status_lbl = QtWidgets.QLabel("")
        self.status_lbl.setProperty("dim", True)
        self.status_lbl.setContentsMargins(6, 1, 6, 1)
        self._root.addWidget(self.status_lbl)
        self.init_selection_stats()

        # ---- annotations (text / arrow / ruler) and the card's annotate button
        self.annotations = AnnotationLayer(self)
        self.vb.sigToolDrag.connect(self.annotations.drag)
        self.annotate_btn = QtWidgets.QToolButton()
        self.annotate_btn.setIcon(icon("pen", TEXT_DIM, 14))
        self.annotate_btn.setAutoRaise(True)
        from ..workspace import style_title_button
        style_title_button(self.annotate_btn)
        self.annotate_btn.setToolTip("Annotate the chart: text notes, arrows, rulers")
        self.annotate_btn.setProperty("menuTitle", "Annotate")
        self.annotate_btn.setPopupMode(QtWidgets.QToolButton.ToolButtonPopupMode.InstantPopup)
        am = QtWidgets.QMenu(self.annotate_btn)
        am.aboutToShow.connect(lambda m=am: (m.clear(), self.annotations.fill_menu(m)))
        self.annotate_btn.setMenu(am)
        self.extra_title_widgets.append(self.annotate_btn)
        self.annotations.tool_changed.connect(
            lambda t: self.annotate_btn.setIcon(icon("pen", ACCENT if t else TEXT_DIM, 14)))

        # ---- wiring
        self.vb.sigXRangeChanged.connect(self._x_range_changed)
        self.vb.sigRangeChanged.connect(self._pin_event_labels)             # span labels stay at the top while zooming / panning
        self.vb.sigRangeChangedManually.connect(self._range_changed_manually)
        self.vb.sigContextMenu.connect(self._context_menu)
        self.vb.sigSelectDrag.connect(self._select_drag)
        self.vb.sigTouched.connect(lambda: setattr(self.ctx, "active_chart", self))
        self.region.sigRegionChangeFinished.connect(self._region_finished)
        self.plot.scene().sigMouseMoved.connect(self._mouse_moved)
        self.plot.scene().sigMouseClicked.connect(self._mouse_clicked)
        self._leave = LeaveFilter(self.glw.viewport(), self._mouse_left)
        ctx.bus.range_changed.connect(self._on_range)
        ctx.bus.cursor_moved.connect(self._on_cursor)
        ctx.bus.time_selected.connect(self._on_time)
        ctx.bus.window_selected.connect(self._on_window)
        ctx.navigate.connect(self._on_navigate)
        ctx.live_window_changed.connect(self._on_live_window)
        ctx.peaks_changed.connect(self._on_peaks_changed)
        self._install_shortcuts()
        # defaults: every PPK2 trace of the live session
        self.traces = [("live", sid) for sid in ctx.live.stream_ids()]
        self._rebuild_items()

    def _on_peaks_changed(self) -> None:
        self._last_sig = None

    # ------------------------------------------------------------------ shortcuts
    def _install_shortcuts(self) -> None:
        def sc(key, fn):
            QtGui.QShortcut(QtGui.QKeySequence(key), self, activated=fn,
                            context=Qt.ShortcutContext.WidgetWithChildrenShortcut)
        sc("F", self.fit_all)
        sc("L", lambda: self.act_log.toggle())
        sc("Y", lambda: self.act_auto_y.toggle())
        sc("Space", lambda: self.act_pause.toggle())
        sc("M", self.add_marker_at_cursor)
        sc("Escape", self._escape)
        sc("T", lambda: self.annotations.set_tool("text"))
        sc("A", lambda: self.annotations.set_tool("arrow"))
        sc("R", lambda: self.annotations.set_tool("ruler"))
        sc("Left", lambda: self.pan_fraction(-0.2))
        sc("Right", lambda: self.pan_fraction(0.2))
        sc("=", lambda: self.zoom_factor(0.7))
        sc("+", lambda: self.zoom_factor(0.7))
        sc("-", lambda: self.zoom_factor(1 / 0.7))
        sc("Ctrl+C", self.copy_cursor_time)

    # ------------------------------------------------------------------- traces
    def _valid_traces(self) -> List[SourceRef]:
        return [r for r in self.traces if self.ctx.stream(r) is not None]

    def _rebuild_items(self) -> None:
        for it in self._items.values():
            self.plot.removeItem(it["band"])
            self.plot.removeItem(it["mean"])
        self._items.clear()
        self.traces = [r for r in self.traces if self.ctx.session(r[0]) is not None]
        for ref in self.traces:
            band = pg.PlotCurveItem(connect="pairs", skipFiniteCheck=True)
            mean = pg.PlotCurveItem(connect="finite")
            band.setZValue(10)
            mean.setZValue(11)
            self.plot.addItem(band)
            self.plot.addItem(mean)
            self._items[ref] = {"band": band, "mean": mean}
            self._apply_style(ref)
        self._update_legend()
        self._last_sig = None

    # ------------------------------------------------------------ trace appearance
    @staticmethod
    def _style_key(ref: SourceRef) -> str:
        return f"{ref[0]}|{ref[1]}"

    def _style(self, ref: SourceRef) -> Dict:
        """The line drawn for ``ref``: the device's colour unless this chart overrides it."""
        over = self.trace_styles.get(self._style_key(ref), {})
        return {"color": over.get("color") or self.ctx.source_color(ref), "width": float(over.get("width", DEFAULT_WIDTH)),
                "dash": over.get("dash", "solid"), "band": bool(over.get("band", True))}

    def _color(self, ref: SourceRef) -> str:
        return self._style(ref)["color"]

    def _apply_style(self, ref: SourceRef) -> None:
        items = self._items.get(ref)
        if items is None:
            return
        st = self._style(ref)
        items["mean"].setPen(pg.mkPen(qcolor(st["color"], 255), width=st["width"], style=pen_style(st["dash"])))
        items["band"].setPen(pg.mkPen(qcolor(st["color"], 120), width=1))
        items["band"].setVisible(st["band"])
        self._last_sig = None

    def set_trace_style(self, ref: SourceRef, style: Dict) -> None:
        """Override colour / width / dash / band of one trace in this chart (a colour equal to the device's is not stored)."""
        over = {k: style[k] for k in ("color", "width", "dash", "band") if k in style}
        if over.get("color", "").lower() == self.ctx.source_color(ref).lower():
            over.pop("color")
        self.trace_styles[self._style_key(ref)] = over
        self._apply_style(ref)
        self._update_legend()

    def edit_trace_style(self, ref: SourceRef) -> None:
        dlg = TraceStyleDialog(self, self.ctx.source_name(ref), self._style(ref), self.ctx.source_color(ref))
        dlg.changed.connect(lambda st, r=ref: self.set_trace_style(r, st))
        dlg.exec()

    def _update_legend(self) -> None:
        self.legend.set_entries([(r, self._color(r), self.ctx.source_name(r), True) for r in self.traces])
        self._place_overlays()

    def _place_overlays(self) -> None:
        self.legend.move(max(8, self.glw.width() - self.legend.width() - 14), 6)

    def resizeEvent(self, ev) -> None:
        super().resizeEvent(ev)
        self._place_overlays()

    def _on_live_window(self, seconds: float) -> None:
        self.follow_window_s = float(seconds)
        self._view_dirty = True

    def set_time_range(self, seconds: Optional[float]) -> None:
        """Show the last ``seconds`` (live follow / around the playhead); None = everything."""
        if seconds is None:
            self.fit_all()
            return
        self.follow_window_s = float(seconds)
        live = any(r[0] == "live" for r in self.traces)
        if live or self.ctx.playback_session in {r[0] for r in self.traces}:
            self.act_follow.setChecked(True)
            self._follow_toggled(True)
        else:
            ext = self._data_extent()
            if ext:
                self._stop_follow()
                a = ext[0]
                self._set_x(a, min(ext[1], a + seconds))
        self._view_dirty = True

    def on_sessions_changed(self) -> None:
        self.traces = [r for r in self.traces if self.ctx.session(r[0]) is not None]
        # new live devices appear automatically in charts that show every live device
        live_ids = [("live", s) for s in self.ctx.live.stream_ids()]
        if getattr(self, "_auto_live", True):
            for r in live_ids:
                if r not in self.traces:
                    self.traces.append(r)
        self.traces = [r for r in self.traces if r[0] != "live" or r in live_ids]
        self._rebuild_items()

    def fill_card_menu(self, menu: QtWidgets.QMenu) -> None:
        """Entries the card's title-bar menu adds: which devices this chart shows and how each line looks."""
        self._build_traces_menu(menu.addMenu("Devices shown"))
        style = menu.addMenu("Line colour and style")
        refs = self._valid_traces()
        if not refs:
            style.addAction("(no traces shown)").setEnabled(False)
        for ref in refs:
            style.addAction(theme.dot_icon(self._color(ref)), f"{self.ctx.source_name(ref)}…",
                            lambda r=ref: self.edit_trace_style(r))

    def _build_traces_menu(self, menu: QtWidgets.QMenu) -> None:
        refs = self.ctx.all_power_refs()
        if not refs:
            menu.addAction("(no power sources yet — add a PPK2 or simulated device)").setEnabled(False)
        for ref in refs:
            a = menu.addAction(self.ctx.source_name(ref))
            a.setCheckable(True)
            a.setChecked(ref in self.traces)
            a.toggled.connect(lambda on, r=ref: self._toggle_trace(r, on))
        menu.addSeparator()
        menu.addAction("Show all live devices", self._all_live)
        menu.addAction("Hide all", lambda: self._set_traces([]))

    def _toggle_trace(self, ref: SourceRef, on: bool) -> None:
        self._auto_live = False
        t = [r for r in self.traces if r != ref] + ([ref] if on else [])
        self._set_traces(t)

    def _all_live(self) -> None:
        self._auto_live = True
        self._set_traces([("live", s) for s in self.ctx.live.stream_ids()] + [r for r in self.traces if r[0] != "live"])

    def _set_traces(self, traces: List[SourceRef]) -> None:
        order = {r: i for i, r in enumerate(self.ctx.all_power_refs())}
        self.traces = sorted(traces, key=lambda r: order.get(r, 999))
        self._rebuild_items()
        self.fit_all()

    # ------------------------------------------------------------ header toggles
    def _follow_toggled(self, on: bool) -> None:
        self.follow = on
        self._view_dirty = True

    def _keep_zoom(self) -> None:
        """Following keeps the zoom the chart has: the length of time on screen becomes the follow window (the view only changes at the next
        refresh, so this is also right when it runs just after the toggle)."""
        a, b = self.vb.viewRange()[0]
        if b - a >= MIN_SPAN_S:
            self.follow_window_s = float(b - a)

    def _auto_y_toggled(self, on: bool) -> None:
        self.auto_y = on
        self.vb.setMouseEnabled(x=True, y=not on)
        self._view_dirty = True

    def _log_toggled(self, on: bool) -> None:
        self.log_y = on
        self.axis_y.log_mode = on
        self.vb.setYRange(-1.0 if on else 0.0, 4.0 if on else 100.0, padding=0)    # sane until auto-Y redraws
        self._last_sig = None
        self._view_dirty = True
        self.auto_y = True
        self.act_auto_y.setChecked(True)

    def _sync_logic_action(self, traces: List[SourceRef]) -> None:
        """The Logic toggle only works while a shown trace has logic inputs (a PPK2 does, an Otii Arc does not)."""
        has = any(self.ctx.stream(r).with_logic for r in traces)
        if self.act_logic.isEnabled() != (has or self.show_logic):
            self.act_logic.setEnabled(has or self.show_logic)
            self.act_logic.setToolTip("Show digital logic lanes aligned with the chart" if has else
                                      "Show digital logic lanes aligned with the chart (the shown devices have no logic inputs)")

    def _logic_toggled(self, on: bool) -> None:
        self.show_logic = on
        if on and not self.logic_channels:
            self._default_logic_channels()
        self.logic_plot.setVisible(on)
        self._set_logic_row(on)
        self._last_sig = None

    def _set_logic_row(self, on: bool) -> None:
        """A hidden plot still reserves its grid row in the graphics layout: collapse it so the current plot gets the room."""
        self.glw.ci.layout.setRowStretchFactor(1, 1 if on else 0)
        self.logic_plot.setMaximumHeight(16777215 if on else 0)

    def _select_mode_toggled(self, on: bool) -> None:
        self.vb.select_mode = on

    def _default_logic_channels(self) -> None:
        for ref in self._valid_traces():
            st = self.ctx.stream(ref)
            if st is not None and st.with_logic:
                self.logic_channels += [(ref[0], ref[1], c) for c in range(4)]
                break

    def _build_window_menu(self, menu: QtWidgets.QMenu) -> None:
        fill_window_menu(menu, self.follow_window_s, self._set_window)

    def _set_window(self, s: float) -> None:
        self.follow_window_s = s
        self.act_follow.setChecked(True)
        self._follow_toggled(True)

    def _build_misc_menu(self, menu: QtWidgets.QMenu) -> None:
        ev = menu.addMenu("Show events")
        for kind, label in ((KIND_MARKER, "Markers"), (KIND_ANNOTATION, "Annotations"),
                            (KIND_PATTERN, "UART pattern hits"), (KIND_EXTERNAL, "External events"),
                            (KIND_DECODED, "Decoded protocol data")):
            a = ev.addAction(label)
            a.setCheckable(True)
            a.setChecked(kind in self.event_kinds)
            a.toggled.connect(lambda on, k=kind: self._toggle_kind(k, on))
        pk = menu.addAction("Show peaks from the Analysis panel")
        pk.setCheckable(True)
        pk.setChecked(self.show_peaks)
        pk.toggled.connect(lambda on: (setattr(self, "show_peaks", on), setattr(self, "_last_sig", None)))
        lg = menu.addMenu("Logic channels")
        for ref in self._valid_traces():
            st = self.ctx.stream(ref)
            if st is None or not st.with_logic:
                continue
            for c in range(8):
                key = (ref[0], ref[1], c)
                a = lg.addAction(f"{self.ctx.source_name(ref)} · D{c}")
                a.setCheckable(True)
                a.setChecked(key in self.logic_channels)
                a.toggled.connect(lambda on, k=key: self._toggle_logic_channel(k, on))
        fill_time_axis_menu(menu.addMenu("Time axis"), self.time_mode, self._set_time_mode)
        menu.addSeparator()
        menu.addAction("Export visible range (envelope CSV)…", lambda: self.export_view("envelope"))
        menu.addAction("Export selection or view (raw samples CSV)…", lambda: self.export_view("raw"))

    def _set_time_mode(self, mode: str) -> None:
        self.time_mode = mode
        self._last_sig = None
        self._view_dirty = True

    def _toggle_kind(self, kind: str, on: bool) -> None:
        (self.event_kinds.add if on else self.event_kinds.discard)(kind)
        self._last_sig = None

    def _toggle_logic_channel(self, key, on: bool) -> None:
        if on and key not in self.logic_channels:
            self.logic_channels.append(key)
        if not on and key in self.logic_channels:
            self.logic_channels.remove(key)
        self.logic_channels.sort()
        if self.logic_channels and not self.show_logic:
            self.act_logic.setChecked(True)
        self._last_sig = None

    # -------------------------------------------------------------- view control
    def _data_extent(self) -> Optional[Tuple[float, float]]:
        lo, hi = None, None
        for ref in self._valid_traces():
            r = self.ctx.stream(ref).time_range()
            if r:
                a, b = self.ctx.display_s(ref[0], r[0]), self.ctx.display_s(ref[0], r[1])
                lo = a if lo is None else min(lo, a)
                hi = b if hi is None else max(hi, b)
        return None if lo is None else (lo, hi)

    def fit_all(self) -> None:
        ext = self._data_extent()
        self.act_follow.setChecked(False)
        self.follow = False
        if ext and ext[1] > ext[0]:
            self._set_x(ext[0], ext[1], pad=0.02)
        self.auto_y = True
        self.act_auto_y.setChecked(True)

    def _set_x(self, a: float, b: float, pad: float = 0.0) -> None:
        self._applying = True
        try:
            self.vb.setXRange(a, b, padding=pad)
        finally:
            self._applying = False
        self._view_dirty = True

    def pan_fraction(self, f: float) -> None:
        a, b = self.vb.viewRange()[0]
        self._user_range(a + (b - a) * f, b + (b - a) * f)

    def zoom_factor(self, f: float) -> None:
        a, b = self.vb.viewRange()[0]
        c = self._cursor_t if self._cursor_t is not None and a <= self._cursor_t <= b else (a + b) / 2
        self._user_range(c - (c - a) * f, c + (b - c) * f)

    def _user_range(self, a: float, b: float) -> None:
        self._stop_follow()
        self._set_x(a, b)
        self._publish_range(a, b)

    def _stop_follow(self) -> None:
        if self.follow:
            self.follow = False
            self.act_follow.blockSignals(True)
            self.act_follow.setChecked(False)
            self.act_follow.blockSignals(False)

    def _x_range_changed(self, *_a) -> None:
        self._view_dirty = True

    def _range_changed_manually(self, *_a) -> None:
        self.ctx.active_chart = self
        self._stop_follow()
        a, b = self.vb.viewRange()[0]
        if b - a < MIN_SPAN_S:                       # keep at least a few samples in view
            c = (a + b) / 2
            a, b = c - MIN_SPAN_S / 2, c + MIN_SPAN_S / 2
            self._set_x(a, b)
        self._publish_range(a, b)

    def _publish_range(self, a: float, b: float) -> None:
        if self.sync_group:
            self.ctx.bus.emit_range(self.sync_group, a, b, self)

    def _on_range(self, group: str, a: float, b: float, origin) -> None:
        if origin is self or not self.in_group(group):
            return
        self._stop_follow()
        self._set_x(a, b)

    def _on_navigate(self, t_s: float, session_id: str) -> None:
        if any(r[0] == session_id for r in self.traces):
            a, b = self.vb.viewRange()[0]
            w = b - a
            self._stop_follow()
            self._set_x(t_s - w / 2, t_s + w / 2)
            self.set_selected_time(t_s)

    # ------------------------------------------------------------- cursor / select
    def _in_plot(self, scene_pos) -> bool:
        return self.vb.sceneBoundingRect().contains(scene_pos)

    def _mouse_moved(self, scene_pos) -> None:
        if not self._in_plot(scene_pos):
            return
        t = self.vb.mapSceneToView(scene_pos).x()
        self._set_cursor(t)
        if self.sync_group:
            self.ctx.bus.emit_cursor(self.sync_group, t, self)

    def _escape(self) -> None:
        if not self.annotations.cancel():
            self.clear_selection()

    def image_widget(self) -> QtWidgets.QWidget:
        return self.glw

    def image_body(self):
        return lambda p, scale: paint_graphics_layout(p, self.glw, scale, (self.legend, self.readout, self.popup))

    def image_caption(self) -> str:
        a, b = self.vb.viewRange()[0]
        return f"{self.title}   {self.format_timestamp(a, 2)}  →  {self.format_timestamp(b, 2)}"

    def _mouse_left(self) -> None:
        self._set_cursor(None)
        if self.sync_group:
            self.ctx.bus.emit_cursor(self.sync_group, float("nan"), self)

    def _set_cursor(self, t: Optional[float]) -> None:
        self._cursor_t = t
        if t is None or t != t:
            self.cursor_line.setVisible(False)
            self.readout.hide()
            self.cursor_dots.setData([], [])
            return
        self.cursor_line.setPos(t)
        self.cursor_line.setVisible(True)
        self._update_readout(t)

    def _on_cursor(self, group: str, t: float, origin) -> None:
        if origin is self or not self.in_group(group):
            return
        self._set_cursor(None if t != t else t)

    def _clock_wall0(self) -> float:
        """Wall-clock seconds at display time 0 for the first trace's dataset."""
        sid = self.traces[0][0] if self.traces else "live"
        sess = self.ctx.session(sid) or self.ctx.live
        return (sess.clock.t0_wall_ns + sess.time_offset_ns) / 1e9

    def format_timestamp(self, t: float, digits: int = 3) -> str:
        if self.time_mode == "wall":
            return wall_text(t + self._clock_wall0(), "%Y-%m-%d %H:%M:%S", digits) or _fmt_t(t)
        return _fmt_t(t)

    def _update_readout(self, t: float) -> None:
        rows = [f'<div style="color:{TEXT}; font-size:9pt;">{self.format_timestamp(t)}</div>']
        xs, ys, brushes = [], [], []
        for ref in self._valid_traces():
            if ref in self.hidden:
                continue
            st = self.ctx.stream(ref)
            r = st.sample_near(self.ctx.session_ns(ref[0], t))
            if r is None:
                continue
            _t, mean, mn, mx = r
            col = self._color(ref)
            rows.append(f'<div style="margin-top:3px;"><span style="color:{col}; font-size:11pt;">●</span>&nbsp;'
                        f'{self.ctx.source_name(ref)}'
                        f'<span style="float:right;">&nbsp;&nbsp;&nbsp;&nbsp;<b>{format_quantity(mean, "uA", 3)}</b></span></div>')
            xs.append(self.ctx.display_s(ref[0], _t))
            ys.append(math.log10(max(mean, LOG_FLOOR_UA)) if self.log_y else mean)
            brushes.append(pg.mkBrush(col))
        self.cursor_dots.setData(x=xs, y=ys, brush=brushes)
        self.readout.setText("".join(rows))
        self.readout.adjustSize()
        # place right of the cursor, flipping to the left near the edge
        px = self.glw.mapFromScene(self.vb.mapViewToScene(QtCore.QPointF(t, 0))).x()
        top = self.glw.mapFromScene(self.vb.sceneBoundingRect().topLeft()).y()
        x = px + 14 if px + 14 + self.readout.width() < self.glw.width() - 6 else px - 14 - self.readout.width()
        self.readout.move(int(max(4, x)), int(top + 10))
        self.readout.show()
        self.readout.raise_()

    def _mouse_clicked(self, ev) -> None:
        if ev.button() != Qt.MouseButton.LeftButton or not self._in_plot(ev.scenePos()):
            return
        self.ctx.active_chart = self
        if self.annotations.tool == "text":
            p = self.vb.mapSceneToView(ev.scenePos())
            self.annotations.click(p.x(), p.y())
            return
        if self.annotations.tool:
            return
        if ev.double():
            self.fit_all()
            return
        t = self.vb.mapSceneToView(ev.scenePos()).x()
        self.set_selected_time(t, emit=True, popup=True)

    def set_selected_time(self, t: float, emit: bool = False, popup: bool = False) -> None:
        self._sel_t = t
        self.sel_line.setPos(t)
        self.sel_line.setVisible(True)
        a, b = self.vb.viewRange()[0]
        if not (a <= t <= b):
            self._set_x(t - (b - a) / 2, t + (b - a) / 2)
            self._stop_follow()
        if popup:
            self._show_nearest(t)
        if emit and self.sync_group:
            self.ctx.bus.emit_time(self.sync_group, t, self)
        if emit and self.ctx.playback_session in {r[0] for r in self.traces}:
            self.ctx.playhead_s = t
            self.ctx.playhead_changed.emit()

    def _on_time(self, group: str, t: float, origin) -> None:
        if origin is self or not self.in_group(group):
            return
        self.set_selected_time(t)

    def _show_nearest(self, t: float) -> None:
        """List the UART lines nearest to the clicked point (per source)."""
        lines = [f"<b>t = {_fmt_t(t)}</b>"]
        seen = set()
        sessions = {r[0] for r in self.traces} or {"live"}
        for sid in sessions:
            sess = self.ctx.session(sid)
            if sess is None or sess.log is None or sess.log.end <= sess.log.start:
                continue
            tn = self.ctx.session_ns(sid, t)
            for src in sess.uart_ids():
                for seq in sess.log.nearest_rows(tn, k=2, source_ids=[src]):
                    if (sid, seq) in seen:
                        continue
                    seen.add((sid, seq))
                    row = sess.log.get(seq)
                    if row is None:
                        continue
                    dt_ms = (row.t_ns - tn) / 1e6
                    col = sess.source_color(src)
                    txt = row.text if len(row.text) < 70 else row.text[:67] + "…"
                    txt = txt.replace("&", "&amp;").replace("<", "&lt;")
                    lines.append(f'<span style="color:{col}">{sess.source_name(src)}</span> '
                                 f'<span style="color:{TEXT_DIM}">{dt_ms:+.2f} ms</span> {txt}')
        if len(lines) == 1:
            lines.append(f'<span style="color:{TEXT_DIM}">no UART lines near this time</span>')
        self.popup.setText("<br>".join(lines))
        self.popup.adjustSize()
        self.popup.move(max(4, self.glw.width() - self.popup.width() - 8), 8)
        self.popup.show()
        self.popup.raise_()
        self._popup_expire = time.time() + 12.0

    # ----------------------------------------------------------- window selection
    def _select_drag(self, a: float, b: float, finished: bool) -> None:
        self.ctx.active_chart = self
        self.region.setRegion((a, b))
        self.region.setVisible(True)
        if finished:
            self._region_finished()

    def _region_finished(self) -> None:
        a, b = self.region.getRegion()
        self.update_selection_stats()
        self.ctx.set_selection(Selection(self._valid_traces(), a, b, explicit=True, origin=self))
        if self.sync_group:
            self.ctx.bus.emit_window(self.sync_group, a, b, self)
        self.ctx.status_message.emit(f"Selected window {a:.6f} … {b:.6f} s  (Δ {format_quantity(b - a, 's', 4)})")

    def _on_window(self, group: str, a: float, b: float, origin) -> None:
        if origin is self or not self.in_group(group):
            return
        self.region.blockSignals(True)
        if a != a:                                  # another card cleared its selection
            self.region.setVisible(False)
        else:
            self.region.setRegion((a, b))
            self.region.setVisible(True)
        self.region.blockSignals(False)
        self.update_selection_stats()

    def set_window(self, a: float, b: float, emit: bool = True) -> None:
        self.region.setRegion((a, b))
        self.region.setVisible(True)
        if emit:
            self._region_finished()

    def clear_selection(self) -> None:
        self.region.setVisible(False)
        self.sel_line.setVisible(False)
        self.popup.hide()
        if self.sync_group:
            self.ctx.bus.emit_window(self.sync_group, float("nan"), float("nan"), self)
        cur = self.ctx.selection
        if cur is not None and cur.origin is self:
            self.ctx.selection = None
            self.ctx.selection_changed.emit()
        self.update_selection_stats()

    # ------------------------------------------------------- selection statistics
    def selection_window(self) -> Optional[Tuple[float, float]]:
        return tuple(self.region.getRegion()) if self.region.isVisible() else None

    def selection_stat_rows(self, a: float, b: float) -> List[StatRow]:
        rows = []
        for ref in self._valid_traces():
            st = self.ctx.stream(ref)
            off = self.ctx.session(ref[0]).time_offset_ns
            rows.append((self.ctx.source_name(ref), self._color(ref), power_window_text(st.stats(a * 1e9 - off, b * 1e9 - off))))
        return rows

    def select_visible(self) -> None:
        self.set_window(*self.vb.viewRange()[0])

    def select_window(self, a: float, b: float) -> None:
        self.set_window(min(a, b), max(a, b))

    def zoom_to_selection(self) -> None:
        win = self.selection_window()
        if win is not None:
            self._stop_follow()
            self._set_x(win[0], win[1], pad=0.02)

    # ---------------------------------------------------------------- markers
    def add_marker_at(self, t_s: float, label: str = "") -> None:
        sid = self.traces[0][0] if self.traces else "live"
        sess = self.ctx.session(sid) or self.ctx.live
        n = len([e for e in sess.events.all((KIND_MARKER,))]) + 1
        sess.events.add(Event(t_ns=int(self.ctx.session_ns(sid, t_s)), kind=KIND_MARKER, label=label or f"M{n}",
                              color="#ffd23f"))
        self._last_sig = None

    def add_marker_at_cursor(self) -> None:
        t = self._cursor_t if self._cursor_t is not None else (self._sel_t if self._sel_t is not None else sum(self.vb.viewRange()[0]) / 2)
        self.add_marker_at(t)

    def copy_cursor_time(self) -> None:
        if self._cursor_t is not None:
            QtWidgets.QApplication.clipboard().setText(f"{self._cursor_t:.9f}")

    def _marker_near(self, t: float, tol_px: float = 7.0) -> Optional[Tuple[str, Event]]:
        a, b = self.vb.viewRange()[0]
        tol = (b - a) * tol_px / max(1.0, self.vb.width())
        best = None
        for sid in {r[0] for r in self.traces} | {"live"}:
            sess = self.ctx.session(sid)
            if sess is None:
                continue
            for ev in sess.events.query(int((t - tol) * 1e9) - sess.time_offset_ns, int((t + tol) * 1e9) - sess.time_offset_ns,
                                        kinds=(KIND_MARKER,)):
                d = abs(self.ctx.display_s(sid, ev.t_ns) - t)
                if d <= tol and (best is None or d < best[0]):
                    best = (d, sid, ev)
        return None if best is None else (best[1], best[2])

    # ----------------------------------------------------------------- menus
    def _context_menu(self, ev) -> None:
        ev.accept()
        t = self.vb.mapSceneToView(ev.scenePos()).x()
        menu = QtWidgets.QMenu(self)
        shape = self.annotations.hit(ev.scenePos())
        if shape is not None:
            sid_a, ann = shape
            menu.addAction(f"Annotation “{(ann.label or ann.data.get('shape', '')).splitlines()[0][:40]}”").setEnabled(False)
            if ann.data.get("shape") != "ruler":
                menu.addAction("Edit text…", lambda: self.annotations.edit_text(sid_a, ann))
            cmenu = menu.addMenu("Colour")
            from ..annotations import COLORS
            for cname, chex in COLORS:
                cmenu.addAction(cname, lambda h=chex: self.annotations.set_color(sid_a, ann, h))
            menu.addAction("Delete annotation", lambda: self.annotations.delete(sid_a, ann))
            menu.addSeparator()
        span = self._span_near(t) if shape is None else None
        if span is not None:
            sid_s, sp = span
            menu.addAction(f"Annotated selection “{sp.label.splitlines()[0][:40] if sp.label else ''}”").setEnabled(False)
            menu.addAction("Edit text and colour…", lambda: self._edit_span(sid_s, sp))
            cm = menu.addMenu("Colour")
            from ..annotations import SPAN_COLORS
            for cname, chex in SPAN_COLORS:
                act = cm.addAction(theme.dot_icon(chex), cname)
                act.setCheckable(True)
                act.setChecked((sp.color or "").lower() == chex.lower())
                act.triggered.connect(lambda _=False, h=chex: self._recolor_span(sid_s, sp, h))
            menu.addAction("Delete annotated selection", lambda: (self.ctx.session(sid_s).events.remove(sp.id), setattr(self, "_last_sig", None)))
            menu.addSeparator()
        near = self._marker_near(t)
        if near is not None:
            sid, mk = near
            menu.addAction(f"Marker “{mk.label}”").setEnabled(False)
            menu.addAction("Rename marker…", lambda: self._rename_marker(sid, mk))
            menu.addAction("Delete marker", lambda: (self.ctx.session(sid).events.remove(mk.id), setattr(self, "_last_sig", None)))
            menu.addAction("Select from here to next marker", lambda: self._select_between(sid, mk, True))
            menu.addAction("Select from previous marker to here", lambda: self._select_between(sid, mk, False))
            menu.addSeparator()
        menu.addAction("Add marker here   (M)", lambda: self.add_marker_at(t))
        if self.region.isVisible():
            menu.addAction("Annotate selection…", self._annotate_selection)
            menu.addAction("Zoom to selection", lambda: (self._stop_follow(), self._set_x(*self.region.getRegion(), pad=0.02)))
            menu.addAction("Clear selection   (Esc)", self.clear_selection)
        else:
            menu.addAction("Select the visible range", lambda: self.set_window(*self.vb.viewRange()[0]))
        menu.addAction("Select time here (find nearest UART lines)", lambda: self.set_selected_time(t, emit=True, popup=True))
        if self.ctx.playback_session in {r[0] for r in self.traces}:
            menu.addAction("Set playhead here", lambda: self._set_playhead(t))
        menu.addSeparator()
        menu.addAction("Fit all data   (F)", self.fit_all)
        la = menu.addAction("Log Y   (L)")
        la.setCheckable(True)
        la.setChecked(self.log_y)
        la.triggered.connect(lambda on: self.act_log.setChecked(on))
        aa = menu.addAction("Auto-Y   (Y)")
        aa.setCheckable(True)
        aa.setChecked(self.auto_y)
        aa.triggered.connect(lambda on: self.act_auto_y.setChecked(on))
        fa = menu.addAction("Follow live")
        fa.setCheckable(True)
        fa.setChecked(self.follow)
        fa.triggered.connect(lambda on: (self._keep_zoom() if on and not self.follow else None, self.act_follow.setChecked(on)))
        menu.addSeparator()
        menu.addAction("Copy time under cursor", lambda: QtWidgets.QApplication.clipboard().setText(f"{t:.9f}"))
        am = menu.addMenu("Annotate")
        self.annotations.fill_menu(am)
        menu.addAction("Copy chart image to clipboard   (Ctrl+Alt+C)", self.copy_image)
        menu.addAction("Save chart image…   (Ctrl+Alt+S)", self.save_image)
        menu.addAction("Export visible range (envelope CSV)…", lambda: self.export_view("envelope"))
        menu.addAction("Export selection or view (raw CSV)…", lambda: self.export_view("raw"))
        menu.exec(ev.screenPos().toPoint())

    def _set_playhead(self, t: float) -> None:
        self.ctx.playhead_s = t
        self.ctx.playhead_changed.emit()

    def _rename_marker(self, sid: str, mk: Event) -> None:
        text, ok = QtWidgets.QInputDialog.getText(self, "Rename marker", "Label:", text=mk.label)
        if ok:
            self.ctx.session(sid).events.update(mk.id, label=text)
            self._last_sig = None

    def _select_between(self, sid: str, mk: Event, forward: bool) -> None:
        sess = self.ctx.session(sid)
        marks = sess.events.all((KIND_MARKER,))
        idx = next((i for i, e in enumerate(marks) if e.id == mk.id), None)
        if idx is None:
            return
        other = idx + 1 if forward else idx - 1
        if 0 <= other < len(marks):
            a, b = sorted((self.ctx.display_s(sid, mk.t_ns), self.ctx.display_s(sid, marks[other].t_ns)))
            self.set_window(a, b)
        else:
            self.ctx.status_message.emit("No further marker in that direction")

    def _annotate_selection(self) -> None:
        from ..annotations import SPAN_COLOR, SpanNoteDialog
        prefs = self.ctx.settings.prefs
        dlg = SpanNoteDialog(self, color=prefs.get("span_color", SPAN_COLOR))
        if dlg.exec() != QtWidgets.QDialog.DialogCode.Accepted or not dlg.values()[0]:
            return
        text, color = dlg.values()
        prefs["span_color"] = color                                          # the next annotated selection starts with this colour
        a, b = self.region.getRegion()
        sid = self.traces[0][0] if self.traces else "live"
        sess = self.ctx.session(sid) or self.ctx.live
        sess.events.add(Event(t_ns=int(self.ctx.session_ns(sid, a)), t_end_ns=int(self.ctx.session_ns(sid, b)),
                              kind=KIND_ANNOTATION, label=text, color=color))
        self._last_sig = None

    def _span_near(self, t: float) -> Optional[Tuple[str, Event]]:
        """The annotated selection (shaded span) under time ``t`` - the narrowest one if several overlap."""
        best = None
        for sid in {r[0] for r in self.traces} | {"live"}:
            sess = self.ctx.session(sid)
            if sess is None:
                continue
            for ev in sess.events.all((KIND_ANNOTATION,)):
                if ev.t_end_ns is None or ev.data.get("shape"):
                    continue
                a, b = self.ctx.display_s(sid, ev.t_ns), self.ctx.display_s(sid, ev.t_end_ns)
                if a <= t <= b and (best is None or b - a < best[0]):
                    best = (b - a, sid, ev)
        return None if best is None else (best[1], best[2])

    def _edit_span(self, sid: str, ev: Event) -> None:
        from ..annotations import SpanNoteDialog
        dlg = SpanNoteDialog(self, ev.label, ev.color or "#5ad17a", "Edit annotated selection")
        if dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted and dlg.values()[0]:
            self.ctx.session(sid).events.update(ev.id, label=dlg.values()[0], color=dlg.values()[1])
            self._last_sig = None

    def _recolor_span(self, sid: str, ev: Event, color: str) -> None:
        self.ctx.session(sid).events.update(ev.id, color=color)
        self._last_sig = None

    def export_view(self, mode: str) -> None:
        refs = self._valid_traces()
        if not refs:
            return
        ref = refs[0]
        if len(refs) > 1:
            names = [self.ctx.source_name(r) for r in refs]
            name, ok = QtWidgets.QInputDialog.getItem(self, "Export", "Trace:", names, 0, False)
            if not ok:
                return
            ref = refs[names.index(name)]
        stream = self.ctx.stream(ref)
        a, b = self.region.getRegion() if self.region.isVisible() else self.vb.viewRange()[0]
        t0, t1 = self.ctx.session_ns(ref[0], a), self.ctx.session_ns(ref[0], b)
        est = int((t1 - t0) / 1e9 * stream.rate_hz)
        if mode == "raw" and est > 20_000_000:
            if QtWidgets.QMessageBox.question(self, "Large export",
                                              f"This writes about {est:,} rows. Continue?") != QtWidgets.QMessageBox.StandardButton.Yes:
                return
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Export power data", f"{stream.name}_{mode}.csv", "CSV (*.csv)")
        if not path:
            return
        self.status_lbl.setText("Exporting…")
        run_task(lambda cancel, prog: export_power_csv(stream, t0, t1, path, mode=mode, cancel=cancel, progress=prog),
                 on_done=lambda n: self.status_lbl.setText(f"Exported {n:,} rows to {path}"),
                 on_fail=lambda e: QtWidgets.QMessageBox.warning(self, "Export failed", e))

    # ------------------------------------------------------------------ redraw
    def _display_frozen(self) -> bool:
        """Frozen by this chart's Freeze toggle, or globally ("paused monitoring") while it shows live data."""
        return self.paused or (self.ctx.display_paused and any(r[0] == "live" for r in self.traces))

    def refresh(self) -> None:
        if self._display_frozen() or not self.isVisible():
            self._expire_popup()
            return
        self._expire_popup()
        traces = self._valid_traces()
        self._sync_logic_action(traces)
        self.tick_selection_stats(tuple(self.ctx.stream(r).version for r in traces))
        # follow live data / playback
        if self.follow and traces:
            head = None
            if self.ctx.playback_session in {r[0] for r in traces} and self.ctx.playhead_s is not None:
                ph = self.ctx.playhead_s
                head = ph + self.follow_window_s * 0.2
            else:
                ext = self._data_extent()
                if ext:
                    head = ext[1] + self.follow_window_s * 0.03
            if head is not None:
                self._set_x(head - self.follow_window_s, head)
        if self.ctx.playhead_s is not None and self.ctx.playback_session in {r[0] for r in traces}:
            self.play_line.setPos(self.ctx.playhead_s)
            self.play_line.setVisible(True)
        else:
            self.play_line.setVisible(False)
        x0, x1 = self.vb.viewRange()[0]
        sig = (self._view_dirty, round(x0, 9), round(x1, 9), self.vb.width() // 4, self.log_y, self.show_logic,
               tuple((r, self.ctx.stream(r).version) for r in traces),
               tuple(self.ctx.session(s).events.version for s in {r[0] for r in traces} | {"live"} if self.ctx.session(s)),
               len(self.ctx.peaks), tuple(self.logic_channels), tuple(sorted(self.event_kinds)))
        if not self._view_dirty and sig == self._last_sig:
            return
        self._view_dirty = False
        self._last_sig = sig
        self._redraw(traces, x0, x1)

    def _expire_popup(self) -> None:
        if self.popup.isVisible() and time.time() > self._popup_expire:
            self.popup.hide()

    def _redraw(self, traces: List[SourceRef], x0: float, x1: float) -> None:
        w = max(x1 - x0, 1e-9)
        width_px = max(200, int(self.vb.width()))
        max_pts = max(50, int(width_px * float(self.ctx.settings.prefs.get("chart_points_per_px", 1.0))
                              / max(1.0, self.ctx.display_factor)))
        wall0 = self._clock_wall0()
        self.axis_x.set_clock(self.time_mode, wall0)
        self.axis_x2.set_clock(self.time_mode, wall0)
        ylo, yhi = math.inf, -math.inf
        n_cols = 0
        for ref in self._items:
            items = self._items[ref]
            stream = self.ctx.stream(ref)
            if stream is None:
                continue
            off = self.ctx.session(ref[0]).time_offset_ns
            envs = stream.query_envelope((x0 - 0.05 * w) * 1e9 - off, (x1 + 0.05 * w) * 1e9 - off, max_pts)
            vis = ref not in self.hidden
            if not envs or not vis:
                items["band"].setData([], [])
                items["mean"].setData([], [])
                continue
            band_x, band_y, mean_x, mean_y = [], [], [], []
            for env in envs:
                t = (env.t_ns + off) / 1e9
                mn, mx, mean = env.mn, env.mx, env.mean
                if self.log_y:
                    mn, mx, mean = (np.log10(np.maximum(a, LOG_FLOOR_UA)) for a in (mn, mx, mean))
                n_cols += len(t)
                if env.samples_per_point > 1.5:
                    ok = np.isfinite(mn) & np.isfinite(mx)
                    tt = t[ok]
                    band_x.append(np.repeat(tt, 2))
                    band_y.append(np.column_stack((mn[ok], mx[ok])).ravel())
                mean_x.append(t)
                mean_y.append(mean)
                mean_x.append(np.array([np.nan]))
                mean_y.append(np.array([np.nan]))
                vmask = (t >= x0) & (t <= x1)
                if vmask.any():
                    lo = np.nanmin(mn[vmask]) if np.isfinite(mn[vmask]).any() else math.inf
                    hi = np.nanmax(mx[vmask]) if np.isfinite(mx[vmask]).any() else -math.inf
                    ylo, yhi = min(ylo, float(lo)), max(yhi, float(hi))
            if band_x:
                items["band"].setData(np.concatenate(band_x), np.concatenate(band_y), connect="pairs")
            else:
                items["band"].setData([], [])
            items["mean"].setData(np.concatenate(mean_x), np.concatenate(mean_y), connect="finite")
        if self.auto_y and ylo < yhi:
            pad = (yhi - ylo) * 0.08 or max(abs(yhi) * 0.1, 0.1)
            lo, hi = ylo - pad, yhi + pad
            if not self.log_y and ylo >= 0:
                lo = max(0.0, lo)
            self.vb.setYRange(float(lo), float(hi), padding=0)
        self._draw_overlays(traces, x0, x1)
        if self.show_logic:
            self._draw_logic(x0, x1, max_pts)
        self._status_n += 1
        if self._status_n % 6 == 0:
            self._update_status(traces, n_cols, x0, x1)
        if self.ctx.active_chart is None:
            self.ctx.active_chart = self             # the first chart drawn feeds the Analysis panel until another is used
        if self.ctx.active_chart is self and not (self.ctx.selection and self.ctx.selection.explicit and self.ctx.selection.origin is self):
            self.ctx.update_view_selection(Selection(list(traces), x0, x1, explicit=False, origin=self))

    def _update_status(self, traces, n_cols, x0, x1) -> None:
        bits = [f"view {format_quantity(x1 - x0, 's', 4)}"]
        losses = 0
        for ref in traces:
            st = self.ctx.stream(ref)
            off = self.ctx.session(ref[0]).time_offset_ns
            losses += sum(1 for l in list(st.losses) if l.t_end_ns + off >= x0 * 1e9 and l.t_start_ns + off <= x1 * 1e9)
        if losses:
            bits.append(f'<span style="color:{WARN}">{losses} data-loss interval(s) in view (shaded)</span>')
        if self.log_y:
            bits.append("log axis")
        self.status_lbl.setText(" · ".join(bits))

    def _draw_overlays(self, traces: List[SourceRef], x0: float, x1: float) -> None:
        # ---- data-loss intervals
        for it in self._loss_items:
            self.plot.removeItem(it)
        self._loss_items.clear()
        n = 0
        for ref in traces:
            st = self.ctx.stream(ref)
            off = self.ctx.session(ref[0]).time_offset_ns
            for l in list(st.losses):
                a, b = (l.t_start_ns + off) / 1e9, (l.t_end_ns + off) / 1e9
                if b < x0 or a > x1:
                    continue
                col = ERR if l.exact else WARN
                r = pg.LinearRegionItem((a, max(b, a + (x1 - x0) / 800)), movable=False, brush=qcolor(col, 60 if l.exact else 45),
                                        pen=pg.mkPen(qcolor(col, 140)))
                r.setZValue(5)
                r.setToolTip(f"{l.n_samples:,} samples lost ({'exact' if l.exact else 'estimated from timing, position uncertain'})")
                self.plot.addItem(r, ignoreBounds=True)
                self._loss_items.append(r)
                n += 1
                if n > 150:
                    break
        # ---- events
        wanted: Dict[int, Tuple[str, Event, float, Optional[float]]] = {}
        for sid in {r[0] for r in traces} | ({"live"} if not traces else set()):
            sess = self.ctx.session(sid)
            if sess is None:
                continue
            off = sess.time_offset_ns
            for ev in sess.events.query(int(x0 * 1e9) - off, int(x1 * 1e9) - off, kinds=self.event_kinds, limit=400):
                if ev.data.get("shape"):                    # drawn annotations are handled by the AnnotationLayer
                    continue
                wanted[(hash((sid, ev.id)))] = (sid, ev, (ev.t_ns + off) / 1e9,
                                                None if ev.t_end_ns is None else (ev.t_end_ns + off) / 1e9)
        for key in list(self._event_items):
            if key not in wanted:
                for it in self._event_items.pop(key):
                    self.plot.removeItem(it)
        n_labels = sum(1 for v in wanted.values() if v[1].kind == KIND_MARKER)
        for key, (sid, ev, t, t_end) in wanted.items():
            col = ev.color or "#ffd23f"
            if key in self._event_items and self._event_sig.get(key) != (col, ev.label):     # recoloured / renamed: draw anew
                for it in self._event_items.pop(key):
                    self.plot.removeItem(it)
            self._event_sig[key] = (col, ev.label)
            if key in self._event_items:
                its = self._event_items[key]
                if t_end is None:
                    its[0].setPos(t)
                else:
                    its[0].setRegion((t, t_end))
                continue
            if t_end is not None:
                reg = pg.LinearRegionItem((t, t_end), movable=False, brush=qcolor(col, 35), pen=pg.mkPen(qcolor(col, 120)))
                reg.setZValue(4)
                txt = pg.TextItem(ev.label, color=col, anchor=(0, 0), fill=(20, 23, 28, 160))
                txt.setZValue(30)
                self.plot.addItem(reg, ignoreBounds=True)
                self.plot.addItem(txt, ignoreBounds=True)
                self._event_items[key] = [reg, txt]
            else:
                show_label = ev.kind == KIND_MARKER and n_labels <= 40 or ev.kind != KIND_PATTERN and len(wanted) <= 30
                line = pg.InfiniteLine(pos=t, angle=90, movable=ev.kind == KIND_MARKER,
                                       pen=pg.mkPen(qcolor(col, 190), width=1.2, style=Qt.PenStyle.DotLine if ev.kind == KIND_PATTERN else Qt.PenStyle.SolidLine),
                                       label=ev.label if show_label else None,
                                       labelOpts={"position": 0.96, "color": col, "movable": False, "fill": (20, 23, 28, 160)})
                line.setZValue(30)
                line.setToolTip(f"{ev.kind}: {ev.label}")
                if ev.kind == KIND_MARKER:
                    line.sigPositionChangeFinished.connect(lambda l, s=sid, e=ev: self._marker_moved(s, e, l))
                self.plot.addItem(line, ignoreBounds=True)
                self._event_items[key] = [line]
        self._pin_event_labels()
        self.annotations.rebuild()
        # ---- peaks reported by the Analysis panel
        if self.show_peaks:
            xs, ys = [], []
            for ref in traces:
                for pk in self.ctx.peaks.get(ref, [])[:20000]:
                    t = self.ctx.display_s(ref[0], pk.t_peak_ns)
                    if x0 <= t <= x1:
                        xs.append(t)
                        v = pk.peak_ua
                        ys.append(math.log10(max(v, LOG_FLOOR_UA)) if self.log_y else v)
            self.peak_scatter.setData(x=xs[:3000], y=ys[:3000])
        else:
            self.peak_scatter.setData(x=[], y=[])

    def _pin_event_labels(self, *_a) -> None:
        """The name of a time span (an event with an end) is drawn at the TOP of the plot, at the span's left edge or - when
        that is scrolled out of view - at the left edge of the view, so it never sinks to the bottom or disappears with zoom."""
        (xr, yr) = self.vb.viewRange()
        for its in self._event_items.values():
            if len(its) != 2:
                continue
            reg, txt = its
            t0, t1 = reg.getRegion()
            txt.setPos(min(max(t0, xr[0]), t1), yr[1])

    def _marker_moved(self, sid: str, ev: Event, line) -> None:
        sess = self.ctx.session(sid)
        if sess is not None:
            sess.events.update(ev.id, t_ns=int(self.ctx.session_ns(sid, line.value())))

    # ------------------------------------------------------------------- logic lanes
    def _draw_logic(self, x0: float, x1: float, max_pts: int) -> None:
        for it in self._logic_items:
            self.logic_plot.removeItem(it)
        self._logic_items.clear()
        streams = {c: self.ctx.stream((c[0], c[1])) for c in self.logic_channels}
        chans = [c for c, st in streams.items() if st is not None and st.with_logic]
        n = len(chans)
        if n == 0:
            return
        self.logic_plot.setYRange(-0.2, n + 0.1, padding=0)
        w = x1 - x0
        for j, (sid, src, ch) in enumerate(chans):
            stream = self.ctx.stream((sid, src))
            off = self.ctx.session(sid).time_offset_ns
            lane = n - 1 - j
            col = self.ctx.source_color((sid, src))
            bit = 1 << ch
            cols = stream.logic_columns((x0 - 0.02 * w) * 1e9 - off, (x1 + 0.02 * w) * 1e9 - off, max_pts)
            xs, ys, vx, vy = [], [], [], []
            for c in cols:
                t = (c["t"] + off) / 1e9
                lo = ((c["lo"] & bit) != 0).astype(np.float64)
                hi = ((c["hi"] & bit) != 0).astype(np.float64)
                if c["raw"]:
                    xx = np.repeat(t, 2)[1:]
                    yy = np.repeat(lo, 2)[:-1]
                else:
                    xx, yy = t, lo
                    tog = (hi - lo) > 0
                    if tog.any():
                        tt = t[tog]
                        vx.append(np.repeat(tt, 2))
                        vy.append(np.tile([lane, lane + 0.8], len(tt)))
                xs.append(xx)
                ys.append(lane + 0.8 * yy)
                xs.append(np.array([np.nan]))
                ys.append(np.array([np.nan]))
            if xs:
                line = pg.PlotCurveItem(np.concatenate(xs), np.concatenate(ys), pen=pg.mkPen(col, width=1.2), connect="finite")
                self.logic_plot.addItem(line)
                self._logic_items.append(line)
            if vx:
                v = pg.PlotCurveItem(np.concatenate(vx), np.concatenate(vy), pen=pg.mkPen(col, width=1.2), connect="pairs")
                self.logic_plot.addItem(v)
                self._logic_items.append(v)
            lbl = pg.TextItem(f"{self.ctx.source_name((sid, src))} D{ch}", color=col, anchor=(0, 0.5))
            lbl.setPos(x0 + 0.003 * w, lane + 0.4)
            self.logic_plot.addItem(lbl)
            self._logic_items.append(lbl)

    # -------------------------------------------------------------- persistence
    def to_config(self) -> Dict:
        cfg = super().to_config()
        cfg.update(traces=[list(r) for r in self.traces if r[0] == "live"], follow=self.follow,
                   follow_window_s=self.follow_window_s, auto_y=self.auto_y, log_y=self.log_y, time_mode=self.time_mode,
                   toolbar=self.header.isVisible(),
                   show_logic=self.show_logic, logic=[list(c) for c in self.logic_channels if c[0] == "live"],
                   event_kinds=sorted(self.event_kinds), show_peaks=self.show_peaks,
                   auto_live=getattr(self, "_auto_live", True), trace_styles=self.trace_styles)
        self.stats_to_config(cfg)
        if not self.follow:
            a, b = self.vb.viewRange()[0]
            cfg["x_range"] = [a, b]
        return cfg

    def apply_config(self, cfg: Dict) -> None:
        super().apply_config(cfg)
        if "traces" in cfg:
            self.traces = [tuple(r) for r in cfg["traces"] if self.ctx.session(r[0]) is not None]
            self._auto_live = bool(cfg.get("auto_live", True))
            self._rebuild_items()
        self.trace_styles = {str(k): dict(v) for k, v in (cfg.get("trace_styles") or {}).items() if isinstance(v, dict)}
        for ref in self.traces:
            self._apply_style(ref)
        self._update_legend()
        self.follow_window_s = float(cfg.get("follow_window_s", self.ctx.live_window_s))
        self.time_mode = cfg.get("time_mode", "wall")
        self.header.setVisible(bool(cfg.get("toolbar", True)))
        self.act_follow.setChecked(bool(cfg.get("follow", True)))
        self.follow = self.act_follow.isChecked()
        self.act_auto_y.setChecked(bool(cfg.get("auto_y", True)))
        self.act_log.setChecked(bool(cfg.get("log_y", False)))
        self.logic_channels = [tuple(c) for c in cfg.get("logic", [])]
        self.act_logic.setChecked(bool(cfg.get("show_logic", False)))
        self.event_kinds = set(cfg.get("event_kinds", self.EVENT_KINDS))
        self.show_peaks = bool(cfg.get("show_peaks", True))
        self.stats_from_config(cfg)
        if not self.follow and cfg.get("x_range"):
            self._set_x(*cfg["x_range"])

    def cleanup(self) -> None:
        super().cleanup()
        self.annotations.cleanup()
        b = self.ctx.bus
        for sig, slot in ((b.range_changed, self._on_range), (b.cursor_moved, self._on_cursor),
                          (b.time_selected, self._on_time), (b.window_selected, self._on_window),
                          (self.ctx.navigate, self._on_navigate),
                          (self.ctx.live_window_changed, self._on_live_window),
                          (self.ctx.peaks_changed, self._on_peaks_changed)):
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
        if self.ctx.active_chart is self:
            self.ctx.active_chart = None
