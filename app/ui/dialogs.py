"""Configuration dialogs for sources, rules, sync groups and event import."""
from __future__ import annotations

import dataclasses
import importlib
import re
from pathlib import Path
from typing import List, Optional

from PyQt6 import QtCore, QtGui, QtWidgets

from ..analysis.external import import_events_csv
from ..analysis.rules import PatternRule
from ..devices.instruments import XDM_FUNCTIONS, XDM_SPEEDS, meter_ranges
from ..devices.otii import OTII_MAX_A, OTII_MAX_V, OTII_MIN_V
from ..devices.otii_direct import (CONNECTION_APP, CONNECTION_ARC, CONNECTION_AUTO, CONNECTION_CORE, CONNECTION_LABELS,
                                   CONNECTIONS, arc_ports)
from ..devices import hantek6022, owon_native, tek_dpo4000
from ..devices.assets import default_firmware
from ..devices.luxprobe import probe_config
from ..devices.scope import DRIVER_HINT, FIRMWARE_HINT, INSTALL_HINT
from ..devices.specs import (AWG_MODELS, INSTRUMENT_KINDS, KIND_ATT, KIND_AWG, KIND_CHAMBER, KIND_LUXPROBE, KIND_METER, KIND_OTII, KIND_PPK2, KIND_SCOPE, LUXPROBE_BACKENDS,
                             METER_MODELS, PSU_MODELS, SCOPE_MODELS, ATT_MODELS, AttParams, ChamberParams, LuxProbeParams, MeterParams, OtiiParams,
                             AwgParams, Ppk2Params, PsuParams, SourceSpec, UartParams)
from ..devices.transports import detect_ppk2, serial_ports
from .sync import SyncGroup
from .theme import ERR

Qt = QtCore.Qt
METER_FUNCTION_LABELS = {"VOLT:DC": "DC voltage", "VOLT:AC": "AC voltage", "CURR:DC": "DC current", "CURR:AC": "AC current",
                         "RES": "Resistance", "FRES": "4-wire resistance", "FREQ": "Frequency", "PER": "Period",
                         "CAP": "Capacitance", "TEMP": "Temperature", "DIOD": "Diode", "CONT": "Continuity"}
BAUDS = [1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600, 1000000, 2000000, 3000000]


class ColorButton(QtWidgets.QPushButton):
    """A colour swatch that opens a small popup of swatches (Qt's colour dialog does not fit the theme)."""

    def __init__(self, color: str) -> None:
        super().__init__()
        self.color = color
        self._popup = None
        self.clicked.connect(self._pick)
        self._paint()

    def _paint(self) -> None:
        self.setStyleSheet(f"background: {self.color}; border: 1px solid #555; min-width: 38px; max-width: 38px;")
        self.setToolTip(self.color)

    def _pick(self) -> None:
        from .colorpick import ColorPopup
        self._popup = ColorPopup(self.color, self)
        self._popup.chosen.connect(self._chosen)
        self._popup.show_below(self)

    def _chosen(self, color: str) -> None:
        self.color = color
        self._paint()


def _port_value(combo: QtWidgets.QComboBox) -> str:
    """The device name from a port combo: the selected entry's data, or the first word typed."""
    idx = combo.currentIndex()
    if idx >= 0 and combo.currentText() == combo.itemText(idx):
        return combo.itemData(idx) or combo.currentText().split()[0]
    t = combo.currentText().strip()
    return t.split()[0] if t else ""


def _spin(lo, hi, val, step=1, decimals=0, suffix="") -> QtWidgets.QAbstractSpinBox:
    if decimals:
        s = QtWidgets.QDoubleSpinBox()
        s.setDecimals(decimals)
    else:
        s = QtWidgets.QSpinBox()
    s.setRange(lo, hi)
    s.setValue(val)
    s.setSingleStep(step)
    if suffix:
        s.setSuffix(suffix)
    return s


class _BaseDialog(QtWidgets.QDialog):
    @staticmethod
    def announce_ports(combo: QtWidgets.QComboBox) -> None:
        """After Detect: say how many ports were found; with nothing chosen yet, open the list so they can be seen."""
        n = combo.count()
        combo.lineEdit().setPlaceholderText(f"{n} serial port{'s' if n != 1 else ''} found - choose one" if n
                                            else "No serial ports found - plug in the device and press Detect")
        if n and not combo.currentText().strip():
            combo.showPopup()

    def tip(self, widget: QtWidgets.QWidget, text: str) -> None:
        """Explanations live in tooltips (on the field and its label), not in text blocks that crowd the dialog."""
        widget.setToolTip(text)
        label = self.form.labelForField(widget)
        if label is None and widget.parentWidget() is not None:
            label = self.form.labelForField(widget.parentWidget())
        if label is not None:
            label.setToolTip(text)

    def __init__(self, parent, title: str) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(430)
        self.form = QtWidgets.QFormLayout()
        self.form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        lay = QtWidgets.QVBoxLayout(self)
        lay.addLayout(self.form)
        self.buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Ok
                                                  | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        lay.addWidget(self.buttons)

    def name_row(self, name: str, color: str):
        self.name_edit = QtWidgets.QLineEdit(name)
        self.color_btn = ColorButton(color)
        row = QtWidgets.QHBoxLayout()
        row.addWidget(self.name_edit, 1)
        row.addWidget(self.color_btn)
        self.form.addRow("Name / colour", row)


class Ppk2Dialog(_BaseDialog):
    def __init__(self, parent, spec: SourceSpec) -> None:
        super().__init__(parent, "PPK2 settings")
        p = spec.ppk2()
        self.spec = spec
        self.name_row(spec.name, spec.color)
        self.port = QtWidgets.QComboBox()
        self.port.setEditable(True)
        refresh = QtWidgets.QPushButton("Detect")
        refresh.clicked.connect(lambda: (self._fill_ports(_port_value(self.port)), self.announce_ports(self.port)))
        row = QtWidgets.QHBoxLayout()
        row.addWidget(self.port, 1)
        row.addWidget(refresh)
        self.form.addRow("Serial port", row)
        self._fill_ports(p.port)
        self.port.lineEdit().setPlaceholderText("Choose a port or type one (COMx)")
        self.mode = QtWidgets.QComboBox()
        self.mode.addItem("Ampere meter (external supply, PPK2 measures current)", "ampere")
        self.mode.addItem("Source meter (PPK2 powers the DUT)", "source")
        self.mode.setCurrentIndex(self.mode.findData(p.mode))
        self.form.addRow("Mode", self.mode)
        self.source_mv = _spin(800, 5000, p.source_mv, 100, suffix=" mV")
        self.form.addRow("Source voltage", self.source_mv)
        self.reference_mv = _spin(800, 5000, p.reference_mv, 100, suffix=" mV")
        self.reference_mv.setToolTip("Passed to the PPK2 library in ampere mode (used in the calibration term).")
        self.form.addRow("Reference voltage", self.reference_mv)
        self.energy_on = QtWidgets.QCheckBox("Assume supply voltage for energy:")
        self.energy_mv = _spin(500, 60000, int(p.energy_voltage_mv or 3300), 100, suffix=" mV")
        self.energy_on.setChecked(p.energy_voltage_mv is not None)
        er = QtWidgets.QHBoxLayout()
        er.addWidget(self.energy_on)
        er.addWidget(self.energy_mv)
        self.form.addRow("Energy (ampere mode)", er)
        self.spike = QtWidgets.QCheckBox("Spike filter on range switches (library default)")
        self.spike.setChecked(p.spike_filter)
        self.form.addRow("Filtering", self.spike)
        self.dut_start = QtWidgets.QCheckBox("Switch DUT supply on when connecting")
        self.dut_start.setChecked(p.dut_power_on_start)
        self.form.addRow("DUT power", self.dut_start)
        self.dut_stop = QtWidgets.QComboBox()
        self.dut_stop.addItem("Switch DUT supply off when disconnecting", "off")
        self.dut_stop.addItem("Leave DUT supply as is", "keep")
        self.dut_stop.setCurrentIndex(self.dut_stop.findData(p.dut_power_on_stop))
        self.form.addRow("", self.dut_stop)
        self.decoder = QtWidgets.QComboBox()
        self.decoder.addItem("Fast (numpy, verified against ppk2-api)", "numpy")
        self.decoder.addItem("Reference (ppk2-api per-sample, slower)", "stock")
        self.decoder.setCurrentIndex(self.decoder.findData(p.decoder))
        self.form.addRow("Decoder", self.decoder)
        self.stall = _spin(0, 600, int(p.stall_timeout_s), suffix=" s")
        self.stall.setToolTip("Flag the device as stalled when no data arrives for this long (0 = off). "
                              "A stalled device is reconnected after 3x this time.")
        self.form.addRow("Stall timeout", self.stall)
        self.auto_reconnect = QtWidgets.QCheckBox("Reconnect automatically after errors")
        self.auto_reconnect.setChecked(spec.auto_reconnect)
        self.form.addRow("Recovery", self.auto_reconnect)
        self.auto_connect = QtWidgets.QCheckBox("Connect when the application starts")
        self.auto_connect.setChecked(spec.auto_connect)
        self.form.addRow("", self.auto_connect)
        self.tip(self.mode, "Sampling: the PPK2 streams at a fixed 100 kSa/s; the rate is not configurable.\n"
                            "Logic inputs D0-D7 are captured with every sample.")
        self.mode.currentIndexChanged.connect(self._mode_changed)
        self._mode_changed()

    def _mode_changed(self) -> None:
        src = self.mode.currentData() == "source"
        self.source_mv.setEnabled(src)
        self.dut_start.setEnabled(src)
        self.dut_stop.setEnabled(src)
        self.reference_mv.setEnabled(not src)
        self.energy_on.setEnabled(not src)
        self.energy_mv.setEnabled(not src)

    def _fill_ports(self, current: str) -> None:
        self.port.clear()
        det = detect_ppk2()
        seen = set()
        for d in det:
            seen.add(d["device"])
            sn = f" · S/N {d['serial_number']}" if d["serial_number"] else ""
            self.port.addItem(f"{d['device']}  —  {d['description']}{sn}  [likely PPK2]", d["device"])
        for d in serial_ports():
            if d["device"] not in seen:
                self.port.addItem(f"{d['device']}  —  {d['description']}", d["device"])
        i = self.port.findData(current)
        if i >= 0:
            self.port.setCurrentIndex(i)
        elif not current.strip() and det:
            self.port.setCurrentIndex(0)                          # nothing chosen yet: the first likely PPK2
        else:
            self.port.setEditText(current)

    def result_spec(self) -> SourceSpec:
        port = _port_value(self.port)
        s = self.spec
        s.name, s.color = self.name_edit.text().strip() or s.name, self.color_btn.color
        s.auto_reconnect, s.auto_connect = self.auto_reconnect.isChecked(), self.auto_connect.isChecked()
        s.params = Ppk2Params(
            port=port, mode=self.mode.currentData(), source_mv=self.source_mv.value(), reference_mv=self.reference_mv.value(),
            energy_voltage_mv=float(self.energy_mv.value()) if self.energy_on.isChecked() and self.mode.currentData() == "ampere" else None,
            spike_filter=self.spike.isChecked(), dut_power_on_start=self.dut_start.isChecked(),
            dut_power_on_stop=self.dut_stop.currentData(), decoder=self.decoder.currentData(),
            stall_timeout_s=float(self.stall.value())).to_dict()
        return s


