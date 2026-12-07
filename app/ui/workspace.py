"""Workspace: tabs of freely arrangeable panels (docks), layout presets, save/restore.

Each tab is a QMainWindow whose panels are dock widgets, so panels can be resized, split side-by-side or stacked,
tabbed together, dragged to rearrange, or floated as independent windows. Every tab has a control bar (layout mode,
sync switch, time range, play/pause monitoring, reset view). The layout, including dock geometry, serialises to
JSON and is restored on the next start.
"""
from __future__ import annotations

import base64
import copy
import uuid
from typing import Dict, List, Optional, Tuple

from PyQt6 import QtCore, QtGui, QtWidgets

from ..devices.specs import INSTRUMENT_KINDS, KIND_ATT, KIND_AWG, KIND_CHAMBER, KIND_LUXPROBE, KIND_OTII, KIND_SCOPE
from . import arrangement
from .context import AppContext
from .icons import icon
from .panels.analysis import AnalysisPanel
from .panels.base import Panel
from .panels.battery_info import BatteryInfoPanel
from .panels.battery_model import BatteryModelPanel
from .panels.battery_runtime import BatteryChartPanel, BatteryEventsPanel, BatteryRuntimePanel, BatteryStatusPanel
from .panels.battery_setup import BatterySetupPanel
from .panels.battery_views import BatteryCurvesPanel, BatteryEffectPanel
from .panels.compare import ComparePanel
from .standalone import StandaloneWindow
from .panels.attenuator import AttenuatorPanel
from .panels.funcgen import FuncGenPanel
from .panels.devicectl import DeviceControlPanel
from .panels.events import EventsPanel
from .panels.histogram import HistogramPanel
from .panels.logic import LogicPanel
from .panels.luxprobe import LuxProbePanel
from .panels.markers import MarkersPanel
from .panels.power_chart import PowerChartPanel
from .panels.power_states import PowerStatesPanel
from .panels.scope import OscilloscopePanel
from .panels.scope_test import ScopeLimitTestPanel
from .panels.eye import EyeDiagramPanel
from .panels.script_plot import ScriptPlotPanel
from .panels.scripts import ScriptsPanel
from .panels.series_chart import SeriesChartPanel
from .panels.summary import StatsPanel, TimeSelectionPanel
from .panels.temperature import TemperatureChamberPanel
from .panels.uart_log import UartLogPanel
from .panels.w_analysis import (FftPanel, PeaksPanel, SignalStatsPanel, SpectrogramPanel, ValueHistogramPanel, WaterfallPanel)
from .panels.w_indicators import GaugePanel, LevelPanel, RadialPanel, ReadoutPanel, StatusPanel
from .panels.w_monitors import DataLogPanel, DecodedMessagesPanel, HexViewPanel, LiveDataPanel, PacketInspectorPanel
from .panels.w_plots import (AreaChartPanel, BarChartPanel, CorrelationPanel, HeatmapPanel, LinePlotPanel, PieChartPanel,
                             ScatterPlotPanel, StackedBarPanel, StepPlotPanel, StripChartPanel, WaveformPanel, XYPlotPanel)
from .panels.sweep import SweepPanel
from .theme import ACCENT, TEXT, TEXT_DIM
from .widgets import ElidedLabel, SegmentedControl, ToggleSwitch

Qt = QtCore.Qt
H, V = Qt.Orientation.Horizontal, Qt.Orientation.Vertical

PANEL_TYPES = {
    "power_chart": ("Current Consumption", PowerChartPanel),
    "histogram": ("Current Histogram (Heatmap)", HistogramPanel),
    "uart_log": ("UART Logs", UartLogPanel),
    "logic": ("Logic Signals", LogicPanel),
    "series": ("Instrument Chart", SeriesChartPanel),
    "stats": ("Device Statistics", StatsPanel),
    "devicectl": ("Device Control", DeviceControlPanel),
    "attenuator": ("Attenuator Control", AttenuatorPanel),
    "funcgen": ("Function Generator", FuncGenPanel),
    "sweep": ("Sweep", SweepPanel),
    "chamber": ("Temperature Chamber Control", TemperatureChamberPanel),
    "scope": ("Oscilloscope", OscilloscopePanel),
    "eye": ("Eye Diagram", EyeDiagramPanel),
    "luxprobe": ("LuxProbe", LuxProbePanel),
    "scope_test": ("Scope Limit Test", ScopeLimitTestPanel),
    "scripts": ("Scripts", ScriptsPanel),
    "script_plot": ("Script Plot", ScriptPlotPanel),
    "timesel": ("Time Selection", TimeSelectionPanel),
    "markers": ("Markers", MarkersPanel),
    "analysis": ("Analysis (peaks, sleep/active, correlation)", AnalysisPanel),
    "events": ("Events", EventsPanel),
    "compare": ("Compare Windows", ComparePanel),
    "power_states": ("Power States", PowerStatesPanel),
    "battery_setup": ("Battery Model and Setup", BatterySetupPanel),
    "battery_info": ("Battery Info (model, datasheet, parameters)", BatteryInfoPanel),
    "battery_runtime": ("Battery Runtime", BatteryRuntimePanel),
    "battery_chart": ("Battery Runtime Chart", BatteryChartPanel),
    "battery_status": ("Battery Simulation Status", BatteryStatusPanel),
    "battery_events": ("Battery Recent Events", BatteryEventsPanel),
    "battery_curves": ("Battery Model Curves", BatteryCurvesPanel),
    "battery_effect": ("Battery Temperature Effect", BatteryEffectPanel),
    "battery_model": ("Battery Model Library (editor)", BatteryModelPanel),
    # ---- the widget library: indicators, plots, analysis, monitors (see ui/channels.py and panels/w_*.py)
    "w_readout": ("Digital Readout", ReadoutPanel),
    "w_gauge": ("Analog Gauge", GaugePanel),
    "w_radial": ("Radial Meter", RadialPanel),
    "w_level": ("Level Indicator / Progress Bars", LevelPanel),
    "w_status": ("Channel Status", StatusPanel),
    "w_plot": ("Multi-Channel Plot", LinePlotPanel),
    "w_step": ("Step Plot", StepPlotPanel),
    "w_scatter": ("Scatter Plot", ScatterPlotPanel),
    "w_area": ("Area Chart", AreaChartPanel),
    "w_strip": ("Strip Chart", StripChartPanel),
    "w_waveform": ("Waveform Display", WaveformPanel),
    "w_xy": ("XY Plot", XYPlotPanel),
    "w_bar": ("Bar Chart", BarChartPanel),
    "w_stacked": ("Stacked Bars", StackedBarPanel),
    "w_pie": ("Pie Chart", PieChartPanel),
    "w_heatmap": ("Heatmap", HeatmapPanel),
    "w_corr": ("Correlation Matrix", CorrelationPanel),
    "w_fft": ("FFT Spectrum", FftPanel),
    "w_spectrogram": ("Spectrogram", SpectrogramPanel),
    "w_waterfall": ("Waterfall Plot", WaterfallPanel),
    "w_hist": ("Value Histogram", ValueHistogramPanel),
    "w_peaks": ("Peak Detection", PeaksPanel),
    "w_signal": ("Signal Statistics", SignalStatsPanel),
    "w_live": ("Live Data", LiveDataPanel),
    "w_datalog": ("Data Log", DataLogPanel),
    "w_hex": ("Hex Viewer", HexViewPanel),
    "w_decoded": ("Decoded Messages", DecodedMessagesPanel),
    "w_packets": ("Packet Inspector", PacketInspectorPanel),
}

#: Panel types and presets of earlier versions (saved layouts and sessions still name them): "Voltage Control" is now the Sweep.
PANEL_ALIASES = {"voltage": "sweep"}
PRESET_ALIASES = {"voltage": "sweep"}

#: The "Add panel to this tab" menu has one submenu per category (a panel type missing here is listed under "Other").
PANEL_CATEGORIES = (
    ("Power and analysis", ("power_chart", "histogram", "stats", "timesel", "markers", "analysis", "events", "compare", "power_states")),
    ("Logs and signals", ("uart_log", "logic")),
    ("Instruments and control", ("devicectl", "attenuator", "funcgen", "series", "sweep", "chamber", "scope", "eye", "scope_test", "luxprobe")),
    ("Widgets - indicators", ("w_readout", "w_gauge", "w_radial", "w_level", "w_status")),
    ("Widgets - plots", ("w_plot", "w_step", "w_scatter", "w_area", "w_strip", "w_waveform", "w_xy", "w_bar", "w_stacked", "w_pie",
                         "w_heatmap", "w_corr")),
    ("Widgets - analysis", ("w_fft", "w_spectrogram", "w_waterfall", "w_hist", "w_peaks", "w_signal")),
    ("Widgets - monitors", ("w_live", "w_datalog", "w_hex", "w_decoded", "w_packets")),
    ("Battery simulation", ("battery_setup", "battery_info", "battery_runtime", "battery_chart", "battery_status", "battery_events",
                            "battery_curves", "battery_effect", "battery_model")),
    ("Scripting", ("scripts", "script_plot")),
)


def panel_menu_groups():
    """[(category, [(panel type, label)])] for the Add panel menu, in a stable order, every panel type exactly once."""
    seen = set()
    out = []
    for cat, keys in PANEL_CATEGORIES:
        items = [(k, PANEL_TYPES[k][0]) for k in keys if k in PANEL_TYPES]
        seen.update(k for k, _l in items)
        if items:
            out.append((cat, items))
    rest = [(k, v[0]) for k, v in PANEL_TYPES.items() if k not in seen]
    if rest:
        out.append(("Other", rest))
    return out


PRESETS = {
    "dashboard": "Main Analysis - full dashboard",
    "battery": "Battery Test - long-term consumption",
    "wakeup": "Wakeup Analysis - current, logic, log, correlation",
    "comparison": "Comparison - multi-device",
    "logic_view": "Logic View - signals, current, log",
    "side_by_side": "Side by side - chart | UART log",
    "stacked": "Stacked - chart over UART log",
    "analysis": "Chart + UART log + analysis",
    "sweep": "Sweep - step, ramp and repeat a supply voltage or current limit, an attenuation or a temperature and watch the current",
    "chamber": "Temperature Chamber Control - program the temperature of a climate chamber and watch it on the chart",
    "widgets": "Widget Dashboard - readouts, gauges, a multi-channel plot, spectrum, histogram, XY plot, terminal and data tables",
    "scope": "Oscilloscope - waveform, trigger, cursors, measurements, FFT and decoding of a bench oscilloscope",
    "luxprobe": "LuxProbe - a camera reads displays, lamps, dials and counters: define the regions, then watch the values",
    "batterysim": "Battery Simulation - make a PPK2, Otii Arc or power supply behave like a battery and predict the runtime",
    "scripts": "Scripts - a Python editor and console: drive the application with import ampersift",
    "devices": "Devices - a chart, statistics and control card for every device, a log card for every UART",
    "device": "One device - chart, histogram, statistics, control",
    "per_device": "One chart per device, shared time axis",
    "single_chart": "Single chart (all traces overlaid)",
    "empty": "Empty tab",
}
TAB_PRESETS = ["dashboard", "battery", "wakeup", "comparison", "logic_view", "devices", "sweep", "chamber", "instruments", "widgets", "scope",
               "luxprobe", "batterysim", "scripts"]
