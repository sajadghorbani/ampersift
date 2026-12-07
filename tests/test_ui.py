"""UI behaviour tests: real widgets, simulated devices, offscreen Qt."""
import json
import time

import numpy as np
import pytest

pytest.importorskip("PyQt6")
pytest.importorskip("pyqtgraph")

from PyQt6 import QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.core.events import KIND_MARKER, KIND_PATTERN  # noqa: E402
from app.analysis.rules import PatternRule  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402
from app.ui.panels.analysis import AnalysisPanel  # noqa: E402
from app.ui.panels.power_chart import PowerChartPanel  # noqa: E402
from app.ui.panels.uart_log import UartLogPanel  # noqa: E402
from app.ui.sync import SyncGroup  # noqa: E402
from app.ui.workspace import PRESETS  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return get_app()


@pytest.fixture
def live(app, tmp_path):
    ctx = make_ctx(tmp_path)
    host = QtWidgets.QWidget()
    lay = QtWidgets.QGridLayout(host)
    chart, chart2, log = PowerChartPanel(ctx), PowerChartPanel(ctx), UartLogPanel(ctx)
    for w in (chart, chart2, log):
        w.set_sync_group("A")
    lay.addWidget(chart, 0, 0)
    lay.addWidget(chart2, 1, 0)
    lay.addWidget(log, 0, 1, 2, 1)
    host.resize(1300, 700)
    host.show()
    panels = [chart, chart2, log]
    pump(app, 4.5, panels)
    yield ctx, chart, chart2, log, panels
    for p in panels:
        p.cleanup()
    host.close()
    ctx.shutdown()


def test_selecting_a_log_row_highlights_its_timestamp_on_every_synced_chart(app, live):
    ctx, chart, chart2, log, panels = live
    rows = log.view.rows_slice(5, 6)
    assert rows
    row = log.model._row(10)
    t_s = row.t_ns / 1e9
    log.table.selectRow(10)
    log._emit_row(10)
    pump(app, 0.2, panels)
    for c in (chart, chart2):
        assert c.sel_line.isVisible()
        assert abs(c.sel_line.value() - t_s) < 1e-6          # the line is exactly at the row's timestamp
        a, b = c.vb.viewRange()[0]
        assert a <= t_s <= b                                   # and it is brought into view


def test_clicking_a_chart_point_selects_nearest_uart_rows_and_lists_them(app, live):
    ctx, chart, chart2, log, panels = live
    target = log.model._row(15)
    t_s = target.t_ns / 1e9 + 0.0007                          # click 0.7 ms after a log line
    chart.set_selected_time(t_s, emit=True, popup=True)
    pump(app, 0.2, panels)
    sel = log.table.selectionModel().currentIndex()
    assert sel.isValid()
    sel_row = log.model._row(sel.row())
    assert abs(sel_row.t_ns / 1e9 - t_s) < 0.01                # nearest entry, found by binary search
    assert chart.popup.isVisible()
    txt = chart.popup.text()
    assert "UART A" in txt and "UART B" in txt                 # nearest entries per source are listed
    assert chart2.sel_line.isVisible() and abs(chart2.sel_line.value() - t_s) < 1e-9


def test_zoom_and_pan_propagate_inside_a_group_and_not_outside(app, live):
    ctx, chart, chart2, log, panels = live
    chart.fit_all()
    chart._user_range(1.0, 2.5)
    pump(app, 0.1, panels)
    assert chart2.vb.viewRange()[0] == pytest.approx([1.0, 2.5], abs=1e-9)
    chart.pan_fraction(0.5)
    a, b = chart.vb.viewRange()[0]
    assert chart2.vb.viewRange()[0] == pytest.approx([a, b], abs=1e-9)
    # independent navigation when synchronisation is off for that panel
    chart2.set_sync_group("")
    chart._user_range(0.2, 0.9)
    assert chart2.vb.viewRange()[0] != pytest.approx([0.2, 0.9], abs=1e-6)
    # a group whose range-link switch is off does not propagate either
    chart2.set_sync_group("A")
    ctx.bus.groups["A"].link_range = False
    chart._user_range(3.0, 3.5)
    assert chart2.vb.viewRange()[0] != pytest.approx([3.0, 3.5], abs=1e-6)
    ctx.bus.groups["A"].link_range = True
    # different groups never talk to each other
    chart2.set_sync_group("B")
    chart._user_range(1.1, 1.6)
    assert chart2.vb.viewRange()[0] != pytest.approx([1.1, 1.6], abs=1e-6)


