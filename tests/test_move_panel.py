"""Moving a card to another tab (the card menu's *Move to tab*): the card itself moves - its settings and data go with it - to a docked or a
standalone tab, and the card works there (refresh, duplicate, close, saved layout). Simulated devices only."""
import pytest

pytest.importorskip("PyQt6")

import numpy as np  # noqa: E402
from PyQt6 import QtCore, QtTest, QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402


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


def tab_named(tabs, name, preset="empty"):
    return next((t for t in tabs.tabs() if t.name == name), None) or tabs.new_tab(name, preset)


def plot_card(win, tab, name="Moving plot"):
    """A Script Plot card with a trace in ``tab`` (its data is not saved with a layout: it shows the card itself moved)."""
    card = win._add_panel("script_plot", {"title": name}, tab)
    card.set_trace("ramp", np.arange(5.0), np.arange(5.0) * 2)
    return card


def card_menu(card, tabs):
    dock = tabs.tab_of(card).docks[card.panel_id]
    m = QtWidgets.QMenu()
    dock.title_bar._fill_menu(m)
    return m


def move_entries(menu):
    sub = next(a for a in menu.actions() if a.text() == "Move to tab").menu()
    return sub, [a.text() for a in sub.actions() if a.text()]


def test_the_card_menu_lists_the_other_tabs_and_a_new_one(app, win):
    tabs = win.tabs
    a = tab_named(tabs, "Alpha")
    tab_named(tabs, "Beta")
    card = plot_card(win, a)
    menu_sub = card_menu(card, tabs)    # (kept: the submenu dies with it)
    sub, names = move_entries(menu_sub)
    assert "Beta" in names and "Alpha" not in names and names[-1] == "New tab"
    assert names.count("Beta") == 1 and len(names) == len(tabs.tabs())            # (every other tab, and New tab)


def test_the_card_itself_moves_with_its_settings_and_data(app, win, monkeypatch):
    tabs = win.tabs
    a, b = tab_named(tabs, "Alpha"), tab_named(tabs, "Beta")
    card = plot_card(win, a)
    cleaned = []
    monkeypatch.setattr(type(card), "cleanup", lambda self: cleaned.append(self.panel_id))
    pid = card.panel_id
    menu_sub = card_menu(card, tabs)    # (kept: the submenu dies with it)
    sub, names = move_entries(menu_sub)
    next(x for x in sub.actions() if x.text() == "Beta").trigger()
    pump(app, 0.2, [])
    assert pid not in a.docks and b.docks[pid].panel is card and card in b.panels() and card not in a.panels()
    assert card.panel_id == pid and card.trace_names() == ["ramp"] and card.title == "Moving plot" and cleaned == []
    assert b.docks[pid].parent() is b and tabs.tab_of(card) is b
    assert not a.docks.get(pid)


def test_the_moved_card_works_in_its_new_tab(app, win, monkeypatch):
    tabs = win.tabs
    a, b = tab_named(tabs, "Alpha"), tab_named(tabs, "Beta")
    card = plot_card(win, a)
    tabs.move_panel(card, b)
    tabs.setCurrentWidget(b)
    pump(app, 0.2, [])
    seen = []
    monkeypatch.setattr(type(card), "refresh", lambda self: seen.append(self.panel_id))
    b.refresh()
    assert card.panel_id in seen                                                   # (the new tab refreshes it)
    n = len(b.docks)
    card.duplicate_requested.emit()                                               # duplicate goes to the new tab, not the old one
    assert len(b.docks) == n + 1 and card.panel_id not in a.docks and len(a.docks) == 0
    b.docks[card.panel_id].request_close()                                        # closing is the new tab's business
    assert card.panel_id not in b.docks


def test_a_card_can_go_to_a_standalone_tab_and_to_a_new_tab(app, win):
    tabs = win.tabs
    a, b = tab_named(tabs, "Alpha"), tab_named(tabs, "Beta")
    tabs.make_standalone(b)
    card = plot_card(win, a)
    menu_sub = card_menu(card, tabs)    # (kept: the submenu dies with it)
    sub, names = move_entries(menu_sub)
    assert "Beta  (window)" in names
    next(x for x in sub.actions() if x.text() == "Beta  (window)").trigger()
    assert tabs.tab_of(card) is b and tabs.is_standalone(b) and card.panel_id in b.docks
    menu_sub2 = card_menu(card, tabs)    # (kept: the submenu dies with it)
    sub2, names2 = move_entries(menu_sub2)                            # (from the standalone tab's card menu too)
    assert "Alpha" in names2 and "Beta  (window)" not in names2
    n = len(tabs.tabs())
    next(x for x in sub2.actions() if x.text() == "New tab").trigger()
    assert len(tabs.tabs()) == n + 1 and tabs.tab_of(card) not in (a, b) and tabs.tab_of(card).docks[card.panel_id].panel is card


