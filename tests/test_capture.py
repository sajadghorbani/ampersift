"""Capture on event: the runner that watches channels and events, the ``ampersift.captures`` functions, the saved rules and the Tools dialog,
against a simulated oscilloscope. Simulated devices only: nothing here touches an instrument."""
import re
import time
from pathlib import Path

import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtWidgets  # noqa: E402
from PyQt6.QtCore import Qt  # noqa: E402

from ui_harness import make_ctx
from app.analysis.capture_rules import DATA_KEY, CaptureRule, RuleState  # noqa: E402
from app.config.settings import Settings  # noqa: E402
from app.core.events import KIND_PATTERN, Event  # noqa: E402
from app.scripting import install_module, runtime  # noqa: E402
from app.ui.capture_dialog import CaptureRuleDialog, CaptureRulesDialog  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402

ap = install_module()


def pump_until(cond, timeout=15.0):
    end = time.time() + timeout
    while time.time() < end:
        QtWidgets.QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return False


def finished(ctx, n=1):
    return lambda: len([h for h in ctx.captures.history() if h["state"] in ("done", "error", "skipped")]) >= n


def spike(ctx, sig, value=0.2):
    """Baseline the rule (its first look only notes the time), then let a reading come that is out of the window."""
    ctx.captures.poll()
    time.sleep(0.03)
    sig.set(value)
    time.sleep(0.01)
    ctx.captures.poll()


# ===================================================================================================== the runner
def test_a_channel_rule_captures_the_scope_writes_csv_and_marks_the_timeline(capture_rig):
    ctx, scope, sig, folder = capture_rig
    assert scope.status()["run"] == "stop"
    rule = ap.captures.add("level spike", channel=sig.channel, above=0.05, scope=scope, folder=folder, holdoff=0.2)
    assert rule["fires"] == 0 and rule["channel"] == sig.key and rule["scope"] == scope.id and rule["enabled"]
    spike(ctx, sig)
    assert pump_until(finished(ctx))
    (h,) = ctx.captures.history()
    assert h["state"] == "done" and h["name"] == "level spike" and h["scope"] == scope.name and h["frames"] == 1 and h["error"] == ""
    assert "Script · level > 0.05" in h["cause"] and "(seen 0.2)" in h["cause"]
    (path,) = [Path(f) for f in h["files"]]
    assert path.parent == folder and path.name.startswith("level_spike_") and path.suffix == ".csv"
    lines = path.read_text().splitlines()
    assert len(lines) > 100 and lines[0].startswith("# trigger at") and "CH1_V" in lines[1]
    (mark,) = ap.events("marker")
    assert mark.label == "level spike" and mark.id == h["marker"] and mark.data[DATA_KEY] == rule["id"] and mark.data["files"] == h["files"]
    assert abs(mark.t - h["t"]) < 1e-6 and mark.source == scope.id and ap.captures.all()[0]["fires"] == 1
    assert scope.status()["run"] == "stop"                                       # (found stopped, left stopped)
    sig.set(0.01)
    ctx.captures.poll()
    assert len(ctx.captures.history()) == 1                                        # (back inside the window: nothing more)


def test_an_event_rule_captures_several_frames_when_a_uart_line_matched(capture_rig):
    ctx, scope, sig, folder = capture_rig
    ap.captures.add("watchdog", when="event", event="watchdog", kinds=["pattern"], scope=scope.name, frames=3, folder=folder, holdoff=0.0)
    ctx.live.events.add(Event(t_ns=int(ctx.live.clock.now()), kind=KIND_PATTERN, label="boot ok", source_id="u"))
    ctx.captures.poll()
    assert not ctx.captures.history()
    ctx.live.events.add(Event(t_ns=int(ctx.live.clock.now()), kind=KIND_PATTERN, label="WATCHDOG reset #3", source_id="u"))
    ctx.captures.poll()
    assert pump_until(finished(ctx))
    (h,) = ctx.captures.history()
    assert h["state"] == "done" and h["frames"] == 3 and len(h["files"]) == 3 and h["cause"] == "event 'WATCHDOG reset #3'"
    assert [Path(f).name.rsplit("_", 1)[1] for f in h["files"]] == ["1.csv", "2.csv", "3.csv"] and all(Path(f).exists() for f in h["files"])
    assert len(ap.events("marker")) == 1                                           # (the capture's own marker did not fire the rule again)
    ctx.captures.poll()
    assert len(ctx.captures.history()) == 1


