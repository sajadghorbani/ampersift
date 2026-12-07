"""The oscilloscope UI for a Hantek 6022: the dialog, the settings tabs, the Device Control page and the scope card offer what that
hardware has (no MULTI port, no peak detect, DC coupling only, edge trigger, its own sample rates) and OWON keeps what it had.
A simulated Hantek only: nothing here touches hardware."""
import time

import pytest

pytest.importorskip("PyQt6")


from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.devices.assets import default_firmware  # noqa: E402
from app.devices.specs import HANTEK_6022_HW, KIND_SCOPE, SourceSpec
from app.ui.dialogs import ScopeDialog  # noqa: E402
from app.ui.workspace import create_panel  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return get_app()


def wait(app, cond, panel=None, seconds=8.0):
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


def test_the_dialog_offers_the_hantek_models_with_their_firmware_fields(app):
    spec = SourceSpec.new(KIND_SCOPE, "Scope #1")
    d = ScopeDialog(None, spec)
    d.show()
    labels = [d.model.itemText(i) for i in range(d.model.count())]
    assert "Hantek 6022BE" in labels and "Hantek 6022BL" in labels and "OWON VDS1022" in labels
    assert d.fw_label.text() == "FPGA firmware" and d.flavour.isHidden()                   # OWON: an FPGA file, no firmware family
    owon_tip = d.model.toolTip()
    d.model.setCurrentIndex(d.model.findData("hantek6022bl"))
    assert d.fw_label.text() == "Firmware" and not d.flavour.isHidden()
    assert "Zadig" in d.model.toolTip() and "35 V with a x1 probe" in d.model.toolTip() and d.model.toolTip() != owon_tip
    assert "app/assets/firmware/hantek" in d.firmware.toolTip() and "fx2lafw-hantek-6022be.fw" in d.firmware.toolTip()
    assert d.firmware.text() == default_firmware("hantek") and d.firmware.placeholderText() == default_firmware("hantek")
    d.name_edit.setText("Bench Hantek")
    d.firmware.setText(r"C:\fw\dso6022be.hex")
    d.flavour.setCurrentIndex(d.flavour.findData("openhantek"))
    out = d.result_spec()
    p = out.scope()
    assert (out.name, p.model, p.firmware, p.firmware_flavour, p.family) == ("Bench Hantek", "hantek6022bl", r"C:\fw\dso6022be.hex", "openhantek", "hantek")
    again = ScopeDialog(None, out)
    again.show()
    assert again.model.currentData() == "hantek6022bl" and again.flavour.currentData() == "openhantek" and not again.flavour.isHidden()
    d.model.setCurrentIndex(d.model.findData("vds1022"))
    assert d.flavour.isHidden() and d.fw_label.text() == "FPGA firmware"
    d.close()
    again.close()


def test_a_simulated_scope_dialog_hides_the_firmware_fields_for_every_model(app):
    spec = SourceSpec.new(KIND_SCOPE, "Sim", simulated=True, model="hantek6022be")
    d = ScopeDialog(None, spec)
    d.show()
    assert d.flavour.isHidden() and d.firmware_row.isHidden() and d.model.isHidden() and not d.seed.isHidden()
    d.close()