TAB_NAMES = {"dashboard": "Main Analysis", "battery": "Battery Test", "wakeup": "Wakeup Analysis",
             "comparison": "Comparison", "logic_view": "Logic View", "devices": "Devices",
             "sweep": "Sweep", "chamber": "Temperature Chamber Control", "instruments": "Instruments", "widgets": "Widgets",
             "scope": "Oscilloscope", "luxprobe": "LuxProbe", "batterysim": "Battery Simulation", "scripts": "Scripts"}
TIME_RANGES = [("10 s", 10.0), ("30 s", 30.0), ("1 min", 60.0), ("5 min", 300.0), ("15 min", 900.0),
               ("1 h", 3600.0), ("Full range", None)]
ATT_ROW_H = 520                                    # height of an attenuator's control card (header, channel cards, Set All Channels row)
ATT_CTL_W = 640                                    # and its width (two columns of channel cards)
CHAMBER_ROW_H = 340                                # height of a climate chamber's control card (temperature, setpoint, start / stop, alarm)
FUNCGEN_ROW_H = 560                                # height of a function generator's card (top bar, preview, two channel columns, generator settings)
FUNCGEN_CTL_W = 760                                # and its width (two channel columns side by side)
LUXPROBE_ROW_H = 420                               # height of a LuxProbe's card in the Instruments tab (its picture and side column)
SCOPE_CTL_W = 330                                  # width of the oscilloscope tab's control card
TIMEBASE_TYPES = ("power_chart", "histogram", "logic", "series")


def create_panel(ctx: AppContext, ptype: str, panel_id: Optional[str] = None, config: Optional[dict] = None) -> Panel:
    ptype = PANEL_ALIASES.get(ptype, ptype)
    if ptype not in PANEL_TYPES:
        raise KeyError(ptype)
    if ptype == "series" and "sync_group" not in (config or {}):          # an instrument chart joins the shared timeline
        config = dict(config or {}, sync_group="A")
    panel = PANEL_TYPES[ptype][1](ctx, panel_id)
    if config:
        panel.apply_config(config)
    return panel


# ------------------------------------------------------------------------------------------- card title bar
def style_title_button(b: QtWidgets.QToolButton) -> None:
    """Compact, fixed-size title-bar button (the global QSS padding would leave no room for the icon)."""
    b.setFixedSize(24, 22)
    b.setIconSize(QtCore.QSize(14, 14))
    b.setStyleSheet("QToolButton{padding:0; border:none; background:transparent;}"
                    "QToolButton:hover{background:#1b2d52; border-radius:4px;}"
                    "QToolButton::menu-indicator{image:none;}")


