"""Indicator widgets: digital readouts, gauges, radial meters, level / progress bars and a channel status list.

Every one shows the newest value of each chosen channel; the range a gauge or a bar spans follows what was seen (round numbers,
it only widens) except for percentages (0-100). A channel that has not answered for a while reads STALE, an overload OVERLOAD.
"""
from __future__ import annotations

import math
from typing import Callable, List, Optional, Tuple

from PyQt6 import QtCore, QtGui, QtWidgets

from ..channels import ChannelData, si_scale, si_split
from ..theme import BORDER, ERR, GREEN, ORANGE, PANEL_ALT, TEXT, TEXT_DIM
from ..widgets import ResponsiveGrid
from .w_base import ChannelPanel, RangeTracker, channel_color, dot

Qt = QtCore.Qt
TRACK = "#1b2a48"
STALE_S = 3.0


def status_of(age: Optional[float], value: Optional[float]) -> Tuple[str, str]:
    """``(text, colour)`` of a channel: OK, STALE, OVERLOAD or NO DATA."""
    if age is None or value is None:
        return "NO DATA", TEXT_DIM
    if not math.isfinite(value):
        return "OVERLOAD", ERR
    if age > STALE_S:
        return "STALE", ORANGE
    return "OK", GREEN


def read_all(chans: List[ChannelData], seconds: float) -> List[dict]:
    """Per channel: newest value, number / unit text, the min and max of the window and the status."""
    out = []
    for c in chans:
        last = c.latest()
        age, value = (last if last is not None else (None, None))
        number, unit = si_split(value if value is not None else math.nan, c.unit)
        _t, mean, lo, hi = c.window_full(seconds, 400)
        ok = mean[mean == mean] if len(mean) else mean
        wmin = float(lo[lo == lo].min()) if len(lo) and (lo == lo).any() else math.nan
        wmax = float(hi[hi == hi].max()) if len(hi) and (hi == hi).any() else math.nan
        text, color = status_of(age, value)
        out.append({"chan": c, "value": value, "age": age, "number": number, "unit": unit, "wmin": wmin, "wmax": wmax,
                    "status": text, "status_color": color, "n": len(ok)})
    return out


def fill_fraction(value: Optional[float], lo: float, hi: float) -> float:
    if value is None or not math.isfinite(value) or hi <= lo:
        return 0.0
    return max(0.0, min(1.0, (value - lo) / (hi - lo)))


def range_labels(lo: float, hi: float, unit: str) -> Tuple[str, str]:
    """The two ends of a range in one prefix ("0", "20 mA")."""
    scale, pre = si_scale(max(abs(lo), abs(hi)), unit)
    return f"{lo / scale:.3g}", f"{hi / scale:.3g} {pre}{unit}".strip()


class TileGrid:
    """A ``ResponsiveGrid`` holding as many widgets as there are channels (created and removed as the choice changes)."""

    def __init__(self, min_w: int, factory: Callable[[], QtWidgets.QWidget]) -> None:
        self.factory = factory
        self.view = QtWidgets.QScrollArea()
        self.view.setWidgetResizable(True)
        self.view.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.view.setStyleSheet("QScrollArea{background:transparent;} QScrollArea > QWidget > QWidget{background:transparent;}")
        self.grid = ResponsiveGrid(min_w=min_w, spacing=10)
        self.view.setWidget(self.grid)
        self.items: List[QtWidgets.QWidget] = []

    def ensure(self, n: int) -> List[QtWidgets.QWidget]:
        while len(self.items) < n:
            w = self.factory()
            self.items.append(w)
            self.grid.add(w)
        while len(self.items) > n:
            w = self.items.pop()
            self.grid.grid.removeWidget(w)
            self.grid._items.remove(w)
            w.setParent(None)
            w.deleteLater()
            self.grid._relayout(force=True)
        return self.items


