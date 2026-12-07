"""Instrument Chart card: one stacked plot per channel of a multimeter / power supply on the shared timeline.

Simulated SCPI links only (no hardware): drawing, channel stacking, live follow, hover / selection sync, device and channel
menus, persistence, CSV export, workspace presets and replay of a recording.
"""
import copy
import csv
import json
import math
import time
import uuid

import numpy as np
import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtCore, QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.devices.specs import KIND_METER, KIND_PSU, SourceSpec  # noqa: E402
from app.storage.recording import open_recording  # noqa: E402
from app.storage.series_stream import Channel, SeriesStream, fmt_value  # noqa: E402
from app.storage.session import SourceInfo  # noqa: E402
from app.ui import workers  # noqa: E402
from app.ui.panels.series_chart import SeriesChartPanel  # noqa: E402
from app.ui.workspace import PANEL_TYPES, TAB_NAMES, TAB_PRESETS, WorkspaceTab, WorkspaceTabs, create_panel  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return get_app()


@pytest.fixture(scope="module")
def bench(app, tmp_path_factory):
    """A live context with a simulated multimeter and power supply that have been streaming for a while."""
    ctx = make_ctx(tmp_path_factory.mktemp("series"), n_ppk=0, n_uart=0, connect=False)
    ctx.set_live_window(20.0)
    ctx.meter = ctx.manager.add(SourceSpec.new(KIND_METER, "DMM", simulated=True, speed="F"))
    ctx.psu = ctx.manager.add(SourceSpec.new(KIND_PSU, "Bench PSU", simulated=True))
    ctx.manager.connect_all()
    end = time.time() + 8
    while time.time() < end and not (ctx.series(("live", ctx.meter.id)).n > 12 and ctx.series(("live", ctx.psu.id)).n > 6):
        app.processEvents()
        time.sleep(0.05)
    yield ctx
    ctx.shutdown()


def meter_ref(ctx):
    return ("live", ctx.meter.id)


def psu_ref(ctx):
    return ("live", ctx.psu.id)


@pytest.fixture
def host(app):
    made = []

    def build(ctx, ref=None, size=(900, 640), group="A", **cfg):
        p = create_panel(ctx, "series", config=dict(cfg, sync_group=group))
        if ref is not None:
            p.set_device(ref)
        w = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(w)
        lay.addWidget(p)
        w.resize(*size)
        w.show()
        made.append((w, p))
        pump(app, 0.4, [p])
        return p

    yield build
    for w, p in made:
        p.cleanup()
        w.close()


def scene_at(panel, t, lane=0):
    vb = panel._lanes[lane].vb
    y0, y1 = vb.viewRange()[1]
    return vb.mapViewToScene(QtCore.QPointF(t, (y0 + y1) / 2))


def curve_x(lane):
    return lane.curve.getData()[0]


def view_t(panel, frac=0.7):
    a, b = panel.vb.viewRange()[0]
    return a + (b - a) * frac


# ------------------------------------------------------------------------------------- registration / context
def test_panel_type_is_registered_and_context_lists_the_instruments(bench):
    assert PANEL_TYPES["series"] == ("Instrument Chart", SeriesChartPanel)
    refs = bench.all_series_refs()
    assert set(refs) == {meter_ref(bench), psu_ref(bench)} and bench.all_power_refs() == []
    assert bench.series(meter_ref(bench)) is bench.live.series[bench.meter.id]
    assert bench.series(("live", "nope")) is None and bench.series(("gone", "x")) is None