def test_cursor_is_shared_within_the_group(app, live):
    ctx, chart, chart2, log, panels = live
    chart._set_cursor(2.0)
    ctx.bus.emit_cursor("A", 2.0, chart)
    assert chart2.cursor_line.isVisible() and chart2.cursor_line.value() == pytest.approx(2.0)
    txt = chart2.readout.text()
    import re
    assert re.search(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}", txt)        # wall-clock timestamp in the tooltip
    assert "PPK A" in txt and "PPK B" in txt and "µA" in txt                         # a value per device
    assert len(chart2.cursor_dots.getData()[0]) == 2                                 # dots on both traces
    chart2.time_mode = "session"
    chart2._update_readout(2.0)
    assert "2.000000 s" in chart2.readout.text()


def test_window_selection_drives_exact_statistics_in_the_analysis_panel(app, live):
    ctx, chart, chart2, log, panels = live
    ana = AnalysisPanel(ctx)
    ana.show()
    ref = ("live", ctx.live.stream_ids()[0])
    chart.set_traces = None
    a, b = 1.2, 2.2
    chart.set_window(a, b)
    ana._last_key = None
    ana._tick = 7
    ana.refresh()
    stream = ctx.stream(ref)
    ref_stats = stream.stats(a * 1e9, b * 1e9)
    hdr = [ana.stats_table.horizontalHeaderItem(c).text() for c in range(ana.stats_table.columnCount())]
    col = hdr.index("PPK A")
    rows = {ana.stats_table.item(r, 0).text(): ana.stats_table.item(r, col).text() for r in range(ana.stats_table.rowCount())}
    from app.core.units import format_quantity
    assert rows["Mean"] == format_quantity(ref_stats.mean_ua, "uA", 4)
    assert rows["Max"] == format_quantity(ref_stats.max_ua, "uA", 4)
    assert rows["Charge"] == format_quantity(ref_stats.charge_uc, "uC", 4)
    basis = {ana.stats_table.item(r, 0).text(): ana.stats_table.item(r, 1).text() for r in range(ana.stats_table.rowCount())}
    assert basis["Mean"] == "M" and basis["Charge"] == "C"
    # window selected on one chart is mirrored on the synced chart
    assert chart2.region.isVisible() and chart2.region.getRegion() == pytest.approx((a, b))
    ana.cleanup()


def test_peak_detection_runs_in_background_and_marks_the_chart(app, live):
    ctx, chart, chart2, log, panels = live
    ana = AnalysisPanel(ctx)
    ana.show()
    ref = ("live", ctx.live.stream_ids()[0])
    chart.set_window(0.0, 4.0)
    ana._last_key = None
    ana._tick = 7
    ana.refresh()
    ana.peak_thr.setValue(1000.0)
    ana._run_peaks()
    end = time.time() + 5
    while ana.peak_table.rowCount() == 0 and time.time() < end:
        pump(app, 0.05, panels)
    assert ana.peak_table.rowCount() >= 3
    assert ref in ctx.peaks and all(p.peak_ua > 1000.0 for p in ctx.peaks[ref])
    pump(app, 0.3, panels)
    assert len(chart.peak_scatter.getData()[0]) > 0
    ana.cleanup()


def test_log_filter_search_and_source_selection(app, live):
    ctx, chart, chart2, log, panels = live
    total = len(log.view)
    log.search.setText("RADIO")
    log._apply_filter()
    pump(app, 0.2, panels)
    assert 0 < len(log.view) < total
    assert all("RADIO" in log.model._row(r).text for r in range(len(log.view)))
    log.act_regex.setChecked(True)
    log.search.setText("TX (start|done)$")
    log._apply_filter()
    assert len(log.view) > 0
    log.search.setText("(")
    log._apply_filter()
    assert "Invalid regular expression" in log.status.text()
    log.search.setText("")
    log._set_sources([ctx.live.uart_ids()[0]])
    assert all(log.model._row(r).source_id == ctx.live.uart_ids()[0] for r in range(len(log.view)))
    log._set_sources(None)
    assert len(log.view) >= total


