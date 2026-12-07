"""Eye diagram analysis (app/analysis/eye.py): the two levels, the edges, the clock recovered from them, the folding, the density and its
measurements - on synthetic NRZ data whose edges, noise, jitter and bit rate are known. No Qt, no hardware."""
import numpy as np
import pytest

from app.analysis import eye as E
from app.devices.scope import ScopeFrame

BR = 1e6                 # bits per second
FS = 40e6                # 40 samples per bit


def nrz(n_bits=300, spb=40.0, rise_ui=0.2, noise=0.0, jitter_ui=0.0, low=0.0, high=1.0, seed=1, bits=None, rate_error=0.0, offset_ui=0.37):
    """Random NRZ volts: ``spb`` samples per bit, linear edges ``rise_ui`` long, Gaussian noise (volts) and edge jitter (unit intervals), the
    first edge ``offset_ui`` into the frame, every bit ``rate_error`` longer than 1 / BR."""
    rng = np.random.default_rng(seed)
    bits = rng.integers(0, 2, n_bits) if bits is None else np.asarray(bits)
    n = int(len(bits) * spb)
    t = np.arange(n) / spb                                                        # in nominal bit times
    v = np.full(n, low + (high - low) * float(bits[0]))
    for k in np.nonzero(np.diff(bits) != 0)[0] + 1:
        te = (k + offset_ui) * (1.0 + rate_error) + rng.normal(0.0, jitter_ui)
        v += (high - low) * float(bits[k] - bits[k - 1]) * np.clip((t - te) / rise_ui + 0.5, 0.0, 1.0)
    return v + rng.normal(0.0, noise, n) if noise else v


def eye_of(seeds=range(1, 6), **kw) -> E.EyeAccumulator:
    acc = E.EyeAccumulator(span=2, x_bins=120, y_bins=100)
    for s in seeds:
        acc.add_frame(nrz(400, seed=s, offset_ui=0.1 + 0.17 * s, **kw), FS, 0, BR)
    return acc


def scope_frame(v, fs=FS, trigger_index=0, **kw):
    return ScopeFrame(t_ns=0, sample_rate=fs, trigger_index=trigger_index, channels={"CH1": np.asarray(v, dtype=np.float32)}, **kw)


# ================================================================================================= levels and edges
def test_the_two_rails_are_found_through_noise_and_a_flat_signal_is_refused():
    low, high = E.levels(nrz(noise=0.02, low=-0.5, high=2.5))
    assert low == pytest.approx(-0.5, abs=0.03) and high == pytest.approx(2.5, abs=0.03)
    with pytest.raises(E.EyeError, match="flat"):
        E.levels(np.full(200, 1.2))
    with pytest.raises(E.EyeError, match="too few"):
        E.levels(np.zeros(3))


def test_every_edge_is_found_once_at_its_true_time_and_noise_on_a_rail_makes_none():
    bits = [0, 1, 1, 0, 0, 0, 1, 0, 1, 1, 0, 0] * 15
    v = nrz(bits=bits, noise=0.03)
    edges = E.edge_times(v, FS, 0.0, 1.0)
    assert len(edges) == int(np.sum(np.diff(bits) != 0))
    assert np.allclose(np.mod(edges * BR, 1.0), 0.37, atol=0.02)                      # (the generator put them at k + 0.37 bit times)
    assert len(E.edge_times(np.full(100, 0.5) + np.random.default_rng(2).normal(0, 0.01, 100), FS, 0.0, 1.0)) == 0


# ================================================================================================= clock recovery
def test_the_unit_interval_comes_from_the_edges_or_from_a_bit_rate_and_is_fitted():
    edges = E.edge_times(nrz(300, seed=3), FS, 0.0, 1.0)
    ui, phase, lock = E.clock_from_edges(edges)
    assert ui == pytest.approx(1e-6, rel=0.003) and lock > 0.95
    assert min(abs((phase * BR) % 1.0 - 0.37), abs((phase * BR) % 1.0 - 0.37 - 1.0)) < 0.03
    ui2, _p, _l = E.clock_from_edges(edges, hint=1.03e-6)                                 # a bit rate 3 % off: the fit finds the real one
    assert ui2 == pytest.approx(1e-6, rel=0.003)
    assert E.clock_from_edges(edges, hint=0.37e-6)[2] < E.MIN_LOCK                      # a rate that does not fit the edges
    with pytest.raises(E.EyeError, match="only 2 edge"):
        E.clock_from_edges(edges[:2])


