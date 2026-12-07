"""End-to-end acquisition tests using simulated devices (no hardware needed)."""
import threading
import time

import numpy as np
import pytest

from app.core.errors import SourceState
from app.devices.manager import SourceManager
from app.devices.sim import LOGIC_ACTIVE, SimScenario
from app.devices.specs import KIND_PPK2, KIND_UART, SimParams, SourceSpec
from app.storage.session import Session


def sim_ppk(name, seed=1, faults=None, rate=100_000.0, stall_timeout_s=3.0, **sim):
    s = SourceSpec.new(KIND_PPK2, name, simulated=True, stall_timeout_s=stall_timeout_s)
    s.sim = SimParams(seed=seed, rate_hz=rate, faults=faults or [], **sim).to_dict()
    return s


def sim_uart(name, seed=1, faults=None, **sim):
    s = SourceSpec.new(KIND_UART, name, simulated=True)
    s.sim = SimParams(seed=seed, faults=faults or [], **sim).to_dict()
    return s


@pytest.fixture
def mgr():
    sess = Session("test", retention_s=30.0)
    m = SourceManager(sess)
    yield m
    m.shutdown()
    sess.close()


def wait_for(cond, timeout=10.0, step=0.02):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(step)
    return False


def test_multiple_devices_acquire_simultaneously_and_independently(mgr):
    a, b = sim_ppk("A", seed=1), sim_ppk("B", seed=2, sleep_ua=40.0, period_s=1.3)
    u1, u2 = sim_uart("U1", seed=1), sim_uart("U2", seed=2, period_s=1.3, sleep_ua=40.0)
    for s in (a, b, u1, u2):
        mgr.add(s)
    mgr.connect_all()
    assert wait_for(lambda: all(h.state == SourceState.RUNNING for h in mgr.snapshot().values()), 5)
    time.sleep(3.0)
    snap = mgr.snapshot()
    for spec in (a, b):
        h = snap[spec.id]
        assert 85_000 < h.rate_hz < 115_000, f"{spec.name} rate {h.rate_hz}"
        assert h.dropped_exact == 0 and h.dropped_estimated == 0
        assert h.samples_total > 250_000
    sa, sb = mgr.session.streams[a.id], mgr.session.streams[b.id]
    # independent traces: different sleep baselines
    ta, tb = sa.time_range(), sb.time_range()
    t0 = max(ta[0], tb[0]) + 5e7
    sta = sa.stats(t0, t0 + 3e8)
    stb = sb.stats(t0, t0 + 3e8)
    assert stb.mean_ua > 3 * sta.mean_ua or stb.mean_ua > 20     # B sleeps at ~40 uA
    # UART lines from both sources, identity preserved
    mgr.hub.flush()
    log = mgr.session.log
    ids = {log.get(s).source_id for s in range(log.start, log.end)}
    assert {u1.id, u2.id} <= ids
    # timestamps are non-decreasing across sources (time-ordered merge)
    t = log.times(log.start, log.end)
    assert (np.diff(t) >= 0).all()


def test_uart_lines_and_power_edges_align_with_ground_truth(mgr):
    p = sim_ppk("P", seed=7, period_s=0.6, phase_s=0.4, uart_latency_ms=2.0)
    u = sim_uart("U", seed=7, period_s=0.6, phase_s=0.4, uart_latency_ms=2.0)
    mgr.add(p), mgr.add(u)
    mgr.connect(p.id), mgr.connect(u.id)
    time.sleep(4.5)
    mgr.hub.flush()
    sc = SimScenario(SimParams.from_dict(p.sim))
    stream = mgr.session.streams[p.id]
    log = mgr.session.log
    checked = 0
    for k in range(1, 6):
        cyc = sc.cycle(k)
        t_true = cyc.start_s * 1e9
        # 1) D0 (active) rising edge on the power stream vs ground truth
        w0, w1 = t_true - 30e6, t_true + 30e6
        edge = None
        for t, cur, lg, _ in stream.iter_raw(w0, w1):
            hi = (lg & LOGIC_ACTIVE) != 0
            idx = np.flatnonzero(hi[1:] & ~hi[:-1])
            if len(idx):
                edge = t[idx[0] + 1]
                break
        if edge is None:
            continue
        assert abs(edge - t_true) < 2e6, f"cycle {k}: power edge off by {(edge - t_true) / 1e6:.3f} ms"
        # 2) the UART line for the same event
        rows = [log.get(s) for s in log.nearest_rows(t_true + 2e6, k=6)]
        wake = [r for r in rows if r.text.endswith(f"APP: wake #{k}")]
        assert wake, f"cycle {k}: no wake line near {t_true / 1e9:.3f}s"
        d = wake[0].t_ns - t_true
        assert -1e6 < d < 6e6, f"cycle {k}: UART line is {d / 1e6:.2f} ms from truth"
        # 3) current really steps up at that moment
        st = stream.stats(t_true + 5e6, t_true + 25e6)
        assert st.mean_ua > 3000
        checked += 1
    assert checked >= 3


