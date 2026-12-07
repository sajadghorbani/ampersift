"""Selection statistics on every chart, and the rule behind the cards' menus: a setting declared for the toolbar is also in the ⋮ menu.

The charts are the current chart, the instrument chart, the logic chart, the histogram, the plot widgets (line, step, scatter, area, strip)
and the script plot; simulated devices and synthetic data only."""
import time

import numpy as np
import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.analysis.window_stats import window_stats  # noqa: E402
from app.devices.specs import KIND_METER, KIND_PSU, SourceSpec  # noqa: E402
from app.ui.chartkit import StatsBar, format_stats, series_stats_dict  # noqa: E402
from app.ui.workspace import PANEL_TYPES, create_panel  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return get_app()


@pytest.fixture(scope="module")
def bench(app, tmp_path_factory):
    """A PPK2 (with logic inputs), a multimeter and a supply, streaming for a while."""
    ctx = make_ctx(tmp_path_factory.mktemp("selstats"), n_ppk=1, n_uart=1, connect=False)
    ctx.set_live_window(20.0)
    ctx.meter = ctx.manager.add(SourceSpec.new(KIND_METER, "DMM", simulated=True, speed="F"))
    ctx.psu = ctx.manager.add(SourceSpec.new(KIND_PSU, "Bench PSU", simulated=True))
    ctx.manager.connect_all()
    end = time.time() + 10
    while time.time() < end and not (ctx.series(("live", ctx.meter.id)).n > 12 and ctx.series(("live", ctx.psu.id)).n > 6):
        app.processEvents()
        time.sleep(0.05)
    pump(app, 1.5)
    yield ctx
    ctx.shutdown()


@pytest.fixture
def host(app):
    made = []

    def build(ctx, ptype, size=(900, 640), **cfg):
        p = create_panel(ctx, ptype, config=cfg or None)
        w = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(w)
        lay.addWidget(p)
        w.resize(*size)
        w.show()
        made.append((w, p))
        pump(app, 0.5, [p])
        return p

    yield build
    for w, p in made:
        p.cleanup()
        w.close()


def lane_text(panel):
    return panel._lanes[0].text.toPlainText()


def menu_of(panel):
    m = QtWidgets.QMenu()
    panel.fill_all_menu(m)
    return m


def texts(menu):
    return [a.text() for a in menu.actions()]


def entry(menu, text):
    return next(a for a in menu.actions() if a.text() == text)


# ------------------------------------------------------------------------------------------------------------- the numbers
def test_window_stats_are_the_one_summary_of_readings():
    t = np.linspace(0, 1, 101)
    v = np.where(np.arange(101) % 2 == 0, 1.0, 3.0)
    s = window_stats(t, v)
    assert s["n"] == 101 and s["min"] == 1.0 and s["max"] == 3.0 and s["pkpk"] == 2.0 and s["mean"] == pytest.approx(v.mean())
    assert s["rate"] == pytest.approx(100.0) and s["std"] == pytest.approx(v.std()) and s["last"] == 1.0
    v2 = v.copy()
    v2[3] = np.nan
    assert window_stats(t, v2)["n"] == 100 and window_stats(t, np.full(5, np.nan)[:5], None) is None
    s3 = window_stats(t, v, lo=v - 0.5, hi=v + 0.5)
    assert s3["min"] == 0.5 and s3["max"] == 3.5                                      # an envelope gives the true extremes


def test_the_line_of_numbers_uses_si_prefixes_and_says_when_there_are_none():
    assert format_stats({"min": 0.0012, "mean": 0.002, "max": 0.0031, "std": 0.0001, "pkpk": 0.0019}, "A").startswith("min 1.200 mA · mean 2.000 mA")
    assert format_stats(None, "A") == "no readings"
    assert series_stats_dict(None) is None


def test_the_stats_bar_is_hidden_until_it_has_rows(app):
    bar = StatsBar()
    assert not bar.isVisible() and bar.plain_text() == ""
    bar.show_rows("Selection 1 s", [("CH1", "#ff0000", "min 1 · max 2")])
    assert bar.isVisibleTo(None) or not bar.isHidden()
    assert bar.plain_text() == "Selection 1 s\nCH1  min 1 · max 2"
    bar.clear()
    assert bar.isHidden() and bar.plain_text() == ""


