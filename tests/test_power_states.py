"""Power states (app/analysis/power_states.py): finding the levels of a duty-cycled device, cutting a window into stays in them, the share of time,
charge and energy per state, battery life, what-if and A / B comparison - on synthetic currents whose levels and timing are known. No Qt, no hardware."""
import numpy as np
import pytest

from app.analysis import power_states as P
from app.storage.power_stream import PowerStream
from test_analysis import RATE, build_stream

SLEEP, RX, TX = 3.0, 8000.0, 15000.0                      # uA


def radio(cycles=5, sleep_ms=940, rx_ms=40, tx_ms=20, noise=0.02, seed=1, levels=(SLEEP, RX, TX)):
    """``cycles`` of: sleep, then listen (RX), then transmit (TX); the currents carry ``noise`` of their own size."""
    rng = np.random.default_rng(seed)
    parts = []
    for _ in range(cycles):
        for level, ms in zip(levels, (sleep_ms, rx_ms, tx_ms)):
            n = int(ms * RATE / 1000)
            parts.append(level * (1 + rng.normal(0, noise, n)))
    return np.concatenate(parts).astype(np.float32)


def run(x, **kw):
    s = build_stream(x)
    return s, P.analyze(s, *s.time_range(), **kw)


# ===================================================================================================== the levels
def test_the_levels_of_a_radio_are_found_between_the_modes_and_a_single_level_has_none():
    x = radio()
    thr = P.find_thresholds(x)
    assert len(thr) == 2 and SLEEP * 3 < thr[0] < RX / 3 and RX * 1.1 < thr[1] < TX / 1.1 and thr == sorted(thr)
    assert P.find_thresholds(SLEEP * (1 + np.random.default_rng(3).normal(0, 0.03, 50_000))) == []
    assert P.find_thresholds(np.full(100, 5.0)) == [] and P.find_thresholds(np.array([1.0, 2.0])) == []
    assert P.find_thresholds(np.array([-1.0, 0.0, np.nan] * 20)) == []                       # (no positive current: no levels)


def test_levels_closer_than_the_ratio_are_one_state_and_the_number_of_states_is_limited():
    x = radio(levels=(SLEEP, 8000.0, 9000.0))                                                # (RX and TX 12 % apart)
    assert len(P.find_thresholds(x, min_ratio=1.25)) == 1
    assert len(P.find_thresholds(x, min_ratio=1.05)) == 2
    four = np.concatenate([radio(levels=(SLEEP, RX, TX)), radio(levels=(100.0, 1000.0, 40000.0))])
    assert len(P.find_thresholds(four, max_states=6)) >= 4
    assert len(P.find_thresholds(four, max_states=3)) == 2 and P.find_thresholds(four, max_states=1) == []


def test_a_mode_with_too_few_samples_is_a_smear_and_weights_count_like_samples():
    x = np.concatenate([radio(), np.full(30, 40000.0, dtype=np.float32)])                    # (thirty stray samples of a level nobody uses)
    assert len(P.find_thresholds(x)) == 2
    assert len(P.find_thresholds(x, min_share=1e-9)) == 3
    values = np.array([3.0, 8000.0, 15000.0] * 30)
    assert len(P.find_thresholds(values)) == 2
    assert len(P.find_thresholds(values[:30])) == 0                                                      # (ten readings of each level are too few to call them states)
    assert len(P.find_thresholds(values, weights=np.array([1000.0, 1.0, 1000.0] * 30), min_share=0.01)) == 1               # (a state that is 1 sample in a thousand)


# ===================================================================================================== the analysis
def test_the_time_the_charge_and_the_energy_of_each_state_are_those_of_the_signal():
    x = radio()
    s, res = run(x, voltage_mv=3300.0)
    assert [st.name for st in res.states] == ["S0 (lowest)", "S1", "S2 (highest)"] and len(res.thresholds_ua) == 2 and res.auto_thresholds
    sleep, rx, tx = res.states
    assert sleep.time_share == pytest.approx(0.94, abs=0.01) and rx.time_share == pytest.approx(0.04, abs=0.005) and tx.time_share == pytest.approx(0.02, abs=0.004)
    assert sleep.mean_ua == pytest.approx(SLEEP, rel=0.01) and rx.mean_ua == pytest.approx(RX, rel=0.01) and tx.mean_ua == pytest.approx(TX, rel=0.01)
    assert sleep.std_ua == pytest.approx(SLEEP * 0.02, rel=0.1) and tx.std_ua == pytest.approx(TX * 0.02, rel=0.1)
    assert sleep.min_ua < SLEEP < sleep.max_ua and tx.max_ua < TX * 1.15
    mean = float(np.mean(x.astype(np.float64)))
    assert res.mean_ua == pytest.approx(mean, rel=0.01) and res.charge_uc == pytest.approx(x.astype(np.float64).sum() / RATE, rel=0.01)
    assert sum(st.charge_share for st in res.states) == pytest.approx(1.0) and sum(st.time_share for st in res.states) == pytest.approx(1.0)
    assert rx.charge_share == pytest.approx(0.514, abs=0.01) and tx.charge_share == pytest.approx(0.482, abs=0.01) and sleep.charge_share < 0.01
    assert res.voltage_mv == 3300.0 and res.energy_uj == pytest.approx(res.charge_uc * 3.3, rel=1e-9)
    assert tx.energy_uj == pytest.approx(tx.charge_uc * 3.3) and tx.energy_share == pytest.approx(tx.charge_share)
    assert res.duration_s == pytest.approx(5.0, rel=0.002)


