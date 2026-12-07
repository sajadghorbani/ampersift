"""Oscilloscope card: the waveform view, run / stop / single, settings that follow the scope, draggable markers, cursors, measurements,
math / FFT, averaging / persistence, roll mode, UART / I2C decoding, a recording, export, the configuration round trip and the
ready-made tab. Simulated scopes and synthetic frames only; nothing here touches hardware."""
import json
import time

import numpy as np
import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtCore, QtGui, QtTest, QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.devices.scope import ScopeFrame  # noqa: E402
from app.devices.specs import KIND_SCOPE, SourceSpec  # noqa: E402
from app.storage.recording import Recorder, open_recording  # noqa: E402
from app.ui.panels import scope_controls as sc  # noqa: E402
from app.ui.panels import scope_view as sv  # noqa: E402
from app.ui.panels.scope import OscilloscopePanel  # noqa: E402
from app.ui.workspace import PANEL_TYPES, PRESETS, TAB_NAMES, TAB_PRESETS, WorkspaceTab, WorkspaceTabs, create_panel  # noqa: E402

Qt = QtCore.Qt


@pytest.fixture(scope="module")
def app():
    return get_app()


def wait_for(pred, timeout=6.0, panel=None, app_=None):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        if app_ is not None:
            app_.processEvents()
        if panel is not None:
            panel.refresh()
        time.sleep(0.02)
    return False


class Bench:
    """A context with one simulated scope (and, optionally, a PPK2 and a UART source to check the device list)."""

    def __init__(self, tmp_path, connect=True, fps=40.0, ppk=0):
        self.ctx = make_ctx(tmp_path, n_ppk=ppk, n_uart=0, connect=False)
        spec = SourceSpec.new(KIND_SCOPE, "Bench scope", simulated=True, fps=fps)
        self.sid = self.ctx.manager.add(spec).id
        self.ctx.sources_changed.emit()
        self.store = self.ctx.live.scopes[self.sid]
        if connect:
            self.ctx.manager.connect(self.sid)
            assert wait_for(lambda: self.store.frame_count >= 3)

    def state(self):
        return self.ctx.manager.scope_state(self.sid)


@pytest.fixture
def bench(app, tmp_path):
    b = Bench(tmp_path)
    yield b
    b.ctx.shutdown()


def show(app, bench, size=(1000, 640), pin=True):
    p = create_panel(bench.ctx, "scope", config={"device": ["live", bench.sid], "pinned": pin} if pin else None)
    p.resize(*size)
    p.show()
    pump(app, 0.4, [p])
    return p


@pytest.fixture
def panel(app, bench):
    p = show(app, bench)
    yield p
    p.cleanup()


def settled(app, p, pred, timeout=5.0):
    return wait_for(lambda: (p.refresh(), pred())[1], timeout, app_=app)


# ================================================================================================= helpers for synthetic frames
def make_frame(chans, rate=1e6, trig=2500, **kw):
    return ScopeFrame(t_ns=int(1e9), sample_rate=rate, trigger_index=trig, channels={k: np.asarray(v, np.float32) for k, v in chans.items()},
                      clipped={k: False for k in chans}, triggered=True, seq=kw.pop("seq", 1), **kw)


def uart_wave(text, baud=9600, rate=1e6, n=5000, hi=3.3, lead=300):
    spb = rate / baud
    y = np.full(n, hi)
    pos = float(lead)
    for ch in text.encode():
        bits = [0] + [(ch >> i) & 1 for i in range(8)] + [1]
        for b in bits:
            y[int(pos):int(pos + spb)] = hi if b else 0.0
            pos += spb
    return y


def i2c_wave(data, q=3, n=5000, hi=3.3):
    scl, sda = [1] * 30, [1] * 30
    def put(c, d, k=q):
        scl.extend([c] * k)
        sda.extend([d] * k)
    put(1, 1)
    put(1, 0)                                   # START
    put(0, 0)
    for byte in data:
        for i in range(7, -1, -1):
            b = (byte >> i) & 1
            put(0, b)
            put(1, b)
            put(1, b)
            put(0, b)
        put(0, 0)                               # ACK
        put(1, 0)
        put(1, 0)
        put(0, 0)
    put(0, 0)
    put(1, 0)                                   # STOP: SDA rises while SCL is high
    put(1, 1)
    put(1, 1, 20)
    a = np.full(n, hi)
    b = np.full(n, hi)
    m = min(n, len(scl))
    a[:m] = np.array(scl[:m]) * hi
    b[:m] = np.array(sda[:m]) * hi
    return a, b


# ================================================================================================= formatting
def test_si_formatting_and_parsing():
    assert sv.fmt_si(0.0002, "s") == "200 µs" and sv.fmt_si(1000, "Hz") == "1.00 kHz" and sv.fmt_si(-2.1e-3, "V") == "-2.10 mV"
    assert sv.fmt_si(999.7, "V") == "1.00 kV" and sv.fmt_si(float("nan"), "V") == "—" and sv.fmt_si(0, "V") == "0 V"
    assert sv.parse_si("1.5 ms", "s") == pytest.approx(1.5e-3) and sv.parse_si("200u") == pytest.approx(2e-4)
    assert sv.parse_si("3,3 V", "V") == pytest.approx(3.3) and sv.parse_si("abc") is None and sv.parse_si("10 kHz", "Hz") == 1e4
    assert sv.axis_strings([-4e-4, 0.0, 2e-4], 2e-4, "s") == ["-400 µs", "0 µs", "200 µs"]
    assert sv.axis_strings([0.0, 0.5, 1.0], 0.5, "V") == ["0.0 V", "0.5 V", "1.0 V"]
    assert sc.next125(1.0, True) == 2.0 and sc.next125(2.0, True) == 5.0 and sc.next125(5.0, True) == 10.0
    assert sc.next125(1.0, False) == pytest.approx(0.5) and sc.next125(0.2, False) == pytest.approx(0.1)


def test_si_box_steps_through_1_2_5_and_parses_prefixes(app):
    b = sc.SiBox("s", 30e-9, 10.0)
    b.setValue(1e-3)
    b.stepBy(1)
    assert b.value() == pytest.approx(2e-3)
    b.stepBy(-2)
    assert b.value() == pytest.approx(5e-4)
    assert b.valueFromText("250 us") == pytest.approx(2.5e-4) and b.text() == "500 µs"


# ================================================================================================= registry and the live card
def test_registry_presets_and_tab(app, bench):
    assert PANEL_TYPES["scope"] == ("Oscilloscope", OscilloscopePanel) and "scope" in PRESETS and PRESETS["scope"].startswith("Oscilloscope")
    assert "scope" in TAB_PRESETS and TAB_NAMES["scope"] == "Oscilloscope"


