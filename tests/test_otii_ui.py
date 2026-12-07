"""Otii Arc / Arc Pro in the sidebar: the Add menus, a simulated card in Devices with its latest current, the settings dialog and its
round trip into OtiiParams, the card menu, Settings and removal. Simulated sources only."""
import time

import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx  # noqa: E402
from app.devices.specs import KIND_OTII, KIND_PPK2, OtiiParams, SourceSpec  # noqa: E402
from app.ui.dialogs import OtiiDialog, edit_source_dialog  # noqa: E402
from app.ui.icons import icon  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402

Accepted = QtWidgets.QDialog.DialogCode.Accepted


@pytest.fixture(scope="module")
def app():
    return get_app()


@pytest.fixture
def win(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    w = MainWindow(ctx, restore_workspace=False)
    w.show()
    yield w
    w.close()
    w.deleteLater()
    QtWidgets.QApplication.processEvents()
    ctx.shutdown()


def wait_for(cond, timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        QtWidgets.QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.02)
    return False


def device_menu_texts(win):
    btn = next(b for b in win.sidebar.body.findChildren(QtWidgets.QToolButton) if b.text() == "Add")
    return [a.text() for a in btn.menu().actions() if a.text()]


def choose_menu_entry(monkeypatch, name):
    """Make the card menu pick ``name`` instead of waiting for a click; returns the list of entries it offered."""
    offered = []

    def fake_exec(self, *_a):
        acts = [a for a in self.actions() if a.text()]
        offered.extend((a.text(), a.isEnabled()) for a in acts)
        next(a for a in acts if a.text() == name).trigger()
    monkeypatch.setattr(QtWidgets.QMenu, "exec", fake_exec)
    return offered


def add_simulated(win, monkeypatch):
    monkeypatch.setattr(OtiiDialog, "exec", lambda self: Accepted)
    spec = win.sidebar.add_source(KIND_OTII, True)
    assert spec is not None
    return spec


def test_add_menus_have_the_otii_entries(app, win):
    dev = device_menu_texts(win)
    assert dev.index("Otii Arc / Arc Pro…") > dev.index("Power supply (OWON, Korad, East Tester)…")
    assert dev.index("Simulated Otii Arc…") > dev.index("Simulated power supply…")
    assert not any("Detect" in t and "otii" in t.lower() for t in dev)                  # nothing is probed
    acq = next(a.menu() for a in win.menubar.actions() if "Acquisition" in a.text())
    add = next(a.menu() for a in acq.actions() if a.text() == "Add source")
    texts = [a.text() for a in add.actions()]
    assert "Otii Arc / Arc Pro…" in texts and "Simulated Otii Arc…" in texts


def test_the_otii_icon_paints_and_differs_from_the_ppk2_one(app):
    a = icon("otii", "#ffd23f", 20).pixmap(20, 20).toImage()
    b = icon("wave", "#ffd23f", 20).pixmap(20, 20).toImage()
    assert any(a.pixelColor(x, y).alpha() > 0 for x in range(20) for y in range(20))
    assert a != b


def test_adding_a_real_otii_opens_the_dialog_with_the_next_free_name_and_connects_nothing(app, win, monkeypatch):
    seen = []

    def fake_exec(self):
        seen.append((self.spec.kind, self.name_edit.text(), self.conn_row.isVisibleTo(self), self.host.text(), self.tcp_port.value()))
        return Accepted
    monkeypatch.setattr(OtiiDialog, "exec", fake_exec)
    connected = []
    monkeypatch.setattr(win.ctx.manager, "connect", lambda sid: connected.append(sid))
    win.sidebar.add_source(KIND_OTII, False)
    win.sidebar.add_source(KIND_OTII, False)
    assert seen == [(KIND_OTII, "Otii #1", True, "127.0.0.1", 1905), (KIND_OTII, "Otii #2", True, "127.0.0.1", 1905)]
    assert not connected
    specs = list(win.ctx.manager.specs.values())
    assert len({s.color for s in specs}) == 2
    assert [c.sub.text() for c in win.sidebar._cards.values()] == ["Otii app 127.0.0.1:1905", "Otii app 127.0.0.1:1905"]
    assert all(not s.otii().power_on_start for s in specs)


def test_a_simulated_otii_gets_a_devices_card_in_order_with_its_current(app, win, monkeypatch):
    mgr, sb = win.ctx.manager, win.sidebar
    ppk = SourceSpec.new(KIND_PPK2, "PPK A", simulated=True)
    mgr.add(ppk)
    win.ctx.sources_changed.emit()
    otii = add_simulated(win, monkeypatch)
    assert otii.name == "Sim Otii #1" and otii.simulated and otii.otii().power_on_start
    assert list(sb._cards) == [ppk.id, otii.id]                                         # Devices, in the order added
    card = sb._cards[otii.id]
    assert card.sub.text() == "simulated" and card.value.text() == "idle"
    assert not card.badge.isVisibleTo(sb)
    assert card.name.text() == "Sim Otii #1"
    mgr.connect(otii.id)
    assert wait_for(lambda: mgr.snapshot()[otii.id].state.value == "running")
    assert wait_for(lambda: (sb.update_status(), card.value.text().split()[-1] in ("uA", "mA", "nA", "A", "µA"))[1], 12.0)
    assert card.value.text()[0].isdigit()
    assert "kSa/s" in card.toolTip()
    mgr.disconnect(otii.id)
    wait_for(lambda: mgr.snapshot()[otii.id].state.value != "running")
    sb.update_status()
    assert card.value.text() != ""


def test_dialog_round_trips_its_fields_into_otii_params(app, win):
    spec = SourceSpec.new(KIND_OTII, "Otii #1")
    d = OtiiDialog(win, spec)
    d.show()
    assert d.host.text() == "127.0.0.1" and d.tcp_port.value() == 1905
    assert d.rate.currentData() == 4000 and d.range.currentData() == "auto"
    assert not d.power_on.isChecked() and not d.power_off.isChecked()
    assert "Automation Toolbox" in d.host.toolTip() and "otii-tcp-client" in d.host.toolTip()
    assert "never" in d.power_on.toolTip().lower()
    d.name_edit.setText("Arc bench")
    d.host.setText("10.0.0.5")
    d.tcp_port.setValue(1906)
    d.device.setText("Arc Pro")
    d.voltage.setValue(3.6)
    d.max_current.setValue(0.25)
    d.rate.setCurrentIndex(d.rate.findData(2000))
    d.range.setCurrentIndex(d.range.findData("high"))
    d.power_on.setChecked(True)
    d.power_off.setChecked(True)
    d.auto_reconnect.setChecked(True)
    d.auto_connect.setChecked(True)
    out = d.result_spec()
    assert out.name == "Arc bench" and out.auto_reconnect and out.auto_connect
    assert out.params == OtiiParams(host="10.0.0.5", port=1906, device="Arc Pro", main_voltage_v=3.6, max_current_a=0.25,
                                    samplerate=2000, range_mode="high", power_on_start=True, power_off_on_stop=True).to_dict()
    assert out.otii().range_mode == "high"
    d.close()


def test_the_connection_choice_shows_the_matching_fields_and_round_trips(app, win):
    d = OtiiDialog(win, SourceSpec.new(KIND_OTII, "Otii #1"))
    d.show()
    assert d.connection.currentData() == "app" and d.conn_row.isVisibleTo(d)
    assert not d.serial_row.isVisibleTo(d) and not d.core_row.isVisibleTo(d)
    d.connection.setCurrentIndex(d.connection.findData("arc"))
    assert d.serial_row.isVisibleTo(d) and not d.conn_row.isVisibleTo(d) and not d.core_row.isVisibleTo(d)
    d.connection.setCurrentIndex(d.connection.findData("core"))
    assert d.core_row.isVisibleTo(d) and not d.serial_row.isVisibleTo(d) and not d.conn_row.isVisibleTo(d)
    d.connection.setCurrentIndex(d.connection.findData("auto"))
    assert d.serial_row.isVisibleTo(d) and d.core_row.isVisibleTo(d) and not d.conn_row.isVisibleTo(d)
    d.serial_port.setEditText("COM9")                                          # values stay in the hidden fields too
    d.core_exe.setText("C:\\Otii\\otii_core.exe")
    d.connection.setCurrentIndex(d.connection.findData("arc"))
    out = d.result_spec().otii()
    assert out.connection == "arc" and out.serial_port == "COM9" and out.core_exe == "C:\\Otii\\otii_core.exe"
    d.close()


def test_the_uart_log_option_is_native_only_and_round_trips(app, win):
    d = OtiiDialog(win, SourceSpec.new(KIND_OTII, "Otii #1"))
    d.show()
    assert not d.uart_log.isChecked() and int(d.uart_baud.currentText()) == 115200       # off by default
    assert not d.uart_row.isVisibleTo(d)                                                # the app path cannot read its log
    d.connection.setCurrentIndex(d.connection.findData("core"))
    assert d.uart_row.isVisibleTo(d) and d.uart_log.isVisibleTo(d)
    d.uart_log.setChecked(True)
    d.uart_baud.setEditText("921600")
    out = d.result_spec().otii()
    assert out.uart_log is True and out.uart_baudrate == 921600
    assert out.uart_eol == "auto" and out.uart_encoding == "utf-8" and out.uart_strip_ansi is True
    d.close()

    fresh = OtiiDialog(win, SourceSpec.new(KIND_OTII, "Otii #2"))
    fresh.show()
    fresh.uart_baud.setEditText("not a number")                                          # a bad rate keeps the known one
    assert fresh.result_spec().otii().uart_baudrate == 115200
    fresh.close()


def test_a_simulated_otii_dialog_has_no_uart_log_option(app, win):
    d = OtiiDialog(win, SourceSpec.new(KIND_OTII, "Sim", simulated=True))
    d.show()
    assert not d.uart_row.isVisibleTo(d) and not d.uart_log.isChecked()
    d.close()


def test_voltage_spin_box_is_limited_to_the_arc_range(app, win):
    d = OtiiDialog(win, SourceSpec.new(KIND_OTII, "Otii #1"))
    assert d.voltage.minimum() == 0.5 and d.voltage.maximum() == 5.0
    d.voltage.setValue(9)
    assert d.voltage.value() == 5.0
    d.close()


def test_simulated_dialog_hides_the_connection_fields_and_keeps_the_hidden_values(app, win):
    spec = SourceSpec.new(KIND_OTII, "Sim Otii #1", simulated=True, power_on_start=True, samplerate=2000, max_current_a=0.4)
    d = OtiiDialog(win, spec)
    d.show()
    for w in (d.connection, d.conn_row, d.serial_row, d.core_row, d.device, d.max_current, d.rate, d.power_off, d.auto_reconnect,
              d.auto_connect):
        assert not w.isVisibleTo(d)
        label = d.form.labelForField(w)
        assert label is None or not label.isVisibleTo(d)
    for w in (d.name_edit, d.color_btn, d.voltage, d.range, d.power_on):
        assert w.isVisibleTo(d)
    assert d.power_on.isChecked()
    d.voltage.setValue(2.5)
    out = d.result_spec().otii()
    assert out.main_voltage_v == 2.5 and out.samplerate == 2000 and out.max_current_a == 0.4 and out.power_on_start
    d.close()


def test_edit_source_dialog_opens_the_otii_dialog_for_both_real_and_simulated(app, win, monkeypatch):
    kinds = []
    monkeypatch.setattr(OtiiDialog, "exec", lambda self: kinds.append(type(self).__name__) or Accepted)
    assert edit_source_dialog(win, SourceSpec.new(KIND_OTII, "a")) is not None
    assert edit_source_dialog(win, SourceSpec.new(KIND_OTII, "b", simulated=True)) is not None
    assert kinds == ["OtiiDialog", "OtiiDialog"]


def test_card_menu_has_the_ppk2_entries_and_settings_and_remove_work(app, win, monkeypatch):
    mgr, sb = win.ctx.manager, win.sidebar
    otii = add_simulated(win, monkeypatch)
    opened = []
    monkeypatch.setattr(sb.tabs, "open_device_tab", lambda sid: opened.append(sid))
    offered = choose_menu_entry(monkeypatch, "Open dedicated cards (new tab)")
    sb._menu(otii.id, sb.mapToGlobal(sb.rect().center()))
    assert [t for t, _ in offered] == ["Connect", "Disconnect", "Reconnect", "Open dedicated cards (new tab)", "Settings…", "Remove"]
    assert opened == [otii.id]
    # Settings
    monkeypatch.setattr(OtiiDialog, "exec", lambda self: (self.name_edit.setText("Arc renamed"), self.voltage.setValue(4.2), Accepted)[2])
    choose_menu_entry(monkeypatch, "Settings…")
    sb._menu(otii.id, sb.mapToGlobal(sb.rect().center()))
    assert mgr.specs[otii.id].name == "Arc renamed" and mgr.specs[otii.id].otii().main_voltage_v == 4.2
    assert sb._cards[otii.id].name.text() == "Arc renamed"
    # Remove
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", staticmethod(lambda *a, **k: QtWidgets.QMessageBox.StandardButton.Yes))
    choose_menu_entry(monkeypatch, "Remove")
    sb._menu(otii.id, sb.mapToGlobal(sb.rect().center()))
    assert otii.id not in mgr.specs and otii.id not in sb._cards


def test_status_bar_counts_otii_with_the_instruments_and_demo_sources_have_none(app, win, monkeypatch):
    add_simulated(win, monkeypatch)
    win._update_status_bar()
    assert win.cnt_inst.text() == "1 instrument" and win.cnt_ppk.text() == "0 PPK2 devices"
    win.add_demo_sources()
    win._update_status_bar()
    assert sum(1 for s in win.ctx.manager.specs.values() if s.kind == KIND_OTII) == 1
    assert win.cnt_ppk.text() == "2 PPK2 devices" and win.cnt_inst.text() == "1 instrument"
