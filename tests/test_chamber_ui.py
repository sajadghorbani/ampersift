"""The climate chamber in the sidebar: the Add menus, the settings dialog and its round trip into ChamberParams, the card (sub line,
actual -> setpoint reading, stopped / running / ALARM, tooltip), the card menu, removal and the status-bar counter.
Simulated chambers only; no port is touched."""
import re
import time

import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx  # noqa: E402
from app.devices.specs import KIND_CHAMBER, ChamberParams, SourceSpec  # noqa: E402
from app.ui import dialogs  # noqa: E402
from app.ui.dialogs import ChamberDialog, edit_source_dialog  # noqa: E402
from app.ui.icons import icon  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402
from app.ui.theme import ERR  # noqa: E402

PORTS = [{"device": "COM3", "description": "USB Serial Port (COM3)", "vid": 0x0403, "pid": 0x6001, "serial_number": "", "location": ""}]
Accepted = QtWidgets.QDialog.DialogCode.Accepted
REAL, SIM = "Climate chamber (Vötsch VT 4002)…", "Simulated climate chamber…"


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


def device_menu(win):
    btn = next(b for b in win.sidebar.body.findChildren(QtWidgets.QToolButton) if b.text() == "Add")
    return btn.menu()


def add_menu(win):
    acq = next(a.menu() for a in win.menubar.actions() if "Acquisition" in a.text())
    return next(a.menu() for a in acq.actions() if a.text() == "Add source")


def add_sim(win, monkeypatch, **sim):
    """Add a simulated chamber (dialog accepted unchanged); ``sim`` shapes the simulated link (e.g. time_scale)."""
    monkeypatch.setattr(ChamberDialog, "exec", lambda self: Accepted)
    spec = win.sidebar.add_source(KIND_CHAMBER, True)
    assert spec is not None
    spec.sim = dict(sim)
    return spec


def connect(win, spec):
    win.ctx.manager.connect(spec.id)
    assert wait_for(lambda: win.ctx.manager.snapshot()[spec.id].state.value == "running")
    assert wait_for(lambda: win.ctx.live.series.get(spec.id) is not None and win.ctx.live.series[spec.id].latest() is not None)


def card_of(win, spec):
    win.sidebar.update_status()
    return win.sidebar._cards[spec.id]


# ---------------------------------------------------------------------------------------------------------- menus
def test_both_add_menus_list_the_chamber_entries_next_to_the_other_instruments(app, win):
    dev = [a.text() for a in device_menu(win).actions() if a.text()]
    assert dev.index("RF attenuator (Mini-Circuits RC4DAT / RC8DAT)…") < dev.index(REAL) < dev.index("Otii Arc / Arc Pro…")
    assert dev.index("Simulated RF attenuator…") < dev.index(SIM) < dev.index("Simulated Otii Arc…")
    assert dev.index(REAL) < dev.index("Simulated PPK2…") < dev.index(SIM)
    assert not any("Detect" in t and "chamber" in t.lower() for t in dev)                    # no port is probed
    texts = [a.text() for a in add_menu(win).actions()]
    assert texts.index("RF attenuator (Mini-Circuits RC4DAT / RC8DAT)…") < texts.index(REAL) < texts.index("Otii Arc / Arc Pro…")
    assert texts.index("Simulated RF attenuator…") < texts.index(SIM) < texts.index("Simulated Otii Arc…")


def test_new_chamber_sources_get_the_next_free_name_a_colour_and_nothing_is_connected(app, win, monkeypatch):
    seen = []
    monkeypatch.setattr(ChamberDialog, "exec", lambda self: (seen.append((self.spec.kind, self.spec.name, dict(self.spec.params),
                                                                         self.spec.simulated, self.port_row.isVisibleTo(self))), Accepted)[1])
    connected = []
    monkeypatch.setattr(win.ctx.manager, "connect", lambda sid: connected.append(sid))
    next(a for a in device_menu(win).actions() if a.text() == REAL).trigger()
    next(a for a in add_menu(win).actions() if a.text() == REAL).trigger()
    next(a for a in device_menu(win).actions() if a.text() == SIM).trigger()
    next(a for a in add_menu(win).actions() if a.text() == SIM).trigger()
    assert seen == [(KIND_CHAMBER, "Chamber #1", {}, False, True), (KIND_CHAMBER, "Chamber #2", {}, False, True),
                    (KIND_CHAMBER, "Sim chamber #1", {}, True, False), (KIND_CHAMBER, "Sim chamber #2", {}, True, False)]
    assert not connected
    specs = list(win.ctx.manager.specs.values())
    assert len(specs) == 4 and len({s.color for s in specs}) == 4 and all(s.color for s in specs)
    assert [s.simulated for s in specs] == [False, False, True, True]
    assert list(win.sidebar._cards) == [s.id for s in specs]


