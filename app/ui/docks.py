"""Errors dock."""
from __future__ import annotations

from PyQt6 import QtCore, QtGui, QtWidgets

from .context import AppContext
from .theme import ERR, TEXT_DIM, WARN

Qt = QtCore.Qt


class ErrorsWidget(QtWidgets.QWidget):
    LEVEL_COLORS = {"error": ERR, "warning": WARN, "info": TEXT_DIM}

    def __init__(self, ctx: AppContext) -> None:
        super().__init__()
        self.ctx = ctx
        self._seen = 0
        self._session_id = "live"
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        tb = QtWidgets.QToolBar()
        self.dataset = QtWidgets.QComboBox()
        self.dataset.currentIndexChanged.connect(self._dataset_changed)
        tb.addWidget(self.dataset)
        self.only_problems = QtWidgets.QCheckBox("Hide info")
        self.only_problems.toggled.connect(lambda _: self._reload())
        tb.addWidget(self.only_problems)
        tb.addAction("Copy", self._copy)
        tb.addAction("Clear", self._clear)
        lay.addWidget(tb)
        self.table = QtWidgets.QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["Time (s)", "Source", "Level", "Message"])
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(18)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setColumnWidth(0, 80)
        self.table.setColumnWidth(1, 110)
        self.table.setColumnWidth(2, 60)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        lay.addWidget(self.table, 1)
        ctx.sessions_changed.connect(self._fill_datasets)
        self._fill_datasets()

    def _fill_datasets(self) -> None:
        self.dataset.blockSignals(True)
        self.dataset.clear()
        for sid, s in self.ctx.sessions.items():
            self.dataset.addItem("Live" if s.kind == "live" else f"▶ {s.name}", sid)
        i = self.dataset.findData(self._session_id)
        if i < 0:
            self._session_id = "live"
            i = 0
        self.dataset.setCurrentIndex(i)
        self.dataset.blockSignals(False)
        self._reload()

    def _dataset_changed(self) -> None:
        self._session_id = self.dataset.currentData() or "live"
        self._reload()

    def _reload(self) -> None:
        self.table.setRowCount(0)
        self._seen = 0
        self.refresh()

    def _clear(self) -> None:
        s = self.ctx.session(self._session_id)
        if s:
            s.errors.clear()
        self._reload()

    def _copy(self) -> None:
        rows = []
        for r in range(self.table.rowCount()):
            rows.append("\t".join(self.table.item(r, c).text() for c in range(4)))
        QtWidgets.QApplication.clipboard().setText("\n".join(rows))

    def refresh(self) -> None:
        s = self.ctx.session(self._session_id)
        if s is None:
            return
        if s.errors.seq == self._seen and self.table.rowCount():
            return
        recs = s.errors.snapshot()
        self._seen = s.errors.seq
        if self.only_problems.isChecked():
            recs = [r for r in recs if r.level != "info"]
        bar = self.table.verticalScrollBar()
        at_end = bar.value() >= bar.maximum() - 2
        self.table.setUpdatesEnabled(False)
        self.table.setRowCount(len(recs))
        for i, r in enumerate(recs):
            vals = [f"{r.t_ns / 1e9:.3f}", s.source_name(r.source_id) if r.source_id in s.sources else r.source_id, r.level, r.message]
            for c, v in enumerate(vals):
                it = self.table.item(i, c)
                if it is None:
                    it = QtWidgets.QTableWidgetItem()
                    self.table.setItem(i, c, it)
                it.setText(v)
                it.setForeground(QtGui.QBrush(QtGui.QColor(self.LEVEL_COLORS.get(r.level, TEXT_DIM) if c in (2, 3) else "#d7dce2")))
                if r.hint:
                    it.setToolTip(f"{r.message}\n\n→ {r.hint}")
        self.table.setUpdatesEnabled(True)
        if at_end:
            self.table.scrollToBottom()
