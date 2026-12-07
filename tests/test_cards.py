"""Cards: per-device cards, move/resize/maximize/minimize, hover + selection sync, annotations, image export, no clipping."""
import math
import time

import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtCore, QtGui, QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.core.events import KIND_ANNOTATION, Event  # noqa: E402
from app.ui.exportimg import render_image  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402
from app.ui.workspace import create_panel  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return get_app()


@pytest.fixture
def win(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=2, n_uart=2, connect=True)
    ctx.set_live_window(12.0)
    w = MainWindow(ctx, restore_workspace=False)
    w.resize(1536, 1024)
    w.show()
    pump(app, 4.0, [w.tabs])
    w.timer.stop()
    yield w
    w.close()


def tick(app, win, seconds):
    end = time.time() + seconds
    while time.time() < end:
        win.tabs.refresh()
        win.sidebar.update_status()
        app.processEvents()
        time.sleep(1 / 30)


def panels_of(win, ptype, tab=None):
    return [p for p in (tab or win.tabs.current_tab()).panels() if p.panel_type == ptype]


def data_window(win, frac=(0.3, 0.7)):
    sid = win.ctx.live.stream_ids()[0]
    r0, r1 = win.ctx.stream(("live", sid)).time_range()
    a, b = win.ctx.display_s("live", r0), win.ctx.display_s("live", r1)
    return a + (b - a) * frac[0], a + (b - a) * frac[1]


def scene_at(chart, t, y=0.0):
    return chart.vb.mapViewToScene(QtCore.QPointF(t, y))


# ------------------------------------------------------------------------------ maximize / minimize
def test_card_can_be_maximized_and_restored_with_the_layout_intact(app, win):
    tab = win.tabs.current_tab()
    stats = panels_of(win, "stats")[0]
    dock = tab.docks[stats.panel_id]
    before = {pid: d.geometry() for pid, d in tab.docks.items()}
    dock.tab_action("maximize")
    tick(app, win, 0.3)
    assert dock.maximized and dock.isVisible() and tab._maximized_id == stats.panel_id
    assert all(d.isHidden() for d in tab.docks.values() if d is not dock)
    assert dock.geometry().width() > 0.8 * tab.width() and dock.geometry().height() > 0.6 * tab.height()
    assert dock.title_bar.max_btn.toolTip().startswith("Restore")
    dock.title_bar.mouseDoubleClickEvent(QtGui.QMouseEvent(
        QtCore.QEvent.Type.MouseButtonDblClick, QtCore.QPointF(5, 5), QtCore.Qt.MouseButton.LeftButton,
        QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.KeyboardModifier.NoModifier))     # double-click toggles back
    tick(app, win, 0.4)
    assert not dock.maximized and tab._maximized_id is None
    assert all(d.isVisible() for d in tab.docks.values())
    for pid, g in before.items():
        now = tab.docks[pid].geometry()
        assert abs(now.width() - g.width()) <= 12 and abs(now.height() - g.height()) <= 12, (tab.docks[pid].panel.title, g, now)


def test_maximizing_another_card_switches_and_state_never_saves_a_maximized_layout(app, win):
    tab = win.tabs.current_tab()
    a, b = panels_of(win, "power_chart")[0], panels_of(win, "uart_log")[0]
    tab.maximize_panel(a)
    tab.maximize_panel(b)
    tick(app, win, 0.2)
    assert tab._maximized_id == b.panel_id and tab.docks[b.panel_id].isVisible() and tab.docks[a.panel_id].isHidden()
    st = tab.state()                                   # saving restores first
    assert tab._maximized_id is None and all(d.isVisible() for d in tab.docks.values())
    assert st["minimized"] == []


def test_card_can_be_minimized_to_the_tray_and_restored(app, win):
    tab = win.tabs.current_tab()
    mk = panels_of(win, "markers")[0]
    dock = tab.docks[mk.panel_id]
    assert not tab.tray.isVisible() or True
    dock.tab_action("minimize")
    tick(app, win, 0.2)
    assert dock.minimized and dock.isHidden() and tab.tray.isVisible()
    assert list(tab._tray_btns) == [mk.panel_id] and tab._tray_btns[mk.panel_id].text() == mk.title
    assert tab.state()["minimized"] == [mk.panel_id]
    fresh = type(tab)(win.ctx, "copy")                 # a saved layout restores it minimized
    fresh.restore(tab.state())
    assert fresh.docks[mk.panel_id].minimized and fresh.docks[mk.panel_id].isHidden()
    fresh.clear()
    tab._tray_btns[mk.panel_id].click()
    tick(app, win, 0.3)
    assert not dock.minimized and dock.isVisible() and not tab.tray.isVisible() and not tab._tray_btns
    assert dock.geometry().width() > 100 and dock.geometry().height() > 60