def test_cancelling_the_dialog_adds_nothing(app, win, monkeypatch):
    monkeypatch.setattr(ChamberDialog, "exec", lambda self: QtWidgets.QDialog.DialogCode.Rejected)
    assert win.sidebar.add_source(KIND_CHAMBER, False) is None
    assert not win.ctx.manager.specs


def test_the_chamber_icon_paints_and_differs_from_the_other_icons(app):
    imgs = {k: icon(k, "#ffd23f", 20).pixmap(20, 20).toImage() for k in ("chamber", "meter", "psu", "attenuator", "otii", "wave", "uart")}
    assert any(imgs["chamber"].pixelColor(x, y).alpha() > 0 for x in range(20) for y in range(20))
    for other in ("meter", "psu", "attenuator", "otii", "wave", "uart"):
        assert imgs["chamber"] != imgs[other]


# ---------------------------------------------------------------------------------------------------------- dialog
def test_chamber_dialog_defaults_come_from_chamber_params_and_tooltips_explain_the_fields(app, win):
    d = ChamberDialog(win, SourceSpec.new(KIND_CHAMBER, "Chamber #1"))
    d.show()
    p = ChamberParams()
    ok = d.buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Ok)
    assert d.address.value() == 0 and d.address.text() == "00" and d.baud.currentText() == "9600"
    assert d.poll.value() == pytest.approx(p.poll_s) and d.stall.value() == p.stall_timeout_s
    assert (d.min_c.value(), d.max_c.value()) == (p.min_c, p.max_c) == (-40.0, 180.0)
    assert d.auto_reconnect.isChecked() and not d.auto_connect.isChecked() and ok.isEnabled()
    assert (d.address.minimum(), d.address.maximum()) == (0, 99)
    assert d.port.count() == 1 and d.port.itemData(0) == "COM3"
    for w in (d.port, d.baud):
        assert "9600 baud 8N1 by default" in w.toolTip()
    assert "RS-232, 9600 baud 8N1 by default - set on the chamber's controller; the address is 00 unless it was changed" in d.port.toolTip()
    tip = "Setpoints outside this range are refused by the application (the chamber has its own protection)"
    assert d.limits_row.toolTip() == tip and d.min_c.toolTip() == tip and d.max_c.toolTip() == tip
    assert d.form.labelForField(d.limits_row).toolTip() == tip
    d.close()


def test_chamber_dialog_round_trips_every_field_into_chamber_params(app, win):
    d = ChamberDialog(win, SourceSpec.new(KIND_CHAMBER, "Chamber #1"))
    d.show()
    d.name_edit.setText("Oven")
    d.color_btn.color = "#112233"
    d.port.setEditText("COM9")
    d.address.setValue(7)
    d.baud.setCurrentText("19200")
    d.poll.setValue(3.5)
    d.min_c.setValue(-20.0)
    d.max_c.setValue(120.5)
    d.stall.setValue(45)
    d.auto_reconnect.setChecked(False)
    d.auto_connect.setChecked(True)
    out = d.result_spec()
    assert out.params == ChamberParams(model="vt4002", port="COM9", baudrate=19200, address=7, poll_s=3.5, stall_timeout_s=45.0,
                                       min_c=-20.0, max_c=120.5).to_dict()
    assert (out.name, out.color, out.auto_reconnect, out.auto_connect) == ("Oven", "#112233", False, True)
    d.close()
    again = ChamberDialog(win, out)
    again.show()
    assert again.name_edit.text() == "Oven" and again.color_btn.color == "#112233"
    assert again.port.currentText() == "COM9" and again.address.value() == 7 and again.address.text() == "07"
    assert again.baud.currentText() == "19200" and again.poll.value() == pytest.approx(3.5) and again.stall.value() == 45
    assert (again.min_c.value(), again.max_c.value()) == (-20.0, 120.5)
    assert not again.auto_reconnect.isChecked() and again.auto_connect.isChecked()
    assert again.result_spec().params == out.params
    again.close()


def test_a_detected_port_is_stored_by_its_device_name(app, win):
    d = ChamberDialog(win, SourceSpec.new(KIND_CHAMBER, "Chamber #1", port="COM3"))
    d.show()
    assert d.port.currentIndex() == 0 and d.result_spec().chamber().port == "COM3"
    d.close()


def test_the_limits_must_be_ordered_or_ok_is_disabled(app, win):
    d = ChamberDialog(win, SourceSpec.new(KIND_CHAMBER, "Chamber #1"))
    d.show()
    ok = d.buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Ok)
    d.min_c.setValue(100.0)
    d.max_c.setValue(100.0)
    assert not ok.isEnabled() and ok.toolTip()
    d.max_c.setValue(90.0)
    assert not ok.isEnabled()
    d.min_c.setValue(80.0)
    assert ok.isEnabled() and not ok.toolTip()
    d.min_c.setValue(95.0)
    assert not ok.isEnabled()
    d.max_c.setValue(150.0)
    assert ok.isEnabled()
    d.close()


