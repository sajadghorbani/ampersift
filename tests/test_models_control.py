"""Control pages and charts of the instrument models: Keithley DMM6500 (ranges follow the model), Korad KD3005P (limits follow the
model, in Device Control and Sweep), and the RF attenuator (channel page, one combined chart plot, device tab).
Simulated instruments only - nothing here touches hardware."""
import json
import time

import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtCore, QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.devices.instruments import meter_ranges  # noqa: E402
from app.devices.specs import KIND_ATT, KIND_METER, KIND_PSU, SourceSpec  # noqa: E402
from app.devices.voltage_program import Program, Segment, parse_text  # noqa: E402
from app.ui.panels import attenuator as att_panel  # noqa: E402
from app.ui.panels import devicectl as dc  # noqa: E402
from app.ui.workspace import PanelDock, WorkspaceTab, WorkspaceTabs, create_panel  # noqa: E402

Yes = QtWidgets.QMessageBox.StandardButton.Yes


@pytest.fixture(scope="module")
def app():
    return get_app()


@pytest.fixture(scope="module")
def bench(app, tmp_path_factory):
    """A context with a simulated XDM, DMM6500, OWON supply, Korad supply and attenuator, all connected."""
    ctx = make_ctx(tmp_path_factory.mktemp("models"), n_ppk=0, n_uart=0, connect=False)
    ctx.set_live_window(20.0)
    ids = {}
    for key, spec in (("xdm", SourceSpec.new(KIND_METER, "XDM", simulated=True, speed="F")),
                      ("dmm", SourceSpec.new(KIND_METER, "DMM6500", simulated=True, model="dmm6500", connection="tcp", host="10.0.0.5")),
                      ("owon", SourceSpec.new(KIND_PSU, "OWON PSU", simulated=True)),
                      ("korad", SourceSpec.new(KIND_PSU, "Korad", simulated=True, model="kd3005p", baudrate=9600)),
                      ("att", SourceSpec.new(KIND_ATT, "Attenuator", simulated=True))):
        ids[key] = ctx.manager.add(spec).id
    ctx.ids = ids
    ctx.sources_changed.emit()
    ctx.manager.connect_all()
    end = time.time() + 10
    while time.time() < end and not all(ctx.manager.snapshot()[i].state.value == "running" for i in ids.values()):
        app.processEvents()
        time.sleep(0.05)
    while time.time() < end and not ctx.manager.instrument_state(ids["att"]).get("att"):
        app.processEvents()
        time.sleep(0.05)
    yield ctx
    ctx.shutdown()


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


def select(app, panel, sid):
    panel.combo.setCurrentIndex(panel.combo.findData(sid))
    pump(app, 0.3, [panel])


@pytest.fixture
def ctl(app, bench):
    p = create_panel(bench, "devicectl")
    p.resize(420, 320)
    p.show()
    pump(app, 0.2, [p])
    yield p
    p.cleanup()
    p.deleteLater()


@pytest.fixture
def volt(app, bench):
    p = create_panel(bench, "sweep")
    p.resize(560, 700)
    p.show()
    pump(app, 0.2, [p])
    yield p
    p.cleanup()
    p.deleteLater()


def ask_log(monkeypatch, answer=Yes):
    calls = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "question",
                        staticmethod(lambda parent, title, text, *a, **k: calls.append((title, text)) or answer))
    return calls


# ------------------------------------------------------------------------------------------------ DMM6500
def test_the_dmm6500_page_lists_the_models_functions_and_ranges(app, bench, ctl):
    select(app, ctl, bench.ids["dmm"])
    assert ctl.stack.currentIndex() == 2 and ctl._meter_model == "dmm6500"
    assert ctl.m_func.count() == 12 and ctl.m_func.itemText(0) == "DC voltage"
    labels = [ctl.m_range.itemText(i) for i in range(ctl.m_range.count())]
    assert labels == ["Auto"] + [l for l, _v in meter_ranges("dmm6500", "VOLT:DC")] and labels[1] == "100 mV"
    assert ctl.port_lbl.text() == "simulated"
    select(app, ctl, bench.ids["xdm"])                                         # the same page for the XDM has the XDM's list
    assert ctl._meter_model == "xdm1041" and ctl.m_range.itemText(1) == "500 mV"
    select(app, ctl, bench.ids["dmm"])
    assert ctl.m_range.itemText(1) == "100 mV"                                 # ... and back


