"""Edge cases across acquisition, storage and recording: consistent level snapshots under a live writer, queue-overflow
and sample-counter loss accounting, listener isolation, window-edge statistics, recorder manifest handling and
rollback, stall/unresponsive watchdog timing, and stream replacement during a recording."""
import json
import threading
import time

import numpy as np
import pytest

from app.analysis.histogram import current_histogram
from app.analysis.logic import find_edges
from app.analysis.peaks import find_peaks
from app.analysis.segments import segment_activity
from app.core.errors import ErrorLog, SourceHealth
from app.core.clock import SessionClock
from app.devices import manager as manager_mod
from app.devices.clock_sync import ClockMapper
from app.devices.manager import SourceManager
from app.devices.ppk2_decode import Calibration, Ppk2Decoder, encode_frames
from app.devices.workers import PowerWorker, _Conn
from app.storage import recording as rec_mod
from app.storage.power_stream import PowerStream
from app.storage.recording import Recorder, open_recording
from app.storage.session import Session

from test_acquisition import sim_ppk, sim_uart, wait_for

RATE = 100_000.0
DT = 1e9 / RATE


def test_analysis_on_a_live_ring_never_sees_misaligned_level_arrays():
    """Analysis running against a live, trimming ring never sees level arrays of differing lengths."""
    s = PowerStream("p", "P", RATE, retention_s=2.0, with_logic=True)
    s.begin_run(0)
    stop = threading.Event()
    rng = np.random.default_rng(0)

    def writer():
        pos = 0
        while not stop.is_set():
            x = np.where(rng.random(512) < 0.01, 500.0, 3.0).astype(np.float32)
            lg = (rng.random(512) < 0.5).astype(np.uint8)
            s.append(x, lg, int(pos * DT))
            pos += 512
            time.sleep(0.0005)

    t = threading.Thread(target=writer, daemon=True)
    t.start()
    errors = []
    try:
        time.sleep(2.5)                                             # ring is now full and trimming
        end = time.time() + 3.0
        while time.time() < end:
            lo, hi = s.time_range()
            try:
                find_edges(s, 0, lo, hi)
                segment_activity(s, lo, hi)
                find_peaks(s, lo, hi, 100.0)
                current_histogram(s, lo, hi, n_cols=30, n_bins=20, raw_limit=100_000)
            except Exception as exc:                                 # any ValueError from misaligned arrays
                errors.append(repr(exc))
    finally:
        stop.set()
        t.join()
    assert not errors, errors[:3]


def test_read_level_fields_is_a_consistent_snapshot():
    s = PowerStream("p", "P", RATE, retention_s=1.0)
    s.begin_run(0)
    s.append(np.ones(300_000, np.float32), None, 0)
    a, f = s.read_level_fields(0, ("mean", "mx", "n"), 0, 10**9)
    assert a >= 0 and len(f["mean"]) == len(f["mx"]) == len(f["n"]) > 0


def _worker_with(stream):
    spec = sim_ppk("w")
    health = SourceHealth(spec.id)
    return PowerWorker(spec, SessionClock(), ErrorLog(), health, stream), health


def test_queue_overflow_gap_is_not_counted_a_second_time_by_the_sample_counter():
    """Samples dropped upstream become exactly that many NaNs; the counter-gap check adds none on top."""
    cal = Calibration.ideal()
    stream = PowerStream("p", "P", RATE, retention_s=30.0)
    stream.begin_run(0)
    w, health = _worker_with(stream)
    conn = _Conn(Ppk2Decoder(cal, spike_filter=False), ClockMapper(RATE))
    frames, _ = encode_frames(np.full(8000, 50.0, np.float32), None, cal)
    f = np.frombuffer(frames, dtype="<u4")
    # learn the counter first (verification needs >= 512 consecutive samples)
    w._process_chunk(conn, 100_000_000, f[:2000].tobytes(), 2000, 0)
    assert conn.decoder.counter_status == "verified"
    # the reader drops samples 2000..2999 (1000 = 15*64 + 40 - not a multiple of 64) and reports gap_before
    w._process_chunk(conn, 200_000_000, f[3000:5000].tobytes(), 2000, 1000)
    assert stream.total_samples == 2000 + 1000 + 2000                  # no extra 40 samples
    assert [l.n_samples for l in stream.losses] == [1000]
    assert health.dropped_exact == 0                                    # (the reader counts queue drops, not the processor)
    # a real counter gap afterwards is still detected exactly
    w._process_chunk(conn, 300_000_000, f[5010:7000].tobytes(), 1990, 0)
    assert [l.n_samples for l in stream.losses] == [1000, 10]


