"""Bench instruments in the sidebar: the Add menus, simulated multimeter / supply cards with their latest value, the settings
dialog and its round trip into MeterParams / PsuParams, the card menu and removal. Simulated instruments only."""
import time

import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx  # noqa: E402
from app.devices.specs import KIND_METER, KIND_PPK2, KIND_PSU, MeterParams, PsuParams, SourceSpec  # noqa: E402
from app.ui import dialogs  # noqa: E402
from app.ui.dialogs import InstrumentDialog, METER_FUNCTION_LABELS, edit_source_dialog  # noqa: E402
from app.ui.icons import icon  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402

PORTS = [{"device": "COM7", "description": "USB Serial Device (COM7)", "vid": 0x1A86, "pid": 0x7523, "serial_number": "", "location": ""}]
Accepted = QtWidgets.QDialog.DialogCode.Accepted


@pytest.fixture(scope="module")
def app():
    return get_app()


@pytest.fixture
def win(app, tmp_path, monkeypatch):
    monkeypatch.setattr(dialogs, "serial_ports", lambda: PORTS)
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    w = MainWindow(ctx, restore_workspace=False)
    w.show()
    yield w
    w.close()


def wait_for(cond, timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        QtWidgets.QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.02)
    return False


def add_buttons(win):
    return [b for b in win.sidebar.body.findChildren(QtWidgets.QToolButton) if b.text() == "Add"]


def choose_menu_entry(monkeypatch, name):
    """Make the card menu pick ``name`` instead of waiting for a click; returns the list of entries it offered."""
    offered = []

    def fake_exec(self, *_a):
        acts = [a for a in self.actions() if a.text()]
        offered.extend((a.text(), a.isEnabled()) for a in acts)
        next(a for a in acts if a.text() == name).trigger()
    monkeypatch.setattr(QtWidgets.QMenu, "exec", fake_exec)
    return offered


def add_simulated(win, kind, monkeypatch):
    monkeypatch.setattr(InstrumentDialog, "exec", lambda self: Accepted)
    spec = win.sidebar.add_source(kind, True)
    assert spec is not None
    return spec


def test_add_menus_list_the_instruments_between_the_ppk2_and_the_simulated_entries(app, win):
    devices_btn = add_buttons(win)[0]
    dev = [a.text() for a in devices_btn.menu().actions() if a.text()]
    assert dev == ["Detect PPK2 devices…", "PPK2 (enter the port)…", "Multimeter (OWON, Keithley)…", "Power supply (OWON, Korad, East Tester)…",
                   "RF attenuator (Mini-Circuits RC4DAT / RC8DAT)…",
                   "Climate chamber (Vötsch VT 4002)…", "Oscilloscope (OWON, Hantek, Tektronix DPO4034)…", "Function generator (UNI-T UTG932E)…", "LuxProbe (camera)…", "Otii Arc / Arc Pro…",
                   "Simulated PPK2…", "Simulated multimeter…",
                   "Simulated power supply…", "Simulated RF attenuator…", "Simulated climate chamber…", "Simulated oscilloscope…",
                   "Simulated function generator…", "Simulated LuxProbe…", "Simulated Otii Arc…"]
    acq = next(a.menu() for a in win.menubar.actions() if "Acquisition" in a.text())
    add = next(a.menu() for a in acq.actions() if a.text() == "Add source")
    texts = [a.text() for a in add.actions()]
    for t in ("Multimeter (OWON, Keithley)…", "Power supply (OWON, Korad, East Tester)…", "Simulated multimeter…", "Simulated power supply…"):
        assert t in texts
    assert not any("Detect" in t and ("multimeter" in t.lower() or "supply" in t.lower()) for t in dev)       # ports are never probed


def test_icons_for_the_new_kinds_paint(app):
    for kind in ("meter", "psu"):
        img = icon(kind, "#ffd23f", 20).pixmap(20, 20).toImage()
        assert any(img.pixelColor(x, y).alpha() > 0 for x in range(20) for y in range(20))


def test_adding_real_instruments_opens_the_dialog_with_the_next_free_name_and_nothing_is_connected(app, win, monkeypatch):
    seen = []

    def fake_exec(self):
        seen.append((self.spec.kind, self.name_edit.text(), self.port.isVisibleTo(self), self.baud.currentText()))
        return Accepted
    monkeypatch.setattr(InstrumentDialog, "exec", fake_exec)
    connected = []
    monkeypatch.setattr(win.ctx.manager, "connect", lambda sid: connected.append(sid))
    win.sidebar.add_source(KIND_METER, False)
    win.sidebar.add_source(KIND_METER, False)
    win.sidebar.add_source(KIND_PSU, False)
    assert seen == [(KIND_METER, "DMM #1", True, "115200"), (KIND_METER, "DMM #2", True, "115200"), (KIND_PSU, "PSU #1", True, "115200")]
    assert not connected                                                       # adding never opens a port
    specs = list(win.ctx.manager.specs.values())
    assert len({s.color for s in specs}) == 3


