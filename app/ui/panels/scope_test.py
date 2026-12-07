"""Scope Limit Test card: every frame of an oscilloscope channel is measured and checked against limits - a frequency window, a minimum amplitude, a
maximum RMS - with a big PASS / FAIL for the newest frame, the count of frames that passed, and per limit the value now, its mean and spread, the worst
margin and how often it failed. A go / no-go test of a signal that runs as long as the card is open.

The card follows a scope like the Oscilloscope card does (the device menu; frames reach it through the ``ScopeStore`` listener on the worker thread, which
only queues them - the UI timer measures as many as fit in a few milliseconds). The checks are ``analysis/scope_tests.py`` (scripts: ``ampersift.scopetest``). A *waveform mask* (``analysis/waveform_mask.py``: a band around a golden
waveform, made from the last frames or loaded from a file) is tested on every frame as well; the frame passes when the limits and the mask both hold.
"""
from __future__ import annotations

import collections
import math
import time
from typing import Dict, List, Optional

from PyQt6 import QtCore, QtGui, QtWidgets

from ...analysis import scope_tests as st
from ...analysis import waveform_mask as wm
from ...analysis.scope_tests import Limit
from ...core.units import format_quantity
from ...storage.export import export_table_csv
from ...storage.scope_store import ScopeStore
from ..chartkit import fill_device_menu
from ..context import AppContext, SourceRef
from ..theme import ERR, OK, TEXT_DIM, mono_font
from .base import Panel

Qt = QtCore.Qt
BUDGET_S = 0.03                               # the most time one refresh spends measuring frames
PAINT_S = 0.12                                # the table is redrawn at most this often
HISTORY_FRAMES = 300                          # frames of a recording that are tested
DEFAULT_LIMITS = (Limit("freq", "CH1", None, None), )


def _fmt(value: Optional[float], unit: str) -> str:
    if value is None or not math.isfinite(value):
        return "—"
    return format_quantity(value, unit, 4) if unit else f"{value:.4g}"


class LimitDialog(QtWidgets.QDialog):
    """One limit: the channel, the measurement and the window it must stay in."""

    def __init__(self, parent, limit: Limit, channels: List[str]) -> None:
        super().__init__(parent)
        self._limit = limit
        self.setWindowTitle("Limit")
        form = QtWidgets.QFormLayout(self)
        self.channel = QtWidgets.QComboBox()
        self.channel.setEditable(True)
        self.channel.addItems(channels)
        self.channel.setCurrentText(limit.channel)
        form.addRow("Channel", self.channel)
        self.kind = QtWidgets.QComboBox()
        for key, (label, unit) in st.KINDS.items():
            self.kind.addItem(f"{label} ({unit})", key)
        self.kind.setCurrentIndex(max(0, self.kind.findData(limit.kind)))
        form.addRow("Measurement", self.kind)
        self.low = QtWidgets.QLineEdit("" if limit.low is None else f"{limit.low:g}")
        self.low.setPlaceholderText("no lower limit")
        self.high = QtWidgets.QLineEdit("" if limit.high is None else f"{limit.high:g}")
        self.high.setPlaceholderText("no upper limit")
        form.addRow("At least", self.low)
        form.addRow("At most", self.high)
        bb = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        form.addRow(bb)

    def result_limit(self) -> Limit:
        """The limit as entered (``ValueError`` for a bound that is not a number); it keeps the id and the on / off state of the one it started from."""
        def num(box: QtWidgets.QLineEdit, what: str) -> Optional[float]:
            text = box.text().strip()
            if not text:
                return None
            try:
                return float(text)
            except ValueError:
                raise ValueError(f"{what}: {text!r} is not a number") from None
        return Limit(self.kind.currentData(), self.channel.currentText().strip(), num(self.low, "At least"), num(self.high, "At most"), self._limit.enabled,
                     self._limit.id)

    def _ok(self) -> None:
        try:
            lim = self.result_limit()
        except ValueError as exc:
            QtWidgets.QMessageBox.warning(self, "Limit", str(exc))
            return
        problems = lim.problems()
        if problems:
            QtWidgets.QMessageBox.warning(self, "Limit", "The limit cannot work yet:\n\n- " + "\n- ".join(problems))
            return
        self.accept()


