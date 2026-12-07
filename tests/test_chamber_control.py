"""Device Control page and Instrument Chart of the climate chamber (Vötsch VT 4002). Simulated chamber only - nothing here
touches hardware, and the simulated thermal model says nothing about a real chamber."""
import json
import time

import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtCore, QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.devices.specs import KIND_CHAMBER, SourceSpec  # noqa: E402
from app.ui.panels import devicectl as dc  # noqa: E402
from app.ui.workspace import PanelDock, create_panel  # noqa: E402

Yes = QtWidgets.QMessageBox.StandardButton.Yes
No = QtWidgets.QMessageBox.StandardButton.No


@pytest.fixture(scope="module")
def app():
    return get_app()


def chamber_spec(name="Chamber", **kw):
    spec = SourceSpec.new(KIND_CHAMBER, name, simulated=True, poll_s=0.05, **kw)
    spec.sim = {"time_scale": 300.0}
    return spec


def wait(app, cond, panel=None, seconds=8.0):
    end = time.time() + seconds
    while time.time() < end:
        if panel is not None:
            panel.refresh()
        app.processEvents()
        if cond():
            return True
        time.sleep(0.03)
    return False


def connect(app, ctx, sid, panel=None):
    ctx.manager.connect(sid)
    assert wait(app, lambda: ctx.manager.snapshot()[sid].state.value == "running" and ctx.manager.instrument_state(sid).get("actual")
                is not None, panel)


@pytest.fixture
def rig(app, tmp_path):
    """A context with one simulated chamber (not connected yet) and a Device Control card on it."""
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    ctx.set_live_window(20.0)
    sid = ctx.manager.add(chamber_spec()).id
    ctx.sources_changed.emit()
    p = create_panel(ctx, "devicectl")
    p.resize(420, 340)
    p.show()
    pump(app, 0.3, [p])
    p.rig_id = sid
    yield ctx, p, sid
    p.cleanup()
    p.deleteLater()
    ctx.shutdown()


def ask_log(monkeypatch, answer=Yes):
    calls = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "question",
                        staticmethod(lambda parent, title, text, *a, **k: calls.append((title, text)) or answer))
    return calls


# ------------------------------------------------------------------------------------------------------ control page
def test_the_chamber_page_is_built_and_disabled_until_connected(app, rig):
    ctx, p, sid = rig
    assert p.stack.currentIndex() == 6 and p.title == "Chamber - Control" and p.port_lbl.text() == "simulated"
    assert p.c_spin.minimum() == -40.0 and p.c_spin.maximum() == 180.0 and p.c_spin.decimals() == 1
    assert p.c_spin.singleStep() == 0.1 and p.c_spin.suffix() == " °C"
    assert not any(w.isEnabled() for w in (p.c_spin, p.c_set, p.c_start, p.c_stop, p.c_quit))
    for w in (p.c_spin, p.c_set, p.c_start, p.c_stop):
        assert "Start the instrument" in w.toolTip(), w
    assert p.c_readout.text() == "--" and not p.c_quit.isVisible() and not p.c_err.isVisible()
    connect(app, ctx, sid, p)
    assert wait(app, lambda: p.c_spin.isEnabled() and p.c_stop.isEnabled() and p.c_readout.text() != "--", p)
    assert "Start the instrument" not in p.c_spin.toolTip() and "-40 to 180 °C" in p.c_spin.toolTip()
    assert p.c_readout.text() == "22.0 °C" and p.c_state.text() == "stopped" and p.c_set_lbl.text() == "setpoint 25.0 °C"
    assert p.c_spin.value() == 25.0 and p.c_status.text() == "Range -40 to 180 °C"
    assert ctx.manager.instrument_state(sid)["running"] is False                  # connecting changed nothing