# ------------------------------------------------------------------------------------------------- drawing
def test_the_multimeter_chart_draws_its_one_channel_with_unit_and_readout(app, bench, host):
    p = host(bench, meter_ref(bench))
    pump(app, 0.6, [p])
    assert p.title == "DMM - Chart" and len(p._lanes) == 1
    lane = p._lanes[0]
    xs, ys = lane.curve.getData()
    assert len(xs) > 5 and len(xs) == len(ys) and all(math.isfinite(v) for v in ys)
    assert lane.unit == "V" and lane.color == bench.live.source_color(bench.meter.id)
    x0, x1 = p.vb.viewRange()[0]
    assert x0 <= xs[-1] <= x1 + 1                                        # the newest reading is in view
    ymin, ymax = lane.vb.viewRange()[1]
    assert ymin < min(ys) and max(ys) < ymax                             # y fitted to the visible readings
    assert lane.text.isVisible() and "V" in lane.text.toPlainText() and "min" in lane.text.toPlainText()
    ax = lane.axis_y.tickStrings([3.3, 3.31], 1, 0.01)
    assert all(s.endswith(" V") for s in ax)
    assert p.glw.ci.layout.count() >= 1 and not [w for w in p.findChildren(QtWidgets.QLabel) if w.isVisible() and w.text()]


