"""The oscilloscope UI for the Tektronix DPO4034: the dialog (VISA resource, timeout, detection), four channel cards, record length /
acquisition mode / averages / bandwidth controls, four traces on the screen, measurements made by the scope, and the Device Control
page. A simulated DPO4034 and a simulated PyVISA only; nothing here touches hardware."""
import time

import pytest

pytest.importorskip("PyQt6")

import tek_fake as tf  # noqa: E402
from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.devices import tek_dpo4000 as tek  # noqa: E402
from app.devices.specs import KIND_SCOPE, TEK_DPO4000_HW, ScopeSettings, SourceSpec  # noqa: E402
from app.ui.dialogs import ScopeDialog  # noqa: E402
from app.ui.workspace import create_panel  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return get_app()


def wait(app, cond, panel=None, seconds=10.0):
    end = time.time() + seconds
    while time.time() < end:
        if panel is not None:
            panel.refresh()
        app.processEvents()
        if cond():
            return True
        time.sleep(0.02)
    return False


def items(cb):
    return [cb.itemData(i) for i in range(cb.count())]


# ================================================================================================= dialog
def test_the_dialog_offers_the_dpo4034_with_visa_fields(app, monkeypatch):
    d = ScopeDialog(None, SourceSpec.new(KIND_SCOPE, "Scope #1"))
    d.show()
    assert "Tektronix DPO4034" in [d.model.itemText(i) for i in range(d.model.count())]
    assert not d.resource_row.isHidden() is False and d.resource_row.isHidden() and d.visa_timeout.isHidden()          # OWON: no VISA fields
    d.model.setCurrentIndex(d.model.findData("dpo4034"))
    assert not d.visa_mode.isHidden() and d.visa_mode.currentData() == "auto" and d.resource_row.isHidden() and not d.visa_timeout.isHidden()
    d.visa_mode.setCurrentIndex(d.visa_mode.findData("usb"))                                                           # USB: the resource field
    assert not d.resource_row.isHidden() and d.ip_row.isHidden()
    assert d.firmware_row.isHidden() and d.link.isHidden() and d.flavour.isHidden()                                   # no firmware to choose
    assert "pip install pyvisa" in d.model.toolTip() and "VISA resource" in d.model.toolTip() and "300 V" in d.model.toolTip()
    found = [("USB0::0x1AB1::0x04CE::DS1ZA2::INSTR", "RIGOL TECHNOLOGIES,DS1054Z,DS1ZA2,00.04"),
             ("USB0::0x0699::0x0410::C012345::INSTR", "TEKTRONIX,DPO4034,C012345,CF:91.1CT FV:v1.20")]
    monkeypatch.setattr(tek, "list_resources", lambda *a, **k: found)
    d.detect_btn.click()
    assert d.resource.count() == 2 and d.resource.currentData() == "USB0::0x0699::0x0410::C012345::INSTR" and "✔" in d.resource.currentText()
    d.visa_timeout.setValue(25)
    out = d.result_spec().scope()
    assert (out.model, out.resource, out.timeout_s, out.family) == ("dpo4034", "USB0::0x0699::0x0410::C012345::INSTR", 25.0, "visa")
    again = ScopeDialog(None, d.result_spec())
    again.show()
    assert again.model.currentData() == "dpo4034" and again.resource.currentText() == "USB0::0x0699::0x0410::C012345::INSTR"
    assert again.visa_timeout.value() == 25 and not again.resource_row.isHidden() and again.firmware_row.isHidden()
    d.resource.setEditText("")
    assert d.result_spec().scope().resource == ""                                                                     # empty = detect
    d.model.setCurrentIndex(d.model.findData("vds1022"))
    assert d.resource_row.isHidden() and not d.firmware_row.isHidden() and not d.link.isHidden()
    d.close()
    again.close()


