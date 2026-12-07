"""Device Control pages of the bench instruments (multimeter, power supply) and Sweep driving a power supply.
Simulated SCPI instruments only - nothing here touches hardware."""
import math
import time

import numpy as np
import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.core.errors import VoltageControlError  # noqa: E402
from app.devices.specs import KIND_METER, KIND_PSU, SourceSpec  # noqa: E402
from app.devices.voltage_program import MAX_MV, MIN_MV, Program, Segment, parse_text  # noqa: E402
from app.ui.panels import devicectl as dc  # noqa: E402
from app.ui.panels import voltage as vm  # noqa: E402
from app.ui.workspace import PanelDock, create_panel  # noqa: E402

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


def bench(tmp_path, ppk=1, connect_all=True):
    """A context with ``ppk`` PPK2s, a UART, a simulated multimeter and a simulated power supply."""
    ctx = make_ctx(tmp_path, n_ppk=ppk, n_uart=1, connect=False)
    meter = ctx.manager.add(SourceSpec.new(KIND_METER, "DMM", simulated=True, speed="F"))
    psu = ctx.manager.add(SourceSpec.new(KIND_PSU, "Bench PSU", simulated=True))
    ctx.sources_changed.emit()
    if connect_all:
        connect(ctx, meter.id)
        connect(ctx, psu.id)
    return ctx, meter.id, psu.id


def select(panel, sid):
    panel.combo.setCurrentIndex(panel.combo.findData(sid))


def select_ready(app, panel, sid):
    """Choose the device and let the card's refresh enable its controls (as it does for a user)."""
    select(panel, sid)
    pump(app, 0.3, [panel])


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


def tick(p, n=6):
    for _ in range(n):
        p.refresh()


def ask_log(monkeypatch, answer=Yes):
    calls = []

    def fake(parent, title, text, *a, **k):
        calls.append((title, text))
        return answer
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", staticmethod(fake))
    return calls


@pytest.fixture
def env(app, tmp_path):
    ctx, mid, pid = bench(tmp_path)
    p = create_panel(ctx, "devicectl")
    p.resize(420, 320)
    p.show()
    pump(app, 0.3, [p])
    yield ctx, mid, pid, p
    p.cleanup()
    p.deleteLater()
    ctx.shutdown()


# ------------------------------------------------------------------------------------------------ pages
def test_each_kind_gets_its_own_settings_page_and_only_ppk2_and_uart_have_apply(app, env):
    ctx, mid, pid, p = env
    pages = {}
    for s in ctx.manager.specs.values():
        select(p, s.id)
        pump(app, 0.05, [p])
        pages[s.kind] = p.stack.currentIndex()
        assert p.title == f"{s.name} - Control"
        assert not p.apply_btn.isVisible()
    assert pages == {"ppk2": 0, "uart": 1, "meter": 2, "psu": 3}
    select(p, mid)
    assert p.stack.currentWidget().isVisible() and not p.stack.widget(3).isVisible()
    assert p.b_start.isEnabled() or p.b_stop.isEnabled()


def test_meter_and_supply_pages_fit_a_small_card_without_a_scrollbar_or_clipping(app, tmp_path):
    ctx, mid, pid = bench(tmp_path)
    p = create_panel(ctx, "devicectl")
    dock = PanelDock(p)
    dock.resize(420, 320)
    dock.show()
    for sid in (mid, pid):
        select(p, sid)
        pump(app, 0.5, [p])
        bar = p.findChildren(QtWidgets.QScrollArea)[0].verticalScrollBar()
        assert not bar.isVisible(), (sid, bar.maximum())
        page = p.stack.currentWidget()
        for w in page.findChildren(QtWidgets.QWidget):
            if w.isVisible() and isinstance(w, (QtWidgets.QPushButton, QtWidgets.QComboBox, QtWidgets.QDoubleSpinBox)):
                assert w.height() >= w.minimumSizeHint().height() - 1, w
    dock.close()
    p.cleanup()
    ctx.shutdown()


def test_the_info_tab_lists_health_notes_and_readings_per_second_for_instruments(app, env):
    ctx, mid, pid, p = env
    for sid, kind in ((mid, "multimeter"), (pid, "power supply")):
        select(p, sid)
        for _ in range(40):
            p.refresh()
            time.sleep(0.02)
            app.processEvents()
        text = p.info.toPlainText()
        assert kind in text and "(simulated)" in text and "readings/s" in text and "firmware" in text and "serial" in text, text
        assert "readings" in p.state_lbl.text() or p.state_lbl.text().startswith("running")


