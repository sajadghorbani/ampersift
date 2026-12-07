"""Dark-navy test-and-measurement theme: compact, high contrast, blue borders."""
from __future__ import annotations

from PyQt6 import QtCore, QtGui, QtWidgets
import pyqtgraph as pg

# surfaces
BG = "#091022"            # window / gaps between cards
PANEL = "#0e1a31"         # card body
PANEL_ALT = "#112140"     # card title / toolbars / inputs
INPUT = "#0a1429"
BORDER = "#1d3358"        # subtle blue borders
BORDER_HI = "#2b4a82"
TEXT = "#e8eefa"
TEXT_DIM = "#8da2c4"
ACCENT = "#2f7bff"
SELECT = "#173868"
# signal / status colours
GREEN = "#35d07f"
BLUE = "#3b8bff"
ORANGE = "#f5a524"
PURPLE = "#a66cff"
CYAN = "#22d3ee"
OK = GREEN
WARN = ORANGE
ERR = "#f0506e"

SERIES = [GREEN, BLUE, ORANGE, PURPLE, CYAN, "#ff6fb5", "#ffd23f", "#7ee0c3"]

STATE_COLORS = {
    "idle": "#6e82a6", "connecting": ORANGE, "running": GREEN, "stalled": "#ff9f43",
    "reconnecting": ORANGE, "error": ERR, "stopping": "#6e82a6",
}
LEVEL_COLORS = {"ERROR": ERR, "WARN": ORANGE, "INFO": GREEN, "DEBUG": BLUE, "TRACE": "#7f93b5"}

FONT = "Segoe UI"
# Softer, rounder monospace than Consolas; the first installed family wins (Cascadia Mono ships with Windows 11).
MONO_FAMILIES = ["Cascadia Mono", "JetBrains Mono", "Cascadia Code", "SF Mono", "Menlo", "Consolas", "DejaVu Sans Mono", "Courier New"]
MONO = MONO_FAMILIES[0]
MONO_TEXT = "#c3d0e8"          # log / code text: a little softer than the main text colour

# syntax colours of the script editor (the app has one dark theme; the editor surface is the input colour)
SYN = {
    "keyword": "#b78cff", "builtin": "#22d3ee", "constant": "#ff9f43", "string": "#6fdc9a", "interp": "#ffd23f",
    "number": "#f5a524", "comment": "#6e82a6", "function": "#6fb1ff", "class": "#7ee0c3", "decorator": "#ff6fb5",
    "operator": "#8da2c4", "self": "#9db4dc", "module": "#ffd23f", "error": "#f0506e",
}
SYN_LINE = "#0f1d38"           # the line the cursor is on
SYN_GUTTER = "#0b1427"         # line-number column
SYN_ERROR_LINE = "#3a1a2a"     # the line a script failed on