# ------------------------------------------------------------------------------------------------------------ time charts
def test_the_instrument_chart_shows_the_statistics_of_the_selected_window(app, bench, host):
    p = host(bench, "series")
    p.set_device(("live", bench.meter.id))
    pump(app, 0.5, [p])
    assert p.stats_bar.isHidden() and "view · min" in lane_text(p) and "sel ·" not in lane_text(p)
    a, b = p.vb.viewRange()[0]
    p._select_drag(a + (b - a) * 0.3, a + (b - a) * 0.8, True)
    assert p.stats_bar.isHidden()                                             # (no second display: it is all in the plot)
    text = lane_text(p)
    assert "view · min" in text and "sel · min" in text and "σ " in text and "pk-pk" in text
    assert p.selection_summary()["statistics"]                                # (a script reads the same numbers)
    p.set_selection_stats(False)
    assert "sel ·" not in lane_text(p) and "view · min" in lane_text(p)
    p.set_selection_stats(True)
    assert "sel · min" in lane_text(p)
    p.vb.setXRange(b + 100, b + 110, padding=0)                               # scrolled away from the selection: it is not shown
    p._update_readouts()
    assert "sel ·" not in lane_text(p)
    p.clear_selection()
    assert p.selection_window() is None and not p.region.isVisible() and "sel ·" not in lane_text(p)


def test_the_current_chart_shows_the_statistics_of_every_trace(app, bench, host):
    p = host(bench, "power_chart")
    lo, hi = p._data_extent()
    p.set_window(lo + (hi - lo) * 0.2, lo + (hi - lo) * 0.8)                      # (inside the data: the view is wider than the little there is)
    assert not p.stats_bar.isHidden() and len(p.stats_bar.rows) == len(p._valid_traces()) >= 1
    assert all("mean " in r[2] and "charge " in r[2] for r in p.stats_bar.rows)
    p.clear_selection()
    assert p.stats_bar.isHidden()


def test_the_histogram_and_logic_charts_have_selection_statistics_too(app, bench, host):
    h = host(bench, "histogram")
    lo, hi = h._extent()
    h._select_drag(lo + (hi - lo) * 0.2, lo + (hi - lo) * 0.8, True)
    assert not h.stats_bar.isHidden() and "mean " in h.stats_bar.rows[0][2]
    lg = host(bench, "logic")
    assert lg._valid(), "the simulated PPK2 has logic inputs"
    lo, hi = lg._extent()
    lg._select_drag(lo + (hi - lo) * 0.2, lo + (hi - lo) * 0.8, True)
    assert len(lg.stats_bar.rows) == len(lg._valid())
    assert all(("edge" in r[2] and "high" in r[2]) or "line" in r[2] for r in lg.stats_bar.rows)


def test_selection_statistics_follow_a_selection_made_in_another_card_of_the_group(app, bench, host):
    a_card = host(bench, "series", sync_group="A")
    b_card = host(bench, "histogram", sync_group="A")
    a_card.set_device(("live", bench.meter.id))
    pump(app, 0.3, [a_card, b_card])
    x0, x1 = a_card.vb.viewRange()[0]
    a_card._select_drag(x0 + (x1 - x0) * 0.2, x0 + (x1 - x0) * 0.6, True)
    assert not b_card.stats_bar.isHidden() and b_card.selection_window() is not None


def test_the_selection_statistics_choice_is_saved_with_the_card(app, bench, host):
    p = host(bench, "series")
    p.set_selection_stats(False)
    cfg = p.to_config()
    assert cfg["selection_stats"] is False
    q = host(bench, "series", **cfg)
    assert q.show_selection_stats is False


# ------------------------------------------------------------------------------------------------------------ plot widgets
@pytest.mark.parametrize("ptype", ["w_plot", "w_step", "w_scatter", "w_area", "w_strip"])
def test_plot_widgets_select_a_window_with_statistics_per_channel(app, bench, host, ptype):
    p = host(bench, ptype)
    chans = p._chans
    assert chans and p.stats_bar.isHidden()
    p._select_drag(-6.0, -2.0, True)
    assert len(p.stats_bar.rows) == len(chans) and all("mean " in r[2] for r in p.stats_bar.rows)
    assert p._regions and all(r.isVisible() for r in p._regions)
    first = p.stats_bar.plain_text()
    pump(app, 0.6, [p])
    assert p.selection_window()[1] < 0                                     # the band slides left with the data
    p.select_visible()
    assert p.selection_window() == pytest.approx((-p.window_s, 0.0), abs=0.5)
    p.clear_selection()
    assert p.stats_bar.isHidden() and not any(r.isVisible() for r in p._regions) and first


