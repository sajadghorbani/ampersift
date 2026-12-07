"""Device Control panel: Start / Stop / Config, status and the settings that belong to the selected source.

Each kind of source has different settings, so the Settings tab shows a page for the selected kind: measurement mode, start-up
supply voltage and sample rate for a PPK2; port, baud rate, framing, flow control and line handling for a UART; function, range
and speed with a live readout for a multimeter; voltage, current limit and output switch with live readouts for a power supply;
output voltage, current limit, range and output switch with the live current for an Otii Arc; one row per channel plus an
all-channels row for an RF attenuator; the live temperature, setpoint, Start / Stop and alarm handling for a climate chamber;
Run / Stop / Single / Force, Autoset, Calibrate, a flash backup and the MULTI port mode for an oscilloscope (its traces and
settings live in the Oscilloscope card).
The multimeter, supply, Arc, attenuator, chamber and scope pages act on the connected instrument (the multimeter's function, range
and speed at once; voltages, current limits, attenuations and chamber setpoints on Set; a scope's commands on their buttons). The multimeter's ranges follow its model
and the supply's and chamber's limits follow their settings. (Programming a supply voltage or a chamber temperature over time
is the separate *Sweep* / *Temperature Chamber Control* card.)
"""
from __future__ import annotations

import math
import time
from pathlib import Path
from typing import Dict, Optional

from PyQt6 import QtCore, QtWidgets

from ...core.errors import VoltageControlError
from ...core.units import format_quantity
from ...devices.instruments import XDM_FUNCTIONS, XDM_SPEEDS, meter_ranges
from ...devices.keithley import DMM_FUNCTIONS
from ...devices.otii import OTII_MAX_A, OTII_MAX_V, OTII_MIN_V
from ...devices.otii_direct import connection_summary
from ...devices.specs import (KIND_ATT, KIND_CHAMBER, KIND_METER, KIND_OTII, KIND_PPK2, KIND_PSU,
                              KIND_SCOPE, POWER_KINDS, PSU_MODELS, SCOPE_MODELS, SCOPE_MULTI_MODES, SourceSpec)
from ...devices.transports import serial_ports
from ..context import AppContext
from ..dialogs import METER_FUNCTION_LABELS, edit_source_dialog
from ...storage.series_stream import fmt_value
from ..theme import ERR, GREEN, MONO_FAMILIES, ORANGE, STATE_COLORS, TEXT_DIM, mono_font
from ..widgets import ElidedLabel, StatusDot
from ..workers import run_task
from .attenuator import AttenuatorCard
from .base import Panel

Qt = QtCore.Qt
DOWNSAMPLE = [("Auto", 1.0), ("2×", 2.0), ("5×", 5.0), ("10×", 10.0), ("50×", 50.0), ("100×", 100.0)]
BAUDS = (1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600, 1000000, 2000000)
EOLS = (("Automatic (\\r\\n, \\n or \\r)", "auto"), ("LF  (\\n)", "lf"), ("CRLF  (\\r\\n)", "crlf"), ("CR  (\\r)", "cr"))
ENCODINGS = ("utf-8", "ascii", "latin-1", "cp1252", "utf-16")

_MONO_CSS = ", ".join(f'"{f}"' for f in MONO_FAMILIES)
READOUT_STYLE = f"font-family: {_MONO_CSS}; font-size: 20pt; font-weight: 700;"
MEASURE_STYLE = f"font-family: {_MONO_CSS}; font-size: 10pt; font-weight: 700;"
HOLD_S = 2.5                                            # a user's own edit is not overwritten by the instrument's state for this long
_OUTPUT_CONFIRMED: set = set()                          # supplies / Arcs / chambers the user has already agreed to switch on this session
OTII_RANGES = (("Automatic", "auto"), ("High range only", "high"))
NO_SWITCH_TIP = ("This supply has no output switch: its output is on while it is powered. Use the supply's own power button "
                 "to switch it on or off.")
PSU_VOLT_DECIMALS = {"kd3005p": 2, **{k: 2 for k in PSU_MODELS if k.startswith("etp")}}   # digits the voltage box shows per supply model (default 3)
OTII_CURRENT_WINDOW_NS = 100_000_000                    # the live current is the mean of this much of the newest data
SCOPE_STATUS = {"trig'd": ("Trig'd", GREEN), "auto": ("Auto", ORANGE), "wait": ("Wait", ORANGE), "stop": ("Stop", ERR),
                "roll": ("Roll", GREEN)}                # the scope's status pill: text, colour
SCOPE_MULTI_LABELS = {"comp_off": "Reference output off", "comp_on": "Reference output on (1 kHz)",
                      "trigger_out": "Trigger output", "trigger_in": "Trigger input (EXT)", "out_low": "Output low (TTL)",
                      "out_high": "Output high (TTL)"}