def test_pattern_rule_hits_become_chart_markers_and_log_highlights(app, live):
    ctx, chart, chart2, log, panels = live
    ctx.set_rules([PatternRule("wake", r"wake #\d+", regex=True, color="#ff00ff")])
    pump(app, 2.5, panels)
    evs = ctx.live.events.all((KIND_PATTERN,))
    assert evs and all(e.label == "wake" for e in evs)
    assert len(chart._event_items) > 0
    row = next(r for r in range(len(log.view)) if "wake" in log.model._row(r).text)
    from PyQt6.QtCore import Qt
    assert log.model.data(log.model.index(row, 3), Qt.ItemDataRole.BackgroundRole) is not None


def test_markers_are_added_moved_and_stored(app, live):
    ctx, chart, chart2, log, panels = live
    chart.fit_all()
    chart._set_cursor(1.5)
    chart.add_marker_at_cursor()
    pump(app, 0.2, panels)
    marks = ctx.live.events.all((KIND_MARKER,))
    assert len(marks) == 1 and marks[0].t_ns == pytest.approx(1.5e9, abs=1)
    assert len(chart._event_items) == 1 and len(chart2._event_items) == 1
    line = next(iter(chart._event_items.values()))[0]
    line.setPos(2.0)
    chart._marker_moved("live", marks[0], line)
    assert ctx.live.events.all((KIND_MARKER,))[0].t_ns == pytest.approx(2.0e9, abs=1)


def test_log_scales_to_ring_limit_while_following(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=1, connect=False)
    ctx.live.log.max_lines = 300
    from app.storage.log_store import LogStore
    store = LogStore(max_lines=300)
    ctx.live.log = store
    ctx.manager.hub.store = store
    log = UartLogPanel(ctx)
    log.show()
    for i in range(1000):
        store.append(i * 1000, ctx.live.uart_ids()[0], f"line {i}")
        if i % 97 == 0:
            log.refresh()
    log.refresh()
    assert len(log.view) == 300 and log.model.rowCount() == 300
    assert log.model._row(0).text == "line 700" and log.model._row(299).text == "line 999"
    log.cleanup()
    ctx.shutdown()


# ---------------------------------------------------------------- workspace
def test_workspace_layout_roundtrip_and_presets(app, tmp_path):
    ctx = make_ctx(tmp_path, connect=False)
    win = MainWindow(ctx, restore_workspace=False)
    win.show()
    counts = {"side_by_side": 2, "stacked": 2, "analysis": 3, "per_device": 3, "single_chart": 1, "empty": 0,
              "dashboard": 9, "battery": 5, "wakeup": 5, "comparison": 4, "logic_view": 3,
              "devices": 8, "device": 6, "sweep": 4, "widgets": 12, "chamber": 3, "scope": 2, "luxprobe": 2, "batterysim": 8, "scripts": 1}      # 2 PPK2 x (chart, stats, control) + 2 UART logs; one device tab
    for key in PRESETS:
        win.tabs.current_tab().apply_preset(key)
        assert len(win.tabs.current_tab().panels()) == counts[key], key
    tab = win.tabs.current_tab()
    tab.apply_preset("analysis")
    tab.panels()[0].act_log.setChecked(True)
    tab.panels()[0].set_sync_group("C")
    win.tabs.new_tab("Second", preset="side_by_side")
    n_tabs = win.tabs.count()
    win.tabs.setCurrentIndex(0)
    st = win.tabs.state()
    blob = json.loads(json.dumps(st))                          # must be plain JSON
    win2 = MainWindow(ctx, restore_workspace=False)
    win2.tabs.restore(blob)
    assert win2.tabs.count() == win.tabs.count() == n_tabs
    t2 = win2.tabs.tabs()[0]
    assert sorted(p.panel_type for p in t2.panels()) == sorted(p.panel_type for p in tab.panels())
    chart2 = [p for p in t2.panels() if p.panel_type == "power_chart"][0]
    assert chart2.log_y and chart2.sync_group == "C"
    # arrangement is restored: same dock geometry ratios
    # duplicate keeps panels independent with fresh ids
    win.tabs.duplicate_tab(0)
    dup = win.tabs.tabs()[1]
    assert {p.panel_id for p in dup.panels()}.isdisjoint({p.panel_id for p in tab.panels()})
    assert len(dup.panels()) == len(tab.panels())
    win.tabs.close_tab(1)
    assert win.tabs.count() == n_tabs
    while win.tabs.count() > 1:
        win.tabs.close_tab(win.tabs.count() - 1)
    assert win.tabs.count() == 1
    win.timer.stop()
    win2.timer.stop()
    win2.close()
    win.close()


