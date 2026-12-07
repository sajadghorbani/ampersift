"""What a Sweep can be connected to: the list of sweepable things (supply voltage and current limit, Otii Arc voltage, every attenuator
channel and all channels, chamber temperature), how each is set, read back and switched off, and the Sweep card driving them.
Simulated devices only - nothing here touches hardware."""
import json
import time

import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.core.errors import VoltageControlError  # noqa: E402
from app.core.events import KIND_EXTERNAL  # noqa: E402
from app.devices.specs import KIND_ATT, KIND_CHAMBER, KIND_OTII, KIND_PSU, SimParams, SourceSpec  # noqa: E402
from app.devices.sweep import Program, Segment, parse_text  # noqa: E402
from app.devices.sweep_targets import find_target, list_targets  # noqa: E402
from app.ui.workspace import PANEL_TYPES, create_panel  # noqa: E402

Yes = QtWidgets.QMessageBox.StandardButton.Yes


@pytest.fixture(scope="module")
def app():
    return get_app()


@pytest.fixture(scope="module")
def bench(app, tmp_path_factory):
    """A context with a simulated OWON supply, Korad supply, Otii Arc, RC4DAT-6G-60, RC8DAT-8G-95 and chamber, all connected."""
    ctx = make_ctx(tmp_path_factory.mktemp("sweep"), n_ppk=0, n_uart=0, connect=False)
    ids = {}
    arc = SourceSpec.new(KIND_OTII, "Arc", simulated=True, power_on_start=False)
    arc.sim = SimParams(seed=5, sleep_ua=40.0, active_ma=4.0, period_s=0.5, phase_s=0.1).to_dict()
    cham = SourceSpec.new(KIND_CHAMBER, "Chamber", simulated=True)
    cham.sim = {"time_scale": 600.0}
    for key, spec in (("psu", SourceSpec.new(KIND_PSU, "Supply", simulated=True)),
                      ("korad", SourceSpec.new(KIND_PSU, "Korad", simulated=True, model="kd3005p", baudrate=9600)),
                      ("arc", arc),
                      ("a4", SourceSpec.new(KIND_ATT, "Att4", simulated=True, model="rc4dat-6g-60")),
                      ("a8", SourceSpec.new(KIND_ATT, "Att8", simulated=True, model="rc8dat-8g-95")),
                      ("cham", cham)):
        ids[key] = ctx.manager.add(spec).id
    ctx.ids = ids
    ctx.sources_changed.emit()
    ctx.manager.connect_all()
    end = time.time() + 12
    while time.time() < end and not all(ctx.manager.snapshot()[i].state.value == "running" for i in ids.values()):
        app.processEvents()
        time.sleep(0.05)
    while time.time() < end and not (ctx.manager.instrument_state(ids["a4"]).get("att") and ctx.manager.instrument_state(ids["cham"]).get("actual")):
        app.processEvents()
        time.sleep(0.05)
    yield ctx
    ctx.shutdown()


def wait(app, cond, panel=None, seconds=10.0):
    end = time.time() + seconds
    while time.time() < end:
        if panel is not None:
            panel.refresh()
        app.processEvents()
        if cond():
            return True
        time.sleep(0.03)
    return False


def wait_state(app, p, states, seconds=20):
    return wait(app, lambda: p.runner is not None and p.runner.state in states, p, seconds)


def tick(p, n=6):
    for _ in range(n):
        p.refresh()


def key(bench, who, param):
    return f"{bench.ids[who]}|{param}"


@pytest.fixture
def panel(app, bench, monkeypatch):
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", staticmethod(lambda *a, **k: Yes))
    made = []

    def make(target=None, **cfg):
        p = create_panel(bench, "sweep", config=dict(cfg, target=target, pinned=True) if target else cfg or None)
        p.resize(560, 700)
        p.show()
        pump(app, 0.3, [p])
        made.append(p)
        return p
    yield make
    for p in made:
        p.cleanup()
        p.deleteLater()


