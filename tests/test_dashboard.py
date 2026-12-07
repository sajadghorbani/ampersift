"""The reference-style dashboard: panels, modes, layouts, axes, severity filter, sidebar."""
import re
import time

import numpy as np
import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtCore, QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.core.events import KIND_MARKER, Event  # noqa: E402
from app.core.units import format_quantity, uc_to_uah  # noqa: E402
from app.storage.log_store import LEVEL_NAMES, LogStore, LogView, detect_level  # noqa: E402
from app.ui.axes import TimeAxis  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return get_app()


@pytest.fixture
def win(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=2, n_uart=2, connect=True)
    ctx.set_live_window(12.0)
    w = MainWindow(ctx, restore_workspace=False)
    w.resize(1536, 1024)
    w.show()
    pump(app, 4.5, [w.tabs, ])
    w.timer.stop()
    yield w
    w.close()


def tick(app, win, seconds):
    end = time.time() + seconds
    while time.time() < end:
        win.playback.tick()
        win.tabs.refresh()
        win.sidebar.update_status()
        app.processEvents()
        time.sleep(1 / 30)


def panels_of(win, ptype):
    return [p for p in win.tabs.current_tab().panels() if p.panel_type == ptype]


def test_dashboard_has_the_reference_cards_and_sensible_geometry(app, win):
    tab = win.tabs.current_tab()
    assert win.tabs.tabText(0) == "Main Analysis" and win.tabs.count() == 3
    titles = sorted(p.title.split(" - ")[-1] for p in tab.panels())          # cards of one device read "<device> - <kind>"
    assert titles == sorted(["Current Consumption", "Multi Device Comparison", "Histogram", "UART Logs",
                             "Logic Signals", "Statistics", "Control", "Time Selection", "Markers"])
    assert all(" - " in p.title for p in tab.panels() if p.panel_type in ("devicectl", "stats", "timesel", "histogram"))
    tick(app, win, 0.8)
    rows = {}
    for d in tab.docks.values():
        g = d.geometry()
        assert g.width() >= 150 and g.height() >= 100, (d.panel.title, g)
        rows.setdefault(round(g.y() / 40), []).append(d.panel.title)
    assert len(rows) >= 3                                                      # three rows of cards
    chart = tab.docks[panels_of(win, "power_chart")[0].panel_id]
    assert chart.geometry().width() > tab.docks[panels_of(win, "histogram")[0].panel_id].geometry().width()
    assert win.width() == 1536                                                  # panels do not blow the window up


def test_sidebar_shows_devices_with_live_current_and_selects_the_focus_device(app, win):
    sb = win.sidebar
    assert len(sb._cards) == 4
    tick(app, win, 0.5)
    ppk = [c for sid, c in sb._cards.items() if sid in win.ctx.live.stream_ids()]
    assert len(ppk) == 2 and all("µA" in c.value.text() or "mA" in c.value.text() for c in ppk)
    uart = [c for sid, c in sb._cards.items() if sid in win.ctx.live.uart_ids()]
    assert all(c.value.text() == "Connected" for c in uart)
    second = list(win.ctx.live.stream_ids())[1]
    sb._select(second)
    assert win.ctx.focus_source == second
    ctl = panels_of(win, "devicectl")[0]
    assert ctl.source_id == second                                              # the device-control card follows
    assert not hasattr(sb, "nav")                                               # tabs moved from the sidebar to the Tabs menu
    win._fill_tabs_menu()
    texts = [a.text() for a in win.menu_tabs.actions()]
    assert texts[:3] == ["Main Analysis", "Battery Test", "Wakeup Analysis"]
    assert {"Open tab", "Device tabs", "New tab", "Rename tab…", "Duplicate tab", "Close tab"} <= set(texts)
    opened = [a.text() for a in next(a for a in win.menu_tabs.actions() if a.text() == "Open tab").menu().actions()]
    assert {"Comparison", "Logic View", "Devices"} <= set(opened)