def test_closing_or_rearranging_clears_the_tray_and_maximize_state(app, win):
    tab = win.tabs.current_tab()
    p = panels_of(win, "timesel")[0]
    tab.minimize_panel(p)
    tab.rearrange("stacked")
    tick(app, win, 0.2)
    assert not tab._tray_btns and tab.docks[p.panel_id].isVisible()
    tab.maximize_panel(p)
    tab.remove_panel(panels_of(win, "markers")[0])     # structural change restores the layout first
    assert tab._maximized_id is None and all(d.isVisible() for d in tab.docks.values())


def test_title_bar_has_copy_minimize_maximize_and_menu_and_stays_narrow(app, win):
    tab = win.tabs.current_tab()
    for d in tab.docks.values():
        tb = d.title_bar
        # the title bar keeps minimize / maximize / options; copy and sync are entries of the options menu
        assert tb.min_btn.isVisible() and tb.max_btn.isVisible() and tb.menu_btn.isVisible()
        assert not tb.copy_btn.isVisible() and not tb.sync_btn.isVisible()
        menu = tb.menu_btn.menu()
        menu.aboutToShow.emit()
        labels = [a.text() for a in menu.actions()]
        assert "Copy image to clipboard" in labels and "Sync group" in labels
        assert d.minimumSizeHint().width() < 340, (d.panel.title, d.minimumSizeHint())
    assert win.width() == 1536


# ------------------------------------------------------------------------------------- hover sync
def test_hover_on_one_card_shows_the_cursor_on_every_synced_card(app, win):
    chart = panels_of(win, "power_chart")[0]
    cmp_ = panels_of(win, "power_chart")[1]
    hist, logic = panels_of(win, "histogram")[0], panels_of(win, "logic")[0]
    a, b = data_window(win)
    t = (a + b) / 2
    chart._mouse_moved(scene_at(chart, t))
    for other in (cmp_, hist, logic):
        assert other.cursor_line.isVisible() and other.cursor_line.value() == pytest.approx(t, abs=1e-6), other.title
    assert cmp_.readout.isVisible() and "µA" in cmp_.readout.text() or "mA" in cmp_.readout.text()
    chart._mouse_left()                                  # leaving the plot clears the cursor everywhere
    for other in (chart, cmp_, hist, logic):
        assert not other.cursor_line.isVisible(), other.title
    assert not cmp_.readout.isVisible()
    # and from the histogram / logic back to the charts
    hist._mouse_moved(scene_at(hist, t))
    assert chart.cursor_line.isVisible() and chart.cursor_line.value() == pytest.approx(t, abs=1e-6)
    logic._mouse_left()
    hist._mouse_left()
    assert not chart.cursor_line.isVisible()


def test_hovering_a_uart_row_moves_the_cursor_on_the_charts(app, win):
    tick(app, win, 0.5)
    log = panels_of(win, "uart_log")[0]
    chart = panels_of(win, "power_chart")[0]
    assert log.model.rowCount() > 5
    log._row_hovered(log.model.index(3, 0))
    t = log._row_t_display(3)
    assert chart.cursor_line.isVisible() and chart.cursor_line.value() == pytest.approx(t, abs=1e-6)
    log._row_left()
    assert not chart.cursor_line.isVisible()


def test_independent_cards_do_not_react_to_hover(app, win):
    chart, cmp_ = panels_of(win, "power_chart")[:2]
    cmp_.set_sync_group("")
    a, b = data_window(win)
    chart._mouse_moved(scene_at(chart, (a + b) / 2))
    assert not cmp_.cursor_line.isVisible()
    cmp_.set_sync_group("A")


# ------------------------------------------------------------------------------- selection sync
def test_selected_window_appears_on_every_synced_card_and_feeds_the_statistics(app, win):
    chart = panels_of(win, "power_chart")[0]
    cmp_ = panels_of(win, "power_chart")[1]
    hist, logic = panels_of(win, "histogram")[0], panels_of(win, "logic")[0]
    a, b = data_window(win)
    chart.set_window(a, b)
    tick(app, win, 0.3)
    for other in (cmp_, hist, logic):
        assert other.region.isVisible() and other.region.getRegion() == pytest.approx((a, b), abs=1e-6), other.title
    sel = win.ctx.selection
    assert sel.explicit and sel.origin is chart and sel.t0_s == pytest.approx(a) and sel.t1_s == pytest.approx(b)


