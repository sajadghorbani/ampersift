"""The duty cycle (app/analysis/power_cycle.py and ampersift.power.cycle): wake-ups from power-state stays or event times, the cycle length and its jitter and
drift, the charge of every cycle and the average cycle - on synthetic currents with a known pattern, then on the simulated PPK2."""

import numpy as np
import pytest

from app.analysis import power_cycle as PC
from app.analysis import power_states as P
from test_analysis import RATE, build_stream


def pattern(n=6, period_ms=500, width_ms=10, jitter_ms=0.0, drift_ms=0.0, seed=2, sleep=3.0, burst=5000.0, first_ms=100):
    """A sleep current with a burst of ``width_ms`` every ``period_ms`` (plus jitter, and a growing drift per cycle); returns the samples and the burst starts (ns)."""
    rng = np.random.default_rng(seed)
    starts_ms = [first_ms + k * period_ms + k * drift_ms + (rng.normal(0, jitter_ms) if jitter_ms else 0.0) for k in range(n)]
    total = int((starts_ms[-1] + period_ms + 20) * RATE / 1000)
    x = np.full(total, sleep, dtype=np.float32)
    for s in starts_ms:
        i = int(round(s * RATE / 1000))
        x[i:i + int(width_ms * RATE / 1000)] = burst
    return x, [int(round(s * RATE / 1000) * 1e9 / RATE) for s in starts_ms]


def periods_of(x, **kw):
    s = build_stream(x)
    return s, P.analyze(s, *s.time_range(), **kw)


# ===================================================================================================== wake-ups and the cycle length
def test_wakeups_are_the_runs_above_the_lowest_state_with_short_gaps_joined():
    x, starts = pattern()
    s, res = periods_of(x)
    wakes = PC.wakes_from_periods(res.periods)
    assert len(wakes) == 6 and [w.t_ns for w in wakes] == pytest.approx(starts, abs=300_000) and all(w.end_ns - w.t_ns == pytest.approx(10_000_000, rel=0.1) for w in wakes)
    two_part = x.copy()
    two_part[int(0.1 * RATE) + 500:int(0.1 * RATE) + 600] = 3.0                                    # (a 1 ms dip inside the first burst)
    s2, res2 = periods_of(two_part, min_duration_s=0.0002)
    assert len(res2.periods) > len(res.periods) and len(PC.wakes_from_periods(res2.periods, merge_s=0.05)) == 6
    assert len(PC.wakes_from_periods(res2.periods, merge_s=0.0)) == 7                                # (not merged: the dip splits it)
    assert PC.wakes_from_periods([]) == []
    assert PC.wakes_from_periods([p for p in res.periods if p.state == 0]) == []


def test_the_cycle_length_its_jitter_and_its_drift_come_from_the_wakeup_times():
    iv = PC.cycle_intervals([int(t * 1e9) for t in (0.0, 0.5, 1.0, 1.5, 2.0)])
    assert iv["n"] == 5 and iv["period"] == pytest.approx(0.5) and iv["std"] == pytest.approx(0.0, abs=1e-12) and iv["jitter_pp"] == pytest.approx(0.0, abs=1e-12)
    assert iv["drift_ppm"] == pytest.approx(0.0, abs=1e-6) and iv["intervals"] == pytest.approx([0.5] * 4)
    drifting = PC.cycle_intervals([int(t * 1e9) for t in np.cumsum([0.0] + [1.0 + 0.001 * k for k in range(10)])])
    assert drifting["drift_ppm"] == pytest.approx(1000.0 / (1.0 + 0.0045) * 1.0, rel=0.01) and drifting["min"] == pytest.approx(1.0) and drifting["max"] == pytest.approx(1.009)
    assert drifting["jitter_pp"] == pytest.approx(0.009)
    one = PC.cycle_intervals([5])
    assert one["n"] == 1 and one["period"] is None and one["intervals"] == [] and PC.cycle_intervals([])["period"] is None
    assert PC.cycle_intervals([int(2e9), int(0), int(1e9)])["period"] == pytest.approx(1.0)                    # (any order)
    assert PC.cycle_intervals([0, int(1e9), int(2e9)])["drift_ppm"] is None                                    # (two intervals: no fit)


# ===================================================================================================== the cycles
def test_every_cycle_has_its_charge_and_the_average_cycle_shows_the_burst():
    x, starts = pattern(n=6)
    s, res = periods_of(x)
    wakes = PC.wakes_from_periods(res.periods)
    r = PC.analyze_cycles(s, wakes, voltage_mv=3000.0, bins=100)
    assert r["n"] == 6 and r["period"] == pytest.approx(0.5, rel=0.002) and r["interval"]["jitter_pp"] < 0.002
    expect = (5000.0 * 0.010 + 3.0 * 0.490) * 1e-6
    assert r["charge"]["mean"] == pytest.approx(expect, rel=0.02) and r["charge"]["std"] < 0.01 * expect and r["energy"]["mean"] == pytest.approx(expect * 3.0, rel=0.02)
    assert r["mean"]["mean"] == pytest.approx(expect / 0.5, rel=0.02) and r["peak"]["max"] == pytest.approx(5000e-6) and r["average_current"] == pytest.approx(expect / 0.5, rel=0.02)
    assert r["active"]["mean"] == pytest.approx(0.010, rel=0.15) and r["duty"] == pytest.approx(0.02, rel=0.15)
    c = r["cycles"][0]
    assert set(c) == {"t", "interval", "duration", "active", "charge", "mean", "peak", "energy"} and c["interval"] == pytest.approx(0.5, rel=0.002)
    prof = r["profile"]
    assert len(prof["t"]) == len(prof["mean"]) == len(prof["low"]) == len(prof["high"]) == len(prof["std"]) == 100 and prof["t"][0] > 0 and prof["t"][-1] < 0.5
    assert max(prof["mean"]) == pytest.approx(5000e-6, rel=0.1) and prof["mean"][0] == pytest.approx(5000e-6, rel=0.1)         # (the burst is at the start of the cycle)
    assert prof["mean"][50] == pytest.approx(3e-6, rel=0.2) and all(lo <= m <= hi + 1e-12 for lo, m, hi in zip(prof["low"], prof["mean"], prof["high"]))
    assert max(prof["std"]) < 100e-6


