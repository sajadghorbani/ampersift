"""Monitor widgets: a live channel table, a timestamped data log, a hexadecimal viewer, a decoded message list and a packet inspector.

The first two show the channels chosen in the card's menu (``ChannelPanel``); the last three read the UART log: every line of the
chosen source (or of all of them), as bytes, as decoded fields (JSON, key=value, comma separated numbers, hex bytes) or as packets
with their checksum checked against the usual suspects (sum, xor, CRC-16 / Modbus).
"""
from __future__ import annotations

import csv
import time
import zlib
from typing import Dict, List, Optional, Tuple

import numpy as np
from PyQt6 import QtCore, QtGui, QtWidgets

from ..channels import ChannelData, parse_line, si_split
from ..context import AppContext
from ..theme import GREEN, TEXT_DIM, mono_font
from .base import Panel
from .w_base import ChannelPanel, channel_color

Qt = QtCore.Qt


def wall_text(t_wall_s: float) -> str:
    lt = time.localtime(t_wall_s)
    return f"{time.strftime('%H:%M:%S', lt)}.{int((t_wall_s % 1) * 1000):03d}"


# ---------------------------------------------------------------------------------------------------------- tables
class RowsModel(QtCore.QAbstractTableModel):
    """A table of text cells that grows at the end and forgets its oldest rows; a cell may carry its own colour."""

    def __init__(self, headers: List[str], max_rows: int = 1000) -> None:
        super().__init__()
        self.headers = list(headers)
        self.max_rows = max_rows
        self.rows: List[List[str]] = []
        self.colors: List[Dict[int, str]] = []
        self.align_right: set = set()

    def rowCount(self, parent=QtCore.QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QtCore.QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.headers)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.headers[section]
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        if role == Qt.ItemDataRole.DisplayRole:
            return self.rows[index.row()][index.column()]
        if role == Qt.ItemDataRole.ForegroundRole:
            c = self.colors[index.row()].get(index.column())
            return QtGui.QBrush(QtGui.QColor(c)) if c else None
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return int((Qt.AlignmentFlag.AlignRight if index.column() in self.align_right else Qt.AlignmentFlag.AlignLeft)
                       | Qt.AlignmentFlag.AlignVCenter)
        return None

    def set_rows(self, rows: List[List[str]], colors: Optional[List[Dict[int, str]]] = None) -> None:
        self.beginResetModel()
        self.rows = rows[-self.max_rows:]
        self.colors = (colors or [{} for _ in rows])[-self.max_rows:]
        self.endResetModel()

    def append(self, rows: List[List[str]], colors: Optional[List[Dict[int, str]]] = None) -> None:
        if not rows:
            return
        colors = colors or [{} for _ in rows]
        first = len(self.rows)
        self.beginInsertRows(QtCore.QModelIndex(), first, first + len(rows) - 1)
        self.rows += rows
        self.colors += colors
        self.endInsertRows()
        extra = len(self.rows) - self.max_rows
        if extra > 0:
            self.beginRemoveRows(QtCore.QModelIndex(), 0, extra - 1)
            del self.rows[:extra]
            del self.colors[:extra]
            self.endRemoveRows()

    def clear(self) -> None:
        self.set_rows([])


