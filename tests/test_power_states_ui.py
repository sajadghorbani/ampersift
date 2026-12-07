"""The Power States card (ui/panels/power_states.py): it follows a PPK2 / Arc, finds the states of a live window on a worker thread, shows them as bars and
a table with a battery life, compares against a pinned A and keeps its options in the saved layout. Simulated sources only: the simulated PPK2 sleeps at
3.2 uA, wakes to about 6.8 mA for 18 ms every second and bursts to 14 mA for 3 ms."""
import csv
import json
import time

import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.ui.panels.power_states import PowerStatesPanel, _days  # noqa: E402
from app.ui.workspace import PANEL_TYPES, create_panel, panel_menu_groups  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return get_app()


def wait(app, cond, panel=None, seconds=25.0):
    end = time.time() + seconds
    while time.time() < end:
        if panel is not None:
            panel.refresh()
        app.processEvents()
        if cond():
            return True
        time.sleep(0.03)
    return False


@pytest.fixture
def bench(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=2, n_uart=0, connect=True)
    ctx.set_focus_source(next(iter(ctx.manager.specs)))
    pump(app, 4.5)                                                                                  # (a few wake-ups on the charts)
    p = create_panel(ctx, "power_states")
    p.resize(900, 600)
    p.show()
    assert wait(app, lambda: p.result is not None, p)
    yield ctx, p
    p.cleanup()
    ctx.shutdown()


def texts(menu):
    return [a.text() for a in menu.actions()]


def column(p, c):
    return [p.table.item(r, c).text() for r in range(p.table.rowCount())]


def test_the_card_is_a_panel_type_in_the_analysis_menu_and_waits_without_a_source(app, tmp_path):
    assert PANEL_TYPES["power_states"] == ("Power States", PowerStatesPanel)
    assert "power_states" in [k for k, _l in dict(panel_menu_groups())["Power and analysis"]]
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    p = create_panel(ctx, "power_states")
    p.show()
    pump(app, 0.3, [p])
    assert p.ref is None and p.result is None and "No PPK2" in p.summary.text() and p.table.rowCount() == 0 and p.states_result() is None
    assert not p.analyse() and not p.act_clear.isEnabled()
    p.cleanup()
    ctx.shutdown()


def test_the_card_finds_the_states_of_the_followed_source_and_shows_time_charge_and_battery_life(app, bench):
    ctx, p = bench
    assert p.ref == ("live", ctx.focus_source) and p.title.endswith("Power States")
    r = p.states_result()
    assert [s["name"] for s in r["states"]] == ["S0 (lowest)", "S1", "S2 (highest)"] and r["energy"] is None
    assert column(p, 0) == ["S0 (lowest)", "S1", "S2 (highest)"] and p.table.columnCount() == 6 and p.table.horizontalHeaderItem(5).text() == "—"
    assert column(p, 1)[0].endswith("µA") and column(p, 1)[1].endswith("mA") and column(p, 2)[0].startswith("9") and "×" in column(p, 3)[1]
    assert column(p, 5) == ["—", "—", "—"] and len(p.bars) == 2 and len(p.bars[0].opts["height"]) == 3
    text = p.summary.text()
    assert "3 states" in text and "average" in text and "220 mAh lasts" in text and "days" in text and "A (" not in text
    assert abs(sum(p.bars[0].opts["height"]) - 100.0) < 1e-6 and abs(sum(p.bars[1].opts["height"]) - 100.0) < 1e-6
    assert p.bars[1].opts["height"][1] > 50.0                                                       # (the active state costs most of the charge)