class MaskDialog(QtWidgets.QDialog):
    """A waveform mask from the last frames: the channel, how many frames to average and how much the waveform may differ."""

    def __init__(self, parent, channels: List[str], available: int) -> None:
        super().__init__(parent)
        self.setWindowTitle("Waveform mask from the last frames")
        form = QtWidgets.QFormLayout(self)
        self.channel = QtWidgets.QComboBox()
        self.channel.setEditable(True)
        self.channel.addItems(channels)
        form.addRow("Channel", self.channel)
        self.frames = QtWidgets.QSpinBox()
        self.frames.setRange(1, max(1, min(50, available)))
        self.frames.setValue(max(1, min(10, available)))
        self.frames.setToolTip("The reference is the mean of the newest frames; several frames also tell how noisy the signal is (see Sigma).")
        form.addRow("Average the last", self.frames)
        self.tolerance = QtWidgets.QDoubleSpinBox()
        self.tolerance.setRange(0.0, 1000.0)
        self.tolerance.setDecimals(4)
        self.tolerance.setValue(0.1)
        self.tolerance.setSuffix(" V")
        form.addRow("Tolerance", self.tolerance)
        self.time_tol = QtWidgets.QDoubleSpinBox()
        self.time_tol.setRange(0.0, 1e6)
        self.time_tol.setDecimals(2)
        self.time_tol.setSuffix(" µs")
        self.time_tol.setToolTip("The waveform may be this much early or late.")
        form.addRow("Time tolerance", self.time_tol)
        self.relative = QtWidgets.QDoubleSpinBox()
        self.relative.setRange(0.0, 100.0)
        self.relative.setDecimals(2)
        self.relative.setSuffix(" % of peak to peak")
        form.addRow("Plus", self.relative)
        self.sigma = QtWidgets.QDoubleSpinBox()
        self.sigma.setRange(0.0, 20.0)
        self.sigma.setDecimals(1)
        self.sigma.setSpecialValueText("off")
        self.sigma.setToolTip("Widen the band by this many standard deviations of the frames at each point (needs more than one frame).")
        form.addRow("Sigma", self.sigma)
        bb = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        form.addRow(bb)