def test_start_and_stop_connect_and_disconnect_an_instrument(app, tmp_path):
    ctx, mid, pid = bench(tmp_path, connect_all=False)
    p = create_panel(ctx, "devicectl")
    p.show()
    select(p, mid)
    p.b_start.click()
    assert wait(app, lambda: ctx.manager.snapshot()[mid].state.value == "running")
    pump(app, 0.2, [p])
    assert p.m_func.isEnabled()
    p.b_stop.click()
    assert wait(app, lambda: not ctx.manager.is_active(mid))
    assert wait(app, lambda: not p.m_func.isEnabled(), p)
    assert p.m_readout.text() == "--"
    p.cleanup()
    ctx.shutdown()


def test_config_button_guards_against_a_missing_dialog(app, env, monkeypatch):
    ctx, mid, pid, p = env
    select(p, mid)
    seen = []
    ctx.status_message.connect(seen.append)

    def boom(parent, spec):
        raise RuntimeError("no dialog for this kind")
    monkeypatch.setattr(dc, "edit_source_dialog", boom)
    p.b_cfg.click()                                                          # (must not raise or abort)
    assert seen and "Cannot edit DMM" in seen[-1]
    spec = ctx.manager.specs[mid]
    renamed = SourceSpec.from_dict(spec.to_dict())
    renamed.name = "DMM 2"
    monkeypatch.setattr(dc, "edit_source_dialog", lambda parent, s: renamed)
    p.b_cfg.click()
    assert ctx.manager.specs[mid].name == "DMM 2"


# ------------------------------------------------------------------------------------------------ multimeter
def test_meter_function_range_and_speed_reach_the_instrument_and_the_readout_follows(app, env):
    ctx, mid, pid, p = env
    select(p, mid)
    assert [p.m_func.itemText(i) for i in range(p.m_func.count())] == [
        "DC voltage", "AC voltage", "DC current", "AC current", "Resistance", "4-wire resistance", "Frequency", "Period",
        "Capacitance", "Temperature", "Diode", "Continuity"]
    assert [p.m_speed.itemText(i) for i in range(3)] == ["Fast", "Middle", "Slow"]
    assert p.m_range.itemText(0) == "Auto" and p.m_range.itemText(1) == "500 mV" and p.m_range.count() == 6
    assert wait(app, lambda: p.m_readout.text().endswith(" V") and p.m_readout.text() != "--", p)       # 3.3 V on the simulator

    p.m_func.setCurrentIndex(p.m_func.findData("CURR:DC"))
    assert wait(app, lambda: ctx.manager.instrument_state(mid)["function"] == "CURR:DC", p)
    assert p.m_range.count() == 7 and p.m_range.itemText(1) == "500 µA" and p.m_range.itemText(6) == "10 A"
    assert wait(app, lambda: p.m_readout.text().endswith(" mA"), p), p.m_readout.text()

    p.m_range.setCurrentIndex(p.m_range.findData("0.005"))
    tr = ctx.manager.workers[mid].transport
    assert wait(app, lambda: tr.params.range == "0.005", p)
    assert tr.function == "CURR:DC"

    p.m_speed.setCurrentIndex(p.m_speed.findData("L"))
    assert wait(app, lambda: ctx.manager.instrument_state(mid)["speed"] == "L", p)
    assert tr.link.rate == "L"

    p.m_func.setCurrentIndex(p.m_func.findData("FREQ"))                       # a function without a range
    assert wait(app, lambda: ctx.manager.instrument_state(mid)["function"] == "FREQ", p)
    assert not p.m_range.isEnabled() and p.m_range.count() == 1
    assert wait(app, lambda: p.m_readout.text().endswith(" Hz") or p.m_readout.text().endswith("kHz"), p), p.m_readout.text()


def test_meter_page_follows_the_instrument_but_not_while_the_user_is_editing(app, env):
    ctx, mid, pid, p = env
    select(p, mid)
    pump(app, 0.3, [p])
    ctx.manager.instrument_command(mid, "set_function", "RES", "AUTO")        # changed "on the front panel"
    ctx.manager.instrument_command(mid, "set_speed", "M")
    p._hold_until = 0.0
    assert wait(app, lambda: p.m_func.currentData() == "RES" and p.m_speed.currentData() == "M", p), p.m_func.currentData()
    assert p.m_range.isEnabled() and p.m_range.itemText(1) == "500 Ω"
    # a pending user edit is not overwritten by the (older) state
    p._hold_until = time.monotonic() + 30
    p.m_speed.blockSignals(True)
    p.m_speed.setCurrentIndex(p.m_speed.findData("F"))
    p.m_speed.blockSignals(False)
    ctx.manager.instrument_command(mid, "set_speed", "L")
    pump(app, 0.6, [p])
    assert p.m_speed.currentData() == "F"