def test_a_rule_that_is_busy_is_not_started_twice_and_says_so(capture_rig):
    ctx, scope, sig, folder = capture_rig
    ap.captures.add("slow", when="event", kinds=["pattern"], scope=scope, frames=2, folder=folder, holdoff=0.0)
    rule = ctx.captures.find("slow")
    ctx.captures._trigger(rule, int(ctx.live.clock.now()), "first")
    ctx.captures._trigger(rule, int(ctx.live.clock.now()), "second")
    assert pump_until(finished(ctx, 2))
    states = {h["cause"]: h for h in ctx.captures.history()}
    assert states["first"]["state"] == "done" and states["second"]["state"] == "skipped" and "still running" in states["second"]["error"]


def test_a_rule_never_connects_a_scope_by_itself_and_a_missing_scope_is_told(host, tmp_path):
    ctx = host.ctx
    scope = ap.add_device("scope", simulated=True, connect=False)
    ap.captures.add("cold", when="event", kinds=["marker"], folder=tmp_path / "c", holdoff=0.0)
    ctx.captures.fire_now(ctx.captures.find("cold").id)
    assert pump_until(finished(ctx))
    (h,) = ctx.captures.history()
    assert h["state"] == "error" and "is not connected" in h["error"] and not scope.connected and not (tmp_path / "c").exists()
    scope.remove()
    ap.captures.add("nothing", when="event", kinds=["marker"], folder=tmp_path / "c")
    ap.auto_connect(False)
    with pytest.raises(ap.DeviceError, match="no oscilloscope"):
        ap.captures.fire("nothing")
    assert ctx.captures.history()[-1]["state"] == "error" and "no oscilloscope" in ctx.captures.history()[-1]["error"]


def test_a_channel_that_is_gone_or_a_reading_from_before_the_rule_does_nothing(capture_rig):
    ctx, scope, sig, folder = capture_rig
    sig.set(0.9)                                                                   # (before the rule exists: not an event)
    ap.captures.add("late", channel=sig.channel, above=0.05, scope=scope, folder=folder)
    ctx.captures.poll()
    time.sleep(0.05)
    ctx.captures.poll()
    assert not ctx.captures.history()
    rule = ctx.captures.find("late")
    ctx.captures.set_rules([CaptureRule.from_dict({**rule.to_dict(), "channel": "nothing · I"})])        # (a channel that does not exist)
    ctx.captures.poll()
    assert not ctx.captures.history()


def test_switching_a_rule_off_and_on_makes_it_look_afresh(capture_rig):
    ctx, scope, sig, folder = capture_rig
    ap.captures.add("toggle", channel=sig.channel, above=0.05, scope=scope, folder=folder, holdoff=0.0)
    assert ap.captures.set_enabled("toggle", False) and not ctx.captures._watching
    sig.set(0.5)
    time.sleep(0.02)
    assert ap.captures.set_enabled("toggle", True) and ctx.captures._watching
    ctx.captures.poll()                                                            # (the reading that came while it was off is not an event)
    time.sleep(0.03)
    ctx.captures.poll()
    assert not ctx.captures.history()
    assert ap.captures.set_enabled("nothing", True) is False


