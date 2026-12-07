"""ampersift.power.battery_models / battery_runtime: how long a model of the Battery Simulation tab lasts under a load that is a number, an analysis of
states or a duty cycle - against the built-in HCB CP502440 (1200 mAh, 3.0 V nominal, 2.0 V cut-off; curves at 23 degC and 1, 10 and 300 mA)."""

import pytest

pytest.importorskip("PyQt6")


def test_the_models_of_the_battery_tab_are_listed_with_their_figures_and_your_own_among_them(power_rig):
    ap, ctx, sleep = power_rig
    models = ap.power.battery_models()
    hcb = next(m for m in models if m["id"] == "hcb-cp502440")
    assert hcb["name"] == "HCB CP502440" and hcb["capacity_mah"] == 1200.0 and hcb["v_nominal"] == 3.0 and hcb["cutoff_v"] == 2.0 and hcb["builtin"] and hcb["usable"]
    assert hcb["temps"] == [23.0] and hcb["currents_ma"] == [1.0, 10.0, 300.0] and hcb["problems"] == []
    from pathlib import Path
    from app.battery.library import Library
    lib = Library(user_path=Path(ctx.settings.path).parent / "batteries")
    copy = lib.save(lib.get("hcb-cp502440").copy("my-cell", "My cell"))
    mine = next(m for m in ap.power.battery_models() if m["id"] == copy.id)
    assert mine["name"] == "My cell" and not mine["builtin"] and mine["capacity_mah"] == 1200.0


def test_a_current_gives_a_runtime_with_a_range_and_the_reasons_it_is_uncertain(power_rig):
    ap, ctx, sleep = power_rig
    r = ap.power.battery_runtime(1e-3, "hcb-cp502440")
    assert r["model"] == "HCB CP502440" and r["model_id"] == "hcb-cp502440" and r["capacity_mah"] == 1200.0 and r["basis"] == "constant current"
    assert 45 < r["days"] < 55 and r["hours"] == pytest.approx(r["days"] * 24) and r["years"] == pytest.approx(r["days"] / 365.25) and r["seconds"] == pytest.approx(r["days"] * 86400)
    assert r["low_days"] < r["days"] < r["high_days"] and 0.05 < r["sigma"] < 0.1 and r["confidence"] == "medium" and "discharge curves are read from graphs" in r["reasons"]
    assert r["mean"] == pytest.approx(1e-3) and r["peak"] == pytest.approx(1e-3) and r["temp"] == 23.0 and r["soc"] == 1.0
    assert ap.power.battery_runtime(1e-3, "hcb cp502440")["days"] == r["days"] and ap.power.battery_runtime(1e-3, "HCB CP502440")["model_id"] == "hcb-cp502440"
    simple = ap.power.battery_life(1e-3, 1200.0)["days"]
    assert r["days"] == pytest.approx(simple, rel=0.1)                                              # (the curve says a little less than capacity over current)
    heavy = ap.power.battery_runtime(0.05, "hcb-cp502440")
    assert heavy["days"] < 1.0 < r["days"] and heavy["days"] < ap.power.battery_life(0.05, 1200.0)["days"] * 1.1


def test_the_temperature_the_state_of_charge_the_cut_off_and_the_peak_change_the_runtime(power_rig):
    ap, ctx, sleep = power_rig
    base = ap.power.battery_runtime(1e-3, "hcb-cp502440")
    temps = ap.power.battery_runtime(1e-3, "hcb-cp502440", temp=[-10, 23, 45])
    assert [t["temp"] for t in temps] == [-10.0, 23.0, 45.0] and temps[1]["days"] == base["days"] and temps[0]["days"] < temps[1]["days"]
    half = ap.power.battery_runtime(1e-3, "hcb-cp502440", soc=0.5)
    assert half["days"] == pytest.approx(base["days"] / 2, rel=0.1) and half["soc"] == 0.5
    assert ap.power.battery_runtime(1e-3, "hcb-cp502440", soc=0.0)["days"] == pytest.approx(0.0, abs=1e-9)
    high_cut = ap.power.battery_runtime(1e-3, "hcb-cp502440", dut_min_v=2.8)
    assert high_cut["days"] < base["days"] * 0.9
    spiky = ap.power.battery_runtime(1e-3, "hcb-cp502440", peak=1.5)
    assert spiky["days"] <= base["days"] and spiky["peak"] == pytest.approx(1.5)
    power = ap.power.battery_runtime(1e-3, "hcb-cp502440", mode="power")
    assert power["basis"] == "constant power" and 40 < power["days"] < 52                              # (1 mA at 3.0 V nominal is 3 mW)
    assert ap.power.battery_runtime(1e-3, "hcb-cp502440", mode="power", power=0.003)["days"] == pytest.approx(power["days"], rel=0.02)
    assert ap.power.battery_runtime(1e-3, "hcb-cp502440", mode="power", power=0.0037)["days"] < power["days"] * 0.9
    endless = ap.power.battery_runtime(1e-9, "hcb-cp502440")
    assert endless["days"] is None and endless["seconds"] is None and endless["low_days"] is None and "too small" in endless["reasons"][0]


def test_an_analysis_of_states_or_a_duty_cycle_is_a_load_too(power_rig):
    ap, ctx, sleep = power_rig
    ppk = ap.add_device("ppk2", simulated=True, connect=True)
    sleep(7.0)
    st = ap.power.states(ppk, seconds=6, periods=False)
    from_states = ap.power.battery_runtime(st, "hcb-cp502440")
    assert from_states["mean"] == pytest.approx(st["mean"]) and from_states["peak"] == pytest.approx(max(s["max"] for s in st["states"])) and from_states["peak"] > 10e-3
    assert 0.5 * ap.power.battery_life(st, 1200.0)["days"] < from_states["days"] < 1.2 * ap.power.battery_life(st, 1200.0)["days"]
    assert "observed for only 6 s" in " ".join(from_states["reasons"])                              # (six seconds of a duty cycle say little: the estimate says so)
    cy = ap.power.cycle(ppk, seconds=6)
    from_cycle = ap.power.battery_runtime(cy, "hcb-cp502440")
    assert from_cycle["mean"] == pytest.approx(cy["average_current"]) and from_cycle["peak"] == pytest.approx(cy["peak"]["max"])
    assert from_cycle["sigma"] >= 0.05 and from_cycle["days"] == pytest.approx(from_states["days"], rel=0.4)


def test_battery_runtime_refuses_what_makes_no_sense_and_names_the_models(power_rig):
    ap, ctx, sleep = power_rig
    with pytest.raises(ap.ScriptError, match=r"there is no battery model 'nothing'; the models are 'hcb-cp502440' \(HCB CP502440\)"):
        ap.power.battery_runtime(1e-3, "nothing")
    for args, kw, msg in (((1e-3, "hcb-cp502440"), {"mode": "voltage"}, 'mode is "current" or "power"'), ((1e-3, "hcb-cp502440"), {"soc": 1.5}, "soc is between 0 and 1"),
                          ((0.0, "hcb-cp502440"), {}, "must be above 0"), (("lots", "hcb-cp502440"), {}, "load is a current in amperes"),
                          (({"mean": 1.0}, "hcb-cp502440"), {}, "what states or cycle returned")):
        with pytest.raises(ap.ScriptError, match=msg):
            ap.power.battery_runtime(*args, **kw)
