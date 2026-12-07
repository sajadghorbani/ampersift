"""Analysis panel: statistics, peaks, sleep/active periods, event correlation."""
from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from PyQt6 import QtCore, QtGui, QtWidgets

from ...analysis.correlate import CorrRow, Ref, correlate
from ...analysis.logic import find_edges
from ...analysis.peaks import find_peaks, suggest_threshold
from ...analysis.segments import SLEEP, segment_activity
from ...core.events import KIND_MARKER, KIND_PATTERN
from ...core.units import Basis, format_quantity
from ...storage.export import export_table_csv
from ..context import AppContext, Selection, SourceRef
from ..theme import ACCENT, OK, WARN, mono_font
from ..workers import run_task
from .base import Panel

Qt = QtCore.Qt
BASIS_COLORS = {Basis.MEASURED: OK, Basis.COMPUTED: ACCENT, Basis.ESTIMATED: WARN}
BASIS_HELP = ("M = measured: a direct statistic of the acquired samples.\n"
              "C = computed: an exact function of measured samples (e.g. charge = mean current × time).\n"
              "E = estimated: depends on an assumption or heuristic (supply voltage, thresholds, classification).")
MAX_ROWS = 5000


def _table(headers: List[str]) -> QtWidgets.QTableWidget:
    t = QtWidgets.QTableWidget(0, len(headers))
    t.setHorizontalHeaderLabels(headers)
    t.verticalHeader().setVisible(False)
    t.verticalHeader().setDefaultSectionSize(18)
    t.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
    t.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
    t.setAlternatingRowColors(True)
    t.horizontalHeader().setStretchLastSection(True)
    t.setFont(mono_font(8))
    return t


def _item(text: str, color: Optional[str] = None, tip: str = "", align_right: bool = False) -> QtWidgets.QTableWidgetItem:
    it = QtWidgets.QTableWidgetItem(text)
    if color:
        it.setForeground(QtGui.QBrush(QtGui.QColor(color)))
    if tip:
        it.setToolTip(tip)
    if align_right:
        it.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
    return it