class UartDialog(_BaseDialog):
    def __init__(self, parent, spec: SourceSpec) -> None:
        super().__init__(parent, "UART settings")
        p = spec.uart()
        self.spec = spec
        self.name_row(spec.name, spec.color)
        self.port = QtWidgets.QComboBox()
        self.port.setEditable(True)
        refresh = QtWidgets.QPushButton("Detect")
        refresh.clicked.connect(lambda: (self._fill(_port_value(self.port)), self.announce_ports(self.port)))
        row = QtWidgets.QHBoxLayout()
        row.addWidget(self.port, 1)
        row.addWidget(refresh)
        self.form.addRow("Serial port", row)
        self._fill(p.port)
        self.port.lineEdit().setPlaceholderText("Choose a port or type one (COMx)")
        self.baud = QtWidgets.QComboBox()
        self.baud.setEditable(True)
        for b in BAUDS:
            self.baud.addItem(str(b))
        self.baud.setCurrentText(str(p.baudrate))
        self.form.addRow("Baud rate", self.baud)
        self.bits = QtWidgets.QComboBox()
        for b in (8, 7, 6, 5):
            self.bits.addItem(str(b), b)
        self.bits.setCurrentIndex(self.bits.findData(p.bytesize))
        self.form.addRow("Data bits", self.bits)
        self.parity = QtWidgets.QComboBox()
        for k, v in (("N", "None"), ("E", "Even"), ("O", "Odd"), ("M", "Mark"), ("S", "Space")):
            self.parity.addItem(v, k)
        self.parity.setCurrentIndex(self.parity.findData(p.parity))
        self.form.addRow("Parity", self.parity)
        self.stop = QtWidgets.QComboBox()
        for v in (1.0, 1.5, 2.0):
            self.stop.addItem(f"{v:g}", v)
        self.stop.setCurrentIndex(self.stop.findData(float(p.stopbits)))
        self.form.addRow("Stop bits", self.stop)
        self.flow = QtWidgets.QComboBox()
        for k, v in (("none", "None"), ("xonxoff", "XON/XOFF (software)"), ("rtscts", "RTS/CTS (hardware)"), ("dsrdtr", "DSR/DTR")):
            self.flow.addItem(v, k)
        cur = "xonxoff" if p.xonxoff else "rtscts" if p.rtscts else "dsrdtr" if p.dsrdtr else "none"
        self.flow.setCurrentIndex(self.flow.findData(cur))
        self.form.addRow("Flow control", self.flow)
        self.encoding = QtWidgets.QComboBox()
        self.encoding.setEditable(True)
        for e in ("utf-8", "ascii", "latin-1", "cp1252"):
            self.encoding.addItem(e)
        self.encoding.setCurrentText(p.encoding)
        self.form.addRow("Encoding", self.encoding)
        self.eol = QtWidgets.QComboBox()
        for k, v in (("auto", "Auto (CR, LF or CRLF)"), ("lf", "LF"), ("crlf", "CRLF"), ("cr", "CR")):
            self.eol.addItem(v, k)
        self.eol.setCurrentIndex(self.eol.findData(p.eol))
        self.form.addRow("Line ending", self.eol)
        self.flush = _spin(0, 5000, p.partial_flush_ms, 50, suffix=" ms")
        self.flush.setToolTip("Emit an unterminated line (e.g. a prompt) after this idle time; 0 = never")
        self.form.addRow("Partial-line flush", self.flush)
        self.ansi = QtWidgets.QCheckBox("Strip ANSI colour escapes")
        self.ansi.setChecked(p.strip_ansi)
        self.form.addRow("", self.ansi)
        self.stall = _spin(0, 3600, int(p.stall_timeout_s), suffix=" s")
        self.stall.setToolTip("0 = a silent UART is normal. >0 flags a stall after this much silence.")
        self.form.addRow("Stall timeout", self.stall)
        self.auto_reconnect = QtWidgets.QCheckBox("Reconnect automatically after errors")
        self.auto_reconnect.setChecked(spec.auto_reconnect)
        self.form.addRow("Recovery", self.auto_reconnect)
        self.auto_connect = QtWidgets.QCheckBox("Connect when the application starts")
        self.auto_connect.setChecked(spec.auto_connect)
        self.form.addRow("", self.auto_connect)
        self.tip(self.port, "Timestamps are taken when bytes arrive. USB-serial adapters buffer data:\n"
                            "set the driver's latency timer to 1 ms (FTDI) for best alignment with power events.")

    def _fill(self, current: str) -> None:
        self.port.clear()
        for d in serial_ports():
            self.port.addItem(f"{d['device']}  —  {d['description']}", d["device"])
        i = self.port.findData(current)
        if i >= 0:
            self.port.setCurrentIndex(i)
        else:
            self.port.setEditText(current)

    def result_spec(self) -> SourceSpec:
        port = _port_value(self.port)
        try:
            baud = int(self.baud.currentText())
        except ValueError:
            baud = 115200
        flow = self.flow.currentData()
        s = self.spec
        s.name, s.color = self.name_edit.text().strip() or s.name, self.color_btn.color
        s.auto_reconnect, s.auto_connect = self.auto_reconnect.isChecked(), self.auto_connect.isChecked()
        s.params = UartParams(
            port=port, baudrate=baud, bytesize=self.bits.currentData(), parity=self.parity.currentData(),
            stopbits=self.stop.currentData(), xonxoff=flow == "xonxoff", rtscts=flow == "rtscts", dsrdtr=flow == "dsrdtr",
            encoding=self.encoding.currentText() or "utf-8", eol=self.eol.currentData(), partial_flush_ms=self.flush.value(),
            strip_ansi=self.ansi.isChecked(), stall_timeout_s=float(self.stall.value())).to_dict()
        return s


class InstrumentDialog(_BaseDialog):
    """Multimeter (OWON XDM1041, Keithley DMM6500) or power supply (OWON SPE6053, Korad KD3005P, East Tester ETP3000A series), real or simulated.
    The model decides which connection fields show; a simulated one needs no connection."""

    def __init__(self, parent, spec: SourceSpec) -> None:
        meter = spec.kind == KIND_METER
        super().__init__(parent, "Multimeter settings" if meter else "Power supply settings")
        self.spec = spec
        self.meter = meter
        p = spec.meter() if meter else spec.psu()
        self.name_row(spec.name, spec.color)
        self.model = QtWidgets.QComboBox()
        for key, label in (METER_MODELS.items() if meter else ((k, m["label"]) for k, m in PSU_MODELS.items())):
            self.model.addItem(label, key)
        self.model.setCurrentIndex(max(0, self.model.findData(p.model)))
        self.form.addRow("Model", self.model)
        self._model = self.model.currentData()
        self._optional_rows = []                               # rows a simulated link has no use for
        if meter:
            self.connection = QtWidgets.QComboBox()
            self.connection.addItem("LAN (raw socket)", "tcp")
            self.connection.addItem("VISA / USB", "visa")
            self.connection.setCurrentIndex(max(0, self.connection.findData(p.connection)))
            self.form.addRow("Connection", self.connection)
            self.host = QtWidgets.QLineEdit(p.host)
            self.host.setPlaceholderText("e.g. 192.168.1.50")
            self.tcp_port = _spin(1, 65535, int(p.tcp_port))
            self.tcp_port.setMaximumWidth(90)
            self.host_row = QtWidgets.QWidget()
            hrow = QtWidgets.QHBoxLayout(self.host_row)
            hrow.setContentsMargins(0, 0, 0, 0)
            hrow.addWidget(self.host, 1)
            hrow.addWidget(QtWidgets.QLabel("port"))
            hrow.addWidget(self.tcp_port)
            self.form.addRow("IP address", self.host_row)
            self.visa = QtWidgets.QLineEdit(p.visa_resource)
            self.visa.setPlaceholderText("USB0::0x05E6::0x6500::<serial>::INSTR")
            self.form.addRow("VISA resource", self.visa)
        self.port = QtWidgets.QComboBox()
        self.port.setEditable(True)
        refresh = QtWidgets.QPushButton("Detect")
        refresh.clicked.connect(lambda: (self._fill(_port_value(self.port)), self.announce_ports(self.port)))
        self.port_row = QtWidgets.QWidget()
        row = QtWidgets.QHBoxLayout(self.port_row)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.port, 1)
        row.addWidget(refresh)
        self.form.addRow("Serial port", self.port_row)
        self._fill(p.port)
        self.port.lineEdit().setPlaceholderText("Choose a port or type one (COMx)")
        self.baud = QtWidgets.QComboBox()
        self.baud.setEditable(True)
        for b in BAUDS:
            self.baud.addItem(str(b))
        self.baud.setCurrentText(str(p.baudrate))
        self.form.addRow("Baud rate", self.baud)
        if meter:
            self.function = QtWidgets.QComboBox()
            for key in XDM_FUNCTIONS:
                self.function.addItem(METER_FUNCTION_LABELS.get(key, key), key)
            self.function.setCurrentIndex(max(0, self.function.findData(p.function)))
            self.form.addRow("Function", self.function)
            self.range = QtWidgets.QComboBox()
            self.form.addRow("Range", self.range)
            self.speed = QtWidgets.QComboBox()
            for key, label in XDM_SPEEDS.items():
                self.speed.addItem(label, key)
            self.speed.setCurrentIndex(max(0, self.speed.findData(p.speed)))
            self.form.addRow("Speed", self.speed)
            self._fill_ranges(p.range)
            self.function.currentIndexChanged.connect(lambda _i: self._fill_ranges("AUTO"))
            self.connection.currentIndexChanged.connect(lambda _i: self._sync_rows())
            self.tip(self.function, "The function and range are sent to the multimeter when it connects;\n"
                                    "they can be changed later from its card.")
            self.tip(self.speed, "Reading rate of the multimeter: Fast, Middle or Slow (slower is more precise).")
        else:
            self.poll = _spin(0.1, 5.0, float(p.poll_s), 0.1, 1, " s")
            self.form.addRow("Poll interval", self.poll)
            self._optional_rows.append(self.poll)
        self.stall = _spin(0, 600, int(p.stall_timeout_s), suffix=" s")
        self.stall.setToolTip("Flag the instrument as stalled when no reading arrives for this long (0 = off).")
        self.form.addRow("Stall timeout", self.stall)
        self.auto_reconnect = QtWidgets.QCheckBox("Reconnect automatically after errors")
        self.auto_reconnect.setChecked(spec.auto_reconnect)
        self.form.addRow("Recovery", self.auto_reconnect)
        self.auto_connect = QtWidgets.QCheckBox("Connect when the application starts")
        self.auto_connect.setChecked(spec.auto_connect)
        self.form.addRow("", self.auto_connect)
        self._optional_rows += [self.stall, self.auto_reconnect, self.auto_connect]
        self.model.currentIndexChanged.connect(self._model_changed)
        self._apply_tips()
        self._sync_rows()

    def _connection(self) -> str:
        """The link of the chosen model: serial for the XDM and the supplies, LAN or VISA for the DMM6500."""
        return self.connection.currentData() if self.meter and self.model.currentData() == "dmm6500" else "serial"

    def _sync_rows(self) -> None:
        """Show the fields the chosen model and connection use; a simulated instrument keeps only name, colour, model and settings."""
        sim, conn = self.spec.simulated, self._connection()
        show = self.form.setRowVisible
        show(self.port_row, not sim and conn == "serial")
        show(self.baud, not sim and conn == "serial")
        if self.meter:
            show(self.connection, not sim and conn != "serial")
            show(self.host_row, not sim and conn == "tcp")
            show(self.visa, not sim and conn == "visa")
        for w in self._optional_rows:
            show(w, not sim)

    def _apply_tips(self) -> None:
        model = self.model.currentData()
        if self.meter and model == "dmm6500":
            note = ("The DMM6500 may use either command set (TSP as delivered, or SCPI: MENU > System > Settings > Command Set); the driver asks the meter.\n"
                    "LAN needs the meter's IP address; VISA/USB needs pyvisa (`pip install pyvisa pyvisa-py`).")
            for w in (self.model, self.connection, self.host, self.visa):
                self.tip(w, note)
        elif self.meter:
            self.tip(self.model, "OWON XDM1041: SCPI over its USB serial port.")
            self.tip(self.port, "The instrument is controlled with SCPI commands over its USB serial port, normally at 115200 baud (8N1).\n"
                                "Ports are only listed, never opened, until the source is connected.")
        elif model == "kd3005p":
            note = ("Korad KD3005P: 9600 baud, USB serial; the supply needs ~50 ms between commands.\n"
                    "Ports are only listed, never opened, until the source is connected.")
            for w in (self.model, self.port, self.baud):
                self.tip(w, note)
            self.tip(self.poll, "How often voltage, current and power are read.")
        elif model.startswith("etp"):
            note = ("East Tester ETP3000A series: RS-232 on the supply's DB9 connector (a USB-RS232 adapter on the PC), 9600 baud, "
                    "8 data bits, 1 stop bit, no parity.\nThe supply has no output switch: its output is on while it is powered.\n"
                    "Ports are only listed, never opened, until the source is connected.")
            for w in (self.model, self.port, self.baud):
                self.tip(w, note)
            self.tip(self.poll, "How often voltage, current and power are read. The supply is asked for one command every 0.2 s or "
                                "slower, so about 3 readings per second is the most to expect.")
        else:
            self.tip(self.model, "OWON SPE6053: SCPI over its USB serial port.")
            self.tip(self.port, "The instrument is controlled with SCPI commands over its USB serial port, normally at 115200 baud (8N1).\n"
                                "Ports are only listed, never opened, until the source is connected.")
            self.tip(self.poll, "How often voltage, current and power are read. The supply refreshes its measurement about every 0.3 s.")
        if self.meter and model != "dmm6500":
            self.tip(self.baud, "Normally 115200 baud (8N1).")
        elif not self.meter and model == "spe6053":
            self.tip(self.baud, "Normally 115200 baud (8N1).")

    def _model_changed(self) -> None:
        old, new = self._model, self.model.currentData()
        self._model = new
        if self.meter:
            key, cur = self.function.currentData(), self.range.currentData()
            self._fill_ranges(cur if any(v == cur for _l, v in meter_ranges(new, key)) else "AUTO")
        elif self.baud.currentText() == str(PSU_MODELS.get(old, PSU_MODELS["spe6053"])["baud"]):
            self.baud.setCurrentText(str(PSU_MODELS.get(new, PSU_MODELS["spe6053"])["baud"]))      # the model's usual baud rate
        self._apply_tips()
        self._sync_rows()

    def _fill(self, current: str) -> None:
        self.port.clear()
        for d in serial_ports():
            self.port.addItem(f"{d['device']}  —  {d['description']}", d["device"])
        i = self.port.findData(current)
        if i >= 0:
            self.port.setCurrentIndex(i)
        else:
            self.port.setEditText(current)

    def _fill_ranges(self, current: str) -> None:
        """Auto plus the manual ranges of the chosen model and function; functions without a range disable the box."""
        ranges = meter_ranges(self.model.currentData(), self.function.currentData())
        self.range.clear()
        if not ranges:
            self.range.addItem("-", "AUTO")
            self.range.setEnabled(False)
            return
        self.range.setEnabled(True)
        self.range.addItem("Auto", "AUTO")
        for label, value in ranges:
            self.range.addItem(label, value)
        i = self.range.findData(current)
        if i < 0 and current and current.upper() != "AUTO":     # a range typed into a saved configuration
            self.range.addItem(current, current)
            i = self.range.count() - 1
        self.range.setCurrentIndex(max(0, i))

    def result_spec(self) -> SourceSpec:
        s = self.spec
        s.name, s.color = self.name_edit.text().strip() or s.name, self.color_btn.color
        if not s.simulated:
            s.auto_reconnect, s.auto_connect = self.auto_reconnect.isChecked(), self.auto_connect.isChecked()
        try:
            baud = int(self.baud.currentText())
        except ValueError:
            baud = PSU_MODELS[self.model.currentData()]["baud"] if not self.meter else 115200
        common = dict(model=self.model.currentData(), port=_port_value(self.port), baudrate=baud, stall_timeout_s=float(self.stall.value()))
        if self.meter:
            s.params = MeterParams(function=self.function.currentData(), range=self.range.currentData() or "AUTO",
                                   speed=self.speed.currentData(), connection=self._connection(), host=self.host.text().strip(),
                                   tcp_port=self.tcp_port.value(), visa_resource=self.visa.text().strip(), poll_s=s.meter().poll_s,
                                   **common).to_dict()
        else:
            s.params = PsuParams(poll_s=round(float(self.poll.value()), 2), **common).to_dict()
        return s


