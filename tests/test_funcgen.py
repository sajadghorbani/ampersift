"""The UNI-T UTG932E function generator: the driver against a simulated instrument that answers the way the programming manual says
(set, read back, limits, system settings, reset), and the source in the manager (worker, commands, events). No hardware."""
import math
import time

import pytest

from app.core.errors import DeviceProtocolError, VoltageControlError
from app.devices.specs import AWG_MODELS, KIND_AWG, AwgParams, SourceSpec
from app.devices.utg900e import CH_SETTINGS, ORDER, SYS_SETTINGS, SimUtgLink, Utg900e, canonical, describe, relevant, validate

pytest.importorskip("PyQt6")
from ui_harness import get_app, make_ctx, pump  # noqa: E402


def driver(**kw):
    link = SimUtgLink()
    d = Utg900e(link, AwgParams(**kw))
    d.open()
    return d, link


# ------------------------------------------------------------------------------------------------------------- the driver
def test_it_identifies_the_instrument_reads_its_state_and_never_switches_an_output():
    d, link = driver()
    assert d.info["device"] == "UNI-T Technologies UTG932E" and d.info["serial"] == "SIM00001"
    st = d.state()
    assert st["count"] == 2 and set(st["channels"]) == {1, 2} and st["channels"][1]["wave"] == "SINe" and st["channels"][1]["output"] is False
    assert [c.name for c in d.channels()] == ["CH1 freq", "CH1 amp", "CH2 freq", "CH2 amp", "Counter"]
    got = d.read()
    assert got[:4] == (1000.0, 1.0, 1000.0, 1.0) and math.isnan(got[4])


def test_it_refuses_an_instrument_that_is_not_a_generator():
    class Other(SimUtgLink):
        def _exec(self, cmd):
            return "KORAD KD3005P V6.6" if cmd == "*IDN?" else None
    with pytest.raises(DeviceProtocolError, match="not a UNI-T"):
        Utg900e(Other(), AwgParams()).open()


def test_changes_are_sent_in_a_sensible_order_and_read_back():
    d, link = driver()
    sent = []
    real = link.write
    link.write = lambda c: (sent.append(c), real(c))[1]
    got = d.set_channel(1, {"output": True, "frequency": 2500, "wave": "square", "amplitude": 2.5, "duty": 30})
    assert [c.split()[0] for c in sent] == [":CHANnel1:BASE:WAVe", ":CHANnel1:BASE:FREQuency", ":CHANnel1:BASE:AMPLitude", ":CHANnel1:BASE:DUTY",
                                            ":CHANnel1:OUTPut"]                        # (the output last)
    assert sent[0] == ":CHANnel1:BASE:WAVe SQUare" and sent[1] == ":CHANnel1:BASE:FREQuency 2500"
    assert got["wave"] == "SQUare" and got["frequency"] == 2500.0 and got["amplitude"] == 2.5 and got["duty"] == 30.0 and got["output"] is True
    assert describe(d.state()["channels"][1]) == "2.5 kHz square 2.5 Vpp"
    assert d.state()["channels"][2]["output"] is False                                 # the other channel was not touched


def test_a_new_waveform_reads_back_its_own_settings():
    d, _ = driver()
    got = d.set_channel(2, {"wave": "pulse"})
    assert "duty" in got and "rise" in got and "fall" in got and "symmetry" not in got
    got = d.set_channel(2, {"wave": "ramp"})
    assert "symmetry" in got and "rise" not in got
    got = d.set_channel(2, {"mode": "FM", "fm_deviation": 200})
    assert got["mode"] == "FM" and got["fm_deviation"] == 200.0 and "mod_frequency" in got and "mod_depth" not in got
    got = d.set_channel(2, {"mode": "Line"})
    assert {"sweep_start", "sweep_stop", "sweep_time"} <= set(got)


def test_values_are_checked_before_anything_is_sent():
    d, link = driver()
    before = link.queries
    for bad in ({"frequency": 1e9}, {"frequency": 0}, {"amplitude": 0.0001}, {"duty": 120}, {"phase": 400}, {"wave": "triangle"}, {"mode": "ZZ"}):
        with pytest.raises(DeviceProtocolError):
            d.set_channel(1, bad)
    with pytest.raises(DeviceProtocolError, match="channels 1 to 2"):
        d.set_channel(3, {"output": True})
    with pytest.raises(DeviceProtocolError, match="unknown generator setting"):
        d.set_channel(1, {"colour": 1})
    assert d.state()["channels"][1]["output"] is False and link.queries == before
    assert d.set_channel(1, {"wave": "RAMP", "frequency": 400e3})["frequency"] == 400e3
    with pytest.raises(DeviceProtocolError, match="range of frequency"):
        d.set_channel(1, {"frequency": 500e3})                                          # (a ramp stops at 400 kHz)


def test_the_instrument_limits_a_value_and_the_answer_says_what_it_took():
    d, link = driver()
    link.model = dict(link.model, max_vpp=5.0)
    assert d.set_channel(1, {"amplitude": 8.0})["amplitude"] == 5.0


def test_names_are_accepted_in_any_spelling():
    assert canonical("wave", "sine") == "SINe" and canonical("wave", "SIN") == "SINe" and canonical("wave", "Square") == "SQUare"
    assert canonical("mode", "linear sweep") == "Line" and canonical("mode", "am") == "AM" and canonical("amp_unit", "Vpp") == "VPP"
    assert canonical("mod_wave", "up ramp") == "UPRamp"
    with pytest.raises(ValueError):
        canonical("wave", "saw")
    assert validate("utg932e", "SINe", "output", "on") is True and validate("utg932e", "SINe", "arb_index", 2.0) == 2