def test_a_simulated_chamber_dialog_asks_for_name_and_colour_only(app, win):
    d = ChamberDialog(win, SourceSpec.new(KIND_CHAMBER, "Sim chamber #1", simulated=True))
    d.show()
    assert d.name_edit.isVisible() and d.color_btn.isVisible()
    for w in (d.port_row, d.address, d.baud, d.poll, d.limits_row, d.stall, d.auto_reconnect, d.auto_connect):
        assert not w.isVisible()
    assert d.buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Ok).isEnabled()
    d.name_edit.setText("Sim oven")
    out = d.result_spec()
    assert out.name == "Sim oven" and out.chamber() == ChamberParams()
    d.close()


def test_edit_source_dialog_routes_the_chamber_to_its_own_dialog(app, win, monkeypatch):
    seen = []
    monkeypatch.setattr(QtWidgets.QDialog, "exec", lambda self: (seen.append(type(self).__name__), Accepted)[1])
    for sim in (False, True):
        assert edit_source_dialog(win, SourceSpec.new(KIND_CHAMBER, "x", simulated=sim)) is not None
    assert seen == ["ChamberDialog", "ChamberDialog"]


# ------------------------------------------------------------------------------------------------------- cards
def test_the_sub_line_shows_the_port_and_address_or_simulated(app, win):
    mgr, sb = win.ctx.manager, win.sidebar
    specs = {"real": SourceSpec.new(KIND_CHAMBER, "A", port="COM3", address=7), "blank": SourceSpec.new(KIND_CHAMBER, "B"),
             "sim": SourceSpec.new(KIND_CHAMBER, "C", simulated=True)}
    for s in specs.values():
        mgr.add(s)
    win.ctx.sources_changed.emit()
    assert {k: sb._cards[s.id].sub.text() for k, s in specs.items()} == {
        "real": "COM3  ·  addr 07", "blank": "no port  ·  addr 00", "sim": "simulated"}
    assert all(not sb._cards[s.id].run_state.isVisibleTo(sb) for s in specs.values())


def test_the_simulated_chamber_card_shows_actual_to_setpoint_and_its_state(app, win, monkeypatch):
    mgr = win.ctx.manager
    spec = add_sim(win, monkeypatch, time_scale=200.0)
    assert spec.name == "Sim chamber #1"
    card = win.sidebar._cards[spec.id]
    assert card.value.text() == "idle" and not card.run_state.isVisibleTo(win.sidebar)
    connect(win, spec)
    assert wait_for(lambda: mgr.instrument_state(spec.id).get("setpoint") == 25.0)
    card = card_of(win, spec)
    assert re.fullmatch(r"\d+\.\d → 25\.0 °C", card.value.text()), card.value.text()
    t_ns, vals = win.ctx.live.series[spec.id].latest()
    assert card.value.text() == f"{float(vals[0]):.1f} → {float(vals[1]):.1f} °C"
    assert card.run_state.isVisibleTo(win.sidebar) and card.run_state.text() == "stopped"
    assert "readings/s" in card.toolTip() and "Vötsch VT 4002" in card.toolTip() and "ALARM" not in card.toolTip()
    mgr.set_chamber(spec.id, setpoint_c=60.0, run=True)
    assert wait_for(lambda: (win.sidebar.update_status(), card.run_state.text() == "running")[1])
    assert wait_for(lambda: (win.sidebar.update_status(), card.value.text().endswith("→ 60.0 °C"))[1])
    mgr.set_chamber(spec.id, run=False)
    assert wait_for(lambda: (win.sidebar.update_status(), card.run_state.text() == "stopped")[1])
    mgr.disconnect(spec.id)
    assert wait_for(lambda: mgr.snapshot()[spec.id].state.value != "running")
    win.sidebar.update_status()
    assert not card.run_state.isVisibleTo(win.sidebar) and "→" not in card.value.text()


def test_missing_values_show_two_dashes(app, win, monkeypatch):
    mgr, sb = win.ctx.manager, win.sidebar
    spec = add_sim(win, monkeypatch, time_scale=100.0)
    connect(win, spec)
    mgr.disconnect(spec.id)
    assert wait_for(lambda: mgr.snapshot()[spec.id].state.value != "running")
    st = win.ctx.live.series[spec.id]
    t_ns = st.latest()[0]
    st.append(t_ns + 1, [float("nan"), 25.0])
    assert sb._live_reading(spec, spec.id) == "-- → 25.0 °C"
    st.append(t_ns + 2, [float("nan"), float("nan")])
    assert sb._live_reading(spec, spec.id) == "-- → -- °C"
    st.append(t_ns + 3, [23.46, float("nan")])
    assert sb._live_reading(spec, spec.id) == "23.5 → -- °C"