class AttenuatorDialog(_BaseDialog):
    """Mini-Circuits RC4DAT / RC8DAT programmable attenuator on the network, real or simulated. The model decides how many channels
    are recorded and (until the device reports its own) the range. A simulated one has no connection fields."""

    def __init__(self, parent, spec: SourceSpec) -> None:
        super().__init__(parent, "RF attenuator settings")
        self.spec = spec
        p = spec.att()
        self.name_row(spec.name, spec.color)
        self.model = QtWidgets.QComboBox()
        for key, m in ATT_MODELS.items():
            self.model.addItem(f"{m.label}   ({m.spec_text})", key)
        self.model.setCurrentIndex(max(0, self.model.findData(p.model)))
        self.form.addRow("Model", self.model)
        self.host = QtWidgets.QLineEdit(p.host)
        self.host.setPlaceholderText("e.g. 192.168.1.50")
        self.http_port = _spin(1, 65535, int(p.http_port))
        self.http_port.setMaximumWidth(90)
        self.host_row = QtWidgets.QWidget()
        row = QtWidgets.QHBoxLayout(self.host_row)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.host, 1)
        row.addWidget(QtWidgets.QLabel("HTTP port"))
        row.addWidget(self.http_port)
        self.form.addRow("IP address", self.host_row)
        self.poll = _spin(0.2, 60.0, float(p.poll_s), 0.5, 1, " s")
        self.form.addRow("Poll interval", self.poll)
        self.stall = _spin(0, 600, int(p.stall_timeout_s), suffix=" s")
        self.form.addRow("Stall timeout", self.stall)
        self.auto_reconnect = QtWidgets.QCheckBox("Reconnect automatically after errors")
        self.auto_reconnect.setChecked(spec.auto_reconnect)
        self.form.addRow("Recovery", self.auto_reconnect)
        self.auto_connect = QtWidgets.QCheckBox("Connect when the application starts")
        self.auto_connect.setChecked(spec.auto_connect)
        self.form.addRow("", self.auto_connect)
        self.tip(self.model, "The RC4DAT / RC8DAT model: its channels are recorded under this model (4 or 8), and its range and step are "
                             "used until the attenuator reports its own model. Connecting to a device with another number of channels is refused.")
        self.tip(self.host, "Mini-Circuits RC4DAT / RC8DAT over Ethernet (HTTP); set its IP address with Mini-Circuits' software first.")
        self.tip(self.http_port, "The attenuator's web server port (80 unless changed).")
        self.tip(self.poll, "How often the attenuation actually set on the channels is read back and recorded.")
        self.tip(self.stall, "Flag the attenuator as stalled when it does not answer for this long (0 = off).")
        if spec.simulated:                                     # a simulated attenuator has no address, polling or watchdog
            for w in (self.host_row, self.poll, self.stall, self.auto_reconnect, self.auto_connect):
                self.form.setRowVisible(w, False)
        self.host.textChanged.connect(self._validate)
        self._validate()

    def _validate(self) -> None:
        ok = self.spec.simulated or bool(self.host.text().strip())
        self.buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Ok).setEnabled(ok)

    def result_spec(self) -> SourceSpec:
        s = self.spec
        s.name, s.color = self.name_edit.text().strip() or s.name, self.color_btn.color
        if not s.simulated:
            s.auto_reconnect, s.auto_connect = self.auto_reconnect.isChecked(), self.auto_connect.isChecked()
        s.params = AttParams(model=self.model.currentData() or "rc4dat-6g-60", host=self.host.text().strip(),
                             http_port=self.http_port.value(), poll_s=round(float(self.poll.value()), 2),
                             stall_timeout_s=float(self.stall.value())).to_dict()
        return s


class FuncGenDialog(_BaseDialog):
    """Function generator (UNI-T UTG932E), real or simulated. Its USB port shows up as a serial port (or as a VISA / USB-TMC resource); the
    network is a raw SCPI socket. The waveform settings are made in the Function Generator card, not here."""

    def __init__(self, parent, spec: SourceSpec) -> None:
        super().__init__(parent, "Function generator settings")
        self.spec = spec
        p = spec.awg()
        self.name_row(spec.name, spec.color)
        self.model = QtWidgets.QComboBox()
        for key, m in AWG_MODELS.items():
            self.model.addItem(m["label"], key)
        self.model.setCurrentIndex(max(0, self.model.findData(p.model)))
        self.form.addRow("Model", self.model)
        self.connection = QtWidgets.QComboBox()
        self.connection.addItem("USB (serial port)", "serial")
        self.connection.addItem("LAN (raw socket)", "tcp")
        self.connection.addItem("VISA / USB-TMC", "visa")
        self.connection.setCurrentIndex(max(0, self.connection.findData(p.connection)))
        self.form.addRow("Connection", self.connection)
        self.port = QtWidgets.QComboBox()
        self.port.setEditable(True)
        refresh = QtWidgets.QPushButton("Detect")
        refresh.clicked.connect(lambda: (self._fill(_port_value(self.port)), self.announce_ports(self.port)))
        self.port_row = QtWidgets.QWidget()
        prow = QtWidgets.QHBoxLayout(self.port_row)
        prow.setContentsMargins(0, 0, 0, 0)
        prow.addWidget(self.port, 1)
        prow.addWidget(refresh)
        self.form.addRow("Serial port", self.port_row)
        self._fill(p.port)
        self.port.lineEdit().setPlaceholderText("Choose a port or type one (COMx)")
        self.baud = QtWidgets.QComboBox()
        self.baud.setEditable(True)
        for b in BAUDS:
            self.baud.addItem(str(b))
        self.baud.setCurrentText(str(p.baudrate))
        self.form.addRow("Baud rate", self.baud)
        self.host = QtWidgets.QLineEdit(p.host)
        self.host.setPlaceholderText("e.g. 192.168.1.60")
        self.tcp_port = _spin(1, 65535, int(p.tcp_port))
        self.tcp_port.setMaximumWidth(90)
        self.host_row = QtWidgets.QWidget()
        hrow = QtWidgets.QHBoxLayout(self.host_row)
        hrow.setContentsMargins(0, 0, 0, 0)
        hrow.addWidget(self.host, 1)
        hrow.addWidget(QtWidgets.QLabel("port"))
        hrow.addWidget(self.tcp_port)
        self.form.addRow("IP address", self.host_row)
        self.visa = QtWidgets.QLineEdit(p.visa_resource)
        self.visa.setPlaceholderText("USB0::0x5345::0x1234::<serial>::INSTR")
        self.form.addRow("VISA resource", self.visa)
        self.poll = _spin(0.1, 10.0, float(p.poll_s), 0.1, 1, " s")
        self.form.addRow("Poll interval", self.poll)
        self.stall = _spin(0, 600, int(p.stall_timeout_s), suffix=" s")
        self.form.addRow("Stall timeout", self.stall)
        self.auto_reconnect = QtWidgets.QCheckBox("Reconnect automatically after errors")
        self.auto_reconnect.setChecked(spec.auto_reconnect)
        self.form.addRow("Recovery", self.auto_reconnect)
        self.auto_connect = QtWidgets.QCheckBox("Connect when the application starts")
        self.auto_connect.setChecked(spec.auto_connect)
        self.form.addRow("", self.auto_connect)
        self.tip(self.connection, "The UTG932E's USB-Device port normally appears as a COM port (SCPI text lines); some units show up as a USB-TMC "
                                  "instrument (VISA: pip install pyvisa pyvisa-py), and units with a LAN port take a raw SCPI socket.")
        self.tip(self.port, "Ports are only listed, never opened, until the source is connected. Connecting only reads: no output is switched on.")
        self.tip(self.poll, "How often the frequency and amplitude (and a few more settings) are read back. A change made on the instrument's own "
                            "panel shows up within a few seconds.")
        self.tip(self.stall, "Flag the generator as stalled when no reading arrives for this long (0 = off).")
        self.connection.currentIndexChanged.connect(lambda _i: self._sync_rows())
        self._optional = [self.poll, self.stall, self.auto_reconnect, self.auto_connect]
        self._sync_rows()

    def _fill(self, current: str) -> None:
        self.port.clear()
        for d in serial_ports():
            self.port.addItem(f"{d['device']}  —  {d['description']}", d["device"])
        i = self.port.findData(current)
        if i >= 0:
            self.port.setCurrentIndex(i)
        else:
            self.port.setEditText(current)

    def _sync_rows(self) -> None:
        sim, conn = self.spec.simulated, self.connection.currentData()
        show = self.form.setRowVisible
        show(self.connection, not sim)
        show(self.port_row, not sim and conn == "serial")
        show(self.baud, not sim and conn == "serial")
        show(self.host_row, not sim and conn == "tcp")
        show(self.visa, not sim and conn == "visa")
        for w in self._optional:
            show(w, not sim)

    def result_spec(self) -> SourceSpec:
        s = self.spec
        s.name, s.color = self.name_edit.text().strip() or s.name, self.color_btn.color
        if not s.simulated:
            s.auto_reconnect, s.auto_connect = self.auto_reconnect.isChecked(), self.auto_connect.isChecked()
        try:
            baud = int(self.baud.currentText())
        except ValueError:
            baud = 115200
        s.params = AwgParams(model=self.model.currentData() or "utg932e", connection=self.connection.currentData() or "serial",
                             port=_port_value(self.port), baudrate=baud, host=self.host.text().strip(), tcp_port=self.tcp_port.value(),
                             visa_resource=self.visa.text().strip(), poll_s=round(float(self.poll.value()), 2),
                             stall_timeout_s=float(self.stall.value())).to_dict()
        return s