def _form() -> tuple:
    page = QtWidgets.QWidget()
    form = QtWidgets.QFormLayout(page)
    form.setContentsMargins(0, 8, 0, 0)
    form.setVerticalSpacing(6)
    form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)
    form.setRowWrapPolicy(QtWidgets.QFormLayout.RowWrapPolicy.WrapLongRows)     # label above the field when narrow
    form.setFieldGrowthPolicy(QtWidgets.QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
    return page, form


class _CurrentPageStack(QtWidgets.QWidget):
    """Pages of which only the current one is shown, and the widget is as tall as that page. (A QStackedWidget is sized by
    its tallest page, which would make the short PPK2 page scroll because the UART page has more rows.)"""

    def __init__(self) -> None:
        super().__init__()
        self._lay = QtWidgets.QVBoxLayout(self)
        self._lay.setContentsMargins(0, 0, 0, 0)
        self._pages: list = []
        self._current = -1

    def addWidget(self, page: QtWidgets.QWidget) -> int:
        self._lay.addWidget(page)
        self._pages.append(page)
        page.setVisible(not self._pages[:-1])                  # the first page starts as the current one
        if len(self._pages) == 1:
            self._current = 0
        return len(self._pages) - 1

    def setCurrentIndex(self, index: int) -> None:
        for i, page in enumerate(self._pages):
            page.setVisible(i == index)
        self._current = index
        self.updateGeometry()

    def currentIndex(self) -> int:
        return self._current

    def currentWidget(self):
        return self._pages[self._current] if 0 <= self._current < len(self._pages) else None

    def widget(self, index: int) -> QtWidgets.QWidget:
        return self._pages[index]


class DeviceControlPanel(Panel):
    panel_type = "devicectl"
    default_title = "Device Control"
    has_header = False

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        self.source_id: Optional[str] = None
        self.pinned = False
        self._loading = False
        self._tick = 0
        self._hold_until = 0.0                              # the instrument's state does not overwrite the user's edit until then
        self._out_hold_until = 0.0                          # (same for the output button)
        self._message = ("", 0.0)                           # (error text, shown until) of the last refused instrument command
        self._connected = False
        self._meter_model = "xdm1041"                       # the model whose functions / ranges the multimeter page lists
        self._psu_label = ""                                # "OWON SPE6053 (0-60 V / 0-5 A)" of the supply shown
        self._no_switch = False                             # the supply shown has no output switch (its Output button is inert)
        self._c_busy = False                                # a chamber start / stop / setpoint / quit is on its way to the chamber
        self._c_running: Optional[bool] = None              # the chamber's last known run state
        self._c_range = ""                                  # "-40 to 180 °C" of the chamber shown
        self._s_busy = False                                # a scope command (run, autoset, calibrate, flash backup ...) is under way
        self._s_remote_busy = False                         # the scope reports a calibration under way
        self._s_note = ("", 0.0)                            # (text, shown until) of the last scope result worth telling (a saved backup)
        body = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(body)
        lay.setContentsMargins(12, 6, 12, 8)
        lay.setSpacing(6)

        self.combo = QtWidgets.QComboBox(self)               # the list of devices (chosen in the card's menu; the title names it)
        self.combo.hide()
        stat = QtWidgets.QHBoxLayout()
        self.dot = StatusDot(GREEN)
        self.state_lbl = ElidedLabel("")
        self.state_lbl.setProperty("dim", True)
        self.port_lbl = ElidedLabel("")
        self.port_lbl.setProperty("dim", True)
        stat.addWidget(self.dot)
        stat.addWidget(self.state_lbl, 1)
        stat.addWidget(self.port_lbl)
        lay.addLayout(stat)

        self.btns_w = QtWidgets.QWidget()
        btns = QtWidgets.QHBoxLayout(self.btns_w)
        btns.setContentsMargins(0, 0, 0, 0)
        self.b_start = QtWidgets.QPushButton("Start")
        self.b_start.setProperty("kind", "start")
        self.b_stop = QtWidgets.QPushButton("Stop")
        self.b_cfg = QtWidgets.QPushButton("⚙  Config")
        for b in (self.b_start, self.b_stop, self.b_cfg):
            btns.addWidget(b, 1)
        lay.addWidget(self.btns_w)
        self.b_start.clicked.connect(self._start)
        self.b_stop.clicked.connect(self._stop)
        self.b_cfg.clicked.connect(self._config)

        self.tabs = QtWidgets.QTabWidget()
        self.tabs.setDocumentMode(True)
        lay.addWidget(self.tabs, 1)

        # ---- settings tab: one page per kind of source
        settings = QtWidgets.QWidget()
        sl = QtWidgets.QVBoxLayout(settings)
        sl.setContentsMargins(0, 0, 0, 0)
        self.stack = _CurrentPageStack()
        self.settings_lay = sl
        sl.addWidget(self.stack)

        ppk, form = _form()                                                       # page 0: PPK2
        self.mode = QtWidgets.QComboBox()
        self.mode.addItem("Ampere Meter", "ampere")
        self.mode.addItem("Source Voltage", "source")
        self.volt = QtWidgets.QSpinBox()
        self.volt.setRange(800, 5000)
        self.volt.setSingleStep(100)
        self.volt.setToolTip("Supply voltage the PPK2 starts with in Source Voltage mode. Use the Sweep card to "
                             "change it over time.")
        self.rate = QtWidgets.QSpinBox()
        self.rate.setRange(1000, 100000)
        self.rate.setSingleStep(1000)
        self.down = QtWidgets.QComboBox()
        self.down.setSizeAdjustPolicy(QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.down.setMinimumContentsLength(8)
        for label, f in DOWNSAMPLE:
            self.down.addItem(label, f)
        self.down.setToolTip("Display downsampling. Display only: how coarse charts draw. Statistics always use every sample and the "
                             "min/max envelope keeps short spikes visible at any setting.")
        form.addRow("Mode", self.mode)
        form.addRow("Start voltage (mV)", self.volt)
        form.addRow("Sample rate (Hz)", self.rate)
        form.addRow("Downsample", self.down)
        self.mode.setToolTip("Ampere Meter: the PPK2 only measures the current of your own supply.\n"
                             "Source Voltage: the PPK2 powers the device under test - program its voltage over time "
                             "in the Sweep card.")
        self.stack.addWidget(ppk)

        uart, uform = _form()                                                     # page 1: UART
        self.u_port = QtWidgets.QComboBox()
        self.u_port.setEditable(True)
        self.u_baud = QtWidgets.QComboBox()
        self.u_baud.setEditable(True)
        for b in BAUDS:
            self.u_baud.addItem(str(b))
        self.u_bits = QtWidgets.QComboBox()
        for b in (5, 6, 7, 8):
            self.u_bits.addItem(str(b), b)
        self.u_parity = QtWidgets.QComboBox()
        for label, v in (("None", "N"), ("Even", "E"), ("Odd", "O"), ("Mark", "M"), ("Space", "S")):
            self.u_parity.addItem(label, v)
        self.u_stop = QtWidgets.QComboBox()
        for label, v in (("1", 1.0), ("1.5", 1.5), ("2", 2.0)):
            self.u_stop.addItem(label, v)
        self.u_enc = QtWidgets.QComboBox()
        self.u_enc.setEditable(True)
        for e in ENCODINGS:
            self.u_enc.addItem(e)
        self.u_eol = QtWidgets.QComboBox()
        for label, v in EOLS:
            self.u_eol.addItem(label, v)
        self.u_flush = QtWidgets.QSpinBox()
        self.u_flush.setRange(0, 5000)
        self.u_flush.setSuffix(" ms")
        self.u_flush.setSingleStep(50)
        self.u_flush.setToolTip("An unterminated line (a prompt) is shown after this much silence. 0 = never.")
        self.u_rtscts = QtWidgets.QCheckBox("RTS / CTS")
        self.u_xon = QtWidgets.QCheckBox("XON / XOFF")
        self.u_ansi = QtWidgets.QCheckBox("Strip ANSI colour codes")
        flow = QtWidgets.QHBoxLayout()
        flow.addWidget(self.u_rtscts)
        flow.addWidget(self.u_xon)
        flow.addStretch(1)
        uform.addRow("Port", self.u_port)
        uform.addRow("Baud rate", self.u_baud)
        uform.addRow("Data bits", self.u_bits)
        uform.addRow("Parity", self.u_parity)
        uform.addRow("Stop bits", self.u_stop)
        uform.addRow("Flow control", flow)
        uform.addRow("Encoding", self.u_enc)
        uform.addRow("Line ending", self.u_eol)
        uform.addRow("Partial-line flush", self.u_flush)
        uform.addRow("", self.u_ansi)
        self.stack.addWidget(uart)

        meter, mform = _form()                                                    # page 2: multimeter
        self.m_readout = QtWidgets.QLabel("--")
        self.m_readout.setStyleSheet(READOUT_STYLE)
        self.m_readout.setToolTip("The latest reading")
        self.m_func = QtWidgets.QComboBox()
        self._fill_functions("xdm1041")
        self.m_range = QtWidgets.QComboBox()
        self.m_speed = QtWidgets.QComboBox()
        for key, label in XDM_SPEEDS.items():
            self.m_speed.addItem(label, key)
        self.m_speed.setToolTip("Fast, middle or slow reading rate of the multimeter")
        self.m_status = ElidedLabel("")
        mform.addRow(self.m_readout)
        mform.addRow("Function", self.m_func)
        mform.addRow("Range", self.m_range)
        mform.addRow("Speed", self.m_speed)
        mform.addRow(self.m_status)
        self.stack.addWidget(meter)

        psu, pform = _form()                                                      # page 3: power supply
        self.p_volt = QtWidgets.QDoubleSpinBox()
        self.p_volt.setRange(0.0, 60.0)                      # (the range of the supply shown is set when it is chosen)
        self.p_volt.setDecimals(3)
        self.p_volt.setSingleStep(0.1)
        self.p_volt.setSuffix(" V")
        self.p_cur = QtWidgets.QDoubleSpinBox()
        self.p_cur.setRange(0.0, 5.0)
        self.p_cur.setDecimals(3)
        self.p_cur.setSingleStep(0.05)
        self.p_cur.setSuffix(" A")
        self.p_set_v = QtWidgets.QPushButton("Set")
        self.p_set_i = QtWidgets.QPushButton("Set")
        for spin, btn, tip in ((self.p_volt, self.p_set_v, "Enter or Set sends the voltage to the supply"),
                               (self.p_cur, self.p_set_i, "Enter or Set sends the current limit to the supply")):
            spin.setKeyboardTracking(False)
            btn.setToolTip(tip)
            btn.setFixedWidth(46)
        self.p_out = QtWidgets.QPushButton("Output: --")
        self.p_out.setMinimumHeight(30)
        self.p_v_lbl, self.p_i_lbl, self.p_p_lbl = (QtWidgets.QLabel("--") for _ in range(3))
        meas = QtWidgets.QHBoxLayout()
        for lbl, tip in ((self.p_v_lbl, "Measured voltage"), (self.p_i_lbl, "Measured current"), (self.p_p_lbl, "Measured power")):
            lbl.setStyleSheet(MEASURE_STYLE)
            lbl.setToolTip(tip)
            meas.addWidget(lbl, 1)
        self.p_status = ElidedLabel("")
        vrow, irow = QtWidgets.QHBoxLayout(), QtWidgets.QHBoxLayout()
        vrow.addWidget(self.p_volt, 1)
        vrow.addWidget(self.p_set_v)
        irow.addWidget(self.p_cur, 1)
        irow.addWidget(self.p_set_i)
        pform.addRow("Voltage", vrow)
        pform.addRow("Current limit", irow)
        pform.addRow(self.p_out)
        pform.addRow(meas)
        pform.addRow(self.p_status)
        self.stack.addWidget(psu)

        otii, oform = _form()                                                     # page 4: Otii Arc
        self.o_volt = QtWidgets.QDoubleSpinBox()
        self.o_volt.setRange(OTII_MIN_V, OTII_MAX_V)
        self.o_volt.setDecimals(3)
        self.o_volt.setSingleStep(0.1)
        self.o_volt.setSuffix(" V")
        self.o_cur = QtWidgets.QDoubleSpinBox()
        self.o_cur.setRange(0.001, OTII_MAX_A)
        self.o_cur.setDecimals(3)
        self.o_cur.setSingleStep(0.05)
        self.o_cur.setSuffix(" A")
        self.o_set_v = QtWidgets.QPushButton("Set")
        self.o_set_i = QtWidgets.QPushButton("Set")
        self._o_tips: Dict[QtWidgets.QWidget, str] = {}
        for spin, btn, tip in ((self.o_volt, self.o_set_v, "Enter or Set sends the output voltage to the Arc (0.5-5 V)"),
                               (self.o_cur, self.o_set_i, "Enter or Set sends the current limit to the Arc (up to 5 A)")):
            spin.setKeyboardTracking(False)
            btn.setFixedWidth(46)
            for w in (spin, btn):
                self._o_tips[w] = tip
        self.o_range = QtWidgets.QComboBox()
        for label, key in OTII_RANGES:
            self.o_range.addItem(label, key)
        self._o_tips[self.o_range] = ("Automatic: the Arc switches between its current ranges. High range only: it stays in the "
                                      "high range (no range switching, coarser at low currents).")
        self.o_out = QtWidgets.QPushButton("Output: --")
        self.o_out.setMinimumHeight(30)
        self._o_tips[self.o_out] = "Switch the output of the Arc (the supply of the device under test) on or off"
        self.o_cur_lbl = QtWidgets.QLabel("--")
        self.o_cur_lbl.setStyleSheet(MEASURE_STYLE)
        self.o_cur_lbl.setToolTip("Measured current (mean of the newest 100 ms)")
        self.o_status = ElidedLabel("")
        ovrow, oirow, orow = QtWidgets.QHBoxLayout(), QtWidgets.QHBoxLayout(), QtWidgets.QHBoxLayout()
        ovrow.addWidget(self.o_volt, 1)
        ovrow.addWidget(self.o_set_v)
        oirow.addWidget(self.o_cur, 1)
        oirow.addWidget(self.o_set_i)
        orow.addWidget(self.o_out, 1)
        orow.addWidget(self.o_cur_lbl, 1)
        oform.addRow("Output voltage", ovrow)
        oform.addRow("Max current", oirow)
        oform.addRow("Range", self.o_range)
        oform.addRow(orow)
        oform.addRow(self.o_status)
        self.stack.addWidget(otii)

        self.att_card = AttenuatorCard(ctx)                                       # page 5: RF attenuator (its own card)
        self.stack.addWidget(self.att_card)

        ch = QtWidgets.QWidget()                                                  # page 6: climate chamber
        cgrid = QtWidgets.QGridLayout(ch)
        cgrid.setContentsMargins(0, 6, 0, 0)
        cgrid.setHorizontalSpacing(8)
        cgrid.setVerticalSpacing(6)
        self.c_readout = QtWidgets.QLabel("--")
        self.c_readout.setStyleSheet(READOUT_STYLE)
        self.c_readout.setToolTip("The actual temperature in the chamber")
        self.c_set_lbl = QtWidgets.QLabel("")
        self.c_set_lbl.setStyleSheet(MEASURE_STYLE)
        self.c_set_lbl.setToolTip("The setpoint the chamber is working to")
        self.c_state = QtWidgets.QLabel("")
        for lbl in (self.c_set_lbl, self.c_state):
            lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.c_spin = QtWidgets.QDoubleSpinBox()
        self.c_spin.setRange(-40.0, 180.0)                  # (the range of the chamber shown is set when it is chosen)
        self.c_spin.setDecimals(1)
        self.c_spin.setSingleStep(0.1)
        self.c_spin.setSuffix(" °C")
        self.c_spin.setKeyboardTracking(False)
        self.c_set = QtWidgets.QPushButton("Set")
        self.c_set.setFixedWidth(46)
        self.c_start = QtWidgets.QPushButton("Start chamber")
        self.c_start.setProperty("kind", "start")
        self.c_stop = QtWidgets.QPushButton("Stop chamber")
        self.c_quit = QtWidgets.QPushButton("Quit error")
        self.c_err = ElidedLabel("")
        self.c_err.setStyleSheet(f"color:{ERR};")
        self.c_status = ElidedLabel("")
        setpoint_tip = "Enter or Set sends the setpoint to the chamber. It does not start or stop the chamber."
        self._c_tips: Dict[QtWidgets.QWidget, str] = {
            self.c_spin: setpoint_tip, self.c_set: setpoint_tip,
            self.c_start: "Start the chamber: it heats or cools to its setpoint",
            self.c_stop: "Stop the chamber (its own controller keeps the setpoint)",
            self.c_quit: "Quit the chamber's active error after you have checked its cause"}
        for b in (self.c_start, self.c_stop, self.c_quit):
            b.setMinimumHeight(30)
        cgrid.addWidget(self.c_readout, 0, 0, 1, 2)
        side = QtWidgets.QVBoxLayout()
        side.setSpacing(0)
        side.addWidget(self.c_set_lbl)
        side.addWidget(self.c_state)
        cgrid.addLayout(side, 0, 1, 1, 2)
        cgrid.addWidget(QtWidgets.QLabel("Setpoint"), 1, 0)
        cgrid.addWidget(self.c_spin, 1, 1)
        cgrid.addWidget(self.c_set, 1, 2)
        run_row = QtWidgets.QHBoxLayout()
        run_row.addWidget(self.c_start, 1)
        run_row.addWidget(self.c_stop, 1)
        cgrid.addLayout(run_row, 2, 0, 1, 3)
        err_row = QtWidgets.QHBoxLayout()
        err_row.addWidget(self.c_err, 1)
        err_row.addWidget(self.c_quit)
        cgrid.addLayout(err_row, 3, 0, 1, 3)
        cgrid.addWidget(self.c_status, 4, 0, 1, 3)
        cgrid.setColumnStretch(1, 1)
        self.c_err.setVisible(False)
        self.c_quit.setVisible(False)
        self.stack.addWidget(ch)

        scope = QtWidgets.QWidget()                                               # page 7: oscilloscope
        sgrid = QtWidgets.QGridLayout(scope)
        sgrid.setContentsMargins(0, 6, 0, 0)
        sgrid.setHorizontalSpacing(6)
        sgrid.setVerticalSpacing(6)
        self.s_pill = QtWidgets.QLabel("--")
        self.s_pill.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.s_pill.setMinimumWidth(64)
        self.s_pill.setToolTip("The scope's acquisition status")
        self.s_live = ElidedLabel("")
        self.s_live.setProperty("dim", True)
        self.s_live.setToolTip("Frames per second and sample rate")
        self.s_run = QtWidgets.QPushButton("Run")
        self.s_run.setProperty("kind", "start")
        self.s_stop = QtWidgets.QPushButton("Stop")
        self.s_single = QtWidgets.QPushButton("Single")
        self.s_force = QtWidgets.QPushButton("Force")
        self.s_autoset = QtWidgets.QPushButton("Autoset")
        self.s_calibrate = QtWidgets.QPushButton("Calibrate…")
        self.s_flash = QtWidgets.QPushButton("Save flash backup…")
        self.s_open = QtWidgets.QPushButton("Open Oscilloscope")
        self.s_open.setToolTip("Open the Oscilloscope tab: traces, channel, trigger and timebase settings, measurements")
        self.s_multi = QtWidgets.QComboBox()
        for key in SCOPE_MULTI_MODES:
            self.s_multi.addItem(SCOPE_MULTI_LABELS.get(key, key), key)
        self.s_note = QtWidgets.QLabel("")
        self.s_note.setWordWrap(True)
        self.s_note.setProperty("dim", True)
        self.s_note.setStyleSheet("font-size:8pt;")
        self.s_status = ElidedLabel("")
        self._s_tips: Dict[QtWidgets.QWidget, str] = {
            self.s_run: "Acquire continuously (the trigger sweep decides what is shown)",
            self.s_stop: "Stop the acquisition; the last frame stays",
            self.s_single: "Wait for one triggered frame, then stop",
            self.s_force: "Force a trigger now",
            self.s_autoset: "Let the scope pick the vertical scale, timebase and trigger for the signals it sees (changes the channel and timebase settings)",
            self.s_calibrate: "Disconnect the probes first. Runs the scope's own zero and amplitude calibration, which takes a while",
            self.s_flash: "Read the scope's flash memory and save it to a file (read only: nothing is ever written back to the scope)",
            self.s_multi: "What the MULTI connector does. A trigger input expects TTL levels; the output modes drive the connector low or high"}
        for b in (self.s_run, self.s_stop, self.s_single, self.s_force, self.s_autoset, self.s_calibrate, self.s_flash, self.s_open):
            b.setMinimumHeight(28)
        sgrid.addWidget(self.s_pill, 0, 0)
        sgrid.addWidget(self.s_live, 0, 1, 1, 3)
        for col, b in enumerate((self.s_run, self.s_stop, self.s_single, self.s_force)):
            sgrid.addWidget(b, 1, col)
        sgrid.addWidget(self.s_autoset, 2, 0)
        sgrid.addWidget(self.s_calibrate, 2, 1)
        sgrid.addWidget(self.s_flash, 2, 2, 1, 2)
        multi_lbl = self.s_multi_lbl = QtWidgets.QLabel("MULTI port")
        sgrid.addWidget(multi_lbl, 3, 0)
        sgrid.addWidget(self.s_multi, 3, 1, 1, 1)
        sgrid.addWidget(self.s_open, 3, 2, 1, 2)
        sgrid.addWidget(self.s_note, 4, 0, 1, 4)
        sgrid.addWidget(self.s_status, 5, 0, 1, 4)
        for col in range(4):
            sgrid.setColumnStretch(col, 1)
        self.stack.addWidget(scope)

        self.apply_btn = QtWidgets.QPushButton("Apply && restart")
        self.apply_btn.setToolTip("Apply the changed settings: restarts only this source")
        self.apply_btn.setVisible(False)
        sl.addWidget(self.apply_btn)
        sl.addStretch(1)
        self.tabs.addTab(settings, "Settings")
        # ---- info tab
        self.info = QtWidgets.QPlainTextEdit()
        self.info.setReadOnly(True)
        self.info.setFont(mono_font(8))
        self.tabs.addTab(self.info, "Info")

        self._root.addWidget(self.scroll_body(body), 1)
        for w in (self.mode, self.volt, self.rate, self.u_port, self.u_baud, self.u_bits, self.u_parity, self.u_stop, self.u_enc,
                  self.u_eol, self.u_flush):
            if isinstance(w, QtWidgets.QComboBox):
                w.currentIndexChanged.connect(self._edited)
                if w.isEditable():
                    w.editTextChanged.connect(self._edited)
            else:
                w.valueChanged.connect(self._edited)
        for w in (self.u_rtscts, self.u_xon, self.u_ansi):
            w.toggled.connect(self._edited)
        self.apply_btn.clicked.connect(self._apply)
        self.m_func.currentIndexChanged.connect(self._meter_function_edited)
        self.m_range.currentIndexChanged.connect(self._meter_range_edited)
        self.m_speed.currentIndexChanged.connect(self._meter_speed_edited)
        for spin, btn, slot in ((self.p_volt, self.p_set_v, self._set_voltage), (self.p_cur, self.p_set_i, self._set_current)):
            spin.valueChanged.connect(self._psu_edited)
            spin.lineEdit().returnPressed.connect(slot)
            btn.clicked.connect(slot)
        self.p_out.clicked.connect(self._toggle_output)
        for spin, btn, slot in ((self.o_volt, self.o_set_v, self._set_otii_voltage), (self.o_cur, self.o_set_i, self._set_otii_current)):
            spin.valueChanged.connect(self._psu_edited)
            spin.lineEdit().returnPressed.connect(slot)
            btn.clicked.connect(slot)
        self.o_range.currentIndexChanged.connect(self._otii_range_edited)
        self.o_out.clicked.connect(self._toggle_output)
        self.c_spin.valueChanged.connect(self._psu_edited)
        self.c_spin.lineEdit().returnPressed.connect(self._set_chamber_setpoint)
        self.c_set.clicked.connect(self._set_chamber_setpoint)
        self.c_start.clicked.connect(self._start_chamber)
        self.c_stop.clicked.connect(self._stop_chamber)
        self.c_quit.clicked.connect(self._quit_chamber_error)
        self.s_run.clicked.connect(lambda: self._scope_command("run"))
        self.s_stop.clicked.connect(lambda: self._scope_command("stop"))
        self.s_single.clicked.connect(lambda: self._scope_command("single"))
        self.s_force.clicked.connect(lambda: self._scope_command("force"))
        self.s_autoset.clicked.connect(lambda: self._scope_command("autoset"))
        self.s_calibrate.clicked.connect(self._calibrate_scope)
        self.s_flash.clicked.connect(self._save_flash)
        self.s_open.clicked.connect(self._open_scope)
        self.s_multi.currentIndexChanged.connect(self._scope_multi_edited)
        self.down.currentIndexChanged.connect(self._down_changed)
        self.combo.currentIndexChanged.connect(self._combo_changed)
        ctx.sources_changed.connect(self._fill)
        ctx.focus_source_changed.connect(self._focus)
        self._fill()
        self.down.setCurrentIndex(max(0, self.down.findData(ctx.display_factor)))

    # --------------------------------------------------------------------- data
    def spec(self) -> Optional[SourceSpec]:
        return self.ctx.manager.specs.get(self.source_id) if self.source_id else None

    def _fill(self) -> None:
        specs = [s for s in self.ctx.manager.specs.values() if not s.is_vision]            # (a LuxProbe has its own card: no settings page here would fit it)
        self.combo.blockSignals(True)
        self.combo.clear()
        for s in specs:
            self.combo.addItem(s.name, s.id)
        i = self.combo.findData(self.source_id)
        if i < 0:
            fs = self.ctx.focus_source
            i = self.combo.findData(fs) if fs else 0
        self.combo.setCurrentIndex(max(0, i))
        self.combo.blockSignals(False)
        self.source_id = self.combo.currentData() if specs else None
        self.auto_title("Control", self.combo.currentText())
        self._load_settings()

    def on_sessions_changed(self) -> None:
        self._fill()

    def _combo_changed(self) -> None:
        self.source_id = self.combo.currentData()
        self.auto_title("Control", self.combo.currentText())
        self._load_settings()

    def fill_card_menu(self, menu: QtWidgets.QMenu) -> None:
        """The card's title-bar menu chooses which connected device this card controls."""
        sub = menu.addMenu("Device")
        if self.combo.count() == 0:
            sub.addAction("(no devices yet)").setEnabled(False)
        for i in range(self.combo.count()):
            act = sub.addAction(self.combo.itemText(i))
            act.setCheckable(True)
            act.setChecked(self.combo.itemData(i) == self.source_id)
            act.triggered.connect(lambda _=False, k=i: self.combo.setCurrentIndex(k))

    def _focus(self, sid: str) -> None:
        if self.pinned:
            return
        i = self.combo.findData(sid)
        if i >= 0 and sid != self.source_id:
            self.combo.setCurrentIndex(i)

    @staticmethod
    def _set_combo_text(combo: QtWidgets.QComboBox, text: str) -> None:
        i = combo.findText(text)
        if i >= 0:
            combo.setCurrentIndex(i)
        else:
            combo.setCurrentText(text)

    def _fill_ports(self, current: str) -> None:
        self.u_port.blockSignals(True)
        self.u_port.clear()
        seen = set()
        for p in serial_ports():
            if p["device"] not in seen:
                seen.add(p["device"])
                self.u_port.addItem(p["device"])
        if current and current not in seen:
            self.u_port.addItem(current)
        self.u_port.setCurrentText(current)
        self.u_port.blockSignals(False)

    def _load_settings(self) -> None:
        sp = self.spec()
        self._hold_until = self._out_hold_until = 0.0
        self._loading = True
        try:
            enabled = sp is not None
            for w in (self.b_start, self.b_stop, self.b_cfg):
                w.setEnabled(enabled)
            att = sp is not None and sp.kind == KIND_ATT
            self.btns_w.setVisible(not att)                      # (the attenuator card has its own settings / connect buttons)
            self.tabs.tabBar().setVisible(not att)               # ... and is the whole content: no Settings / Info tabs
            for w in (self.dot, self.state_lbl, self.port_lbl):  # (it names its state and address itself)
                w.setVisible(not att)
            if att:
                self.tabs.setCurrentIndex(0)
            sl = self.settings_lay                               # (items: page stack, Apply button, spacer) - the card takes all the height
            sl.setStretch(0, 1 if att else 0)
            sl.setStretch(sl.count() - 1, 0 if att else 1)
            if sp is None:
                return
            if sp.kind == KIND_PPK2:
                p = sp.ppk2()
                self.stack.setCurrentIndex(0)
                self.mode.setCurrentIndex(self.mode.findData(p.mode))
                self.volt.setValue(int(p.source_mv))
                self.rate.setValue(int(sp.nominal_rate_hz))
                self.rate.setEnabled(sp.simulated)
                self.rate.setToolTip("" if sp.simulated else "The PPK2 streams at a fixed 100 kSa/s; this is not configurable on the device.")
                self.port_lbl.setText("simulated" if sp.simulated else p.port)
            elif sp.kind == KIND_METER:
                self.stack.setCurrentIndex(2)
                self._load_meter(sp)
                self.port_lbl.setText("simulated" if sp.simulated else self._meter_address(sp))
            elif sp.kind == KIND_PSU:
                self.stack.setCurrentIndex(3)
                self._load_psu(sp)
                self.port_lbl.setText("simulated" if sp.simulated else f"{sp.psu().port} · {sp.psu().baudrate}")
            elif sp.kind == KIND_OTII:
                self.stack.setCurrentIndex(4)
                self._load_otii(sp)
                self.port_lbl.setText("simulated" if sp.simulated else connection_summary(sp.otii()))
            elif sp.kind == KIND_ATT:
                self.stack.setCurrentIndex(5)
                self._load_att(sp)
                self.port_lbl.setText("simulated" if sp.simulated else f"{sp.att().host}:{sp.att().http_port}")
            elif sp.kind == KIND_CHAMBER:
                self.stack.setCurrentIndex(6)
                self._load_chamber(sp)
                self.port_lbl.setText("simulated" if sp.simulated else f"{sp.chamber().port} · {sp.chamber().baudrate}")
            elif sp.kind == KIND_SCOPE:
                self.stack.setCurrentIndex(7)
                self._load_scope(sp)
                self.port_lbl.setText("simulated" if sp.simulated else sp.scope().label)
            else:
                u = sp.uart()
                self.stack.setCurrentIndex(1)
                self._fill_ports(u.port)
                self._set_combo_text(self.u_baud, str(u.baudrate))
                self.u_bits.setCurrentIndex(max(0, self.u_bits.findData(u.bytesize)))
                self.u_parity.setCurrentIndex(max(0, self.u_parity.findData(u.parity)))
                self.u_stop.setCurrentIndex(max(0, self.u_stop.findData(float(u.stopbits))))
                self._set_combo_text(self.u_enc, u.encoding)
                self.u_eol.setCurrentIndex(max(0, self.u_eol.findData(u.eol)))
                self.u_flush.setValue(int(u.partial_flush_ms))
                self.u_rtscts.setChecked(bool(u.rtscts))
                self.u_xon.setChecked(bool(u.xonxoff))
                self.u_ansi.setChecked(bool(u.strip_ansi))
                real = not sp.simulated
                if not real:
                    self.u_port.setCurrentText("simulated")
                for w in (self.u_port, self.u_baud, self.u_bits, self.u_parity, self.u_stop, self.u_rtscts, self.u_xon):
                    w.setEnabled(real)                                   # a simulated UART has no serial line to configure
                self.port_lbl.setText("simulated" if sp.simulated else f"{u.port} · {u.baudrate}")
            self.apply_btn.setVisible(False)
        finally:
            self._loading = False

    def _edited(self, *_a) -> None:
        if not self._loading:
            self.apply_btn.setVisible(True)

    # ------------------------------------------------------------------ bench instruments
    def _run_instrument(self, fn, on_ok=None, output: bool = False) -> None:
        """Run ``fn`` (a manager call that talks to the instrument) off the UI thread; a refusal is shown in the card."""
        attr = "_out_hold_until" if output else "_hold_until"
        setattr(self, attr, time.monotonic() + HOLD_S)

        def work(cancel, prog):
            try:
                fn()
            except VoltageControlError as exc:
                return f"{exc}" + (f" {exc.hint}" if getattr(exc, "hint", "") else "")
            return ""

        def done(err: str) -> None:
            self._c_busy = self._s_busy = False
            self._out_button().setEnabled(self._out_enabled())
            setattr(self, attr, time.monotonic() + 2.0)               # the next readings carry the new state
            if err:
                self._show_error(err)
                setattr(self, attr, 0.0)
                self._revert_after_error()
            elif on_ok is not None:
                on_ok()
            if err:
                self._chamber_buttons()
            self._scope_buttons()

        def failed(err: str) -> None:
            self._c_busy = self._s_busy = False
            self._out_button().setEnabled(self._out_enabled())
            self._show_error(err)
            setattr(self, attr, 0.0)
            self._revert_after_error()
            self._chamber_buttons()
            self._scope_buttons()

        run_task(work, on_done=done, on_fail=failed)

    def _show_error(self, text: str) -> None:
        self._message = (text, time.monotonic() + 10.0)
        self._paint_status("")

    def _paint_status(self, normal: str) -> None:
        text, until = self._message
        err = bool(text) and time.monotonic() < until
        shown = text if err else normal
        for lbl in (self.m_status, self.p_status, self.o_status):
            lbl.setText(shown)
            lbl.setToolTip(shown)
            lbl.setStyleSheet(f"color:{ERR};" if err else f"color:{TEXT_DIM};")
        for lbl in (self.c_status, self.s_status):
            lbl.setText(shown)
            lbl.setToolTip(shown)
            lbl.setStyleSheet(f"color:{ERR};" if err else f"color:{TEXT_DIM};")

    # ---- multimeter
    def _fill_functions(self, model: str) -> None:
        """The function list of a multimeter model (rebuilt only when it differs from what is shown)."""
        keys = list(DMM_FUNCTIONS if model == "dmm6500" else XDM_FUNCTIONS)
        if [self.m_func.itemData(i) for i in range(self.m_func.count())] == keys:
            return
        self.m_func.blockSignals(True)
        self.m_func.clear()
        for key in keys:
            self.m_func.addItem(METER_FUNCTION_LABELS.get(key, key), key)
        self.m_func.blockSignals(False)

    def _ranges(self, function: str) -> list:
        return meter_ranges(self._meter_model, function)

    @staticmethod
    def _meter_address(sp: SourceSpec) -> str:
        p = sp.meter()
        if p.connection == "tcp":
            return f"{p.host}:{p.tcp_port}"
        if p.connection == "visa":
            return p.visa_resource
        return f"{p.port} · {p.baudrate}"

    def _fill_ranges(self, function: str, current: str = "AUTO") -> None:
        ranges = self._ranges(function)
        self.m_range.blockSignals(True)
        self.m_range.clear()
        if ranges:
            self.m_range.addItem("Auto", "AUTO")
            for label, value in ranges:
                self.m_range.addItem(label, value)
            if current != "AUTO" and self.m_range.findData(current) < 0:
                self.m_range.addItem(current, current)               # a saved range the model's list does not have is kept
            self.m_range.setCurrentIndex(max(0, self.m_range.findData(current)))
        else:
            self.m_range.addItem("-", "AUTO")
        self.m_range.setEnabled(bool(ranges) and self._connected)
        self.m_range.setToolTip("" if ranges else "This function has no range setting.")
        self.m_range.blockSignals(False)

    def _set_meter(self, function: str, speed: str, range_: str = "AUTO") -> None:
        self._loading = True
        try:
            self.m_func.setCurrentIndex(max(0, self.m_func.findData(function)))
            self._fill_ranges(function, range_)
            self.m_speed.setCurrentIndex(max(0, self.m_speed.findData(speed)))
        finally:
            self._loading = False

    def _load_meter(self, sp: SourceSpec) -> None:
        p = sp.meter()
        self._connected = False
        self._meter_model = p.model if p.model in ("xdm1041", "dmm6500") else "xdm1041"
        self._fill_functions(self._meter_model)
        self._set_meter(p.function if self.m_func.findData(p.function) >= 0 else "VOLT:DC", p.speed, p.range)
        self._enable_instrument_widgets(False)
        self.m_readout.setText("--")

    def _revert_after_error(self) -> None:
        """After a refused command the page shows what the instrument (or, when not connected, the source) has."""
        sp = self.spec()
        if sp is None:
            return
        if sp.kind == KIND_CHAMBER:
            self._follow_chamber(self.ctx.manager.instrument_state(sp.id), force=True)
            return
        if sp.kind != KIND_METER:
            return
        st = self.ctx.manager.instrument_state(sp.id)
        p = sp.meter()
        fn = st.get("function", p.function)
        self._set_meter(fn if self.m_func.findData(fn) >= 0 else "VOLT:DC", st.get("speed", p.speed),
                        p.range if fn == p.function else "AUTO")

    def _meter_function_edited(self, *_a) -> None:
        if self._loading:
            return
        key = self.m_func.currentData()
        self._loading = True
        try:
            self._fill_ranges(key)
        finally:
            self._loading = False
        self._meter_command("set_function", key, "AUTO")

    def _meter_range_edited(self, *_a) -> None:
        if not self._loading:
            self._meter_command("set_function", self.m_func.currentData(), self.m_range.currentData() or "AUTO")

    def _meter_speed_edited(self, *_a) -> None:
        if not self._loading:
            self._meter_command("set_speed", self.m_speed.currentData())

    def _meter_command(self, name: str, *args) -> None:
        sid = self.source_id
        if sid:
            self._run_instrument(lambda: self.ctx.manager.instrument_command(sid, name, *args))

    def _enable_instrument_widgets(self, connected: bool) -> None:
        self._connected = connected
        tip = "" if connected else "Start the instrument to change this."
        has_range = bool(self._ranges(self.m_func.currentData()))
        for w, on in ((self.m_func, connected), (self.m_speed, connected), (self.m_range, connected and has_range),
                      (self.p_volt, connected), (self.p_cur, connected), (self.p_set_v, connected), (self.p_set_i, connected),
                      (self.p_out, connected and not self._no_switch)):
            w.setEnabled(on)
        self.att_card.set_connected(connected)
        for w, base in self._o_tips.items():
            w.setEnabled(connected)
            w.setToolTip(base if connected else f"{base}\n\nStart the source to change this.")
        for w, base in self._c_tips.items():
            w.setEnabled(connected)
            base = f"{base} Range {self._c_range}." if w is self.c_spin and self._c_range else base
            w.setToolTip(base if connected else f"{base}\n\nStart the instrument to change this.")
        for w, base in self._s_tips.items():
            w.setToolTip(base if connected else f"{base}\n\nStart the instrument to change this.")
        self._scope_buttons()
        self._chamber_buttons()
        for w in (self.m_func, self.m_speed):
            w.setToolTip(tip)
        if not connected:
            self._paint_output(None)

    # ---- power supply
    def _load_psu(self, sp: SourceSpec) -> None:
        """The voltage and current boxes take the limits of the supply's model."""
        p = sp.psu()
        vmax, amax = p.limits()
        model = PSU_MODELS.get(p.model, PSU_MODELS["spe6053"])["label"]
        self._psu_label = f"{model} (0-{vmax:g} V / 0-{amax:g} A)"
        self._loading = True
        try:
            self.p_volt.setRange(0.0, vmax)
            self.p_volt.setDecimals(PSU_VOLT_DECIMALS.get(p.model, 3))
            self.p_cur.setRange(0.0, amax)
            self.p_volt.setValue(0.0)
            self.p_cur.setValue(0.0)
        finally:
            self._loading = False
        self._no_switch = not p.output_switch()
        self.p_out.setToolTip(NO_SWITCH_TIP if self._no_switch else "Switch the output of the supply on or off")
        self.p_volt.setToolTip(f"Enter or Set sends the voltage to the supply ({self._psu_label})")
        self.p_cur.setToolTip(f"Enter or Set sends the current limit to the supply ({self._psu_label})")
        self._enable_instrument_widgets(False)
        for lbl in (self.p_v_lbl, self.p_i_lbl, self.p_p_lbl):
            lbl.setText("--")

    def _psu_edited(self, *_a) -> None:
        if not self._loading:
            self._hold_until = time.monotonic() + 4 * HOLD_S

    def _set_voltage(self) -> None:
        sid, v = self.source_id, self.p_volt.value()
        if sid:
            self._run_instrument(lambda: self.ctx.manager.instrument_command(sid, "set_voltage", v))

    def _set_current(self) -> None:
        sid, a = self.source_id, self.p_cur.value()
        if sid:
            self._run_instrument(lambda: self.ctx.manager.instrument_command(sid, "set_current", a))

    def _out_button(self) -> QtWidgets.QPushButton:
        sp = self.spec()
        return self.o_out if sp is not None and sp.kind == KIND_OTII else self.p_out

    def _out_enabled(self) -> bool:
        """Whether the output button may be pressed: connected, and the supply has an output switch."""
        return self._connected and not (self._no_switch and self._out_button() is self.p_out)

    def _toggle_output(self) -> None:
        sp = self.spec()
        if sp is None or self._out_button() is self.p_out and self._no_switch:
            return
        st = self.ctx.manager.instrument_state(sp.id)
        target = not bool(st.get("output"))
        if target and sp.id not in _OUTPUT_CONFIRMED:
            if sp.kind == KIND_OTII:
                v, a = st.get("voltage", math.nan), st.get("max_current", math.nan)
                v = v if v == v else self.o_volt.value()
                a = a if a == a else self.o_cur.value()
                text = (f"Switch on the output of {sp.name} at {v:.3f} V (limit {a:.3f} A)? Whatever is connected to its output "
                        f"will be powered.")
            else:
                v, a = st.get("vset", math.nan), st.get("iset", math.nan)
                v = v if v == v else self.p_volt.value()
                a = a if a == a else self.p_cur.value()
                text = (f"Switch on the output of {sp.name} ({self._psu_label}) at {v:.3f} V / {a:.3f} A limit?\n\nWhatever is "
                        f"connected to its terminals will be powered.")
            r = QtWidgets.QMessageBox.question(self, "Switch on the output", text)
            if r != QtWidgets.QMessageBox.StandardButton.Yes:
                return
            _OUTPUT_CONFIRMED.add(sp.id)
        sid = sp.id
        self._out_button().setEnabled(False)                             # (until the instrument has answered)
        self._run_instrument(lambda: self.ctx.manager.set_dut_power(sid, target), on_ok=lambda: self._paint_output(target), output=True)

    def _paint_output(self, on: Optional[bool]) -> None:
        btn = self._out_button()
        if btn is self.p_out and self._no_switch:
            on = None
        text = ("Output: always on" if btn is self.p_out and self._no_switch else
                "Output: --" if on is None else "Output: ON" if on else "Output: OFF")
        if btn.text() == text:
            return
        btn.setText(text)
        if on is None:
            btn.setStyleSheet("")
        elif on:
            btn.setStyleSheet(f"QPushButton{{background:{GREEN}; color:#06210f; font-weight:700; border:1px solid {GREEN};}}")
        else:
            btn.setStyleSheet(f"QPushButton{{color:{ERR}; font-weight:700; border:1px solid {ERR};}}")

    # ---- Otii Arc
    def _load_otii(self, sp: SourceSpec) -> None:
        p = sp.otii()
        self._loading = True
        try:
            self.o_volt.setValue(float(p.main_voltage_v))
            self.o_cur.setValue(float(p.max_current_a))
            self.o_range.setCurrentIndex(max(0, self.o_range.findData(p.range_mode)))
        finally:
            self._loading = False
        self._enable_instrument_widgets(False)
        self.o_cur_lbl.setText("--")

    def _set_otii_voltage(self) -> None:
        sid, mv = self.source_id, int(round(self.o_volt.value() * 1000))
        if sid:
            self._run_instrument(lambda: self.ctx.manager.set_source_voltage(sid, mv))

    def _set_otii_current(self) -> None:
        sid, a = self.source_id, self.o_cur.value()
        if sid:
            self._run_instrument(lambda: self.ctx.manager.instrument_command(sid, "set_max_current", a))

    def _otii_range_edited(self, *_a) -> None:
        sid, mode = self.source_id, self.o_range.currentData()
        if sid and not self._loading:
            self._run_instrument(lambda: self.ctx.manager.instrument_command(sid, "set_range", mode))

    def _refresh_otii(self, sp: SourceSpec, connected: bool, st: dict) -> None:
        """The live current, the output button and the setpoints (the Arc's own state, unless the user is editing)."""
        stream = self.ctx.live.streams.get(sp.id)
        res = None
        if connected and stream is not None:
            span = stream.time_range()
            res = stream.stats(span[1] - OTII_CURRENT_WINDOW_NS, span[1]) if span else None
        self.o_cur_lbl.setText("--" if res is None or res.n_valid == 0 else format_quantity(res.mean_ua, "uA", 3))
        now = time.monotonic()
        if now >= self._out_hold_until:
            out = st.get("output")
            self._paint_output(bool(out) if out is not None else None)
        if now >= self._hold_until:
            for spin, key in ((self.o_volt, "voltage"), (self.o_cur, "max_current")):
                val = st.get(key)
                if val is not None and val == val and not spin.hasFocus() and abs(spin.value() - val) > 5e-4:
                    self._loading = True
                    try:
                        spin.setValue(float(val))
                    finally:
                        self._loading = False
            mode = st.get("range")
            if mode in dict(OTII_RANGES).values() and mode != self.o_range.currentData() and not self.o_range.view().isVisible():
                self._loading = True
                try:
                    self.o_range.setCurrentIndex(self.o_range.findData(mode))
                finally:
                    self._loading = False
        known = connected and st.get("voltage") is not None and st.get("max_current") is not None
        if known:
            range_txt = "high range only" if st.get("range") == "high" else "automatic range"
            self._paint_status(f"Output {'ON' if st.get('output') else 'OFF'} · set {st['voltage']:.3f} V / "
                               f"{st['max_current']:.3f} A limit · {range_txt}")
        else:
            self._paint_status("")

    # ---- climate chamber
    def _load_chamber(self, sp: SourceSpec) -> None:
        """The setpoint box takes the limits of the chamber; nothing is sent to it."""
        lo, hi = sp.chamber().limits()
        self._c_range = f"{lo:g} to {hi:g} °C"
        self._c_running = None
        self._c_busy = False
        self._loading = True
        try:
            self.c_spin.setRange(lo, hi)
            self.c_spin.setValue(min(max(25.0, lo), hi))
        finally:
            self._loading = False
        self._enable_instrument_widgets(False)
        self.c_readout.setText("--")
        self.c_set_lbl.setText("")
        self.c_state.setText("")
        self.c_err.setVisible(False)
        self.c_quit.setVisible(False)

    def _chamber_buttons(self) -> None:
        """Start is offered while the chamber is not running, Stop whenever connected; all wait for a command in flight."""
        on = self._connected and not self._c_busy
        self.c_start.setEnabled(on and self._c_running is not True)
        self.c_stop.setEnabled(on)
        self.c_set.setEnabled(on)
        self.c_quit.setEnabled(on)

    def _set_chamber_setpoint(self) -> None:
        sid, c = self.source_id, round(self.c_spin.value(), 1)
        if not sid or not self._connected or self._c_busy:
            return
        got: list = []

        def done() -> None:
            self._chamber_buttons()
            if got:
                self._put(self.c_spin, got[0])

        self._c_busy = True
        self._chamber_buttons()
        self._run_instrument(lambda: got.append(self.ctx.manager.set_chamber_setpoint(sid, c)), on_ok=done)

    def _start_chamber(self) -> None:
        sp = self.spec()
        if sp is None or not self._connected or self._c_busy:
            return
        if sp.id not in _OUTPUT_CONFIRMED:
            c = self.ctx.manager.instrument_state(sp.id).get("setpoint", math.nan)
            c = c if c == c else self.c_spin.value()
            text = (f"Start the climate chamber {sp.name}? It will heat or cool to {c:.1f} °C. Check the specimen and the "
                    f"chamber's own protection settings.")
            if QtWidgets.QMessageBox.question(self, "Start the chamber", text) != QtWidgets.QMessageBox.StandardButton.Yes:
                return
            _OUTPUT_CONFIRMED.add(sp.id)
        self._chamber_run(sp.id, True)

    def _stop_chamber(self) -> None:
        if self.source_id and self._connected and not self._c_busy:
            self._chamber_run(self.source_id, False)

    def _chamber_run(self, sid: str, run: bool) -> None:
        self._c_busy = True
        self._chamber_buttons()
        self._run_instrument(lambda: self.ctx.manager.set_chamber(sid, run=run), on_ok=self._chamber_buttons, output=True)

    def _quit_chamber_error(self) -> None:
        sp = self.spec()
        if sp is None or not self._connected or self._c_busy:
            return
        text = str(self.ctx.manager.instrument_state(sp.id).get("error_text", "")).strip() or "an error"
        r = QtWidgets.QMessageBox.question(
            self, "Quit the chamber error",
            f"{sp.name} reports: {text}\n\nQuit this error? Check its cause first.")
        if r != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        sid = sp.id
        got: list = []

        def done() -> None:
            self._chamber_buttons()
            if got and str(got[0]).strip() not in ("", "0"):
                self._show_error(f"The chamber still reports an error ({str(got[0]).strip()} active).")

        self._c_busy = True
        self._chamber_buttons()
        self._run_instrument(lambda: got.append(self.ctx.manager.instrument_command(sid, "quit_error")), on_ok=done)

    def _follow_chamber(self, st: dict, force: bool = False) -> None:
        """The setpoint box shows the chamber's own setpoint, unless the user is editing it."""
        val = st.get("setpoint", math.nan)
        if val == val and (force or time.monotonic() >= self._hold_until) and not self.c_spin.hasFocus() \
                and abs(self.c_spin.value() - val) > 0.05:
            self._put(self.c_spin, float(val))

    def _refresh_chamber(self, sp: SourceSpec, connected: bool, st: dict) -> None:
        """Actual temperature, setpoint, run state and alarm of the chamber."""
        series = self.ctx.live.series.get(sp.id)
        latest = series.latest() if series is not None and connected else None
        actual = st.get("actual", math.nan) if connected else math.nan
        if actual != actual and latest is not None:
            actual = float(latest[1][0])
        setpoint = st.get("setpoint", math.nan) if connected else math.nan
        self.c_readout.setText(fmt_value(actual, "°C", 4) if actual == actual else "--")
        self.c_set_lbl.setText(f"setpoint {setpoint:.1f} °C" if setpoint == setpoint else "")
        running, error = st.get("running"), bool(st.get("error")) and connected
        self._c_running = bool(running) if running is not None else None
        if not connected or running is None:
            self.c_state.setText("")
        elif error:
            self.c_state.setText("ALARM")
            self.c_state.setStyleSheet(f"color:{ERR}; font-weight:700;")
        else:
            self.c_state.setText("running" if running else "stopped")
            self.c_state.setStyleSheet(f"color:{GREEN}; font-weight:700;" if running else f"color:{TEXT_DIM}; font-weight:700;")
        text = str(st.get("error_text", "")).strip() if error else ""
        self.c_err.setVisible(error)
        self.c_quit.setVisible(error)
        self.c_err.setText(text or "error")
        self.c_err.setToolTip(text)
        if connected:
            self._follow_chamber(st)
        self._chamber_buttons()
        self._paint_status(f"Range {self._c_range}" if connected else "")

    # ---- oscilloscope
    def _load_scope(self, sp: SourceSpec) -> None:
        """The page of a scope that is not connected: nothing is sent to it; the model's safety note is shown."""
        self._s_busy = False
        p = sp.scope()
        self._enable_instrument_widgets(False)
        self.s_open.setEnabled(True)
        self._paint_scope_pill(None)
        self.s_live.setText("")
        self._loading = True
        try:
            self._scope_hw(p.acquisition().hw)                      # (the modes of this scope first)
            self.s_multi.setCurrentIndex(max(0, self.s_multi.findData(p.acquisition().multi)))
        finally:
            self._loading = False
        isolated = "isolated inputs, " if SCOPE_MODELS.get(p.model, {}).get("isolated") else ""
        self.s_note.setText(f"{p.label}: {isolated}highest input voltage {p.max_input_v:g} V with a x1 probe.")
        self._scope_hw(p.acquisition().hw)

    def _scope_hw(self, hw) -> None:
        """Show what this scope hardware has: a Hantek 6022 has no MULTI port, and zeroes its inputs instead of running a calibration."""
        hantek = hw.key == "hantek6022"
        keys = list(hw.multi_modes)
        if [self.s_multi.itemData(i) for i in range(self.s_multi.count())] != keys:      # a MULTI port, or the USBscope50's COMP output
            self.s_multi.blockSignals(True)
            self.s_multi.clear()
            for key in keys:
                self.s_multi.addItem(SCOPE_MULTI_LABELS.get(key, key), key)
            self.s_multi.blockSignals(False)
        self.s_multi_lbl.setText("Reference output" if "comp_on" in keys else "MULTI port")
        self.s_multi.setVisible(hw.has_multi)
        self.s_multi_lbl.setVisible(hw.has_multi)
        self.s_calibrate.setVisible(hw.has_calibrate)
        self.s_flash.setVisible(hw.has_flash)
        self.s_calibrate.setText("Measure zero…" if hantek else "Calibrate…")
        self.s_flash.setText("Save EEPROM backup…" if hantek else "Save flash backup…")
        self._s_tips[self.s_calibrate] = ("Short the inputs or disconnect the probes first. Measures the zero offset of both inputs at every gain "
                                          "(about a second each); the result is kept while the scope is connected" if hantek else
                                          "Disconnect the probes first. Runs the scope's own zero and amplitude calibration, which takes a while")
        self._s_tips[self.s_flash] = ("Read the scope's EEPROM and save it to a file (read only: nothing is ever written to it)" if hantek else
                                      "Read the scope's flash memory and save it to a file (read only: nothing is ever written back to the scope)")
        for w in (self.s_calibrate, self.s_flash):
            base = self._s_tips[w]
            w.setToolTip(base if self._connected else f"{base}\n\nStart the instrument to change this.")

    def _scope_buttons(self) -> None:
        """Every command button waits for the command in flight; the commands need a connected scope."""
        sp = self.spec()
        if sp is None or sp.kind != KIND_SCOPE:
            return
        on = self._connected and not self._s_busy and not self._s_remote_busy
        for w in self._s_tips:
            w.setEnabled(on and (w is not self.s_multi or sp.scope().acquisition().hw.has_multi))
        self.s_open.setEnabled(True)

    def _paint_scope_pill(self, status: Optional[str]) -> None:
        text, col = SCOPE_STATUS.get(status or "", ("--", TEXT_DIM))
        self.s_pill.setText(text)
        self.s_pill.setStyleSheet(f"color:{col}; border:1px solid {col}; border-radius:8px; padding:1px 8px; font-weight:700;")

    def _scope_command(self, name: str, *args, on_ok=None) -> None:
        """Run a scope command off the UI thread; a refusal shows its message and hint in the status line."""
        sid = self.source_id
        if not sid or not self._connected or self._s_busy:
            return
        got: list = []
        self._s_busy = True
        self._scope_buttons()
        self._run_instrument(lambda: got.append(self.ctx.manager.scope_command(sid, name, *args)),
                             on_ok=(lambda: on_ok(got[0] if got else None)) if on_ok is not None else None)

    def _calibrate_scope(self) -> None:
        sp = self.spec()
        if sp is None or not self._connected or self._s_busy:
            return
        if sp.scope().acquisition().hw.key == "hantek6022":
            r = QtWidgets.QMessageBox.question(
                self, "Measure the zero offset",
                f"Short both inputs (or disconnect the probes) first.\n\nMeasure the zero offset of {sp.name} now? It takes the mean of "
                f"a few thousand samples at every gain; the acquisition is paused meanwhile.")
        else:
            r = QtWidgets.QMessageBox.question(
                self, "Calibrate the oscilloscope",
                f"Disconnect the probes before calibrating.\n\nCalibrate {sp.name} now? The scope runs its own zero and amplitude "
                f"calibration, which can take a while; the acquisition is paused meanwhile.")
        if r == QtWidgets.QMessageBox.StandardButton.Yes:
            self._scope_command("calibrate", on_ok=lambda _r: self._scope_note("Calibration finished"))

    def _save_flash(self) -> None:
        """Read the scope's flash and write it to a file the user picks; the flash is only ever read."""
        sp = self.spec()
        if sp is None or not self._connected or self._s_busy:
            return
        what = "EEPROM" if sp.scope().acquisition().hw.key == "hantek6022" else "flash"
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, f"Save {what} backup", f"{sp.name}-{what}.bin", "Binary (*.bin);;All files (*)")
        if not path:
            return
        sid = sp.id
        got: list = []
        self._s_busy = True
        self._scope_buttons()

        def read() -> None:
            data = self.ctx.manager.scope_command(sid, "read_flash")
            Path(path).write_bytes(bytes(data))
            got.append(len(data))

        self._run_instrument(read, on_ok=lambda: self._scope_note(f"{what.capitalize()} backup saved: {Path(path).name} ({got[0]:,} bytes)" if got else ""))

    def _scope_note(self, text: str) -> None:
        self._s_note = (text, time.monotonic() + 15.0)

    def _scope_multi_edited(self, *_a) -> None:
        if not self._loading and self.source_id and self._connected:
            self._scope_command("set_multi", self.s_multi.currentData())

    def _open_scope(self) -> None:
        opener = getattr(getattr(self.window(), "sidebar", None), "open_scope", None)
        if self.source_id and opener is not None:
            opener(self.source_id)
        else:
            self.ctx.status_message.emit("The Oscilloscope tab can be opened from the main window's device card")

    def _refresh_scope(self, sp: SourceSpec, connected: bool) -> None:
        """Status pill, frame rate, sample rate, run state and the MULTI mode of the connected scope."""
        st = self.ctx.manager.scope_state(sp.id) if connected else {}
        status = st.get("status") if connected else None
        self._paint_scope_pill(status)
        run = st.get("run")
        parts = []
        if connected and st:
            if st.get("fps"):
                parts.append(f"{float(st['fps']):.1f} fps")
            if st.get("sample_rate"):
                parts.append(fmt_value(float(st["sample_rate"]), "Sa/s", 3))
            if st.get("roll"):
                parts.append("roll mode")
        self.s_live.setText(" · ".join(parts))
        for b, state in ((self.s_run, "run"), (self.s_stop, "stop"), (self.s_single, "single")):
            on = connected and run == state
            b.setStyleSheet(f"QPushButton{{border:1px solid {GREEN if state == 'run' else ORANGE if state == 'single' else ERR}; font-weight:700;}}"
                            if on else "")
        busy = bool(st.get("busy")) if connected else False
        if busy != self._s_remote_busy:
            self._s_remote_busy = busy                           # a calibration runs (started here or in the Oscilloscope card)
            self._scope_buttons()
        mode = (st.get("settings") or {}).get("multi") if connected else None
        if mode in SCOPE_MULTI_MODES and mode != self.s_multi.currentData() and not self.s_multi.view().isVisible():
            self._loading = True
            try:
                self.s_multi.setCurrentIndex(self.s_multi.findData(mode))
            finally:
                self._loading = False
        text, until = self._s_note
        normal = "Calibrating…" if busy else text if text and time.monotonic() < until else ""
        self._paint_status(normal)

    def _put(self, spin: QtWidgets.QDoubleSpinBox, value: float) -> None:
        self._loading = True
        try:
            spin.setValue(float(value))
        finally:
            self._loading = False

    # ---- RF attenuator (the card does the work; see panels/attenuator.py)
    def _load_att(self, sp: SourceSpec) -> None:
        self.att_card.set_source(sp)
        self._enable_instrument_widgets(False)

    def _refresh_instrument(self, sp: SourceSpec) -> None:
        """Readouts, enabled state and the instrument's own settings (changed on its front panel or by a program)."""
        h = self.ctx.manager.snapshot().get(sp.id)
        connected = h is not None and h.state.value in (("running", "stalled") if sp.kind == KIND_SCOPE else ("running",))
        if connected != self._connected:
            self._enable_instrument_widgets(connected)
        if sp.kind == KIND_SCOPE:
            self._refresh_scope(sp, connected)
            return
        st = self.ctx.manager.instrument_state(sp.id) if connected else {}
        if sp.kind == KIND_OTII:
            self._refresh_otii(sp, connected, st)
            return
        if sp.kind == KIND_ATT:
            self.att_card.refresh(connected, st, h)
            return
        if sp.kind == KIND_CHAMBER:
            self._refresh_chamber(sp, connected, st)
            return
        series = self.ctx.live.series.get(sp.id)
        latest = series.latest() if series is not None and connected else None
        now = time.monotonic()
        free, out_free = now >= self._hold_until, now >= self._out_hold_until
        if sp.kind == KIND_METER:
            if latest is not None:
                value, unit = float(latest[1][0]), series.channels_at(latest[0])[0].unit
                self.m_readout.setText(fmt_value(value, unit))
                self.m_readout.setStyleSheet(READOUT_STYLE + (f" color: {ORANGE};" if value != value else ""))
            else:
                self.m_readout.setText("--")
                self.m_readout.setStyleSheet(READOUT_STYLE)
            fn = st.get("function")
            if free and self.m_func.findData(fn) >= 0 and not self.m_func.view().isVisible() and not self.m_speed.view().isVisible():
                if fn != self.m_func.currentData():
                    self._set_meter(fn, st.get("speed", self.m_speed.currentData()))
                elif st.get("speed") in XDM_SPEEDS and st["speed"] != self.m_speed.currentData():
                    self._set_meter(fn, st["speed"], self.m_range.currentData() or "AUTO")
            self._paint_status("")
            return
        vals = latest[1] if latest is not None else None
        for lbl, i, unit in ((self.p_v_lbl, 0, "V"), (self.p_i_lbl, 1, "A"), (self.p_p_lbl, 2, "W")):
            lbl.setText(fmt_value(float(vals[i]), unit) if vals is not None and len(vals) > i else "--")
        out = st.get("output")
        if out_free:
            self._paint_output(bool(out) if out is not None else None)
        if free:
            for spin, key in ((self.p_volt, "vset"), (self.p_cur, "iset")):
                val = st.get(key)
                if val is not None and val == val and not spin.hasFocus() and abs(spin.value() - val) > 5e-4:
                    self._loading = True
                    try:
                        spin.setValue(float(val))
                    finally:
                        self._loading = False
        vs, amps = st.get("vset", math.nan), st.get("iset", math.nan)
        known = connected and vs == vs and amps == amps
        shown = "" if self._no_switch else f"Output {'ON' if out else 'OFF'} · "
        self._paint_status(f"{shown}set {vs:.3f} V / {amps:.3f} A limit" if known else "")

    def _apply(self) -> None:
        sp = self.spec()
        if sp is None:
            return
        new = SourceSpec.from_dict(sp.to_dict())
        if sp.kind == KIND_PPK2:
            p = new.ppk2()
            p.mode = self.mode.currentData()
            p.source_mv = self.volt.value()
            new.params = p.to_dict()
            if sp.simulated:
                s = new.sim_params()
                s.rate_hz = float(self.rate.value())
                new.sim = s.to_dict()
        else:
            u = new.uart()
            if not sp.simulated:
                u.port = self.u_port.currentText().strip().split()[0] if self.u_port.currentText().strip() else u.port
                try:
                    u.baudrate = max(1, int(self.u_baud.currentText().strip()))
                except ValueError:
                    QtWidgets.QMessageBox.warning(self, "Baud rate", "The baud rate must be a whole number.")
                    return
                u.bytesize = int(self.u_bits.currentData())
                u.parity = self.u_parity.currentData()
                u.stopbits = float(self.u_stop.currentData())
                u.rtscts, u.xonxoff = self.u_rtscts.isChecked(), self.u_xon.isChecked()
            u.encoding = self.u_enc.currentText().strip() or "utf-8"
            u.eol = self.u_eol.currentData()
            u.partial_flush_ms = int(self.u_flush.value())
            u.strip_ansi = self.u_ansi.isChecked()
            new.params = u.to_dict()
        self.apply_btn.setEnabled(False)

        def work(cancel, prog):
            self.ctx.manager.update_spec(new)

        def done(_):
            self.apply_btn.setEnabled(True)
            self.apply_btn.setVisible(False)
            self.ctx.sources_changed.emit()
            self.ctx.save_settings()

        run_task(work, on_done=done, on_fail=lambda e: (self.apply_btn.setEnabled(True),
                                                        QtWidgets.QMessageBox.warning(self, "Apply failed", e)))

    def _down_changed(self) -> None:
        self.ctx.set_display_factor(float(self.down.currentData()))

    # ------------------------------------------------------------------ actions
    def _start(self) -> None:
        if self.source_id:
            self.ctx.manager.connect(self.source_id)

    def _stop(self) -> None:
        sid = self.source_id
        if sid:
            self.b_stop.setEnabled(False)
            run_task(lambda c, p: self.ctx.manager.disconnect(sid))

    def _config(self) -> None:
        sp = self.spec()
        if sp is None:
            return
        try:
            new = edit_source_dialog(self, SourceSpec.from_dict(sp.to_dict()))
        except Exception as exc:                          # a dialog that cannot edit this kind must not take the card down
            self.ctx.status_message.emit(f"Cannot edit {sp.name}: {type(exc).__name__}: {exc}")
            return
        if new is not None:
            self.ctx.manager.update_spec(new)
            self.ctx.sources_changed.emit()
            self.ctx.save_settings()

    # ------------------------------------------------------------------ refresh
    def refresh(self) -> None:
        self._tick += 1
        if not self.isVisible():
            return
        sp = self.spec()
        if sp is not None and (sp.is_instrument or sp.kind in (KIND_OTII, KIND_SCOPE)) and self._tick % 3 == 0:
            self._refresh_instrument(sp)
        if self._tick % 10 or sp is None:
            return
        h = self.ctx.manager.snapshot().get(sp.id)
        if h is None:
            return
        power = sp.kind in POWER_KINDS
        col = STATE_COLORS.get(h.state.value, TEXT_DIM)
        self.dot.set_color(col)
        per_s = "frames/s" if sp.kind == KIND_SCOPE else "readings/s" if sp.is_instrument else "lines/s"
        rate = (f"{h.rate_hz / 1000:.1f} kSa/s" if power else f"{h.rate_hz:.1f} {per_s}") if h.rate_hz else ""
        self.state_lbl.setText(f"{h.state.value}" + (f" · {rate}" if rate else "") + (f" · {h.reconnects} reconnect(s)" if h.reconnects else ""))
        active = self.ctx.manager.is_active(sp.id)
        self.b_start.setEnabled(not active)
        self.b_stop.setEnabled(active)
        if sp.kind == KIND_OTII:
            lines = [f"state        {h.state.value}", f"kind         otii arc{' (simulated)' if sp.simulated else ''}",
                     f"connection   {'simulated' if sp.simulated else connection_summary(sp.otii())}",
                     f"samples      {h.samples_total:,}",
                     f"rate         {h.rate_hz:,.1f} (nominal {h.nominal_rate_hz:,.0f})"]
        elif sp.kind == KIND_PPK2:
            lines = [f"state        {h.state.value}", f"kind         ppk2{' (simulated)' if sp.simulated else ''}",
                     f"samples      {h.samples_total:,}",
                     f"rate         {h.rate_hz:,.1f} (nominal {h.nominal_rate_hz:,.0f})",
                     f"dropped      exact {h.dropped_exact:,} / estimated {h.dropped_estimated:,}",
                     f"queue        {h.queue_fill:.0%}"]
        elif sp.kind == KIND_SCOPE:
            st = self.ctx.manager.scope_state(sp.id)
            lines = [f"state        {h.state.value}", f"kind         oscilloscope{' (simulated)' if sp.simulated else ''}",
                     f"run state    {st.get('run', 'stop')}", f"frames       {int(st.get('frames', 0)):,}",
                     f"rate         {h.rate_hz:,.1f} frames/s",
                     f"max input    {sp.scope().max_input_v:g} V with a x1 probe"]
        elif sp.is_instrument:
            kind = {KIND_METER: "multimeter", KIND_PSU: "power supply", KIND_ATT: "attenuator",
                                                       KIND_CHAMBER: "climate chamber"}.get(sp.kind, sp.kind)
            lines = [f"state        {h.state.value}", f"kind         {kind}{' (simulated)' if sp.simulated else ''}",
                     f"readings     {h.samples_total:,}", f"rate         {h.rate_hz:,.1f} readings/s"]
        else:
            lines = [f"state        {h.state.value}", f"kind         uart{' (simulated)' if sp.simulated else ''}",
                     f"lines        {h.lines_total:,}", f"bytes        {h.bytes_total:,}",
                     f"line rate    {h.rate_hz:,.1f} lines/s"]
        lines += [f"reconnects   {h.reconnects}", f"errors       {h.error_count}"]
        for k, v in h.notes.items():
            if v != "":
                lines.append(f"{k:<12} {v}")
        if h.last_error:
            lines.append(f"last error   {h.last_error}")
        txt = "\n".join(lines)
        if self.info.toPlainText() != txt:
            self.info.setPlainText(txt)

    def to_config(self) -> Dict:
        cfg = super().to_config()
        cfg["source"] = self.source_id
        cfg["pinned"] = self.pinned
        return cfg

    def apply_config(self, cfg: Dict) -> None:
        super().apply_config(cfg)
        sid = cfg.get("source")
        if sid and self.combo.findData(sid) >= 0:
            self.combo.setCurrentIndex(self.combo.findData(sid))
        self.pinned = bool(cfg.get("pinned", False))
        self.auto_title("Control", self.combo.currentText())

    def cleanup(self) -> None:
        super().cleanup()
        for sig, slot in ((self.ctx.sources_changed, self._fill), (self.ctx.focus_source_changed, self._focus)):
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