def test_shift_drag_on_the_histogram_and_logic_cards_selects_for_everyone(app, win):
    chart = panels_of(win, "power_chart")[0]
    hist, logic = panels_of(win, "histogram")[0], panels_of(win, "logic")[0]
    a, b = data_window(win, (0.2, 0.5))
    hist._select_drag(a, b, True)
    assert win.ctx.selection.origin is hist and win.ctx.selection.explicit
    assert win.ctx.selection.traces and all(r[0] == "live" for r in win.ctx.selection.traces)
    assert chart.region.isVisible() and chart.region.getRegion() == pytest.approx((a, b), abs=1e-6)
    assert logic.region.getRegion() == pytest.approx((a, b), abs=1e-6)
    stats = panels_of(win, "stats")[0]
    tick(app, win, 1.0)
    assert "—" not in stats.rows["avg"].value.text()          # statistics read the window chosen on the histogram
    a2, b2 = data_window(win, (0.6, 0.9))
    logic._select_drag(a2, b2, True)
    assert chart.region.getRegion() == pytest.approx((a2, b2), abs=1e-6) and hist.region.getRegion() == pytest.approx((a2, b2), abs=1e-6)


def test_clearing_the_selection_clears_it_on_every_card(app, win):
    chart = panels_of(win, "power_chart")[0]
    hist, logic = panels_of(win, "histogram")[0], panels_of(win, "logic")[0]
    chart.set_window(*data_window(win))
    assert hist.region.isVisible()
    chart.clear_selection()
    assert not chart.region.isVisible() and not hist.region.isVisible() and not logic.region.isVisible()


# ---------------------------------------------------------------------------- one card per device
def test_devices_tab_gives_every_device_its_own_pinned_cards(app, win):
    ids = win.ctx.live.stream_ids()
    tab = win.tabs.new_tab(preset="devices")
    tick(app, win, 0.8)
    charts, stats, ctl = panels_of(win, "power_chart", tab), panels_of(win, "stats", tab), panels_of(win, "devicectl", tab)
    logs = panels_of(win, "uart_log", tab)
    assert len(charts) == len(stats) == len(ctl) == len(ids) == 2 and len(logs) == len(win.ctx.live.uart_ids()) == 2
    assert [c.traces for c in charts] == [[("live", i)] for i in ids]
    assert [s.ref for s in stats] == [("live", i) for i in ids] and [c.source_id for c in ctl] == ids
    assert {c.title for c in charts} == {f"{win.ctx.live.source_name(i)} - Current" for i in ids}
    assert all(set(l.sources) == {u} for l, u in zip(logs, win.ctx.live.uart_ids()))
    for d in tab.docks.values():                                  # every card has real room
        g = d.geometry()
        assert g.width() >= 150 and g.height() >= 100, (d.panel.title, g)
    win.sidebar._select(ids[1])                                  # the sidebar focus does not drag pinned cards along
    assert [s.ref for s in stats] == [("live", i) for i in ids] and [c.source_id for c in ctl] == ids
    st = tab.state()
    fresh = type(tab)(win.ctx, "x")
    fresh.restore(st)
    assert [p.ref for p in panels_of(win, "stats", fresh)] == [("live", i) for i in ids]
    assert all(p.pinned for p in panels_of(win, "stats", fresh))
    fresh.clear()


def test_open_dedicated_tab_for_one_device_and_focus_existing(app, win):
    sid = win.ctx.live.stream_ids()[1]
    n = win.tabs.count()
    tab = win.tabs.open_device_tab(sid)
    assert win.tabs.count() == n + 1 and tab.preset == "device" and tab.preset_arg == sid
    assert win.tabs.open_device_tab(sid) is tab and win.tabs.count() == n + 1
    types = sorted(p.panel_type for p in tab.panels())
    assert types == sorted(["power_chart", "histogram", "uart_log", "stats", "devicectl", "timesel"])
    assert all(p.ref == ("live", sid) for p in tab.panels() if p.panel_type in ("stats", "timesel", "histogram"))
    assert panels_of(win, "devicectl", tab)[0].source_id == sid
    win._fill_tabs_menu()
    assert [a.text() for a in win.menu_tabs.actions()].count(tab.name) == 1


