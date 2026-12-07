import numpy as np
import pytest

from app.analysis.compare import WindowSpec, compare_windows
from app.analysis.correlate import Ref, correlate
from app.analysis.external import ExternalEventListener, import_events_csv
from app.analysis.logic import find_edges
from app.analysis.peaks import find_peaks, suggest_threshold
from app.analysis.rules import PatternRule, RuleEngine
from app.analysis.segments import ACTIVE, otsu_log_threshold, segment_activity
from app.core.clock import SessionClock
from app.core.events import EventStore
from app.storage.log_store import LogStore, LogView
from app.storage.power_stream import PowerStream

RATE = 100_000.0
DT = 1e9 / RATE


def build_stream(x, logic=None, *, retention_s=300.0, chunk=9973, t0=0):
    s = PowerStream("p", "P", RATE, retention_s=retention_s, with_logic=logic is not None)
    s.begin_run(t0)
    for pos in range(0, len(x), chunk):
        s.append(x[pos:pos + chunk], logic[pos:pos + chunk] if logic is not None else None, int(t0 + pos * DT))
    return s


def duty_signal(n, *, sleep=3.0, active=5000.0, period=40_000, width=2_000, seed=0, offset=7_000):
    rng = np.random.default_rng(seed)
    x = (sleep + rng.normal(0, 0.1, n)).astype(np.float32)
    starts = list(range(offset, n - width, period))
    for st in starts:
        x[st:st + width] = active + rng.normal(0, 50, width)
    return x, starts


# ------------------------------------------------------------------ peaks
def test_find_peaks_matches_bruteforce_exactly():
    n = 3_000_000
    x, starts = duty_signal(n, seed=1)
    x[1_234_567] = 90_000.0                      # a single-sample spike
    s = build_stream(x)
    t0, t1 = s.time_range()
    thr = 1000.0
    peaks = find_peaks(s, t0, t1, thr)
    m = x > thr
    d = np.diff(m.astype(np.int8), prepend=0, append=0)
    ref = list(zip(np.flatnonzero(d == 1), np.flatnonzero(d == -1)))
    assert [(p.start_idx, p.end_idx) for p in peaks] == [(int(a), int(b)) for a, b in ref]
    assert all(p.exact for p in peaks)
    spike = [p for p in peaks if p.start_idx == 1_234_567][0]
    assert spike.peak_ua == pytest.approx(90_000.0) and spike.end_idx - spike.start_idx == 1
    p0 = peaks[0]
    seg = x[p0.start_idx:p0.end_idx].astype(np.float64)
    assert p0.mean_ua == pytest.approx(seg.mean(), rel=1e-9)
    assert p0.charge_uc == pytest.approx(seg.sum() / RATE, rel=1e-9)         # uA * s = uC
    assert p0.duration_s == pytest.approx(len(seg) / RATE)
    assert p0.t_start_ns == pytest.approx(p0.start_idx * DT, abs=25_000)


def test_find_peaks_merge_gap_and_min_duration():
    x = np.full(200_000, 2.0, np.float32)
    x[1000:1100] = 500
    x[1200:1300] = 500          # 100-sample gap to the previous burst
    x[50_000:50_005] = 500      # 5 samples = 50 us
    s = build_stream(x)
    t0, t1 = s.time_range()
    assert len(find_peaks(s, t0, t1, 100.0)) == 3
    assert len(find_peaks(s, t0, t1, 100.0, min_gap_s=0.002)) == 2          # first two merge (gap 1 ms)
    assert len(find_peaks(s, t0, t1, 100.0, min_gap_s=0.002, min_duration_s=0.0002)) == 1   # 50 us burst dropped


def test_peak_search_skips_blocks_instead_of_scanning_everything():
    n = 4_000_000
    x = np.full(n, 3.0, np.float32)
    x[3_000_000:3_000_010] = 800
    s = build_stream(x)
    reads = {"raw": 0}
    orig = s.read_raw_idx

    def counting(a, b):
        reads["raw"] += b - a
        return orig(a, b)

    s.read_raw_idx = counting
    t0, t1 = s.time_range()
    peaks = find_peaks(s, t0, t1, 100.0)
    assert len(peaks) == 1
    assert reads["raw"] < 20_000                 # a few 64-sample blocks, not 4 M samples