def test_the_dialog_offers_automatic_ethernet_and_usb_and_shows_the_fields_of_the_one_chosen(app):
    d = ScopeDialog(None, SourceSpec.new(KIND_SCOPE, "Scope #1", model="dpo4034"))
    d.show()
    assert [d.visa_mode.itemData(i) for i in range(d.visa_mode.count())] == ["auto", "lan", "usb"]
    assert d.visa_mode.currentData() == "auto" and not d.visa_mode.isHidden()
    assert d.ip_row.isHidden() and d.resource_row.isHidden() and d.result_spec().scope().resource == ""      # automatic: nothing to enter
    d.visa_mode.setCurrentIndex(d.visa_mode.findData("lan"))
    assert not d.ip_row.isHidden() and d.resource_row.isHidden() and not d.test_btn.isHidden()
    d.visa_mode.setCurrentIndex(d.visa_mode.findData("usb"))
    assert d.ip_row.isHidden() and not d.resource_row.isHidden() and not d.test_usb_btn.isHidden()
    d.model.setCurrentIndex(d.model.findData("vds1022"))                                            # an OWON has no VISA fields at all
    assert d.visa_mode.isHidden() and d.ip_row.isHidden() and d.resource_row.isHidden()
    assert d.result_spec().scope().resource == ""
    d.close()


def test_ethernet_takes_the_ip_address_usb_the_resource_and_each_is_remembered_when_the_other_is_chosen(app):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    usb = "USB0::0x0699::0x0410::C012345::INSTR"
    d = ScopeDialog(None, SourceSpec.new(KIND_SCOPE, "Scope #1", model="dpo4034"))
    d.show()
    d.visa_mode.setCurrentIndex(d.visa_mode.findData("lan"))
    QTest.keyClicks(d.ip, "10.16.0.76")
    assert d.resource.currentText() == "TCPIP0::10.16.0.76::INSTR"                                  # the address builds the resource
    out = d.result_spec().scope()
    assert (out.model, out.resource, out.family) == ("dpo4034", "TCPIP0::10.16.0.76::INSTR", "visa")
    again = ScopeDialog(None, d.result_spec())                                                      # saved: opens in Ethernet mode, address shown
    again.show()
    assert again.visa_mode.currentData() == "lan" and again.ip.text() == "10.16.0.76"
    assert not again.ip_row.isHidden() and again.resource_row.isHidden()
    again.close()
    d.visa_mode.setCurrentIndex(d.visa_mode.findData("usb"))                                        # USB: the resource field, empty at first
    assert d.resource.currentText() == "" and d.ip.text() == "10.16.0.76" and d.result_spec().scope().resource == ""
    d.resource.setEditText(usb)
    assert d.result_spec().scope().resource == usb
    again = ScopeDialog(None, d.result_spec())
    again.show()
    assert again.visa_mode.currentData() == "usb" and again.resource.currentText() == usb and again.ip_row.isHidden()
    again.close()
    d.visa_mode.setCurrentIndex(d.visa_mode.findData("lan"))                                        # and back: the address is still there
    assert d.ip.text() == "10.16.0.76" and d.result_spec().scope().resource == "TCPIP0::10.16.0.76::INSTR"
    d.visa_mode.setCurrentIndex(d.visa_mode.findData("usb"))
    assert d.resource.currentText() == usb                                                          # ... and so is the USB resource
    d.visa_mode.setCurrentIndex(d.visa_mode.findData("auto"))
    assert d.result_spec().scope().resource == ""                                                   # automatic: empty = detect
    d.visa_mode.setCurrentIndex(d.visa_mode.findData("lan"))
    d.ip.selectAll()
    QTest.keyClick(d.ip, Qt.Key.Key_Delete)
    assert d.resource.currentText() == "" and d.result_spec().scope().resource == ""                # (no address, nothing to connect to: detect)
    QTest.keyClicks(d.ip, "scope.lab")
    assert d.result_spec().scope().resource == "TCPIP0::scope.lab::INSTR"                           # (a host name works too)
    d.visa_mode.setCurrentIndex(d.visa_mode.findData("usb"))
    d.resource.setEditText("TCPIP0::192.168.1.20::INSTR")                                           # typing a LAN resource fills the address
    assert d.ip.text() == "192.168.1.20" and d.result_spec().scope().resource == "TCPIP0::192.168.1.20::INSTR"
    d.close()


