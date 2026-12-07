"""Energy per event (app/analysis/event_energy.py and ampersift.power.event_energy): the charge and energy around each occurrence of an event, with a
baseline taken away, and the summary of many - on synthetic currents with known bursts, then on the simulated PPK2 and UART."""
import math
import time

import numpy as np
import pytest

from app.analysis import event_energy as EE
from test_analysis import RATE, build_stream

PRE_SLEEP = 3.0                                          # uA
BURST = 5000.0                                           # uA


def bursts(n=4, period_ms=500, width_ms=10, noise=0.0, seed=1, first_ms=100):
    """A sleep current with a burst of ``width_ms`` every ``period_ms``; returns the samples and the start of each burst in ns."""
    total = int((first_ms + period_ms * n) * RATE / 1000)
    x = np.full(total, PRE_SLEEP, dtype=np.float64)
    starts = []
    for k in range(n):
        s = int((first_ms + k * period_ms) * RATE / 1000)
        x[s:s + int(width_ms * RATE / 1000)] = BURST
        starts.append(int(s * 1e9 / RATE))
    if noise:
        x *= 1 + np.random.default_rng(seed).normal(0, noise, total)
    return x.astype(np.float32), starts


def events_at(starts, label="TX", shift_ms=0.0):
    return [(t + int(shift_ms * 1e6), label, "uart-1") for t in starts]


# ===================================================================================================== the analysis
def test_each_event_gets_the_charge_of_its_window_and_the_summary_is_that_of_all():
    x, starts = bursts()
    s = build_stream(x)
    costs = EE.event_costs(s, events_at(starts), pre_s=0.001, post_s=0.02, voltage_mv=3300.0)
    assert len(costs) == 4 and [c.label for c in costs] == ["TX"] * 4 and all(c.source_id == "uart-1" for c in costs)
    window = 0.021                                                                            # 1 ms before + 20 ms after
    expect = (BURST * 0.010 + PRE_SLEEP * 0.011)                                              # uC: 10 ms of burst, 11 ms of sleep
    for c in costs:
        assert c.duration_s == pytest.approx(window, rel=0.01) and c.charge_uc == pytest.approx(expect, rel=0.01) and c.max_ua == pytest.approx(BURST)
        assert c.mean_ua == pytest.approx(expect / window, rel=0.01) and c.energy_uj == pytest.approx(c.charge_uc * 3.3) and c.net_charge_uc == c.charge_uc
        assert c.t1_ns - c.t0_ns == pytest.approx(21_000_000, abs=100_000)
    d = costs[0].to_dict()
    assert d["charge"] == pytest.approx(costs[0].charge_uc * 1e-6) and d["energy"] == pytest.approx(costs[0].energy_uj * 1e-6) and d["peak"] == pytest.approx(BURST * 1e-6)
    assert d["start"] < d["t"] < d["end"] and d["source"] == "uart-1" and d["net_energy"] == d["energy"]
    sm = EE.summarize(costs)
    assert sm["n"] == 4 and sm["charge"]["mean"] == pytest.approx(expect * 1e-6, rel=0.01) and sm["charge"]["total"] == pytest.approx(4 * expect * 1e-6, rel=0.01)
    assert sm["charge"]["std"] < 1e-9 and sm["charge"]["min"] <= sm["charge"]["max"] and sm["energy"]["total"] == pytest.approx(sm["charge"]["total"] * 3.3, rel=1e-9)
    assert sm["duration"]["mean"] == pytest.approx(window, rel=0.01)


def test_the_baseline_is_taken_away_for_the_net_figures_and_found_from_the_sleep_floor():
    x, starts = bursts(noise=0.01)
    s = build_stream(x)
    gross = EE.event_costs(s, events_at(starts), pre_s=0.0, post_s=0.02, voltage_mv=3000.0)[0]
    net = EE.event_costs(s, events_at(starts), pre_s=0.0, post_s=0.02, voltage_mv=3000.0, baseline=PRE_SLEEP)[0]
    assert net.charge_uc == pytest.approx(gross.charge_uc) and net.net_charge_uc == pytest.approx(gross.charge_uc - PRE_SLEEP * 0.020, rel=1e-3)
    assert net.net_energy_uj == pytest.approx(net.net_charge_uc * 3.0) and net.net_charge_uc < net.charge_uc
    t0, t1 = s.time_range()
    floor = EE.baseline_ua(s, t0, t1)
    assert floor == pytest.approx(PRE_SLEEP, rel=0.05)
    flat = build_stream(np.full(100_000, 5.0, dtype=np.float32))
    assert EE.baseline_ua(flat, *flat.time_range()) is None and EE.baseline_ua(flat, 10**12, 2 * 10**12) is None


def test_windows_can_run_to_the_next_event_and_events_outside_the_data_or_in_any_order_are_handled():
    x, starts = bursts(n=3)
    s = build_stream(x)
    to_next = EE.event_costs(s, events_at(starts), pre_s=0.0, until_next=True)
    assert len(to_next) == 3 and to_next[0].duration_s == pytest.approx(0.5, rel=0.01) and to_next[2].duration_s == pytest.approx(0.05, rel=0.05)    # (the last: post_s)
    last = EE.event_costs(s, events_at(starts), pre_s=0.0, until_next=True, limit_ns=s.time_range()[1])
    assert last[2].duration_s == pytest.approx(0.1 + 0.5 * 3 - (0.1 + 1.0) , rel=0.05) or last[2].duration_s > 0.3
    shuffled = EE.event_costs(s, list(reversed(events_at(starts))), pre_s=0.001, post_s=0.02)
    assert [c.t_ns for c in shuffled] == starts                                                  # (sorted by time)
    outside = EE.event_costs(s, [(10 * 10**9, "late", ""), (-5 * 10**9, "early", "")], post_s=0.01)
    assert outside == []
    assert EE.event_costs(s, [(starts[0], "x", "")], pre_s=0.0, post_s=0.0) == [] and EE.event_costs(s, [], post_s=0.01) == []
    nov = EE.event_costs(s, events_at(starts[:1]), post_s=0.02)[0]
    assert nov.energy_uj is None and nov.net_energy_uj is None and EE.summarize([nov])["energy"] is None