def test_the_options_change_what_is_analysed_and_wrong_ones_are_refused(app, bench):
    ctx, p = bench
    p.set_option("max_states", 2)
    assert p.btn_states.text() == "Up to 2 ▾" and wait(app, lambda: p.result is not None and len(p.result.states) == 2, p)
    assert column(p, 0) == ["sleep", "active"] and len(p.bars[0].opts["height"]) == 2
    p.set_option("max_states", 6)
    p.set_option("window", "10s")
    assert p.btn_window.text() == "Last 10 s ▾" and wait(app, lambda: p.result is not None and len(p.result.states) == 3 and 8.0 < p.result.duration_s < 11.0, p)
    p.set_option("min_stay_ms", 10.0)
    assert p.btn_stay.text() == "Stay ≥ 10 ms ▾" and wait(app, lambda: p.result is not None and len(p.result.states) == 2 and p.result.states[1].dwell_min_s >= 0.009, p)
    p.set_option("min_stay_ms", 0.5)
    p.set_option("voltage", 3.3)
    assert wait(app, lambda: p.result is not None and p.result.energy_uj is not None, p)
    assert p.table.horizontalHeaderItem(5).text() == "Energy" and all(c.endswith("%") for c in column(p, 5))
    assert "µJ" in p.summary.text() or "mJ" in p.summary.text()
    p.set_option("capacity_mah", 1000.0)
    assert "1000 mAh lasts" in p.summary.text()
    before = p.summary.text()
    p.set_option("usable_pct", 50.0)
    assert p.summary.text() != before and p.result is not None                                     # (only the life changed: no new analysis was needed)
    for name, value, msg in (("window", "forever", "unknown window"), ("max_states", 1, "between 2 and 12"), ("max_states", 99, "between 2 and 12"),
                             ("min_stay_ms", 0.0, "above 0"), ("capacity_mah", -5.0, "above 0"), ("usable_pct", 0.0, "usable share"), ("usable_pct", 101.0, "usable share"),
                             ("self_discharge_pct", -1.0, "cannot be negative"), ("voltage", -1.0, "cannot be negative")):
        with pytest.raises(ValueError, match=msg):
            p.set_option(name, value)
    with pytest.raises(KeyError):
        p.set_option("colour", "red")


def test_a_pinned_result_is_the_reference_and_the_next_one_is_compared_with_it(app, bench):
    ctx, p = bench
    assert p.reference is None and p.comparison is None
    p.pin_reference()
    assert p.reference is not None and p.reference["states"][0]["name"] == "S0 (lowest)" and p.act_clear.isEnabled() and p.reference_label.startswith("PPK")
    other = next(r for r in p._refs() if r != p.ref)                                                # (the second simulated PPK2 sleeps and wakes differently)
    p.set_device(other, pin=True)
    assert p.comparison is None                                                                     # (A is not compared with itself)
    assert p.pinned and p.ref == other and wait(app, lambda: p.comparison is not None, p)
    assert p.table.horizontalHeaderItem(6).text() == "vs A" and all("current" in c or c == "new" for c in column(p, 6))
    assert "A (" in p.summary.text() and "B draws" in p.summary.text() and p.comparison["rows"][0]["a"] == "S0 (lowest)"
    p.clear_reference()
    assert p.reference is None and p.comparison is None and p.table.columnCount() == 6 and "A (" not in p.summary.text() and not p.act_clear.isEnabled()
    p.pin_reference()
    p.result = None
    p.pin_reference()                                                                               # (nothing on show: nothing is pinned over the old one)
    assert p.reference is not None


def test_a_window_selected_in_a_chart_is_analysed_and_without_one_the_card_says_so(app, bench):
    ctx, p = bench
    p.set_option("window", "selection")
    assert p.btn_window.text() == "Chart selection ▾"
    ctx.selection = None
    assert not p.analyse() and "Select a window in a chart" in p.summary.text() and p.result is None
    from app.ui.context import Selection
    st = p.stream()
    a, b = st.time_range()
    ctx.set_selection(Selection([p.ref], ctx.display_s("live", a), ctx.display_s("live", b), explicit=True))
    assert wait(app, lambda: p.result is not None, p) and 3 <= len(p.result.states) <= 3 and p.result.duration_s > 3.0


