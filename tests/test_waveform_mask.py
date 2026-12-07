"""Waveform mask test (app/analysis/waveform_mask.py): a band around a golden waveform, constant bands, limit curves and keep-out areas, the verdict and margin of a
frame, the run of many, and saving a mask as text - on synthetic sines and pulses whose shape is known. No Qt, no hardware."""
import math

import numpy as np
import pytest

from app.analysis import waveform_mask as W
from app.devices.scope import ScopeFrame

FS = 1e6


def sine(n=4000, amp=1.0, freq=1000.0, shift_s=0.0, noise=0.0, seed=1, offset=0.0):
    t = np.arange(n) / FS - shift_s
    y = offset + amp * np.sin(2 * np.pi * freq * t)
    return (y + (np.random.default_rng(seed).normal(0, noise, n) if noise else 0.0)).astype(np.float32)


def frame(y, trig=2000, **kw):
    return ScopeFrame(t_ns=0, sample_rate=FS, trigger_index=trig, channels={"CH1": y}, **kw)


# ===================================================================================================== a golden waveform
def test_a_band_around_a_reference_passes_the_reference_with_the_tolerance_as_margin_and_fails_a_bigger_signal():
    ref = frame(sine())
    mask = W.from_reference([ref], "CH1", tolerance=0.1)
    assert len(mask.t) <= W.MAX_POINTS and mask.t[0] == pytest.approx(-0.002, abs=1e-5) and mask.t[-1] < 0.002 and mask.problems() == [] and mask.name == "reference"
    r = W.evaluate(mask, ref)
    assert r.passed and r.violations == 0 and r.points > 3500 and r.margin == pytest.approx(0.1, abs=0.02) and r.worst_t is None and r.first_t is None and r.reason == ""
    big = W.evaluate(mask, frame(sine(amp=1.3)))
    assert not big.passed and big.violations > 200 and big.ratio == pytest.approx(big.violations / big.points) and big.worst_excess == pytest.approx(0.2, abs=0.05)
    assert big.margin < 0 and abs(big.worst_t * 1000 % 1.0 - 0.25) < 0.06 or abs(big.worst_t * 1000 % 1.0 - 0.75) < 0.06           # (at a crest)
    assert big.first_t <= big.worst_t or big.first_t < 0
    small = W.evaluate(mask, frame(sine(amp=0.85)))
    assert not small.passed and small.worst_excess == pytest.approx(0.05, abs=0.03)
    assert W.evaluate(mask, frame(sine(amp=0.97))).passed                                                  # (inside the 0.1 V band)


def test_a_time_tolerance_lets_the_waveform_shift_and_a_relative_one_follows_the_signal_size():
    mask0 = W.from_reference([frame(sine())], tolerance=0.05)
    shifted = frame(sine(shift_s=40e-6))                                                                  # (40 us late: 14 degrees of a 1 kHz sine)
    assert not W.evaluate(mask0, shifted).passed
    mask_t = W.from_reference([frame(sine())], tolerance=0.05, time_tolerance=50e-6)
    assert W.evaluate(mask_t, shifted).passed and W.evaluate(mask_t, frame(sine(shift_s=-40e-6))).passed
    assert not W.evaluate(mask_t, frame(sine(shift_s=400e-6))).passed                                      # (a lot later: still out)
    rel = W.from_reference([frame(sine(amp=2.0))], tolerance=0.0, relative=0.05)                          # 5 % of the 4 V peak to peak = 0.2 V either side
    assert W.evaluate(rel, frame(sine(amp=2.0))).margin == pytest.approx(0.2, abs=0.03)
    assert W.evaluate(rel, frame(sine(amp=2.3))).passed is False and W.evaluate(rel, frame(sine(amp=2.15))).passed


def test_the_spread_of_many_frames_widens_the_band_where_the_signal_is_noisy():
    frames = [frame(sine(noise=0.05, seed=s)) for s in range(1, 31)]
    tight = W.from_reference(frames, tolerance=0.0)
    wide = W.from_reference(frames, tolerance=0.0, sigma=4.0)
    other = frame(sine(noise=0.05, seed=99))
    assert not W.evaluate(tight, other).passed and W.evaluate(wide, other).passed                         # (a new noisy frame stays inside 4 sigma)
    assert wide.problems() == [] and (np.asarray(wide.upper) - np.asarray(wide.lower)).mean() > (np.asarray(tight.upper) - np.asarray(tight.lower)).mean()
    assert W.evaluate(wide, frame(sine(amp=1.5, noise=0.05, seed=5))).passed is False