QSS = f"""
* {{ font-family: "{FONT}", "Inter", "Helvetica Neue", sans-serif; font-size: 9pt; }}
QWidget {{ background: {PANEL}; color: {TEXT}; }}
QMainWindow, QMainWindow > QWidget#centralHost {{ background: {BG}; }}
QMainWindow::separator {{ background: {BG}; width: 6px; height: 6px; }}
QLabel {{ background: transparent; }}
QLabel[dim="true"] {{ color: {TEXT_DIM}; }}
QLabel[title="true"] {{ font-size: 10.5pt; font-weight: 600; color: {TEXT}; }}
QLabel[section="true"] {{ color: {TEXT_DIM}; font-size: 8.5pt; }}

/* ---- cards (dock widgets) */
QWidget#cardSurface {{ background: {PANEL}; }}
QDialog {{ background: {BG}; border: 1px solid {BORDER_HI}; }}
QWidget#dialogTitleBar {{ background: #0b1427; border-bottom: 1px solid {BORDER}; }}
QDockWidget {{ border: none; }}
QDockWidget::title {{ background: {PANEL}; padding: 6px 10px; border: none; }}
QDockWidget > QWidget {{ background: {PANEL}; }}

/* ---- toolbars / buttons */
QToolBar {{ background: {PANEL}; border: none; spacing: 3px; padding: 2px 6px; }}
QToolBar::separator {{ background: {BORDER}; width: 1px; margin: 3px 4px; }}
QToolButton {{ background: transparent; border: 1px solid transparent; border-radius: 5px; padding: 3px 8px; color: {TEXT}; }}
QToolButton:hover {{ background: {PANEL_ALT}; border-color: {BORDER}; }}
QToolButton:checked {{ background: {SELECT}; border-color: {ACCENT}; color: white; }}
QToolButton::menu-indicator {{ image: none; width: 0; }}
QPushButton {{ background: {PANEL_ALT}; border: 1px solid {BORDER_HI}; border-radius: 6px; padding: 5px 14px; color: {TEXT}; }}
QPushButton:hover {{ border-color: {ACCENT}; background: #14284d; }}
QPushButton:pressed {{ background: {SELECT}; }}
QPushButton:disabled {{ color: #5b6f94; border-color: {BORDER}; }}
QPushButton[kind="start"] {{ background: #12b866; border-color: #12b866; color: white; font-weight: 600; }}
QPushButton[kind="start"]:hover {{ background: #18cf75; }}
QPushButton[kind="start"]:disabled {{ background: #17402f; border-color: #17402f; color: #5f8f79; }}
QPushButton[kind="segment"] {{ border-radius: 0; border: 1px solid {BORDER_HI}; padding: 5px 16px; background: {INPUT}; }}
QPushButton[kind="segment"]:checked {{ background: {ACCENT}; border-color: {ACCENT}; color: white; }}
QPushButton[kind="ghost"] {{ background: transparent; border: none; color: {TEXT_DIM}; padding: 2px 6px; }}
QPushButton[kind="ghost"]:hover {{ color: {TEXT}; }}

QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox, QPlainTextEdit, QTextEdit {{
    background: {INPUT}; border: 1px solid {BORDER}; border-radius: 5px; padding: 3px 7px;
    selection-background-color: {SELECT}; color: {TEXT}; }}
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus {{ border-color: {ACCENT}; }}
QComboBox::drop-down {{ border: none; width: 18px; }}
QComboBox QAbstractItemView {{ background: {PANEL_ALT}; border: 1px solid {BORDER_HI}; selection-background-color: {SELECT}; outline: none; }}
QSpinBox::up-button, QSpinBox::down-button, QDoubleSpinBox::up-button, QDoubleSpinBox::down-button {{ width: 14px; border: none; }}

/* ---- tabs (workspace) */
QTabWidget::pane {{ border: none; top: 0px; background: {BG}; }}
QTabBar {{ background: {BG}; }}
QTabBar::tab {{ background: transparent; color: {TEXT_DIM}; border: none; border-right: 1px solid #2c4a7c; border-bottom: 2px solid transparent;
    padding: 7px 6px 7px 10px; margin-right: 2px; font-size: 9.5pt; }}
QTabBar::tab:hover {{ color: {TEXT}; }}
QTabBar::tab:selected {{ color: white; background: {PANEL}; border-right: 1px solid transparent; border-bottom: 2px solid {ACCENT};
    border-top-left-radius: 6px; border-top-right-radius: 6px; }}
QTabBar::close-button {{ subcontrol-position: right; }}

/* ---- tables / trees */
QTableView, QTreeView, QTreeWidget, QListWidget, QTableWidget {{
    background: {PANEL}; alternate-background-color: {PANEL}; gridline-color: {BORDER}; border: none;
    selection-background-color: {SELECT}; selection-color: white; outline: none; }}
QTableView::item {{ padding: 1px 4px; border: none; }}
QHeaderView {{ background: {PANEL}; }}
QHeaderView::section {{ background: {PANEL}; color: {TEXT}; border: none; border-bottom: 1px solid {BORDER};
    padding: 4px 8px; font-weight: 600; font-size: 8.5pt; }}
QTableCornerButton::section {{ background: {PANEL}; border: none; }}

QMenu {{ background: {PANEL_ALT}; border: 1px solid {BORDER_HI}; padding: 4px; }}
QMenu::item {{ padding: 5px 24px 5px 14px; border-radius: 4px; }}
QMenu::item:selected {{ background: {SELECT}; }}
QMenu::separator {{ height: 1px; background: {BORDER}; margin: 4px 6px; }}
QMenuBar {{ background: transparent; spacing: 0px; }}
QMenuBar::item {{ padding: 3px 6px; margin: 0 1px; background: transparent; border-radius: 4px; color: {TEXT_DIM}; }}
QMenuBar::item:selected {{ background: {PANEL_ALT}; color: {TEXT}; }}
QStatusBar {{ background: {BG}; border-top: 1px solid {BORDER}; color: {TEXT_DIM}; }}
QStatusBar::item {{ border: none; }}
QSplitter::handle {{ background: {BG}; }}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 0; }}
QScrollBar::handle:vertical {{ background: #243b66; min-height: 28px; border-radius: 4px; margin: 1px; }}
QScrollBar::handle:vertical:hover {{ background: #2f4c82; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; }}
QScrollBar::handle:horizontal {{ background: #243b66; min-width: 28px; border-radius: 4px; margin: 1px; }}
QScrollBar::add-line, QScrollBar::sub-line, QScrollBar::add-page, QScrollBar::sub-page {{ width: 0; height: 0; background: transparent; }}
QToolTip {{ background: {PANEL_ALT}; color: {TEXT}; border: 1px solid {BORDER_HI}; padding: 3px; }}
QProgressBar {{ border: 1px solid {BORDER}; border-radius: 4px; text-align: center; background: {INPUT}; }}
QProgressBar::chunk {{ background: {ACCENT}; border-radius: 3px; }}
QCheckBox {{ spacing: 6px; background: transparent; }}
QCheckBox::indicator {{ width: 14px; height: 14px; border: 1px solid {BORDER_HI}; border-radius: 3px; background: {INPUT}; }}
QCheckBox::indicator:checked {{ background: {ACCENT}; border-color: {ACCENT}; }}
QSlider::groove:horizontal {{ height: 4px; background: {BORDER}; border-radius: 2px; }}
QSlider::handle:horizontal {{ background: {ACCENT}; width: 12px; margin: -5px 0; border-radius: 6px; }}
QSlider::sub-page:horizontal {{ background: {ACCENT}; border-radius: 2px; }}
QFrame#card {{ background: {PANEL}; border: 1px solid {BORDER}; border-radius: 8px; }}
QFrame#deviceCard {{ background: {PANEL_ALT}; border: 1px solid {BORDER}; border-radius: 8px; }}
QFrame#deviceCard[selected="true"] {{ border-color: {ACCENT}; }}
QFrame#hline {{ background: {BORDER}; max-height: 1px; border: none; }}
"""


