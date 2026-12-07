"""The tab menu's *Standalone*: a tab becomes a window of its own (the same cards, the application's own header), stays part of the workspace
(listed, refreshed, saved, found by scripts) and goes back among the tabs when its window is closed. Simulated devices only."""

import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtCore, QtGui, QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.ui.framelesswin import FramelessChrome  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402
from app.ui.standalone import StandaloneWindow  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return get_app()


@pytest.fixture
def win(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=1, n_uart=0, connect=False)
    w = MainWindow(ctx, restore_workspace=False)
    w.show()
    w.tabs.flush_pending()
    yield w
    w.tabs.shutdown_floating()
    w.ctx.manager.disconnect_all()
    w.close()


def two_tabs(win):
    tabs = win.tabs
    while tabs.count() < 2:
        tabs.new_tab("Extra", "side_by_side")
    return tabs


def menu_for(tabs, i):
    """The tab bar's right-click menu of tab ``i`` (captured instead of shown)."""
    captured = {}
    real = QtWidgets.QMenu.exec
    QtWidgets.QMenu.exec = lambda self, *a, **k: captured.setdefault("menu", self)
    try:
        tabs._tab_menu(tabs.tabBar().tabRect(i).center())
    finally:
        QtWidgets.QMenu.exec = real
    return captured["menu"]


def entry(menu, text):
    return next(a for a in menu.actions() if a.text() == text)


# ------------------------------------------------------------------------------------------------------------ the menu
def test_the_tab_menu_has_standalone_between_duplicate_and_export(app, win):
    tabs = two_tabs(win)
    names = [a.text() for a in menu_for(tabs, 0).actions() if a.text()]
    assert names[:4] == ["Rename…", "Duplicate", "Standalone", "Export layout as script…"], names
    assert entry(menu_for(tabs, 0), "Standalone").isEnabled()


def test_the_only_tab_cannot_be_made_standalone(app, win):
    tabs = win.tabs
    for t in tabs.docked_tabs()[1:]:
        tabs.close_tab(tabs.indexOf(t))
    assert tabs.count() == 1
    assert not entry(menu_for(tabs, 0), "Standalone").isEnabled()
    assert tabs.make_standalone(0) is None and tabs.count() == 1 and tabs._floating == []


# ------------------------------------------------------------------------------------------------------------ the window
def test_standalone_takes_the_tab_into_a_window_with_the_same_cards(app, win):
    tabs = two_tabs(win)
    tab = tabs.widget(1)
    tab.name = "Mine"
    ids = [p.panel_id for p in tab.panels()]
    n = tabs.count()
    entry(menu_for(tabs, 1), "Standalone").trigger()
    pump(app, 0.2, [])
    assert tabs.count() == n - 1 and tabs.is_standalone(tab) and tab in tabs.tabs() and tab not in tabs.docked_tabs()
    w = tabs._floating[0]
    assert isinstance(w, StandaloneWindow) and isinstance(w, FramelessChrome) and w.isVisible() and w.centralWidget() is tab
    assert w.title_lbl.text() == "Mine" and w.windowTitle() == "Mine" and [p.panel_id for p in tab.panels()] == ids
    assert w.windowFlags() & w.windowFlags().__class__(0x00000800)                                 # (frameless)


def test_the_window_is_refreshed_with_the_other_tabs(app, win, monkeypatch):
    tabs = two_tabs(win)
    tab = tabs.widget(1)
    tabs.make_standalone(1)
    calls = []
    monkeypatch.setattr(type(tab), "refresh", lambda self: calls.append(self.name))
    tabs.refresh()
    assert tab.name in calls
    tabs._floating[0].showMinimized()
    calls.clear()
    tabs.refresh()
    assert tab.name not in calls                                                                   # (a minimized window is not drawn)


def test_closing_the_window_docks_the_tab_back_and_loses_nothing(app, win):
    tabs = two_tabs(win)
    tab = tabs.widget(1)
    tab.name = "Back"
    ids = [p.panel_id for p in tab.panels()]
    tabs.make_standalone(1)
    n = tabs.count()
    tabs._floating[0].close()
    pump(app, 0.2, [])
    assert not tabs._floating and tabs.count() == n + 1 and tabs.currentWidget() is tab and tabs.tabText(tabs.indexOf(tab)) == "Back"
    assert [p.panel_id for p in tab.panels()] == ids and not tabs.is_standalone(tab)