def test_peak_search_on_trimmed_live_buffer_flags_block_resolution():
    n = 1_500_000
    x = np.full(n, 3.0, np.float32)
    x[100_000:100_200] = 900                    # early burst: raw will be trimmed away
    x[1_450_000:1_450_100] = 900
    s = build_stream(x, retention_s=5.0)        # raw ring = 500 k samples
    assert s.raw.start > 100_000
    t0, t1 = s.time_range()
    peaks = find_peaks(s, 0, 1e12, 100.0)
    inexact = [p for p in peaks if not p.exact]
    exact = [p for p in peaks if p.exact]
    assert exact and exact[-1].start_idx == 1_450_000
    assert inexact and inexact[0].start_idx <= 100_000 + 64 and inexact[0].peak_ua == pytest.approx(900, rel=1e-3)


def test_suggest_threshold_lies_between_sleep_and_active():
    x, _ = duty_signal(2_000_000, seed=2)
    s = build_stream(x)
    thr = suggest_threshold(s, *s.time_range())
    assert 3.5 < thr < 5000


# --------------------------------------------------------------- segments
def test_sleep_active_segmentation_and_currents():
    n = 4_000_000
    x, starts = duty_signal(n, seed=3, sleep=3.0, active=5000.0, period=40_000, width=2_000)
    s = build_stream(x)
    res = segment_activity(s, *s.time_range())
    assert res.auto_threshold and res.clear_separation
    assert 3.0 < res.threshold_ua < 5000.0
    act = res.of(ACTIVE)
    assert len(act) == len(starts)
    for p, st in zip(act, starts):
        assert abs(p.start_idx - st) <= 128 and abs((p.end_idx - p.start_idx) - 2000) <= 256
    summary = dict(res.summary())
    assert summary["Sleep current (mean)"].value == pytest.approx(3.0, rel=0.02)
    assert summary["Active current (mean)"].value == pytest.approx(5000.0, rel=0.02)
    duty = 2000 / 40_000 * 100
    assert summary["Duty cycle (active)"].value == pytest.approx(duty, rel=0.1)
    # classification-dependent numbers are labelled estimated; the overall average is measured
    assert summary["Sleep current (mean)"].basis.value == "estimated"
    assert summary["Average current"].basis.value == "measured"
    assert summary["Average current"].value == pytest.approx(float(x.mean()), rel=0.02)
    assert summary["Mean wake interval"].value == pytest.approx(40_000 / RATE, rel=0.01)


def test_single_level_signal_reports_no_clear_separation():
    x = (5.0 + np.random.default_rng(0).normal(0, 0.05, 500_000)).astype(np.float32)
    s = build_stream(x)
    res = segment_activity(s, *s.time_range())
    assert not res.clear_separation and not res.of(ACTIVE) and res.note


def test_zero_mean_idle_noise_like_a_real_unloaded_ppk2_is_not_split_into_sleep_and_active():
    """Real capture of an unloaded PPK2: mean 0.18 uA, std 0.24 uA, 28 % of samples negative."""
    x = (0.18 + np.random.default_rng(7).normal(0, 0.24, 2_000_000)).astype(np.float32)
    assert (x < 0).mean() > 0.2
    s = build_stream(x)
    res = segment_activity(s, *s.time_range())
    assert not res.clear_separation and not res.of(ACTIVE) and "No clear" in res.note


def test_user_threshold_is_respected():
    x, starts = duty_signal(1_000_000, seed=4)
    s = build_stream(x)
    res = segment_activity(s, *s.time_range(), threshold_ua=100.0)
    assert not res.auto_threshold and res.threshold_ua == 100.0 and len(res.of(ACTIVE)) == len(starts)


def test_otsu_helper():
    rng = np.random.default_rng(0)
    v = np.concatenate([rng.normal(3, .2, 1000), rng.normal(5000, 100, 1000)])
    thr, ratio = otsu_log_threshold(v)
    assert 4 < thr < 4000 and ratio > 100