def test_meter_overload_reads_overload_and_nothing_reads_dashes(app, env, monkeypatch):
    ctx, mid, pid, p = env
    select(p, mid)
    assert wait(app, lambda: p.m_readout.text() != "--", p)
    series = ctx.live.series[mid]
    t = series.latest()[0]
    monkeypatch.setattr(series, "latest", lambda: (t, np.array([math.nan])))   # a reading beyond the range
    p._refresh_instrument(ctx.manager.specs[mid])
    assert p.m_readout.text() == "overload"
    monkeypatch.setattr(series, "latest", lambda: None)
    p._refresh_instrument(ctx.manager.specs[mid])
    assert p.m_readout.text() == "--"


def test_a_refused_meter_command_shows_its_message_in_the_card_and_no_message_box(app, env, monkeypatch):
    ctx, mid, pid, p = env
    select(p, mid)
    boxes = []
    for name in ("warning", "critical", "information", "question"):
        monkeypatch.setattr(QtWidgets.QMessageBox, name, staticmethod(lambda *a, **k: boxes.append(a) or Yes))
    ctx.manager.disconnect(mid)
    p.m_speed.setCurrentIndex(p.m_speed.findData("L"))
    assert wait(app, lambda: "not connected" in p.m_status.text(), p), p.m_status.text()
    assert p.m_status.toolTip() == p.m_status.text() and not boxes
    # the page returns to what the instrument/spec says instead of keeping the refused value
    assert wait(app, lambda: p.m_speed.currentData() == ctx.manager.specs[mid].meter().speed, p)


def test_the_meter_page_and_the_settings_dialog_share_one_table_of_ranges():
    import app.ui.dialogs as dialogs
    from app.devices.instruments import meter_ranges
    assert not hasattr(dc, "METER_RANGES") and dc.meter_ranges is meter_ranges and dc.METER_FUNCTION_LABELS is dialogs.METER_FUNCTION_LABELS
    assert [f for f in dc.XDM_FUNCTIONS if meter_ranges("xdm1041", f)] == ["VOLT:DC", "VOLT:AC", "CURR:DC", "CURR:AC", "RES", "FRES", "CAP"]
    assert [v for _l, v in meter_ranges("xdm1041", "FRES")] == ["500", "5000", "50000"]       # four-wire resistance: up to 50 kΩ


# ------------------------------------------------------------------------------------------------ power supply
def test_supply_voltage_and_current_apply_only_on_set_or_enter(app, env):
    ctx, mid, pid, p = env
    select_ready(app, p, pid)
    assert p.p_volt.maximum() == 60.0 and p.p_volt.decimals() == 3 and p.p_volt.suffix() == " V"
    assert p.p_cur.maximum() == 5.0 and p.p_cur.decimals() == 3 and p.p_cur.suffix() == " A"
    assert wait(app, lambda: abs(p.p_volt.value() - 5.0) < 1e-6 and abs(p.p_cur.value() - 1.0) < 1e-6, p)   # the supply's setpoints
    p.p_volt.setValue(12.5)
    p.p_cur.setValue(2.25)
    pump(app, 0.6, [p])
    st = ctx.manager.instrument_state(pid)
    assert st["vset"] == 5.0 and st["iset"] == 1.0                              # typing alone sends nothing
    p.p_set_v.click()
    assert wait(app, lambda: ctx.manager.instrument_state(pid)["vset"] == 12.5, p)
    p.p_cur.lineEdit().returnPressed.emit()                                      # Enter in the field
    assert wait(app, lambda: ctx.manager.instrument_state(pid)["iset"] == 2.25, p)
    assert p.p_volt.value() == 12.5 and p.p_cur.value() == 2.25


