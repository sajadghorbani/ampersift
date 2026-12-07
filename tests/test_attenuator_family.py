"""The Mini-Circuits RC4DAT / RC8DAT family: the model table, the driver for 4 and 8 channels (and the 120H's two steps), the settings
dialog's model list, and the attenuator card (also as a panel of its own). Simulated attenuators only - nothing here touches hardware."""
import time

import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtCore  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.core.errors import DeviceProtocolError, VoltageControlError  # noqa: E402
from app.devices.attenuator import Rc4dat, SimAttLink  # noqa: E402
from app.devices.instruments import instrument_channels  # noqa: E402
from app.devices.specs import ATT_MODELS, KIND_ATT, AttParams, SourceSpec, att_model  # noqa: E402
from app.ui.dialogs import AttenuatorDialog  # noqa: E402
from app.ui.workspace import create_panel  # noqa: E402

Qt = QtCore.Qt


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
        time.sleep(0.03)
    return False


def type_db(field, value):
    field.edit.setText(f"{value}")
    field.edit.editingFinished.emit()


@pytest.fixture(scope="module")
def bench(app, tmp_path_factory):
    """A context with a simulated RC4DAT-6G-60, RC8DAT-8G-95 and RC4DAT-8G-120H, all connected."""
    ctx = make_ctx(tmp_path_factory.mktemp("attfam"), n_ppk=0, n_uart=0, connect=False)
    ids = {}
    for key, model in (("a4", "rc4dat-6g-60"), ("a8", "rc8dat-8g-95"), ("a120", "rc4dat-8g-120h")):
        ids[key] = ctx.manager.add(SourceSpec.new(KIND_ATT, key, simulated=True, model=model)).id
    ctx.ids = ids
    ctx.sources_changed.emit()
    ctx.manager.connect_all()
    end = time.time() + 10
    while time.time() < end and not all(ctx.manager.instrument_state(i).get("att") for i in ids.values()):
        app.processEvents()
        time.sleep(0.05)
    yield ctx
    ctx.shutdown()


# -------------------------------------------------------------------------------------------------------- the model table
def test_the_family_table_has_four_and_eight_channel_models_with_their_ranges():
    assert set(ATT_MODELS) == {"rc4dat-6g-30", "rc4dat-6g-60", "rc4dat-6g-95", "rc4dat-8g-95", "rc4dat-8g-120h", "rc8dat-8g-95"}
    assert [ATT_MODELS[k].channels for k in sorted(ATT_MODELS)] == [4, 4, 4, 4, 4, 8]
    assert {k: m.max_db for k, m in ATT_MODELS.items()} == {"rc4dat-6g-30": 30.0, "rc4dat-6g-60": 63.0, "rc4dat-6g-95": 95.0,
                                                          "rc4dat-8g-95": 95.0, "rc4dat-8g-120h": 120.0, "rc8dat-8g-95": 95.0}
    m = ATT_MODELS["rc4dat-6g-60"]
    assert m.snap(-3) == 0.0 and m.snap(99) == 63.0 and m.snap(12.3) == 12.25 and m.snap(12.4) == 12.5
    assert "4 ch" in m.spec_text and "0-63 dB" in m.spec_text and "6000 MHz" in m.spec_text


def test_the_120h_has_a_fine_step_up_to_105_db_and_a_coarse_one_above():
    m = ATT_MODELS["rc4dat-8g-120h"]
    assert m.snap(12.34) == 12.35 and m.snap(104.98) == 105.0 and m.snap(105.0) == 105.0
    assert m.snap(110.07) == 110.1 and m.snap(119.96) == 120.0 and m.snap(500) == 120.0


def test_a_model_is_found_by_key_by_the_reported_name_or_read_from_an_unknown_name():
    assert att_model("rc4dat-6g-60") is ATT_MODELS["rc4dat-6g-60"]
    assert att_model("MN=RC4DAT-6G-60") is ATT_MODELS["rc4dat-6g-60"] and att_model("  rc8dat-8g-95 ").channels == 8
    odd = att_model("RC8DAT-6G-60")                                   # in the family, not in the table: 8 channels, 60 -> 63 dB
    assert odd.channels == 8 and odd.max_db == 63.0 and odd.mhz == (1.0, 6000.0)
    assert att_model("RC4DAT-8G-65H").step_db == 0.05 and att_model("RC4DAT-8G-65H").max_db == 65.0
    assert att_model("not an attenuator").key == "rc4dat-6g-95" and att_model("").key == "rc4dat-6g-95"


