"""Compare two time windows - from the same device, different devices, or different recordings."""
from __future__ import annotations

from typing import Dict, Optional, Tuple

import numpy as np
import pyqtgraph as pg
from PyQt6 import QtCore, QtGui, QtWidgets

from ...analysis.compare import WindowSpec, compare_windows
from ...core.units import Basis, format_quantity
from ...storage.export import export_table_csv
from ..context import AppContext, SourceRef
from ..theme import ACCENT, BG, OK, WARN, mono_font, qcolor
from .base import Panel

Qt = QtCore.Qt
COL_A, COL_B = "#3b8bff", "#f5a524"
BASIS_COLORS = {Basis.MEASURED: OK, Basis.COMPUTED: ACCENT, Basis.ESTIMATED: WARN}


class _Slot(QtWidgets.QFrame):
    def __init__(self, name: str, color: str, owner: "ComparePanel") -> None:
        super().__init__()
        self.name, self.color, self.owner = name, color, owner
        self.spec: Optional[Tuple[SourceRef, float, float]] = None      # ref, t0_ns, t1_ns (session ns)
        lay = QtWidgets.QHBoxLayout(self)
        lay.setContentsMargins(4, 2, 4, 2)
        self.lbl = QtWidgets.QLabel(f"<b style='color:{color}'>{name}</b>  (empty)")
        self.lbl.setTextFormat(Qt.TextFormat.RichText)
        lay.addWidget(self.lbl, 1)
        b = QtWidgets.QPushButton(f"{name} ← current selection")
        b.setToolTip("Take the device and time window from the current selection / visible range of the active chart")
        b.clicked.connect(self.take_selection)
        lay.addWidget(b)

    def take_selection(self) -> None:
        sel = self.owner.ctx.selection
        if sel is None or not sel.traces:
            QtWidgets.QMessageBox.information(self, "Compare", "Select a window in a chart first (Shift+drag).")
            return
        ref = sel.traces[0]
        if len(sel.traces) > 1:
            names = [self.owner.ctx.source_name(r) for r in sel.traces]
            name, ok = QtWidgets.QInputDialog.getItem(self, "Device", "Which trace?", names, 0, False)
            if not ok:
                return
            ref = sel.traces[names.index(name)]
        c = self.owner.ctx
        self.set(ref, c.session_ns(ref[0], sel.t0_s), c.session_ns(ref[0], sel.t1_s))

    def set(self, ref: SourceRef, t0: float, t1: float) -> None:
        self.spec = (ref, t0, t1)
        c = self.owner.ctx
        self.lbl.setText(f"<b style='color:{self.color}'>{self.name}</b>  {c.source_name(ref)}  "
                         f"{c.display_s(ref[0], t0):.4f} … {c.display_s(ref[0], t1):.4f} s  (Δ {format_quantity((t1 - t0) / 1e9, 's', 4)})")
        self.owner.compare()


