import numpy as np
import pytest

from app.core.ringarray import RingArray
from app.storage.pyramid import BLOCK_SIZES, decompose
from app.storage.power_stream import PowerStream

RATE = 100_000.0
DT = 1e9 / RATE


def make_stream(n=3_000_000, *, retention_s=60.0, gaps=(), seed=1, chunk=7777, logic=False):
    rng = np.random.default_rng(seed)
    x = (rng.gamma(2.0, 50.0, n)).astype(np.float32)
    for g0, g1 in gaps:
        x[g0:g1] = np.nan
    lg = rng.integers(0, 256, n).astype(np.uint8) if logic else None
    s = PowerStream("p", "P", RATE, retention_s=retention_s, with_logic=logic)
    s.begin_run(0)
    pos = 0
    while pos < n:
        m = min(chunk, n - pos)
        s.append(x[pos:pos + m], lg[pos:pos + m] if logic else None, int(1_000_000 + pos * DT))
        pos += m
    return s, x, lg


def test_ring_array_wraps_and_stays_bounded():
    r = RingArray(10, np.int32)
    r.append(np.arange(7, dtype=np.int32))
    r.append(np.arange(7, 15, dtype=np.int32))
    assert r.end == 15 and r.start == 5 and len(r.buf) == 10
    assert list(r.read(5, 15)) == list(range(5, 15))
    assert list(r.read(0, 8)) == [5, 6, 7]          # clipped to retained range
    r.append(np.arange(100, dtype=np.int32))        # larger than capacity
    assert list(r.read(r.start, r.end)) == list(range(90, 100))


def test_decompose_covers_range_exactly():
    rng = np.random.default_rng(0)
    for _ in range(300):
        i0 = int(rng.integers(0, 5_000_000))
        i1 = i0 + int(rng.integers(1, 12_000_000))
        pieces = decompose(i0, i1)
        covered = sorted((a, b) for _, a, b in pieces)
        pos = i0
        for a, b in covered:
            assert a == pos
            pos = b
        assert pos == i1
        for lvl, a, b in pieces:
            if lvl >= 0:
                assert a % BLOCK_SIZES[lvl] == 0 and b % BLOCK_SIZES[lvl] == 0
        assert len(pieces) <= 2 * 5 + 1


@pytest.mark.parametrize("gaps", [(), ((500_000, 520_000), (1_000_100, 1_000_130))])
def test_window_stats_match_numpy_exactly(gaps):
    s, x, _ = make_stream(2_500_000, retention_s=60.0, gaps=gaps)
    rng = np.random.default_rng(3)
    for _ in range(40):
        a = int(rng.integers(0, 2_400_000))
        b = a + int(rng.integers(1, 2_500_000 - a))
        t0 = 1_000_000 + a * DT
        t1 = 1_000_000 + (b - 1) * DT
        st = s.stats(t0, t1)
        ref = x[a:b]
        valid = ref[np.isfinite(ref)]
        assert st.n_total == b - a
        assert st.n_valid == len(valid)
        assert st.n_lost == (b - a) - len(valid)
        assert st.min_ua == pytest.approx(float(valid.min()), rel=1e-6)
        assert st.max_ua == pytest.approx(float(valid.max()), rel=1e-6)
        assert st.mean_ua == pytest.approx(float(valid.astype(np.float64).mean()), rel=1e-9)
        assert st.std_ua == pytest.approx(float(valid.astype(np.float64).std()), rel=1e-7)
        assert st.charge_uc == pytest.approx(float(valid.astype(np.float64).mean()) * len(valid) / RATE, rel=1e-9)


def test_energy_requires_voltage_and_is_flagged_estimated():
    s, x, _ = make_stream(300_000)
    t0, t1 = s.time_range()
    st = s.stats(t0, t1)
    assert st.energy_uj is None                       # no voltage known -> no energy
    st = s.stats(t0, t1, voltage_mv=3300.0, voltage_basis="assumed")
    assert st.energy_uj == pytest.approx(st.charge_uc * 3.3)
    names = dict(st.quantities())
    assert names["Energy"].basis.value == "estimated"
    assert names["Mean"].basis.value == "measured"
    assert names["Charge"].basis.value == "computed"