def test_the_test_buttons_ask_the_scope_and_report_what_came_back(app, monkeypatch):
    from PyQt6 import QtWidgets
    from app.core.errors import DeviceOpenError
    shown = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "information", staticmethod(lambda *a, **k: shown.append(("info", a[2]))))
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning", staticmethod(lambda *a, **k: shown.append(("warn", a[2]))))
    asked = []

    def identify(resource, *a, **k):
        asked.append(resource)
        if "10.16.0.99" in resource:
            raise DeviceOpenError(f"Cannot open {resource}: timeout", hint="Check the IP address.")
        return {"10.16.0.76": "TEKTRONIX,DPO4034,C022399,CF:91.1CT FV:v2.62"}.get(tek.lan_host(resource), "RIGOL TECHNOLOGIES,DS1054Z,DS1ZA2,00.04")
    monkeypatch.setattr(tek, "identify", identify)
    d = ScopeDialog(None, SourceSpec.new(KIND_SCOPE, "Scope #1", model="dpo4034"))
    d.show()
    d.visa_mode.setCurrentIndex(d.visa_mode.findData("lan"))
    d.test_btn.click()                                                                              # nothing entered yet
    assert asked == [] and shown[-1][0] == "info" and "IP address" in shown[-1][1]
    d.ip.setText("10.16.0.76")
    d.ip.textEdited.emit("10.16.0.76")
    d.test_btn.click()
    assert asked == ["TCPIP0::10.16.0.76::INSTR"] and shown[-1][0] == "info" and "TEKTRONIX,DPO4034,C022399" in shown[-1][1]
    d.ip.textEdited.emit("10.16.0.99")
    d.test_btn.click()
    assert shown[-1][0] == "warn" and "Cannot open TCPIP0::10.16.0.99::INSTR" in shown[-1][1] and "Check the IP address." in shown[-1][1]
    d.ip.textEdited.emit("10.16.0.5")
    d.test_btn.click()
    assert shown[-1][0] == "warn" and "not a Tektronix DPO / MSO4000" in shown[-1][1] and "DS1054Z" in shown[-1][1]
    d.visa_mode.setCurrentIndex(d.visa_mode.findData("usb"))                                        # USB has its own Test button
    d.resource.setEditText("USB0::0x0699::0x0410::C012345::INSTR")
    d.test_usb_btn.click()
    assert asked[-1] == "USB0::0x0699::0x0410::C012345::INSTR" and shown[-1][0] == "warn"
    d.close()


def test_a_failing_detection_is_reported_not_raised(app, monkeypatch):
    from PyQt6 import QtWidgets
    shown = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning", staticmethod(lambda *a, **k: shown.append(a[2])))
    from app.core.errors import DeviceOpenError

    def boom(*a, **k):
        raise DeviceOpenError("PyVISA is not installed", hint="pip install pyvisa")
    monkeypatch.setattr(tek, "list_resources", boom)
    d = ScopeDialog(None, SourceSpec.new(KIND_SCOPE, "Scope #1", model="dpo4034"))
    d.show()
    d.detect_btn.click()
    assert shown and "PyVISA is not installed" in shown[0] and "pip install pyvisa" in shown[0]
    d.close()


def test_a_simulated_dpo4034_dialog_has_no_connection_fields(app):
    d = ScopeDialog(None, SourceSpec.new(KIND_SCOPE, "Sim", simulated=True, model="dpo4034"))
    d.show()
    assert d.resource_row.isHidden() and d.visa_timeout.isHidden() and d.firmware_row.isHidden() and not d.seed.isHidden()
    assert d.visa_mode.isHidden() and d.ip_row.isHidden()
    d.close()