def test_the_summary_of_no_events_has_no_figures():
    sm = EE.summarize([])
    assert sm["n"] == 0 and sm["charge"]["mean"] is None and sm["charge"]["total"] == 0 and sm["energy"] is None and sm["duration"]["max"] is None
    assert math.isfinite(EE.summarize(EE.event_costs(build_stream(bursts()[0]), events_at([100_000_000]), post_s=0.02))["charge"]["total"])


# ===================================================================================================== for scripts
@pytest.fixture
def rig(tmp_path):
    pytest.importorskip("PyQt6")
    from ui_harness import get_app, make_ctx
    from app.scripting import install_module, runtime
    from app.scripting.host import QtHost
    from PyQt6 import QtWidgets
    ap = install_module()
    get_app()
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    host = QtHost(ctx)
    runtime.bind_host(host)

    def sleep(seconds):
        end = time.time() + seconds
        while time.time() < end:
            QtWidgets.QApplication.processEvents()
            time.sleep(0.02)
    yield ap, ctx, sleep
    runtime.bind_host(None)
    runtime.stop_all(3.0)
    host.close()
    ctx.shutdown()


def test_event_energy_of_a_simulated_device_per_event_with_a_baseline(rig):
    ap, ctx, sleep = rig
    ppk = ap.add_device("ppk2", simulated=True, connect=True)
    uart = ap.add_device("uart", simulated=True, connect=True)
    ap.rules.add("wake", r"wake", source=uart)
    sleep(5.0)
    found = ap.power.event_energy(ppk, label="wake", seconds=4, post=0.05)                            # (the UART lines: found by their pattern rule)
    assert found["summary"]["n"] >= 3 and found["events"][0]["label"].startswith("wake") and found["events"][0]["source"] == uart.id
    periods = ap.power.states(ppk, seconds=4)["periods"]
    active = [p for prev, p in zip(periods[:-1], periods[1:]) if prev["state"] == 0 and p["state"] >= 1]       # (a stay that begins when sleep ends: one per wake-up)
    marks = [ap.marker("wake up", t=p["t"], source=ppk) for p in active]
    r = ap.power.event_energy(ppk, label="wake up", kinds="marker", seconds=4, pre=0.0, post=0.05, baseline="auto", voltage=3.3)
    assert r["summary"]["n"] == len(marks) >= 3 and r["voltage"] == 3.3 and r["baseline"] == pytest.approx(3.2e-6, rel=0.2)
    e = r["events"][0]
    assert e["label"] == "wake up" and e["source"] == ppk.id and e["duration"] == pytest.approx(0.05, rel=0.05) and e["peak"] > 5e-3
    assert e["energy"] == pytest.approx(e["charge"] * 3.3) and 0 < e["net_charge"] < e["charge"] and e["net_energy"] == pytest.approx(e["net_charge"] * 3.3)
    assert e["charge"] > 6e-3 * 0.015                                                                   # (an 18 ms stay at about 6.8 mA)
    sm = r["summary"]
    assert sm["charge"]["total"] == pytest.approx(sum(x["charge"] for x in r["events"])) and sm["charge"]["min"] <= sm["charge"]["mean"] <= sm["charge"]["max"]
    assert sm["energy"]["mean"] == pytest.approx(sm["charge"]["mean"] * 3.3)
    given = ap.power.event_energy(ppk, events=ap.events("marker"), post=0.05, baseline=3e-6)
    assert given["baseline"] == pytest.approx(3e-6) and given["voltage"] is None and given["summary"]["energy"] is None and given["summary"]["n"] == len(marks)
    mixed = ap.power.event_energy(ppk, events=[active[0]["t"], (active[1]["t"], "second"), ap.events("marker")[2]], post=0.05)
    assert [x["label"] for x in mixed["events"]] == ["", "second", "wake up"]
    nxt = ap.power.event_energy(ppk, label="wake up", kinds="marker", seconds=4, until_next=True, post=0.2)
    assert nxt["events"][0]["duration"] == pytest.approx(1.0, rel=0.15)
    assert ap.power.event_energy(ppk, label="nothing like this", kinds="marker", seconds=4)["summary"]["n"] == 0
    assert ap.power.event_energy(ppk, label=r"wake \w+", regex=True, kinds="marker", seconds=4, post=0.05)["summary"]["n"] == len(marks)


def test_event_energy_refuses_what_makes_no_sense(rig):
    ap, ctx, sleep = rig
    ppk = ap.add_device("ppk2", simulated=True, connect=True)
    sleep(1.5)
    for kw, msg in (({"pre": -1.0}, "pre and post"), ({"pre": 0.0, "post": 0.0}, "not both 0"), ({"baseline": "sleepy"}, "baseline is a current"),
                    ({"events": ["soon"]}, "an event is an EventInfo"), ({"events": [1.0, 2.0, 3.0], "limit": 2}, "3 events match")):
        with pytest.raises(ap.ScriptError, match=msg):
            ap.power.event_energy(ppk, **kw)
    with pytest.raises(ap.ScriptError, match="has no current"):
        ap.power.event_energy("nothing")
    assert ap.power.event_energy(ppk, t0=ap.now() + 100, t1=ap.now() + 200)["summary"]["n"] == 0                  # (a window with no events: nothing to sum)