def test_supply_setpoints_follow_the_instrument_unless_being_edited(app, env):
    ctx, mid, pid, p = env
    select(p, pid)
    pump(app, 0.4, [p])
    ctx.manager.instrument_command(pid, "set_voltage", 7.0)
    ctx.manager.instrument_command(pid, "set_current", 3.0)
    p._hold_until = 0.0
    assert wait(app, lambda: abs(p.p_volt.value() - 7.0) < 1e-6 and abs(p.p_cur.value() - 3.0) < 1e-6, p)
    p.p_volt.setValue(9.0)                                                       # the user is typing
    ctx.manager.instrument_command(pid, "set_voltage", 8.0)
    pump(app, 0.7, [p])
    assert p.p_volt.value() == 9.0


def test_supply_output_asks_once_per_session_for_on_and_never_for_off_and_adds_events(app, env, monkeypatch):
    ctx, mid, pid, p = env
    select_ready(app, p, pid)
    calls = ask_log(monkeypatch)
    assert wait(app, lambda: p.p_out.text() == "Output: OFF", p)
    p.p_out.click()
    assert wait(app, lambda: p.p_out.text() == "Output: ON", p)
    assert len(calls) == 1 and "Bench PSU" in calls[0][1] and "5.000 V / 1.000 A limit" in calls[0][1]
    assert "powered" in calls[0][1]
    assert wait(app, lambda: ctx.manager.instrument_state(pid)["output"] is True, p)
    labels = [e.label for e in ctx.live.events.all() if e.source_id == pid]
    assert labels[-1] == "Output on"
    p.p_out.click()                                                              # off: no question
    assert wait(app, lambda: p.p_out.text() == "Output: OFF", p)
    assert len(calls) == 1 and wait(app, lambda: ctx.manager.instrument_state(pid)["output"] is False, p)
    p.p_out.click()                                                              # on again: already agreed to this session
    assert wait(app, lambda: p.p_out.text() == "Output: ON", p)
    assert len(calls) == 1
    labels = [e.label for e in ctx.live.events.all() if e.source_id == pid]
    assert labels.count("Output on") == 2 and labels.count("Output off") == 1
    p.p_out.click()


def test_declining_the_confirmation_leaves_the_output_off(app, env, monkeypatch):
    ctx, mid, pid, p = env
    select_ready(app, p, pid)
    calls = ask_log(monkeypatch, No)
    p.p_out.click()
    pump(app, 0.5, [p])
    assert len(calls) == 1 and ctx.manager.instrument_state(pid)["output"] is False
    assert not [e for e in ctx.live.events.all() if e.source_id == pid and e.label == "Output on"]
    assert pid not in dc._OUTPUT_CONFIRMED


def test_connecting_never_switches_the_output_and_the_readouts_show_v_i_p(app, env, monkeypatch):
    ctx, mid, pid, p = env
    select_ready(app, p, pid)
    assert ctx.manager.instrument_state(pid)["output"] is False
    assert wait(app, lambda: p.p_v_lbl.text() != "--", p)
    assert p.p_v_lbl.text().endswith(" V") and p.p_i_lbl.text().endswith(" A") and p.p_p_lbl.text().endswith(" W")
    assert float(p.p_v_lbl.text().split()[0]) < 0.1                              # output off: nothing is delivered
    ask_log(monkeypatch)
    p.p_out.click()
    assert wait(app, lambda: p.p_v_lbl.text().startswith("4.") or p.p_v_lbl.text().startswith("5."), p), p.p_v_lbl.text()
    assert wait(app, lambda: p.p_p_lbl.text().endswith(" W") and not p.p_p_lbl.text().startswith("0.00"), p)
    p.p_out.click()


def test_a_refused_supply_command_shows_the_message_and_not_a_dialog(app, env, monkeypatch):
    ctx, mid, pid, p = env
    select_ready(app, p, pid)
    boxes = []
    for name in ("warning", "critical", "information"):
        monkeypatch.setattr(QtWidgets.QMessageBox, name, staticmethod(lambda *a, **k: boxes.append(a) or Yes))
    ctx.manager.disconnect(pid)
    p.p_set_v.click()
    assert wait(app, lambda: "not connected" in p.p_status.text(), p), p.p_status.text()
    assert not boxes
    assert wait(app, lambda: p.p_out.text() == "Output: --" and not p.p_out.isEnabled(), p)


# ------------------------------------------------------------------------------------------------ Sweep on a supply
@pytest.fixture
def venv(app, tmp_path):
    ctx, mid, pid = bench(tmp_path)
    p = create_panel(ctx, "sweep")
    p.resize(560, 700)
    p.show()
    pump(app, 0.3, [p])
    yield ctx, mid, pid, p
    p.cleanup()
    p.deleteLater()
    ctx.shutdown()


