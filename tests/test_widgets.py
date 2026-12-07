"""The widget library: the channel layer (PPK2 current, instrument channels, numbers found in UART lines), the spectrum and peak maths,
every registered widget panel on live simulated data, the options of the interesting ones, saved layouts and the Widgets preset.
Simulated devices and synthetic UART lines only."""
import json
import math
import time

import numpy as np
import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.devices.specs import KIND_ATT, KIND_PSU, KIND_UART, SourceSpec  # noqa: E402
from app.ui.channels import KIND_FIELD, KIND_POWER, KIND_SERIES, channel_key, default_keys, list_channels, parse_line, resolve, si_scale, si_split, split_key
from app.ui.panels.w_analysis import find_peaks_np, spectrum, to_db  # noqa: E402
from app.ui.panels.w_base import RangeTracker, nice_range  # noqa: E402
from app.ui.panels.w_monitors import checksum_of, hex_bytes  # noqa: E402
from app.ui.workspace import PANEL_TYPES, WorkspaceTab, create_panel, panel_menu_groups  # noqa: E402

WIDGET_TYPES = sorted(k for k in PANEL_TYPES if k.startswith("w_"))
MS = 1_000_000


@pytest.fixture(scope="module")
def app():
    return get_app()


def refeed(ctx, n=120):
    """A fresh log: the same synthetic lines again, ending now (the windows are relative to now, so old lines would age out)."""
    ctx.live.log.clear()
    ctx.uart_fields.clear()
    feed(ctx, ctx.ids["uart"], [f"a={math.sin(k / 8):.4f} b={2 * math.sin(k / 8):.4f} c={-math.sin(k / 8):.4f} n={k}" for k in range(n)])
    ctx.uart_fields.update(force=True)


def feed(ctx, uid, lines, step_ms=50):
    """Append ``lines`` to the UART log, evenly spaced up to now."""
    now = ctx.live.clock.now()
    n = len(lines)
    for k, text in enumerate(lines):
        ctx.live.log.append(now - (n - k) * step_ms * MS, uid, text)


@pytest.fixture(scope="module")
def bench(app, tmp_path_factory):
    """A context with a PPK2 and a supply and an attenuator (connected), and a UART whose log is fed by hand."""
    ctx = make_ctx(tmp_path_factory.mktemp("wid"), n_ppk=1, n_uart=1, connect=False)
    psu = ctx.manager.add(SourceSpec.new(KIND_PSU, "PSU", simulated=True)).id
    att = ctx.manager.add(SourceSpec.new(KIND_ATT, "ATT", simulated=True, model="rc4dat-6g-60")).id
    ids = {"ppk": next(iter(ctx.live.stream_ids())), "psu": psu, "att": att,
           "uart": next(s.id for s in ctx.manager.specs.values() if s.kind == KIND_UART)}
    ctx.ids = ids
    ctx.sources_changed.emit()
    for key in ("ppk", "psu", "att"):
        ctx.manager.connect(ids[key])
    end = time.time() + 10
    while time.time() < end and not all(ctx.manager.snapshot()[ids[k]].state.value == "running" for k in ("ppk", "psu", "att")):
        app.processEvents()
        time.sleep(0.05)
    pump(app, 1.5)
    refeed(ctx)
    yield ctx
    ctx.shutdown()


def fkey(bench, name):
    return channel_key(KIND_FIELD, "live", bench.ids["uart"], name)


# ------------------------------------------------------------------------------------------------------ parsing
@pytest.mark.parametrize("text,kind,fields", [
    ("temp=23.5 hum:41", "KV", [("temp", 23.5), ("hum", 41.0)]),
    ('{"t": 23.5, "v": {"a": 1, "b": 2.5}, "ok": true}', "JSON", [("t", 23.5), ("v.a", 1.0), ("v.b", 2.5)]),
    ("1.2, 3.4  5.6", "CSV", [("v1", 1.2), ("v2", 3.4), ("v3", 5.6)]),
    ("OK:MEAS,3.286,124.5,32.4", "CSV", [("MEAS.1", 3.286), ("MEAS.2", 124.5), ("MEAS.3", 32.4)]),
    ("CH1,24.5,CH2,13.2", "CSV", [("CH1", 24.5), ("CH2", 13.2)]),
    ("0xAA 0x55 0x01 0x0A", "HEX", []),
    ("<inf> APP: wake #3", "TEXT", []),
    ("", "TEXT", []),
    ("x=1e-3 y=-4.5E2", "KV", [("x", 1e-3), ("y", -450.0)]),
])
def test_a_line_is_decoded_into_a_type_and_numbers(text, kind, fields):
    assert parse_line(text) == (kind, fields)