def apply_theme(app: QtWidgets.QApplication) -> None:
    app.setStyle("Fusion")
    from .icons import app_icon
    app.setWindowIcon(app_icon())
    from . import chrome
    chrome.install(app)
    pal = QtGui.QPalette()
    c = QtGui.QColor
    R = QtGui.QPalette.ColorRole
    for role, col in ((R.Window, PANEL), (R.WindowText, TEXT), (R.Base, INPUT), (R.AlternateBase, PANEL),
                      (R.Text, TEXT), (R.Button, PANEL_ALT), (R.ButtonText, TEXT), (R.Highlight, SELECT),
                      (R.HighlightedText, "#ffffff"), (R.ToolTipBase, PANEL_ALT), (R.ToolTipText, TEXT),
                      (R.PlaceholderText, "#5f7499")):
        pal.setColor(role, c(col))
    app.setPalette(pal)
    app.setStyleSheet(QSS)
    # Antialiased stroking of thousands of 1-px envelope segments is slow, and PyQt holds the GIL while it paints, which
    # would starve the serial reader at PPK2 sample rates (100 kSa/s). Keep antialiasing OFF.
    pg.setConfigOptions(antialias=False, background=PANEL, foreground=TEXT_DIM, useOpenGL=False,
                        enableExperimental=False)


def qcolor(hexstr: str, alpha: int = 255) -> QtGui.QColor:
    col = QtGui.QColor(hexstr)
    col.setAlpha(alpha)
    return col


def mono_font(size: float = 9) -> QtGui.QFont:
    f = QtGui.QFont()
    f.setFamilies(MONO_FAMILIES)
    f.setPointSizeF(float(size) * 0.97)             # Cascadia is a little wider than Consolas at the same size
    f.setStyleHint(QtGui.QFont.StyleHint.Monospace)
    f.setWeight(QtGui.QFont.Weight.Normal)
    f.setHintingPreference(QtGui.QFont.HintingPreference.PreferNoHinting)     # smoother, softer glyph shapes
    f.setLetterSpacing(QtGui.QFont.SpacingType.PercentageSpacing, 101)
    return f


_ICON_CACHE: dict = {}


def dot_icon(color: str, size: int = 12) -> QtGui.QIcon:
    key = (color, size)
    ic = _ICON_CACHE.get(key)
    if ic is None:
        pm = QtGui.QPixmap(size * 2, size * 2)         # painted at 2x so the dot stays crisp on scaled displays
        pm.setDevicePixelRatio(2.0)
        pm.fill(QtCore.Qt.GlobalColor.transparent)
        p = QtGui.QPainter(pm)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        p.setBrush(QtGui.QColor(color))
        p.setPen(QtCore.Qt.PenStyle.NoPen)
        p.drawEllipse(2, 2, size - 4, size - 4)
        p.end()
        ic = _ICON_CACHE[key] = QtGui.QIcon(pm)
    return ic
