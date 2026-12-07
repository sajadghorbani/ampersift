import json

import numpy as np
import pytest

from app.storage.export import export_analysis_json
from app.storage.recording import open_recording
from app.storage.window_export import export_window_recording

from test_recording import run_recording


def test_exported_window_is_a_valid_recording_with_the_same_samples(tmp_path):
    sess, specs, path = run_recording(tmp_path / "src", seconds=3.5)
    src = open_recording(path)
    st = src.streams[specs[0].id]
    t0, t1 = st.time_range()
    a, b = t0 + 0.8e9, t0 + 2.2e9
    out = export_window_recording(src, a, b, tmp_path / "out")
    win = open_recording(out)
    m = json.loads((out / "manifest.json").read_text())
    assert m["status"] == "complete" and m["exported_from"]["window_ns"] == [int(a), int(b)]
    ws = win.streams[specs[0].id]
    # 1.4 s of samples - minus whatever the (live, real-time) source lost inside that window on a loaded machine
    in_window = st.stats(a, b)
    assert ws.total_samples <= 140_140
    assert abs(ws.total_samples - in_window.n_valid) <= 3
    # the source is a live real-time run: its clock model maps samples to time with ~ppm-level corrections, so the count in
    # a 1.4 s window is nominal only to within about 0.1 %
    assert ws.total_samples == pytest.approx(140_000, abs=140) or in_window.n_lost > 0
    # identical samples: find the content offset in the source and compare bit-exactly
    first = ws.read_raw_idx(0, 3000)
    i0 = src.streams[specs[0].id].index_at(a)
    offs = [o for o in range(i0 - 6, i0 + 7)
            if np.array_equal(st.read_raw_idx(o, o + 3000), first, equal_nan=True)]
    assert len(offs) == 1
    n = ws.total_samples
    assert np.array_equal(ws.read_raw_idx(0, n), st.read_raw_idx(offs[0], offs[0] + n), equal_nan=True)
    # statistics of the window agree, logic bits and timeline are preserved
    s1 = st.stats(a + 5e7, b - 5e7)
    s2 = ws.stats(a + 5e7, b - 5e7)
    assert s2.mean_ua == pytest.approx(s1.mean_ua, rel=1e-4) and abs(s2.n_valid - s1.n_valid) <= 10
    assert ws.with_logic
    assert abs(ws.time_at(0) - st.time_at(offs[0])) < 25_000
    # UART rows inside the window carry over with their original timestamps
    rows_src = [src.log.get(s) for s in range(src.log.end) if a <= src.log.get(s).t_ns <= b]
    rows_win = [win.log.get(s) for s in range(win.log.end)]
    assert len(rows_src) > 5
    assert [(r.t_ns, r.source_id, r.text) for r in rows_win] == [(r.t_ns, r.source_id, r.text) for r in rows_src]
    src.close()
    win.close()


def test_analysis_json_labels_every_value_with_unit_and_basis(tmp_path):
    sess, specs, path = run_recording(tmp_path / "src", seconds=2.5)
    src = open_recording(path)
    st = src.streams[specs[0].id]
    t0, t1 = st.time_range()
    out = tmp_path / "a.json"
    export_analysis_json(out, window_s=[t0 / 1e9, t1 / 1e9], stats=st.stats(t0, t1, voltage_mv=3300, voltage_basis="assumed"))
    d = json.loads(out.read_text())
    q = d["stats"]
    for key in ("Mean", "Max", "Charge", "Energy"):
        assert {"value", "unit", "basis"} <= set(q[key])
    assert (q["Mean"]["unit"], q["Mean"]["basis"]) == ("uA", "measured")
    assert (q["Charge"]["unit"], q["Charge"]["basis"]) == ("uC", "computed")
    assert (q["Energy"]["unit"], q["Energy"]["basis"]) == ("uJ", "estimated")
    src.close()