# ======================================================================================================= digital readout
class RangeBar(QtWidgets.QWidget):
    """A thin rounded bar filled to a fraction, in a colour."""

    def __init__(self) -> None:
        super().__init__()
        self.frac, self.color = 0.0, "#2f7bff"
        self.setFixedHeight(9)

    def set_state(self, frac: float, color: str) -> None:
        if (frac, color) != (self.frac, self.color):
            self.frac, self.color = frac, color
            self.update()

    def paintEvent(self, _ev) -> None:
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        r = QtCore.QRectF(0, 0, self.width(), self.height())
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QtGui.QColor(TRACK))
        p.drawRoundedRect(r, r.height() / 2, r.height() / 2)
        if self.frac > 0:
            fr = QtCore.QRectF(0, 0, max(r.height(), r.width() * self.frac), r.height())
            p.setBrush(QtGui.QColor(self.color))
            p.drawRoundedRect(fr, r.height() / 2, r.height() / 2)


class ReadoutTile(QtWidgets.QFrame):
    """One channel: its name, the value in large type with its unit, and where it sits between the range's ends."""

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("wtile")
        self.setStyleSheet(f"QFrame#wtile{{background:{PANEL_ALT}; border:1px solid {BORDER}; border-radius:10px;}}")
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(14, 10, 14, 10)
        lay.setSpacing(4)
        head = QtWidgets.QHBoxLayout()
        head.setSpacing(8)
        self.dot = dot("#2f7bff", 9)
        self.title = QtWidgets.QLabel("")
        self.title.setStyleSheet(f"color:{TEXT}; font-size:13px; font-weight:600; background:transparent; border:none;")
        self.status = QtWidgets.QLabel("")
        head.addWidget(self.dot)
        head.addWidget(self.title, 1)
        head.addWidget(self.status)
        lay.addLayout(head)
        row = QtWidgets.QHBoxLayout()
        row.setSpacing(6)
        self.number = QtWidgets.QLabel("—")
        self.unit = QtWidgets.QLabel("")
        self.unit.setStyleSheet(f"color:{TEXT_DIM}; font-size:16px; font-weight:600; background:transparent; border:none;")
        row.addWidget(self.number)
        row.addWidget(self.unit, 0, Qt.AlignmentFlag.AlignBottom)
        row.addStretch(1)
        lay.addLayout(row)
        self.bar = RangeBar()
        lay.addWidget(self.bar)
        ends = QtWidgets.QHBoxLayout()
        self.lo_lbl = QtWidgets.QLabel("")
        self.hi_lbl = QtWidgets.QLabel("")
        for lbl in (self.lo_lbl, self.hi_lbl):
            lbl.setStyleSheet(f"color:{TEXT_DIM}; font-size:11px; background:transparent; border:none;")
        ends.addWidget(self.lo_lbl)
        ends.addStretch(1)
        ends.addWidget(self.hi_lbl)
        lay.addLayout(ends)
        self.setMinimumWidth(150)

    def set_state(self, title: str, color: str, number: str, unit: str, frac: float, lo: str, hi: str, show_bar: bool,
                  status: str, status_color: str, large: bool = False) -> None:
        self.title.setText(title)
        self.dot.setStyleSheet(f"background:{color}; border-radius:4px; border:none;")
        if large:                                                  # a large numerical display: the number fills the tile
            size = max(28, min(int(self.width() / max(3.0, len(number) + 1.2) * 1.45), int(self.height() * 0.5), 160))
            self.setMinimumHeight(130)
        else:
            size = max(20, min(40, int(self.width() / max(4, len(number) + len(unit) + 2) * 1.55)))
            self.setMinimumHeight(0)
        self.unit.setStyleSheet(f"color:{TEXT_DIM}; font-size:{max(16, size // 2)}px; font-weight:600; background:transparent; border:none;")
        self.number.setStyleSheet(f"color:{color}; font-size:{size}px; font-weight:700; background:transparent; border:none;")
        self.number.setText(number)
        self.unit.setText(unit)
        self.bar.setVisible(show_bar)
        self.lo_lbl.setVisible(show_bar)
        self.hi_lbl.setVisible(show_bar)
        self.bar.set_state(frac, color)
        self.lo_lbl.setText(lo)
        self.hi_lbl.setText(hi)
        self.status.setText("" if status == "OK" else status)
        self.status.setStyleSheet(f"color:{status_color}; font-size:10px; font-weight:700; background:transparent; border:none;")