def test_simulated_meter_and_supply_get_cards_in_devices_with_their_latest_value(app, win, monkeypatch):
    mgr, sb = win.ctx.manager, win.sidebar
    meter = add_simulated(win, KIND_METER, monkeypatch)
    psu = add_simulated(win, KIND_PSU, monkeypatch)
    assert meter.name == "Sim DMM #1" and psu.name == "Sim PSU #1"
    cards = sb._cards
    assert list(cards) == [meter.id, psu.id]
    assert cards[meter.id].sub.text() == "simulated   DCV" and cards[psu.id].sub.text() == "simulated"
    assert cards[meter.id].value.text() == "idle" and not cards[psu.id].badge.isVisibleTo(sb)
    mgr.connect(meter.id)
    mgr.connect(psu.id)
    assert wait_for(lambda: all(mgr.snapshot()[s].state.value == "running" for s in (meter.id, psu.id)))
    assert wait_for(lambda: all(win.ctx.live.series.get(s) is not None and win.ctx.live.series[s].latest() is not None
                                for s in (meter.id, psu.id)))
    assert wait_for(lambda: (sb.update_status(), cards[meter.id].value.text().endswith(" V"))[1])
    v = cards[meter.id].value.text()
    assert v[0].isdigit() and "overload" not in v
    assert wait_for(lambda: (sb.update_status(), cards[psu.id].value.text().endswith(" V"))[1])
    vtext = cards[psu.id].value.text()
    assert len(vtext.split()[0].split(".")[1]) == 3                             # "12.001 V"
    assert wait_for(lambda: (sb.update_status(), cards[psu.id].badge.isVisibleTo(sb))[1])
    assert cards[psu.id].badge.text() in ("ON", "OFF")
    assert "readings/s" in cards[meter.id].toolTip()
    mgr.disconnect(meter.id)
    mgr.disconnect(psu.id)
    wait_for(lambda: all(mgr.snapshot()[s].state.value != "running" for s in (meter.id, psu.id)))
    sb.update_status()
    assert not cards[psu.id].badge.isVisibleTo(sb)


def test_meter_dialog_round_trips_its_fields_into_meter_params(app, win):
    spec = SourceSpec.new(KIND_METER, "DMM #1")
    d = InstrumentDialog(win, spec)
    d.show()
    assert d.function.count() == 12
    assert [d.function.itemText(i) for i in range(d.function.count())] == [
        "DC voltage", "AC voltage", "DC current", "AC current", "Resistance", "4-wire resistance", "Frequency", "Period",
        "Capacitance", "Temperature", "Diode", "Continuity"]
    assert d.function.currentData() == "VOLT:DC" and d.range.currentData() == "AUTO" and d.speed.currentData() == "M"
    assert d.baud.currentText() == "115200" and d.auto_reconnect.isChecked() and not d.auto_connect.isChecked()
    assert "SCPI" in d.port.toolTip() and "115200" in d.port.toolTip()
    assert [d.range.itemText(i) for i in range(d.range.count())] == ["Auto", "500 mV", "5 V", "50 V", "500 V", "1 kV"]
    d.port.setEditText("COM9")
    d.name_edit.setText("Bench DMM")
    d.function.setCurrentIndex(d.function.findData("CURR:DC"))
    assert d.range.itemText(1) == "500 µA" and d.range.isEnabled()
    d.range.setCurrentIndex(d.range.findData("0.005"))
    d.speed.setCurrentIndex(d.speed.findData("F"))
    d.baud.setCurrentText("9600")
    d.auto_connect.setChecked(True)
    d.stall.setValue(12)
    out = d.result_spec()
    p = out.meter()
    assert (out.name, out.auto_connect) == ("Bench DMM", True)
    assert p == MeterParams(port="COM9", baudrate=9600, function="CURR:DC", range="0.005", speed="F", poll_s=0.0, stall_timeout_s=12.0)
    d.close()
    again = InstrumentDialog(win, out)                                         # re-opening shows what was saved
    assert again.function.currentData() == "CURR:DC" and again.range.currentData() == "0.005" and again.speed.currentData() == "F"
    assert again.baud.currentText() == "9600" and again.stall.value() == 12
    again.function.setCurrentIndex(again.function.findData("FREQ"))
    assert not again.range.isEnabled() and again.result_spec().meter().range == "AUTO"
    again.close()