def test_moving_to_the_same_tab_or_a_missing_one_does_nothing(app, win):
    tabs = win.tabs
    a = tab_named(tabs, "Alpha")
    card = plot_card(win, a)
    assert tabs.move_panel(card, a) is False and tabs.tab_of(card) is a
    other = tab_named(tabs, "Beta")
    tabs.close_tab(tabs.indexOf(other))
    assert tabs.move_panel(card, other) is False and tabs.tab_of(card) is a


def test_the_source_tab_is_left_in_order_even_when_the_card_was_maximized_or_the_last(app, win):
    tabs = win.tabs
    a, b = tab_named(tabs, "Alpha"), tab_named(tabs, "Beta")
    c1, c2 = plot_card(win, a, "One"), plot_card(win, a, "Two")
    a.docks[c1.panel_id].tab_action("maximize")
    assert a._maximized_id == c1.panel_id
    tabs.move_panel(c1, b)
    assert a._maximized_id is None and set(a.docks) == {c2.panel_id} and c1.panel_id in b.docks
    tabs.move_panel(c2, b)
    assert not a.docks and a.hint.maximumWidth() > 0 and len(b.docks) == 2          # (the empty tab shows its hint again)


def test_the_moved_card_is_saved_in_its_new_tab(app, win):
    tabs = win.tabs
    a, b = tab_named(tabs, "Alpha"), tab_named(tabs, "Beta")
    card = win._add_panel("w_gauge", {"title": "Gauge"}, a)
    pid = card.panel_id
    tabs.move_panel(card, b)
    st = tabs.state()
    by = {t["name"]: [p["id"] for p in t["panels"]] for t in st["tabs"]}
    assert pid in by["Beta"] and pid not in by["Alpha"]
    tabs.restore(st)
    tabs.flush_pending()
    again = {t.name: [p.panel_id for p in t.panels()] for t in tabs.tabs()}
    assert pid in again["Beta"] and pid not in again["Alpha"]


def test_a_script_moves_a_card(app, win):
    from app.scripting import install_module, runtime
    from app.scripting.host import host_for
    ap = install_module()
    runtime.bind_host(host_for(win.ctx))
    try:
        ap.workspace.tab("Source")
        ap.workspace.tab("Target")
        ap.workspace.select_tab("Source")
        info = ap.workspace.add_panel("w_gauge", tab="Source", title="Mover")
        moved = ap.workspace.move_panel(info, "Target")
        assert moved.id == info.id and moved.tab == "Target"
        assert [p.id for p in ap.workspace.panels("Target")] == [info.id] and info.id not in [p.id for p in ap.workspace.panels("Source")]
        again = ap.workspace.move_panel("Mover", "Source")                        # (by its title: found in any tab)
        assert again.id == info.id and again.tab == "Source"
        with pytest.raises(ap.ScriptError, match="no tab named"):
            ap.workspace.move_panel(info, "Nowhere")
        with pytest.raises(ap.ScriptError, match="no card"):
            ap.workspace.move_panel("ghost-card", "Source")
    finally:
        runtime.bind_host(None)


# ------------------------------------------------------------------------------------------------------------ with the mouse
class Pointer:
    """The pointer, as the dock sees it: where it is (global) and whether the left button is down."""

    def __init__(self, dock, monkeypatch):
        self.pos, self.left = QtCore.QPoint(-5000, -5000), True
        monkeypatch.setattr(type(dock), "_pointer", lambda _self: (self.pos, self.left))


def lift(app, dock):
    """The press on the title bar and the lift (Qt floats the card while it is dragged)."""
    QtTest.QTest.mousePress(dock.title_bar, QtCore.Qt.MouseButton.LeftButton)
    dock.setFloating(True)
    pump(app, 0.05, [])