def test_envelope_preserves_peaks_and_never_mutates_raw():
    n = 4_000_000
    rng = np.random.default_rng(5)
    x2 = rng.gamma(2.0, 50.0, n).astype(np.float32)
    spikes = [123_457, 1_999_999, 3_141_592]        # 1-sample spikes: a mean decimator erases these
    for p in spikes:
        x2[p] = 90_000.0
    s = PowerStream("p", "P", RATE, retention_s=60.0)
    s.begin_run(0)
    for pos in range(0, n, 10_000):
        s.append(x2[pos:pos + 10_000], None, int(pos * DT))
    t0, t1 = s.time_range()
    before = s.read_raw_idx(s.raw.start, s.raw.end).copy()
    for width in (200, 1000, 4000):
        envs = s.query_envelope(t0, t1, width)
        assert len(envs) == 1
        e = envs[0]
        assert len(e.t_ns) <= width * 8 + 4          # bounded work for the UI
        assert np.nanmax(e.mx) == pytest.approx(90_000.0)
        assert np.nanmin(e.mn) == pytest.approx(float(np.nanmin(x2)), rel=1e-6)
        assert (np.diff(e.t_ns) > 0).all()
        # every planted spike is visible in the decimated max envelope
        for p in spikes:
            col = np.argmin(np.abs(e.t_ns - p * DT))
            assert e.mx[max(0, col - 1):col + 2].max() == pytest.approx(90_000.0)
    assert np.array_equal(s.read_raw_idx(s.raw.start, s.raw.end), before)   # display decimation left raw intact
    assert np.array_equal(before, x2[s.raw.start:s.raw.end])


def test_live_memory_is_bounded_but_overview_retained():
    n = 5_000_000                                      # 50 s at 100 kHz
    s, x, _ = make_stream(n, retention_s=5.0)           # raw ring holds 5 s
    assert s.raw.end == n and s.raw.start == n - 500_000
    assert len(s.raw.buf) == 500_000                    # fixed
    sizes_before = [len(a.buf) for lvl in s.levels for a in lvl.arrays.values()]
    t0 = 1_000_000.0
    t1 = 1_000_000 + (n - 1) * DT
    st = s.stats(t0, t1)
    ref = x.astype(np.float64)
    assert st.mean_ua == pytest.approx(ref.mean(), rel=1e-3)
    assert st.n_valid > 0.95 * n
    s.append(x[:1_000_000], None, int(1_000_000 + n * DT))
    assert [len(a.buf) for lvl in s.levels for a in lvl.arrays.values()] == sizes_before


def test_time_map_follows_anchors_and_drift():
    s = PowerStream("p", "P", RATE, retention_s=30.0)
    s.begin_run(0)
    drift = 1.0002                                      # device clock 200 ppm slow
    pos = 0
    for _ in range(2000):
        n = 1_000                                       # 10 ms chunks, as from a real USB read
        s.append(np.ones(n, np.float32), None, int(5_000_000 + pos * DT * drift))
        pos += n
    run = s.runs[0]
    for idx in (0, 50_000, 999_999, 1_999_999):
        t = float(run.index_to_time(idx, DT))
        assert abs(t - (5_000_000 + idx * DT * drift)) < 25_000      # within the 20 us anchor tolerance
    i = float(run.time_to_index(float(run.index_to_time(1_234_567, DT)), DT))
    assert abs(i - 1_234_567) < 1.0
    assert len(run.a_idx) < 400                         # sparse anchors, not one per chunk (2000 chunks)


def test_gap_insertion_keeps_grid_and_is_counted():
    s = PowerStream("p", "P", RATE, retention_s=30.0)
    s.begin_run(0)
    s.append(np.full(10_000, 10.0, np.float32), None, 0)
    s.append_gap(5_000, int(10_000 * DT))
    s.append(np.full(10_000, 20.0, np.float32), None, int(15_000 * DT))
    st = s.stats(0, 25_000 * DT)
    assert st.n_total == 25_000 and st.n_lost == 5_000
    assert st.mean_ua == pytest.approx(15.0)
    assert s.losses[-1].n_samples == 5_000 and s.losses[-1].exact


def test_runs_produce_separate_envelopes():
    s = PowerStream("p", "P", RATE, retention_s=30.0)
    s.begin_run(0)
    s.append(np.full(50_000, 5.0, np.float32), None, 0)
    s.begin_run(10_000_000_000, "reconnect")
    s.append(np.full(50_000, 7.0, np.float32), None, 10_000_000_000)
    envs = s.query_envelope(0, 11_000_000_000, 500)
    assert len(envs) == 2
    assert envs[0].t_ns[-1] < 1e9 < 10e9 <= envs[1].t_ns[0]
    st = s.stats(0, 11e9)
    assert st.mean_ua == pytest.approx(6.0)


def test_logic_columns_and_summary():
    s, x, lg = make_stream(400_000, logic=True)
    t0, t1 = s.time_range()
    cols = s.logic_columns(t0, t1, 500)
    assert len(cols) == 1
    c = cols[0]
    assert c["hi"].max() == 255 and c["lo"].min() == 0
