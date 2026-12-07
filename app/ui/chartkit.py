"""What every card that draws a line over time shares: the statistics of a selected window, the bar that shows them, and the entries of the
card menu that choose how the time axis behaves.

* ``analysis.window_stats.window_stats`` is the one place that turns readings into n / last / min / max / mean / σ / RMS / median / pk-pk / rate (the Signal
  Statistics card, ``ChannelData.stats`` and the selection read-outs all use it).
* ``StatsBar`` is the quiet line (the look of the status line of the current chart) under a chart that says what the selected window holds.
* ``SelectionStatsMixin`` gives a card the behaviour: *Selection ▸ Statistics* in its menu, the bar, and a ``selection_stat_rows`` hook the
  card fills with its own data. The current chart, the instrument chart, the logic chart, the histogram, the plot widgets and the script
  plot all use it, so a selection reads the same everywhere.
* ``fill_window_menu`` / ``fill_time_axis_menu`` are the *Window* and *Time axis* choices of every time chart.
"""
from __future__ import annotations

import html
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from PyQt6 import QtCore, QtGui, QtWidgets

from ..core.units import format_quantity, uc_to_uah
from .channels import si_split
from .theme import TEXT, TEXT_DIM

STAT_FIELDS = (("min", "min"), ("mean", "mean"), ("max", "max"), ("std", "σ"), ("pkpk", "pk-pk"))
FOLLOW_WINDOWS = (1, 2, 5, 10, 30, 60, 120, 300, 900, 3600)          # seconds: the length of the live window of a time chart
TIME_MODES = (("wall", "Wall-clock time"), ("session", "Seconds since session start"))

StatRow = Tuple[str, str, str]                                        # (label, colour, text)


# ----------------------------------------------------------------------------------------------------------------- numbers
def format_value(value: float, unit: str) -> str:
    n, u = si_split(value, unit)
    return f"{n} {u}".strip()


def format_stats(stats: Optional[Dict[str, float]], unit: str, fields: Sequence[Tuple[str, str]] = STAT_FIELDS) -> str:
    """``min 1.2 mA · mean 3.4 mA · max 5.6 mA · σ ...``"""
    if not stats:
        return "no readings"
    return " · ".join(f"{name} {format_value(stats[key], unit)}" for key, name in fields if key in stats)


def format_span(seconds: float) -> str:
    return format_quantity(seconds, "s", 4)


def power_window_text(ws) -> str:
    """The same line for a PPK2-style window (``storage.power_stream.WindowStats``: microamps, charge in microcoulombs)."""
    if ws is None or not ws.n_valid:
        return "no readings"
    return (f"min {format_quantity(ws.min_ua, 'uA', 3)} · mean {format_quantity(ws.mean_ua, 'uA', 3)} · max {format_quantity(ws.max_ua, 'uA', 3)}"
            f" · σ {format_quantity(ws.std_ua, 'uA', 3)} · charge {format_quantity(uc_to_uah(ws.charge_uc), 'uAh', 3)}")


def series_stats_dict(s) -> Optional[Dict[str, float]]:
    """``storage.series_stream.SeriesStats`` as the dict ``format_stats`` takes."""
    if s is None:
        return None
    return {"n": float(s.n), "min": float(s.min), "max": float(s.max), "mean": float(s.mean), "std": float(s.std), "pkpk": float(s.max - s.min)}


# -------------------------------------------------------------------------------------------------------------------- the bar
class StatsBar(QtWidgets.QLabel):
    """The statistics of the selected window, one line per trace, in the dim text of a card's status line. Hidden while nothing is selected."""

    def __init__(self) -> None:
        super().__init__("")
        self.setProperty("dim", True)
        self.setTextFormat(QtCore.Qt.TextFormat.RichText)
        self.setContentsMargins(6, 1, 6, 1)
        self.setWordWrap(True)
        self.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        self.setToolTip("Statistics of the selected window (Shift+drag on the chart; Selection ▸ Clear selection in the card menu)")
        self.rows: List[StatRow] = []
        self.title = ""
        self.hide()

    def show_rows(self, title: str, rows: Sequence[StatRow]) -> None:
        self.rows, self.title = list(rows), title
        if not rows:
            self.hide()
            return
        parts = [f'<span style="color:{TEXT_DIM}">{html.escape(title)}</span>']
        for label, color, text in rows:
            dot = f'<span style="color:{color}">●</span>&nbsp;' if color else ""
            name = f'<span style="color:{TEXT}">{html.escape(label)}</span>&nbsp;&nbsp;' if label else ""
            parts.append(f"{dot}{name}{html.escape(text)}")
        self.setText("<br>".join(parts))
        self.show()

    def clear(self) -> None:
        self.rows, self.title = [], ""
        self.setText("")
        self.hide()

    def plain_text(self) -> str:
        return "\n".join([self.title] + [f"{label}  {text}".strip() for label, _c, text in self.rows]) if self.rows else ""