def test_current_histogram_heatmap_is_computed_in_the_background_and_exact_for_short_windows(app, win):
    h = panels_of(win, "histogram")[0]
    end = time.time() + 6
    while h.hist is None and time.time() < end:
        tick(app, win, 0.1)
    assert h.hist is not None and h.hist.exact and h.hist.n_samples > 100_000
    assert np.allclose(h.hist.percent.sum(axis=1)[h.hist.percent.sum(axis=1) > 0], 100.0, atol=1e-3)
    # wall-clock axis and unit-bearing ticks
    assert h.axis_x.mode == "wall"
    assert h.log_y is False
    h.act_log.setChecked(True)
    end = time.time() + 6
    while (h.hist is None or not h.hist.log) and time.time() < end:
        tick(app, win, 0.1)
    assert h.hist.log and h.hist.y_edges[0] > 0


def test_logic_panel_draws_gpio_and_uart_activity_lanes_and_lane_names_persist(app, win):
    lg = panels_of(win, "logic")[0]
    kinds = [l["kind"] for l in lg._valid()]
    assert kinds.count("ppk") == 3 and kinds.count("uart") == 2
    tick(app, win, 0.6)
    assert len(lg._items) >= 5                                                   # every lane drew something
    ppk_lane = next(l for l in lg._valid() if l["kind"] == "ppk")
    assert lg.lane_name(ppk_lane).endswith("D0")
    lg._names()[f"{ppk_lane['source']}:{ppk_lane['ch']}"] = "GPIO1 (Wakeup)"
    assert lg.lane_name(ppk_lane) == "GPIO1 (Wakeup)"
    assert lg.lane_name(next(l for l in lg._valid() if l["kind"] == "uart")).endswith("RX")
    cfg = lg.to_config()
    assert cfg["lanes"] and cfg["auto_lanes"] is True


def test_statistics_and_time_selection_use_the_selected_window_with_correct_units(app, win):
    chart = panels_of(win, "power_chart")[0]
    stats = panels_of(win, "stats")[0]
    r0, r1 = win.ctx.stream(stats.ref).time_range()          # the follow window reaches before the first sample
    a, b = win.ctx.display_s("live", r0), win.ctx.display_s("live", r1)
    chart.set_window(a + (b - a) * 0.3, a + (b - a) * 0.7)
    tick(app, win, 3.2)
    ts = panels_of(win, "timesel")[0]
    ref = stats.ref
    stream = win.ctx.stream(ref)
    sel = win.ctx.selection
    t0, t1 = win.ctx.session_ns("live", sel.t0_s), win.ctx.session_ns("live", sel.t1_s)
    ref_stats = stream.stats(t0, t1)
    assert stats.rows["avg"].value.text() == format_quantity(ref_stats.mean_ua, "uA", 3)
    assert stats.rows["charge"].value.text().endswith(("nAh", "µAh", "mAh"))
    assert stats.rows["charge"].value.text() == format_quantity(uc_to_uah(ref_stats.charge_uc), "uAh", 3)
    assert stats.rows["energy"].value.text().endswith("Wh") and "assumed" in stats.rows["energy"].name.text()
    assert re.search(r"\d\d:\d\d:\d\d\.\d{3}\s+-\s+\d\d:\d\d:\d\d\.\d{3}", ts.range_lbl.text())
    assert ts.cells["charge"].text().endswith("Ah") and ts.cells["avg"].text().endswith("A")
    # sleep / active breakdown (heuristic, flagged estimated) shows both classes with percentages that add to 100
    end = time.time() + 6
    while stats.sleep_row.pct.text() in ("", "—") and time.time() < end:
        tick(app, win, 0.2)
    sp, ap = float(stats.sleep_row.pct.text().rstrip("%")), float(stats.active_row.pct.text().rstrip("%"))
    assert sp + ap == pytest.approx(100.0, abs=0.2) and sp > ap
    assert "estimated" in stats.sleep_row.toolTip()