def test_abandoned_processor_exits_without_touching_state():
    cal = Calibration.ideal()
    stream = PowerStream("p", "P", RATE, retention_s=5.0)
    stream.begin_run(0)
    w, _ = _worker_with(stream)
    conn = _Conn(Ppk2Decoder(cal), ClockMapper(RATE))
    conn.abandoned = True
    buf, _ = encode_frames(np.full(512, 5.0, np.float32), None, cal)
    conn.q.put((1_000_000, buf, 512, 0))
    th = threading.Thread(target=w._process_loop, args=(conn,))
    th.start()
    th.join(2.0)
    assert not th.is_alive() and stream.total_samples == 0 and conn.run_idx == 0


def test_listener_failure_does_not_break_acquisition_bookkeeping():
    """An exception in a listener does not escape stream.append."""
    class Bad:
        def on_run_begin(self, *a): raise RuntimeError("x")
        def on_samples(self, *a): raise ValueError("closed file")
        def on_gap(self, *a): raise ValueError("closed file")
        def on_loss(self, *a): raise ValueError("closed file")

    s = PowerStream("p", "P", RATE, retention_s=5.0)
    s.add_listener(Bad())
    s.begin_run(0)
    s.append(np.ones(100, np.float32), None, 0)
    s.append_gap(10, 1000)
    s.note_loss(0, 1, 1, False)
    assert s.total_samples == 110


def test_stats_include_only_samples_inside_the_window():
    """A statistics window includes only the samples inside it, also when its edges fall halfway between samples."""
    x = np.zeros(1000, np.float32)
    x[500:510] = 100.0
    s = PowerStream("p", "P", RATE, retention_s=5.0)
    s.begin_run(0)
    s.append(x, None, 0)
    st = s.stats(500 * DT - 0.5 * DT, 509 * DT + 0.5 * DT)              # edges halfway between samples
    assert st.n_total == 10 and st.mean_ua == pytest.approx(100.0)
    st2 = s.stats(500 * DT, 509 * DT)                                   # edges exactly on samples give the same result
    assert st2.n_total == 10 and st2.mean_ua == pytest.approx(100.0)


# --------------------------------------------------------------------------- recorder
def _recorded_manager(tmp_path, seconds_before_fault=0.8):
    sess = Session("r", retention_s=10.0)
    mgr = SourceManager(sess)
    p, u = sim_ppk("P", seed=1), sim_uart("U", seed=1, period_s=0.1, phase_s=0.1)
    mgr.add(p), mgr.add(u)
    rec = Recorder(sess, tmp_path, "r", sources_config=lambda: [p.to_dict(), u.to_dict()], hub=mgr.hub)
    mgr.connect_all()
    time.sleep(0.4)
    rec.start()
    return sess, mgr, rec, p, u


def test_a_transient_manifest_write_error_does_not_stop_uart_or_event_recording(tmp_path, monkeypatch):
    """A failed manifest.json replace is logged and retried; the recorder stays in 'recording' and UART lines keep flowing."""
    real = rec_mod._atomic_json
    failures = {"n": 0}

    def flaky(path, obj):
        if path.name == "manifest.json" and obj.get("status") == "recording" and failures["n"] < 3:
            failures["n"] += 1
            raise PermissionError("file is locked by another process")
        return real(path, obj)

    sess, mgr, rec, p, u = _recorded_manager(tmp_path)
    monkeypatch.setattr(rec_mod, "_atomic_json", flaky)
    time.sleep(3.0)
    assert failures["n"] >= 1
    assert rec.state == "recording"
    lines_before = rec.stats()["lines"]
    time.sleep(1.5)
    assert rec.stats()["lines"] > lines_before                       # UART recording kept going
    mgr.disconnect_all()
    mgr.hub.flush()
    path = rec.stop()
    mgr.shutdown()
    monkeypatch.setattr(rec_mod, "_atomic_json", real)
    assert json.loads((path / "manifest.json").read_text())["status"] == "complete"
    assert any(e.code == "manifest_write" for e in sess.errors.snapshot())


