"""A tab as a window of its own (the tab menu's *Standalone*).

The window is the same tab - the same cards, their settings and their arrangement - in a frameless window with the application's own header
(the look and the window controls of the main window, ``framelesswin.FramelessChrome``). It stays part of the workspace: it is listed with the
tabs, refreshed with them, saved in the layout (with its place and size) and found by scripts. Closing the window docks the tab back into
the main window; *Close tab* in the header's menu (a right click) closes it for good.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Optional

from PyQt6 import QtCore, QtGui, QtWidgets

from .framelesswin import EdgeFilter, FramelessChrome, round_window_corners
from .icons import app_icon

if TYPE_CHECKING:                                             # (workspace imports this module)
    from .workspace import WorkspaceTab, WorkspaceTabs

Qt = QtCore.Qt
DEFAULT_SIZE = (1280, 820)


class StandaloneWindow(FramelessChrome, QtWidgets.QMainWindow):
    def __init__(self, tabs: "WorkspaceTabs", tab: "WorkspaceTab", geometry: Optional[list] = None) -> None:
        super().__init__()
        self.tabs, self.tab = tabs, tab
        self.quiet = False                                    # True while the window is being closed by the application itself
        self.setWindowIcon(app_icon())
        self.setWindowFlag(Qt.WindowType.FramelessWindowHint, True)
        header = QtWidgets.QWidget()
        header.setObjectName("appHeader")
        header.setStyleSheet("QWidget#appHeader{background:#0b1427; border-bottom:1px solid #1d3358;}"
                             "QWidget#appHeader QLabel{background:transparent;}"
                             "QWidget#appHeader QPushButton{padding:2px 9px; min-height:20px;}")
        lay = QtWidgets.QHBoxLayout(header)
        lay.setContentsMargins(10, 3, 6, 3)
        lay.setSpacing(6)
        logo = QtWidgets.QLabel()
        logo.setPixmap(app_icon().pixmap(22, 22))
        lay.addWidget(logo)
        self.title_lbl = QtWidgets.QLabel("")
        self.title_lbl.setStyleSheet("font-size:11.5pt; font-weight:600; background:transparent;")
        lay.addWidget(self.title_lbl)
        lay.addStretch(1)
        self.win_min_btn = self._window_button("win_min", "Minimize", self.showMinimized)
        self.win_max_btn = self._window_button("win_max", "Maximize", self._toggle_maximize)
        self.win_close_btn = self._window_button("win_close", "Dock back (the tab stays open in the main window)", self.dock_back, danger=True)
        for b in (self.win_min_btn, self.win_max_btn, self.win_close_btn):
            lay.addWidget(b)
        header.installEventFilter(self)                       # drag the window by the header, double-click to maximize
        for w in header.findChildren(QtWidgets.QLabel):
            w.installEventFilter(self)
        header.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        header.customContextMenuRequested.connect(self._menu)
        self._header = header
        self.setMenuWidget(header)
        self.setCentralWidget(tab)
        tab.show()
        self.set_name(tab.name)
        if geometry and len(geometry) == 4:
            self.setGeometry(*[int(v) for v in geometry])
        else:
            self.resize(*DEFAULT_SIZE)
        self._edge_filter = EdgeFilter(self)
        QtWidgets.QApplication.instance().installEventFilter(self._edge_filter)

    # ------------------------------------------------------------------------------------------------ the header
    def set_name(self, name: str) -> None:
        self.title_lbl.setText(name)
        self.setWindowTitle(name)

    def _menu(self, pos) -> None:
        menu = QtWidgets.QMenu(self)
        menu.addAction("Rename…", self.rename)
        menu.addAction("Dock back", self.dock_back)
        menu.addSeparator()
        menu.addAction("Close tab", self.close_tab)
        menu.exec(self._header.mapToGlobal(pos))

    def rename(self) -> None:
        text, ok = QtWidgets.QInputDialog.getText(self, "Rename tab", "Name:", text=self.tab.name)
        if ok and text.strip():
            self.tabs.rename_standalone(self.tab, text.strip())

    def dock_back(self) -> None:
        self.tabs.dock_back(self.tab)

    def close_tab(self) -> None:
        self.tabs.close_standalone(self.tab)

    def geometry_list(self) -> list:
        g = self.normalGeometry() if self.isMaximized() else self.geometry()
        return [g.x(), g.y(), g.width(), g.height()]

    # ------------------------------------------------------------------------------------------------ the window
    def showEvent(self, ev) -> None:
        super().showEvent(ev)
        if not getattr(self, "_corners_set", False):
            self._corners_set = True
            round_window_corners(self)

    def closeEvent(self, ev: QtGui.QCloseEvent) -> None:
        if not self.quiet:
            ev.ignore()                                       # the window's close button docks the tab back: nothing is lost by a click
            QtCore.QTimer.singleShot(0, self.dock_back)
            return
        self.release_edge_cursor()
        QtWidgets.QApplication.instance().removeEventFilter(self._edge_filter)
        ev.accept()
