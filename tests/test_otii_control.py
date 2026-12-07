"""Device Control page, Sweep and the device tab for an Otii Arc.
Simulated Otii only (no Otii application, no Arc): the commands reach the simulated Arc through the real transport and worker."""
import time

import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.core.errors import VoltageControlError  # noqa: E402
from app.devices.specs import KIND_OTII, SimParams, SourceSpec  # noqa: E402
from app.devices.voltage_program import Program, Segment, parse_text  # noqa: E402
from app.ui.panels import devicectl as dc  # noqa: E402
from app.ui.panels import voltage as vm  # noqa: E402
from app.ui.workspace import PanelDock, WorkspaceTabs, create_panel  # noqa: E402

Yes = QtWidgets.QMessageBox.StandardButton.Yes
No = QtWidgets.QMessageBox.StandardButton.No


@pytest.fixture(scope="module")
def app():
    return get_app()


def connect(ctx, sid, seconds=8.0):
    ctx.manager.connect(sid)
    end = time.time() + seconds
    while time.time() < end and ctx.manager.snapshot()[sid].state.value != "running":
        time.sleep(0.03)
    assert ctx.manager.snapshot()[sid].state.value == "running"


def bench(tmp_path, connect_arc=True, power_on=False):
    """A context with a PPK2, a UART and a simulated Arc (its output starts OFF unless ``power_on``)."""
    ctx = make_ctx(tmp_path, n_ppk=1, n_uart=1, connect=False)
    spec = SourceSpec.new(KIND_OTII, "Sim Arc", simulated=True, power_on_start=power_on)
    spec.sim = SimParams(seed=5, sleep_ua=40.0, active_ma=4.0, period_s=0.5, phase_s=0.1).to_dict()
    ctx.manager.add(spec)
    ctx.sources_changed.emit()
    if connect_arc:
        connect(ctx, spec.id)
    return ctx, spec.id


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


def select(panel, sid):
    panel.combo.setCurrentIndex(panel.combo.findData(sid))


def select_ready(app, panel, sid):
    select(panel, sid)
    pump(app, 0.3, [panel])


def ask_log(monkeypatch, answer=Yes):
    calls = []

    def fake(parent, title, text, *a, **k):
        calls.append((title, text))
        return answer
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", staticmethod(fake))
    return calls


def forbid_boxes(monkeypatch):
    boxes = []
    for name in ("warning", "critical", "information"):
        monkeypatch.setattr(QtWidgets.QMessageBox, name, staticmethod(lambda *a, **k: boxes.append(a) or Yes))
    return boxes


def state(ctx, sid):
    return ctx.manager.instrument_state(sid)


@pytest.fixture
def env(app, tmp_path):
    ctx, aid = bench(tmp_path)
    p = create_panel(ctx, "devicectl")
    p.resize(420, 320)
    p.show()
    pump(app, 0.3, [p])
    yield ctx, aid, p
    p.cleanup()
    p.deleteLater()
    ctx.shutdown()


# ------------------------------------------------------------------------------------------------ Device Control page
def test_an_otii_source_gets_its_own_page_with_the_arc_controls(app, env):
    ctx, aid, p = env
    pages = {}
    for s in ctx.manager.specs.values():
        select(p, s.id)
        pump(app, 0.05, [p])
        pages[s.kind] = p.stack.currentIndex()
        assert not p.apply_btn.isVisible()
    assert pages["otii"] == 4 and pages["ppk2"] == 0 and pages["uart"] == 1
    select_ready(app, p, aid)
    assert p.title == "Sim Arc - Control" and p.stack.currentWidget().isVisible() and not p.stack.widget(0).isVisible()
    assert (p.o_volt.minimum(), p.o_volt.maximum(), p.o_volt.decimals(), p.o_volt.suffix()) == (0.5, 5.0, 3, " V")
    assert (p.o_cur.minimum(), p.o_cur.maximum(), p.o_cur.decimals(), p.o_cur.suffix()) == (0.001, 5.0, 3, " A")
    assert [p.o_range.itemText(i) for i in range(p.o_range.count())] == ["Automatic", "High range only"]
    assert p.o_set_v.text() == "Set" and p.o_set_i.text() == "Set"
    assert wait(app, lambda: p.o_out.text() == "Output: OFF", p)                 # connecting never switches the output on
    assert state(ctx, aid)["output"] is False
    assert not p.apply_btn.isVisible()