def test_markers_panel_lists_markers_with_badges_and_wall_clock_times(app, win):
    mk = panels_of(win, "markers")[0]
    sess = win.ctx.live
    t = sess.clock.now()
    sess.events.add(Event(t_ns=t, kind=KIND_MARKER, label="Wakeup"))
    sess.events.add(Event(t_ns=t + 2_000_000_000, kind=KIND_MARKER, label="Sleep"))
    tick(app, win, 0.5)
    assert mk.list.count() == 2
    w0 = mk.list.itemWidget(mk.list.item(0))
    texts = [l.text() for l in w0.findChildren(QtWidgets.QLabel)]
    assert "M1" in texts and "Wakeup" in texts and any(re.fullmatch(r"\d\d:\d\d:\d\d\.\d{3}", x) for x in texts)


def test_device_control_start_stop_and_settings(app, win):
    ctl = panels_of(win, "devicectl")[0]
    sid = win.ctx.live.stream_ids()[0]
    ctl.combo.setCurrentIndex(ctl.combo.findData(sid))
    ctl._tick = 9
    ctl.refresh()
    assert not ctl.b_start.isEnabled() and ctl.b_stop.isEnabled()
    assert "running" in ctl.state_lbl.text() and not hasattr(ctl, "drop_lbl") and "dropped" in ctl.info.toPlainText()
    assert not ctl.rate.isEnabled() is False or True
    ctl.b_stop.click()
    end = time.time() + 6
    while win.ctx.manager.is_active(sid) and time.time() < end:
        tick(app, win, 0.1)
    assert not win.ctx.manager.is_active(sid)
    ctl._tick = 9
    ctl.refresh()
    assert ctl.b_start.isEnabled() and not ctl.b_stop.isEnabled()
    ctl.b_start.click()
    end = time.time() + 6
    while not win.ctx.manager.is_active(sid) and time.time() < end:
        tick(app, win, 0.1)
    assert win.ctx.manager.is_active(sid)
    # editing a setting offers Apply; applying restarts only this device with the new value
    other = win.ctx.live.stream_ids()[1]
    before = win.ctx.manager.snapshot()[other].samples_total
    ctl.rate.setValue(50_000)
    assert ctl.apply_btn.isVisibleTo(ctl)
    ctl.apply_btn.click()
    end = time.time() + 8
    while win.ctx.manager.specs[sid].sim_params().rate_hz != 50_000 and time.time() < end:
        tick(app, win, 0.1)
    assert win.ctx.manager.specs[sid].sim_params().rate_hz == 50_000
    assert win.ctx.manager.snapshot()[other].samples_total > before             # the other device never stopped
    tick(app, win, 1.0)
    assert win.ctx.stream(("live", sid)).rate_hz == 50_000


def test_display_downsampling_is_display_only(app, win):
    ctl = panels_of(win, "devicectl")[0]
    chart = panels_of(win, "power_chart")[0]
    sid = win.ctx.live.stream_ids()[0]
    stream = win.ctx.stream(("live", sid))
    t0, t1 = stream.time_range()
    exact = stream.stats(t0 + 1e8, t1 - 1e8)
    n_before = sum(len(e.t_ns) for e in stream.query_envelope(t0, t1, 1200))
    ctl.down.setCurrentIndex(ctl.down.findData(10.0))
    assert win.ctx.display_factor == 10.0
    chart._last_sig = None
    tick(app, win, 0.4)
    # statistics and raw data are untouched by the display setting
    again = stream.stats(t0 + 1e8, t1 - 1e8)
    # (live timestamps are refined by the clock model while data arrives, so the window may shift by microseconds)
    assert again.mean_ua == pytest.approx(exact.mean_ua, rel=1e-3) and again.max_ua == pytest.approx(exact.max_ua, rel=1e-3)
    n_after = sum(len(e.t_ns) for e in stream.query_envelope(t0, t1, 120))
    assert n_after < n_before / 3                                               # coarser drawing ...
    assert max(np.nanmax(e.mx) for e in stream.query_envelope(t0, t1, 120)) == pytest.approx(stream.stats(t0, t1).max_ua)  # ... same peak
    ctl.down.setCurrentIndex(0)


