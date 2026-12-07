"""Small reusable widgets for the dashboard look: toggle switch, segmented control, status dot, card helpers."""
from __future__ import annotations

from typing import Optional, Sequence, Tuple

from PyQt6 import QtCore, QtGui, QtWidgets

from . import theme
from .icons import icon

Qt = QtCore.Qt


class ToggleSwitch(QtWidgets.QAbstractButton):
    """iOS-style switch (e.g. the 'Sync' control)."""

    def __init__(self, checked: bool = False) -> None:
        super().__init__()
        self.setCheckable(True)
        self.setChecked(checked)
        self.setFixedSize(38, 20)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def paintEvent(self, _ev) -> None:
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        on = self.isChecked()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QtGui.QColor(theme.ACCENT if on else "#2a3d63"))
        p.drawRoundedRect(self.rect().adjusted(0, 1, 0, -1), 9, 9)
        p.setBrush(QtGui.QColor("white"))
        x = self.width() - 17 if on else 3
        p.drawEllipse(QtCore.QRect(x, 3, 14, 14))


class SegmentedControl(QtWidgets.QWidget):
    """Mutually exclusive buttons (Layout: Side by side | Stacked | Independent)."""

    changed = QtCore.pyqtSignal(str)

    def __init__(self, items: Sequence[tuple]) -> None:
        super().__init__()
        lay = QtWidgets.QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        self._group = QtWidgets.QButtonGroup(self)
        self._group.setExclusive(True)
        self._btns = {}
        for i, (key, label) in enumerate(items):
            b = QtWidgets.QPushButton(label)
            b.setCheckable(True)
            b.setProperty("kind", "segment")
            b.setStyleSheet("QPushButton{border-top-left-radius:%dpx;border-bottom-left-radius:%dpx;"
                            "border-top-right-radius:%dpx;border-bottom-right-radius:%dpx;}"
                            % ((6 if i == 0 else 0), (6 if i == 0 else 0),
                               (6 if i == len(items) - 1 else 0), (6 if i == len(items) - 1 else 0)))
            self._group.addButton(b)
            self._btns[key] = b
            lay.addWidget(b)
            b.clicked.connect(lambda _=False, k=key: self.changed.emit(k))

    def set_current(self, key: Optional[str]) -> None:
        for k, b in self._btns.items():
            b.blockSignals(True)
            b.setChecked(k == key)
            b.blockSignals(False)
        if key is None:
            self._group.setExclusive(False)
            for b in self._btns.values():
                b.setChecked(False)
            self._group.setExclusive(True)


class StatusDot(QtWidgets.QLabel):
    def __init__(self, color: str = theme.GREEN, size: int = 9) -> None:
        super().__init__()
        self._size = size
        self.setFixedSize(size + 2, size + 2)
        self.set_color(color)

    def set_color(self, color: str) -> None:
        self.setStyleSheet(f"background:{color}; border-radius:{self._size // 2 + 1}px; border:none;")


def hline() -> QtWidgets.QFrame:
    f = QtWidgets.QFrame()
    f.setObjectName("hline")
    f.setFixedHeight(1)
    return f


def title_label(text: str) -> QtWidgets.QLabel:
    l = QtWidgets.QLabel(text)
    l.setProperty("title", True)
    return l


def dim_label(text: str = "") -> QtWidgets.QLabel:
    l = QtWidgets.QLabel(text)
    l.setProperty("dim", True)
    return l