# -------------------------------------------------------------------------------------------------------------- driver
def test_a_four_channel_model_reads_and_sets_within_its_own_range():
    link = SimAttLink(model="RC4DAT-6G-60")
    drv = Rc4dat(link, AttParams(model="rc4dat-6g-60", host="SIM"))
    drv.open()
    assert drv.info["device"] == "RC4DAT-6G-60" and drv.info["range"] == "0-63 dB, 0.25 dB steps"
    assert drv.read() == (63.0, 63.0, 63.0, 63.0) and [c.name for c in drv.channels()] == ["CH1", "CH2", "CH3", "CH4"]
    assert drv.set_attenuation(3, 40.1) == 40.0 and link.att == [63.0, 63.0, 40.0, 63.0]
    with pytest.raises(DeviceProtocolError):
        drv.set_attenuation(1, 63.5)                                  # beyond this model's 63 dB (the 6G-95 would take it)
    with pytest.raises(DeviceProtocolError):
        drv.set_attenuation(5, 10)                                    # four channels only
    assert drv.state()["max_db"] == 63.0 and drv.state()["channels"] == 4 and drv.state()["model"] == "RC4DAT-6G-60"
    drv.close()


def test_an_eight_channel_model_records_and_sets_eight_channels():
    link = SimAttLink(model="RC8DAT-8G-95")
    drv = Rc4dat(link, AttParams(model="rc8dat-8g-95", host="SIM"))
    assert [c.name for c in Rc4dat.channels_for(AttParams(model="rc8dat-8g-95"))] == [f"CH{i}" for i in range(1, 9)]
    drv.open()
    assert len(drv.read()) == 8 and drv.state()["channels"] == 8
    assert drv.set_all(20.3) == 20.25 and link.att == [20.25] * 8
    assert drv.set_attenuation(8, 1) == 1.0 and link.att[7] == 1.0
    assert drv.set_many({2: 5.0, 7: 33.33}) == {2: 5.0, 7: 33.25} and link.att[1] == 5.0 and link.att[6] == 33.25 and link.att[0] == 20.25
    with pytest.raises(DeviceProtocolError):
        drv.set_many({9: 5.0})
    drv.close()


def test_the_120h_sets_values_on_its_fine_and_coarse_steps():
    link = SimAttLink(model="RC4DAT-8G-120H")
    drv = Rc4dat(link, AttParams(model="rc4dat-8g-120h", host="SIM"))
    drv.open()
    assert drv.read() == (120.0,) * 4 and drv.state()["step_db"] == 0.05
    assert drv.set_attenuation(1, 12.34) == 12.35 and drv.set_attenuation(2, 110.07) == 110.1
    assert link.att[:2] == [12.35, 110.1]
    drv.close()


def test_set_many_sends_one_command_and_falls_back_to_one_command_per_channel():
    sent = []

    class Spy(SimAttLink):
        def _exec(self, cmd):
            sent.append(cmd)
            return super()._exec(cmd)

    link = Spy(model="RC4DAT-6G-95")
    drv = Rc4dat(link, AttParams(host="SIM"))
    drv.open()
    sent.clear()
    drv.set_many({1: 10, 2: 20.5})
    assert sent == [":SetAttPerChan:1:10_2:20.5"] and link.att[:2] == [10.0, 20.5]

    class NoMany(Spy):                                                # a firmware without the combined command
        def _exec(self, cmd):
            return "0" if cmd.lower().startswith(":setattperchan") else super()._exec(cmd)

    link2 = NoMany(model="RC4DAT-6G-95")
    drv2 = Rc4dat(link2, AttParams(host="SIM"))
    drv2.open()
    sent.clear()
    assert drv2.set_many({3: 7, 4: 8.25}) == {3: 7.0, 4: 8.25}
    assert [c for c in sent if "SETATT:" in c] == [":CHAN:3:SETATT:7", ":CHAN:4:SETATT:8.25"] and link2.att[2:] == [7.0, 8.25]