def test_the_arc_controls_are_disabled_with_a_tooltip_until_it_is_connected(app, tmp_path):
    ctx, aid = bench(tmp_path, connect_arc=False)
    p = create_panel(ctx, "devicectl")
    p.show()
    select_ready(app, p, aid)
    for w in (p.o_volt, p.o_cur, p.o_set_v, p.o_set_i, p.o_range, p.o_out):
        assert not w.isEnabled() and "Start the source" in w.toolTip()
    assert p.o_out.text() == "Output: --" and p.o_cur_lbl.text() == "--"
    p.b_start.click()
    assert wait(app, lambda: p.o_volt.isEnabled() and p.o_out.isEnabled(), p)
    assert "Start the source" not in p.o_volt.toolTip() and "Enter or Set" in p.o_volt.toolTip()
    p.b_stop.click()
    assert wait(app, lambda: not ctx.manager.is_active(aid))
    assert wait(app, lambda: not p.o_volt.isEnabled() and p.o_out.text() == "Output: --" and p.o_cur_lbl.text() == "--", p)
    p.cleanup()
    ctx.shutdown()


def test_voltage_and_current_limit_apply_only_on_set_or_enter_and_the_step_is_remembered(app, env):
    ctx, aid, p = env
    select_ready(app, p, aid)
    assert wait(app, lambda: abs(p.o_volt.value() - 3.3) < 1e-6 and abs(p.o_cur.value() - 0.5) < 1e-6, p)    # the Arc's setpoints
    p.o_volt.setValue(2.4)
    p.o_cur.setValue(0.75)
    pump(app, 0.7, [p])
    assert state(ctx, aid)["voltage"] == 3.3 and state(ctx, aid)["max_current"] == 0.5          # typing alone sends nothing
    assert p.o_volt.value() == 2.4                                                              # and the edit is not overwritten
    p.o_set_v.click()
    assert wait(app, lambda: state(ctx, aid)["voltage"] == 2.4, p)
    p.o_cur.lineEdit().returnPressed.emit()                                                     # Enter in the field
    assert wait(app, lambda: state(ctx, aid)["max_current"] == 0.75, p)
    assert p.o_volt.value() == 2.4 and p.o_cur.value() == 0.75
    arc = ctx.manager.workers[aid].transport.device
    assert arc.voltage == 2.4 and arc.max_current == 0.75
    stream = ctx.live.streams[aid]
    assert stream.voltage_steps and stream.voltage_steps[-1][1] == 2400                         # remembered for the energy figures
    steps = [e for e in ctx.live.events.all() if e.source_id == aid and e.data.get("voltage_step")]
    assert [e.label for e in steps] == ["2.40 V"]
    assert wait(app, lambda: "2.400 V / 0.750 A limit" in p.o_status.text(), p), p.o_status.text()


def test_the_range_combo_switches_the_arc_range_at_once(app, env):
    ctx, aid, p = env
    select_ready(app, p, aid)
    arc = ctx.manager.workers[aid].transport.device
    assert arc.range == "low" and p.o_range.currentData() == "auto"
    p.o_range.setCurrentIndex(p.o_range.findData("high"))
    assert wait(app, lambda: state(ctx, aid)["range"] == "high", p)
    assert arc.range == "high" and wait(app, lambda: "high range only" in p.o_status.text(), p)
    p.o_range.setCurrentIndex(p.o_range.findData("auto"))
    assert wait(app, lambda: state(ctx, aid)["range"] == "auto", p)
    assert arc.range == "low" and wait(app, lambda: "automatic range" in p.o_status.text(), p)


def test_the_page_follows_the_arc_unless_the_user_is_editing(app, env):
    ctx, aid, p = env
    select_ready(app, p, aid)
    ctx.manager.instrument_command(aid, "set_max_current", 1.5)                                 # changed elsewhere
    ctx.manager.instrument_command(aid, "set_range", "high")
    p._hold_until = 0.0
    assert wait(app, lambda: abs(p.o_cur.value() - 1.5) < 1e-6 and p.o_range.currentData() == "high", p)
    p.o_volt.setValue(4.1)                                                                      # the user is typing
    ctx.manager.set_source_voltage(aid, 2500)
    pump(app, 0.8, [p])
    assert p.o_volt.value() == 4.1 and state(ctx, aid)["voltage"] == 2.5