class _AddressSpin(QtWidgets.QSpinBox):
    """A two-digit chamber address (00-99), shown the way the chamber's frames spell it."""

    def textFromValue(self, value: int) -> str:
        return f"{value:02d}"


class ChamberDialog(_BaseDialog):
    """Vötsch VT 4002 climate chamber on an RS-232 port, real or simulated. A simulated one asks for name and colour only."""

    def __init__(self, parent, spec: SourceSpec) -> None:
        super().__init__(parent, "Climate chamber settings")
        self.spec = spec
        p = spec.chamber()
        self.name_row(spec.name, spec.color)
        self.port = QtWidgets.QComboBox()
        self.port.setEditable(True)
        refresh = QtWidgets.QPushButton("Detect")
        refresh.clicked.connect(lambda: (self._fill(_port_value(self.port)), self.announce_ports(self.port)))
        self.port_row = QtWidgets.QWidget()
        row = QtWidgets.QHBoxLayout(self.port_row)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.port, 1)
        row.addWidget(refresh)
        self.form.addRow("Serial port", self.port_row)
        self._fill(p.port)
        self.port.lineEdit().setPlaceholderText("Choose a port or type one (COMx)")
        self.address = _AddressSpin()
        self.address.setRange(0, 99)
        self.address.setValue(int(p.address))
        self.address.setMaximumWidth(70)
        self.form.addRow("Chamber address", self.address)
        self.baud = QtWidgets.QComboBox()
        self.baud.setEditable(True)
        for b in BAUDS:
            self.baud.addItem(str(b))
        self.baud.setCurrentText(str(p.baudrate))
        self.form.addRow("Baud rate", self.baud)
        self.poll = _spin(0.5, 60.0, float(p.poll_s), 0.5, 1, " s")
        self.form.addRow("Poll interval", self.poll)
        self.min_c = _spin(-273.0, 1000.0, float(p.min_c), 5, 1, " °C")
        self.max_c = _spin(-273.0, 1000.0, float(p.max_c), 5, 1, " °C")
        limits = QtWidgets.QWidget()
        lrow = QtWidgets.QHBoxLayout(limits)
        lrow.setContentsMargins(0, 0, 0, 0)
        lrow.addWidget(QtWidgets.QLabel("min"))
        lrow.addWidget(self.min_c, 1)
        lrow.addWidget(QtWidgets.QLabel("max"))
        lrow.addWidget(self.max_c, 1)
        self.limits_row = limits
        self.form.addRow("Temperature limits", limits)
        self.stall = _spin(0, 600, int(p.stall_timeout_s), suffix=" s")
        self.form.addRow("Stall timeout", self.stall)
        self.auto_reconnect = QtWidgets.QCheckBox("Reconnect automatically after errors")
        self.auto_reconnect.setChecked(spec.auto_reconnect)
        self.form.addRow("Recovery", self.auto_reconnect)
        self.auto_connect = QtWidgets.QCheckBox("Connect when the application starts")
        self.auto_connect.setChecked(spec.auto_connect)
        self.form.addRow("", self.auto_connect)
        self.tip(self.port, "RS-232, 9600 baud 8N1 by default - set on the chamber's controller; the address is 00 unless it was changed.\n"
                            "Ports are only listed, never opened, until the source is connected.")
        self.tip(self.address, "The chamber's address (00 unless it was changed on the controller).")
        self.tip(self.baud, "9600 baud 8N1 by default - set on the chamber's controller.")
        self.tip(self.poll, "How often the temperature is read; the chamber answers one request at a time.")
        self.tip(self.limits_row, "Setpoints outside this range are refused by the application (the chamber has its own protection)")
        for w in (self.min_c, self.max_c):
            w.setToolTip(self.limits_row.toolTip())
        self.tip(self.stall, "Flag the chamber as stalled when no reading arrives for this long (0 = off).")
        if spec.simulated:                                     # a simulated chamber has no port, limits or watchdog
            for w in (self.port_row, self.address, self.baud, self.poll, self.limits_row, self.stall, self.auto_reconnect, self.auto_connect):
                self.form.setRowVisible(w, False)
        self.min_c.valueChanged.connect(self._validate)
        self.max_c.valueChanged.connect(self._validate)
        self._validate()

    def _fill(self, current: str) -> None:
        self.port.clear()
        for d in serial_ports():
            self.port.addItem(f"{d['device']}  —  {d['description']}", d["device"])
        i = self.port.findData(current)
        if i >= 0:
            self.port.setCurrentIndex(i)
        else:
            self.port.setEditText(current)

    def _validate(self) -> None:
        ok = self.spec.simulated or self.min_c.value() < self.max_c.value()
        self.buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Ok).setEnabled(ok)
        self.buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Ok).setToolTip("" if ok else "The lowest setpoint must be below the highest.")

    def result_spec(self) -> SourceSpec:
        s = self.spec
        old = s.chamber()
        s.name, s.color = self.name_edit.text().strip() or s.name, self.color_btn.color
        if not s.simulated:
            s.auto_reconnect, s.auto_connect = self.auto_reconnect.isChecked(), self.auto_connect.isChecked()
        try:
            baud = int(self.baud.currentText())
        except ValueError:
            baud = old.baudrate
        s.params = ChamberParams(model=old.model, port=_port_value(self.port), baudrate=baud, address=self.address.value(),
                                 poll_s=round(float(self.poll.value()), 2), stall_timeout_s=float(self.stall.value()),
                                 min_c=round(float(self.min_c.value()), 1), max_c=round(float(self.max_c.value()), 1)).to_dict()
        return s