def test_visits_dwell_times_and_the_moves_between_states_are_counted():
    s, res = run(radio(cycles=5))
    sleep, rx, tx = res.states
    assert (rx.visits, tx.visits) == (5, 5) and sleep.visits == 5 and len(res.periods) == 15            # (the first period is a sleep: the signal ends in TX)
    assert rx.dwell_mean_s == pytest.approx(0.040, rel=0.02) and tx.dwell_mean_s == pytest.approx(0.020, rel=0.03)
    assert rx.dwell_min_s == pytest.approx(0.040, rel=0.03) and rx.dwell_max_s == pytest.approx(0.040, rel=0.03) and sleep.dwell_mean_s == pytest.approx(0.94, rel=0.01)
    assert res.transitions == [[0, 5, 0], [0, 0, 5], [4, 0, 0]]                                          # (sleep -> RX -> TX -> sleep, four times back to sleep)
    assert [p.state for p in res.periods[:6]] == [0, 1, 2, 0, 1, 2] and all(p.exact for p in res.periods)
    p = res.periods[1]
    assert p.mean_ua == pytest.approx(RX, rel=0.01) and p.duration_s == pytest.approx(0.040, rel=0.03) and p.charge_uc == pytest.approx(p.mean_ua * p.duration_s)
    assert p.t_end_ns > p.t_start_ns and res.periods[0].t_start_ns < p.t_start_ns


def test_the_boundaries_names_and_voltage_can_be_given_and_the_unit_of_the_result_is_si():
    x = radio()
    s, res = run(x, thresholds_ua=[100.0, 10000.0], names=["sleep", "listen", "send"])
    assert [st.name for st in res.states] == ["sleep", "listen", "send"] and res.thresholds_ua == [100.0, 10000.0] and not res.auto_thresholds
    assert res.states[1].low_ua == 100.0 and res.states[1].high_ua == 10000.0 and res.states[0].low_ua == 0.0 and res.states[2].high_ua == float("inf")
    assert res.energy_uj is None and res.states[0].energy_uj is None and res.states[0].energy_share is None
    d = res.to_dict()
    assert d["thresholds"] == pytest.approx([100e-6, 10000e-6]) and d["voltage"] is None and d["energy"] is None and d["states"][2]["high"] is None
    assert d["states"][1]["mean"] == pytest.approx(RX * 1e-6, rel=0.01) and d["mean"] == pytest.approx(res.mean_ua * 1e-6) and len(d["periods"]) == 15
    assert d["periods"][1]["state"] == 1 and d["periods"][1]["mean"] == pytest.approx(RX * 1e-6, rel=0.01) and "periods" not in res.to_dict(periods=False)
    assert d["transitions"] == [[0, 5, 0], [0, 0, 5], [4, 0, 0]]
    short = P.analyze(s, *s.time_range(), thresholds_ua=[100.0, 10000.0], names=["only"])
    assert [st.name for st in short.states] == ["only", "S1", "S2 (highest)"]                          # (missing names are filled in)
    s2 = PowerStream("p", "P", RATE, retention_s=300.0, voltage_mv=3000.0)
    s2.begin_run(0)
    s2.append(x[:200_000], None, 0)
    assert P.analyze(s2, *s2.time_range()).voltage_mv == 3000.0                                           # (the supply the stream knows)


def test_a_single_level_is_one_state_and_an_empty_window_is_none():
    s, res = run(np.full(200_000, 5.0, dtype=np.float32) + np.random.default_rng(1).normal(0, 0.05, 200_000).astype(np.float32))
    assert len(res.states) == 1 and res.states[0].name == "level" and res.states[0].time_share == 1.0 and "One current level" in res.note and res.transitions == [[0]]
    empty = PowerStream("p", "P", RATE, retention_s=300.0)
    assert P.analyze(empty, 0, 10) is None
    assert P.analyze(s, s.time_range()[1] + 10**9, s.time_range()[1] + 2 * 10**9) is None