def test_output_asks_once_per_session_for_on_and_never_for_off(app, env, monkeypatch):
    ctx, aid, p = env
    dc._OUTPUT_CONFIRMED.discard(aid)
    select_ready(app, p, aid)
    calls = ask_log(monkeypatch)
    assert wait(app, lambda: p.o_out.text() == "Output: OFF", p)
    p.o_out.click()
    assert wait(app, lambda: p.o_out.text() == "Output: ON", p)
    assert len(calls) == 1
    assert calls[0][1] == ("Switch on the output of Sim Arc at 3.300 V (limit 0.500 A)? Whatever is connected to its output "
                           "will be powered.")
    assert wait(app, lambda: state(ctx, aid)["output"] is True, p)
    assert ctx.manager.workers[aid].transport.device.main_on is True
    p.o_out.click()                                                                             # off: no question
    assert wait(app, lambda: p.o_out.text() == "Output: OFF", p)
    assert len(calls) == 1 and wait(app, lambda: state(ctx, aid)["output"] is False, p)
    p.o_out.click()                                                                             # on again: already agreed
    assert wait(app, lambda: p.o_out.text() == "Output: ON", p)
    assert len(calls) == 1
    labels = [e.label for e in ctx.live.events.all() if e.source_id == aid]
    assert labels.count("DUT on") == 2 and labels.count("DUT off") == 1
    assert "Output ON" in p.o_status.text() or wait(app, lambda: "Output ON" in p.o_status.text(), p)
    p.o_out.click()


def test_declining_the_confirmation_leaves_the_output_off(app, env, monkeypatch):
    ctx, aid, p = env
    dc._OUTPUT_CONFIRMED.discard(aid)
    select_ready(app, p, aid)
    calls = ask_log(monkeypatch, No)
    p.o_out.click()
    pump(app, 0.5, [p])
    assert len(calls) == 1 and state(ctx, aid)["output"] is False and aid not in dc._OUTPUT_CONFIRMED
    assert not [e for e in ctx.live.events.all() if e.source_id == aid and e.label == "DUT on"]


def test_the_live_current_shows_in_the_card_when_the_output_is_on(app, tmp_path, monkeypatch):
    ctx, aid = bench(tmp_path, power_on=True)
    p = create_panel(ctx, "devicectl")
    p.show()
    select_ready(app, p, aid)
    assert wait(app, lambda: p.o_out.text() == "Output: ON", p)
    assert wait(app, lambda: p.o_cur_lbl.text().endswith("A") and p.o_cur_lbl.text() != "--", p), p.o_cur_lbl.text()
    assert "µA" in p.o_cur_lbl.text() or "mA" in p.o_cur_lbl.text()
    p.cleanup()
    ctx.shutdown()


def test_refused_commands_show_message_and_hint_in_the_card_and_no_message_box(app, env, monkeypatch):
    ctx, aid, p = env
    select_ready(app, p, aid)
    boxes = forbid_boxes(monkeypatch)
    p.o_volt.setRange(0.1, 9.0)                                                                 # (the Arc itself refuses 6.5 V)
    p.o_volt.setValue(6.5)
    p.o_set_v.click()
    assert wait(app, lambda: "outside the range of Sim Arc (0.5-5 V)" in p.o_status.text(), p), p.o_status.text()
    assert p.o_status.toolTip() == p.o_status.text() and not boxes
    assert state(ctx, aid)["voltage"] == 3.3
    p.o_cur.setRange(0.001, 9.0)
    p.o_cur.setValue(7.0)
    p.o_set_i.click()
    assert wait(app, lambda: "outside" in p.o_status.text() and "7" in p.o_status.text(), p), p.o_status.text()
    assert state(ctx, aid)["max_current"] == 0.5 and not boxes
    # not connected: the message says so and the hint tells what to do
    ctx.manager.disconnect(aid)
    p.o_volt.setValue(2.0)
    p.o_set_v.click()
    assert wait(app, lambda: "not connected" in p.o_status.text() and "Connect the device first." in p.o_status.text(), p), p.o_status.text()
    assert not boxes
    assert wait(app, lambda: p.o_out.text() == "Output: --" and not p.o_out.isEnabled(), p)


def test_a_refused_value_goes_back_to_what_the_arc_has(app, env, monkeypatch):
    ctx, aid, p = env
    select_ready(app, p, aid)
    forbid_boxes(monkeypatch)
    p.o_volt.setRange(0.1, 9.0)
    p.o_volt.setValue(6.5)
    p.o_set_v.click()
    assert wait(app, lambda: "outside the range" in p.o_status.text(), p)
    assert wait(app, lambda: abs(p.o_volt.value() - 3.3) < 1e-6, p)


