"""Configuration dialogs: fields -> specs round trip (no exec(); widgets driven directly)."""
import pytest

pytest.importorskip("PyQt6")

from ui_harness import get_app, make_ctx  # noqa: E402
from app.analysis.rules import PatternRule  # noqa: E402
from app.devices.specs import KIND_PPK2, KIND_UART, Ppk2Params, SourceSpec, UartParams  # noqa: E402
from app.ui.dialogs import (ImportEventsDialog, Ppk2Dialog, RuleDialog, RulesDialog, SimDialog, SyncGroupsDialog,
                            UartDialog, _port_value)  # noqa: E402
from app.ui.sync import SyncBus  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return get_app()


def test_ppk2_dialog_roundtrips_all_settings(app):
    spec = SourceSpec.new(KIND_PPK2, "Board A", "#112233")
    spec.params = Ppk2Params(port="COM42", mode="ampere", source_mv=3000, stall_timeout_s=5).to_dict()
    d = Ppk2Dialog(None, spec)
    assert d.name_edit.text() == "Board A" and d.mode.currentData() == "ampere"
    assert not d.source_mv.isEnabled() and d.reference_mv.isEnabled()          # source voltage only applies to source mode
    d.name_edit.setText("Renamed")
    d.mode.setCurrentIndex(d.mode.findData("source"))
    assert d.source_mv.isEnabled() and not d.reference_mv.isEnabled() and d.dut_start.isEnabled()
    d.source_mv.setValue(1800)
    d.spike.setChecked(False)
    d.dut_stop.setCurrentIndex(d.dut_stop.findData("keep"))
    d.decoder.setCurrentIndex(d.decoder.findData("stock"))
    d.stall.setValue(0)
    d.auto_reconnect.setChecked(False)
    d.auto_connect.setChecked(True)
    d.port.setEditText("COM7")
    out = d.result_spec()
    p = out.ppk2()
    assert (out.name, out.auto_reconnect, out.auto_connect) == ("Renamed", False, True)
    assert (p.port, p.mode, p.source_mv, p.spike_filter, p.dut_power_on_stop, p.decoder, p.stall_timeout_s) == \
           ("COM7", "source", 1800, False, "keep", "stock", 0.0)
    assert p.energy_basis() == (1800.0, "set")                                   # source mode: voltage is known
    # ampere mode: energy only with a user-assumed voltage
    d.mode.setCurrentIndex(d.mode.findData("ampere"))
    assert d.result_spec().ppk2().energy_basis() == (None, None)
    d.energy_on.setChecked(True)
    d.energy_mv.setValue(3700)
    assert d.result_spec().ppk2().energy_basis() == (3700.0, "assumed")


def test_uart_dialog_roundtrips_serial_settings(app):
    spec = SourceSpec.new(KIND_UART, "Console")
    spec.params = UartParams(port="COM9", baudrate=9600).to_dict()
    d = UartDialog(None, spec)
    d.baud.setCurrentText("921600")
    d.bits.setCurrentIndex(d.bits.findData(7))
    d.parity.setCurrentIndex(d.parity.findData("E"))
    d.stop.setCurrentIndex(d.stop.findData(2.0))
    d.flow.setCurrentIndex(d.flow.findData("rtscts"))
    d.eol.setCurrentIndex(d.eol.findData("crlf"))
    d.encoding.setCurrentText("latin-1")
    d.flush.setValue(100)
    d.ansi.setChecked(False)
    d.port.setEditText("COM11 something typed by hand")
    p = d.result_spec().uart()
    assert (p.port, p.baudrate, p.bytesize, p.parity, p.stopbits, p.rtscts, p.xonxoff, p.eol, p.encoding,
            p.partial_flush_ms, p.strip_ansi) == ("COM11", 921600, 7, "E", 2.0, True, False, "crlf", "latin-1", 100, False)
    d.baud.setCurrentText("not a number")
    assert d.result_spec().uart().baudrate == 115200                               # bad input falls back, no exception
    assert p.bits_per_char == 1 + 7 + 1 + 2.0


def test_port_value_prefers_selected_entry_over_text(app):
    from PyQt6 import QtWidgets
    c = QtWidgets.QComboBox()
    c.setEditable(True)
    c.addItem("COM4  —  nRF Connect USB CDC ACM", "COM4")
    assert _port_value(c) == "COM4"
    c.setEditText("/dev/ttyACM0")
    assert _port_value(c) == "/dev/ttyACM0"
    c.setEditText("")
    assert _port_value(c) == ""


def test_sim_dialog_builds_fault_plan_and_params(app):
    spec = SourceSpec.new(KIND_PPK2, "Sim", simulated=True)
    d = SimDialog(None, spec)
    d.seed.setValue(7)
    d.sleep.setValue(12.5)
    d.period.setValue(0.8)
    d.rate.setValue(50_000)
    d.f_disc.setChecked(True)
    d.f_drop.setChecked(True)
    d.f_delay.setChecked(True)
    sp = d.result_spec().sim_params()
    assert (sp.seed, sp.sleep_ua, sp.period_s, sp.rate_hz) == (7, 12.5, 0.8, 50_000.0)
    assert [f["kind"] for f in sp.faults] == ["disconnect", "drop", "delay"]
    u = SimDialog(None, SourceSpec.new(KIND_UART, "SimU", simulated=True))
    u.f_drop.setChecked(True)
    assert [f["kind"] for f in u.result_spec().sim_params().faults] == ["garbage"]
    assert spec.nominal_rate_hz == 50_000.0


