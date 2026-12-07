"""Dialogs without an OS title bar, one application icon everywhere, the product name, resizable / draggable automation buttons."""
import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtCore, QtTest, QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app import __app_name__, __version__  # noqa: E402
from app.ui import automation as am  # noqa: E402
from app.ui import chrome  # noqa: E402
from app.ui.icons import app_icon  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402

Qt = QtCore.Qt


@pytest.fixture(scope="module")
def app():
    return get_app()


@pytest.fixture
def win(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=1, n_uart=1, connect=False)
    w = MainWindow(ctx, restore_workspace=False)
    w.resize(1400, 950)
    w.show()
    pump(app, 0.4)
    w.timer.stop()
    yield w
    w.close()


# ------------------------------------------------------------------------------------------------ dialogs
def test_every_dialog_is_frameless_with_our_title_bar_and_a_close_button(app, win):
    dialogs = [am.AutomationDialog(win, am.new_automation("x", command="y")),
               QtWidgets.QInputDialog(win),
               QtWidgets.QColorDialog(win)]
    mb = QtWidgets.QMessageBox(QtWidgets.QMessageBox.Icon.Information, "Hello", "text", parent=win)
    dialogs.append(mb)
    for d in dialogs:
        d.setWindowTitle(d.windowTitle() or "Title")
        d.show()
        pump(app, 0.1)
        assert d.windowFlags() & Qt.WindowType.FramelessWindowHint, type(d).__name__
        tb = d.findChild(chrome.TitleBar)
        assert tb is not None and tb.isVisible() and tb.width() == d.width() and tb.height() == chrome.TITLE_H
        assert tb.title.text() == d.windowTitle()
        assert d.contentsMargins().top() >= chrome.TITLE_H                        # content sits below the bar
        d.setWindowTitle("Renamed")
        pump(app, 0.05)
        assert tb.title.text() == "Renamed"
        tb.close_btn.click()
        pump(app, 0.05)
        assert not d.isVisible()
    # a dialog is only converted once
    d = QtWidgets.QInputDialog(win)
    d.show()
    chrome.style_dialog_window(d)
    assert len(d.findChildren(chrome.TitleBar)) == 1
    d.close()


def test_native_dialogs_are_switched_off_so_file_dialogs_match_the_theme(app):
    assert QtWidgets.QApplication.testAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs)


def test_resize_edges_and_cursors():
    frame = QtCore.QRect(100, 100, 400, 300)
    E = Qt.Edge
    assert chrome.edges_at(frame, QtCore.QPoint(101, 250)) == E.LeftEdge
    assert chrome.edges_at(frame, QtCore.QPoint(498, 398)) == (E.RightEdge | E.BottomEdge)
    assert not chrome.edges_at(frame, QtCore.QPoint(300, 250))
    assert chrome.cursor_for(E.LeftEdge | E.TopEdge) == Qt.CursorShape.SizeFDiagCursor
    assert chrome.cursor_for(E.RightEdge | E.TopEdge) == Qt.CursorShape.SizeBDiagCursor
    assert chrome.cursor_for(E.TopEdge) == Qt.CursorShape.SizeVerCursor and chrome.cursor_for(Qt.Edge(0)) is None


# ------------------------------------------------------------------------------------------------ icon + name
def test_one_icon_for_taskbar_window_header_and_dialogs(app, win):
    ic = app_icon()
    sizes = {s.width() for s in ic.availableSizes()}
    assert {16, 32, 48, 256} <= sizes
    assert not ic.pixmap(32, 32).isNull()
    assert not QtWidgets.QApplication.windowIcon().isNull()
    assert QtWidgets.QApplication.windowIcon().cacheKey() == ic.cacheKey()           # the application icon IS this icon
    assert win.windowIcon().cacheKey() == ic.cacheKey()
    img = ic.pixmap(64, 64).toImage()
    assert img.pixelColor(2, 2).alpha() == 0 and img.pixelColor(32, 32).alpha() == 255   # rounded tile, transparent corners
    logo = win._header.findChildren(QtWidgets.QLabel)[0]
    assert logo.pixmap() is not None and logo.pixmap().toImage().size().width() >= 22


def test_the_product_is_called_ampersift_everywhere_it_is_shown(app, win, monkeypatch):
    assert __app_name__ == "Ampersift"
    assert win.windowTitle() == "Ampersift"
    assert any(l.text() == "Ampersift" for l in win._header.findChildren(QtWidgets.QLabel))
    shown = {}
    monkeypatch.setattr(QtWidgets.QMessageBox, "about", staticmethod(lambda parent, title, text: shown.update(title=title, text=text)))
    win.show_about()
    assert "Ampersift" in shown["text"] and __version__ in shown["text"]
    assert "PPK2 Power & UART Analyzer" not in win.windowTitle()


def test_windows_app_id_is_set_so_the_taskbar_shows_our_icon(monkeypatch):
    import sys
    from app import main
    calls = []
    if sys.platform != "win32":
        pytest.skip("Windows only")
    import ctypes
    monkeypatch.setattr(ctypes.windll.shell32, "SetCurrentProcessExplicitAppUserModelID", lambda s: calls.append(s), raising=False)
    main._set_windows_app_id()
    assert calls and calls[0].startswith("Ampersift.")


# ------------------------------------------------------------------------------------ automation buttons
def make_buttons(win, n=4):
    panel = win.sidebar.automation
    for i in range(n):
        c = am.new_automation(f"Button {i}", am.PALETTE[i], "echo")
        panel.items().append(c)
    panel.rebuild()
    pump(win.app if hasattr(win, "app") else QtWidgets.QApplication.instance(), 0.2)
    return panel


