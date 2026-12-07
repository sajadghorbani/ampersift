"""The right-hand column of the Battery Simulation tab: model curves and temperature effect."""
from __future__ import annotations

import math
from typing import Dict, List, Optional, Tuple

import numpy as np
import pyqtgraph as pg
from PyQt6 import QtCore, QtWidgets

from ...battery import summary
from ...battery.engine import XS, BatteryEngine
from .. import theme
from ..battery_ctl import BatteryController, controller
from ..context import AppContext
from .base import Panel
from .battery import CURVE_COLORS
from .battery_common import style_plot

Qt = QtCore.Qt
SIM_TEMPS = (-20.0, 0.0, 45.0, 60.0)


def engine_for(ctl: BatteryController) -> Optional[BatteryEngine]:
    """An engine of the selected model, rebuilt only when the model changes (shared by the views)."""
    m = ctl.model()
    if m is None:
        return None
    key = (m.id, id(m), repr(m.params.get("cutoff_v")), len(m.discharge_curves), len(m.voltage_vs_temp))
    cached = getattr(ctl, "_view_engine", None)
    if cached is not None and cached[0] == key:
        return cached[1]
    try:
        eng = BatteryEngine(m)
    except ValueError:
        eng = None
    ctl._view_engine = (key, eng)               # type: ignore[attr-defined]
    return eng


def _combo_style() -> str:
    return f"QComboBox{{background:{theme.PANEL_ALT}; border:1px solid {theme.BORDER}; border-radius:8px; padding:5px 10px;}}"


def legend_html(items: List[Tuple[str, str]]) -> str:
    return "&nbsp;&nbsp;&nbsp;&nbsp;".join(f'<span style="color:{c};">●</span>&nbsp;{t}' for c, t in items)


class _Note:
    """Looks like a label to the code that sets the text; the text is shown as the plot's tooltip."""

    def __init__(self, widget: QtWidgets.QWidget) -> None:
        self._w = widget
        self._text = ""

    def setText(self, text: str) -> None:
        self._text = text
        self._w.setToolTip(text)

    def text(self) -> str:
        return self._text


class _PlotCard(Panel):
    """A panel that is a selector, one plot and a legend row (the mockup's right-hand cards)."""
    has_header = False

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        self.ctl = controller(ctx)
        self._tick = 0
        lay = QtWidgets.QVBoxLayout()
        lay.setContentsMargins(12, 2, 12, 10)
        lay.setSpacing(6)
        self._root.addLayout(lay, 1)
        self.combo = QtWidgets.QComboBox()                  # holds the choices; not drawn - they are in the card's options menu
        self.combo.setStyleSheet(_combo_style())
        self.combo.hide()
        self.plot = pg.PlotWidget()
        style_plot(self.plot)
        lay.addWidget(self.plot, 1)
        self.legend = QtWidgets.QLabel("")
        self.legend.setTextFormat(Qt.TextFormat.RichText)
        self.legend.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.legend.setWordWrap(True)
        self.note = _Note(self.plot)                    # the explanation of what is drawn: a tooltip of the plot, not a paragraph
        lay.addWidget(self.legend)
        self.combo.currentIndexChanged.connect(self._redraw)
        self.combo.currentIndexChanged.connect(self._update_title)
        self.ctl.changed.connect(self._model_changed)

    def _model_changed(self) -> None:
        self._fill_combo()
        self._redraw()

    def fill_card_menu(self, menu: QtWidgets.QMenu) -> None:
        """What the card shows is chosen from its options menu (⋮ > Show)."""
        sub = menu.addMenu("Show")
        for i in range(self.combo.count()):
            act = sub.addAction(self.combo.itemText(i))
            act.setCheckable(True)
            act.setChecked(i == self.combo.currentIndex())
            act.triggered.connect(lambda _=False, k=i: self.combo.setCurrentIndex(k))

    def _update_title(self, *_a) -> None:
        """The title says which view is shown (a title the user typed in is left alone)."""
        if self.title.startswith(self.default_title):
            text = self.combo.currentText()
            self.set_title(f"{self.default_title} · {text}" if text else self.default_title)

    def _fill_combo(self) -> None:
        raise NotImplementedError

    def _redraw(self, *_a) -> None:
        raise NotImplementedError

    def cleanup(self) -> None:
        super().cleanup()
        try:
            self.ctl.changed.disconnect(self._model_changed)
        except (TypeError, RuntimeError):
            pass

    def to_config(self) -> Dict:
        cfg = super().to_config()
        cfg["view"] = self.combo.currentData()
        return cfg

    def apply_config(self, cfg: Dict) -> None:
        super().apply_config(cfg)
        i = self.combo.findData(cfg.get("view")) if cfg.get("view") is not None else -1
        if i >= 0:
            self.combo.setCurrentIndex(i)