def test_the_header_can_rename_dock_back_and_close_the_tab(app, win, monkeypatch):
    tabs = two_tabs(win)
    tab = tabs.widget(1)
    tabs.make_standalone(1)
    w = tabs._floating[0]
    monkeypatch.setattr(QtWidgets.QInputDialog, "getText", staticmethod(lambda *a, **k: ("Renamed", True)))
    w.rename()
    assert tab.name == "Renamed" and w.title_lbl.text() == "Renamed"
    w.dock_back()
    assert not tabs._floating and tab in tabs.docked_tabs() and tabs.tabText(tabs.indexOf(tab)) == "Renamed"
    tabs.make_standalone(tab)
    n = len(tabs.tabs())
    tabs._floating[0].close_tab()
    assert len(tabs.tabs()) == n - 1 and tab not in tabs.tabs() and not tabs._floating


def test_a_card_with_unsaved_work_keeps_the_tab_from_being_closed(app, win, monkeypatch):
    tabs = two_tabs(win)
    tab = tabs.widget(1)
    tabs.make_standalone(1)
    monkeypatch.setattr(type(tab), "confirm_discard", lambda self: False)
    assert tabs.close_standalone(tab) is False and tab in tabs.tabs()


# ------------------------------------------------------------------------------------------------------------ the workspace
def test_a_standalone_tab_is_saved_with_its_place_and_comes_back_as_a_window(app, win):
    tabs = two_tabs(win)
    tab = tabs.widget(1)
    tab.name = "Saved"
    tabs.make_standalone(1, geometry=[120, 130, 900, 600])
    st = tabs.state()
    assert [t.get("standalone") for t in st["tabs"]].count(True) == 1 and st["tabs"][-1]["name"] == "Saved" and st["tabs"][-1]["geometry"] == [120, 130, 900, 600]
    assert st["current"] < len([t for t in st["tabs"] if not t.get("standalone")])
    tabs.restore(st)
    tabs.flush_pending()
    assert len(tabs._floating) == 1 and tabs._floating[0].tab.name == "Saved" and tabs._floating[0].geometry().width() == 900
    assert tabs.count() == len(st["tabs"]) - 1
    tabs.restore({"tabs": [dict(t, standalone=True) for t in st["tabs"]]})              # (nothing docked: they are all tabs again)
    assert not tabs._floating and tabs.count() == len(st["tabs"])


def test_the_tabs_menu_lists_a_window_and_a_click_raises_it(app, win):
    tabs = two_tabs(win)
    tab = tabs.widget(1)
    tab.name = "Raised"
    tabs.make_standalone(1)
    win._fill_tabs_menu()
    act = next(a for a in win.menu_tabs.actions() if a.text() == "Raised  (window)")
    assert not act.isChecked()
    tabs._floating[0].showMinimized()
    act.trigger()
    pump(app, 0.2, [])
    assert not tabs._floating[0].isMinimized()


def test_replacing_the_workspace_closes_the_windows_and_so_does_closing_the_application(app, win):
    tabs = two_tabs(win)
    tabs.make_standalone(1)
    w = tabs._floating[0]
    tabs.clear_all()
    assert not tabs._floating and not w.isVisible()
    tabs.build_default()
    tabs.flush_pending()
    tabs.make_standalone(1)
    w2 = tabs._floating[0]
    win.close()
    assert not w2.isVisible() and tabs._floating == []


# ------------------------------------------------------------------------------------------------------------ scripting
def test_a_script_makes_a_tab_standalone_and_back(app, win):
    from app.scripting import install_module, runtime
    from app.scripting.host import host_for
    ap = install_module()
    runtime.bind_host(host_for(win.ctx))
    try:
        two_tabs(win)
        name = ap.workspace.tab("Scripted")
        assert ap.workspace.standalone(name) is True and name in ap.workspace.tabs()
        assert win.tabs.is_standalone(next(t for t in win.tabs.tabs() if t.name == name))
        ap.workspace.select_tab(name)                                                       # (raises its window)
        assert ap.workspace.standalone(name, on=False) is False and not win.tabs._floating
        assert ap.workspace.standalone(name) is True
        ap.workspace.close_tab(name)
        assert name not in ap.workspace.tabs()
    finally:
        runtime.bind_host(None)


# ------------------------------------------------------------------------------------------------------------ the resize cursor
def move_event(widget):
    pos = widget.mapToGlobal(QtCore.QPoint(40, 40))
    return QtGui.QMouseEvent(QtCore.QEvent.Type.MouseMove, QtCore.QPointF(40, 40), QtCore.QPointF(pos), QtCore.Qt.MouseButton.NoButton,
                             QtCore.Qt.MouseButton.NoButton, QtCore.Qt.KeyboardModifier.NoModifier)


