"""More instrument models in the UI: Keithley DMM6500, Korad KD3005P and the Mini-Circuits RC4DAT attenuator - the Add menus,
the Model / Connection fields of the instrument dialog and the attenuator dialog, the sidebar cards and the status bar.
Simulated instruments only; no port or network is touched."""
import time

import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx  # noqa: E402
from app.devices.instruments import meter_ranges  # noqa: E402
from app.devices.specs import (KIND_ATT, KIND_METER, KIND_PSU, METER_MODELS, PSU_MODELS, AttParams, MeterParams, PsuParams,  # noqa: E402
                               SourceSpec)
from app.ui import dialogs  # noqa: E402
from app.ui.dialogs import AttenuatorDialog, InstrumentDialog, edit_source_dialog  # noqa: E402
from app.ui.icons import icon  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402

Accepted = QtWidgets.QDialog.DialogCode.Accepted


@pytest.fixture(scope="module")
def app():
    return get_app()


@pytest.fixture
def win(app, tmp_path, monkeypatch):
    monkeypatch.setattr(dialogs, "serial_ports", lambda: [])
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    w = MainWindow(ctx, restore_workspace=False)
    w.show()
    yield w
    w.ctx.manager.disconnect_all()
    w.close()


def wait_for(cond, timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        QtWidgets.QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.02)
    return False


def choose_menu_entry(monkeypatch, name):
    def fake_exec(self, *_a):
        next(a for a in self.actions() if a.text() == name).trigger()
    monkeypatch.setattr(QtWidgets.QMenu, "exec", fake_exec)


def add_menu(win):
    acq = next(a.menu() for a in win.menubar.actions() if "Acquisition" in a.text())
    return next(a.menu() for a in acq.actions() if a.text() == "Add source")


def device_menu(win):
    btn = [b for b in win.sidebar.body.findChildren(QtWidgets.QToolButton) if b.text() == "Add"][0]
    return btn.menu()


def pick(win, menu, text, monkeypatch, dialog_cls=InstrumentDialog, spy=None):
    """Trigger a menu entry with the dialog accepted unchanged; ``spy`` receives the dialog before it closes."""
    def fake_exec(self):
        if spy is not None:
            spy(self)
        return Accepted
    monkeypatch.setattr(dialog_cls, "exec", fake_exec)
    next(a for a in menu.actions() if a.text() == text).trigger()


def add_sim(win, kind, monkeypatch, model=""):
    monkeypatch.setattr(InstrumentDialog, "exec", lambda self: Accepted)
    monkeypatch.setattr(AttenuatorDialog, "exec", lambda self: Accepted)
    spec = win.sidebar.add_source(kind, True, model)
    assert spec is not None
    return spec


# ---------------------------------------------------------------------------------------------------------- menus
NEW_REAL = ["Multimeter (OWON, Keithley)…", "Power supply (OWON, Korad, East Tester)…", "RF attenuator (Mini-Circuits RC4DAT / RC8DAT)…"]


def test_both_add_menus_have_one_entry_per_kind_of_instrument_and_the_models_are_chosen_in_the_dialog(app, win):
    dev = [a.text() for a in device_menu(win).actions() if a.text()]
    assert dev.index(NEW_REAL[0]) < dev.index(NEW_REAL[1]) < dev.index(NEW_REAL[2]) < dev.index("Oscilloscope (OWON, Hantek, Tektronix DPO4034)…")       # (as the oscilloscope has)
    assert dev.index("Simulated power supply…") < dev.index("Simulated RF attenuator…")
    assert dev.index(NEW_REAL[2]) < dev.index("Simulated PPK2…") < dev.index("Simulated RF attenuator…")
    assert "Simulated multimeter…" in dev
    for model_entry in ("Multimeter (OWON XDM1041)…", "Multimeter (Keithley DMM6500)…", "Power supply (OWON SPE6053)…", "Power supply (Korad KD3005P)…", "Power supply (East Tester ETP3005A)…"):
        assert model_entry not in dev                                                                  # (a model is not a menu entry of its own)
    texts = [a.text() for a in add_menu(win).actions()]
    for t in NEW_REAL + ["Simulated RF attenuator…", "Simulated multimeter…", "Simulated power supply…"]:
        assert t in texts
    assert [t for t in texts if t.startswith(("Multimeter", "Power supply"))] == NEW_REAL[:2]
    assert not any("Detect" in t and any(w in t.lower() for w in ("attenuator", "dmm6500", "korad")) for t in dev)     # nothing is probed