def test_a_selection_that_has_left_the_plot_is_dropped(app, bench, host):
    p = host(bench, "w_plot")
    p._select_drag(-p.window_s - 0.2, -p.window_s + 0.2, True)
    pump(app, 1.0, [p])
    assert p.selection_window() is None and p.stats_bar.isHidden()


def test_the_sweeping_waveform_has_nothing_to_select(app, bench, host):
    p = host(bench, "w_waveform")
    assert not p.selectable and "Selection" not in texts(menu_of(p))
    cfg = p.to_config()
    assert "selection_stats" not in cfg


def test_the_stats_of_a_channel_between_two_times_match_the_readings(app, bench):
    from app.ui.channels import list_channels, resolve
    info = next(c for c in list_channels(bench) if c.kind == "s")
    c = resolve(bench, info.key)
    t, v = c.values(8.0)
    a, b = -6.0, -3.0
    m = (t >= a) & (t <= b)
    s = c.stats_between(a, b)
    assert s is not None and s["n"] == m.sum() and s["mean"] == pytest.approx(float(v[m].mean()), rel=1e-6)
    assert c.stats(5.0)["n"] > 0 and c.stats_between(1e6, 1e6 + 1) is None


# --------------------------------------------------------------------------------------------------------------- script plot
def test_the_script_plot_selects_on_its_own_x_axis(app, bench, host):
    p = host(bench, "script_plot")
    x = np.arange(0, 10, 0.5)
    p.set_trace("ramp", x, x * 2.0)
    p._select_drag(2.0, 4.0, True)
    row = p.stats_bar.rows[0]
    assert row[0] == "ramp" and "min 4 ·" in row[2] and "max 8 ·" in row[2] and "mean 6 ·" in row[2]
    p.set_trace("ramp", x, x * 4.0)                                         # a script sends new data: the numbers follow
    assert "max 16 ·" in p.stats_bar.rows[0][2]
    p.remove_trace("ramp")
    assert p.stats_bar.rows == [] and p.stats_bar.isHidden()
    p.set_log(x=True)
    p.set_trace("t", [1, 10, 100, 1000], [1, 2, 3, 4])
    p._select_drag(0.5, 2.5, True)                                          # (log axis: the window is in decades, 3 .. 316)
    assert "max 3 ·" in p.stats_bar.rows[0][2]


def test_script_plot_options_are_all_in_its_menu(app, bench, host):
    p = host(bench, "script_plot")
    names = texts(menu_of(p))
    for want in ("Fit", "Clear", "Log X", "Log Y", "Selection"):
        assert want in names, names


# --------------------------------------------------------------------------------------------- one definition, two places
def test_the_menu_lists_what_the_toolbar_has_and_a_toggle_acts_like_its_button(app, bench, host):
    p = host(bench, "power_chart")
    names = texts(menu_of(p))
    for want in ("Follow live", "Auto-Y", "Log", "Logic", "Select", "Freeze", "Fit", "Window", "Selection", "Show events", "Time axis",
                 "Devices shown"):
        assert want in names, (want, names)
    assert p.follow
    p.vb.sigRangeChangedManually.emit(p.vb)
    pump(app, 0.2, [p])
    m1 = menu_of(p)
    log = entry(m1, "Log")
    assert not log.isChecked()
    log.trigger()
    assert p.log_y and p.act_log.isChecked()
    m2 = menu_of(p)
    entry(m2, "Log").trigger()
    assert not p.log_y
    win = entry(m2, "Window").menu()
    assert [a.text() for a in win.actions()][:3] == ["1 s", "2 s", "5 s"]


def test_follow_live_in_the_menu_shows_the_real_state_and_keeps_the_zoom(app, bench, host):
    p = host(bench, "series")
    p.set_device(("live", bench.meter.id))
    pump(app, 0.4, [p])
    b = p.vb.viewRange()[0][1]
    p._lanes[0].vb.setXRange(b - 4, b - 2, padding=0)
    p._manual_range()
    assert not p.follow
    m1 = menu_of(p)
    f = entry(m1, "Follow live")
    assert not f.isChecked()
    f.trigger()
    assert p.follow and p.follow_window_s == pytest.approx(2.0, abs=1e-3)
    m2 = menu_of(p)
    assert entry(m2, "Follow live").isChecked()