def test_a_saved_range_that_the_model_does_not_list_is_kept(app, bench, ctl):
    select(app, ctl, bench.ids["dmm"])
    ctl._fill_ranges("VOLT:DC", "7")
    assert ctl.m_range.currentData() == "7" and ctl.m_range.count() == len(meter_ranges("dmm6500", "VOLT:DC")) + 2


def test_dmm6500_function_range_and_speed_reach_the_simulated_instrument(app, bench, ctl):
    sid = bench.ids["dmm"]
    select(app, ctl, sid)
    assert wait(app, lambda: ctl.m_readout.text().endswith(" V") and ctl.m_readout.text() != "--", ctl)
    ctl.m_func.setCurrentIndex(ctl.m_func.findData("CURR:DC"))
    assert wait(app, lambda: bench.manager.instrument_state(sid)["function"] == "CURR:DC", ctl)
    assert ctl.m_range.itemText(1) == meter_ranges("dmm6500", "CURR:DC")[0][0] and ctl.m_range.isEnabled()
    value = meter_ranges("dmm6500", "CURR:DC")[2][1]
    ctl.m_range.setCurrentIndex(ctl.m_range.findData(value))
    tr = bench.manager.workers[sid].transport
    assert wait(app, lambda: tr.params.range == value and tr.function == "CURR:DC", ctl)
    ctl.m_speed.setCurrentIndex(ctl.m_speed.findData("L"))
    assert wait(app, lambda: bench.manager.instrument_state(sid)["speed"] == "L", ctl)
    ctl.m_func.setCurrentIndex(ctl.m_func.findData("FREQ"))                   # a function without a range
    assert wait(app, lambda: bench.manager.instrument_state(sid)["function"] == "FREQ", ctl)
    assert not ctl.m_range.isEnabled() and ctl.m_range.count() == 1
    bench.manager.instrument_command(sid, "set_function", "VOLT:DC", "AUTO")
    bench.manager.instrument_command(sid, "set_speed", "M")


# -------------------------------------------------------------------------------------------- Korad supply
def test_the_korad_page_uses_the_models_limits_and_the_owon_keeps_its_own(app, bench, ctl, monkeypatch):
    select(app, ctl, bench.ids["korad"])
    assert ctl.stack.currentIndex() == 3
    assert ctl.p_volt.maximum() == 30.0 and ctl.p_volt.decimals() == 2 and ctl.p_cur.maximum() == 5.0
    assert "Korad KD3005P" in ctl.p_volt.toolTip() and "0-30 V" in ctl.p_volt.toolTip()
    select(app, ctl, bench.ids["owon"])
    assert ctl.p_volt.maximum() == 60.0 and ctl.p_volt.decimals() == 3 and ctl.p_cur.maximum() == 5.0
    select(app, ctl, bench.ids["korad"])
    ctl.p_volt.setValue(12.5)
    ctl.p_set_v.click()
    assert wait(app, lambda: abs(bench.manager.instrument_state(bench.ids["korad"])["vset"] - 12.5) < 0.01, ctl)
    calls = ask_log(monkeypatch, QtWidgets.QMessageBox.StandardButton.No)
    dc._OUTPUT_CONFIRMED.discard(bench.ids["korad"])
    ctl.p_out.click()
    assert len(calls) == 1 and "Korad" in calls[0][1] and "Korad KD3005P (0-30 V / 0-5 A)" in calls[0][1]
    assert bench.manager.instrument_state(bench.ids["korad"])["output"] is False