class ScopeDialog(_BaseDialog):
    """OWON VDS1022 / VDS1022I (through the user-installed ``vds1022`` package) or Hantek 6022BE / 6022BL (native USB) oscilloscope,
    real or simulated. A simulated one asks for name, colour and the seed of its signals only. The acquisition settings saved in the
    source are kept as they are."""

    def __init__(self, parent, spec: SourceSpec) -> None:
        super().__init__(parent, "Oscilloscope settings")
        self.spec = spec
        p = spec.scope()
        self.name_row(spec.name, spec.color)
        self.model = QtWidgets.QComboBox()
        for key, m in SCOPE_MODELS.items():
            self.model.addItem(m["label"], key)
        self.model.setCurrentIndex(max(0, self.model.findData(p.model)))
        self.form.addRow("Model", self.model)
        self._fw_default = default_firmware(SCOPE_MODELS.get(p.model, {}).get("family", "owon"))
        self.firmware = QtWidgets.QLineEdit(p.firmware or self._fw_default)        # empty setting = the firmware bundled with the application
        self.link = QtWidgets.QComboBox()
        self.link.addItem("Native USB (WinUSB, no extra software)", "native")
        self.link.addItem("The vds1022 Python package", "package")
        self.link.setCurrentIndex(max(0, self.link.findData(p.link)))
        self.form.addRow("Connection", self.link)
        self.visa_mode = QtWidgets.QComboBox()                  # how a VISA scope (the Tektronix DPO4034) is reached: LAN, USB or whatever VISA lists first
        self.visa_mode.addItem("Automatic (the first Tektronix that VISA lists)", "auto")
        self.visa_mode.addItem("Ethernet (LAN, VXI-11): by its IP address", "lan")
        self.visa_mode.addItem("USB (USBTMC) or another VISA resource", "usb")
        res0 = (p.resource or "").strip()
        self.visa_mode.setCurrentIndex(self.visa_mode.findData("auto" if not res0 else "lan" if tek_dpo4000.lan_host(res0) else "usb"))
        self._usb_text = "" if tek_dpo4000.lan_host(res0) else res0       # (what the USB field held while LAN is chosen)
        self.form.addRow("Connection", self.visa_mode)
        self.ip = QtWidgets.QLineEdit()                         # a scope on Ethernet: its address builds the VISA resource below
        self.ip.setPlaceholderText("Ethernet: the scope's IP address, e.g. 10.16.0.76")
        self.test_btn = QtWidgets.QPushButton("Test")
        self.test_btn.clicked.connect(self._test_connection)
        self.ip_row = QtWidgets.QWidget()
        iprow = QtWidgets.QHBoxLayout(self.ip_row)
        iprow.setContentsMargins(0, 0, 0, 0)
        iprow.addWidget(self.ip, 1)
        iprow.addWidget(self.test_btn)
        self.form.addRow("IP address", self.ip_row)
        self.resource = QtWidgets.QComboBox()
        self.resource.setEditable(True)
        self.resource.setInsertPolicy(QtWidgets.QComboBox.InsertPolicy.NoInsert)
        self.resource.lineEdit().setPlaceholderText("empty = the first Tektronix DPO4000 that VISA finds")
        self.resource.setEditText(p.resource)
        self.ip.textEdited.connect(self._ip_edited)
        self.resource.lineEdit().textChanged.connect(self._resource_changed)
        self._resource_changed(p.resource)
        self.detect_btn = QtWidgets.QPushButton("Detect…")
        self.detect_btn.clicked.connect(self._detect_resources)
        self.test_usb_btn = QtWidgets.QPushButton("Test")
        self.test_usb_btn.clicked.connect(self._test_connection)
        self.resource_row = QtWidgets.QWidget()
        rrow0 = QtWidgets.QHBoxLayout(self.resource_row)
        rrow0.setContentsMargins(0, 0, 0, 0)
        rrow0.addWidget(self.resource, 1)
        rrow0.addWidget(self.detect_btn)
        rrow0.addWidget(self.test_usb_btn)
        self.form.addRow("VISA resource", self.resource_row)
        self.visa_timeout = _spin(1, 600, int(p.timeout_s), 1, 0, " s")
        self.form.addRow("Timeout", self.visa_timeout)
        self.flavour = QtWidgets.QComboBox()
        for key, label in (("auto", "Detect from the file name"), ("sigrok", "sigrok fx2lafw / Hantek's own (stock sample-rate codes)"),
                           ("openhantek", "OpenHantek6022 (its own sample-rate codes)")):
            self.flavour.addItem(label, key)
        self.flavour.setCurrentIndex(max(0, self.flavour.findData(p.firmware_flavour)))
        self.browse = QtWidgets.QPushButton("Browse…")
        self.browse_dir = QtWidgets.QPushButton("Folder…")
        self.browse.clicked.connect(self._browse_file)
        self.browse_dir.clicked.connect(self._browse_folder)
        self.firmware_row = QtWidgets.QWidget()
        row = QtWidgets.QHBoxLayout(self.firmware_row)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.firmware, 1)
        row.addWidget(self.browse)
        row.addWidget(self.browse_dir)
        self.fw_label = QtWidgets.QLabel("FPGA firmware")
        self.form.addRow(self.fw_label, self.firmware_row)
        self.form.addRow("Firmware family", self.flavour)
        self.fps = _spin(0.5, 100.0, float(p.fps), 1.0, 1, " fps")
        self.form.addRow("Frames per second", self.fps)
        self.record = QtWidgets.QCheckBox("Record the frames")
        self.record.setChecked(p.record_frames)
        self.record_fps = _spin(0.1, 100.0, float(p.record_fps), 1.0, 1, " fps")
        self.record_row = QtWidgets.QWidget()
        rrow = QtWidgets.QHBoxLayout(self.record_row)
        rrow.setContentsMargins(0, 0, 0, 0)
        rrow.addWidget(self.record, 1)
        rrow.addWidget(QtWidgets.QLabel("at most"))
        rrow.addWidget(self.record_fps)
        self.form.addRow("Recording", self.record_row)
        self.run_on_connect = QtWidgets.QCheckBox("Start acquiring when connected")
        self.run_on_connect.setChecked(p.run_on_connect)
        self.form.addRow("Run", self.run_on_connect)
        self.stall = _spin(0, 600, int(p.stall_timeout_s), suffix=" s")
        self.form.addRow("Stall timeout", self.stall)
        self.auto_reconnect = QtWidgets.QCheckBox("Reconnect automatically after errors")
        self.auto_reconnect.setChecked(spec.auto_reconnect)
        self.form.addRow("Recovery", self.auto_reconnect)
        self.auto_connect = QtWidgets.QCheckBox("Connect when the application starts")
        self.auto_connect.setChecked(spec.auto_connect)
        self.form.addRow("", self.auto_connect)
        self.seed = _spin(0, 10_000, int((spec.sim or {}).get("seed", 1)))
        self.form.addRow("Seed", self.seed)
        limits = "\n".join(f"{m['label']}: highest input {m['max_input_v']:g} V with a x1 probe" + (" (isolated inputs)" if m["isolated"] else "")
                           for m in SCOPE_MODELS.values())
        self.tip(self.model, f"{limits}\n\n{INSTALL_HINT}\n{DRIVER_HINT}")
        self.tip(self.resource_row, "The VISA resource string of the scope, for example USB0::0x0699::0x0410::C000000::INSTR (USB, USBTMC) or "
                                    "TCPIP0::192.168.1.20::INSTR (Ethernet, VXI-11). Empty: the first Tektronix DPO4000 that PyVISA lists "
                                    "(a scope on Ethernet is not listed: give its IP address).")
        self.tip(self.ip_row, "The scope's IP address (on the scope: Utility > Utility Page > I/O > Ethernet Network Settings). It sets the VISA "
                              "resource below to TCPIP0::<address>::INSTR (VXI-11); PyVISA with pyvisa-py or a VISA library must be installed. "
                              "Test asks the scope for its identity.")
        self.test_btn.setToolTip("Ask the scope at this address (or VISA resource) for its identity (*IDN?); nothing else is sent.")
        self.test_usb_btn.setToolTip(self.test_btn.toolTip())
        self.tip(self.visa_mode, "How the application reaches the scope. Ethernet: type its IP address - nothing else to install than PyVISA with "
                                 "pyvisa-py. USB: the VISA resource of the scope; Windows needs a USBTMC driver (TekVISA, NI-VISA or Keysight IO "
                                 "Libraries). Automatic: the first Tektronix DPO / MSO4000 that VISA lists - USB only, a scope on Ethernet is "
                                 "not listed.")
        self.detect_btn.setToolTip("List the USB and LAN instruments VISA can see and what they answer to *IDN?")
        self.tip(self.visa_timeout, "How long to wait for the scope. A waveform of a long record needs 10 s or more (the driver never uses "
                                    "less than 10 s).")
        self.tip(self.link, "Native USB: the application talks to the scope itself (WinUSB driver, installed with Zadig; nothing to pip "
                            "install). The vds1022 package: the scope is driven by florentbr's Python package, which needs pyusb and a libusb "
                            "driver (OWON's libusb0 driver works).")
        self.tip(self.flavour, "Which firmware the file is: they use different sample-rate codes, so the scope must be told. The default reads "
                               "it from the file name (fx2lafw-... = sigrok, dso6022... = OpenHantek6022). Unknown names are treated as sigrok's, "
                               "which is also what Hantek's own firmware uses.")
        self.tip(self.fps, "How many frames per second the application asks the scope for. The scope itself may deliver fewer at slow timebases.")
        self.tip(self.record_row, "Frames are written to a recording at most this often; roll-mode data is always recorded.")
        self.record_fps.setToolTip(self.record_row.toolTip())
        self.record.setToolTip(self.record_row.toolTip())
        self.tip(self.run_on_connect, "Off: connecting leaves the acquisition in the run state saved with the source.")
        self.tip(self.stall, "Flag the scope as stalled when a free-running acquisition delivers no frame for this long (0 = off).")
        self.tip(self.seed, "Seed of the simulated signals' noise.")
        self.record.toggled.connect(self.record_fps.setEnabled)
        self.record_fps.setEnabled(p.record_frames)
        self.firmware.textChanged.connect(self._check_firmware)
        self.model.currentIndexChanged.connect(self._model_changed)
        self.link.currentIndexChanged.connect(self._model_changed)
        self.visa_mode.currentIndexChanged.connect(self._visa_mode_changed)
        self._model_changed()
        if not spec.simulated:
            self.setMinimumWidth(520)
        if spec.simulated:                                     # a simulated scope has no model, firmware, USB link or watchdog
            for w in (self.model, self.firmware_row, self.flavour, self.link, self.visa_mode, self.ip_row, self.resource_row, self.visa_timeout,
                      self.fps, self.record_row, self.run_on_connect, self.stall, self.auto_reconnect, self.auto_connect):
                self.form.setRowVisible(w, False)
        else:
            self.form.setRowVisible(self.seed, False)

    def _is_visa(self) -> bool:
        return SCOPE_MODELS.get(self.model.currentData(), {}).get("family") == "visa"

    def _ip_edited(self, text: str) -> None:
        """Typing an address sets the VISA resource (TCPIP0::<address>::INSTR); emptying it empties a resource of that kind (a USB one stays)."""
        resource = tek_dpo4000.lan_resource(text)
        if resource or tek_dpo4000.lan_host(self.resource.currentText()):
            self.resource.setEditText(resource)

    def _resource_changed(self, text: str) -> None:
        """A VISA resource of the Ethernet kind shows its address in the IP field (another resource leaves the field as it is)."""
        host = tek_dpo4000.lan_host(text)
        if host and host != self.ip.text().strip():
            self.ip.setText(host)                                   # (setText does not send textEdited: no loop)

    def _visa_mode_changed(self, *_a) -> None:
        """Automatic / Ethernet / USB: Ethernet builds the resource from the IP field, USB gives the resource field back what it held."""
        mode = self.visa_mode.currentData()
        current = self.resource.currentText()
        if mode == "lan" and not tek_dpo4000.lan_host(current):
            self._usb_text = current
            self.resource.setEditText(tek_dpo4000.lan_resource(self.ip.text()))
        elif mode != "lan" and tek_dpo4000.lan_host(current):
            self.resource.setEditText(self._usb_text)
        self._model_changed()

    def _test_connection(self) -> None:
        """Ask the scope at the address / resource for its identity (*IDN?) and say what came back."""
        resource = _port_value(self.resource) if self.resource.currentText().strip() else ""
        if not resource:
            QtWidgets.QMessageBox.information(self, "VISA", "Enter the scope's IP address (or a VISA resource) first, then press Test.")
            return
        QtWidgets.QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            idn = tek_dpo4000.identify(resource)
        except Exception as exc:
            QtWidgets.QApplication.restoreOverrideCursor()
            QtWidgets.QMessageBox.warning(self, "VISA", f"{exc}\n\n{getattr(exc, 'hint', '')}")
            return
        QtWidgets.QApplication.restoreOverrideCursor()
        if tek_dpo4000.is_tek_4000(idn):
            QtWidgets.QMessageBox.information(self, "VISA", f"✔ {resource} answers:\n{idn}")
        else:
            QtWidgets.QMessageBox.warning(self, "VISA", f"{resource} answers, but it is not a Tektronix DPO / MSO4000:\n{idn or '(empty)'}")

    def _detect_resources(self) -> None:
        """Ask VISA for the USB and LAN instruments and what each answers; the Tektronix scopes are marked."""
        QtWidgets.QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            found = tek_dpo4000.list_resources()
        except Exception as exc:
            QtWidgets.QApplication.restoreOverrideCursor()
            QtWidgets.QMessageBox.warning(self, "VISA", f"{exc}\n\n{getattr(exc, 'hint', '')}")
            return
        QtWidgets.QApplication.restoreOverrideCursor()
        keep = self.resource.currentText()
        self.resource.clear()
        for name, idn in found:
            mark = "  ✔ " if tek_dpo4000.is_tek_4000(idn) else "  "
            self.resource.addItem(f"{name}{mark}{idn}".rstrip(), name)
        self.resource.setEditText(keep)
        if not found:
            QtWidgets.QMessageBox.information(self, "VISA", "VISA lists no USB or LAN instrument. " + tek_dpo4000.CONNECT_HINT)
        else:
            tek_idx = next((i for i, (_n, idn) in enumerate(found) if tek_dpo4000.is_tek_4000(idn)), 0)
            self.resource.setCurrentIndex(tek_idx)

    def _is_hantek(self) -> bool:
        return SCOPE_MODELS.get(self.model.currentData(), {}).get("family") == "hantek"

    def _hint(self) -> str:
        return hantek6022.FIRMWARE_HINT if self._is_hantek() else FIRMWARE_HINT

    def _model_changed(self, *_a) -> None:
        """The firmware fields follow the model: OWON wants an FPGA file for its Python package, a Hantek an FX2 firmware that this
        application loads itself."""
        hantek = self._is_hantek()
        visa = self._is_visa()
        self.fw_label.setText("Firmware" if hantek else "FPGA firmware")
        new_default = default_firmware("hantek" if hantek else "owon")
        if self.firmware.text().strip() in ("", self._fw_default):             # still the default: follow the model
            self.firmware.setText(new_default)
        self._fw_default = new_default
        self.firmware.setPlaceholderText(new_default or "folder or file with the firmware")
        if not self.spec.simulated:
            self.form.setRowVisible(self.flavour, hantek)
            self.form.setRowVisible(self.link, not hantek and not visa)
            self.form.setRowVisible(self.firmware_row, not visa)
            mode = self.visa_mode.currentData()
            self.form.setRowVisible(self.visa_mode, visa)
            self.form.setRowVisible(self.ip_row, visa and mode == "lan")
            self.form.setRowVisible(self.resource_row, visa and mode == "usb")
            self.form.setRowVisible(self.visa_timeout, visa)
        limits = "\n".join(f"{m['label']}: highest input {m['max_input_v']:g} V with a x1 probe" + (" (isolated inputs)" if m["isolated"] else "")
                           for m in SCOPE_MODELS.values())
        native = self.link.currentData() != "package"
        self.tip(self.model, f"{limits}\n\n" + (tek_dpo4000.INSTALL_HINT + "\n" + tek_dpo4000.CONNECT_HINT if visa else
                                                hantek6022.DRIVER_HINT if hantek else owon_native.DRIVER_HINT if native
                                                else f"{INSTALL_HINT}\n{DRIVER_HINT}"))
        self.tip(self.firmware_row, self._hint())
        self.browse.setToolTip("Choose the firmware file.\n" + self._hint())
        self.browse_dir.setToolTip("Choose a folder that holds the firmware files.\n" + self._hint())
        self._check_firmware()

    def _browse_file(self) -> None:
        start = self.firmware.text().strip()
        hantek = self._is_hantek()
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, "Hantek 6022 firmware file" if hantek else "OWON FPGA firmware file", start if Path(start).exists() else "",
            "Firmware (*.fw *.hex *.ihx *.bin);;All files (*)" if hantek else "Firmware (*.bin);;All files (*)")
        if path:
            self.firmware.setText(path)

    def _browse_folder(self) -> None:
        start = self.firmware.text().strip()
        path = QtWidgets.QFileDialog.getExistingDirectory(
            self, "Folder with the Hantek 6022 firmware" if self._is_hantek() else "Folder with the OWON FPGA firmware",
            start if Path(start).is_dir() else "")
        if path:
            self.firmware.setText(path)

    def _check_firmware(self) -> None:
        """A path that does not exist is marked (the scope cannot start without its firmware); an empty one is allowed."""
        text = self.firmware.text().strip()
        bad = bool(text) and not Path(text).exists()
        self.firmware.setStyleSheet(f"border:1px solid {ERR};" if bad else "")
        self.firmware.setToolTip(("This file or folder does not exist.\n\n" if bad else "") + self._hint())

    def result_spec(self) -> SourceSpec:
        s = self.spec
        old = s.scope()
        s.name, s.color = self.name_edit.text().strip() or s.name, self.color_btn.color
        if s.simulated:
            if self.seed.value() != int((s.sim or {}).get("seed", 1)):
                s.sim = {**(s.sim or {}), "seed": self.seed.value()}
            s.params = old.to_dict()
            return s
        s.auto_reconnect, s.auto_connect = self.auto_reconnect.isChecked(), self.auto_connect.isChecked()
        fw = self.firmware.text().strip()
        mode = self.visa_mode.currentData()
        if not self._is_visa():
            resource = old.resource                                             # (the other scopes have none)
        elif mode == "auto":
            resource = ""
        elif mode == "lan":
            resource = tek_dpo4000.lan_resource(self.ip.text())
        else:
            resource = _port_value(self.resource) if self.resource.currentText().strip() else ""
        s.params = dataclasses.replace(old, model=self.model.currentData(), firmware="" if fw == self._fw_default else fw,
                                       resource=resource, timeout_s=float(self.visa_timeout.value()),
                                       link=self.link.currentData() or "native", firmware_flavour=self.flavour.currentData() or "auto",
                                       fps=round(float(self.fps.value()), 1), record_frames=self.record.isChecked(),
                                       record_fps=round(float(self.record_fps.value()), 1), stall_timeout_s=float(self.stall.value()),
                                       run_on_connect=self.run_on_connect.isChecked()).to_dict()
        return s