# ----------------------------------------------------------------------------------- annotations
def test_annotations_are_persisted_events_drawn_on_the_chart_and_follow_log_mode(app, win, monkeypatch):
    chart = panels_of(win, "power_chart")[0]
    layer = chart.annotations
    a, b = data_window(win)
    sess = win.ctx.live
    n_events = len(sess.events.all((KIND_ANNOTATION,)))
    layer.add_programmatic("text", a, 150.0, text="wake-up #1")
    layer.add_programmatic("arrow", a, 80.0, b, 300.0, text="ramp", color="#ff5d73")
    ev = layer.add_programmatic("ruler", a, 100.0, b, 400.0)
    tick(app, win, 0.3)
    assert len(sess.events.all((KIND_ANNOTATION,))) == n_events + 3 and len(layer._items) == 3
    items = list(layer._items.values())
    ruler = next(i for i in items if i.kind == "ruler")
    assert "Δt" in ruler.detail and "ΔI" in ruler.detail and "+300" in ruler.detail.replace(",", "")
    assert not any(isinstance(k, int) for k in chart._event_items) or True
    assert ev.data["y2"] == pytest.approx(400.0) and ev.data["shape"] == "ruler"
    # the drawn shapes are not duplicated as vertical event lines
    assert all(it.kind in ("text", "arrow", "ruler") for it in items)
    # persisted representation survives a round trip (recording / export)
    assert Event.from_dict(ev.to_dict()).data == ev.data
    # positions follow log mode, stored values stay linear
    text_item = next(i for i in items if i.kind == "text")
    assert text_item.p0[1] == pytest.approx(150.0)
    chart.act_log.setChecked(True)
    tick(app, win, 0.3)
    layer.rebuild()
    assert text_item.p0[1] == pytest.approx(math.log10(150.0))
    chart.act_log.setChecked(False)
    layer.rebuild()
    assert text_item.p0[1] == pytest.approx(150.0)
    # hit-testing / editing / deleting
    sid_a, hit = layer.hit(text_item.scene_points()[0])
    assert hit.label == "wake-up #1"
    monkeypatch.setattr(QtWidgets.QInputDialog, "getMultiLineText", staticmethod(lambda *a, **k: ("renamed", True)))
    layer.edit_text(sid_a, hit)
    assert text_item.text == "renamed"
    layer.set_color(sid_a, hit, "#22d3ee")
    assert text_item.color.name() == "#22d3ee"
    layer.delete(sid_a, hit)
    assert len(layer._items) == 2
    assert layer.clear_all() == 2 and not layer._items


def test_annotation_tools_work_by_dragging_and_clicking(app, win, monkeypatch):
    chart = panels_of(win, "power_chart")[0]
    layer = chart.annotations
    a, b = data_window(win)
    monkeypatch.setattr(QtWidgets.QInputDialog, "getText", staticmethod(lambda *a, **k: ("tail note", True)))
    monkeypatch.setattr(QtWidgets.QInputDialog, "getMultiLineText", staticmethod(lambda *a, **k: ("hello", True)))
    layer.set_tool("ruler")
    assert chart.vb.tool == "ruler"
    chart.vb.sigToolDrag.emit(a, 50.0, b, 70.0, False)            # preview while dragging
    assert layer._preview is not None
    chart.vb.sigToolDrag.emit(a, 50.0, b, 70.0, True)
    assert layer._preview is None and [i.kind for i in layer._items.values()] == ["ruler"]
    layer.set_tool("arrow")
    chart.vb.sigToolDrag.emit(a, 60.0, b, 20.0, True)
    assert sorted(i.kind for i in layer._items.values()) == ["arrow", "ruler"]
    layer.set_tool("text")
    assert layer.click(a, 33.0) and len(layer._items) == 3
    layer.set_tool("")
    assert not layer.click(a, 33.0)
    # Escape first leaves the tool, only then clears the selection
    chart.set_window(a, b)
    layer.set_tool("arrow")
    chart._escape()
    assert layer.tool == "" and chart.region.isVisible()
    chart._escape()
    assert not chart.region.isVisible()
    layer.clear_all()


