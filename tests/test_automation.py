"""Automation buttons (caption, colour, shell command) in the sidebar, the draggable devices|automation border, Tabs menu."""
import time

import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtCore, QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.ui import automation as am  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402

Qt = QtCore.Qt
HAVE_BASH = am.find_bash() is not None


@pytest.fixture(scope="module")
def app():
    return get_app()


@pytest.fixture
def win(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=2, n_uart=1, connect=False)
    w = MainWindow(ctx, restore_workspace=False)
    w.resize(1400, 950)
    w.show()
    pump(app, 0.5)
    w.timer.stop()
    yield w
    w.close()


def wait(app, cond, seconds=15.0):
    end = time.time() + seconds
    while time.time() < end and not cond():
        app.processEvents()
        time.sleep(0.02)
    return cond()


def add_via_dialog(panel, monkeypatch, caption, color, command, shell="bash", **extra):
    def fake_exec(self):
        self.caption.setText(caption)
        self.color.color = color
        self.command.setPlainText(command)
        self.shell.setCurrentIndex(self.shell.findData(shell))
        for k, v in extra.items():
            getattr(self, k).setChecked(v)
        return QtWidgets.QDialog.DialogCode.Accepted
    monkeypatch.setattr(am.AutomationDialog, "exec", fake_exec)
    panel.add()
    return panel.items()[-1]


def test_sidebar_has_devices_and_automation_with_a_draggable_border_and_no_tabs_list(app, win):
    sb = win.sidebar
    assert sb.split.count() == 2 and sb.split.widget(1) is sb.automation and 3 <= sb.split.handleWidth() <= 5
    assert not sb.split.childrenCollapsible()
    assert not hasattr(sb, "nav")
    h0 = sb.split.sizes()
    total = sum(h0)
    sb.split.moveSplitter(sb.split.sizes()[0] - 150, 1)              # drag the border up: automation grows, devices shrink
    sb._split_moved()
    h1 = sb.split.sizes()
    assert h1[1] > h0[1] + 100 and h1[0] < h0[0] - 100 and abs(sum(h1) - total) <= 2
    assert win.ctx.settings.prefs["sidebar_split"] == h1
    sb.split.moveSplitter(0, 1)                                       # cannot squash the devices part below its minimum
    assert sb.split.sizes()[0] >= sb.split.widget(0).minimumHeight()
    sb.split.moveSplitter(10_000, 1)
    assert sb.split.sizes()[1] >= sb.automation.minimumHeight()


def test_saved_border_position_is_restored(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=1, n_uart=0, connect=False)
    ctx.settings.prefs["sidebar_split"] = [300, 650]
    w = MainWindow(ctx, restore_workspace=False)
    w.resize(1200, 900)
    w.show()
    pump(app, 0.4)
    s = w.sidebar.split.sizes()
    assert s[1] > s[0]
    w.close()


def test_button_is_defined_with_caption_colour_and_command_and_persists(app, win, monkeypatch):
    panel = win.sidebar.automation
    cfg = add_via_dialog(panel, monkeypatch, "Flash board", "#ff9f43", "west flash", confirm=True)
    assert cfg["caption"] == "Flash board" and cfg["color"] == "#ff9f43" and cfg["command"] == "west flash" and cfg["confirm"]
    b = panel._buttons[cfg["id"]]
    assert "Flash board" in b.text() and "#ff9f43" in b.styleSheet() and "west flash" in b.toolTip()
    assert not panel.hint.isVisible()
    assert win.ctx.settings.data["automations"][0]["id"] == cfg["id"]
    # a dark colour gets white text, a light colour dark text
    assert am.contrast_text("#0b1220") == "#ffffff" and am.contrast_text("#ffd23f") == "#0b1220"
    # survives a settings save / load
    win.ctx.save_settings()
    from app.config.settings import Settings
    s2 = Settings(win.ctx.settings.path)
    s2.load()
    assert s2.data["automations"][0]["caption"] == "Flash board"


def test_dialog_validates_caption_and_command(app):
    d = am.AutomationDialog(None, am.new_automation())
    d._accept()
    assert "caption" in d.error.text().lower() and d.result() != QtWidgets.QDialog.DialogCode.Accepted
    d.caption.setText("x")
    d._accept()
    assert "command" in d.error.text().lower()
    d.command.setPlainText("echo hi")
    d.cwd.setText("Z:/definitely/not/here")
    d._accept()
    assert "folder" in d.error.text().lower()


@pytest.mark.skipif(not HAVE_BASH, reason="bash is not installed")
def test_click_runs_the_bash_command_in_the_background_with_ippk_environment(app, win, monkeypatch):
    panel = win.sidebar.automation
    cfg = add_via_dialog(panel, monkeypatch, "Echo", "#21c07a", 'echo "hello-ippk $IPPK_DEVICES"')
    b = panel._buttons[cfg["id"]]
    b.click()
    assert wait(app, lambda: b.state in ("ok", "fail"))
    assert b.state == "ok" and b.text().startswith("✓")
    out = panel.runner.last_output(cfg["id"])
    assert "hello-ippk" in out and "PPK A" in out and "UART A" in out