class ElidedLabel(QtWidgets.QLabel):
    """Single-line label that shortens with an ellipsis instead of being clipped or forcing its parent wider.
    ``text()`` returns the full text; the tooltip shows it when it is shortened."""

    def __init__(self, text: str = "", mode=Qt.TextElideMode.ElideRight) -> None:
        super().__init__()
        self._full = text
        self._mode = mode
        self.setSizePolicy(QtWidgets.QSizePolicy.Policy.Preferred, QtWidgets.QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(8)
        self._apply()

    def text(self) -> str:                       # the full text, not the shortened one
        return self._full

    def setText(self, text: str) -> None:
        if text != self._full:
            self._full = text
            self._apply()

    def sizeHint(self) -> QtCore.QSize:
        return QtCore.QSize(self.fontMetrics().horizontalAdvance(self._full) + 4, super().sizeHint().height())

    def resizeEvent(self, ev) -> None:
        super().resizeEvent(ev)
        self._apply()

    def _apply(self) -> None:
        shown = self.fontMetrics().elidedText(self._full, self._mode, max(0, self.width() - 2)) if self.width() > 10 else self._full
        QtWidgets.QLabel.setText(self, shown)
        if shown != self._full:
            self.setToolTip(self._full)
        elif self.toolTip() == self._full:
            self.setToolTip("")


class LeaveFilter(QtCore.QObject):
    """Calls ``callback`` when the mouse leaves ``widget`` (used to clear the shared hover cursor)."""

    def __init__(self, widget: QtWidgets.QWidget, callback) -> None:
        super().__init__(widget)
        self._cb = callback
        widget.installEventFilter(self)

    def eventFilter(self, obj, ev) -> bool:
        if ev.type() == QtCore.QEvent.Type.Leave:
            self._cb()
        return False


def section(text: str, ic: Optional[str] = None, action: Optional[tuple] = None) -> QtWidgets.QWidget:
    """A sidebar section header: icon, name and, at the right, a small outlined button.

    ``action`` is ``(label, target, tooltip)``. ``target`` is a callable (the button runs it) or a list of ``(text, slot)``
    entries - ``None`` makes a separator - that the button shows as a menu."""
    w = QtWidgets.QWidget()
    lay = QtWidgets.QHBoxLayout(w)
    lay.setContentsMargins(2, 4, 2, 0)
    if ic:
        l = QtWidgets.QLabel()
        l.setPixmap(icon(ic, theme.TEXT_DIM, 14).pixmap(14, 14))
        lay.addWidget(l)
    t = QtWidgets.QLabel(text)
    t.setProperty("dim", True)
    lay.addWidget(t)
    lay.addStretch(1)
    if action:
        label, target, tip = action[0], action[1], (action[2] if len(action) > 2 else "")
        b = QtWidgets.QToolButton()
        b.setText(label)
        b.setToolTip(tip)
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        b.setStyleSheet("QToolButton{border:1px solid #2b4a82; border-radius:5px; padding:1px 8px; font-size:8.5pt; color:#8da2c4;}"
                        "QToolButton:hover{color:#e8eefa; border-color:#2f7bff;} QToolButton::menu-indicator{image:none;}")
        if callable(target):
            b.clicked.connect(lambda _=False: target())
        else:
            menu = QtWidgets.QMenu(b)
            for entry in target:
                if entry is None:
                    menu.addSeparator()
                else:
                    menu.addAction(entry[0], entry[1])
            b.setMenu(menu)
            b.setPopupMode(QtWidgets.QToolButton.ToolButtonPopupMode.InstantPopup)
        lay.addWidget(b)
    return w


class ResponsiveGrid(QtWidgets.QWidget):
    """Cards that reflow with the width: as many columns as fit (each at least ``min_w`` wide), the rest on further rows.

    A card is never squeezed below its minimum; a narrow panel simply gets more rows (and scrolls, if it is also short)."""

    def __init__(self, min_w: int = 130, spacing: int = 8, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.min_w = int(min_w)
        self.grid = QtWidgets.QGridLayout(self)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setSpacing(spacing)
        self._items: list = []
        self._cols = 0
        self.column_choices: Optional[Tuple[int, ...]] = None      # only these column counts are used (2 x 2 rather than 3 + 1)
        self.top_aligned = False                                   # cards with a maximum height stay at the top instead of floating in the rows
        self.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Minimum)

    @property
    def columns(self) -> int:
        return self._cols

    def add(self, w: QtWidgets.QWidget) -> None:
        self._items.append(w)
        self._relayout(force=True)

    def resizeEvent(self, ev) -> None:
        super().resizeEvent(ev)
        self._relayout()

    def _relayout(self, force: bool = False) -> None:
        n = len(self._items)
        if not n:
            return
        sp = self.grid.spacing()
        avail = self.width()
        cols = n if avail <= 1 else max(1, min(n, (avail + sp) // (self.min_w + sp)))
        if self.column_choices:
            cols = max([c for c in self.column_choices if c <= cols] or [1])
        if cols == self._cols and not force:
            return
        self._cols = cols
        for w in self._items:
            self.grid.removeWidget(w)
        for i, w in enumerate(self._items):
            self.grid.addWidget(w, i // cols, i % cols)
        for k in range(max(cols, n)):
            self.grid.setColumnStretch(k, 1 if k < cols else 0)
        if self.top_aligned:
            rows = -(-n // cols)
            for r in range(n + 1):
                self.grid.setRowStretch(r, 100 if r < rows else 1 if r == rows else 0)      # (a spare row takes what the cards cannot)
        self.updateGeometry()