def test_the_info_tab_lists_health_and_notes_and_there_is_no_apply_button(app, env):
    ctx, aid, p = env
    select(p, aid)
    for _ in range(60):
        p.refresh()
        time.sleep(0.02)
        app.processEvents()
    text = p.info.toPlainText()
    assert "otii arc (simulated)" in text and "samples" in text and "rate" in text, text
    assert "device" in text and "otii" in text and "sample rate" in text and "127.0.0.1:1905" in text, text
    assert "dropped" not in text
    assert "kSa/s" in p.state_lbl.text() and p.port_lbl.text() == "simulated"
    assert not p.apply_btn.isVisible()


def test_start_stop_and_config_for_an_arc(app, tmp_path, monkeypatch):
    ctx, aid = bench(tmp_path, connect_arc=False)
    p = create_panel(ctx, "devicectl")
    p.show()
    select_ready(app, p, aid)
    p.b_start.click()
    assert wait(app, lambda: ctx.manager.snapshot()[aid].state.value == "running")
    p.b_stop.click()
    assert wait(app, lambda: not ctx.manager.is_active(aid))
    seen = []
    ctx.status_message.connect(seen.append)

    def boom(parent, spec):
        raise RuntimeError("no dialog for this kind")
    monkeypatch.setattr(dc, "edit_source_dialog", boom)
    p.b_cfg.click()                                                                             # (must not raise or abort)
    assert seen and "Cannot edit Sim Arc" in seen[-1]
    spec = ctx.manager.specs[aid]
    renamed = SourceSpec.from_dict(spec.to_dict())
    renamed.name = "Arc 2"
    monkeypatch.setattr(dc, "edit_source_dialog", lambda parent, s: renamed)
    p.b_cfg.click()
    assert ctx.manager.specs[aid].name == "Arc 2"
    p.cleanup()
    ctx.shutdown()


def test_the_arc_page_fits_a_small_card_without_a_scrollbar_or_clipping(app, tmp_path):
    ctx, aid = bench(tmp_path)
    p = create_panel(ctx, "devicectl")
    dock = PanelDock(p)
    dock.resize(420, 320)
    dock.show()
    select(p, aid)
    pump(app, 0.5, [p])
    bar = p.findChildren(QtWidgets.QScrollArea)[0].verticalScrollBar()
    assert not bar.isVisible(), bar.maximum()
    for w in p.stack.currentWidget().findChildren(QtWidgets.QWidget):
        if w.isVisible() and isinstance(w, (QtWidgets.QPushButton, QtWidgets.QComboBox, QtWidgets.QDoubleSpinBox)):
            assert w.height() >= w.minimumSizeHint().height() - 1, w
    dock.close()
    p.cleanup()
    ctx.shutdown()


# ------------------------------------------------------------------------------------------------ Sweep on an Arc
@pytest.fixture
def venv(app, tmp_path):
    ctx, aid = bench(tmp_path)
    p = create_panel(ctx, "sweep")
    p.resize(560, 700)
    p.show()
    pump(app, 0.3, [p])
    yield ctx, aid, p
    p.cleanup()
    p.deleteLater()
    ctx.shutdown()


def pick(p, sid):
    p.set_target(f"{sid}|voltage")


def run_to_end(app, p, seconds=15.0):
    end = time.time() + seconds
    while time.time() < end:
        p.refresh()
        app.processEvents()
        if p.runner is not None and not p.runner.active:
            return True
        time.sleep(0.03)
    return False


def test_voltage_control_lists_the_arc_with_its_own_range_and_no_source_mode_row(app, venv):
    ctx, aid, p = venv
    names = [p.combo.itemText(i) for i in range(p.combo.count())]
    assert names == ["PPK A · Voltage", "Sim Arc · Voltage"]
    ppk = p.source_id
    pick(p, aid)
    assert p.title == "Sim Arc - Sweep" and p.target().kind == KIND_OTII and (p._profile.lo, p._profile.hi) == (500, 5000)
    assert p.table.cellWidget(0, 1).maximum() == 5.0 and p.table.cellWidget(0, 1).minimum() == 0.5
    assert not p.mode_btn.isVisibleTo(p.config_dialog) and "Otii Arc" in p.mode_lbl.text()
    assert [p.end.itemText(i) for i in range(3)] == ["Keep the last voltage", "Return to the first voltage", "Switch the output off"]
    p.set_program(parse_text("0.5V 5s, 5V 5s"))
    assert p._problems() == [] and p.b_run.isEnabled()
    p.set_program(Program([Segment(450, 5.0)]))
    assert p._problems() and "Otii Arc range (0.5-5 V)" in p._problems()[0] and not p.b_run.isEnabled()
    p.set_program(Program([Segment(5500, 5.0)]))
    assert p._problems() and not p.b_run.isEnabled()
    p.set_program(Program([Segment(3300, 5.0)]))
    p._grab(0, "top", 0.0, 100.0, True)
    assert p.program.segments[0].mv == 5000
    p._grab(0, "top", 0.0, 0.1, True)
    assert p.program.segments[0].mv == 500
    # the PPK2 keeps its range and wording
    pick(p, ppk)
    assert (p._profile.lo, p._profile.hi) == (vm.MIN_MV, vm.MAX_MV) and p.target().kind != KIND_OTII
    assert p.end.itemText(2) == "Switch the DUT supply off"
    p.set_program(Program([Segment(600, 5.0)]))
    assert p._problems() and "PPK2 range (0.8-5 V)" in p._problems()[0]