def test_system_settings_and_the_frequency_counter():
    d, _ = driver()
    assert d.set_system({"phase_mode": "SYNChronization", "beep": False, "brightness": 70}) == {"phase_mode": "SYNChronization", "beep": False,
                                                                                               "brightness": 70}
    assert math.isnan(d.read()[-1])
    d.set_system({"counter": True})
    assert d.read()[-1] == pytest.approx(1000.0, rel=1e-3) and d.state()["system"]["counter_hz"] == pytest.approx(1000.0, rel=1e-3)
    with pytest.raises(DeviceProtocolError):
        d.set_system({"volume": 3})
    with pytest.raises(DeviceProtocolError):
        d.set_system({"brightness": 5})


def test_the_amplitude_is_only_recorded_while_the_unit_is_vpp():
    d, _ = driver()
    d.set_channel(1, {"amp_unit": "VRMS"})
    got = d.read()
    assert math.isnan(got[1]) and got[3] == 1.0


def test_the_background_rounds_pick_up_a_change_made_on_the_front_panel():
    d, link = driver()
    link.ch[1]["offset"] = 0.75                                    # (somebody turned the knob)
    for _ in range(30):
        d.read()
    assert d.state()["channels"][1]["offset"] == 0.75


def test_reset_sends_rst_and_reads_everything_again():
    d, link = driver()
    d.set_channel(1, {"frequency": 5000, "output": True})
    got = d.reset()
    assert got["channels"][1]["frequency"] == 1000.0 and got["channels"][1]["output"] is False


def test_every_setting_has_a_command_a_type_and_a_place_in_the_order():
    assert set(ORDER) == set(CH_SETTINGS) and len(ORDER) == len(set(ORDER))
    assert all(v[0].startswith(":") for v in list(CH_SETTINGS.values()) + list(SYS_SETTINGS.values()))
    assert relevant({"wave": "DC"}).count("frequency") == 0 and "duty" in relevant({"wave": "SQUare"})
    assert AWG_MODELS["utg932e"]["channels"] == 2


# ------------------------------------------------------------------------------------------------------------- the source
@pytest.fixture(scope="module")
def app():
    return get_app()


@pytest.fixture
def gen(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    spec = ctx.manager.add(SourceSpec.new(KIND_AWG, "Generator", simulated=True, poll_s=0.05))
    ctx.manager.connect(spec.id)
    end = time.time() + 10
    while time.time() < end and ctx.series(("live", spec.id)).n < 3:
        app.processEvents()
        time.sleep(0.02)
    ctx.gen = spec
    yield ctx
    ctx.shutdown()


def test_the_source_records_frequency_and_amplitude_and_publishes_its_state(app, gen):
    st = gen.series(("live", gen.gen.id))
    assert [c.name for c in st.channels] == ["CH1 freq", "CH1 amp", "CH2 freq", "CH2 amp", "Counter"] and st.n >= 3
    state = gen.manager.instrument_state(gen.gen.id)
    assert state["count"] == 2 and state["channels"][1]["wave"] == "SINe"


def test_set_funcgen_changes_the_instrument_and_marks_the_change(app, gen):
    sid = gen.gen.id
    got = gen.manager.set_funcgen(sid, 1, {"wave": "square", "frequency": 5000, "amplitude": 3, "output": True})
    assert got["frequency"] == 5000.0 and got["output"] is True
    pump(app, 0.3)
    assert gen.manager.instrument_state(sid)["channels"][1]["wave"] == "SQUare"
    assert gen.series(("live", sid)).latest()[1][0] == 5000.0
    labels = [e.label for e in gen.live.events.all()]
    assert any(label.startswith("CH1 on: 5 kHz square") for label in labels), labels
    gen.manager.set_funcgen(sid, 1, {"output": False})
    assert [e.label for e in gen.live.events.all()][-1] == "CH1 off"
    n = len(gen.live.events.all())
    gen.manager.set_funcgen(sid, 2, {"frequency": 10}, mark=False)
    assert len(gen.live.events.all()) == n


def test_set_funcgen_reports_problems_the_way_the_other_instruments_do(app, gen):
    sid = gen.gen.id
    with pytest.raises(VoltageControlError, match="Nothing to set"):
        gen.manager.set_funcgen(sid, 1, {})
    with pytest.raises(VoltageControlError, match="range of frequency"):
        gen.manager.set_funcgen(sid, 1, {"frequency": 1e10})
    with pytest.raises(VoltageControlError, match="not a function generator"):
        gen.manager.set_funcgen("nope", 1, {"output": True})
    gen.manager.disconnect(sid)
    with pytest.raises(VoltageControlError, match="not connected"):
        gen.manager.set_funcgen(sid, 1, {"output": True})


def test_system_settings_and_reset_through_the_manager(app, gen):
    sid = gen.gen.id
    assert gen.manager.set_funcgen_system(sid, {"counter": True}) == {"counter": True}
    gen.manager.set_funcgen(sid, 2, {"output": True}, mark=False)
    gen.manager.reset_funcgen(sid)
    assert gen.manager.instrument_state(sid)["channels"][2]["output"] is False
    assert gen.live.events.all()[-1].label == "Generator reset"