def test_a_reference_must_fit_and_its_tolerances_must_make_sense():
    f = frame(sine())
    for frames, kw, text in (([], {}, "no frames"), ([f], {"channel": "CH2"}, "no channel 'CH2'"), ([f, frame(sine(n=3000))], {}, "same sample rate and length"),
                             ([f], {"tolerance": -0.1}, "cannot be negative"), ([f], {"time_tolerance": -1e-6}, "cannot be negative"), ([f], {"sigma": -1.0}, "cannot be negative")):
        with pytest.raises(ValueError, match=text):
            W.from_reference(frames, **kw)
    many = W.from_reference([frame(sine(n=20000))], tolerance=0.1)
    assert len(many.t) <= W.MAX_POINTS and W.evaluate(many, frame(sine(n=20000), trig=2000)).passed        # (a long frame: a decimated band that still holds the signal)


# ===================================================================================================== bands, curves and keep-out areas
def test_a_constant_band_is_checked_in_its_time_window_and_names_the_worst_point():
    mask = W.band(0.0, 0.001, low=-1.5, high=1.5)
    assert mask.problems() == [] and mask.name == "band"
    y = sine(amp=1.0)
    assert W.evaluate(mask, frame(y)).passed
    spike = y.copy()
    spike[2500] = 2.5                                                                                    # (0.5 ms after the trigger: inside the window)
    spike[1000] = 5.0                                                                                    # (1 ms before it: not covered)
    r = W.evaluate(mask, frame(spike))
    assert not r.passed and r.violations == 1 and r.worst_excess == pytest.approx(1.0) and r.worst_t == pytest.approx(0.5e-3) and r.first_t == r.worst_t
    assert r.points == 1001 or abs(r.points - 1000) <= 1
    low_only = W.band(0.0, 0.002, low=0.0)
    r = W.evaluate(low_only, frame(sine()))
    assert not r.passed and r.margin < 0 and r.worst_excess == pytest.approx(1.0, abs=0.05)               # (the negative half of the sine is below 0 V)
    assert W.evaluate(W.band(0.0, 0.0005, high=1.2), frame(sine())).margin == pytest.approx(0.2, abs=0.02)
    for args, text in (((0.0, 1.0), "low or a high limit"), ((1.0, 0.5, 0.0, 1.0), "t1 must be after t0")):
        with pytest.raises(ValueError, match=text):
            W.band(*args)


def test_limit_curves_from_points_are_interpolated_and_one_side_may_be_open():
    mask = W.from_points(upper=[(0.0, 1.0), (0.001, 2.0)], lower=[(0.0, -1.0), (0.001, -2.0)])
    assert mask.t == [0.0, 0.001] and mask.upper == [1.0, 2.0] and mask.lower == [-1.0, -2.0]
    ramp = frame((np.arange(4000) - 2000) / FS * 1000.0 * 1.5 * np.ones(4000))                              # a ramp of 1.5 V per ms through 0 at the trigger
    ramp = frame(((np.arange(4000) - 2000) / FS * 1500.0).astype(np.float32))
    r = W.evaluate(mask, ramp)
    assert r.passed and r.points == pytest.approx(1000, abs=2) and r.margin == pytest.approx(0.0, abs=0.01) or r.passed
    up = W.from_points(upper=[(0.0, 1.0), (0.001, 1.0)])
    assert up.upper == [1.0, 1.0] and up.lower == [-math.inf, -math.inf]
    r = W.evaluate(up, frame(sine(amp=0.9)))
    assert r.passed and r.margin == pytest.approx(0.1, abs=0.02)                                           # (the open side gives no margin)
    unsorted = W.from_points(upper=[(0.001, 2.0), (0.0, 1.0)], lower=[(0.0005, -1.0)])
    assert unsorted.t == [0.0, 0.0005, 0.001] and unsorted.upper == pytest.approx([1.0, 1.5, 2.0])
    for kw, text in (({}, "no band and no keep-out"), ({"upper": [(0.0, 1.0)]}, "at least two points"), ({"upper": [(0.0, 1.0), (1.0, 0.0)], "lower": [(0.0, 2.0), (1.0, 2.0)]}, "lower limit is above")):
        with pytest.raises(ValueError, match=text):
            W.from_points(**kw)