def make_table(model: RowsModel, stretch_col: int = -1) -> QtWidgets.QTableView:
    t = QtWidgets.QTableView()
    t.setModel(model)
    t.setShowGrid(False)
    t.setAlternatingRowColors(False)
    t.verticalHeader().setVisible(False)
    t.verticalHeader().setDefaultSectionSize(22)
    t.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
    t.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
    t.setVerticalScrollMode(QtWidgets.QAbstractItemView.ScrollMode.ScrollPerPixel)
    t.setHorizontalScrollMode(QtWidgets.QAbstractItemView.ScrollMode.ScrollPerPixel)
    hh = t.horizontalHeader()
    hh.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    for c in range(model.columnCount()):
        hh.setSectionResizeMode(c, QtWidgets.QHeaderView.ResizeMode.Stretch if c == stretch_col else
                                QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
    return t


def at_bottom(view: QtWidgets.QAbstractItemView) -> bool:
    bar = view.verticalScrollBar()
    return bar.value() >= bar.maximum() - 4


# =============================================================================================================== live data
class LiveDataPanel(ChannelPanel):
    """The channels in a table: the value now, and the smallest, the largest and the mean value of the window."""
    panel_type = "w_live"
    default_title = "Live Data"
    default_count = 6
    refresh_div = 8

    def build(self) -> QtWidgets.QWidget:
        self.model = RowsModel(["Channel", "Value", "Min", "Max", "Avg"])
        self.model.align_right = {1, 2, 3, 4}
        self.table = make_table(self.model, stretch_col=0)
        return self.table

    def update_view(self, chans: List[ChannelData]) -> None:
        rows, colors = [], []
        for i, c in enumerate(chans):
            last = c.latest()
            st = c.stats(self.window_s)

            def fmt(v: Optional[float]) -> str:
                n, u = si_split(v if v is not None else float("nan"), c.unit)
                return f"{n} {u}".strip()
            rows.append([f"●  {c.label}", fmt(last[1] if last else None), fmt(st["min"] if st else None), fmt(st["max"] if st else None),
                         fmt(st["mean"] if st else None)])
            colors.append({0: channel_color(i)})
        self.model.set_rows(rows, colors)
        for r in range(len(rows)):
            self.table.setRowHeight(r, 28)


# =============================================================================================================== data log
class DataLogPanel(ChannelPanel):
    """A timestamped table of the readings: one row per reading of the first channel, the others as they were at that moment."""
    panel_type = "w_datalog"
    default_title = "Data Log"
    default_count = 4
    default_window = 60.0
    default_options = {"follow": True}
    MAX_ROWS = 250
    refresh_div = 10                                             # (a table of text: 3 times a second)

    def build(self) -> QtWidgets.QWidget:
        self.model = RowsModel(["Time"], self.MAX_ROWS)
        self.table = make_table(self.model)
        self._sig = None
        return self.table

    def fill_extra_menu(self, menu: QtWidgets.QMenu) -> None:
        a = menu.addAction("Follow the newest row")
        a.setCheckable(True)
        a.setChecked(bool(self.options.get("follow", True)))
        a.toggled.connect(lambda on: self.set_option("follow", bool(on)))
        menu.addAction("Export CSV…", self.export_csv)

    def table_rows(self, chans: List[ChannelData]) -> Tuple[List[str], List[List[str]]]:
        lead = chans[0]
        t, v = lead.values(self.window_s)
        t = t[-self.MAX_ROWS:]
        cols = [v[-self.MAX_ROWS:]]
        for c in chans[1:]:
            tc, vc = c.values(self.window_s)
            if not len(tc):
                cols.append(np.full(len(t), np.nan))
                continue
            idx = np.clip(np.searchsorted(tc, t, side="right") - 1, 0, len(tc) - 1)
            cols.append(np.where(t >= tc[0] - 1e-9, vc[idx], np.nan))
        wall0 = lead.wall_s(0.0)
        rows = []
        for k in range(len(t)):
            row = [wall_text(wall0 + float(t[k]))]
            for c, col in zip(chans, cols):
                n, u = si_split(float(col[k]), c.unit)
                row.append(f"{n} {u}".strip())
            rows.append(row)
        return ["Time"] + [c.label for c in chans], rows

    def update_view(self, chans: List[ChannelData]) -> None:
        headers, rows = self.table_rows(chans)
        sig = (tuple(headers), len(rows), rows[-1][:1] if rows else None)
        if sig == self._sig:
            return
        self._sig = sig
        self.model.headers = headers
        self.model.set_rows(rows)
        self.model.headerDataChanged.emit(Qt.Orientation.Horizontal, 0, len(headers) - 1)
        self.model.align_right = set(range(1, len(headers)))
        if self.options.get("follow", True):
            self.table.scrollToBottom()

    def export_csv(self) -> None:
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Export the data log", "data_log.csv", "CSV (*.csv)")
        if not path:
            return
        chans = self.channels()
        if not chans:
            return
        headers, rows = self.table_rows(chans)
        with open(path, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(headers)
            w.writerows(rows)
        self.ctx.status_message.emit(f"Saved {len(rows)} rows to {path}")


# ============================================================================================================ log widgets
def checksum_of(data: bytes) -> str:
    """Which common checksum the last byte(s) of a packet match ("sum8", "xor8", "crc16"), or an empty string."""
    if len(data) < 3:
        return ""
    body, last = data[:-1], data[-1]
    if sum(body) & 0xFF == last:
        return "sum8"
    x = 0
    for b in body:
        x ^= b
    if x == last:
        return "xor8"
    if len(data) >= 4:
        crc = 0xFFFF
        for b in data[:-2]:
            crc ^= b
            for _ in range(8):
                crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
        if crc == data[-2] | (data[-1] << 8):
            return "crc16"
    return ""


def hex_bytes(text: str) -> Optional[bytes]:
    """The bytes of a line of hex tokens ("0xAA 0x55 0x01" or "AA 55 01"), None when it is not one."""
    toks = text.replace(",", " ").split()
    if len(toks) < 2 or any(len(t) > 4 for t in toks):
        return None
    try:
        return bytes(int(t, 16) for t in toks)
    except ValueError:
        return None


class LogWidgetPanel(Panel):
    """A card that reads the UART log: it follows the lines of one source (or all) and keeps the last few hundred."""
    panel_type = "w_log"
    has_header = False
    refresh_div = 4
    max_rows = 800
    default_options: Dict = {}

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        self.source: Optional[str] = None                # None: every UART source
        self.options: Dict = dict(self.default_options)
        self._pos: Optional[int] = None
        self._tick = zlib.crc32(self.panel_id.encode()) % self.refresh_div
        self.content = self.build()
        self._root.addWidget(self.content, 1)

    # -- to override
    def build(self) -> QtWidgets.QWidget:
        raise NotImplementedError

    def add_lines(self, lines: List[Tuple[int, str, str]]) -> None:
        """New lines: ``(t_ns, source_id, text)``."""

    def reset_view(self) -> None:
        """The source changed: forget what is shown."""

    def fill_extra_menu(self, menu: QtWidgets.QMenu) -> None:
        """The card's own options."""

    def set_option(self, name: str, value) -> None:
        self.options[name] = value
        self.reset()

    # -- the lines
    def sources(self) -> List[Tuple[str, str]]:
        live = self.ctx.live
        return [(sid, live.source_name(sid)) for sid in live.uart_ids()]

    def reset(self) -> None:
        self._pos = None
        self.reset_view()
        self.refresh(force=True)

    def set_source(self, source: Optional[str]) -> None:
        self.source = source
        self.reset()

    def _new_lines(self) -> List[Tuple[int, str, str]]:
        log = self.ctx.live.log
        if log is None:
            return []
        start, end = log.start, log.end
        pos = self._pos
        if pos is None or end < pos:
            pos = max(start, end - 300)
        pos = max(pos, start)
        if end <= pos:
            self._pos = pos
            return []
        stop = min(end, pos + 4000)
        texts, times, srcs = log.texts(pos, stop), log.times(pos, stop), log.source_indices(pos, stop)
        ids = list(log.source_ids)
        out = []
        for text, t, si in zip(texts, times, srcs):
            sid = ids[int(si)] if 0 <= int(si) < len(ids) else ""
            if self.source is None or sid == self.source:
                out.append((int(t), sid, text))
        self._pos = stop
        return out

    def refresh(self, force: bool = False) -> None:
        self._tick += 1
        if not force and (self._tick % self.refresh_div or not self.isVisible() or self.ctx.display_paused):
            return
        lines = self._new_lines()
        if lines:
            self.add_lines(lines)

    def fill_card_menu(self, menu: QtWidgets.QMenu) -> None:
        sub = menu.addMenu("Source")
        a = sub.addAction("All UART sources")
        a.setCheckable(True)
        a.setChecked(self.source is None)
        a.triggered.connect(lambda _=False: self.set_source(None))
        for sid, name in self.sources():
            a = sub.addAction(name)
            a.setCheckable(True)
            a.setChecked(self.source == sid)
            a.triggered.connect(lambda _=False, s=sid: self.set_source(s))
        self.fill_extra_menu(menu)

    def wall(self, t_ns: int) -> str:
        return wall_text(self.ctx.live.clock.t0_wall_ns / 1e9 + t_ns / 1e9)

    def to_config(self) -> Dict:
        cfg = super().to_config()
        cfg.update(source=self.source, options=dict(self.options))
        return cfg

    def apply_config(self, cfg: Dict) -> None:
        super().apply_config(cfg)
        self.source = cfg.get("source")
        self.options.update(cfg.get("options") or {})
        self.reset()


# =================================================================================================================== hex
class HexViewPanel(LogWidgetPanel):
    """The bytes of the received lines as a hex dump: offset, hex, and the text beside it."""
    panel_type = "w_hex"
    default_title = "Hex Viewer"
    default_options = {"width": 16, "encoding": "utf-8", "newline": True}
    MAX_BYTES = 6000

    def build(self) -> QtWidgets.QWidget:
        self.view = QtWidgets.QPlainTextEdit()
        self.view.setReadOnly(True)
        self.view.setFont(mono_font(9))
        self.view.setLineWrapMode(QtWidgets.QPlainTextEdit.LineWrapMode.NoWrap)
        self._data = bytearray()
        self._total = 0
        return self.view

    def fill_extra_menu(self, menu: QtWidgets.QMenu) -> None:
        w = menu.addMenu("Bytes per row")
        for n in (8, 16, 24, 32):
            a = w.addAction(str(n))
            a.setCheckable(True)
            a.setChecked(int(self.options.get("width", 16)) == n)
            a.triggered.connect(lambda _=False, v=n: (self.options.update(width=v), self._render()))
        e = menu.addMenu("Text encoding")
        for enc in ("utf-8", "latin-1", "ascii"):
            a = e.addAction(enc)
            a.setCheckable(True)
            a.setChecked(self.options.get("encoding") == enc)
            a.triggered.connect(lambda _=False, v=enc: self.set_option("encoding", v))
        nl = menu.addAction("Add a line feed after each line")
        nl.setCheckable(True)
        nl.setChecked(bool(self.options.get("newline", True)))
        nl.toggled.connect(lambda on: self.set_option("newline", bool(on)))
        menu.addAction("Clear", lambda: (self.reset_view(), self._render()))

    def reset_view(self) -> None:
        self._data = bytearray()
        self._total = 0
        self._render()

    def add_lines(self, lines: List[Tuple[int, str, str]]) -> None:
        enc = str(self.options.get("encoding", "utf-8"))
        tail = b"\n" if self.options.get("newline", True) else b""
        for _t, _sid, text in lines:
            self._data += text.encode(enc, errors="replace") + tail
        extra = len(self._data) - self.MAX_BYTES
        if extra > 0:
            del self._data[:extra]
            self._total += extra
        self._render()

    def _render(self) -> None:
        w = int(self.options.get("width", 16))
        data = bytes(self._data)
        out = []
        for off in range(0, len(data), w):
            chunk = data[off: off + w]
            hx = " ".join(f"{b:02X}" for b in chunk)
            asc = "".join(chr(b) if 32 <= b < 127 else "·" for b in chunk)
            out.append(f"{self._total + off:08X}  {hx:<{w * 3 - 1}}  |{asc}|")
        bar = self.view.verticalScrollBar()
        stick = bar.value() >= bar.maximum() - 4
        self.view.setPlainText("\n".join(out))
        if stick:
            bar.setValue(bar.maximum())


# ============================================================================================ decoded messages, packets
class DecodedMessagesPanel(LogWidgetPanel):
    """Every received line decoded: its time, source, kind (JSON, key=value, numbers, hex, text), the fields found and whether a hex
    packet's checksum is right."""
    panel_type = "w_decoded"
    default_title = "Decoded Messages"
    detail = False
    default_options = {"numbers_only": False}
    HEADERS = ["Time", "Source", "Type", "Data", "Fields", "Check"]

    def build(self) -> QtWidgets.QWidget:
        self.model = RowsModel(self.HEADERS, self.max_rows)
        self.table = make_table(self.model, stretch_col=3)
        self.model.align_right = {4}
        self._raw: List[Tuple[int, str, str]] = []
        if not self.detail:
            return self.table
        self.detail_view = QtWidgets.QPlainTextEdit()
        self.detail_view.setReadOnly(True)
        self.detail_view.setFont(mono_font(9))
        self.detail_view.setMinimumWidth(220)
        split = QtWidgets.QSplitter(Qt.Orientation.Horizontal)
        split.addWidget(self.table)
        split.addWidget(self.detail_view)
        split.setStretchFactor(0, 3)
        split.setStretchFactor(1, 2)
        self.table.selectionModel().currentRowChanged.connect(lambda cur, _prev: self._show_detail(cur.row()))
        return split

    def fill_extra_menu(self, menu: QtWidgets.QMenu) -> None:
        a = menu.addAction("Only lines with numbers or hex bytes")
        a.setCheckable(True)
        a.setChecked(bool(self.options.get("numbers_only")))
        a.toggled.connect(lambda on: self.set_option("numbers_only", bool(on)))
        menu.addAction("Clear", lambda: (self.reset_view(),))

    def reset_view(self) -> None:
        self._raw = []
        self.model.clear()

    def decode(self, text: str) -> Tuple[str, str, str, str]:
        """``(type, data, number of fields, check)`` of a line."""
        kind, fields = parse_line(text)
        data = text.strip()
        check = ""
        if kind == "HEX":
            raw = hex_bytes(text)
            if raw is not None:
                cs = checksum_of(raw)
                check = f"✓ {cs}" if cs else "no checksum"
        if kind in ("KV", "JSON", "CSV") and fields:
            data = ", ".join(f"{k}={v:g}" for k, v in fields[:8]) + (" …" if len(fields) > 8 else "")
        return kind, data, str(len(fields)) if fields else "", check

    def add_lines(self, lines: List[Tuple[int, str, str]]) -> None:
        names = {sid: self.ctx.live.source_name(sid) for sid in {x[1] for x in lines}}
        rows, colors = [], []
        for t, sid, text in lines:
            kind, data, nfields, check = self.decode(text)
            if self.options.get("numbers_only") and kind == "TEXT":
                continue
            rows.append([self.wall(t), names.get(sid, sid), kind, data, nfields, check])
            colors.append({2: {"JSON": "#2f7bff", "KV": GREEN, "CSV": "#ff9a1f", "HEX": "#9b6bff"}.get(kind, TEXT_DIM),
                           5: GREEN if check.startswith("✓") else TEXT_DIM})
            self._raw.append((t, sid, text))
        del self._raw[:-self.max_rows]
        bottom = at_bottom(self.table)
        self.model.append(rows, colors)
        if bottom:
            self.table.scrollToBottom()

    def _show_detail(self, row: int) -> None:
        if not (0 <= row < len(self._raw)):
            return
        t, sid, text = self._raw[row]
        kind, fields = parse_line(text)
        raw = text.encode("utf-8", errors="replace")
        out = [f"time    {self.wall(t)}", f"source  {self.ctx.live.source_name(sid)}", f"type    {kind}", f"length  {len(raw)} bytes", "",
               "text", f"  {text.strip()}", "", "bytes", "  " + " ".join(f"{b:02X}" for b in raw[:64]) + (" …" if len(raw) > 64 else "")]
        hb = hex_bytes(text) if kind == "HEX" else None
        if hb is not None:
            out += ["", f"hex packet  {len(hb)} bytes, checksum: {checksum_of(hb) or 'none of sum8 / xor8 / crc16'}"]
        if fields:
            out += ["", "fields"] + [f"  {k:<18}{v:g}" for k, v in fields]
        self.detail_view.setPlainText("\n".join(out))


class PacketInspectorPanel(DecodedMessagesPanel):
    """The decoded messages with a detail pane: select a line to see its bytes, its fields and its checksum."""
    panel_type = "w_packets"
    default_title = "Packet Inspector"
    detail = True