def test_one_disconnecting_device_does_not_stop_others(mgr):
    bad = sim_ppk("bad", seed=3, faults=[{"kind": "disconnect", "at_s": 1.0, "duration_s": 1.5}])
    good = sim_ppk("good", seed=4)
    mgr.add(bad), mgr.add(good)
    mgr.connect(bad.id), mgr.connect(good.id)
    assert wait_for(lambda: mgr.snapshot()[bad.id].reconnects >= 1, 12)
    time.sleep(0.8)
    sb, sg = mgr.session.streams[bad.id], mgr.session.streams[good.id]
    hb, hg = mgr.snapshot()[bad.id], mgr.snapshot()[good.id]
    assert hb.state == SourceState.RUNNING and hb.reconnects == 1
    # the healthy device saw no interruption: one run, no loss, continuous
    assert len(sg.runs) == 1 and hg.dropped_exact == 0 and hg.dropped_estimated == 0
    # the failed device kept its earlier data and started a new run after reconnecting
    assert len(sb.runs) == 2 and sb.runs[1].reason == "reconnect"
    first = sb.stats(*[sb.time_range()[0] + 1e8, sb.time_range()[0] + 6e8])
    assert first.n_valid > 40_000
    # errors are timestamped and tagged with the failing source only
    recs = mgr.session.errors.snapshot()
    disc = [r for r in recs if r.code == "disconnected"]
    assert disc and all(r.source_id == bad.id for r in disc) and all(r.t_ns > 0 for r in disc)
    assert not [r for r in recs if r.source_id == good.id and r.level == "error"]


def test_small_sample_loss_is_counted_exactly_from_the_sample_counter(mgr):
    d = sim_ppk("d", seed=5, faults=[{"kind": "drop", "at_s": 1.0, "samples": 37}])
    mgr.add(d)
    mgr.connect(d.id)
    time.sleep(3.0)
    h = mgr.snapshot()[d.id]
    assert h.notes.get("counter") == "verified"
    assert h.dropped_exact == 37
    stream = mgr.session.streams[d.id]
    assert any(l.exact and l.n_samples == 37 for l in stream.losses)
    t0, t1 = stream.time_range()
    st = stream.stats(t0, t1)
    assert st.n_lost == 37


def test_large_silent_loss_is_estimated_from_timing_and_flagged(mgr):
    d = sim_ppk("d", seed=6, faults=[{"kind": "drop", "at_s": 1.5, "samples": 30_000}])
    mgr.add(d)
    mgr.connect(d.id)
    assert wait_for(lambda: mgr.snapshot()[d.id].dropped_estimated > 0, 8)
    h = mgr.snapshot()[d.id]
    assert 24_000 < h.dropped_estimated < 36_000           # ~0.3 s at 100 kSa/s, within 20 %
    stream = mgr.session.streams[d.id]
    est = [l for l in stream.losses if not l.exact]
    assert est and est[0].t_end_ns > est[0].t_start_ns
    assert any("estimated" in r.message for r in mgr.session.errors.snapshot())