def test_every_function_has_a_label_and_the_ranged_ones_list_auto_plus_manual_ranges(app, win):
    from app.devices.instruments import XDM_FUNCTIONS
    assert set(METER_FUNCTION_LABELS) == set(XDM_FUNCTIONS)
    d = InstrumentDialog(win, SourceSpec.new(KIND_METER, "DMM #1"))
    for key, (_c, _u, _n, ranged) in XDM_FUNCTIONS.items():
        d.function.setCurrentIndex(d.function.findData(key))
        assert d.range.isEnabled() == ranged, key
        assert (d.range.count() > 1) == ranged, key
    d.close()


def test_psu_dialog_round_trips_into_psu_params_and_a_simulated_one_only_asks_name_and_colour(app, win):
    d = InstrumentDialog(win, SourceSpec.new(KIND_PSU, "PSU #1"))
    d.show()
    assert d.poll.value() == pytest.approx(0.3) and not hasattr(d, "function")
    d.port.setEditText("COM11")
    d.poll.setValue(0.5)
    d.auto_reconnect.setChecked(False)
    out = d.result_spec()
    assert out.psu() == PsuParams(port="COM11", baudrate=115200, poll_s=0.5, stall_timeout_s=5.0) and not out.auto_reconnect
    d.close()
    sim = InstrumentDialog(win, SourceSpec.new(KIND_METER, "Sim DMM #1", simulated=True))
    sim.show()
    assert sim.name_edit.isVisible() and not sim.port.isVisible() and not sim.baud.isVisible() and not sim.auto_connect.isVisible()
    sim.name_edit.setText("Renamed")
    assert sim.result_spec().name == "Renamed"
    sim.close()


def test_edit_source_dialog_dispatches_instruments_to_their_own_dialog(app, win, monkeypatch):
    seen = []

    def fake_exec(self):
        seen.append(type(self).__name__)
        return Accepted
    monkeypatch.setattr(QtWidgets.QDialog, "exec", fake_exec)
    for kind in (KIND_METER, KIND_PSU):
        for sim in (False, True):
            assert edit_source_dialog(win, SourceSpec.new(kind, "x", simulated=sim)) is not None
    assert seen == ["InstrumentDialog"] * 4
    edit_source_dialog(win, SourceSpec.new(KIND_PPK2, "p", simulated=True))
    assert seen[-1] == "SimDialog"


def test_card_menu_has_the_usual_entries_and_edit_and_remove_work(app, win, monkeypatch):
    sb, mgr = win.sidebar, win.ctx.manager
    spec = add_simulated(win, KIND_METER, monkeypatch)
    offered = choose_menu_entry(monkeypatch, "Open dedicated cards (new tab)")
    opened = []
    monkeypatch.setattr(sb.tabs, "open_device_tab", lambda sid: opened.append(sid))
    sb._menu(spec.id, win.pos())
    assert [t for t, _e in offered] == ["Connect", "Disconnect", "Reconnect", "Open dedicated cards (new tab)", "Settings…", "Remove"]
    assert dict(offered)["Connect"] and not dict(offered)["Disconnect"]
    assert opened == [spec.id]

    def fake_exec(self):                                                       # edit the name and colour through the card menu
        self.name_edit.setText("Shunt DMM")
        self.color_btn.color = "#112233"
        return Accepted
    monkeypatch.setattr(InstrumentDialog, "exec", fake_exec)
    choose_menu_entry(monkeypatch, "Settings…")
    sb._menu(spec.id, win.pos())
    assert mgr.specs[spec.id].name == "Shunt DMM" and mgr.specs[spec.id].color == "#112233"
    assert sb._cards[spec.id].name.text() == "Shunt DMM"

    monkeypatch.setattr(QtWidgets.QMessageBox, "question", lambda *a, **k: QtWidgets.QMessageBox.StandardButton.Yes)
    choose_menu_entry(monkeypatch, "Remove")
    sb._menu(spec.id, win.pos())
    assert spec.id not in mgr.specs and spec.id not in sb._cards


def test_status_bar_counts_instruments_and_the_demo_set_adds_none(app, win, monkeypatch):
    win._update_status_bar()
    assert win.cnt_inst.text() == "0 instruments"
    add_simulated(win, KIND_METER, monkeypatch)
    win._update_status_bar()
    assert win.cnt_inst.text() == "1 instrument"
    add_simulated(win, KIND_PSU, monkeypatch)
    win._update_status_bar()
    assert win.cnt_inst.text() == "2 instruments" and win.cnt_ppk.text() == "0 PPK2 devices" and win.cnt_uart.text() == "0 UART sources"
    win.ctx.manager.disconnect_all()
    for sid in list(win.ctx.manager.specs):
        win.ctx.manager.remove(sid)
    win.add_demo_sources()
    win._update_status_bar()
    assert win.cnt_inst.text() == "0 instruments" and win.cnt_ppk.text() == "2 PPK2 devices"
    win.ctx.manager.disconnect_all()
