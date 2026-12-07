"""Small pieces the Battery panels share: provenance colours, a read-out tile, plot styling."""
from __future__ import annotations

from typing import Optional

import pyqtgraph as pg
from PyQt6 import QtCore, QtGui, QtWidgets

from ...battery.model import KIND_DATASHEET, KIND_ESTIMATED, KIND_GRAPH, KIND_LABELS, KIND_MANUAL
from .. import theme

KIND_COLORS = {KIND_DATASHEET: theme.GREEN, KIND_GRAPH: theme.BLUE, KIND_ESTIMATED: theme.ORANGE, KIND_MANUAL: theme.PURPLE, "": theme.TEXT_DIM}
KIND_TIPS = {
    KIND_DATASHEET: "Printed in the manufacturer's datasheet",
    KIND_GRAPH: "Measured off a graph of the datasheet (accurate to the line width)",
    KIND_ESTIMATED: "Assumed or derived by the software: the datasheet does not say",
    KIND_MANUAL: "Typed in or corrected by the user",
}
LEVEL_COLORS = {"error": theme.ERR, "warning": theme.ORANGE, "info": theme.TEXT_DIM}


def kind_text(kind: str) -> str:
    return KIND_LABELS.get(kind, "—")


def kind_html(kind: str) -> str:
    c = KIND_COLORS.get(kind, theme.TEXT_DIM)
    return f'<span style="color:{c};">●</span> {kind_text(kind)}'


def kind_item(kind: str) -> QtWidgets.QTableWidgetItem:
    it = QtWidgets.QTableWidgetItem(("●  " + kind_text(kind)) if kind else "—")
    it.setForeground(QtGui.QBrush(QtGui.QColor(KIND_COLORS.get(kind, theme.TEXT_DIM))))
    it.setToolTip(KIND_TIPS.get(kind, ""))
    it.setFlags(it.flags() & ~QtCore.Qt.ItemFlag.ItemIsEditable)
    return it


def style_plot(plot: pg.PlotWidget, left: str = "", bottom: str = "", grid: float = 0.12) -> None:
    from ..axes import _style_axis
    plot.setBackground(theme.PANEL)
    plot.showGrid(x=True, y=True, alpha=grid)
    plot.hideButtons()
    plot.getPlotItem().setMenuEnabled(False)
    for side in ("left", "bottom"):
        _style_axis(plot.getAxis(side))
    if left:
        plot.setLabel("left", left)
    if bottom:
        plot.setLabel("bottom", bottom)
    plot.getAxis("left").setWidth(46)


class Tile(QtWidgets.QFrame):
    """One read-out of the runtime panel: a small caption, a big value and a line of detail."""

    def __init__(self, caption: str, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("batteryTile")
        self.setStyleSheet(f"QFrame#batteryTile{{background:{theme.PANEL_ALT}; border:1px solid {theme.BORDER}; border-radius:8px;}}"
                           "QFrame#batteryTile QLabel{background:transparent;}")
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(12, 8, 12, 8)
        lay.setSpacing(0)
        self.caption = QtWidgets.QLabel(caption)
        self.caption.setProperty("dim", True)
        self.caption.setStyleSheet("font-size:8.5pt;")
        self.value = QtWidgets.QLabel("—")
        self.value.setStyleSheet("font-size:20pt; font-weight:700;")
        self.detail = QtWidgets.QLabel("")
        self.detail.setProperty("dim", True)
        self.detail.setStyleSheet("font-size:8.5pt;")
        self.detail.setWordWrap(True)
        for w in (self.caption, self.value, self.detail):
            lay.addWidget(w)
        self.setMinimumWidth(130)

    def set(self, value: str, detail: str = "", color: str = "", tip: str = "") -> None:
        self.value.setText(value)
        self.value.setStyleSheet("font-size:20pt; font-weight:700;" + (f"color:{color};" if color else ""))
        self.detail.setText(detail)
        self.setToolTip(tip)


# ------------------------------------------------------------------------------------------------ cards, chips, rows
CARD_QSS = (f"QFrame#batteryCard{{background:{theme.PANEL_ALT}; border:1px solid {theme.BORDER}; border-radius:10px;}}"
            "QFrame#batteryCard QLabel{background:transparent;}")


class Card(QtWidgets.QFrame):
    """A rounded sub-card inside a panel (the mockup's tiles and boxes)."""

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None, margins=(12, 10, 12, 10), spacing: int = 6) -> None:
        super().__init__(parent)
        self.setObjectName("batteryCard")
        self.setStyleSheet(CARD_QSS)
        self.lay = QtWidgets.QVBoxLayout(self)
        self.lay.setContentsMargins(*margins)
        self.lay.setSpacing(spacing)


def chip_style(color: str, filled: bool = True) -> str:
    c = QtGui.QColor(color)
    bg = f"rgba({c.red()},{c.green()},{c.blue()},46)" if filled else "transparent"
    return (f"background:{bg}; color:{color}; border:1px solid rgba({c.red()},{c.green()},{c.blue()},120); border-radius:9px;"
            "padding:2px 10px; font-size:8pt; font-weight:600; min-height:15px;")