# ---------------------------------------------------------------------------------------------------- the list
def test_everything_sweepable_is_listed_with_its_own_range_and_unit(bench):
    ts = {t.key: t for t in list_targets(bench.manager)}
    ids = bench.ids
    assert [t.key for t in list_targets(bench.manager)] == (
        [key(bench, "psu", "voltage"), key(bench, "psu", "current"), key(bench, "korad", "voltage"), key(bench, "korad", "current"),
         key(bench, "arc", "voltage")]
        + [key(bench, "a4", f"att:{c}") for c in range(1, 5)] + [key(bench, "a4", "att:all")]
        + [key(bench, "a8", f"att:{c}") for c in range(1, 9)] + [key(bench, "a8", "att:all")] + [key(bench, "cham", "temperature")])
    v, i, kv, ki = (ts[key(bench, w, p)].profile for w, p in (("psu", "voltage"), ("psu", "current"), ("korad", "voltage"), ("korad", "current")))
    assert (v.unit, v.lo, v.hi, v.off_label) == ("V", 0, 60000, "Switch the output off") and (kv.hi, ki.hi, i.hi) == (30000, 5000, 5000)
    assert i.unit == "A" and i.decimals == 3 and i.noun == "current limit"
    arc = ts[key(bench, "arc", "voltage")].profile
    assert arc.device == "Otii Arc" and arc.lo == 500 and arc.hi == 5000
    a4, a8 = ts[key(bench, "a4", "att:2")].profile, ts[key(bench, "a8", "att:8")].profile
    assert (a4.unit, a4.hi, a4.quantum, a4.device, a4.off_label) == ("dB", 63000, 250, "RC4DAT-6G-60", "") and a8.hi == 95000
    assert ts[key(bench, "a4", "att:3")].channel == 3 and ts[key(bench, "a4", "att:all")].channel is None
    c = ts[key(bench, "cham", "temperature")]
    assert (c.profile.unit, c.profile.lo, c.profile.hi, c.profile.settle, c.profile.ramp) == ("°C", -40000, 180000, True, "coarse")
    assert [t.group for t in (ts[key(bench, "psu", "voltage")], ts[key(bench, "a4", "att:1")], c)] == ["Power", "RF attenuator", "Climate chamber"]
    assert ts[key(bench, "a4", "att:2")].title == "Att4 · CH2 attenuation" and ts[key(bench, "a4", "att:all")].label == "All channels attenuation"
    assert ts[key(bench, "psu", "voltage")].short == "Supply" and ts[key(bench, "psu", "current")].short == "Supply Current limit"
    assert ids["psu"] != ids["korad"]


def test_a_target_is_found_by_key_and_a_bare_source_id_means_its_first_target(bench):
    assert find_target(bench.manager, key(bench, "a8", "att:7")).channel == 7
    assert find_target(bench.manager, bench.ids["psu"]).param == "voltage"             # (a layout of the days of Voltage Control)
    assert find_target(bench.manager, bench.ids["a4"]).param == "att:1"
    assert find_target(bench.manager, bench.ids["cham"]).param == "temperature"
    assert find_target(bench.manager, key(bench, "a4", "att:9")) is None and find_target(bench.manager, key(bench, "psu", "temperature")) is None
    assert find_target(bench.manager, "nope|voltage") is None and find_target(bench.manager, None) is None and find_target(bench.manager, "") is None


# -------------------------------------------------------------------------------------------------- doing things
def labels(bench, sid):
    return [e.label for e in bench.live.events.all((KIND_EXTERNAL,)) if e.source_id == sid]


def test_a_supply_voltage_and_current_limit_are_set_read_and_switched_off(app, bench):
    mgr, sid = bench.manager, bench.ids["psu"]
    tv, tc = find_target(mgr, key(bench, "psu", "voltage")), find_target(mgr, key(bench, "psu", "current"))
    tv.apply(mgr, 3300)
    tc.apply(mgr, 750)
    assert wait(app, lambda: mgr.instrument_state(sid).get("vset") == 3.3 and mgr.instrument_state(sid).get("iset") == 0.75)
    assert tv.read(bench) == (3300, False) and tc.read(bench) == (750, False)                      # (the output is off)
    assert "3.30 V" in labels(bench, sid) and "Limit 0.750 A" in labels(bench, sid)
    n = len(labels(bench, sid))
    tc.apply(mgr, 500, mark=False)
    assert len(labels(bench, sid)) == n and mgr.instrument_state(sid)["iset"] == 0.5                  # a ramp's steps are not all marked
    with pytest.raises(VoltageControlError):
        tc.apply(mgr, 6000)                                                                          # beyond the model's 5 A
    mgr.instrument_command(sid, "set_output", True)
    assert wait(app, lambda: tv.read(bench)[1] is True)
    tv.finish(mgr, Program([Segment(3300, 5)]), "off")
    assert wait(app, lambda: mgr.instrument_state(sid)["output"] is False)
    tv.finish(mgr, Program([Segment(1200, 5), Segment(3300, 5)]), "initial")
    assert wait(app, lambda: mgr.instrument_state(sid)["vset"] == 1.2)
    with pytest.raises(VoltageControlError):
        mgr.set_current_limit(bench.ids["a4"], 1.0)                                                  # only a supply has one