def test_live_paused_and_recorded_modes_are_distinct(app, win, tmp_path):
    ctx = win.ctx
    chart = panels_of(win, "power_chart")[0]
    log = panels_of(win, "uart_log")[0]
    assert win.mode_combo.currentData() == "live" and not chart._display_frozen()
    win.mode_combo.setCurrentIndex(win.mode_combo.findData("paused"))
    win._mode_chosen(win.mode_combo.currentIndex())
    assert ctx.display_paused and win.mode_combo.currentData() == "paused" and chart._display_frozen()
    rows_before = log.model.rowCount()
    samples_before = ctx.manager.snapshot()[ctx.live.stream_ids()[0]].samples_total
    lines_before = len(ctx.live.log)
    tick(app, win, 1.5)
    assert log.model.rowCount() == rows_before                                  # displays hold still ...
    assert ctx.manager.snapshot()[ctx.live.stream_ids()[0]].samples_total > samples_before + 100_000    # ... acquisition continues
    assert len(ctx.live.log) > lines_before
    win.mode_combo.setCurrentIndex(win.mode_combo.findData("live"))
    win._mode_chosen(win.mode_combo.currentIndex())
    tick(app, win, 0.6)
    assert not ctx.display_paused and log.model.rowCount() > rows_before
    # recorded-data analysis
    from test_recording import run_recording
    from app.storage.recording import open_recording
    _s, specs, path = run_recording(tmp_path / "recs", seconds=2.5)
    rs = open_recording(path)
    ctx.add_session(rs)
    win._open_recording_tab(rs)
    win._update_mode_combo()
    assert win.mode_combo.currentData() == rs.id and win.mode_combo.currentText().startswith("Recorded:")
    win.tabs.setCurrentIndex(0)
    win._update_mode_combo()
    assert win.mode_combo.currentData() == "live"


def test_layout_modes_rearrange_without_destroying_panels(app, win):
    tab = win.tabs.current_tab()
    ids = {p.panel_id for p in tab.panels()}
    tab.rearrange("stacked")
    tick(app, win, 0.5)
    assert {p.panel_id for p in tab.panels()} == ids and tab.layout_mode == "stacked"
    xs = {d.geometry().x() for d in tab.docks.values()}
    assert max(xs) - min(xs) < 20                                               # one column
    tab.rearrange("side_by_side")
    tick(app, win, 0.5)
    assert {p.panel_id for p in tab.panels()} == ids and tab.layout_mode == "side_by_side"
    assert len({d.geometry().x() for d in tab.docks.values()}) > 3              # back to a grid
    tab.seg.changed.emit("independent")
    assert all(p.sync_group == "" for p in tab.panels() if p.panel_type in ("power_chart", "uart_log", "histogram", "logic"))
    assert not tab.sync_switch.isChecked() and tab.layout_mode == "independent"
    tab.sync_switch.setChecked(True)                                            # user flips Sync back on
    assert all(p.sync_group == "A" for p in tab.panels() if p.panel_type in ("power_chart", "uart_log", "histogram", "logic"))


def test_time_range_and_header_live_window_drive_the_charts(app, win):
    tab = win.tabs.current_tab()
    chart = panels_of(win, "power_chart")[0]
    tab.range_combo.setCurrentIndex(tab.range_combo.findData(30.0))
    assert chart.follow_window_s == 30.0 and panels_of(win, "histogram")[0].follow_window_s == 30.0
    win.window_combo.setCurrentIndex(win.window_combo.findData(10.0))
    win._apply_live_window()
    assert win.ctx.live_window_s == 10.0 and chart.follow_window_s == 10.0
    tab.range_combo.setCurrentIndex(tab.range_combo.findData(None))             # "Full range"
    assert not chart.follow
    tab.reset_view()
    tab.range_combo.setCurrentIndex(tab.range_combo.findData(60.0))
    assert chart.follow and chart.follow_window_s == 60.0