def test_a_program_runs_on_the_arc_with_events_remembered_steps_and_the_confirmation(app, venv, monkeypatch):
    ctx, aid, p = venv
    pick(p, aid)
    calls = ask_log(monkeypatch)
    p.time_scale = 25.0
    p.set_program(parse_text("2V 5s, 4.5V 5s, 3V 5s, then off"))
    p.start_at.setCurrentIndex(0)
    p.run()
    assert len(calls) == 1
    text = calls[0][1]
    assert "Run this program on Sim Arc?" in text and "The Arc will output up to 4.50 V onto whatever is connected to its output" in text
    assert "for 15 s" in text and "output is currently OFF" in text and "voltage setpoint only" in text and "Device Control" in text
    assert p.runner is not None
    assert run_to_end(app, p) and p.runner.state == "finished", (p.runner.state, p.runner.error)
    assert wait(app, lambda: state(ctx, aid)["voltage"] == 3.0)
    assert wait(app, lambda: any(e.label == "DUT off" for e in ctx.live.events.all() if e.source_id == aid))
    evs = [e for e in ctx.live.events.all() if e.source_id == aid]
    assert [e.label for e in evs if e.data.get("voltage_step")] == ["2.00 V", "4.50 V", "3.00 V"]
    assert not any(e.label == "DUT on" for e in evs)                                            # the runner never switches it on
    assert [mv for _t, mv in ctx.live.streams[aid].voltage_steps][-3:] == [2000, 4500, 3000]    # remembered for the energy figures
    assert state(ctx, aid)["output"] is False


def test_the_confirmation_omits_the_output_note_when_it_is_on_and_is_asked_once_per_device(app, venv, monkeypatch):
    ctx, aid, p = venv
    pick(p, aid)
    ctx.manager.set_dut_power(aid, True)
    assert wait(app, lambda: state(ctx, aid)["output"] is True)
    calls = ask_log(monkeypatch)
    p.time_scale = 40.0
    p.set_program(parse_text("3V 2s, 1V 2s"))
    p.run()
    assert "currently OFF" not in calls[0][1]
    assert run_to_end(app, p) and p.runner.state == "finished"
    assert wait(app, lambda: state(ctx, aid)["voltage"] == 1.0)
    assert state(ctx, aid)["output"] is True                                                    # "keep" leaves the output alone
    p.run()
    assert run_to_end(app, p)
    assert len(calls) == 1
    ctx.manager.set_dut_power(aid, False)


def test_end_action_return_to_first_voltage_and_a_declined_run(app, venv, monkeypatch):
    ctx, aid, p = venv
    pick(p, aid)
    ask_log(monkeypatch, No)
    p.run()
    assert (p.runner is None or not p.runner.active) and state(ctx, aid)["voltage"] == 3.3
    ask_log(monkeypatch)
    p.time_scale = 40.0
    p.set_program(parse_text("2V 2s, 4V 2s, then return"))
    p.run()
    assert run_to_end(app, p) and p.runner.state == "finished"
    assert wait(app, lambda: state(ctx, aid)["voltage"] == 2.0)


def test_steps_outside_the_arc_range_are_refused_before_anything_is_sent(app, venv, monkeypatch):
    ctx, aid, p = venv
    pick(p, aid)
    warned = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning", staticmethod(lambda parent, title, text, *a, **k: warned.append(text)))
    calls = ask_log(monkeypatch)
    p.set_program(Program([Segment(3000, 1.0), Segment(5200, 1.0)]))
    p.run()
    assert warned and "outside the Otii Arc range (0.5-5 V)" in warned[0] and not calls
    assert state(ctx, aid)["voltage"] == 3.3
    with pytest.raises(VoltageControlError):
        ctx.manager.set_source_voltage(aid, 5200)