def test_the_pre_time_moves_the_start_of_every_cycle_and_events_can_be_the_wakeups():
    x, starts = pattern(n=6)
    s = build_stream(x)
    wakes = [PC.Wake(t, t) for t in starts]
    r = PC.analyze_cycles(s, wakes, pre_s=0.05, bins=100)
    assert r["n"] == 6 and r["profile"]["t"][0] == pytest.approx(-0.05, abs=0.01) and r["profile"]["t"][-1] < 0.45
    prof = r["profile"]
    peak_at = prof["t"][int(np.argmax(prof["mean"]))]
    assert -0.005 < peak_at < 0.015                                                                  # (the burst follows the wake-up by 0 .. 10 ms)
    assert r["active"]["mean"] == pytest.approx(0.0) and r["energy"] is None and r["cycles"][0]["energy"] is None
    assert PC.analyze_cycles(s, wakes[:2]) is None and PC.analyze_cycles(s, []) is None
    assert PC.analyze_cycles(s, [PC.Wake(t, t) for t in (starts[0], starts[0] + 1, starts[0] + 2)]) is None          # (three wake-ups at once: no cycle length)


def test_jitter_and_drift_in_the_wakeups_are_measured():
    x, starts = pattern(n=8, jitter_ms=3.0, drift_ms=2.0)
    s = build_stream(x)
    r = PC.analyze_cycles(s, [PC.Wake(t, t + 10_000_000) for t in starts], bins=50)
    iv = r["interval"]
    assert iv["period"] == pytest.approx(0.502, abs=0.006) and 0.002 < iv["std"] < 0.008 and iv["jitter_pp"] > 0.004
    assert r["n"] == 8 and r["charge"]["std"] > 0


# ===================================================================================================== for scripts
def test_the_cycle_of_a_simulated_ppk2_is_one_second_with_a_short_wakeup(power_rig):
    ap, ctx, sleep = power_rig
    ppk = ap.add_device("ppk2", simulated=True, connect=True)
    sleep(6.5)
    r = ap.power.cycle(ppk, seconds=6, voltage=3.3, bins=100)
    assert r["note"] == "" and r["n"] >= 4 and r["period"] == pytest.approx(1.0, rel=0.05) and r["interval"]["jitter_pp"] < 0.4      # (the simulated wake-ups wander by about 0.1 s)
    assert all(c["charge"] == pytest.approx(c["mean"] * c["duration"], rel=1e-6) for c in r["cycles"]) and r["energy"]["mean"] == pytest.approx(r["charge"]["mean"] * 3.3, rel=1e-6)
    assert 0.01 < r["active"]["mean"] < 0.2 and r["duty"] == pytest.approx(r["active"]["mean"] / r["period"], rel=0.05) and r["peak"]["max"] > 10e-3
    prof = r["profile"]
    assert len(prof["t"]) == 100 and max(prof["mean"]) > 5e-3 and min(prof["mean"]) < 20e-6 and prof["t"][-1] < 1.01
    assert r["cycles"][0]["charge"] > 0 and r["interval"]["n"] >= 5
    marks = [ap.marker("tick", t=c["t"], source=ppk) for c in r["cycles"]]
    by_events = ap.power.cycle(ppk, seconds=6, label="tick", kinds="marker", pre=0.1)
    assert by_events["n"] >= 3 and by_events["period"] == pytest.approx(1.0, rel=0.05) and by_events["profile"]["t"][0] == pytest.approx(-0.1 + 0.5 * 1.0 / 200, abs=0.01)
    given = ap.power.cycle(ppk, seconds=6, events=[c["t"] for c in r["cycles"]], bins=50)
    assert given["n"] >= 3 and len(given["profile"]["t"]) == 50 and given["active"]["mean"] == pytest.approx(0.0)
    few = ap.power.cycle(ppk, seconds=6, events=[r["cycles"][0]["t"], r["cycles"][1]["t"]])
    assert few["n"] == 0 and few["profile"] is None and few["cycles"] == [] and "needs at least 3" in few["note"] and few["period"] == pytest.approx(1.0, rel=0.2)
    assert marks


def test_cycle_refuses_what_makes_no_sense(power_rig):
    ap, ctx, sleep = power_rig
    ppk = ap.add_device("ppk2", simulated=True, connect=True)
    sleep(1.0)
    for kw in ({"merge": -1.0}, {"pre": -0.1}, {"bins": 5}, {"bins": 9999}):
        with pytest.raises(ap.ScriptError, match="merge and pre are seconds"):
            ap.power.cycle(ppk, **kw)
    with pytest.raises(ap.ScriptError, match="has no current"):
        ap.power.cycle("nothing")
    assert ap.power.cycle(ppk, t0=ap.now() + 100, t1=ap.now() + 200) is None                      # (a window with no samples)