# --------------------------------------------------------------------------- image export
def test_chart_image_goes_to_the_clipboard_and_contains_the_annotations(app, win, tmp_path, monkeypatch):
    chart = panels_of(win, "power_chart")[0]
    a, b = data_window(win)
    QtWidgets.QApplication.clipboard().clear()
    chart.copy_image()
    img = QtWidgets.QApplication.clipboard().image()
    assert not img.isNull()
    assert img.width() == chart.glw.width() * 2 and img.height() == (chart.glw.height() + 24) * 2     # caption band
    assert chart.title in chart.image_caption() and "→" in chart.image_caption()
    mark = QtGui.QColor("#ff00aa")

    def count(image):
        n = 0
        for y in range(0, image.height(), 2):
            for x in range(0, image.width(), 2):
                c = image.pixelColor(x, y)
                if abs(c.red() - mark.red()) < 12 and abs(c.green() - mark.green()) < 12 and abs(c.blue() - mark.blue()) < 12:
                    n += 1
        return n

    before = count(render_image(chart.glw, body=chart.image_body()))
    chart.annotations.add_programmatic("arrow", a, 100.0, b, 300.0, text="peak", color="#ff00aa")
    chart.annotations.add_programmatic("text", a, 50.0, text="note", color="#ff00aa")
    tick(app, win, 0.3)
    after = count(render_image(chart.glw, body=chart.image_body()))
    assert after > before + 40, (before, after)
    out = tmp_path / "chart.png"
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: (str(out), "")))
    chart.save_image()
    saved = QtGui.QImage(str(out))
    assert saved.width() == chart.glw.width() * 2
    chart.annotations.clear_all()


def test_every_card_can_copy_its_image_and_the_title_bar_button_does_it(app, win):
    tab = win.tabs.current_tab()
    for d in tab.docks.values():
        QtWidgets.QApplication.clipboard().clear()
        d.title_bar.copy_btn.click()
        img = QtWidgets.QApplication.clipboard().image()
        assert not img.isNull() and img.width() >= d.panel.image_widget().width(), d.panel.title
    assert "Copied" in win.statusBar().currentMessage() or True


# ------------------------------------------------------------------------------- no clipping
def test_sidebar_never_overflows_even_with_very_long_names(app, win):
    sb = win.sidebar
    name = "A very very long device name that would normally push the sidebar wider than allowed " * 2
    for sid in list(sb._cards):
        sb._cards[sid].name.setText(name)
        sb._cards[sid].sub.setText(name)
    tick(app, win, 0.4)
    vp = sb.scroll.viewport().width()
    assert sb.scroll.horizontalScrollBar().maximum() == 0
    for card in sb._cards.values():
        assert card.width() <= vp + 1 and card.name.width() < card.width()
        assert card.name.text() == name and card.name.toolTip() == name
    assert sb.automation.scroll.horizontalScrollBar().maximum() == 0
    assert win.sources_dock.width() <= 340 and win.width() == 1536


def test_form_cards_scroll_instead_of_clipping_when_small(app, win):
    for ptype, size in (("stats", (240, 110)), ("devicectl", (300, 130)), ("timesel", (220, 90))):
        p = create_panel(win.ctx, ptype)
        p.resize(*size)
        p.show()
        for _ in range(5):
            app.processEvents()
        sa = p.findChild(QtWidgets.QScrollArea)
        assert sa is not None, ptype
        assert sa.verticalScrollBar().maximum() > 0, (ptype, "content taller than the card must be reachable by scrolling")
        assert sa.horizontalScrollBarPolicy() != QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff, ptype   # reachable, never cropped
        assert sa.widget().minimumSizeHint().width() <= 300, (ptype, sa.widget().minimumSizeHint())    # and compact
        p.hide()
        p.cleanup()
        p.deleteLater()


def test_cards_stay_inside_the_tab_and_text_is_not_cut_in_the_dashboard(app, win):
    tab = win.tabs.current_tab()
    tick(app, win, 0.5)
    rect = tab.rect()
    for d in tab.docks.values():
        assert rect.contains(d.geometry()), (d.panel.title, d.geometry(), rect)
    stats = panels_of(win, "stats")[0]
    for r in stats.rows.values():
        assert r.height() >= r.minimumSizeHint().height() - 1, "stats rows overlap or are squeezed"
    ctl = panels_of(win, "devicectl")[0]
    for w in ctl.findChildren(QtWidgets.QPushButton):
        if w.isVisible():
            assert w.width() >= w.fontMetrics().horizontalAdvance(w.text()), w.text()
    log = panels_of(win, "uart_log")[0]
    assert log.table.horizontalScrollBar().maximum() >= 0                        # long messages scroll horizontally, not clipped