class OtiiDialog(_BaseDialog):
    """Qoitech Otii Arc / Arc Pro: through the Otii application, natively on USB (serial or otii_core.exe), or simulated.
    A simulated one has no connection fields."""

    SAMPLE_RATES = (1000, 2000, 4000)

    def __init__(self, parent, spec: SourceSpec) -> None:
        super().__init__(parent, "Otii Arc settings")
        self.spec = spec
        p = spec.otii()
        self.name_row(spec.name, spec.color)
        self.connection = QtWidgets.QComboBox()
        for value in CONNECTIONS:
            self.connection.addItem(CONNECTION_LABELS[value], value)
        self.connection.setCurrentIndex(max(0, self.connection.findData(p.connection)))
        self.form.addRow("Connection", self.connection)
        self.host = QtWidgets.QLineEdit(p.host)
        self.tcp_port = _spin(1, 65535, int(p.port))
        self.tcp_port.setMaximumWidth(90)
        self.conn_row = QtWidgets.QWidget()
        row = QtWidgets.QHBoxLayout(self.conn_row)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.host, 1)
        row.addWidget(QtWidgets.QLabel("port"))
        row.addWidget(self.tcp_port)
        self.form.addRow("Otii application", self.conn_row)
        self.serial_port = QtWidgets.QComboBox()
        self.serial_port.setEditable(True)
        detect = QtWidgets.QPushButton("Detect")
        detect.clicked.connect(lambda: (self._fill_arc_ports(_port_value(self.serial_port)), self.announce_ports(self.serial_port)))
        self.serial_row = QtWidgets.QWidget()
        srow = QtWidgets.QHBoxLayout(self.serial_row)
        srow.setContentsMargins(0, 0, 0, 0)
        srow.addWidget(self.serial_port, 1)
        srow.addWidget(detect)
        self.form.addRow("Arc serial port", self.serial_row)
        self._fill_arc_ports(p.serial_port)
        self.serial_port.lineEdit().setPlaceholderText("empty = the first Arc found")
        self.core_exe = QtWidgets.QLineEdit(p.core_exe)
        self.core_exe.setPlaceholderText("empty = the OTII_CORE_EXE variable, then the usual install path")
        browse = QtWidgets.QPushButton("Browse…")
        browse.clicked.connect(self._browse_core)
        self.core_row = QtWidgets.QWidget()
        crow = QtWidgets.QHBoxLayout(self.core_row)
        crow.setContentsMargins(0, 0, 0, 0)
        crow.addWidget(self.core_exe, 1)
        crow.addWidget(browse)
        self.form.addRow("otii_core.exe", self.core_row)
        self.device = QtWidgets.QLineEdit(p.device)
        self.device.setPlaceholderText("empty = the first Arc found")
        self.form.addRow("Arc name contains", self.device)
        self.voltage = _spin(OTII_MIN_V, OTII_MAX_V, float(p.main_voltage_v), 0.1, 2, " V")
        self.form.addRow("Output voltage", self.voltage)
        self.max_current = _spin(0.001, OTII_MAX_A, float(p.max_current_a), 0.1, 3, " A")
        self.form.addRow("Max current", self.max_current)
        self.rate = QtWidgets.QComboBox()
        for r in sorted(set(self.SAMPLE_RATES) | {int(p.samplerate)}):
            self.rate.addItem(f"{r} Sa/s", r)
        self.rate.setCurrentIndex(self.rate.findData(int(p.samplerate)))
        self.form.addRow("Sample rate", self.rate)
        self.range = QtWidgets.QComboBox()
        self.range.addItem("Automatic", "auto")
        self.range.addItem("High range only", "high")
        self.range.setCurrentIndex(max(0, self.range.findData(p.range_mode)))
        self.form.addRow("Range", self.range)
        self.power_on = QtWidgets.QCheckBox("Switch the output on when connecting")
        self.power_on.setChecked(p.power_on_start)
        self.form.addRow("Output", self.power_on)
        self.power_off = QtWidgets.QCheckBox("Switch the output off when disconnecting")
        self.power_off.setChecked(p.power_off_on_stop)
        self.form.addRow("", self.power_off)
        self.auto_reconnect = QtWidgets.QCheckBox("Reconnect automatically after errors")
        self.auto_reconnect.setChecked(spec.auto_reconnect)
        self.form.addRow("Recovery", self.auto_reconnect)
        self.auto_connect = QtWidgets.QCheckBox("Connect when the application starts")
        self.auto_connect.setChecked(spec.auto_connect)
        self.form.addRow("", self.auto_connect)
        self.tip(self.connection, "How the Arc is driven:\n"
                                  "· through the Otii desktop application (TCP; it must run, logged in, with an Automation Toolbox licence),\n"
                                  "· natively on the Arc's own USB serial port (Otii 2 firmware), or\n"
                                  "· natively through Qoitech's headless otii_core.exe (Otii 3 firmware).\n"
                                  "The native connections need neither the desktop application nor a licence. 'Detect automatically' uses the "
                                  "serial port when one is present and otii_core.exe otherwise.")
        self.tip(self.host, "Otii must be running, logged in, with an Automation Toolbox licence reserved and its TCP server enabled;\n"
                            "the Python client is `pip install otii-tcp-client`.")
        self.tip(self.serial_port, "The Arc's own USB serial (COM) port, spoken directly (no Otii application). Leave empty to use the first "
                                   "Arc found. A fw 3.x device is served by the otii_core.exe connection instead.")
        self.tip(self.core_exe, "Qoitech's headless Otii 3 core, part of every Otii 3 installation (resources\\otii_core.exe).\n"
                                "Leave empty to use the OTII_CORE_EXE variable, then the usual install locations.")
        self.tip(self.device, "Only needed when several Arcs are connected: the first one whose name contains this text is used.")
        self.tip(self.voltage, "Output voltage of the Arc (0.5 to 5 V; the unit's own supply limits what it can reach).")
        self.tip(self.max_current, "Current limit of the output.")
        self.tip(self.rate, "Current samples per second the Arc records (the application and otii_core paths). The direct serial path is fixed "
                            "at 4000 Sa/s; Otii cannot stream live, so the application path delivers data in short batches.")
        self.tip(self.range, "Automatic ranging, or the high current range only (no range switching).")
        self.tip(self.power_on, "Connecting never switches the output on unless this is ticked.")
        self.tip(self.power_off, "Off: the output is left as it is when the source is disconnected.")
        self.uart_log = QtWidgets.QCheckBox("Capture the target's UART log")
        self.uart_log.setChecked(bool(p.uart_log))
        self.uart_baud = QtWidgets.QComboBox()
        self.uart_baud.setEditable(True)
        for b in (9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600):
            self.uart_baud.addItem(str(b), b)
        bi = self.uart_baud.findData(int(p.uart_baudrate))
        if bi >= 0:
            self.uart_baud.setCurrentIndex(bi)
        else:
            self.uart_baud.setEditText(str(int(p.uart_baudrate)))
        self.uart_row = QtWidgets.QWidget()
        urow = QtWidgets.QHBoxLayout(self.uart_row)
        urow.setContentsMargins(0, 0, 0, 0)
        urow.addWidget(self.uart_log, 1)
        urow.addWidget(QtWidgets.QLabel("baud"))
        urow.addWidget(self.uart_baud)
        self.form.addRow("UART log", self.uart_row)
        self.tip(self.uart_log, "Record the UART on the Arc's expansion header as text lines and show it in the UART Logs "
                                "panel, time-aligned with the current trace. This needs a native connection (direct Arc serial, "
                                "or otii_core.exe); the Otii application's API cannot read its UART log.")
        self.tip(self.uart_baud, "Baud rate of the target's UART. The Arc's own default is 230400; 115200 is the most "
                                 "common setting. Set it to whatever the firmware under test prints at.")
        self.connection.currentIndexChanged.connect(self._connection_changed)
        if spec.simulated:                                     # a simulated Arc has no connection, rate, limit or recovery
            for w in (self.connection, self.conn_row, self.serial_row, self.core_row, self.device, self.max_current, self.rate,
                      self.power_off, self.auto_reconnect, self.auto_connect, self.uart_row):
                self.form.setRowVisible(w, False)
        else:
            self._connection_changed()

    def _fill_arc_ports(self, current: str) -> None:
        self.serial_port.clear()
        seen = set()
        for port in arc_ports():
            seen.add(port)
            self.serial_port.addItem(f"{port}  —  Otii Arc (likely)", port)
        for d in serial_ports():
            if d["device"] not in seen:
                self.serial_port.addItem(f"{d['device']}  —  {d['description']}", d["device"])
        i = self.serial_port.findData(current)
        if i >= 0:
            self.serial_port.setCurrentIndex(i)
        else:
            self.serial_port.setCurrentIndex(-1)                  # nothing chosen yet: leave it to auto-detection
            if current:
                self.serial_port.setEditText(current)

    def _browse_core(self) -> None:
        start = self.core_exe.text().strip()
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "otii_core.exe",
                                                        str(Path(start).parent) if start else "",
                                                        "Programs (*.exe);;All files (*)")
        if path:
            self.core_exe.setText(path)

    def _connection_changed(self) -> None:
        """Show only the fields the chosen connection uses."""
        mode = self.connection.currentData()
        show = self.form.setRowVisible
        show(self.conn_row, mode == CONNECTION_APP)
        show(self.serial_row, mode in (CONNECTION_AUTO, CONNECTION_ARC))
        show(self.core_row, mode in (CONNECTION_AUTO, CONNECTION_CORE))
        show(self.uart_row, mode != CONNECTION_APP)      # the application's API exposes no UART log

    def result_spec(self) -> SourceSpec:
        s = self.spec
        old = s.otii()
        s.name, s.color = self.name_edit.text().strip() or s.name, self.color_btn.color
        if not s.simulated:
            s.auto_reconnect, s.auto_connect = self.auto_reconnect.isChecked(), self.auto_connect.isChecked()
        s.params = OtiiParams(
            connection=self.connection.currentData(), host=self.host.text().strip() or old.host, port=self.tcp_port.value(),
            device=self.device.text().strip(), serial_port=_port_value(self.serial_port), core_exe=self.core_exe.text().strip(),
            project_dir=old.project_dir,
            main_voltage_v=round(float(self.voltage.value()), 3), max_current_a=round(float(self.max_current.value()), 4),
            samplerate=int(self.rate.currentData()), range_mode=self.range.currentData(),
            power_on_start=self.power_on.isChecked(), power_off_on_stop=self.power_off.isChecked(),
            stall_timeout_s=old.stall_timeout_s,
            uart_log=self.uart_log.isChecked(), uart_baudrate=self._uart_baud_value(old),
            uart_eol=old.uart_eol, uart_encoding=old.uart_encoding, uart_strip_ansi=old.uart_strip_ansi).to_dict()
        return s

    def _uart_baud_value(self, old: OtiiParams) -> int:
        try:
            return max(50, min(5_250_000, int(str(self.uart_baud.currentText()).strip())))
        except (TypeError, ValueError):
            return int(old.uart_baudrate)