def test_the_model_box_of_each_dialog_holds_every_model_and_a_caller_can_open_it_on_another_one(app, win, monkeypatch):
    got = {}
    keys = lambda d: ([d.model.itemData(i) for i in range(d.model.count())], d.model.currentData())
    pick(win, device_menu(win), NEW_REAL[0], monkeypatch, spy=lambda d: got.update(meter=keys(d)))
    pick(win, device_menu(win), NEW_REAL[1], monkeypatch, spy=lambda d: got.update(psu=keys(d)))
    assert got["meter"] == (["xdm1041", "dmm6500"], "xdm1041")
    assert got["psu"][1] == "spe6053" and {"kd3005p", "etp3005a", "etp3010a"} <= set(got["psu"][0])
    monkeypatch.setattr(InstrumentDialog, "exec", lambda self: (got.update(preset=keys(self)), Accepted)[1])
    assert win.sidebar.add_source(KIND_METER, False, "dmm6500") is not None
    assert got["preset"][1] == "dmm6500"


def test_new_real_sources_start_with_their_model_defaults_next_free_names_and_nothing_connected(app, win, monkeypatch):
    seen = []
    connected = []
    monkeypatch.setattr(win.ctx.manager, "connect", lambda sid: connected.append(sid))
    for text in NEW_REAL:
        pick(win, device_menu(win), text, monkeypatch, AttenuatorDialog if "attenuator" in text else InstrumentDialog,
             spy=lambda d: seen.append((d.spec.kind, d.spec.name, dict(d.spec.params))))
    pick(win, add_menu(win), NEW_REAL[0], monkeypatch, spy=lambda d: seen.append((d.spec.kind, d.spec.name, dict(d.spec.params))))
    assert seen == [(KIND_METER, "DMM #1", {}), (KIND_PSU, "PSU #1", {}), (KIND_ATT, "ATT #1", {}), (KIND_METER, "DMM #2", {})]       # (the dialog starts on the OWON: its Model box has the rest)
    assert not connected
    specs = list(win.ctx.manager.specs.values())
    assert len({s.color for s in specs}) == 4 and len(specs) == 4
    assert [s.kind for s in specs] == [KIND_METER, KIND_PSU, KIND_ATT, KIND_METER]


def test_the_attenuator_icon_paints_and_differs_from_the_other_instruments(app):
    imgs = {k: icon(k, "#ffd23f", 20).pixmap(20, 20).toImage() for k in ("attenuator", "meter", "psu", "chart")}
    assert any(imgs["attenuator"].pixelColor(x, y).alpha() > 0 for x in range(20) for y in range(20))
    for other in ("meter", "psu", "chart"):
        assert imgs["attenuator"] != imgs[other]