def test_a_transmitter_that_is_a_little_off_frequency_still_gives_a_still_eye():
    acc = E.EyeAccumulator(x_bins=120, y_bins=100)
    acc.add_frame(nrz(500, seed=5, rate_error=0.02), FS, 0, BR)                         # the bits last 2 % longer than the 1 us given
    m = acc.metrics()
    assert m["bit_rate"] == pytest.approx(BR / 1.02, rel=0.005) and m["eye_height_v"] > 0.85 and m["eye_width_ui"] > 0.85


def test_the_bit_rate_is_found_without_being_given_and_a_wrong_one_is_refused():
    acc = E.EyeAccumulator()
    acc.add_frame(nrz(seed=4), FS, 0, None)
    assert acc.bit_rate == pytest.approx(BR, rel=0.01)
    with pytest.raises(E.EyeError, match="bit rate given does not fit"):
        E.EyeAccumulator().add_frame(nrz(seed=4), FS, 0, 0.37e6)
    acc = E.EyeAccumulator()
    acc.add_frame(square(), 1e6, 0, None)                                                # a 1 kHz square wave: a bit is half a period, 0.5 ms
    assert not acc.clock and acc.unit_interval == pytest.approx(0.5e-3, rel=0.01) and acc.bit_rate == pytest.approx(2000.0, rel=0.01)