# ------------------------------------------------------------------- logic
def test_edge_detection_matches_bruteforce_and_ignores_lost_samples():
    n = 2_000_000
    rng = np.random.default_rng(5)
    lg = np.zeros(n, np.uint8)
    # channel 0: sparse pulses; channel 1: 1 kHz clock; channel 2: dense random glitches
    for st in rng.integers(100, n - 500, 200):
        lg[st:st + int(rng.integers(1, 300))] |= 1
    lg |= (((np.arange(n) // 50) % 2).astype(np.uint8) << 1)
    gl = rng.integers(0, n - 5, 3000)
    for g in gl:
        lg[g:g + 2] |= 4
    x = np.full(n, 10.0, np.float32)
    x[700_000:700_030] = np.nan                  # a lost stretch
    lg[700_000:700_030] = 0                      # gap fill carries logic 0 (as the stream does)
    s = build_stream(x, lg)
    t0, t1 = s.time_range()
    for ch in (0, 1, 2):
        res = find_edges(s, ch, t0, t1)
        bit = (lg >> ch) & 1
        d = np.flatnonzero(np.diff(bit.astype(np.int8)) != 0) + 1
        ok = np.isfinite(x)
        d = d[ok[d] & ok[d - 1]]
        assert [e.idx for e in res.edges] == [int(k) for k in d], f"channel {ch}"
        assert all(e.rising == bool(bit[e.idx]) for e in res.edges)
        assert res.unresolved_blocks == 0
    only_rising = find_edges(s, 0, t0, t1, falling=False)
    assert only_rising.edges and all(e.rising for e in only_rising.edges)


def test_edge_times_are_on_the_shared_timebase():
    n = 300_000
    lg = np.zeros(n, np.uint8)
    lg[100_000:100_500] = 1
    s = build_stream(np.full(n, 5.0, np.float32), lg, t0=2_000_000_000)
    res = find_edges(s, 0, *s.time_range())
    assert [e.rising for e in res.edges] == [True, False]
    assert res.edges[0].t_ns == pytest.approx(2_000_000_000 + 100_000 * DT, abs=1000)
    assert res.edges[1].t_ns - res.edges[0].t_ns == pytest.approx(500 * DT, abs=1000)


# ------------------------------------------------------------ log + rules
def make_log():
    log = LogStore(max_lines=1000)
    for i in range(400):
        log.append(1_000_000 * i, "u1" if i % 2 == 0 else "u2", f"line {i} {'ERROR boom' if i % 50 == 7 else 'ok'}")
    return log


def test_log_search_filter_and_identity():
    log = make_log()
    hits = log.search("error")
    assert len(hits) == 8 and all("ERROR" in log.get(int(s)).text for s in hits)
    assert len(log.search("error", case=True)) == 0
    assert len(log.search(r"line (1|2)\d\d ok", regex=True)) > 0
    only_u1 = log.search("line", source_ids=["u1"])
    assert len(only_u1) == 200 and all(log.get(int(s)).source_id == "u1" for s in only_u1)
    assert [log.get(s).text for s in log.nearest_rows(100_000_000, k=1)] == ["line 100 ok"]


def test_log_ring_trims_but_sequence_numbers_stay_valid():
    log = LogStore(max_lines=100)
    for i in range(250):
        log.append(i, "u", f"m{i}")
    assert log.start == 150 and log.end == 250
    assert log.get(149) is None and log.get(150).text == "m150" and log.get(249).text == "m249"
    assert len(log._text) <= 250


def test_log_view_incremental_refresh_and_trim():
    log = LogStore(max_lines=300)
    v = LogView(log)
    v.configure(None, "boom", False, False)
    for i in range(200):
        log.append(i, "u", "boom" if i % 10 == 0 else "ok")
    assert v.refresh() == (0, 20) and len(v) == 20
    for i in range(200, 400):
        log.append(i, "u", "boom" if i % 10 == 0 else "ok")
    removed, added = v.refresh()
    assert added == 20 and removed == 10 and len(v) == 30       # rows 0..99 fell off the ring
    assert log.get(v.seq_at(0)).t_ns >= log.start
    assert v.row_of_seq(v.seq_at(5)) == 5
    assert v.nearest_row(205) in range(len(v))
    bad = LogView(log)
    bad.configure(None, "(", True, False)
    assert bad.error and len(bad) == 0 or bad.refresh() == (0, 0)


def test_pattern_rules_make_events_live_and_offline():
    rules = [PatternRule("wake", r"wake #(?P<k>\d+)", regex=True, color="#ff0"),
             PatternRule("tx", "TX start", source_ids=["u2"])]
    eng = RuleEngine(rules)
    evs = eng.apply("u1", "APP: wake #12", 5)
    assert len(evs) == 1 and evs[0].label == "wake" and evs[0].data["groups"] == {"k": "12"}
    assert eng.apply("u1", "RADIO: TX start", 6) == []            # rule restricted to u2
    assert len(eng.apply("u2", "RADIO: TX start", 6)) == 1
    log = LogStore()
    for i in range(10):
        log.append(i * 10, "u1", f"APP: wake #{i}")
    assert len(eng.scan(log)) == 10
    assert RuleEngine([PatternRule("bad", "(", regex=True)]).apply("u", "x", 0) == []     # bad regex ignored


# ------------------------------------------------------ correlate / compare
def test_correlation_ties_edges_peaks_and_uart_together():
    n = 400_000
    x = np.full(n, 3.0, np.float32)
    lg = np.zeros(n, np.uint8)
    for st in (50_000, 150_000, 250_000):
        x[st + 100:st + 600] = 4000.0          # current rises 1 ms after the GPIO edge
        lg[st:st + 700] = 1
    s = build_stream(x, lg)
    t0, t1 = s.time_range()
    edges = find_edges(s, 0, t0, t1, falling=False).edges
    peaks = find_peaks(s, t0, t1, 100.0)
    log = LogStore()
    for st in (50_000, 150_000, 250_000):
        log.append(int(st * DT) + 3_000_000, "u1", "APP: wake")
    rows = correlate([Ref(e.t_ns, "D0 rising", "edge") for e in edges], s, peaks, log,
                     pre_ns=500_000, post_ns=10_000_000)
    assert len(rows) == 3
    for r in rows:
        assert r.peak is not None and 0.9e6 < r.peak_dt_ns < 1.1e6          # current follows the edge by 1 ms
        assert r.window_max_ua == pytest.approx(4000.0)
        assert r.logs and abs(r.logs[0]["dt_ns"] - 3_000_000) < 1000         # UART line 3 ms after the edge


def test_compare_windows_across_two_recordings():
    a, _ = duty_signal(600_000, seed=1, active=5000.0)
    b, _ = duty_signal(600_000, seed=2, active=6000.0)
    sa, sb = build_stream(a), build_stream(b)
    cmp = compare_windows(WindowSpec("A", sa, *sa.time_range(), voltage_mv=3300, voltage_basis="set"),
                          WindowSpec("B", sb, *sb.time_range(), voltage_mv=3300, voltage_basis="set"))
    rows = {r.name: r for r in cmp.rows}
    assert rows["Mean"].b > rows["Mean"].a
    assert rows["Mean"].delta_pct == pytest.approx((rows["Mean"].b - rows["Mean"].a) / rows["Mean"].a * 100)
    assert rows["Max"].basis.value == "measured" and rows["Energy"].basis.value == "estimated"
    assert not cmp.duration_mismatch
    assert len(cmp.curve_a.t_rel_s) > 0 and cmp.curve_a.t_rel_s[0] >= 0


# --------------------------------------------------------------- external
def test_csv_event_import_with_alignment(tmp_path):
    p = tmp_path / "ev.csv"
    p.write_text("time_ms,label,channel,level\n10.5,start,D1,1\n20,stop,D1,0\n# comment\n30,note\n")
    evs = import_events_csv(p, time_unit="ms", offset_s=0.5)
    assert [e.t_ns for e in evs] == [510_500_000, 520_000_000, 530_000_000]
    assert evs[0].label == "start rising" and evs[1].label == "stop falling" and evs[2].label == "note"
    clock = SessionClock(0, 1_700_000_000_000_000_000)
    ev2 = import_events_csv_epoch(tmp_path, clock)
    assert ev2[0].t_ns == 2_000_000_000
    with pytest.raises(ValueError):
        (tmp_path / "bad.csv").write_text("x,y\n1,a\nnotnum,b\n")
        import_events_csv(tmp_path / "bad.csv")


def import_events_csv_epoch(tmp_path, clock):
    p = tmp_path / "epoch.csv"
    p.write_text("1700000002.0,sync\n")
    return import_events_csv(p, time_base="epoch", clock=clock)


def test_udp_event_listener_timestamps_on_arrival():
    import socket
    import time
    clock = SessionClock()
    store = EventStore()
    lst = ExternalEventListener(store, clock, port=0)
    lst.start()
    try:
        c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        t_before = clock.now()
        c.sendto(b"gpio,1", ("127.0.0.1", lst.port))
        c.sendto(b"gpio,0", ("127.0.0.1", lst.port))
        end = time.time() + 2
        while len(store) < 2 and time.time() < end:
            time.sleep(0.01)
        evs = store.all()
        assert [e.label for e in evs] == ["gpio rising", "gpio falling"]
        assert t_before <= evs[0].t_ns <= clock.now()
    finally:
        lst.stop()