def test_checksums_of_hex_packets_are_recognised():
    body = bytes([0xAA, 0x55, 0x01, 0x0A])
    assert checksum_of(body + bytes([sum(body) & 0xFF])) == "sum8"
    x = 0
    for b in bytes([0x10, 0x20, 0x31]):
        x ^= b
    assert checksum_of(bytes([0x10, 0x20, 0x31, x])) == "xor8"
    crc = 0xFFFF
    for b in b"\x01\x03\x00\x00\x00\x01":
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    assert checksum_of(b"\x01\x03\x00\x00\x00\x01" + bytes([crc & 0xFF, crc >> 8])) == "crc16"
    assert checksum_of(bytes([1, 2, 3, 99])) == "" and checksum_of(b"\x01") == ""
    assert hex_bytes("0xAA 0x55 01") == bytes([0xAA, 0x55, 1]) and hex_bytes("hello world") is None and hex_bytes("AA") is None


# ------------------------------------------------------------------------------------------------------ the channel layer
def test_every_number_source_is_a_channel(bench):
    refeed(bench)
    chans = list_channels(bench)
    kinds = {c.kind for c in chans}
    assert kinds == {KIND_POWER, KIND_SERIES, KIND_FIELD}
    by = {c.key: c for c in chans}
    ppk, psu = bench.ids["ppk"], bench.ids["psu"]
    assert by[channel_key(KIND_POWER, "live", ppk, "I")].unit == "A"
    assert by[channel_key(KIND_SERIES, "live", psu, "V")].label == "PSU · V" and by[channel_key(KIND_SERIES, "live", psu, "Vset")].unit == "V"
    assert [c.name for c in chans if c.source == bench.ids["att"]] == ["CH1", "CH2", "CH3", "CH4"]
    assert [c.name for c in chans if c.kind == KIND_FIELD] == ["a", "b", "c", "n"]
    assert split_key(fkey(bench, "a")) == (KIND_FIELD, "live", bench.ids["uart"], "a") and split_key("junk") == ("", "", "", "")


def test_the_first_channels_are_the_default_and_the_focused_device_goes_first(bench):
    keys = default_keys(bench, 3)
    assert keys[0] == channel_key(KIND_POWER, "live", bench.ids["ppk"], "I") and len(keys) == 3
    bench.focus_source = bench.ids["psu"]
    try:
        assert default_keys(bench, 2)[0].split("|")[2] == bench.ids["psu"]
    finally:
        bench.focus_source = ""


def test_a_channel_gives_its_newest_value_a_window_and_statistics(bench):
    refeed(bench)
    a = resolve(bench, fkey(bench, "a"))
    t, v = a.window(10.0)
    assert len(t) == 120 and t[-1] <= 0 and t[0] >= -10 and abs(v[10] - math.sin(10 / 8)) < 1e-3
    age, last = a.latest()
    assert abs(last - math.sin(119 / 8)) < 1e-3 and 0 <= age < 10
    st = a.stats(10.0)
    assert st["n"] == 120 and abs(st["max"] - max(math.sin(k / 8) for k in range(120))) < 1e-3 and st["pkpk"] > 1.5 and st["rate"] > 5
    vals, rate = a.uniform(64, 10.0)
    assert len(vals) == 64 and rate > 5
    ppk = resolve(bench, channel_key(KIND_POWER, "live", bench.ids["ppk"], "I"))
    t, m, lo, hi = ppk.window_full(2.0, 500)
    assert len(t) > 50 and (lo <= m + 1e-12).all() and (m <= hi + 1e-12).all() and ppk.latest() is not None
    x, r = ppk.uniform(1024, 1.0)
    assert len(x) == 1024 and r == 100000.0
    assert resolve(bench, "s|live|nothing|V") is None and resolve(bench, "bad") is None and resolve(bench, fkey(bench, "zzz")).alive() is False