def square(period_samples=1000, n=10000, low=0.0, high=3.3, noise=0.0, seed=1):
    """A square wave sampled at 1 MS/s (1 kHz with the default 1000 samples per period)."""
    v = np.where((np.arange(n) // (period_samples // 2)) % 2 == 0, low, high).astype(np.float64)
    return v + np.random.default_rng(seed).normal(0.0, noise, n) if noise else v


def rows_near(acc: E.EyeAccumulator, volts: float) -> np.ndarray:
    """The density of the three rows around ``volts`` along the display."""
    i = int(np.argmin(np.abs(acc.y_centres() - volts)))
    return acc.image()[i - 1:i + 2, :].sum(axis=0)


def test_a_square_wave_shows_both_of_its_phases_so_that_its_edges_cross_in_an_x_like_the_eye_of_data():
    acc = E.EyeAccumulator(span=2, x_bins=120, y_bins=100)
    for k in range(4):
        acc.add_frame(square(high=1.0, noise=0.01, seed=k + 1)[k * 137:], 1e6, 0, None)
    m = acc.metrics()
    assert not acc.clock and m["clock"] == 0.0 and m["bit_rate"] == pytest.approx(2000.0, rel=0.01) and m["ui_s"] == pytest.approx(0.5e-3, rel=0.01)   # (a bit is half a period)
    xs = acc.x_centres()
    assert (rows_near(acc, 1.0) > 0).all() and (rows_near(acc, 0.0) > 0).all()            # both rails run across the whole display: high, low, high AND low, high, low
    assert peaks_near(acc, 0.5) == pytest.approx(0.5, abs=0.03) and peaks_near(acc, 1.5) == pytest.approx(1.5, abs=0.03)       # the edges cross at a quarter and three quarters ...
    prof = mid_profile(acc)
    assert 0.5 * (prof[np.abs(xs - 0.5) < 0.05].mean() + prof[np.abs(xs - 1.5) < 0.05].mean()) > 6 * prof[np.abs(xs - 1.0) < 0.05].mean()          # ... the eye is open in the middle
    assert m["eye_height_v"] > 0.9 and 0.9 < m["eye_width_ui"] <= 1.0 and 45 < m["crossing_pct"] < 55


def test_the_bit_rate_given_as_the_frequency_of_a_clock_folds_it_on_its_whole_period():
    acc = E.EyeAccumulator(span=2, x_bins=120, y_bins=100)
    for k in range(4):
        acc.add_frame(square(high=1.0, noise=0.01, seed=k + 1)[k * 137:], 1e6, 0, 1000.0)
    m = acc.metrics()
    assert acc.clock and m["clock"] == 1.0 and m["bit_rate"] == pytest.approx(1000.0, rel=0.01) and m["ui_s"] == pytest.approx(1e-3, rel=0.01)
    assert m["amplitude_v"] == pytest.approx(1.0, abs=0.05) and m["eye_height_v"] > 0.9 and m["lock"] > 0.95
    assert 0.4 < m["eye_width_ui"] <= 0.5 and 45 < m["crossing_pct"] < 55 and m["jitter_rms_ui"] < 0.01
    # half a period, a whole period, half a period: the rising edge of the clock is 0.5 in, the falling edge a half period later, the next rising edge at 1.5
    assert peaks_near(acc, 0.5) == pytest.approx(0.5, abs=0.03) and peaks_near(acc, 1.0) == pytest.approx(1.0, abs=0.03) and peaks_near(acc, 1.5) == pytest.approx(1.5, abs=0.03)
    xs, top, bottom = acc.x_centres(), rows_near(acc, 1.0), rows_near(acc, 0.0)
    assert top[np.abs(xs - 0.75) < 0.2].min() > 0 and bottom[np.abs(xs - 0.75) < 0.2].sum() == 0                          # (high between the rising edge at 0.5 and the falling edge at 1.0 ...)
    assert bottom[np.abs(xs - 1.25) < 0.2].min() > 0 and top[np.abs(xs - 1.25) < 0.2].sum() == 0                          # (... low from the falling edge to the next rising edge at 1.5)
    assert bottom[np.abs(xs - 0.25) < 0.2].min() > 0 and top[np.abs(xs - 0.25) < 0.2].sum() == 0                          # (and low in the half before the first rising edge)


def test_the_bit_rate_given_decides_between_the_period_and_the_bit_time_of_a_clock():
    sq = square()
    own = E.EyeAccumulator()
    own.add_frame(sq, 1e6, 0, 1000.0)                                                    # the clock's own rate: folded on the period
    assert own.clock and own.unit_interval == pytest.approx(1e-3, rel=0.01)
    twice = E.EyeAccumulator()
    twice.add_frame(sq, 1e6, 0, 2000.0)                                                  # twice that: the bit time, so data
    assert not twice.clock and twice.unit_interval == pytest.approx(0.5e-3, rel=0.01) and twice.metrics()["clock"] == 0.0 and twice.metrics()["eye_width_ui"] > 0.9
    near = E.EyeAccumulator()
    near.add_frame(sq, 1e6, 0, 1030.0)                                                   # a rate 3 % off still counts as the clock's own, and the fit finds the real one
    assert near.clock and near.unit_interval == pytest.approx(1e-3, rel=0.01)
    with pytest.raises(E.EyeError, match="does not fit"):
        E.EyeAccumulator().add_frame(sq, 1e6, 0, 370.0)
    few = E.EyeAccumulator()
    few.add_frame(square(n=2600), 1e6, 0, 1000.0)                                        # 2.6 periods, 5 edges - what a short frame of a real scope holds
    assert few.clock and few.unit_interval == pytest.approx(1e-3, rel=0.02)


def test_a_signal_that_turns_from_a_clock_into_data_starts_the_density_again_and_a_clock_has_no_mask():
    from app.analysis import eye_mask as M
    acc = E.EyeAccumulator(span=2, x_bins=120, y_bins=100, y_range=(-1.0, 4.3))
    acc.add_frame(square(), 1e6, 0, 1000.0)
    acc.add_frame(square(), 1e6, 0, 1000.0)
    assert acc.clock and acc.frames == 2
    with pytest.raises(E.EyeError, match="no bit eyes"):
        M.evaluate(acc, M.make("hexagon"))
    acc.add_frame(nrz(300, seed=2, high=3.3), FS, 0, BR)
    assert not acc.clock and acc.frames == 1 and acc.y_range == (-1.0, 4.3)               # (the picture of the clock was forgotten, the voltage range kept)
    assert M.evaluate(acc, M.make("hexagon")).mask == "hexagon"


def test_a_clock_is_recognised_by_gaps_that_are_all_alike_and_data_is_not():
    assert E.clock_gap(np.arange(3) * 0.5e-3) is None                                    # fewer than 4 edges
    assert E.clock_gap(np.arange(5) * 0.5e-3) == pytest.approx(0.5e-3) and E.clock_gap(np.arange(5) * 0.5e-3, 8) is None
    assert E.clock_gap(np.arange(12) * 0.5e-3, 8) == pytest.approx(0.5e-3)
    lopsided = np.cumsum(np.tile([0.2e-3, 0.8e-3], 8))
    assert E.clock_gap(lopsided) is None                                                 # (gaps of one and four bit times: data)
    assert E.clock_gap(np.cumsum(nrz(300, seed=3)[:0] if False else np.tile([0.5e-3, 0.5e-3, 1.0e-3, 0.5e-3], 4))) is None


# ================================================================================================= the eye
def test_a_clean_signal_gives_a_tall_wide_eye_with_the_crossings_at_a_quarter_and_three_quarters():
    acc = eye_of(noise=0.01, jitter_ui=0.01)
    m = acc.metrics()
    assert m["frames"] == 5 and m["bit_rate"] == pytest.approx(BR, rel=0.003) and m["ui_s"] == pytest.approx(1e-6, rel=0.003)
    assert m["amplitude_v"] == pytest.approx(1.0, abs=0.03) and m["low_v"] == pytest.approx(0.0, abs=0.03)
    assert m["eye_height_v"] > 0.85 and m["eye_width_ui"] > 0.85 and 0.004 < m["jitter_rms_ui"] < 0.02
    assert m["jitter_pp_ui"] > m["jitter_rms_ui"] and m["jitter_rms_s"] == pytest.approx(m["jitter_rms_ui"] * 1e-6, rel=0.01)
    assert 40 < m["crossing_pct"] < 60 and m["snr"] > 20 and m["lock"] > 0.9
    img, y = acc.image(), acc.y_centres()
    mid = int(np.argmin(np.abs(y - 0.5)))
    at = lambda x: img[mid - 1:mid + 2, int(x / 2 * acc.x_bins) - 2:int(x / 2 * acc.x_bins) + 3].sum()
    assert at(0.5) > 5 * at(1.0) and at(1.5) > 5 * at(1.0)                                  # the crossings at 0.5 and 1.5, the whole eye open in the middle
    top, bottom = img[int(np.argmin(np.abs(y - 1.0))), :].sum(), img[int(np.argmin(np.abs(y - 0.0))), :].sum()
    assert top > 0 and bottom > 0 and acc.x_centres()[0] == pytest.approx(2 / 240) and len(y) == 100


def mid_profile(acc: E.EyeAccumulator) -> np.ndarray:
    """The density along the display in a thin band at the middle voltage: it peaks where the traces cross."""
    img, y = acc.image(), acc.y_centres()
    mid = int(np.argmin(np.abs(y - 0.5)))
    return img[mid - 2:mid + 3, :].sum(axis=0)


def peaks_near(acc: E.EyeAccumulator, x: float, width: float = 0.12) -> float:
    """The x (unit intervals) of the strongest column of the mid-voltage band within ``width`` of ``x``."""
    xs, prof = acc.x_centres(), mid_profile(acc)
    sel = np.abs(xs - x) <= width
    return float(xs[sel][int(np.argmax(prof[sel]))])


def test_the_display_is_half_an_eye_a_whole_eye_and_half_an_eye_with_the_middle_of_the_eye_at_the_edges():
    acc = eye_of(noise=0.01, jitter_ui=0.01)                                            # 2 UI, centred by default
    assert acc.shift == 0.5 and acc.span == 2
    assert peaks_near(acc, 0.5) == pytest.approx(0.5, abs=0.03) and peaks_near(acc, 1.5) == pytest.approx(1.5, abs=0.03)
    prof, xs = mid_profile(acc), acc.x_centres()
    open_ = lambda x: prof[np.abs(xs - x) < 0.05].mean()
    crossing = 0.5 * (open_(0.5) + open_(1.5))
    assert crossing > 6 * open_(1.0) and crossing > 6 * open_(0.02) and crossing > 6 * open_(1.98)       # (the whole eye in the middle, a half at each edge)
    top = acc.image()[int(np.argmin(np.abs(acc.y_centres() - 1.0))), :]
    assert top.min() > 0                                                                   # (a rail runs across the whole display: the halves at the edges are drawn)


def test_the_old_layout_with_the_crossings_at_whole_numbers_is_still_there_and_one_ui_is_one_eye():
    old = E.EyeAccumulator(span=2, x_bins=120, y_bins=100, centered=False)
    for s in range(1, 6):
        old.add_frame(nrz(400, seed=s, offset_ui=0.1 + 0.17 * s, noise=0.01, jitter_ui=0.01), FS, 0, BR)
    assert old.shift == 0.0 and peaks_near(old, 1.0) == pytest.approx(1.0, abs=0.03)
    one = E.EyeAccumulator(span=1, x_bins=60, y_bins=100)
    for s in range(1, 6):
        one.add_frame(nrz(400, seed=s, offset_ui=0.1 + 0.17 * s, noise=0.01, jitter_ui=0.01), FS, 0, BR)
    assert one.shift == 0.0                                                                 # (one unit interval: the crossings at the edges, the eye in the middle)
    prof = mid_profile(one)
    assert prof[:3].mean() > 6 * prof[28:32].mean() and prof[-3:].mean() > 6 * prof[28:32].mean()
    three = E.EyeAccumulator(span=3, x_bins=180, y_bins=100)
    for s in range(1, 6):
        three.add_frame(nrz(400, seed=s, offset_ui=0.1 + 0.17 * s, noise=0.01, jitter_ui=0.01), FS, 0, BR)
    assert three.shift == 0.5 and [round(peaks_near(three, x), 1) for x in (0.5, 1.5, 2.5)] == [0.5, 1.5, 2.5]       # (half, two whole eyes, half)


def test_the_measurements_do_not_depend_on_where_the_display_starts():
    a = eye_of(noise=0.02, jitter_ui=0.02)
    b = E.EyeAccumulator(span=2, x_bins=120, y_bins=100, centered=False)
    for s in range(1, 6):
        b.add_frame(nrz(400, seed=s, offset_ui=0.1 + 0.17 * s, noise=0.02, jitter_ui=0.02), FS, 0, BR)
    ma, mb = a.metrics(), b.metrics()
    for k in ("eye_height_v", "eye_width_ui", "jitter_rms_ui", "snr", "crossing_pct", "amplitude_v"):
        assert ma[k] == pytest.approx(mb[k], rel=1e-9), k
    assert a.counts.sum() == pytest.approx(b.counts.sum())                                  # (the same samples, drawn half a unit interval apart)
    assert np.allclose(np.roll(b.counts, 30, axis=1), a.counts)                             # 30 of 120 columns = 0.5 UI


def test_noise_and_jitter_close_the_eye():
    clean, bad = eye_of(noise=0.01, jitter_ui=0.01).metrics(), eye_of(noise=0.12, jitter_ui=0.08).metrics()
    assert bad["eye_height_v"] < clean["eye_height_v"] - 0.3 and bad["eye_width_ui"] < clean["eye_width_ui"] - 0.3
    assert bad["jitter_rms_ui"] == pytest.approx(0.08, abs=0.03) and bad["snr"] < clean["snr"] / 3


def test_the_trigger_position_does_not_change_the_eye_and_a_coarse_sampling_is_drawn_as_lines():
    a, b = E.EyeAccumulator(x_bins=60, y_bins=50), E.EyeAccumulator(x_bins=60, y_bins=50)
    v = nrz(300, seed=6, noise=0.01)
    a.add_frame(v, FS, 0, BR)
    b.add_frame(v, FS, 4321, BR)
    assert a.metrics()["eye_height_v"] == pytest.approx(b.metrics()["eye_height_v"], abs=0.03)
    coarse = E.EyeAccumulator(x_bins=60, y_bins=50)
    coarse.add_frame(nrz(400, spb=4.0, seed=7), 4e6, 0, BR)                              # 4 samples per bit
    assert (coarse.counts.sum(axis=0) > 0).mean() > 0.95                                  # (interpolated: no empty columns)


# ================================================================================================= state of the accumulator
def test_persistence_fades_older_frames_and_clear_forgets_everything():
    fading, keeping = E.EyeAccumulator(decay=0.5), E.EyeAccumulator(decay=1.0)
    for s in (1, 2, 3, 4):
        for acc in (fading, keeping):
            acc.add_frame(nrz(300, seed=s), FS, 0, BR)
    assert fading.counts.sum() < 0.7 * keeping.counts.sum()
    keeping.clear()
    assert keeping.counts.sum() == 0 and keeping.frames == 0 and keeping.y_range is None and keeping.metrics() == {}


def test_the_voltage_range_follows_the_signal_until_it_is_fixed():
    acc = E.EyeAccumulator()
    acc.add_frame(nrz(300, seed=1), FS, 0, BR)
    first = acc.y_range
    assert first[0] < 0.0 and first[1] > 1.0
    acc.add_frame(nrz(300, seed=1, high=4.0), FS, 0, BR)                                  # three times the size: a new scale, the density restarts
    assert acc.y_range[1] - acc.y_range[0] > 2.5 * (first[1] - first[0]) and acc.frames == 2
    fixed = E.EyeAccumulator(y_range=(-1.0, 2.0))
    fixed.add_frame(nrz(300, seed=1), FS, 0, BR)
    fixed.add_frame(nrz(300, seed=1, high=4.0), FS, 0, BR)
    assert fixed.y_range == (-1.0, 2.0)


def test_frames_that_cannot_make_an_eye_say_why():
    acc = E.EyeAccumulator()
    with pytest.raises(E.EyeError, match="flat"):
        acc.add_frame(np.full(500, 1.2), FS)
    step = np.r_[np.zeros(2000), np.ones(2000)]
    with pytest.raises(E.EyeError, match="edge"):
        acc.add_frame(step, FS)
    assert not acc.try_add(step, FS) and acc.skipped == 1 and "edge" in acc.last_error and acc.frames == 0 and acc.metrics() == {}
    assert acc.try_add(nrz(300), FS, 0, BR) and acc.last_error == "" and acc.frames == 1


# ================================================================================================= scope frames
def test_compute_eye_takes_scope_frames_and_says_what_is_wrong_with_the_rest():
    frames = [scope_frame(nrz(300, seed=s)) for s in (1, 2, 3)]
    eye = E.compute_eye(frames, "CH1", bit_rate=BR)
    assert eye.frames == 3 and eye.bit_rate == pytest.approx(BR, rel=0.003)
    assert E.compute_eye(frames, "CH1").frames == 3                                        # (the bit rate found)
    with pytest.raises(E.EyeError, match="no channel 'CH9'.*CH1"):
        E.compute_eye(frames, "CH9")
    with pytest.raises(E.EyeError, match="peak-detect"):
        E.compute_eye([scope_frame(nrz(300), peak=True)], "CH1")
    with pytest.raises(E.EyeError, match="roll"):
        E.compute_eye([scope_frame(nrz(300), roll=True)], "CH1")
    with pytest.raises(E.EyeError, match="no frames"):
        E.compute_eye([], "CH1")
    with pytest.raises(E.EyeError, match="does not fit"):
        E.compute_eye(frames, "CH1", bit_rate=0.37e6)
    mixed = E.compute_eye([scope_frame(np.ones(500)), *frames], "CH1")
    assert mixed.frames == 3 and mixed.skipped == 1