def test_the_otii_arc_voltage_is_a_target_too(app, bench):
    mgr = bench.manager
    t = find_target(mgr, key(bench, "arc", "voltage"))
    t.apply(mgr, 3300)
    assert wait(app, lambda: t.read(bench)[0] == 3300)
    with pytest.raises(VoltageControlError):
        t.apply(mgr, 100)                                                                            # below the Arc's 0.5 V


def test_an_attenuator_channel_and_all_channels_are_set_and_read_back(app, bench):
    mgr, sid = bench.manager, bench.ids["a4"]
    ch2, ch3, every = (find_target(mgr, key(bench, "a4", p)) for p in ("att:2", "att:3", "att:all"))
    every.apply(mgr, 20000)
    assert wait(app, lambda: mgr.instrument_state(sid)["att"] == [20.0] * 4)
    assert every.read(bench) == (20000, None) and ch2.read(bench) == (20000, None) and ch2.actual(mgr) == 20000.0
    ch2.apply(mgr, 12300)                                                                            # snapped to the 0.25 dB step
    assert wait(app, lambda: mgr.instrument_state(sid)["att"][1] == 12.25)
    assert ch2.read(bench) == (12250, None) and ch3.read(bench) == (20000, None) and every.read(bench) == (None, None)     # (mixed: no single value)
    assert "CH2 12.25 dB" in labels(bench, sid) and "all 20 dB" in labels(bench, sid)
    n = len(labels(bench, sid))
    ch3.apply(mgr, 5000, mark=False)
    assert len(labels(bench, sid)) == n
    ch2.finish(mgr, Program([Segment(7000, 5)]), "keep")
    ch2.finish(mgr, Program([Segment(7000, 5)]), "initial")
    assert wait(app, lambda: mgr.instrument_state(sid)["att"][1] == 7.0)
    with pytest.raises(VoltageControlError):
        ch2.apply(mgr, 64000)                                                                        # beyond this model's 63 dB
    assert ch2.has_actual() and every.has_actual() is False


def test_a_chamber_setpoint_is_swept_and_the_chamber_is_only_stopped_by_the_end_action(app, bench):
    mgr, sid = bench.manager, bench.ids["cham"]
    t = find_target(mgr, key(bench, "cham", "temperature"))
    t.apply(mgr, 31500)
    assert wait(app, lambda: mgr.instrument_state(sid)["setpoint"] == 31.5)
    assert t.read(bench) == (31500, None) and t.actual(mgr) is not None and t.has_actual()
    assert mgr.instrument_state(sid)["running"] is False                                             # (setting the setpoint never starts it)
    mgr.set_chamber(sid, run=True)
    assert wait(app, lambda: mgr.instrument_state(sid)["running"] is True)
    t.finish(mgr, Program([Segment(31500, 5)]), "off")
    assert wait(app, lambda: mgr.instrument_state(sid)["running"] is False)
    with pytest.raises(VoltageControlError):
        t.apply(mgr, 200000)


def test_the_question_before_a_run_says_what_will_happen_on_each_device(bench):
    mgr = bench.manager
    prog = parse_text("1V 10s, 3V 1min")
    text = find_target(mgr, key(bench, "psu", "voltage")).confirm_text(mgr, prog)
    assert "Supply" in text and "up to 3.00 V" in text and "OFF" in text and "1 min 10 s" in text
    text = find_target(mgr, key(bench, "psu", "current")).confirm_text(mgr, parse_text("0.5A 10s", find_target(mgr, key(bench, "psu", "current")).profile))
    assert "current limit will go up to 0.500 A" in text
    att = find_target(mgr, key(bench, "a8", "att:3"))
    assert "channel 3" in att.confirm_text(mgr, parse_text("0 dB 10s, 30 dB 10s", att.profile)) and "30.00 dB" in att.confirm_text(mgr, parse_text("0 dB 10s, 30 dB 10s", att.profile))
    assert "every channel" in find_target(mgr, key(bench, "a8", "att:all")).confirm_text(mgr, parse_text("0 dB 10s", att.profile))
    ch = find_target(mgr, key(bench, "cham", "temperature"))
    assert "not started or stopped by the program" in ch.confirm_text(mgr, parse_text("85C 1h", ch.profile))


