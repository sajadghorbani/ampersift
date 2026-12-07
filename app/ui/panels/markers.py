"""Markers panel: user-defined events (wakeup, sleep, transmission, ...) as a compact list."""
from __future__ import annotations

from typing import Dict, Optional

from PyQt6 import QtCore, QtWidgets

from ...core.clock import wall_text
from ...core.events import KIND_MARKER, Event
from ..context import AppContext
from ..theme import BLUE, CYAN, GREEN, ORANGE, PURPLE
from .base import Panel

Qt = QtCore.Qt
BADGE_COLORS = [GREEN, BLUE, ORANGE, PURPLE, CYAN, "#ff6fb5", "#ffd23f"]
PRESET_LABELS = ["Wakeup", "Sleep", "Transmission", "Reception", "Sensor read", "Error"]
MAX_ROWS = 300


class MarkersPanel(Panel):
    panel_type = "markers"
    default_title = "Markers"
    has_header = False

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        self.session_id = "live"
        self._last = None
        self.list = QtWidgets.QListWidget()
        self.list.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self._menu)
        self.list.itemDoubleClicked.connect(self._goto)
        self._root.addWidget(self.list, 1)
        foot = QtWidgets.QHBoxLayout()
        foot.setContentsMargins(10, 4, 10, 8)
        self.empty = QtWidgets.QLabel("No markers")
        self.empty.setToolTip("Press M on a chart, or use Add Marker")
        self.empty.setProperty("dim", True)
        foot.addWidget(self.empty, 1)
        btn = QtWidgets.QPushButton("Add Marker")
        btn.clicked.connect(self.add_marker_dialog)
        foot.addWidget(btn)
        self._root.addLayout(foot)

    @property
    def session(self):
        return self.ctx.session(self.session_id) or self.ctx.live

    def _target_session(self):
        """Markers go to the dataset the user is looking at: the playback session, else live."""
        sid = self.ctx.playback_session or "live"
        return self.ctx.session(sid) or self.ctx.live

    def on_sessions_changed(self) -> None:
        self._last = None

    def refresh(self) -> None:
        sess = self._target_session()
        self.session_id = sess.id
        key = (sess.id, sess.events.version)
        if key == self._last or not self.isVisible():
            return
        self._last = key
        evs = sess.events.all((KIND_MARKER,))[-MAX_ROWS:]
        self.list.setUpdatesEnabled(False)
        self.list.clear()
        for i, e in enumerate(evs):
            it = QtWidgets.QListWidgetItem()
            it.setData(Qt.ItemDataRole.UserRole, e.id)
            it.setSizeHint(QtCore.QSize(10, 26))
            self.list.addItem(it)
            self.list.setItemWidget(it, self._row_widget(sess, e, i))
        self.list.setUpdatesEnabled(True)
        self.empty.setVisible(not evs)

    def _row_widget(self, sess, e: Event, i: int) -> QtWidgets.QWidget:
        w = QtWidgets.QWidget()
        lay = QtWidgets.QHBoxLayout(w)
        lay.setContentsMargins(8, 0, 8, 0)
        col = BADGE_COLORS[i % len(BADGE_COLORS)]
        badge = QtWidgets.QLabel(f"M{i + 1}")
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        badge.setFixedSize(26, 16)
        badge.setStyleSheet(f"background:{col}; color:#06101f; border-radius:8px; font-size:7.5pt; font-weight:700;")
        w_ = sess.clock.to_wall_ns(e.t_ns) / 1e9
        ts = wall_text(w_) or "--"
        name = QtWidgets.QLabel(f"M{i + 1}")
        time_l = QtWidgets.QLabel(ts)
        time_l.setProperty("dim", True)
        label = QtWidgets.QLabel(e.label)
        lay.addWidget(badge)
        lay.addWidget(name)
        lay.addWidget(time_l)
        lay.addSpacing(12)
        lay.addWidget(label, 1)
        w.setStyleSheet("background: transparent;")
        return w

    def _selected(self) -> Optional[Event]:
        it = self.list.currentItem()
        if it is None:
            return None
        eid = it.data(Qt.ItemDataRole.UserRole)
        return next((e for e in self.session.events.all((KIND_MARKER,)) if e.id == eid), None)

    def _goto(self, _item) -> None:
        e = self._selected()
        if e is not None:
            self.ctx.navigate.emit((e.t_ns + self.session.time_offset_ns) / 1e9, self.session_id)

    def _menu(self, pos) -> None:
        e = self._selected()
        m = QtWidgets.QMenu(self)
        if e is not None:
            m.addAction("Go to marker", lambda: self._goto(None))
            m.addAction("Rename…", lambda: self._rename(e))
            m.addAction("Delete", lambda: self.session.events.remove(e.id))
        m.addAction("Add marker…", self.add_marker_dialog)
        m.exec(self.list.viewport().mapToGlobal(pos))

    def _rename(self, e: Event) -> None:
        text, ok = QtWidgets.QInputDialog.getText(self, "Rename marker", "Description:", text=e.label)
        if ok:
            self.session.events.update(e.id, label=text)

    def _now_ns(self, sess) -> int:
        if self.ctx.playback_session == sess.id and self.ctx.playhead_s is not None:
            return int(self.ctx.session_ns(sess.id, self.ctx.playhead_s))
        if sess.kind == "live":
            return sess.clock.now()
        ext = sess.time_extent()
        return ext[1] if ext else 0

    def add_marker_dialog(self) -> None:
        sess = self._target_session()
        d = QtWidgets.QDialog(self)
        d.setWindowTitle("Add marker")
        form = QtWidgets.QFormLayout(d)
        combo = QtWidgets.QComboBox()
        combo.setEditable(True)
        combo.addItems(PRESET_LABELS)
        form.addRow("Description", combo)
        where = QtWidgets.QComboBox()
        where.addItem("Now" if sess.kind == "live" else "End of data", "now")
        if self.ctx.active_chart is not None and getattr(self.ctx.active_chart, "_cursor_t", None) is not None:
            where.addItem("At the chart cursor", "cursor")
        if self.ctx.playhead_s is not None and self.ctx.playback_session == sess.id:
            where.addItem("At the playhead", "playhead")
        form.addRow("Time", where)
        bb = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(d.accept)
        bb.rejected.connect(d.reject)
        form.addRow(bb)
        if d.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return
        mode = where.currentData()
        if mode == "cursor":
            t = int(self.ctx.session_ns(sess.id, self.ctx.active_chart._cursor_t))
        elif mode == "playhead":
            t = int(self.ctx.session_ns(sess.id, self.ctx.playhead_s))
        else:
            t = self._now_ns(sess)
        sess.events.add(Event(t_ns=t, kind=KIND_MARKER, label=combo.currentText().strip() or "Marker", color="#ffd23f"))
        self._last = None

    def to_config(self) -> Dict:
        return super().to_config()