def test_readings_are_written_with_an_si_prefix_and_ranges_are_round(bench):
    assert si_split(0.0328, "A") == ("32.80", "mA") and si_split(3.3, "V") == ("3.300", "V") and si_split(float("nan"), "V") == ("—", "V")
    assert si_split(23.46, "°C") == ("23.5", "°C") and si_split(12.5, "dB") == ("12.50", "dB") and si_split(0.0, "V")[0] == "0.000"
    assert si_scale(0.02, "A") == (1e-3, "m") and si_scale(5, "°C") == (1.0, "")
    assert nice_range(0.4, 3.1) == (0.0, 4.0) and nice_range(21.3, 27.9) == (20.0, 28.0) and nice_range(0.0, 0.0) == (0.0, 1.0)
    r = RangeTracker()
    assert r.get("k", "V", 0.2, 3.1) == (0.0, 4.0) and r.get("k", "V", 1.0, 2.0) == (0.0, 4.0)              # it only widens
    assert r.get("k", "V", 0.0, 9.0) == (0.0, 10.0) and r.get("p", "%", 3, 4) == (0.0, 100.0)
    r.reset()
    assert r.get("k", "V", 1.0, 2.0) != (0.0, 10.0)


def test_uart_fields_follow_the_log_and_can_be_cleared(bench):
    refeed(bench)
    uid = bench.ids["uart"]
    n0 = len(bench.uart_fields.arrays("live", uid, "n")[0])
    feed(bench, uid, ["n=500", "n=501"], 5)
    bench.uart_fields.update(force=True)
    t, v = bench.uart_fields.arrays("live", uid, "n")
    assert len(t) == n0 + 2 and v[-1] == 501.0
    assert bench.uart_fields.names("live", uid) == ["a", "b", "c", "n"] and bench.uart_fields.sources() == [("live", uid)]
    bench.uart_fields.clear()
    assert bench.uart_fields.sources() == [] and bench.uart_fields.arrays("live", uid, "n") is None


# ------------------------------------------------------------------------------------------------------------ the maths
def test_the_spectrum_of_a_sine_peaks_at_its_frequency_with_its_amplitude():
    rate, n = 1000.0, 2048
    t = np.arange(n) / rate
    x = 0.5 + 2.0 * np.sin(2 * np.pi * 125.0 * t)                       # (125 Hz falls on a bin: 125 / (1000 / 2048) = 256)
    f, mag = spectrum(x, rate, "rect", remove_dc=True)
    k = int(np.argmax(mag))
    assert abs(f[k] - 125.0) < 0.5 and abs(mag[k] - 2.0) < 0.02
    f2, mag2 = spectrum(x, rate, "hann", remove_dc=False)
    assert abs(mag2[0] - 0.5) < 0.05                                      # the DC part is the mean when it is kept
    assert spectrum(np.zeros(2), 100.0)[0].size == 0 and to_db(np.array([1.0, 0.1]))[1] == pytest.approx(-20.0)


def test_peaks_are_the_local_maxima_above_the_threshold_with_a_minimum_gap():
    t = np.linspace(0, 10, 1001)
    v = np.sin(2 * np.pi * 0.5 * t)                                       # 5 peaks, one per 2 s
    idx = find_peaks_np(t, v, 0.5, 1.0)
    assert len(idx) == 5 and np.allclose(t[idx], [0.5, 2.5, 4.5, 6.5, 8.5], atol=0.02)
    assert len(find_peaks_np(t, v, 0.5, 5.0)) == 2 and find_peaks_np(t, v, 2.0, 0.1) == [] and find_peaks_np(t[:2], v[:2], 0, 0) == []


# ------------------------------------------------------------------------------------------------------- every widget
@pytest.fixture
def make(app, bench):
    made = []
    refeed(bench)

    def build(ptype, **cfg):
        p = create_panel(bench, ptype, config=cfg or None)
        p.resize(520, 380)
        p.show()
        made.append(p)
        return p
    yield build
    for p in made:
        p.cleanup()
        p.deleteLater()


def test_all_28_widgets_are_registered_in_four_menu_groups_and_have_titles():
    assert len(WIDGET_TYPES) == 28
    groups = dict(panel_menu_groups())
    assert {len(groups[g]) for g in groups if g.startswith("Widgets")} == {5, 12, 6, 5}
    assert all(PANEL_TYPES[t][0] for t in WIDGET_TYPES) and len({PANEL_TYPES[t][0] for t in WIDGET_TYPES}) == 28