def test_voltage_control_takes_the_range_of_the_chosen_supply(app, bench, volt, monkeypatch):
    volt.set_target(f"{bench.ids['korad']}|voltage")
    assert (volt._profile.lo, volt._profile.hi) == (0, 30000) and volt._profile.device == "Korad KD3005P" and volt.target().kind == "psu"
    assert volt.item.y_hi < 40 and volt.table.cellWidget(0, 1).maximum() == 30.0
    assert "0-30 V" in volt.mode_lbl.text() and "Korad KD3005P" in volt.mode_lbl.text()
    volt.set_program(Program([Segment(31000, 2.0)]))
    probs = volt._problems()
    assert probs and "Korad KD3005P range (0-30 V)" in probs[0] and not volt.b_run.isEnabled()
    warned = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning", staticmethod(lambda p, t, text, *a, **k: warned.append(text)))
    calls = ask_log(monkeypatch)
    volt.run()
    assert warned and "outside the Korad KD3005P range (0-30 V)" in warned[0] and not calls
    assert bench.manager.instrument_state(bench.ids["korad"])["vset"] != 31.0
    volt._grab(0, "top", 0.0, 100.0, True)                                      # dragging clamps to the model's limit
    assert volt.program.segments[0].mv == 30000
    volt.set_target(f"{bench.ids['owon']}|voltage")
    volt.set_program(Program([Segment(48000, 2.0)]))
    assert (volt._profile.lo, volt._profile.hi) == (0, 60000) and volt._profile.device == "OWON SPE6053" and volt._problems() == []
    assert volt.b_run.isEnabled()


def test_a_short_program_runs_on_the_simulated_korad(app, bench, volt, monkeypatch):
    sid = bench.ids["korad"]
    volt.set_target(f"{sid}|voltage")
    calls = ask_log(monkeypatch)
    volt.time_scale = 25.0
    volt.set_program(parse_text("4V 5s, 9V 5s, 12V 5s, then off"))
    volt.run()
    assert len(calls) == 1 and "Korad (Korad KD3005P, 0-30 V)" in calls[0][1] and "up to 12.00 V" in calls[0][1]
    assert volt.runner is not None
    end = time.time() + 15
    while time.time() < end and volt.runner.active:
        volt.refresh()
        app.processEvents()
        time.sleep(0.02)
    assert volt.runner.state == "finished", (volt.runner.state, volt.runner.error)
    assert wait(app, lambda: abs(bench.manager.instrument_state(sid)["vset"] - 12.0) < 0.01)
    labels = [e.label for e in bench.live.events.all() if e.source_id == sid and e.data.get("voltage_step")]
    assert labels[-3:] == ["4.00 V", "9.00 V", "12.00 V"]
    assert bench.manager.instrument_state(sid)["output"] is False               # the runner never switches the output on


# --------------------------------------------------------------------------------------------- attenuator
def type_db(field, value):
    """Type a value into a channel's big number box and press Enter."""
    field.edit.setText(f"{value}")
    field.edit.editingFinished.emit()


def test_the_attenuator_page_sets_a_channel_as_it_is_edited(app, bench, ctl):
    sid = bench.ids["att"]
    select(app, ctl, sid)
    card = ctl.att_card
    assert ctl.stack.currentIndex() == 5 and ctl.title == "Attenuator - Control" and card.title.text() == "RC4DAT-6G-60"
    assert len(card.channels) == 4 and all(c.field._hi == 63.0 and c.field._step == 0.25 for c in card.channels)
    assert not ctl.btns_w.isVisible()                                              # the card has its own settings / connect buttons
    assert wait(app, lambda: all(c.field.isEnabled() for c in card.channels), ctl)
    assert wait(app, lambda: card.channels[0].value() == 63.0, ctl)                # the device's values (the simulator starts at maximum)
    type_db(card.channels[1].field, 25.25)
    assert wait(app, lambda: bench.manager.instrument_state(sid)["att"][1] == 25.25, ctl)      # sent about 0.2 s after the edit
    assert bench.manager.instrument_state(sid)["att"][0] == 63.0                   # the other channels are untouched
    card.channels[2].field.down.click()                                            # the arrows step by 0.25 dB (down from the maximum)
    assert wait(app, lambda: bench.manager.instrument_state(sid)["att"][2] == 62.75, ctl)
    card.channels[3].slider.setValue(int(round(10.0 / 0.25)))                      # the slider sends too
    assert wait(app, lambda: bench.manager.instrument_state(sid)["att"][3] == 10.0, ctl)
    assert not hasattr(card, "b_apply") and not hasattr(card, "all_field")           # nothing to apply: every edit is sent by itself
    ev = [e.label for e in bench.live.events.all() if e.source_id == sid]
    assert "CH2 25.25 dB" in ev and "CH3 62.75 dB" in ev and "CH4 10 dB" in ev