# -------------------------------------------------------------------------------------------------- DMM6500 dialog
def test_dmm6500_dialog_round_trips_lan_and_visa_and_hides_the_serial_fields(app, win):
    d = InstrumentDialog(win, SourceSpec.new(KIND_METER, "DMM #1", model="dmm6500", connection="tcp"))
    d.show()
    assert [d.model.itemText(i) for i in range(d.model.count())] == list(METER_MODELS.values())
    assert d.model.currentData() == "dmm6500"
    assert [d.connection.itemText(i) for i in range(2)] == ["LAN (raw socket)", "VISA / USB"]
    assert d.connection.isVisible() and d.host_row.isVisible() and not d.visa.isVisible()
    assert not d.port_row.isVisible() and not d.baud.isVisible()
    assert d.tcp_port.value() == 5025
    for w in (d.model, d.host):
        assert "TSP as delivered" in w.toolTip() and "pyvisa" in w.toolTip() and "IP address" in w.toolTip()
    d.host.setText("192.168.1.50")
    d.tcp_port.setValue(5026)
    d.function.setCurrentIndex(d.function.findData("CURR:DC"))
    d.speed.setCurrentIndex(d.speed.findData("L"))
    out = d.result_spec()
    assert out.meter() == MeterParams(model="dmm6500", connection="tcp", host="192.168.1.50", tcp_port=5026, function="CURR:DC", speed="L",
                                      port="", baudrate=115200, visa_resource="", stall_timeout_s=5.0)
    d.connection.setCurrentIndex(d.connection.findData("visa"))
    assert d.visa.isVisible() and not d.host_row.isVisible() and not d.port_row.isVisible()
    d.visa.setText("USB0::0x05E6::0x6500::04567890::INSTR")
    out = d.result_spec()
    p = out.meter()
    assert (p.connection, p.visa_resource, p.host, p.tcp_port) == ("visa", "USB0::0x05E6::0x6500::04567890::INSTR", "192.168.1.50", 5026)
    d.close()
    again = InstrumentDialog(win, out)
    again.show()
    assert again.model.currentData() == "dmm6500" and again.connection.currentData() == "visa"
    assert again.visa.text().endswith("::INSTR") and again.visa.isVisible() and not again.host_row.isVisible()
    assert again.function.currentData() == "CURR:DC" and again.speed.currentData() == "L"
    again.close()


def test_changing_the_meter_model_swaps_the_fields_and_the_ranges(app, win):
    d = InstrumentDialog(win, SourceSpec.new(KIND_METER, "DMM #1"))
    d.show()
    assert d.model.currentData() == "xdm1041" and d.port_row.isVisible() and d.baud.isVisible()
    assert not d.connection.isVisible() and not d.host_row.isVisible() and not d.visa.isVisible()
    for key in ("VOLT:DC", "CURR:DC", "RES", "CAP", "FREQ"):
        d.function.setCurrentIndex(d.function.findData(key))
        for model in ("xdm1041", "dmm6500"):
            d.model.setCurrentIndex(d.model.findData(model))
            want = meter_ranges(model, key)
            assert [(d.range.itemText(i), d.range.itemData(i)) for i in range(1, d.range.count())] == want, (model, key)
            assert d.range.isEnabled() == bool(want), (model, key)
    d.function.setCurrentIndex(d.function.findData("VOLT:DC"))
    d.model.setCurrentIndex(d.model.findData("dmm6500"))
    assert d.connection.isVisible() and d.host_row.isVisible() and not d.port_row.isVisible() and not d.baud.isVisible()
    xdm_only = {v for _l, v in meter_ranges("xdm1041", "VOLT:DC")} - {v for _l, v in meter_ranges("dmm6500", "VOLT:DC")}
    if xdm_only:                                              # a range the other model lacks falls back to Auto
        d.model.setCurrentIndex(d.model.findData("xdm1041"))
        d.range.setCurrentIndex(d.range.findData(sorted(xdm_only)[0]))
        d.model.setCurrentIndex(d.model.findData("dmm6500"))
        assert d.range.currentData() == "AUTO"
    d.model.setCurrentIndex(d.model.findData("xdm1041"))
    assert d.port_row.isVisible() and d.baud.isVisible() and not d.connection.isVisible()
    out = d.result_spec().meter()
    assert out.model == "xdm1041" and out.connection == "serial"
    d.close()


def test_an_unknown_saved_range_stays_selectable_for_either_model(app, win):
    for model, conn in (("xdm1041", "serial"), ("dmm6500", "tcp")):
        spec = SourceSpec.new(KIND_METER, "x", model=model, connection=conn, range="0.123")
        d = InstrumentDialog(win, spec)
        assert d.range.currentData() == "0.123" and d.result_spec().meter().range == "0.123"
        d.close()


