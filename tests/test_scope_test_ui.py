"""The Scope Limit Test card (ui/panels/scope_test.py): it follows an oscilloscope, measures every frame against limits, shows PASS / FAIL, the counts and
the statistics of each limit, and keeps its limits in the saved layout. A simulated scope only (CH1: a 1 kHz square wave of 3.3 V, CH2: a sine)."""
import csv
import json
import time

import numpy as np
import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtWidgets  # noqa: E402
from PyQt6.QtCore import Qt  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.analysis.scope_tests import Limit  # noqa: E402
from app.devices.scope import ScopeFrame  # noqa: E402
from app.devices.specs import KIND_SCOPE, SourceSpec  # noqa: E402
from app.ui.panels.scope_test import LimitDialog, ScopeLimitTestPanel  # noqa: E402
from app.ui.workspace import PANEL_TYPES, create_panel, panel_menu_groups  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return get_app()


def wait(app, cond, panel=None, seconds=12.0):
    end = time.time() + seconds
    while time.time() < end:
        if panel is not None:
            panel.refresh()
        app.processEvents()
        if cond():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def bench(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    sid = ctx.manager.add(SourceSpec.new(KIND_SCOPE, "Sim Scope", simulated=True, fps=40.0)).id
    ctx.sources_changed.emit()
    store = ctx.live.scopes[sid]
    ctx.manager.connect(sid)
    assert wait(app, lambda: store.frame_count >= 3)
    p = create_panel(ctx, "scope_test", config={"device": ["live", sid], "pinned": True})
    p.resize(900, 400)
    p.show()
    yield ctx, p, sid
    p.cleanup()
    ctx.shutdown()


def column(p, c):
    return [p.table.item(r, c).text() for r in range(p.table.rowCount())]


def test_the_card_is_a_panel_type_in_the_instruments_menu_and_asks_for_a_scope_and_limits(app, tmp_path):
    assert PANEL_TYPES["scope_test"] == ("Scope Limit Test", ScopeLimitTestPanel)
    assert "scope_test" in [k for k, _l in dict(panel_menu_groups())["Instruments and control"]]
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    p = create_panel(ctx, "scope_test")
    p.show()
    pump(app, 0.2, [p])
    assert p.ref is None and p.banner.text() == "NO SCOPE" and "No oscilloscope" in p.counts.text() and p.table.rowCount() == 0 and p.summary()["ok"] is None
    p.cleanup()
    ctx.shutdown()


def test_a_card_with_a_scope_and_no_limits_says_so_until_one_is_added(app, bench):
    ctx, p, sid = bench
    p.refresh()
    assert p.ref == ("live", sid) and p.banner.text() == "NO LIMITS" and "Add a limit" in p.counts.text() and p.limits == []
    p.set_limits([Limit("freq", "CH1", 990.0, 1010.0)])
    assert p.banner.text() in ("WAITING", "PASS") and p.table.rowCount() == 1


def test_frames_are_measured_and_the_card_shows_pass_the_counts_and_the_statistics(app, bench):
    ctx, p, sid = bench
    p.set_limits([Limit("freq", "CH1", 990.0, 1010.0), Limit("pk2pk", "CH1", 3.0, 3.6), Limit("rms", "CH2", None, 5.0)])
    assert wait(app, lambda: p.test.frames >= 5, p)
    p._show(force=True)
    assert p.banner.text() == "PASS" and p.test.ok is True and "frames tested" in p.counts.text() and "0 failed (100.0 % pass)" in p.counts.text()
    assert column(p, 1) == ["CH1 Frequency", "CH1 Peak-to-peak", "CH2 RMS"] and column(p, 2) == ["990 .. 1010 Hz", "3 .. 3.6 V", "<= 5 V"]
    assert column(p, 8) == ["PASS", "PASS", "PASS"] and column(p, 7) == ["0", "0", "0"]
    assert "kHz" in column(p, 3)[0] or "Hz" in column(p, 3)[0]
    assert all("…" in c for c in column(p, 5)) and all(c != "—" for c in column(p, 6))
    s = p.summary()
    assert s["ok"] is True and s["frames"] == s["passed"] >= 5 and s["limits"][0]["mean"] == pytest.approx(1000.0, rel=0.02) and s["limits"][1]["std"] >= 0
    assert p.table.item(0, 0).checkState() == Qt.CheckState.Checked


def test_a_limit_the_signal_misses_makes_the_banner_fail_and_the_fails_are_counted(app, bench):
    ctx, p, sid = bench
    p.set_limits([Limit("freq", "CH1", 1100.0, 1200.0), Limit("pk2pk", "CH1", 3.0, 3.6)])
    assert wait(app, lambda: p.test.frames >= 4, p)
    p._show(force=True)
    assert p.banner.text() == "FAIL" and p.test.ok is False and "the run has failed" in p.counts.text() and "0 passed" in p.counts.text()
    assert column(p, 8) == ["FAIL", "PASS"] and int(column(p, 7)[0]) == p.test.frames and column(p, 7)[1] == "0"
    assert column(p, 6)[0].startswith("-") or column(p, 6)[0].startswith("−")
    assert "Hz" in column(p, 3)[0]
    p.set_limits([Limit("freq", "CH1", 990.0, 1010.0)])                                              # (a new limit: the run is judged afresh by the frames from now on)
    p.reset()
    assert p.test.frames == 0 and p.banner.text() in ("WAITING", "PASS") and wait(app, lambda: p.test.frames >= 3, p) and p.test.ok is True


def test_a_measurement_that_does_not_apply_fails_with_its_reason_and_a_missing_channel_too(app, bench):
    ctx, p, sid = bench
    p.set_limits([Limit("freq", "CH4", 1.0, 2.0)])
    p._queue.append(ScopeFrame(t_ns=0, sample_rate=1e6, trigger_index=0, channels={"CH1": np.zeros(500, dtype=np.float32)}))
    p.process()
    p._show(force=True)
    assert p.banner.text() == "FAIL" and "the frame has no channel CH4" in column(p, 8)[0] and p.table.item(0, 8).toolTip().startswith("the frame has no channel CH4")
    p.reset()
    p.set_limits([Limit("freq", "CH1", 900.0, 1100.0)])
    p._queue.append(ScopeFrame(t_ns=0, sample_rate=1e6, trigger_index=0, channels={"CH1": np.full(500, 1.0, dtype=np.float32)}))
    p.process()
    p._show(force=True)
    assert "does not apply" in column(p, 8)[0] and column(p, 3) == ["—"]


def test_pausing_stops_testing_and_peak_and_roll_frames_are_not_tested(app, bench):
    ctx, p, sid = bench
    p.set_limits([Limit("pk2pk", "CH1", 3.0, 3.6)])
    assert wait(app, lambda: p.test.frames >= 2, p)
    p.act_pause.setChecked(True)
    n = p.test.frames
    pump(app, 0.4, [p])
    assert p.paused and p.test.frames == n and "paused" in p.counts.text()
    p.act_pause.setChecked(False)
    assert wait(app, lambda: p.test.frames > n, p)
    p.reset()
    ok = np.zeros(100, dtype=np.float32)
    p._on_store(None, ScopeFrame(t_ns=0, sample_rate=1e6, trigger_index=0, channels={"CH1": ok}, peak=True))
    p._on_store(None, ScopeFrame(t_ns=0, sample_rate=1e6, trigger_index=0, channels={"CH1": ok}, roll=True))
    assert len(p._queue) == 0 and p.process() == 0


def test_limits_are_added_edited_switched_and_removed(app, bench, monkeypatch):
    ctx, p, sid = bench
    answers = []

    def fake_exec(self):
        self.channel.setCurrentText(answers[0]["channel"])
        self.kind.setCurrentIndex(self.kind.findData(answers[0]["kind"]))
        self.low.setText(answers[0]["low"])
        self.high.setText(answers[0]["high"])
        return QtWidgets.QDialog.DialogCode.Accepted
    monkeypatch.setattr(LimitDialog, "exec", fake_exec)
    answers.append({"channel": "CH2", "kind": "rms", "low": "", "high": "1.5"})
    p.add_limit()
    assert [(l.channel, l.kind, l.low, l.high) for l in p.limits] == [("CH2", "rms", None, 1.5)] and column(p, 1) == ["CH2 RMS"]
    answers[0] = {"channel": "CH1", "kind": "freq", "low": "990", "high": "1010"}
    p.table.selectRow(0)
    p.edit_limit()
    assert [(l.channel, l.kind, l.low, l.high) for l in p.limits] == [("CH1", "freq", 990.0, 1010.0)] and p.limits[0].id == p.test.limits[0].id
    answers[0] = {"channel": "CH1", "kind": "pk2pk", "low": "3", "high": ""}
    p.add_limit()
    assert len(p.limits) == 2 and column(p, 1) == ["CH1 Frequency", "CH1 Peak-to-peak"]
    p.table.item(1, 0).setCheckState(Qt.CheckState.Unchecked)
    assert p.limits[1].enabled is False and column(p, 8)[1] == "off"
    assert wait(app, lambda: p.test.frames >= 2, p)
    p._show(force=True)
    assert [r["kind"] for r in p.summary()["limits"]] == ["freq"] and p.banner.text() == "PASS"
    p.table.selectRow(0)
    p.remove_limit()
    assert [l.kind for l in p.limits] == ["pk2pk"]
    p.table.clearSelection()
    p.table.setCurrentCell(-1, -1)
    p.edit_limit()
    p.remove_limit()                                                                                  # (nothing selected: nothing happens)
    assert len(p.limits) == 1
    with pytest.raises(ValueError, match="cannot work"):
        p.set_limits([Limit("freq", "CH1", 5.0, 1.0)])


def test_the_frames_of_a_recording_are_tested_too(app, bench):
    ctx, p, sid = bench

    class FakeStore:
        def __init__(self, frames):
            self.frames = frames

        def frames_between(self, a, b, limit=0):
            return self.frames[:limit]

        def latest(self):
            return self.frames[-1]

        def add_listener(self, fn):
            raise AssertionError("a recording's store gets no listener")

        def remove_listener(self, fn):
            pass

    class FakeSession:
        kind, name = "recording", "rec1"

        def __init__(self, frames):
            self.scopes = {sid: FakeStore(frames)}

        def scope_ids(self):
            return [sid]

        def source_name(self, src):
            return "Recorded scope"

        def close(self):
            pass

    good = [ScopeFrame(t_ns=i, sample_rate=1e6, trigger_index=0, channels={"CH1": (np.mod(np.arange(5000) * 1e3 / 1e6, 1.0) < 0.5).astype(np.float32) * 3.3}) for i in range(7)]
    junk = [ScopeFrame(t_ns=9, sample_rate=1e6, trigger_index=0, channels={"CH1": np.zeros(10, dtype=np.float32)}, peak=True),
            ScopeFrame(t_ns=9, sample_rate=1e6, trigger_index=0, channels={"CH1": np.zeros(10, dtype=np.float32)}, roll=True)]
    ctx.sessions["rec1"] = FakeSession(good + junk)
    p.set_limits([Limit("pk2pk", "CH1", 3.0, 3.6)])
    p.set_device(("rec1", sid), pin=True)
    assert len(p._queue) == 7 and p.test.frames == 0
    assert p.process() == 7 and p.test.frames == 7 and p.test.ok is True
    p._show(force=True)
    assert p.banner.text() == "PASS" and "7 frames tested" in p.counts.text()
    del ctx.sessions["rec1"]


def test_the_limit_dialog_reads_the_fields_and_refuses_what_cannot_work(app, bench, monkeypatch):
    ctx, p, sid = bench
    shown = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning", staticmethod(lambda parent, title, text, *a, **k: shown.append(text)))
    start = Limit("freq", "CH1", 1.0, 2.0, enabled=False, id="abc123")
    dlg = LimitDialog(None, start, ["CH1", "CH2"])
    assert dlg.channel.count() == 2 and dlg.kind.currentData() == "freq" and dlg.low.text() == "1" and dlg.high.text() == "2" and dlg.kind.count() >= 20
    dlg.low.setText("")
    dlg.high.setText("")
    dlg._ok()
    assert "low or a high bound" in shown[-1] and dlg.result() == 0
    dlg.low.setText("many")
    dlg._ok()
    assert "At least: 'many' is not a number" in shown[-1] and dlg.result() == 0
    dlg.low.setText("5")
    dlg.high.setText("1")
    dlg._ok()
    assert "above the high bound" in shown[-1]
    dlg.high.setText("9")
    dlg.kind.setCurrentIndex(dlg.kind.findData("rms"))
    dlg._ok()
    lim = dlg.result_limit()
    assert dlg.result() == 1 and (lim.kind, lim.channel, lim.low, lim.high, lim.enabled, lim.id) == ("rms", "CH1", 5.0, 9.0, False, "abc123")


def test_the_card_exports_its_table_and_keeps_its_limits_in_the_saved_layout(app, bench, tmp_path, monkeypatch):
    ctx, p, sid = bench
    p.set_limits([Limit("freq", "CH1", 990.0, 1010.0), Limit("pk2pk", "CH1", 3.0, None, enabled=False)])
    assert wait(app, lambda: p.test.frames >= 3, p)
    out = tmp_path / "limits.csv"
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: (str(out), "CSV (*.csv)")))
    p.export_csv()
    rows = list(csv.reader(out.open(encoding="utf-8")))
    assert rows[0][:4] == ["channel", "measurement", "low", "high"] and len(rows) == 2 and rows[1][:4] == ["CH1", "freq", "990", "1010"] and int(rows[1][4]) >= 3
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: ("", "")))
    p.export_csv()
    p.act_pause.setChecked(True)
    cfg = json.loads(json.dumps(p.to_config()))
    assert cfg["device"] == ["live", sid] and cfg["pinned"] is True and cfg["paused"] is True and [l["kind"] for l in cfg["limits"]] == ["freq", "pk2pk"]
    assert cfg["limits"][1]["enabled"] is False
    q = create_panel(ctx, "scope_test", config=cfg)
    assert q.ref == ("live", sid) and q.paused and [l.to_dict() for l in q.limits] == cfg["limits"]
    q.cleanup()
    r = create_panel(ctx, "scope_test", config={"source": sid, "limits": [{"kind": "freq", "low": 1, "high": 2}, {"kind": "nothing", "low": 1}, {"kind": "freq"}, 7]})
    assert r.ref == ("live", sid) and r.pinned and [l.kind for l in r.limits] == ["freq"] and r.limits[0].channel == "CH1"          # (what cannot work is ignored)
    r.cleanup()
    later = create_panel(ctx, "scope_test", config={"device": ["live", "scope-that-comes-later"]})
    assert later.ref is None and later._pending_ref == ("live", "scope-that-comes-later")
    later.cleanup()


