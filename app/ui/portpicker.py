"""Serial-port picker used by "Detect PPK2 devices" and "Detect UART ports".

A table (tick, port, what it is, USB id, serial number, baud, name) with a filter, select all / none, a refresh button and
an empty state. Ports are only listed - never opened.
"""
from __future__ import annotations

from typing import Callable, Dict, List

from PyQt6 import QtCore, QtGui, QtWidgets

from . import theme

Qt = QtCore.Qt
BAUDS = (1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600, 1000000, 2000000)
COLS = ["", "Port", "Device", "USB ID", "Serial number", "Baud", "Name"]


class PortPickerDialog(QtWidgets.QDialog):
    def __init__(self, parent, title: str, intro: str, lister: Callable[[], List[Dict]], *, uart: bool,
                 names: Callable[[int], str], configured: Callable[[], set], details: str = "") -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumSize(780, 420)
        self.resize(900, 520)
        self._lister, self._uart, self._names, self._configured = lister, uart, names, configured
        self._ports: List[Dict] = []
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(14, 10, 14, 12)
        lay.setSpacing(8)
        intro_l = QtWidgets.QLabel(intro)
        intro_l.setWordWrap(True)
        intro_l.setProperty("dim", True)
        intro_l.setSizePolicy(QtWidgets.QSizePolicy.Policy.Preferred, QtWidgets.QSizePolicy.Policy.Maximum)
        if details:
            intro_l.setToolTip(details)
        lay.addWidget(intro_l)

        bar = QtWidgets.QHBoxLayout()
        self.filter = QtWidgets.QLineEdit()
        self.filter.setPlaceholderText("Filter ports…")
        self.filter.setClearButtonEnabled(True)
        self.filter.textChanged.connect(self._apply_filter)
        bar.addWidget(self.filter, 1)
        self.show_virtual = QtWidgets.QCheckBox("Show Bluetooth / virtual ports")
        self.show_virtual.toggled.connect(self._apply_filter)
        self.show_virtual.setVisible(uart)
        bar.addWidget(self.show_virtual)
        for text, slot in (("Select all", lambda: self._set_all(True)), ("None", lambda: self._set_all(False)),
                           ("Refresh", self.refresh)):
            b = QtWidgets.QPushButton(text)
            b.clicked.connect(lambda _=False, f=slot: f())
            bar.addWidget(b)
        lay.addLayout(bar)

        self.table = QtWidgets.QTableWidget(0, len(COLS))
        self.table.setHorizontalHeaderLabels(COLS)
        self.table.horizontalHeaderItem(6).setToolTip("Double-click a name to change it")
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.DoubleClicked)
        self.table.verticalHeader().setDefaultSectionSize(34)
        hh = self.table.horizontalHeader()
        hh.setStretchLastSection(True)
        hh.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(0, 34)
        hh.setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.Stretch)
        for c, w in ((1, 78), (3, 96), (4, 130), (5, 110), (6, 150)):
            hh.setSectionResizeMode(c, QtWidgets.QHeaderView.ResizeMode.Interactive)
            self.table.setColumnWidth(c, w)
        if not uart:
            self.table.setColumnHidden(5, True)
        self.table.itemChanged.connect(lambda *_: self._update_ok())
        lay.addWidget(self.table, 1)
        self.empty = QtWidgets.QLabel("")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setWordWrap(True)
        self.empty.setProperty("dim", True)
        lay.addWidget(self.empty, 1)                       # (takes the table's place when there is nothing to list)

        foot = QtWidgets.QHBoxLayout()
        self.connect_now = QtWidgets.QCheckBox("Connect the new sources now")
        self.connect_now.setChecked(True)
        foot.addWidget(self.connect_now)
        foot.addStretch(1)
        self.count = QtWidgets.QLabel("")
        self.count.setProperty("dim", True)
        foot.addWidget(self.count)
        self.bb = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        self.ok = self.bb.addButton("Add selected", QtWidgets.QDialogButtonBox.ButtonRole.AcceptRole)
        self.bb.accepted.connect(self.accept)
        self.bb.rejected.connect(self.reject)
        foot.addWidget(self.bb)
        lay.addLayout(foot)
        self.refresh()

    # ------------------------------------------------------------------ data
    def refresh(self) -> None:
        keep = {p["device"] for p in self.checked_ports()}
        known = self._configured()
        self._ports = [p for p in self._lister() if p["device"] not in known]
        self.table.blockSignals(True)
        self.table.setRowCount(0)
        for p in self._ports:
            r = self.table.rowCount()
            self.table.insertRow(r)
            chk = QtWidgets.QTableWidgetItem()
            chk.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            on = p["device"] in keep or (not keep and self._default_checked(p))
            chk.setCheckState(Qt.CheckState.Checked if on else Qt.CheckState.Unchecked)
            chk.setData(Qt.ItemDataRole.UserRole, p)
            self.table.setItem(r, 0, chk)
            self._cell(r, 1, p["device"], bold=True)
            desc = (p.get("description") or "").replace(f"({p['device']})", "").strip()
            note = p.get("note") or ""
            tag = ("Bluetooth (virtual)" if "bluetooth" in note.lower() else "virtual / on-board") if note else                 (self._matched(p) if not self._uart else "")
            item = self._cell(r, 2, desc + (f"   ·  {tag}" if tag else ""))
            item.setToolTip(note or desc)
            if note:
                item.setForeground(QtGui.QBrush(QtGui.QColor(theme.ORANGE)))
            vid, pid = p.get("vid"), p.get("pid")
            self._cell(r, 3, f"{vid:04X}:{pid:04X}" if vid is not None and pid is not None else "—")
            self._cell(r, 4, p.get("serial_number") or "—")
            if self._uart:
                combo = QtWidgets.QComboBox()
                combo.setEditable(True)
                for b in BAUDS:
                    combo.addItem(str(b))
                combo.setCurrentText("115200")
                self.table.setCellWidget(r, 5, combo)
            name = QtWidgets.QTableWidgetItem(self._names(r))
            name.setFlags(name.flags() | Qt.ItemFlag.ItemIsEditable)
            self.table.setItem(r, 6, name)
        self.table.blockSignals(False)
        self._apply_filter()

    @staticmethod
    def _matched(p: Dict) -> str:
        return {"ppk2_api": "recognised by the PPK2 library", "nordic-vid": "Nordic USB device"}.get(p.get("matched_by", ""), "")

    def _default_checked(self, p: Dict) -> bool:
        if self._uart:
            return not p.get("note") and sum(1 for q in self._ports if not q.get("note")) <= 3
        return p.get("matched_by") == "ppk2_api" or len(self._ports) == 1

    def _cell(self, r: int, c: int, text: str, bold: bool = False) -> QtWidgets.QTableWidgetItem:
        it = QtWidgets.QTableWidgetItem(text)
        it.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
        if bold:
            f = it.font()
            f.setBold(True)
            it.setFont(f)
        self.table.setItem(r, c, it)
        return it

    # ------------------------------------------------------------------ view
    def _apply_filter(self, *_a) -> None:
        text = self.filter.text().strip().lower()
        shown = 0
        for r in range(self.table.rowCount()):
            p = self.table.item(r, 0).data(Qt.ItemDataRole.UserRole)
            hay = " ".join(str(p.get(k) or "") for k in ("device", "description", "serial_number")).lower()
            hide = (text and text not in hay) or (self._uart and p.get("note") and not self.show_virtual.isChecked())
            self.table.setRowHidden(r, bool(hide))
            shown += 0 if hide else 1
        if not self._ports:
            self.empty.setText("No serial ports found.\n\nPlug in the device or adapter, check its driver, and press Refresh."
                               if self._uart else
                               "No PPK2 found.\n\nCheck the USB cable (the data port, not only the DUT side), that no other program "
                               "(e.g. nRF Connect Power Profiler) has the port open, and that the driver is installed; then press Refresh.")
        elif shown == 0:
            self.empty.setText("Nothing matches the filter - tick “Show Bluetooth / virtual ports” or clear the filter."
                               if self._uart else "Nothing matches the filter.")
        else:
            self.empty.setText("")
        self.empty.setVisible(bool(self.empty.text()))
        self.table.setVisible(shown > 0)
        self._update_ok()

    def _set_all(self, on: bool) -> None:
        self.table.blockSignals(True)
        for r in range(self.table.rowCount()):
            if not self.table.isRowHidden(r):
                self.table.item(r, 0).setCheckState(Qt.CheckState.Checked if on else Qt.CheckState.Unchecked)
        self.table.blockSignals(False)
        self._update_ok()

    def _update_ok(self) -> None:
        n = len(self.checked_ports())
        self.ok.setEnabled(n > 0)
        self.count.setText(f"{n} selected" if self._ports else "")

    # ------------------------------------------------------------------ result
    def checked_ports(self) -> List[Dict]:
        out = []
        for r in range(self.table.rowCount()):
            it = self.table.item(r, 0)
            if it is not None and it.checkState() == Qt.CheckState.Checked and not self.table.isRowHidden(r):
                p = dict(it.data(Qt.ItemDataRole.UserRole))
                p["name"] = (self.table.item(r, 6).text().strip() if self.table.item(r, 6) else "") or p["device"]
                if self._uart:
                    w = self.table.cellWidget(r, 5)
                    try:
                        p["baud"] = max(1, int(w.currentText().strip()))
                    except (ValueError, AttributeError):
                        p["baud"] = 115200
                out.append(p)
        return out
