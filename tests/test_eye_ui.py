"""The Eye Diagram card (ui/panels/eye.py): it follows an oscilloscope, folds the frames of a channel on the unit interval, shows the eye and
its measurements, and keeps its options in the saved layout. A simulated scope only (CH1: a 1 kHz square wave, so 0.5 ms per interval)."""
import json
import time

import numpy as np
import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.devices.scope import ScopeFrame  # noqa: E402
from app.devices.specs import KIND_SCOPE, SourceSpec  # noqa: E402
from app.ui.panels.eye import EyeDiagramPanel, _lut, eng, grid_range, nice_step, parse_bit_rate, rate_text  # noqa: E402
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
    assert wait(app, lambda: store.frame_count >= 4)
    p = create_panel(ctx, "eye", config={"device": ["live", sid], "pinned": True})
    p.resize(900, 600)
    p.show()
    yield ctx, p, sid
    p.cleanup()
    ctx.shutdown()


def texts(menu):
    return [a.text() for a in menu.actions()]


_MENUS = []                                                                                          # (a menu that is dropped takes its submenus with it)


def card_menu(p):
    """The card's title-bar menu as the dock builds it: ``(menu, {title: submenu})``."""
    m = QtWidgets.QMenu()
    _MENUS.append(m)
    p.fill_card_menu(m)
    return m, {a.text(): a.menu() for a in m.actions() if a.menu() is not None}


def test_the_card_is_a_panel_type_in_the_instruments_menu_and_waits_without_a_scope(app, tmp_path):
    assert PANEL_TYPES["eye"] == ("Eye Diagram", EyeDiagramPanel)
    groups = dict(panel_menu_groups())
    assert "eye" in [k for k, _l in groups["Instruments and control"]]
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    p = create_panel(ctx, "eye")
    p.show()
    pump(app, 0.2, [p])
    assert p.ref is None and p.metrics() == {} and "No oscilloscope" in p.readout.text() and not p.img.isVisible()
    p.cleanup()
    ctx.shutdown()


def test_the_card_folds_the_frames_of_a_scope_and_shows_the_eye_and_its_measurements(app, bench):
    ctx, p, sid = bench
    assert p.ref == ("live", sid) and p.title.endswith("Eye Diagram") and p.windowTitle() is not None
    assert wait(app, lambda: p.acc.frames >= 5, p)
    pump(app, 0.4, [p])
    m = p.metrics()
    assert m["clock"] == 0.0 and m["bit_rate"] == pytest.approx(2000.0, rel=0.03) and m["ui_s"] == pytest.approx(0.5e-3, rel=0.03)      # (a 1 kHz square wave: 0.5 ms per interval)
    assert m["amplitude_v"] == pytest.approx(3.3, abs=0.4) and m["eye_height_v"] > 1.5 and 0.5 < m["eye_width_ui"] <= 1.0
    assert p.img.isVisible()
    assert p.acc.counts.max() > 0 and p.acc.counts.shape == (180, 240)
    assert p.readout.text() == "" and p.readout.isHidden()                                           # (no line of numbers under the plot: they are metrics())
    assert p.plot.getAxis("bottom").labelText.startswith("Time (UI)")
    img, rows = p.acc.image(), p.acc.y_centres()
    top, bottom = (img[int(abs(rows - level).argmin()) - 1:int(abs(rows - level).argmin()) + 2, :].sum(axis=0) for level in (m["high_v"], m["low_v"]))
    xs = p.acc.x_centres()
    for rail in (top, bottom):                                                                       # (both phases of the square wave: both rails run across the whole eye ...)
        assert (rail > 0).mean() > 0.9 and all(min(abs(x - 0.5), abs(x - 1.5)) < 0.1 for x in xs[rail == 0])     # (... but for the instants of the edges at 0.5 and 1.5, where the traces are between the rails)
    y0, y1 = p.acc.y_range
    assert y0 < 0.0 < 3.3 < y1