def test_the_periodic_manifest_write_cannot_overwrite_the_final_complete_manifest(tmp_path, monkeypatch):
    """A slow in-flight 'recording' manifest write never replaces the 'complete' manifest written by stop()."""
    real = rec_mod._atomic_json

    def slow(path, obj):
        if path.name == "manifest.json" and obj.get("status") == "recording":
            time.sleep(0.4)
        return real(path, obj)

    monkeypatch.setattr(rec_mod, "_atomic_json", slow)
    sess, mgr, rec, p, u = _recorded_manager(tmp_path)
    time.sleep(1.05)                                                 # a periodic write is now (about to be) in flight
    mgr.disconnect_all()
    path = rec.stop()
    time.sleep(1.0)                                                  # any late flusher write would land here
    mgr.shutdown()
    assert json.loads((path / "manifest.json").read_text())["status"] == "complete"
    assert not open_recording(path).meta["interrupted"]


def test_failed_recorder_start_rolls_back_and_can_be_retried(tmp_path, monkeypatch):
    """If a writer fails to open, start() raises, the recorder returns to 'idle' and a new recorder can start."""
    sess = Session("r", retention_s=5.0)
    mgr = SourceManager(sess)
    mgr.add(sim_ppk("P"))
    rec = Recorder(sess, tmp_path, "r", hub=mgr.hub)
    real = rec_mod.PowerWriter

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(rec_mod, "PowerWriter", boom)
    with pytest.raises(OSError):
        rec.start()
    assert rec.state == "idle"
    monkeypatch.setattr(rec_mod, "PowerWriter", real)
    rec2 = Recorder(sess, tmp_path, "r2", hub=mgr.hub)
    rec2.start()
    assert rec2.state == "recording"
    rec2.stop()
    mgr.shutdown()


# ----------------------------------------------------------------------------- stall handling
def test_no_false_stall_after_a_long_outage_and_no_false_unresponsive_alarm(tmp_path, monkeypatch):
    """After a long outage, stall time is measured from the new connection and the unresponsive watchdog ignores the backoff wait."""
    monkeypatch.setattr(manager_mod, "UNRESPONSIVE_S", 1.5)
    sess = Session("s", retention_s=5.0)
    mgr = SourceManager(sess)
    d = sim_ppk("d", seed=3, stall_timeout_s=1.0, faults=[{"kind": "disconnect", "at_s": 0.8, "duration_s": 4.0}])
    mgr.add(d)
    mgr.connect(d.id)
    assert wait_for(lambda: mgr.snapshot()[d.id].reconnects >= 1, 20)
    time.sleep(3.5)                                                    # long enough for a bogus second stall
    h = mgr.snapshot()[d.id]
    codes = [r.code for r in sess.errors.snapshot() if r.source_id == d.id]
    mgr.shutdown()
    assert h.reconnects == 1, codes
    assert "stall" not in codes and "unresponsive" not in codes, codes


def test_replaced_stream_is_picked_up_by_a_running_recorder(tmp_path):
    """A stream replaced mid-recording (rate change) is attached to the running recorder."""
    sess = Session("r", retention_s=5.0)
    mgr = SourceManager(sess)
    p = sim_ppk("P", rate=100_000.0)
    mgr.add(p)
    rec = Recorder(sess, tmp_path, "r", sources_config=lambda: [p.to_dict()], hub=mgr.hub)
    rec.start()
    old = sess.streams[p.id]
    from app.devices.specs import SourceSpec
    p2 = SourceSpec.from_dict(p.to_dict())
    p2.sim = dict(p2.sim, rate_hz=50_000.0)
    mgr.update_spec(p2)
    new = sess.streams[p.id]
    assert new is not old
    assert rec._power[p.id].stream is new
    rec.stop()
    mgr.shutdown()