# ----------------------------------------------------------------------------------------------------------------- the mixin
class SelectionStatsMixin:
    """Put before ``Panel`` in the bases. The card calls ``init_selection_stats()`` once its layout exists, implements ``selection_window``
    (the selected window ``(a, b)`` in the chart's own X units, or None) and ``selection_stat_rows`` and calls ``update_selection_stats()``
    whenever the selection or the data under it changes."""

    selection_title = "Selection"
    show_selection_stats = True
    selection_zoomable = True                # False: the chart has a fixed window (a plot of the last seconds): nothing to zoom to
    stats_throttle = 15                      # refresh() calls between recomputations while the selection is still being fed with data

    def init_selection_stats(self, layout: Optional[QtWidgets.QLayout] = None) -> None:
        self.show_selection_stats = True
        self.stats_bar = StatsBar()
        (layout if layout is not None else self._root).addWidget(self.stats_bar)
        self._stats_tick = 0
        self._stats_version = None
        self.add_menu_button("Selection ▾", self._selection_menu, "The statistics of the selected window, zoom to it, clear it",
                             menu_text="Selection", toolbar=False)
        if not hasattr(self, "_escape"):                                # (the current chart has its own Esc: it also stops annotating)
            QtGui.QShortcut(QtGui.QKeySequence("Escape"), self, activated=self.clear_selection,
                            context=QtCore.Qt.ShortcutContext.WidgetWithChildrenShortcut)

    # -- the card provides
    def selection_window(self) -> Optional[Tuple[float, float]]:
        return None

    def selection_stat_rows(self, a: float, b: float) -> List[StatRow]:
        return []

    def selection_span_text(self, a: float, b: float) -> str:
        return f"{self.selection_title} {format_span(b - a)}"

    def select_window(self, a: float, b: float) -> None:
        """Select the window ``a`` .. ``b`` (the chart's own X units) as a Shift+drag does."""
        self._select_drag(min(a, b), max(a, b), True)

    def selection_summary(self) -> Dict:
        """``{"window": [a, b] | None, "statistics": {trace: "min .. mean .. max .. "}}`` of the selected window, whether or not the bar shows it."""
        win = self.selection_window()
        if win is None:
            return {"window": None, "statistics": {}}
        return {"window": [float(win[0]), float(win[1])],
                "statistics": {label or "": text for label, _color, text in self.selection_stat_rows(float(win[0]), float(win[1]))}}

    def zoom_to_selection(self) -> None:
        """Hook: show the selected window across the chart (charts with a time axis implement it)."""

    def clear_selection(self) -> None:
        """Hook: forget the selected window."""

    def select_visible(self) -> None:
        """Hook: select what is on screen."""

    # -- the behaviour
    def set_selection_stats(self, on: bool) -> None:
        self.show_selection_stats = bool(on)
        self.update_selection_stats()

    def update_selection_stats(self) -> None:
        win = self.selection_window() if self.show_selection_stats else None
        if win is None or not (win[0] == win[0] and win[1] == win[1]) or win[1] <= win[0]:
            self.stats_bar.clear()
            return
        try:
            rows = self.selection_stat_rows(float(win[0]), float(win[1]))
        except Exception as exc:                                    # a card that cannot compute says so instead of failing on every drag
            rows = [("", "", f"statistics unavailable ({type(exc).__name__}: {exc})")]
        self.stats_bar.show_rows(self.selection_span_text(*win), rows)

    def tick_selection_stats(self, version=None) -> None:
        """Call from ``refresh()`` with a value that changes when the data does: a selection that reaches the newest data keeps changing."""
        self._stats_tick += 1
        if self._stats_tick % self.stats_throttle or not self.stats_bar.isVisible() or version == self._stats_version:
            return
        self._stats_version = version
        self.update_selection_stats()

    def _selection_menu(self, menu: QtWidgets.QMenu) -> None:
        a = menu.addAction("Statistics of the selection")
        a.setCheckable(True)
        a.setChecked(self.show_selection_stats)
        a.triggered.connect(lambda on: self.set_selection_stats(bool(on)))
        has = self.selection_window() is not None
        menu.addAction("Select what is on screen", self.select_visible)
        if self.selection_zoomable:
            z = menu.addAction("Zoom to the selection", self.zoom_to_selection)
            z.setEnabled(has)
        c = menu.addAction("Clear the selection", self.clear_selection)
        c.setEnabled(has)

    def stats_to_config(self, cfg: Dict) -> Dict:
        cfg["selection_stats"] = bool(self.show_selection_stats)
        return cfg

    def stats_from_config(self, cfg: Dict) -> None:
        self.show_selection_stats = bool(cfg.get("selection_stats", True))
        self.update_selection_stats()