def test_connecting_to_a_device_with_another_channel_count_is_refused_and_an_odd_name_is_noted():
    drv = Rc4dat(SimAttLink(model="RC4DAT-6G-60"), AttParams(model="rc8dat-8g-95", host="SIM"))
    with pytest.raises(DeviceProtocolError, match="4 channels but this source is set up for 8"):
        drv.open()

    class Odd(SimAttLink):
        def _exec(self, cmd):
            return "MN=RCDAT-ODD" if cmd == ":MN?" else super()._exec(cmd)

    odd = Rc4dat(Odd(), AttParams(model="rc4dat-6g-60", host="SIM"))
    odd.open()                                                        # not a model it knows: keeps the configured one's range
    assert "not a model this application knows" in odd.info["note"] and odd.state()["max_db"] == 63.0


def test_the_simulated_source_follows_its_configured_model(bench):
    for key, n, top in (("a4", 4, 63.0), ("a8", 8, 95.0), ("a120", 4, 120.0)):
        st = bench.manager.instrument_state(bench.ids[key])
        assert st["channels"] == n and st["max_db"] == top and len(st["att"]) == n
        assert len(instrument_channels(bench.manager.specs[bench.ids[key]])) == n


def test_several_channels_can_get_different_values_through_the_manager(app, bench):
    sid = bench.ids["a8"]
    got = bench.manager.set_attenuations(sid, {2: 10.0, 7: 20.3})
    assert got == {2: 10.0, 7: 20.25}
    assert wait(app, lambda: bench.manager.instrument_state(sid)["att"][6] == 20.25)
    assert bench.manager.instrument_state(sid)["att"][1] == 10.0 and bench.manager.instrument_state(sid)["att"][0] == 95.0
    assert [e.label for e in bench.live.events.all() if e.source_id == sid][-1] == "CH2 10, CH7 20.25 dB"
    with pytest.raises(VoltageControlError):
        bench.manager.set_attenuations(sid, {})
    with pytest.raises(VoltageControlError):
        bench.manager.set_attenuations(bench.ids["a4"], {5: 3.0})     # the 4-channel one has no channel 5


# ------------------------------------------------------------------------------------------------------- the dialog
def test_the_settings_dialog_lists_every_model_and_keeps_the_choice(app, bench):
    spec = SourceSpec.from_dict(bench.manager.specs[bench.ids["a4"]].to_dict())
    dlg = AttenuatorDialog(None, spec)
    assert dlg.model.count() == len(ATT_MODELS) and dlg.model.currentData() == "rc4dat-6g-60"
    assert "4 ch" in dlg.model.itemText(dlg.model.findData("rc4dat-6g-60")) and "8 ch" in dlg.model.itemText(dlg.model.findData("rc8dat-8g-95"))
    dlg.model.setCurrentIndex(dlg.model.findData("rc8dat-8g-95"))
    assert dlg.result_spec().att().model == "rc8dat-8g-95"
    dlg.deleteLater()


# --------------------------------------------------------------------------------------------------- the card as a panel
@pytest.fixture
def panel(app, bench):
    made = []

    def make(key, **kw):
        p = create_panel(bench, "attenuator", config={"source": bench.ids[key], "pinned": True, **kw})
        p.resize(700, 760)
        p.show()
        pump(app, 0.6, [p])
        made.append(p)
        return p
    yield make
    for p in made:
        p.cleanup()
        p.deleteLater()


def test_the_card_has_one_channel_card_per_channel_with_the_model_name_as_title(app, panel):
    p4, p8 = panel("a4"), panel("a8")
    assert p4.card.title.text() == "RC4DAT-6G-60" and len(p4.card.channels) == 4
    assert p8.card.title.text() == "RC8DAT-8G-95" and len(p8.card.channels) == 8
    assert [c.name.text() for c in p8.card.channels] == [f"CH {i}" for i in range(1, 9)]          # (no numbered badge, just the name)
    assert not any(hasattr(c, "badge") for c in p8.card.channels)
    assert all(c.color in c.name.styleSheet() for c in p8.card.channels) and "font-weight:800" in p8.card.channels[0].name.styleSheet()
    assert len({c.color for c in p8.card.channels}) == 8                 # a colour for each
    assert wait(app, lambda: all(c.field.isEnabled() for c in p8.card.channels), p8)
    assert all(c.field._hi == 95.0 for c in p8.card.channels) and all(c.field._hi == 63.0 for c in p4.card.channels)
    assert p4.card.channels[0].slider.maximum() == 252 and p8.card.channels[0].slider.maximum() == 380      # one tick per 0.25 dB


