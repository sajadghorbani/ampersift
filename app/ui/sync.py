"""Synchronisation bus linking charts and log panels.

A *sync group* is a named set of panels.  Each panel joins at most one group
(``""`` = independent).  Group flags control what is shared:

    link_range      zoom / pan of the time axis
    link_cursor     hover cursor
    link_selection  selected time (UART row <-> chart point) and selected windows

Which power traces and UART sources take part in a group is decided by each
panel's own source selection, so one group can mix any devices and recordings.
All times on the bus are *display seconds* (session seconds + the dataset's
display offset), so panels showing different datasets stay comparable.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List

from PyQt6 import QtCore


@dataclass
class SyncGroup:
    name: str
    link_range: bool = True
    link_cursor: bool = True
    link_selection: bool = True

    def to_dict(self) -> dict:
        return {"link_range": self.link_range, "link_cursor": self.link_cursor, "link_selection": self.link_selection}


class SyncBus(QtCore.QObject):
    range_changed = QtCore.pyqtSignal(str, float, float, object)     # group, t0_s, t1_s, origin
    cursor_moved = QtCore.pyqtSignal(str, float, object)             # group, t_s (nan = hide), origin
    time_selected = QtCore.pyqtSignal(str, float, object)            # group, t_s, origin
    window_selected = QtCore.pyqtSignal(str, float, float, object)   # group, t0_s, t1_s, origin
    groups_changed = QtCore.pyqtSignal()

    def __init__(self, groups: Dict[str, dict] | None = None) -> None:
        super().__init__()
        self.groups: Dict[str, SyncGroup] = {}
        for name, d in (groups or {}).items():
            self.groups[name] = SyncGroup(name, **{k: bool(v) for k, v in d.items() if k in
                                                  ("link_range", "link_cursor", "link_selection")})
        if not self.groups:
            for n in "ABCD":
                self.groups[n] = SyncGroup(n)

    def names(self) -> List[str]:
        return list(self.groups)

    def set_groups(self, groups: Dict[str, SyncGroup]) -> None:
        self.groups = dict(groups)
        self.groups_changed.emit()

    def to_dict(self) -> dict:
        return {n: g.to_dict() for n, g in self.groups.items()}

    # -- emitters honour the per-group switches -----------------------------
    def emit_range(self, group: str, t0: float, t1: float, origin) -> None:
        g = self.groups.get(group)
        if g and g.link_range:
            self.range_changed.emit(group, t0, t1, origin)

    def emit_cursor(self, group: str, t: float, origin) -> None:
        g = self.groups.get(group)
        if g and g.link_cursor:
            self.cursor_moved.emit(group, t, origin)

    def emit_time(self, group: str, t: float, origin) -> None:
        g = self.groups.get(group)
        if g and g.link_selection:
            self.time_selected.emit(group, t, origin)

    def emit_window(self, group: str, t0: float, t1: float, origin) -> None:
        g = self.groups.get(group)
        if g and g.link_selection:
            self.window_selected.emit(group, t0, t1, origin)