def test_an_empty_chart_without_instruments_has_no_text_blocks(app, host, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    p = host(ctx)
    pump(app, 0.3, [p])
    assert p.ref is None and p.title == "Instrument Chart" and len(p._lanes) == 1
    assert not p._lanes[0].text.isVisible() and len(curve_x(p._lanes[0])) == 0
    assert not any(isinstance(w, QtWidgets.QLabel) and w.isVisible() and w.text() for w in p.findChildren(QtWidgets.QLabel))
    ctx.shutdown()


def test_the_supply_chart_stacks_voltage_and_current_x_linked(app, bench, host):
    p = host(bench, psu_ref(bench))
    pump(app, 0.5, [p])
    assert [l.name for l in p._lanes] == ["V", "I"] and [l.unit for l in p._lanes] == ["V", "A"]
    assert p._lanes[0].plot is p.plot and p._lanes[1].plot.getViewBox().linkedView(0) is p.vb
    top, bottom = p._lanes
    assert top.plot.getAxis("bottom").isVisible() is False and bottom.plot.getAxis("bottom").isVisible()
    assert top.vb.sceneBoundingRect().bottom() <= bottom.vb.sceneBoundingRect().top() + 1     # stacked, not overlaid
    assert len(curve_x(top)) > 3 and len(curve_x(bottom)) > 3
    t0 = p.vb.viewRange()[0][0]
    bottom.vb.setXRange(t0 + 2, t0 + 9, padding=0)                       # zooming one plot zooms them all
    assert p.vb.viewRange()[0] == pytest.approx([t0 + 2, t0 + 9], abs=1e-6)
    assert top.vb.viewRange()[0] == pytest.approx([t0 + 2, t0 + 9], abs=1e-6)
    for lane in p._lanes:
        assert lane.axis_y.width() == pytest.approx(p.axis_y.width())    # left axes line up


def test_channel_menu_adds_power_and_draws_the_setpoint_inside_the_voltage_plot(app, bench, host):
    p = host(bench, psu_ref(bench))
    menu = QtWidgets.QMenu()
    p.fill_card_menu(menu)
    channels = next(a for a in menu.actions() if a.text() == "Channels").menu()
    assert [a.text() for a in channels.actions()] == ["V [V]", "I [A]", "P [W]", "Vset [V]"]
    assert [a.isChecked() for a in channels.actions()] == [True, True, False, False]
    channels.actions()[2].toggle()                                       # P
    pump(app, 0.3, [p])
    assert [l.name for l in p._lanes] == ["V", "I", "P"] and p._lanes[2].unit == "W"
    channels.actions()[3].toggle()                                       # Vset: a dashed line in the V plot, no plot of its own
    pump(app, 0.3, [p])
    assert [l.name for l in p._lanes] == ["V", "I", "P"] and len(p._lanes[0].setpoint.getData()[0]) > 3
    assert len(p._lanes[1].setpoint.getData()[0]) == 0
    p.set_channel("V", False)                                            # without the V plot the setpoint gets its own
    pump(app, 0.3, [p])
    assert [l.name for l in p._lanes] == ["I", "P", "Vset"]
    p.set_channel("Vset", False)
    p.set_channel("I", False)
    p.set_channel("P", False)
    pump(app, 0.2, [p])
    assert len(p._lanes) == 1 and not p._lanes[0].name                   # nothing enabled: one blank plot
    menu.deleteLater()


def synthetic(ctx, name="Synth", channels=None, n=0, step_ns=10**8):
    """A multimeter-like source in the live session whose readings the test writes itself."""
    sid = uuid.uuid4().hex[:8]
    st = SeriesStream(sid, name, channels or [Channel("DCV", "V")], color="#ffd23f", keep_all=True)
    ctx.live.register_source(SourceInfo(sid, KIND_METER, name, "#ffd23f"))
    ctx.live.add_series(st)
    for i in range(n):
        st.append(i * step_ns, [3.3 + 0.01 * math.sin(i / 50.0)] * len(st.channels))
    return ("live", sid), st


def test_a_unit_change_hides_readings_in_the_old_unit_and_relabels_the_axis(app, host, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    ref, st = synthetic(ctx, n=10)
    st.set_channels([Channel("RES", "Ω")], t_ns=10 * 10**8)
    for i in range(10, 20):
        st.append(i * 10**8, [1000.0 + i])
    assert SeriesChartPanel._unit_run_start(st, 0, 19 * 10**8) == 10 * 10**8
    assert SeriesChartPanel._unit_run_start(st, 0, 5 * 10**8) is None
    assert st.channels_at(5 * 10**8)[0].unit == "V" and st.channels_at(15 * 10**8)[0].unit == "Ω"
    p = host(ctx, ref)
    p.follow = False
    p.vb.setXRange(ctx.display_s("live", 0) - 1, ctx.display_s("live", 20 * 10**8) + 1, padding=0)
    pump(app, 0.4, [p])
    lane = p._lanes[0]
    ys = lane.curve.getData()[1]
    assert lane.unit == "Ω" and len(ys) == 10 and min(ys) >= 1000.0          # the volts are not drawn on an ohm axis
    q = host(ctx, ref)
    q.follow = False
    q.vb.setXRange(ctx.display_s("live", 0) - 1, ctx.display_s("live", 8 * 10**8), padding=0)     # a view that ends before the change
    pump(app, 0.4, [q])
    assert q._lanes[0].unit == "V" and len(q._lanes[0].curve.getData()[1]) == 10
    q._mouse_moved(scene_at(q, ctx.display_s("live", 3 * 10**8)))              # the cursor reads in the unit of its time
    assert " V" in q._lanes[0].text.toPlainText().split("cursor")[1]
    p._mouse_moved(scene_at(p, ctx.display_s("live", 12 * 10**8)))
    assert "kΩ" in p._lanes[0].text.toPlainText() or "Ω" in p._lanes[0].text.toPlainText()
    ctx.shutdown()


def test_long_streams_are_decimated_with_a_min_max_band_and_overload_leaves_a_gap(app, host, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    ref, st = synthetic(ctx, n=30000, step_ns=10**7)                           # 300 s of 100 readings / s
    st.append(30000 * 10**7, [float("nan")])
    st.append(30001 * 10**7, [3.3])
    p = host(ctx, ref, size=(700, 400))
    p.follow = False
    p.fit_all()
    pump(app, 0.5, [p])
    lane = p._lanes[0]
    xs, ys = lane.curve.getData()
    assert 100 < len(xs) <= p.vb.width() * 2 and len(xs) < 3000               # one bucket per pixel column or so
    assert len(lane.band.getData()[0]) > 100                                  # the min / max band is there
    p.vb.setXRange(ctx.display_s("live", 29960 * 10**7), ctx.display_s("live", 30004 * 10**7), padding=0)
    pump(app, 0.4, [p])
    xs, ys = lane.curve.getData()
    assert len(xs) < 1500 and np.isnan(ys).any() and len(lane.band.getData()[0]) == 0     # raw readings: no band, a gap
    assert lane.curve.opts["connect"] == "finite"
    p._mouse_moved(scene_at(p, ctx.display_s("live", 30000 * 10**7)))
    assert "overload" in lane.text.toPlainText()
    ctx.shutdown()


def test_a_frozen_view_with_no_new_readings_is_not_redrawn(app, host, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    ref, st = synthetic(ctx, n=200)
    p = host(ctx, ref)
    p.follow = False
    pump(app, 0.4, [p])
    calls = []
    orig = p._lanes[0].curve.setData
    p._lanes[0].curve.setData = lambda *a, **k: (calls.append(1), orig(*a, **k))[1]
    p._dirty = True
    pump(app, 0.3, [p])
    assert calls == []                                                          # same view, same version: nothing to do
    st.append(200 * 10**8, [3.3])
    pump(app, 0.3, [p])
    assert len(calls) >= 1                                                      # a new reading redraws
    n = len(calls)
    p.vb.setXRange(*p.vb.viewRange()[0][:1], p.vb.viewRange()[0][1] + 7, padding=0)
    pump(app, 0.3, [p])
    assert len(calls) > n                                                       # and so does a view change
    p._lanes[0].curve.setData = orig
    ctx.shutdown()


# -------------------------------------------------------------------------------------------- live follow
def test_the_chart_follows_live_data_and_redraws_only_when_something_changed(app, bench, host):
    p = host(bench, meter_ref(bench))
    assert p.follow and p.follow_window_s == pytest.approx(20.0)
    pump(app, 0.8, [p])
    a, b = p.vb.viewRange()[0]
    assert b - a == pytest.approx(20.0, abs=1e-3)
    last = bench.series(meter_ref(bench)).time_range()[1]
    assert abs(bench.display_s("live", last) - b) < 21 and a < bench.display_s("live", last) <= b + 1
    n0 = len(curve_x(p._lanes[0]))
    pump(app, 1.5, [p])
    assert len(curve_x(p._lanes[0])) >= n0                                # keeps growing with the stream
    assert p.vb.viewRange()[0][1] >= b                                    # and the window moved with it
    bench.live_window_s = 20.0
    bench.set_live_window(10.0)
    pump(app, 0.2, [p])
    assert p.follow_window_s == pytest.approx(10.0)
    bench.set_live_window(20.0)


def test_zooming_by_hand_stops_following_and_is_shared_with_the_group(app, bench, host):
    p, other = host(bench, meter_ref(bench)), host(bench, psu_ref(bench))
    pump(app, 0.3, [p, other])
    a, b = p.vb.viewRange()[0]
    p._lanes[0].vb.setXRange(a + 5, a + 10, padding=0)
    p._manual_range()
    assert not p.follow
    assert other.vb.viewRange()[0] == pytest.approx([a + 5, a + 10], abs=1e-6) and not other.follow
    assert other._lanes[1].vb.viewRange()[0] == pytest.approx([a + 5, a + 10], abs=1e-6)
    pump(app, 0.3, [p, other])
    assert p.vb.viewRange()[0] == pytest.approx([a + 5, a + 10], abs=1e-6)
    p.set_time_range(30.0)                                                # the tab's time range re-enables following
    assert p.follow and p.follow_window_s == 30.0


def test_choosing_follow_live_keeps_the_zoom_the_chart_has(app, bench, host):
    """Zoomed to 2 s, *Follow live* only scrolls to the newest data: it does not jump back to the 20 s window the chart had before."""
    p = host(bench, meter_ref(bench))
    pump(app, 0.3, [p])
    b = p.vb.viewRange()[0][1]
    p._lanes[0].vb.setXRange(b - 4, b - 2, padding=0)
    p._manual_range()
    assert not p.follow and p.follow_window_s == pytest.approx(20.0)
    menu = QtWidgets.QMenu()
    p.fill_all_menu(menu)
    next(a for a in menu.actions() if a.text() == "Follow live").trigger()
    assert p.follow and p.follow_window_s == pytest.approx(2.0, abs=1e-3)
    pump(app, 1.0, [p])
    a2, b2 = p.vb.viewRange()[0]
    assert b2 - a2 == pytest.approx(2.0, abs=1e-3) and b2 > b - 2                      # the same 2 s, moved on with the readings
    p.set_follow(False)                                                                  # off and on again keeps the zoom it has then
    p._lanes[0].vb.setXRange(b2 - 1, b2, padding=0)
    p._manual_range()
    p.set_follow(True)
    assert p.follow_window_s == pytest.approx(1.0, abs=1e-3)
    p.set_follow(True)                                                                   # already following: nothing changes
    assert p.follow_window_s == pytest.approx(1.0, abs=1e-3)


def test_the_current_chart_keeps_its_zoom_when_follow_is_switched_on_but_not_when_a_window_is_chosen(app, bench):
    p = create_panel(bench, "power_chart", config={"sync_group": ""})
    p.act_follow.setChecked(False)
    p.vb.setXRange(10.0, 13.0, padding=0)
    p.act_follow.trigger()                                                              # a click on Follow
    assert p.follow and p.follow_window_s == pytest.approx(3.0, abs=1e-3)
    p.act_follow.setChecked(False)
    p._set_window(30.0)                                                                  # the Window menu: that length, not the zoom
    assert p.follow and p.follow_window_s == 30.0
    p.act_follow.setChecked(False)
    p.vb.setXRange(20.0, 25.0, padding=0)
    p.act_follow.trigger()
    assert p.follow_window_s == pytest.approx(5.0, abs=1e-3)
    p.cleanup()


# --------------------------------------------------------------------------------- cursor and selection
def test_hover_shows_the_value_at_the_cursor_on_every_plot_and_card(app, bench, host):
    p, other = host(bench, psu_ref(bench)), host(bench, meter_ref(bench))
    pump(app, 0.5, [p, other])
    st = bench.series(psu_ref(bench))
    t = view_t(p, 0.9)
    p._mouse_moved(scene_at(p, t, lane=1))                                # hover the lower plot
    assert p.cursor_line.isVisible() and all(l.overlays[0].isVisible() for l in p._lanes)
    assert all(l.overlays[0].value() == pytest.approx(t, abs=1e-6) for l in p._lanes)
    assert other.cursor_line.isVisible() and other._lanes[0].overlays[0].value() == pytest.approx(t, abs=1e-6)
    t_ns, vals = st.sample_near(int(bench.session_ns("live", t)))
    assert fmt_value(float(vals[0]), "V") in p._lanes[0].text.toPlainText() and "cursor" in p._lanes[0].text.toPlainText()
    assert fmt_value(float(vals[1]), "A") in p._lanes[1].text.toPlainText()
    assert len(p._lanes[0].hit.getData()[0]) == 1                          # a dot marks the reading
    p._mouse_left()
    assert not p.cursor_line.isVisible() and not other.cursor_line.isVisible()
    assert not any(l.overlays[0].isVisible() for l in p._lanes) and "cursor" not in p._lanes[0].text.toPlainText()
    other._mouse_moved(scene_at(other, t))                                 # and from the other card back
    assert p.cursor_line.isVisible() and p._lanes[1].overlays[0].isVisible()
    other._mouse_left()


def test_a_selected_window_is_shared_and_drives_the_min_mean_max_line(app, bench, host):
    p, other = host(bench, psu_ref(bench)), host(bench, meter_ref(bench))
    pump(app, 0.5, [p, other])
    st = bench.series(psu_ref(bench))
    a, b = view_t(p, 0.55), view_t(p, 0.9)
    other._select_drag(a, b, True)                                         # shift-drag on the other card
    assert p.region.isVisible() and p.region.getRegion() == pytest.approx((a, b), abs=1e-6)
    assert all(l.overlays[3].isVisible() and l.overlays[3].getRegion() == pytest.approx((a, b), abs=1e-6) for l in p._lanes)
    assert bench.selection.explicit and bench.selection.origin is other
    s = st.stats(int(bench.session_ns("live", a)), int(bench.session_ns("live", b)), 0)
    txt = p._lanes[0].text.toPlainText()
    assert txt.count("sel · min") == 1 and fmt_value(s.max, "V") in txt and fmt_value(s.mean, "V") in txt
    p._select_drag(a, b - 1, True)
    assert other.region.getRegion() == pytest.approx((a, b - 1), abs=1e-6)
    bench.bus.emit_window("A", float("nan"), float("nan"), other)         # cleared elsewhere
    assert not p.region.isVisible() and not any(l.overlays[3].isVisible() for l in p._lanes)
    assert "view · min" in p._lanes[0].text.toPlainText()


def test_independent_chart_ignores_the_group(app, bench, host):
    p, lone = host(bench, meter_ref(bench)), host(bench, meter_ref(bench), group="")
    pump(app, 0.3, [p, lone])
    p._mouse_moved(scene_at(p, view_t(p)))
    assert not lone.cursor_line.isVisible()
    p._mouse_left()


# -------------------------------------------------------------------------------------------- device menu
def test_device_menu_lists_every_instrument_and_switches_the_chart(app, bench, host):
    p = host(bench, meter_ref(bench))
    menu = QtWidgets.QMenu()
    p.fill_card_menu(menu)
    dev = next(a for a in menu.actions() if a.text() == "Device").menu()
    assert [a.text() for a in dev.actions()] == ["DMM", "Bench PSU"] and [a.isChecked() for a in dev.actions()] == [True, False]
    dev.actions()[1].trigger()
    pump(app, 0.4, [p])
    assert p.ref == psu_ref(bench) and p.title == "Bench PSU - Chart"
    assert [l.name for l in p._lanes] == ["V", "I"] and len(curve_x(p._lanes[1])) > 3
    menu2 = QtWidgets.QMenu()
    p.fill_all_menu(menu2)
    dev2 = next(a for a in menu2.actions() if a.text() == "Device").menu()
    assert [a.isChecked() for a in dev2.actions()] == [False, True]
    dev2.actions()[0].trigger()
    pump(app, 0.3, [p])
    assert p.ref == meter_ref(bench) and [l.name for l in p._lanes] == ["DCV"] and p.title == "DMM - Chart"
    names = [a.text() for a in menu2.actions()]
    assert "Export CSV…" in names and "Follow live" in names
    menu.deleteLater()
    menu2.deleteLater()


def test_the_sidebar_focus_moves_an_unpinned_chart_but_not_a_pinned_one(app, bench, host):
    free, pinned = host(bench, meter_ref(bench)), host(bench, meter_ref(bench), pinned=True)
    bench.set_focus_source(bench.psu.id)
    assert free.ref == psu_ref(bench) and pinned.ref == meter_ref(bench)
    bench.set_focus_source("")


# ------------------------------------------------------------------------------------------ persistence
def test_config_round_trip_keeps_device_channels_and_follow(app, bench, host):
    p = host(bench, psu_ref(bench))
    p.set_channel("P", True)
    p.set_channel("I", False)
    p.follow = False
    p.pinned = True
    cfg = json.loads(json.dumps(p.to_config()))
    assert cfg["device"] == list(psu_ref(bench)) and cfg["channels"] == ["V", "P"] and cfg["follow"] is False
    q = host(bench, **{k: v for k, v in cfg.items() if k != "sync_group"}, group=cfg["sync_group"])
    pump(app, 0.4, [q])
    assert q.ref == psu_ref(bench) and q.enabled_channels() == ["V", "P"] and not q.follow and q.pinned
    assert [l.name for l in q._lanes] == ["V", "P"] and q.title == p.title


def test_a_saved_instrument_that_is_not_connected_yet_is_adopted_when_it_appears(app, bench, host, tmp_path):
    cfg = {"device": list(meter_ref(bench)), "pinned": True}
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    p = host(ctx, **cfg)
    assert p.ref is None and p.to_config()["device"] == list(meter_ref(bench))   # kept for the next save
    spec = copy.deepcopy(bench.meter)
    ctx.manager.add(spec)
    ctx.sources_changed.emit()
    assert p.ref == ("live", spec.id) and p.title == "DMM - Chart"
    ctx.shutdown()


def test_a_workspace_tab_restores_the_chart_with_its_settings(app, bench):
    tab = WorkspaceTab(bench, "t")
    c = tab.add_panel("series", {"sync_group": "A", "device": list(psu_ref(bench)), "channels": ["V", "I", "P"]})
    st = json.loads(json.dumps(tab.state()))
    fresh = WorkspaceTab(bench, "u")
    fresh.restore(st)
    q = fresh.panels()[0]
    assert q.panel_type == "series" and q.ref == psu_ref(bench) and q.enabled_channels() == ["V", "I", "P"]
    assert c.sync_group == q.sync_group == "A"
    tab.clear()
    fresh.clear()


# ------------------------------------------------------------------------------------------------ export
def test_export_writes_the_selected_window_or_the_visible_range(app, bench, host, tmp_path, monkeypatch):
    p = host(bench, psu_ref(bench))
    pump(app, 0.4, [p])
    st = bench.series(psu_ref(bench))
    out = tmp_path / "psu.csv"
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: (str(out), "")))
    a, b = view_t(p, 0.4), view_t(p, 0.9)
    p._select_drag(a, b, True)
    task = p.export_csv()
    assert task is not None
    end = time.time() + 5
    while time.time() < end and task in workers._ACTIVE:
        app.processEvents()
        time.sleep(0.02)
    t, v = st.rows(int(bench.session_ns("live", a)), int(bench.session_ns("live", b)))
    with open(out, newline="", encoding="utf-8") as fh:
        rows = list(csv.reader(fh))
    assert rows[0] == ["time_s", "wall_s", "V [V]", "I [A]", "P [W]", "Vset [V]"] and len(rows) - 1 == len(t) > 2
    p.region.setVisible(False)
    out2 = tmp_path / "all.csv"
    assert p.export_csv(str(out2)) is not None
    end = time.time() + 5
    while time.time() < end and not out2.exists():
        app.processEvents()
        time.sleep(0.02)
    time.sleep(0.2)
    app.processEvents()
    with open(out2, newline="", encoding="utf-8") as fh:
        assert len(list(csv.reader(fh))) - 1 >= len(t)


def test_export_cancelled_in_the_dialog_writes_nothing(app, bench, host, tmp_path, monkeypatch):
    p = host(bench, meter_ref(bench))
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: ("", "")))
    assert p.export_csv() is None


