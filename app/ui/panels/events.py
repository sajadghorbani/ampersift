"""Events panel: markers, annotations, UART pattern hits, logic edges, imported events."""
from __future__ import annotations

from typing import Dict, List, Optional

from PyQt6 import QtCore, QtGui, QtWidgets

from ...analysis.decoders import DECODERS, KIND_DECODED
from ...analysis.logic import find_edges
from ...core.events import (KIND_ANNOTATION, KIND_EDGE, KIND_EXTERNAL, KIND_MARKER, KIND_PATTERN, PERSISTED_KINDS, Event)
from ..context import AppContext
from ..dialogs import ImportEventsDialog, RulesDialog
from ..theme import mono_font
from ..workers import run_task
from .base import Panel

Qt = QtCore.Qt
KIND_LABELS = {KIND_MARKER: "Markers", KIND_ANNOTATION: "Annotations", KIND_PATTERN: "UART pattern hits",
               KIND_EDGE: "Logic edges", KIND_EXTERNAL: "External events", KIND_DECODED: "Decoded protocol data"}
MAX_ROWS = 4000


class EventsPanel(Panel):
    panel_type = "events"
    default_title = "Events"

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        self.session_id = "live"
        self.kinds = set(KIND_LABELS)
        self._last = None

        self.dataset = QtWidgets.QComboBox()
        self.header.addWidget(self.dataset)
        self.add_menu_button("Show ▾", self._kinds_menu, "Which kinds of events are listed")
        self.add_action("Add marker", "Add a marker at the end of the data (live) or the playhead", self._add_marker)
        self.add_menu_button("Tools ▾", self._tools_menu, "Rules, import, logic edge detection")
        self.table = QtWidgets.QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["Time (s)", "Kind", "Source", "Label", "Details"])
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(18)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setFont(mono_font(8))
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._menu)
        self.table.cellDoubleClicked.connect(self._goto)
        self._root.addWidget(self.table, 1)
        self.status = QtWidgets.QLabel("")
        self.status.setProperty("dim", True)
        self.status.setContentsMargins(6, 1, 6, 1)
        self._root.addWidget(self.status)
        self.dataset.currentIndexChanged.connect(self._dataset_changed)
        ctx.sessions_changed.connect(self.on_sessions_changed)
        self._fill_datasets()

    @property
    def session(self):
        return self.ctx.session(self.session_id)

    def _fill_datasets(self) -> None:
        self.dataset.blockSignals(True)
        self.dataset.clear()
        for sid, s in self.ctx.sessions.items():
            self.dataset.addItem("Live" if s.kind == "live" else f"▶ {s.name}", sid)
        self.dataset.setCurrentIndex(max(0, self.dataset.findData(self.session_id)))
        self.dataset.blockSignals(False)

    def on_sessions_changed(self) -> None:
        if self.session_id not in self.ctx.sessions:
            self.session_id = "live"
        self._fill_datasets()
        self._last = None

    def _dataset_changed(self) -> None:
        self.session_id = self.dataset.currentData() or "live"
        self._last = None

    def _kinds_menu(self, menu: QtWidgets.QMenu) -> None:
        for k, label in KIND_LABELS.items():
            a = menu.addAction(label)
            a.setCheckable(True)
            a.setChecked(k in self.kinds)
            a.toggled.connect(lambda on, kk=k: ((self.kinds.add if on else self.kinds.discard)(kk), setattr(self, "_last", None)))

    def _tools_menu(self, menu: QtWidgets.QMenu) -> None:
        menu.addAction("UART pattern rules…", lambda: RulesDialog(self, self.ctx).exec())
        menu.addAction("Import external events (CSV)…", self._import)
        menu.addAction("Detect logic edges…", self._edges)
        dec = menu.addMenu("Decode a logic channel as…")
        for name, d in DECODERS.items():
            dec.addAction(f"{name} — {d.description}", lambda n=name: self._decode(n))
        menu.addAction("Clear detected logic edges", lambda: (self.session.events.clear([KIND_EDGE]), setattr(self, "_last", None)))

    # ------------------------------------------------------------------ refresh
    def refresh(self) -> None:
        s = self.session
        if s is None or not self.isVisible():
            return
        key = (self.session_id, s.events.version, tuple(sorted(self.kinds)))
        if key == self._last:
            return
        self._last = key
        evs = s.events.all(self.kinds)
        total = len(evs)
        evs = evs[-MAX_ROWS:]
        self.table.setUpdatesEnabled(False)
        self.table.setRowCount(len(evs))
        for i, e in enumerate(evs):
            t = (e.t_ns + s.time_offset_ns) / 1e9
            detail = ""
            if e.t_end_ns is not None:
                detail = f"Δ {(e.t_end_ns - e.t_ns) / 1e6:.3f} ms"
            elif e.kind == KIND_PATTERN:
                detail = e.data.get("text", "")
            elif e.data:
                detail = ", ".join(f"{k}={v}" for k, v in e.data.items() if k != "text")
            vals = [f"{t:.6f}", e.kind, s.source_name(e.source_id) if e.source_id in s.sources else e.source_id, e.label, detail]
            for c, v in enumerate(vals):
                it = self.table.item(i, c)
                if it is None:
                    it = QtWidgets.QTableWidgetItem()
                    self.table.setItem(i, c, it)
                it.setText(v)
                it.setData(Qt.ItemDataRole.UserRole, e.id)
                if c == 3 and e.color:
                    it.setForeground(QtGui.QBrush(QtGui.QColor(e.color)))
        self.table.setUpdatesEnabled(True)
        self.status.setText(f"{total:,} event(s)" + (f" · showing the latest {MAX_ROWS:,}" if total > MAX_ROWS else ""))

    # ------------------------------------------------------------------ actions
    def _goto(self, row: int, col: int) -> None:
        it = self.table.item(row, 0)
        if it is not None:
            self.ctx.navigate.emit(float(it.text()), self.session_id)

    def _add_marker(self) -> None:
        s = self.session
        if self.ctx.playback_session == self.session_id and self.ctx.playhead_s is not None:
            t = int(self.ctx.session_ns(self.session_id, self.ctx.playhead_s))
        else:
            ext = s.time_extent()
            t = ext[1] if ext else s.clock.now()
        n = len(s.events.all((KIND_MARKER,))) + 1
        s.events.add(Event(t_ns=t, kind=KIND_MARKER, label=f"M{n}", color="#ffd23f"))

    def _selected_events(self) -> List[Event]:
        ids = {self.table.item(i.row(), 0).data(Qt.ItemDataRole.UserRole) for i in self.table.selectionModel().selectedRows()}
        return [e for e in self.session.events.all(self.kinds) if e.id in ids]

    def _menu(self, pos) -> None:
        evs = self._selected_events()
        menu = QtWidgets.QMenu(self)
        user = [e for e in evs if e.kind in PERSISTED_KINDS]
        if len(user) == 1:
            menu.addAction("Rename…", lambda: self._rename(user[0]))
        if user:
            menu.addAction(f"Delete {len(user)} event(s)", lambda: [self.session.events.remove(e.id) for e in user])
        if evs:
            menu.addAction("Go to", lambda: self.ctx.navigate.emit((evs[0].t_ns + self.session.time_offset_ns) / 1e9, self.session_id))
        menu.addAction("Add marker", self._add_marker)
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _rename(self, e: Event) -> None:
        text, ok = QtWidgets.QInputDialog.getText(self, "Rename", "Label:", text=e.label)
        if ok:
            self.session.events.update(e.id, label=text)

    def _import(self) -> None:
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Import events", "", "CSV (*.csv *.txt);;All files (*)")
        if not path:
            return
        dlg = ImportEventsDialog(self, path)
        if dlg.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return
        try:
            evs = dlg.events(self.session.clock)
        except (ValueError, OSError) as exc:
            QtWidgets.QMessageBox.warning(self, "Import failed", str(exc))
            return
        for e in evs:
            self.session.events.add(e)
        self.status.setText(f"Imported {len(evs):,} event(s)")

    def _edges(self) -> None:
        s = self.session
        refs = [(self.session_id, sid) for sid in s.stream_ids() if s.streams[sid].with_logic]
        if not refs:
            QtWidgets.QMessageBox.information(self, "Logic edges", "No device with logic data in this dataset.")
            return
        dlg = QtWidgets.QDialog(self)
        dlg.setWindowTitle("Detect logic edges")
        form = QtWidgets.QFormLayout(dlg)
        dev = QtWidgets.QComboBox()
        for r in refs:
            dev.addItem(self.ctx.source_name(r), r[1])
        ch = QtWidgets.QComboBox()
        for c in range(8):
            ch.addItem(f"D{c}", c)
        kind = QtWidgets.QComboBox()
        for k in ("both", "rising", "falling"):
            kind.addItem(k, k)
        scope = QtWidgets.QComboBox()
        scope.addItem("Whole dataset", "all")
        scope.addItem("Selected window / visible range", "sel")
        form.addRow("Device", dev)
        form.addRow("Channel", ch)
        form.addRow("Edges", kind)
        form.addRow("Range", scope)
        bb = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(dlg.accept)
        bb.rejected.connect(dlg.reject)
        form.addRow(bb)
        if dlg.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return
        sid = dev.currentData()
        stream = s.streams[sid]
        sel = self.ctx.selection
        if scope.currentData() == "sel" and sel is not None:
            a, b = self.ctx.session_ns(self.session_id, sel.t0_s), self.ctx.session_ns(self.session_id, sel.t1_s)
        else:
            ext = stream.time_range()
            a, b = (ext if ext else (0, 0))
        c, k = ch.currentData(), kind.currentData()
        self.status.setText("Detecting edges…")

        def work(cancel, prog):
            return find_edges(stream, c, a, b, rising=k in ("rising", "both"), falling=k in ("falling", "both"),
                              limit=20000, cancel=cancel)

        def done(res):
            for e in res.edges:
                s.events.add(e.to_event(sid, f"{stream.name} D{c}"))
            msg = f"{len(res.edges):,} edge(s) added"
            if res.truncated:
                msg += " (stopped at 20,000)"
            if res.unresolved_blocks:
                msg += f" · {res.unresolved_blocks} edge(s) in the trimmed part of the live buffer could not be located"
            self.status.setText(msg)
            self.kinds.add(KIND_EDGE)

        run_task(work, on_done=done, on_fail=lambda e: self.status.setText(f"Failed: {e}"))

    def _decode(self, name: str) -> None:
        s = self.session
        refs = [sid for sid in s.stream_ids() if s.streams[sid].with_logic]
        if not refs:
            QtWidgets.QMessageBox.information(self, "Decode", "No device with logic data in this dataset.")
            return
        dec = DECODERS[name]
        dlg = QtWidgets.QDialog(self)
        dlg.setWindowTitle(f"Decode: {name}")
        form = QtWidgets.QFormLayout(dlg)
        dev = QtWidgets.QComboBox()
        for sid in refs:
            dev.addItem(s.source_name(sid), sid)
        ch = QtWidgets.QComboBox()
        for c in range(8):
            ch.addItem(f"D{c}", c)
        scope = QtWidgets.QComboBox()
        scope.addItem("Selected window / visible range", "sel")
        scope.addItem("Whole dataset", "all")
        form.addRow("Device", dev)
        form.addRow("Channel", ch)
        form.addRow("Range", scope)
        widgets = {}
        for pname, (default, help_) in dec.params.items():
            if isinstance(default, bool):
                w = QtWidgets.QCheckBox()
                w.setChecked(default)
            elif isinstance(default, int):
                w = QtWidgets.QSpinBox()
                w.setRange(0, 10_000_000)
                w.setValue(default)
            else:
                w = QtWidgets.QLineEdit(str(default))
            w.setToolTip(help_)
            widgets[pname] = w
            form.addRow(pname, w)
        bb = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(dlg.accept)
        bb.rejected.connect(dlg.reject)
        form.addRow(bb)
        if dlg.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return
        sid, c = dev.currentData(), ch.currentData()
        stream = s.streams[sid]
        params = {}
        for pname, w in widgets.items():
            params[pname] = w.isChecked() if isinstance(w, QtWidgets.QCheckBox) else w.value() if isinstance(w, QtWidgets.QSpinBox) else w.text()
        sel = self.ctx.selection
        if scope.currentData() == "sel" and sel is not None:
            a, b = self.ctx.session_ns(self.session_id, sel.t0_s), self.ctx.session_ns(self.session_id, sel.t1_s)
        else:
            a, b = stream.time_range() or (0, 0)
        self.status.setText("Decoding…")

        def work(cancel, prog):
            return dec.fn(stream, c, a, b, **params)

        def done(evs):
            for e in evs:
                s.events.add(e)
            self.kinds.add(KIND_DECODED)
            self._last = None
            errs = sum(e.data.get("errors", 0) for e in evs)
            self.status.setText(f"{len(evs)} decoded burst(s)" + (f", {errs} byte error(s)" if errs else ""))

        def fail(msg):
            self.status.setText("")
            QtWidgets.QMessageBox.warning(self, "Decode failed", msg)

        run_task(work, on_done=done, on_fail=fail)

    def to_config(self) -> Dict:
        cfg = super().to_config()
        cfg["kinds"] = sorted(self.kinds)
        return cfg

    def apply_config(self, cfg: Dict) -> None:
        super().apply_config(cfg)
        self.kinds = set(cfg.get("kinds", KIND_LABELS))
        self._last = None

    def cleanup(self) -> None:
        super().cleanup()
        try:
            self.ctx.sessions_changed.disconnect(self.on_sessions_changed)
        except (TypeError, RuntimeError):
            pass