def test_the_setpoint_boxes_limits_follow_the_chambers_settings(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    sid = ctx.manager.add(chamber_spec("Narrow", min_c=-10.0, max_c=60.0)).id
    ctx.sources_changed.emit()
    p = create_panel(ctx, "devicectl")
    p.show()
    pump(app, 0.2, [p])
    assert (p.c_spin.minimum(), p.c_spin.maximum()) == (-10.0, 60.0)
    p.cleanup()
    ctx.shutdown()
    assert sid


def test_set_sends_the_setpoint_and_does_not_start_the_chamber(app, rig):
    ctx, p, sid = rig
    connect(app, ctx, sid, p)
    assert wait(app, lambda: p.c_spin.isEnabled(), p)
    p.c_spin.setValue(41.3)
    pump(app, 0.6, [p])
    assert ctx.manager.instrument_state(sid)["setpoint"] == 25.0                  # typing alone sends nothing
    assert p.c_spin.value() == 41.3                                               # ... and the box keeps the user's edit
    p.c_set.click()
    assert wait(app, lambda: ctx.manager.instrument_state(sid)["setpoint"] == 41.3, p)
    assert wait(app, lambda: p.c_set_lbl.text() == "setpoint 41.3 °C", p)
    assert ctx.manager.instrument_state(sid)["running"] is False
    p.c_spin.setValue(-12.5)
    p.c_spin.lineEdit().returnPressed.emit()                                       # Enter sends as well
    assert wait(app, lambda: ctx.manager.instrument_state(sid)["setpoint"] == -12.5, p)
    assert ctx.manager.instrument_state(sid)["running"] is False and p.c_state.text() == "stopped"
    labels = [e.label for e in ctx.live.events.all() if e.source_id == sid]
    assert labels == ["Setpoint 41.3 °C", "Setpoint -12.5 °C"]


def test_the_box_follows_the_chamber_unless_the_user_is_editing(app, rig):
    ctx, p, sid = rig
    connect(app, ctx, sid, p)
    assert wait(app, lambda: p.c_spin.isEnabled(), p)
    ctx.manager.set_chamber_setpoint(sid, 55.5)                                    # changed elsewhere (a program, the controller)
    assert wait(app, lambda: p.c_spin.value() == 55.5, p, seconds=10), p.c_spin.value()
    p.c_spin.setValue(70.0)                                                        # a pending edit is not overwritten
    ctx.manager.set_chamber_setpoint(sid, 30.0)
    pump(app, 1.5, [p])
    assert p.c_spin.value() == 70.0
    assert ctx.manager.instrument_state(sid)["setpoint"] == 30.0


def test_start_confirms_once_per_device_then_starts_and_stop_does_not_ask(app, rig, monkeypatch):
    ctx, p, sid = rig
    dc._OUTPUT_CONFIRMED.discard(sid)
    connect(app, ctx, sid, p)
    assert wait(app, lambda: p.c_start.isEnabled(), p)
    ctx.manager.set_chamber_setpoint(sid, 60.0)
    assert wait(app, lambda: p.c_set_lbl.text() == "setpoint 60.0 °C", p)
    calls = ask_log(monkeypatch, No)
    p.c_start.click()
    assert len(calls) == 1 and ctx.manager.instrument_state(sid)["running"] is False        # declined: nothing started
    assert "Start the climate chamber Chamber? It will heat or cool to 60.0 °C." in calls[0][1]
    assert "Check the specimen and the chamber's own protection settings." in calls[0][1]
    assert sid not in dc._OUTPUT_CONFIRMED
    calls = ask_log(monkeypatch, Yes)
    p.c_start.click()
    assert len(calls) == 1
    assert wait(app, lambda: ctx.manager.instrument_state(sid)["running"] is True and p.c_state.text() == "running", p)
    assert not p.c_start.isEnabled() and p.c_stop.isEnabled()                       # the running chamber offers Stop
    assert wait(app, lambda: ctx.manager.instrument_state(sid)["actual"] > 23.0, p)  # the simulated chamber heads for 60 °C
    p.c_stop.click()
    assert len(calls) == 1                                                           # Stop never asks
    assert wait(app, lambda: ctx.manager.instrument_state(sid)["running"] is False and p.c_state.text() == "stopped", p)
    assert wait(app, lambda: p.c_start.isEnabled(), p)
    p.c_start.click()
    assert len(calls) == 1                                                           # the second Start of the session does not ask
    assert wait(app, lambda: ctx.manager.instrument_state(sid)["running"] is True, p)
    p.c_stop.click()
    assert wait(app, lambda: ctx.manager.instrument_state(sid)["running"] is False, p)
    labels = [e.label for e in ctx.live.events.all() if e.source_id == sid and e.label != "Setpoint 60.0 °C"]
    assert labels == ["Chamber started", "Chamber stopped", "Chamber started", "Chamber stopped"]


def test_an_alarm_shows_the_error_text_and_quit_error_asks_first(app, rig, monkeypatch):
    ctx, p, sid = rig
    connect(app, ctx, sid, p)
    assert wait(app, lambda: p.c_spin.isEnabled(), p)
    assert not p.c_quit.isVisible()
    link = ctx.manager.workers[sid].transport.link
    link.inject_error(3, "high pressure (pre-)compressor")
    assert wait(app, lambda: p.c_quit.isVisible() and p.c_state.text() == "ALARM", p)
    assert p.c_err.isVisible() and "compressor" in p.c_err.text() and p.c_quit.isEnabled()
    calls = ask_log(monkeypatch, No)
    p.c_quit.click()
    pump(app, 0.4, [p])
    assert len(calls) == 1 and "compressor" in calls[0][1] and link.error is not None and p.c_quit.isVisible()
    calls = ask_log(monkeypatch, Yes)
    p.c_quit.click()
    assert wait(app, lambda: not p.c_quit.isVisible() and p.c_state.text() == "stopped", p)
    assert len(calls) == 1 and link.error is None and not p.c_err.isVisible()


def test_refused_commands_show_message_and_hint_in_the_card(app, rig, monkeypatch):
    ctx, p, sid = rig
    connect(app, ctx, sid, p)
    assert wait(app, lambda: p.c_spin.isEnabled(), p)
    boxes = []
    for name in ("warning", "critical", "information"):
        monkeypatch.setattr(QtWidgets.QMessageBox, name, staticmethod(lambda *a, **k: boxes.append(a) or Yes))
    ask_log(monkeypatch, Yes)
    dc._OUTPUT_CONFIRMED.add(sid)
    ctx.manager.disconnect(sid)                                                    # the command reaches a chamber that is not connected
    p._connected = True
    p.c_spin.setValue(33.0)
    p._set_chamber_setpoint()
    assert wait(app, lambda: "not connected" in p.c_status.text(), p), p.c_status.text()
    assert "Connect the instrument first" in p.c_status.text() and p.c_status.toolTip() == p.c_status.text() and not boxes
    assert not p._c_busy                                                            # the buttons are usable again after a refusal
    p._message = ("", 0.0)
    p._connected = True
    p._start_chamber()
    assert wait(app, lambda: "not connected" in p.c_status.text(), p)
    assert not boxes


def test_the_page_fits_a_small_card_and_the_info_tab_lists_the_device(app, rig):
    ctx, p, sid = rig
    connect(app, ctx, sid, p)
    dock = PanelDock(p)
    dock.resize(420, 340)
    dock.show()
    ctx.manager.workers[sid].transport.link.inject_error(1, "temp.limit.test space / fan")
    assert wait(app, lambda: p.c_quit.isVisible(), p)                              # the tallest state: alarm row shown
    pump(app, 0.5, [p])
    bar = p.findChildren(QtWidgets.QScrollArea)[0].verticalScrollBar()
    assert not bar.isVisible(), bar.maximum()
    for w in p.stack.currentWidget().findChildren(QtWidgets.QWidget):
        if w.isVisible() and isinstance(w, (QtWidgets.QPushButton, QtWidgets.QDoubleSpinBox)):
            assert w.height() >= w.minimumSizeHint().height() - 1, w
    for _ in range(60):
        p.refresh()
        time.sleep(0.02)
        app.processEvents()
    text = p.info.toPlainText()
    assert "climate chamber (simulated)" in text and "readings/s" in text, text
    assert "device" in text and "address" in text and "layout" in text and "warning" in text and "temp.limit" in text, text
    dock.close()


def test_start_stop_connection_and_config_work_for_the_chamber(app, rig, monkeypatch):
    ctx, p, sid = rig
    seen = []
    ctx.status_message.connect(seen.append)

    def boom(parent, spec):
        raise RuntimeError("no dialog for this kind")
    monkeypatch.setattr(dc, "edit_source_dialog", boom)
    p.b_cfg.click()                                                                # guarded: must not raise or abort
    assert seen and "Cannot edit Chamber" in seen[-1]
    p.b_start.click()                                                              # the card's Start connects ...
    assert wait(app, lambda: p.c_spin.isEnabled() and ctx.manager.snapshot()[sid].state.value == "running", p)
    assert ctx.manager.instrument_state(sid)["running"] is False                   # ... and starts nothing
    p.b_stop.click()
    assert wait(app, lambda: not ctx.manager.is_active(sid))
    assert wait(app, lambda: not p.c_spin.isEnabled() and not p.c_stop.isEnabled(), p)
    assert wait(app, lambda: p.b_start.isEnabled() and not p.b_stop.isEnabled(), p)
    edited = SourceSpec.from_dict(ctx.manager.specs[sid].to_dict())
    edited.params = dict(edited.params, min_c=0.0, max_c=100.0)
    monkeypatch.setattr(dc, "edit_source_dialog", lambda parent, spec: edited)
    p.b_cfg.click()
    assert (p.c_spin.minimum(), p.c_spin.maximum()) == (0.0, 100.0)
    assert ctx.manager.specs[sid].chamber().limits() == (0.0, 100.0)


# ------------------------------------------------------------------------------------------------------------ chart
def chart_for(ctx, sid, size=(700, 360)):
    p = create_panel(ctx, "series", {"sync_group": "A"})
    p.set_device(("live", sid))
    w = QtWidgets.QWidget()
    lay = QtWidgets.QVBoxLayout(w)
    lay.addWidget(p)
    w.resize(*size)
    w.show()
    return w, p


def test_the_chart_draws_temperature_and_setpoint_in_one_plot(app, rig, tmp_path):
    ctx, ctl, sid = rig
    connect(app, ctx, sid, ctl)
    ctx.manager.set_chamber_setpoint(sid, 80.0)
    w, p = chart_for(ctx, sid)
    pump(app, 2.0, [p])
    assert p.enabled_channels() == ["T", "Tset"]                                   # both by default
    assert [(l.name, l.members) for l in p._lanes] == [("T", (0,))]
    lane = p._lanes[0]
    assert lane.unit == "°C" and lane.legend.isVisible()
    assert [lbl.text for _s, lbl in lane.legend.items] == ["T", "Tset"]
    assert lane.curve.opts["pen"].style() == QtCore.Qt.PenStyle.SolidLine           # T solid, Tset dashed
    assert lane.setpoint.opts["pen"].style() == QtCore.Qt.PenStyle.DashLine
    assert len(lane.curve.getData()[0]) > 2 and len(lane.setpoint.getData()[0]) > 2
    assert float(lane.setpoint.getData()[1][-1]) == 80.0
    txt = lane.text.toPlainText()
    assert "°C" in txt and "view · min" in txt and "mean" in txt and "max" in txt, txt
    big = txt.splitlines()[0].split()[-2:]
    assert len(big[0].split(".")[1]) == 1 and big[1] == "°C", big                   # one decimal
    # hovering marks the temperature reading and the readout follows the cursor
    t = float(lane.curve.getData()[0][-1]) - 0.3
    p._mouse_moved(lane.vb.mapViewToScene(QtCore.QPointF(t, 30)))
    assert "cursor" in lane.text.toPlainText() and len(lane.hit.getData()[0]) == 1
    p._mouse_left()
    # the channel menu: the setpoint off leaves T alone, T off leaves the setpoint in a plot of its own
    p.set_channel("Tset", False)
    pump(app, 0.4, [p])
    assert [(l.name, l.members) for l in p._lanes] == [("T", (0,))] and not p._lanes[0].legend.isVisible()
    assert len(p._lanes[0].setpoint.getData()[0]) == 0
    p.set_channel("Tset", True)
    p.set_channel("T", False)
    pump(app, 0.4, [p])
    assert [(l.name, l.members) for l in p._lanes] == [("Tset", (1,))]
    p.set_channel("T", True)
    pump(app, 0.4, [p])
    assert [(l.name, l.members) for l in p._lanes] == [("T", (0,))] and p._lanes[0].legend.isVisible()
    # config round trip and CSV export keep working
    cfg = json.loads(json.dumps(p.to_config()))
    assert cfg["device"] == ["live", sid] and cfg["channels"] == ["T", "Tset"]
    q = create_panel(ctx, "series", cfg)
    host = QtWidgets.QWidget()
    QtWidgets.QVBoxLayout(host).addWidget(q)
    host.resize(700, 360)
    host.show()
    pump(app, 0.8, [q])
    assert q.ref == ("live", sid) and q.enabled_channels() == ["T", "Tset"] and [l.name for l in q._lanes] == ["T"]
    out = tmp_path / "chamber.csv"
    task = p.export_csv(str(out))
    assert task is not None and wait(app, lambda: out.exists() and out.stat().st_size > 0)
    header = out.read_text(encoding="utf-8").splitlines()[0]
    assert "T" in header and "Tset" in header
    q.cleanup()
    host.close()
    w.close()
    p.cleanup()