def test_rule_dialog_validates_regex_and_builds_a_rule(app):
    rule = PatternRule("r", "x")
    d = RuleDialog(None, rule, ["u1", "u2"])
    d.regex.setChecked(True)
    d.pattern.setText("(")
    assert not d.buttons.button(d.buttons.StandardButton.Ok).isEnabled() and "Invalid" in d.status.text()
    d.pattern.setText(r"wake #(?P<k>\d+)")
    assert d.buttons.button(d.buttons.StandardButton.Ok).isEnabled()
    d.sources.item(1).setCheckState(d.sources.item(1).checkState().__class__.Unchecked)
    out = d.result_rule()
    assert out.regex and out.pattern.startswith("wake") and out.source_ids == ["u1"]


def test_rules_dialog_edits_context_rules(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=1, connect=False)
    ctx.set_rules([PatternRule("a", "AAA"), PatternRule("b", "BBB")])
    d = RulesDialog(None, ctx)
    assert d.table.rowCount() == 2
    d.table.item(0, 0).setCheckState(d.table.item(0, 0).checkState().__class__.Unchecked)
    d.table.selectRow(1)
    d._remove()
    d._ok()
    assert [(r.name, r.enabled) for r in ctx.rules] == [("a", False)]
    assert ctx.manager.rule_engine.apply("x", "AAA", 0) == []                      # disabled rule does not fire
    ctx.shutdown()


def test_sync_groups_dialog_applies_to_the_bus(app, monkeypatch):
    from PyQt6 import QtWidgets
    bus = SyncBus()
    d = SyncGroupsDialog(None, bus)
    d.table.item(0, 1).setCheckState(d.table.item(0, 1).checkState().__class__.Unchecked)       # group A: range off
    monkeypatch.setattr(QtWidgets.QInputDialog, "getText", staticmethod(lambda *a, **k: ("E", True)))
    d._add()                                                  # the real flow: must keep the edit above while adding
    d._ok()
    assert bus.groups["A"].link_range is False and "E" in bus.groups and bus.groups["B"].link_range is True


def test_import_dialog_reads_event_files(app, tmp_path):
    f = tmp_path / "e.csv"
    f.write_text("ms,label\n5,boot\n9,done\n")
    d = ImportEventsDialog(None, str(f))
    d.unit.setCurrentText("ms")
    d.offset.setValue(1.0)
    d.label.setText("rig")
    from app.core.clock import SessionClock
    evs = d.events(SessionClock())
    assert [(e.t_ns, e.label, e.source_id) for e in evs] == [(1_005_000_000, "boot", "rig"), (1_009_000_000, "done", "rig")]


def _detect_button(dialog):
    from PyQt6 import QtWidgets
    return next(b for b in dialog.findChildren(QtWidgets.QPushButton) if b.text() == "Detect")


def test_uart_dialog_detect_lists_the_ports_and_says_when_there_are_none(app, monkeypatch):
    from app.ui import dialogs as dialogs_mod
    ports = [{"device": "COM6", "description": "USB Serial Device"}, {"device": "COM7", "description": "USB Serial Device"}]
    monkeypatch.setattr(dialogs_mod, "serial_ports", lambda: [])
    spec = SourceSpec.new(KIND_UART, "UART #1", "#a78bfa")
    d = UartDialog(None, spec)
    d.show()
    assert d.port.count() == 0 and d.port.lineEdit().placeholderText().startswith("Choose a port")
    _detect_button(d).click()
    assert d.port.lineEdit().placeholderText().startswith("No serial ports found")
    monkeypatch.setattr(dialogs_mod, "serial_ports", lambda: ports)
    _detect_button(d).click()                                         # nothing chosen yet: the list opens so the ports are seen
    assert d.port.count() == 2 and d.port.view().isVisible() and "2 serial ports found" in d.port.lineEdit().placeholderText()
    d.port.hidePopup()
    d.port.setCurrentIndex(1)
    _detect_button(d).click()                                         # a chosen port stays chosen
    assert d.port.currentData() == "COM7" and not d.port.view().isVisible()
    d.close()


def test_ppk2_dialog_detect_selects_the_first_likely_ppk2_when_no_port_is_set(app, monkeypatch):
    from app.ui import dialogs as dialogs_mod
    found = [{"device": "COM4", "description": "nRF Connect USB CDC ACM", "serial_number": "C8A5"}]
    monkeypatch.setattr(dialogs_mod, "detect_ppk2", lambda: found)
    monkeypatch.setattr(dialogs_mod, "serial_ports", lambda: found + [{"device": "COM6", "description": "USB Serial Device"}])
    spec = SourceSpec.new(KIND_PPK2, "PPK2 #1", "#4aa3ff")
    d = Ppk2Dialog(None, spec)
    assert d.port.currentData() == "COM4"
    d.close()
