"""Scope limit tests (app/analysis/scope_tests.py): limits and their margins, how users write them, measuring a frame against them, the statistics and
verdict of a run of frames - on synthetic square waves whose frequency and levels are known. No Qt, no hardware."""
import math

import numpy as np
import pytest

from app.analysis import scope_tests as T
from app.devices.scope import ScopeFrame

FS = 1e6


def square(freq=1000.0, high=3.3, low=0.0, n=5000, noise=0.0, seed=1):
    t = np.arange(n) / FS
    y = np.where(np.mod(t * freq, 1.0) < 0.5, high, low)
    return (y + (np.random.default_rng(seed).normal(0, noise, n) if noise else 0.0)).astype(np.float32)


def frame(ch1=None, ch2=None, **kw):
    channels = {"CH1": square(**kw) if ch1 is None else ch1}
    if ch2 is not None:
        channels["CH2"] = ch2
    return ScopeFrame(t_ns=0, sample_rate=FS, trigger_index=0, channels=channels)


# ===================================================================================================== limits
def test_a_limit_has_a_label_a_unit_a_description_and_a_margin_to_the_nearest_bound():
    lim = T.Limit("freq", "CH2", 990.0, 1010.0)
    assert lim.label == "CH2 Frequency" and lim.unit == "Hz" and lim.describe() == "990 .. 1010 Hz" and lim.problems() == []
    assert T.Limit("pk2pk", low=3.0).describe() == ">= 3 V" and T.Limit("rms", high=0.5).describe() == "<= 0.5 V" and T.Limit("pos_duty", low=40, high=60).describe() == "40 .. 60 %"
    assert lim.margin(1000.0) == 10.0 and lim.margin(992.0) == pytest.approx(2.0) and lim.margin(1015.0) == -5.0 and lim.margin(980.0) == -10.0
    assert T.Limit("pk2pk", low=3.0).margin(3.3) == pytest.approx(0.3) and T.Limit("rms", high=0.5).margin(0.2) == pytest.approx(0.3)
    assert lim.margin(float("nan")) is None and lim.margin(None) is None and T.Limit("max").margin(1.0) is None
    assert lim.holds(1000.0) and lim.holds(990.0) and lim.holds(1010.0) and not lim.holds(1010.1) and not lim.holds(float("nan"))


def test_a_limit_that_cannot_work_says_why_and_is_saved_as_a_dict():
    cases = (
        (T.Limit("nothing", low=1.0), "unknown measurement 'nothing'"), (T.Limit("freq", " ", low=1.0), "needs a channel"), (T.Limit("freq"), "low or a high bound"),
        (T.Limit("freq", low=2.0, high=1.0), "low bound (2) is above the high bound (1)"), (T.Limit("freq", low=float("nan")), "low bound is not a number"),
    )
    for lim, text in cases:
        assert any(text in p for p in lim.problems()), (lim, lim.problems())
    lim = T.Limit("freq", "CH2", 1.0, 2.0, enabled=False)
    again = T.Limit.from_dict({**lim.to_dict(), "future": 1})
    assert again == lim and len({T.Limit("freq", low=1.0).id for _ in range(20)}) == 20