class ReadoutPanel(ChannelPanel):
    panel_type = "w_readout"
    default_title = "Digital Readout"
    default_count = 3
    default_options = {"bar": True, "large": False}

    def build(self) -> QtWidgets.QWidget:
        self.ranges = RangeTracker()
        self.tiles = TileGrid(170, ReadoutTile)
        return self.tiles.view

    def fill_extra_menu(self, menu: QtWidgets.QMenu) -> None:
        for key, label in (("bar", "Range bar"), ("large", "Large numerical display")):
            a = menu.addAction(label)
            a.setCheckable(True)
            a.setChecked(bool(self.options.get(key, key == "bar")))
            a.toggled.connect(lambda on, k=key: self.set_option(k, bool(on)))
        menu.addAction("Reset ranges", lambda: (self.ranges.reset(), self.update_now()))

    def set_window(self, seconds: float) -> None:
        self.ranges.reset()
        super().set_window(seconds)

    def update_view(self, chans: List[ChannelData]) -> None:
        tiles = self.tiles.ensure(len(chans))
        for i, (tile, r) in enumerate(zip(tiles, read_all(chans, self.window_s))):
            c = r["chan"]
            lo, hi = self.ranges.get(c.key, c.unit, r["wmin"], r["wmax"])
            lo_t, hi_t = range_labels(lo, hi, c.unit)
            tile.set_state(c.label, channel_color(i), r["number"], r["unit"],
                           fill_fraction(r["value"], lo, hi), lo_t, hi_t, bool(self.options.get("bar", True)), r["status"],
                           r["status_color"], bool(self.options.get("large", False)))