class DockTitleBar(QtWidgets.QWidget):
    """Bold title, sync state, sync selector and a ⋯ menu: the card header."""

    def __init__(self, dock: "PanelDock", panel: Panel) -> None:
        super().__init__()
        self.dock, self.panel = dock, panel
        self.setObjectName("cardSurface")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        lay = QtWidgets.QHBoxLayout(self)
        lay.setContentsMargins(12, 8, 8, 4)
        lay.setSpacing(4)
        self.title = ElidedLabel(panel.title)
        self.title.setProperty("title", True)
        self.sub = ElidedLabel("")
        self.sub.setProperty("dim", True)
        lay.addWidget(self.title)                # long titles / sync state shorten instead of widening the card
        lay.addWidget(self.sub)
        lay.addStretch(1)
        panel.sync_combo.setParent(self)           # the list of sync groups; the button below shows and changes it
        panel.sync_combo.hide()
        self.sync_btn = QtWidgets.QToolButton()
        self.sync_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.sync_btn.setPopupMode(QtWidgets.QToolButton.ToolButtonPopupMode.InstantPopup)
        self.sync_btn.setIconSize(QtCore.QSize(14, 14))
        self.sync_btn.setFixedHeight(22)
        self.sync_btn.setStyleSheet("QToolButton{padding:0 6px; border:none; background:transparent; font-size:8.5pt; color:#8da2c4;}"
                                    "QToolButton:hover{background:#1b2d52; border-radius:4px; color:#e8eefa;}"
                                    "QToolButton::menu-indicator{image:none;}")
        sync_menu = QtWidgets.QMenu(self.sync_btn)
        sync_menu.aboutToShow.connect(lambda m=sync_menu: (m.clear(), self._fill_sync_menu(m)))
        self.sync_btn.setMenu(sync_menu)
        self.copy_btn = self._tool("copy", "Copy image of this card to the clipboard  (Ctrl+Alt+C)", panel.copy_image)
        # the title bar keeps minimize / maximize / options; sync, copy and a panel's own buttons are entries of the options menu
        for w in (self.sync_btn, self.copy_btn, *panel.extra_title_widgets):
            w.setParent(self)
            w.hide()
        self.min_btn = self._tool("minimize", "Minimize card (restore it from the tray at the bottom of the tab)",
                                  lambda: dock.tab_action("minimize"))
        self.max_btn = self._tool("maximize", "Maximize card (double-click the title bar)", lambda: dock.tab_action("maximize"))
        lay.addWidget(self.min_btn)
        lay.addWidget(self.max_btn)
        self.menu_btn = QtWidgets.QToolButton()
        self.menu_btn.setIcon(icon("dots", TEXT_DIM, 16))
        style_title_button(self.menu_btn)
        self.menu_btn.setToolTip("Panel options")
        self.menu_btn.setPopupMode(QtWidgets.QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QtWidgets.QMenu(self.menu_btn)
        menu.aboutToShow.connect(lambda m=menu: (m.clear(), self._fill_menu(m)))
        self.menu_btn.setMenu(menu)
        lay.addWidget(self.menu_btn)
        panel.title_changed.connect(self._refresh)
        panel.sync_state_changed.connect(self._refresh)
        self._refresh()

    @staticmethod
    def _tool(kind: str, tip: str, slot) -> QtWidgets.QToolButton:
        b = QtWidgets.QToolButton()
        b.setIcon(icon(kind, TEXT_DIM, 14))
        b.setToolTip(tip)
        b.setAutoRaise(True)
        style_title_button(b)
        b.clicked.connect(lambda _=False: slot())
        return b

    def set_maximized(self, on: bool) -> None:
        self.max_btn.setIcon(icon("restore" if on else "maximize", TEXT_DIM, 14))
        self.max_btn.setToolTip("Restore the layout" if on else "Maximize card (double-click the title bar)")

    def _fit_labels(self) -> None:
        """The title keeps its text (up to ~150 px); the "(Synchronized)" note is dropped first when space is short."""
        self.title.setMinimumWidth(min(self.title.sizeHint().width(), 90))
        fixed = sum(w.sizeHint().width() for w in (self.min_btn, self.max_btn, self.menu_btn)) + 6 * 9 + 20
        need = fixed + self.title.sizeHint().width() + self.sub.sizeHint().width()
        self.sub.setVisible(bool(self.sub.text()) and self.width() >= need)

    def resizeEvent(self, ev) -> None:
        super().resizeEvent(ev)
        self._fit_labels()

    def mouseDoubleClickEvent(self, ev) -> None:
        self.dock.tab_action("maximize")
        ev.accept()

    def _refresh(self, *_a) -> None:
        self.title.setText(self.panel.title)
        self.sub.setText(("(Synchronized)" if self.panel.sync_group else "(Independent)") if self.panel.show_sync_state else "")
        self._refresh_sync_button()
        self._fit_labels()

    def _refresh_sync_button(self) -> None:
        group = self.panel.sync_group
        if group:
            self.sync_btn.setIcon(icon("link", ACCENT, 14))
            self.sync_btn.setText(self.sync_btn.fontMetrics().elidedText(group, Qt.TextElideMode.ElideRight, 64))
            self.sync_btn.setToolTip(f"Sync group {group}: this card shares zoom, pan, cursor and selection with the other cards "
                                     "of the group. Click to choose another group or to make the card independent.")
        else:
            self.sync_btn.setIcon(icon("unlink", TEXT_DIM, 14))
            self.sync_btn.setText("")
            self.sync_btn.setToolTip("Independent: this card is not synchronised with the others. Click to join a sync group.")

    def _fill_sync_menu(self, menu: QtWidgets.QMenu) -> None:
        combo = self.panel.sync_combo
        for i in range(combo.count()):
            act = menu.addAction(combo.itemText(i))
            act.setCheckable(True)
            act.setChecked(combo.itemData(i) == self.panel.sync_group)
            act.triggered.connect(lambda _=False, k=i: combo.setCurrentIndex(k))

    def _owner(self) -> Tuple[Optional["WorkspaceTabs"], Optional["WorkspaceTab"]]:
        """The tab container and the tab this card is in."""
        return self.dock.owner()

    def _fill_move_menu(self, menu: QtWidgets.QMenu) -> None:
        """*Move to tab*: every other tab, and a new one."""
        tabs, here = self._owner()
        if tabs is None:
            menu.setEnabled(False)
            return
        for t in tabs.tabs():
            if t is not here:
                menu.addAction(t.name + ("  (window)" if tabs.is_standalone(t) else ""), lambda tt=t: tabs.move_panel(self.panel, tt))
        if len(tabs.tabs()) > 1:
            menu.addSeparator()
        menu.addAction("New tab", lambda: tabs.move_panel(self.panel, tabs.new_tab(preset="empty")))

    def _fill_menu(self, m: QtWidgets.QMenu) -> None:
        m.addAction("Minimize", lambda: self.dock.tab_action("minimize"))
        m.addAction("Restore layout" if self.dock.maximized else "Maximize", lambda: self.dock.tab_action("maximize"))
        if hasattr(self.panel, "copy_image"):
            m.addAction("Copy image to clipboard", self.panel.copy_image)
            m.addAction("Save image…", self.panel.save_image)
        sep = m.addSeparator()
        if not self.panel.fill_all_menu(m):                 # the card's own entries, then the toolbar's: every setting is in this menu
            m.removeAction(sep)                             # (a card without options: no stray separator)
        for w in self.panel.extra_title_widgets:             # a panel's own title-bar buttons (annotate...) as submenus
            if w.menu() is not None:
                w.menu().aboutToShow.emit()
                sub = m.addMenu(w.property("menuTitle") or w.toolTip())
                sub.addActions(w.menu().actions())
        m.addSeparator()
        self._fill_sync_menu(m.addMenu("Sync group"))
        m.addSeparator()
        m.addAction("Rename panel…", self.dock._rename)
        m.addAction("Duplicate panel", self.panel.duplicate_requested.emit)
        self._fill_move_menu(m.addMenu("Move to tab"))
        a = m.addAction("Show toolbar")
        a.setCheckable(True)
        a.setChecked(self.panel.header.isVisible())
        a.toggled.connect(self.panel.header.setVisible)
        m.addSeparator()
        m.addAction("Float" if not self.dock.isFloating() else "Dock", lambda: self.dock.setFloating(not self.dock.isFloating()))
        m.addAction("Close panel", self.dock.request_close)


class DropHint(QtWidgets.QFrame):
    """The frame drawn over the tab (or the window's header) a card is about to be dropped on."""

    def __init__(self, parent: QtWidgets.QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("dropHint")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setStyleSheet(f"QFrame#dropHint {{ border: 2px solid {ACCENT}; background: rgba(74,163,255,46); border-radius: 4px; }}")
        self.hide()


class PanelDock(QtWidgets.QDockWidget):
    closed = QtCore.pyqtSignal(object)
    DRAG_POLL_MS = 40

    def __init__(self, panel: Panel) -> None:
        super().__init__(panel.title)
        self.panel = panel
        self.setObjectName(panel.panel_id)
        self.setWidget(panel)
        self.setFeatures(QtWidgets.QDockWidget.DockWidgetFeature.DockWidgetClosable
                         | QtWidgets.QDockWidget.DockWidgetFeature.DockWidgetMovable
                         | QtWidgets.QDockWidget.DockWidgetFeature.DockWidgetFloatable)
        self.maximized = False
        self.minimized = False
        self.title_bar = DockTitleBar(self, panel)
        if getattr(panel, "has_title_bar", True):
            self.setTitleBarWidget(self.title_bar)
        else:                                          # a panel that is only its content (the attenuator): no title strip, no buttons
            self.title_bar.setParent(self)
            self.title_bar.hide()
            bare = QtWidgets.QWidget()
            bare.setFixedHeight(0)
            self.setTitleBarWidget(bare)
            panel.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)             # (its options: right-click)
            panel.customContextMenuRequested.connect(self._panel_menu)
        panel.title_changed.connect(self.setWindowTitle)
        # ---- dragging the card by its title bar onto another tab (see _drag_tick)
        self._drag_timer = QtCore.QTimer(self)
        self._drag_timer.setInterval(self.DRAG_POLL_MS)
        self._drag_timer.timeout.connect(self._drag_tick)
        self._dragged = False                          # the card was lifted (it floated) during this press
        self._hint: Optional[DropHint] = None
        self.title_bar.installEventFilter(self)

    # ------------------------------------------------------------------------------------------ dragging a card to another tab
    def owner(self) -> Tuple[Optional["WorkspaceTabs"], Optional["WorkspaceTab"]]:
        """The tab container and the tab this card is in."""
        w = self.parent()
        while w is not None and not isinstance(w, WorkspaceTab):
            w = w.parent()
        if w is None:
            return None, None
        o = w.parent()
        while o is not None and not isinstance(o, WorkspaceTabs):
            o = o.parent()
        if o is None:                                  # (a standalone tab: its window knows the container)
            o = getattr(w.window(), "tabs", None)
        return o, w

    def eventFilter(self, obj, ev) -> bool:
        if obj is self.title_bar and ev.type() == QtCore.QEvent.Type.MouseButtonPress and ev.button() == Qt.MouseButton.LeftButton:
            self._dragged = False
            self._drag_timer.start()                   # (Qt moves the card; this only watches where the pointer is and when it is let go)
        return False

    def _pointer(self) -> Tuple[QtCore.QPoint, bool]:
        """Where the pointer is (global) and whether the left button is down."""
        return QtGui.QCursor.pos(), bool(QtWidgets.QApplication.mouseButtons() & Qt.MouseButton.LeftButton)

    def drop_target(self, pos: QtCore.QPoint):
        """``(tab, widget to frame, rectangle in it)`` for the tab header or the standalone window under the global point ``pos`` that this card could
        be dropped on, or None."""
        tabs, here = self.owner()
        if tabs is None:
            return None
        bar = tabs.tabBar()
        local = bar.mapFromGlobal(pos)
        if bar.rect().contains(local):
            i = bar.tabAt(local)
            if i >= 0 and tabs.widget(i) is not here:
                return tabs.widget(i), bar, bar.tabRect(i)
            return None
        for w in tabs._floating:
            if w.tab is not here and w.isVisible() and w.frameGeometry().contains(pos):
                return w.tab, w._header, w._header.rect()
        return None

    def _show_hint(self, target) -> None:
        if target is None:
            if self._hint is not None:
                self._hint.hide()
            return
        _tab, widget, rect = target
        if self._hint is None or self._hint.parent() is not widget:
            if self._hint is not None:
                self._hint.deleteLater()
            self._hint = DropHint(widget)
        self._hint.setGeometry(rect)
        self._hint.show()
        self._hint.raise_()

    def _drag_tick(self) -> None:
        pos, left = self._pointer()
        self._dragged = self._dragged or self.isFloating()
        target = self.drop_target(pos) if self._dragged else None
        self._show_hint(target)
        if left:
            return
        self._drag_timer.stop()
        self._show_hint(None)
        was, self._dragged = self._dragged, False
        if was and target is not None:
            self._drop_on(target[0])

    def _drop_on(self, tab: "WorkspaceTab") -> None:
        tabs, _here = self.owner()
        if tabs is None:
            return
        if self.isFloating():
            self.setFloating(False)                    # (back where it was, then moved: a card never stays loose over a tab header)
        tabs.move_panel(self.panel, tab)

    def _panel_menu(self, pos) -> None:
        menu = QtWidgets.QMenu(self.panel)
        self.title_bar._fill_menu(menu)
        menu.exec(self.panel.mapToGlobal(pos))

    def tab_action(self, what: str) -> None:
        """minimize / maximize / restore are tab-level operations (they need the sibling cards)."""
        tab = self.parent()
        while tab is not None and not isinstance(tab, WorkspaceTab):
            tab = tab.parent()
        if tab is not None:
            getattr(tab, what + "_panel")(self.panel)

    def closeEvent(self, ev) -> None:
        ev.accept()
        self.closed.emit(self)

    def request_close(self) -> None:
        """What the user's "Close panel" does: a card with unsaved work (the script editor) asks first."""
        can_close = getattr(self.panel, "can_close", None)
        if can_close is None or can_close():
            self.close()

    def _rename(self) -> None:
        text, ok = QtWidgets.QInputDialog.getText(self, "Rename panel", "Title:", text=self.panel.title)
        if ok and text.strip():
            self.panel.set_title(text.strip())


# ----------------------------------------------------------------------------------------------- one tab
class WorkspaceTab(QtWidgets.QMainWindow):
    panels_changed = QtCore.pyqtSignal()

    def __init__(self, ctx: AppContext, name: str) -> None:
        super().__init__()
        self.ctx = ctx
        self.name = name
        self.preset: Optional[str] = None
        self.preset_arg: Optional[str] = None             # e.g. the device a "device" tab belongs to
        self.layout_mode = "side_by_side"
        self.time_range: Optional[float] = 60.0
        self.docks: Dict[str, PanelDock] = {}
        self._slots: Dict[str, PanelDock] = {}
        self._size_plan: list = []
        self._plan_inner_first = False           # True: the plan is in the order to apply (``arrange_panels``); False: rows first (presets)
        self.setDockOptions(QtWidgets.QMainWindow.DockOption.AllowNestedDocks
                            | QtWidgets.QMainWindow.DockOption.AllowTabbedDocks
                            | QtWidgets.QMainWindow.DockOption.AnimatedDocks)
        self.setDocumentMode(True)
        self.setContentsMargins(6, 0, 6, 6)       # the outer gap equals the 6 px between cards
        self.hint = QtWidgets.QLabel("This tab has no panels.\nUse  View ▸ Add panel  or pick a layout preset.")
        self.hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.hint.setProperty("dim", True)
        self.hint.setStyleSheet("background: transparent;")
        self.setCentralWidget(self.hint)
        self._max_state: Optional[QtCore.QByteArray] = None
        self._maximized_id: Optional[str] = None
        self._build_bar()
        self._build_tray()
        self._update_hint()

    # ------------------------------------------------------------------ control bar
    def _build_bar(self) -> None:
        self.bar = QtWidgets.QToolBar("Workspace")
        self.bar.setObjectName("workspaceBar")                  # (QMainWindow.saveState needs every toolbar named)
        self.bar.setMovable(False)
        self.bar.setFloatable(False)
        self.bar.setIconSize(QtCore.QSize(16, 16))
        self.bar.setStyleSheet("QToolBar{background:#091022; padding:4px 8px; spacing:8px;}")
        self.addToolBar(Qt.ToolBarArea.TopToolBarArea, self.bar)
        # panels are arranged by dragging and resizing; the layout-mode control stays as a hidden state holder (rearrange / saved state)
        self.seg = SegmentedControl([("side_by_side", "Side by side"), ("stacked", "Stacked"), ("independent", "Independent")])
        self.seg.set_current(self.layout_mode)
        self.seg.changed.connect(self.rearrange)
        self.seg.setParent(self)
        self.seg.hide()
        # the sync switch lives in the View menu ("Sync panels"); this hidden switch holds the state
        self.sync_switch = ToggleSwitch(True)
        self.sync_switch.toggled.connect(self.set_sync)
        self.sync_switch.setParent(self)
        self.sync_switch.hide()
        self.range_combo = QtWidgets.QComboBox()
        for label, v in TIME_RANGES:
            self.range_combo.addItem(label, v)
        self.range_combo.setCurrentIndex(2)
        self.range_combo.setMinimumWidth(100)
        self.range_combo.currentIndexChanged.connect(self._range_changed)
        # the tab toolbar is gone: the time range is View > Time range, the layout / sync controls are menu entries too
        self.range_combo.setParent(self)
        self.range_combo.hide()
        self.bar.hide()
        self.goto_btn = QtWidgets.QToolButton()
        self.goto_btn.setIcon(icon("calendar", TEXT))
        self.goto_btn.setToolTip("Go to a time…")
        self.goto_btn.clicked.connect(self._goto_time)
        self.play_btn = QtWidgets.QToolButton()
        self.play_btn.setToolTip("Pause / resume live monitoring (acquisition and recording continue)")
        self.play_btn.clicked.connect(lambda: self.ctx.set_display_paused(not self.ctx.display_paused))
        self.reset_btn = QtWidgets.QToolButton()
        self.reset_btn.setIcon(icon("refresh", TEXT))
        self.reset_btn.setToolTip("Reset view: follow the newest data with this time range, re-fit the current axis")
        self.reset_btn.clicked.connect(self.reset_view)
        for w in (self.goto_btn, self.play_btn, self.reset_btn):      # live pause / reset live in the header, "Go to time" in the View menu
            w.setParent(self)
            w.hide()
        self.ctx.mode_changed.connect(self._update_play_icon)
        self._update_play_icon()

    # ---------------------------------------------------------------- minimize / maximize
    def _build_tray(self) -> None:
        """Strip at the bottom listing minimized cards; click one to bring it back."""
        self.tray = QtWidgets.QToolBar("Minimized cards")
        self.tray.setObjectName("tray")
        self.tray.setMovable(False)
        self.tray.setFloatable(False)
        self.tray.setStyleSheet("QToolBar{background:#091022; padding:3px 8px; spacing:6px; border-top:1px solid #1d3358;}")
        self.tray.addWidget(QtWidgets.QLabel("Minimized:"))
        self.tray.widgetForAction(self.tray.actions()[0]).setProperty("dim", True)
        self._tray_btns: Dict[str, QtWidgets.QToolButton] = {}
        self.addToolBar(Qt.ToolBarArea.BottomToolBarArea, self.tray)
        self.tray.setVisible(False)

    def _tray_sync(self) -> None:
        for pid in [k for k in self._tray_btns if k not in self.docks or not self.docks[k].minimized]:
            b = self._tray_btns.pop(pid)
            self.tray.removeAction(b.property("action"))
            b.deleteLater()
        for pid, d in self.docks.items():
            if d.minimized and pid not in self._tray_btns:
                b = QtWidgets.QToolButton()
                b.setIcon(icon("maximize", TEXT, 12))
                b.setText(d.panel.title)
                b.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
                b.setToolTip("Restore this card")
                b.clicked.connect(lambda _=False, p=d.panel: self.minimize_panel(p))
                b.setProperty("action", self.tray.addWidget(b))
                self._tray_btns[pid] = b
        for pid, b in self._tray_btns.items():
            b.setText(self.docks[pid].panel.title)
        self.tray.setVisible(bool(self._tray_btns))

    def minimize_panel(self, panel: Panel) -> None:
        """Toggle: hide the card into the tray (layout slot is kept) or bring it back."""
        dock = self.docks.get(panel.panel_id)
        if dock is None:
            return
        if self._maximized_id:
            self.restore_layout()
        dock.minimized = not dock.minimized
        if dock.minimized:
            if dock.isFloating():
                dock.setFloating(False)
            dock.hide()
        else:
            dock.show()
            QtCore.QTimer.singleShot(0, lambda: panel.refresh())
        self._tray_sync()

    def maximize_panel(self, panel: Panel) -> None:
        """Toggle: show only this card using the whole tab; restoring brings back the saved layout."""
        dock = self.docks.get(panel.panel_id)
        if dock is None:
            return
        if self._maximized_id:
            was = self._maximized_id
            self.restore_layout()
            if was == panel.panel_id:
                return
        if dock.minimized:
            dock.minimized = False
            self._tray_sync()
        if dock.isFloating():
            dock.setFloating(False)
        self._max_state = self.saveState()
        self._maximized_id = panel.panel_id
        for d in self.docks.values():
            d.maximized = d is dock
            d.title_bar.set_maximized(d is dock)
            if d is not dock:
                d.hide()
        dock.show()
        QtCore.QTimer.singleShot(0, panel.refresh)

    def restore_layout(self) -> None:
        if not self._maximized_id:
            return
        self._maximized_id = None
        st, self._max_state = self._max_state, None
        for d in self.docks.values():
            d.maximized = False
            d.title_bar.set_maximized(False)
        if st is not None:
            self.restoreState(st)
            self.bar.hide()                              # (a saved layout may carry the old toolbar's visibility)
        for d in self.docks.values():
            if d.minimized:
                d.hide()
            else:
                d.show()
        QtCore.QTimer.singleShot(0, self._apply_size_plan_if_default)

    def _apply_size_plan_if_default(self) -> None:
        self.refresh()

    def _update_play_icon(self) -> None:
        paused = self.ctx.display_paused
        self.play_btn.setIcon(icon("play" if paused else "pause", "#35d07f" if paused else TEXT))

    def set_sync(self, on: bool) -> None:
        for p in self.panels():
            if p.panel_type not in ("compare", "devicectl", "attenuator", "funcgen", "markers", "scope", "scripts", "script_plot") and not p.panel_type.startswith("w_"):
                p.set_sync_group("A" if on else "")
        self.sync_switch.blockSignals(True)
        self.sync_switch.setChecked(on)
        self.sync_switch.blockSignals(False)
        if not on:
            self.layout_mode = "independent"
            self.seg.set_current("independent")
        elif self.layout_mode == "independent":
            self.layout_mode = "side_by_side"
            self.seg.set_current("side_by_side")

    def _sync_switch_from_panels(self) -> None:
        on = any(p.sync_group for p in self.panels() if p.panel_type in ("power_chart", "uart_log", "histogram", "logic", "series"))
        self.sync_switch.blockSignals(True)
        self.sync_switch.setChecked(on)
        self.sync_switch.blockSignals(False)

    def _range_changed(self) -> None:
        self.time_range = self.range_combo.currentData()
        for p in self.panels():
            if p.panel_type in TIMEBASE_TYPES:
                p.set_time_range(self.time_range)

    def _goto_time(self) -> None:
        sel = self.ctx.selection
        sid = sel.traces[0][0] if sel and sel.traces else "live"
        ext = self.ctx.session(sid).time_extent() if self.ctx.session(sid) else None
        if not ext:
            return
        t0, t1 = self.ctx.display_s(sid, ext[0]), self.ctx.display_s(sid, ext[1])
        val, ok = QtWidgets.QInputDialog.getDouble(self, "Go to time", f"Seconds on the session timeline ({t0:.3f} … {t1:.3f}):",
                                                   (t0 + t1) / 2, t0, t1, 6)
        if ok:
            self.ctx.navigate.emit(val, sid)

    def reset_view(self) -> None:
        for p in self.panels():
            if p.panel_type in TIMEBASE_TYPES:
                p.set_time_range(self.time_range)
            if p.panel_type == "power_chart":
                p.act_auto_y.setChecked(True)

    # ------------------------------------------------------------------ panels
    def _update_hint(self) -> None:
        empty = not self.docks
        self.hint.setMaximumSize(*((16777215, 16777215) if empty else (0, 0)))
        self.hint.setVisible(empty)

    def panels(self) -> List[Panel]:
        return [d.panel for d in self.docks.values()]

    def add_panel(self, ptype: str, config: Optional[dict] = None, panel_id: Optional[str] = None,
                  split_with: Optional[PanelDock] = None, orientation=H,
                  area=Qt.DockWidgetArea.TopDockWidgetArea, slot: str = "") -> Panel:
        if self._maximized_id:
            self.restore_layout()
        panel = create_panel(self.ctx, ptype, panel_id, config)
        panel.slot = slot
        dock = PanelDock(panel)
        dock.closed.connect(self._dock_closed)
        panel.duplicate_requested.connect(lambda p=panel: self.duplicate_panel(p))
        panel.close_requested.connect(dock.request_close)
        self.addDockWidget(area, dock)
        if split_with is not None:
            self.splitDockWidget(split_with, dock, orientation)
        self.docks[panel.panel_id] = dock
        if slot:
            self._slots[slot] = dock
        self._update_hint()
        self.panels_changed.emit()
        return panel

    def _dock_closed(self, dock: PanelDock) -> None:
        self.remove_panel(dock.panel)

    def release_panel(self, panel: Panel) -> Optional[PanelDock]:
        """Take a card out of this tab *without* closing it (the card, its settings and its data stay alive): the first half of moving it to
        another tab. Returns its dock, or None when the card is not in this tab."""
        if self._maximized_id:
            self.restore_layout()
        dock = self.docks.pop(panel.panel_id, None)
        if dock is None:
            return None
        dock.minimized = False
        for k, v in list(self._slots.items()):
            if v is dock:
                del self._slots[k]
        panel.slot = ""
        try:
            dock.closed.disconnect(self._dock_closed)
        except (TypeError, RuntimeError):
            pass
        try:
            panel.duplicate_requested.disconnect()
        except (TypeError, RuntimeError):
            pass
        self.removeDockWidget(dock)
        dock.setParent(None)
        self._tray_sync()
        self._update_hint()
        self.panels_changed.emit()
        return dock

    def adopt_dock(self, dock: PanelDock) -> Panel:
        """Take a card that another tab let go (``release_panel``) next to this tab's last card; the second half of moving it."""
        if self._maximized_id:
            self.restore_layout()
        panel = dock.panel
        existing = list(self.docks.values())
        dock.closed.connect(self._dock_closed)
        panel.duplicate_requested.connect(lambda p=panel: self.duplicate_panel(p))
        self.addDockWidget(Qt.DockWidgetArea.TopDockWidgetArea, dock)
        if existing:
            self.splitDockWidget(existing[-1], dock, V if panel.panel_type in ("analysis", "events", "compare", "markers", "stats", "timesel") else H)
        dock.show()
        self.docks[panel.panel_id] = dock
        self._update_hint()
        self.panels_changed.emit()
        return panel

    def remove_panel(self, panel: Panel) -> None:
        if self._maximized_id:
            self.restore_layout()
        dock = self.docks.pop(panel.panel_id, None)
        if dock is None:
            return
        dock.minimized = False
        for k, v in list(self._slots.items()):
            if v is dock:
                del self._slots[k]
        panel.cleanup()
        self.removeDockWidget(dock)
        dock.setParent(None)
        dock.deleteLater()
        self._tray_sync()
        self._update_hint()
        self.panels_changed.emit()

    def confirm_discard(self) -> bool:
        """False when a card holds unsaved work (a script) and the user chose to keep it instead of closing or replacing the tab."""
        return all(p.can_close() for p in self.panels() if hasattr(p, "can_close"))

    def clear(self) -> None:
        for p in list(self.panels()):
            self.remove_panel(p)

    def duplicate_panel(self, panel: Panel) -> None:
        src = self.docks.get(panel.panel_id)
        self.add_panel(panel.panel_type, copy.deepcopy(panel.to_config()), split_with=src, orientation=H)

    # --------------------------------------------------------------------- presets
    def apply_preset(self, preset: str, arg: Optional[str] = None) -> None:
        preset = PRESET_ALIASES.get(preset, preset)
        self.clear()
        self.preset = preset
        self.preset_arg = arg
        self._build(preset, reuse=False)
        QtCore.QTimer.singleShot(50, self._apply_size_plan)
        self.set_sync(preset != "empty")
        self.layout_mode = "side_by_side"
        self.seg.set_current("side_by_side")
        self.range_combo.blockSignals(True)
        self.range_combo.setCurrentIndex(self.range_combo.findData(self.time_range))
        self.range_combo.blockSignals(False)
        self._range_changed()

    def _build(self, name: str, reuse: bool) -> None:
        name = PRESET_ALIASES.get(name, name)
        placed: List[PanelDock] = []
        self._size_plan = []
        self._plan_inner_first = False

        def get(slot: str, ptype: str, cfg: Optional[dict] = None) -> Optional[PanelDock]:
            if reuse:
                dock = self._slots.get(slot)
                if dock is not None:
                    dock.show()
                return dock
            p = self.add_panel(ptype, cfg or {}, slot=slot)
            return self.docks[p.panel_id]

        def put(a: Optional[PanelDock], b: Optional[PanelDock], orient=None) -> None:
            if b is None:
                return
            if orient is None or (a is None and not placed):
                if reuse:
                    self.addDockWidget(Qt.DockWidgetArea.TopDockWidgetArea, b)
                placed.append(b)
                return
            anchor = a if a is not None else placed[-1]
            self.addDockWidget(Qt.DockWidgetArea.TopDockWidgetArea, b)
            self.splitDockWidget(anchor, b, orient)
            placed.append(b)

        def sizes(docks, sz, orient):
            ds = [d for d in docks if d is not None]
            if len(ds) == len(sz):
                self.resizeDocks(ds, sz, orient)
                self._size_plan.append((ds, list(sz), orient))      # re-applied once the tab is laid out

        S = {"sync_group": "A"}
        chart_cfg = dict(S, toolbar=False)
        live = self.ctx.live

        def control(slot: str, sid: Optional[str], nm: str) -> Optional[PanelDock]:
            """The control card of an instrument: an attenuator has its own (Attenuator Control), the others Device Control."""
            info = live.sources.get(sid) if sid else None
            if info is not None and info.kind == KIND_ATT:
                return get(slot, "attenuator", {"source": sid, "pinned": True})
            if info is not None and info.kind == KIND_LUXPROBE:
                return get(slot, "luxprobe", {"source": sid, "pinned": True})
            if info is not None and info.kind == KIND_AWG:
                return get(slot, "funcgen", {"source": sid, "pinned": True})
            return get(slot, "devicectl", {"source": sid, "pinned": True, "title": f"{nm} - Control"})
        if name == "sweep":
            vol = get("volt", "sweep", {})
            chart = get("chart", "power_chart", dict(chart_cfg, follow_window_s=120.0))
            ctl = get("ctl", "devicectl", {})
            stats = get("stats", "stats", {})
            put(None, vol)
            put(vol, chart, H)
            put(chart, stats, V)
            put(stats, ctl, H)
            sizes([vol, chart], [560, 900], H)
            sizes([chart, stats], [560, 300], V)
            sizes([stats, ctl], [450, 450], H)
        elif name == "widgets":
            r1, r2 = get("w-readout", "w_readout", {}), get("w-plot", "w_plot", {})       # the rows first (their left cards) ...
            r3, r4 = get("w-terminal", "uart_log", dict(S)), get("w-decoded", "w_decoded", {})
            put(None, r1)
            put(r1, r2, V)
            put(r2, r3, V)
            put(r3, r4, V)
            gauge, radial, status = get("w-gauge", "w_gauge", {}), get("w-radial", "w_radial", {}), get("w-status", "w_status", {})
            put(r1, gauge, H)                                                              # ... then the cards of each row
            put(gauge, radial, H)
            put(radial, status, H)
            fft = get("w-fft", "w_fft", {})
            put(r2, fft, H)
            hist, xy = get("w-hist", "w_hist", {}), get("w-xy", "w_xy", {})
            put(r3, hist, H)
            put(hist, xy, H)
            live, dlog = get("w-live", "w_live", {}), get("w-datalog", "w_datalog", {})
            put(r4, live, H)
            put(live, dlog, H)
            sizes([r1, r2, r3, r4], [235, 320, 260, 220], V)
            sizes([r1, gauge, radial, status], [480, 300, 270, 330], H)
            sizes([r2, fft], [800, 520], H)
            sizes([r3, hist, xy], [560, 400, 400], H)
            sizes([r4, live, dlog], [560, 360, 440], H)
        elif name == "chamber":
            sid = self.preset_arg or next((s for s in live.series_ids() if getattr(live.sources.get(s), "kind", "") == KIND_CHAMBER), None)
            nm = live.source_name(sid) if sid else "Chamber"
            prog = get("chamber", "chamber", {"source": sid, "pinned": True} if sid else {})
            chart = get(f"chart-{sid}", "series", dict(chart_cfg, device=["live", sid] if sid else None, pinned=True,
                                                       title=f"{nm} - Chart"))
            ctl = get("ctl", "devicectl", {"source": sid, "pinned": True, "title": f"{nm} - Control"})
            put(None, prog)
            put(prog, chart, H)
            put(chart, ctl, V)
            sizes([prog, chart], [560, 900], H)
            sizes([chart, ctl], [480, CHAMBER_ROW_H], V)
        elif name == "batterysim":
            setup = get("setup", "battery_setup", {})
            info = get("info", "battery_info", {})
            run = get("run", "battery_runtime", {})
            chart = get("chart", "battery_chart", {})
            status = get("status", "battery_status", {})
            events = get("events", "battery_events", {})
            curves = get("curves", "battery_curves", {})
            effect = get("effect", "battery_effect", {})
            put(None, setup)                                 # three columns ... (setup | runtime | model)
            put(setup, run, H)
            put(setup, info, V)
            put(run, curves, H)
            put(run, chart, V)                               # ... each a stack of cards
            put(chart, status, V)
            put(status, events, V)
            put(curves, effect, V)
            sizes([setup, run, curves], [350, 760, 380], H)
            sizes([setup, info], [525, 400], V)
            sizes([run, chart, status, events], [120, 296, 234, 182], V)
            sizes([curves, effect], [470, 440], V)
        elif name == "scripts":
            put(None, get("scripts", "scripts", {}))
        elif name == "scope":
            sid = self.preset_arg or (live.scope_ids() or [None])[0]
            nm = live.source_name(sid) if sid else "Oscilloscope"
            scope = get("scope", "scope", {"device": ["live", sid], "pinned": True} if sid else {})
            put(None, scope)
            if hasattr(DeviceControlPanel, "_load_scope"):              # the control card has an oscilloscope page
                ctl = get("ctl", "devicectl", {"source": sid, "pinned": True, "title": f"{nm} - Control"})
                put(scope, ctl, H)
                sizes([scope, ctl], [1000, SCOPE_CTL_W], H)
        elif name == "luxprobe":
            sid = self.preset_arg or next((s for s in live.series_ids() if getattr(live.sources.get(s), "kind", "") == KIND_LUXPROBE), None)
            nm = live.source_name(sid) if sid else "LuxProbe"
            probe = get("luxprobe", "luxprobe", {"source": sid, "pinned": True} if sid else {})
            chart = get(f"chart-{sid}", "series", dict(chart_cfg, device=["live", sid] if sid else None, pinned=True, title=f"{nm} - Properties"))
            put(None, probe)
            put(probe, chart, V)
            sizes([probe, chart], [560, 240], V)
        elif name == "devices":
            sids = live.stream_ids()
            uids = live.uart_ids()
            rows = []
            for sid in sids:
                nm = live.source_name(sid)
                pin = {"device": ["live", sid], "pinned": True}
                chart = get(f"chart-{sid}", "power_chart", dict(chart_cfg, traces=[["live", sid]], auto_live=False,
                                                                 title=f"{nm} - Current"))
                stats = get(f"stats-{sid}", "stats", dict(pin, title=f"{nm} - Statistics"))
                ctl = get(f"ctl-{sid}", "devicectl", {"source": sid, "pinned": True, "title": f"{nm} - Control"})
                rows.append((chart, stats, ctl))
            if not rows:
                rows.append((get("chart", "power_chart", dict(chart_cfg)), get("stats", "stats", {}), get("ctl", "devicectl", {})))
            logs = [get(f"uart-{u}", "uart_log", dict(S, sources=[u], title=f"UART - {live.source_name(u)}")) for u in uids]
            if not logs:
                logs = [get("log", "uart_log", dict(S))]
            for i, (chart, _s, _c) in enumerate(rows):                      # rows first ...
                put(rows[i - 1][0] if i else None, chart, V if i else None)
            put(rows[-1][0], logs[0], V)
            for i in range(1, len(logs)):
                put(logs[i - 1], logs[i], H)
            for chart, stats, ctl in rows:                                   # ... then each row's columns
                put(chart, stats, H)
                put(stats, ctl, H)
                sizes([chart, stats, ctl], [900, 330, 330], H)
            log_h = 230
            sizes([r[0] for r in rows] + [logs[0]], [max(160, (820 - log_h) // len(rows))] * len(rows) + [log_h], V)
            if len(logs) > 1:
                sizes(logs, [1000 // len(logs)] * len(logs), H)
        elif name == "instruments":
            rows = []
            need = []                                                          # least row height per instrument (its control page)
            for sid in live.series_ids():
                nm = live.source_name(sid)
                chart = get(f"chart-{sid}", "series", dict(chart_cfg, device=["live", sid], pinned=True, title=f"{nm} - Chart"))
                ctl = control(f"ctl-{sid}", sid, nm)
                rows.append((chart, ctl))
                info = live.sources.get(sid)
                need.append(ATT_ROW_H if info is not None and info.kind == KIND_ATT else
                            FUNCGEN_ROW_H if info is not None and info.kind == KIND_AWG else
                            CHAMBER_ROW_H if info is not None and info.kind == KIND_CHAMBER else
                            LUXPROBE_ROW_H if info is not None and info.kind == KIND_LUXPROBE else 220)
            for i, (chart, _c) in enumerate(rows):                            # rows first ...
                put(rows[i - 1][0] if i else None, chart, V if i else None)
            if rows:
                sizes([r[0] for r in rows], [max(n, 820 // len(rows)) for n in need], V)
            for (chart, ctl), sid in zip(rows, live.series_ids()):             # ... then each row's columns
                put(chart, ctl, H)
                info = live.sources.get(sid)
                sizes([chart, ctl], [700, ATT_CTL_W] if info is not None and info.kind == KIND_ATT else [500, FUNCGEN_CTL_W] if info is not None and info.kind == KIND_AWG
                      else [500, 900] if info is not None and info.kind == KIND_LUXPROBE else [1000, 380], H)
        elif name == "instrument":
            sid = self.preset_arg
            nm = live.source_name(sid) if sid else "Instrument"
            chart = get(f"chart-{sid}", "series", dict(chart_cfg, device=["live", sid] if sid else None, pinned=True,
                                                       title=f"{nm} - Chart"))
            ctl = control("ctl", sid, nm)
            info = live.sources.get(sid) if sid else None
            put(None, chart)
            put(chart, ctl, H)
            sizes([chart, ctl], [700, ATT_CTL_W] if info is not None and info.kind == KIND_ATT else [500, FUNCGEN_CTL_W] if info is not None and info.kind == KIND_AWG
                  else [1000, 380], H)
        elif name == "device":
            sid = self.preset_arg or (live.stream_ids() or [None])[0]
            nm = live.source_name(sid) if sid else "Device"
            ref = ["live", sid] if sid else None
            pin = {"device": ref, "pinned": True} if ref else {}
            chart = get(f"chart-{sid}", "power_chart", dict(chart_cfg, traces=[ref] if ref else [], auto_live=False,
                                                             title=f"{nm} - Current"))
            hist = get("hist", "histogram", dict(S, **pin, title=f"{nm} - Histogram"))
            log = get("log", "uart_log", dict(S))
            stats = get("stats", "stats", dict(pin, title=f"{nm} - Statistics"))
            ctl = get("ctl", "devicectl", {"source": sid, "pinned": True, "title": f"{nm} - Control"})
            tsel = get("tsel", "timesel", dict(pin))
            put(None, chart)
            put(chart, log, V)
            put(chart, hist, H)
            put(log, stats, H)
            put(stats, ctl, H)
            put(ctl, tsel, H)
            info = live.sources.get(sid) if sid else None
            ctl_h = 360 if info is not None and info.kind == KIND_OTII else 300      # (the Arc page has more rows than the PPK2 page)
            sizes([chart, log], [840 - ctl_h, ctl_h], V)
            sizes([chart, hist], [980, 460], H)
            sizes([log, stats, ctl, tsel], [430, 330, 330, 340], H)
        elif name == "dashboard":
            chart = get("chart", "power_chart", chart_cfg)
            hist = get("hist", "histogram", dict(S))
            log = get("log", "uart_log", dict(S))
            logic = get("logic", "logic", dict(S))
            stats = get("stats", "stats", {})
            ctl = get("ctl", "devicectl", {})
            cmp_ = get("cmp", "power_chart", dict(chart_cfg, title="Multi Device Comparison", follow_window_s=60.0))
            tsel = get("tsel", "timesel", {})
            mk = get("mk", "markers", {})
            put(None, chart)                  # rows first ...
            put(chart, log, V)
            put(log, ctl, V)
            sizes([chart, log, ctl], [330, 255, 340], V)      # row heights while the rows are still one vertical split
            put(chart, hist, H)               # ... then the columns of each row
            put(log, logic, H)
            put(logic, stats, H)
            put(ctl, cmp_, H)
            put(cmp_, tsel, H)
            put(tsel, mk, V)
            sizes([chart, hist], [980, 480], H)
            sizes([log, logic, stats], [560, 470, 330], H)
            sizes([ctl, cmp_, tsel], [330, 720, 340], H)
            sizes([tsel, mk], [150, 150], V)
        elif name == "battery":
            chart = get("chart", "power_chart", dict(chart_cfg, follow_window_s=600.0))
            stats = get("stats", "stats", {})
            tsel = get("tsel", "timesel", {})
            ctl = get("ctl", "devicectl", {})
            mk = get("mk", "markers", {})
            put(None, chart)
            put(chart, stats, V)
            sizes([chart, stats], [560, 300], V)
            put(stats, tsel, H)
            put(tsel, ctl, H)
            put(ctl, mk, H)
            sizes([stats, tsel, ctl, mk], [330, 360, 330, 360], H)
        elif name == "wakeup":
            chart = get("chart", "power_chart", dict(chart_cfg, follow_window_s=30.0))
            logic = get("logic", "logic", dict(S))
            log = get("log", "uart_log", dict(S))
            ana = get("ana", "analysis", dict(S, tab=3))
            mk = get("mk", "markers", {})
            put(None, chart)
            put(chart, logic, V)
            sizes([chart, logic], [430, 320], V)
            put(logic, log, H)
            put(log, ana, H)
            put(ana, mk, V)
            sizes([logic, log, ana], [480, 480, 480], H)
        elif name == "comparison":
            cmp_ = get("cmp", "power_chart", dict(chart_cfg, title="Multi Device Comparison"))
            compare = get("compare", "compare", {})
            stats = get("stats", "stats", {})
            tsel = get("tsel", "timesel", {})
            put(None, cmp_)
            put(cmp_, compare, V)
            put(compare, stats, H)
            put(stats, tsel, H)
            sizes([cmp_, compare], [450, 330], V)
            sizes([compare, stats, tsel], [760, 330, 340], H)
        elif name == "logic_view":
            logic = get("logic", "logic", dict(S))
            chart = get("chart", "power_chart", chart_cfg)
            log = get("log", "uart_log", dict(S))
            put(None, logic)
            put(logic, chart, V)
            put(chart, log, V)
            sizes([logic, chart, log], [330, 330, 220], V)
        elif name == "side_by_side":
            c = get("chart", "power_chart", dict(S))
            l = get("log", "uart_log", dict(S))
            put(None, c)
            put(c, l, H)
            sizes([c, l], [620, 380], H)
        elif name == "stacked":
            c = get("chart", "power_chart", dict(S))
            l = get("log", "uart_log", dict(S))
            put(None, c)
            put(c, l, V)
            sizes([c, l], [600, 260], V)
        elif name == "analysis":
            c = get("chart", "power_chart", dict(S))
            l = get("log", "uart_log", dict(S))
            a = get("ana", "analysis", dict(S))
            put(None, c)
            put(c, l, H)
            put(c, a, V)
            sizes([c, l], [640, 360], H)
            sizes([c, a], [430, 280], V)
        elif name == "per_device":
            prev = None
            charts = []
            for sid in self.ctx.live.stream_ids() or [None]:
                cfg = dict(S, traces=[["live", sid]] if sid else [], auto_live=False)
                c = get(f"chart-{sid}", "power_chart", cfg)
                put(prev, c, V if prev else None)
                charts.append(c)
                prev = c
            l = get("log", "uart_log", dict(S))
            put(charts[0], l, H)
            sizes(charts, [300] * len(charts), V)
        elif name == "single_chart":
            put(None, get("chart", "power_chart", dict(S)))

    def _apply_size_plan(self) -> None:
        """Qt ignores resizeDocks issued before the widget has a size: apply the recorded plan again, rows first."""
        plan = self._size_plan if self._plan_inner_first else sorted(self._size_plan, key=lambda e: e[2] != V)
        for ds, sz, orient in plan:
            try:
                if all(d.isVisible() or d.isFloating() for d in ds) or self.isVisible():
                    self.resizeDocks(ds, sz, orient)
            except RuntimeError:
                pass

    def showEvent(self, ev) -> None:
        super().showEvent(ev)
        QtCore.QTimer.singleShot(0, self._apply_size_plan)
        QtCore.QTimer.singleShot(200, self._apply_size_plan)

    def rearrange(self, mode: str) -> None:
        """Re-dock the existing panels (nothing is destroyed): preset arrangement, one stack, or independent."""
        if mode == "independent":
            self.set_sync(False)
            return
        self.layout_mode = mode
        self.seg.set_current(mode)
        docks = list(self.docks.values())
        if not docks:
            return
        for d in docks:
            self.removeDockWidget(d)
        self._size_plan = []                                    # (the sizes of an earlier arrangement no longer fit these docks)
        self._plan_inner_first = False
        if mode == "side_by_side" and self.preset and self.preset != "empty" and len(self._slots) == len(docks):
            self._build(self.preset, reuse=True)
        elif mode == "side_by_side":
            for i, d in enumerate(docks):                       # generic grid, two columns
                self.addDockWidget(Qt.DockWidgetArea.TopDockWidgetArea, d)
                if i >= 2:
                    self.splitDockWidget(docks[i - 2], d, V)
                elif i == 1:
                    self.splitDockWidget(docks[0], d, H)
        else:                                                   # stacked
            prev = None
            for d in docks:
                self.addDockWidget(Qt.DockWidgetArea.TopDockWidgetArea, d)
                if prev is not None:
                    self.splitDockWidget(prev, d, V)
                prev = d
            self.resizeDocks(docks, [300] * len(docks), V)
        if self._maximized_id:
            self.restore_layout()
        for d in docks:
            d.minimized = False
            d.show()
        self._tray_sync()
        QtCore.QTimer.singleShot(50, self._apply_size_plan)
        if not self.sync_switch.isChecked():
            self.set_sync(True)

    # ------------------------------------------------------------------- arrangement as numbers (layout export, ap.workspace.arrange)
    def panel_rects(self) -> Dict[str, tuple]:
        """Where the cards sit: ``{panel id: (x, y, w, h)}`` as shares (0..1) of the area they fill together. Only docked, visible cards
        count; ``{}`` when the tab is not on screen (it has not been laid out) - show it first."""
        if self._maximized_id:
            self.restore_layout()
        pixels = {}
        for pid, d in self.docks.items():
            if d.minimized or d.isFloating() or not d.isVisible():
                continue
            g = d.geometry()
            if g.width() < 2 or g.height() < 2:
                return {}
            pixels[pid] = (g.x(), g.y(), g.width(), g.height())
        return arrangement.to_shares(pixels)

    def arrange_panels(self, rects: Dict[str, tuple]) -> None:
        """Dock the cards where ``rects`` (``{panel id: (x, y, w, h)}``, shares of the tab) put them; a card that is not in it goes in a row below."""
        if self._maximized_id:
            self.restore_layout()
        wanted = {pid: tuple(float(v) for v in r) for pid, r in rects.items() if pid in self.docks}
        extra = [pid for pid in self.docks if pid not in wanted]
        for k, pid in enumerate(extra):
            wanted[pid] = (k / len(extra), 1.0, 1.0 / len(extra), 0.3)
        if not wanted:
            return
        tree = arrangement.cut_tree(wanted)
        docks = self.docks
        for d in docks.values():
            self.removeDockWidget(d)
        self.addDockWidget(Qt.DockWidgetArea.TopDockWidgetArea, docks[arrangement.first_leaf(tree)])
        plan = []
        for reps, kind, shares in arrangement.splits(tree, wanted):               # outermost first: each row or column cuts the cell of its first card
            orient = H if kind == "cols" else V
            for before, after in zip(reps, reps[1:]):
                self.splitDockWidget(docks[before], docks[after], orient)
            plan.append(([docks[r] for r in reps], [int(v * 10000) + 1 for v in shares], orient))
        for d in docks.values():
            d.minimized = False
            d.show()
        # Applied innermost first: setting the size of a card in a nested split changes the size of the cell it sits in, so the outer rows and
        # columns are set last (the other way round the top card of a tab with a column inside a row came back 12 % too small).
        self._size_plan = plan[::-1]
        self._plan_inner_first = True
        self._tray_sync()
        self._apply_size_plan()
        QtCore.QTimer.singleShot(50, self._apply_size_plan)
        QtCore.QTimer.singleShot(250, self._apply_size_plan)

    # ------------------------------------------------------------------- state
    def state(self) -> dict:
        if self._maximized_id:
            self.restore_layout()
        return {
            "minimized": [pid for pid, d in self.docks.items() if d.minimized],
            "name": self.name, "preset": self.preset, "preset_arg": self.preset_arg, "layout_mode": self.layout_mode, "time_range": self.time_range,
            "panels": [{"id": p.panel_id, "type": p.panel_type, "slot": getattr(p, "slot", ""), "config": p.to_config()}
                       for p in self.panels()],
            "layout": base64.b64encode(bytes(self.saveState())).decode("ascii"),
        }

    def restore(self, st: dict) -> None:
        self.clear()
        self.name = st.get("name", self.name)
        self.preset = PRESET_ALIASES.get(st.get("preset"), st.get("preset"))
        self.preset_arg = st.get("preset_arg")
        self.layout_mode = st.get("layout_mode", "side_by_side")
        self.time_range = st.get("time_range", 60.0)
        for pd in st.get("panels", []):
            try:
                self.add_panel(pd["type"], pd.get("config"), panel_id=pd["id"], slot=pd.get("slot", ""))
            except Exception:           # a bad/unknown panel must not break the whole workspace
                continue
        lay = st.get("layout")
        if lay:
            try:
                self.restoreState(QtCore.QByteArray(base64.b64decode(lay)))
            except Exception:
                pass
            self.bar.hide()
        self.seg.set_current(self.layout_mode)
        self.range_combo.blockSignals(True)
        self.range_combo.setCurrentIndex(max(0, self.range_combo.findData(self.time_range)))
        self.range_combo.blockSignals(False)
        for pid in st.get("minimized", []):
            d = self.docks.get(pid)
            if d is not None:
                d.minimized = True
                d.hide()
        self._tray_sync()
        self._sync_switch_from_panels()

    def refresh(self) -> None:
        for d in list(self.docks.values()):
            if d.isVisible() or d.isFloating():
                d.panel.refresh()


# ------------------------------------------------------------------------------------------ tab widget
class WorkspaceTabs(QtWidgets.QTabWidget):
    changed = QtCore.pyqtSignal()

    def __init__(self, ctx: AppContext) -> None:
        super().__init__()
        self.ctx = ctx
        self.setMovable(True)
        self.setTabsClosable(False)             # per-tab close buttons are added by _decorate (drawn icon)
        self.setDocumentMode(True)
        self.tabBar().setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tabBar().customContextMenuRequested.connect(self._tab_menu)
        self.tabBar().tabBarDoubleClicked.connect(self.rename_tab)
        self.tabBar().setDrawBase(False)
        self.currentChanged.connect(lambda _i: self.changed.emit())
        self._floating: List[StandaloneWindow] = []        # the tabs that are windows of their own (the tab menu's *Standalone*)

    def _decorate(self, tab: "WorkspaceTab") -> None:
        btn = QtWidgets.QToolButton()
        btn.setIcon(icon("close", TEXT_DIM, 12))
        btn.setAutoRaise(True)
        btn.setFixedSize(16, 16)
        btn.setToolTip("Close tab")
        btn.setStyleSheet("QToolButton{border:none; padding:2px; border-radius:3px;} QToolButton:hover{background:#1d3358;}")
        btn.clicked.connect(lambda _=False, t=tab: self.close_tab(self.indexOf(t)))
        holder = QtWidgets.QWidget()                          # room between the close button and the tab's right border
        hl = QtWidgets.QHBoxLayout(holder)
        hl.setContentsMargins(0, 0, 8, 0)
        hl.addWidget(btn)
        self.tabBar().setTabButton(self.indexOf(tab), QtWidgets.QTabBar.ButtonPosition.RightSide, holder)

    def docked_tabs(self) -> List[WorkspaceTab]:
        """The tabs of the tab bar."""
        return [self.widget(i) for i in range(self.count())]

    def tabs(self) -> List[WorkspaceTab]:
        """Every tab of the workspace: those of the tab bar, then the ones that are windows of their own."""
        return self.docked_tabs() + [w.tab for w in self._floating]

    # ------------------------------------------------------------------------------------- tabs as windows of their own
    def _window_of(self, tab: "WorkspaceTab") -> Optional[StandaloneWindow]:
        return next((w for w in self._floating if w.tab is tab), None)

    def is_standalone(self, tab: "WorkspaceTab") -> bool:
        return self._window_of(tab) is not None

    def _open_window(self, tab: "WorkspaceTab", geometry: Optional[list] = None) -> StandaloneWindow:
        win = StandaloneWindow(self, tab, geometry)
        self._floating.append(win)
        win.show()
        return win

    def make_standalone(self, which, geometry: Optional[list] = None) -> Optional["WorkspaceTab"]:
        """The tab menu's *Standalone*: take a tab (or the tab at that position) out of the tab bar into a window of its own - the same cards
        with their settings, in a window with the application's own header. At least one tab stays in the main window. Returns the tab."""
        tab = which if isinstance(which, WorkspaceTab) else self.widget(which)
        if not isinstance(tab, WorkspaceTab) or self.indexOf(tab) < 0:
            return None
        if self.count() <= 1:
            self.ctx.status_message.emit("Keep one tab in the main window: open another tab first, then make this one standalone")
            return None
        if geometry is None:
            top = self.window().frameGeometry().topLeft() + QtCore.QPoint(48, 48)
            geometry = [top.x(), top.y(), max(640, tab.width()), max(420, tab.height()) + 40]
        self.removeTab(self.indexOf(tab))
        self._open_window(tab, geometry)
        self.changed.emit()
        return tab

    def dock_back(self, tab: "WorkspaceTab") -> bool:
        """Put a standalone tab back among the tabs of the main window (it becomes the current tab)."""
        win = self._window_of(tab)
        if win is None:
            return False
        self._floating.remove(win)
        win.quiet = True
        win.takeCentralWidget()
        self.addTab(tab, icon("tab", TEXT_DIM, 14), tab.name)
        self._decorate(tab)
        self.setCurrentWidget(tab)
        main = self.window()
        if hasattr(main, "restore_from_tray") and not main.isVisible():
            main.restore_from_tray()                          # (the main window is in the tray: the tab went back into it, so show it)
        win.close()
        win.deleteLater()
        self.changed.emit()
        return True

    def close_standalone(self, tab: "WorkspaceTab") -> bool:
        """Close a standalone tab for good (asks first when a card holds unsaved work)."""
        win = self._window_of(tab)
        if win is None or not tab.confirm_discard():
            return False
        self._floating.remove(win)
        win.quiet = True
        tab.clear()
        win.takeCentralWidget()
        win.close()
        win.deleteLater()
        tab.deleteLater()
        self.changed.emit()
        return True

    def rename_standalone(self, tab: "WorkspaceTab", name: str) -> None:
        win = self._window_of(tab)
        tab.name = name
        if win is not None:
            win.set_name(name)
        self.changed.emit()

    def show_tab(self, tab: "WorkspaceTab") -> None:
        """Bring a tab to the front: select it in the tab bar, or raise its window."""
        win = self._window_of(tab)
        if win is None:
            self.setCurrentWidget(tab)
            return
        if win.isMinimized():
            win.showNormal()
        win.raise_()
        win.activateWindow()

    def tab_of(self, panel: Panel) -> Optional["WorkspaceTab"]:
        """The tab (docked or standalone) a card is in."""
        return next((t for t in self.tabs() if panel.panel_id in t.docks), None)

    def move_panel(self, panel: Panel, dest: "WorkspaceTab") -> bool:
        """Move a card to another tab (docked or standalone) - the card itself, not a copy: its settings, its data and any unsaved work go with
        it. It is put next to the last card of ``dest``. Returns whether it moved."""
        self.flush_pending()                                    # (a tab that was still to be filled in would be filled over the moved card)
        src = self.tab_of(panel)
        if src is None or dest is src or dest not in self.tabs():
            return False
        dock = src.release_panel(panel)
        if dock is None:
            return False
        dest.adopt_dock(dock)
        self.ctx.status_message.emit(f"Moved “{panel.title}” to the tab “{dest.name}”")
        self.changed.emit()
        return True

    def close_tab_widget(self, tab: "WorkspaceTab") -> None:
        if self.is_standalone(tab):
            self.close_standalone(tab)
        else:
            self.close_tab(self.indexOf(tab))

    def _drop_floating(self) -> None:
        """Close every standalone window together with its tab (the workspace is being replaced)."""
        for win in list(self._floating):
            win.quiet = True
            tab = win.tab
            tab.clear()
            win.takeCentralWidget()
            win.close()
            win.deleteLater()
            tab.deleteLater()
        self._floating = []

    def shutdown_floating(self) -> None:
        """The application is closing: the standalone windows go with it (their tabs were saved with the layout)."""
        for win in list(self._floating):
            win.quiet = True
            win.close()
        self._floating = []

    def current_tab(self) -> Optional[WorkspaceTab]:
        w = self.currentWidget()
        return w if isinstance(w, WorkspaceTab) else None

    def open_device_tab(self, source_id: str) -> WorkspaceTab:
        """A tab with the dedicated cards of one device: chart, histogram, statistics and control for a PPK2 or Otii Arc (the
        sources with a current sample train); the instrument chart and the control card for a multimeter, power supply or
        attenuator; the Oscilloscope tab for a scope."""
        info = self.ctx.live.sources.get(source_id)
        if info is not None and info.kind == KIND_SCOPE:
            return self.open_preset("scope", source_id)
        if info is not None and info.kind == KIND_LUXPROBE:
            return self.open_preset("luxprobe", source_id)
        preset = "instrument" if info is not None and info.kind in INSTRUMENT_KINDS else "device"
        for t in self.tabs():
            if t.preset == preset and t.preset_arg == source_id:
                self.show_tab(t)
                return t
        return self.new_tab(self.ctx.live.source_name(source_id) or "Device", preset, arg=source_id)

    def _add_tab(self, name: str, preset: str) -> WorkspaceTab:
        n = self.count() + 1
        tab = WorkspaceTab(self.ctx, name or TAB_NAMES.get(preset) or f"Workspace {n}")
        self.addTab(tab, icon("tab", TEXT_DIM, 14), tab.name)
        self._decorate(tab)
        return tab

    def new_tab(self, name: str = "", preset: str = "side_by_side", arg: Optional[str] = None) -> WorkspaceTab:
        tab = self._add_tab(name, preset)
        self.setCurrentIndex(self.indexOf(tab))
        tab.apply_preset(preset, arg)
        self.changed.emit()
        return tab

    # Tabs other than the one shown first can be filled after the window is up (the window then appears sooner).
    def _fill_later(self, fills: list) -> None:
        """Run the ``fills`` (callables that build one tab each) one per event-loop turn; ``flush_pending`` runs what is left."""
        self._pending = list(fills)
        if self._pending:
            QtCore.QTimer.singleShot(250, self._fill_next)  # after the window has painted

    def _fill_next(self) -> None:
        if self._pending:
            self._pending.pop(0)()
            self.changed.emit()
            if self._pending:
                QtCore.QTimer.singleShot(60, self._fill_next)

    def flush_pending(self) -> None:
        while getattr(self, "_pending", None):
            self._fill_next()

    def open_preset(self, preset: str, arg: Optional[str] = None) -> WorkspaceTab:
        """Focus the tab built from ``preset`` (for the device ``arg``, when given) if it is open, else open a new one."""
        for t in self.tabs():
            if t.preset == preset and t.name == TAB_NAMES.get(preset, t.name) and (arg is None or t.preset_arg == arg):
                self.show_tab(t)
                return t
        return self.new_tab(preset=preset, arg=arg)

    def close_tab(self, i: int) -> None:
        w = self.widget(i)
        if not isinstance(w, WorkspaceTab) or not w.confirm_discard():
            return
        if self.count() <= 1:
            w.clear()                      # keep one (empty) tab rather than none
            return
        w.clear()
        self.removeTab(i)
        w.deleteLater()
        self.changed.emit()

    def rename_tab(self, i: int) -> None:
        if i < 0:
            i = self.currentIndex()
        w = self.widget(i)
        text, ok = QtWidgets.QInputDialog.getText(self, "Rename tab", "Name:", text=self.tabText(i))
        if ok and text.strip():
            w.name = text.strip()
            self.setTabText(i, w.name)
            self.changed.emit()

    def keep_only(self, keep: "WorkspaceTab") -> None:
        """Close every tab but ``keep`` (and drop the tabs that were still to be filled in later)."""
        self._pending = []
        self._drop_floating()
        for i in reversed(range(self.count())):
            w = self.widget(i)
            if w is not keep:
                if isinstance(w, WorkspaceTab):
                    w.clear()
                self.removeTab(i)
                w.deleteLater()
        self.setCurrentWidget(keep)

    def clear_all(self) -> None:
        self._drop_floating()
        while self.count():
            w = self.widget(0)
            if isinstance(w, WorkspaceTab):
                w.clear()
            self.removeTab(0)
            w.deleteLater()

    def duplicate_tab(self, i: int) -> None:
        """Copy a tab with independent panels, preserving the dock arrangement.

        Qt stores dock object names inside the saved layout blob as UTF-16BE strings, so
        re-keying the panel ids with same-length ids keeps the geometry intact.
        """
        src = self.widget(i)
        st = copy.deepcopy(src.state())
        blob = base64.b64decode(st["layout"]) if st.get("layout") else b""
        layout_ok = bool(blob)
        for p in st["panels"]:
            new_id = f"{p['type']}-{uuid.uuid4().hex[:6]}"
            if len(new_id) == len(p["id"]):
                blob = blob.replace(p["id"].encode("utf-16-be"), new_id.encode("utf-16-be"))
            else:
                layout_ok = False
            p["id"] = new_id
        st["layout"] = base64.b64encode(blob).decode("ascii") if layout_ok else ""
        st["name"] = f"{src.name} copy"
        tab = WorkspaceTab(self.ctx, st["name"])
        self.insertTab(i + 1, tab, icon("tab", TEXT_DIM, 14), tab.name)
        self._decorate(tab)
        self.setCurrentIndex(i + 1)
        tab.restore(st)
        if not layout_ok:
            panels = list(tab.docks.values())
            for a, b in zip(panels, panels[1:]):
                tab.splitDockWidget(a, b, H)
        self.changed.emit()

    # ------------------------------------------------------------------- layout as a script
    def layout_rects(self, tab: "WorkspaceTab") -> Dict[str, tuple]:
        """Where the cards of ``tab`` sit (``WorkspaceTab.panel_rects``); a tab that is not shown is shown for the measuring and the one that was
        shown comes back."""
        shown = self.currentWidget()
        if shown is not tab:
            self.setCurrentWidget(tab)
            QtWidgets.QApplication.processEvents()
        try:
            return tab.panel_rects()
        finally:
            if shown is not None and shown is not tab:
                self.setCurrentWidget(shown)

    def layout_script(self, tab: "WorkspaceTab") -> str:
        """The source of a script that builds ``tab``'s cards and arrangement again (``ampersift.workspace.layout_script``)."""
        from ..scripting.layouts import tab_script
        self.flush_pending()
        rects = self.layout_rects(tab)
        panels = [{"id": p.panel_id, "type": p.panel_type, "config": p.to_config()} for p in tab.panels()]
        return tab_script(tab.name, panels, rects, {k: v[0] for k, v in PANEL_TYPES.items()})

    def store_layout(self, tab: "WorkspaceTab", text: str) -> Tuple[str, str]:
        """``text`` (a script) with the arrangement of ``tab`` as it is now written into its ``ap.workspace.arrange`` layout (see
        ``scripting.layouts.store_layout``): the cards the script names keep their names, the others are added. Returns ``(new text, a sentence
        saying what was done)``; ``ValueError`` when there is nothing to measure or the script cannot be read."""
        from ..scripting import layouts
        from ..scripting.runtime import ScriptError
        from ..scripting.workspace import _card_key

        def pid_of(key) -> Optional[str]:
            try:
                return _card_key(tab, key, strict=False)
            except ScriptError:                                   # (two cards of that name)
                return None
        self.flush_pending()
        rects = self.layout_rects(tab)
        if not rects:
            raise ValueError(f"the tab {tab.name!r} has no cards on screen to measure (minimised and floating cards are not measured)")
        cards = {p.panel_id: p for p in tab.panels()}
        entries: list = []
        used: set = set()
        dropped: List[str] = []
        for key in layouts.arrange_keys(text):
            pid = pid_of(key) if key is not None else None
            if pid in rects and pid not in used:
                entries.append((key, rects[pid]))
                used.add(pid)
            else:
                dropped.append(str(key))
        for pid, rect in sorted(rects.items(), key=lambda kv: (round(kv[1][1], 2), kv[1][0])):
            if pid in used:
                continue
            p = cards[pid]
            name = next((k for k in ([p.panel_type] if p.panel_type == "scripts" else []) + [p.script_tag, p.title, pid]
                         if k and pid_of(k) == pid), pid)         # (the Scripts card is named by its type: its title changes with its file)
            entries.append((name, rect))
        new, how = layouts.store_layout(text, entries, tab.name)
        note = f"Layout of the tab {tab.name!r} ({len(entries)} cards) {'written into the arrange call' if how == 'updated' else 'added to the script as an arrange call'}"
        if dropped:
            note += f"; not in the tab, left out: {', '.join(dropped)}"
        return new, note

    def export_layout_script(self, i: int) -> Optional[str]:
        """The tab menu's *Export layout as script...*: ask for a file (it starts in the folder of the Scripts editor's dialogs) and write the
        script there. Returns the path written, or None."""
        from pathlib import Path
        tab = self.widget(i)
        if not isinstance(tab, WorkspaceTab):
            return None
        folder = Path(self.ctx.settings.path).parent / "scripts"
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        safe = "".join(c if c.isalnum() else "_" for c in tab.name).strip("_") or "tab"
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Export layout as script", str(folder / f"{safe}_layout.py"), "Python (*.py)")
        if not path:
            return None
        try:
            Path(path).write_text(self.layout_script(tab), encoding="utf-8")
        except OSError as exc:
            QtWidgets.QMessageBox.warning(self, "Export layout as script", f"Cannot write {path}: {exc}")
            return None
        self.ctx.status_message.emit(f"Layout of '{tab.name}' written to {path} - open it in Tools > Scripts")
        return path

    def _tab_menu(self, pos) -> None:
        i = self.tabBar().tabAt(pos)
        menu = QtWidgets.QMenu(self)
        if i >= 0:
            menu.addAction("Rename…", lambda: self.rename_tab(i))
            menu.addAction("Duplicate", lambda: self.duplicate_tab(i))
            sa = menu.addAction("Standalone", lambda: self.make_standalone(i))
            sa.setToolTip("Open this tab as a window of its own (close that window, or use *Dock back* in its header menu, to put it back here)")
            sa.setEnabled(self.count() > 1)
            act = menu.addAction("Export layout as script…", lambda: self.export_layout_script(i))
            act.setToolTip("Write the cards of this tab and where they sit as a Python script (import ampersift) that builds the same tab")
            menu.addAction("Close", lambda: self.close_tab(i))
            menu.addAction("Close other tabs", lambda: [self.close_tab(j) for j in reversed(range(self.count())) if j != i])
            menu.addSeparator()
        sub = menu.addMenu("New tab")
        for key, label in PRESETS.items():
            sub.addAction(label, lambda k=key: self.new_tab(preset=k))
        menu.exec(self.tabBar().mapToGlobal(pos))

    # ------------------------------------------------------------------- state
    def state(self) -> dict:
        self.flush_pending()
        return {"tabs": [t.state() for t in self.docked_tabs()]
                + [dict(w.tab.state(), standalone=True, geometry=w.geometry_list()) for w in self._floating], "current": self.currentIndex()}

    def restore(self, st: dict, defer: bool = False) -> bool:
        tabs = st.get("tabs") or []
        if not tabs:
            return False
        self.clear_all()
        floating = [ts for ts in tabs if ts.get("standalone")] if any(not ts.get("standalone") for ts in tabs) else []
        tabs = [ts for ts in tabs if ts not in floating]
        cur = min(max(int(st.get("current", 0)), 0), len(tabs) - 1)
        fills = []
        for ts in floating:
            def open_it(s=ts) -> None:
                tab = WorkspaceTab(self.ctx, s.get("name", "Workspace"))
                tab.restore(s)
                self._open_window(tab, s.get("geometry"))
            fills.append(open_it)
        for i, ts in enumerate(tabs):
            tab = WorkspaceTab(self.ctx, ts.get("name", "Workspace"))
            self.addTab(tab, icon("tab", TEXT_DIM, 14), tab.name)
            self._decorate(tab)
            if defer and i != cur:
                fills.append(lambda t=tab, s=ts: self.indexOf(t) >= 0 and t.restore(s))
            else:
                tab.restore(ts)
        self.setCurrentIndex(cur)
        self.changed.emit()
        self._fill_later(fills)
        return True

    def build_default(self, defer: bool = False) -> None:
        """Main Analysis, Battery Test and Wakeup Analysis tabs (``defer``: the last two are built once the window is up)."""
        self.clear_all()
        presets = ("dashboard", "battery", "wakeup")
        self.new_tab(preset=presets[0])
        fills = []
        for preset in presets[1:]:
            if defer:
                tab = self._add_tab("", preset)
                fills.append(lambda t=tab, p=preset: self.indexOf(t) >= 0 and t.apply_preset(p, None))
            else:
                self.new_tab(preset=preset)
        self.setCurrentIndex(0)
        self._fill_later(fills)

    def refresh(self) -> None:
        t = self.current_tab()
        if t is not None:
            t.refresh()
        for win in self._floating:                       # (a window of its own is shown as long as it is not minimized)
            if win.isVisible() and not win.isMinimized():
                win.tab.refresh()

    def on_sessions_changed(self) -> None:
        for t in self.tabs():
            for p in t.panels():
                p.on_sessions_changed()