def test_the_card_shows_the_live_waveform(app, bench, panel):
    assert settled(app, panel, lambda: "CH1" in panel._traces and "CH2" in panel._traces)
    assert panel.ref == ("live", bench.sid) and panel.title == "Bench scope - Oscilloscope"
    x, y = panel._traces["CH1"]
    assert len(x) == 5000 and abs(float(np.max(y)) - 3.3) < 0.5 and float(np.min(y)) < 0.5
    assert panel.view.curves["CH1"].isVisible() and panel.view.curves["CH2"].isVisible() and not panel.view.curves["MATH"].isVisible()
    assert panel.view.curves["CH1"].yData is not None and len(panel.view.curves["CH1"].yData) == 5000
    # the y mapping: 0 V of CH1 sits at offset * 10 divisions, volts per division = range / 10
    m = panel.view.maps["CH1"]
    assert m.offset_div == pytest.approx(3.0) and m.vdiv == pytest.approx(1.0)
    assert float(np.median(panel.view.curves["CH1"].yData[panel._traces["CH1"][1] < 0.2])) == pytest.approx(3.0, abs=0.3)
    assert panel.top.pill.text() == "TRIG'D" and "5000" in panel.top.mem_lbl.text()
    assert panel.top.rate_lbl.text() == "1.00 MSa/s" and panel.top.tb_combo.currentText() == "500 µs/div"
    assert (panel.view.x0, panel.view.x1) == pytest.approx((-2.5e-3, 2.5e-3))
    assert panel.view.axis_y._key is not None and panel.view.message.isVisible() is False


def test_the_listener_wakes_the_ui_thread_and_repaints_are_capped(app, tmp_path):
    b = Bench(tmp_path, fps=200.0)
    p = show(app, b)
    paints = []
    orig = p._paint
    p._paint = lambda: (paints.append(time.monotonic()), orig())[1]
    seq0 = b.store.frames_total
    end = time.time() + 1.5
    while time.time() < end:                              # only events (no refresh() calls): the listener drives the repaints
        app.processEvents()
        time.sleep(0.002)
    frames = b.store.frames_total - seq0
    assert frames > 60 and 10 <= len(paints) <= 1.5 * 31 + 3
    p.cleanup()
    b.ctx.shutdown()


def test_run_stop_single_force_and_the_status_pill(app, bench, panel):
    assert settled(app, panel, lambda: panel.top.pill.text() == "TRIG'D")
    panel.top.b_stop.click()
    assert settled(app, panel, lambda: bench.state()["run"] == "stop" and panel.top.pill.text() == "STOP")
    assert "d8445e" in panel.top.b_stop.styleSheet()
    n = bench.store.frames_total
    pump(app, 0.3, [panel])
    assert bench.store.frames_total == n
    panel.top.b_single.click()
    assert settled(app, panel, lambda: bench.store.frames_total == n + 1)
    assert bench.state()["run"] == "stop"
    panel.top.b_run.click()
    assert settled(app, panel, lambda: bench.state()["run"] == "run" and panel.top.pill.text() == "TRIG'D")
    assert "12b866" in panel.top.b_run.styleSheet()
    panel._toggle_run()                                    # the Space shortcut
    assert settled(app, panel, lambda: bench.state()["run"] == "stop")
    panel._toggle_run()
    assert settled(app, panel, lambda: bench.state()["run"] == "run")
    shortcuts = {s.key().toString() for s in panel.findChildren(QtGui.QShortcut)}
    assert {"Space", "S", "F", "A"} <= shortcuts
    labels = [e.label for e in bench.ctx.live.events.all()]
    assert "Stop" in labels and "Single" in labels and "Run" in labels


def test_a_stopped_scope_keeps_showing_its_last_frame(app, bench, panel):
    assert settled(app, panel, lambda: "CH1" in panel._traces)
    panel.top.b_stop.click()
    assert settled(app, panel, lambda: bench.state()["run"] == "stop")
    pump(app, 0.3, [panel])
    last = bench.store.latest()
    assert panel._frame.seq == last.seq and len(panel._traces["CH1"][1]) == 5000
    assert np.array_equal(panel.view.curves["CH1"].yData, panel.view.maps["CH1"].to_div(last.channels["CH1"]))


def test_force_and_autoset(app, bench, panel):
    assert settled(app, panel, lambda: "CH1" in panel._traces)
    panel.top.b_force.click()
    pump(app, 0.2, [panel])
    panel.top.b_auto.click()
    assert panel._busy
    assert settled(app, panel, lambda: not panel._busy, 8.0)
    st = bench.state()["settings"]
    assert st["trigger"]["source"] == "CH1" and st["channels"]["CH2"]["range_v"] == 5.0
    assert "Autoset" in [e.label for e in bench.ctx.live.events.all()]
    assert panel.settings.to_dict() == st


# ================================================================================================= settings follow the scope
def test_a_control_change_reaches_the_scope_and_the_controls_follow_it(app, bench, panel):
    a = panel.settings_panel.a
    a["tb"].setCurrentIndex(a["tb"].findData(1e-4))
    a["tb"].activated.emit(a["tb"].currentIndex())
    assert panel.settings.time_per_div == pytest.approx(1e-4)                 # the local copy moves at once
    assert settled(app, panel, lambda: bench.state()["settings"]["timebase_s"] == pytest.approx(1e-3))
    assert settled(app, panel, lambda: panel.top.rate_lbl.text() == "5.00 MSa/s" and panel.view.x1 == pytest.approx(0.5e-3))
    assert panel.top.tb_combo.currentText() == "100 µs/div" and a["rate"].currentText() == "5.00 MSa/s"
    # a change made elsewhere (the device control card, another card) shows up in the controls
    bench.ctx.manager.scope_command(bench.sid, "set_settings", {"channels": {"CH2": {"range_v": 20.0, "coupling": "AC"}}})
    ch2 = panel.settings_panel.ch["CH2"]
    assert settled(app, panel, lambda: ch2["coupling"].currentText() == "AC" and ch2["scale"].currentText() == "2.00 V/div")