def pick_device(p, sid):
    p.set_target(f"{sid}|voltage")


def test_voltage_control_lists_the_ppk2s_and_the_supply_but_not_a_meter_or_uart(app, venv):
    ctx, mid, pid, p = venv
    names = [p.combo.itemText(i) for i in range(p.combo.count())]
    assert names == ["PPK A · Voltage", "Bench PSU · Voltage", "Bench PSU · Current limit"]
    assert all(not str(p.combo.itemData(i)).startswith(mid) for i in range(p.combo.count()))
    entries = QtWidgets.QMenu()
    p.fill_card_menu(entries)
    sub = [a for a in entries.actions() if a.text() == "Device"][0].menu()
    assert [a.text() for a in sub.actions() if a.isCheckable()] == ["PPK A", "Bench PSU · Voltage", "Bench PSU · Current limit"]
    pick_device(p, pid)
    assert p.title == "Bench PSU - Sweep" and p.source_id == pid


def test_a_supply_has_the_0_to_60_v_range_everywhere_and_ppk2_keeps_its_own(app, venv):
    ctx, mid, pid, p = venv
    ppk = p.source_id
    assert (p._profile.lo, p._profile.hi) == (MIN_MV, MAX_MV) and (p.item.y_lo, p.item.y_hi) == (0.4, 5.4) and p.target().kind != KIND_PSU
    pick_device(p, pid)
    assert (p._profile.lo, p._profile.hi) == (0, 60000) and p.target().kind == KIND_PSU
    assert p.item.y_lo < 0 and p.item.y_hi > 60
    assert p.vb.viewRange()[1][0] == pytest.approx(p.item.y_lo) and p.vb.viewRange()[1][1] == pytest.approx(p.item.y_hi)
    assert p.table.cellWidget(0, 1).maximum() == 60.0 and p.table.cellWidget(0, 1).minimum() == 0.0
    # the mode row has no "switch to Source mode" for a supply, and the end action is the output
    assert not p.mode_btn.isVisibleTo(p.config_dialog) and "power supply" in p.mode_lbl.text()
    assert p.end.itemText(2) == "Switch the output off"
    # 12 V and 0 V are fine for a supply; 61 V is not
    p.set_program(parse_text("12V 10s, 0V 5s, 60V 5s"))
    assert p._problems() == [] and p.b_run.isEnabled()
    p.set_program(Program([Segment(61000, 5.0)]))
    assert p._problems() and "OWON SPE6053 range (0-60 V)" in p._problems()[0] and not p.b_run.isEnabled()
    assert "outside" in p.status.text()
    # dragging snaps / clamps to the supply range
    p.set_program(Program([Segment(3300, 5.0)]))
    p._grab(0, "top", 0.0, 100.0, True)
    assert p.program.segments[0].mv == 60000
    p._grab(0, "top", 0.0, 12.34, True)
    assert p.program.segments[0].mv == 12300
    p._grab(0, "top", 0.0, -5.0, True)
    assert p.program.segments[0].mv == 0
    # back to the PPK2: its range, constants and colours as before
    pick_device(p, ppk)
    assert (p._profile.lo, p._profile.hi) == (MIN_MV, MAX_MV) and (p.item.y_lo, p.item.y_hi) == (0.4, 5.4) and p.target().kind != KIND_PSU
    assert p.end.itemText(2) == "Switch the DUT supply off"
    p.set_program(Program([Segment(12000, 5.0)]))
    assert p._problems() and "PPK2 range (0.8-5 V)" in p._problems()[0]
    p._grab(0, "top", 0.0, 100.0, True)
    assert p.program.segments[0].mv == MAX_MV
    assert vm.volt_color(0, 255, 0, 60000).name() == vm.volt_color(MIN_MV).name()
    assert vm.volt_color(60000, 255, 0, 60000).name() == vm.volt_color(MAX_MV).name()


def run_to_end(app, p, seconds=15.0):
    end = time.time() + seconds
    while time.time() < end:
        p.refresh()
        app.processEvents()
        if p.runner is not None and not p.runner.active:
            return True
        time.sleep(0.03)
    return False