def test_an_eight_channel_card_sets_each_channel_as_it_is_edited(app, bench, panel):
    p = panel("a8")
    sid = bench.ids["a8"]
    card = p.card
    assert wait(app, lambda: all(c.field.isEnabled() for c in card.channels), p)
    type_db(card.channels[7].field, 12.5)
    assert wait(app, lambda: bench.manager.instrument_state(sid)["att"][7] == 12.5, p)
    card.channels[4].slider.setValue(int(round(30.0 / 0.25)))            # the slider sends too (no Apply button to press)
    assert wait(app, lambda: bench.manager.instrument_state(sid)["att"][4] == 30.0, p)
    card.channels[0].switch.setChecked(False)                            # a locked channel cannot be changed
    assert not card.channels[0].field.isEnabled() and not card.channels[0].slider.isEnabled()
    assert [e.label for e in bench.live.events.all() if e.source_id == sid][-2:] == ["CH8 12.5 dB", "CH5 30 dB"]
    card.channels[0].switch.setChecked(True)
    assert not hasattr(card, "b_apply")


def test_the_120h_card_snaps_typed_values_to_its_two_steps(app, bench, panel):
    p = panel("a120")
    card = p.card
    assert wait(app, lambda: card.channels[0].field.isEnabled(), p)
    assert card.channels[0].slider.maximum() == 2400                    # 0.05 dB per tick
    type_db(card.channels[0].field, 110.07)
    assert card.channels[0].value() == 110.1
    type_db(card.channels[1].field, 12.34)
    assert card.channels[1].value() == 12.35
    assert wait(app, lambda: bench.manager.instrument_state(bench.ids["a120"])["att"][:2] == [110.1, 12.35], p)


def test_the_arrows_step_by_the_model_step_and_shift_and_ctrl_make_them_bigger(app, panel):
    f = panel("a4").card.channels[0].field
    f.set_value(20.0)
    f._nudge(+1, Qt.KeyboardModifier.NoModifier)
    assert f.value() == 20.25
    f._nudge(+1, Qt.KeyboardModifier.ShiftModifier)
    assert f.value() == 21.25
    f._nudge(-1, Qt.KeyboardModifier.ControlModifier)
    assert f.value() == 11.25
    f._nudge(+1, Qt.KeyboardModifier.ControlModifier)
    f._nudge(+1, Qt.KeyboardModifier.ControlModifier)
    f._nudge(+1, Qt.KeyboardModifier.ControlModifier)
    f._nudge(+1, Qt.KeyboardModifier.ControlModifier)
    f._nudge(+1, Qt.KeyboardModifier.ControlModifier)
    f._nudge(+1, Qt.KeyboardModifier.ControlModifier)
    assert f.value() == 63.0                                            # stops at the model's maximum


def test_the_panel_remembers_its_attenuator_and_follows_the_focus_unless_pinned(app, bench, panel):
    p = panel("a8")
    cfg = p.to_config()
    assert cfg["source"] == bench.ids["a8"] and cfg["pinned"] is True
    q = create_panel(bench, "attenuator", config=cfg)
    assert q.source_id == bench.ids["a8"] and q.pinned and len(q.card.channels) == 8
    q.cleanup()
    q.deleteLater()
    free = create_panel(bench, "attenuator")
    free.show()
    bench.focus_source_changed.emit(bench.ids["a120"])
    pump(app, 0.2, [free])
    assert free.source_id == bench.ids["a120"] and free.card.title.text() == "RC4DAT-8G-120H"
    bench.focus_source_changed.emit(bench.ids["a8"])
    pump(app, 0.2, [free])
    assert free.source_id == bench.ids["a8"] and len(free.card.channels) == 8      # the card is rebuilt for the other model
    p.pinned = True
    bench.focus_source_changed.emit(bench.ids["a4"])
    pump(app, 0.2, [p])
    assert p.source_id == bench.ids["a8"]                                           # pinned: stays
    free.cleanup()
    free.deleteLater()


def test_without_an_attenuator_the_card_says_so_and_is_locked(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    p = create_panel(ctx, "attenuator")
    p.show()
    pump(app, 0.3, [p])
    assert "No RF attenuator" in p.card.status.text()
    assert not p.card.b_link.isEnabled() and not p.card.b_cfg.isEnabled()
    assert not any(c.field.isEnabled() for c in p.card.channels)
    p.cleanup()
    p.deleteLater()
    ctx.shutdown()
