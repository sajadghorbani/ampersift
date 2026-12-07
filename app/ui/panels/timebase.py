"""Base for panels whose X axis is the shared session timeline (histogram, logic signals).

Provides: wall-clock axis, follow (live window / playhead), zoom & pan, and everything needed to stay in step with
the sync group - range, cursor, selected time, selected window, playhead.
"""
from __future__ import annotations

from typing import List, Optional, Tuple

import pyqtgraph as pg
from PyQt6 import QtCore, QtWidgets

from ..axes import TimeAxis
from ..chartkit import SelectionStatsMixin, fill_time_axis_menu, fill_window_menu
from ..context import AppContext, Selection
from ..theme import ACCENT, GREEN, PANEL, qcolor
from ..exportimg import paint_graphics_layout
from ..widgets import LeaveFilter
from .base import Panel
from .power_chart import ChartViewBox

Qt = QtCore.Qt
MIN_SPAN_S = 2e-5


class TimeAxisPanel(SelectionStatsMixin, Panel):
    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None, y_axis_class=None) -> None:
        super().__init__(ctx, panel_id)
        self.follow = True
        self.follow_window_s = ctx.live_window_s
        self.time_mode = "wall"
        self._dirty = True
        self._last_sig = None
        self._applying = False
        self.glw = pg.GraphicsLayoutWidget()
        self.glw.setBackground(PANEL)
        self.axis_x = TimeAxis("bottom")
        self.axis_y = (y_axis_class or pg.AxisItem)("left")
        from ..axes import _style_axis
        _style_axis(self.axis_y)
        self.vb = ChartViewBox()
        self.vb.setMenuEnabled(False)
        self.vb.setMouseEnabled(x=True, y=False)
        self.plot = self.glw.addPlot(viewBox=self.vb, axisItems={"left": self.axis_y, "bottom": self.axis_x})
        self.plot.hideButtons()
        self.plot.showGrid(x=True, y=True, alpha=0.10)
        self.axis_y.setWidth(58)
        self.vb.setXRange(0, 10, padding=0)
        pen = pg.mkPen(qcolor("#9fb3d6", 170), width=1, style=Qt.PenStyle.DashLine)
        self.cursor_line = pg.InfiniteLine(angle=90, movable=False, pen=pen)
        self.sel_line = pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen("#ffffff", width=1.3))
        self.play_line = pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen(GREEN, width=1.5))
        self.region = pg.LinearRegionItem(movable=False, brush=qcolor(ACCENT, 40), pen=pg.mkPen(ACCENT, width=1))
        for it in (self.cursor_line, self.sel_line, self.play_line, self.region):
            it.setZValue(50)
            it.setVisible(False)
            self.plot.addItem(it, ignoreBounds=True)
        self.body = QtWidgets.QHBoxLayout()
        self.body.setContentsMargins(0, 0, 0, 0)
        self.body.setSpacing(0)
        self.body.addWidget(self.glw, 1)
        self._root.addLayout(self.body, 1)
        self.init_selection_stats()
        # the options every time chart has (the toolbar is optional: they are all in the card menu)
        self.add_action("Fit", "Fit all data", self.fit_all)
        self.add_state_toggle("Follow live", "Keep the newest data (or the playhead) in view at the zoom the chart has now",
                              lambda: self.follow, self.set_follow)
        self.add_menu_button("Window ▾", lambda m: fill_window_menu(m, self.follow_window_s, self.set_time_range),
                             "The length of the live window", menu_text="Window", toolbar=False)
        self.add_menu_button("Time axis ▾", lambda m: fill_time_axis_menu(m, self.time_mode, self.set_time_mode),
                             "Wall-clock time or seconds since the session started", menu_text="Time axis", toolbar=False)

        self.vb.sigXRangeChanged.connect(lambda *_: setattr(self, "_dirty", True))
        self.vb.sigRangeChangedManually.connect(self._manual_range)
        self.plot.scene().sigMouseMoved.connect(self._mouse_moved)
        self.plot.scene().sigMouseClicked.connect(self._mouse_clicked)
        self.vb.sigSelectDrag.connect(self._select_drag)
        self._leave = LeaveFilter(self.glw.viewport(), self._mouse_left)
        ctx.bus.range_changed.connect(self._on_range)
        ctx.bus.cursor_moved.connect(self._on_cursor)
        ctx.bus.time_selected.connect(self._on_time)
        ctx.bus.window_selected.connect(self._on_window)
        ctx.live_window_changed.connect(self._on_live_window)
        ctx.navigate.connect(self._on_navigate)

    def image_widget(self) -> QtWidgets.QWidget:
        return self.glw

    def image_body(self):
        return lambda p, scale: paint_graphics_layout(p, self.glw, scale)

    # ------------------------------------------------------------ hooks for subclasses
    def session_ids(self) -> List[str]:
        return ["live"]

    def data_version(self) -> tuple:
        return ()

    def redraw(self, x0: float, x1: float) -> None:
        pass

    # ------------------------------------------------------------------- time helpers
    def wall0(self) -> float:
        sids = self.session_ids()
        sess = self.ctx.session(sids[0]) if sids else None
        sess = sess or self.ctx.live
        return (sess.clock.t0_wall_ns + sess.time_offset_ns) / 1e9

    def _extent(self) -> Optional[Tuple[float, float]]:
        lo = hi = None
        for sid in self.session_ids():
            sess = self.ctx.session(sid)
            ext = sess.time_extent() if sess else None
            if ext:
                a, b = self.ctx.display_s(sid, ext[0]), self.ctx.display_s(sid, ext[1])
                lo = a if lo is None else min(lo, a)
                hi = b if hi is None else max(hi, b)
        return None if lo is None else (lo, hi)

    def _frozen(self) -> bool:
        return self.ctx.display_paused and "live" in self.session_ids()

    def _set_x(self, a: float, b: float, pad: float = 0.0) -> None:
        self._applying = True
        try:
            self.vb.setXRange(a, b, padding=pad)
        finally:
            self._applying = False
        self._dirty = True

    def _stop_follow(self) -> None:
        self.follow = False

    def set_follow(self, on: bool) -> None:
        """The *Follow live* choice (card menu): switching it on keeps the zoom the chart has - the length of time on screen becomes the follow
        window - and only scrolls to the newest data; it does not jump back to the window the chart had before it was zoomed."""
        on = bool(on)
        if on and not self.follow:
            a, b = self.vb.viewRange()[0]
            if b - a >= MIN_SPAN_S:
                self.follow_window_s = float(b - a)
        self.follow = on
        self._dirty = True

    def set_time_mode(self, mode: str) -> None:
        self.time_mode = mode
        self._last_sig = None
        self._dirty = True

    # ------------------------------------------------------------------ the selected window
    def selection_window(self) -> Optional[Tuple[float, float]]:
        return tuple(self.region.getRegion()) if self.region.isVisible() else None

    def select_visible(self) -> None:
        a, b = self.vb.viewRange()[0]
        self._select_drag(a, b, True)

    def zoom_to_selection(self) -> None:
        win = self.selection_window()
        if win is not None:
            self._stop_follow()
            self._set_x(win[0], win[1], pad=0.02)

    def clear_selection(self) -> None:
        self.region.setVisible(False)
        self.sel_line.setVisible(False)
        if self.sync_group:
            self.ctx.bus.emit_window(self.sync_group, float("nan"), float("nan"), self)
        cur = self.ctx.selection
        if cur is not None and cur.origin is self:
            self.ctx.selection = None
            self.ctx.selection_changed.emit()
        self.update_selection_stats()

    def fit_all(self) -> None:
        ext = self._extent()
        self._stop_follow()
        if ext and ext[1] > ext[0]:
            self._set_x(ext[0], ext[1], pad=0.02)

    def set_time_range(self, seconds: Optional[float]) -> None:
        if seconds is None:
            self.fit_all()
            return
        self.follow_window_s = float(seconds)
        if "live" in self.session_ids() or self.ctx.playback_session in self.session_ids():
            self.follow = True
        else:
            ext = self._extent()
            if ext:
                self._stop_follow()
                self._set_x(ext[0], min(ext[1], ext[0] + seconds))
        self._dirty = True

    def _on_live_window(self, seconds: float) -> None:
        self.follow_window_s = float(seconds)
        self._dirty = True

    # ----------------------------------------------------------------------- sync
    def _manual_range(self, *_a) -> None:
        self.ctx.active_chart = self.ctx.active_chart            # (charts own the analysis selection)
        self.follow = False
        a, b = self.vb.viewRange()[0]
        if b - a < MIN_SPAN_S:
            c = (a + b) / 2
            a, b = c - MIN_SPAN_S / 2, c + MIN_SPAN_S / 2
            self._set_x(a, b)
        if self.sync_group:
            self.ctx.bus.emit_range(self.sync_group, a, b, self)

    def _on_range(self, group: str, a: float, b: float, origin) -> None:
        if origin is self or not self.in_group(group):
            return
        self.follow = False
        self._set_x(a, b)

    def _on_navigate(self, t_s: float, session_id: str) -> None:
        if session_id in self.session_ids():
            a, b = self.vb.viewRange()[0]
            self.follow = False
            self._set_x(t_s - (b - a) / 2, t_s + (b - a) / 2)
            self._show_selected(t_s)

    def _in_plot(self, scene_pos) -> bool:
        return self.vb.sceneBoundingRect().contains(scene_pos)

    def _mouse_moved(self, scene_pos) -> None:
        if not self._in_plot(scene_pos):
            return
        t = self.vb.mapSceneToView(scene_pos).x()
        self._show_cursor(t)
        if self.sync_group:
            self.ctx.bus.emit_cursor(self.sync_group, t, self)

    def _mouse_clicked(self, ev) -> None:
        if ev.button() != Qt.MouseButton.LeftButton or not self._in_plot(ev.scenePos()):
            return
        t = self.vb.mapSceneToView(ev.scenePos()).x()
        self._show_selected(t)
        if self.sync_group:
            self.ctx.bus.emit_time(self.sync_group, t, self)

    def _mouse_left(self) -> None:
        self._show_cursor(None)
        if self.sync_group:
            self.ctx.bus.emit_cursor(self.sync_group, float("nan"), self)

    def _select_drag(self, a: float, b: float, finished: bool) -> None:
        """Shift-drag selects a window, exactly like on the current chart (shared with every card in the group)."""
        self.region.setRegion((a, b))
        self.region.setVisible(True)
        if finished:
            sids = set(self.session_ids())
            refs = [r for r in self.ctx.all_power_refs() if r[0] in sids]
            self.ctx.set_selection(Selection(refs, a, b, explicit=True, origin=self))
            if self.sync_group:
                self.ctx.bus.emit_window(self.sync_group, a, b, self)
            self.update_selection_stats()

    def _show_cursor(self, t: Optional[float]) -> None:
        if t is None or t != t:
            self.cursor_line.setVisible(False)
            return
        self.cursor_line.setPos(t)
        self.cursor_line.setVisible(True)

    def _show_selected(self, t: float) -> None:
        self.sel_line.setPos(t)
        self.sel_line.setVisible(True)

    def _on_cursor(self, group: str, t: float, origin) -> None:
        if origin is not self and self.in_group(group):
            self._show_cursor(None if t != t else t)

    def _on_time(self, group: str, t: float, origin) -> None:
        if origin is not self and self.in_group(group):
            self._show_selected(t)

    def _on_window(self, group: str, a: float, b: float, origin) -> None:
        if origin is not self and self.in_group(group):
            if a != a:
                self.region.setVisible(False)
            else:
                self.region.setRegion((a, b))
                self.region.setVisible(True)
            self.update_selection_stats()

    # --------------------------------------------------------------------- refresh
    def refresh(self) -> None:
        if not self.isVisible() or self._frozen():
            return
        self.tick_selection_stats(self.data_version())
        sids = self.session_ids()
        if self.follow:
            head = None
            if self.ctx.playback_session in sids and self.ctx.playhead_s is not None:
                head = self.ctx.playhead_s + self.follow_window_s * 0.2
            else:
                ext = self._extent()
                if ext:
                    head = ext[1] + self.follow_window_s * 0.03
            if head is not None:
                self._set_x(head - self.follow_window_s, head)
        if self.ctx.playhead_s is not None and self.ctx.playback_session in sids:
            self.play_line.setPos(self.ctx.playhead_s)
            self.play_line.setVisible(True)
        else:
            self.play_line.setVisible(False)
        x0, x1 = self.vb.viewRange()[0]
        sig = (round(x0, 6), round(x1, 6), self.vb.width() // 6, self.data_version(), self.time_mode)
        if not self._dirty and sig == self._last_sig:
            return
        self._dirty = False
        self._last_sig = sig
        wall0 = self.wall0()
        self.axis_x.set_clock(self.time_mode, wall0)
        self.redraw(x0, x1)

    def to_config(self):
        cfg = super().to_config()
        cfg.update(follow=self.follow, follow_window_s=self.follow_window_s, time_mode=self.time_mode,
                   toolbar=self.header.isVisible())
        return self.stats_to_config(cfg)

    def apply_config(self, cfg) -> None:
        super().apply_config(cfg)
        self.follow = bool(cfg.get("follow", True))
        self.follow_window_s = float(cfg.get("follow_window_s", self.ctx.live_window_s))
        self.time_mode = cfg.get("time_mode", "wall")
        self.header.setVisible(bool(cfg.get("toolbar", False)))
        self.stats_from_config(cfg)

    def cleanup(self) -> None:
        super().cleanup()
        b = self.ctx.bus
        for sig, slot in ((b.range_changed, self._on_range), (b.cursor_moved, self._on_cursor),
                          (b.time_selected, self._on_time), (b.window_selected, self._on_window),
                          (self.ctx.live_window_changed, self._on_live_window), (self.ctx.navigate, self._on_navigate)):
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