def test_a_waveform_mask_made_from_the_last_frames_is_tested_with_the_limits_and_decides_the_verdict_with_them(app, bench):
    import dataclasses
    ctx, p, sid = bench
    assert p.mask is None and p.summary()["mask"] is None and p.summary()["overall"]["ok"] is None
    with pytest.raises(ValueError, match="has not seen a frame"):
        p.make_mask("CH1")                                                                              # (a fresh card has seen nothing)
    p.set_limits([Limit("freq", "CH1", 990.0, 1010.0)])
    assert wait(app, lambda: p.test.frames >= 6, p)
    mask = p.make_mask("CH1", frames=5, tolerance=0.5, time_tolerance=100e-6)
    assert p.mask is mask and p.mask_channel == "CH1" and mask.name == "5 frames of CH1" and p.frames == 0
    assert wait(app, lambda: p.mask_run.frames >= 4 and p.frames >= 4, p)
    p._show(force=True)
    assert p.banner.text() == "PASS" and p.table.rowCount() == 2 and column(p, 1)[1] == "CH1 waveform mask" and "band over" in column(p, 2)[1]
    assert column(p, 8) == ["PASS", "PASS"] and column(p, 7)[1] == "0" and "outside" in column(p, 3)[1] and column(p, 6)[1].endswith("V") and p.table.item(1, 0).text() == ""
    s = p.summary()
    assert s["mask"]["ok"] is True and s["mask"]["frames"] >= 4 and s["overall"]["ok"] is True and s["overall"]["frames"] == s["overall"]["passed"] == p.frames
    f = ctx.live.scopes[sid].latest()
    bad = dataclasses.replace(f, channels={**f.channels, "CH1": f.channels["CH1"] * 1.5})
    p.reset()
    p._queue.append(bad)
    p.process()
    p._show(force=True)
    assert p.banner.text() == "FAIL" and p.passed is False and column(p, 8) == ["PASS", "FAIL"]                    # (the frequency is right, the size is not: the mask fails it)
    assert p.mask_run.violations > 0 and p.summary()["mask"]["ok"] is False and p.summary()["overall"]["failed"] == 1 and "1 failed" in p.counts.text()
    only_mask = [Limit("freq", "CH1", 5000.0, 6000.0, enabled=False)]                                   # (the limit that would fail is off: the mask alone decides)
    p.set_limits(only_mask)
    p.reset()
    ok_frame = dataclasses.replace(f)
    p._queue.append(ok_frame)
    p.process()
    assert p.passed is True and p.frames == 1