def test_a_blip_shorter_than_the_minimum_stay_is_absorbed_and_a_shorter_minimum_sees_it():
    x = radio(cycles=2)
    x[40_000:40_020] = 15000.0                                                                           # 0.2 ms of TX in the middle of a sleep
    s, res = run(x)
    assert len(res.periods) == 6 and res.states[2].visits == 2
    s, res = run(x, min_duration_s=0.0001)
    assert len(res.periods) == 8 and res.states[2].visits == 3 and res.states[2].dwell_min_s == pytest.approx(0.0002, rel=0.2)


def test_a_long_window_is_read_from_the_blocks_and_still_gives_the_same_states():
    x = radio(cycles=6)
    s = build_stream(x)
    exact = P.analyze(s, *s.time_range())
    coarse = P.analyze(s, *s.time_range(), max_points=3000)
    assert len(coarse.states) == 3 and [st.visits for st in coarse.states] == [st.visits for st in exact.states]
    for a, b in zip(exact.states, coarse.states):
        assert b.time_share == pytest.approx(a.time_share, abs=0.01) and b.mean_ua == pytest.approx(a.mean_ua, rel=0.03)
    assert coarse.mean_ua == pytest.approx(exact.mean_ua, rel=0.03)                                      # (the partial block at each end of the window is not read)