# ------------------------------------------------------------------------------------- presets and tabs
def test_instruments_preset_gives_every_instrument_a_chart_and_a_control_card(app, bench):
    assert "instruments" in TAB_PRESETS and TAB_NAMES["instruments"] == "Instruments"
    tab = WorkspaceTab(bench, "Instruments")
    tab.apply_preset("instruments")
    charts = [p for p in tab.panels() if p.panel_type == "series"]
    ctls = [p for p in tab.panels() if p.panel_type == "devicectl"]
    assert sorted(c.ref for c in charts) == sorted([meter_ref(bench), psu_ref(bench)]) and all(c.pinned for c in charts)
    assert sorted(c.source_id for c in ctls) == sorted([bench.meter.id, bench.psu.id]) and all(c.pinned for c in ctls)
    assert {c.title for c in charts} == {"DMM - Chart", "Bench PSU - Chart"}
    assert all(c.sync_group == "A" for c in charts)
    tab.clear()


def test_instruments_preset_without_instruments_is_an_empty_layout(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=1, n_uart=0, connect=False)
    tab = WorkspaceTab(ctx, "Instruments")
    tab.apply_preset("instruments")
    assert tab.panels() == []
    tab.clear()
    ctx.shutdown()


def test_a_device_tab_for_an_instrument_shows_its_chart_and_control_card(app, bench):
    tabs = WorkspaceTabs(bench)
    tab = tabs.open_device_tab(bench.psu.id)
    types = sorted(p.panel_type for p in tab.panels())
    assert types == ["devicectl", "series"] and tab.preset_arg == bench.psu.id and tab.name == "Bench PSU"
    assert tabs.open_device_tab(bench.psu.id) is tab and tabs.count() == 1
    chart = next(p for p in tab.panels() if p.panel_type == "series")
    ctl = next(p for p in tab.panels() if p.panel_type == "devicectl")
    assert chart.ref == psu_ref(bench) and chart.pinned and ctl.source_id == bench.psu.id and ctl.pinned
    other = tabs.open_device_tab(bench.meter.id)
    assert other is not tab and tabs.count() == 2
    tab.rearrange("stacked")
    tab.rearrange("side_by_side")
    assert len(tab.panels()) == 2
    tabs.clear_all()