def test_a_channel_that_is_switched_off_is_locked(app, bench, ctl):
    sid = bench.ids["att"]
    select(app, ctl, sid)
    card = ctl.att_card
    assert wait(app, lambda: all(c.field.isEnabled() for c in card.channels), ctl)
    bench.manager.set_attenuation(sid, None, 30.0)
    assert wait(app, lambda: all(c.value() == 30.0 for c in card.channels), ctl, seconds=10)
    card.channels[2].switch.setChecked(False)
    assert not card.channels[2].field.isEnabled() and not card.channels[2].slider.isEnabled()      # its controls are locked
    type_db(card.channels[1].field, 12)                                             # the others can still be changed
    assert wait(app, lambda: bench.manager.instrument_state(sid)["att"] == [30.0, 12.0, 30.0, 30.0], ctl)
    assert not card.channels[2].field.edit.isEnabled() and not card.channels[2].field.up.isEnabled()          # (box, arrows and slider)
    card.channels[2].switch.setChecked(True)
    assert card.channels[2].field.isEnabled() and card.channels[2].slider.isEnabled()


def test_the_attenuator_page_follows_the_instrument_but_not_while_editing(app, bench, ctl):
    sid = bench.ids["att"]
    select(app, ctl, sid)
    card = ctl.att_card
    bench.manager.set_attenuation(sid, 3, 33.5)                                  # changed elsewhere (a script, the web page)
    assert wait(app, lambda: card.channels[2].value() == 33.5, ctl, seconds=10), card.channels[2].value()
    card.channels[3].field.edit.setFocus()
    card.channels[3].field.set_value(7.0)                                        # a pending edit of CH4 is not overwritten
    card.channels[3].held_until = time.monotonic() + 3.0
    bench.manager.set_attenuation(sid, 4, 44.0)
    pump(app, 1.5, [ctl])
    assert card.channels[3].value() == 7.0


def test_a_refused_attenuator_command_shows_message_and_hint_in_the_card(app, bench, tmp_path, monkeypatch):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    sid = ctx.manager.add(SourceSpec.new(KIND_ATT, "Att2", simulated=True)).id
    ctx.sources_changed.emit()
    p = create_panel(ctx, "devicectl")
    p.resize(520, 520)
    p.show()
    pump(app, 0.3, [p])
    card = p.att_card
    assert not any(c.field.isEnabled() for c in card.channels)                                      # locked until connected ...
    card.b_link.click()
    assert wait(app, lambda: ctx.manager.snapshot()[sid].state.value == "running" and card.channels[0].field.isEnabled(), p)
    boxes = []
    for name in ("warning", "critical", "information", "question"):
        monkeypatch.setattr(QtWidgets.QMessageBox, name, staticmethod(lambda *a, **k: boxes.append(a) or Yes))
    ctx.manager.disconnect(sid)
    card._commit(1, 12.0)                                                        # (the card has not noticed yet)
    assert wait(app, lambda: "not connected" in card.status.text(), p), card.status.text()
    assert "Connect the device first" in card.status.text() or "Connect the instrument first" in card.status.text()
    assert card.status.toolTip() == card.status.text() and not boxes
    p.cleanup()
    p.deleteLater()
    ctx.shutdown()


