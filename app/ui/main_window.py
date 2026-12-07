"""Main window: menus, toolbar, docks, status bar, recording and workspace management."""
from __future__ import annotations

import time
from pathlib import Path
from typing import Optional

from PyQt6 import QtCore, QtGui, QtWidgets

from .. import __app_name__, __tagline__, __version__
from ..devices.specs import (INSTRUMENT_KINDS, KIND_ATT, KIND_AWG, KIND_CHAMBER, KIND_LUXPROBE, KIND_METER, KIND_OTII, KIND_PPK2, KIND_PSU, KIND_SCOPE, KIND_UART,
                             SCOPE_KINDS, VISION_KINDS)
from ..storage.recording import open_recording
from .capture_dialog import CaptureRulesDialog
from .context import AppContext
from .dialogs import SHORTCUTS_HTML, RulesDialog, SyncGroupsDialog
from .docks import ErrorsWidget
from .framelesswin import EdgeFilter, FramelessChrome
from .icons import icon, app_icon
from .sidebar import SIMULATED_SOURCES, DevicesSidebar
from .playback import PlaybackBar
from .theme import BLUE, ERR, GREEN, ORANGE, TEXT, TEXT_DIM, WARN, dot_icon
from .widgets import StatusDot
from .workers import run_task
from .workspace import PANEL_TYPES, PRESETS, TIME_RANGES, WorkspaceTab, WorkspaceTabs, panel_menu_groups

Qt = QtCore.Qt


