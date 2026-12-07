import numpy as np

from app.analysis.histogram import current_histogram
from app.storage.power_stream import PowerStream

RATE = 100_000.0
DT = 1e9 / RATE


def stream_of(x, retention_s=300.0):
    s = PowerStream("p", "P", RATE, retention_s=retention_s)
    s.begin_run(0)
    for pos in range(0, len(x), 10_000):
        s.append(x[pos:pos + 10_000], None, int(pos * DT))
    return s


def test_raw_histogram_is_exact_for_two_levels():
    x = np.concatenate([np.full(100_000, 10.0), np.full(100_000, 100.0)]).astype(np.float32)
    s = stream_of(x)
    h = current_histogram(s, 0, 2e9 - DT, n_cols=20, n_bins=50, y_lo=0.0, y_hi=125.0)
    assert h.exact and h.source == "raw samples"
    assert np.allclose(h.percent.sum(axis=1), 100.0, atol=1e-4)
    b_low = int(10.0 / 125.0 * 50)
    b_high = int(100.0 / 125.0 * 50)
    assert (h.percent[:9, b_low] > 99.9).all() and (h.percent[11:, b_high] > 99.9).all()
    assert h.n_samples >= 199_990


def test_raw_histogram_matches_numpy_histogram2d():
    rng = np.random.default_rng(0)
    x = (50 + 20 * rng.standard_normal(400_000)).astype(np.float32).clip(0, 120)
    s = stream_of(x)
    h = current_histogram(s, 0, 4e9 - DT, n_cols=8, n_bins=24, y_lo=0.0, y_hi=120.0)
    # reference: assign each sample to the column given by the same index edges
    edges = np.rint(np.linspace(0, 4e9 - DT, 9) / DT).astype(int)
    ref = np.zeros((8, 24))
    for c in range(8):
        seg = x[edges[c]:edges[c + 1]]
        ref[c] = np.histogram(seg, bins=24, range=(0, 120))[0]
    ref = ref / ref.sum(axis=1, keepdims=True) * 100
    assert np.abs(h.percent - ref).max() < 0.05          # up to the edge sample at bin borders


def test_long_window_uses_blocks_but_a_single_sample_spike_still_shows():
    x = np.full(2_000_000, 5.0, np.float32)
    x[1_234_567] = 90.0
    s = stream_of(x)
    h = current_histogram(s, 0, 20e9 - DT, n_cols=20, n_bins=40, y_lo=0.0, y_hi=100.0, raw_limit=100_000)
    assert not h.exact and "blocks" in h.source
    spike_col = int(1_234_567 / 2_000_000 * 20)
    b_spike = int(90.0 / 100.0 * 40)
    assert h.percent[spike_col, b_spike] > 0.0                       # visible although the block mean is ~6 uA
    other = [c for c in range(20) if c != spike_col]
    assert (h.percent[other, b_spike] == 0).all()                    # and nowhere else
    assert h.percent[spike_col, int(5 / 100 * 40)] > 90.0            # baseline still dominates its column


def test_log_axis_and_auto_range_cover_all_samples():
    x = np.concatenate([np.full(50_000, 0.02), np.full(50_000, 8000.0)]).astype(np.float32)
    s = stream_of(x)
    h = current_histogram(s, 0, 1e9 - DT, n_cols=10, n_bins=30, log=True)
    assert h.log and h.y_edges[0] <= 0.02 * 1.01 and h.y_edges[-1] >= 8000.0 * 0.99
    assert np.allclose(h.percent.sum(axis=1), 100.0, atol=1e-3)
    assert h.percent[0].argmax() < h.percent[-1].argmax()            # low current first, high current later


def test_gaps_and_empty_windows():
    x = np.full(100_000, 7.0, np.float32)
    s = stream_of(x)
    assert current_histogram(s, 5e9, 6e9) is None                    # nothing there
    s.append_gap(50_000, int(1e9))
    s.append(np.full(50_000, 9.0, np.float32), None, int(1.5e9))
    h = current_histogram(s, 0, 2e9 - DT, n_cols=10, n_bins=20, y_lo=0.0, y_hi=10.0)
    assert abs(h.n_samples - 150_000) <= 2                              # the 50,000 lost samples are not binned