# ------------------------------------------------------------------------------------------------------ the card
def test_the_card_lists_every_target_in_its_device_menu(app, bench, panel):
    p = panel()
    assert p.combo.count() == len(list_targets(bench.manager)) and p.target_key == key(bench, "psu", "voltage")
    assert p.title == "Supply - Sweep"
    card_menu = QtWidgets.QMenu()
    p.fill_card_menu(card_menu)
    assert [a.text() for a in card_menu.actions()] == ["Device"]
    acts = [a for a in card_menu.actions()[0].menu().actions() if a.isCheckable()]
    assert len(acts) == p.combo.count()                                                  # one entry for everything that can be swept
    assert [a.text() for a in acts[:5]] == ["Supply · Voltage", "Supply · Current limit", "Korad · Voltage", "Korad · Current limit", "Arc"]
    assert [a.text() for a in acts[5:9]] == [f"Att4 · CH{c} attenuation" for c in range(1, 5)] and acts[-1].text() == "Chamber"
    assert [a.text() for a in acts if a.isChecked()] == ["Supply · Voltage"]
    assert sum(1 for a in card_menu.actions()[0].menu().actions() if a.isSeparator()) == 5      # (between the devices)
    next(a for a in acts if a.text() == "Att4 · CH4 attenuation").trigger()
    assert p.target_key == key(bench, "a4", "att:4") and p.title == "Att4 CH4 attenuation - Sweep"


def test_each_quantity_keeps_its_own_program_and_unit(app, bench, panel):
    p = panel()
    p.load_text("5V 7s, ramp 1V 20s")
    assert p._profile.key == "voltage"
    p.set_target(key(bench, "a4", "att:2"))
    assert p._profile.key == "attenuation" and p._profile.unit == "dB"
    assert p.text.text() == "0 dB 10 s, 20 dB 10 s"                                   # the quantity's own starting program
    assert p.table.cellWidget(1, 1).suffix() == " dB" and p.table.cellWidget(1, 1).decimals() == 2
    assert p.table.cellWidget(1, 1).maximum() == 63.0 and p.item.lo_mv == 0 and p.item.hi_mv == 63000
    p.load_text("10 dB 5s, ramp 40.5 dB 30s")
    assert [s.value for s in p.program.segments] == [10000, 40500] and p.status.text().startswith("✔")
    p.load_text("70 dB 5s")
    assert "outside the RC4DAT-6G-60 range (0-63 dB)" in p.status.text() and not p.b_run.isEnabled()
    p.load_text("10 dB 5s, ramp 40.5 dB 30s")
    p.set_target(key(bench, "psu", "current"))
    assert p._profile.unit == "A" and p.text.text() == "0.5 A 10 s, 0.25 A 10 s" and p.table.cellWidget(0, 1).decimals() == 3
    p.set_target(key(bench, "psu", "voltage"))
    assert p.text.text() == "5 V 7 s, ramp 1 V 20 s"                                   # the voltage program is back
    p.set_target(key(bench, "a8", "att:1"))
    assert p.text.text() == "10 dB 5 s, ramp 40.5 dB 30 s" and p.item.hi_mv == 95000   # ... and so is the attenuation program (range of this model)
    assert p.plot.getAxis("left").labelText == "dB"


def test_the_end_action_off_is_only_offered_where_the_device_can_switch_off(app, bench, panel):
    p = panel(key(bench, "a4", "att:1"))
    assert not p.end.model().item(2).isEnabled() and p.end.itemText(1) == "Return to the first attenuation"
    p.load_text("10 dB 5s, then off")
    assert "cannot be switched off" in p.status.text() and not p.b_run.isEnabled()
    p.set_target(key(bench, "psu", "voltage"))
    assert p.end.model().item(2).isEnabled() and p.end.itemText(2) == "Switch the output off"
    p.set_target(key(bench, "cham", "temperature"))
    assert p.end.itemText(2) == "Stop the chamber" and p.end.itemText(0) == "Keep the last temperature"
    assert p.opt.isRowVisible(p.settle_row)
    p.set_target(key(bench, "psu", "voltage"))
    assert not p.opt.isRowVisible(p.settle_row)