@pytest.mark.parametrize("ptype", WIDGET_TYPES)
def test_each_widget_draws_live_data_has_a_menu_and_keeps_its_choices(app, bench, make, ptype):
    p = make(ptype)
    pump(app, 0.6, [p])
    assert p.isVisible() and p.panel_type == ptype
    menu = QtWidgets.QMenu()
    p.fill_card_menu(menu)
    names = [a.text() for a in menu.actions()]
    assert "Source" in names or ("Channels" in names or "Channel" in names) and "Window" in names
    cfg = json.loads(json.dumps(p.to_config()))
    q = make(ptype, **cfg)
    assert q.to_config()["options"] == p.to_config()["options"]
    pump(app, 0.3, [q])


@pytest.mark.parametrize("ptype", [t for t in WIDGET_TYPES if t not in ("w_hex", "w_decoded", "w_packets")])
def test_a_chosen_set_of_channels_and_window_are_saved_and_restored(app, bench, make, ptype):
    p = make(ptype)
    keys = [fkey(bench, "a"), fkey(bench, "b")]
    p.set_keys(keys)
    p.set_window(30.0)
    pump(app, 0.4, [p])
    cfg = json.loads(json.dumps(p.to_config()))
    assert cfg["keys"] == keys[:1 if p.single else 2] or cfg["keys"] == keys and cfg["window_s"] == 30.0
    q = make(ptype, **cfg)
    assert q.window_s == 30.0 and [c.name for c in q.channels()] == [k.split("|")[3] for k in keys][:1 if q.single else 2]
    p.set_keys(None)
    assert p.keys is None and p.channels()


def test_toggling_channels_in_the_menu_adds_and_removes_them_and_single_widgets_keep_one(app, bench, make):
    p = make("w_readout")
    p.set_keys([fkey(bench, "a")])
    p.toggle_key(fkey(bench, "b"), True)
    assert [c.name for c in p.channels()] == ["a", "b"] and len(p.tiles.items) == 2
    p.toggle_key(fkey(bench, "a"), False)
    assert [c.name for c in p.channels()] == ["b"]
    f = make("w_fft")
    f.toggle_key(fkey(bench, "a"), True)
    f.toggle_key(fkey(bench, "b"), True)
    assert [c.name for c in f.channels()] == ["b"]                           # one channel at a time
    menu = QtWidgets.QMenu()
    f.fill_card_menu(menu)
    assert menu.actions()[0].text() == "Channel" and [a.text() for a in menu.actions()][1] == "Window"