# ================================================================================================= model curves
class BatteryCurvesPanel(_PlotCard):
    panel_type = "battery_curves"
    default_title = "Battery Model Curves"

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        self.plot.setLabel("left", "Voltage (V)")
        self.plot.setLabel("bottom", "Capacity (mAh)")
        self.point = pg.ScatterPlotItem(size=11, brush=pg.mkBrush("#ffffff"), pen=pg.mkPen(theme.ACCENT, width=2))
        self.point.setZValue(30)
        self._fill_combo()
        self._redraw()
        self._update_title()

    def _fill_combo(self) -> None:
        m = self.ctl.model()
        cur = self.combo.currentData()
        self.combo.blockSignals(True)
        self.combo.clear()
        if m is not None:
            for t in m.temps():
                self.combo.addItem(f"Discharge at {t:g} °C", ("meas", t))
            lo, hi = m.get("t_min_c", -40.0), m.get("t_max_c", 70.0)
            self.combo.addItem("Discharge at the sensor temperature (simulated)", ("sensor", None))
            for t in SIM_TEMPS:
                if lo <= t <= hi:
                    self.combo.addItem(f"Discharge at {t:g} °C (simulated)", ("sim", t))
        i = self.combo.findData(cur)
        self.combo.setCurrentIndex(max(0, i))
        self.combo.blockSignals(False)

    def _redraw(self, *_a) -> None:
        self.plot.clear()
        self.plot.addItem(self.point)
        m = self.ctl.model()
        if m is None:
            self.legend.setText("")
            self.note.setText("No battery model selected")
            return
        eng = engine_for(self.ctl)
        mode, t = self.combo.currentData() or ("meas", 23.0)
        cut = m.get("cutoff_v")
        currents = sorted(m.currents_ma())
        col = {i: CURVE_COLORS[k % len(CURVE_COLORS)] for k, i in enumerate(currents)}
        items = []
        if mode == "meas":
            for c in sorted((c for c in m.discharge_curves if abs(c.temp_c - t) < 0.5), key=lambda c: c.current_ma):
                self.plot.plot(c.capacity_mah, c.voltage_v, pen=pg.mkPen(col[c.current_ma], width=2))
            note = "Curves read from the datasheet."
        else:
            temp = self.ctl.temperature_reading()[0] if mode == "sensor" else t
            temp = float(self.ctl.cfg["temp_manual_c"]) if temp is None else temp
            if eng is not None:
                for i in currents:
                    v, _fl = eng._v_vec(XS, i, temp)
                    q = eng.q_ref_mah(i, temp)
                    ok = v > (cut or 0) - 0.02
                    self.plot.plot(XS[ok] * q, v[ok], pen=pg.mkPen(col[i], width=2, style=Qt.PenStyle.DashLine))
            note = f"Predicted by the engine at {temp:.1f} °C (dashed): the datasheet gives no curves at this temperature."
        for i in currents:
            items.append((col[i], f"{i:g} mA ({summary.c_rate_text(m, i)})"))
        if cut is not None:
            self.plot.addItem(pg.InfiniteLine(cut, angle=0, movable=False, pen=pg.mkPen(theme.ERR, width=1, style=Qt.PenStyle.DashLine)))
        self.legend.setText(legend_html(items))
        self.note.setText(note)
        self.plot.enableAutoRange()

    def refresh(self) -> None:
        self._tick += 1
        if self._tick % 4 or not self.isVisible():
            return
        eng = engine_for(self.ctl)
        r = self.ctl.runner
        if r is None or r.state in ("idle",) or eng is None:
            self.point.setData([])
            return
        st = r.engine.state
        q = eng.q_ref_mah(max(st.i_eff_a * 1e3, 1e-3), st.temp_c)
        self.point.setData([st.x * q], [st.v_term])