# --------------------------------------------------------------------------------------------------- supply dialog
def test_korad_dialog_defaults_to_9600_baud_and_keeps_a_custom_rate(app, win):
    d = InstrumentDialog(win, SourceSpec.new(KIND_PSU, "PSU #1"))
    d.show()
    assert [d.model.itemText(i) for i in range(d.model.count())] == [m["label"] for m in PSU_MODELS.values()]
    assert d.baud.currentText() == "115200"
    d.model.setCurrentIndex(d.model.findData("kd3005p"))
    assert d.baud.currentText() == "9600" and d.port_row.isVisible() and d.poll.isVisible()
    assert "9600 baud, USB serial" in d.baud.toolTip() and "50 ms" in d.port.toolTip()
    d.port.setEditText("COM5")
    out = d.result_spec()
    assert out.psu() == PsuParams(model="kd3005p", port="COM5", baudrate=9600, poll_s=0.3, stall_timeout_s=5.0)
    d.model.setCurrentIndex(d.model.findData("spe6053"))
    assert d.baud.currentText() == "115200"
    d.baud.setCurrentText("57600")                              # a rate chosen by hand survives a model change
    d.model.setCurrentIndex(d.model.findData("kd3005p"))
    assert d.baud.currentText() == "57600"
    d.close()
    again = InstrumentDialog(win, out)
    assert again.model.currentData() == "kd3005p" and again.baud.currentText() == "9600" and again.port.currentText() == "COM5"
    again.close()


def test_simulated_variants_show_name_colour_model_and_meter_settings_only(app, win):
    meter = InstrumentDialog(win, SourceSpec.new(KIND_METER, "Sim DMM #1", simulated=True, model="dmm6500", connection="tcp"))
    meter.show()
    for w in (meter.name_edit, meter.model, meter.function, meter.range, meter.speed):
        assert w.isVisible()
    for w in (meter.connection, meter.host_row, meter.visa, meter.port_row, meter.baud, meter.stall, meter.auto_connect):
        assert not w.isVisible()
    meter.close()
    psu = InstrumentDialog(win, SourceSpec.new(KIND_PSU, "Sim PSU #1", simulated=True, model="kd3005p"))
    psu.show()
    assert psu.name_edit.isVisible() and psu.model.isVisible()
    assert not any(w.isVisible() for w in (psu.port_row, psu.baud, psu.poll, psu.stall, psu.auto_reconnect))
    assert psu.result_spec().psu().model == "kd3005p"
    psu.close()
    att = AttenuatorDialog(win, SourceSpec.new(KIND_ATT, "Sim ATT #1", simulated=True))
    att.show()
    assert att.name_edit.isVisible()
    assert not any(w.isVisible() for w in (att.host_row, att.poll, att.stall, att.auto_reconnect, att.auto_connect))
    assert att.buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Ok).isEnabled()
    att.close()


# ----------------------------------------------------------------------------------------------- attenuator dialog
def test_attenuator_dialog_round_trips_and_needs_an_address(app, win):
    d = AttenuatorDialog(win, SourceSpec.new(KIND_ATT, "ATT #1"))
    d.show()
    ok = d.buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Ok)
    assert d.http_port.value() == 80 and d.poll.value() == pytest.approx(1.0) and not ok.isEnabled()
    assert "RC4DAT / RC8DAT over Ethernet (HTTP)" in d.host.toolTip() and "IP address" in d.host.toolTip()
    assert d.model.currentData() == "rc4dat-6g-60" and d.model.count() == 6
    d.host.setText("  192.168.1.77 ")
    assert ok.isEnabled()
    d.http_port.setValue(8080)
    d.poll.setValue(2.5)
    d.stall.setValue(20)
    d.auto_connect.setChecked(True)
    d.name_edit.setText("Fader")
    out = d.result_spec()
    assert out.att() == AttParams(host="192.168.1.77", http_port=8080, poll_s=2.5, stall_timeout_s=20.0)
    assert (out.name, out.auto_connect) == ("Fader", True)
    d.host.setText("")
    assert not ok.isEnabled()
    d.close()
    again = AttenuatorDialog(win, out)
    assert again.host.text() == "192.168.1.77" and again.http_port.value() == 8080 and again.poll.value() == pytest.approx(2.5)
    assert again.auto_connect.isChecked()
    again.close()