def test_every_acquisition_setting_is_editable(app, bench, panel):
    sp = panel.settings_panel
    ch1, t, a = sp.ch["CH1"], sp.t, sp.a
    # coupling / probe / scale / offset / invert / label / enable
    ch1["coupling"].setCurrentIndex(ch1["coupling"].findData("AC"))
    ch1["coupling"].activated.emit(ch1["coupling"].currentIndex())
    ch1["probe"].setCurrentIndex(ch1["probe"].findData(1.0))
    ch1["probe"].activated.emit(ch1["probe"].currentIndex())
    ch1["offset"].setValue(1.5)
    ch1["invert"].setChecked(True)
    ch1["label"].setText("Vcc")
    ch1["label"].editingFinished.emit()
    sp.ch["CH2"]["on"].setChecked(False)
    # trigger
    t["sweep"]._btns["normal"].click()
    t["condition"].setCurrentIndex(1)
    t["condition"].activated.emit(1)
    t["level"].setValue(0.2)                                # (CH1 shows -0.65 ... 0.35 V at the 1x probe and a 1 V range)
    t["position"].setValue(30)
    t["holdoff"].setValue(1e-3)
    a["peak"].setChecked(True)
    a["roll"].setCurrentIndex(a["roll"].findData("off"))
    a["roll"].activated.emit(a["roll"].currentIndex())
    a["multi"].setCurrentIndex(a["multi"].findData("out_high"))
    a["multi"].activated.emit(a["multi"].currentIndex())
    panel._flush()
    assert settled(app, panel, lambda: not panel._pending_changes and not panel._inflight)
    st = bench.state()["settings"]
    c1 = st["channels"]["CH1"]
    assert c1["coupling"] == "AC" and c1["probe"] == 1.0 and c1["invert"] and c1["label"] == "Vcc" and c1["offset"] == pytest.approx(0.65)
    assert c1["range_v"] == pytest.approx(1.0)                                  # 10 V at the 10x probe tip = 1 V at the input; the input range stays
    assert not st["channels"]["CH2"]["enabled"] and st["trigger"]["sweep"] == "normal" and st["trigger"]["condition"] == "fall"
    assert st["trigger"]["level"] == pytest.approx(0.2) and st["trigger"]["position"] == pytest.approx(0.3)
    assert st["trigger"]["holdoff_s"] == pytest.approx(1e-3) and st["peak"] and st["roll"] == "off" and st["multi"] == "out_high"
    assert bench.ctx.manager.specs[bench.sid].params["settings"]["trigger"]["sweep"] == "normal"


def test_an_invalid_change_is_refused_with_a_notice(app, bench, panel):
    before = panel.settings.to_dict()
    panel._edit({"channels": {"CH1": {"enabled": False}, "CH2": {"enabled": False}}})
    assert panel.settings.to_dict() == before and "at least one channel" in panel.note.text() and panel.note.isVisible()
    assert not panel._pending_changes
    panel.settings_panel.ch["CH1"]["on"].setChecked(True)


def test_controls_are_left_alone_while_the_user_edits_them(app, bench, panel):
    cb = panel.settings_panel.ch["CH1"]["coupling"]
    panel.settings_panel._touch(cb)
    cb.setCurrentIndex(cb.findData("GND"))
    bench.ctx.manager.scope_command(bench.sid, "set_settings", {"channels": {"CH1": {"coupling": "AC"}}})
    pump(app, 0.5, [panel])
    assert cb.currentText() == "GND"
    panel.settings_panel._edit.clear()
    assert settled(app, panel, lambda: cb.currentText() == "AC")


def test_trigger_controls_follow_the_mode_and_source(app, bench, panel):
    sp = panel.settings_panel
    t = sp.t
    bench.ctx.manager.scope_command(bench.sid, "set_settings", {"trigger": {"mode": "pulse"}})
    assert settled(app, panel, lambda: t["mode"].currentData() == "pulse")
    assert not t["width"].isHidden() and not t["compare"].isHidden() and t["level_low"].isHidden()
    assert sp.t_cond_lbl.text() == "Polarity"
    bench.ctx.manager.scope_command(bench.sid, "set_settings", {"trigger": {"mode": "slope"}})
    assert settled(app, panel, lambda: t["mode"].currentData() == "slope")
    assert not t["level_low"].isHidden() and sp.t_level_lbl.text() == "High level"
    bench.ctx.manager.scope_command(bench.sid, "set_settings", {"trigger": {"source": "EXT", "mode": "edge"}})
    assert settled(app, panel, lambda: t["source"].currentData() == "EXT")
    assert t["level"].isHidden() and t["width"].isHidden() and not t["mode"].isEnabled()
    assert not panel.view.level_handle.isVisible()                        # EXT has no level marker


# ================================================================================================= markers, wheel, keyboard
def handle_pos(panel, h):
    """The viewport position of a marker handle."""
    h.place()
    scene = h.mapToScene(QtCore.QPointF(0, 0))
    return panel.view.plot.mapFromScene(scene)


def drag(panel, h, dx, dy):
    vp = panel.view.plot.viewport()
    p0 = handle_pos(panel, h)
    QtTest.QTest.mousePress(vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, p0 + QtCore.QPoint(-6 if h.edge == "left" else 6, 0))
    steps = 6
    for i in range(1, steps + 1):
        QtTest.QTest.mouseMove(vp, p0 + QtCore.QPoint(int(-6 + dx * i / steps) if h.edge == "left" else int(6 + dx * i / steps),
                                                      int(dy * i / steps)))
        QtWidgets.QApplication.processEvents()
    QtTest.QTest.mouseRelease(vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                              p0 + QtCore.QPoint(int(-6 + dx) if h.edge == "left" else int(6 + dx), int(dy)))
    QtWidgets.QApplication.processEvents()


def test_dragging_the_channel_marker_moves_the_offset(app, bench, panel):
    assert settled(app, panel, lambda: "CH1" in panel._traces)
    h = panel.view.handles["CH1"]
    before = h.value
    drag(panel, h, 0, 40)                                   # 40 px down
    assert h.value < before - 0.3
    assert panel.settings.channels["CH1"].offset == pytest.approx(h.value / 10.0, abs=1e-6)
    assert settled(app, panel, lambda: bench.state()["settings"]["channels"]["CH1"]["offset"] == pytest.approx(h.value / 10.0, abs=1e-6))
    assert panel.settings_panel.ch["CH1"]["offset"].value() == pytest.approx((h.value / 10.0 - 0.5) * 10, abs=0.02)
    assert panel.disp["selected"] == "CH1"


def test_dragging_the_trigger_markers(app, bench, panel):
    assert settled(app, panel, lambda: "CH1" in panel._traces)
    h = panel.view.level_handle
    before_level = h.value
    drag(panel, h, 0, 30)
    assert h.value < before_level - 0.3
    m = panel.view.maps["CH1"]
    assert settled(app, panel, lambda: bench.state()["settings"]["trigger"]["level"] == pytest.approx(m.to_volts(h.value), abs=0.06))
    pos = panel.view.pos_handle
    before = pos.value
    drag(panel, pos, 60, 0)
    assert pos.value > before + 0.2e-3
    want = (pos.value - panel.view.x0) / (panel.view.x1 - panel.view.x0)
    assert settled(app, panel, lambda: bench.state()["settings"]["trigger"]["position"] == pytest.approx(want, abs=0.02))