def test_the_options_change_what_is_folded_and_the_eye_starts_again(app, bench):
    ctx, p, sid = bench
    assert wait(app, lambda: p.acc.frames >= 3, p)
    p.set_option("channel", "CH2")                                                                  # the 1.8 Vpp sine
    assert p.acc.frames == 0 and p.opts["channel"] == "CH2" and "Channel: CH2" in card_menu(p)[1]
    assert wait(app, lambda: p.acc.frames >= 3, p)
    assert p.metrics()["amplitude_v"] == pytest.approx(1.28, abs=0.2)                              # (the rails of a sine are the medians of its halves)
    p.set_option("channel", "CH1")
    p.set_option("ui_span", 1)
    assert p.acc.span == 1 and "Unit intervals: 1" in card_menu(p)[1]
    assert wait(app, lambda: p.acc.frames >= 3, p)
    p.set_option("persistence", 1)
    assert p._decay() == 0.0 and p.acc.decay == 0.0
    p.set_option("persistence", 50)
    assert p._decay() == pytest.approx(0.98) and p.acc.decay == pytest.approx(0.98)
    p.set_option("persistence", 0)
    assert p._decay() == 1.0
    assert wait(app, lambda: p.acc.frames >= 2, p)
    frames = p.acc.frames
    p.set_option("intensity", "log")
    assert p.acc.frames == frames and p._painted == (-1, 0.0) and p._scaled().max() == pytest.approx(1.0)      # (redrawn, not restarted)
    p.set_option("intensity", "linear")
    assert 0.0 <= p._scaled().min() and p._scaled().max() == pytest.approx(1.0)
    with pytest.raises(KeyError):
        p.set_option("colour", "red")


def test_a_bit_rate_that_does_not_fit_is_said_so_and_automatic_finds_it_again(app, bench):
    ctx, p, sid = bench
    p.set_option("bit_rate", 370.0)
    assert wait(app, lambda: p.acc.skipped >= 2, p)
    assert p.acc.frames == 0 and "does not fit" in p.acc.last_error
    p.paint(force=True)
    assert "does not fit" in p.readout.text() and not p.img.isVisible()
    p.set_option("bit_rate", 0.0)
    assert wait(app, lambda: p.acc.frames >= 3, p)
    p.set_option("bit_rate", 2000.0)                                                                 # the right one works as well
    assert wait(app, lambda: p.acc.frames >= 3, p) and p.metrics()["bit_rate"] == pytest.approx(2000.0, rel=0.03)


def test_freeze_stops_adding_frames_and_clear_forgets_the_eye(app, bench):
    ctx, p, sid = bench
    assert wait(app, lambda: p.acc.frames >= 3, p)
    menu, _subs = card_menu(p)
    freeze = next(a for a in menu.actions() if a.text() == "Freeze")
    assert freeze.isCheckable() and not freeze.isChecked()
    freeze.setChecked(True)
    n = p.acc.frames
    pump(app, 0.5, [p])
    assert p.acc.frames == n and p.frozen
    assert next(a for a in card_menu(p)[0].actions() if a.text() == "Freeze").isChecked()
    freeze.setChecked(False)
    assert wait(app, lambda: p.acc.frames > n, p)
    next(a for a in card_menu(p)[0].actions() if a.text() == "Clear").trigger()
    assert p.acc.frames <= 1                                                                         # (forgotten; at most the frame that has arrived since)
    p.clear()
    assert p.acc.frames == 0 and p.acc.counts.sum() == 0 and p.metrics() == {}
    assert wait(app, lambda: p.acc.frames >= 2, p)                                                   # and it fills again


def test_peak_detect_and_roll_frames_are_skipped_with_the_reason(app, bench):
    ctx, p, sid = bench
    p.clear()
    ok = np.zeros(100, dtype=np.float32)
    p._queue.append(ScopeFrame(t_ns=0, sample_rate=1e6, trigger_index=0, channels={"CH1": ok}, peak=True))
    p.process()
    assert p.acc.frames == 0 and p.acc.skipped == 1 and "peak-detect" in p.acc.last_error
    p._backlog.append(ScopeFrame(t_ns=0, sample_rate=1e6, trigger_index=0, channels={"CH1": ok}, roll=True))
    p.process()
    assert p.acc.skipped == 2 and "roll" in p.acc.last_error