def test_an_alarm_turns_the_state_red_and_the_tooltip_carries_the_error_text(app, win, monkeypatch):
    mgr = win.ctx.manager
    spec = add_sim(win, monkeypatch, time_scale=100.0)
    connect(win, spec)
    card = card_of(win, spec)
    assert card.run_state.text() in ("stopped", "running") and ERR not in card.run_state.styleSheet()
    mgr.workers[spec.id].transport.link.inject_error(1, "temp.limit.test space / fan")
    assert wait_for(lambda: (win.sidebar.update_status(), card.run_state.text() == "ALARM")[1])
    assert ERR in card.run_state.styleSheet()
    tip = card.toolTip()
    assert "ALARM: error 01: temp.limit.test space / fan" in tip and "State: running" in tip and "Device: Vötsch VT 4002" in tip
    assert tip.count("temp.limit") == 1                                    # the health warning and the alarm are one line
    assert "→" in card.value.text()                                         # the reading stays visible during the alarm
    assert mgr.instrument_command(spec.id, "quit_error") == "0"
    assert wait_for(lambda: (win.sidebar.update_status(), card.run_state.text() != "ALARM")[1])
    assert ERR not in card.run_state.styleSheet() and "ALARM" not in card.toolTip()


@pytest.mark.parametrize("width", [236, 250, 340])
def test_the_card_is_shortened_not_clipped_in_the_narrow_and_wide_sidebar(app, win, monkeypatch, width):
    sb = win.sidebar
    spec = add_sim(win, monkeypatch)
    card = sb._cards[spec.id]
    card.value.setText("-123.4 → 180.0 °C")
    card.set_run_state("ALARM", True)
    sb.setFixedWidth(width)
    for _ in range(6):
        QtWidgets.QApplication.processEvents()
    assert card.width() <= sb.width()
    for w in (card.name, card.sub, card.value, card.run_state):
        assert w.width() > 8
    assert card.menu_btn.geometry().right() <= card.rect().right()
    assert card.value.geometry().right() < card.menu_btn.geometry().left()
    assert card.name.width() >= 45 and card.sub.width() >= 45               # the name keeps some room
    assert card.value.text() == "-123.4 → 180.0 °C"                         # the full text stays available
    shown = QtWidgets.QLabel.text(card.value)
    assert card.value.fontMetrics().horizontalAdvance(shown) <= card.value.width()


def test_card_menu_opens_the_device_tab_edits_and_removes_a_chamber_and_it_counts_as_an_instrument(app, win, monkeypatch):
    sb, mgr = win.sidebar, win.ctx.manager
    spec = add_sim(win, monkeypatch)
    win._update_status_bar()
    assert win.cnt_inst.text() == "1 instrument" and win.cnt_ppk.text() == "0 PPK2 devices" and win.cnt_uart.text() == "0 UART sources"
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
        assert isinstance(self, ChamberDialog)
        self.name_edit.setText("Climate A")
        self.color_btn.color = "#112233"
        return Accepted
    monkeypatch.setattr(ChamberDialog, "exec", edit)
    choice["name"] = "Settings…"
    sb._menu(spec.id, win.pos())
    assert mgr.specs[spec.id].name == "Climate A" and mgr.specs[spec.id].color == "#112233"
    assert sb._cards[spec.id].name.text() == "Climate A" and mgr.specs[spec.id].simulated

    monkeypatch.setattr(QtWidgets.QMessageBox, "question", lambda *a, **k: QtWidgets.QMessageBox.StandardButton.Yes)
    choice["name"] = "Remove"
    sb._menu(spec.id, win.pos())
    assert spec.id not in mgr.specs and spec.id not in sb._cards
    win._update_status_bar()
    assert win.cnt_inst.text() == "0 instruments"


def test_editing_a_real_chamber_through_its_card_keeps_the_port_and_changes_the_limits(app, win, monkeypatch):
    sb, mgr = win.sidebar, win.ctx.manager
    spec = mgr.add(SourceSpec.new(KIND_CHAMBER, "Oven", port="COM3", address=2))
    win.ctx.sources_changed.emit()

    def edit(self):
        assert self.port.currentText().startswith("COM3") and self.address.value() == 2
        self.min_c.setValue(-10.0)
        self.max_c.setValue(90.0)
        return Accepted
    monkeypatch.setattr(ChamberDialog, "exec", edit)
    sb._select(spec.id)
    sb.configure_selected()
    p = mgr.specs[spec.id].chamber()
    assert (p.port, p.address, p.min_c, p.max_c) == ("COM3", 2, -10.0, 90.0)
    assert sb._cards[spec.id].sub.text() == "COM3  ·  addr 02"