def test_the_menus_list_the_choices_and_the_battery_dialog_sets_the_options(app, bench, monkeypatch):
    ctx, p = bench
    menu = QtWidgets.QMenu()
    p._device_menu(menu)
    assert len(texts(menu)) == 2 and [a for a in menu.actions() if a.isChecked()][0].text() == ctx.source_name(p.ref)
    menu = QtWidgets.QMenu()
    p._window_menu(menu)
    assert texts(menu) == ["Last 10 s", "Last 60 s", "Last 10 min", "All data", "Chart selection"] and menu.actions()[1].isChecked()
    menu = QtWidgets.QMenu()
    p._states_menu(menu)
    assert texts(menu) == [f"Up to {n} states" for n in (2, 3, 4, 5, 6, 8)] and menu.actions()[4].isChecked()
    menu = QtWidgets.QMenu()
    p._stay_menu(menu)
    assert texts(menu) == ["0.1 ms", "0.5 ms", "2 ms", "10 ms"] and menu.actions()[1].isChecked()
    menu.actions()[2].trigger()
    assert p.opts["min_stay_ms"] == 2.0

    def fill(self):
        boxes = {b.suffix().strip(): b for b in self.findChildren(QtWidgets.QDoubleSpinBox)}
        boxes["mAh"].setValue(500.0)
        boxes["%"].setValue(70.0)
        boxes["% / year"].setValue(2.0)
        boxes["V"].setValue(3.0)
        return QtWidgets.QDialog.DialogCode.Accepted
    monkeypatch.setattr(QtWidgets.QDialog, "exec", fill)
    p._battery_dialog()
    assert (p.opts["capacity_mah"], p.opts["usable_pct"], p.opts["self_discharge_pct"], p.opts["voltage"]) == (500.0, 70.0, 2.0, 3.0)
    monkeypatch.setattr(QtWidgets.QDialog, "exec", lambda self: QtWidgets.QDialog.DialogCode.Rejected)
    p._battery_dialog()
    assert p.opts["capacity_mah"] == 500.0


def test_the_states_are_exported_as_csv(app, bench, tmp_path, monkeypatch):
    ctx, p = bench
    out = tmp_path / "states.csv"
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: (str(out), "CSV (*.csv)")))
    p.export_csv()
    rows = list(csv.reader(out.open(encoding="utf-8")))
    assert rows[0][:4] == ["state", "from_uA", "to_uA", "mean_uA"] and len(rows) == 4 and rows[1][0] == "S0 (lowest)" and rows[3][2] == ""
    assert float(rows[1][3]) == pytest.approx(3.2, rel=0.15) and float(rows[2][3]) == pytest.approx(6800, rel=0.15) and float(rows[1][8]) > 0.9
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: ("", "")))
    p.export_csv()                                                                                  # (cancelled: nothing happens)


def test_the_options_are_saved_with_the_layout_and_a_script_can_name_the_source(app, bench):
    ctx, p = bench
    p.set_option("window", "10min")
    p.set_option("max_states", 4)
    p.set_option("capacity_mah", 1000.0)
    cfg = json.loads(json.dumps(p.to_config()))
    assert cfg["device"] == list(p.ref) and cfg["window"] == "10min" and cfg["max_states"] == 4 and cfg["capacity_mah"] == 1000.0 and cfg["pinned"] is False
    q = create_panel(ctx, "power_states", config=cfg)
    assert q.ref == p.ref and q.opts == p.opts and q.btn_window.text() == "Last 10 min ▾" and q.btn_states.text() == "Up to 4 ▾"
    q.cleanup()
    sid = [r for r in p._refs() if r != p.ref][0][1]
    r = create_panel(ctx, "power_states", config={"source": sid, "window": "nonsense", "max_states": "x", "capacity_mah": -1})
    assert r.ref == ("live", sid) and r.pinned
    assert (r.opts["window"], r.opts["max_states"], r.opts["capacity_mah"]) == ("60s", 6, 220.0)                  # (what does not fit is ignored)
    r.cleanup()
    later = create_panel(ctx, "power_states", config={"device": ["live", "ppk2-that-comes-later"]})
    assert later.ref is None and later._pending_ref == ("live", "ppk2-that-comes-later")
    later.cleanup()


def test_battery_lives_are_written_in_the_unit_that_reads_best():
    assert _days(1000) == "2.74 years" and _days(26.17) == "26.2 days" and _days(1.5) == "36 hours" and _days(0.01) == "0.24 hours"