def tab_point(tabs, tab):
    bar = tabs.tabBar()
    return bar.mapToGlobal(bar.tabRect(tabs.indexOf(tab)).center())


def test_dragging_a_card_onto_a_tab_header_moves_it_and_frames_the_tab_on_the_way(app, win, monkeypatch):
    tabs = win.tabs
    a, b = tab_named(tabs, "Alpha"), tab_named(tabs, "Beta")
    tabs.setCurrentWidget(a)
    card = plot_card(win, a)
    dock = a.docks[card.panel_id]
    ptr = Pointer(dock, monkeypatch)
    lift(app, dock)
    assert dock._drag_timer.isActive() and dock.isFloating()
    ptr.pos = tab_point(tabs, b)
    dock._drag_tick()
    assert dock._hint is not None and dock._hint.isVisibleTo(tabs.tabBar()) and dock._hint.parent() is tabs.tabBar()
    assert dock._hint.geometry() == tabs.tabBar().tabRect(tabs.indexOf(b)) and tabs.tab_of(card) is a        # (still in Alpha while held)
    ptr.pos = QtCore.QPoint(-5000, -5000)                                                                    # (away from every tab: no frame)
    dock._drag_tick()
    assert not dock._hint.isVisible() and tabs.tab_of(card) is a
    ptr.pos, ptr.left = tab_point(tabs, b), True
    dock._drag_tick()
    ptr.left = False                                                                                         # (let go)
    dock._drag_tick()
    assert tabs.tab_of(card) is b and card.panel_id in b.docks and not dock._drag_timer.isActive() and not dock._hint.isVisible()
    assert not dock.isFloating() and card.trace_names() == ["ramp"]


def test_a_card_let_go_anywhere_else_stays_where_it_is(app, win, monkeypatch):
    tabs = win.tabs
    a, b = tab_named(tabs, "Alpha"), tab_named(tabs, "Beta")
    card = plot_card(win, a)
    dock = a.docks[card.panel_id]
    ptr = Pointer(dock, monkeypatch)
    lift(app, dock)
    ptr.pos, ptr.left = QtCore.QPoint(-5000, -5000), False
    dock._drag_tick()
    assert tabs.tab_of(card) is a and not dock._drag_timer.isActive()
    # a press and release on the title bar that never lifted the card moves nothing, even over a tab header
    dock.setFloating(False)
    dock._dragged = False
    QtTest.QTest.mousePress(dock.title_bar, QtCore.Qt.MouseButton.LeftButton)
    ptr.pos, ptr.left = tab_point(tabs, b), False
    dock._drag_tick()
    assert tabs.tab_of(card) is a
    # the tab the card is already in is no target
    assert dock.drop_target(tab_point(tabs, a)) is None


def test_a_card_can_be_dropped_on_a_standalone_window_and_dragged_out_of_one(app, win, monkeypatch):
    tabs = win.tabs
    a, b = tab_named(tabs, "Alpha"), tab_named(tabs, "Beta")
    tabs.make_standalone(b, geometry=[300, 200, 700, 500])
    win_b = tabs._floating[0]
    card = plot_card(win, a)
    dock = a.docks[card.panel_id]
    ptr = Pointer(dock, monkeypatch)
    lift(app, dock)
    ptr.pos = win_b.frameGeometry().center()
    dock._drag_tick()
    assert dock._hint.parent() is win_b._header                                                               # (its header is framed)
    ptr.left = False
    dock._drag_tick()
    assert tabs.tab_of(card) is b and tabs.is_standalone(b)
    # and back: from the standalone window onto the tab bar
    dock2 = b.docks[card.panel_id]
    ptr2 = Pointer(dock2, monkeypatch)
    lift(app, dock2)
    ptr2.pos = tab_point(tabs, a)
    dock2._drag_tick()
    ptr2.left = False
    dock2._drag_tick()
    assert tabs.tab_of(card) is a


def test_floating_a_card_from_its_menu_is_not_a_drag(app, win, monkeypatch):
    tabs = win.tabs
    a = tab_named(tabs, "Alpha")
    tab_named(tabs, "Beta")
    card = plot_card(win, a)
    dock = a.docks[card.panel_id]
    dock.setFloating(True)                                                                                    # (the Float entry: no press on the title bar)
    pump(app, 0.1, [])
    assert not dock._drag_timer.isActive() and tabs.tab_of(card) is a
    dock.setFloating(False)
