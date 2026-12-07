"""Window chrome shared by every dialog: no operating-system title bar.

``DialogChrome`` is an application-wide event filter. The first time a top-level ``QDialog`` is polished (just before it is
first shown) it makes the dialog frameless and lays our own title bar (app icon, title, close button) over a strip reserved
at its top. That covers our own dialogs and Qt's (message boxes, input / colour dialogs) without touching each one. The
title bar moves the dialog; resizable dialogs also resize from their border via the window system.
"""
from __future__ import annotations

from typing import Optional

from PyQt6 import QtCore, QtGui, QtWidgets

from . import theme
from .icons import app_icon

Qt = QtCore.Qt
TITLE_H = 34
EDGE = 6


def edges_at(frame: QtCore.QRect, pos: QtCore.QPoint, margin: int = EDGE) -> Qt.Edge:
    """Which window edges a global position is on (0 = none)."""
    if not frame.adjusted(-2, -2, 2, 2).contains(pos):
        return Qt.Edge(0)
    e = Qt.Edge(0)
    if pos.x() <= frame.left() + margin:
        e |= Qt.Edge.LeftEdge
    elif pos.x() >= frame.right() - margin:
        e |= Qt.Edge.RightEdge
    if pos.y() <= frame.top() + margin:
        e |= Qt.Edge.TopEdge
    elif pos.y() >= frame.bottom() - margin:
        e |= Qt.Edge.BottomEdge
    return e


def cursor_for(edges: Qt.Edge) -> Optional[Qt.CursorShape]:
    L, R, T, B = Qt.Edge.LeftEdge, Qt.Edge.RightEdge, Qt.Edge.TopEdge, Qt.Edge.BottomEdge
    if (edges & L and edges & T) or (edges & R and edges & B):
        return Qt.CursorShape.SizeFDiagCursor
    if (edges & R and edges & T) or (edges & L and edges & B):
        return Qt.CursorShape.SizeBDiagCursor
    if edges & (L | R):
        return Qt.CursorShape.SizeHorCursor
    if edges & (T | B):
        return Qt.CursorShape.SizeVerCursor
    return None


class TitleBar(QtWidgets.QWidget):
    """Icon, title and a close button; dragging it moves the window."""

    def __init__(self, dialog: QtWidgets.QDialog) -> None:
        super().__init__(dialog)
        self.dialog = dialog
        self.setObjectName("dialogTitleBar")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFixedHeight(TITLE_H)
        lay = QtWidgets.QHBoxLayout(self)
        lay.setContentsMargins(10, 0, 6, 0)
        lay.setSpacing(8)
        logo = QtWidgets.QLabel()
        logo.setPixmap(app_icon().pixmap(18, 18))
        logo.setStyleSheet("background:transparent;")
        self.title = QtWidgets.QLabel(dialog.windowTitle())
        self.title.setStyleSheet("font-weight:600; background:transparent;")
        self.close_btn = QtWidgets.QToolButton()
        from .icons import icon
        self.close_btn.setIcon(icon("win_close", theme.TEXT, 16))
        self.close_btn.setIconSize(QtCore.QSize(16, 16))
        self.close_btn.setFixedSize(30, 24)
        self.close_btn.setToolTip("Close")
        self.close_btn.setStyleSheet("QToolButton{border:none; border-radius:5px; background:transparent; padding:0;}"
                                     "QToolButton:hover{background:#d83b4b;}")
        self.close_btn.clicked.connect(dialog.reject)
        lay.addWidget(logo)
        lay.addWidget(self.title, 1)
        lay.addWidget(self.close_btn)

    def set_title(self, text: str) -> None:
        self.title.setText(text)

    def mousePressEvent(self, ev) -> None:
        if ev.button() == Qt.MouseButton.LeftButton and self.dialog.windowHandle() is not None:
            try:
                self.dialog.windowHandle().startSystemMove()
            except Exception:
                pass
            ev.accept()
        else:
            super().mousePressEvent(ev)


def style_dialog_window(d: QtWidgets.QDialog) -> None:
    """Make ``d`` frameless with our title bar. Idempotent."""
    if d.property("_chrome"):
        return
    d.setProperty("_chrome", True)
    flags = d.windowFlags() | Qt.WindowType.FramelessWindowHint
    flags &= ~Qt.WindowType.WindowContextHelpButtonHint
    d.setWindowFlags(flags)
    m = d.contentsMargins()
    d.setContentsMargins(m.left(), m.top() + TITLE_H, m.right(), m.bottom())
    tb = TitleBar(d)
    tb.setGeometry(0, 0, d.width(), TITLE_H)
    tb.show()
    tb.raise_()
    d._chrome_title = tb


class DialogChrome(QtCore.QObject):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._cursor_shape = None

    @staticmethod
    def _eligible(obj) -> bool:
        return (isinstance(obj, QtWidgets.QDialog) and obj.isWindow()
                and not obj.property("noChrome") and not isinstance(obj, QtWidgets.QFileDialog))

    def eventFilter(self, obj, ev) -> bool:
        t = ev.type()
        ET = QtCore.QEvent.Type
        if t == ET.Polish and self._eligible(obj):
            style_dialog_window(obj)
            return False
        if isinstance(obj, QtWidgets.QDialog) and obj.property("_chrome"):
            tb = getattr(obj, "_chrome_title", None)
            if tb is not None:
                if t == ET.Resize:
                    tb.setGeometry(0, 0, obj.width(), TITLE_H)
                    tb.raise_()
                elif t == ET.WindowTitleChange:
                    tb.set_title(obj.windowTitle())
        if t in (ET.MouseMove, ET.MouseButtonPress) and isinstance(obj, QtWidgets.QWidget):
            win = obj.window()
            if isinstance(win, QtWidgets.QDialog) and win.property("_chrome") and self._resizable(win):
                return self._edge_event(win, t, ev)
        return False

    @staticmethod
    def _resizable(d: QtWidgets.QDialog) -> bool:
        if isinstance(d, QtWidgets.QMessageBox):
            return False
        return d.minimumSize() != d.maximumSize() and not d.isMaximized()

    def _edge_event(self, win: QtWidgets.QDialog, t, ev) -> bool:
        edges = edges_at(win.frameGeometry(), ev.globalPosition().toPoint())
        if t == QtCore.QEvent.Type.MouseMove:
            shape = cursor_for(edges)
            if shape is None and self._cursor_shape is not None:
                QtWidgets.QApplication.restoreOverrideCursor()
                self._cursor_shape = None
            elif shape is not None and self._cursor_shape is None:
                QtWidgets.QApplication.setOverrideCursor(QtGui.QCursor(shape))
                self._cursor_shape = shape
            elif shape is not None and shape != self._cursor_shape:
                QtWidgets.QApplication.changeOverrideCursor(QtGui.QCursor(shape))
                self._cursor_shape = shape
            return False
        if edges and ev.button() == Qt.MouseButton.LeftButton and win.windowHandle() is not None:
            try:
                win.windowHandle().startSystemResize(edges)
                return True
            except Exception:
                return False
        return False


_installed: Optional[DialogChrome] = None


def install(app: QtWidgets.QApplication) -> DialogChrome:
    """Give every dialog of the application our title bar (and Qt-drawn dialogs instead of the native ones)."""
    global _installed
    if _installed is None:
        app.setAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs, True)
        _installed = DialogChrome(app)
        app.installEventFilter(_installed)
    return _installed