class MainWindow(FramelessChrome, QtWidgets.QMainWindow):
    def __init__(self, ctx: AppContext, restore_workspace: bool = True, defer_tabs: bool = False, start_blank: bool = False) -> None:
        super().__init__()
        self.ctx = ctx
        self.setWindowTitle(__app_name__)
        self.setWindowIcon(app_icon())
        self.setWindowFlag(Qt.WindowType.FramelessWindowHint, True)     # our own header carries the window controls
        self.resize(1536, 1000)
        self._tick = 0
        self._open_task = None
        self._seen_err = 0
        self.control = None                                              # the control API's server while it runs (``start_api``)
        self._getting_started = None                                     # the first-run checklist while it exists (``show_getting_started``)

        # ---- central: playback bar + workspace tabs
        central = QtWidgets.QWidget()
        central.setObjectName("centralHost")
        lay = QtWidgets.QVBoxLayout(central)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        self.playback = PlaybackBar(ctx)
        lay.addWidget(self.playback)
        self.tabs = WorkspaceTabs(ctx)
        lay.addWidget(self.tabs, 1)
        self.setCentralWidget(central)

        # ---- left sidebar (devices + tab navigation) and the (initially hidden) messages dock
        self.sidebar = DevicesSidebar(ctx, self.tabs)
        self.sources = self.sidebar                      # (API name used by menus and tests)
        self.sources_dock = QtWidgets.QDockWidget("Devices", self)
        self.sources_dock.setObjectName("dock-sources")
        self.sources_dock.setWidget(self.sidebar)
        self.sources_dock.setTitleBarWidget(QtWidgets.QWidget())
        self.sources_dock.setFeatures(QtWidgets.QDockWidget.DockWidgetFeature.NoDockWidgetFeatures)
        self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, self.sources_dock)
        self.resizeDocks([self.sources_dock], [252], Qt.Orientation.Horizontal)
        self.errors = ErrorsWidget(ctx)
        self.errors_dock = QtWidgets.QDockWidget("Acquisition messages & errors", self)
        self.errors_dock.setObjectName("dock-errors")
        self.errors_dock.setWidget(self.errors)
        self.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, self.errors_dock)
        self.errors_dock.hide()

        # ---- status bar
        self.dot = StatusDot(GREEN, 8)
        self.msg = QtWidgets.QLabel("Ready")
        self.cnt_ppk, self.cnt_uart, self.cnt_logic = QtWidgets.QLabel(""), QtWidgets.QLabel(""), QtWidgets.QLabel("")
        self.cnt_inst = QtWidgets.QLabel("")
        self.rec_lbl = QtWidgets.QLabel("")
        self.profile_lbl = QtWidgets.QLabel("")
        self.time_lbl = QtWidgets.QLabel("")
        self.msg_btn = QtWidgets.QPushButton("Messages")
        self.msg_btn.setProperty("kind", "ghost")
        self.msg_btn.clicked.connect(lambda: self.errors_dock.setVisible(not self.errors_dock.isVisible()))
        # no status bar: the labels below only hold state (messages, counts, recording, profile) for the code that updates them
        self.statusBar().hide()
        for w in (self.dot, self.msg, self.cnt_ppk, self.cnt_uart, self.cnt_logic, self.cnt_inst, self.rec_lbl, self.profile_lbl, self.msg_btn):
            w.setParent(self)
            w.hide()
        ctx.status_message.connect(self.show_message)
        ctx.recording_changed.connect(self._update_record_actions)
        ctx.sessions_changed.connect(self.tabs.on_sessions_changed)
        ctx.sources_changed.connect(self.tabs.on_sessions_changed)
        ctx.mode_changed.connect(self._update_mode_combo)

        self._build_actions()
        self._build_header()
        self._build_menus()
        self._update_record_actions()

        if start_blank:
            pass                                                        # (``show_focus`` builds the one tab or card the window shows)
        elif not (restore_workspace and self._restore_workspace(defer_tabs)):
            self.tabs.build_default(defer_tabs)

        self.timer = QtCore.QTimer(self)
        self._base_interval_ms = max(15, int(1000 / max(5, ctx.follow_hz)))
        self._interval_ms = float(self._base_interval_ms)
        self._last_tick = 0.0
        self.timer.setInterval(self._base_interval_ms)
        self.timer.timeout.connect(self._on_tick)
        self.timer.start()
        self._edge_filter = EdgeFilter(self)
        QtWidgets.QApplication.instance().installEventFilter(self._edge_filter)
        if ctx.settings.load_warning:
            QtCore.QTimer.singleShot(300, self._show_settings_warning)

    def _stop_scripts(self) -> None:
        """Scripts must not outlive the window: stop them (and let no call wait for the GUI thread) before the sources are shut down."""
        from ..scripting import runtime
        self.stop_api()
        host = getattr(self.ctx, "script_host", None)
        if host is not None:
            host.close()
        runtime.stop_all(2.0)

    # ------------------------------------------------------------------ the control API
    def start_api(self, opts):
        """Start the control API (a ``control.ControlOptions``) for this application and return its server; ``OSError`` / ``ValueError`` when it cannot."""
        from ..control import start_control
        from ..scripting.host import host_for
        self.stop_api()
        self.control = start_control(host_for(self.ctx), opts)
        return self.control

    def stop_api(self) -> None:
        if self.control is not None:
            self.control.stop()
            self.control = None

    def toggle_api(self) -> None:
        """Tools > Remote control: start the API on this computer (a random token, copied to the clipboard) or, when it runs, offer to stop it."""
        from ..control import ControlOptions, describe
        if self.control is not None:
            n = self.control.connections
            ask = QtWidgets.QMessageBox.question(self, "Remote control", "The control API is running:\n\n" + "\n".join(describe(self.control))
                                                 + f"\n\n{n} connection(s). Stop it?")
            if ask == QtWidgets.QMessageBox.StandardButton.Yes:
                self.stop_api()
                self.show_message("Control API stopped")
            return
        server = None
        for port in (8766, 0):
            try:
                server = self.start_api(ControlOptions(port=port))
                break
            except OSError:
                continue
        if server is None:
            QtWidgets.QMessageBox.warning(self, "Remote control", "The control API could not start: no port is free.")
            return
        QtWidgets.QApplication.clipboard().setText(server.generated_token)
        box = QtWidgets.QMessageBox(QtWidgets.QMessageBox.Icon.Information, "Remote control", "The control API is running (this computer only):\n\n"
                                    + "\n".join(describe(server)) + "\n\nThe token is on the clipboard. See docs/CONTROL_API.md.", parent=self)
        box.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        box.exec()
        self.show_message("Control API started")

    def _show_settings_warning(self) -> None:
        """Non-modal: a startup notice must never block the event loop or acquisition."""
        text = self.ctx.settings.load_warning
        self.show_message(text)
        box = QtWidgets.QMessageBox(QtWidgets.QMessageBox.Icon.Warning, "Settings", text,
                                    QtWidgets.QMessageBox.StandardButton.Ok, self)
        box.setModal(False)
        box.show()
        self._settings_box = box

    # ----------------------------------------------------------------- actions
    def _act(self, text: str, slot, shortcut: str = "", tip: str = "", checkable: bool = False) -> QtGui.QAction:
        a = QtGui.QAction(text, self)
        if shortcut:
            a.setShortcut(QtGui.QKeySequence(shortcut))
        if tip:
            a.setToolTip(tip)
            a.setStatusTip(tip)
        a.setCheckable(checkable)
        a.triggered.connect(lambda _=False: slot())
        return a

    def _build_actions(self) -> None:
        m = self.ctx.manager
        self.a_open = self._act("Open recording…", self.open_recording_dialog, "Ctrl+O", "Open a saved session (no hardware needed)")
        self.a_quit = self._act("Quit", self.close, "Ctrl+Q")
        self.a_connect_all = self._act("Connect all", lambda: (m.connect_all(), self.sources.update_status()), "Ctrl+Shift+C",
                                       "Connect every configured source")
        self.a_disconnect_all = self._act("Disconnect all", lambda: (m.disconnect_all(), self.sources.update_status()), "Ctrl+Shift+D")
        self.a_detect = self._act("Detect PPK2 devices…", self.sources.detect_ppk2, "", "Find connected PPK2 devices and add them")
        self.a_detect_uart = self._act("Detect UART ports…", self.sources.detect_uart, "", "List the serial ports and add the ones you pick")
        self.a_record = self._act("Record ●", self.start_recording, "Ctrl+R", "Start recording all connected sources to disk")
        self.a_rec_pause = self._act("Pause rec", self.toggle_pause_recording, "Ctrl+Shift+P",
                                     "Pause / resume recording (acquisition continues)")
        self.a_rec_stop = self._act("Stop rec", self.stop_recording, "Ctrl+Shift+R", "Finish and close the recording")
        self.a_new_tab = self._act("New tab", lambda: self.tabs.new_tab(preset="side_by_side"), "Ctrl+T")
        self.a_close_tab = self._act("Close tab", lambda: self.tabs.close_tab(self.tabs.currentIndex()), "Ctrl+W")
        self.a_rename_tab = self._act("Rename tab…", lambda: self.tabs.rename_tab(self.tabs.currentIndex()), "F2")
        self.a_dup_tab = self._act("Duplicate tab", lambda: self.tabs.duplicate_tab(self.tabs.currentIndex()))
        self.a_sync = self._act("Sync groups…", lambda: SyncGroupsDialog(self, self.ctx.bus).exec())
        self.a_rules = self._act("UART event rules…", lambda: (RulesDialog(self, self.ctx).exec(), self.ctx.save_settings()))
        self.a_capture = self._act("Capture on event…", lambda: CaptureRulesDialog(self, self.ctx).exec(),
                                   "", "Capture the oscilloscope when a current spike, a reading or a UART line happens: rules that work without a script")
        self.a_play = self._act("Play / pause playback", self.playback.toggle, "Ctrl+Space")
        self.a_scripts = self._act("Scripts", self.open_scripts_tab, "", "Write and run Python scripts that drive the application "
                                   "(import ampersift): an editor with syntax highlighting and a console")
        self.a_luxprobe = self._act("LuxProbe…", self.open_luxprobe_tab, "", "Read displays, lamps, dials and counters from a camera: define the regions of the hardware, "
                                    "then watch the values it reads")
        self.a_api = self._act("Remote control (WebSocket)…", self.toggle_api, "", "Let another program or script drive the application over a WebSocket "
                               "(token protected, this computer only): start or stop it")
        self.a_battery_import = self._act("Battery datasheet import…", self._battery_import)
        self.a_battery_library = self._act("Battery model library…", self._battery_library)
        self.a_getting_started = self._act("Getting started…", self.show_getting_started, "", "A checklist that ticks itself off: add a source, connect it, record, try a script")
        self.a_shortcuts = self._act("Keyboard shortcuts", self.show_shortcuts, "F1")
        self.a_about = self._act("About", self.show_about)

    def _build_menus(self) -> None:
        mb = self.menubar
        f = mb.addMenu("&File")
        f.addAction(self.a_open)
        self.menu_export = f.addMenu("Export")
        self.menu_export.addAction("Selection / view of the active chart (raw CSV)…", lambda: self._chart_export("raw"))
        self.menu_export.addAction("Visible range of the active chart (envelope CSV)…", lambda: self._chart_export("envelope"))
        self.menu_export.addAction("Analysis results for the current window (JSON)…", self.export_analysis)
        self.menu_export.addAction("Current window as a new recording…", self.export_window_recording)
        f.addSeparator()
        f.addAction(self.a_quit)

        a = mb.addMenu("&Acquisition")
        a.addAction(self.a_connect_all)
        a.addAction(self.a_disconnect_all)
        a.addSeparator()
        a.addAction(self.a_detect)
        a.addAction(self.a_detect_uart)
        add = a.addMenu("Add source")
        add.addAction("PPK2…", lambda: self.sources.add_source(KIND_PPK2, False))
        add.addAction("UART…", lambda: self.sources.add_source(KIND_UART, False))
        add.addAction("Multimeter (OWON, Keithley)…", lambda: self.sources.add_source(KIND_METER, False))             # one entry per kind of instrument: the model is chosen in its dialog
        add.addAction("Power supply (OWON, Korad, East Tester)…", lambda: self.sources.add_source(KIND_PSU, False))
        add.addAction("RF attenuator (Mini-Circuits RC4DAT / RC8DAT)…", lambda: self.sources.add_source(KIND_ATT, False))
        add.addAction("Climate chamber (Vötsch VT 4002)…", lambda: self.sources.add_source(KIND_CHAMBER, False))
        add.addAction("Oscilloscope (OWON, Hantek, Tektronix DPO4034)…", lambda: self.sources.add_source(KIND_SCOPE, False))
        add.addAction("Function generator (UNI-T UTG932E)…", lambda: self.sources.add_source(KIND_AWG, False))
        add.addAction("LuxProbe (camera)…", lambda: self.sources.add_source(KIND_LUXPROBE, False))
        add.addAction("Otii Arc / Arc Pro…", lambda: self.sources.add_source(KIND_OTII, False))
        if self.ctx.simulate:
            for label, kind in SIMULATED_SOURCES:
                add.addAction(f"Simulated {label}…", lambda k=kind: self.sources.add_source(k, True))
            a.addAction("Add demo set (2 simulated PPK2 + 2 UART)", self.add_demo_sources)
        a.addSeparator()
        a.addAction(self.a_record)
        a.addAction(self.a_rec_pause)
        a.addAction(self.a_rec_stop)
        a.addSeparator()
        self.menu_profiles = a.addMenu("Profiles")
        self.menu_profiles.aboutToShow.connect(self._fill_profiles_menu)

        self.menu_tabs = mb.addMenu("&Tabs")
        self.menu_tabs.aboutToShow.connect(self._fill_tabs_menu)

        v = mb.addMenu("&View")
        lay = v.addMenu("Layout preset for this tab")
        for key, label in PRESETS.items():
            lay.addAction(label, lambda k=key: self._apply_preset(k))
        addp = v.addMenu("Add panel to this tab")
        for cat, items in panel_menu_groups():                     # one submenu per category
            sm = addp.addMenu(cat)
            for key, label in items:
                sm.addAction(label, lambda _=False, k=key: self._add_panel(k))
        v.addSeparator()
        self.menu_workspaces = v.addMenu("Workspaces")
        self.menu_workspaces.aboutToShow.connect(self._fill_workspaces_menu)
        v.addSeparator()
        self.menu_mode = v.addMenu("Display mode")
        self.menu_mode.aboutToShow.connect(lambda: self._fill_combo_menu(self.menu_mode, self.mode_combo, self._mode_chosen))
        self.menu_range = v.addMenu("Time range")
        self.menu_range.aboutToShow.connect(self._fill_range_menu)
        self.menu_window = v.addMenu("Live window")
        self.menu_window.aboutToShow.connect(
            lambda: self._fill_combo_menu(self.menu_window, self.window_combo, lambda _i: self._apply_live_window()))
        v.addAction("Reset view of this tab", self.refresh_btn.click)
        v.addAction("Go to time…", lambda: self.tabs.current_tab() and self.tabs.current_tab()._goto_time())
        self.a_sync_panels = v.addAction("Sync panels (shared time axis, cursor, selection)")
        self.a_sync_panels.setCheckable(True)
        self.a_sync_panels.toggled.connect(lambda on: self._tab_sync(on))
        v.aboutToShow.connect(self._fill_view_sync)
        v.addSeparator()
        v.addAction(self.sources_dock.toggleViewAction())
        v.addAction(self.errors_dock.toggleViewAction())
        v.addSeparator()
        v.addAction("Reset to default layout", self._load_default_workspace)

        t = mb.addMenu("&Tools")
        t.addAction(self.a_scripts)
        t.addAction(self.a_api)
        t.addSeparator()
        t.addAction(self.a_sync)
        t.addAction(self.a_rules)
        t.addAction(self.a_capture)
        t.addAction(self.a_luxprobe)
        t.addAction(self.a_play)
        t.addSeparator()
        t.addAction(self.a_battery_import)
        t.addAction(self.a_battery_library)

        h = mb.addMenu("&Help")
        h.addAction(self.a_getting_started)
        h.addAction(self.a_shortcuts)
        h.addAction(self.a_about)

    def _build_header(self) -> None:
        """Top bar: app title, menus, connect/record, live/paused/recorded mode, live window, settings, clock."""
        header = QtWidgets.QWidget()
        header.setObjectName("appHeader")
        header.setStyleSheet("QWidget#appHeader{background:#0b1427; border-bottom:1px solid #1d3358;}"
                             "QWidget#appHeader QLabel{background:transparent;}"
                             "QWidget#appHeader QPushButton{padding:2px 9px; min-height:20px;}"
                             "QWidget#appHeader QComboBox{padding:1px 6px; min-height:20px;}"
                             "QWidget#appHeader QComboBox::drop-down{width:14px;}")
        lay = QtWidgets.QHBoxLayout(header)
        lay.setContentsMargins(10, 3, 6, 3)
        lay.setSpacing(6)
        logo = QtWidgets.QLabel()
        logo.setPixmap(app_icon().pixmap(22, 22))                # the very same icon the taskbar shows
        lay.addWidget(logo)
        title = QtWidgets.QLabel(__app_name__)
        title.setStyleSheet("font-size:11.5pt; font-weight:600; background:transparent;")
        ver = QtWidgets.QLabel(f"v{__version__}")
        ver.setProperty("dim", True)
        lay.addWidget(title)
        lay.addWidget(ver)
        lay.addSpacing(6)
        self.menubar = QtWidgets.QMenuBar()
        self.menubar.setNativeMenuBar(False)
        lay.addWidget(self.menubar)
        lay.addStretch(1)
        self.rec_btn = QtWidgets.QPushButton("Rec")
        self.rec_btn.setIcon(dot_icon(ERR, 12))
        self.rec_btn.setToolTip("Record all connected sources to disk (Ctrl+R); click again to stop")
        self.rec_btn.clicked.connect(self._toggle_record)
        # mode: live acquisition / paused monitoring / recorded-data analysis
        self.mode_combo = QtWidgets.QComboBox()
        self.mode_combo.setSizeAdjustPolicy(QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.mode_combo.setMinimumContentsLength(7)
        self.mode_combo.view().setMinimumWidth(190)               # (the list is wider than the box: recording names are long)
        self.mode_combo.setToolTip("Live: displays follow the acquisition.  Paused: displays freeze, acquisition and "
                                   "recording continue.  Recorded: analysing an opened recording.")
        self.mode_combo.activated.connect(self._mode_chosen)
        self.window_combo = QtWidgets.QComboBox()
        for label, v in TIME_RANGES[:-1]:
            self.window_combo.addItem(label, v)
        self.window_combo.setCurrentIndex(max(0, self.window_combo.findData(self.ctx.live_window_s)))
        self.window_combo.setSizeAdjustPolicy(QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.window_combo.setMinimumContentsLength(4)
        self.window_combo.setToolTip("How much recent data live displays show")
        self.window_combo.activated.connect(lambda _i: self._apply_live_window())
        self.refresh_btn = QtWidgets.QToolButton()
        self.refresh_btn.setIcon(icon("refresh", TEXT, 15))
        self.refresh_btn.setIconSize(QtCore.QSize(15, 15))
        self.refresh_btn.setToolTip("Reset view of this tab")
        self.refresh_btn.clicked.connect(lambda: self.tabs.current_tab() and self.tabs.current_tab().reset_view())
        # Rec / mode / live window / reset live in the menus (Acquisition and View); these widgets only hold their state
        for w in (self.rec_btn, self.mode_combo, self.window_combo, self.refresh_btn):
            w.setParent(header)
            w.hide()
        self.win_tray_btn = self._window_button("win_tray", "Hide the window to the system tray: the acquisition keeps running (standalone tab windows stay); click the tray icon to bring it back",
                                                self.hide_to_tray)
        self.win_min_btn = self._window_button("win_min", "Minimize", self.showMinimized)
        self.win_max_btn = self._window_button("win_max", "Maximize", self._toggle_maximize)
        self.win_close_btn = self._window_button("win_close", "Close", self.close, danger=True)
        for b in (self.win_tray_btn, self.win_min_btn, self.win_max_btn, self.win_close_btn):
            lay.addWidget(b)
        header.installEventFilter(self)                 # drag the window by the header, double-click to maximize
        for w in header.findChildren(QtWidgets.QLabel):
            w.installEventFilter(self)
        self._header = header
        self.setMenuWidget(header)
        self._update_mode_combo()

    # ------------------------------------------------------------------------------------------- the system tray
    def hide_to_tray(self) -> bool:
        """The header's tray button: hide the main window and leave an icon in the system tray; the acquisition, recording and scripts go on, and
        the tabs that are windows of their own stay where they are. A click on the icon (or *Show* in its menu) brings the window back, *Quit* closes
        the application. Where there is no system tray the window is only minimized. Returns whether it went to the tray."""
        if not QtWidgets.QSystemTrayIcon.isSystemTrayAvailable():
            self.showMinimized()
            self.show_message("No system tray on this desktop: the window was minimized instead")
            return False
        if getattr(self, "_tray", None) is None:
            tray = QtWidgets.QSystemTrayIcon(app_icon(), self)
            tray.setToolTip(f"{__app_name__} (running in the background)")
            menu = QtWidgets.QMenu()
            menu.addAction(f"Show {__app_name__}", self.restore_from_tray)
            menu.addSeparator()
            menu.addAction("Quit", self.quit_from_tray)
            tray.setContextMenu(menu)
            tray.activated.connect(self._tray_activated)
            self._tray, self._tray_menu = tray, menu
        self._tray_was_maximized = self.isMaximized()
        self._quit_on_close = QtWidgets.QApplication.quitOnLastWindowClosed()
        QtWidgets.QApplication.setQuitOnLastWindowClosed(False)      # (a dialog closing meanwhile must not end the application)
        self.hide()
        self._tray.show()
        return True

    def _tray_activated(self, reason) -> None:
        if reason in (QtWidgets.QSystemTrayIcon.ActivationReason.Trigger, QtWidgets.QSystemTrayIcon.ActivationReason.DoubleClick):
            self.restore_from_tray()

    def restore_from_tray(self) -> None:
        """Bring the main window back from the tray."""
        if getattr(self, "_tray", None) is not None:
            self._tray.hide()
        QtWidgets.QApplication.setQuitOnLastWindowClosed(getattr(self, "_quit_on_close", True))
        self.showMaximized() if getattr(self, "_tray_was_maximized", False) else self.showNormal()
        self.raise_()
        self.activateWindow()

    def quit_from_tray(self) -> None:
        self.restore_from_tray()
        self.close()

    def hide_tray_icon(self) -> None:
        tray = getattr(self, "_tray", None)
        if tray is not None:
            tray.hide()

    def open_scripts_tab(self):
        """Tools > Scripts: the Scripts tab (the one that is open, else a new one)."""
        tab = self.tabs.open_preset("scripts")
        if not any(p.panel_type == "scripts" for p in tab.panels()):          # (its editor was closed: bring it back)
            tab.apply_preset("scripts")
        return tab

    def open_luxprobe_tab(self):
        """Tools > LuxProbe: the LuxProbe tab of the first LuxProbe device (adding one first, through its settings dialog, when there is none)."""
        probes = [s for s in self.ctx.manager.specs.values() if s.kind == KIND_LUXPROBE]
        if not probes:
            spec = self.sources.add_source(KIND_LUXPROBE, False)
            if spec is None:
                return None
            probes = [spec]
        return self.tabs.open_preset("luxprobe", probes[0].id)

    def _battery_import(self) -> None:
        """Tools > Battery datasheet import: the guided modal from a PDF to a battery model."""
        from .panels.battery_import_dialog import open_import
        open_import(self, self.ctx)

    def _battery_library(self) -> None:
        from .panels.battery_runtime import open_library
        open_library(self, self.ctx)

    def _fill_tabs_menu(self) -> None:
        """Tab navigation lives in this menu: switch, open a ready-made tab, device tabs, new/rename/duplicate/close."""
        from .workspace import TAB_NAMES, TAB_PRESETS
        m = self.menu_tabs
        m.clear()
        grp = QtGui.QActionGroup(m)
        cur = self.tabs.currentIndex()
        for i, t in enumerate(self.tabs.tabs()):
            a = m.addAction(t.name + ("  (window)" if self.tabs.is_standalone(t) else ""))
            a.setCheckable(True)
            a.setChecked(i == cur and not self.tabs.is_standalone(t))
            a.triggered.connect(lambda _=False, tt=t: self.tabs.show_tab(tt))
            grp.addAction(a)
        open_presets = {t.preset for t in self.tabs.tabs()}
        rest = [k for k in TAB_PRESETS if k not in open_presets]
        if rest:
            m.addSeparator()
            om = m.addMenu("Open tab")
            for key in rest:
                om.addAction(TAB_NAMES[key], lambda k=key: self.tabs.open_preset(k))
        ids = self.ctx.live.stream_ids() + self.ctx.live.series_ids()
        if ids:
            dm = m.addMenu("Device tabs")
            for sid in ids:
                dm.addAction(self.ctx.live.source_name(sid), lambda s=sid: self.tabs.open_device_tab(s))
        m.addSeparator()
        nm = m.addMenu("New tab with layout")
        for key, label in PRESETS.items():
            nm.addAction(label, lambda k=key: self.tabs.new_tab(preset=k))
        m.addAction(self.a_new_tab)
        m.addAction(self.a_rename_tab)
        m.addAction(self.a_dup_tab)
        m.addAction(self.a_close_tab)

    # ------------------------------------------------------------- frameless window behaviour
    def _apply_live_window(self) -> None:
        self.ctx.set_live_window(float(self.window_combo.currentData()))

    # ------------------------------------------------------------- live / paused / recorded mode
    def _current_mode(self):
        tab = self.tabs.current_tab()
        sid = None
        if tab is not None:
            for p in tab.panels():
                if p.panel_type == "power_chart" and p.traces:
                    sid = p.traces[0][0]
                    break
        if sid and sid != "live" and sid in self.ctx.sessions:
            return sid
        return "paused" if self.ctx.display_paused else "live"

    def _update_mode_combo(self) -> None:
        cur = self._current_mode()
        c = self.mode_combo
        c.blockSignals(True)
        c.clear()
        c.addItem(dot_icon(GREEN, 14), "Live", "live")
        c.addItem(dot_icon(ORANGE, 14), "Paused", "paused")
        c.setItemData(1, "Displays freeze; acquisition and recording continue", Qt.ItemDataRole.ToolTipRole)
        for sid, sess in self.ctx.sessions.items():
            if sess.kind == "recording":
                c.addItem(dot_icon(BLUE, 14), f"Recorded: {sess.name}", sid)
        c.setCurrentIndex(max(0, c.findData(cur)))
        c.blockSignals(False)

    def _mode_chosen(self, _i: int) -> None:
        mode = self.mode_combo.currentData()
        if mode == "live":
            self.ctx.set_display_paused(False)
            tab = self.tabs.current_tab()
            if tab is not None and self._current_mode() != "live":
                for t in self.tabs.tabs():
                    if any(p.panel_type == "power_chart" and any(r[0] == "live" for r in p.traces) for p in t.panels()):
                        self.tabs.show_tab(t)
                        break
        elif mode == "paused":
            self.ctx.set_display_paused(True)
        else:                                            # a recording: jump to its tab
            for t in self.tabs.tabs():
                if any(p.panel_type == "power_chart" and any(r[0] == mode for r in p.traces) for p in t.panels()):
                    self.tabs.show_tab(t)
                    break
            else:
                sess = self.ctx.session(mode)
                if sess is not None:
                    self._open_recording_tab(sess)
        self._update_mode_combo()

    def _toggle_record(self) -> None:
        if self.ctx.recording_state() in ("recording", "paused"):
            self.stop_recording()
        else:
            self.start_recording()

    # -------------------------------------------------------------- workspace
    def _apply_preset(self, key: str) -> None:
        tab = self.tabs.current_tab()
        if tab is not None and tab.confirm_discard():
            tab.apply_preset(key)

    def _add_panel(self, ptype: str, config: Optional[dict] = None, tab=None):
        """Add a card to ``tab`` (default the current one) next to the last card; ``config`` are the card's saved options. Returns the card."""
        tab = tab or self.tabs.current_tab()
        if tab is None:
            tab = self.tabs.new_tab(preset="empty")
        existing = list(tab.docks.values())
        cfg = {"sync_group": "A"} if ptype in ("power_chart", "uart_log", "analysis", "histogram", "logic", "series") else {}
        cfg.update(config or {})
        return tab.add_panel(ptype, cfg, split_with=existing[-1] if existing else None,
                             orientation=QtCore.Qt.Orientation.Vertical if ptype in ("analysis", "events", "compare", "markers", "stats", "timesel") else QtCore.Qt.Orientation.Horizontal)

    def _fill_workspaces_menu(self) -> None:
        m = self.menu_workspaces
        m.clear()
        m.addAction("Save current workspace as…", self._save_workspace_as)
        names = self.ctx.settings.workspace_names()
        load = m.addMenu("Load workspace")
        delete = m.addMenu("Delete workspace")
        for n in names:
            load.addAction(n, lambda nn=n: self._load_workspace(nn))
            delete.addAction(n, lambda nn=n: (self.ctx.settings.delete_workspace(nn), self.ctx.save_settings()))
        load.setEnabled(bool(names))
        delete.setEnabled(bool(names))
        m.addSeparator()
        m.addAction("Reset to default layout", lambda: self._load_default_workspace())

    def _save_workspace_as(self) -> None:
        name, ok = QtWidgets.QInputDialog.getText(self, "Save workspace", "Preset name:")
        if ok and name.strip():
            self.ctx.settings.save_workspace(name.strip(), self.tabs.state())
            self.ctx.save_settings()
            self.show_message(f"Workspace “{name.strip()}” saved")

    def _load_workspace(self, name: str) -> None:
        st = self.ctx.settings.data["workspaces"].get(name)
        if st:
            self.tabs.restore(st)

    def _load_default_workspace(self) -> None:
        self.tabs.build_default()

    @staticmethod
    def _fill_combo_menu(menu, combo, activated) -> None:
        """Fill ``menu`` with one checkable entry per item of the (hidden) ``combo``; choosing one acts as picking it in the combo."""
        menu.clear()
        group = QtGui.QActionGroup(menu)
        for i in range(combo.count()):
            act = menu.addAction(combo.itemIcon(i), combo.itemText(i))
            act.setCheckable(True)
            act.setChecked(i == combo.currentIndex())
            group.addAction(act)
            act.triggered.connect(lambda _=False, k=i: (combo.setCurrentIndex(k), activated(k)))

    def _fill_range_menu(self) -> None:
        t = self.tabs.current_tab()
        self.menu_range.setEnabled(t is not None)
        if t is not None:
            self._fill_combo_menu(self.menu_range, t.range_combo, lambda _i: None)

    def _fill_view_sync(self) -> None:
        t = self.tabs.current_tab()
        self.a_sync_panels.setEnabled(t is not None)
        if t is not None:
            self.a_sync_panels.blockSignals(True)
            self.a_sync_panels.setChecked(t.sync_switch.isChecked())
            self.a_sync_panels.blockSignals(False)

    def _tab_sync(self, on: bool) -> None:
        t = self.tabs.current_tab()
        if t is not None:
            t.sync_switch.setChecked(on)

    def _restore_workspace(self, defer: bool = False) -> bool:
        st = self.ctx.settings.data.get("workspace")
        if st and self.ctx.settings.prefs.get("restore_workspace", True):
            try:
                return self.tabs.restore(st, defer)
            except Exception:
                return False
        return False

    # ------------------------------------------------------------------ sources
    def add_demo_sources(self) -> None:
        from .demo import add_demo_sources
        add_demo_sources(self.ctx)

    # ------------------------------------------------------------------ a window with one tab or one card
    def show_focus(self, tab: str = "", panel: str = "", config: Optional[dict] = None, sidebar: bool = False) -> "WorkspaceTab":
        """Make this window show one thing only (``--tab`` / ``--panel``): the ready-made tab ``tab`` (a key of ``PRESETS``), a tab of the saved
        layout by name, or a single card of type ``panel`` with the options in ``config``. The tab bar is hidden, and the device list too
        unless ``sidebar``. ``ValueError`` (naming what there is) for a tab or a card type that does not exist."""
        from .workspace import PANEL_ALIASES, PRESET_ALIASES
        self.tabs.clear_all()
        if panel:
            ptype = PANEL_ALIASES.get(panel, panel)
            if ptype not in PANEL_TYPES:
                raise ValueError(f"unknown card type {panel!r}; the types are {', '.join(PANEL_TYPES)}")
            target = self.tabs.new_tab(PANEL_TYPES[ptype][0], preset="empty")
            self._add_panel(ptype, dict(config or {}), target)
            title = PANEL_TYPES[ptype][0]
        else:
            key = PRESET_ALIASES.get(tab, tab)
            if key in PRESETS:
                target = self.tabs.new_tab(preset=key)
                title = target.name
            else:
                saved = self.ctx.settings.data.get("workspace")
                if saved:
                    self.tabs.restore(saved)
                found = next((t for t in self.tabs.tabs() if t.name.lower() == tab.lower()), None)
                if found is None:
                    names = [t.name for t in self.tabs.tabs()]
                    raise ValueError(f"no tab {tab!r}; the ready-made tabs are {', '.join(PRESETS)}"
                                     + (f"; the saved layout has {', '.join(map(repr, names))}" if names else ""))
                self.tabs.keep_only(found)
                target, title = found, found.name
        self.tabs.setCurrentWidget(target)
        self.tabs.tabBar().hide()
        self.sources_dock.setVisible(bool(sidebar))
        self.setWindowTitle(f"{__app_name__} - {title}")
        return target

    # ---------------------------------------------------------------- profiles
    def _fill_profiles_menu(self) -> None:
        m = self.menu_profiles
        m.clear()
        m.addAction("Save current sources as profile…", self._save_profile)
        names = self.ctx.settings.profile_names()
        load = m.addMenu("Load profile")
        delete = m.addMenu("Delete profile")
        for n in names:
            load.addAction(n, lambda nn=n: self._load_profile(nn))
            delete.addAction(n, lambda nn=n: (self.ctx.settings.delete_profile(nn), self.ctx.save_settings()))
        load.setEnabled(bool(names))
        delete.setEnabled(bool(names))

    def _save_profile(self) -> None:
        name, ok = QtWidgets.QInputDialog.getText(self, "Save acquisition profile", "Profile name:")
        if ok and name.strip():
            self.ctx.settings.save_profile(name.strip(), list(self.ctx.manager.specs.values()), self.ctx.rules)
            self.ctx.active_profile = name.strip()
            self.ctx.save_settings()
            self.show_message(f"Profile “{name.strip()}” saved ({len(self.ctx.manager.specs)} sources)")

    def _load_profile(self, name: str) -> None:
        if self.ctx.manager.specs and QtWidgets.QMessageBox.question(
                self, "Load profile", "Loading a profile replaces the current sources and discards their live buffers "
                "(anything recorded is kept). Continue?") != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        specs, rules = self.ctx.settings.load_profile(name)
        for sid in list(self.ctx.manager.specs):
            self.ctx.manager.remove(sid)
        for s in specs:
            self.ctx.manager.add(s)
        self.ctx.set_rules(rules)
        self.ctx.active_profile = name
        self.ctx.sources_changed.emit()
        self.ctx.save_settings()
        self.show_message(f"Profile “{name}” loaded — use Connect all")

    # --------------------------------------------------------------- recording
    def start_recording(self) -> None:
        if not self.ctx.manager.workers:
            if QtWidgets.QMessageBox.question(self, "Record", "No source is connected yet. Start an (initially empty) recording anyway? "
                                              "Sources connected later are added automatically.") != QtWidgets.QMessageBox.StandardButton.Yes:
                return
        try:
            path = self.ctx.start_recording("session")
        except (OSError, RuntimeError) as exc:
            QtWidgets.QMessageBox.warning(self, "Cannot start recording", f"{exc}\n\nCheck the recordings folder in the settings and free disk space.")
            return
        self.show_message(f"Recording to {path}")

    def toggle_pause_recording(self) -> None:
        r = self.ctx.recorder
        if r is None:
            return
        r.pause() if r.state == "recording" else r.resume()
        self.ctx.recording_changed.emit()

    def stop_recording(self) -> None:
        r = self.ctx.recorder
        if r is None:
            return
        path = r.stop()
        self.ctx.recording_changed.emit()
        if path:
            self.show_message(f"Recording saved: {path}")

    def _update_record_actions(self) -> None:
        st = self.ctx.recording_state()
        active = st in ("recording", "paused")
        self.a_record.setEnabled(not active)
        self.a_rec_pause.setEnabled(active)
        self.a_rec_pause.setText("Resume rec" if st == "paused" else "Pause rec")
        self.a_rec_stop.setEnabled(active or st == "error")
        if hasattr(self, "rec_btn"):
            self.rec_btn.setText("Stop" if active else "Rec")

    # ---------------------------------------------------------------- playback
    def open_recording_dialog(self) -> None:
        start = str(self.ctx.settings.recordings_dir())
        path = QtWidgets.QFileDialog.getExistingDirectory(self, "Open recording (session folder)", start)
        if path:
            self.open_recording(path)

    def open_recording(self, path: str) -> None:
        resolved = Path(path).resolve()
        for sess in self.ctx.sessions.values():
            if sess.kind == "recording" and sess.path is not None and Path(sess.path).resolve() == resolved:
                self.show_message(f"{sess.name} is already open")
                self._open_recording_tab(sess)
                return
        dlg = QtWidgets.QProgressDialog("Opening recording…", "Cancel", 0, 100, self)
        dlg.setWindowModality(Qt.WindowModality.WindowModal)
        dlg.setMinimumDuration(400)
        dlg.setValue(0)

        def work(cancel, prog):
            return open_recording(path, progress=lambda label, f: prog(f), cancel=cancel)

        def done(sess):
            dlg.close()
            self.ctx.add_session(sess)
            self._open_recording_tab(sess)
            note = " (recovered from an interrupted recording)" if sess.meta.get("interrupted") else ""
            self.show_message(f"Opened {sess.name}{note}")

        def fail(msg):
            dlg.close()
            QtWidgets.QMessageBox.warning(self, "Cannot open recording", msg)

        task = run_task(work, on_done=done, on_fail=fail, on_progress=lambda f: dlg.setValue(int(f * 100)))
        dlg.canceled.connect(task.cancel)
        self._open_task = task

    def _open_recording_tab(self, sess) -> None:
        tab = self.tabs.new_tab(f"▶ {sess.name}", preset="empty")
        chart = tab.add_panel("power_chart", {"sync_group": "B", "follow": False, "auto_live": False})
        chart._auto_live = False
        chart._set_traces([(sess.id, s) for s in sess.stream_ids()])
        H, V = Qt.Orientation.Horizontal, Qt.Orientation.Vertical
        log = tab.add_panel("uart_log", {"sync_group": "B", "follow": False}, split_with=tab.docks[chart.panel_id], orientation=H)
        log.bind_session(sess.id)
        ana = tab.add_panel("analysis", {"sync_group": "B"}, split_with=tab.docks[chart.panel_id], orientation=V)
        tab.resizeDocks([tab.docks[chart.panel_id], tab.docks[log.panel_id]], [680, 320], H)
        tab.resizeDocks([tab.docks[chart.panel_id], tab.docks[ana.panel_id]], [430, 280], V)
        self.playback.set_session(sess.id)
        QtCore.QTimer.singleShot(150, chart.fit_all)

    # ------------------------------------------------------------------- misc
    def _chart_export(self, mode: str) -> None:
        ch = self.ctx.active_chart
        if ch is None:
            QtWidgets.QMessageBox.information(self, "Export", "Click a chart first, then export.")
            return
        ch.export_view(mode)

    def export_analysis(self) -> None:
        """Statistics of every trace in the current window plus any peaks / periods results."""
        from ..storage.export import export_analysis_json
        sel = self.ctx.selection
        if sel is None or not sel.traces:
            QtWidgets.QMessageBox.information(self, "Export", "Select a window in a chart first.")
            return
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Export analysis", "analysis.json", "JSON (*.json)")
        if not path:
            return
        sections = {"window_s": [sel.t0_s, sel.t1_s], "window_kind": "selected" if sel.explicit else "visible range",
                    "note": "basis: measured = direct sample statistic; computed = exact function of measured samples; "
                            "estimated = depends on an assumption or heuristic"}
        traces = {}
        for ref in sel.traces:
            st = self.ctx.stream(ref)
            if st is None:
                continue
            t0, t1 = self.ctx.session_ns(ref[0], sel.t0_s), self.ctx.session_ns(ref[0], sel.t1_s)
            traces[self.ctx.source_name(ref)] = {"stats": st.stats(t0, t1),
                                                 "peaks": [vars(p) for p in self.ctx.peaks.get(ref, [])[:20000]]}
        sections["traces"] = traces
        tab = self.tabs.current_tab()
        ana = next((p for p in (tab.panels() if tab else []) if p.panel_type == "analysis"), None)
        if ana is not None and ana.act_result and ana.act_result[1] is not None:
            res = ana.act_result[1]
            sections["sleep_active"] = {"summary": dict(res.summary()), "periods": [vars(p) for p in res.periods[:20000]]}
        try:
            export_analysis_json(path, **sections)
        except OSError as exc:
            QtWidgets.QMessageBox.warning(self, "Export failed", str(exc))
            return
        self.show_message(f"Analysis exported to {path}")

    def export_window_recording(self) -> None:
        from ..storage.window_export import export_window_recording
        sel = self.ctx.selection
        if sel is None or not sel.traces:
            QtWidgets.QMessageBox.information(self, "Export", "Select a window in a chart first.")
            return
        ref = sel.traces[0]
        sess = self.ctx.session(ref[0])
        t0, t1 = self.ctx.session_ns(ref[0], sel.t0_s), self.ctx.session_ns(ref[0], sel.t1_s)
        root = self.ctx.settings.recordings_dir()
        root.mkdir(parents=True, exist_ok=True)
        self.show_message("Exporting window…")
        run_task(lambda cancel, prog: export_window_recording(sess, t0, t1, root, cancel=cancel, progress=prog),
                 on_done=lambda p: self.show_message(f"Window saved as recording: {p}"),
                 on_fail=lambda e: QtWidgets.QMessageBox.warning(self, "Export failed", e))

    def show_message(self, text: str) -> None:
        self.msg.setText(text)
        QtCore.QTimer.singleShot(12000, lambda t=text: self.msg.setText("Ready") if self.msg.text() == t else None)

    def show_getting_started(self):
        """Open the first-run checklist beside the window (or bring it forward); returns it."""
        from .getting_started import GettingStartedDialog
        if self._getting_started is None:
            self._getting_started = GettingStartedDialog(self)
            self._getting_started.finished.connect(lambda *_: setattr(self, "_getting_started", None))
        self._getting_started.show()
        self._getting_started.raise_()
        return self._getting_started

    def maybe_show_getting_started(self) -> bool:
        """Open the checklist when this looks like a first start: no source is configured and it was never switched off. Returns whether it opened."""
        from .getting_started import should_open
        if not should_open(self.ctx):
            return False
        self.show_getting_started()
        return True

    def show_shortcuts(self) -> None:
        d = QtWidgets.QDialog(self)
        d.setWindowTitle("Keyboard shortcuts")
        lay = QtWidgets.QVBoxLayout(d)
        lbl = QtWidgets.QLabel(SHORTCUTS_HTML)
        lbl.setTextFormat(Qt.TextFormat.RichText)
        lay.addWidget(lbl)
        bb = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Close)
        bb.rejected.connect(d.reject)
        lay.addWidget(bb)
        d.exec()

    def show_about(self) -> None:
        QtWidgets.QMessageBox.about(
            self, f"About {__app_name__}",
            f"<b>{__app_name__} {__version__}</b><br>{__tagline__}: multi-device power profiling and UART analysis.<br><br>"
            "Timestamps use one monotonic session clock for every source. Values are tagged "
            "measured / computed / estimated throughout the analysis views.<br><br>"
            "UI: PyQt6 + pyqtgraph.")

    def _pace(self) -> None:
        """Self-regulating refresh rate: when ticks arrive late the event loop is saturated (painting big charts), so
        refresh less often and leave the UI thread - and the GIL - room for input and for the data pipeline; speed up
        again when there is headroom."""
        now = time.perf_counter()
        if self._last_tick:
            late = (now - self._last_tick) * 1000.0 / self._interval_ms
            if late > 1.5 and self._interval_ms < 250:
                self._interval_ms = min(250.0, self._interval_ms * 1.25)
            elif late < 1.15 and self._interval_ms > self._base_interval_ms:
                self._interval_ms = max(float(self._base_interval_ms), self._interval_ms * 0.92)
            if int(self._interval_ms) != self.timer.interval():
                self.timer.setInterval(int(self._interval_ms))
        self._last_tick = now

    def _on_tick(self) -> None:
        self._tick += 1
        self._pace()
        self.playback.tick()                    # advance the playhead first so panels draw the current position
        self.tabs.refresh()
        if self._tick % 6 == 0:
            self.sidebar.update_status()
            self._update_status_bar()
        if self._tick % 10 == 0:
            if self.errors_dock.isVisible():
                self.errors.refresh()
            self._update_mode_combo_if_needed()

    def _update_mode_combo_if_needed(self) -> None:
        want = self._current_mode()
        if self.mode_combo.currentData() != want or self.mode_combo.count() != 2 + sum(
                1 for s in self.ctx.sessions.values() if s.kind == "recording"):
            self._update_mode_combo()

    def _update_status_bar(self) -> None:
        specs = list(self.ctx.manager.specs.values())
        n_ppk = sum(1 for s in specs if s.kind == KIND_PPK2)
        n_uart = sum(1 for s in specs if s.kind == KIND_UART)
        n_inst = sum(1 for s in specs if s.kind in INSTRUMENT_KINDS or s.kind in SCOPE_KINDS or s.kind in VISION_KINDS or s.kind == KIND_OTII)
        n_logic = sum(1 for s in self.ctx.live.streams.values() if s.with_logic)
        self.cnt_ppk.setText(f"{n_ppk} PPK2 device{'s' if n_ppk != 1 else ''}")
        self.cnt_uart.setText(f"{n_uart} UART source{'s' if n_uart != 1 else ''}")
        self.cnt_inst.setText(f"{n_inst} instrument{'s' if n_inst != 1 else ''}")
        self.cnt_logic.setText(f"{n_logic} logic source{'s' if n_logic != 1 else ''}")
        r = self.ctx.recorder
        st = self.ctx.recording_state()
        if st in ("recording", "paused"):
            s = r.stats()
            col = ERR if st == "recording" else WARN
            self.rec_lbl.setText(f'<span style="color:{col}">● Recording: {st}</span> '
                                 f'<span style="color:{TEXT_DIM}">{s["samples"]:,} samples · {s["lines"]:,} lines</span>')
        elif st == "error":
            self.rec_lbl.setText(f'<span style="color:{ERR}">● Recording failed: {r.error}</span>')
        else:
            self.rec_lbl.setText(f'<span style="color:{TEXT_DIM}">Recording: Off</span>')
        if r is not None and st != "stopped":
            self._update_record_actions()
        self.profile_lbl.setText(self.ctx.active_profile or "No active profile")
        errs = self.ctx.live.errors
        bad = sum(1 for e in errs.snapshot() if e.level != "info")
        self.msg_btn.setText(f"Messages ({bad})" if bad else "Messages")
        paused = self.ctx.display_paused
        self.dot.set_color(ORANGE if paused else GREEN)
        if self.msg.text() in ("Ready", "Paused monitoring"):
            self.msg.setText("Paused monitoring" if paused else "Ready")

    def closeEvent(self, ev: QtGui.QCloseEvent) -> None:
        self._stop_scripts()
        self.timer.stop()
        self.sidebar.automation.shutdown()
        QtWidgets.QApplication.instance().removeEventFilter(self._edge_filter)
        self.release_edge_cursor()
        self.hide_tray_icon()
        QtWidgets.QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            self.ctx.settings.data["workspace"] = self.tabs.state()
            self.tabs.shutdown_floating()                 # (the tabs that are windows of their own were saved with the layout)
            self.ctx.save_settings()
            self.ctx.shutdown()
        finally:
            QtWidgets.QApplication.restoreOverrideCursor()
        ev.accept()