def test_edit_source_dialog_routes_the_attenuator_to_its_own_dialog(app, win, monkeypatch):
    seen = []

    def fake_exec(self):
        seen.append(type(self).__name__)
        return Accepted
    monkeypatch.setattr(QtWidgets.QDialog, "exec", fake_exec)
    for sim in (False, True):
        assert edit_source_dialog(win, SourceSpec.new(KIND_ATT, "x", simulated=sim, host="1.2.3.4")) is not None
    assert edit_source_dialog(win, SourceSpec.new(KIND_METER, "x", model="dmm6500")) is not None
    assert edit_source_dialog(win, SourceSpec.new(KIND_PSU, "x", model="kd3005p")) is not None
    assert seen == ["AttenuatorDialog", "AttenuatorDialog", "InstrumentDialog", "InstrumentDialog"]


# ------------------------------------------------------------------------------------------------------- cards
def test_cards_name_the_model_when_it_is_not_the_owon_one(app, win):
    mgr, sb = win.ctx.manager, win.sidebar
    specs = {
        "xdm": SourceSpec.new(KIND_METER, "A", port="COM3"),
        "dmm_lan": SourceSpec.new(KIND_METER, "B", model="dmm6500", connection="tcp", host="192.168.1.50", function="VOLT:DC"),
        "dmm_visa": SourceSpec.new(KIND_METER, "C", model="dmm6500", connection="visa", visa_resource="USB0::1::2::3::INSTR"),
        "dmm_blank": SourceSpec.new(KIND_METER, "D", model="dmm6500", connection="tcp"),
        "spe": SourceSpec.new(KIND_PSU, "E", port="COM4"),
        "kd": SourceSpec.new(KIND_PSU, "F", model="kd3005p", port="COM5"),
        "att": SourceSpec.new(KIND_ATT, "G", host="192.168.1.60"),
        "att_blank": SourceSpec.new(KIND_ATT, "H"),
        "sim_kd": SourceSpec.new(KIND_PSU, "I", simulated=True, model="kd3005p"),
        "sim_dmm": SourceSpec.new(KIND_METER, "J", simulated=True, model="dmm6500"),
        "sim_att": SourceSpec.new(KIND_ATT, "K", simulated=True),
    }
    for s in specs.values():
        mgr.add(s)
    win.ctx.sources_changed.emit()
    sub = {k: sb._cards[s.id].sub.text() for k, s in specs.items()}
    assert sub == {"xdm": "COM3   DCV", "dmm_lan": "192.168.1.50   DMM6500 DCV", "dmm_visa": "USB0::1::2::3::INSTR   DMM6500 DCV",
                   "dmm_blank": "no address   DMM6500 DCV", "spe": "COM4", "kd": "COM5   KD3005P", "att": "192.168.1.60",
                   "att_blank": "no address", "sim_kd": "simulated   KD3005P", "sim_dmm": "simulated   DMM6500 DCV", "sim_att": "simulated"}


def test_simulated_attenuator_card_shows_the_four_settings_once_connected(app, win, monkeypatch):
    mgr, sb = win.ctx.manager, win.sidebar
    spec = add_sim(win, KIND_ATT, monkeypatch)
    assert spec.name == "Sim ATT #1" and spec.kind == KIND_ATT
    card = sb._cards[spec.id]
    assert list(sb._cards) == [spec.id] and card.sub.text() == "simulated" and card.value.text() == "idle"
    mgr.connect(spec.id)
    assert wait_for(lambda: mgr.snapshot()[spec.id].state.value == "running")
    assert wait_for(lambda: (win.ctx.live.series.get(spec.id) is not None and win.ctx.live.series[spec.id].latest() is not None))
    sb.update_status()
    text = card.value.text()
    assert text.endswith(" dB") and text.count(" · ") == 3
    t_ns, vals = win.ctx.live.series[spec.id].latest()
    assert text == " · ".join(f"{float(v):g}" for v in vals[:4]) + " dB"
    assert "readings/s" in card.toolTip() and not card.badge.isVisibleTo(sb)
    mgr.disconnect(spec.id)
    wait_for(lambda: mgr.snapshot()[spec.id].state.value != "running")
    sb.update_status()
    assert not card.value.text().endswith(" dB")