def test_the_top_bar_steps_the_timebase_and_labels_its_controls(app, bench, panel):
    assert settled(app, panel, lambda: "CH1" in panel._traces)
    top = panel.top
    assert type(top.tb_combo).__name__ == "ChevronCombo"                     # a drop-down arrow is drawn
    assert panel.settings.time_per_div == pytest.approx(5e-4)
    top.tb_up.click()                                                        # longer time per division: one step of the 1-2-5 series
    assert settled(app, panel, lambda: panel.settings.time_per_div == pytest.approx(1e-3))
    top.tb_down.click()
    top.tb_down.click()
    assert settled(app, panel, lambda: panel.settings.time_per_div == pytest.approx(2e-4))
    assert not isinstance(top.rate_lbl, QtWidgets.QAbstractButton) and top.rate_lbl.text() and top.mem_lbl.text()   # plain readouts
    assert top.b_settings.text().strip() == "Settings" and top.b_settings.isChecked()
    top.b_settings.click()
    assert not panel.settings_frame.isVisible()
    top.b_settings.click()
    assert panel.settings_frame.isVisible()


def test_the_top_bar_controls_share_one_centre_line(app, bench):
    p = show(app, bench, size=(1200, 700))
    pump(app, 0.5, [p])
    t = p.top
    parts = {"run": t.b_run, "stop": t.b_stop, "single": t.b_single, "force": t.b_force, "autoset": t.b_auto, "step down": t.tb_down,
             "timebase": t.tb_combo, "step up": t.tb_up, "sample rate": t.rate_lbl, "memory": t.mem_lbl, "pill": t.pill, "fps": t.fps,
             "settings": t.b_settings}
    centres = {name: w.mapTo(t, w.rect().center()).y() for name, w in parts.items() if w.isVisible()}
    assert len(centres) == len(parts), centres
    assert max(centres.values()) - min(centres.values()) <= 1, centres        # buttons, drop-down, readouts, status and Settings line up
    p.resize(900, 600)
    pump(app, 0.3, [p])
    narrow = {name: w.mapTo(t, w.rect().center()).y() for name, w in parts.items() if w.isVisible()}
    assert max(narrow.values()) - min(narrow.values()) <= 1, narrow
    p.cleanup()


def test_the_wheel_steps_the_timebase_and_ctrl_the_scale(app, bench, panel):
    assert settled(app, panel, lambda: "CH1" in panel._traces)
    vp = panel.view.plot.viewport()
    pos = QtCore.QPointF(vp.width() / 2, vp.height() / 2)

    def wheel(delta, mods=Qt.KeyboardModifier.NoModifier):
        ev = QtGui.QWheelEvent(pos, vp.mapToGlobal(pos), QtCore.QPoint(0, 0), QtCore.QPoint(0, delta), Qt.MouseButton.NoButton, mods,
                               Qt.ScrollPhase.NoScrollPhase, False)
        QtWidgets.QApplication.sendEvent(vp, ev)
        QtWidgets.QApplication.processEvents()

    assert panel.settings.time_per_div == pytest.approx(5e-4)
    wheel(120)                                               # up = faster timebase (one step in the 1-2-5 series)
    assert panel.settings.time_per_div == pytest.approx(2e-4)
    wheel(-240)
    assert panel.settings.time_per_div == pytest.approx(1e-3)
    ch = panel.settings.channels["CH1"].range_v
    wheel(-120, Qt.KeyboardModifier.ControlModifier)         # ctrl + wheel down = larger volts / division on the selected channel
    assert panel.settings.channels["CH1"].range_v == pytest.approx(ch * 2)
    assert settled(app, panel, lambda: bench.state()["settings"]["timebase_s"] == pytest.approx(1e-2))


def test_keyboard_moves_the_active_cursor_or_marker(app, bench, panel):
    panel.disp["cursors_x"] = panel.disp["cursors_y"] = True
    panel._display_rewrite()
    v = panel.view
    v.active = "x1"
    x = v.cursor_value("x1")
    ev = QtGui.QKeyEvent(QtCore.QEvent.Type.KeyPress, Qt.Key.Key_Right, Qt.KeyboardModifier.NoModifier)
    v.keyPressEvent(ev)
    step = (v.x1 - v.x0) / 10 / 50
    assert v.cursor_value("x1") == pytest.approx(x + step)
    v.keyPressEvent(QtGui.QKeyEvent(QtCore.QEvent.Type.KeyPress, Qt.Key.Key_Left, Qt.KeyboardModifier.ShiftModifier))
    assert v.cursor_value("x1") == pytest.approx(x + step - 10 * step)
    v.active = "y2"
    y = v.cursor_value("y2")
    v.keyPressEvent(QtGui.QKeyEvent(QtCore.QEvent.Type.KeyPress, Qt.Key.Key_Up, Qt.KeyboardModifier.NoModifier))
    assert v.cursor_value("y2") == pytest.approx(y + 0.02)
    v.active = "level"
    lvl = panel.settings.trigger.level
    v.keyPressEvent(QtGui.QKeyEvent(QtCore.QEvent.Type.KeyPress, Qt.Key.Key_Up, Qt.KeyboardModifier.ShiftModifier))
    assert panel.settings.trigger.level == pytest.approx(lvl + 0.2, abs=0.02)
    v.active = "position"
    pos = panel.settings.trigger.position
    v.keyPressEvent(QtGui.QKeyEvent(QtCore.QEvent.Type.KeyPress, Qt.Key.Key_Right, Qt.KeyboardModifier.NoModifier))
    assert panel.settings.trigger.position == pytest.approx(pos + 0.002, abs=1e-4)
    v.active = "offset:CH2"
    off = panel.settings.channels["CH2"].offset
    v.keyPressEvent(QtGui.QKeyEvent(QtCore.QEvent.Type.KeyPress, Qt.Key.Key_Down, Qt.KeyboardModifier.NoModifier))
    assert panel.settings.channels["CH2"].offset == pytest.approx(off - 0.002, abs=1e-4)
    v.active = ""
    assert not v.nudge(1, 0)


# ================================================================================================= cursors and measurements
def test_cursor_readouts_and_the_typed_values(app, bench, panel):
    assert settled(app, panel, lambda: "CH1" in panel._traces)
    panel.bottom.setCurrentIndex(1)
    cp = panel.bottom.cursors
    cp.x_on.setChecked(True)
    cp.y_on.setChecked(True)
    pump(app, 0.3, [panel])
    assert panel.view.cursor_lines["x1"].isVisible() and panel.view.cursor_lines["y2"].isVisible()
    cp.x1.setValue(-1e-3)
    cp.x2.setValue(1e-3)
    pump(app, 0.4, [panel])
    assert panel.view.cursor_value("x1") == pytest.approx(-1e-3) and panel.view.cursor_value("x2") == pytest.approx(1e-3)
    assert cp.dx.text() == "2.00 ms" and cp.inv_dx.text() == "500 Hz"
    cp.y1.setValue(0.5)
    cp.y2.setValue(3.5)
    pump(app, 0.4, [panel])
    m = panel.view.maps["CH1"]
    assert panel.view.cursor_value("y1") == pytest.approx(m.offset_div + 0.5, abs=1e-6) and cp.dy.text() == "3.00 V"
    assert cp.table.rowCount() == 2 and cp.table.item(0, 0).text() == "CH1"
    panel.view.set_cursor("x1", 0.5e-3, silent=False)                      # dragging a cursor updates the readout
    assert cp.x1.value() == pytest.approx(0.5e-3)