def test_the_options_are_in_the_title_bar_menu_and_the_card_has_no_toolbar(app, bench):
    ctx, p, sid = bench
    assert not p.header.isVisible() and not p.has_header and p.header.actions() == []
    menu, subs = card_menu(p)
    assert list(subs) == ["Device", "Channel: CH1", "Bit rate: automatic", "Unit intervals: 2", "Persistence", "Intensity", "Mask"]
    assert [a.text() for a in menu.actions() if a.menu() is None and not a.isSeparator()] == ["Clear", "Freeze"]
    assert texts(subs["Device"]) == ["Sim Scope"] and subs["Device"].actions()[0].isChecked()
    assert [a.text() for a in subs["Channel: CH1"].actions()][:2] == ["CH1", "CH2"]
    next(a for a in subs["Channel: CH1"].actions() if a.text() == "CH2").trigger()
    assert p.opts["channel"] == "CH2" and "Channel: CH2" in card_menu(p)[1]
    p.set_option("channel", "CH1")
    p.set_option("bit_rate", 2000.0)
    assert "Bit rate: 2 kbit/s" in card_menu(p)[1]
    next(a for a in card_menu(p)[1]["Unit intervals: 2"].actions() if a.text() == "3 unit intervals").trigger()
    assert p.opts["ui_span"] == 3 and "Unit intervals: 3" in card_menu(p)[1]
    persist = card_menu(p)[1]["Persistence"]
    assert [a.text() for a in persist.actions() if a.isChecked()] == ["200 frames"]
    next(a for a in persist.actions() if a.text() == "50 frames").trigger()
    assert p.opts["persistence"] == 50 and "Persistence: 50 frames" in p.badge.toPlainText()
    next(a for a in card_menu(p)[1]["Intensity"].actions() if a.text() == "Linear").trigger()
    assert p.opts["intensity"] == "linear"


def test_the_frequency_of_a_clock_as_the_bit_rate_folds_it_on_its_period_and_a_mask_waits_for_the_bit_time(app, bench):
    ctx, p, sid = bench
    p.set_option("mask", "hexagon")
    assert wait(app, lambda: p.acc.frames >= 5, p)
    assert not p.acc.clock and p.mask_result(fresh=True) is not None                                  # (automatic: the bit time, data - a mask can be tested)
    p.set_option("bit_rate", 1000.0)                                                                 # the clock's own frequency: its whole period
    assert wait(app, lambda: p.acc.frames >= 3, p)
    pump(app, 0.3, [p])
    p.paint(force=True)
    assert p.metrics()["clock"] == 1.0 and p.acc.clock and p.plot.getAxis("bottom").labelText.startswith("Time (periods)")
    assert p.mask_result(fresh=True) is None and not p._mask_items
    p.paint(force=True)
    assert p.readout.isVisible() and "not for a clock" in p.readout.text() and "twice its frequency" in p.readout.text()
    p.set_option("bit_rate", 0.0)
    assert wait(app, lambda: p.acc.frames >= 3, p)
    assert not p.acc.clock and p.mask_result(fresh=True) is not None