def test_button_width_and_height_are_resized_by_dragging_its_edges_and_persist(app, win):
    panel = make_buttons(win)
    b = panel._buttons[panel.items()[0]["id"]]
    w0, h0 = b.width(), b.height()
    QtTest.QTest.mousePress(b, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QtCore.QPoint(b.width() - 3, b.height() // 2))
    QtTest.QTest.mouseMove(b, QtCore.QPoint(b.width() + 60, b.height() // 2))
    pump(app, 0.05)
    QtTest.QTest.mouseRelease(b, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QtCore.QPoint(b.width() + 60, b.height() // 2))
    pump(app, 0.1)
    cfg = panel.items()[0]
    assert cfg["w"] >= w0 + 40 and b.width() >= w0 + 40
    assert panel.runner.is_running(cfg["id"]) is False                     # an edge drag is not a click
    # height
    QtTest.QTest.mousePress(b, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QtCore.QPoint(10, b.height() - 3))
    QtTest.QTest.mouseMove(b, QtCore.QPoint(10, b.height() + 20))
    QtTest.QTest.mouseRelease(b, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QtCore.QPoint(10, b.height() + 20))
    pump(app, 0.1)
    assert panel.items()[0]["h"] > h0 and b.height() > h0
    # persisted
    from app.config.settings import Settings
    win.ctx.save_settings()
    s2 = Settings(win.ctx.settings.path)
    s2.load()
    assert s2.data["automations"][0]["w"] == cfg["w"] and s2.data["automations"][0]["h"] == panel.items()[0]["h"]
    # double-click on the right edge: automatic width again
    QtTest.QTest.mouseDClick(b, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QtCore.QPoint(b.width() - 3, 8))
    pump(app, 0.1)
    assert "w" not in panel.items()[0]


def test_size_menu_actions_and_limits(app, win):
    panel = make_buttons(win, 3)
    aid = panel.items()[1]["id"]
    panel.set_size(aid, "full")
    pump(app, 0.2)
    b = panel._buttons[aid]
    assert panel.items()[1]["full"] and b.width() >= panel.body.width() - 8 and panel.body.width() < 400
    assert win.sources_dock.width() <= 340 and panel.scroll.horizontalScrollBar().maximum() == 0
    panel.set_size(aid, "half")
    pump(app, 0.2)
    b = panel._buttons[aid]
    assert "full" not in panel.items()[1] and abs(b.width() - (panel.body.width() - 6) // 2) <= 3
    panel.set_size(aid, "auto")
    assert "w" not in panel.items()[1] and "full" not in panel.items()[1]
    # dragging far beyond the sidebar is clamped to the available width, and below the minimum to a usable size
    b = panel._buttons[aid]
    QtTest.QTest.mousePress(b, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QtCore.QPoint(b.width() - 3, 5))
    QtTest.QTest.mouseMove(b, QtCore.QPoint(5000, 5))
    QtTest.QTest.mouseRelease(b, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QtCore.QPoint(5000, 5))
    assert panel.items()[1]["w"] <= panel.body.width()
    b = panel._buttons[aid]
    QtTest.QTest.mousePress(b, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QtCore.QPoint(b.width() - 3, 5))
    QtTest.QTest.mouseMove(b, QtCore.QPoint(-5000, 5))
    QtTest.QTest.mouseRelease(b, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QtCore.QPoint(-5000, 5))
    assert panel.items()[1]["w"] == am.MIN_W


def test_buttons_are_rearranged_by_dropping_them_at_a_new_position(app, win):
    panel = make_buttons(win, 5)
    caps = lambda: [c["caption"] for c in panel.items()]
    assert caps() == [f"Button {i}" for i in range(5)]
    host = panel.body
    first = panel._buttons[panel.items()[0]["id"]]
    last = panel._buttons[panel.items()[4]["id"]]
    # drop button 0 to the left half of button 3 -> it lands before button 3
    target = panel._buttons[panel.items()[3]["id"]].geometry()
    idx = host.index_at(QtCore.QPoint(target.left() + 2, target.center().y()))
    assert idx == 3
    panel._dropped(panel.items()[0]["id"], idx)
    assert caps() == ["Button 1", "Button 2", "Button 0", "Button 3", "Button 4"]
    # drop on the empty area after the last button -> moves to the end
    idx = host.index_at(QtCore.QPoint(host.width() - 1, host.height() + 500))
    assert idx == 5
    panel._dropped(panel.items()[0]["id"], idx)
    assert caps() == ["Button 2", "Button 0", "Button 3", "Button 4", "Button 1"]
    # drop at the very beginning
    panel._dropped(panel.items()[4]["id"], host.index_at(QtCore.QPoint(0, 0)))
    assert caps()[0] == "Button 1"
    # order is saved
    assert [c["caption"] for c in win.ctx.settings.data["automations"]] == caps()
    assert first is not None and last is not None


def test_a_mouse_drag_on_the_body_of_a_button_starts_a_reorder_drag_not_a_click(app, win, monkeypatch):
    panel = make_buttons(win, 3)
    b = panel._buttons[panel.items()[0]["id"]]
    started = []
    monkeypatch.setattr(am.AutomationButton, "_start_drag", lambda self, pos: (started.append(self.cfg["id"]), self.setDown(False)))
    runs = []
    monkeypatch.setattr(panel, "trigger", lambda aid: runs.append(aid))
    QtTest.QTest.mousePress(b, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QtCore.QPoint(12, 8))
    QtTest.QTest.mouseMove(b, QtCore.QPoint(40, 8))
    QtTest.QTest.mouseRelease(b, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QtCore.QPoint(40, 8))
    assert started == [b.cfg["id"]] and runs == []
    QtTest.QTest.mouseClick(b, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QtCore.QPoint(12, 8))
    assert runs == [b.cfg["id"]]                                           # a plain click still runs it
