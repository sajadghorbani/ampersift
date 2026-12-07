"""Virtualised table model over a LogView: only visible rows are ever materialised."""
from __future__ import annotations

from typing import Optional

from PyQt6 import QtCore, QtGui

from ..analysis.rules import RuleEngine
from ..core.clock import wall_text
from ..storage.log_store import (FLAG_DECODE_ERR, FLAG_NOTICE, FLAG_PARTIAL, LEVEL_NAMES, LogView, detect_level)
from ..storage.session import Session
from .theme import LEVEL_COLORS, MONO_TEXT, TEXT_DIM, dot_icon, mono_font

Qt = QtCore.Qt
COL_TIME, COL_SOURCE, COL_LEVEL, COL_MSG = 0, 1, 2, 3
HEADERS = ["Time", "Source", "Level", "Message"]


class LogTableModel(QtCore.QAbstractTableModel):
    def __init__(self, view: LogView, session: Session, rules: Optional[RuleEngine] = None) -> None:
        super().__init__()
        self.view = view
        self.session = session
        self.rules = rules
        self.time_mode = "wall"             # wall | session | delta
        self._count = len(view)
        self._base = view.store.start
        self._font = mono_font(9)
        self._font_level = QtGui.QFont(self._font)
        self._font_level.setBold(True)
        self._font_level.setPointSize(8)
        self._font_notice = QtGui.QFont(self._font)
        self._font_notice.setItalic(True)
        self._font_level_notice = QtGui.QFont(self._font_level)
        self._font_level_notice.setItalic(True)
        self._offset_s = session.time_offset_ns / 1e9

    # -- structure ---------------------------------------------------------
    def rowCount(self, parent=QtCore.QModelIndex()) -> int:
        return 0 if parent.isValid() else self._count

    def columnCount(self, parent=QtCore.QModelIndex()) -> int:
        return 0 if parent.isValid() else 4

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            if section == COL_TIME:
                return {"session": "Time (s)", "wall": "Time", "delta": "Δ prev (s)"}[self.time_mode]
            return HEADERS[section]
        return None

    def set_view(self, view: LogView) -> None:
        self.beginResetModel()
        self.view = view
        self._count = len(view)
        self._base = view.store.start
        self._offset_s = self.session.time_offset_ns / 1e9
        self.endResetModel()

    def set_time_mode(self, mode: str) -> None:
        self.time_mode = mode
        self.headerDataChanged.emit(Qt.Orientation.Horizontal, COL_TIME, COL_TIME)
        if self._count:
            self.dataChanged.emit(self.index(0, COL_TIME), self.index(self._count - 1, COL_TIME))

    def refresh(self) -> int:
        """Sync with the store; returns the number of rows appended."""
        v = self.view
        added = 0
        if v.identity:
            start, end = v.store.start, v.store.end
            removed = min(max(0, start - self._base), self._count)
            if removed:
                self.beginRemoveRows(QtCore.QModelIndex(), 0, removed - 1)
                self._count -= removed
                self._base = start
                self.endRemoveRows()
            elif start > self._base:
                self._base = start
            total = end - start
            if total > self._count:
                added = total - self._count
                self.beginInsertRows(QtCore.QModelIndex(), self._count, total - 1)
                self._count = total
                self.endInsertRows()
        else:
            removed, new = v.refresh()
            removed = min(removed, self._count)
            if removed:
                self.beginRemoveRows(QtCore.QModelIndex(), 0, removed - 1)
                self._count -= removed
                self.endRemoveRows()
            total = len(v)
            if total > self._count:
                added = total - self._count
                self.beginInsertRows(QtCore.QModelIndex(), self._count, total - 1)
                self._count = total
                self.endInsertRows()
        return added

    # -- data -------------------------------------------------------------------
    def _row(self, r: int):
        return self.view.store.get(self.view.seq_at(r))

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not (0 <= index.row() < self._count):
            return None
        row = self._row(index.row())
        if row is None:
            return None
        col = index.column()
        notice = bool(row.flags & FLAG_NOTICE)
        if role == Qt.ItemDataRole.DisplayRole:
            if col == COL_TIME:
                return self._time_text(index.row(), row)
            if col == COL_SOURCE:
                return self.session.source_name(row.source_id)
            if col == COL_LEVEL:
                return "" if notice else LEVEL_NAMES[detect_level(row.text)]
            return row.text
        if role == Qt.ItemDataRole.DecorationRole and col == COL_SOURCE:
            return dot_icon(self.session.source_color(row.source_id))
        if role == Qt.ItemDataRole.ForegroundRole:
            if notice:
                return QtGui.QBrush(QtGui.QColor(TEXT_DIM))
            if col == COL_LEVEL:
                return QtGui.QBrush(QtGui.QColor(LEVEL_COLORS.get(LEVEL_NAMES[detect_level(row.text)], TEXT_DIM)))
            if col == COL_TIME:
                return QtGui.QBrush(QtGui.QColor(MONO_TEXT))
            return None
        if role == Qt.ItemDataRole.BackgroundRole and col == COL_MSG and self.rules is not None and not notice:
            color = self.rules.first_match_color(row.source_id, row.text)
            if color:
                c = QtGui.QColor(color)
                c.setAlpha(55)
                return QtGui.QBrush(c)
            return None
        if role == Qt.ItemDataRole.FontRole:
            if col == COL_LEVEL:
                return self._font_level_notice if notice else self._font_level
            return self._font_notice if notice else self._font
        if role == Qt.ItemDataRole.ToolTipRole:
            bits = []
            if row.flags & FLAG_PARTIAL:
                bits.append("flushed without line terminator")
            if row.flags & FLAG_DECODE_ERR:
                bits.append("contained undecodable bytes")
            return f"seq {row.seq} · t = {row.t_ns / 1e9:.9f} s" + (" · " + ", ".join(bits) if bits else "")
        if role == Qt.ItemDataRole.UserRole:
            return row.seq
        if role == Qt.ItemDataRole.UserRole + 1:
            return row.t_ns
        return None

    def _time_text(self, r: int, row) -> str:
        t = row.t_ns
        if self.time_mode == "wall":
            wall = self.session.clock.to_wall_ns(t) / 1e9
            return wall_text(wall) or "--"
        if self.time_mode == "delta":
            if r == 0:
                return "—"
            prev = self.view.store.time_of(self.view.seq_at(r - 1))
            return "—" if prev is None else f"{(t - prev) / 1e9:+.6f}"
        return f"{t / 1e9 + self._offset_s:.6f}"