# ============================================================================================================= gauges
class GaugeWidget(QtWidgets.QWidget):
    """An arc gauge: a dark track, the value drawn over it, the number in the middle; styles arc (270°), semicircle, needle."""

    def __init__(self) -> None:
        super().__init__()
        self.title, self.color = "", "#2f7bff"
        self.number, self.unit = "—", ""
        self.frac, self.lo_text, self.hi_text = 0.0, "", ""
        self.style_name, self.zones = "arc", True
        self.setMinimumSize(110, 120)

    def set_state(self, title: str, color: str, number: str, unit: str, frac: float, lo: str, hi: str, style: str, zones: bool) -> None:
        self.title, self.color, self.number, self.unit = title, color, number, unit
        self.frac, self.lo_text, self.hi_text, self.style_name, self.zones = frac, lo, hi, style, zones
        self.update()

    def _arc_colors(self, frac: float) -> List[Tuple[float, float, str]]:
        """(from, to, colour) pieces of the value arc, 0..frac."""
        if not self.zones:
            return [(0.0, frac, self.color)]
        pieces = []
        for a, b, col in ((0.0, 0.6, GREEN), (0.6, 0.85, ORANGE), (0.85, 1.0, ERR)):
            if frac > a:
                pieces.append((a, min(b, frac), col))
        return pieces

    def paintEvent(self, _ev) -> None:
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        title_h = 26 if self.title else 4
        semi = self.style_name == "semi"
        avail_h = h - title_h - 6
        side = min(w - 12, avail_h if not semi else avail_h * 2 - 12)
        side = max(60.0, side)
        th = max(7.0, side * 0.1)
        cx = w / 2.0
        cy = (avail_h / 2.0 + 4) if not semi else (4 + (side / 2) + th / 2 + max(0.0, (avail_h - side / 2 - th) / 2))
        r = QtCore.QRectF(cx - side / 2 + th / 2, cy - side / 2 + th / 2, side - th, side - th)
        start, sweep = (225.0, -270.0) if not semi else (180.0, -180.0)
        pen = QtGui.QPen(QtGui.QColor(TRACK), th, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.drawArc(r, int(start * 16), int(sweep * 16))
        frac = max(0.0, min(1.0, self.frac))
        if self.style_name != "needle" and frac > 0:
            for a, b, col in self._arc_colors(frac):
                p.setPen(QtGui.QPen(QtGui.QColor(col), th, Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap if (a > 0 or b < frac) else
                                    Qt.PenCapStyle.RoundCap))
                p.drawArc(r, int((start + sweep * a) * 16), int(sweep * (b - a) * 16))
        if self.style_name == "needle":
            for a, b, col in ((0.0, 0.6, GREEN), (0.6, 0.85, ORANGE), (0.85, 1.0, ERR)) if self.zones else ((0.0, 1.0, self.color),):
                p.setPen(QtGui.QPen(QtGui.QColor(col), th * 0.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap))
                p.drawArc(r, int((start + sweep * a) * 16), int(sweep * (b - a) * 16))
            ang = math.radians(start + sweep * frac)
            rad = r.width() / 2 - th * 0.2
            p.setPen(QtGui.QPen(QtGui.QColor("#f3f6ff"), max(2.0, side * 0.025), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawLine(QtCore.QPointF(cx, cy), QtCore.QPointF(cx + rad * math.cos(ang), cy - rad * math.sin(ang)))
            p.setBrush(QtGui.QColor("#f3f6ff"))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawEllipse(QtCore.QPointF(cx, cy), side * 0.045, side * 0.045)
        # the number
        f = QtGui.QFont(self.font())
        f.setBold(True)
        f.setPixelSize(max(12, int(side * (0.2 if self.style_name != "needle" else 0.14))))
        p.setFont(f)
        p.setPen(QtGui.QColor(self.color if self.style_name != "needle" else TEXT))
        ny = cy + (side * 0.05 if not semi else -side * 0.12) + (side * 0.2 if self.style_name == "needle" else 0)
        num = QtCore.QRectF(cx - side / 2, ny - side * 0.14, side, side * 0.28)
        p.drawText(num, int(Qt.AlignmentFlag.AlignCenter), self.number)
        f2 = QtGui.QFont(self.font())
        f2.setPixelSize(max(10, int(side * 0.085)))
        p.setFont(f2)
        p.setPen(QtGui.QColor(TEXT_DIM))
        p.drawText(QtCore.QRectF(cx - side / 2, ny + side * 0.1, side, side * 0.14), int(Qt.AlignmentFlag.AlignCenter), self.unit)
        # the ends of the range
        f3 = QtGui.QFont(self.font())
        f3.setPixelSize(max(9, int(side * 0.07)))
        p.setFont(f3)
        for txt, ang_deg, align in ((self.lo_text, start, Qt.AlignmentFlag.AlignLeft), (self.hi_text, start + sweep, Qt.AlignmentFlag.AlignRight)):
            a = math.radians(ang_deg)
            x = cx + (r.width() / 2) * math.cos(a)
            y = cy - (r.width() / 2) * math.sin(a) + th * 0.9 + side * 0.04
            box = QtCore.QRectF(x - side * 0.3 if align == Qt.AlignmentFlag.AlignRight else x - side * 0.05, y, side * 0.35, side * 0.1)
            p.drawText(box, int(align | Qt.AlignmentFlag.AlignVCenter), txt)
        if self.title:
            f4 = QtGui.QFont(self.font())
            f4.setPixelSize(12)
            f4.setBold(True)
            p.setFont(f4)
            p.setPen(QtGui.QColor(TEXT))
            p.drawText(QtCore.QRectF(0, h - title_h - 2, w, title_h), int(Qt.AlignmentFlag.AlignCenter),
                       p.fontMetrics().elidedText(self.title, Qt.TextElideMode.ElideRight, w - 8))


class GaugePanel(ChannelPanel):
    panel_type = "w_gauge"
    default_title = "Analog Gauge"
    default_count = 3
    default_options = {"style": "arc", "zones": True}

    def build(self) -> QtWidgets.QWidget:
        self.ranges = RangeTracker()
        self.tiles = TileGrid(118, GaugeWidget)
        return self.tiles.view

    def fill_extra_menu(self, menu: QtWidgets.QMenu) -> None:
        sm = menu.addMenu("Gauge style")
        for key, label in (("arc", "Arc (270°)"), ("semi", "Semicircle"), ("needle", "Needle dial")):
            a = sm.addAction(label)
            a.setCheckable(True)
            a.setChecked(self.options.get("style", "arc") == key)
            a.triggered.connect(lambda _=False, k=key: self.set_option("style", k))
        z = menu.addAction("Green / amber / red zones")
        z.setCheckable(True)
        z.setChecked(bool(self.options.get("zones", True)))
        z.toggled.connect(lambda on: self.set_option("zones", bool(on)))
        menu.addAction("Reset ranges", lambda: (self.ranges.reset(), self.update_now()))

    def update_view(self, chans: List[ChannelData]) -> None:
        tiles = self.tiles.ensure(len(chans))
        for i, (g, r) in enumerate(zip(tiles, read_all(chans, self.window_s))):
            c = r["chan"]
            lo, hi = self.ranges.get(c.key, c.unit, r["wmin"], r["wmax"])
            lo_t, hi_t = range_labels(lo, hi, c.unit)
            g.set_state(c.label, channel_color(i), r["number"], r["unit"], fill_fraction(r["value"], lo, hi), lo_t, hi_t,
                        self.options.get("style", "arc"), bool(self.options.get("zones", True)))


# ======================================================================================================== radial meter
class RadialWidget(QtWidgets.QWidget):
    """A ring filled clockwise from the top to a fraction, with the value in the middle."""

    def __init__(self) -> None:
        super().__init__()
        self.title, self.color, self.number, self.unit, self.frac = "", "#2ecc71", "—", "", 0.0
        self.percent = False
        self.setMinimumSize(100, 110)

    def set_state(self, title: str, color: str, number: str, unit: str, frac: float, percent: bool) -> None:
        self.title, self.color, self.number, self.unit, self.frac, self.percent = title, color, number, unit, frac, percent
        self.update()

    def paintEvent(self, _ev) -> None:
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        title_h = 20 if self.title else 4
        side = max(60.0, min(w - 12, h - title_h - 8))
        th = max(8.0, side * 0.11)
        cx, cy = w / 2.0, (h - title_h) / 2.0
        r = QtCore.QRectF(cx - side / 2 + th / 2, cy - side / 2 + th / 2, side - th, side - th)
        p.setPen(QtGui.QPen(QtGui.QColor(TRACK), th, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawArc(r, 0, 360 * 16)
        frac = max(0.0, min(1.0, self.frac))
        if frac > 0:
            p.setPen(QtGui.QPen(QtGui.QColor(self.color), th, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawArc(r, 90 * 16, int(-360 * 16 * frac))
        f = QtGui.QFont(self.font())
        f.setBold(True)
        txt = f"{round(frac * 100)}" if self.percent else self.number
        f.setPixelSize(max(12, int(side * (0.26 if len(txt) <= 3 else 0.2))))
        p.setFont(f)
        p.setPen(QtGui.QColor(TEXT))
        p.drawText(QtCore.QRectF(cx - side / 2, cy - side * 0.2, side, side * 0.32), int(Qt.AlignmentFlag.AlignCenter),
                   txt + ("%" if self.percent else ""))
        f2 = QtGui.QFont(self.font())
        f2.setPixelSize(max(10, int(side * 0.1)))
        p.setFont(f2)
        p.setPen(QtGui.QColor(TEXT_DIM))
        p.drawText(QtCore.QRectF(cx - side / 2, cy + side * 0.1, side, side * 0.16), int(Qt.AlignmentFlag.AlignCenter),
                   self.unit if not self.percent else self.number + (" " + self.unit if self.unit else ""))
        if self.title:
            f4 = QtGui.QFont(self.font())
            f4.setPixelSize(12)
            f4.setBold(True)
            p.setFont(f4)
            p.setPen(QtGui.QColor(TEXT))
            p.drawText(QtCore.QRectF(0, h - title_h - 2, w, title_h), int(Qt.AlignmentFlag.AlignCenter),
                       p.fontMetrics().elidedText(self.title, Qt.TextElideMode.ElideRight, w - 8))


class RadialPanel(ChannelPanel):
    panel_type = "w_radial"
    default_title = "Radial Meter"
    default_count = 3
    default_options = {"percent": False}

    def build(self) -> QtWidgets.QWidget:
        self.ranges = RangeTracker()
        self.tiles = TileGrid(110, RadialWidget)
        return self.tiles.view

    def fill_extra_menu(self, menu: QtWidgets.QMenu) -> None:
        a = menu.addAction("Show the share of the range in %")
        a.setCheckable(True)
        a.setChecked(bool(self.options.get("percent", False)))
        a.toggled.connect(lambda on: self.set_option("percent", bool(on)))
        menu.addAction("Reset ranges", lambda: (self.ranges.reset(), self.update_now()))

    def update_view(self, chans: List[ChannelData]) -> None:
        tiles = self.tiles.ensure(len(chans))
        for i, (g, r) in enumerate(zip(tiles, read_all(chans, self.window_s))):
            c = r["chan"]
            lo, hi = self.ranges.get(c.key, c.unit, r["wmin"], r["wmax"])
            g.set_state(c.label, channel_color(i), r["number"], r["unit"], fill_fraction(r["value"], lo, hi),
                        bool(self.options.get("percent", False)) or c.unit == "%")


# ================================================================================================ level / progress bars
class LevelWidget(QtWidgets.QWidget):
    """A level indicator: a vertical tank (or, horizontally, a progress bar with its name and value)."""

    def __init__(self) -> None:
        super().__init__()
        self.title, self.color, self.number, self.unit, self.frac = "", "#2f7bff", "—", "", 0.0
        self.lo_text, self.hi_text, self.horizontal = "", "", False
        self.setMinimumSize(70, 60)

    def set_state(self, title: str, color: str, number: str, unit: str, frac: float, lo: str, hi: str, horizontal: bool) -> None:
        self.title, self.color, self.number, self.unit, self.frac = title, color, number, unit, frac
        self.lo_text, self.hi_text, self.horizontal = lo, hi, horizontal
        self.update()

    def paintEvent(self, _ev) -> None:
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        frac = max(0.0, min(1.0, self.frac))
        small = QtGui.QFont(self.font())
        small.setPixelSize(11)
        bold = QtGui.QFont(self.font())
        bold.setPixelSize(13)
        bold.setBold(True)
        value = f"{self.number} {self.unit}".strip()
        if self.horizontal:
            p.setFont(bold)
            p.setPen(QtGui.QColor(TEXT))
            name_w = min(w * 0.34, 150)
            p.drawText(QtCore.QRectF(0, 0, name_w, h), int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
                       p.fontMetrics().elidedText(self.title, Qt.TextElideMode.ElideRight, int(name_w - 6)))
            val_w = 96
            bar = QtCore.QRectF(name_w, h / 2 - 7, max(20.0, w - name_w - val_w - 6), 14)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QtGui.QColor(TRACK))
            p.drawRoundedRect(bar, 7, 7)
            if frac > 0:
                p.setBrush(QtGui.QColor(self.color))
                p.drawRoundedRect(QtCore.QRectF(bar.x(), bar.y(), max(14.0, bar.width() * frac), bar.height()), 7, 7)
            p.setPen(QtGui.QColor(self.color))
            p.drawText(QtCore.QRectF(w - val_w, 0, val_w, h), int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight), value)
            return
        p.setFont(bold)
        p.setPen(QtGui.QColor(self.color))
        p.drawText(QtCore.QRectF(0, 0, w, 20), int(Qt.AlignmentFlag.AlignCenter), value)
        p.setFont(small)
        p.setPen(QtGui.QColor(TEXT_DIM))
        name = p.fontMetrics().elidedText(self.title, Qt.TextElideMode.ElideRight, w - 4)
        p.drawText(QtCore.QRectF(0, h - 18, w, 18), int(Qt.AlignmentFlag.AlignCenter), name)
        tank_w = max(26.0, min(54.0, w * 0.5))
        tank = QtCore.QRectF((w - tank_w) / 2, 24, tank_w, max(20.0, h - 24 - 22))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QtGui.QColor(TRACK))
        p.drawRoundedRect(tank, 8, 8)
        if frac > 0:
            fh = max(12.0, tank.height() * frac)
            p.setBrush(QtGui.QColor(self.color))
            p.drawRoundedRect(QtCore.QRectF(tank.x(), tank.bottom() - fh, tank.width(), fh), 8, 8)
        p.setPen(QtGui.QColor(TEXT_DIM))
        p.drawText(QtCore.QRectF(tank.right() + 3, tank.top() - 4, w - tank.right() - 3, 14), int(Qt.AlignmentFlag.AlignLeft), self.hi_text)
        p.drawText(QtCore.QRectF(tank.right() + 3, tank.bottom() - 10, w - tank.right() - 3, 14), int(Qt.AlignmentFlag.AlignLeft), self.lo_text)


class LevelPanel(ChannelPanel):
    panel_type = "w_level"
    default_title = "Level Indicator"
    default_count = 4
    default_options = {"horizontal": False}

    def build(self) -> QtWidgets.QWidget:
        self.ranges = RangeTracker()
        self.tiles = TileGrid(86, LevelWidget)
        return self.tiles.view

    def fill_extra_menu(self, menu: QtWidgets.QMenu) -> None:
        a = menu.addAction("Horizontal progress bars")
        a.setCheckable(True)
        a.setChecked(bool(self.options.get("horizontal", False)))
        a.toggled.connect(lambda on: self.set_option("horizontal", bool(on)))
        menu.addAction("Reset ranges", lambda: (self.ranges.reset(), self.update_now()))

    def options_changed(self) -> None:
        self.tiles.grid.min_w = 300 if self.options.get("horizontal") else 86
        self.tiles.grid._relayout(force=True)
        super().options_changed()

    def update_view(self, chans: List[ChannelData]) -> None:
        horizontal = bool(self.options.get("horizontal", False))
        self.tiles.grid.min_w = 300 if horizontal else 86
        tiles = self.tiles.ensure(len(chans))
        for i, (g, r) in enumerate(zip(tiles, read_all(chans, self.window_s))):
            c = r["chan"]
            lo, hi = self.ranges.get(c.key, c.unit, r["wmin"], r["wmax"])
            lo_t, hi_t = range_labels(lo, hi, c.unit)
            g.set_state(c.label if horizontal else c.name, channel_color(i), r["number"], r["unit"], fill_fraction(r["value"], lo, hi),
                        lo_t, hi_t, horizontal)
            if horizontal:
                g.setFixedHeight(34)
            else:
                g.setMinimumHeight(140)
                g.setMaximumHeight(16777215)


# ============================================================================================================== status
class StatusPanel(ChannelPanel):
    panel_type = "w_status"
    default_title = "Channel Status"
    default_count = 6

    def build(self) -> QtWidgets.QWidget:
        self.table = QtWidgets.QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["", "Channel", "Status", "Value"])
        self.table.horizontalHeader().setVisible(False)
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(False)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.NoSelection)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setDefaultSectionSize(30)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(0, 26)
        hh.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.Stretch)
        hh.setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(3, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        return self.table

    def _cell(self, row: int, col: int, text: str, color: str = TEXT, align=Qt.AlignmentFlag.AlignLeft) -> None:
        it = self.table.item(row, col)
        if it is None:
            it = QtWidgets.QTableWidgetItem()
            self.table.setItem(row, col, it)
        it.setText(text)
        it.setForeground(QtGui.QBrush(QtGui.QColor(color)))
        it.setTextAlignment(int(align | Qt.AlignmentFlag.AlignVCenter))

    def update_view(self, chans: List[ChannelData]) -> None:
        self.table.setRowCount(len(chans))
        for row, r in enumerate(read_all(chans, self.window_s)):
            c = r["chan"]
            self._cell(row, 0, "●", channel_color(row), Qt.AlignmentFlag.AlignCenter)
            self._cell(row, 1, c.label)
            self._cell(row, 2, r["status"], r["status_color"], Qt.AlignmentFlag.AlignCenter)
            self._cell(row, 3, f"{r['number']} {r['unit']}".strip(), TEXT, Qt.AlignmentFlag.AlignRight)