def test_measurements_table_and_the_parameter_choice(app, bench, panel):
    assert settled(app, panel, lambda: "CH1" in panel._traces)
    t = panel.bottom.measure.table
    assert settled(app, panel, lambda: t.rowCount() == 5 and t.item(0, 1) is not None)
    assert [t.item(r, 0).text() for r in range(5)] == ["Frequency", "Period", "Peak-to-peak", "RMS", "Mean"]
    assert t.item(0, 1).text() == "1.00 kHz" and t.item(0, 2).text() == "1.00 kHz"
    assert t.horizontalHeaderItem(1).text() == "CH1" and t.horizontalHeaderItem(2).text() == "CH2"
    vpp = float(t.item(2, 1).text().split()[0])
    assert 3.2 < vpp < 3.7
    panel.bottom.measure._toggle("rise", True)
    panel.bottom.measure._toggle("phase", True)
    panel._analysis_key = None
    panel._update_analysis(force=True)
    labels = [t.item(r, 0).text() for r in range(t.rowCount())]
    assert "Rise time" in labels and "Phase CH1→CH2" in labels and t.rowCount() == 7
    phase = [t.item(r, 2).text() for r in range(t.rowCount()) if t.item(r, 0).text().startswith("Phase")][0]
    assert phase.endswith("°")
    # measure between the cursors
    panel.disp["cursors_x"] = True
    panel.disp["x1"], panel.disp["x2"] = 0.0, 0.4e-3
    panel.disp["measure_window"] = "cursors"
    panel._display_rewrite()
    panel._update_analysis(force=True)
    assert panel.bottom.measure.note.text() == "between the cursors"


def test_the_channels_tab_and_the_clipped_warning(app, bench, panel):
    assert settled(app, panel, lambda: "CH1" in panel._traces)
    panel.bottom.setCurrentIndex(2)
    panel._update_analysis(force=True)
    ct = panel.bottom.channels.table
    assert ct.rowCount() == 2 and ct.item(0, 5).text() == "-2.00 div" and ct.item(1, 4).text() == "500 mV/div"
    # a clipped frame shows a warning on the plot
    bench.ctx.manager.scope_command(bench.sid, "stop")
    assert settled(app, panel, lambda: bench.state()["run"] == "stop")
    f = bench.store.latest()
    clipped = ScopeFrame(t_ns=f.t_ns + 1, sample_rate=f.sample_rate, trigger_index=f.trigger_index, channels=f.channels,
                         clipped={"CH1": True, "CH2": False}, triggered=True, seq=f.seq + 1, settings=f.settings)
    bench.store.append(clipped)
    assert settled(app, panel, lambda: panel.view.hud.isVisible())
    assert "CH1 clipped" in panel.view.hud.toPlainText() and "CH2" not in panel.view.hud.toPlainText()
    panel.bottom.setCurrentIndex(2)
    panel._update_analysis(force=True)
    assert panel.bottom.channels.table.item(0, 7).text() == "yes"


# ================================================================================================= math, FFT, averaging, persistence
def test_math_trace_and_fft(app, bench, panel):
    assert settled(app, panel, lambda: "CH1" in panel._traces)
    m = panel.settings_panel.m
    m["on"].setChecked(True)
    m["fft_on"].setChecked(True)
    assert settled(app, panel, lambda: "MATH" in panel._traces and panel.view.fft_plot.isVisible())
    x, y = panel._traces["MATH"]
    a, b = panel._traces["CH1"][1], panel._traces["CH2"][1]
    assert np.allclose(y, a[:len(y)] - b[:len(y)], atol=1e-5)                           # the default operation is CH1-CH2
    assert panel.view.curves["MATH"].isVisible() and "MATH" in panel.view.maps and panel.view.handles["MATH"].isVisible()
    # the FFT of CH1 (a 1 kHz square wave): the fundamental is the largest peak of the spectrum
    f, mag = panel.view.fft_curve.getData()
    assert f[int(np.argmax(mag[2:])) + 2] == pytest.approx(1000.0, abs=250.0)
    assert "dBV" in panel.view.fft_text.toPlainText() and "1.0" in panel.view.fft_text.toPlainText()
    m["op"].setCurrentIndex(m["op"].findData("CH1*CH2"))
    m["op"].activated.emit(m["op"].currentIndex())
    assert panel.disp["math_op"] == "CH1*CH2"
    assert settled(app, panel, lambda: np.allclose(panel._traces["MATH"][1], (panel._traces["CH1"][1] * panel._traces["CH2"][1])[:len(panel._traces["MATH"][1])], atol=1e-4))
    m["fft_src"].setCurrentIndex(m["fft_src"].findData("CH2"))
    m["fft_src"].activated.emit(m["fft_src"].currentIndex())
    m["fft_unit"].setCurrentIndex(m["fft_unit"].findData("Vrms"))
    m["fft_unit"].activated.emit(m["fft_unit"].currentIndex())
    assert settled(app, panel, lambda: "CH2" in panel.view.fft_text.toPlainText())
    f, mag = panel.view.fft_curve.getData()
    assert float(np.max(mag)) == pytest.approx(0.9 / np.sqrt(2), rel=0.1)             # 0.9 V amplitude sine
    panel.view.handles["MATH"].dragged.emit(7.0)
    assert panel.disp["math_pos"] == pytest.approx(0.7)
    panel.view.set_fft_visible(False)


def test_averaging_reduces_noise(app, bench, panel):
    bench.ctx.manager.scope_command(bench.sid, "stop")
    assert settled(app, panel, lambda: bench.state()["run"] == "stop")
    rng = np.random.default_rng(1)
    base = np.zeros(5000, np.float32)
    for i in range(16):
        bench.store.append(make_frame({"CH1": base + rng.normal(0, 0.1, 5000), "CH2": base}, seq=100 + i))
        panel._paint()                                       # every frame is shown once, like a live feed
    assert panel.disp["average"] == 1
    single = float(np.std(panel._traces["CH1"][1]))
    panel.settings_panel.a["avg"].setCurrentIndex(panel.settings_panel.a["avg"].findData(8))
    panel.settings_panel.a["avg"].activated.emit(panel.settings_panel.a["avg"].currentIndex())
    for i in range(8):
        bench.store.append(make_frame({"CH1": base + rng.normal(0, 0.1, 5000), "CH2": base}, seq=200 + i))
        panel._paint()
    assert len(panel._avg) == 8 and float(np.std(panel._traces["CH1"][1])) < single / 2
    assert float(np.std(bench.store.latest().channels["CH1"])) > single / 1.5            # the stored frame itself is not averaged