class ComparePanel(Panel):
    panel_type = "compare"
    default_title = "Compare Windows"

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        self.add_action("Swap", "Swap A and B", self.swap)
        self.add_action("Export CSV…", "Export the comparison table", self.export_csv)
        self.slot_a = _Slot("A", COL_A, self)
        self.slot_b = _Slot("B", COL_B, self)
        self._root.addWidget(self.slot_a)
        self._root.addWidget(self.slot_b)
        split = QtWidgets.QSplitter(Qt.Orientation.Vertical)
        self.table = QtWidgets.QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["Quantity", "A", "B", "B − A", "Δ %", "Basis"])
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(18)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setFont(mono_font(8))
        split.addWidget(self.table)
        self.plot = pg.PlotWidget()
        self.plot.setBackground(BG)
        self.plot.showGrid(x=True, y=True, alpha=0.15)
        self.plot.setLabel("left", "Current (µA)")
        self.plot.setLabel("bottom", "Time since window start (s)")
        self.plot.getAxis("left").enableAutoSIPrefix(False)
        self.plot.getAxis("bottom").enableAutoSIPrefix(False)
        self.curves = {k: (pg.PlotCurveItem(pen=pg.mkPen(qcolor(c, 110)), connect="pairs", skipFiniteCheck=True),
                           pg.PlotCurveItem(pen=pg.mkPen(c, width=1.4), connect="finite"))
                       for k, c in (("A", COL_A), ("B", COL_B))}
        for band, mean in self.curves.values():
            self.plot.addItem(band)
            self.plot.addItem(mean)
        split.addWidget(self.plot)
        split.setSizes([200, 300])
        self._root.addWidget(split, 1)
        self.note = QtWidgets.QLabel("")
        self.note.setProperty("dim", True)
        self.note.setWordWrap(True)
        self.note.setContentsMargins(6, 1, 6, 1)
        self._root.addWidget(self.note)
        self._last = None

    def swap(self) -> None:
        a, b = self.slot_a.spec, self.slot_b.spec
        if a:
            self.slot_b.set(*a)
        if b:
            self.slot_a.set(*b)

    def compare(self) -> None:
        a, b = self.slot_a.spec, self.slot_b.spec
        if not a or not b:
            return
        sa, sb = self.ctx.stream(a[0]), self.ctx.stream(b[0])
        if sa is None or sb is None:
            self.note.setText("A source is no longer available.")
            return
        cmp = compare_windows(WindowSpec("A", sa, a[1], a[2]), WindowSpec("B", sb, b[1], b[2]))
        if cmp is None:
            self.note.setText("One of the windows has no valid samples.")
            return
        self._last = cmp
        self.table.setRowCount(len(cmp.rows))
        for i, r in enumerate(cmp.rows):
            def fmt(v):
                return "—" if v is None else format_quantity(v, r.unit, 5)
            vals = [r.name, fmt(r.a), fmt(r.b), "—" if r.delta is None else ("+" if r.delta > 0 else "") + format_quantity(r.delta, r.unit, 4),
                    "—" if r.delta_pct is None else f"{r.delta_pct:+.2f} %", r.basis.tag]
            for c, v in enumerate(vals):
                it = QtWidgets.QTableWidgetItem(v)
                if c in (1, 2, 3, 4):
                    it.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                if c == 5:
                    it.setForeground(QtGui.QBrush(QtGui.QColor(BASIS_COLORS[r.basis])))
                    it.setToolTip(f"{r.basis.value}: {r.note}")
                self.table.setItem(i, c, it)
        self.table.resizeColumnsToContents()
        for key, curve in (("A", cmp.curve_a), ("B", cmp.curve_b)):
            band, mean = self.curves[key]
            ok = np.isfinite(curve.mn) & np.isfinite(curve.mx)
            band.setData(np.repeat(curve.t_rel_s[ok], 2), np.column_stack((curve.mn[ok], curve.mx[ok])).ravel(), connect="pairs")
            mean.setData(curve.t_rel_s, curve.mean, connect="finite")
        self.plot.enableAutoRange()
        msg = ["Windows are overlaid from their own start; energy uses each device's known/assumed supply voltage (estimated)."]
        if cmp.duration_mismatch:
            msg.append("Window durations differ by more than 2 % - compare charge/energy with care, mean current is duration-independent.")
        self.note.setText(" ".join(msg))

    def export_csv(self) -> None:
        if self._last is None:
            return
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Export comparison", "comparison.csv", "CSV (*.csv)")
        if not path:
            return
        rows = [[r.name, r.unit, "" if r.a is None else f"{r.a:.9g}", "" if r.b is None else f"{r.b:.9g}",
                 "" if r.delta is None else f"{r.delta:.9g}", "" if r.delta_pct is None else f"{r.delta_pct:.4f}", r.basis.value]
                for r in self._last.rows]
        export_table_csv(["quantity", "unit", "A", "B", "B_minus_A", "delta_percent", "basis"], rows, path)

    def to_config(self) -> Dict:
        return {"title": self._title}

    def apply_config(self, cfg: Dict) -> None:
        pass
