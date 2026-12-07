"""The run-time half of the Battery Simulation tab: five read-outs, the history chart, status with quick actions, recent events."""
from __future__ import annotations

import math
from typing import Dict, Optional

import numpy as np
import pyqtgraph as pg
from PyQt6 import QtCore, QtGui, QtWidgets

from .. import theme
from ..battery_ctl import controller
from ..context import AppContext
from ..widgets import ResponsiveGrid
from .base import Panel
from .battery import STATE_TEXT, confirm_and_start
from .battery_common import Card, DotLabel, battery_glyph, style_plot

Qt = QtCore.Qt
COLOR_V, COLOR_I, COLOR_SOC, COLOR_T = "#ffc234", "#2f9bff", "#35d07f", "#a66cff"


def format_long(s: Optional[float]) -> str:
    """'2 h 34 min' style duration for the read-outs."""
    if s is None or not math.isfinite(s):
        return "—"
    if s > 3650 * 86400:
        return "> 10 years"
    s = int(max(0.0, s))
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min {s % 60:02d} s" if s < 600 else f"{s // 60} min"
    if s < 48 * 3600:
        return f"{s // 3600} h {s % 3600 // 60:02d} min"
    return f"{s // 86400} d {s % 86400 // 3600} h"


def tile_icon(name: str, color: str = theme.TEXT_DIM, size: int = 18) -> QtGui.QPixmap:
    dpr = 2
    pm = QtGui.QPixmap(size * dpr, size * dpr)
    pm.setDevicePixelRatio(dpr)
    pm.fill(Qt.GlobalColor.transparent)
    p = QtGui.QPainter(pm)
    p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
    pen = QtGui.QPen(QtGui.QColor(color), 1.5)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    p.setPen(pen)
    s = float(size)
    if name in ("clock", "hourglass"):
        p.drawEllipse(QtCore.QRectF(s * 0.12, s * 0.12, s * 0.76, s * 0.76))
        p.drawLine(QtCore.QPointF(s * 0.5, s * 0.5), QtCore.QPointF(s * 0.5, s * 0.28))
        p.drawLine(QtCore.QPointF(s * 0.5, s * 0.5), QtCore.QPointF(s * (0.66 if name == "clock" else 0.34), s * 0.58))
    elif name == "battery":
        p.drawRoundedRect(QtCore.QRectF(s * 0.28, s * 0.16, s * 0.44, s * 0.74), 2, 2)
        p.drawLine(QtCore.QPointF(s * 0.42, s * 0.1), QtCore.QPointF(s * 0.58, s * 0.1))
        p.setBrush(QtGui.QColor(color))
        p.drawRect(QtCore.QRectF(s * 0.34, s * 0.46, s * 0.32, s * 0.38))
    elif name == "bolt":
        poly = QtGui.QPolygonF([QtCore.QPointF(s * 0.58, s * 0.08), QtCore.QPointF(s * 0.26, s * 0.54), QtCore.QPointF(s * 0.48, s * 0.54),
                                QtCore.QPointF(s * 0.40, s * 0.92), QtCore.QPointF(s * 0.74, s * 0.42), QtCore.QPointF(s * 0.52, s * 0.42)])
        p.setBrush(QtGui.QColor(color))
        p.drawPolygon(poly)
    elif name == "thermo":
        p.drawRoundedRect(QtCore.QRectF(s * 0.40, s * 0.10, s * 0.20, s * 0.55), 3, 3)
        p.setBrush(QtGui.QColor(color))
        p.drawEllipse(QtCore.QRectF(s * 0.30, s * 0.58, s * 0.40, s * 0.34))
        p.drawLine(QtCore.QPointF(s * 0.5, s * 0.30), QtCore.QPointF(s * 0.5, s * 0.66))
    p.end()
    return pm


class IconTile(QtWidgets.QFrame):
    """A read-out: icon + caption, a big value, a line of detail (the mockup's tiles)."""

    def __init__(self, caption: str, icon: str, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("batteryTile")
        self.setStyleSheet(f"QFrame#batteryTile{{background:{theme.PANEL_ALT}; border:1px solid {theme.BORDER}; border-radius:10px;}}"
                           "QFrame#batteryTile QLabel{background:transparent;}")
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(12, 9, 10, 9)
        lay.setSpacing(2)
        top = QtWidgets.QHBoxLayout()
        top.setSpacing(6)
        self.icon = QtWidgets.QLabel()
        self.icon.setPixmap(tile_icon(icon))
        self.caption = QtWidgets.QLabel(caption)
        self.caption.setProperty("dim", True)
        self.caption.setStyleSheet("font-size:8.5pt;")
        top.addWidget(self.icon)
        top.addWidget(self.caption, 1)
        self.value = QtWidgets.QLabel("—")
        self.value.setStyleSheet("font-size:17pt; font-weight:700;")
        self.detail = QtWidgets.QLabel("")
        self.detail.setProperty("dim", True)
        self.detail.setStyleSheet("font-size:8.5pt;")
        lay.addLayout(top)
        lay.addWidget(self.value)
        lay.addWidget(self.detail)
        self.setMinimumWidth(146)

    def set(self, value: str, detail: str = "", color: str = "", tip: str = "", detail_color: str = "") -> None:
        self.value.setText(value)
        self.value.setStyleSheet("font-size:17pt; font-weight:700;" + (f"color:{color};" if color else ""))
        self.detail.setText(detail)
        self.detail.setStyleSheet("font-size:8.5pt;" + (f"color:{detail_color};" if detail_color else f"color:{theme.TEXT_DIM};"))
        self.setToolTip(tip)


def open_library(parent: QtWidgets.QWidget, ctx: AppContext) -> None:
    from .battery_model import BatteryLibraryDialog
    BatteryLibraryDialog(ctx, parent).exec()


# ================================================================================================= five read-outs
class BatteryRuntimePanel(Panel):
    panel_type = "battery_runtime"
    default_title = "Runtime"
    has_header = False

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        self.ctl = controller(ctx)
        self._tick = 0
        self.grid = ResponsiveGrid(min_w=152)
        self.t_elapsed = IconTile("Elapsed Runtime", "clock")
        self.t_remaining = IconTile("Remaining Runtime", "hourglass")
        self.t_state = IconTile("Remaining Capacity", "battery")
        self.t_volt = IconTile("Battery Voltage", "bolt")
        self.t_temp = IconTile("Temperature", "thermo")
        for t in (self.t_elapsed, self.t_remaining, self.t_state, self.t_volt, self.t_temp):
            self.grid.add(t)
        body = QtWidgets.QWidget()
        bl = QtWidgets.QVBoxLayout(body)
        bl.setContentsMargins(12, 4, 12, 12)
        bl.addWidget(self.grid)
        bl.addStretch(1)
        self._root.addWidget(self.scroll_body(body), 1)
        self.ctl.changed.connect(self._show)
        self._show()

    def refresh(self) -> None:
        self._tick += 1
        self.ctl.poll()
        if self._tick % 3 == 0 and self.isVisible():
            self._show()

    def _show(self) -> None:
        p = self.ctl.progress()
        if p is None or p["state"] == "idle":
            self._show_idle()
        else:
            self._show_run(p)

    def _temp_tile(self, temp: Optional[float], src: str, fallback: float) -> None:
        manual = str(self.ctl.cfg["temp"]) == "manual"
        if temp is None:
            self.t_temp.set(f"{fallback:.1f} °C", "(manual — sensor lost)", detail_color=theme.ORANGE, tip=src)
        else:
            self.t_temp.set(f"{temp:.1f} °C", "(manual)" if manual else "(sensor)", tip=src)

    def _show_idle(self) -> None:
        st = self.ctl.preview()
        m = self.ctl.model()
        self.t_elapsed.set("0 s", "not running")
        self.t_remaining.set("—", "start the simulation")
        temp, src = self.ctl.temperature_reading()
        if st is not None and m is not None:
            cap = m.get("capacity_mah")
            self.t_state.set(f"{st.remaining_mah:.0f} mAh", f"of {cap:.0f} mAh ({st.soc * 100:.0f}%)")
            self.t_volt.set(f"{st.v_open:.2f} V", "(no load)")
        else:
            self.t_state.set("—", "no usable model")
            self.t_volt.set("—", "")
        self._temp_tile(temp, src, float(self.ctl.cfg["temp_manual_c"]))

    def _show_run(self, p: dict) -> None:
        state = p["state"]
        m = self.ctl.model()
        est = p["estimate"]
        elapsed = p["elapsed_s"]
        if state == "depleted":
            self.t_remaining.set("0 s", "battery empty", theme.ERR)
            self.t_elapsed.set(format_long(elapsed), f"of {format_long(elapsed)}")
        elif est is None or p["span_s"] < 3.0:
            self.t_remaining.set("…", "measuring the load")
            self.t_elapsed.set(format_long(elapsed), STATE_TEXT.get(state, state))
        else:
            half = 0.5 * (est.high_s - est.low_s)
            col = {"high": theme.GREEN, "medium": theme.TEXT, "low": theme.ORANGE}.get(est.confidence, theme.TEXT)
            tip = (f"Between {format_long(est.low_s)} and {format_long(est.high_s)} (one sigma).\nAssumes {est.basis}: mean {est.mean_ma:.3g} mA, "
                   f"peak {est.peak_ma:.3g} mA.\n" + ("\n".join("• " + r for r in est.reasons) if est.reasons
                                                       else "The model data is solid for this load and temperature."))
            self.t_remaining.set(format_long(est.seconds), f"(± {format_long(half)})  ·  {est.confidence}", col, tip,
                                 detail_color={"low": theme.ORANGE}.get(est.confidence, theme.TEXT_DIM))
            self.t_elapsed.set(format_long(elapsed), f"of {format_long(elapsed + est.seconds)}" + ("  ·  paused" if state == "paused" else ""))
        cap = m.get("capacity_mah") if m is not None else 0
        self.t_state.set(f"{p['remaining_mah']:.0f} mAh", f"of {cap:.0f} mAh ({p['soc'] * 100:.0f}%)")
        clamped = abs(p["v"] - p["v_battery"]) > 0.005
        self.t_volt.set(f"{p['v']:.2f} V", (f"battery {p['v_battery']:.2f} V: out of range" if clamped else "(simulated)"),
                        theme.ORANGE if clamped else "", detail_color=theme.ORANGE if clamped else "")
        temp, src = self.ctl.temperature_reading()
        self._temp_tile(temp, src, float(self.ctl.cfg["temp_manual_c"]))

    def cleanup(self) -> None:
        super().cleanup()
        try:
            self.ctl.changed.disconnect(self._show)
        except (TypeError, RuntimeError):
            pass


# ================================================================================================= chart
class HmAxis(pg.AxisItem):
    """Bottom axis of run time in seconds, labelled h:mm (or m:ss when zoomed in) on round steps."""
    STEPS = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400, 172800, 432000, 864000]

    def tickValues(self, minVal, maxVal, size):
        span = maxVal - minVal
        if span <= 0:
            return []
        target = max(2.0, size / 80.0)
        step = next((s for s in self.STEPS if span / s <= target), self.STEPS[-1])
        first = math.ceil(minVal / step) * step
        n = int((maxVal - first) / step) + 1
        return [(step, [first + k * step for k in range(max(0, n))])]

    def tickStrings(self, values, scale, spacing):
        out = []
        for v in values:
            v = max(0.0, v)
            if spacing >= 86400:
                out.append(f"{v / 86400:g} d")
            elif spacing >= 60:
                out.append(f"{int(v // 3600)}:{int(v % 3600 // 60):02d}")
            else:
                out.append(f"{int(v // 60)}:{int(v % 60):02d}")
        return out


class OverlayPlot(pg.PlotWidget):
    """Voltage on the left, load current on the first right axis, state of charge on a second one."""

    def __init__(self) -> None:
        super().__init__(axisItems={"bottom": HmAxis("bottom")})
        style_plot(self, "Voltage (V)", "")
        pi = self.getPlotItem()
        pi.getAxis("left").setLabel("Voltage (V)", color=COLOR_V)
        pi.showAxis("right")
        a2 = pi.getAxis("right")
        a2.setLabel("Current (mA)", color=COLOR_I)
        self.vb2 = pg.ViewBox()
        pi.scene().addItem(self.vb2)
        a2.linkToView(self.vb2)
        self.vb2.setXLink(pi)
        self.ax3 = pg.AxisItem("right")
        pi.layout.addItem(self.ax3, 2, 3)
        self.vb3 = pg.ViewBox()
        pi.scene().addItem(self.vb3)
        self.ax3.linkToView(self.vb3)
        self.vb3.setXLink(pi)
        self.ax3.setLabel("SoC (%)", color=COLOR_SOC)
        from ..axes import _style_axis
        _style_axis(a2)
        _style_axis(self.ax3)
        self.vb3.setYRange(0, 100, padding=0.02)
        self.curve_v = pi.plot(pen=pg.mkPen(COLOR_V, width=2))
        self.curve_i = pg.PlotCurveItem(pen=pg.mkPen(COLOR_I, width=1.6))
        self.curve_s = pg.PlotCurveItem(pen=pg.mkPen(COLOR_SOC, width=1.8))
        self.vb2.addItem(self.curve_i)
        self.vb3.addItem(self.curve_s)
        pi.vb.sigResized.connect(self._sync)
        self._sync()

    def _sync(self) -> None:
        pi = self.getPlotItem()
        rect = pi.vb.sceneBoundingRect()
        for vb in (self.vb2, self.vb3):
            vb.setGeometry(rect)
            vb.linkedViewChanged(pi.vb, vb.XAxis)


class BatteryChartPanel(Panel):
    """The run's history. One chart; *what* it shows is chosen from the card's options menu (⋮ > Chart), not with tabs."""
    panel_type = "battery_chart"
    default_title = "Runtime Chart"
    has_header = False
    VIEWS = (("overlay", "Voltage, current and charge"), ("voltage", "Voltage"), ("current", "Current"), ("soc", "State of charge"),
             ("temp", "Temperature"))

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        self.ctl = controller(ctx)
        self._tick = 0
        self._n = -1
        self.view = "overlay"
        lay = QtWidgets.QVBoxLayout()
        lay.setContentsMargins(12, 0, 12, 8)
        lay.setSpacing(4)
        self._root.addLayout(lay, 1)
        self.stack = QtWidgets.QStackedWidget()
        lay.addWidget(self.stack, 1)
        self.overlay = OverlayPlot()
        self.stack.addWidget(self.overlay)
        self.plots: Dict[str, pg.PlotWidget] = {}
        self.curves: Dict[str, object] = {}
        for key, label, color in (("voltage", "Voltage (V)", COLOR_V), ("current", "Current (mA)", COLOR_I),
                                  ("soc", "State of charge (%)", COLOR_SOC), ("temp", "Temperature (°C)", COLOR_T)):
            pw = pg.PlotWidget(axisItems={"bottom": HmAxis("bottom")})
            style_plot(pw, label, "")
            self.curves[key] = pw.plot(pen=pg.mkPen(color, width=2))
            self.stack.addWidget(pw)
            self.plots[key] = pw
        self.plots["soc"].setYRange(0, 100, padding=0.02)
        self.legend = QtWidgets.QLabel("")
        self.legend.setTextFormat(Qt.TextFormat.RichText)
        self.legend.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.legend.setText("&nbsp;&nbsp;&nbsp;".join(f'<span style="color:{c};">━</span>&nbsp;{t}' for c, t in
                                                      ((COLOR_V, "Voltage (V)"), (COLOR_I, "Current (mA)"), (COLOR_SOC, "SoC (%)"))))
        lay.addWidget(self.legend)
        self.set_view("overlay")

    def set_view(self, key: str) -> None:
        keys = [k for k, _l in self.VIEWS]
        if key not in keys:
            key = "overlay"
        self.view = key
        self.stack.setCurrentIndex(keys.index(key))
        self.legend.setVisible(key == "overlay")
        label = dict(self.VIEWS)[key]
        if self.title.startswith("Runtime Chart") or self.title == self.default_title:
            self.set_title(f"Runtime Chart · {label}" if key != "overlay" else self.default_title)

    def fill_card_menu(self, menu: QtWidgets.QMenu) -> None:
        """The card's options menu chooses the view."""
        sub = menu.addMenu("Chart shows")
        for key, label in self.VIEWS:
            act = sub.addAction(label)
            act.setCheckable(True)
            act.setChecked(key == self.view)
            act.triggered.connect(lambda _=False, k=key: self.set_view(k))

    def to_config(self) -> Dict:
        cfg = super().to_config()
        cfg["view"] = self.view
        return cfg

    def apply_config(self, cfg: Dict) -> None:
        super().apply_config(cfg)
        if cfg.get("view"):
            self.set_view(cfg["view"])

    def refresh(self) -> None:
        self._tick += 1
        if self._tick % 6 or not self.isVisible():
            return
        h = self.ctl.history()
        if len(h) == self._n:
            return
        self._n = len(h)
        everything = (self.overlay.curve_v, self.overlay.curve_i, self.overlay.curve_s, *self.curves.values())
        if not h:
            for c in everything:
                c.setData([], [])
            return
        a = np.asarray(h, dtype=float)
        t = a[:, 0]
        i_ma = a[:, 3] * 1e3
        self.overlay.curve_v.setData(t, a[:, 1])
        self.overlay.curve_i.setData(t, i_ma)
        self.overlay.curve_s.setData(t, a[:, 2] * 100.0)
        top = float(np.nanmax(i_ma)) if len(i_ma) else 1.0
        self.overlay.vb2.setYRange(0, max(top * 1.15, 1e-3), padding=0)
        self.curves["voltage"].setData(t, a[:, 1])
        self.curves["current"].setData(t, i_ma)
        self.curves["soc"].setData(t, a[:, 2] * 100.0)
        self.curves["temp"].setData(t, a[:, 4])


# ================================================================================================= status and quick actions
class BatteryStatusPanel(Panel):
    panel_type = "battery_status"
    default_title = "Simulation"
    has_header = False

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        self.ctl = controller(ctx)
        self._confirmed: set = set()
        self._tick = 0
        self.grid = ResponsiveGrid(min_w=220)
        body = QtWidgets.QWidget()
        bl = QtWidgets.QVBoxLayout(body)
        bl.setContentsMargins(12, 4, 12, 12)
        bl.addWidget(self.grid)
        bl.addStretch(1)
        self._root.addWidget(self.scroll_body(body), 1)

        info = Card()
        t = QtWidgets.QLabel("Model Info")
        t.setStyleSheet("font-weight:600;")
        info.lay.addWidget(t)
        body = QtWidgets.QHBoxLayout()
        self.glyph = QtWidgets.QLabel()
        self.glyph.setFixedSize(60, 60)
        text = QtWidgets.QVBoxLayout()
        text.setSpacing(1)
        self.name = QtWidgets.QLabel("")
        self.name.setStyleSheet("font-size:11pt; font-weight:700;")
        self.sub = QtWidgets.QLabel("")
        self.sub.setProperty("dim", True)
        self.sub.setWordWrap(True)
        text.addWidget(self.name)
        text.addWidget(self.sub)
        text.addStretch(1)
        body.addWidget(self.glyph)
        body.addLayout(text, 1)
        info.lay.addLayout(body)
        b = QtWidgets.QPushButton("View details   ›")
        b.clicked.connect(lambda: open_library(self, ctx))
        info.lay.addWidget(b)
        self.grid.add(info)

        st = Card()
        t = QtWidgets.QLabel("Simulation Status")
        t.setStyleSheet("font-weight:600;")
        st.lay.addWidget(t)
        self.state = DotLabel("")
        self.state.setStyleSheet("font-size:12pt; font-weight:600;")
        st.lay.addWidget(self.state)
        self.load_row = self._mini("Load Profile")
        self.out_row = self._mini("Instrument Output")
        st.lay.addWidget(self.load_row[0])
        st.lay.addWidget(self.out_row[0])
        self.grid.add(st)

        qa = Card()
        t = QtWidgets.QLabel("Quick Actions")
        t.setStyleSheet("font-weight:600;")
        qa.lay.addWidget(t)
        self.b_run = QtWidgets.QPushButton("▶  Start")
        self.b_run.setProperty("kind", "start")
        self.b_stop = QtWidgets.QPushButton("■  Stop")
        self.b_reset = QtWidgets.QPushButton("↺  Reset")
        for w in (self.b_run, self.b_stop, self.b_reset):
            qa.lay.addWidget(w)
        qa.lay.addStretch(1)
        self.grid.add(qa)
        self.b_run.clicked.connect(self._run_clicked)
        self.b_stop.clicked.connect(self.ctl.stop)
        self.b_reset.clicked.connect(self.ctl.reset)
        self.ctl.changed.connect(self._static)
        self.ctl.run_state_changed.connect(lambda _s: self._dynamic())
        self._static()
        self._dynamic()

    def _mini(self, caption: str):
        f = QtWidgets.QFrame()
        f.setStyleSheet(f"QFrame{{background:{theme.PANEL}; border:1px solid {theme.BORDER}; border-radius:7px;}} QLabel{{border:none; background:transparent;}}")
        lay = QtWidgets.QVBoxLayout(f)
        f.setMinimumHeight(52)
        lay.setContentsMargins(10, 6, 10, 6)
        lay.setSpacing(1)
        c = QtWidgets.QLabel(caption)
        c.setProperty("dim", True)
        c.setStyleSheet("font-size:8pt;")
        v = QtWidgets.QLabel("—")
        v.setStyleSheet("font-weight:600; font-size:9pt;")
        v.setWordWrap(True)
        lay.addWidget(c)
        lay.addWidget(v)
        return f, v

    def _run_clicked(self) -> None:
        if self.ctl.running:
            self.ctl.pause_resume()
        else:
            confirm_and_start(self, self.ctl, self._confirmed)
        self._dynamic()

    def _static(self) -> None:
        m = self.ctl.model()
        if m is None:
            self.name.setText("No battery model")
            self.sub.setText("")
            return
        self.name.setText(m.name)
        self.sub.setText(f"{m.chemistry.split('(')[0].strip() or '—'} · {m.get('capacity_mah'):.0f} mAh · {m.get('v_nominal'):g} V")
        self.glyph.setPixmap(battery_glyph(56, m.chemistry))

    def refresh(self) -> None:
        self._tick += 1
        self.ctl.poll()
        if self._tick % 3 == 0 and self.isVisible():
            self._dynamic()

    def _dynamic(self) -> None:
        state = self.ctl.state
        p = self.ctl.progress()
        running = self.ctl.running
        label, color = {"idle": ("Ready", theme.TEXT_DIM), "running": ("Running", theme.GREEN), "paused": ("Paused", theme.ORANGE),
                        "depleted": ("Battery empty", theme.ERR), "error": ("Error", theme.ERR)}.get(state, (state, theme.TEXT_DIM))
        self.state.set(label, color)
        self.b_run.setText("⏸  Pause" if state == "running" else "▶  Resume" if state == "paused" else "▶  Start")
        self.b_stop.setEnabled(running)
        self.b_reset.setEnabled(p is not None)
        sp = self.ctl.spec()
        if p is not None and state in ("running", "paused"):
            est = p["estimate"]
            self.load_row[1].setText("Real-time (from DUT)" + (f"  ·  {est.mean_ma:.3g} mA avg" if est is not None else ""))
            self.out_row[1].setText(f"{p['v']:.2f} V / 0 – {self.ctl.limits_for(sp).max_a * 1e3:.0f} mA" if sp is not None else f"{p['v']:.2f} V")
        else:
            self.load_row[1].setText("—")
            self.out_row[1].setText(f"0 – {self.ctl.limits_for(sp).max_a * 1e3:.0f} mA ({sp.name})" if sp is not None else "no instrument")

    def cleanup(self) -> None:
        super().cleanup()
        try:
            self.ctl.changed.disconnect(self._static)
        except (TypeError, RuntimeError):
            pass


# ================================================================================================= recent events
EVENT_ICONS = {"start": ("▶", theme.GREEN), "stop": ("■", theme.TEXT_DIM), "pause": ("⏸", theme.ORANGE), "temp": ("◐", theme.PURPLE),
               "load": ("↯", theme.BLUE), "soc": ("▮", theme.GREEN), "warn": ("⚠", theme.ORANGE), "error": ("✗", theme.ERR)}


class BatteryEventsPanel(Panel):
    panel_type = "battery_events"
    default_title = "Recent Events"
    has_header = False

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        self.ctl = controller(ctx)
        self._n = -1
        lay = QtWidgets.QVBoxLayout()
        lay.setContentsMargins(12, 0, 12, 10)
        lay.setSpacing(4)
        self._root.addLayout(lay, 1)
        head = QtWidgets.QHBoxLayout()
        self.count = QtWidgets.QLabel("")
        self.count.setProperty("dim", True)
        clear = QtWidgets.QPushButton("Clear")
        clear.setProperty("kind", "ghost")
        clear.clicked.connect(self._clear)
        head.addWidget(self.count, 1)
        head.addWidget(clear)
        lay.addLayout(head)
        self.table = QtWidgets.QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["Run time", "", "Event", "Source"])
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setVisible(False)
        self.table.setShowGrid(False)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.NoSelection)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.Stretch)
        hh.setSectionResizeMode(3, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        lay.addWidget(self.table, 1)
        self._fill()

    def _clear(self) -> None:
        self.ctl.events.clear()
        self.ctl.events_changed_n += 1
        self._fill()

    def refresh(self) -> None:
        self.ctl.poll()
        if self.isVisible() and self.ctl.events_changed_n != self._n:
            self._fill()

    def _fill(self) -> None:
        self._n = self.ctl.events_changed_n
        ev = list(self.ctl.events)[:200]
        self.table.setRowCount(len(ev))
        for r, (t, kind, text, src) in enumerate(ev):
            h, rem = divmod(int(t), 3600)
            cells = [f"{h:02d}:{rem // 60:02d}:{rem % 60:02d}", EVENT_ICONS.get(kind, ("•", theme.TEXT_DIM))[0], text, f"({src})" if src else ""]
            for c, s in enumerate(cells):
                it = QtWidgets.QTableWidgetItem(s)
                if c == 1:
                    it.setForeground(QtGui.QBrush(QtGui.QColor(EVENT_ICONS.get(kind, ("•", theme.TEXT_DIM))[1])))
                elif c in (0, 3):
                    it.setForeground(QtGui.QBrush(QtGui.QColor(theme.TEXT_DIM)))
                self.table.setItem(r, c, it)
            self.table.setRowHeight(r, 24)
        self.count.setText(f"{len(ev)} event(s)" if ev else "No events yet: start the simulation")
