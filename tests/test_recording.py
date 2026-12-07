"""Recording format, playback fidelity, crash recovery and export."""
import csv
import json
import shutil
import time

import numpy as np
import pytest

from app.analysis.logic import find_edges
from app.core.events import KIND_ANNOTATION, KIND_MARKER, Event
from app.devices.manager import SourceManager
from app.devices.sim import SimScenario
from app.devices.specs import SimParams
from app.storage.export import export_log_csv, export_power_csv, export_quantities_csv
from app.storage.recording import (FORMAT_VERSION, RecordingFormatError, Recorder, open_recording,
                                   read_manifest)
from app.storage.session import Session

from test_acquisition import sim_ppk, sim_uart


def run_recording(tmp_path, seconds=3.0, *, retention_s=30.0, pause=False, extra=None):
    sess = Session("rec", retention_s=retention_s)
    mgr = SourceManager(sess)
    specs = [sim_ppk("A", seed=1, period_s=0.5, phase_s=0.3), sim_ppk("B", seed=2, sleep_ua=30, period_s=0.7),
             sim_uart("UA", seed=1, period_s=0.5, phase_s=0.3), sim_uart("UB", seed=2, period_s=0.7, sleep_ua=30)]
    for s in specs:
        mgr.add(s)
    rec = Recorder(sess, tmp_path, "unit", sources_config=lambda: [s.to_dict() for s in mgr.specs.values()],
                   hub=mgr.hub)
    mgr.connect_all()
    time.sleep(0.5)
    rec.start()
    sess.events.add(Event(t_ns=sess.clock.now(), kind=KIND_MARKER, label="m1"))
    if pause:
        time.sleep(seconds / 3)
        rec.pause()
        time.sleep(seconds / 3)
        rec.resume()
        time.sleep(seconds / 3)
    else:
        time.sleep(seconds)
    sess.events.add(Event(t_ns=sess.clock.now(), kind=KIND_ANNOTATION, label="span", t_end_ns=sess.clock.now() + 10 ** 8))
    if extra:
        extra(sess, mgr, rec)
    mgr.disconnect_all()
    mgr.hub.flush()
    time.sleep(0.1)
    path = rec.stop()
    mgr.shutdown()
    return sess, specs, path


def test_an_otii_uart_log_source_survives_the_recording_roundtrip(tmp_path):
    from app.devices.specs import KIND_OTII, SourceSpec
    sess = Session("rec", retention_s=30.0)
    mgr = SourceManager(sess)
    try:
        spec = SourceSpec.new(KIND_OTII, "Arc", simulated=False, connection="core", uart_log=True, uart_baudrate=9600)
        mgr.add(spec)
        assert sess.sources[spec.id].logs and spec.id in sess.uart_ids()   # a log source like a UART one
        rec = Recorder(sess, tmp_path, "otii", sources_config=lambda: [s.to_dict() for s in mgr.specs.values()],
                       hub=mgr.hub)
        rec.start()
        assert mgr.hub.submit(sess.clock.now(), spec.id, "boot ok")
        mgr.hub.flush()
        time.sleep(0.1)
        path = rec.stop()
    finally:
        mgr.shutdown()
    entry = next(s for s in read_manifest(path)["sources"] if s["id"] == spec.id)
    assert entry["logs"] is True                                            # the flag is persisted, not inferred
    rs = open_recording(path)
    assert rs.sources[spec.id].logs and spec.id in rs.uart_ids()
    assert "boot ok" in rs.log.texts(rs.log.start, rs.log.end)
    sess.close()