def test_a_resize_cursor_never_stays_when_the_pointer_goes_into_another_window(app, win):
    tabs = two_tabs(win)
    tabs.make_standalone(1)
    sw = tabs._floating[0]
    QApp = QtWidgets.QApplication
    assert QApp.overrideCursor() is None
    win._set_edge_cursor(QtCore.Qt.Edge.RightEdge)                       # (the main window's border)
    assert QApp.overrideCursor() is not None
    win._app_event(sw.centralWidget(), move_event(sw.centralWidget()))   # the pointer is over the standalone window now
    assert QApp.overrideCursor() is None
    sw._set_edge_cursor(QtCore.Qt.Edge.LeftEdge)
    win._set_edge_cursor(QtCore.Qt.Edge(0))                              # (a window never takes the cursor another one owns)
    assert QApp.overrideCursor() is not None
    sw._set_edge_cursor(QtCore.Qt.Edge.TopEdge | QtCore.Qt.Edge.LeftEdge)
    assert QApp.overrideCursor().shape() == QtCore.Qt.CursorShape.SizeFDiagCursor
    tabs.dock_back(sw.tab)                                               # closing the window gives the cursor up
    assert QApp.overrideCursor() is None


# ------------------------------------------------------------------------------------------------------------ the system tray
def test_the_header_has_a_tray_button_left_of_minimize(app, win):
    assert win.win_tray_btn.parent() is win.win_min_btn.parent()
    assert win.win_tray_btn.geometry().x() < win.win_min_btn.geometry().x() < win.win_max_btn.geometry().x() < win.win_close_btn.geometry().x()
    assert not win.win_tray_btn.icon().isNull() and "tray" in win.win_tray_btn.toolTip().lower()


def test_the_tray_button_hides_the_main_window_only_and_a_click_on_the_icon_brings_it_back(app, win, monkeypatch):
    monkeypatch.setattr(QtWidgets.QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: True))
    tabs = two_tabs(win)
    tabs.make_standalone(1)
    sw = tabs._floating[0]
    assert win.isVisible() and sw.isVisible() and QtWidgets.QApplication.quitOnLastWindowClosed()
    win.win_tray_btn.click()
    assert not win.isVisible() and sw.isVisible() and win._tray is not None                 # (only the main window goes: the standalone window stays)
    assert not QtWidgets.QApplication.quitOnLastWindowClosed()           # (a dialog closing meanwhile must not end the application)
    assert [a.text() for a in win._tray_menu.actions() if a.text()] == [f"Show {win.windowTitle()}", "Quit"]
    win._tray_activated(QtWidgets.QSystemTrayIcon.ActivationReason.Context)      # (a right click only opens the menu)
    assert not win.isVisible()
    win._tray_activated(QtWidgets.QSystemTrayIcon.ActivationReason.Trigger)
    assert win.isVisible() and sw.isVisible() and QtWidgets.QApplication.quitOnLastWindowClosed() and tabs._floating == [sw]


def test_docking_a_standalone_tab_back_while_the_main_window_is_in_the_tray_shows_the_window(app, win, monkeypatch):
    monkeypatch.setattr(QtWidgets.QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: True))
    tabs = two_tabs(win)
    tab = tabs.widget(1)
    tabs.make_standalone(1)
    win.hide_to_tray()
    assert not win.isVisible() and tabs._floating[0].isVisible()
    tabs._floating[0].dock_back()
    assert win.isVisible() and tab in tabs.docked_tabs() and QtWidgets.QApplication.quitOnLastWindowClosed()


def test_quit_in_the_tray_menu_closes_the_application_and_without_a_tray_the_window_is_minimized(app, win, monkeypatch):
    monkeypatch.setattr(QtWidgets.QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: True))
    closed = []
    monkeypatch.setattr(type(win), "close", lambda self: closed.append(True) or True)
    assert win.hide_to_tray() is True and not win.isVisible()
    win.quit_from_tray()
    assert win.isVisible() and closed == [True] and QtWidgets.QApplication.quitOnLastWindowClosed()
    monkeypatch.setattr(QtWidgets.QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: False))
    assert win.hide_to_tray() is False and win.isMinimized()


def test_a_script_hides_the_window_to_the_tray_and_brings_it_back(app, win, monkeypatch):
    from app.scripting import install_module, runtime
    from app.scripting.host import host_for
    monkeypatch.setattr(QtWidgets.QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: True))
    ap = install_module()
    runtime.bind_host(host_for(win.ctx))
    try:
        assert ap.workspace.hide_to_tray() is True and not win.isVisible()
        ap.workspace.show_window()
        assert win.isVisible()
    finally:
        runtime.bind_host(None)