# ===================================================================================================== scripting
def test_captures_are_added_replaced_listed_switched_reset_and_removed(capture_rig):
    ctx, scope, sig, folder = capture_rig
    a = ap.captures.add("a", channel="Script · level", below=0.001, hold=0.5, scope=scope.name, arm="single", frames=2, folder=folder, max_fires=3)
    assert a["below"] == 0.001 and a["above"] is None and a["hold_s"] == 0.5 and a["arm"] == "single" and a["max_fires"] == 3
    b = ap.captures.add("a", channel=sig, above=1.0, folder=folder)               # (the same name: replaced, same id)
    assert b["id"] == a["id"] and len(ap.captures.all()) == 1 and ap.captures.all()[0]["above"] == 1.0 and ap.captures.all()[0]["scope"] == ""
    ap.captures.add("e", when="event", event="E-\\d+", regex=True, kinds="marker")
    assert [r["name"] for r in ap.captures.all()] == ["a", "e"] and ap.captures.all()[1]["kinds"] == ["marker"]
    assert ap.captures.set_enabled(b, False) and not ap.captures.all()[0]["enabled"]
    assert ap.captures.remove("e") is True and ap.captures.remove("e") is False and ap.captures.remove(b) is True and ap.captures.all() == []
    ap.captures.add("x", when="event", kinds="marker")
    ap.captures.add("y", when="event", kinds="marker")
    ap.captures.clear()
    assert ap.captures.all() == []
    ap.captures.add("z", when="event", kinds="marker", max_fires=1, holdoff=0.0)
    ctx.captures._states[ctx.captures.find("z").id] = RuleState(fires=1)
    assert ap.captures.all()[0]["fires"] == 1
    ap.captures.reset("z")
    assert ap.captures.all()[0]["fires"] == 0
    with pytest.raises(ap.ScriptError, match="no capture rule 'q'"):
        ap.captures.reset("q")


def test_bad_captures_are_refused_with_the_reasons(capture_rig):
    ctx, scope, sig, folder = capture_rig
    cases = (
        (dict(name="n", channel=sig), "needs 'above' or 'below'"),
        (dict(name="n", channel=sig, above=1.0, below=2.0), "'below' (2) must be less than 'above' (1)"),
        (dict(name="n", channel=sig, above=1.0, arm="fire"), "'arm' is 'fire'"),
        (dict(name="n", channel=sig, above=1.0, frames=0), "'frames' must be between 1 and 50"),
        (dict(name="n", when="event", kinds=["nonsense"]), "unknown event kind"),
        (dict(name="n", when="event", event="(", regex=True), "not a valid regular expression"),
        (dict(name=" ", when="event"), "needs a name"),
    )
    for kw, text in cases:
        with pytest.raises(ap.ScriptError, match="cannot work.*" + re.escape(text)):
            ap.captures.add(**kw)
    with pytest.raises(ap.ScriptError, match="no channel 'nothing'"):
        ap.captures.add("n", channel="nothing", above=1.0)
    psu = ap.add_device("psu", simulated=True)
    with pytest.raises(ap.ScriptError, match="is not an oscilloscope"):
        ap.captures.add("n", channel=sig, above=1.0, scope=psu)
    assert ap.captures.all() == []


def test_fire_performs_a_rule_by_hand_and_wait_returns_what_a_rule_did(capture_rig, host):
    ctx, scope, sig, folder = capture_rig
    ap.captures.add("manual", when="event", kinds=["marker"], scope=scope, arm="force", frames=2, folder=folder)
    r = ap.captures.fire("manual", t=12.5, cause="because")
    assert r["state"] == "done" and r["cause"] == "because" and r["t"] == 12.5 and len(r["files"]) == 2 and r["frames"] == 2
    assert ap.events("marker")[0].t == 12.5 and ap.captures.history(1)[0]["n"] == r["n"] == ctx.captures.count()
    assert ap.captures.all()[0]["fires"] == 0                                      # (by hand: the counters are not touched)
    with pytest.raises(ap.ScriptError, match="there is no capture rule 'nothing'; the rules are manual"):
        ap.captures.fire("nothing")
    with pytest.raises(TimeoutError, match="a capture of 'manual'"):
        ap.captures.wait("manual", timeout=0.2)
    waiter = runtime.ScriptRun(host, "import ampersift as ap\ngot = ap.captures.wait('manual', timeout=15)\nprint(got['state'], got['n'], got['cause'])\n",
                               "<waiter>").start()
    time.sleep(0.3)                                                                # (it is waiting now: the capture that finished before does not count)
    ctx.captures.fire_now(ctx.captures.find("manual").id)
    assert pump_until(lambda: not waiter.alive) and waiter.stdout_text.strip() == f"done {r['n'] + 1} fired by hand", waiter.stderr_text
    assert ap.captures.history(1)[0]["n"] == r["n"] + 1 and len(ap.captures.history(50)) == 2
    with pytest.raises(ap.ScriptError, match="no capture rule"):
        ap.captures.wait("nothing")


