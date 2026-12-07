"""The first-run checklist: what each step looks for in the application, steps that stay done, when the window opens it by itself, the dialog that does the steps, and
``workspace.getting_started`` for scripts. Simulated devices only; recordings go to a temporary folder."""
import time

import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx  # noqa: E402
from app.config.settings import Settings  # noqa: E402
from app.core.events import KIND_MARKER, Event  # noqa: E402
from app.scripting import install_module, runtime  # noqa: E402
from app.scripting.host import QtHost  # noqa: E402
from app.ui import getting_started as gs  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402

ap = install_module()
KEYS = ["device", "connect", "data", "marker", "record", "script", "automate"]


@pytest.fixture(scope="module")
def app():
    return get_app()


@pytest.fixture
def ctx(app, tmp_path):
    c = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    yield c
    c.shutdown()


@pytest.fixture
def win(app, tmp_path):
    c = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    w = MainWindow(c, restore_workspace=False)
    w.show()
    yield w
    runtime.stop_all(3.0)
    c.manager.disconnect_all()
    w.close()


def pump(cond, timeout=15.0):
    end = time.time() + timeout
    while time.time() < end:
        QtWidgets.QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return False


def done(rows):
    return [r["key"] for r in rows if r["done"]]


# ===================================================================================================== the steps
def test_a_new_installation_has_nothing_done_and_the_steps_are_described(ctx):
    rows = gs.status(ctx)
    assert [r["key"] for r in rows] == KEYS and done(rows) == []
    assert all(r["title"] and r["hint"] for r in rows) and [r["key"] for r in rows if r["optional"]] == ["automate"]
    assert [r["action"] for r in rows if r["action"]] == ["Add the demo set", "Connect all", "Add a marker now", "Start recording", "Open Scripts", "Remote control…"]
    assert gs.progress(rows) == (0, 6)


def test_each_step_is_done_when_the_application_has_what_it_asks_for(ctx):
    from app.ui.demo import add_demo_sources
    add_demo_sources(ctx)                                                            # sources added and connected
    assert pump(lambda: {"device", "connect", "data"} <= set(done(gs.status(ctx))))
    assert "marker" not in done(gs.status(ctx))
    ctx.live.events.add(Event(t_ns=ctx.live.clock.now(), kind=KIND_MARKER, label="M1"))
    assert "marker" in done(gs.status(ctx)) and "record" not in done(gs.status(ctx))
    ctx.start_recording("first run")
    assert "record" in done(gs.status(ctx)) and "script" not in done(gs.status(ctx))
    from app.scripting.host import host_for
    host_for(ctx)                                                                    # (the Scripts tab makes the host)
    assert "script" in done(gs.status(ctx)) and "automate" not in done(gs.status(ctx))
    from types import SimpleNamespace
    assert "automate" in done(gs.status(ctx, SimpleNamespace(control=object(), tabs=SimpleNamespace(tabs=lambda: []))))
    assert gs.progress(gs.status(ctx)) == (6, 6)
    ctx.recorder.stop()


def test_a_step_that_was_done_stays_done_after_a_restart(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=1, n_uart=0, connect=False)
    assert "device" in done(gs.status(ctx)) and ctx.settings.prefs[gs.PREF]["done"] == ["device"]
    ctx.settings.save()
    ctx.shutdown()
    again = Settings(tmp_path / "settings.json")
    again.load()
    assert again.prefs[gs.PREF]["done"] == ["device"]
    ctx2 = make_ctx(tmp_path / "other", n_ppk=0, n_uart=0, connect=False)
    ctx2.settings.prefs[gs.PREF] = again.prefs[gs.PREF]
    assert done(gs.status(ctx2)) == ["device"]                                       # (no source now, but it was done once)
    ctx2.shutdown()


def test_a_check_that_fails_never_breaks_the_list(ctx, monkeypatch):
    def boom(_ctx):
        raise RuntimeError("the source is being removed")
    steps = tuple(gs.Step(s.key, s.title, s.hint, (lambda c, w: boom(c)) if s.key == "data" else s.done, s.action, s.optional) for s in gs.STEPS)
    monkeypatch.setattr(gs, "STEPS", steps)
    rows = gs.status(ctx)
    assert [r["key"] for r in rows] == KEYS and not next(r for r in rows if r["key"] == "data")["done"]


def test_the_checklist_opens_by_itself_only_on_a_first_start_and_can_be_switched_off(ctx):
    assert gs.should_open(ctx)
    gs.dismiss(ctx)
    assert not gs.should_open(ctx) and gs.dismissed(ctx)
    gs.dismiss(ctx, forever=False)
    assert gs.should_open(ctx)
    from app.ui.demo import add_demo_sources
    add_demo_sources(ctx)
    assert not gs.should_open(ctx)                                                   # (there are sources: not a first start)