def test_the_attenuator_card_fits_a_small_card_and_has_no_settings_or_info_tabs(app, bench):
    p = create_panel(bench, "devicectl")
    dock = PanelDock(p)
    dock.resize(420, 520)
    dock.show()
    select(app, p, bench.ids["att"])
    pump(app, 0.5, [p])
    assert p.att_card.grid.columns == 1                                          # narrow: one column of channel cards, scrolling inside the card
    assert p.att_card.scroll.verticalScrollBar().maximum() > 0
    dock.resize(760, 640)
    pump(app, 0.5, [p])
    assert p.att_card.grid.columns == 2
    for _ in range(40):
        p.refresh()
        time.sleep(0.02)
        app.processEvents()
    assert not p.tabs.tabBar().isVisibleTo(p) and p.tabs.currentIndex() == 0         # the card is the whole content: no Settings / Info tabs
    assert not p.btns_w.isVisibleTo(p) and p.port_lbl.text() == "simulated"
    select(app, p, bench.ids["korad"])
    assert p.tabs.tabBar().isVisibleTo(p) and p.btns_w.isVisibleTo(p)               # the other kinds keep theirs
    select(app, p, bench.ids["att"])
    assert not p.tabs.tabBar().isVisibleTo(p)
    dock.close()
    p.cleanup()


def test_connect_disconnect_refresh_and_settings_work_from_the_card(app, bench, ctl, monkeypatch):
    sid = bench.ids["att"]
    select(app, ctl, sid)
    card = ctl.att_card
    seen = []
    bench.status_message.connect(seen.append)

    def boom(parent, spec):
        raise RuntimeError("no dialog for this kind")
    monkeypatch.setattr(att_panel, "edit_source_dialog", boom)
    card.b_cfg.click()                                                           # (guarded: must not raise or abort)
    assert seen and "Cannot edit Attenuator" in seen[-1]
    card.b_link.click()                                                          # connected: disconnects
    assert wait(app, lambda: not bench.manager.is_active(sid))
    assert wait(app, lambda: not card.channels[0].field.isEnabled() and not card.b_read.isEnabled(), ctl)
    card.b_link.click()                                                          # and connects again
    assert wait(app, lambda: card.channels[0].field.isEnabled() and bench.manager.snapshot()[sid].state.value == "running", ctl)
    bench.manager.set_attenuation(sid, 1, 41.0)
    card.channels[0].held_until = 0.0
    card.b_read.click()
    assert wait(app, lambda: card.channels[0].value() == 41.0 and "Read from the attenuator" in card.status.text(), ctl)


# ------------------------------------------------------------------------------------------------ chart
def chart_for(bench, sid, size=(700, 360)):
    p = create_panel(bench, "series", {"sync_group": "A"})
    p.set_device(("live", sid))
    w = QtWidgets.QWidget()
    lay = QtWidgets.QVBoxLayout(w)
    lay.addWidget(p)
    w.resize(*size)
    w.show()
    return w, p


def test_the_attenuator_chart_draws_the_four_channels_in_one_plot(app, bench):
    sid = bench.ids["att"]
    w, p = chart_for(bench, sid)
    bench.manager.set_attenuation(sid, 1, 15.0)
    bench.manager.set_attenuation(sid, 2, 25.25)
    bench.manager.set_attenuation(sid, 3, 10.0)
    bench.manager.set_attenuation(sid, 4, 58.0)
    assert wait(app, lambda: bench.manager.instrument_state(sid)["att"] == [15.0, 25.25, 10.0, 58.0], None)
    pump(app, 2.5, [p])
    assert p.enabled_channels() == ["CH1", "CH2", "CH3", "CH4"]
    assert [(l.name, l.members) for l in p._lanes] == [("CH1", (0, 1, 2, 3))]
    lane = p._lanes[0]
    assert lane.unit == "dB" and len(lane.extra) == 3 and lane.legend.isVisible()
    assert [lbl.text for _s, lbl in lane.legend.items] == ["CH1", "CH2", "CH3", "CH4"]
    lines = [lane.curve] + [c for c, _d in lane.extra]
    pens = [(l.opts["pen"].color().name(), l.opts["pen"].style()) for l in lines]
    assert len(set(pens)) == 4                                                   # four distinguishable lines
    for ln in lines:
        assert len(ln.getData()[0]) > 2
    last = [float(ln.getData()[1][-1]) for ln in lines]
    assert last == [15.0, 25.25, 10.0, 58.0]
    txt = lane.text.toPlainText()
    assert "CH1 15 · CH2 25.25 · CH3 10 · CH4 58 dB" in txt and "min" not in txt
    assert lane.axis_y.tickStrings([0.5, 1.0], 1, 0.5) == ["0.5 dB", "1.0 dB"]            # no "mdB" prefix
    # hovering marks every channel's reading and the compact line follows the cursor
    t = sum(p.vb.viewRange()[0]) / 2
    p._mouse_moved(lane.vb.mapViewToScene(QtCore.QPointF(t, 40)))
    assert "cursor" in lane.text.toPlainText() and len(lane.hit.getData()[0]) == 4
    p._mouse_left()
    # channel menu: one channel off leaves a combined plot of the other three
    p.set_channel("CH3", False)
    pump(app, 0.4, [p])
    assert [(l.name, l.members) for l in p._lanes] == [("CH1", (0, 1, 3))] and len(p._lanes[0].extra) == 2
    p.set_channel("CH3", True)
    pump(app, 0.3, [p])
    cfg = json.loads(json.dumps(p.to_config()))
    assert cfg["device"] == ["live", sid]
    w.close()
    p.cleanup()