def test_a_widget_without_data_says_so(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    p = create_panel(ctx, "w_gauge")
    p.show()
    pump(app, 0.3, [p])
    assert p.empty_lbl.isVisibleTo(p) and not p.content.isVisibleTo(p) and "No data" in p.empty_lbl.text()
    p.cleanup()
    ctx.shutdown()


def test_indicators_show_the_value_the_range_and_the_status(app, bench, make):
    r = make("w_readout")
    r.set_keys([fkey(bench, "a"), channel_key(KIND_SERIES, "live", bench.ids["att"], "CH1")])
    pump(app, 0.5, [r])
    t0, t1 = r.tiles.items
    assert t0.title.text() == "UART A · a" and t1.number.text() == "63.00" and t1.unit.text() == "dB"
    assert t1.hi_lbl.text().endswith("dB") and t0.bar.isVisible()
    r.set_option("bar", False)
    assert not t0.bar.isVisible()
    g = make("w_gauge")
    g.set_keys([fkey(bench, "n")])
    pump(app, 0.4, [g])
    gw = g.tiles.items[0]
    assert gw.number == "—" or gw.number.replace(".", "").lstrip("-").isdigit()
    for style in ("semi", "needle", "arc"):
        g.set_option("style", style)
        assert gw.style_name == style
    rd = make("w_radial")
    rd.set_keys([channel_key(KIND_SERIES, "live", bench.ids["att"], "CH1")])
    rd.set_option("percent", True)
    assert rd.tiles.items[0].percent
    lv = make("w_level")
    lv.set_keys([channel_key(KIND_SERIES, "live", bench.ids["att"], f"CH{i}") for i in (1, 2)])
    lv.set_option("horizontal", True)
    assert all(w.horizontal for w in lv.tiles.items) and lv.tiles.items[0].height() <= 34
    st = make("w_status")
    st.set_keys([fkey(bench, "a"), "s|live|gone|V"])
    pump(app, 0.4, [st])
    assert st.table.rowCount() == 1 and st.table.item(0, 2).text() in ("OK", "STALE", "NO DATA")


def test_a_plot_of_one_unit_keeps_it_on_the_axis_and_mixed_units_are_normalised(app, bench, make):
    p = make("w_plot")
    p.set_keys([channel_key(KIND_SERIES, "live", bench.ids["att"], f"CH{i}") for i in (1, 2)])
    pump(app, 0.5, [p])
    assert p.axis.unit == "dB" and len(p._items) == 2
    p.set_keys([fkey(bench, "a"), channel_key(KIND_SERIES, "live", bench.ids["att"], "CH1")])
    pump(app, 0.5, [p])
    assert p.axis.unit == "" and p.plot.getViewBox().viewRange()[1][1] <= 1.2                    # (0 - 1 each)
    p.set_keys([fkey(bench, "a"), fkey(bench, "b")])
    p.set_option("normalise", True)
    pump(app, 0.4, [p])
    assert p.host.legend._sig == ((p.channels()[0].label, "#2f7bff"), (p.channels()[1].label, "#2ecc71"))
    for style in ("step", "scatter", "area", "line"):
        p.set_option("style", style)
        pump(app, 0.2, [p])
        assert p._sig[1] == style
        it = p._items[0]
        assert it["scatter"].isVisible() == (style == "scatter") and it["curve"].isVisible() == (style != "scatter")


def test_step_scatter_area_and_stacked_area_have_their_own_defaults(app, bench, make):
    assert make("w_step").options["style"] == "step" and make("w_scatter").options["style"] == "scatter"
    a = make("w_area")
    a.set_keys([fkey(bench, "b"), fkey(bench, "c")])
    pump(app, 0.5, [a])
    assert a.options["style"] == "area" and a.options["stacked"] is True
    top = a._items[1]["curve"].getData()[1]
    assert np.nanmax(top) <= np.nanmax(np.abs(np.nan_to_num(a._items[0]["curve"].getData()[1]))) + 2.0 + 1e-6      # (b + c: the sum is the top line)


def test_the_waveform_wraps_the_time_axis_and_the_strip_chart_has_a_lane_per_channel(app, bench, make):
    w = make("w_waveform")
    w.set_keys([fkey(bench, "a")])
    w.set_window(5.0)
    pump(app, 0.5, [w])
    x = w._items[0]["curve"].xData
    assert x is not None and np.nanmin(x) >= 0.0 and np.nanmax(x) <= 5.0 and w.cursor.isVisible()
    s = make("w_strip")
    s.set_keys([fkey(bench, "a"), fkey(bench, "b"), fkey(bench, "c")])
    pump(app, 0.5, [s])
    assert len(s._lanes) == 3 and all(len(l["curve"].getData()[0]) > 10 for l in s._lanes)
    s.set_keys([fkey(bench, "a")])
    pump(app, 0.3, [s])
    assert len(s._lanes) == 1


def test_the_xy_plot_pairs_two_channels_and_the_menu_picks_them(app, bench, make):
    p = make("w_xy")
    p.set_keys([fkey(bench, "a"), fkey(bench, "b")])
    pump(app, 0.5, [p])
    x, y = p.dots.getData()
    assert len(x) > 20 and np.allclose(y, 2 * x, atol=0.02)                           # b is twice a
    p._set_slot(1, fkey(bench, "c"))
    pump(app, 0.3, [p])
    x, y = p.dots.getData()
    assert np.allclose(y, -x, atol=0.02) and p.channels()[1].name == "c"


def test_bar_stacked_pie_heatmap_and_correlation_show_the_channels(app, bench, make):
    keys = [fkey(bench, k) for k in ("a", "b", "c")]
    bar = make("w_bar")
    bar.set_keys(keys)
    pump(app, 0.4, [bar])
    assert len(bar._labels) == 3 and bar.bars.opts["x"].tolist() == [0, 1, 2]
    bar.set_option("mean", True)
    stk = make("w_stacked")
    stk.set_keys(keys)
    stk.set_option("buckets", 10)
    pump(app, 0.4, [stk])
    assert len(stk._bars) == 3
    pie = make("w_pie")
    pie.set_keys(keys)
    pump(app, 0.4, [pie])
    assert [i[0] for i in pie.pie.items] == ["a", "b", "c"] and all(i[2] >= 0 for i in pie.pie.items)
    hm = make("w_heatmap")
    hm.set_keys(keys)
    pump(app, 0.4, [hm])
    assert hm.img.image.shape == (3, 60)
    cm = make("w_corr")
    cm.set_keys(keys)
    pump(app, 0.4, [cm])
    m = cm.matrix(cm.channels())
    assert np.allclose(np.diag(m), 1.0) and m[0, 1] > 0.99 and m[0, 2] < -0.99 and m[1, 2] < -0.99          # b = 2a, c = -a
    assert len(cm._texts) == 9 and cm._texts[1].textItem.toPlainText() == "+1.00"


def test_the_analysis_widgets_find_the_spectrum_the_peaks_and_the_statistics(app, bench, make):
    ppk = channel_key(KIND_POWER, "live", bench.ids["ppk"], "I")
    f = make("w_fft")
    f.set_keys([ppk])
    f.set_window(1.0)
    pump(app, 0.5, [f])
    xs, ys = f.curve.getData()
    assert len(xs) > 500 and xs.max() > 40000 and f.peak_dot.isVisible()
    for opt, val in (("db", False), ("logx", True), ("window", "rect"), ("size", 1024), ("average", 4)):
        f.set_option(opt, val)
        pump(app, 0.2, [f])
    assert len(f.curve.getData()[0]) <= 512
    for ptype in ("w_spectrogram", "w_waterfall"):
        w = make(ptype)
        w.set_keys([ppk])
        w.set_window(1.0)
        pump(app, 0.8, [w])
        assert len(w._rows) >= 2
        w.clear_history()
    h = make("w_hist")
    h.set_keys([fkey(bench, "a"), fkey(bench, "b")])
    h.set_option("normal", True)
    pump(app, 0.4, [h])
    counts = h._bars[0].getData()[1]
    assert counts is not None and counts.sum() == 120 and len(h._bars) == 2
    h.set_keys([fkey(bench, "a"), channel_key(KIND_SERIES, "live", bench.ids["att"], "CH1")])
    pump(app, 0.3, [h])
    assert len(h._bars) == 1                                                       # (one axis, one unit: the other channel is left out)
    pk = make("w_peaks")
    pk.set_keys([fkey(bench, "a")])
    pk.set_window(30.0)
    pk.set_option("sigma", 1.0)
    pk.set_option("gap", 0.5)
    pump(app, 0.4, [pk])
    assert pk.table.rowCount() >= 1 and "peak" in pk.summary.text()
    sg = make("w_signal")
    sg.set_keys([fkey(bench, "a"), fkey(bench, "b")])
    sg.set_window(900.0)                                                          # (the lines were fed a few seconds ago)
    pump(app, 0.4, [sg])
    assert sg.table.rowCount() == 2 and sg.table.item(0, 0).text() == "UART A · a" and sg.table.item(1, 8).text() != "—"
    assert sg.table.item(0, 10).text() == "120"


# ----------------------------------------------------------------------------------------------------------- monitors
def test_the_live_table_and_the_data_log_list_channels_and_rows(app, bench, make, monkeypatch, tmp_path):
    keys = [fkey(bench, "a"), fkey(bench, "b")]
    lv = make("w_live")
    lv.set_keys(keys)
    pump(app, 0.4, [lv])
    assert lv.model.rowCount() == 2 and lv.model.rows[0][0].endswith("UART A · a") and lv.model.rows[0][2] != "—"
    dl = make("w_datalog")
    dl.set_keys(keys)
    dl.set_window(60.0)
    pump(app, 0.4, [dl])
    assert dl.model.headers == ["Time", "UART A · a", "UART A · b"] and dl.model.rowCount() >= 100
    assert abs(float(dl.model.rows[5][2].split()[0]) - 2 * float(dl.model.rows[5][1].split()[0])) < 0.01
    out = tmp_path / "log.csv"
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: (str(out), "")))
    dl.export_csv()
    lines = out.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "Time,UART A · a,UART A · b" and len(lines) == dl.model.rowCount() + 1