@pytest.mark.skipif(not HAVE_BASH, reason="bash is not installed")
def test_failing_command_marks_the_button_and_opens_its_output(app, win, monkeypatch):
    panel = win.sidebar.automation
    cfg = add_via_dialog(panel, monkeypatch, "Fail", "#ff5d73", "echo boom; exit 3")
    b = panel._buttons[cfg["id"]]
    b.click()
    assert wait(app, lambda: b.state == "fail")
    assert b.text().startswith("✗") and "boom" in panel.runner.last_output(cfg["id"])
    assert wait(app, lambda: cfg["id"] in panel._dialogs)
    assert "boom" in panel._dialogs[cfg["id"]].text.toPlainText()
    panel._dialogs[cfg["id"]].close()


@pytest.mark.skipif(not HAVE_BASH, reason="bash is not installed")
def test_clicking_a_running_button_stops_it(app, win, monkeypatch):
    panel = win.sidebar.automation
    cfg = add_via_dialog(panel, monkeypatch, "Long", "#a78bfa", "sleep 60")
    b = panel._buttons[cfg["id"]]
    b.click()
    assert wait(app, lambda: b.state == "running") and b.text().startswith("⏵") and panel.runner.is_running(cfg["id"])
    b.click()                                                          # second click = stop
    assert wait(app, lambda: not panel.runner.is_running(cfg["id"]), 10)
    assert b.state == "fail"
    for d in list(panel._dialogs.values()):
        d.close()


def test_confirmation_and_missing_bash_message(app, win, monkeypatch):
    panel = win.sidebar.automation
    cfg = add_via_dialog(panel, monkeypatch, "Ask", "#2f7bff", "echo x", shell="cmd", confirm=True)
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", staticmethod(lambda *a, **k: QtWidgets.QMessageBox.StandardButton.No))
    panel._buttons[cfg["id"]].click()
    assert not panel.runner.is_running(cfg["id"]) and panel._buttons[cfg["id"]].state == ""
    monkeypatch.setattr(am, "find_bash", lambda: None)
    exe, args = panel.runner._command_line(am.new_automation("nobash", command="echo y"))
    assert exe is None and "bash was not found" in args                  # a clear message instead of a crash


def test_edit_duplicate_move_delete(app, win, monkeypatch):
    panel = win.sidebar.automation
    a = add_via_dialog(panel, monkeypatch, "A", "#2f7bff", "echo a")
    b = add_via_dialog(panel, monkeypatch, "B", "#21c07a", "echo b")
    panel.duplicate(a["id"])
    assert [c["caption"] for c in panel.items()] == ["A", "A (copy)", "B"]
    panel.move(b["id"], -2)
    assert [c["caption"] for c in panel.items()] == ["B", "A", "A (copy)"]

    def edit_exec(self):
        self.caption.setText("A2")
        return QtWidgets.QDialog.DialogCode.Accepted
    monkeypatch.setattr(am.AutomationDialog, "exec", edit_exec)
    panel.edit(a["id"])
    assert panel.items()[1]["caption"] == "A2" and "A2" in panel._buttons[a["id"]].text()
    panel.delete(a["id"])
    assert [c["caption"] for c in panel.items()] == ["B", "A (copy)"] and a["id"] not in panel._buttons
    assert len(panel._buttons) == 2


def test_buttons_wrap_inside_the_sidebar_width(app, win, monkeypatch):
    panel = win.sidebar.automation
    for i in range(7):
        add_via_dialog(panel, monkeypatch, f"Automation number {i}", am.PALETTE[i], "echo")
    pump(app, 0.3)
    vp = panel.scroll.viewport().width()
    assert panel.scroll.horizontalScrollBar().maximum() == 0
    for b in panel._buttons.values():
        assert b.geometry().right() <= panel.body.width() + 1 and b.width() <= vp
    rows = {b.y() for b in panel._buttons.values()}
    assert len(rows) >= 3                                                 # wrapped onto several rows


def test_tabs_are_in_the_menu_not_the_sidebar(app, win):
    win._fill_tabs_menu()
    acts = win.menu_tabs.actions()
    names = [a.text() for a in acts]
    assert names[:3] == ["Main Analysis", "Battery Test", "Wakeup Analysis"]
    assert acts[0].isChecked() and not acts[1].isChecked()
    acts[1].trigger()
    assert win.tabs.currentIndex() == 1
    n = win.tabs.count()
    next(a for a in win.menu_tabs.actions() if a.text() == "New tab").trigger()
    assert win.tabs.count() == n + 1
    top = [a.text() for a in win.menubar.actions()]
    assert "&Tabs" in top
    view = next(a for a in win.menubar.actions() if a.text() == "&View").menu()
    assert not any(a.text() in ("New tab", "Close tab") for a in view.actions())          # not duplicated in View