# ================================================================================================= temperature effect
class BatteryEffectPanel(_PlotCard):
    panel_type = "battery_effect"
    default_title = "Temperature Effect"
    VIEWS = (("cap", "Capacity vs. Temperature"), ("volt", "Stable-phase voltage vs. Temperature"), ("rate", "Capacity vs. Discharge current"))

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        self._fill_combo()
        self._redraw()
        self._update_title()

    def _fill_combo(self) -> None:
        cur = self.combo.currentData()
        self.combo.blockSignals(True)
        self.combo.clear()
        for k, label in self.VIEWS:
            self.combo.addItem(label, k)
        self.combo.setCurrentIndex(max(0, self.combo.findData(cur)))
        self.combo.blockSignals(False)

    def _redraw(self, *_a) -> None:
        self.plot.clear()
        m = self.ctl.model()
        eng = engine_for(self.ctl)
        if m is None or eng is None:
            self.legend.setText("")
            self.note.setText("No usable battery model")
            return
        view = self.combo.currentData()
        currents = sorted(m.currents_ma())
        col = {i: CURVE_COLORS[k % len(CURVE_COLORS)] for k, i in enumerate(currents)}
        lo, hi = m.temp_range_c()
        lo, hi = min(lo, m.get("t_min_c", lo)), max(hi, m.get("t_max_c", hi))
        temp_now = self.ctl.temperature_reading()[0]
        items = []
        note = ""
        self.plot.setLogMode(x=False, y=False)
        if view == "cap":
            self.plot.setLabel("left", "Capacity to cut-off (mAh)")
            self.plot.setLabel("bottom", "Temperature (°C)")
            ts = np.linspace(lo, hi, 60)
            for i in currents:
                q = [eng.q_ref_mah(i, float(t)) * min(1.0, eng.cutoff_x(i, float(t))) for t in ts]
                self.plot.plot(ts, q, pen=pg.mkPen(col[i], width=2))
                items.append((col[i], f"{i:g} mA"))
            note = ("Capacity is derived from the voltage curves (the datasheet has no capacity-against-temperature table)."
                    if not m.capacity_vs_temp else "Capacity against temperature from the datasheet.")
        elif view == "volt":
            self.plot.setLabel("left", "Stable-phase voltage (V)")
            self.plot.setLabel("bottom", "Temperature (°C)")
            for tc in sorted(m.voltage_vs_temp, key=lambda c: c.current_ma):
                self.plot.plot(tc.temp_c, tc.voltage_v, pen=pg.mkPen(col.get(tc.current_ma, theme.BLUE), width=2))
                items.append((col.get(tc.current_ma, theme.BLUE), f"{tc.current_ma:g} mA"))
            note = "From the datasheet's graph." if m.voltage_vs_temp else "This model has no voltage-against-temperature data."
            cut = m.get("cutoff_v")
            if cut is not None:
                self.plot.addItem(pg.InfiniteLine(cut, angle=0, movable=False, pen=pg.mkPen(theme.ERR, width=1, style=Qt.PenStyle.DashLine)))
        else:
            self.plot.setLabel("left", "Capacity to cut-off (mAh)")
            self.plot.setLabel("bottom", "Discharge current (mA, log)")
            self.plot.setLogMode(x=True, y=False)
            grid = np.logspace(math.log10(max(min(currents or [1.0]) / 10, 0.01)), math.log10(max(max(currents or [1.0]) * 3, 1.0)), 60)
            for t, c in ((float(m.get("capacity_ref_temp_c", 23.0)), theme.BLUE), (-20.0, theme.PURPLE)):
                q = [eng.q_ref_mah(float(i), t) * min(1.0, eng.cutoff_x(float(i), t)) for i in grid]
                self.plot.plot(np.log10(grid), q, pen=pg.mkPen(c, width=2))
                items.append((c, f"{t:g} °C"))
            pts = [(c.current_ma, c.end_capacity()) for c in m.discharge_curves]
            if pts:
                self.plot.addItem(pg.ScatterPlotItem(x=[math.log10(max(p[0], 1e-9)) for p in pts], y=[p[1] for p in pts], size=8,
                                                     brush=pg.mkBrush("#ffffff"), pen=pg.mkPen(theme.BLUE, width=1)))
            note = "Dots are the capacities read from the datasheet's curves."
        if temp_now is not None and view in ("cap", "volt"):
            self.plot.addItem(pg.InfiniteLine(temp_now, angle=90, movable=False, pen=pg.mkPen("#ffffff", width=1, style=Qt.PenStyle.DashLine)))
            note += f"  The dashed line is the sensor ({temp_now:.1f} °C)."
        self.legend.setText(legend_html(items))
        self.note.setText(note)
        self.plot.enableAutoRange()

    def refresh(self) -> None:
        pass