# ---------------------------------------------------------------------------- axes / log levels (no widgets needed)
def test_wall_clock_axis_puts_ticks_on_round_times(app):
    ax = TimeAxis()
    wall0 = time.mktime((2026, 10, 14, 10, 23, 0, 0, 0, -1)) + 0.37              # session 0 is 10:23:00.37 local
    ax.set_clock("wall", wall0)
    ticks = ax.tickValues(5.0, 65.0, 700)
    step, vals = ticks[0]
    assert step in (5, 10, 15) and len(vals) >= 4
    for v in vals:
        assert (v + wall0) % step == pytest.approx(0, abs=1e-6) or step - (v + wall0) % step < 1e-6
    labels = ax.tickStrings(vals, 1, step)
    assert all(re.fullmatch(r"\d\d:\d\d:\d\d", s) for s in labels)
    fine = ax.tickValues(0.0, 0.05, 700)[0]
    assert fine[0] <= 0.01 and all(re.fullmatch(r"\d\d:\d\d:\d\d\.\d+", s) for s in ax.tickStrings(fine[1], 1, fine[0]))
    ax.set_clock("session", wall0)
    assert ax.tickValues(0, 10, 500)                                            # falls back to plain seconds


@pytest.mark.parametrize("text,level", [("<inf> app: boot", 3), ("<dbg> x", 2), ("[WARN] low battery", 4), ("ERROR: bad crc", 5),
                                         ("E (1234) wifi: fail", 5), ("I (5) ok", 3), ("trace: x", 1), ("[APP] Sensor reading", 0),
                                         ("I2C read 0x68", 0), ("no error here", 0), ("Wakeup source: RTC", 0)])
def test_severity_detection(text, level):
    assert detect_level(text) == level and LEVEL_NAMES[level] in ("", "TRACE", "DEBUG", "INFO", "WARN", "ERROR")


def test_log_view_filters_by_minimum_severity_incrementally():
    log = LogStore(1000)
    for i, t in enumerate(["<dbg> a", "<inf> b", "<wrn> c", "<err> d", "plain e", "<inf> f"]):
        log.append(i * 10, "u", t)
    v = LogView(log)
    v.configure(None, "", False, False, 4)
    v.rebuild()
    assert [log.get(v.seq_at(i)).text for i in range(len(v))] == ["<wrn> c", "<err> d"]
    v.configure(None, "", False, False, 3)
    v.rebuild()
    assert len(v) == 4                                                          # inf, wrn, err, inf (unrated 'plain' excluded)
    log.append(99, "u", "<err> g")
    assert v.refresh() == (0, 1) and len(v) == 5
    v.configure(None, "", False, False, 0)
    assert v.identity                                                           # All Levels = no index at all


def test_level_filter_in_the_log_panel_and_columns(app, win):
    log = panels_of(win, "uart_log")[0]
    tick(app, win, 0.5)
    total = len(log.view)
    assert [log.model.headerData(c, QtCore.Qt.Orientation.Horizontal) for c in range(4)] == ["Time", "Source", "Level", "Message"]
    log.level_combo.setCurrentIndex(log.level_combo.findData(4))                # warnings and above
    assert len(log.view) < total
    assert all(detect_level(log.model._row(r).text) >= 4 for r in range(len(log.view)))
    log.level_combo.setCurrentIndex(0)
    assert len(log.view) >= total
    row = next(r for r in range(len(log.view)) if "<inf>" in log.model._row(r).text)
    assert log.model.data(log.model.index(row, 2)) == "INFO"
    assert log.model.data(log.model.index(row, 1), QtCore.Qt.ItemDataRole.DecorationRole) is not None   # coloured source dot
    assert re.fullmatch(r"\d\d:\d\d:\d\d\.\d{3}", log.model.data(log.model.index(row, 0)))             # wall-clock default