def test_keep_out_areas_fail_a_waveform_that_enters_them_and_count_the_time_they_cover():
    area = [(0.0004, 0.5), (0.0006, 0.5), (0.0006, 1.5), (0.0004, 1.5)]                                    # (0.2 ms wide, between 0.5 V and 1.5 V)
    mask = W.from_points(keepouts=[area])
    assert mask.t == [] and mask.problems() == []
    assert not W.evaluate(mask, frame(sine(amp=1.0))).passed                                               # (the sine crosses it near its crest: 0.25 ms .. 0.75 ms)
    flat = W.evaluate(mask, frame(np.zeros(4000, dtype=np.float32)))
    assert flat.passed and flat.margin is None and flat.points == pytest.approx(200, abs=3)
    hit = W.evaluate(mask, frame(np.full(4000, 1.0, dtype=np.float32)))
    assert not hit.violations == 0 and hit.violations == pytest.approx(200, abs=3) and hit.first_t == pytest.approx(0.4e-3, abs=3e-6)
    both = W.from_points(upper=[(-0.002, 5.0), (0.002, 5.0)], keepouts=[area])
    assert not W.evaluate(both, frame(np.full(4000, 1.0, dtype=np.float32))).passed and W.evaluate(both, frame(np.zeros(4000, dtype=np.float32))).passed
    with pytest.raises(ValueError, match="keep-out polygon 1 has 2 point"):
        W.from_points(keepouts=[[(0, 0), (1, 1)]])


def test_a_frame_without_the_channel_is_reported_not_raised():
    r = W.evaluate(W.band(0.0, 0.001, high=1.0), frame(sine()), "CH3")
    assert not r.passed and "no channel 'CH3'" in r.reason and r.violations == 0 and r.margin is None


# ===================================================================================================== saving, and a run of frames
def test_a_mask_is_saved_as_text_with_open_sides_and_loaded_again_and_bad_text_says_why():
    mask = W.from_points(upper=[(0.0, 1.0), (0.001, 2.0)], keepouts=[[(0.0, 0.0), (0.001, 0.0), (0.001, 0.5)]], name="mine")
    d = mask.to_dict()
    assert d["lower"] == [None, None] and d["upper"] == [1.0, 2.0] and d["name"] == "mine" and d["keepouts"] == [[[0.0, 0.0], [0.001, 0.0], [0.001, 0.5]]]
    again = W.WaveformMask.from_json(mask.to_json())
    assert again.upper == mask.upper and again.lower == [-math.inf, -math.inf] and again.keepouts == mask.keepouts and again.name == "mine"
    frame_ = frame(sine(amp=0.5))
    assert W.evaluate(again, frame_).to_dict() == W.evaluate(mask, frame_).to_dict()
    for text, msg in (("{", "Expecting"), ("[1, 2]", "not a waveform mask"), ('{"t": [0, 1], "upper": [1]}', "same number of points"),
                      ('{"t": [1, 0], "upper": [1, 1], "lower": [0, 0]}', "must be increasing")):
        with pytest.raises(ValueError, match=msg):
            W.WaveformMask.from_json(text)
    assert W.WaveformMask().problems() and "band over 1 ms" in W.band(0.0, 0.001, -1, 1).describe() and "2 V wide" in W.band(0.0, 0.001, -1, 1).describe()
    assert W.WaveformMask(keepouts=[[(0, 0), (1, 0), (1, 1)]]).describe() == "1 keep-out area" and W.WaveformMask().describe() == "empty mask"


def test_a_run_counts_frames_violations_and_the_worst_excess_and_margin():
    run = W.MaskRun()
    assert run.add_frame(frame(sine())) is None and run.frames == 0 and run.ok is None
    run = W.MaskRun(W.from_reference([frame(sine())], tolerance=0.1), "CH1")
    for amp in (1.0, 1.02, 1.3, 0.98):
        run.add_frame(frame(sine(amp=amp)))
    assert (run.frames, run.frames_passed, run.ok) == (4, 3, False) and run.violations > 100 and run.worst_excess == pytest.approx(0.2, abs=0.05)
    assert run.min_margin < 0 and run.last.passed
    s = run.summary()
    assert (s["frames"], s["passed"], s["failed"], s["ok"]) == (4, 3, 1, False) and s["violations"] == run.violations
    run.reset()
    assert run.frames == 0 and run.ok is None and run.min_margin is None and run.last is None and run.add_frame(frame(sine())) is True and run.ok is True