def test_the_menus_list_the_options_and_the_dialog_input_is_parsed(app, bench):
    ctx, p, sid = bench
    menu = QtWidgets.QMenu()
    p._device_menu(menu)
    assert texts(menu) == ["Sim Scope"] and menu.actions()[0].isChecked()
    menu = QtWidgets.QMenu()
    p._channel_menu(menu)
    assert texts(menu)[:2] == ["CH1", "CH2"] and menu.actions()[0].isChecked()
    menu = QtWidgets.QMenu()
    p._rate_menu(menu)
    assert texts(menu)[0] == "Automatic (from the edges)" and "9.6 kbit/s" in texts(menu) and "100 Mbit/s" in texts(menu) and "Other…" in texts(menu)
    menu = QtWidgets.QMenu()
    p._span_menu(menu)
    assert texts(menu) == ["1 unit interval", "2 unit intervals", "3 unit intervals"]
    menu = QtWidgets.QMenu()
    p._persist_menu(menu)
    assert texts(menu)[0] == "Infinite" and "200 frames" in texts(menu)
    for text, rate in (("115200", 115200.0), ("1M", 1e6), ("2.5 Mbps", 2.5e6), ("10k", 1e4), ("auto", 0.0), ("", 0.0), ("1e6", 1e6), ("100 Mbit/s", 1e8)):
        assert parse_bit_rate(text) == pytest.approx(rate)
    with pytest.raises(ValueError, match="not a bit rate"):
        parse_bit_rate("fast")
    assert rate_text(0) == "Automatic" and rate_text(1e6) == "1 Mbit/s" and rate_text(999988.0) == "1 Mbit/s" and rate_text(115200) == "115.2 kbit/s"
    assert eng(1e-6, "s") == "1 µs" and eng(0.5e-3, "s") == "500 µs" and eng(3.28, "V") == "3.28 V" and eng(2.5e-11, "s") == "25 ps"
    assert eng(0.0, "V") == "0 V" and eng(float("nan"), "V") == "— V"


def test_the_eye_is_drawn_half_whole_half_with_scope_style_axis_titles_and_the_persistence_in_the_corner(app, bench):
    ctx, p, sid = bench
    assert p.acc.shift == 0.5 and p.acc.span == 2 and not p.badge.isVisible()
    assert wait(app, lambda: p.acc.frames >= 3, p)
    p.paint(force=True)
    assert p.plot.getAxis("left").labelText == "Amplitude (V)" and p.plot.getAxis("bottom").labelText.startswith("Time (")
    assert p.badge.isVisible() and "Persistence: 200 frames" in p.badge.toPlainText()
    assert p.plot.viewRange()[0] == pytest.approx([-0.016, 2.016]) and p.img.mapRectToParent(p.img.boundingRect()).width() == pytest.approx(2.0)      # (the grid with a hair of margin)
    p.set_option("persistence", 0)
    assert "Persistence: infinite" in p.badge.toPlainText()
    p.set_option("persistence", 1)
    assert "Persistence: 1 frame" in p.badge.toPlainText() and "frames" not in p.badge.toPlainText()
    p.set_option("ui_span", 3)
    assert p.acc.shift == 0.5 and p.acc.span == 3
    p.set_option("ui_span", 1)
    assert p.acc.shift == 0.0 and p.acc.span == 1
    p.set_option("ui_span", 2)
    p.paint(force=True)
    assert not p.badge.isVisible()                                                          # (a new eye has no frames yet: the message is shown, not the corner)


def test_the_grid_steps_are_round_numbers_that_hold_the_range():
    for x, step in ((0.0, 1.0), (float("nan"), 1.0), (1.0, 1.0), (1.1, 1.2), (1.3, 1.5), (2.2, 2.5), (3.0, 3.0), (3.1, 4.0), (4.4, 5.0), (5.5, 6.0), (7.0, 8.0), (9.0, 10.0), (0.37, 0.4), (0.0042, 0.005), (130.0, 150.0)):
        assert nice_step(x) == pytest.approx(step), x
    rng = np.random.default_rng(5)
    for _ in range(300):
        y0 = float(rng.uniform(-50, 50)) * 10 ** float(rng.integers(-4, 3))
        y1 = y0 + float(rng.uniform(1e-3, 30)) * 10 ** float(rng.integers(-4, 3))
        lo, hi, vdiv = grid_range(y0, y1)
        assert lo <= y0 + 1e-9 * vdiv and hi >= y1 - 1e-9 * vdiv, (y0, y1)                   # (the whole range is on the grid)
        assert (hi - lo) / vdiv == pytest.approx(10.0) and lo / vdiv == pytest.approx(round(lo / vdiv), abs=1e-6)       # (ten divisions, the lines at whole multiples of a division)
        mantissa = vdiv / 10.0 ** np.floor(np.log10(vdiv))
        assert min(abs(mantissa - m) for m in (1.0, 1.2, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0)) < 1e-6
    assert grid_range(-0.7, 2.6) == pytest.approx((-1.2, 2.8, 0.4))