def test_persistence_collects_traces_and_clears(app, bench, panel):
    assert settled(app, panel, lambda: "CH1" in panel._traces)
    panel.settings_panel.a["persist"].setCurrentIndex(panel.settings_panel.a["persist"].findData(-1.0))
    panel.settings_panel.a["persist"].activated.emit(panel.settings_panel.a["persist"].currentIndex())
    assert panel.view.persist_s is None
    pump(app, 0.8, [panel])
    assert panel.view.persist_image.isVisible() and set(panel.view.persist.acc) == {"CH1", "CH2"}
    assert float(panel.view.persist.acc["CH1"].max()) > 0.5 and np.count_nonzero(panel.view.persist.acc["CH1"]) > 500
    panel.settings_panel.a["clear"].click()
    assert not panel.view.persist.acc and not panel.view.persist_image.isVisible()
    panel.settings_panel.a["persist"].setCurrentIndex(panel.settings_panel.a["persist"].findData(0.0))
    panel.settings_panel.a["persist"].activated.emit(panel.settings_panel.a["persist"].currentIndex())
    pump(app, 0.3, [panel])
    assert panel.view.persist_s == 0.0 and not panel.view.persist_image.isVisible()


def test_persistence_layer_rasterises_without_per_point_python():
    p = sv.Persistence()
    t = np.linspace(-1.0, 1.0, 5000)
    y = 5.0 + 3.0 * np.sin(2 * np.pi * 2 * t)
    t0 = time.perf_counter()
    for _ in range(20):
        p.add("CH1", t, y, -1.0, 1.0, 1.0, 0.03)
    assert (time.perf_counter() - t0) / 20 < 0.02
    acc = p.acc["CH1"]
    rows = np.flatnonzero(acc.any(axis=1))
    assert rows.min() >= int(2.0 / 10 * sv.PERSIST_H) - 3 and rows.max() <= int(8.0 / 10 * sv.PERSIST_H) + 3
    img = p.rgba({"CH1": "#ffd23f"})
    assert img.shape == (sv.PERSIST_H, sv.PERSIST_W, 4) and img[..., 3].max() > 100


# ================================================================================================= roll mode
def test_roll_mode_scrolls_the_newest_samples(app, bench, panel):
    assert settled(app, panel, lambda: "CH1" in panel._traces)
    bench.ctx.manager.scope_command(bench.sid, "set_settings", {"time_per_div": 0.2})          # 2 s per frame: 2.5 kSa/s -> roll
    assert settled(app, panel, lambda: bench.state()["roll"] and panel.view.roll and panel.top.pill.text() == "ROLL", 8.0)
    assert (panel.view.x0, panel.view.x1) == pytest.approx((-2.0, 0.0))
    assert settled(app, panel, lambda: "CH1" in panel._traces and len(panel._traces["CH1"][0]) > 50)
    x, y = panel._traces["CH1"]
    assert x[-1] <= 0.0 and x[0] >= -2.0 - 1e-6 and not panel.view.level_handle.isVisible() and not panel.view.pos_handle.isVisible()
    assert panel.top.mem_lbl.text().startswith("Roll")
    n0 = len(x)
    pump(app, 1.0, [panel])
    assert panel._traces["CH1"][0][-1] <= 0.0 and len(panel._traces["CH1"][0]) >= n0
    assert panel.view.curves["CH1"].isVisible()
    bench.ctx.manager.scope_command(bench.sid, "set_settings", {"time_per_div": 5e-4})
    assert settled(app, panel, lambda: not panel.view.roll and panel.view.pos_handle.isVisible(), 8.0)


# ================================================================================================= decoding (synthetic frames)
@pytest.fixture
def offline(app, tmp_path):
    b = Bench(tmp_path, connect=False)
    p = show(app, b)
    yield b, p
    p.cleanup()
    b.ctx.shutdown()


def test_a_scope_that_is_not_connected(app, offline):
    b, p = offline
    assert p.top.pill.text() == "OFFLINE" and not p.top.b_run.isEnabled()
    assert p.view.message.isVisible() and "Connect" in p.view.message.toPlainText()
    p._edit({"time_per_div": 1e-3})                                         # settings are saved in the spec while offline
    pump(app, 0.2, [p])
    assert b.ctx.manager.specs[b.sid].params["settings"]["timebase_s"] == pytest.approx(1e-2)


def test_uart_decoding_lists_the_characters_and_draws_them(app, offline):
    b, p = offline
    b.store.append(make_frame({"CH1": uart_wave("Hi!"), "CH2": np.zeros(5000)}))
    pump(app, 0.3, [p])
    p.bottom.setCurrentIndex(3)
    dec = p.bottom.decode
    dec.proto.setCurrentIndex(dec.proto.findData("uart"))
    dec.proto.activated.emit(dec.proto.currentIndex())
    pump(app, 0.4, [p])
    assert [dec.table.item(r, 2).text() for r in range(dec.table.rowCount())] == ["H", "i", "!"]
    assert [dec.table.item(r, 3).text() for r in range(dec.table.rowCount())] == ["0x48", "0x69", "0x21"]
    assert "3 characters" in dec.info.text()
    assert p.view.decode_lines.getData()[0] is not None and len(p.view.decode_lines.getData()[0]) == 6
    shown = [t.toPlainText() for t in p.view.decode_texts if t.isVisible()]
    assert shown == ["H", "i", "!"]
    t0 = float(dec.table.item(0, 1).text().split()[0])
    assert t0 > 0 and "µs" in dec.table.item(0, 1).text() or "ms" in dec.table.item(0, 1).text()
    # a wrong baud rate shows framing errors or other text; an impossible one says why
    dec.w["baud"].setEditText("2000000")
    pump(app, 0.3, [p])
    assert "needs at least" in dec.info.text() and dec.table.rowCount() == 0
    dec.w["baud"].setEditText("9600")
    dec.w["parity"].setCurrentIndex(dec.w["parity"].findData("E"))
    dec.w["parity"].activated.emit(dec.w["parity"].currentIndex())
    pump(app, 0.3, [p])
    assert p.disp["decode"]["parity"] == "E" and dec.table.rowCount() >= 1