def test_add_panel_from_the_menu_joins_the_shared_timeline(app, bench):
    tab = WorkspaceTab(bench, "t")
    p = tab.add_panel("series", {})
    assert p.sync_group == "A" and p.ref in bench.all_series_refs()
    tab.clear()


# ------------------------------------------------------------------------------------------------ replay
def test_a_recorded_session_replays_its_readings_on_the_chart(app, bench, host):
    ctx = bench
    ctx.start_recording("series-replay")
    time.sleep(1.6)
    rec = ctx.recorder
    path = rec.stop()
    replay = open_recording(path)
    ctx.add_session(replay)
    try:
        ref = (replay.id, ctx.psu.id)
        assert ref in ctx.all_series_refs() and ctx.series(ref).n > 3
        p = host(ctx, ref)
        p.set_time_range(None)                                            # fit all
        pump(app, 0.4, [p])
        assert p.title.startswith("Bench PSU") and [l.name for l in p._lanes] == ["V", "I"]
        xs = curve_x(p._lanes[0])
        assert len(xs) == ctx.series(ref).n or len(xs) > 3
        t0, t1 = ctx.display_s(replay.id, ctx.series(ref).time_range()[0]), ctx.display_s(replay.id, ctx.series(ref).time_range()[1])
        a, b = p.vb.viewRange()[0]
        assert a <= t0 and t1 <= b and not p.follow
        assert xs[0] == pytest.approx(t0, abs=1e-3)
        ctx.playback_session, ctx.playhead_s = replay.id, (t0 + t1) / 2                     # the playhead picks the reading
        pump(app, 0.3, [p])
        assert p.play_line.isVisible() and "playhead" in p._lanes[0].text.toPlainText()
        assert all(l.overlays[2].isVisible() for l in p._lanes)
        ctx.playback_session, ctx.playhead_s = None, None
        pump(app, 0.2, [p])
    finally:
        ctx.playback_session, ctx.playhead_s = None, None
        ctx.close_session(replay.id)
    assert ref not in ctx.all_series_refs()


def test_closing_a_recording_falls_back_to_a_live_instrument(app, bench, host):
    ctx = bench
    ctx.start_recording("series-close")
    time.sleep(0.8)
    path = ctx.recorder.stop()
    replay = open_recording(path)
    ctx.add_session(replay)
    p = host(ctx, (replay.id, ctx.meter.id))
    assert p.ref[0] == replay.id and "[" in p.title
    ctx.close_session(replay.id)
    pump(app, 0.2, [p])
    assert p.ref is not None and p.ref[0] == "live"


def test_the_min_max_band_is_a_one_pixel_pen(app, bench, host):
    """A two pixel pen made Qt stroke the ~1000 overlapping band lines of a fast meter as one heavy shape: 100+ ms per paint."""
    p = host(bench, meter_ref(bench))
    assert p._lanes[0].band.opts["pen"].widthF() <= 1.0