def test_limits_are_written_as_tuples_dicts_or_a_dict_and_wrong_ones_say_what_is_wrong():
    a = T.parse_limits([("freq", 990, 1010), ("CH2", "rms", None, 0.5)])
    assert [(l.channel, l.kind, l.low, l.high) for l in a] == [("CH1", "freq", 990.0, 1010.0), ("CH2", "rms", None, 0.5)]
    b = T.parse_limits({"freq": (990, 1010), "pk2pk": (3.0, None), ("CH2", "rms"): (None, 0.5)}, channel="CH3")
    assert [(l.channel, l.kind, l.low, l.high) for l in b] == [("CH3", "freq", 990.0, 1010.0), ("CH3", "pk2pk", 3.0, None), ("CH2", "rms", None, 0.5)]
    c = T.parse_limits([{"kind": "freq", "min": 990, "max": 1010}, {"measure": "rms", "channel": "CH2", "high": 0.5}, T.Limit("max", high=5.0)])
    assert [(l.channel, l.kind, l.low, l.high) for l in c] == [("CH1", "freq", 990.0, 1010.0), ("CH2", "rms", None, 0.5), ("CH1", "max", None, 5.0)]
    assert len(T.parse_limits({"kind": "freq", "low": 1})) == 1 and len(T.parse_limits(T.Limit("freq", low=1.0))) == 1
    original = T.Limit("freq", low=1.0)
    assert T.parse_limits([original])[0] is not original
    for spec, text in (([], "no limits"), ([("freq", 1)], r"is \(kind, low, high\)"), ([("freq", 1, 2, 3, 4)], r"is \(kind, low, high\)"), ([5], "a Limit, a dict or a tuple"),
                       ([{"low": 1}], "needs a 'kind'"), ({"freq": 5}, r"are \(low, high\)"), ([("nothing", 1, 2)], "unknown measurement"), ([("freq", 5, 1)], "above the high bound"),
                       ([("freq", None, None)], "low or a high bound")):
        with pytest.raises(ValueError, match=text):
            T.parse_limits(spec)


# ===================================================================================================== one frame
def test_a_frame_is_measured_and_every_enabled_limit_checked():
    limits = T.parse_limits({"freq": (990, 1010), "pk2pk": (3.0, 3.5), "mean": (1.0, 1.5), ("CH1", "rms"): (None, 3.0)})
    res = T.measure_limits(frame(), limits)
    assert [r.limit.kind for r in res] == ["freq", "pk2pk", "mean", "rms"] and [r.passed for r in res] == [True, True, False, True]
    assert res[0].value == pytest.approx(1000.0, rel=0.002) and res[1].value == pytest.approx(3.3, rel=1e-3) and res[2].value == pytest.approx(1.65, rel=0.01)
    assert res[2].margin == pytest.approx(1.5 - 1.65, abs=0.02) and res[0].margin == pytest.approx(10.0, abs=3.0) and all(r.reason == "" for r in res)
    limits[2].enabled = False
    assert [r.limit.kind for r in T.measure_limits(frame(), limits)] == ["freq", "pk2pk", "rms"]
    assert T.measure_limits(frame(), [T.Limit("freq", low=1.0, enabled=False)]) == []


def test_a_measurement_that_does_not_apply_and_a_missing_channel_fail_with_their_reason():
    flat = frame(ch1=np.full(2000, 1.2, dtype=np.float32))
    (r,) = T.measure_limits(flat, [T.Limit("freq", low=900.0)])
    assert not r.passed and math.isnan(r.value) and r.margin is None and "does not apply" in r.reason
    (r,) = T.measure_limits(flat, [T.Limit("mean", low=1.0, high=1.5)])
    assert r.passed and r.value == pytest.approx(1.2, abs=1e-6)                                      # (a flat line has a mean)
    (r,) = T.measure_limits(frame(), [T.Limit("freq", "CH2", low=900.0)])
    assert not r.passed and "the frame has no channel CH2 (it has CH1)" in r.reason
    both = T.measure_limits(frame(ch2=square(freq=2000.0)), T.parse_limits([("CH1", "freq", 990, 1010), ("CH2", "freq", 1990, 2010)]))
    assert [r.passed for r in both] == [True, True]