def test_i2c_decoding(app, offline):
    b, p = offline
    scl, sda = i2c_wave([0xA0, 0x3C, 0x55], q=12)
    b.store.append(make_frame({"CH1": scl, "CH2": sda}))
    pump(app, 0.3, [p])
    p.bottom.setCurrentIndex(3)
    dec = p.bottom.decode
    dec.proto.setCurrentIndex(dec.proto.findData("i2c"))
    dec.proto.activated.emit(dec.proto.currentIndex())
    pump(app, 0.4, [p])
    items = [(dec.table.item(r, 2).text(), dec.table.item(r, 3).text()) for r in range(dec.table.rowCount())]
    assert items == [("START", ""), ("address", "0x50 W"), ("data", "0x3C"), ("data", "0x55"), ("STOP", "")]
    assert "1 address" in dec.info.text()
    assert dec.labels["source"].text() == "SCL" and dec.w["sda"].isVisibleTo(dec)
    assert [t.toPlainText() for t in p.view.decode_texts if t.isVisible()] == ["0x50 W", "0x3C", "0x55"]
    dec.proto.setCurrentIndex(dec.proto.findData(""))
    dec.proto.activated.emit(dec.proto.currentIndex())
    pump(app, 0.3, [p])
    assert dec.table.rowCount() == 0 and not any(t.isVisible() for t in p.view.decode_texts)


# ================================================================================================= recordings, export, config, menu
def test_a_recording_is_shown_with_frame_near_and_read_only_controls(app, bench, tmp_path):
    rec = Recorder(bench.ctx.live, tmp_path / "rec", "scope", sources_config=lambda: [s.to_dict() for s in bench.ctx.manager.specs.values()],
                   hub=bench.ctx.manager.hub)
    (tmp_path / "rec").mkdir()
    bench.ctx.manager.scope_command(bench.sid, "set_settings", {"channels": {"CH1": {"range_v": 5.0}}})
    rec.start()
    time.sleep(1.2)
    bench.ctx.manager.disconnect_all()
    path = rec.stop()
    sess = open_recording(path)
    bench.ctx.add_session(sess)
    p = create_panel(bench.ctx, "scope", config={"device": [sess.id, bench.sid]})
    p.resize(1000, 640)
    p.show()
    pump(app, 0.5, [p])
    assert p.ref == (sess.id, bench.sid) and "CH1" in p._traces and p.top.pill.text() == "STOP" and not p.top.b_run.isEnabled()
    assert not p.settings_panel.ch["CH1"]["coupling"].isEnabled() and p.settings.channels["CH1"].range_v == 5.0
    store = sess.scopes[bench.sid]
    times = store.frame_times()
    assert len(times) >= 3
    bench.ctx.playback_session = sess.id
    bench.ctx.playhead_s = bench.ctx.display_s(sess.id, times[0][1])
    bench.ctx.playhead_changed.emit()
    pump(app, 0.3, [p])
    assert p._frame.seq == times[0][0]
    bench.ctx.playhead_s = bench.ctx.display_s(sess.id, times[-1][1])
    bench.ctx.playhead_changed.emit()
    pump(app, 0.3, [p])
    assert p._frame.seq == times[-1][0]
    p._edit({"time_per_div": 1e-3})                                         # a recording cannot be edited
    assert p.settings.time_per_div == pytest.approx(5e-4) and not p._pending_changes
    p.cleanup()


def test_export_the_current_frame(app, bench, panel, tmp_path):
    assert settled(app, panel, lambda: "CH1" in panel._traces)
    bench.ctx.manager.scope_command(bench.sid, "stop")
    assert settled(app, panel, lambda: bench.state()["run"] == "stop")
    panel.settings_panel.m["on"].setChecked(True)
    pump(app, 0.3, [panel])
    path = tmp_path / "frame.csv"
    task = panel.export_csv(str(path))
    assert wait_for(lambda: path.exists() and path.stat().st_size > 1000, app_=app)
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[1] == "time_s,CH1_V,CH2_V,MATH_V" and len(lines) == 5002 and lines[0].startswith("# trigger at")
    assert task is not None
    # nothing to export before a frame exists
    p2 = create_panel(bench.ctx, "scope")
    p2._frame = None
    assert p2.export_csv(str(tmp_path / "none.csv")) is None
    p2.cleanup()


def test_flash_backup_and_calibration_run_off_the_ui_thread(app, bench, panel, tmp_path, monkeypatch):
    assert settled(app, panel, lambda: "CH1" in panel._traces)
    out = tmp_path / "flash.bin"
    panel._flash(str(out))
    assert wait_for(lambda: out.exists() and out.stat().st_size == 2002 and panel.note.text(), app_=app, panel=panel)
    assert "Saved the flash backup" in panel.note.text()
    asked = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", lambda *a, **k: asked.append(a[2]) or QtWidgets.QMessageBox.StandardButton.No)
    panel._calibrate()
    assert asked and "probes" in asked[0].lower()
    assert not panel._busy
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", lambda *a, **k: QtWidgets.QMessageBox.StandardButton.Yes)
    panel._calibrate()
    assert panel._busy and panel.top.pill.text() == "CALIBRATING" and not panel.settings_panel.isEnabled()
    assert settled(app, panel, lambda: not panel._busy, 8.0)
    assert "Calibration finished" in panel.note.text() and panel.settings_panel.isEnabled()
    assert "Calibrated" in [e.label for e in bench.ctx.live.events.all()]


def test_the_card_menu_lists_only_scopes_and_resets_the_settings(app, tmp_path):
    b = Bench(tmp_path, ppk=1)
    spec2 = SourceSpec.new(KIND_SCOPE, "Second scope", simulated=True)
    b.ctx.manager.add(spec2)
    b.ctx.sources_changed.emit()
    p = show(app, b)
    menu = QtWidgets.QMenu()
    p.fill_card_menu(menu)
    dev = [a for a in menu.actions() if a.text() == "Device"][0].menu()
    names = [a.text() for a in dev.actions()]
    assert names[:2] == ["Bench scope", "Second scope"] and all("PPK" not in n for n in names)
    assert "40 V" in names[-1] and "OWON VDS1022" in names[-1]
    texts = [a.text() for a in menu.actions()]
    assert "Export current frame as CSV…" in texts and "Reset the scope's settings" in texts and "Clear persistence" in texts
    [a for a in dev.actions() if a.text() == "Second scope"][0].trigger()
    assert p.ref == ("live", spec2.id) and p.title == "Second scope - Oscilloscope" and not p.state.get("connected")
    p.set_device(("live", b.sid))
    pump(app, 0.3, [p])
    p._edit({"time_per_div": 1e-3, "channels": {"CH1": {"range_v": 20.0}}})
    p.reset_settings()
    assert p._flush() is None and settled(app, p, lambda: b.state()["settings"]["channels"]["CH1"]["range_v"] == 10.0)
    assert b.state()["settings"]["timebase_s"] == pytest.approx(5e-3) and b.state()["run"] == "run"
    p.cleanup()
    b.ctx.shutdown()