def test_recording_roundtrip_is_bit_exact_and_complete(tmp_path):
    sess, specs, path = run_recording(tmp_path)
    m = read_manifest(path)
    assert m["format"] == "ippk-recording" and m["format_version"] == FORMAT_VERSION and m["status"] == "complete"
    assert {s["id"] for s in m["sources"]} == {s.id for s in specs}
    assert m["clock"]["t0_wall_ns"] == sess.clock.t0_wall_ns
    cfg = {s["id"]: s for s in m["sources"]}
    assert cfg[specs[0].id]["config"]["simulated"] is True            # connection settings are recorded

    rs = open_recording(path)
    assert rs.kind == "recording" and not rs.meta["interrupted"]
    for spec in specs[:2]:
        live, rec = sess.streams[spec.id], rs.streams[spec.id]
        r0 = rec.time_range()
        assert rec.total_samples > 200_000
        # recorded samples are the live samples (live ring holds everything: retention 30 s)
        a = rec.total_samples
        raw_rec = rec.read_raw_idx(0, a)
        # align by time: first recorded sample time -> live index
        t_first = rec.time_at(0)
        li0 = live.index_at(t_first)
        # timestamps are only accurate to the anchor tolerance (a couple of samples), so find the
        # exact offset by content, then require the whole recording to be a bit-exact copy
        offs = [o for o in range(li0 - 40, li0 + 40)
                if np.array_equal(live.read_raw_idx(o, o + 2000), raw_rec[:2000], equal_nan=True)]
        assert len(offs) == 1, offs
        li = offs[0]
        assert abs(li - li0) <= 12                     # (exactness is established by the content match above; the time map of a live run varies by a few samples)
        raw_live = live.read_raw_idx(li, li + a)
        assert np.array_equal(raw_rec, raw_live[:len(raw_rec)], equal_nan=True)
        # statistics over the *same samples* agree exactly (pyramid statistics, live ring vs recorded files)
        a0, a1 = 50_000, a - 50_000
        rn, rmean, rm2, rmn, rmx, _rt, _tr = rec.stats_idx(a0, a1)
        ln, lmean, lm2, lmn, lmx, _lt, _tr2 = live.stats_idx(li + a0, li + a1)
        assert rn == ln and rmn == lmn and rmx == lmx
        assert rmean == pytest.approx(lmean, rel=1e-12) and rm2 == pytest.approx(lm2, rel=1e-9)
        # and a time window maps to the same samples up to the time-map tolerance (a couple of samples)
        t0, t1 = r0[0] + 1e8, r0[1] - 1e8
        s_l, s_r = live.stats(t0, t1), rec.stats(t0, t1)
        assert abs(s_r.n_valid - s_l.n_valid) <= 3
        assert s_r.mean_ua == pytest.approx(s_l.mean_ua, rel=1e-4)
        # time map is preserved: same index -> same time within the anchor tolerance
        assert abs(rec.time_at(a // 2) - live.time_at(li + a // 2)) < 25_000
    # UART: every line, identity and timestamp preserved
    lg_live, lg_rec = sess.log, rs.log
    live_rows = [lg_live.get(s) for s in range(lg_live.start, lg_live.end)]
    t_rec_start = lg_rec.time_of(0)
    live_rows = [r for r in live_rows if r.t_ns >= t_rec_start]
    rec_rows = [lg_rec.get(s) for s in range(lg_rec.start, lg_rec.end)]
    assert [(r.t_ns, r.source_id, r.text, r.flags) for r in rec_rows][:len(live_rows)] == \
           [(r.t_ns, r.source_id, r.text, r.flags) for r in live_rows][:len(rec_rows)]
    assert len(rec_rows) > 10
    assert set(r.source_id for r in rec_rows) == {specs[2].id, specs[3].id}
    # markers/annotations persisted
    evs = {e.label: e for e in rs.events.all()}
    assert evs["m1"].kind == KIND_MARKER and evs["span"].t_end_ns > evs["span"].t_ns
    # acquisition errors are kept with timestamps and source ids
    assert all(e.t_ns >= 0 and e.source_id for e in rs.errors.snapshot())
    rs.close()


def test_playback_preserves_power_uart_synchronisation(tmp_path):
    sess, specs, path = run_recording(tmp_path, seconds=4.0)
    rs = open_recording(path)
    sc = SimScenario(SimParams.from_dict(specs[0].sim))
    stream = rs.streams[specs[0].id]
    t0, t1 = stream.time_range()
    edges = find_edges(stream, 0, t0, t1, falling=False).edges            # D0 = active
    assert len(edges) >= 3
    errs = []
    for e in edges:
        k = int(round((e.t_ns / 1e9 - 0.3) / 0.5))
        errs.append(e.t_ns - sc.cycle(k).start_s * 1e9)
        rows = [rs.log.get(s) for s in rs.log.nearest_rows(e.t_ns + 2e6, k=6, source_ids=[specs[2].id])]
        wake = [r for r in rows if r.text.endswith(f"APP: wake #{k}")]
        assert wake and -1e6 < wake[0].t_ns - e.t_ns < 8e6          # UART line follows the GPIO edge by ~2 ms
    assert np.abs(errs).max() < 2e6                                  # power edges vs ground truth < 2 ms
    rs.close()


def test_pause_resume_makes_a_new_run_and_records_nothing_while_paused(tmp_path):
    sess, specs, path = run_recording(tmp_path, seconds=3.0, pause=True)
    rs = open_recording(path)
    st = rs.streams[specs[0].id]
    assert len(st.runs) == 2 and st.runs[1].reason == "resume"
    spans = st.run_time_spans()
    gap_s = (spans[1][0] - spans[0][1]) / 1e9
    assert 0.8 < gap_s < 1.4                                           # the paused second is absent
    m = read_manifest(path)
    assert len(m["segments"]) == 2
    rs.close()


def test_interrupted_recording_recovers_usable_data(tmp_path):
    sess, specs, path = run_recording(tmp_path, seconds=3.0)
    crash = tmp_path / "crashed"
    shutil.copytree(path, crash)
    # emulate a crash: manifest still says "recording", pyramid cache missing, files cut mid-record
    m = json.loads((crash / "manifest.json").read_text())
    m["status"] = "recording"
    (crash / "manifest.json").write_text(json.dumps(m))
    for f in (crash / "power").glob("*.pyr.json"):
        f.unlink()
    for f in (crash / "power").glob("*.L*.bin"):
        f.unlink()
    sid = specs[0].id
    raw = crash / "power" / f"{sid}.f32"
    full = raw.stat().st_size
    with open(raw, "r+b") as fh:
        fh.truncate(full - 123_457)                      # not a multiple of 4 -> partial trailing sample
    lg = crash / "power" / f"{sid}.logic.u8"
    with open(lg, "r+b") as fh:
        fh.truncate(full // 4 - 50_000)                  # logic file is shorter than the raw file
    (crash / "uart" / f"{specs[2].id}.idx").unlink()     # log index lost
    ul = crash / "uart" / f"{specs[2].id}.log"
    with open(ul, "r+b") as fh:
        fh.truncate(ul.stat().st_size - 5)               # last line cut in half
    rs = open_recording(crash)
    assert rs.meta["interrupted"]
    st = rs.streams[sid]
    expected = min((full - 123_457) // 4, full // 4 - 50_000)
    assert st.total_samples == expected
    assert st.stats(*st.time_range()).n_valid > 100_000
    # the cut-off last UART line is dropped, all complete lines before it survive
    rows_ok = [rs.log.get(s) for s in range(rs.log.end)]
    n_before = sum(1 for r in [open_recording(path).log.get(s) for s in range(open_recording(path).log.end)]
                   if r.source_id == specs[2].id)
    n_after = sum(1 for r in rows_ok if r.source_id == specs[2].id)
    assert n_after == n_before - 1
    assert (crash / "power" / f"{sid}.pyr.json").exists()    # index rebuilt for next time
    rs.close()


def test_newer_format_versions_are_rejected_with_a_clear_message(tmp_path):
    (tmp_path / "manifest.json").write_text(json.dumps({"format": "ippk-recording", "format_version": 99}))
    with pytest.raises(RecordingFormatError, match="newer"):
        read_manifest(tmp_path)
    (tmp_path / "manifest.json").write_text("{not json")
    with pytest.raises(RecordingFormatError, match="corrupt"):
        read_manifest(tmp_path)
    with pytest.raises(RecordingFormatError, match="not a recording"):
        read_manifest(tmp_path / "nowhere")


def test_long_recording_keeps_live_memory_flat_while_disk_holds_everything(tmp_path):
    sess = Session("long", retention_s=2.0)                          # live raw ring: 2 s
    mgr = SourceManager(sess)
    p = sim_ppk("P", seed=3)
    mgr.add(p)
    rec = Recorder(sess, tmp_path, "long", sources_config=lambda: [p.to_dict()], hub=mgr.hub)
    mgr.connect(p.id)
    rec.start()
    stream = sess.streams[p.id]
    sizes = lambda: (len(stream.raw.buf), sum(len(a.buf) for l in stream.levels for a in l.arrays.values()))
    s0 = sizes()
    time.sleep(7.0)
    assert sizes() == s0                                              # ring buffers never grow
    mgr.disconnect(p.id)
    path = rec.stop()
    mgr.shutdown()
    assert stream.total_samples > 600_000
    assert (len(stream.raw)) <= 200_000 + 10                          # live view keeps only the last 2 s of raw
    rs = open_recording(path)
    assert rs.streams[p.id].total_samples == rec.stats()["samples"]          # every sample the recorder wrote
    assert stream.total_samples - rs.streams[p.id].total_samples < 100_000     # ...covering the whole run
    assert rs.streams[p.id].total_samples > 3 * len(stream.raw)       # disk has the whole run
    rs.close()


def test_exports_are_exact_and_labelled(tmp_path):
    sess, specs, path = run_recording(tmp_path, seconds=2.5)
    rs = open_recording(path)
    st = rs.streams[specs[0].id]
    t0, t1 = st.time_range()
    a, b = t0 + 2e8, t0 + 3e8
    out = tmp_path / "raw.csv"
    n = export_power_csv(st, a, b, out, mode="raw")
    lines = [l for l in out.read_text().splitlines() if not l.startswith("#")]
    assert lines[0] == "time_s,current_uA,logic_byte,run"
    rows = list(csv.reader(lines[1:]))
    assert len(rows) == n and abs(n - 10_000) < 5
    got = np.array([float(r[1]) for r in rows[:50]], dtype=np.float32)
    first_idx = st.index_at(float(rows[0][0]) * 1e9)
    np.testing.assert_allclose(got, st.read_raw_idx(first_idx, first_idx + 50), rtol=1e-6)
    ts = np.array([float(r[0]) for r in rows])
    assert (np.diff(ts) > 0).all() and ts[0] >= a / 1e9 - 1e-6
    env = tmp_path / "env.csv"
    export_power_csv(st, t0, t1, env, mode="envelope", max_points=500)
    assert "decimated" in env.read_text().splitlines()[1]
    logcsv = tmp_path / "log.csv"
    names = {s.id: s.name for s in specs}
    nl = export_log_csv(rs.log, logcsv, names=names, t0_ns=a, t1_ns=t1)
    body = list(csv.reader(open(logcsv, encoding="utf-8")))
    assert body[0] == ["seq", "time_s", "source_id", "source_name", "flags", "text"] and len(body) - 1 == nl > 0
    q = tmp_path / "q.csv"
    export_quantities_csv(st.stats(a, b, voltage_mv=3300, voltage_basis="assumed").quantities(), q)
    qrows = {r[0]: r for r in csv.reader(open(q))}
    assert qrows["Mean"][2] == "uA" and qrows["Mean"][3] == "measured"
    assert qrows["Energy"][2] == "uJ" and qrows["Energy"][3] == "estimated"
    rs.close()