class Chip(QtWidgets.QLabel):
    def __init__(self, text: str = "", color: str = theme.GREEN, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(text, parent)
        self.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.setSizePolicy(QtWidgets.QSizePolicy.Policy.Maximum, QtWidgets.QSizePolicy.Policy.Fixed)
        self.set(text, color)

    def set(self, text: str, color: str, tip: str = "") -> None:
        self.setText(text)
        self.setStyleSheet(chip_style(color))
        self.setToolTip(tip)


CONFIDENCE_COLORS = {"high": theme.GREEN, "medium": theme.ORANGE, "low": theme.ERR}


class DotLabel(QtWidgets.QLabel):
    """A coloured dot and a word (the mockup's 'Connected', 'Running', 'High')."""

    def set(self, text: str, color: str) -> None:
        self.setTextFormat(QtCore.Qt.TextFormat.RichText)
        self.setText(f'<span style="color:{color}; font-size:11pt;">●</span>&nbsp;{text}')


class KeyValue(QtWidgets.QWidget):
    """Rows of ``label ........ value`` with an optional provenance dot, as in the mockup's parameter lists."""

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.grid = QtWidgets.QGridLayout(self)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setVerticalSpacing(7)
        self.grid.setColumnStretch(0, 1)
        self.n = 0

    def clear(self) -> None:
        while self.grid.count():
            it = self.grid.takeAt(0)
            if it.widget() is not None:
                it.widget().deleteLater()
        self.n = 0

    def add(self, label: str, value: str, kind: str = "", tip: str = "", color: str = "") -> QtWidgets.QLabel:
        a = QtWidgets.QLabel(label)
        a.setProperty("dim", True)
        b = QtWidgets.QLabel(value)
        b.setAlignment(QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter)
        b.setStyleSheet("font-weight:600;" + (f"color:{color};" if color else ""))
        if kind:
            b.setTextFormat(QtCore.Qt.TextFormat.RichText)
            b.setText(f'{value}&nbsp;&nbsp;<span style="color:{KIND_COLORS.get(kind, theme.TEXT_DIM)}; font-size:9pt;">●</span>')
            tip = tip or KIND_TIPS.get(kind, "")
        for w in (a, b):
            w.setToolTip(tip)
        self.grid.addWidget(a, self.n, 0)
        self.grid.addWidget(b, self.n, 1)
        self.n += 1
        return b


class CollapsibleSection(QtWidgets.QWidget):
    """A titled group with a chevron that folds it away (the 'Electrical Characteristics' blocks of the mockup)."""

    def __init__(self, title: str, expanded: bool = True, count: str = "", parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self._title = title
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(2)
        self.head = QtWidgets.QPushButton()
        self.head.setCheckable(True)
        self.head.setChecked(expanded)
        self.head.setFlat(True)
        self.head.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.head.setStyleSheet(f"QPushButton, QPushButton:checked, QPushButton:hover{{border:none; background:transparent; text-align:left;"
                                f" font-weight:600; padding:7px 0 5px 0; border-top:1px solid {theme.BORDER};}}")
        self.count = count
        self.body = QtWidgets.QWidget()
        self.body_lay = QtWidgets.QVBoxLayout(self.body)
        self.body_lay.setContentsMargins(2, 0, 0, 8)
        self.body_lay.setSpacing(0)
        lay.addWidget(self.head)
        lay.addWidget(self.body)
        self.head.toggled.connect(self._toggle)
        self._toggle(expanded)

    def _toggle(self, on: bool) -> None:
        self.body.setVisible(on)
        self.head.setText(f"{'▾' if on else '▸'}   {self._title}" + (f"   ·   {self.count}" if self.count else ""))


def battery_glyph(size: int = 56, chemistry: str = "") -> QtGui.QPixmap:
    """A drawn cell (pouch, or cylinder for cylindrical chemistries) used as the model's picture."""
    dpr = 2
    pm = QtGui.QPixmap(size * dpr, size * dpr)
    pm.setDevicePixelRatio(dpr)
    pm.fill(QtCore.Qt.GlobalColor.transparent)
    p = QtGui.QPainter(pm)
    p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
    body = QtCore.QRectF(size * 0.22, size * 0.10, size * 0.56, size * 0.82)
    grad = QtGui.QLinearGradient(body.topLeft(), body.topRight())
    grad.setColorAt(0.0, QtGui.QColor("#9fb3d6"))
    grad.setColorAt(0.5, QtGui.QColor("#e8eefa"))
    grad.setColorAt(1.0, QtGui.QColor("#8aa0c6"))
    p.setPen(QtGui.QPen(QtGui.QColor("#5d7399"), 1.2))
    p.setBrush(QtGui.QBrush(grad))
    p.drawRoundedRect(body, size * 0.07, size * 0.07)
    p.setBrush(QtGui.QColor("#5d7399"))
    p.drawRect(QtCore.QRectF(size * 0.40, size * 0.04, size * 0.20, size * 0.07))
    p.setPen(QtCore.Qt.PenStyle.NoPen)
    p.setBrush(QtGui.QColor(theme.ACCENT))
    p.drawRoundedRect(QtCore.QRectF(size * 0.30, size * 0.34, size * 0.40, size * 0.22), 3, 3)
    p.setPen(QtGui.QColor("#ffffff"))
    f = QtGui.QFont("Segoe UI")
    f.setPixelSize(max(7, int(size * 0.13)))
    f.setBold(True)
    p.setFont(f)
    p.drawText(QtCore.QRectF(size * 0.30, size * 0.34, size * 0.40, size * 0.22), QtCore.Qt.AlignmentFlag.AlignCenter,
               (chemistry.split("-")[0].split(" ")[0] or "")[:5].upper())
    p.end()
    return pm