def test_running_a_sweep_on_an_attenuator_channel_steps_it_and_marks_each_step(app, bench, panel):
    p = panel(key(bench, "a4", "att:3"))
    p.time_scale = 20.0
    p.set_program(parse_text("10 dB 4s, 22.3 dB 4s, ramp 30 dB 4s, then return", p._profile))
    p.run()
    assert p.runner is not None and p.runner.active and not p.table.isEnabled() and not p.combo.isEnabled()
    assert wait_state(app, p, ("finished", "error"))
    tick(p)
    sid = bench.ids["a4"]
    assert p.runner.state == "finished", p.runner.error
    assert wait(app, lambda: bench.manager.instrument_state(sid)["att"][2] == 10.0, p)               # "return to the first value" at the end
    ev = labels(bench, sid)
    assert "CH3 10 dB" in ev and "CH3 22.25 dB" in ev                                                # (22.3 snapped to the 0.25 dB step)
    assert p.run_lbl.text().startswith("Finished") and "first attenuation" in p.run_lbl.text() and p.combo.isEnabled()


def test_running_a_current_limit_sweep_on_a_supply(app, bench, panel):
    p = panel(key(bench, "korad", "current"))
    p.time_scale = 20.0
    p.set_program(parse_text("0.1A 2s, 0.3A 2s", p._profile))
    p.run()
    assert wait_state(app, p, ("finished", "error"))
    tick(p)
    assert p.runner.state == "finished", p.runner.error
    sid = bench.ids["korad"]
    assert bench.manager.instrument_state(sid)["iset"] == 0.3 and "Limit 0.100 A" in labels(bench, sid) and "Limit 0.300 A" in labels(bench, sid)
    assert p.output_lbl.text().startswith("0.300 A")


def test_a_chamber_sweep_waits_for_the_temperature_and_shows_what_the_chamber_really_has(app, bench, panel):
    mgr, sid = bench.manager, bench.ids["cham"]
    mgr.set_chamber(sid, setpoint_c=25.0, run=True)
    p = panel(key(bench, "cham", "temperature"))
    p.time_scale = 100.0
    p.set_program(parse_text("40C 60s, 30C 60s, settle 1.5C", p._profile))
    assert p.program.settle_tol == 1500 and p.settle_tol.value() == 1.5 and p.settle_row.isVisibleTo(p.config_dialog)
    p.run()
    assert wait_state(app, p, ("finished", "error"), 40)
    tick(p)
    assert p.runner.state == "finished", p.runner.error
    assert len(p._actual_xy[0]) > 2 and max(p._actual_xy[1]) >= 38.0                                  # the dashed line follows the real temperature
    assert abs(mgr.instrument_state(sid)["actual"] - 30.0) < 2.0 and p.output_lbl.text().startswith("30.0 °C")
    assert mgr.instrument_state(sid)["running"] is True                                               # a sweep never stops the chamber by itself
    p.set_program(parse_text("40C 60s, then stop", p._profile))
    p.run()
    assert wait_state(app, p, ("finished", "error"), 40)
    assert wait(app, lambda: mgr.instrument_state(sid)["running"] is False, p)


def test_a_chamber_that_never_gets_there_ends_the_sweep_with_the_reason(app, bench, panel):
    mgr, sid = bench.manager, bench.ids["cham"]
    mgr.set_chamber(sid, run=False)
    assert wait(app, lambda: mgr.instrument_state(sid)["running"] is False)
    p = panel(key(bench, "cham", "temperature"))
    p.time_scale = 200.0
    prog = parse_text("150C 10s, settle 1C, settle timeout 30s", p._profile)
    assert prog.settle_timeout_s == 30.0
    p.set_program(prog)
    p.run()
    assert wait_state(app, p, ("error",), 30)
    tick(p)
    assert "did not come within 1 °C of 150 °C" in p.run_lbl.text() and p.table.isEnabled()