def test_a_single_trigger_waits_for_the_scopes_own_trigger_and_the_scope_is_left_running_as_it_was(capture_rig):
    ctx, scope, sig, folder = capture_rig
    scope.run()
    ap.captures.add("single", when="event", kinds=["marker"], scope=scope, arm="single", folder=folder)
    r = ap.captures.fire("single")
    assert r["state"] == "done" and len(r["files"]) == 1 and scope.status()["run"] == "run"


def test_the_rules_are_saved_with_the_settings_and_load_again(capture_rig):
    ctx, scope, sig, folder = capture_rig
    ap.captures.add("kept", channel=sig, above=0.05, hold=0.1, scope=scope, frames=2, folder=folder, holdoff=1.5, max_fires=4, marker=False)
    ap.captures.add("also", when="event", event="x", kinds=["marker", "pattern"], enabled=False)
    again = Settings(ctx.settings.path)
    again.load()
    got = again.get_capture_rules()
    assert [r.name for r in got] == ["kept", "also"] and got == ctx.captures.rules
    assert got[0].frames == 2 and got[0].holdoff_s == 1.5 and got[0].marker is False and got[1].kinds == ["marker", "pattern"] and not got[1].enabled
    again.data["capture_rules"] = [{"name": "ok", "when": "event"}, {"nonsense": 1}, 5]
    assert [r.name for r in again.get_capture_rules()] == ["ok"]
    again.data["capture_rules"] = "garbled"
    again.save()
    third = Settings(ctx.settings.path)
    third.load()
    assert third.get_capture_rules() == []                                         # (a hand-edited file of the wrong shape: the default)


def test_the_control_api_serves_the_captures_and_a_read_only_connection_may_only_look():
    from app.control import rpc
    known = rpc.facade_methods()
    assert {"add", "remove", "clear", "set_enabled", "reset", "fire", "all", "history", "wait"} <= set(known["namespaces"]["captures"])
    assert {"captures.all", "captures.history", "captures.wait"} <= rpc.READ_FUNCTIONS and "captures.add" not in rpc.READ_FUNCTIONS
    assert "captures.fire" not in rpc.READ_FUNCTIONS


# ===================================================================================================== the dialog
@pytest.fixture
def silent(monkeypatch):
    shown = []
    for name in ("warning", "information"):
        monkeypatch.setattr(QtWidgets.QMessageBox, name, staticmethod(lambda parent, title, text, *a, **k: shown.append(text)))
    return shown


def test_the_rule_dialog_reads_and_writes_every_field_and_refuses_a_rule_that_cannot_work(capture_rig, silent):
    ctx, scope, sig, folder = capture_rig
    start = CaptureRule("Capture", id="abc123")
    dlg = CaptureRuleDialog(None, ctx, start)
    assert dlg.channel.findText("Script · level") >= 0 and dlg.when.currentData() == "channel" and dlg.channel_box.isVisibleTo(dlg)
    dlg.name.setText("  spike  ")
    dlg.channel.setCurrentText("Script · level")
    dlg.above.setText("0.05")
    dlg.hold.setText("0.25")
    dlg.scope.setCurrentIndex(dlg.scope.findData(scope.id))
    dlg.arm.setCurrentIndex(dlg.arm.findData("force"))
    dlg.frames.setValue(4)
    dlg.folder.setText(str(folder))
    dlg.marker.setChecked(False)
    dlg.holdoff.setValue(2.5)
    dlg.max_fires.setValue(7)
    r = dlg.result_rule()
    assert (r.name, r.when, r.channel, r.above, r.below, r.hold_s, r.scope, r.arm, r.frames, r.marker, r.holdoff_s, r.max_fires, r.id) == (
        "spike", "channel", sig.key, 0.05, None, 0.25, scope.id, "force", 4, False, 2.5, 7, "abc123")
    dlg.when.setCurrentIndex(1)
    assert dlg.event_box.isVisibleTo(dlg) and not dlg.channel_box.isVisibleTo(dlg)
    dlg.event.setText("boot")
    dlg.regex.setChecked(True)
    dlg.kinds["pattern"].setChecked(False)
    dlg.kinds["marker"].setChecked(True)
    r = dlg.result_rule()
    assert (r.when, r.event, r.regex, r.kinds) == ("event", "boot", True, ["marker"])
    dlg.above.setText("a lot")
    with pytest.raises(ValueError, match="Above: 'a lot' is not a number"):
        dlg.result_rule()
    dlg._ok()
    assert silent and "not a number" in silent[-1] and dlg.result() == 0
    dlg.above.setText("")
    dlg.kinds["marker"].setChecked(False)
    dlg._ok()
    assert "at least one kind" in silent[-1] and dlg.result() == 0
    dlg.kinds["marker"].setChecked(True)
    dlg._ok()
    assert dlg.result() == 1