def test_attenuator_value_is_shortened_not_clipped_at_the_narrowest_sidebar(app, win, monkeypatch):
    spec = add_sim(win, KIND_ATT, monkeypatch)
    card = win.sidebar._cards[spec.id]
    card.value.setText("22.25 · 22.5 · 10.75 · 58.25 dB")
    sb = win.sidebar
    sb.resize(236, 400)
    for _ in range(5):
        QtWidgets.QApplication.processEvents()
    assert card.width() <= sb.width()
    assert card.sub.width() > 8 and card.name.width() > 8 and card.value.width() > 8
    assert card.value.text() == "22.25 · 22.5 · 10.75 · 58.25 dB"                 # the full text stays available
    assert card.menu_btn.geometry().right() <= card.rect().right()


def test_simulated_korad_and_dmm6500_cards_show_their_value_once_connected(app, win, monkeypatch):
    mgr, sb = win.ctx.manager, win.sidebar
    kd = add_sim(win, KIND_PSU, monkeypatch, "kd3005p")
    dmm = add_sim(win, KIND_METER, monkeypatch, "dmm6500")
    assert kd.psu().model == "kd3005p" and kd.psu().baudrate == 9600
    assert dmm.meter().model == "dmm6500" and dmm.meter().connection == "tcp"
    cards = sb._cards
    assert cards[kd.id].sub.text() == "simulated   KD3005P" and cards[dmm.id].sub.text() == "simulated   DMM6500 DCV"
    for s in (kd, dmm):
        mgr.connect(s.id)
    assert wait_for(lambda: all(mgr.snapshot()[s.id].state.value == "running" for s in (kd, dmm)))
    assert wait_for(lambda: all(win.ctx.live.series.get(s.id) is not None and win.ctx.live.series[s.id].latest() is not None
                                for s in (kd, dmm)))
    assert wait_for(lambda: (sb.update_status(), cards[kd.id].value.text().endswith(" V"))[1])
    assert len(cards[kd.id].value.text().split()[0].split(".")[1]) == 3
    assert wait_for(lambda: (sb.update_status(), cards[kd.id].badge.isVisibleTo(sb))[1])
    assert wait_for(lambda: (sb.update_status(), cards[dmm.id].value.text().endswith(" V"))[1])
    assert "overload" not in cards[dmm.id].value.text()
    for s in (kd, dmm):
        mgr.disconnect(s.id)


def test_card_menu_edits_and_removes_an_attenuator_and_it_counts_as_an_instrument(app, win, monkeypatch):
    sb, mgr = win.sidebar, win.ctx.manager
    spec = add_sim(win, KIND_ATT, monkeypatch)
    win._update_status_bar()
    assert win.cnt_inst.text() == "1 instrument" and win.cnt_ppk.text() == "0 PPK2 devices"
    offered, choice = [], {"name": "Open dedicated cards (new tab)"}

    def fake_exec(self, *_a):
        acts = [a for a in self.actions() if a.text()]
        offered[:] = [a.text() for a in acts]
        next(a for a in acts if a.text() == choice["name"]).trigger()
    monkeypatch.setattr(QtWidgets.QMenu, "exec", fake_exec)
    opened = []
    monkeypatch.setattr(sb.tabs, "open_device_tab", lambda sid: opened.append(sid))
    sb._menu(spec.id, win.pos())
    assert offered == ["Connect", "Disconnect", "Reconnect", "Open dedicated cards (new tab)", "Settings…", "Remove"]
    assert opened == [spec.id]

    def edit(self):
        assert isinstance(self, AttenuatorDialog)
        self.name_edit.setText("Fader")
        self.color_btn.color = "#112233"
        return Accepted
    monkeypatch.setattr(AttenuatorDialog, "exec", edit)
    choice["name"] = "Settings…"
    sb._menu(spec.id, win.pos())
    assert mgr.specs[spec.id].name == "Fader" and mgr.specs[spec.id].color == "#112233"
    assert sb._cards[spec.id].name.text() == "Fader"

    monkeypatch.setattr(QtWidgets.QMessageBox, "question", lambda *a, **k: QtWidgets.QMessageBox.StandardButton.Yes)
    choice["name"] = "Remove"
    sb._menu(spec.id, win.pos())
    assert spec.id not in mgr.specs and spec.id not in sb._cards
    win._update_status_bar()
    assert win.cnt_inst.text() == "0 instruments"