def test_the_card_follows_the_device_it_is_not_pinned_to_and_keeps_a_pinned_one(app, bench, panel):
    free = panel()
    free.pinned = False
    free._focus(bench.ids["a8"])
    assert free.target_key == key(bench, "a8", "att:1") and free.source_id == bench.ids["a8"]
    free._focus(bench.ids["a8"])                                                                      # already on it: nothing changes
    free.set_target(key(bench, "a8", "att:5"))
    free._focus(bench.ids["a8"])
    assert free.target_key == key(bench, "a8", "att:5")
    free.pinned = True
    free._focus(bench.ids["psu"])
    assert free.target_key == key(bench, "a8", "att:5")


def test_the_config_round_trip_keeps_the_target_and_the_program_of_every_quantity(app, bench, panel):
    p = panel(key(bench, "a8", "att:6"))
    p.load_text("12 dB 5s, 30 dB 5s, repeat 2")
    p.set_target(key(bench, "psu", "voltage"))
    p.load_text("4V 9s")
    p.set_target(key(bench, "a8", "att:6"))
    cfg = json.loads(json.dumps(p.to_config()))
    assert cfg["target"] == key(bench, "a8", "att:6") and cfg["quantity"] == "attenuation" and "voltage" in cfg["programs"]
    q = create_panel(bench, "sweep", config=cfg)
    assert q.target_key == p.target_key and q.program.to_dict() == p.program.to_dict() and q.pinned
    q.set_target(key(bench, "psu", "voltage"))
    assert q.text.text() == "4 V 9 s"
    q.cleanup()


def test_a_layout_of_the_days_of_voltage_control_still_opens(app, bench):
    assert "voltage" not in PANEL_TYPES
    cfg = {"source": bench.ids["psu"], "pinned": True, "scale": "equal", "mark": False, "title": "Supply - Voltage",
           "program": {"segments": [{"mv": 3300, "duration_s": 10.0, "ramp": False, "label": "a"},
                                    {"mv": 1800, "duration_s": 20.0, "ramp": True, "label": ""}], "repeat": 2, "end_action": "off"}}
    p = create_panel(bench, "voltage", config=cfg)                                                    # (the old panel type name)
    assert p.panel_type == "sweep" and p.target_key == key(bench, "psu", "voltage") and p.scale_mode == "equal" and not p.mark.isChecked()
    assert p.title == "Supply - Sweep"                                                                 # (the stored title of the old card is replaced)
    assert p.text.text() == "3.3 V 10 s, ramp 1.8 V 20 s, repeat 2, then off" and p.program.segments[0].label == "a"
    bench_programs = bench.settings.data.setdefault("voltage_programs", {})
    bench_programs["old"] = {"segments": [{"mv": 2000, "duration_s": 60.0}], "repeat": 1, "end_action": "keep"}
    menu = QtWidgets.QMenu()
    p._fill_programs_menu(menu)
    mine = next(a for a in menu.actions() if a.text() == "My programs").menu()
    next(a for a in mine.actions() if a.text() == "old").trigger()
    assert p.text.text() == "2 V 1 min"
    bench_programs.pop("old")
    p.cleanup()


def test_the_readout_follows_the_device_and_a_channel_that_differs_reads_mixed(app, bench, panel):
    p = panel(key(bench, "a8", "att:1"))
    bench.manager.set_attenuation(bench.ids["a8"], 1, 33.0)
    assert wait(app, lambda: p.output_lbl.text().startswith("33.00 dB"), p, 10)
    assert p.actual_lbl.text() == "actual 33.00 dB"
    q = panel(key(bench, "a8", "att:all"))
    bench.manager.set_attenuation(bench.ids["a8"], None, 10.0)
    assert wait(app, lambda: q.output_lbl.text().startswith("10.00 dB"), q, 10)
    bench.manager.set_attenuation(bench.ids["a8"], 2, 20.0)
    assert wait(app, lambda: q.output_lbl.text() == "mixed", q, 10)


def test_a_card_for_a_device_that_is_not_connected_says_so_and_runs_nothing(app, bench, panel, monkeypatch):
    p = panel(key(bench, "a8", "att:2"))
    bench.manager.disconnect(bench.ids["a8"])
    assert wait(app, lambda: not p._connected(), p)
    shown = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "information", staticmethod(lambda *a, **k: shown.append(a[2])))
    p.set_program(parse_text("10 dB 5s, 20 dB 5s", p._profile))
    p.run()
    assert p.runner is None and shown and "Connect Att8 first" in shown[0]
    bench.manager.connect(bench.ids["a8"])
    assert wait(app, lambda: p._connected(), p, 12)