def test_the_mask_menu_makes_loads_saves_and_removes_a_mask_and_the_mask_is_kept_in_the_layout(app, bench, tmp_path, monkeypatch):
    from app.analysis import waveform_mask as wm
    from app.ui.panels.scope_test import MaskDialog
    ctx, p, sid = bench
    assert wait(app, lambda: len(p._recent) >= 3, p)
    menu = QtWidgets.QMenu()
    p._mask_menu(menu)
    acts = {a.text(): a for a in menu.actions()}
    assert list(acts) == ["Make from the last frames…", "Load from a file…", "Save to a file…", "Remove the mask"] and not acts["Save to a file…"].isEnabled() and not acts["Remove the mask"].isEnabled()
    shown = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning", staticmethod(lambda parent, title, text, *a, **k: shown.append(text)))

    def accept(self):
        self.channel.setCurrentText("CH1")
        self.frames.setValue(3)
        self.tolerance.setValue(0.4)
        self.time_tol.setValue(80.0)
        self.relative.setValue(1.0)
        self.sigma.setValue(2.0)
        return QtWidgets.QDialog.DialogCode.Accepted
    monkeypatch.setattr(MaskDialog, "exec", accept)
    acts["Make from the last frames…"].trigger()
    assert p.mask is not None and p.mask.name.startswith("3 frames") and p.mask_channel == "CH1" and not shown
    menu = QtWidgets.QMenu()
    p._mask_menu(menu)
    acts = {a.text(): a for a in menu.actions()}
    assert acts["Save to a file…"].isEnabled() and acts["Remove the mask"].isEnabled()
    out = tmp_path / "golden.json"
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: (str(out), "")))
    acts["Save to a file…"].trigger()
    assert wm.WaveformMask.from_json(out.read_text(encoding="utf-8")).t == p.mask.t
    cfg = json.loads(json.dumps(p.to_config()))
    assert cfg["mask"]["name"].startswith("3 frames") and cfg["mask_channel"] == "CH1" and len(cfg["mask"]["t"]) == len(p.mask.t)
    q = create_panel(ctx, "scope_test", config=cfg)
    assert q.mask is not None and q.mask.t == p.mask.t and q.mask.upper == p.mask.upper and q.mask_channel == "CH1"
    q.cleanup()
    broken = create_panel(ctx, "scope_test", config={"source": sid, "mask": {"t": [0, 1], "upper": [1]}})
    assert broken.mask is None
    broken.cleanup()
    acts["Remove the mask"].trigger()
    assert p.mask is None and p.summary()["mask"] is None and p.table.rowCount() == len(p.limits)
    monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileName", staticmethod(lambda *a, **k: (str(out), "")))
    acts["Load from a file…"].trigger()
    assert p.mask is not None and p.table.rowCount() == len(p.limits) + 1
    (tmp_path / "bad.json").write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileName", staticmethod(lambda *a, **k: (str(tmp_path / "bad.json"), "")))
    acts["Load from a file…"].trigger()
    assert shown and "Cannot use" in shown[-1] and p.mask is not None                                      # (a file that is no mask leaves the mask as it was)
    monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileName", staticmethod(lambda *a, **k: ("", "")))
    acts["Load from a file…"].trigger()
    with pytest.raises(ValueError, match="cannot work"):
        p.set_mask(wm.WaveformMask())