def test_an_arc_program_needs_a_connected_arc(app, venv, monkeypatch):
    ctx, aid, p = venv
    pick(p, aid)
    ctx.manager.disconnect(aid)
    infos = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "information", staticmethod(lambda parent, title, text, *a, **k: infos.append(text)))
    ask_log(monkeypatch)
    p.run()
    assert infos and "Connect Sim Arc first" in infos[0]


def test_the_card_shows_the_arc_setpoint_and_whether_the_output_is_off(app, venv):
    ctx, aid, p = venv
    pick(p, aid)
    assert wait(app, lambda: p.output_lbl.text() == "3.30 V · off", p), p.output_lbl.text()
    ctx.manager.set_dut_power(aid, True)
    assert wait(app, lambda: p.output_lbl.text() == "3.30 V", p), p.output_lbl.text()
    ctx.manager.set_source_voltage(aid, 4200)
    assert wait(app, lambda: p.output_lbl.text() == "4.20 V", p), p.output_lbl.text()
    ctx.manager.set_dut_power(aid, False)


# ------------------------------------------------------------------------------------------------ device tab / panels
def test_a_device_tab_for_an_arc_builds_the_ppk2_cards_with_a_current_chart_and_data(app, tmp_path):
    ctx, aid = bench(tmp_path, power_on=True)
    tabs = WorkspaceTabs(ctx)
    tabs.resize(1500, 900)
    tabs.show()
    tab = tabs.open_device_tab(aid)
    assert tab.preset == "device" and tab.preset_arg == aid and tab.name == "Sim Arc"
    assert tabs.open_device_tab(aid) is tab and tabs.count() == 1
    types = sorted(p.panel_type for p in tab.panels())
    assert "power_chart" in types and "histogram" in types and "stats" in types and "devicectl" in types and "logic" not in types
    chart = next(p for p in tab.panels() if p.panel_type == "power_chart")
    ctl = next(p for p in tab.panels() if p.panel_type == "devicectl")
    assert chart.traces == [("live", aid)] and ctl.source_id == aid and ctl.stack.currentIndex() == 4
    stream = ctx.live.streams[aid]
    assert wait(app, lambda: stream.n > 1000 if hasattr(stream, "n") else stream.time_range() is not None)
    pump(app, 1.0, tab.panels())
    mean = chart._items[("live", aid)]["mean"]
    xs, ys = mean.getData()
    assert xs is not None and len(xs) > 10 and len(xs) == len(ys)                             # the current chart draws the Arc's data
    assert any(abs(y) > 0 for y in ys if y == y)
    # no logic inputs: the Logic toggle is off and the lane stays empty
    assert stream.with_logic is False and not chart.act_logic.isEnabled()
    chart.show_logic = True
    chart.act_logic.setEnabled(True)
    chart._logic_toggled(True)
    pump(app, 0.4, tab.panels())
    assert chart._logic_items == [] and chart.logic_channels == []
    chart._toggle_logic_channel(("live", aid, 0), True)                                         # a stale lane request draws nothing
    pump(app, 0.4, tab.panels())
    assert chart._logic_items == []
    for rate_panel in tab.panels():
        rate_panel.refresh()
    tabs.clear_all()
    ctx.shutdown()


def test_ppk2_still_offers_the_logic_toggle(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=1, n_uart=0, connect=True)
    chart = create_panel(ctx, "power_chart")
    chart.show()
    pump(app, 0.8, [chart])
    assert ctx.live.streams[next(iter(ctx.live.streams))].with_logic and chart.act_logic.isEnabled()
    chart.cleanup()
    ctx.shutdown()


def test_the_arc_chart_histogram_and_statistics_work_at_4_ksa_s(app, tmp_path):
    ctx, aid = bench(tmp_path, power_on=True)
    panels = [create_panel(ctx, t) for t in ("power_chart", "histogram", "stats", "analysis")]
    for p in panels:
        p.show()
    assert ctx.live.streams[aid].rate_hz == 4000.0
    assert wait(app, lambda: ctx.live.streams[aid].time_range() is not None and
                (ctx.live.streams[aid].time_range()[1] - ctx.live.streams[aid].time_range()[0]) > 1.5e9)
    pump(app, 1.0, panels)
    for p in panels:
        p.cleanup()
    ctx.shutdown()