def test_the_hex_viewer_dumps_the_received_bytes(app, bench, make):
    bench.live.log.clear()
    p = make("w_hex")
    p.set_source(bench.ids["uart"])
    feed(bench, bench.ids["uart"], ["OK:HELLO", "AA 55"], 5)
    pump(app, 0.5, [p])
    text = p.view.toPlainText()
    assert "00000000  4F 4B 3A 48 45 4C 4C 4F 0A 41 41 20 35 35 0A" in text and "|OK:HELLO·AA 55·|" in text
    p.options["width"] = 8
    p._render()
    assert p.view.toPlainText().splitlines()[0].startswith("00000000") and "|" in p.view.toPlainText().splitlines()[0]
    p.reset_view()
    assert p.view.toPlainText() == ""


def test_the_decoded_messages_and_packet_inspector_name_type_fields_and_checksum(app, bench, make):
    uid = bench.ids["uart"]
    body = [0xAA, 0x55, 0x01, 0x0A]
    p = make("w_packets")
    p.set_source(uid)
    feed(bench, uid, ["temp=23.5 hum:41", '{"t": 1, "u": 2}', "1.5, 2.5", " ".join(f"{b:02X}" for b in body + [sum(body) & 0xFF]), "boot ok"], 5)
    pump(app, 0.5, [p])
    rows = {r[3]: r for r in p.model.rows[-5:]}
    assert [r[2] for r in p.model.rows[-5:]] == ["KV", "JSON", "CSV", "HEX", "TEXT"]
    hex_row = p.model.rows[-2]
    assert hex_row[5] == "✓ sum8" and p.model.rows[-5][4] == "2" and p.model.rows[-4][4] == "2" and p.model.rows[-1][4] == ""
    assert rows["boot ok"][1] == "UART A"
    p.table.selectRow(len(p.model.rows) - 5)
    pump(app, 0.2, [p])
    detail = p.detail_view.toPlainText()
    assert "type    KV" in detail and "temp" in detail and "23.5" in detail
    p.table.selectRow(len(p.model.rows) - 2)
    pump(app, 0.2, [p])
    assert "checksum: sum8" in p.detail_view.toPlainText()
    d = make("w_decoded")
    d.set_source(uid)
    d.set_option("numbers_only", True)
    feed(bench, uid, ["just text", "v=1"], 5)
    pump(app, 0.5, [d])
    assert all(r[2] != "TEXT" for r in d.model.rows) and d.model.rows[-1][3] == "v=1"
    assert not hasattr(d, "detail_view")
    d.set_source(None)
    assert d.to_config()["source"] is None