def test_config_round_trip(app, bench, panel):
    panel.disp.update(average=4, persist=1.0, math_on=True, math_op="CH1+CH2", fft_on=True, fft_unit="Vrms", cursors_x=True,
                      x1=-1e-3, x2=1e-3, measures=["freq", "rms", "phase"], measure_window="cursors", selected="CH2")
    panel.disp["decode"].update(protocol="uart", baud=115200, parity="O")
    panel.bottom.setCurrentIndex(3)
    cfg = json.loads(json.dumps(panel.to_config()))
    assert cfg["device"] == ["live", bench.sid] and cfg["pinned"] and cfg["disp"]["average"] == 4
    p2 = create_panel(bench.ctx, "scope", config=cfg)
    p2.resize(1000, 640)
    p2.show()
    pump(app, 0.4, [p2])
    assert p2.ref == ("live", bench.sid) and p2.pinned
    for k in ("average", "persist", "math_on", "math_op", "fft_on", "fft_unit", "cursors_x", "x1", "x2", "measures", "measure_window"):
        assert p2.disp[k] == panel.disp[k], k
    assert p2.disp["decode"]["baud"] == 115200 and p2.bottom.currentIndex() == 3 and p2.bottom.decode.proto.currentData() == "uart"
    assert p2.settings_panel.m["on"].isChecked() and p2.settings_panel.m["fft_unit"].currentData() == "Vrms"
    assert p2.view.persist_s == 1.0 and p2.view.cursor_lines["x1"].isVisible()
    p2.cleanup()
    # a config from an older layout (no disp) and junk values do not break the card
    p3 = create_panel(bench.ctx, "scope", config={"disp": {"measures": ["nonsense"], "bogus": 1}, "device": None})
    assert p3.disp["measures"] == list(sc.DEFAULT_MEASURES) and "bogus" not in p3.disp
    p3.cleanup()


def test_image_export_draws_the_graticule_and_traces(app, bench, panel):
    assert settled(app, panel, lambda: "CH1" in panel._traces)
    from app.ui.exportimg import render_image
    img = render_image(panel.image_widget(), 1.0, caption=panel.title, body=panel.image_body())
    assert img.width() == panel.view.width() and img.height() > panel.view.height()
    yellow = sum(1 for x in range(img.width()) for y in range(img.height()) if QtGui.QColor(img.pixel(x, y)).red() > 220 and
                 QtGui.QColor(img.pixel(x, y)).green() > 170 and QtGui.QColor(img.pixel(x, y)).blue() < 120)
    assert yellow > 200                                                    # the CH1 trace is in the picture


# ================================================================================================= the ready-made tab
def test_the_oscilloscope_tab(app, bench):
    tabs = WorkspaceTabs(bench.ctx)
    tab = tabs.new_tab(preset="scope", arg=bench.sid)
    kinds = [p.panel_type for p in tab.panels()]
    assert kinds[0] == "scope" and tab.name == "Oscilloscope" and set(kinds) <= {"scope", "devicectl"}
    scope = tab.panels()[0]
    assert scope.pinned and scope.ref == ("live", bench.sid)
    n = tabs.count()
    assert tabs.open_preset("scope", bench.sid) is tab and tabs.count() == n                  # focuses the open tab
    assert tabs.open_device_tab(bench.sid) is tab
    other = SourceSpec.new(KIND_SCOPE, "Other scope", simulated=True)
    bench.ctx.manager.add(other)
    bench.ctx.sources_changed.emit()
    t2 = tabs.open_preset("scope", other.id)
    assert t2 is not tab and tabs.count() == n + 1 and t2.panels()[0].ref == ("live", other.id)
    st = json.loads(json.dumps(tabs.state()))
    tabs2 = WorkspaceTabs(bench.ctx)
    assert tabs2.restore(st) and [t.preset for t in tabs2.tabs()] == ["scope", "scope"]
    assert tabs2.tabs()[0].panels()[0].ref == ("live", bench.sid)
    tabs.clear_all()
    tabs2.clear_all()


def test_the_tab_without_any_scope_is_an_empty_card(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=1, n_uart=0, connect=False)
    tab = WorkspaceTab(ctx, "Oscilloscope")
    tab.apply_preset("scope")
    scope = tab.panels()[0]
    assert scope.panel_type == "scope" and scope.ref is None
    tab.resize(1000, 700)
    tab.show()
    pump(app, 0.3, [scope])
    assert scope.view.message.isVisible() and "No oscilloscope" in scope.view.message.toPlainText()
    assert not scope.top.b_run.isEnabled()
    tab.clear()
    ctx.shutdown()


def test_a_card_that_is_closed_stops_listening(app, bench):
    p = show(app, bench)
    assert p.bridge is not None and len(bench.store._listeners) >= 1
    n = len(bench.store._listeners)
    p.cleanup()
    assert len(bench.store._listeners) == n - 1
    wake = []
    p.bridge.wake.connect(lambda: wake.append(1))
    bench.store.append(make_frame({"CH1": np.zeros(100)}))
    pump(app, 0.1)
    assert not wake


def test_small_cards_hide_the_settings_and_the_top_bar_gives_way(app, bench):
    p = show(app, bench, size=(480, 420))
    pump(app, 0.3, [p])
    assert not p.settings_frame.isVisible()                                # narrow: the settings tabs make room
    assert p.top.layout().minimumSize().width() <= p.width()
    assert not p.top.rate_box.isVisible() or p.top.width() > 640
    p.resize(1200, 700)
    pump(app, 0.3, [p])
    assert p.settings_frame.isVisible() and p.top.rate_box.isVisible() and p.top.b_run.text().strip() == "Run"
    p.cleanup()


def test_the_usbscope50_acquisition_tab_has_the_reference_output_where_other_scopes_have_the_multi_port(app):
    from app.devices.specs import ScopeSettings, scope_hw
    import copy
    from app.ui.panels.scope import DEFAULT_DISP
    sp = sc.SettingsPanel(copy.deepcopy(DEFAULT_DISP))
    sp.load(ScopeSettings.from_dict({"model": "usbscope50"}).normalised())
    a = sp.a["multi"]
    assert [a.itemData(i) for i in range(a.count())] == ["comp_off", "comp_on"] and a.currentData() == "comp_off"
    assert sp.a_multi_lbl.text() == "Reference output" and "COMP" in a.toolTip() and not a.isHidden()
    changes = []
    sp.changed.connect(changes.append)
    a.setCurrentIndex(a.findData("comp_on"))
    a.activated.emit(a.currentIndex())
    assert changes and changes[-1] == {"multi": "comp_on"}
    sp.load(ScopeSettings.from_dict({"model": "vds1022"}).normalised())          # another scope: the MULTI port again
    assert [a.itemData(i) for i in range(a.count())] == ["trigger_out", "out_low", "out_high"]
    assert sp.a_multi_lbl.text() == "MULTI port"
    assert scope_hw("usbscope50").has_multi
    sp.deleteLater()