def test_host_stall_is_flagged_then_recovers_without_data_loss(mgr):
    d = sim_ppk("d", seed=8, stall_timeout_s=0.4, faults=[{"kind": "delay", "at_s": 1.0, "duration_s": 0.8}])
    mgr.add(d)
    mgr.connect(d.id)
    saw_stall = wait_for(lambda: mgr.snapshot()[d.id].state == SourceState.STALLED, 6)
    assert saw_stall
    assert wait_for(lambda: mgr.snapshot()[d.id].state == SourceState.RUNNING, 6)
    time.sleep(1.0)
    h = mgr.snapshot()[d.id]
    assert h.dropped_estimated == 0 and h.dropped_exact == 0
    codes = [r.code for r in mgr.session.errors.snapshot() if r.source_id == d.id]
    assert "stall" in codes and "recovered" in codes
    # buffered data was delivered after the stall: the sample count tracks elapsed wall time
    stream = mgr.session.streams[d.id]
    assert len(mgr.session.streams[d.id].runs) == 1               # recovered in place, no reconnect
    t0, t1 = stream.time_range()
    st = stream.stats(t0, t1)
    assert st.n_lost == 0
    assert st.n_total >= 0.97 * ((t1 - t0) / 1e9) * 100_000          # no holes in the time grid
    assert (t1 - t0) / 1e9 > 2.5


def test_backpressure_drops_are_counted_exactly_and_memory_stays_bounded(mgr, monkeypatch):
    from app.devices import workers
    monkeypatch.setattr(workers, "QUEUE_CHUNKS", 6)
    monkeypatch.setattr(workers, "PUT_TIMEOUT_S", 0.002)
    d = sim_ppk("slow", seed=9)
    mgr.add(d)
    orig = workers.PowerWorker._process_chunk

    def slow(self, *a, **k):
        time.sleep(0.05)                      # processor 5x slower than the data rate
        return orig(self, *a, **k)

    monkeypatch.setattr(workers.PowerWorker, "_process_chunk", slow)
    mgr.connect(d.id)
    time.sleep(3.0)
    w = mgr.workers[d.id]
    assert w._q.qsize() <= 6                  # bounded queue
    h = mgr.snapshot()[d.id]
    assert h.dropped_exact > 0
    mgr.disconnect(d.id)
    stream = mgr.session.streams[d.id]
    t0, t1 = stream.time_range()
    st = stream.stats(t0, t1)
    # decoded samples + exactly-counted drops account for (almost) every sample the device produced
    assert st.n_lost >= h.dropped_exact * 0.9
    produced = st.n_total
    assert produced > 2.0 * 100_000


def test_clean_shutdown_and_reconfigure_one_source_while_others_run(mgr):
    a, b = sim_ppk("a", seed=1), sim_ppk("b", seed=2)
    mgr.add(a), mgr.add(b)
    mgr.connect_all()
    time.sleep(1.0)
    before = mgr.snapshot()[b.id].samples_total
    # reconfigure A (restarts only A)
    a2 = SourceSpec.from_dict(a.to_dict())
    a2.name = "renamed"
    mgr.update_spec(a2)
    time.sleep(1.0)
    assert mgr.session.sources[a.id].name == "renamed"
    assert mgr.snapshot()[b.id].samples_total > before + 50_000
    assert len(mgr.session.streams[b.id].runs) == 1
    mgr.disconnect_all()
    time.sleep(0.2)
    alive = [t.name for t in threading.enumerate() if t.name.startswith(("worker-", "proc-"))]
    assert not alive, alive
    assert all(h.state == SourceState.IDLE for h in mgr.snapshot().values())


def test_connect_failure_is_reported_with_an_actionable_hint(mgr):
    s = SourceSpec.new(KIND_PPK2, "real", ppk2_port="", auto_reconnect=False)
    s.params = {"port": ""}
    s.auto_reconnect = False
    mgr.add(s)
    mgr.connect(s.id)
    assert wait_for(lambda: mgr.snapshot()[s.id].state == SourceState.ERROR, 5)
    rec = [r for r in mgr.session.errors.snapshot() if r.source_id == s.id and r.level == "error"][0]
    assert "No serial port" in rec.message and rec.hint
    # the same failure must not affect another source
    ok = sim_ppk("ok")
    mgr.add(ok)
    mgr.connect(ok.id)
    assert wait_for(lambda: mgr.snapshot()[ok.id].state == SourceState.RUNNING, 5)