def test_closing_a_panel_cleans_up_and_tabs_can_be_reordered(app, tmp_path):
    ctx = make_ctx(tmp_path, connect=False)
    win = MainWindow(ctx, restore_workspace=False)
    tab = win.tabs.current_tab()
    tab.apply_preset("analysis")
    n_before = len(tab.panels())
    p = tab.panels()[1]
    tab.docks[p.panel_id].close()
    app.processEvents()
    assert len(tab.panels()) == n_before - 1
    win.tabs.new_tab("B", preset="single_chart")
    win.tabs.new_tab("C", preset="empty")
    last = win.tabs.count() - 1
    win.tabs.tabBar().moveTab(last, 0)
    assert win.tabs.tabText(0) == "C"
    win.timer.stop()
    win.close()


# ---------------------------------------------------------------- recording & playback in the UI
def test_open_recording_then_replay_with_synchronised_chart_and_log(app, tmp_path):
    from test_recording import run_recording
    sess, specs, path = run_recording(tmp_path / "recs", seconds=3.0)
    ctx = make_ctx(tmp_path / "ui", n_ppk=0, n_uart=0, connect=False)
    win = MainWindow(ctx, restore_workspace=False)
    win.show()
    from app.storage.recording import open_recording
    rs = open_recording(path)
    ctx.add_session(rs)
    win._open_recording_tab(rs)
    pump(app, 0.5, [])
    tab = win.tabs.current_tab()
    chart = next(p for p in tab.panels() if p.panel_type == "power_chart")
    log = next(p for p in tab.panels() if p.panel_type == "uart_log")
    chart.fit_all()
    pump(app, 0.3, tab.panels())
    assert len(chart.traces) == 2 and all(r[0] == rs.id for r in chart.traces)
    assert len(log.view) == len(rs.log)
    assert win.playback.isVisible() and ctx.playback_session == rs.id
    t0, t1 = win.playback._extent
    # replay: the playhead advances at the chosen speed and the log follows it
    win.playback.speed.setCurrentIndex(win.playback.speed.findData(2.0))
    win.playback.btn_play.setChecked(True)
    log.act_follow.setChecked(True)
    log.follow = True
    pump(app, 0.6, [win.playback] + tab.panels())
    assert t0 < ctx.playhead_s < t1
    assert 0.8 < ctx.playhead_s - t0 < 1.8                       # ~0.6 s of wall time at 2x, with timer jitter
    sel = log.table.currentIndex()
    assert sel.isValid()
    row = log.model._row(sel.row())
    assert abs(row.t_ns / 1e9 - ctx.playhead_s) < 1.0
    assert chart.play_line.isVisible() and chart.play_line.value() == pytest.approx(ctx.playhead_s)
    win.playback.btn_play.setChecked(False)
    win.playback.seek(t0 + 1.0)
    assert ctx.playhead_s == pytest.approx(t0 + 1.0)
    # annotations added while viewing are persisted next to the recording
    chart.add_marker_at(t0 + 1.2, "found it")
    assert any("found it" in l for l in (path / "events.jsonl").read_text().splitlines())
    win.timer.stop()
    win.close()