# ===================================================================================================== the window
def test_the_help_menu_has_the_entry_and_the_dialog_opens_once(win):
    help_menu = next(a.menu() for a in win.menubar.actions() if a.text().replace("&", "") == "Help")
    assert [a.text() for a in help_menu.actions()][:2] == ["Getting started…", "Keyboard shortcuts"]
    win.a_getting_started.trigger()
    d = win._getting_started
    assert d is not None and d.isVisible() and d.windowTitle() == "Getting started" and not d.isModal()
    win.a_getting_started.trigger()
    assert win._getting_started is d                                                  # (the same window, brought forward)
    assert d.head.text() == "Getting started - 0 of 6 done"
    d.close()
    assert pump(lambda: win._getting_started is None)


def test_the_window_opens_it_on_a_first_start_and_not_when_it_was_switched_off_or_there_are_sources(app, tmp_path):
    first = make_ctx(tmp_path / "a", n_ppk=0, n_uart=0, connect=False)
    w = MainWindow(first, restore_workspace=False)
    w.show()
    assert w.maybe_show_getting_started() is True and w._getting_started.isVisible()
    w._getting_started.never.setChecked(True)
    w._getting_started.close()
    assert gs.dismissed(first) and w.maybe_show_getting_started() is False
    w.close()
    busy = make_ctx(tmp_path / "b", n_ppk=1, n_uart=0, connect=False)
    w2 = MainWindow(busy, restore_workspace=False)
    w2.show()
    assert w2.maybe_show_getting_started() is False and w2._getting_started is None
    w2.close()


def test_the_buttons_do_the_steps_and_the_list_follows(win):
    win.a_getting_started.trigger()
    d = win._getting_started
    d.do("device")                                                                    # the demo set: four sources, connected
    assert len(win.ctx.manager.specs) == 4
    assert pump(lambda: {"device", "connect", "data"} <= {r["key"] for r in d.refresh() if r["done"]})
    assert d.rows["device"]["mark"].text() == "✓" and d.rows["marker"]["mark"].text() == "○"
    d.do("marker")
    assert len(win.ctx.live.events.all((KIND_MARKER,))) == 1 and d.rows["marker"]["mark"].text() == "✓"
    d.do("record")
    assert win.ctx.recording_state() == "recording" and d.rows["record"]["mark"].text() == "✓"
    d.do("record")                                                                    # (pressing it again does not fail or start a second one)
    assert win.ctx.recording_state() == "recording"
    d.do("script")
    assert pump(lambda: "script" in {r["key"] for r in d.refresh() if r["done"]})
    assert d.head.text() == "Getting started - 6 of 6 done" and "That is the basics" in d.done_note.text()
    assert d.bar.value() == 6 and d.bar.maximum() == 6
    win.stop_recording()
    d.close()


def test_closing_the_dialog_with_the_box_ticked_remembers_it(win):
    win.show_getting_started()
    d = win._getting_started
    assert not d.never.isChecked()
    d.never.setChecked(True)
    d.close()
    assert gs.dismissed(win.ctx)
    win.show_getting_started()
    assert win._getting_started.never.isChecked()
    win._getting_started.never.setChecked(False)
    win._getting_started.close()
    assert not gs.dismissed(win.ctx)


# ===================================================================================================== the script call
def test_a_script_reads_the_checklist_and_opens_it_in_a_window(win):
    host = QtHost(win.ctx, window=win)
    runtime.bind_host(host)
    try:
        run = runtime.ScriptRun(host, "import ampersift as ap\nrows = ap.workspace.getting_started(show=False)\nprint([r['key'] for r in rows if not r['done']])\n", "<t>").start()
        assert pump(lambda: not run.alive) and run.state == "finished", run.stderr_text
        assert "'device'" in run.stdout_text and win._getting_started is None
        run2 = runtime.ScriptRun(host, "import ampersift as ap\nprint(len(ap.workspace.getting_started()))\n", "<t2>").start()
        assert pump(lambda: not run2.alive) and run2.state == "finished", run2.stderr_text
        assert run2.stdout_text.strip() == "7" and win._getting_started is not None and win._getting_started.isVisible()
        win._getting_started.close()
    finally:
        runtime.bind_host(None)
        host.close()


def test_without_a_window_the_script_gets_the_list_and_nothing_opens(ctx):
    host = QtHost(ctx)
    runtime.bind_host(host)
    try:
        rows = ap.workspace.getting_started()
        assert [r["key"] for r in rows] == KEYS and all(not r["done"] for r in rows)
    finally:
        runtime.bind_host(None)
        host.close()