class ScopeLimitTestPanel(Panel):
    panel_type = "scope_test"
    default_title = "Scope Limit Test"

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        self.ref: Optional[SourceRef] = None
        self._pending_ref: Optional[SourceRef] = None
        self.pinned = False
        self.paused = False
        self.test = st.LimitTest()
        self.mask: Optional[wm.WaveformMask] = None
        self.mask_channel = "CH1"
        self.mask_run = wm.MaskRun()
        self.frames = 0                                                       # frames tested against the limits and / or the mask
        self.frames_ok = 0
        self.passed: Optional[bool] = None                                    # the verdict of the newest frame: the limits and the mask both hold
        self._recent: collections.deque = collections.deque(maxlen=50)        # the newest frames: what a mask is made from
        self._store: Optional[ScopeStore] = None
        self._queue: collections.deque = collections.deque(maxlen=HISTORY_FRAMES)         # frames from the worker thread (or a recording's)
        self._painted = (-1, -1, -1)
        self._paint_t = 0.0
        self._message = ""

        self.btn_device = self.add_menu_button("Device ▾", self._device_menu, "Which oscilloscope (or recording) is tested")
        self.add_action("Add limit…", "A measurement of a channel and the window it must stay in", self.add_limit)
        self.add_action("Edit…", "Change the selected limit", self.edit_limit)
        self.add_action("Remove", "Remove the selected limit", self.remove_limit)
        self.btn_mask = self.add_menu_button("Mask ▾", self._mask_menu, "A waveform mask: the waveform must stay inside a band around a golden waveform")
        self.act_pause = self.add_toggle("Pause", "Stop testing new frames (what is shown stays)", False, self._set_paused)
        self.add_action("Reset", "Forget the counts and statistics and start the run again", self.reset)
        self.add_action("Export CSV…", "Export the table", self.export_csv)

        self.banner = QtWidgets.QLabel("")
        self.banner.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.banner.setMinimumHeight(54)
        self.counts = QtWidgets.QLabel("")
        self.counts.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.counts.setContentsMargins(6, 0, 6, 4)
        self.table = QtWidgets.QTableWidget(0, 9)
        self.table.setHorizontalHeaderLabels(["On", "Measurement", "Limits", "Now", "Mean", "Min … Max", "Margin", "Fails", "Result"])
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(20)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setFont(mono_font(8))
        self.table.itemChanged.connect(self._toggled)
        self.table.doubleClicked.connect(lambda *_: self.edit_limit())
        self._root.addWidget(self.banner)
        self._root.addWidget(self.counts)
        self._root.addWidget(self.table, 1)

        ctx.sources_changed.connect(self._pick_default)
        ctx.sessions_changed.connect(self._pick_default)
        ctx.focus_source_changed.connect(self._focus_changed)
        self._pick_default()
        self._show()

    # ================================================================== the device
    def _refs(self) -> List[SourceRef]:
        out: List[SourceRef] = []
        for sid, sess in self.ctx.sessions.items():
            out.extend((sid, s) for s in sess.scope_ids())
        return out

    def store(self) -> Optional[ScopeStore]:
        if self.ref is None:
            return None
        sess = self.ctx.session(self.ref[0])
        return sess.scopes.get(self.ref[1]) if sess else None

    def _live(self) -> bool:
        return self.ref is not None and self.ref[0] == "live"

    def _pick_default(self, *_a) -> None:
        refs = self._refs()
        if self._pending_ref is not None and self._pending_ref in refs:
            self.ref, self._pending_ref = self._pending_ref, None
        elif self.ref not in refs:
            if self._pending_ref is not None:
                self.ref = None
            else:
                focus = ("live", self.ctx.focus_source)
                self.ref = focus if focus in refs else (refs[0] if refs else None)
        self._attach()
        self.auto_title("Limit Test", self.ctx.source_name(self.ref) if self.ref else "")

    def _focus_changed(self, source_id: str) -> None:
        ref = ("live", source_id)
        if not self.pinned and ref in self._refs() and ref != self.ref:
            self.set_device(ref)

    def set_device(self, ref: SourceRef, pin: bool = False) -> None:
        if pin:
            self.pinned = True
        if ref != self.ref:
            self.ref, self._pending_ref = ref, None
            self._attach()
            self.auto_title("Limit Test", self.ctx.source_name(ref))

    def _attach(self) -> None:
        st_ = self.store()
        if st_ is self._store:
            return
        if self._store is not None:
            self._store.remove_listener(self._on_store)
        self._store = st_
        self._queue.clear()
        self._reset_counts()
        if st_ is not None and self._live():
            st_.add_listener(self._on_store)
        elif st_ is not None:                                                   # (a recording: the frames it holds, tested as they are processed)
            self._queue.extend(f for f in st_.frames_between(0, 2 ** 62, limit=HISTORY_FRAMES) if not f.roll and not f.peak)
        self._show(force=True)

    def on_sessions_changed(self) -> None:
        self._pick_default()

    def _on_store(self, _store, frame) -> None:
        """Worker thread: queue the frame (the UI timer measures it)."""
        if not frame.roll and not frame.peak and not self.paused:
            self._queue.append(frame)

    def _device_menu(self, menu: QtWidgets.QMenu) -> None:
        fill_device_menu(menu, self._refs(), self.ref, lambda r: self.ctx.source_name(r) + ("" if r[0] == "live" else f"  [{r[0]}]"),
                         lambda r: self.set_device(r, pin=True), "(no oscilloscope or recording)")

    def _channels(self) -> List[str]:
        s = self.store()
        f = s.latest() if s is not None else None
        return list(f.channels) if f is not None else ["CH1", "CH2"]

    # ================================================================== the limits
    @property
    def limits(self) -> List[Limit]:
        return list(self.test.limits)

    def set_limits(self, limits: List[Limit]) -> None:
        """Replace the limits (a bound that is not a number or a limit that cannot work raises ``ValueError``); the statistics of an unchanged one are kept."""
        for lim in limits:
            problems = lim.problems()
            if problems:
                raise ValueError(f"the limit on {lim.label} cannot work: " + "; ".join(problems))
        self.test.set_limits(limits)
        self._show(force=True)

    def add_limit(self) -> None:
        dlg = LimitDialog(self, Limit("freq", self._channels()[0], None, None), self._channels())
        if dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            self.set_limits(self.limits + [dlg.result_limit()])

    def _selected(self) -> int:
        return self.table.currentRow() if 0 <= self.table.currentRow() < len(self.test.limits) else -1

    def edit_limit(self) -> None:
        i = self._selected()
        if i < 0:
            return
        dlg = LimitDialog(self, self.test.limits[i], self._channels())
        if dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            limits = self.limits
            limits[i] = dlg.result_limit()
            self.set_limits(limits)

    def remove_limit(self) -> None:
        i = self._selected()
        if i >= 0:
            self.set_limits([l for k, l in enumerate(self.limits) if k != i])

    def _toggled(self, item) -> None:
        if item.column() == 0 and 0 <= item.row() < len(self.test.limits):
            limits = self.limits
            limits[item.row()].enabled = item.checkState() == Qt.CheckState.Checked
            self.set_limits(limits)

    def _reset_counts(self) -> None:
        self.test.reset()
        self.mask_run.reset()
        self.frames = self.frames_ok = 0
        self.passed = None

    def reset(self) -> None:
        self._reset_counts()
        self._queue.clear()
        self._show(force=True)

    # ================================================================== the waveform mask
    def set_mask(self, mask: Optional[wm.WaveformMask], channel: Optional[str] = None) -> None:
        """Test every frame against ``mask`` (None: no mask) on ``channel`` from now on; the counts start again. ``ValueError`` for a mask that cannot work."""
        if mask is not None:
            problems = mask.problems()
            if problems:
                raise ValueError("the mask cannot work: " + "; ".join(problems))
        self.mask = mask
        if channel:
            self.mask_channel = str(channel)
        self.mask_run = wm.MaskRun(mask, self.mask_channel)
        self._reset_counts()
        self._queue.clear()
        self._show(force=True)

    def make_mask(self, channel: Optional[str] = None, frames: int = 10, tolerance: float = 0.1, time_tolerance: float = 0.0, relative: float = 0.0,
                  sigma: Optional[float] = None) -> wm.WaveformMask:
        """A mask from the newest ``frames`` frames the card has seen (``ValueError`` when it has seen none, or they do not fit); it is set at once."""
        ch = channel or self.mask_channel
        recent = [f for f in list(self._recent) if ch in f.channels][-int(frames):]
        if not recent:
            raise ValueError("the card has not seen a frame of that channel yet: run the scope first")
        mask = wm.from_reference(recent, ch, tolerance, time_tolerance, relative, sigma or None, f"{len(recent)} frame{'s' if len(recent) != 1 else ''} of {ch}")
        self.set_mask(mask, ch)
        return mask

    def _mask_menu(self, menu: QtWidgets.QMenu) -> None:
        menu.addAction("Make from the last frames…", self._mask_from_frames)
        menu.addAction("Load from a file…", self._load_mask)
        save = menu.addAction("Save to a file…", self._save_mask)
        save.setEnabled(self.mask is not None)
        off = menu.addAction("Remove the mask", lambda: self.set_mask(None))
        off.setEnabled(self.mask is not None)

    def _mask_from_frames(self) -> None:
        dlg = MaskDialog(self, self._channels(), len(self._recent))
        if dlg.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return
        try:
            self.make_mask(dlg.channel.currentText().strip(), dlg.frames.value(), dlg.tolerance.value(), dlg.time_tol.value() * 1e-6, dlg.relative.value() / 100.0,
                           dlg.sigma.value() or None)
        except ValueError as exc:
            QtWidgets.QMessageBox.warning(self, "Waveform mask", str(exc))

    def _load_mask(self) -> None:
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Load a waveform mask", "", "Mask (*.json);;All files (*)")
        if not path:
            return
        try:
            self.set_mask(wm.WaveformMask.from_json(open(path, encoding="utf-8").read()))
        except (OSError, ValueError) as exc:
            QtWidgets.QMessageBox.warning(self, "Waveform mask", f"Cannot use {path}: {exc}")

    def _save_mask(self) -> None:
        if self.mask is None:
            return
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Save the waveform mask", "golden.json", "Mask (*.json)")
        if path:
            try:
                open(path, "w", encoding="utf-8").write(self.mask.to_json())
            except OSError as exc:
                QtWidgets.QMessageBox.warning(self, "Waveform mask", f"Cannot write {path}: {exc}")
                return
            self.ctx.status_message.emit(f"Saved the mask to {path}")

    def _set_paused(self, on: bool) -> None:
        self.paused = bool(on)
        if on:
            self._queue.clear()
        self._show(force=True)

    # ================================================================== measuring and showing
    def refresh(self) -> None:
        if not self.isVisible() or self.ctx.display_paused:
            return
        self.process()
        self._show()

    def process(self, budget_s: float = BUDGET_S) -> int:
        """Measure the queued frames for at most ``budget_s``; the number measured."""
        done, t0 = 0, time.perf_counter()
        while self._queue and time.perf_counter() - t0 < budget_s and not self.paused:
            try:
                f = self._queue.popleft()
            except IndexError:
                break
            self._recent.append(f)
            verdicts = [v for v in (self.test.add_frame(f), self.mask_run.add_frame(f)) if v is not None]
            if verdicts:
                self.frames += 1
                self.passed = all(verdicts)
                self.frames_ok += 1 if self.passed else 0
                done += 1
        return done

    def _show(self, force: bool = False) -> None:
        key = (self.frames, len(self.test.limits), sum(1 for l in self.test.limits if l.enabled), self.mask is not None)
        now = time.monotonic()
        if not force and (key == self._painted or now - self._paint_t < PAINT_S):
            return
        self._painted, self._paint_t = key, now
        t = self.test
        enabled = [l for l in t.limits if l.enabled]
        if self.ref is None:
            text, colour = "NO SCOPE", TEXT_DIM
            self._message = "No oscilloscope: add one in the sidebar (or open a recording that holds scope frames)."
        elif not enabled and self.mask is None:
            text, colour = "NO LIMITS", TEXT_DIM
            self._message = "Add a limit: a measurement of a channel and the window it must stay in - or make a waveform mask."
        elif self.passed is None:
            text, colour = "WAITING", TEXT_DIM
            self._message = f"Waiting for frames of {self.ctx.source_name(self.ref)} ..."
        else:
            text, colour = ("PASS", OK) if self.passed else ("FAIL", ERR)
            failed = self.frames - self.frames_ok
            self._message = (f"{self.frames} frames tested · {self.frames_ok} passed · {failed} failed ({100.0 * self.frames_ok / self.frames:.1f} % pass)"
                             + ("" if failed == 0 else "   -   the run has failed") + ("   -   paused" if self.paused else ""))
        self.banner.setText(text)
        self.banner.setStyleSheet(f"color:{colour}; font-size:30px; font-weight:bold; background:transparent;")
        self.counts.setText(self._message)
        self._fill_table()

    def _fill_table(self) -> None:
        t = self.test
        self.table.blockSignals(True)
        self.table.setRowCount(len(t.limits) + (1 if self.mask is not None else 0))
        last = {r.limit.id: r for r in t.last}
        for i, lim in enumerate(t.limits):
            s = t.series(lim)
            r = last.get(lim.id)
            chk = QtWidgets.QTableWidgetItem()
            chk.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            chk.setCheckState(Qt.CheckState.Checked if lim.enabled else Qt.CheckState.Unchecked)
            worst = t.worst.get(lim.id)
            cells = [lim.label, lim.describe(), _fmt(r.value if r else None, lim.unit), _fmt(s.mean if s.n else None, lim.unit),
                     f"{_fmt(s.min, lim.unit)} … {_fmt(s.max, lim.unit)}" if s.n else "—", _fmt(worst, lim.unit), str(t.fails.get(lim.id, 0)),
                     "off" if not lim.enabled else "—" if r is None else "PASS" if r.passed else "FAIL" + (f": {r.reason}" if r.reason else "")]
            self.table.setItem(i, 0, chk)
            for c, text in enumerate(cells, 1):
                item = QtWidgets.QTableWidgetItem(text)
                if c in (3, 4, 5, 6, 7):
                    item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                if c == 8 and lim.enabled and r is not None:
                    item.setForeground(QtGui.QBrush(QtGui.QColor(OK if r.passed else ERR)))
                if c == 8 and r is not None and r.reason:
                    item.setToolTip(r.reason)
                if not lim.enabled:
                    item.setForeground(QtGui.QBrush(QtGui.QColor(TEXT_DIM)))
                self.table.setItem(i, c, item)
        if self.mask is not None:
            self._fill_mask_row(len(t.limits))
        self.table.blockSignals(False)
        self.table.resizeColumnsToContents()

    def _fill_mask_row(self, i: int) -> None:
        run, r = self.mask_run, self.mask_run.last
        mean = f"{run.violations / run.frames:.3g} outside / frame" if run.frames else "—"
        cells = [None, f"{self.mask_channel} waveform mask", self.mask.describe(), f"{r.violations} outside" if r is not None else "—", mean, "—",
                 _fmt(run.min_margin, "V") if run.min_margin is not None else "—", str(run.frames - run.frames_passed),
                 "—" if r is None else "PASS" if r.passed else "FAIL" + (f": {r.reason}" if r.reason else "")]
        for c, text in enumerate(cells):
            item = QtWidgets.QTableWidgetItem("" if text is None else text)
            if c == 0:
                item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            if c in (3, 4, 5, 6, 7):
                item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            if c == 8 and r is not None:
                item.setForeground(QtGui.QBrush(QtGui.QColor(OK if r.passed else ERR)))
                if r.reason:
                    item.setToolTip(r.reason)
            self.table.setItem(i, c, item)

    def summary(self) -> Dict:
        """The run so far: ``analysis.scope_tests.LimitTest.summary`` of the limits, ``mask`` (``analysis.waveform_mask.MaskRun.summary``; None without a mask) and
        ``overall`` - the frames tested and passed with the limits and the mask together."""
        out = self.test.summary()
        out["mask"] = self.mask_run.summary() if self.mask is not None else None
        out["overall"] = {"frames": self.frames, "passed": self.frames_ok, "failed": self.frames - self.frames_ok,
                          "ok": None if not self.frames else self.frames_ok == self.frames}
        return out

    def export_csv(self) -> None:
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Export limit test", "limit_test.csv", "CSV (*.csv)")
        if not path:
            return
        rows = [[r["channel"], r["kind"], "" if r["low"] is None else f"{r['low']:.9g}", "" if r["high"] is None else f"{r['high']:.9g}", r["n"],
                 "" if r["mean"] is None else f"{r['mean']:.9g}", "" if r["std"] is None else f"{r['std']:.9g}", "" if r["min"] is None else f"{r['min']:.9g}",
                 "" if r["max"] is None else f"{r['max']:.9g}", "" if r["worst_margin"] is None else f"{r['worst_margin']:.9g}", r["fails"], r["unit"]]
                for r in self.test.summary()["limits"]]
        export_table_csv(["channel", "measurement", "low", "high", "frames", "mean", "std", "min", "max", "worst_margin", "fails", "unit"], rows, path)
        self.ctx.status_message.emit(f"Exported {len(rows)} limits to {path}")

    # ================================================================== config
    def to_config(self) -> Dict:
        cfg = super().to_config()
        cfg.update(device=list(self.ref) if self.ref else (list(self._pending_ref) if self._pending_ref else None), pinned=self.pinned, paused=self.paused,
                   limits=[l.to_dict() for l in self.test.limits], mask=self.mask.to_dict() if self.mask is not None else None, mask_channel=self.mask_channel)
        return cfg

    def apply_config(self, cfg: Dict) -> None:
        super().apply_config(cfg)
        self.pinned = bool(cfg.get("pinned", self.pinned))
        good: List[Limit] = []
        for d in cfg.get("limits") or []:
            try:
                lim = Limit.from_dict(dict(d))
            except (TypeError, AttributeError):
                continue
            if not lim.problems():
                good.append(lim)
        if "limits" in cfg:
            self.test.set_limits(good)
        if "paused" in cfg:
            self.act_pause.setChecked(bool(cfg["paused"]))
        if "mask" in cfg:
            try:
                self.set_mask(wm.WaveformMask.from_dict(cfg["mask"]) if cfg["mask"] else None, cfg.get("mask_channel") or self.mask_channel)
            except (ValueError, TypeError, KeyError, AttributeError):
                self.set_mask(None)                                       # (a mask that cannot work is ignored)
        want = None
        if cfg.get("device"):
            want = (str(cfg["device"][0]), str(cfg["device"][1]))
        elif cfg.get("source"):                                          # (a script: source=<the id of a scope>: that one, and no other)
            want = ("live", str(cfg["source"]))
            self.pinned = True
        if want is not None and want != self.ref:
            self._pending_ref, self.ref = want, None
            self.pinned = True
        self._pick_default()
        self._show(force=True)

    def cleanup(self) -> None:
        super().cleanup()
        if self._store is not None:
            self._store.remove_listener(self._on_store)
            self._store = None
        for sig, slot in ((self.ctx.sources_changed, self._pick_default), (self.ctx.sessions_changed, self._pick_default),
                          (self.ctx.focus_source_changed, self._focus_changed)):
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