def test_two_recordings_can_be_compared(app, tmp_path):
    from test_recording import run_recording
    from app.storage.recording import open_recording
    from app.ui.panels.compare import ComparePanel
    _s, specs, p1 = run_recording(tmp_path / "a", seconds=2.5)
    _s, specs2, p2 = run_recording(tmp_path / "b", seconds=2.5)
    ctx = make_ctx(tmp_path / "ui", n_ppk=0, n_uart=0, connect=False)
    ra, rb = open_recording(p1), open_recording(p2)
    ctx.add_session(ra)
    ctx.add_session(rb)
    cmp = ComparePanel(ctx)
    sa, sb = ra.streams[specs[0].id], rb.streams[specs2[0].id]
    ta, tb = sa.time_range(), sb.time_range()
    cmp.slot_a.set((ra.id, specs[0].id), ta[0] + 2e8, ta[0] + 2e9)
    cmp.slot_b.set((rb.id, specs2[0].id), tb[0] + 2e8, tb[0] + 2e9)
    assert cmp._last is not None
    names = [cmp.table.item(r, 0).text() for r in range(cmp.table.rowCount())]
    assert "Mean" in names and "Charge" in names
    assert len(cmp.curves["A"][1].getData()[0]) > 50
    ctx.shutdown()


# ---------------------------------------------------------------- performance
def test_ui_stays_responsive_with_four_devices_streaming(app, tmp_path):
    """4 simulated PPK2 at 100 kSa/s + 2 UARTs: measure refresh cost and event-loop stalls."""
    ctx = make_ctx(tmp_path, n_ppk=4, n_uart=2)
    host = QtWidgets.QWidget()
    lay = QtWidgets.QVBoxLayout(host)
    chart, log, ana = PowerChartPanel(ctx), UartLogPanel(ctx), AnalysisPanel(ctx)
    for w in (chart, log, ana):
        w.set_sync_group("A")
        lay.addWidget(w)
    chart.act_log.setChecked(True)
    host.resize(1400, 900)
    host.show()
    pump(app, 2.0, [chart, log, ana])
    durations, stalls = [], []
    last = time.perf_counter()
    end = time.time() + 6.0
    while time.time() < end:
        t0 = time.perf_counter()
        for w in (chart, log, ana):
            w.refresh()
        durations.append((time.perf_counter() - t0) * 1000)
        app.processEvents()
        now = time.perf_counter()
        stalls.append((now - last) * 1000)
        last = now
        time.sleep(max(0.0, 1 / 30 - (time.perf_counter() - t0)))
    snap = ctx.manager.snapshot()
    rates = [h.rate_hz for h in snap.values() if h.nominal_rate_hz]
    d = np.array(durations)
    print(f"\nrefresh ms: mean {d.mean():.1f}  p95 {np.percentile(d, 95):.1f}  max {d.max():.1f}; "
          f"loop gap max {max(stalls):.0f} ms; rates {[round(r / 1000, 1) for r in rates]} kSa/s")
    assert np.percentile(d, 95) < 40.0                       # a 30 Hz refresh stays inside its budget
    assert max(stalls) < 400.0                               # the event loop never freezes
    assert all(h.dropped_exact == 0 and h.dropped_estimated == 0 for h in snap.values())
    assert all(r > 85_000 for r in rates)                    # acquisition kept the full rate while the UI drew
    for w in (chart, log, ana):
        w.cleanup()
    host.close()
    ctx.shutdown()


# ---------------------------------------------------------------- robustness
def test_editing_sync_groups_with_a_compare_panel_open_does_not_raise(app, tmp_path):
    from app.ui.panels.compare import ComparePanel
    ctx = make_ctx(tmp_path, connect=False)
    cmp = ComparePanel(ctx)
    chart = PowerChartPanel(ctx)
    ctx.bus.set_groups({"A": SyncGroup("A"), "Z": SyncGroup("Z", link_range=False)})      # emits groups_changed
    assert chart.sync_combo.findData("Z") >= 0
    cmp.cleanup()
    chart.cleanup()
    ctx.bus.set_groups({"A": SyncGroup("A")})         # panels destroyed/cleaned up: still no error
    ctx.shutdown()


def test_unhandled_exceptions_are_logged_not_fatal(app, tmp_path, monkeypatch):
    import sys
    from app.ui import crash
    monkeypatch.setenv("IPPK_CONFIG_DIR", str(tmp_path))
    old_hook = sys.excepthook
    try:
        crash.install()
        assert sys.excepthook is not old_hook
        try:
            raise ValueError("boom in a slot")
        except ValueError:
            text = crash.handle_exception(*sys.exc_info(), show_dialog=False)
        assert "boom in a slot" in text
        assert "boom in a slot" in (tmp_path / "errors.log").read_text(encoding="utf-8")
    finally:
        sys.excepthook = old_hook
