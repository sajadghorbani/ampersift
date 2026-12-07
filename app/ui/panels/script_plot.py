"""Script Plot card: a plot of data a script sends it (``ampersift.workspace.plot``) - an oscilloscope frame against time, a spectrum, the
wake-ups on a current trace. The look of the plot widgets (docs/WIDGETS.md); the axes, titles and traces are the script's. The mouse zooms
and pans (a double click, or *Fit*, shows everything again); what the script drew is not saved with the layout, its titles are."""
from __future__ import annotations

from typing import Dict, List, Optional

import numpy as np
import pyqtgraph as pg
from PyQt6 import QtWidgets

from ...analysis.window_stats import window_stats
from ..channels import WIDGET_COLORS
from ..chartkit import PlotSelectionMixin, StatRow, format_stats
from ..context import AppContext
from .base import Panel
from .w_plots import LegendBox, new_plot, set_axis_label


class ScriptPlotPanel(PlotSelectionMixin, Panel):
    panel_type = "script_plot"
    default_title = "Script Plot"
    selection_moves = False                            # the X axis is the script's own: a selection stays where it was drawn

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        self.x_label = self.y_label = ""
        self.log_x = self.log_y = False
        self.auto_fit = True                           # the view follows the data until the user zooms or pans
        self._traces: Dict[str, pg.PlotDataItem] = {}
        self._colors: Dict[str, str] = {}
        self._data: Dict[str, tuple] = {}              # name -> (x, y) as the script sent them
        self._sel_abs = None
        self._regions: list = []
        self.plot = new_plot(left_axis=False, selectable=True)
        self.plot.setMouseEnabled(True, True)
        self.plot.getAxis("left").enableAutoSIPrefix(False)
        self.plot.getViewBox().sigRangeChangedManually.connect(lambda *_a: setattr(self, "auto_fit", False))
        self.plot.scene().sigMouseClicked.connect(lambda ev: self.fit() if ev.double() else None)
        self.legend = LegendBox()
        body = QtWidgets.QWidget()
        lay = QtWidgets.QHBoxLayout(body)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(self.plot, 1)
        lay.addWidget(self.legend)
        self._root.addWidget(body, 1)
        self.attach_selection(self.plot.getPlotItem())
        self.init_selection_stats()
        self.add_action("Fit", "Show all the data (also: double-click the plot)", self.fit)
        self.add_action("Clear", "Remove the traces", self.clear)
        self.act_log_x = self.add_toggle("Log X", "A logarithmic X axis", False, lambda on: self.set_log(x=on))
        self.act_log_y = self.add_toggle("Log Y", "A logarithmic Y axis", False, lambda on: self.set_log(y=on))

    # ---- what the script draws
    def trace_names(self) -> List[str]:
        return list(self._traces)

    def set_trace(self, name: str, x, y, color: str = "", width: float = 1.5, symbols: bool = False) -> None:
        """Draw (or replace) the trace ``name``; the first colours are the widget library's."""
        x, y = np.asarray(x, dtype=float), np.asarray(y, dtype=float)
        self._data[name] = (x, y)
        if name not in self._traces:
            item = self.plot.plot(name=name)
            item.setDownsampling(auto=True, method="peak")      # (not clip-to-view: the fit would use the clipped data)
            self._traces[name] = item
            self._colors[name] = color or WIDGET_COLORS[len(self._colors) % len(WIDGET_COLORS)]
        elif color:
            self._colors[name] = color
        col = self._colors[name]
        self._traces[name].setData(x, y, connect="finite", pen=pg.mkPen(col, width=width) if width > 0 else None,
                                   symbol="o" if symbols else None, symbolSize=6, symbolBrush=col, symbolPen=None)
        self.legend.set_items([(n, self._colors[n]) for n in self._traces])
        if self.auto_fit:
            self.plot.getViewBox().autoRange()
        self.update_selection_stats()

    def remove_trace(self, name: str) -> bool:
        item = self._traces.pop(name, None)
        if item is None:
            return False
        self.plot.removeItem(item)
        self._colors.pop(name, None)
        self._data.pop(name, None)
        self.legend.set_items([(n, self._colors[n]) for n in self._traces])
        self.update_selection_stats()
        return True

    def clear(self) -> None:
        for name in list(self._traces):
            self.remove_trace(name)

    def fit(self) -> None:
        self.auto_fit = True
        self.plot.getViewBox().autoRange()

    def labels(self, title: Optional[str] = None, x_label: Optional[str] = None, y_label: Optional[str] = None,
               only_empty: bool = False) -> None:
        """The card's title and the axis titles; with ``only_empty`` only those that are not set yet."""
        if title is not None and not (only_empty and self.title != self.default_title):
            self.set_title(title or self.default_title)
        for attr, axis, text in (("x_label", "bottom", x_label), ("y_label", "left", y_label)):
            if text is not None and not (only_empty and getattr(self, attr)):
                setattr(self, attr, text)
                if text:
                    set_axis_label(self.plot, axis, text)
                else:
                    self.plot.getAxis(axis).showLabel(False)

    def set_log(self, x: Optional[bool] = None, y: Optional[bool] = None) -> None:
        self.log_x = self.log_x if x is None else bool(x)
        self.log_y = self.log_y if y is None else bool(y)
        for act, on in ((self.act_log_x, self.log_x), (self.act_log_y, self.log_y)):
            act.blockSignals(True)
            act.setChecked(on)
            act.blockSignals(False)
        self.plot.setLogMode(x=self.log_x, y=self.log_y)
        if self.auto_fit:
            self.plot.getViewBox().autoRange()

    # ---- selection statistics
    def selection_stat_rows(self, a: float, b: float) -> List[StatRow]:
        """Per trace: the statistics of the readings whose X lies in the selected window (a log axis selects in decades)."""
        if self.log_x:
            a, b = 10.0 ** a, 10.0 ** b
        rows = []
        for name, (x, y) in self._data.items():
            n = min(len(x), len(y))
            keep = (x[:n] >= a) & (x[:n] <= b)
            rows.append((name, self._colors.get(name, ""), format_stats(window_stats(x[:n][keep], y[:n][keep]), "")))
        return rows

    def select_all_plot(self) -> None:
        a, b = self.plot.getViewBox().viewRange()[0]
        self._select_drag(a, b, True)

    # ---- layout
    def to_config(self):
        cfg = super().to_config()
        cfg.update(x_label=self.x_label, y_label=self.y_label, log_x=self.log_x, log_y=self.log_y)
        return self.stats_to_config(cfg)

    def apply_config(self, cfg) -> None:
        super().apply_config(cfg)
        self.labels(x_label=str(cfg.get("x_label") or ""), y_label=str(cfg.get("y_label") or ""))
        self.set_log(bool(cfg.get("log_x", False)), bool(cfg.get("log_y", False)))
        self.stats_from_config(cfg)