# ===================================================================================================== a run
def test_a_run_counts_frames_keeps_the_statistics_and_says_which_limit_failed_how_often():
    run = T.LimitTest(T.parse_limits({"freq": (990, 1010), "pk2pk": (3.0, None)}))
    assert run.ok is None and run.passed is None and run.summary()["frames"] == 0
    for f in (1000.0, 1000.0, 1050.0, 1000.0):
        run.add_frame(frame(freq=f))
    assert (run.frames, run.frames_passed, run.passed, run.ok) == (4, 3, True, False)
    freq = run.limits[0]
    assert run.fails == {freq.id: 1} and run.worst[freq.id] == pytest.approx(-40.0, abs=5.0) and run.series(freq).n == 4
    assert run.series(freq).min == pytest.approx(1000.0, rel=0.003)
    assert run.series(freq).max == pytest.approx(1050.0, rel=0.01) and run.series(freq).mean == pytest.approx(1012.5, rel=0.01)
    s = run.summary()
    assert (s["frames"], s["passed"], s["failed"], s["ok"]) == (4, 3, 1, False) and [row["kind"] for row in s["limits"]] == ["freq", "pk2pk"]
    assert s["limits"][0]["fails"] == 1 and s["limits"][1]["fails"] == 0 and s["limits"][0]["label"] == "CH1 Frequency" and s["limits"][0]["low"] == 990.0
    assert s["limits"][0]["std"] > 0 and s["limits"][1]["std"] == pytest.approx(0.0, abs=1e-5) and s["limits"][1]["worst_margin"] == pytest.approx(0.3, abs=0.02)
    run.add_frame(frame(freq=1000.0))
    assert run.passed is True and run.ok is False                                                    # (the newest frame passed, the run did not)
    run.reset()
    assert run.frames == 0 and run.ok is None and run.last == [] and run.fails == {}
    run.add_frame(frame(freq=1000.0))
    assert run.ok is True and run.add_frame(frame(freq=1000.0)) is True


def test_a_run_without_limits_has_no_verdict_and_changed_limits_start_their_statistics_again():
    run = T.LimitTest()
    assert run.add_frame(frame()) is None and run.frames == 0 and run.summary()["ok"] is None
    a, b = T.parse_limits({"freq": (990, 1010), "pk2pk": (3.0, None)})
    run.set_limits([a, b])
    for _ in range(3):
        run.add_frame(frame())
    changed = T.Limit.from_dict({**a.to_dict(), "high": 1100.0})
    run.set_limits([changed, b])
    assert run.series(changed).n == 0 and run.series(b).n == 3 and run.last == [] and run.frames == 3          # (the unchanged limit keeps its figures)
    run.add_frame(frame())
    assert run.series(changed).n == 1 and run.series(b).n == 4
    b.enabled = False
    run.set_limits([changed, b])
    assert [row["kind"] for row in run.summary()["limits"]] == ["freq"] and run.add_frame(frame()) is True


def test_a_series_matches_numpy_and_statistics_of_frames_leave_out_what_does_not_apply():
    s = T.Series()
    assert s.n == 0 and s.std == 0.0 and s.to_dict()["mean"] is None
    xs = np.random.default_rng(3).normal(5.0, 2.0, 500)
    for x in xs:
        s.add(float(x))
    assert s.n == 500 and s.mean == pytest.approx(xs.mean()) and s.std == pytest.approx(xs.std()) and s.min == xs.min() and s.max == xs.max()
    frames = [frame(freq=f) for f in (1000.0, 2000.0)] + [frame(ch1=np.full(2000, 1.0, dtype=np.float32))]
    st = T.statistics(frames, "CH1", ["freq", "pk2pk", "mean"])
    assert st["freq"]["n"] == 2 and st["freq"]["mean"] == pytest.approx(1500.0, rel=0.01) and st["freq"]["unit"] == "Hz" and st["freq"]["min"] < st["freq"]["max"]
    assert st["pk2pk"]["n"] == 3 and st["pk2pk"]["min"] == pytest.approx(0.0, abs=1e-6) and st["mean"]["n"] == 3
    with pytest.raises(ValueError, match=r"unknown measurement\(s\) 'nothing'; the measurements are freq"):
        T.statistics(frames, "CH1", ["nothing"])
    with pytest.raises(ValueError, match="no channel 'CH9'"):
        T.statistics(frames, "CH9", ["freq"])