@pytest.mark.parametrize("ptype", sorted(PANEL_TYPES))
def test_every_card_lists_its_declared_options_in_the_menu(app, bench, host, ptype):
    try:
        p = host(bench, ptype, size=(700, 500))
    except Exception as exc:                                                 # a card that needs hardware that is not in this bench
        pytest.skip(f"{ptype}: {type(exc).__name__}")
    m = menu_of(p)
    shown = {p._option_key(t) for t in texts(m)}
    for kind, text, _obj, flat in p._options:
        if flat:
            continue
        assert p._option_key(text) in shown, (ptype, text, texts(m))


# ------------------------------------------------------------------- the Statistics and Time Selection cards read instruments too
def feed_card(app, card):
    card._last_key = None
    card._tick = 100
    card._tick -= card._tick % 24 + 1                 # (the cards redraw every 6th / 8th refresh: land on one)
    for _ in range(24):
        card.refresh()
    app.processEvents()


def test_the_statistics_and_time_selection_cards_can_show_an_instrument_chart(app, bench, host):
    chart = host(bench, "series", sync_group="A")
    chart.set_device(("live", bench.meter.id))
    stats, timesel = host(bench, "stats"), host(bench, "timesel")
    ref = ("live", bench.meter.id)
    for card in (stats, timesel):
        assert ref in [tuple(card.combo.itemData(i)) for i in range(card.combo.count())]
        card.combo.setCurrentIndex(card._find_ref(ref))
        assert card.series() is not None and card.ref == ref and card.title.startswith("DMM")
    pump(app, 0.5, [chart])
    a, b = chart.vb.viewRange()[0]
    chart._select_drag(a + (b - a) * 0.3, a + (b - a) * 0.8, True)             # the card reads the window the chart selected
    feed_card(app, stats)
    feed_card(app, timesel)
    st = bench.series(ref)
    sel = bench.selection
    want = st.stats(int(bench.session_ns("live", sel.t0_s)), int(bench.session_ns("live", sel.t1_s)), 0)
    assert want is not None and stats.rows["avg"].value.text() != "—" and stats.rows["min"].value.text() != "—"
    assert stats.rows["energy"].isHidden() and stats._power_only[1].isHidden()          # (no sleep / active states for a meter)
    assert timesel.caps["avg"].text() == "Mean" and timesel.cells["avg"].text() != "—" and timesel.range_lbl.text() != "—"
    # back to a PPK2: the card is itself again
    ppk = next(r for r in bench.all_power_refs())
    stats.combo.setCurrentIndex(stats._find_ref(ppk))
    timesel.combo.setCurrentIndex(timesel._find_ref(ppk))
    assert stats.series() is None and not stats._power_only[1].isHidden() and timesel.caps["avg"].text() == "Avg Current"


def test_an_instrument_card_chooses_its_channel_and_remembers_it(app, bench, host):
    stats = host(bench, "stats")
    psu = ("live", bench.psu.id)
    stats.combo.setCurrentIndex(stats._find_ref(psu))
    m = QtWidgets.QMenu()
    stats.fill_all_menu(m)
    chan = entry(m, "Channel").menu()
    names = [a.text() for a in chan.actions()]
    assert len(names) > 1
    chan.actions()[1].trigger()
    assert stats.channel == bench.series(psu).channels[1].name
    cfg = stats.to_config()
    again = host(bench, "stats", **cfg)
    assert again.ref == psu and again.channel == stats.channel
    stats.combo.setCurrentIndex(stats._find_ref(("live", bench.meter.id)))
    assert stats.channel == ""                                           # (another device: its first channel again)


def test_the_instrument_chart_feeds_the_cards_with_its_view_until_a_window_is_selected(app, bench, host):
    chart = host(bench, "series")
    chart.set_device(("live", bench.meter.id))
    bench.active_chart = chart
    pump(app, 0.6, [chart])
    sel = bench.selection
    assert sel is not None and not sel.explicit and sel.origin is chart
    a, b = chart.vb.viewRange()[0]
    assert (sel.t0_s, sel.t1_s) == pytest.approx((a, b), abs=1.0)
    chart._select_drag(a + 1, a + 3, True)
    pump(app, 0.3, [chart])
    assert bench.selection.explicit and bench.selection.t0_s == pytest.approx(a + 1)
    chart.clear_selection()
    pump(app, 0.3, [chart])
    assert bench.selection is not None and not bench.selection.explicit