def test_the_rules_dialog_adds_edits_switches_and_removes_rules_and_shows_what_they_captured(capture_rig, silent, monkeypatch):
    ctx, scope, sig, folder = capture_rig
    dlg = CaptureRulesDialog(None, ctx)
    assert dlg.table.rowCount() == 0 and dlg.history.rowCount() == 0

    monkeypatch.setattr(CaptureRuleDialog, "exec", lambda self: QtWidgets.QDialog.DialogCode.Accepted)           # (the rule dialog is tried above)
    monkeypatch.setattr(CaptureRuleDialog, "result_rule",
                        lambda self: CaptureRule("spike", channel=sig.key, above=0.05, scope=scope.id, folder=str(folder), holdoff_s=0.0))
    dlg.buttons["Add…"].click()
    assert dlg.table.rowCount() == 1 and dlg.table.item(0, 1).text() == "spike" and dlg.table.item(0, 2).text() == "Script · level > 0.05"
    assert dlg.table.item(0, 3).text() == scope.name and dlg.table.item(0, 4).text() == "0" and ap.captures.all()[0]["name"] == "spike"
    assert dlg.table.item(0, 0).checkState() == Qt.CheckState.Checked
    dlg.table.item(0, 0).setCheckState(Qt.CheckState.Unchecked)
    assert ap.captures.all()[0]["enabled"] is False
    dlg.table.item(0, 0).setCheckState(Qt.CheckState.Checked)
    assert ap.captures.all()[0]["enabled"] is True
    dlg.table.selectRow(0)
    dlg.buttons["Capture now"].click()
    assert pump_until(finished(ctx))
    assert pump_until(lambda: dlg.history.rowCount() == 1 and dlg.history.item(0, 3).text() == "done")
    assert dlg.history.item(0, 1).text() == "spike" and dlg.history.item(0, 2).text() == "fired by hand"
    assert dlg.history.item(0, 4).text().endswith(".csv") and Path(dlg.history.item(0, 4).text()).exists()
    old = ap.captures.all()[0]
    monkeypatch.setattr(CaptureRuleDialog, "result_rule", lambda self: CaptureRule("renamed", channel=sig.key, above=0.5, id=self._rule.id))
    dlg.buttons["Edit…"].click()
    assert dlg.table.rowCount() == 1 and dlg.table.item(0, 1).text() == "renamed" and ap.captures.all()[0]["id"] == old["id"]
    ctx.captures.set_rules([CaptureRule("broken", channel="")])
    assert dlg.table.item(0, 1).toolTip().startswith("This rule cannot work:") and dlg.table.item(0, 3).text() == "first one"
    dlg.table.selectRow(0)
    dlg.buttons["Remove"].click()
    assert dlg.table.rowCount() == 0 and ap.captures.all() == []
    dlg.buttons["Reset counters"].click()
    dlg.accept()
    ctx.captures.set_rules([])                                                     # (the closed dialog no longer listens)


def test_tools_capture_on_event_opens_the_dialog(app, tmp_path, monkeypatch):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    opened = []
    monkeypatch.setattr(CaptureRulesDialog, "exec", lambda self: opened.append(self.windowTitle()) or 0)
    win = MainWindow(ctx, restore_workspace=False)
    try:
        tools = next(a.menu() for a in win.menubar.actions() if a.text().replace("&", "") == "Tools")
        assert win.a_capture in tools.actions() and win.a_capture.text() == "Capture on event…"
        win.a_capture.trigger()
        assert opened == ["Capture on event"]
    finally:
        win.close()
        ctx.shutdown()