@pytest.fixture
def bench(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    sid = ctx.manager.add(SourceSpec.new(KIND_SCOPE, "Hantek", simulated=True, model="hantek6022be", fps=40.0)).id
    ctx.sources_changed.emit()
    store = ctx.live.scopes[sid]
    ctx.manager.connect(sid)
    assert wait(app, lambda: store.frame_count >= 3)
    p = create_panel(ctx, "scope", config={"device": ["live", sid], "pinned": True})
    p.resize(1000, 640)
    p.show()
    pump(app, 0.5, [p])
    yield ctx, p, sid
    p.cleanup()
    ctx.shutdown()


def test_the_scope_card_offers_what_the_hantek_has(app, bench):
    ctx, p, sid = bench
    sp = p.settings_panel
    assert wait(app, lambda: p.settings.model == "hantek6022be", p)
    pump(app, 0.3, [p])
    assert [sp.ch[n]["coupling"].count() for n in ("CH1", "CH2")] == [1, 1] and all(w["coupling"].isHidden() for w in sp.ch.values())
    assert not sp.ch["CH1"]["card"].isHidden() and sp.ch["CH3"]["card"].isHidden() and sp.ch["CH4"]["card"].isHidden()   # two inputs only
    assert sp.a["multi"].isHidden() and sp.a["peak"].isHidden() and not sp.a["tb"].isHidden()
    assert items(sp.t["source"]) == ["CH1", "CH2"] and items(sp.t["mode"]) == ["edge"]
    assert items(sp.a["tb"]) == list(HANTEK_6022_HW.time_per_div()) and items(p.top.tb_combo) == list(HANTEK_6022_HW.time_per_div())
    assert items(sp.a["rate"]) == list(HANTEK_6022_HW.rates)
    assert items(sp.ch["CH1"]["scale"]) == list(HANTEK_6022_HW.ranges_for(p.settings.channels["CH1"].probe))
    assert sp.b_cal.text() == "Measure zero offset…" and sp.b_flash.text() == "Save EEPROM backup…"
    assert sp.t["holdoff"].minimum() == pytest.approx(HANTEK_6022_HW.holdoff_range[0])


def test_the_timebase_wheel_and_edits_stay_on_the_hantek_series(app, bench):
    ctx, p, sid = bench
    assert wait(app, lambda: p.settings.model == "hantek6022be", p)
    series = list(HANTEK_6022_HW.time_per_div())
    p._edit({"time_per_div": series[3]})
    assert wait(app, lambda: abs(p.settings.time_per_div - series[3]) < 1e-9, p)
    p._wheel(1, False)                                                                    # one step towards a faster timebase
    assert wait(app, lambda: abs(p.settings.time_per_div - series[2]) < 1e-9, p)
    assert p.settings.sample_rate in HANTEK_6022_HW.rates


def test_an_owon_scope_keeps_its_controls(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    sid = ctx.manager.add(SourceSpec.new(KIND_SCOPE, "Owon", simulated=True, fps=40.0)).id
    ctx.sources_changed.emit()
    ctx.manager.connect(sid)
    assert wait(app, lambda: ctx.live.scopes[sid].frame_count >= 3)
    p = create_panel(ctx, "scope", config={"device": ["live", sid], "pinned": True})
    p.resize(1000, 640)
    p.show()
    pump(app, 0.5, [p])
    sp = p.settings_panel
    assert not sp.a["multi"].isHidden() and not sp.a["peak"].isHidden() and all(not w["coupling"].isHidden() for w in sp.ch.values())
    assert items(sp.t["source"]) == ["CH1", "CH2", "EXT"] and items(sp.t["mode"]) == ["edge", "slope", "pulse"]
    assert items(sp.ch["CH1"]["coupling"]) == ["DC", "AC", "GND"] and sp.b_cal.text() == "Calibrate…"
    p.cleanup()
    ctx.shutdown()


def test_the_device_control_page_has_no_multi_port_for_a_hantek(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    hid = ctx.manager.add(SourceSpec.new(KIND_SCOPE, "Hantek", simulated=True, model="hantek6022bl")).id
    oid = ctx.manager.add(SourceSpec.new(KIND_SCOPE, "Owon", simulated=True)).id
    ctx.sources_changed.emit()
    p = create_panel(ctx, "devicectl")
    p.resize(420, 340)
    p.show()
    pump(app, 0.3, [p])
    try:
        p.combo.setCurrentIndex(p.combo.findData(hid))
        pump(app, 0.3, [p])
        assert p.stack.currentIndex() == 7 and p.s_multi.isHidden() and p.s_multi_lbl.isHidden()
        assert p.s_calibrate.text() == "Measure zero…" and p.s_flash.text() == "Save EEPROM backup…"
        assert "Hantek 6022BL" in p.s_note.text() and "35 V" in p.s_note.text()
        p.combo.setCurrentIndex(p.combo.findData(oid))
        pump(app, 0.3, [p])
        assert not p.s_multi.isHidden() and p.s_calibrate.text() == "Calibrate…" and p.s_flash.text() == "Save flash backup…"
    finally:
        ctx.manager.disconnect_all()
        p.cleanup()
        p.deleteLater()
        ctx.shutdown()


def test_the_firmware_field_starts_with_the_bundled_folder_and_stores_nothing_for_it(app):
    from app.devices.assets import default_firmware
    spec = SourceSpec.new(KIND_SCOPE, "Scope #1")
    d = ScopeDialog(None, spec)
    d.show()
    assert d.firmware.text() == default_firmware("owon") and d.link.currentData() == "native" and not d.link.isHidden()
    out = d.result_spec().scope()
    assert out.firmware == "" and out.link == "native"                          # the default is "the bundled one", not a path
    d.model.setCurrentIndex(d.model.findData("hantek6022be"))
    assert d.firmware.text() == default_firmware("hantek") and d.link.isHidden()   # the default follows the model
    d.model.setCurrentIndex(d.model.findData("vds1022i"))
    assert d.firmware.text() == default_firmware("owon") and not d.link.isHidden()
    d.firmware.setText(r"C:\my\fpga")
    d.link.setCurrentIndex(d.link.findData("package"))
    d.model.setCurrentIndex(d.model.findData("hantek6022bl"))                      # a path the user chose is not replaced
    assert d.firmware.text() == r"C:\my\fpga"
    d.model.setCurrentIndex(d.model.findData("vds1022"))
    p = d.result_spec().scope()
    assert (p.model, p.firmware, p.link) == ("vds1022", r"C:\my\fpga", "package")
    again = ScopeDialog(None, d.result_spec())
    again.show()
    assert again.link.currentData() == "package" and again.firmware.text() == r"C:\my\fpga"
    d.close()
    again.close()
