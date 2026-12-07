"""Frameless window with our own controls, and cards that share one surface colour with equal gaps."""
import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtCore, QtGui  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402

Qt = QtCore.Qt


@pytest.fixture(scope="module")
def app():
    return get_app()


@pytest.fixture
def win(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=2, n_uart=1, connect=True)
    w = MainWindow(ctx, restore_workspace=False)
    w.resize(1400, 950)
    w.show()
    pump(app, 1.5, [w.tabs])
    w.timer.stop()
    yield w
    w.close()


def test_window_is_frameless_with_controls_at_the_right_end(app, win):
    assert win.windowFlags() & Qt.WindowType.FramelessWindowHint
    lay = win._header.layout()
    order = [lay.itemAt(i).widget() for i in range(lay.count()) if lay.itemAt(i).widget() is not None]
    assert order[-3:] == [win.win_min_btn, win.win_max_btn, win.win_close_btn]
    geo = {b: b.mapTo(win, QtCore.QPoint(0, 0)).x() for b in (win.win_min_btn, win.win_max_btn, win.win_close_btn)}
    assert geo[win.win_min_btn] < geo[win.win_max_btn] < geo[win.win_close_btn]
    assert win.win_close_btn.geometry().right() <= win._header.width()


def test_maximize_button_toggles_and_changes_icon_and_tooltip(app, win):
    assert win.win_max_btn.toolTip() == "Maximize"
    win.win_max_btn.click()
    pump(app, 0.3)
    assert win.isMaximized() and win.win_max_btn.toolTip() == "Restore"
    win.win_max_btn.click()
    pump(app, 0.3)
    assert not win.isMaximized() and win.win_max_btn.toolTip() == "Maximize"


def test_header_double_click_maximizes_and_edges_map_to_resize_directions(app, win):
    ev = QtGui.QMouseEvent(QtCore.QEvent.Type.MouseButtonDblClick, QtCore.QPointF(300, 10), win._header.mapToGlobal(QtCore.QPointF(300, 10)),
                           Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    assert win.eventFilter(win._header, ev) is True
    pump(app, 0.3)
    assert win.isMaximized()
    win.showNormal()
    pump(app, 0.3)
    g = win.frameGeometry()
    E = Qt.Edge
    assert win._edges_at(QtCore.QPoint(g.left() + 1, g.center().y())) == E.LeftEdge
    assert win._edges_at(QtCore.QPoint(g.right() - 1, g.bottom() - 1)) == (E.RightEdge | E.BottomEdge)
    assert win._edges_at(QtCore.QPoint(g.left() + 2, g.top() + 2)) == (E.LeftEdge | E.TopEdge)
    assert not win._edges_at(g.center())


def test_title_bar_and_body_share_one_surface_colour_and_gaps_are_equal(app, win):
    tab = win.tabs.new_tab(preset="empty")
    c = tab.add_panel("power_chart", {})
    d1 = tab.add_panel("devicectl", {}, split_with=tab.docks[c.panel_id])
    d2 = tab.add_panel("devicectl", {}, split_with=tab.docks[d1.panel_id])
    d3 = tab.add_panel("uart_log", {}, split_with=tab.docks[c.panel_id], orientation=Qt.Orientation.Vertical)
    pump(app, 0.8, [win.tabs])
    img = tab.grab().toImage()
    docks = [tab.docks[p.panel_id] for p in (c, d1, d2, d3)]
    colours = set()
    for d in docks:
        tb = d.titleBarWidget().mapTo(tab, QtCore.QPoint(8, 3))        # empty strip of the title bar, near its top-left
        colours.add(img.pixelColor(tb).name())
    # all docks are separated by the same gap (and the outer gap is the same too)
    gaps = set()
    for a in docks:
        for b in docks:
            if a is b:
                continue
            ga, gb = a.geometry(), b.geometry()
            if ga.top() < gb.bottom() and gb.top() < ga.bottom() and 0 < gb.left() - ga.right() < 20:
                gaps.add(gb.left() - ga.right() - 1)
            if ga.left() < gb.right() and gb.left() < ga.right() and 0 < gb.top() - ga.bottom() < 20:
                gaps.add(gb.top() - ga.bottom() - 1)
    assert len(gaps) == 1, gaps
    left_gap = min(d.geometry().left() for d in docks)
    assert left_gap == tab.contentsMargins().left() == 6
    tab_bg = img.pixelColor(2, tab.height() // 2).name()
    from app.ui import theme
    assert colours == {theme.PANEL.lower()} and tab_bg != theme.PANEL.lower()        # title bar = card surface, gaps = window colour


def test_requesting_rounded_corners_never_raises_and_the_menu_bar_is_tight(app, win):
    from app.ui.framelesswin import round_window_corners
    assert round_window_corners(win) in (True, False)                    # Windows 11 accepts; other systems keep square corners
    items = win.menubar.actions()
    first, last = win.menubar.actionGeometry(items[0]), win.menubar.actionGeometry(items[-1])
    assert (last.right() - first.left()) / len(items) < 90               # items sit close together
