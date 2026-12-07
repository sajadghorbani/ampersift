"""The frameless window chrome of the application's top-level windows: our own header carries the window controls (minimize, maximize,
close), the header drags the window and a double click maximizes it, the border resizes it, and on Windows 11 the corners are rounded.

``FramelessChrome`` is a mixin for a ``QMainWindow`` that sets ``Qt.WindowType.FramelessWindowHint``, builds a header widget, stores it as
``self._header`` (and installs the window as an event filter of the header and its labels), keeps its maximize button as ``self.win_max_btn``
and installs ``EdgeFilter(self)`` on the application. The main window and the standalone windows of tabs are built on it.
"""
from __future__ import annotations

import sys

from PyQt6 import QtCore, QtGui, QtWidgets

from .icons import icon
from .theme import TEXT

Qt = QtCore.Qt


class EdgeFilter(QtCore.QObject):
    """Application-wide event filter that gives the frameless window its resize border."""

    def __init__(self, win) -> None:
        super().__init__(win)
        self._win = win

    def eventFilter(self, obj, ev) -> bool:
        try:
            return self._win._app_event(obj, ev)
        except RuntimeError:                       # the window is being destroyed
            return False


def round_window_corners(window: QtWidgets.QWidget, border: str = "#24406f") -> bool:
    """Round the corners of the frameless window and give it a thin border. Windows 11 does this itself for any top-level
    window once asked (DWM corner preference and border colour; antialiased, and the corners square off when maximized).
    Elsewhere, and on older Windows, the window keeps square corners. Returns whether the system accepted the request."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes
        dwm = ctypes.windll.dwmapi
        hwnd = wintypes.HWND(int(window.winId()))
        round_pref = ctypes.c_int(2)                                                  # DWMWCP_ROUND
        ok = dwm.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(round_pref), ctypes.sizeof(round_pref)) == 0   # DWMWA_WINDOW_CORNER_PREFERENCE
        r, g, b = int(border[1:3], 16), int(border[3:5], 16), int(border[5:7], 16)
        colour = ctypes.c_uint(r | (g << 8) | (b << 16))                              # COLORREF is 0x00BBGGRR
        dwm.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(colour), ctypes.sizeof(colour))    # DWMWA_BORDER_COLOR
        return ok
    except (OSError, AttributeError, ValueError):
        return False



_EDGE = {"owner": None, "shape": None}                 # the resize cursor in use (an application-wide override: only one window owns it)


def show_edge_cursor(owner, shape) -> None:
    """``owner`` (a window) asks for the resize cursor ``shape``, or - with None - gives it up (only when it owns it)."""
    if shape is None:
        if _EDGE["owner"] is owner and _EDGE["shape"] is not None:
            QtWidgets.QApplication.restoreOverrideCursor()
            _EDGE["owner"], _EDGE["shape"] = None, None
        return
    if _EDGE["shape"] is None:
        QtWidgets.QApplication.setOverrideCursor(QtGui.QCursor(shape))
    elif _EDGE["shape"] != shape:
        QtWidgets.QApplication.changeOverrideCursor(QtGui.QCursor(shape))
    _EDGE["owner"], _EDGE["shape"] = owner, shape


class FramelessChrome:
    """Methods of a frameless top-level window (see the module text); put it before ``QMainWindow`` in the bases."""

    def _window_button(self, kind: str, tip: str, slot, danger: bool = False) -> QtWidgets.QToolButton:
        b = QtWidgets.QToolButton()
        b.setIcon(icon(kind, TEXT, 16))
        b.setIconSize(QtCore.QSize(16, 16))
        b.setFixedSize(30, 24)
        b.setToolTip(tip)
        hover = "#d83b4b" if danger else "#1b2d52"
        b.setStyleSheet(f"QToolButton{{border:none; border-radius:5px; background:transparent; padding:0;}}"
                        f"QToolButton:hover{{background:{hover};}}")
        b.clicked.connect(lambda _=False: slot())
        return b

    def showEvent(self, ev) -> None:
        super().showEvent(ev)
        if not getattr(self, "_corners_set", False):
            self._corners_set = True
            round_window_corners(self)

    def _toggle_maximize(self) -> None:
        if self.isMaximized() or self.isFullScreen():
            self.showNormal()
        else:
            self.showMaximized()

    def changeEvent(self, ev) -> None:
        super().changeEvent(ev)
        if ev.type() == QtCore.QEvent.Type.WindowStateChange and hasattr(self, "win_max_btn"):
            maxed = self.isMaximized()
            self.win_max_btn.setIcon(icon("win_restore" if maxed else "win_max", TEXT, 18))
            self.win_max_btn.setToolTip("Restore" if maxed else "Maximize")

    def eventFilter(self, obj, ev) -> bool:
        t = ev.type()
        if getattr(self, "_header", None) is not None and (obj is self._header or isinstance(obj, QtWidgets.QLabel)):
            if t == QtCore.QEvent.Type.MouseButtonPress and ev.button() == Qt.MouseButton.LeftButton:
                handle = self.windowHandle()
                if handle is not None and not self.isMaximized():
                    try:
                        handle.startSystemMove()
                    except Exception:
                        pass
                    return True
            elif t == QtCore.QEvent.Type.MouseButtonDblClick and ev.button() == Qt.MouseButton.LeftButton:
                self._toggle_maximize()
                return True
        return super().eventFilter(obj, ev)

    EDGE = 6                                           # px of the window border that resizes

    def _edges_at(self, global_pos: QtCore.QPoint):
        if self.isMaximized() or self.isFullScreen():
            return Qt.Edge(0)
        g = self.frameGeometry()
        if not g.adjusted(-2, -2, 2, 2).contains(global_pos):
            return Qt.Edge(0)
        e = Qt.Edge(0)
        if global_pos.x() <= g.left() + self.EDGE:
            e |= Qt.Edge.LeftEdge
        elif global_pos.x() >= g.right() - self.EDGE:
            e |= Qt.Edge.RightEdge
        if global_pos.y() <= g.top() + self.EDGE:
            e |= Qt.Edge.TopEdge
        elif global_pos.y() >= g.bottom() - self.EDGE:
            e |= Qt.Edge.BottomEdge
        return e

    def _app_event(self, obj, ev) -> bool:
        """Application-wide hook: resize cursor and system resize at the window border (the frame is ours)."""
        t = ev.type()
        if t not in (QtCore.QEvent.Type.MouseMove, QtCore.QEvent.Type.MouseButtonPress) or not isinstance(obj, QtWidgets.QWidget):
            return False
        if obj.window() is not self:
            show_edge_cursor(self, None)                   # (the pointer went into another window: it must not keep this one's resize cursor)
            return False
        edges = self._edges_at(ev.globalPosition().toPoint())
        if t == QtCore.QEvent.Type.MouseMove:
            self._set_edge_cursor(edges)
            return False
        if edges and ev.button() == Qt.MouseButton.LeftButton and self.windowHandle() is not None:
            try:
                self.windowHandle().startSystemResize(edges)
                return True
            except Exception:
                return False
        return False

    def _set_edge_cursor(self, edges) -> None:
        shape = None
        L, R, T, B = Qt.Edge.LeftEdge, Qt.Edge.RightEdge, Qt.Edge.TopEdge, Qt.Edge.BottomEdge
        if (edges & L and edges & T) or (edges & R and edges & B):
            shape = Qt.CursorShape.SizeFDiagCursor
        elif (edges & R and edges & T) or (edges & L and edges & B):
            shape = Qt.CursorShape.SizeBDiagCursor
        elif edges & (L | R):
            shape = Qt.CursorShape.SizeHorCursor
        elif edges & (T | B):
            shape = Qt.CursorShape.SizeVerCursor
        show_edge_cursor(self, shape)

    def release_edge_cursor(self) -> None:
        show_edge_cursor(self, None)