def test_a_state_machine_with_many_visits_is_summed_from_the_series_and_the_work_can_be_cancelled():
    x = radio(cycles=40, sleep_ms=20, rx_ms=4, tx_ms=2)                                                  # (3 x 40 periods ... 120 stays)
    s = build_stream(x)
    res = P.analyze(s, *s.time_range())
    assert res.states[2].visits == 40 and sum(st.visits for st in res.states) == len(res.periods)
    assert P.analyze(s, *s.time_range(), cancel=lambda: True) is None
    many = np.where((np.arange(200_000) // 10) % 2 == 0, 3.0, 9000.0).astype(np.float32)                 # (a toggle every 0.1 ms: 20 000 periods)
    m = P.analyze(build_stream(many), 0, 10**10, min_duration_s=0.00005)
    assert m is not None and len(m.periods) > P.EXACT_LIMIT and not any(p.exact for p in m.periods) and m.states[1].mean_ua == pytest.approx(9000.0, rel=0.05)


# ===================================================================================================== battery life
def test_battery_life_is_capacity_over_current_with_a_usable_share_and_self_discharge():
    r = P.battery_life(1e-3, 1000.0)
    assert r["hours"] == pytest.approx(1000.0) and r["days"] == pytest.approx(1000 / 24) and r["years"] == pytest.approx(1000 / 8766, rel=1e-4)
    assert P.battery_life(1e-3, 1000.0, usable=0.8)["hours"] == pytest.approx(800.0)
    sd = P.battery_life(1e-3, 1000.0, self_discharge_pct_year=10.0)
    assert sd["self_discharge_current"] == pytest.approx(1000 * 3.6 * 0.10 / (365.25 * 86400), rel=1e-9) and sd["hours"] < 1000.0
    assert sd["hours"] == pytest.approx(1000.0 / (1 + sd["self_discharge_current"] / 1e-3), rel=1e-9)
    for args, msg in (((1e-3, 0.0), "capacity"), ((1e-3, 100.0, 0.0), "usable"), ((1e-3, 100.0, 1.5), "usable"), ((1e-3, 100.0, 1.0, -1.0), "self-discharge"),
                      ((0.0, 100.0), "last for ever"), ((-1e-3, 100.0), "last for ever")):
        with pytest.raises(ValueError, match=msg):
            P.battery_life(*args)
    assert P.battery_life(0.0, 100.0, self_discharge_pct_year=5.0)["years"] == pytest.approx(20.0, rel=1e-6)           # (a battery that only self-discharges)


# ===================================================================================================== what if
def states_of(**kw):
    return P.analyze(*(lambda s: (s, *s.time_range()))(build_stream(radio(**kw))), voltage_mv=3300.0)


def test_what_if_halving_the_transmit_time_gives_the_time_to_sleep_and_a_longer_life():
    res = states_of()
    d = res.to_dict()
    t = [s["time_share"] for s in d["states"]]
    i = [s["mean"] for s in d["states"]]
    r = P.what_if(res, time={"S2 (highest)": 0.5})
    expect = (t[0] + t[2] * 0.5) * i[0] + t[1] * i[1] + t[2] * 0.5 * i[2]
    assert r["mean_before"] == pytest.approx(d["mean"], rel=1e-9) and r["mean_after"] == pytest.approx(expect, rel=1e-9) and r["change_pct"] < -20
    assert r["time_shares"][2] == pytest.approx(t[2] / 2) and r["time_shares"][0] == pytest.approx(t[0] + t[2] / 2) and sum(r["time_shares"]) == pytest.approx(1.0)
    assert r["time_shares_before"] == pytest.approx(t) and r["fixed_cycle"] is True
    both = P.what_if(d, time={2: 0.5}, current={1: 0.5}, capacity_mah=1000, usable=0.8)
    assert both["mean_after"] < r["mean_after"] and both["life_after_days"] > both["life_before_days"] > 0
    assert both["life_change_pct"] == pytest.approx((both["life_after_days"] / both["life_before_days"] - 1) * 100)
    assert P.what_if(d["states"], current={"S0 (lowest)": 10.0})["mean_after"] > d["mean"]                 # (a list of states works too)
    free = P.what_if(res, time={2: 0.5}, fixed_cycle=False)
    assert free["fixed_cycle"] is False and sum(free["time_shares"]) == pytest.approx(1.0) and free["mean_after"] > r["mean_after"]       # (a shorter cycle, the same bursts)
    assert P.what_if(res)["change_pct"] == pytest.approx(0.0, abs=1e-9)


def test_what_if_refuses_what_makes_no_sense():
    res = states_of()
    for kw, msg in (({"time": {"nothing": 0.5}}, "there is no state 'nothing'"), ({"time": {0: 2.0}}, "lowest state"), ({"time": {2: -1.0}}, "cannot be negative"),
                    ({"time": {1: 30.0}}, "more time than the whole cycle")):
        with pytest.raises(ValueError, match=msg):
            P.what_if(res, **kw)
    with pytest.raises(ValueError, match="no states"):
        P.what_if([])
    assert P.what_if(res, time={0: 2.0}, fixed_cycle=False)["mean_after"] != res.mean_ua


# ===================================================================================================== A / B
def test_two_analyses_are_compared_state_by_state_with_the_change_in_the_average():
    a, b = states_of(), states_of(tx_ms=10, seed=2)
    c = P.compare(a, b, capacity_mah=1000)
    assert [r["a"] for r in c["rows"]] == [r["b"] for r in c["rows"]] == ["S0 (lowest)", "S1", "S2 (highest)"]
    tx = c["rows"][2]
    assert tx["a_time_share"] == pytest.approx(0.02, abs=0.004) and tx["b_time_share"] == pytest.approx(0.01, abs=0.003) and tx["contribution_change"] < 0
    assert tx["mean_change_pct"] == pytest.approx(0.0, abs=2.0) and tx["contribution_change_pct"] == pytest.approx(-50, abs=15)
    assert c["mean_change_pct"] < -10 and c["b_mean"] < c["a_mean"] and c["a_mean"] == pytest.approx(a.mean_ua * 1e-6, rel=1e-9)
    assert c["b_life_days"] > c["a_life_days"] and c["life_change_pct"] > 10 and c["a_power"] == pytest.approx(c["a_mean"] * 3.3) and c["power_change_pct"] < -10
    assert "B draws" in c["headline"] and "less average current" in c["headline"] and "battery life" in c["headline"] and "S2 (highest)" in c["headline"]
    swapped = P.compare(b, a)
    assert swapped["mean_change_pct"] > 10 and "more average current" in swapped["headline"] and "battery life" not in swapped["headline"]
    same = P.compare(a, a)
    assert same["mean_change_pct"] == 0 and "same average current" in same["headline"] and all(r["contribution_change"] == 0 for r in same["rows"])
    assert P.compare(a.to_dict(periods=False), b.to_dict())["mean_change_pct"] == pytest.approx(c["mean_change_pct"])                  # (dicts do as well)


def test_a_state_that_has_no_partner_is_listed_alone_and_the_tolerance_decides_who_pairs():
    a = states_of()
    two = states_of(levels=(SLEEP, RX, RX))                                                              # (B never transmits: two states)
    c = P.compare(a, two)
    names = [(r["a"], r["b"]) for r in c["rows"]]
    assert len(c["rows"]) == 3 and ("S0 (lowest)", "sleep") in names and ("S2 (highest)", None) in names and ("S1", "active") in names
    assert "A's S2 (highest) is gone in B (it was 0.3 mA of A's average)" in c["headline"]
    assert "B has a state that A has not: S2 (highest) adds" in P.compare(two, a)["headline"]
    wide = P.compare(a, states_of(levels=(SLEEP, RX * 1.3, TX * 1.3)), tolerance=1.1)
    assert len(wide["rows"]) == 5                                                                        # (30 % apart is more than 10 %: nothing pairs but the sleep)
    assert len(P.compare(a, states_of(levels=(SLEEP, RX * 1.3, TX * 1.3)), tolerance=1.5)["rows"]) == 3
    with pytest.raises(ValueError, match="factor of 1 or more"):
        P.compare(a, a, tolerance=0.5)