class SimDialog(_BaseDialog):
    """Simulated PPK2 / UART (testing and demos without hardware)."""

    def __init__(self, parent, spec: SourceSpec) -> None:
        super().__init__(parent, "Simulated source")
        self.spec = spec
        sp = spec.sim_params()
        self.name_row(spec.name, spec.color)
        self.seed = _spin(0, 10_000, sp.seed)
        self.form.addRow("Seed", self.seed)
        self.sleep = _spin(0.1, 5000, sp.sleep_ua, 0.5, 2, " µA")
        self.active = _spin(0.1, 500, sp.active_ma, 0.5, 2, " mA")
        self.period = _spin(0.05, 120, sp.period_s, 0.1, 2, " s")
        self.active_ms = _spin(1, 5000, sp.active_ms, 5, 1, " ms")
        self.noise = _spin(0, 50, sp.noise_pct, 0.5, 1, " %")
        for label, w in (("Sleep current", self.sleep), ("Active current", self.active), ("Wake period", self.period),
                         ("Active duration", self.active_ms), ("Noise", self.noise)):
            self.form.addRow(label, w)
        if spec.kind == KIND_PPK2:
            self.rate = _spin(1000, 100_000, int(sp.rate_hz), 1000, suffix=" Sa/s")
            self.form.addRow("Sample rate", self.rate)
        self.latency = _spin(0, 50, sp.uart_latency_ms, 0.5, 1, " ms")
        self.form.addRow("UART latency", self.latency)
        self.f_disc = QtWidgets.QCheckBox("Disconnect at 5 s for 3 s")
        self.f_drop = QtWidgets.QCheckBox("Silently drop 30,000 samples at 8 s" if spec.kind == KIND_PPK2 else "Garbled bytes at 6 s")
        self.f_delay = QtWidgets.QCheckBox("Stall delivery for 1 s at 12 s")
        kinds = {f["kind"] for f in sp.faults}
        self.f_disc.setChecked("disconnect" in kinds)
        self.f_drop.setChecked(bool(kinds & {"drop", "garbage"}))
        self.f_delay.setChecked("delay" in kinds)
        self.form.addRow("Faults", self.f_disc)
        self.form.addRow("", self.f_drop)
        if spec.kind == KIND_PPK2:
            self.form.addRow("", self.f_delay)
        self.tip(self.seed, "A simulated PPK2 and UART with the same seed and wake period describe the same firmware,\n"
                            "so their log lines and current bursts line up on the shared timeline.")

    def result_spec(self) -> SourceSpec:
        s = self.spec
        s.name, s.color = self.name_edit.text().strip() or s.name, self.color_btn.color
        old = s.sim_params()
        faults = []
        if self.f_disc.isChecked():
            faults.append({"kind": "disconnect", "at_s": 5.0, "duration_s": 3.0})
        if self.f_drop.isChecked():
            faults.append({"kind": "drop", "at_s": 8.0, "samples": 30000} if s.kind == KIND_PPK2 else {"kind": "garbage", "at_s": 6.0})
        if self.f_delay.isChecked() and s.kind == KIND_PPK2:
            faults.append({"kind": "delay", "at_s": 12.0, "duration_s": 1.0})
        old.seed, old.sleep_ua, old.active_ma = self.seed.value(), self.sleep.value(), self.active.value()
        old.period_s, old.active_ms, old.noise_pct = self.period.value(), self.active_ms.value(), self.noise.value()
        old.uart_latency_ms, old.faults = self.latency.value(), faults
        if s.kind == KIND_PPK2:
            old.rate_hz = float(self.rate.value())
        s.sim = old.to_dict()
        return s


class LuxProbeDialog(_BaseDialog):
    """A LuxProbe: where its pictures come from (the camera is chosen here, in the settings), how it is asked to take them and how often they are
    analysed. A simulated one has no camera: it photographs the virtual panel, with noise, glare and a scanned display to choose."""

    RESOLUTIONS = (("Automatic (the camera's own)", "0x0"), ("640 x 480", "640x480"), ("1280 x 720", "1280x720"), ("1920 x 1080", "1920x1080"))

    def __init__(self, parent, spec: SourceSpec) -> None:
        super().__init__(parent, "LuxProbe settings")
        self.spec = spec
        p = spec.luxprobe()
        self.name_row(spec.name, spec.color)
        self.rows = []
        if spec.simulated:
            sim = spec.sim or {}
            self.sim_fps = _spin(1, 30, int(sim.get("fps", 10)), suffix=" fps")
            self.sim_noise = _spin(0.0, 20.0, float(sim.get("noise", 2.5)), 0.5, 1)
            self.sim_glare = _spin(0.0, 1.0, float(sim.get("glare", 0.0)), 0.1, 1)
            self.sim_mux = QtWidgets.QCheckBox("Scanned display (only half of the digits are lit in each picture)")
            self.sim_mux.setChecked(bool(sim.get("mux", True)))
            self.form.addRow("Picture rate", self.sim_fps)
            self.form.addRow("Noise", self.sim_noise)
            self.form.addRow("Reflection", self.sim_glare)
            self.form.addRow("Display", self.sim_mux)
            self.tip(self.sim_noise, "Grey levels of noise in every picture of the virtual camera.")
            self.tip(self.sim_glare, "Strength of a reflected lamp on the panel (0 = none).")
        else:
            self.backend = QtWidgets.QComboBox()
            for key, label in LUXPROBE_BACKENDS.items():
                self.backend.addItem(label, key)
            self.backend.setCurrentIndex(max(0, self.backend.findData(p.backend)))
            self.form.addRow("Source", self.backend)
            self.camera = QtWidgets.QComboBox()
            self.camera.setEditable(True)
            self.refresh_btn = QtWidgets.QPushButton("Refresh")
            self.browse_btn = QtWidgets.QPushButton("Browse…")
            self.camera_row = QtWidgets.QWidget()
            row = QtWidgets.QHBoxLayout(self.camera_row)
            row.setContentsMargins(0, 0, 0, 0)
            row.addWidget(self.camera, 1)
            row.addWidget(self.refresh_btn)
            row.addWidget(self.browse_btn)
            self.form.addRow("Camera", self.camera_row)
            self.size = QtWidgets.QComboBox()
            for label, wh in self.RESOLUTIONS:
                self.size.addItem(label, wh)
            self.size.setCurrentIndex(max(0, self.size.findData(f"{int(p.width)}x{int(p.height)}")))
            self.form.addRow("Picture size", self.size)
            self.fps = _spin(0, 120, int(p.fps), suffix=" fps")
            self.fps.setSpecialValueText("Automatic")
            self.form.addRow("Frame rate", self.fps)
            self.lock = QtWidgets.QCheckBox("Lock exposure and white balance")
            self.lock.setChecked(p.lock_exposure)
            self.exposure = _spin(0.0, 1000.0, float(p.exposure), 1.0, 1, " ms")
            self.exposure.setSpecialValueText("Keep the camera's")
            row2 = QtWidgets.QHBoxLayout()
            row2.addWidget(self.lock)
            row2.addWidget(self.exposure)
            self.form.addRow("Light", row2)
            self.lock.toggled.connect(self.exposure.setEnabled)
            self.exposure.setEnabled(p.lock_exposure)
            self.stall = _spin(1, 600, int(p.stall_timeout_s), suffix=" s")
            self.form.addRow("Stall timeout", self.stall)
            self.backend.currentIndexChanged.connect(self._backend_changed)
            self.refresh_btn.clicked.connect(self._fill_cameras)
            self.browse_btn.clicked.connect(self._browse)
            self._backend_changed(initial=p.camera)
            self.tip(self.backend, "Camera (Qt): any camera the system lists, no extra package. Camera (OpenCV): needs opencv-python-headless; also network streams.\n"
                                   "Picture or video file: a photograph (to set a profile up without the hardware), a folder of pictures or a video (needs OpenCV).")
            self.tip(self.camera_row, "The cameras are only listed here, never opened until the LuxProbe is connected.\nOpenCV: the camera's index (0, 1 ...) or a stream address.")
            self.tip(self.lock, "A scanned display or a lamp looks different every time the camera adjusts: fixing the exposure and white balance keeps the pictures alike.")
        self.hz = _spin(1.0, 60.0, float(probe_config(spec).process_hz), 1.0, 1, " Hz")
        self.form.addRow("Analysis rate", self.hz)
        self.tip(self.hz, "How many pictures a second are analysed (the video on the panel shows every picture the camera delivers).")
        self.auto_reconnect = QtWidgets.QCheckBox("Reconnect automatically after errors")
        self.auto_reconnect.setChecked(spec.auto_reconnect)
        self.form.addRow("Recovery", self.auto_reconnect)
        self.auto_connect = QtWidgets.QCheckBox("Connect when the application starts")
        self.auto_connect.setChecked(spec.auto_connect)
        self.form.addRow("", self.auto_connect)

    # ---- the camera list
    def _backend_changed(self, *_a, initial: Optional[str] = None) -> None:
        key = self.backend.currentData()
        keep = initial if initial is not None else self.camera.currentText()
        self.browse_btn.setVisible(key == "file")
        self.refresh_btn.setVisible(key == "qt")
        self.size.setEnabled(key != "file")
        self.fps.setEnabled(True)
        self.camera.clear()
        self.camera.lineEdit().setPlaceholderText({"qt": "The default camera", "opencv": "Index (0, 1 ...) or a stream address", "file": "A picture, a folder or a video file"}[key])
        if key == "qt":
            self._fill_cameras(select=keep)                                      # (says how many cameras it found)
        elif key == "opencv":
            for i in range(4):
                self.camera.addItem(str(i), str(i))
            self.camera.setEditText(keep or "0")
        else:
            self.camera.setEditText(keep)

    def _fill_cameras(self, *_a, select: Optional[str] = None) -> None:
        importlib.import_module("..devices.luxprobe_sources", __package__)       # (registers the camera sources)
        from ..luxprobe import list_cameras
        keep = select if isinstance(select, str) else self.camera.currentData() or self.camera.currentText()
        self.camera.clear()
        for cam in list_cameras():
            if cam["kind"] == "qt":
                self.camera.addItem(cam["name"], cam["id"])
        i = self.camera.findData(keep)
        if i >= 0:
            self.camera.setCurrentIndex(i)
        else:
            self.camera.setEditText(keep or "")
        n = self.camera.count()
        self.camera.lineEdit().setPlaceholderText(f"{n} camera{'s' if n != 1 else ''} found - choose one" if n else "No camera found - plug one in and press Refresh")

    def _browse(self) -> None:
        path, _f = QtWidgets.QFileDialog.getOpenFileName(self, "Picture or video", "", "Pictures and videos (*.png *.jpg *.jpeg *.bmp *.mp4 *.avi *.mov *.mkv);;All files (*)")
        if path:
            self.camera.setEditText(path)

    def result_spec(self) -> SourceSpec:
        s = self.spec
        old = s.luxprobe()
        s.name, s.color = self.name_edit.text().strip() or s.name, self.color_btn.color
        s.auto_reconnect, s.auto_connect = self.auto_reconnect.isChecked(), self.auto_connect.isChecked()
        cfg = probe_config(s)
        cfg.process_hz = float(self.hz.value())
        if s.simulated:
            s.sim = dict(s.sim or {}, fps=int(self.sim_fps.value()), noise=float(self.sim_noise.value()), glare=float(self.sim_glare.value()),
                         mux=self.sim_mux.isChecked())
            old.probe = cfg.to_dict()
            s.params = old.to_dict()
            return s
        w, h = (int(v) for v in str(self.size.currentData()).split("x"))
        camera = self.camera.currentData() if (self.camera.currentIndex() >= 0 and self.camera.currentText() == self.camera.itemText(self.camera.currentIndex())) \
            else self.camera.currentText().strip()
        s.params = LuxProbeParams(backend=self.backend.currentData(), camera=str(camera or ""), width=int(w), height=int(h), fps=float(self.fps.value()),
                                  lock_exposure=self.lock.isChecked(), exposure=float(self.exposure.value()), stall_timeout_s=float(self.stall.value()),
                                  probe=cfg.to_dict()).to_dict()
        return s


def edit_source_dialog(parent, spec: SourceSpec) -> Optional[SourceSpec]:
    cls = (OtiiDialog if spec.kind == KIND_OTII else AttenuatorDialog if spec.kind == KIND_ATT
           else FuncGenDialog if spec.kind == KIND_AWG
           else ChamberDialog if spec.kind == KIND_CHAMBER else ScopeDialog if spec.kind == KIND_SCOPE
           else LuxProbeDialog if spec.kind == KIND_LUXPROBE
           else InstrumentDialog if spec.kind in INSTRUMENT_KINDS
           else SimDialog if spec.simulated
           else Ppk2Dialog if spec.kind == KIND_PPK2 else UartDialog)
    dlg = cls(parent, spec)
    if dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted:
        return dlg.result_spec()
    return None