def test_the_plot_has_the_scopes_grid_with_division_lines_centre_axes_and_volt_labels(app, bench):
    from app.ui.panels.scope_view import Graticule
    ctx, p, sid = bench
    assert isinstance(p.grid, Graticule) and p.grid.nx == 8 and p.grid.ny == 10 and p.grid.zValue() < 0              # (the one of the oscilloscope card, four divisions per unit interval)
    assert wait(app, lambda: p.acc.frames >= 3, p)
    p.paint(force=True)
    lo, hi, vdiv = grid_range(*p.acc.y_range)
    r = p.grid.boundingRect()
    assert (r.left(), r.right()) == (0.0, 2.0) and r.top() == pytest.approx(lo) and r.bottom() == pytest.approx(hi)
    left, bottom = p.plot.getAxis("left")._tickLevels[0], p.plot.getAxis("bottom")._tickLevels[0]
    assert len(left) == 11 and [round(v, 9) for v, _t in left] == [round(lo + j * vdiv, 9) for j in range(11)] and all(t.endswith(" V") for _v, t in left if t)     # (a label at every division line)
    assert [t for _v, t in bottom] == ["0", "0.25", "0.5", "0.75", "1", "1.25", "1.5", "1.75", "2"]
    p.set_option("ui_span", 3)
    p.paint(force=True)
    assert p.grid.nx == 12 and (p.grid.boundingRect().right()) == 3.0
    p.set_option("ui_span", 1)
    p.paint(force=True)
    assert p.grid.nx == 4 and p.grid.boundingRect().right() == 1.0
    lut = _lut()
    assert lut.shape == (256, 4) and lut[0, 3] == 0 and lut[1:, 3].min() == 255                                  # (no samples: transparent, the grid shows)


def test_a_mask_is_drawn_over_the_eye_with_the_verdict_and_the_margin_and_can_be_resized_and_removed(app, bench):
    ctx, p, sid = bench
    assert wait(app, lambda: p.acc.frames >= 5, p)
    assert p.mask_result() is None and "mask" not in p.readout.text() and not p._mask_items and "mask_pass" not in p.metrics()
    p.set_option("mask", "hexagon")
    assert "Mask: Hexagon" in card_menu(p)[1]
    p.paint(force=True)
    res = p.mask_result(fresh=True)
    assert res is not None and res.passed and res.margin_pct > 0 and res.hit_ratio == 0.0
    assert len(p._mask_items) == 3 + 2 and "mask hexagon: PASS" in p.readout.text() and f"margin +{res.margin_pct:.0f} %" in p.readout.text()   # (half, whole, half: three copies and the two limits)
    m = p.metrics()
    assert m["mask_pass"] == 1.0 and m["mask_hit_ratio"] == 0.0 and m["mask_margin_pct"] == res.margin_pct and "eye_height_v" in m
    polys = sorted((i for i in p._mask_items if len(i.getData()[0]) > 2), key=lambda i: float(i.getData()[0].min()))      # (the limits are lines of two points)
    assert [round(float(i.getData()[0].min() + i.getData()[0].max()) / 2, 2) for i in polys] == [0.0, 1.0, 2.0]        # (the middle of an eye at both edges and in the middle)
    xs, ys = polys[1].getData()
    assert xs.min() >= 0.5 and xs.max() <= 1.5 and ys[0] == ys[-1] and m["low_v"] < ys.min() and ys.max() < m["high_v"]    # (the whole eye, between the rails)
    assert polys[0].getData()[0].min() < 0.0 and polys[2].getData()[0].max() > 2.0                                  # (the halves: cut by the edges of the plot)
    p.set_option("mask_scale", 2.5)
    p.paint(force=True)
    big = p.mask_result(fresh=True)
    assert not big.passed and big.hit_ratio > 0 and "mask hexagon: FAIL" in p.readout.text() and p.metrics()["mask_pass"] == 0.0
    p.set_option("mask_scale", 1.0)
    p.set_option("mask", "diamond")
    assert p.mask_result(fresh=True).mask == "diamond"
    p.set_option("ui_span", 1)
    assert wait(app, lambda: p.acc.frames >= 3, p)
    p.paint(force=True)
    assert len(p._mask_items) == 1 + 2                                                                       # (one eye: one polygon and the two limits)
    p.set_option("mask", "")
    p.paint(force=True)
    assert p.mask_result() is None and not p._mask_items and "mask" not in p.readout.text() and "Mask" in card_menu(p)[1] and "Mask: Hexagon" not in card_menu(p)[1]
    with pytest.raises(ValueError, match="unknown eye mask 'oval'"):
        p.set_option("mask", "oval")
    with pytest.raises(ValueError, match="above 0"):
        p.set_option("mask_scale", 0.0)


