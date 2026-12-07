"""Battery Model panel: the library, a model's parameters and curves with where each number came from, and manual editing.

Built-in models are read-only (duplicate one to change it). Editing a value of a user model marks it ``manual``; the original source
text is kept in the note so the history of a number is never lost.
"""
from __future__ import annotations

import re
from typing import List, Optional, Tuple

from PyQt6 import QtCore, QtGui, QtWidgets

from ...battery.checks import check_model
from ...battery.model import KIND_MANUAL, PARAM_SPECS, BatteryModel, CapacityPoint, DischargeCurve, TempCurve, now_stamp
from .. import theme
from ..battery_ctl import controller
from ..context import AppContext
from ..widgets import ElidedLabel
from .base import Panel
from .battery_common import KIND_COLORS, LEVEL_COLORS, kind_item

Qt = QtCore.Qt


def parse_points(text: str) -> List[Tuple[float, float]]:
    """Pairs of numbers from pasted text: one pair per line, separated by tab, comma, semicolon or spaces (a decimal comma is accepted
    when the separator is a tab or semicolon)."""
    out: List[Tuple[float, float]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        sep = r"[\t;]+" if ("\t" in line or ";" in line) else r"[,\s]+"
        parts = [p for p in re.split(sep, line) if p.strip()]
        nums = []
        for p in parts:
            try:
                nums.append(float(p.strip().replace(",", ".")))
            except ValueError:
                nums = []
                break
        if len(nums) >= 2:
            out.append((nums[0], nums[1]))
    return out


class CurveEditDialog(QtWidgets.QDialog):
    """Edit one curve: its current (and temperature) and its points; points can be pasted from a spreadsheet."""

    def __init__(self, title: str, x_label: str, y_label: str, current_ma: float, temp_c: Optional[float],
                 points: List[Tuple[float, float]], parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumSize(420, 480)
        lay = QtWidgets.QVBoxLayout(self)
        form = QtWidgets.QFormLayout()
        self.current = QtWidgets.QDoubleSpinBox()
        self.current.setRange(1e-6, 1e5)
        self.current.setDecimals(4)
        self.current.setSuffix(" mA")
        self.current.setValue(current_ma or 1.0)
        form.addRow("Discharge current", self.current)
        self.temp = QtWidgets.QDoubleSpinBox()
        self.temp.setRange(-80, 150)
        self.temp.setDecimals(1)
        self.temp.setSuffix(" °C")
        self.temp.setValue(23.0 if temp_c is None else temp_c)
        if temp_c is not None:
            form.addRow("Temperature", self.temp)
        lay.addLayout(form)
        self.table = QtWidgets.QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels([x_label, y_label])
        self.table.horizontalHeader().setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.Stretch)
        lay.addWidget(self.table, 1)
        for x, y in points:
            self._add(x, y)
        row = QtWidgets.QHBoxLayout()
        for text, fn in (("Add row", lambda: self._add(0.0, 0.0)), ("Delete row", self._delete), ("Paste from clipboard", self._paste)):
            b = QtWidgets.QPushButton(text)
            b.clicked.connect(lambda _=False, f=fn: f())
            row.addWidget(b)
        row.addStretch(1)
        lay.addLayout(row)
        self.msg = QtWidgets.QLabel("")
        self.msg.setStyleSheet(f"color:{theme.ERR};")
        lay.addWidget(self.msg)
        bb = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def _add(self, x: float, y: float) -> None:
        r = self.table.rowCount()
        self.table.insertRow(r)
        self.table.setItem(r, 0, QtWidgets.QTableWidgetItem(f"{x:g}"))
        self.table.setItem(r, 1, QtWidgets.QTableWidgetItem(f"{y:g}"))

    def _delete(self) -> None:
        for r in sorted({i.row() for i in self.table.selectedIndexes()}, reverse=True):
            self.table.removeRow(r)

    def _paste(self) -> None:
        pts = parse_points(QtWidgets.QApplication.clipboard().text())
        if not pts:
            self.msg.setText("The clipboard holds no pairs of numbers (one pair per line).")
            return
        self.table.setRowCount(0)
        for x, y in pts:
            self._add(x, y)
        self.msg.setText(f"Pasted {len(pts)} points.")

    def points(self) -> List[Tuple[float, float]]:
        out = []
        for r in range(self.table.rowCount()):
            try:
                out.append((float(self.table.item(r, 0).text().replace(",", ".")), float(self.table.item(r, 1).text().replace(",", "."))))
            except (ValueError, AttributeError):
                raise ValueError(f"Row {r + 1} is not a pair of numbers.")
        return sorted(out)

    def _ok(self) -> None:
        try:
            pts = self.points()
        except ValueError as exc:
            self.msg.setText(str(exc))
            return
        if len(pts) < 2:
            self.msg.setText("A curve needs at least two points (a discharge curve at least four).")
            return
        self.accept()


class NewBatteryDialog(QtWidgets.QDialog):
    """A model entered by hand: the three numbers every model needs; curves and the rest are added afterwards."""

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("New battery model")
        form = QtWidgets.QFormLayout(self)
        self.name = QtWidgets.QLineEdit()
        self.name.setPlaceholderText("e.g. Maker XYZ123")
        self.cap = QtWidgets.QDoubleSpinBox()
        self.cap.setRange(0.01, 1e6)
        self.cap.setValue(1000)
        self.cap.setSuffix(" mAh")
        self.vnom = QtWidgets.QDoubleSpinBox()
        self.vnom.setRange(0.5, 60)
        self.vnom.setValue(3.0)
        self.vnom.setSuffix(" V")
        self.cut = QtWidgets.QDoubleSpinBox()
        self.cut.setRange(0.1, 60)
        self.cut.setValue(2.0)
        self.cut.setSuffix(" V")
        form.addRow("Name", self.name)
        form.addRow("Nominal capacity", self.cap)
        form.addRow("Nominal voltage", self.vnom)
        form.addRow("Cut-off voltage", self.cut)
        hint = QtWidgets.QLabel("Without discharge curves the voltage follows a generic curve and the runtime estimate is marked low "
                                "confidence. Add curves in the Curves tab, or import the datasheet.")
        hint.setWordWrap(True)
        hint.setProperty("dim", True)
        form.addRow(hint)
        bb = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        form.addRow(bb)

    def _ok(self) -> None:
        if not self.name.text().strip():
            self.name.setFocus()
            return
        if self.cut.value() >= self.vnom.value():
            QtWidgets.QMessageBox.warning(self, "New battery", "The cut-off voltage must be below the nominal voltage.")
            return
        self.accept()


def new_manual_model(parent: QtWidgets.QWidget, ctl) -> Optional[BatteryModel]:
    """Ask for the three numbers every model needs and add a user model (draft); None when cancelled."""
    d = NewBatteryDialog(parent)
    if d.exec() != QtWidgets.QDialog.DialogCode.Accepted:
        return None
    name = d.name.text().strip()
    m = BatteryModel(id=ctl.library.new_id(name), name=name, created=now_stamp(), notes=["Entered by hand."])
    m.set("capacity_mah", d.cap.value(), kind=KIND_MANUAL, source="entered by user")
    m.set("v_nominal", d.vnom.value(), kind=KIND_MANUAL, source="entered by user")
    m.set("cutoff_v", d.cut.value(), kind=KIND_MANUAL, source="entered by user")
    saved = ctl.library.save(m)
    ctl.library_changed()
    return saved


def import_model_file(parent: QtWidgets.QWidget, ctl) -> Optional[BatteryModel]:
    """Read a model exported from here (or written by hand); it is added as a draft until the user approves it."""
    path, _ = QtWidgets.QFileDialog.getOpenFileName(parent, "Import battery model", "", "Battery model (*.json)")
    if not path:
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            m = BatteryModel.from_json(fh.read())
    except (OSError, ValueError, KeyError, TypeError) as exc:
        QtWidgets.QMessageBox.warning(parent, "Import battery model", f"Cannot read the file: {exc}")
        return None
    m.id = ctl.library.new_id(m.id)
    m.approved = False                                    # a file from elsewhere is a draft until the user has looked at it
    saved = ctl.library.save(m)
    ctl.library_changed()
    return saved


class BatteryLibraryDialog(QtWidgets.QDialog):
    """The battery model library as a modal: every model, its parameters and curves with their provenance, editing of user models."""

    def __init__(self, ctx: AppContext, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Battery model library")
        self.resize(1040, 700)
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(8, 8, 8, 8)
        self.panel = BatteryModelPanel(ctx)
        lay.addWidget(self.panel, 1)
        row = QtWidgets.QHBoxLayout()
        imp = QtWidgets.QPushButton("Import a datasheet…")
        imp.clicked.connect(self._import_datasheet)
        close = QtWidgets.QPushButton("Close")
        close.clicked.connect(self.accept)
        row.addWidget(imp)
        row.addStretch(1)
        row.addWidget(close)
        lay.addLayout(row)
        self.ctx = ctx

    def _import_datasheet(self) -> None:
        from .battery_import_dialog import open_import
        open_import(self, self.ctx)

    def done(self, r: int) -> None:
        self.panel.cleanup()
        super().done(r)


class BatteryModelPanel(Panel):
    panel_type = "battery_model"
    default_title = "Battery Model"
    has_header = False

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        self.ctl = controller(ctx)
        self.lib = self.ctl.library
        self.view_id: str = str(self.ctl.cfg["model"])
        self._loading = False
        split = QtWidgets.QSplitter(Qt.Orientation.Horizontal)
        self._root.addWidget(split, 1)

        left = QtWidgets.QWidget()
        ll = QtWidgets.QVBoxLayout(left)
        ll.setContentsMargins(10, 6, 4, 8)
        self.list = QtWidgets.QListWidget()
        self.list.currentItemChanged.connect(self._list_changed)
        self.list.itemDoubleClicked.connect(lambda _i: self._use())
        ll.addWidget(self.list, 1)
        b_new = QtWidgets.QPushButton("New…")
        b_new.setToolTip("A model entered by hand")
        b_new.clicked.connect(self._new)
        ll.addWidget(b_new)
        split.addWidget(left)

        right = QtWidgets.QWidget()
        rl = QtWidgets.QVBoxLayout(right)
        rl.setContentsMargins(4, 6, 12, 8)
        rl.setSpacing(6)
        self.name_lbl = ElidedLabel("")
        self.name_lbl.setProperty("title", True)
        self.sub = ElidedLabel("")
        self.sub.setProperty("dim", True)
        self.quality = QtWidgets.QLabel("")
        self.quality.setTextFormat(Qt.TextFormat.RichText)
        self.banner = QtWidgets.QLabel("")
        self.banner.setWordWrap(True)
        for w in (self.name_lbl, self.sub, self.quality, self.banner):
            rl.addWidget(w)
        row = QtWidgets.QHBoxLayout()
        self.b_use = QtWidgets.QPushButton("Use for simulation")
        self.b_use.setProperty("kind", "start")
        self.b_use.clicked.connect(self._use)
        self.b_dup = QtWidgets.QPushButton("Duplicate")
        self.b_dup.clicked.connect(self._duplicate)
        self.b_del = QtWidgets.QPushButton("Delete")
        self.b_del.clicked.connect(self._delete)
        self.b_exp = QtWidgets.QPushButton("Export…")
        self.b_exp.clicked.connect(self._export)
        self.b_imp = QtWidgets.QPushButton("Import file…")
        self.b_imp.clicked.connect(self._import)
        self.b_approve = QtWidgets.QPushButton("Mark as approved")
        self.b_approve.setToolTip("Confirm that you checked this model against its datasheet")
        self.b_approve.clicked.connect(self._approve)
        for w in (self.b_use, self.b_dup, self.b_del, self.b_exp, self.b_imp, self.b_approve):
            row.addWidget(w)
        row.addStretch(1)
        rl.addLayout(row)

        self.tabs = QtWidgets.QTabWidget()
        rl.addWidget(self.tabs, 1)
        self.params = QtWidgets.QTableWidget(0, 5)
        self.params.setHorizontalHeaderLabels(["Parameter", "Value", "Unit", "Data", "Source"])
        self.params.verticalHeader().setVisible(False)
        self.params.horizontalHeader().setStretchLastSection(True)
        self.params.setColumnWidth(0, 230)
        self.params.setColumnWidth(1, 90)
        self.params.setColumnWidth(2, 60)
        self.params.setColumnWidth(3, 100)
        self.params.itemChanged.connect(self._param_edited)
        self.tabs.addTab(self.params, "Parameters")

        curves = QtWidgets.QWidget()
        cl = QtWidgets.QVBoxLayout(curves)
        cl.setContentsMargins(0, 6, 0, 0)
        self.dc = self._curve_table(["Current (mA)", "Temp (°C)", "Points", "To cut-off (mAh)", "Data", "Source"])
        self.tc = self._curve_table(["Current (mA)", "Points", "From (°C)", "To (°C)", "Data", "Source"])
        self.cap_t = self._curve_table(["Temperature (°C)", "Capacity factor", "Data", "Source"])
        cl.addWidget(QtWidgets.QLabel("Discharge curves (voltage against capacity)"))
        cl.addWidget(self.dc)
        cl.addLayout(self._buttons(self._add_dc, self._edit_dc, self._del_dc))
        cl.addWidget(QtWidgets.QLabel("Stable-phase voltage against temperature"))
        cl.addWidget(self.tc)
        cl.addLayout(self._buttons(self._add_tc, self._edit_tc, self._del_tc))
        cl.addWidget(QtWidgets.QLabel("Capacity against temperature (when the datasheet gives it)"))
        cl.addWidget(self.cap_t)
        cl.addLayout(self._buttons(self._add_cap, None, self._del_cap))
        self.tabs.addTab(self.scroll_body(curves), "Curves")

        checks = QtWidgets.QWidget()
        kl = QtWidgets.QVBoxLayout(checks)
        kl.setContentsMargins(0, 6, 0, 0)
        self.b_check = QtWidgets.QPushButton("Run checks")
        self.b_check.setToolTip("Simulate the model against its own curves and the datasheet's nominal capacity")
        self.b_check.clicked.connect(self._run_checks)
        self.checks = QtWidgets.QListWidget()
        kl.addWidget(self.b_check, 0, Qt.AlignmentFlag.AlignLeft)
        kl.addWidget(self.checks, 1)
        self.tabs.addTab(checks, "Checks")
        split.addWidget(right)
        split.setSizes([210, 700])
        self.ctl.changed.connect(self._refresh_all)
        self._refresh_all()

    # ------------------------------------------------------------------ helpers
    def _curve_table(self, headers: List[str]) -> QtWidgets.QTableWidget:
        t = QtWidgets.QTableWidget(0, len(headers))
        t.setHorizontalHeaderLabels(headers)
        t.verticalHeader().setVisible(False)
        t.horizontalHeader().setStretchLastSection(True)
        t.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        t.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        t.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        t.setMinimumHeight(90)
        return t

    def _buttons(self, add, edit, delete) -> QtWidgets.QHBoxLayout:
        row = QtWidgets.QHBoxLayout()
        self._edit_buttons = getattr(self, "_edit_buttons", [])
        for text, fn in (("Add…", add), ("Edit…", edit), ("Delete", delete)):
            if fn is None:
                continue
            b = QtWidgets.QPushButton(text)
            b.clicked.connect(lambda _=False, f=fn: f())
            row.addWidget(b)
            self._edit_buttons.append(b)
        row.addStretch(1)
        return row

    def model(self) -> Optional[BatteryModel]:
        return self.lib.get(self.view_id)

    @property
    def editable(self) -> bool:
        m = self.model()
        return m is not None and not m.builtin

    def _save(self, m: BatteryModel) -> None:
        self.lib.save(m)
        self.ctl.library_changed()

    # ------------------------------------------------------------------ list / header
    def _refresh_all(self) -> None:
        self._loading = True
        cur = self.view_id
        self.list.clear()
        for m in self.lib.all():
            it = QtWidgets.QListWidgetItem(("▶ " if m.id == self.ctl.cfg["model"] else "   ") + m.name + ("" if m.builtin else ("" if m.approved else "  (draft)")))
            it.setData(Qt.ItemDataRole.UserRole, m.id)
            it.setToolTip("Built-in" if m.builtin else "User model" + ("" if m.approved else " — not yet approved"))
            self.list.addItem(it)
            if m.id == cur:
                self.list.setCurrentItem(it)
        if self.list.currentItem() is None and self.list.count():
            self.list.setCurrentRow(0)
            self.view_id = self.list.currentItem().data(Qt.ItemDataRole.UserRole)
        self._loading = False
        self._show_model()

    def _list_changed(self, item, _prev) -> None:
        if self._loading or item is None:
            return
        self.view_id = item.data(Qt.ItemDataRole.UserRole)
        self._show_model()

    def _show_model(self) -> None:
        m = self.model()
        self._loading = True
        editable = self.editable
        self.b_use.setEnabled(m is not None)
        self.b_dup.setEnabled(m is not None)
        self.b_del.setEnabled(editable)
        self.b_exp.setEnabled(m is not None)
        self.b_approve.setVisible(editable and not (m and m.approved))
        for b in getattr(self, "_edit_buttons", []):
            b.setEnabled(editable)
        if m is None:
            self.name_lbl.setText("No battery model")
            self.sub.setText("")
            self.quality.setText("")
            self.banner.setText("")
            for t in (self.params, self.dc, self.tc, self.cap_t):
                t.setRowCount(0)
            self._loading = False
            return
        self.name_lbl.setText(m.name)
        self.sub.setText(" · ".join(x for x in (m.manufacturer, m.part_number, m.chemistry, f"from {m.source_file}" if m.source_file else "") if x))
        n = m.kind_counts()
        self.quality.setText("  ".join(f'<span style="color:{KIND_COLORS[k]};">●</span> {n[k]} {lab}' for k, lab in
                                      (("datasheet", "datasheet"), ("graph", "from graphs"), ("estimated", "estimated"), ("manual", "manual")) if n[k]))
        if m.builtin:
            self.banner.setText("Built-in model: read-only. Duplicate it to change values or curves.")
        elif not m.approved:
            self.banner.setText("Draft: not yet approved. Check it against the datasheet, then mark it as approved.")
        else:
            self.banner.setText("")
        self.banner.setStyleSheet(f"color:{theme.ORANGE};")
        self._fill_params(m)
        self._fill_curves(m)
        self._fill_checks(m, run=False)
        self._loading = False

    def _fill_params(self, m: BatteryModel) -> None:
        eff = m.effective_params()
        self.params.setRowCount(len(PARAM_SPECS))
        editable = self.editable
        for r, spec in enumerate(PARAM_SPECS):
            v = eff.get(spec.key)
            name = QtWidgets.QTableWidgetItem(spec.label + (" *" if spec.required else ""))
            name.setToolTip(spec.help or spec.label)
            name.setData(Qt.ItemDataRole.UserRole, spec.key)
            name.setFlags(name.flags() & ~Qt.ItemFlag.ItemIsEditable)
            val = QtWidgets.QTableWidgetItem("" if v is None else f"{v.value:g}")
            if v is None and spec.required:
                val.setBackground(QtGui.QColor(theme.ERR).darker(300))
                val.setToolTip("Required")
            if not editable:
                val.setFlags(val.flags() & ~Qt.ItemFlag.ItemIsEditable)
            unit = QtWidgets.QTableWidgetItem(spec.unit)
            unit.setFlags(unit.flags() & ~Qt.ItemFlag.ItemIsEditable)
            src = QtWidgets.QTableWidgetItem((v.source + (f" — {v.note}" if v.note else "")) if v else "")
            src.setFlags(src.flags() & ~Qt.ItemFlag.ItemIsEditable)
            src.setToolTip(src.text())
            self.params.setItem(r, 0, name)
            self.params.setItem(r, 1, val)
            self.params.setItem(r, 2, unit)
            self.params.setItem(r, 3, kind_item(v.kind if v else ""))
            self.params.setItem(r, 4, src)

    def _param_edited(self, item: QtWidgets.QTableWidgetItem) -> None:
        if self._loading or item.column() != 1 or not self.editable:
            return
        m = self.model()
        key = self.params.item(item.row(), 0).data(Qt.ItemDataRole.UserRole)
        text = item.text().strip().replace(",", ".")
        if text == "":
            m.params.pop(key, None)
        else:
            try:
                value = float(text)
            except ValueError:
                QtWidgets.QMessageBox.warning(self, "Battery model", f"“{item.text()}” is not a number.")
                self._show_model()
                return
            old = m.params.get(key)
            note = f"was {old.value:g} ({old.kind}: {old.source})" if old else ""
            m.set(key, value, kind=KIND_MANUAL, source="edited by user", note=note)
        m.approved = False
        self._save(m)

    def _fill_curves(self, m: BatteryModel) -> None:
        self.dc.setRowCount(len(m.discharge_curves))
        for r, c in enumerate(m.discharge_curves):
            vals = [f"{c.current_ma:g}", f"{c.temp_c:g}", str(len(c.capacity_mah)), f"{c.end_capacity():.0f}"]
            for k, v in enumerate(vals):
                self.dc.setItem(r, k, QtWidgets.QTableWidgetItem(v))
            self.dc.setItem(r, 4, kind_item(c.kind))
            self.dc.setItem(r, 5, QtWidgets.QTableWidgetItem(c.source))
        self.tc.setRowCount(len(m.voltage_vs_temp))
        for r, c in enumerate(m.voltage_vs_temp):
            vals = [f"{c.current_ma:g}", str(len(c.temp_c)), f"{min(c.temp_c):.0f}", f"{max(c.temp_c):.0f}"]
            for k, v in enumerate(vals):
                self.tc.setItem(r, k, QtWidgets.QTableWidgetItem(v))
            self.tc.setItem(r, 4, kind_item(c.kind))
            self.tc.setItem(r, 5, QtWidgets.QTableWidgetItem(c.source))
        self.cap_t.setRowCount(len(m.capacity_vs_temp))
        for r, c in enumerate(m.capacity_vs_temp):
            self.cap_t.setItem(r, 0, QtWidgets.QTableWidgetItem(f"{c.temp_c:g}"))
            self.cap_t.setItem(r, 1, QtWidgets.QTableWidgetItem(f"{c.factor:.3f}"))
            self.cap_t.setItem(r, 2, kind_item(c.kind))
            self.cap_t.setItem(r, 3, QtWidgets.QTableWidgetItem(c.source))

    def _fill_checks(self, m: BatteryModel, run: bool) -> None:
        self.checks.clear()
        items = [("error", p) for p in m.problems()] + [("info", w) for w in m.warnings()]
        if run:
            items = [(i.level, f"{i.where}: {i.text}") for i in check_model(m)] + [x for x in items if x[0] == "error"]
        for level, text in items:
            it = QtWidgets.QListWidgetItem(("✗ " if level == "error" else "⚠ " if level == "warning" else "• ") + text)
            it.setForeground(QtGui.QBrush(QtGui.QColor(LEVEL_COLORS.get(level, theme.TEXT))))
            self.checks.addItem(it)
        if not items:
            self.checks.addItem("No problems found.")

    def _run_checks(self) -> None:
        m = self.model()
        if m is not None:
            self.tabs.setCurrentIndex(2)
            self._fill_checks(m, run=True)

    # ------------------------------------------------------------------ library actions
    def _use(self) -> None:
        m = self.model()
        if m is None:
            return
        if self.ctl.running:
            QtWidgets.QMessageBox.information(self, "Battery model", "Stop the simulation before changing the battery.")
            return
        bad = m.problems()
        if bad:
            QtWidgets.QMessageBox.warning(self, "Battery model", "This model cannot be simulated yet:\n" + "\n".join(bad))
            return
        self.ctl.select_model(m.id)
        self.ctl.changed.emit()

    def _duplicate(self) -> None:
        m = self.model()
        if m is None:
            return
        name, ok = QtWidgets.QInputDialog.getText(self, "Duplicate battery model", "Name:", text=f"{m.name} (copy)")
        if not ok or not name.strip():
            return
        c = m.copy(self.lib.new_id(name.strip()), name.strip())
        c.approved = False
        c.created = now_stamp()
        c.notes.append(f"Copied from {m.name}.")
        self.view_id = self.lib.save(c).id
        self.ctl.library_changed()

    def _delete(self) -> None:
        m = self.model()
        if m is None or m.builtin:
            return
        if QtWidgets.QMessageBox.question(self, "Delete battery model", f"Delete “{m.name}”? This cannot be undone.") != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        self.lib.delete(m.id)
        self.view_id = ""
        self.ctl.library_changed()

    def _approve(self) -> None:
        m = self.model()
        if m is None or not self.editable:
            return
        bad = m.problems()
        if bad:
            QtWidgets.QMessageBox.warning(self, "Battery model", "Fix these first:\n" + "\n".join(bad))
            return
        m.approved = True
        self._save(m)

    def _new(self) -> None:
        m = new_manual_model(self, self.ctl)
        if m is not None:
            self.view_id = m.id
            self._refresh_all()

    def _export(self) -> None:
        m = self.model()
        if m is None:
            return
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Export battery model", f"{m.id}.json", "Battery model (*.json)")
        if path:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(m.to_json())
            self.ctx.status_message.emit(f"Exported {m.name} to {path}")

    def _import(self) -> None:
        m = import_model_file(self, self.ctl)
        if m is not None:
            self.view_id = m.id
            self._refresh_all()

    # ------------------------------------------------------------------ curve editing
    def _sel(self, table: QtWidgets.QTableWidget) -> int:
        rows = {i.row() for i in table.selectedIndexes()}
        return min(rows) if rows else -1

    def _add_dc(self) -> None:
        m = self.model()
        d = CurveEditDialog("Add discharge curve", "Capacity (mAh)", "Voltage (V)", 1.0, 23.0, [(0, 3.0), (100, 2.9), (500, 2.8), (1000, 2.0)], self)
        if m is not None and d.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            pts = d.points()
            m.discharge_curves.append(DischargeCurve(d.current.value(), d.temp.value(), [p[0] for p in pts], [p[1] for p in pts], KIND_MANUAL, "entered by user"))
            m.approved = False
            self._save(m)

    def _edit_dc(self) -> None:
        m, r = self.model(), self._sel(self.dc)
        if m is None or r < 0:
            return
        c = m.discharge_curves[r]
        d = CurveEditDialog("Edit discharge curve", "Capacity (mAh)", "Voltage (V)", c.current_ma, c.temp_c, list(zip(c.capacity_mah, c.voltage_v)), self)
        if d.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            pts = d.points()
            m.discharge_curves[r] = DischargeCurve(d.current.value(), d.temp.value(), [p[0] for p in pts], [p[1] for p in pts], KIND_MANUAL,
                                                   f"edited by user (was {c.kind}: {c.source})")
            m.approved = False
            self._save(m)

    def _del_dc(self) -> None:
        m, r = self.model(), self._sel(self.dc)
        if m is not None and r >= 0:
            del m.discharge_curves[r]
            m.approved = False
            self._save(m)

    def _add_tc(self) -> None:
        m = self.model()
        d = CurveEditDialog("Add voltage-against-temperature curve", "Temperature (°C)", "Voltage (V)", 1.0, None, [(-20, 2.8), (23, 3.0), (60, 3.0)], self)
        if m is not None and d.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            pts = d.points()
            m.voltage_vs_temp.append(TempCurve(d.current.value(), [p[0] for p in pts], [p[1] for p in pts], KIND_MANUAL, "entered by user"))
            m.approved = False
            self._save(m)

    def _edit_tc(self) -> None:
        m, r = self.model(), self._sel(self.tc)
        if m is None or r < 0:
            return
        c = m.voltage_vs_temp[r]
        d = CurveEditDialog("Edit voltage-against-temperature curve", "Temperature (°C)", "Voltage (V)", c.current_ma, None, list(zip(c.temp_c, c.voltage_v)), self)
        if d.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            pts = d.points()
            m.voltage_vs_temp[r] = TempCurve(d.current.value(), [p[0] for p in pts], [p[1] for p in pts], KIND_MANUAL, f"edited by user (was {c.kind}: {c.source})")
            m.approved = False
            self._save(m)

    def _del_tc(self) -> None:
        m, r = self.model(), self._sel(self.tc)
        if m is not None and r >= 0:
            del m.voltage_vs_temp[r]
            m.approved = False
            self._save(m)

    def _add_cap(self) -> None:
        m = self.model()
        if m is None:
            return
        t, ok = QtWidgets.QInputDialog.getDouble(self, "Capacity against temperature", "Temperature (°C):", 23.0, -80, 150, 1)
        if not ok:
            return
        f, ok = QtWidgets.QInputDialog.getDouble(self, "Capacity against temperature", "Capacity at that temperature, as a fraction of nominal:",
                                                 1.0, 0.01, 2.0, 3)
        if ok:
            m.capacity_vs_temp = sorted([c for c in m.capacity_vs_temp if abs(c.temp_c - t) > 0.05] + [CapacityPoint(t, f, KIND_MANUAL, "entered by user")],
                                        key=lambda c: c.temp_c)
            m.approved = False
            self._save(m)

    def _del_cap(self) -> None:
        m, r = self.model(), self._sel(self.cap_t)
        if m is not None and r >= 0:
            del m.capacity_vs_temp[r]
            m.approved = False
            self._save(m)

    def cleanup(self) -> None:
        super().cleanup()
        try:
            self.ctl.changed.disconnect(self._refresh_all)
        except (TypeError, RuntimeError):
            pass