def test_a_program_runs_on_the_simulated_supply_with_events_and_a_confirmation_that_says_the_output_is_off(app, venv, monkeypatch):
    ctx, mid, pid, p = venv
    pick_device(p, pid)
    calls = ask_log(monkeypatch)
    p.time_scale = 25.0
    p.set_program(parse_text("4V 5s, 9V 5s, 12V 5s, then off"))
    p.start_at.setCurrentIndex(0)
    p.run()
    assert len(calls) == 1
    text = calls[0][1]
    assert "Run this program on Bench PSU (OWON SPE6053, 0-60 V)?" in text and "up to 12.00 V (current limit 1.000 A)" in text
    assert "onto whatever is connected to its terminals for 15 s" in text
    assert "output is currently OFF" in text and "voltage setpoint only" in text and "Device Control" in text
    assert p.runner is not None
    assert run_to_end(app, p) and p.runner.state == "finished", (p.runner.state, p.runner.error)
    assert ctx.manager.instrument_state(pid)["output"] is False                  # end action: output off (never on)
    assert wait(app, lambda: ctx.manager.instrument_state(pid)["vset"] == 12.0)
    assert wait(app, lambda: any(e.label == "Output off" for e in ctx.live.events.all() if e.source_id == pid))
    evs = [e for e in ctx.live.events.all() if e.source_id == pid]
    assert [e.label for e in evs if e.data.get("voltage_step")] == ["4.00 V", "9.00 V", "12.00 V"]
    assert evs[-1].label == "Output off"
    assert not any(e.label == "Output on" for e in evs)                          # the runner never switches the output on


def test_the_confirmation_has_no_output_off_note_when_it_is_on_and_is_asked_once_per_device(app, venv, monkeypatch):
    ctx, mid, pid, p = venv
    pick_device(p, pid)
    ctx.manager.set_dut_power(pid, True)
    assert wait(app, lambda: ctx.manager.instrument_state(pid)["output"] is True)
    calls = ask_log(monkeypatch)
    p.time_scale = 40.0
    p.set_program(parse_text("3V 2s, 6V 2s"))
    p.run()
    assert "currently OFF" not in calls[0][1]
    assert run_to_end(app, p) and p.runner.state == "finished"
    assert wait(app, lambda: ctx.manager.instrument_state(pid)["vset"] == 6.0)
    assert ctx.manager.instrument_state(pid)["output"] is True                   # "keep" leaves the output as it was
    p.run()
    assert run_to_end(app, p)
    assert len(calls) == 1                                                       # already agreed for this device
    ctx.manager.set_dut_power(pid, False)


def test_a_declined_confirmation_runs_nothing(app, venv, monkeypatch):
    ctx, mid, pid, p = venv
    pick_device(p, pid)
    ask_log(monkeypatch, No)
    p.run()
    assert p.runner is None or not p.runner.active
    assert ctx.manager.instrument_state(pid)["vset"] == 5.0


def test_a_step_outside_the_supply_range_is_refused_before_anything_is_sent(app, venv, monkeypatch):
    ctx, mid, pid, p = venv
    pick_device(p, pid)
    warned = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning", staticmethod(lambda parent, title, text, *a, **k: warned.append(text)))
    calls = ask_log(monkeypatch)
    p.set_program(Program([Segment(3000, 1.0), Segment(70000, 1.0)]))
    p.run()
    assert warned and "outside the OWON SPE6053 range (0-60 V)" in warned[0] and not calls
    assert p.runner is None or not p.runner.active
    assert ctx.manager.instrument_state(pid)["vset"] == 5.0
    with pytest.raises(VoltageControlError):
        ctx.manager.set_source_voltage(pid, 61000)
    assert Program([Segment(60000, 1.0)]).problems(0, 60000, "power supply") == []


def test_a_supply_program_needs_a_connected_supply(app, venv, monkeypatch):
    ctx, mid, pid, p = venv
    pick_device(p, pid)
    ctx.manager.disconnect(pid)
    infos = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "information", staticmethod(lambda parent, title, text, *a, **k: infos.append(text)))
    ask_log(monkeypatch)
    p.run()
    assert infos and "Connect Bench PSU first" in infos[0]


def test_the_card_shows_the_supply_setpoint_and_whether_the_output_is_off(app, venv):
    ctx, mid, pid, p = venv
    pick_device(p, pid)
    assert wait(app, lambda: p.output_lbl.text() == "5.00 V · off", p), p.output_lbl.text()
    ctx.manager.set_dut_power(pid, True)
    assert wait(app, lambda: p.output_lbl.text() == "5.00 V", p), p.output_lbl.text()
    ctx.manager.set_dut_power(pid, False)
    assert "Switch" not in p.run_lbl.text()
