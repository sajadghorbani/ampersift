"""Colour choosing without Qt's colour dialog: a row of swatches plus a hex field, and a small popup of the same.

Qt's QColorDialog does not fit this theme (it renders as a white, truncated block on the dark UI); swatches are quicker
anyway and cover what the application needs (button colours, text colours, source colours, rule colours).
"""
from __future__ import annotations

import re
from typing import Iterable, List, Optional

from PyQt6 import QtCore, QtWidgets

from . import theme

Qt = QtCore.Qt
HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
# 3 rows x 8: accents, then the same hues darker, then neutrals
SWATCHES: List[str] = [
    "#2f7bff", "#21c07a", "#ff9f43", "#ff5d73", "#a78bfa", "#22d3ee", "#ffd23f", "#64748b",
    "#1d4ed8", "#15803d", "#c2410c", "#be123c", "#6d28d9", "#0e7490", "#a16207", "#334155",
    "#ffffff", "#e2e8f0", "#94a3b8", "#475569", "#1e293b", "#0b1220", "#000000", "#f472b6",
]
TEXT_SWATCHES = ["#ffffff", "#0b1220", "#ffd23f", "#ff5d73", "#21c07a", "#22d3ee", "#a78bfa", "#94a3b8"]


def normalize_hex(text: str) -> Optional[str]:
    t = text.strip()
    if re.fullmatch(r"[0-9a-fA-F]{6}", t):
        t = "#" + t
    return t.lower() if HEX_RE.match(t) else None


class _Swatch(QtWidgets.QPushButton):
    def __init__(self, color: str, size: int = 20) -> None:
        super().__init__()
        self.hex = color
        self._size = size
        self.setFixedSize(size, size)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(color)
        self.set_selected(False)

    def set_selected(self, on: bool) -> None:
        ring = "#ffffff" if on else theme.BORDER
        w = 2 if on else 1
        n, inner = self._size, self._size - 2 * w          # the style's width is the content box: the border is added to it
        self.setStyleSheet(f"QPushButton{{background:{self.hex}; border:{w}px solid {ring}; border-radius:{n // 2}px; padding:0;"
                           f" min-width:{inner}px; max-width:{inner}px; min-height:{inner}px; max-height:{inner}px;}}"
                           f" QPushButton:hover{{border-color:#9fb8e8;}}")


class SwatchPicker(QtWidgets.QWidget):
    """A row of colour swatches and a hex field. ``color`` is the current value; ``changed`` fires on user choices only."""

    changed = QtCore.pyqtSignal(str)

    def __init__(self, color: str, swatches: Iterable[str] = SWATCHES[:8], hex_field: bool = True, columns: int = 8) -> None:
        super().__init__()
        self.color = color
        lay = QtWidgets.QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)
        grid = QtWidgets.QGridLayout()                       # rows of ``columns`` swatches: never wider than the dialog
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(5)
        self._sw: List[_Swatch] = []
        for i, hexv in enumerate(swatches):
            s = _Swatch(hexv)
            s.clicked.connect(lambda _=False, h=hexv: self.choose(h))
            self._sw.append(s)
            grid.addWidget(s, i // columns, i % columns)
        lay.addLayout(grid)
        self.hex = QtWidgets.QLineEdit()
        self.hex.setPlaceholderText("#rrggbb")
        self.hex.setMaxLength(7)
        self.hex.setFixedWidth(84)
        self.hex.setToolTip("Any colour as #rrggbb")
        self.hex.setVisible(hex_field)
        self.hex.textEdited.connect(self._hex_edited)
        lay.addWidget(self.hex, 0, Qt.AlignmentFlag.AlignTop)
        lay.addStretch(1)
        self._paint()

    def choose(self, color: str) -> None:
        self.color = color
        self._paint()
        self.changed.emit(color)

    def set_color(self, color: str) -> None:
        """Programmatic change (no signal)."""
        self.color = color
        self._paint()

    def _hex_edited(self, text: str) -> None:
        h = normalize_hex(text)
        self.hex.setStyleSheet("" if (h or not text.strip()) else f"border:1px solid {theme.ERR};")
        if h:
            self.color = h
            for s in self._sw:
                s.set_selected(s.hex.lower() == h)
            self.changed.emit(h)

    def _paint(self) -> None:
        for s in self._sw:
            s.set_selected(s.hex.lower() == (self.color or "").lower())
        if not self.hex.hasFocus():
            self.hex.blockSignals(True)
            self.hex.setText(self.color)
            self.hex.setStyleSheet("")
            self.hex.blockSignals(False)


class ColorPopup(QtWidgets.QFrame):
    """A small popup of swatches (and a hex field) that closes on a choice."""

    chosen = QtCore.pyqtSignal(str)

    def __init__(self, current: str, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent, Qt.WindowType.Popup)
        self.setObjectName("colorPopup")
        self.setStyleSheet(f"QFrame#colorPopup{{background:{theme.PANEL_ALT}; border:1px solid {theme.BORDER_HI}; border-radius:8px;}}")
        grid = QtWidgets.QGridLayout(self)
        grid.setContentsMargins(10, 10, 10, 10)
        grid.setSpacing(6)
        self.swatches: List[_Swatch] = []
        for i, hexv in enumerate(SWATCHES):
            s = _Swatch(hexv, 22)
            s.set_selected(hexv.lower() == (current or "").lower())
            s.clicked.connect(lambda _=False, h=hexv: self._pick(h))
            self.swatches.append(s)
            grid.addWidget(s, i // 8, i % 8)
        self.hex = QtWidgets.QLineEdit(current or "")
        self.hex.setPlaceholderText("#rrggbb")
        self.hex.setMaxLength(7)
        self.hex.returnPressed.connect(self._hex_enter)
        grid.addWidget(self.hex, 3, 0, 1, 8)

    def _pick(self, h: str) -> None:
        self.chosen.emit(h)
        self.close()

    def _hex_enter(self) -> None:
        h = normalize_hex(self.hex.text())
        if h:
            self._pick(h)
        else:
            self.hex.setStyleSheet(f"border:1px solid {theme.ERR};")

    def show_below(self, widget: QtWidgets.QWidget) -> None:
        """Open under ``widget`` (above it when there is no room), kept inside the screen."""
        hint = self.sizeHint()
        w, h = hint.width(), hint.height()
        self.setFixedSize(w, h)                              # a popup must not be squeezed by the window system
        below = widget.mapToGlobal(QtCore.QPoint(0, widget.height() + 2))
        above = widget.mapToGlobal(QtCore.QPoint(0, 0))
        scr = widget.screen()
        screen = scr.availableGeometry() if scr is not None else QtCore.QRect(0, 0, 1920, 1080)
        x = max(screen.left(), min(below.x(), screen.right() - w + 1))
        y = below.y() if below.y() + h <= screen.bottom() + 1 else above.y() - h - 2
        self.move(x, max(screen.top(), y))
        self.show()