# ------------------------------------------------------------------------------------------------------------ menu entries
def fill_window_menu(menu: QtWidgets.QMenu, current_s: float, choose: Callable[[float], None],
                     windows: Sequence[float] = FOLLOW_WINDOWS) -> None:
    """The lengths of the live window, the current one ticked."""
    for s in windows:
        a = menu.addAction(f"{s:g} s" if s < 60 else f"{s / 60:g} min")
        a.setCheckable(True)
        a.setChecked(abs(current_s - s) < 1e-9)
        a.triggered.connect(lambda _=False, v=s: choose(float(v)))


def fill_time_axis_menu(menu: QtWidgets.QMenu, current: str, choose: Callable[[str], None]) -> None:
    for key, label in TIME_MODES:
        a = menu.addAction(label)
        a.setCheckable(True)
        a.setChecked(current == key)
        a.triggered.connect(lambda _=False, k=key: choose(k))


def fill_device_menu(menu: QtWidgets.QMenu, refs: Sequence, current, name_of: Callable, choose: Callable,
                     empty_text: str = "(no devices yet)") -> None:
    """One checkable entry per device or recording (the ``Device`` choice of a card that shows one)."""
    if not refs:
        menu.addAction(empty_text).setEnabled(False)
    for r in refs:
        a = menu.addAction(name_of(r))
        a.setCheckable(True)
        a.setChecked(current is not None and (r == current or (not isinstance(r, str) and not isinstance(current, str)
                                                                 and tuple(r) == tuple(current))))
        a.triggered.connect(lambda _=False, rr=r: choose(rr))


# --------------------------------------------------------------------------------------------- plots that show the last seconds
class PlotSelectionMixin(SelectionStatsMixin):
    """Selection for a card whose plots show the last seconds (X: seconds ago) or any fixed data (X: its own units).

    Shift+drag on a plot selects a window; every plot of the card shows it as a band. ``ChartViewBox`` plots only: the plots
    are made with ``viewBox=ChartViewBox()``. For plots of the last seconds the window is kept in absolute time (``plot_clock()`` at the
    moment it was drawn), so the band slides left with the data and goes when it has left the plot."""

    selection_zoomable = False
    selection_moves = True                   # True: X is "seconds ago" (the window slides); False: X is fixed (a script's plot)

    def plot_clock(self) -> float:
        """Hook (``selection_moves``): the time the X axis is relative to now."""
        return 0.0

    def init_plot_selection(self, layout: Optional[QtWidgets.QLayout] = None) -> None:
        self._sel_abs: Optional[Tuple[float, float]] = None
        self._regions: List = []
        self.init_selection_stats(layout)

    def attach_selection(self, plot_item) -> None:
        """Make ``plot_item`` (a ``pg.PlotItem`` with a ``ChartViewBox``) take part: Shift+drag selects, the band is drawn on it."""
        import pyqtgraph as pg
        from .theme import ACCENT, qcolor
        reg = pg.LinearRegionItem(movable=False, brush=qcolor(ACCENT, 40), pen=pg.mkPen(ACCENT, width=1))
        reg.setZValue(50)
        reg.setVisible(False)
        plot_item.addItem(reg, ignoreBounds=True)
        self._regions.append(reg)
        plot_item.getViewBox().sigSelectDrag.connect(self._select_drag)
        self._show_regions()

    def reset_regions(self) -> None:
        """The plots were rebuilt (the number of channels changed): attach them again."""
        self._regions = []

    def _select_drag(self, a: float, b: float, finished: bool) -> None:
        base = self.plot_clock() if self.selection_moves else 0.0
        self._sel_abs = (base + a, base + b)
        self._show_regions()
        if finished:
            self.update_selection_stats()

    def selection_window(self) -> Optional[Tuple[float, float]]:
        if self._sel_abs is None:
            return None
        base = self.plot_clock() if self.selection_moves else 0.0
        return (self._sel_abs[0] - base, self._sel_abs[1] - base)

    def _show_regions(self) -> None:
        win = self.selection_window()
        for r in self._regions:
            r.setVisible(win is not None)
            if win is not None:
                r.setRegion(win)

    def advance_selection(self, window_s: float) -> None:
        """After a redraw of a sliding plot: move the band with the data, drop it once it has left the plot."""
        win = self.selection_window()
        if win is not None and win[1] < -window_s:
            self.clear_selection()
        else:
            self._show_regions()

    def clear_selection(self) -> None:
        self._sel_abs = None
        self._show_regions()
        self.update_selection_stats()

    def select_visible(self) -> None:
        """Select everything the plot shows."""
        self.select_all_plot()

    def select_all_plot(self) -> None:
        """Hook: select the whole plot."""
