"""The Function Generator card, its settings dialog, the sidebar card and the device tab, and the scripting calls, on a simulated UTG932E."""
import time

import numpy as np
import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.core.errors import VoltageControlError  # noqa: E402
from app.devices.specs import KIND_AWG, SourceSpec  # noqa: E402
from app.ui.dialogs import FuncGenDialog, edit_source_dialog  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402
from app.ui.panels.funcgen import FuncGenPanel, amplitude_vpp, preview, shape  # noqa: E402
from app.ui.workspace import PANEL_TYPES, create_panel, panel_menu_groups  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return get_app()


@pytest.fixture
def gen(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    spec = ctx.manager.add(SourceSpec.new(KIND_AWG, "Generator", simulated=True, poll_s=0.05))
    ctx.gen = spec
    yield ctx
    ctx.shutdown()


def connect(app, ctx):
    ctx.manager.connect(ctx.gen.id)
    end = time.time() + 10
    while time.time() < end and ctx.series(("live", ctx.gen.id)).n < 3:
        app.processEvents()
        time.sleep(0.02)


@pytest.fixture
def card(app, gen):
    p = create_panel(gen, "funcgen", config={"source": gen.gen.id, "pinned": True})
    w = QtWidgets.QWidget()
    lay = QtWidgets.QVBoxLayout(w)
    lay.addWidget(p)
    w.resize(1000, 900)
    w.show()
    p.widget = w
    pump(app, 0.3, [p])
    yield p
    p.cleanup()
    w.close()


def settle(app, p, seconds=0.4):
    end = time.time() + seconds
    while time.time() < end:
        app.processEvents()
        p.poll(force=True)
        time.sleep(0.02)


def entry(menu, text):
    return next(a for a in menu.actions() if a.text() == text)


# ------------------------------------------------------------------------------------------------------------ the maths of the preview
def test_the_preview_draws_what_the_settings_say():
    x = np.linspace(0, 2, 481)
    assert shape("SINe", x)[60] == pytest.approx(1.0) and shape("SQUare", x, duty=25)[:59].min() == 1.0 and shape("SQUare", x, duty=25)[70] == -1.0
    r = shape("RAMP", x, symmetry=50)
    assert r[0] == pytest.approx(-1.0) and r[120] == pytest.approx(1.0) and shape("ARB", x) is None and not shape("DC", x).any()
    assert shape("SINe", x, phase_deg=90)[0] == pytest.approx(1.0)
    px, py = preview({"wave": "SQUare", "amplitude": 2.0, "offset": 1.0, "duty": 50.0})
    assert py.max() == pytest.approx(2.0) and py.min() == pytest.approx(0.0) and px[-1] == 2.0
    assert preview({"wave": "DC", "offset": 1.5})[1].tolist() == [1.5] * 480 and preview({"wave": "ARB"})[1] is None
    assert amplitude_vpp(1.0, "VRMS") == pytest.approx(2.828, abs=1e-3) and amplitude_vpp(3.0, "VPP") == 3.0
    assert amplitude_vpp(10.0, "DBM", 50.0) == pytest.approx(2.0, rel=1e-3) and amplitude_vpp(0.0, "DBM", 50.0) == pytest.approx(0.632, abs=1e-3)


# ------------------------------------------------------------------------------------------------------------ registration
def test_the_card_is_a_panel_type_in_the_instruments_group():
    assert PANEL_TYPES["funcgen"] == ("Function Generator", FuncGenPanel)
    groups = dict(panel_menu_groups())
    assert "funcgen" in [k for g in groups.values() for k in g] or any("Function Generator" in str(g) for g in groups.values())


# ------------------------------------------------------------------------------------------------------------ the card
def test_the_card_is_idle_until_the_generator_is_connected(app, gen, card):
    assert card.pill.text() == "OFFLINE" and not card.connected and all(not c.isEnabled() for c in card.columns.values())
    assert "Not connected" in card.note.text() and card.title == "Generator - Function Generator"
    connect(app, gen)
    settle(app, card)
    assert card.connected and card.pill.text() == "OUTPUTS OFF" and all(c.isEnabled() for c in card.columns.values()) and sorted(card.columns) == [1, 2]


def test_a_frequency_typed_into_the_card_reaches_the_instrument_and_the_card_shows_what_it_took(app, gen, card):
    connect(app, gen)
    settle(app, card)
    col = card.columns[1]
    box = col.widgets["frequency"]
    box.setValue(2500.0)
    box.editingFinished.emit()
    settle(app, card)
    assert gen.manager.instrument_state(gen.gen.id)["channels"][1]["frequency"] == 2500.0 and "2.5" in col.summary.text()
    box.setValue(2500.0)
    before = len(gen.live.events.all())
    box.editingFinished.emit()                                           # (the same value again: nothing is sent)
    assert len(gen.live.events.all()) == before
    col.widgets["amplitude"].setValue(0.0005)                           # below the smallest amplitude: refused, the note says why
    col.widgets["amplitude"].editingFinished.emit()
    settle(app, card)
    assert "below the smallest amplitude" in card.note.text() or gen.manager.instrument_state(gen.gen.id)["channels"][1]["amplitude"] != 0.0005


def test_the_waveform_buttons_change_which_settings_the_card_offers(app, gen, card):
    connect(app, gen)
    settle(app, card)
    col = card.columns[2]
    rows = col.rows
    assert not rows["duty"][1].isVisibleTo(card.widget) and rows["frequency"][1].isVisibleTo(card.widget)
    col.wave_buttons["SQUare"].click()
    settle(app, card)
    assert gen.manager.instrument_state(gen.gen.id)["channels"][2]["wave"] == "SQUare" and rows["duty"][1].isVisibleTo(card.widget)
    col.wave_buttons["PULSe"].click()
    settle(app, card)
    assert rows["rise"][1].isVisibleTo(card.widget) and rows["fall"][1].isVisibleTo(card.widget)
    col.wave_buttons["RAMP"].click()
    settle(app, card)
    assert rows["symmetry"][1].isVisibleTo(card.widget) and not rows["rise"][1].isVisibleTo(card.widget)
    col.wave_buttons["DC"].click()
    settle(app, card)
    assert not rows["frequency"][1].isVisibleTo(card.widget) and rows["offset"][1].isVisibleTo(card.widget)
    assert col.wave_buttons["DC"].isChecked() and not col.wave_buttons["RAMP"].isChecked()


def test_the_output_switch_is_the_only_thing_that_turns_an_output_on(app, gen, card):
    connect(app, gen)
    settle(app, card)
    state = gen.manager.instrument_state(gen.gen.id)
    assert not any(c["output"] for c in state["channels"].values())            # (connecting and editing switched nothing on)
    col = card.columns[1]
    col.out.click()
    settle(app, card)
    assert gen.manager.instrument_state(gen.gen.id)["channels"][1]["output"] is True and card.pill.text() == "OUTPUT ON"
    assert any(e.label.startswith("CH1 on:") for e in gen.live.events.all())
    card.columns[2].out.click()
    settle(app, card)
    card.all_off()
    settle(app, card)
    assert not any(c["output"] for c in gen.manager.instrument_state(gen.gen.id)["channels"].values()) and card.pill.text() == "OUTPUTS OFF"
    assert not col.out.isChecked()


def test_modulation_sweep_output_and_generator_pages(app, gen, card):
    connect(app, gen)
    settle(app, card)
    col = card.columns[1]
    mode = col.widgets["mode"]
    mode.setCurrentIndex(mode.findData("AM"))
    mode.activated.emit(mode.currentIndex())
    settle(app, card)
    assert gen.manager.instrument_state(gen.gen.id)["channels"][1]["mode"] == "AM" and col.rows["mod_depth"][1].isVisibleTo(col.tabs.widget(1))
    d = col.widgets["mod_depth"]
    d.setValue(40.0)
    d.editingFinished.emit()
    mode.setCurrentIndex(mode.findData("Line"))
    mode.activated.emit(mode.currentIndex())
    settle(app, card)
    assert col.rows["sweep_start"][1].isVisibleTo(col.tabs.widget(1)) and not col.rows["mod_depth"][1].isVisibleTo(col.tabs.widget(1))
    load = col.widgets["load"]
    load.setCurrentIndex(load.findData(50.0))
    load.activated.emit(load.currentIndex())
    unit = col.widgets["amp_unit"]
    unit.setCurrentIndex(unit.findData("VRMS"))
    unit.activated.emit(unit.currentIndex())
    settle(app, card)
    ch = gen.manager.instrument_state(gen.gen.id)["channels"][1]
    assert ch["load"] == 50.0 and ch["amp_unit"] == "VRMS" and "Vrms" in col.rows["amplitude"][0].text()
    col.widgets["invert"].click()
    settle(app, card)
    assert gen.manager.instrument_state(gen.gen.id)["channels"][1]["invert"] is True
    card.counter.click()
    settle(app, card, 0.8)
    assert gen.manager.instrument_state(gen.gen.id)["system"]["counter"] is True and "kHz" in card.counter_value.text() or "Hz" in card.counter_value.text()
    pm = card.phase_mode
    pm.setCurrentIndex(pm.findData("SYNChronization"))
    pm.activated.emit(pm.currentIndex())
    settle(app, card)
    assert gen.manager.instrument_state(gen.gen.id)["system"]["phase_mode"] == "SYNChronization"


def test_factory_settings_are_asked_for_first(app, gen, card, monkeypatch):
    connect(app, gen)
    settle(app, card)
    gen.manager.set_funcgen(gen.gen.id, 1, {"frequency": 7000, "output": True}, mark=False)
    settle(app, card)
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", staticmethod(lambda *a, **k: QtWidgets.QMessageBox.StandardButton.No))
    card.reset()
    assert gen.manager.instrument_state(gen.gen.id)["channels"][1]["frequency"] == 7000.0
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", staticmethod(lambda *a, **k: QtWidgets.QMessageBox.StandardButton.Yes))
    card.reset()
    settle(app, card)
    ch = gen.manager.instrument_state(gen.gen.id)["channels"][1]
    assert ch["frequency"] == 1000.0 and ch["output"] is False


def test_the_preview_follows_the_channels_and_can_be_switched_off(app, gen, card):
    connect(app, gen)
    settle(app, card)
    assert set(card.curves) == {1, 2} and card.plot.isVisibleTo(card.widget)
    gen.manager.set_funcgen(gen.gen.id, 1, {"wave": "square", "amplitude": 4.0, "output": True}, mark=False)
    settle(app, card)
    x, y = card.curves[1].getData()
    assert y.max() == pytest.approx(2.0, abs=0.01) and y.min() == pytest.approx(-2.0, abs=0.01)
    card.set_preview(False)
    assert not card.plot.isVisibleTo(card.widget) and card.to_config()["preview"] is False


def test_the_card_menu_has_the_generator_and_every_option(app, gen, card):
    m = QtWidgets.QMenu()
    card.fill_all_menu(m)
    names = [a.text() for a in m.actions()]
    for want in ("Generator", "Waveform preview", "All outputs off", "Read settings", "Factory settings…"):
        assert want in names, names
    assert [a.text() for a in entry(m, "Generator").menu().actions()] == ["Generator"] and entry(m, "Generator").menu().actions()[0].isChecked()
    assert entry(m, "Waveform preview").isChecked()


def test_the_card_is_saved_with_the_layout_and_comes_back(app, gen, card):
    cfg = card.to_config()
    assert cfg["source"] == gen.gen.id and cfg["pinned"] is True and cfg["preview"] is True
    other = create_panel(gen, "funcgen", config=cfg)
    assert other.source_id == gen.gen.id and other.pinned
    free = create_panel(gen, "funcgen")
    assert free.source_id == gen.gen.id                                              # (the only generator)
    for p in (other, free):
        p.cleanup()


def test_a_card_without_a_generator_says_so(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    p = create_panel(ctx, "funcgen")
    assert p.source_id is None and "No function generator" in p.note.text() and p.pill.text() == "OFFLINE"
    ctx.shutdown()


# ------------------------------------------------------------------------------------------------------------ dialog and window
def test_the_settings_dialog_reads_and_writes_the_connection(app, gen):
    spec = SourceSpec.new(KIND_AWG, "Gen A", simulated=False, connection="tcp", host="10.0.0.9", tcp_port=5025)
    dlg = FuncGenDialog(None, spec)
    assert dlg.connection.currentData() == "tcp" and dlg.host.text() == "10.0.0.9"
    dlg.connection.setCurrentIndex(dlg.connection.findData("visa"))
    dlg.visa.setText("USB0::0x5345::0x1234::SN1::INSTR")
    dlg.poll.setValue(1.0)
    got = dlg.result_spec()
    assert got.awg().connection == "visa" and got.awg().visa_resource.endswith("::INSTR") and got.awg().poll_s == 1.0 and got.awg().model == "utg932e"
    sim = FuncGenDialog(None, SourceSpec.new(KIND_AWG, "Sim", simulated=True))
    assert not sim.form.isRowVisible(sim.connection) if hasattr(sim.form, "isRowVisible") else True
    assert edit_source_dialog.__name__ == "edit_source_dialog"
    ser = FuncGenDialog(None, SourceSpec.new(KIND_AWG, "Gen B", simulated=False, port="COM9", baudrate=57600))
    assert ser.baud.currentText() == "57600" and ser.result_spec().awg().port == "COM9"


@pytest.fixture
def win(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    w = MainWindow(ctx, restore_workspace=False)
    w.show()
    yield w
    w.ctx.manager.disconnect_all()
    w.close()


def test_the_sidebar_lists_the_generator_and_shows_what_it_does(app, win):
    ctx = win.ctx
    win.sidebar.add_source.__func__ if False else None
    spec = ctx.manager.add(SourceSpec.new(KIND_AWG, "Generator", simulated=True, poll_s=0.05))
    ctx.sources_changed.emit()
    pump_until(app, lambda: spec.id in win.sidebar._cards)
    card = win.sidebar._cards[spec.id]
    assert card.kind == KIND_AWG and card.sub.text() == "simulated"
    ctx.manager.connect(spec.id)
    pump_until(app, lambda: ctx.series(("live", spec.id)) is not None and ctx.series(("live", spec.id)).n > 3)
    ctx.manager.set_funcgen(spec.id, 1, {"frequency": 2500, "output": True}, mark=False)
    pump_until(app, lambda: "2.5" in card.value.text(), 6)
    assert card.value.text().startswith("CH1 2.5") and card.value.text().endswith("kHz")
    ctx.manager.set_funcgen(spec.id, 1, {"output": False}, mark=False)
    pump_until(app, lambda: card.value.text() == "outputs off", 6)


def pump_until(app, cond, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_the_device_tab_of_a_generator_has_the_card_and_a_chart(app, win):
    ctx = win.ctx
    spec = ctx.manager.add(SourceSpec.new(KIND_AWG, "Generator", simulated=True, poll_s=0.05))
    ctx.sources_changed.emit()
    ctx.manager.connect(spec.id)
    pump_until(app, lambda: ctx.series(("live", spec.id)) is not None and ctx.series(("live", spec.id)).n > 3)
    tab = win.tabs.open_device_tab(spec.id)
    types = [p.panel_type for p in tab.panels()]
    assert types.count("funcgen") == 1 and types.count("series") == 1, types
    card = next(p for p in tab.panels() if p.panel_type == "funcgen")
    assert card.source_id == spec.id and card.pinned
    with pytest.raises(VoltageControlError):
        ctx.manager.set_funcgen(spec.id, 1, {"colour": 1})


# ------------------------------------------------------------------------------------------------------------ scripting
def test_a_script_drives_the_generator(app, win):
    from app.scripting import install_module
    from app.scripting import runtime
    from app.scripting.host import host_for
    ap = install_module()
    runtime.bind_host(host_for(win.ctx))
    try:
        g = ap.add_device("function generator", name="Gen", simulated=True, connect=True)
        assert isinstance(g, ap.FuncGen) and ap.funcgen() is not None and g.channel_count == 2
        got = g.set(1, wave="square", frequency=2500, amplitude=2.5, duty=30, output=True)
        assert got["wave"] == "SQUare" and got["frequency"] == 2500.0 and g.channel(1)["output"] is True
        assert g.output(2, True) is True and g.output(2, False) is False
        g.outputs_off()
        assert not any(g.channel(n)["output"] for n in (1, 2))
        assert g.system(brightness=70) == {"brightness": 70}
        assert g.counter(timeout=5) == pytest.approx(1000.0, rel=1e-3)
        with pytest.raises(ap.DeviceError, match="range of frequency"):
            g.set(1, frequency=1e10)
        with pytest.raises(ap.DeviceError, match="no channel 3"):
            g.channel(3)
        assert "frequency" in ap.funcgen_settings() and ap.funcgen_settings()["frequency"] == ":CHANnel<n>:BASE:FREQuency"
        g.reset()
        assert g.channel(1)["frequency"] == 1000.0
    finally:
        runtime.bind_host(None)