# ================================================================================================= the scope card
@pytest.fixture
def bench(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    st = ScopeSettings(model="dpo4034").merge({"channels": {"CH3": {"enabled": True}, "CH4": {"enabled": True}}})
    sid = ctx.manager.add(SourceSpec.new(KIND_SCOPE, "DPO", simulated=True, model="dpo4034", fps=40.0, settings=st.to_dict())).id
    ctx.sources_changed.emit()
    store = ctx.live.scopes[sid]
    ctx.manager.connect(sid)
    assert wait(app, lambda: store.frame_count >= 3)
    p = create_panel(ctx, "scope", config={"device": ["live", sid], "pinned": True})
    p.resize(1100, 700)
    p.show()
    pump(app, 0.6, [p])
    yield ctx, p, sid
    p.cleanup()
    ctx.shutdown()


def test_the_card_shows_four_channels_and_the_new_controls(app, bench):
    ctx, p, sid = bench
    sp = p.settings_panel
    assert wait(app, lambda: p.settings.model == "dpo4034", p)
    pump(app, 0.3, [p])
    assert all(not sp.ch[n]["card"].isHidden() for n in ("CH1", "CH2", "CH3", "CH4"))
    assert items(sp.t["source"]) == ["CH1", "CH2", "CH3", "CH4"] and items(sp.ch["CH4"]["bw"]) == ["full", "250m", "20m"]
    assert not sp.ch["CH1"]["bw"].isHidden() and not sp.a["rl"].isHidden() and not sp.a["acq"].isHidden()
    assert items(sp.a["rl"]) == list(TEK_DPO4000_HW.record_lengths) and items(sp.a["acq"]) == list(TEK_DPO4000_HW.acq_modes)
    assert items(sp.a["tb"]) == list(TEK_DPO4000_HW.time_per_div()) and items(p.top.tb_combo) == list(TEK_DPO4000_HW.time_per_div())
    assert sp.a["multi"].isHidden() and sp.a["peak"].isHidden() and sp.a["roll"].isHidden() and sp.b_cal.isHidden() and sp.b_flash.isHidden()
    assert sp.a["navg"].isHidden()                                                                  # only in the Average mode
    assert items(sp.a["rate"])[0] == pytest.approx(10000 / (10 * 4e-10)) and sp.a["rate"].count() == len(TEK_DPO4000_HW.time_per_div())
    assert items(sp.ch["CH1"]["scale"]) == list(TEK_DPO4000_HW.ranges_for(p.settings.channels["CH1"].probe))
    assert p.settings.sample_rate == sp.a["rate"].currentData()


def test_all_four_traces_are_drawn_and_have_markers(app, bench):
    ctx, p, sid = bench
    assert wait(app, lambda: all(p.view.curves[n].isVisible() for n in ("CH1", "CH2", "CH3", "CH4")), p)
    assert all(p.view.handles[n].isVisible() for n in ("CH1", "CH2", "CH3", "CH4"))
    p.bottom.setCurrentIndex(2)                                                                      # the Channels tab
    rows = p.bottom.channels.table
    assert wait(app, lambda: rows.rowCount() == 4, p)
    assert [rows.item(r, 0).text() for r in range(4)] == ["CH1", "CH2", "CH3", "CH4"]


def test_changing_the_record_length_mode_and_averages_from_the_controls(app, bench):
    ctx, p, sid = bench
    sp = p.settings_panel
    assert wait(app, lambda: p.settings.model == "dpo4034", p)
    pump(app, 0.3, [p])
    cb = sp.a["rl"]
    cb.setCurrentIndex(cb.findData(100000))
    cb.activated.emit(cb.currentIndex())
    assert wait(app, lambda: ctx.manager.scope_state(sid)["settings"]["record_length"] == 100000, p)
    assert wait(app, lambda: p._frame is not None and p._frame.n == 100000, p, 20)
    acq = sp.a["acq"]
    acq.setCurrentIndex(acq.findData("average"))
    acq.activated.emit(acq.currentIndex())
    assert wait(app, lambda: ctx.manager.scope_state(sid)["settings"]["acq_mode"] == "average", p)
    pump(app, 0.4, [p])
    assert not sp.a["navg"].isHidden()
    n = sp.a["navg"]
    n.setCurrentIndex(n.findData(64))
    n.activated.emit(n.currentIndex())
    assert wait(app, lambda: ctx.manager.scope_state(sid)["settings"]["averages"] == 64, p)
    bw = sp.ch["CH2"]["bw"]
    bw.setCurrentIndex(bw.findData("20m"))
    bw.activated.emit(bw.currentIndex())
    assert wait(app, lambda: ctx.manager.scope_state(sid)["settings"]["channels"]["CH2"]["bandwidth"] == "20m", p)


def test_the_device_control_page_has_no_calibration_or_multi_for_the_dpo4034(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    tid = ctx.manager.add(SourceSpec.new(KIND_SCOPE, "Tek", simulated=True, model="dpo4034")).id
    oid = ctx.manager.add(SourceSpec.new(KIND_SCOPE, "Owon", simulated=True)).id
    ctx.sources_changed.emit()
    p = create_panel(ctx, "devicectl")
    p.resize(420, 340)
    p.show()
    pump(app, 0.3, [p])
    try:
        p.combo.setCurrentIndex(p.combo.findData(tid))
        pump(app, 0.3, [p])
        assert p.stack.currentIndex() == 7 and p.s_multi.isHidden() and p.s_calibrate.isHidden() and p.s_flash.isHidden()
        assert "Tektronix DPO4034" in p.s_note.text() and "300 V" in p.s_note.text()
        p.combo.setCurrentIndex(p.combo.findData(oid))
        pump(app, 0.3, [p])
        assert not p.s_multi.isHidden() and not p.s_calibrate.isHidden() and not p.s_flash.isHidden()
    finally:
        ctx.manager.disconnect_all()
        p.cleanup()
        p.deleteLater()
        ctx.shutdown()


# ================================================================================================= measurements made by the scope
def test_the_scope_can_make_the_measurements(app, tmp_path, monkeypatch):
    pv = tf.FakePyvisa()
    monkeypatch.setattr(tek, "_pyvisa", lambda module=None: pv)
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    st = ScopeSettings(model="dpo4034").merge({"channels": {"CH2": {"enabled": True}}, "trigger": {"level": 1.65}, "time_per_div": 1e-3})
    sid = ctx.manager.add(SourceSpec.new(KIND_SCOPE, "DPO", model="dpo4034", fps=20.0, settings=st.to_dict())).id
    ctx.sources_changed.emit()
    store = ctx.live.scopes[sid]
    ctx.manager.connect(sid)
    assert wait(app, lambda: store.frame_count >= 3, None, 20)
    p = create_panel(ctx, "scope", config={"device": ["live", sid], "pinned": True, "disp": {"measures": ["freq", "pk2pk", "top", "pos_width"]}})
    p.resize(1100, 700)
    p.show()
    pump(app, 0.6, [p])
    try:
        m = p.bottom.measure
        assert wait(app, lambda: not m.source_combo.isHidden(), p)
        assert [m.source_combo.itemData(i) for i in range(m.source_combo.count())] == ["app", "scope"]
        m.source_combo.setCurrentIndex(1)
        m.source_combo.activated.emit(1)
        p.bottom.setCurrentIndex(0)
        assert wait(app, lambda: "measured by the scope" in m.note.text(), p, 20), m.note.text()
        t = m.table
        rows = {t.item(r, 0).text(): [t.item(r, c).text() for c in range(1, t.columnCount())] for r in range(t.rowCount())}
        assert "Frequency" in rows and rows["Frequency"][0].startswith("1") and "kHz" in rows["Frequency"][0]
        assert [t.horizontalHeaderItem(c).text() for c in range(1, t.columnCount())] == ["CH1", "CH2"]
        assert rows["Peak-to-peak"][0].startswith("3.3") and "—" not in rows["Peak-to-peak"][0]
        assert not m.window_combo.isEnabled()                                                       # a window of the frame does not apply
        m.source_combo.setCurrentIndex(0)
        m.source_combo.activated.emit(0)
        assert m.window_combo.isEnabled()
    finally:
        p.cleanup()
        ctx.manager.disconnect_all()
        ctx.shutdown()