# ----------------------------------------------------------------------- rules
class RuleDialog(_BaseDialog):
    def __init__(self, parent, rule: PatternRule, source_ids: List[str], session=None) -> None:
        super().__init__(parent, "Pattern rule")
        self.rule = rule
        self.name_edit = QtWidgets.QLineEdit(rule.name)
        self.form.addRow("Name", self.name_edit)
        self.pattern = QtWidgets.QLineEdit(rule.pattern)
        self.form.addRow("Pattern", self.pattern)
        self.regex = QtWidgets.QCheckBox("Regular expression (named groups are kept as event data)")
        self.regex.setChecked(rule.regex)
        self.case = QtWidgets.QCheckBox("Case sensitive")
        self.case.setChecked(rule.case)
        self.form.addRow("", self.regex)
        self.form.addRow("", self.case)
        self.color = ColorButton(rule.color)
        self.form.addRow("Colour", self.color)
        self.sources = QtWidgets.QListWidget()
        self.sources.setMaximumHeight(80)
        for sid in source_ids:
            it = QtWidgets.QListWidgetItem(session.source_name(sid) if session else sid)
            it.setData(Qt.ItemDataRole.UserRole, sid)
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(Qt.CheckState.Checked if rule.source_ids is None or sid in rule.source_ids else Qt.CheckState.Unchecked)
            self.sources.addItem(it)
        self.form.addRow("Sources", self.sources)
        self.status = QtWidgets.QLabel("")
        self.form.addRow("", self.status)
        self.pattern.textChanged.connect(self._validate)
        self.regex.toggled.connect(self._validate)
        self._validate()

    def _validate(self) -> None:
        ok = True
        if self.regex.isChecked():
            try:
                re.compile(self.pattern.text())
            except re.error as exc:
                self.status.setText(f'<span style="color:#ff5c7a">Invalid regex: {exc}</span>')
                ok = False
        if ok:
            self.status.setText("")
        self.buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Ok).setEnabled(ok and bool(self.pattern.text()))

    def result_rule(self) -> PatternRule:
        r = self.rule
        r.name, r.pattern = self.name_edit.text().strip() or r.pattern[:20], self.pattern.text()
        r.regex, r.case, r.color = self.regex.isChecked(), self.case.isChecked(), self.color.color
        chosen = [self.sources.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.sources.count())
                  if self.sources.item(i).checkState() == Qt.CheckState.Checked]
        r.source_ids = None if len(chosen) == self.sources.count() else chosen
        return r


def edit_rule_dialog(parent, rule: PatternRule, source_ids: List[str], session=None) -> Optional[PatternRule]:
    dlg = RuleDialog(parent, rule, source_ids, session)
    if dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted:
        return dlg.result_rule()
    return None


class RulesDialog(QtWidgets.QDialog):
    """UART pattern rules: add / edit / remove / enable, rescan the current log."""

    def __init__(self, parent, ctx) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.setWindowTitle("UART event rules")
        self.resize(560, 380)
        self.rules: List[PatternRule] = [PatternRule.from_dict(r.to_dict()) for r in ctx.rules]
        lay = QtWidgets.QVBoxLayout(self)
        self.table = QtWidgets.QTableWidget(0, 4)
        self.table.setToolTip("Matching UART lines become events: highlighted in the log, drawn on charts and "
                              "usable as correlation references.")
        self.table.setHorizontalHeaderLabels(["On", "Name", "Pattern", "Sources"])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.verticalHeader().setVisible(False)
        self.table.itemChanged.connect(self._toggled)
        lay.addWidget(self.table, 1)
        row = QtWidgets.QHBoxLayout()
        for text, fn in (("Add…", self._add), ("Edit…", self._edit), ("Remove", self._remove)):
            b = QtWidgets.QPushButton(text)
            b.clicked.connect(fn)
            row.addWidget(b)
        row.addStretch(1)
        rescan = QtWidgets.QPushButton("Re-scan live log now")
        rescan.setToolTip("Rules apply to new lines automatically; this re-evaluates lines already received.")
        rescan.clicked.connect(self._rescan)
        row.addWidget(rescan)
        lay.addLayout(row)
        bb = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self._fill()

    def _fill(self) -> None:
        self.table.blockSignals(True)
        self.table.setRowCount(len(self.rules))
        for i, r in enumerate(self.rules):
            chk = QtWidgets.QTableWidgetItem()
            chk.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            chk.setCheckState(Qt.CheckState.Checked if r.enabled else Qt.CheckState.Unchecked)
            self.table.setItem(i, 0, chk)
            name = QtWidgets.QTableWidgetItem(r.name)
            name.setForeground(QtGui.QBrush(QtGui.QColor(r.color)))
            self.table.setItem(i, 1, name)
            self.table.setItem(i, 2, QtWidgets.QTableWidgetItem(("re: " if r.regex else "") + r.pattern))
            src = "all" if r.source_ids is None else ", ".join(self.ctx.live.source_name(s) for s in r.source_ids)
            self.table.setItem(i, 3, QtWidgets.QTableWidgetItem(src))
        self.table.blockSignals(False)

    def _toggled(self, item) -> None:
        if item.column() == 0 and 0 <= item.row() < len(self.rules):
            self.rules[item.row()].enabled = item.checkState() == Qt.CheckState.Checked

    def _add(self) -> None:
        r = edit_rule_dialog(self, PatternRule("rule", ""), self.ctx.live.uart_ids(), self.ctx.live)
        if r:
            self.rules.append(r)
            self._fill()

    def _edit(self) -> None:
        i = self.table.currentRow()
        if 0 <= i < len(self.rules):
            r = edit_rule_dialog(self, self.rules[i], self.ctx.live.uart_ids(), self.ctx.live)
            if r:
                self.rules[i] = r
                self._fill()

    def _remove(self) -> None:
        i = self.table.currentRow()
        if 0 <= i < len(self.rules):
            del self.rules[i]
            self._fill()

    def _ok(self) -> None:
        self.ctx.set_rules(self.rules)
        self.accept()

    def _rescan(self) -> None:
        self.ctx.set_rules(self.rules)
        from ..core.events import KIND_PATTERN
        live = self.ctx.live
        live.events.clear([KIND_PATTERN])
        n = 0
        for ev in self.ctx.manager.rule_engine.scan(live.log):
            live.events.add(ev)
            n += 1
        QtWidgets.QMessageBox.information(self, "Re-scan", f"{n} event(s) found in the lines currently held in memory.")


# ------------------------------------------------------------------ sync groups
class SyncGroupsDialog(QtWidgets.QDialog):
    def __init__(self, parent, bus) -> None:
        super().__init__(parent)
        self.bus = bus
        self.setWindowTitle("Sync groups")
        self.resize(480, 300)
        lay = QtWidgets.QVBoxLayout(self)
        lay.addWidget(QtWidgets.QLabel(
            "Panels set to the same group share what is ticked here. Which traces/UART sources take part is decided by "
            "each panel's own source selection."))
        self.table = QtWidgets.QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["Group", "Zoom / pan", "Cursor", "Selection"])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.verticalHeader().setVisible(False)
        lay.addWidget(self.table, 1)
        self._groups = {n: SyncGroup(n, g.link_range, g.link_cursor, g.link_selection) for n, g in bus.groups.items()}
        self._fill()
        row = QtWidgets.QHBoxLayout()
        add = QtWidgets.QPushButton("Add group")
        add.clicked.connect(self._add)
        rm = QtWidgets.QPushButton("Remove selected")
        rm.clicked.connect(self._remove)
        row.addWidget(add)
        row.addWidget(rm)
        row.addStretch(1)
        lay.addLayout(row)
        bb = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def _fill(self) -> None:
        self.table.setRowCount(len(self._groups))
        for i, (n, g) in enumerate(self._groups.items()):
            it = QtWidgets.QTableWidgetItem(n)
            it.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            self.table.setItem(i, 0, it)
            for c, val in enumerate((g.link_range, g.link_cursor, g.link_selection), 1):
                ck = QtWidgets.QTableWidgetItem()
                ck.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
                ck.setCheckState(Qt.CheckState.Checked if val else Qt.CheckState.Unchecked)
                self.table.setItem(i, c, ck)

    def _collect(self) -> None:
        for i, n in enumerate(list(self._groups)):
            g = self._groups[n]
            g.link_range = self.table.item(i, 1).checkState() == Qt.CheckState.Checked
            g.link_cursor = self.table.item(i, 2).checkState() == Qt.CheckState.Checked
            g.link_selection = self.table.item(i, 3).checkState() == Qt.CheckState.Checked

    def _add(self) -> None:
        self._collect()
        name, ok = QtWidgets.QInputDialog.getText(self, "New sync group", "Name:")
        name = name.strip()
        if ok and name and name not in self._groups:
            self._groups[name] = SyncGroup(name)
            self._fill()

    def _remove(self) -> None:
        self._collect()
        i = self.table.currentRow()
        if i >= 0:
            name = self.table.item(i, 0).text()
            self._groups.pop(name, None)
            self._fill()

    def _ok(self) -> None:
        self._collect()
        self.bus.set_groups(self._groups)
        self.accept()


# ---------------------------------------------------------------- event import
class ImportEventsDialog(_BaseDialog):
    def __init__(self, parent, path: str) -> None:
        super().__init__(parent, "Import external events")
        self.path = path
        self.form.addRow("File", QtWidgets.QLabel(path))
        self.unit = QtWidgets.QComboBox()
        for u in ("s", "ms", "us", "ns"):
            self.unit.addItem(u)
        self.form.addRow("Time unit", self.unit)
        self.base = QtWidgets.QComboBox()
        self.base.addItem("Seconds on this session's timeline", "session")
        self.base.addItem("Wall-clock (Unix epoch)", "epoch")
        self.form.addRow("Time base", self.base)
        self.offset = _spin(-1e6, 1e6, 0.0, 0.001, 6, " s")
        self.form.addRow("Alignment offset", self.offset)
        self.label = QtWidgets.QLineEdit("external")
        self.form.addRow("Source label", self.label)
        self.tip(self.unit, "CSV columns: time, label[, channel[, level 0/1]] - a header row is optional.")

    def events(self, clock):
        return import_events_csv(self.path, time_unit=self.unit.currentText(), time_base=self.base.currentData(),
                                 offset_s=self.offset.value(), clock=clock, source_id=self.label.text() or "external")


SHORTCUTS_HTML = """
<h3>Keyboard shortcuts</h3>
<table cellpadding="3">
<tr><td colspan="2"><b>Chart (click it first)</b></td></tr>
<tr><td>F</td><td>Fit all data</td></tr>
<tr><td>Y / L</td><td>Auto-Y / logarithmic current axis</td></tr>
<tr><td>Space</td><td>Freeze / resume the display</td></tr>
<tr><td>← →</td><td>Pan by 20 % of the view</td></tr>
<tr><td>+ / −</td><td>Zoom in / out (around the cursor)</td></tr>
<tr><td>Mouse wheel / Ctrl+wheel</td><td>Zoom time / zoom current</td></tr>
<tr><td>Drag / Shift+drag</td><td>Pan / select a time window</td></tr>
<tr><td>Click</td><td>Select a time: find the nearest UART lines</td></tr>
<tr><td>Double-click</td><td>Fit all data</td></tr>
<tr><td>M</td><td>Add a marker at the cursor</td></tr>
<tr><td>Esc</td><td>Clear selection</td></tr>
<tr><td>Ctrl+C</td><td>Copy the time under the cursor</td></tr>
<tr><td>Right-click</td><td>Context menu (markers, annotations, export, …)</td></tr>
<tr><td colspan="2"><b>UART log</b></td></tr>
<tr><td>Ctrl+F</td><td>Focus the filter box</td></tr>
<tr><td>F3 / Shift+F3</td><td>Next / previous match</td></tr>
<tr><td colspan="2"><b>Scripts (Tools &gt; Scripts)</b></td></tr>
<tr><td>F5 / Shift+F5</td><td>Run / stop the script</td></tr>
<tr><td>Ctrl+S / Ctrl+Shift+S / Ctrl+Shift+O</td><td>Save / save as / open a script file</td></tr>
<tr><td>Tab / Shift+Tab</td><td>Indent / dedent the selection</td></tr>
<tr><td>Ctrl+/</td><td>Comment / uncomment the lines</td></tr>
<tr><td>Ctrl+F</td><td>Find in the script</td></tr>
<tr><td>Ctrl+wheel, Ctrl+plus / minus / 0</td><td>Text size</td></tr>
<tr><td colspan="2"><b>Application</b></td></tr>
<tr><td>Ctrl+T / Ctrl+W</td><td>New tab / close tab</td></tr>
<tr><td>F2</td><td>Rename tab</td></tr>
<tr><td>Ctrl+Alt+C / Ctrl+Alt+S</td><td>Copy / save the image of the focused card</td></tr>
<tr><td>T / A / R</td><td>Chart annotation tools: text, arrow, ruler (Esc leaves the tool)</td></tr>
<tr><td>Ctrl+Shift+C / Ctrl+Shift+D</td><td>Connect / disconnect all sources</td></tr>
<tr><td>Ctrl+R / Ctrl+Shift+R</td><td>Start / stop recording</td></tr>
<tr><td>Ctrl+Shift+P</td><td>Pause / resume recording</td></tr>
<tr><td>Ctrl+O</td><td>Open a recording</td></tr>
<tr><td>Space (playback bar focused)</td><td>Play / pause</td></tr>
</table>
"""