class AnalysisPanel(Panel):
    panel_type = "analysis"
    default_title = "Analysis"

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        self.pinned: Optional[Selection] = None
        self._last_key = None
        self._tasks: Dict[str, object] = {}
        self._tick = 0
        self.peak_rows: List = []
        self.act_result = None
        self.corr_rows: List[CorrRow] = []

        self.window_lbl = QtWidgets.QLabel("No window selected")
        self.window_lbl.setProperty("dim", True)
        self.window_lbl.setToolTip("Click a chart, or Shift+drag to select a window to analyse")
        self.header.addWidget(self.window_lbl)
        self.act_pin = self.add_toggle("Pin", "Keep analysing this window while you keep exploring", False, self._pin_toggled)
        self.add_action("Use view", "Analyse the visible range of the active chart instead of a selection", self._use_view)
        self.tabs = QtWidgets.QTabWidget()
        self._root.addWidget(self.tabs, 1)
        self._build_stats_tab()
        self._build_peaks_tab()
        self._build_activity_tab()
        self._build_corr_tab()
        ctx.selection_changed.connect(self._selection_changed)

    # ----------------------------------------------------------------- window
    def current(self) -> Optional[Selection]:
        return self.pinned or self.ctx.selection

    def _pin_toggled(self, on: bool) -> None:
        self.pinned = self.ctx.selection if on else None
        self._last_key = None

    def _use_view(self) -> None:
        ch = self.ctx.active_chart
        if ch is None:
            return
        a, b = ch.vb.viewRange()[0]
        ch.clear_selection()
        traces = ch._valid_traces() if hasattr(ch, "_valid_traces") else []          # (an instrument chart has no PPK2 traces)
        self.ctx.set_selection(Selection(traces, a, b, explicit=False, origin=ch))

    def _selection_changed(self) -> None:
        self._last_key = None

    def _traces(self) -> List[SourceRef]:
        sel = self.current()
        refs = [r for r in (sel.traces if sel else []) if self.ctx.stream(r) is not None]
        return refs or [r for r in self.ctx.all_power_refs() if self.ctx.stream(r) is not None][:4]

    def _window_ns(self, ref: SourceRef) -> Optional[Tuple[float, float]]:
        sel = self.current()
        if sel is None:
            return None
        return self.ctx.session_ns(ref[0], sel.t0_s), self.ctx.session_ns(ref[0], sel.t1_s)

    # ----------------------------------------------------------------- refresh
    def refresh(self) -> None:
        self._tick += 1
        if self._tick % 8:
            return
        sel = self.current()
        if sel is None or not self.isVisible():
            return
        key = (round(sel.t0_s, 7), round(sel.t1_s, 7), tuple(self._traces()), sel.explicit,
               tuple((r, self.ctx.stream(r).version // 40) for r in self._traces()) if not sel.explicit else 0,
               self.volt_chk.isChecked(), self.volt_mv.value())
        if key == self._last_key:
            return
        self._last_key = key
        kind = "selected window" if sel.explicit else "visible range"
        self.window_lbl.setText(f"{kind}: {sel.t0_s:.6f} … {sel.t1_s:.6f} s  (Δ {format_quantity(sel.t1_s - sel.t0_s, 's', 4)})")
        self._update_stats()
        self._fill_combos()

    def _fill_combos(self) -> None:
        refs = self._traces()
        for combo in (self.peak_trace, self.act_trace, self.corr_trace):
            cur = combo.currentData()
            combo.blockSignals(True)
            combo.clear()
            for r in refs:
                combo.addItem(self.ctx.source_name(r), r)
            i = combo.findData(cur)
            combo.setCurrentIndex(max(0, i))
            combo.blockSignals(False)
        rules = self.ctx.rules
        cur = self.corr_rule.currentData()
        self.corr_rule.blockSignals(True)
        self.corr_rule.clear()
        for r in rules:
            self.corr_rule.addItem(r.name, r.id)
        i = self.corr_rule.findData(cur)
        self.corr_rule.setCurrentIndex(max(0, i))
        self.corr_rule.blockSignals(False)

    # ================================================================ statistics
    def _build_stats_tab(self) -> None:
        w = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(w)
        lay.setContentsMargins(4, 4, 4, 4)
        row = QtWidgets.QHBoxLayout()
        self.volt_chk = QtWidgets.QCheckBox("Assume supply voltage for energy where none is known:")
        self.volt_chk.setToolTip("In source mode the configured source voltage is used (marked 'set').\n"
                                 "In ampere mode the supply voltage is unknown, so energy is only shown when you assume one.")
        self.volt_mv = QtWidgets.QSpinBox()
        self.volt_mv.setRange(500, 60000)
        self.volt_mv.setValue(3300)
        self.volt_mv.setSuffix(" mV")
        row.addWidget(self.volt_chk)
        row.addWidget(self.volt_mv)
        row.addStretch(1)
        b = QtWidgets.QPushButton("Export CSV…")
        b.clicked.connect(self._export_stats)
        row.addWidget(b)
        lay.addLayout(row)
        self.stats_table = _table(["Quantity", "Basis"])
        lay.addWidget(self.stats_table, 1)
        legend = QtWidgets.QLabel(f"<span style='color:{OK}'>M</span> measured · <span style='color:{ACCENT}'>C</span> computed · "
                                  f"<span style='color:{WARN}'>E</span> estimated (hover for details)")
        legend.setToolTip(BASIS_HELP)
        legend.setProperty("dim", True)
        lay.addWidget(legend)
        self.tabs.addTab(w, "Statistics")

    def _update_stats(self) -> None:
        refs = self._traces()
        sel = self.current()
        if not refs or sel is None:
            return
        results = []
        for ref in refs:
            st = self.ctx.stream(ref)
            win = self._window_ns(ref)
            if st is None or win is None:
                continue
            vmv, vb = (float(self.volt_mv.value()), "assumed") if self.volt_chk.isChecked() and st.voltage_mv is None else (None, None)
            res = st.stats(win[0], win[1], vmv, vb)
            results.append((ref, res))
        headers = ["Quantity", "Basis"] + [self.ctx.source_name(r) for r, _ in results]
        self.stats_table.setColumnCount(len(headers))
        self.stats_table.setHorizontalHeaderLabels(headers)
        for c, (r, _) in enumerate(results, 2):
            self.stats_table.horizontalHeaderItem(c).setForeground(QtGui.QBrush(QtGui.QColor(self.ctx.source_color(r))))
        names: List[str] = []
        for _r, res in results:
            if res:
                for n, _q in res.quantities():
                    if n not in names:
                        names.append(n)
        self.stats_table.setRowCount(len(names))
        for i, n in enumerate(names):
            first = next((dict(res.quantities())[n] for _r, res in results if res and n in dict(res.quantities())), None)
            self.stats_table.setItem(i, 0, _item(n))
            if first is not None:
                self.stats_table.setItem(i, 1, _item(first.basis.tag, BASIS_COLORS[first.basis], f"{first.basis.value}: {first.note}"))
            for c, (_r, res) in enumerate(results, 2):
                q = dict(res.quantities()).get(n) if res else None
                txt = "—" if q is None else q.fmt()
                tip = "" if q is None else f"{q.value:.9g} {q.unit} ({q.basis.value})" + (f"\n{q.note}" if q.note else "")
                it = _item(txt, tip=tip, align_right=True)
                if res and res.truncated and n in ("Min", "Max", "Mean", "Charge"):
                    it.setForeground(QtGui.QBrush(QtGui.QColor(WARN)))
                    it.setToolTip(tip + "\nPart of this window is older than the live buffer; values cover the retained part only.")
                self.stats_table.setItem(i, c, it)
        self.stats_table.resizeColumnsToContents()
        self._stats_cache = (headers, names, results)

    def _export_stats(self) -> None:
        if not getattr(self, "_stats_cache", None):
            return
        headers, names, results = self._stats_cache
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Export statistics", "statistics.csv", "CSV (*.csv)")
        if not path:
            return
        rows = []
        for n in names:
            row = [n, next((dict(res.quantities())[n].basis.value for _r, res in results if res and n in dict(res.quantities())), "")]
            row.append(next((dict(res.quantities())[n].unit for _r, res in results if res and n in dict(res.quantities())), ""))
            for _r, res in results:
                q = dict(res.quantities()).get(n) if res else None
                row.append("" if q is None else f"{q.value:.9g}")
            rows.append(row)
        export_table_csv(["quantity", "basis", "unit"] + [self.ctx.source_name(r) for r, _ in results], rows, path)
        self.ctx.status_message.emit(f"Exported statistics to {path}")

    # ================================================================== peaks
    def _build_peaks_tab(self) -> None:
        w = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(w)
        lay.setContentsMargins(4, 4, 4, 4)
        r1 = QtWidgets.QHBoxLayout()
        self.peak_trace = QtWidgets.QComboBox()
        r1.addWidget(self.peak_trace, 1)
        self.peak_thr = QtWidgets.QDoubleSpinBox()
        self.peak_thr.setRange(0.0, 1e7)
        self.peak_thr.setDecimals(3)
        self.peak_thr.setValue(1000.0)
        self.peak_thr.setSuffix(" µA")
        self.peak_thr.setToolTip("Events are samples above this current")
        auto = QtWidgets.QPushButton("Auto")
        auto.setToolTip("Suggest a threshold from this window (estimated: baseline + robust spread)")
        auto.clicked.connect(self._auto_threshold)
        self.peak_gap = QtWidgets.QDoubleSpinBox()
        self.peak_gap.setRange(0, 1e6)
        self.peak_gap.setValue(100.0)
        self.peak_gap.setSuffix(" µs gap")
        self.peak_gap.setToolTip("Merge events separated by less than this")
        self.peak_dur = QtWidgets.QDoubleSpinBox()
        self.peak_dur.setRange(0, 1e6)
        self.peak_dur.setValue(0.0)
        self.peak_dur.setSuffix(" µs min")
        self.peak_dur.setToolTip("Ignore events shorter than this")
        for x in (QtWidgets.QLabel("Threshold"), self.peak_thr, auto, self.peak_gap, self.peak_dur):
            r1.addWidget(x)
        lay.addLayout(r1)
        r2 = QtWidgets.QHBoxLayout()
        self.peak_go = QtWidgets.QPushButton("Detect peaks in window")
        self.peak_go.clicked.connect(self._run_peaks)
        clr = QtWidgets.QPushButton("Clear")
        clr.clicked.connect(self._clear_peaks)
        exp = QtWidgets.QPushButton("Export CSV…")
        exp.clicked.connect(self._export_peaks)
        self.peak_summary = QtWidgets.QLabel("")
        self.peak_summary.setProperty("dim", True)
        for x in (self.peak_go, clr, exp):
            r2.addWidget(x)
        r2.addWidget(self.peak_summary, 1)
        lay.addLayout(r2)
        self.peak_table = _table(["#", "Start (s)", "Duration", "Peak", "Mean", "Charge", "Located"])
        self.peak_table.itemActivated.connect(lambda it: self._goto_row(self.peak_table, it, self.peak_rows, "t_peak_ns"))
        self.peak_table.cellClicked.connect(lambda r, c: self._goto_idx(self.peak_rows, r, "t_peak_ns", self.peak_trace.currentData()))
        lay.addWidget(self.peak_table, 1)
        self.tabs.addTab(w, "Peaks")

    def _auto_threshold(self) -> None:
        ref = self.peak_trace.currentData()
        win = self._window_ns(ref) if ref else None
        if not win:
            return
        thr = suggest_threshold(self.ctx.stream(ref), win[0], win[1])
        if thr is None:
            QtWidgets.QMessageBox.information(self, "Threshold", "Not enough data in the window to suggest a threshold.")
        else:
            self.peak_thr.setValue(thr)

    def _run_peaks(self) -> None:
        ref = self.peak_trace.currentData()
        win = self._window_ns(ref) if ref else None
        if not win:
            self.peak_summary.setText("Select a window first.")
            return
        stream = self.ctx.stream(ref)
        thr, gap, dur = self.peak_thr.value(), self.peak_gap.value() * 1e-6, self.peak_dur.value() * 1e-6
        if (t := self._tasks.get("peaks")) is not None:
            t.cancel()
        self.peak_go.setEnabled(False)
        self.peak_summary.setText("Detecting…")
        self._tasks["peaks"] = run_task(
            lambda cancel, prog: find_peaks(stream, win[0], win[1], thr, min_gap_s=gap, min_duration_s=dur, cancel=cancel),
            on_done=lambda res, ref=ref: self._peaks_done(ref, res),
            on_fail=lambda e: (self.peak_go.setEnabled(True), self.peak_summary.setText(f"Failed: {e}")))

    def _peaks_done(self, ref: SourceRef, peaks: list) -> None:
        self.peak_go.setEnabled(True)
        self.peak_rows = peaks
        self.ctx.peaks[ref] = peaks
        self.ctx.peaks_changed.emit()
        t = self.peak_table
        shown = peaks[:MAX_ROWS]
        t.setRowCount(len(shown))
        for i, p in enumerate(shown):
            t.setItem(i, 0, _item(str(i + 1)))
            t.setItem(i, 1, _item(f"{self.ctx.display_s(ref[0], p.t_start_ns):.6f}"))
            t.setItem(i, 2, _item(format_quantity(p.duration_s, "s", 4), align_right=True))
            t.setItem(i, 3, _item(format_quantity(p.peak_ua, "uA", 4), align_right=True))
            t.setItem(i, 4, _item(format_quantity(p.mean_ua, "uA", 4), align_right=True))
            t.setItem(i, 5, _item(format_quantity(p.charge_uc, "uC", 4), BASIS_COLORS[Basis.COMPUTED], "computed: sum of samples in the event × sample period", True))
            t.setItem(i, 6, _item("exact" if p.exact else "block (~0.64 ms)", None if p.exact else WARN,
                                  "" if p.exact else "Raw samples for this part are no longer retained (live buffer); located at pyramid block resolution."))
        t.resizeColumnsToContents()
        if peaks:
            total_q = sum(p.charge_uc for p in peaks)
            more = f" (table shows first {MAX_ROWS:,})" if len(peaks) > MAX_ROWS else ""
            self.peak_summary.setText(f"{len(peaks):,} event(s) · max {format_quantity(max(p.peak_ua for p in peaks), 'uA', 4)} · "
                                      f"charge in events {format_quantity(total_q, 'uC', 4)}{more}")
        else:
            self.peak_summary.setText("No samples above the threshold in this window.")

    def _clear_peaks(self) -> None:
        self.peak_rows = []
        self.peak_table.setRowCount(0)
        ref = self.peak_trace.currentData()
        if ref in self.ctx.peaks:
            del self.ctx.peaks[ref]
            self.ctx.peaks_changed.emit()
        self.peak_summary.setText("")

    def _goto_idx(self, rows: list, r: int, attr: str, ref) -> None:
        if 0 <= r < len(rows) and ref:
            self.ctx.navigate.emit(self.ctx.display_s(ref[0], getattr(rows[r], attr)), ref[0])

    def _goto_row(self, table, item, rows, attr) -> None:
        self._goto_idx(rows, item.row(), attr, self.peak_trace.currentData())

    def _export_peaks(self) -> None:
        if not self.peak_rows:
            return
        ref = self.peak_trace.currentData()
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Export peaks", "peaks.csv", "CSV (*.csv)")
        if not path:
            return
        rows = [[i + 1, f"{self.ctx.display_s(ref[0], p.t_start_ns):.9f}", f"{self.ctx.display_s(ref[0], p.t_end_ns):.9f}",
                 f"{p.duration_s:.9g}", f"{p.peak_ua:.6g}", f"{p.mean_ua:.6g}", f"{p.charge_uc:.9g}",
                 "exact" if p.exact else "block"] for i, p in enumerate(self.peak_rows)]
        export_table_csv(["n", "start_s", "end_s", "duration_s", "peak_uA", "mean_uA", "charge_uC", "located"], rows, path)
        self.ctx.status_message.emit(f"Exported {len(rows):,} events to {path}")

    # ============================================================= sleep/active
    def _build_activity_tab(self) -> None:
        w = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(w)
        lay.setContentsMargins(4, 4, 4, 4)
        r1 = QtWidgets.QHBoxLayout()
        self.act_trace = QtWidgets.QComboBox()
        r1.addWidget(self.act_trace, 1)
        self.act_auto = QtWidgets.QCheckBox("Automatic threshold")
        self.act_auto.setChecked(True)
        self.act_thr = QtWidgets.QDoubleSpinBox()
        self.act_thr.setRange(0.001, 1e7)
        self.act_thr.setDecimals(3)
        self.act_thr.setValue(100.0)
        self.act_thr.setSuffix(" µA")
        self.act_thr.setEnabled(False)
        self.act_auto.toggled.connect(lambda on: self.act_thr.setEnabled(not on))
        self.act_min = QtWidgets.QDoubleSpinBox()
        self.act_min.setRange(0, 1e6)
        self.act_min.setValue(500.0)
        self.act_min.setSuffix(" µs min")
        self.act_min.setToolTip("Shorter periods are merged into their neighbours")
        for x in (self.act_auto, self.act_thr, self.act_min):
            r1.addWidget(x)
        lay.addLayout(r1)
        r2 = QtWidgets.QHBoxLayout()
        self.act_go = QtWidgets.QPushButton("Identify sleep / active periods")
        self.act_go.clicked.connect(self._run_activity)
        exp = QtWidgets.QPushButton("Export CSV…")
        exp.clicked.connect(self._export_activity)
        self.act_note = QtWidgets.QLabel("")
        self.act_note.setProperty("dim", True)
        self.act_note.setWordWrap(True)
        r2.addWidget(self.act_go)
        r2.addWidget(exp)
        r2.addWidget(self.act_note, 1)
        lay.addLayout(r2)
        split = QtWidgets.QSplitter(Qt.Orientation.Vertical)
        self.act_summary = _table(["Result", "Value", "Basis"])
        self.act_table = _table(["State", "Start (s)", "Duration", "Mean", "Charge", "Edges"])
        self.act_table.cellClicked.connect(self._goto_period)
        split.addWidget(self.act_summary)
        split.addWidget(self.act_table)
        lay.addWidget(split, 1)
        self.tabs.addTab(w, "Sleep / active")

    def _run_activity(self) -> None:
        ref = self.act_trace.currentData()
        win = self._window_ns(ref) if ref else None
        if not win:
            self.act_note.setText("Select a window first.")
            return
        stream = self.ctx.stream(ref)
        thr = None if self.act_auto.isChecked() else self.act_thr.value()
        mind = self.act_min.value() * 1e-6
        if (t := self._tasks.get("act")) is not None:
            t.cancel()
        self.act_go.setEnabled(False)
        self.act_note.setText("Analysing…")
        self._tasks["act"] = run_task(
            lambda cancel, prog: segment_activity(stream, win[0], win[1], threshold_ua=thr, min_duration_s=mind, cancel=cancel),
            on_done=lambda res, ref=ref: self._activity_done(ref, res),
            on_fail=lambda e: (self.act_go.setEnabled(True), self.act_note.setText(f"Failed: {e}")))

    def _activity_done(self, ref: SourceRef, res) -> None:
        self.act_go.setEnabled(True)
        self.act_result = (ref, res)
        if res is None:
            self.act_note.setText("No data in the window.")
            return
        self.act_note.setText(res.note or ("Classification is a heuristic: figures tagged E are estimates." if res.clear_separation else ""))
        summ = res.summary()
        self.act_summary.setRowCount(len(summ))
        for i, (n, q) in enumerate(summ):
            self.act_summary.setItem(i, 0, _item(n))
            self.act_summary.setItem(i, 1, _item(q.fmt(), tip=f"{q.value:.9g} {q.unit}\n{q.note}", align_right=True))
            self.act_summary.setItem(i, 2, _item(q.basis.tag, BASIS_COLORS[q.basis], f"{q.basis.value}: {q.note}"))
        self.act_summary.resizeColumnsToContents()
        shown = res.periods[:MAX_ROWS]
        self.act_table.setRowCount(len(shown))
        for i, p in enumerate(shown):
            self.act_table.setItem(i, 0, _item(p.state, OK if p.state == SLEEP else WARN))
            self.act_table.setItem(i, 1, _item(f"{self.ctx.display_s(ref[0], p.t_start_ns):.6f}"))
            self.act_table.setItem(i, 2, _item(format_quantity(p.duration_s, "s", 4), align_right=True))
            self.act_table.setItem(i, 3, _item(format_quantity(p.mean_ua, "uA", 4), align_right=True))
            self.act_table.setItem(i, 4, _item(format_quantity(p.charge_uc, "uC", 4), align_right=True))
            self.act_table.setItem(i, 5, _item("exact" if p.exact else "block", None if p.exact else WARN))
        self.act_table.resizeColumnsToContents()

    def _goto_period(self, r: int, c: int) -> None:
        if self.act_result and self.act_result[1] and r < len(self.act_result[1].periods):
            ref, res = self.act_result
            p = res.periods[r]
            self.ctx.navigate.emit(self.ctx.display_s(ref[0], (p.t_start_ns + p.t_end_ns) / 2), ref[0])

    def _export_activity(self) -> None:
        if not self.act_result or self.act_result[1] is None:
            return
        ref, res = self.act_result
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Export periods", "periods.csv", "CSV (*.csv)")
        if not path:
            return
        rows = [[p.state, f"{self.ctx.display_s(ref[0], p.t_start_ns):.9f}", f"{self.ctx.display_s(ref[0], p.t_end_ns):.9f}",
                 f"{p.duration_s:.9g}", f"{p.mean_ua:.6g}", f"{p.charge_uc:.9g}", f"{res.threshold_ua:.6g}", "estimated"] for p in res.periods]
        export_table_csv(["state", "start_s", "end_s", "duration_s", "mean_uA", "charge_uC", "threshold_uA", "classification_basis"], rows, path)
        self.ctx.status_message.emit(f"Exported {len(rows):,} periods to {path}")

    # ============================================================== correlation
    def _build_corr_tab(self) -> None:
        w = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(w)
        lay.setContentsMargins(4, 4, 4, 4)
        r1 = QtWidgets.QHBoxLayout()
        self.corr_trace = QtWidgets.QComboBox()
        self.corr_ref = QtWidgets.QComboBox()
        self.corr_ref.addItem("Logic edge", "edge")
        self.corr_ref.addItem("UART pattern rule", "rule")
        self.corr_ref.addItem("User markers", "marker")
        self.corr_chan = QtWidgets.QComboBox()
        for c in range(8):
            self.corr_chan.addItem(f"D{c}", c)
        self.corr_edge = QtWidgets.QComboBox()
        self.corr_edge.addItem("rising", "rising")
        self.corr_edge.addItem("falling", "falling")
        self.corr_edge.addItem("both", "both")
        self.corr_rule = QtWidgets.QComboBox()
        for x in (QtWidgets.QLabel("Current of"), self.corr_trace, QtWidgets.QLabel("vs"), self.corr_ref, self.corr_chan,
                  self.corr_edge, self.corr_rule):
            r1.addWidget(x)
        lay.addLayout(r1)
        r2 = QtWidgets.QHBoxLayout()
        self.corr_pre = QtWidgets.QDoubleSpinBox()
        self.corr_pre.setRange(0, 1e6)
        self.corr_pre.setValue(500.0)
        self.corr_pre.setSuffix(" µs before")
        self.corr_post = QtWidgets.QDoubleSpinBox()
        self.corr_post.setRange(0.01, 1e5)
        self.corr_post.setValue(20.0)
        self.corr_post.setSuffix(" ms after")
        self.corr_go = QtWidgets.QPushButton("Correlate (uses the Peaks threshold)")
        self.corr_go.clicked.connect(self._run_corr)
        exp = QtWidgets.QPushButton("Export CSV…")
        exp.clicked.connect(self._export_corr)
        self.corr_note = QtWidgets.QLabel("")
        self.corr_note.setProperty("dim", True)
        for x in (self.corr_pre, self.corr_post, self.corr_go, exp):
            r2.addWidget(x)
        r2.addWidget(self.corr_note, 1)
        lay.addLayout(r2)
        self.corr_table = _table(["Time (s)", "Reference", "Δ current rise", "Max in window", "Mean", "Charge", "Nearest UART lines"])
        self.corr_table.cellClicked.connect(self._goto_corr)
        lay.addWidget(self.corr_table, 1)
        self.tabs.addTab(w, "Correlation")
        self.corr_ref.currentIndexChanged.connect(self._corr_ref_changed)
        self._corr_ref_changed()

    def _corr_ref_changed(self) -> None:
        k = self.corr_ref.currentData()
        self.corr_chan.setVisible(k == "edge")
        self.corr_edge.setVisible(k == "edge")
        self.corr_rule.setVisible(k == "rule")

    def _run_corr(self) -> None:
        ref = self.corr_trace.currentData()
        win = self._window_ns(ref) if ref else None
        if not win:
            self.corr_note.setText("Select a window first.")
            return
        stream = self.ctx.stream(ref)
        sess = self.ctx.session(ref[0])
        kind = self.corr_ref.currentData()
        chan, edge, rule_id = self.corr_chan.currentData(), self.corr_edge.currentData(), self.corr_rule.currentData()
        thr = self.peak_thr.value()
        pre, post = int(self.corr_pre.value() * 1e3), int(self.corr_post.value() * 1e6)
        self.corr_go.setEnabled(False)
        self.corr_note.setText("Correlating…")

        def work(cancel, prog):
            refs: List[Ref] = []
            if kind == "edge":
                if not stream.with_logic:
                    raise ValueError("This device has no logic channel data")
                res = find_edges(stream, chan, win[0], win[1], rising=edge in ("rising", "both"),
                                 falling=edge in ("falling", "both"), limit=5000, cancel=cancel)
                refs = [Ref(e.t_ns, f"D{chan} {'rising' if e.rising else 'falling'}", "edge", ref[1]) for e in res.edges]
            elif kind == "rule":
                evs = [e for e in sess.events.query(int(win[0]), int(win[1]), kinds=(KIND_PATTERN,), limit=5000)
                       if e.data.get("rule") == rule_id]
                refs = [Ref(e.t_ns, e.label, "pattern", e.source_id) for e in evs]
            else:
                evs = sess.events.query(int(win[0]), int(win[1]), kinds=(KIND_MARKER,), limit=5000)
                refs = [Ref(e.t_ns, e.label, "marker", e.source_id) for e in evs]
            peaks = find_peaks(stream, win[0] - pre, win[1] + post, thr, min_gap_s=1e-4, cancel=cancel)
            rows = correlate(refs, stream, peaks, sess.log, pre_ns=pre, post_ns=post)
            return rows

        self._tasks["corr"] = run_task(work, on_done=lambda rows, ref=ref: self._corr_done(ref, rows),
                                       on_fail=lambda e: (self.corr_go.setEnabled(True), self.corr_note.setText(f"Failed: {e}")))

    def _corr_done(self, ref: SourceRef, rows: List[CorrRow]) -> None:
        self.corr_go.setEnabled(True)
        self.corr_rows = rows
        self._corr_ref = ref
        t = self.corr_table
        shown = rows[:MAX_ROWS]
        t.setRowCount(len(shown))
        for i, r in enumerate(shown):
            t.setItem(i, 0, _item(f"{self.ctx.display_s(ref[0], r.ref.t_ns):.6f}"))
            t.setItem(i, 1, _item(r.ref.label))
            t.setItem(i, 2, _item("—" if r.peak_dt_ns is None else f"{r.peak_dt_ns / 1e6:+.3f} ms", align_right=True,
                                  tip="Start of the first current event above the threshold, relative to the reference"))
            t.setItem(i, 3, _item("—" if r.window_max_ua is None else format_quantity(r.window_max_ua, "uA", 4), align_right=True))
            t.setItem(i, 4, _item("—" if r.window_mean_ua is None else format_quantity(r.window_mean_ua, "uA", 4), align_right=True))
            t.setItem(i, 5, _item("—" if r.window_charge_uc is None else format_quantity(r.window_charge_uc, "uC", 4), align_right=True))
            logs = "  |  ".join(f"{self.ctx.session(ref[0]).source_name(l['source_id'])} {l['dt_ns'] / 1e6:+.2f} ms: {l['text'][:40]}" for l in r.logs)
            t.setItem(i, 6, _item(logs))
        t.resizeColumnsToContents()
        with_peak = sum(1 for r in rows if r.peak is not None)
        self.corr_note.setText(f"{len(rows):,} reference event(s), {with_peak:,} followed by a current event" if rows
                               else "No reference events in this window.")

    def _goto_corr(self, r: int, c: int) -> None:
        if 0 <= r < len(self.corr_rows):
            ref = self._corr_ref
            self.ctx.navigate.emit(self.ctx.display_s(ref[0], self.corr_rows[r].ref.t_ns), ref[0])

    def _export_corr(self) -> None:
        if not self.corr_rows:
            return
        ref = self._corr_ref
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Export correlation", "correlation.csv", "CSV (*.csv)")
        if not path:
            return
        rows = []
        for r in self.corr_rows:
            logs = " | ".join(f"{l['source_id']} {l['dt_ns'] / 1e6:+.3f}ms {l['text']}" for l in r.logs)
            rows.append([f"{self.ctx.display_s(ref[0], r.ref.t_ns):.9f}", r.ref.label, r.ref.kind,
                         "" if r.peak_dt_ns is None else f"{r.peak_dt_ns / 1e6:.4f}",
                         "" if r.window_max_ua is None else f"{r.window_max_ua:.6g}",
                         "" if r.window_mean_ua is None else f"{r.window_mean_ua:.6g}",
                         "" if r.window_charge_uc is None else f"{r.window_charge_uc:.9g}", logs])
        export_table_csv(["time_s", "reference", "kind", "current_rise_dt_ms", "window_max_uA", "window_mean_uA",
                          "window_charge_uC", "nearest_uart"], rows, path)
        self.ctx.status_message.emit(f"Exported {len(rows):,} rows to {path}")

    # ------------------------------------------------------------- persistence
    def to_config(self) -> Dict:
        cfg = super().to_config()
        cfg.update(tab=self.tabs.currentIndex(), peak_thr=self.peak_thr.value(), peak_gap=self.peak_gap.value(),
                   peak_dur=self.peak_dur.value(), post=self.corr_post.value(), pre=self.corr_pre.value(),
                   volt_on=self.volt_chk.isChecked(), volt_mv=self.volt_mv.value())
        return cfg

    def apply_config(self, cfg: Dict) -> None:
        super().apply_config(cfg)
        self.tabs.setCurrentIndex(int(cfg.get("tab", 0)))
        self.peak_thr.setValue(float(cfg.get("peak_thr", 1000.0)))
        self.peak_gap.setValue(float(cfg.get("peak_gap", 100.0)))
        self.peak_dur.setValue(float(cfg.get("peak_dur", 0.0)))
        self.corr_post.setValue(float(cfg.get("post", 20.0)))
        self.corr_pre.setValue(float(cfg.get("pre", 500.0)))
        self.volt_chk.setChecked(bool(cfg.get("volt_on", False)))
        self.volt_mv.setValue(int(cfg.get("volt_mv", 3300)))

    def cleanup(self) -> None:
        super().cleanup()
        for t in self._tasks.values():
            t.cancel()
        try:
            self.ctx.selection_changed.disconnect(self._selection_changed)
        except (TypeError, RuntimeError):
            pass