# --------------------------------------------------------------------------------------------------------- the preset
def test_the_widgets_tab_lays_out_the_dashboard_and_widgets_stay_out_of_the_time_sync(app, bench):
    tab = WorkspaceTab(bench, "Widgets")
    tab.apply_preset("widgets")
    types = sorted(p.panel_type for p in tab.panels())
    assert types == sorted(["w_readout", "w_gauge", "w_radial", "w_status", "w_plot", "w_fft", "uart_log", "w_hist", "w_xy",
                            "w_decoded", "w_live", "w_datalog"])
    assert all(p.sync_group == "" for p in tab.panels() if p.panel_type.startswith("w_"))
    tab.set_sync(True)
    assert all(p.sync_group == "" for p in tab.panels() if p.panel_type.startswith("w_"))
    for p in tab.panels():
        p.refresh()
    tab.clear()


def test_a_readout_can_be_one_large_number(app, bench, make):
    r = make("w_readout")
    r.set_keys([fkey(bench, "n")])
    r.set_option("large", True)
    pump(app, 0.4, [r])
    tile = r.tiles.items[0]
    assert tile.minimumHeight() >= 130 and "font-size" in tile.number.styleSheet()
    big = int(tile.number.styleSheet().split("font-size:")[1].split("px")[0])
    r.set_option("large", False)
    pump(app, 0.3, [r])
    small = int(tile.number.styleSheet().split("font-size:")[1].split("px")[0])
    assert big > small and tile.minimumHeight() == 0


def test_a_card_that_cannot_draw_says_why_instead_of_raising(app, bench, make, monkeypatch):
    p = make("w_bar")
    pump(app, 0.3, [p])
    assert p.content.isVisibleTo(p)

    def boom(chans):
        raise RuntimeError("no way")
    monkeypatch.setattr(p, "update_view", boom)
    p.update_now()
    assert p.empty_lbl.isVisibleTo(p) and "RuntimeError: no way" in p.empty_lbl.text() and not p.content.isVisibleTo(p)
    monkeypatch.undo()
    p.update_now()
    assert p.content.isVisibleTo(p) and not p.empty_lbl.isVisibleTo(p)