def test_the_mask_menu_lists_the_masks_and_sizes_and_the_mask_is_saved_with_the_layout(app, bench):
    ctx, p, sid = bench
    menu = QtWidgets.QMenu()
    p._mask_menu(menu)
    names = [a for a in menu.actions() if not a.isSeparator()]
    assert [a.text() for a in names] == ["Off", "Hexagon", "Diamond", "Rectangle", "Size 50 %", "Size 75 %", "Size 100 %", "Size 125 %", "Size 150 %"]
    assert names[0].isChecked() and names[6].isChecked() and not names[6].isEnabled()                       # (no mask: the sizes are not offered)
    names[2].trigger()
    assert p.opts["mask"] == "diamond"
    menu = QtWidgets.QMenu()
    p._mask_menu(menu)
    names = [a for a in menu.actions() if not a.isSeparator()]
    assert names[2].isChecked() and not names[0].isChecked() and names[6].isEnabled()
    names[4].trigger()
    assert p.opts["mask_scale"] == 0.5
    cfg = json.loads(json.dumps(p.to_config()))
    assert cfg["mask"] == "diamond" and cfg["mask_scale"] == 0.5
    q = create_panel(ctx, "eye", config=cfg)
    assert q.opts["mask"] == "diamond" and q.opts["mask_scale"] == 0.5 and "Mask: Diamond" in card_menu(q)[1]
    q.cleanup()
    r = create_panel(ctx, "eye", config={"source": sid, "mask": "oval", "mask_scale": -3})
    assert r.opts["mask"] == "" and r.opts["mask_scale"] == 1.0                                              # (what does not exist is ignored)
    r.cleanup()


def test_the_options_are_saved_with_the_layout_and_a_script_can_give_them_by_source(app, bench):
    ctx, p, sid = bench
    p.set_option("channel", "CH2")
    p.set_option("bit_rate", 2000.0)
    p.set_option("ui_span", 3)
    p.set_option("persistence", 50)
    cfg = json.loads(json.dumps(p.to_config()))
    assert cfg["device"] == ["live", sid] and cfg["pinned"] is True and cfg["channel"] == "CH2" and cfg["bit_rate"] == 2000.0
    assert cfg["ui_span"] == 3 and cfg["persistence"] == 50 and cfg["intensity"] == "sqrt"
    q = create_panel(ctx, "eye", config=cfg)
    assert q.ref == ("live", sid) and q.opts == p.opts and q.acc.span == 3 and "Unit intervals: 3" in card_menu(q)[1]
    q.cleanup()
    r = create_panel(ctx, "eye", config={"source": sid, "channel": "CH1", "bit_rate": 2000, "ui_span": 7, "intensity": "nope"})
    assert r.ref == ("live", sid) and r.pinned and r.opts["bit_rate"] == 2000.0
    assert r.opts["ui_span"] == 2 and r.opts["intensity"] == "sqrt"                                  # (what does not exist is ignored)
    r.show()                                                                                         # (a card that is not shown does not fold)
    assert wait(app, lambda: r.acc.frames >= 3, r) and r.metrics()["bit_rate"] == pytest.approx(2000.0, rel=0.03)
    r.cleanup()
    later = create_panel(ctx, "eye", config={"device": ["live", "scope-that-comes-later"]})            # a saved layout names a scope not there yet
    assert later.ref is None and later._pending_ref == ("live", "scope-that-comes-later")
    later.cleanup()