def test_other_channels_of_one_unit_share_a_plot_and_the_supply_keeps_its_plots(app, bench):
    w, p = chart_for(bench, bench.ids["owon"])
    pump(app, 0.8, [p])
    assert [(l.name, l.members) for l in p._lanes] == [("V", (0,)), ("I", (1,))]
    p.set_channel("Vset", True)
    p.set_channel("P", True)
    pump(app, 0.5, [p])
    assert [(l.name, l.members) for l in p._lanes] == [("V", (0,)), ("I", (1,)), ("P", (2,))]
    assert len(p._lanes[0].setpoint.getData()[0]) > 1 and p._lanes[0].legend.isVisible()   # V and its setpoint: one plot
    assert not p._lanes[1].legend.isVisible()
    w.close()
    p.cleanup()


# ---------------------------------------------------------------------------------------- workspace
def test_a_device_tab_and_the_instruments_preset_build_for_the_attenuator(app, bench):
    sid = bench.ids["att"]
    tabs = WorkspaceTabs(bench)
    tab = tabs.open_device_tab(sid)
    assert sorted(p.panel_type for p in tab.panels()) == ["attenuator", "series"] and tab.preset == "instrument"      # (its own control card)
    chart = next(p for p in tab.panels() if p.panel_type == "series")
    ctl = next(p for p in tab.panels() if p.panel_type == "attenuator")
    assert chart.ref == ("live", sid) and chart.pinned and ctl.source_id == sid and ctl.pinned
    assert chart.title == "Attenuator - Chart" and ctl.title == "Attenuator - Attenuator Control"
    dock = tab.docks[ctl.panel_id]                                                    # the attenuator card is only its content:
    assert dock.titleBarWidget() is not dock.title_bar and dock.titleBarWidget().maximumHeight() == 0       # no title strip or buttons
    assert ctl.contextMenuPolicy() == QtCore.Qt.ContextMenuPolicy.CustomContextMenu                         # (its options: right-click)
    assert tab.docks[chart.panel_id].titleBarWidget() is tab.docks[chart.panel_id].title_bar               # the chart keeps its own
    assert tabs.open_device_tab(sid) is tab and tabs.count() == 1
    tabs.clear_all()
    t2 = WorkspaceTab(bench, "Instruments")
    t2.apply_preset("instruments")
    charts = [p for p in t2.panels() if p.panel_type == "series"]
    ctls = [p for p in t2.panels() if p.panel_type in ("devicectl", "attenuator")]
    assert len(charts) == len(ctls) == 5 and sid in [c.source_id for c in ctls]
    assert [p.panel_type for p in ctls if p.source_id == sid] == ["attenuator"]
    assert ("live", sid) in [c.ref for c in charts]
    t2.clear()
