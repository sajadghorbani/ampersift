"""Temperature Chamber Control card: the program editor (text, table, graph), saved programs, running a program on a simulated climate
chamber (setpoints, events, progress, end action, waiting for the temperature, errors), the questions before a run, the device picker,
the configuration round trip and the ready-made tab. Simulated chambers only; nothing here touches hardware."""
import json
import math
import time

import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtCore, QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.core.errors import VoltageControlError  # noqa: E402
from app.core.events import KIND_EXTERNAL  # noqa: E402
from app.devices.specs import KIND_CHAMBER, SourceSpec  # noqa: E402
from app.devices.temperature_program import Program, Segment, parse_text  # noqa: E402
from app.ui.panels import temperature as tm  # noqa: E402
from app.ui.workspace import (CHAMBER_ROW_H, PANEL_TYPES, PRESETS, TAB_NAMES, TAB_PRESETS, WorkspaceTab, WorkspaceTabs,  # noqa: E402
                              create_panel)

Qt = QtCore.Qt


@pytest.fixture(scope="module")
def app():
    return get_app()


class Bench:
    """A context with one simulated, connected chamber (limits -30 to 150 °C) that runs its thermal model 300 times faster."""

    def __init__(self, tmp_path, ppk=0):
        self.ctx = make_ctx(tmp_path, n_ppk=ppk, n_uart=0, connect=False)
        spec = SourceSpec.new(KIND_CHAMBER, "Chamber", simulated=True, poll_s=0.05, min_c=-30, max_c=150)
        spec.sim = {"time_scale": 300.0}
        self.sid = self.ctx.manager.add(spec).id
        self.ctx.sources_changed.emit()
        self.ctx.manager.connect(self.sid)
        end = time.time() + 8
        while time.time() < end and "actual" not in self.ctx.manager.instrument_state(self.sid):
            time.sleep(0.03)
        self.link = self.ctx.manager.workers[self.sid].transport.link

    def start_chamber(self):
        self.ctx.manager.set_chamber(self.sid, run=True)
        end = time.time() + 5
        while time.time() < end and not self.ctx.manager.instrument_state(self.sid).get("running"):
            time.sleep(0.03)

    def labels(self):
        return [e.label for e in self.ctx.live.events.all((KIND_EXTERNAL,))]


@pytest.fixture
def bench(app, tmp_path):
    b = Bench(tmp_path)
    yield b
    b.ctx.shutdown()


@pytest.fixture
def panel(app, bench):
    p = create_panel(bench.ctx, "chamber")
    p.resize(560, 700)
    p.show()
    pump(app, 0.3)
    p.time_scale = 100.0
    p.bench = bench
    yield p
    p.cleanup()
    p.deleteLater()


def wait_state(app, p, states, seconds=15):
    end = time.time() + seconds
    while time.time() < end:
        p.refresh()
        app.processEvents()
        if p.runner is not None and p.runner.state in states:
            return True
        time.sleep(0.03)
    return False


def tick(p, n=6):
    for _ in range(n):
        p.refresh()


def answer(monkeypatch, label):
    """Answer the question before a run by clicking the button called ``label`` (None: close it); returns what was asked."""
    seen = {"n": 0}

    def fake_exec(self):
        seen["n"] += 1
        seen["text"] = self.text()
        seen["buttons"] = [b.text().replace("&", "") for b in self.buttons()]
        for b in self.buttons():
            if b.text().replace("&", "") == label:
                b.click()
        return 0
    monkeypatch.setattr(QtWidgets.QMessageBox, "exec", fake_exec)
    return seen


# ------------------------------------------------------------------------------------------ registration and tabs
def test_the_card_is_registered_and_builds_without_a_chamber(app, tmp_path):
    assert PANEL_TYPES["chamber"][0] == "Temperature Chamber Control" and "chamber" in PRESETS
    assert "chamber" in TAB_PRESETS and TAB_NAMES["chamber"] == "Temperature Chamber Control" and CHAMBER_ROW_H == 340
    ctx = make_ctx(tmp_path, n_ppk=1, n_uart=0, connect=False)               # a PPK2 is not a chamber
    p = create_panel(ctx, "chamber")
    p.show()
    pump(app, 0.2)
    assert p.title == "Temperature Chamber Control" and p.source_id is None and p.combo.count() == 0
    assert "No climate chamber" in p.run_lbl.text() and not p.b_run.isEnabled() and not p.dlg_run.isEnabled()
    assert "No climate chamber" in p.mode_lbl.text()
    p.run()                                                                   # nothing to run on: nothing happens
    assert p.runner is None
    p.cleanup()
    ctx.shutdown()


def test_the_ready_made_tab_has_the_program_the_chart_and_the_control_card(app, bench):
    tab = WorkspaceTab(bench.ctx, "t")
    tab.apply_preset("chamber")
    assert sorted(p.panel_type for p in tab.panels()) == ["chamber", "devicectl", "series"]
    prog = next(p for p in tab.panels() if p.panel_type == "chamber")
    chart = next(p for p in tab.panels() if p.panel_type == "series")
    ctl = next(p for p in tab.panels() if p.panel_type == "devicectl")
    assert prog.source_id == bench.sid and prog.pinned and chart.ref == ("live", bench.sid) and chart.pinned
    assert ctl.source_id == bench.sid and ctl.pinned and chart.sync_group == "A"
    tab.rearrange("stacked")
    tab.rearrange("side_by_side")
    assert len(tab.panels()) == 3
    tab.clear()


def test_the_preset_without_a_chamber_still_builds_its_three_cards(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=1, n_uart=0, connect=False)
    tab = WorkspaceTab(ctx, "t")
    tab.apply_preset("chamber")
    assert sorted(p.panel_type for p in tab.panels()) == ["chamber", "devicectl", "series"]
    tab.clear()
    ctx.shutdown()


def test_a_chamber_has_a_device_tab_and_a_row_in_the_instruments_tab(app, bench):
    tabs = WorkspaceTabs(bench.ctx)
    tab = tabs.open_device_tab(bench.sid)
    assert sorted(p.panel_type for p in tab.panels()) == ["devicectl", "series"] and tab.preset == "instrument"
    assert tabs.open_device_tab(bench.sid) is tab and tabs.count() == 1
    t2 = tabs.new_tab(preset="instruments")
    assert sorted(p.panel_type for p in t2.panels()) == ["devicectl", "series"]
    tabs.clear_all()


def test_the_tab_and_its_program_survive_save_and_restore(app, bench):
    tab = WorkspaceTab(bench.ctx, "t")
    tab.apply_preset("chamber")
    prog = next(p for p in tab.panels() if p.panel_type == "chamber")
    prog.set_program(parse_text("40C 5min, ramp to -10C 20min, settle 0.5C, repeat 2, then stop"))
    blob = json.loads(json.dumps(tab.state()))
    tab2 = WorkspaceTab(bench.ctx, "t2")
    tab2.restore(blob)
    q = next(p for p in tab2.panels() if p.panel_type == "chamber")
    assert q.program.to_dict() == prog.program.to_dict() and q.source_id == bench.sid and q.pinned
    tab.clear()
    tab2.clear()


# ------------------------------------------------------------------------------------------ text <-> table <-> graph
def test_the_requirement_example_in_text_fills_the_table_and_the_graph(app, panel):
    panel.text.setText("85C 2h, -20C 30min, 25C 10m")
    panel._text_committed()
    segs = panel.program.segments
    assert [(s.c, s.duration_s) for s in segs] == [(85.0, 7200.0), (-20.0, 1800.0), (25.0, 600.0)]
    assert panel.table.rowCount() == 3
    assert [panel.table.item(i, 2).text() for i in range(3)] == ["2 h", "30 min", "10 min"]
    assert [round(panel.table.cellWidget(i, 1).value(), 1) for i in range(3)] == [85.0, -20.0, 25.0]
    assert "3 steps" in panel.status.text() and "2 h 40 min" in panel.status.text() and panel.status.text().startswith("✔")
    blocks = panel.item.blocks
    assert len(blocks) == 3 and blocks[0].w > blocks[1].w > blocks[2].w and blocks[2].w >= 0.6
    assert [lab for _, lab in panel.axis.marks] == ["0", "2 h", "2 h 30 min", "2 h 40 min"]
    assert panel.start_at.count() == 3 and "85 °C" in panel.start_at.itemText(0)
    assert panel.text.text() == tm.format_text(panel.program)               # the box shows the normal form


def test_a_bad_text_is_explained_and_the_program_is_kept(app, panel):
    before = panel.program.to_dict()
    panel.text.setText("85C banana")
    panel._text_live("85C banana")
    assert panel.status.text().startswith("✗")
    panel._text_committed()
    assert panel.program.to_dict() == before and panel.status.text().startswith("✗")
    panel.text.setText("200C 10min")                                         # parses, but is outside the chamber's limits
    panel._text_committed()
    assert panel.status.text().startswith("✗") and "outside" in panel.status.text() and "-30 to 150" in panel.status.text()
    assert "Vötsch VT 4002" in panel.status.text() and not panel.b_run.isEnabled() and not panel.dlg_run.isEnabled()
    assert panel.run_lbl.text().startswith("✗")
    panel.text.setText("50C 2s")                                             # shorter than the chamber's own cycle
    panel._text_committed()
    assert "at least 5 s" in panel.status.text() and not panel.b_run.isEnabled()
    panel.text.setText("")                                                    # no steps at all
    panel._text_committed()
    assert "no steps" in panel.status.text() and not panel.b_run.isEnabled()
    panel.text.setText("50C 10s")
    panel._text_committed()
    assert panel.status.text().startswith("✔") and panel.b_run.isEnabled()


def test_keywords_in_the_text_drive_repeat_end_action_and_waiting(app, panel):
    panel.text.setText("30C 10s, 50C 5s, settle 1.5C, settle timeout 20min, repeat 4, then stop")
    panel._text_committed()
    p = panel.program
    assert (p.repeat, p.end_action, p.settle_tol_c, p.settle_timeout_s) == (4, "stop", 1.5, 1200.0)
    assert panel.repeat.value() == 4 and panel.end.currentData() == "stop" and "4× = 1 min" in panel.status.text()
    assert panel.wait_temp.isChecked() and panel.tol.value() == 1.5 and panel.max_wait.text() == "20 min"
    assert panel.tol.isEnabled() and panel.max_wait.isEnabled()
    panel.repeat.setValue(0)
    assert panel.program.repeat == 0 and "repeat forever" in panel.text.text() and "until stopped" in panel.status.text()
    panel.end.setCurrentIndex(panel.end.findData("initial"))
    assert panel.program.end_action == "initial" and "then return" in panel.text.text()
    panel.wait_temp.setChecked(False)
    assert panel.program.settle_tol_c == 0 and "settle" not in panel.text.text() and not panel.tol.isEnabled()
    panel.wait_temp.setChecked(True)
    panel.tol.setValue(2.0)
    assert panel.program.settle_tol_c == 2.0 and "settle 2 °C" in panel.text.text()
    panel.max_wait.setText("90s")
    panel._max_wait_committed()
    assert panel.program.settle_timeout_s == 90.0 and "settle timeout 1 min 30 s" in panel.text.text()
    panel.max_wait.setText("soon")
    panel._max_wait_committed()
    assert panel.program.settle_timeout_s == 90.0 and panel.max_wait.text() == "1 min 30 s" and panel.status.text().startswith("✗")
    panel.text.setText("30C 10s, 50C 5s")                                    # text without options: the defaults
    panel._text_committed()
    assert (panel.program.repeat, panel.program.end_action, panel.program.settle_tol_c) == (1, "keep", 0.0)
    assert panel.repeat.value() == 1 and not panel.wait_temp.isChecked()


def test_a_tolerance_typed_in_the_text_is_not_rounded_by_other_edits(app, panel):
    panel.text.setText("30C 10s, settle 0.25C")
    panel._text_committed()
    panel.repeat.setValue(3)
    assert panel.program.settle_tol_c == 0.25 and panel.program.repeat == 3


def test_table_edits_update_text_and_graph(app, panel):
    panel.set_program(parse_text("30C 10s, 20C 20s"))
    panel.table.item(0, 2).setText("1h30m")
    assert panel.program.segments[0].duration_s == 5400 and "1 h 30 min" in panel.text.text()
    panel.table.item(1, 2).setText("nonsense")                                 # rejected, the cell reverts
    assert panel.program.segments[1].duration_s == 20 and panel.table.item(1, 2).text() == "20 s"
    assert panel.status.text().startswith("✗")
    panel.table.cellWidget(1, 1).setValue(-12.5)
    assert panel.program.segments[1].c == -12.5 and "-12.5 °C" in panel.text.text() and panel.item.blocks[1].c == -12.5
    panel.table.cellWidget(1, 3).findChild(QtWidgets.QCheckBox).setChecked(True)
    assert panel.program.segments[1].ramp and "ramp to -12.5 °C" in panel.text.text() and panel.item.blocks[1].ramp
    panel.table.item(0, 4).setText("soak")
    assert panel.program.segments[0].label == "soak"


def test_step_buttons_add_duplicate_delete_and_move(app, panel):
    panel.set_program(parse_text("30C 10s, 20C 20s, 10C 30s"))
    panel._select(1)
    panel.b_dup.click()
    assert [s.c for s in panel.program.segments] == [30, 20, 20, 10] and panel._selected == 2
    panel.b_up.click()
    assert panel._selected == 1
    panel.b_del.click()
    assert [s.c for s in panel.program.segments] == [30, 20, 10]
    panel._select(2)
    panel.b_up.click()
    assert [s.c for s in panel.program.segments] == [30, 10, 20]
    panel.b_down.click()
    assert [s.c for s in panel.program.segments] == [30, 20, 10]
    panel.b_add.click()
    assert len(panel.program.segments) == 4 and panel.program.segments[-1].c == 10 and panel.table.rowCount() == 4
    panel._select(-1)
    panel.b_del.click()                                                       # nothing selected: nothing happens
    assert len(panel.program.segments) == 4
    panel.set_program(Program())                                              # an empty program: a new step has defaults
    panel.b_add.click()
    assert panel.program.segments[0].c == tm.DEFAULT_C and panel.program.segments[0].duration_s == tm.DEFAULT_S


# ------------------------------------------------------------------------------------------ the graph
def test_the_graph_spans_the_chamber_limits_and_colours_by_temperature(app, panel):
    lo, hi = panel.item.y_lo, panel.item.y_hi
    assert lo < -30 < 150 < hi and (lo, hi) == tm.c_range(-30, 150)
    assert (panel.item.lo, panel.item.hi) == (-30, 150) and panel._dev == "Vötsch VT 4002"
    cold, hot = tm.temp_color(-30, lo=-30, hi=150), tm.temp_color(150, lo=-30, hi=150)
    assert cold.blueF() > cold.redF() and hot.redF() > hot.blueF()
    assert tm.temp_color(60, lo=-30, hi=150).hue() != cold.hue() != hot.hue()
    # the limits are the chamber's: editing them in its settings moves the graph
    spec = panel.bench.ctx.manager.specs[panel.bench.sid]
    p = spec.chamber()
    p.min_c, p.max_c = -10.0, 100.0
    spec.params = p.to_dict()
    panel._update_mode_row()
    assert (panel.item.lo, panel.item.hi) == (-10, 100) and panel.item.y_hi < 150
    assert "-10 to 100" in panel.mode_lbl.text()


def test_graph_gestures_edit_temperature_and_duration_and_select(app, panel):
    panel.set_program(parse_text("40C 10s, 20C 10min"))
    b0, b1 = panel.item.blocks
    px_x = panel.vb.width() / (panel.vb.viewRange()[0][1] - panel.vb.viewRange()[0][0])
    assert panel._hit(b0.x0 + b0.w / 2, 40.0, 0, 0) == (0, "top")
    assert panel._hit(b0.x0 + b0.w / 2, 5.0, 0, 0) == (0, "body")
    assert panel._hit(b0.x0 + b0.w - 2 / px_x, 5.0, 0, 0) == (0, "right")
    assert panel._hit(b1.x0 + b1.w / 2, 120.0, 0, 0) == (-1, "")
    panel._grab(0, "top", b0.x0 + 0.2, 62.4, True)                            # the temperature, snapped to 1 °C
    assert panel.program.segments[0].c == 62.0 and panel._selected == 0
    panel._grab(1, "top", b1.x0 + 0.2, -100.0, True)
    assert panel.program.segments[1].c == -30.0                               # clamped to the chamber's limits
    panel._grab(0, "right", b0.x0 + 1.0 + math.log10(120), 3.0, True)         # compressed axis: the inverse of the width function
    assert panel.program.segments[0].duration_s == 120
    panel._grab(0, "right", b0.x0 + 2.0, 3.0, True)
    assert panel.program.segments[0].duration_s == 10 and panel.program.problems(-30, 150) == []
    panel._grab(0, "right", b0.x0 + 0.5, 3.0, True)
    assert panel.program.segments[0].duration_s == tm.MIN_STEP_S
    panel.scale_combo.setCurrentIndex(panel.scale_combo.findData("true"))
    b0 = panel.item.blocks[0]
    panel._grab(0, "right", b0.x0 + 45.0, 3.0, True)
    assert panel.program.segments[0].duration_s == 45
    panel._grab(0, "right", b0.x0 + 1.0, 3.0, True)
    assert panel.program.segments[0].duration_s == tm.MIN_STEP_S              # never below the shortest step
    panel.scale_combo.setCurrentIndex(panel.scale_combo.findData("equal"))
    assert all(b.w == 1.0 for b in panel.item.blocks)
    panel._grab(1, "select", 0, 0, True)
    assert panel._selected == 1 and [r.row() for r in panel.table.selectionModel().selectedRows()] == [1]
    got = []
    panel.vb.sigGrab.connect(lambda *a: got.append(a))
    panel.vb.sigGrab.emit(0, "top", 1.0, 3.0, False)
    assert got and got[0][1] == "top"


def test_double_click_adds_a_step_and_the_scale_modes_render(app, panel):
    n = len(panel.program.segments)
    panel._add_at(99.0)
    assert len(panel.program.segments) == n + 1
    for key in ("compressed", "equal", "true"):
        panel.scale_combo.setCurrentIndex(panel.scale_combo.findData(key))
        assert len(panel.item.blocks) == n + 1 and panel.axis.marks[-1][0] == pytest.approx(panel.item.total_w)
    assert panel.to_config()["scale"] == "true"
    panel.grab()                                                              # paints without an exception


# ------------------------------------------------------------------------------------------ programs library
def test_examples_saved_programs_and_file_import_export(app, panel, monkeypatch, tmp_path):
    for name, text in tm.EXAMPLES.items():
        prog = parse_text(text)
        assert prog.problems(-40, 180) == [] and parse_text(tm.format_text(prog)).to_dict() == prog.to_dict(), name
    panel.load_text(tm.EXAMPLES["Requirement example"])
    assert [s.c for s in panel.program.segments] == [85, -20, 25]
    monkeypatch.setattr(QtWidgets.QInputDialog, "getText", staticmethod(lambda *a, **k: ("Mine", True)))
    panel._save_as()
    assert "Mine" in panel.ctx.settings.data["temperature_programs"] and "voltage_programs" not in panel.ctx.settings.data
    panel.load_text("30C 5min")
    menu = QtWidgets.QMenu()
    panel._fill_programs_menu(menu)
    assert [a.text() for a in menu.actions() if a.menu()][:2] == ["Examples", "My programs"]
    my = next(a for a in menu.actions() if a.text() == "My programs").menu()
    next(a for a in my.actions() if a.text() == "Mine").trigger()
    assert [s.c for s in panel.program.segments] == [85, -20, 25]
    out = tmp_path / "p.json"
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: (str(out), "")))
    panel._export()
    assert json.loads(out.read_text(encoding="utf-8"))["segments"][0]["c"] == 85
    panel.load_text("40C 30s")
    monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileName", staticmethod(lambda *a, **k: (str(out), "")))
    panel._import()
    assert [s.c for s in panel.program.segments] == [85, -20, 25]
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"segments": [{"c": 400, "duration_s": 60}]}), encoding="utf-8")
    shown = []
    monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileName", staticmethod(lambda *a, **k: (str(bad), "")))
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning", staticmethod(lambda *a, **k: shown.append(a[2])))
    panel._import()
    assert shown and "outside" in shown[0] and [s.c for s in panel.program.segments] == [85, -20, 25]
    d = next(a for a in menu.actions() if a.text() == "Delete saved").menu()
    next(a for a in d.actions() if a.text() == "Mine").trigger()
    assert "Mine" not in panel._saved()


def test_config_round_trip_keeps_program_options_scale_and_chamber(app, panel):
    panel.set_program(parse_text("20C 5min, ramp to 60C 30min, settle 1C, settle timeout 2h, repeat 3, then return"))
    panel.scale_combo.setCurrentIndex(panel.scale_combo.findData("equal"))
    panel.mark.setChecked(False)
    cfg = json.loads(json.dumps(panel.to_config()))
    q = create_panel(panel.ctx, "chamber", config=cfg)
    assert q.program.to_dict() == panel.program.to_dict() and q.scale_mode == "equal" and not q.mark.isChecked()
    assert q.source_id == panel.source_id and q.table.rowCount() == 2 and q.wait_temp.isChecked() and q.max_wait.text() == "2 h"
    q.cleanup()


# ------------------------------------------------------------------------------------------ the clean view
def test_the_card_shows_only_the_chart_a_run_button_and_a_config_button(app, panel):
    vis = [w for w in panel.findChildren(QtWidgets.QWidget)
           if w.isVisible() and not panel.config_dialog.isAncestorOf(w) and w is not panel.config_dialog]
    buttons = [w for w in vis if isinstance(w, QtWidgets.QPushButton)]
    assert sorted(b.text() for b in buttons) == sorted([panel.b_run.text(), panel.b_cfg.text()])
    assert panel.plot.isVisible() and panel.actual_lbl.isVisible() and not panel.note_lbl.isVisible()
    for w in (panel.table, panel.text, panel.scale_combo, panel.repeat, panel.end, panel.start_at, panel.mark, panel.wait_temp,
              panel.tol, panel.max_wait, panel.b_add, panel.programs_btn, panel.status):
        assert not w.isVisible() and panel.config_dialog.isAncestorOf(w), w
    assert "step" in panel.run_lbl.text()
    assert "85C" in panel.text.toolTip() and "ramp to" in panel.text.toolTip() and "settle" in panel.text.toolTip()
    panel.resize(300, 200)                                                    # a small card never needs a scroll bar
    pump(app, 0.2)
    assert panel.plot.height() >= 60 and panel.b_run.isVisible() and panel.b_cfg.isVisible() and panel.width() == 300


def test_the_modal_opens_with_all_the_editors_and_its_run_button_runs(app, panel, monkeypatch):
    seen = {}

    def fake_exec(self):
        seen["title"] = self.windowTitle()
        self.show()
        pump(app, 0.1)
        seen["visible"] = [w for w in (panel.table, panel.text, panel.scale_combo, panel.repeat, panel.end, panel.start_at,
                                       panel.mark, panel.wait_temp, panel.tol, panel.max_wait, panel.programs_btn) if w.isVisible()]
        self.hide()
        return 0
    monkeypatch.setattr(QtWidgets.QDialog, "exec", fake_exec)
    panel.b_cfg.click()
    assert seen["title"] == "Temperature program" and len(seen["visible"]) == 11
    answer(monkeypatch, "Run program only")
    panel.set_program(parse_text("30C 20s, 35C 20s"))
    panel.config_dialog.show()
    panel.dlg_run.click()
    pump(app, 0.3)
    assert not panel.config_dialog.isVisible() and panel.runner is not None and panel.runner.active
    assert not panel.table.isEnabled() and not panel.dlg_run.isEnabled() and not panel.wait_temp.isEnabled()
    panel.stop()
    assert wait_state(app, panel, ("idle",))


# ------------------------------------------------------------------------------------------ running a program
def test_a_program_only_run_sets_setpoints_and_never_starts_a_stopped_chamber(app, panel, monkeypatch):
    seen = answer(monkeypatch, "Run program only")
    bench = panel.bench
    panel.set_program(parse_text("30C 10s, ramp to 36C 12s, 40C 10s"))
    panel.run()
    assert seen["n"] == 1 and seen["buttons"] == ["Start chamber and run", "Run program only", "Cancel"]
    assert "NOT running" in seen["text"] and "only change its setpoint" in seen["text"] and "Chamber" in seen["text"]
    assert "-30 to 150 °C" in seen["text"] and "Vötsch VT 4002" in seen["text"] and "keeps the last setpoint" in seen["text"]
    assert panel.runner is not None and panel.runner.active and panel.b_run.text() == "Pause"
    assert not panel.text.isEnabled() and panel.b_stop.isVisibleTo(panel) and panel.playhead.isVisible()
    assert wait_state(app, panel, ("finished", "error"))
    tick(panel)
    assert panel.runner.state == "finished", panel.runner.error
    sets = [float(w[1:].split()[0]) for w in bench.link.writes]
    assert sets[0] == 30.0 and sets[-1] == 40.0 and 36.0 in sets and len(sets) > 3         # (the ramp's steps reach the chamber)
    assert bench.link.running is False and bench.link.setpoint == 40.0                      # never started
    labels = bench.labels()
    assert "Setpoint 30.0 °C" in labels and "Setpoint 40.0 °C" in labels and "Chamber started" not in labels
    assert panel.table.isEnabled() and panel.b_run.isEnabled() and not panel.b_stop.isVisibleTo(panel)
    assert panel.run_lbl.text() == "Finished" and panel.progress.value() == 1000 and not panel.note_lbl.isVisible()
    assert "stopped" in panel.state_lbl.text() and panel.actual_lbl.text().endswith("°C")


def test_start_chamber_and_run_starts_it_with_the_first_setpoint_in_one_frame_and_the_end_action_stops_it(app, panel, monkeypatch):
    seen = answer(monkeypatch, "Start chamber and run")
    bench = panel.bench
    panel.set_program(parse_text("30C 10s, 35C 10s, then stop"))
    panel.run()
    assert "STOPS the chamber (switches it off)" in seen["text"]
    assert bench.link.running is True
    first = bench.link.writes[0][1:].split()
    assert first[0] == "0030.0" and first[-1][1] == "1"                                       # setpoint and start bit together
    assert wait_state(app, panel, ("finished", "error"))
    tick(panel)
    assert panel.runner.state == "finished", panel.runner.error
    assert bench.link.running is False and bench.link.setpoint == 35.0
    labels = bench.labels()
    assert labels.index("Chamber started") < labels.index("Setpoint 30.0 °C") and "Chamber stopped" in labels
    assert labels.count("Chamber started") == 1 and panel.run_lbl.text().startswith("Finished · stop the chamber")


def test_a_running_chamber_gets_a_plain_question_and_cancel_sends_nothing(app, panel, monkeypatch):
    bench = panel.bench
    bench.start_chamber()
    n = len(bench.link.writes)
    seen = answer(monkeypatch, "Cancel")
    panel.set_program(parse_text("30C 10s, then return"))
    panel.run()
    assert seen["buttons"] == ["Run program", "Cancel"] and "NOT running" not in seen["text"]
    assert "returns to 30 °C" in seen["text"] and "Chamber" in seen["text"]
    assert panel.runner is None and len(bench.link.writes) == n
    seen2 = answer(monkeypatch, None)                                                         # closing the question is a cancel too
    panel.run()
    assert seen2["n"] == 1 and panel.runner is None and len(bench.link.writes) == n
    answer(monkeypatch, "Run program")
    panel.run()
    assert wait_state(app, panel, ("finished", "error"))
    assert panel.runner.state == "finished" and bench.link.running is True                    # still running: only the setpoint moved
    assert bench.labels().count("Chamber started") == 1                                       # (the one from start_chamber above)


def test_invalid_programs_and_a_disconnected_chamber_are_refused_before_any_question(app, panel, monkeypatch):
    seen = answer(monkeypatch, "Run program only")
    warned, informed = [], []
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning", staticmethod(lambda *a, **k: warned.append(a[2])))
    monkeypatch.setattr(QtWidgets.QMessageBox, "information", staticmethod(lambda *a, **k: informed.append(a[2])))
    panel.program.segments[0].c = 999.0
    panel.run()
    assert warned and "outside" in warned[0] and "Vötsch VT 4002" in warned[0] and seen["n"] == 0 and panel.runner is None
    panel.set_program(parse_text("30C 10s"))
    panel.bench.ctx.manager.workers[panel.source_id].request_stop()
    end = time.time() + 6
    while time.time() < end and panel.bench.ctx.manager.snapshot()[panel.source_id].state.value == "running":
        time.sleep(0.05)
    panel.run()
    assert informed and "Connect" in informed[0] and seen["n"] == 0 and panel.runner is None


def test_the_actual_temperature_is_drawn_over_the_program_with_markers_for_setpoint_changes(app, panel, monkeypatch):
    bench = panel.bench
    bench.start_chamber()
    answer(monkeypatch, "Run program")
    panel.time_scale = 40.0
    panel.set_program(parse_text("30C 60s, 40C 60s"))
    panel.run()
    end = time.time() + 6
    while time.time() < end and len(panel._trace_x) < 3:
        panel.refresh()
        app.processEvents()
        time.sleep(0.03)
    assert len(panel._trace_x) >= 3 and all(panel._trace_x[i] <= panel._trace_x[i + 1] for i in range(len(panel._trace_x) - 1))
    xs, ys = panel.live_line.getData()
    assert list(xs) == panel._trace_x and all(math.isfinite(y) for y in ys)
    assert panel.item.blocks[0].x0 <= min(xs) and max(xs) <= panel.item.total_w + 1e-9      # drawn on the program's own axis
    assert panel.sp_marks.getData()[0] is not None and len(panel.sp_marks.getData()[0]) >= 1
    assert wait_state(app, panel, ("finished", "error"), 15)
    tick(panel)
    assert panel.runner.state == "finished" and panel._trace_x                              # stays after the run
    panel._after_edit()                                                                     # an edit clears it (it would no longer fit)
    assert panel._trace_x == [] and panel.live_line.getData()[0] is None


def test_the_hold_time_waits_for_the_temperature_and_the_card_says_so(app, panel, monkeypatch):
    bench = panel.bench
    bench.start_chamber()
    answer(monkeypatch, "Run program")
    panel.time_scale = 60.0
    panel.set_program(parse_text("60C 120s, settle 1C"))
    panel.run()
    seen_settling = []
    end = time.time() + 20
    while time.time() < end and panel.runner.active:
        panel.refresh()
        app.processEvents()
        if panel.note_lbl.isVisible() and panel.note_lbl.text().startswith("settling…"):
            seen_settling.append(panel.note_lbl.text())
        time.sleep(0.03)
    tick(panel)
    assert panel.runner.state == "finished", panel.runner.error
    assert seen_settling and "60 °C ±1" in seen_settling[0] and "waited" in seen_settling[0] and "now " in seen_settling[0]
    assert abs(bench.ctx.manager.instrument_state(bench.sid)["actual"] - 60.0) <= 1.5       # it really got there before the hold
    assert not panel.note_lbl.isVisible()


def test_a_temperature_that_is_never_reached_ends_the_run_with_a_message(app, panel, monkeypatch):
    answer(monkeypatch, "Run program only")                                                  # the chamber stays stopped: 60 °C is unreachable
    panel.time_scale = 100.0
    panel.set_program(parse_text("60C 20s, settle 0.5C, settle timeout 1min"))
    panel.run()
    assert wait_state(app, panel, ("error",), 20)
    tick(panel)
    assert panel.run_lbl.text() == "✗ Stopped" and panel.note_lbl.isVisible()
    assert "did not come within 0.5 °C of 60 °C in 1 min" in panel.note_lbl.text() and "Step 1" in panel.note_lbl.text()
    assert theme_err(panel.note_lbl) and panel.table.isEnabled() and panel.b_run.isEnabled()
    panel.set_program(parse_text("30C 10s"))                                                 # the message goes away with the next edit
    panel.run()
    assert panel.runner.active and not panel.note_lbl.isVisible()
    assert wait_state(app, panel, ("finished",))


def theme_err(label):
    return "#f0506e" in label.styleSheet()


def test_a_refused_setpoint_stops_the_run_and_is_shown(app, panel, monkeypatch):
    answer(monkeypatch, "Run program only")

    def refuse(sid, c, mark=True):
        raise VoltageControlError("60 °C is outside the range of Chamber (-30 to 50 °C).")
    monkeypatch.setattr(panel.ctx.manager, "set_chamber_setpoint", refuse)
    panel.set_program(parse_text("60C 10s"))
    panel.run()
    assert wait_state(app, panel, ("error",))
    tick(panel)
    assert "outside the range of Chamber" in panel.note_lbl.text() and panel.run_lbl.text() == "✗ Stopped" and panel.table.isEnabled()
    assert panel.bench.link.writes == []                                                     # nothing reached the chamber


def test_losing_the_chamber_mid_run_is_shown(app, panel, monkeypatch):
    answer(monkeypatch, "Run program only")
    panel.time_scale = 10.0
    panel.set_program(parse_text("30C 5s, 35C 5s"))
    panel.run()
    end = time.time() + 5
    while time.time() < end and not panel.bench.link.writes:
        time.sleep(0.02)
    panel.ctx.manager.workers[panel.source_id].request_stop()
    assert wait_state(app, panel, ("error",))
    tick(panel)
    assert "not connected" in panel.note_lbl.text() and panel.table.isEnabled()


def test_pause_resume_and_stop_leave_the_chamber_as_it_is(app, panel, monkeypatch):
    bench = panel.bench
    bench.start_chamber()
    answer(monkeypatch, "Run program")
    panel.time_scale = 20.0
    panel.set_program(parse_text("30C 60s, 35C 60s, 40C 60s, then stop"))
    panel.start_at.setCurrentIndex(1)
    panel.run()
    end = time.time() + 5
    while time.time() < end and bench.link.setpoint == 25.0:
        time.sleep(0.02)
    assert bench.link.setpoint == 35.0                                                       # step 1 was skipped
    panel.b_run.click()                                                                      # the one button pauses ...
    tick(panel)
    assert panel.runner.state == "paused" and panel.b_run.text() == "Resume" and panel.run_lbl.text().startswith("Paused")
    n = len(bench.link.writes)
    time.sleep(0.6)
    assert len(bench.link.writes) == n
    panel.b_run.click()                                                                      # ... and resumes
    assert panel.runner.state == "running" and panel.b_run.text() == "Pause"
    panel.b_stop.click()
    assert wait_state(app, panel, ("idle",))
    tick(panel)
    assert panel.run_lbl.text() == "Stopped" and panel.table.isEnabled() and panel.b_run.isEnabled()
    time.sleep(0.3)
    assert bench.link.running is True and bench.link.setpoint in (35.0, 40.0)               # stopping the program stops nothing else
    assert "Chamber stopped" not in bench.labels() and bench.labels().count("Chamber started") == 1


def test_progress_line_shows_step_cycle_and_time_left(app, panel, monkeypatch):
    bench = panel.bench
    bench.start_chamber()
    answer(monkeypatch, "Run program")
    panel.time_scale = 5.0
    panel.set_program(parse_text("30C 60s, 35C 60s, repeat 3"))
    panel.run()
    pump(app, 0.6, [panel])
    txt = panel.run_lbl.text()
    assert txt.startswith("step 1/2 · cycle 1/3 · 30 °C") and txt.endswith("left") and 0 < panel.progress.value() < 1000
    assert "/" in panel.progress.toolTip()
    panel.stop()
    assert wait_state(app, panel, ("idle",))


def test_the_chamber_picker_in_the_card_menu_lists_only_chambers_and_locks_during_a_run(app, tmp_path, monkeypatch):
    b = Bench(tmp_path, ppk=1)
    spec2 = SourceSpec.new(KIND_CHAMBER, "Second", simulated=True, poll_s=0.05, min_c=-10, max_c=90)
    spec2.sim = {"time_scale": 300.0}
    sid2 = b.ctx.manager.add(spec2).id
    b.ctx.sources_changed.emit()
    p = create_panel(b.ctx, "chamber")
    p.show()
    pump(app, 0.2)
    assert [p.combo.itemText(i) for i in range(p.combo.count())] == ["Chamber", "Second"]
    menu = QtWidgets.QMenu()
    p.fill_card_menu(menu)
    sub = next(a for a in menu.actions() if a.text() == "Device").menu()
    assert [a.text() for a in sub.actions()] == ["Chamber", "Second"] and [a.isChecked() for a in sub.actions()] == [True, False]
    sub.actions()[1].trigger()
    assert p.source_id == sid2 and (p._lo, p._hi) == (-10, 90) and p.name_lbl.text() == "Second"
    assert "-10 to 90" in p.mode_lbl.text()
    p.set_program(parse_text("95C 10s"))
    assert "outside" in p.status.text() and "-10 to 90" in p.status.text()
    p.set_program(parse_text("30C 20s"))
    b.ctx.manager.connect(sid2)
    end = time.time() + 8
    while time.time() < end and "actual" not in b.ctx.manager.instrument_state(sid2):
        time.sleep(0.03)
    answer(monkeypatch, "Run program only")
    p.time_scale = 5.0
    p.run()
    assert p.runner is not None and p.runner.active
    menu2 = QtWidgets.QMenu()
    p.fill_card_menu(menu2)
    sub2 = next(a for a in menu2.actions() if a.text() == "Device").menu()
    assert [a.isEnabled() for a in sub2.actions()] == [False, True]                           # the run belongs to its chamber
    p.combo.setCurrentIndex(0)
    assert p.source_id == sid2
    p.stop()
    assert wait_state(app, p, ("idle",))
    p.cleanup()
    b.ctx.shutdown()


def test_focusing_a_chamber_in_the_sidebar_selects_it_unless_pinned(app, tmp_path):
    b = Bench(tmp_path)
    spec2 = SourceSpec.new(KIND_CHAMBER, "Second", simulated=True)
    sid2 = b.ctx.manager.add(spec2).id
    b.ctx.sources_changed.emit()
    p = create_panel(b.ctx, "chamber")
    q = create_panel(b.ctx, "chamber", config={"source": b.sid, "pinned": True})
    b.ctx.focus_source = sid2
    b.ctx.focus_source_changed.emit(sid2)
    assert p.source_id == sid2 and q.source_id == b.sid
    p.cleanup()
    q.cleanup()
    b.ctx.shutdown()


def test_closing_the_card_stops_its_program_but_leaves_the_chamber(app, bench, monkeypatch):
    bench.start_chamber()
    p = create_panel(bench.ctx, "chamber")
    p.show()
    answer(monkeypatch, "Run program")
    p.set_program(parse_text("30C 60s, 35C 60s, then stop"))
    p.run()
    time.sleep(0.3)
    r = p.runner
    p.cleanup()
    end = time.time() + 3
    while time.time() < end and r.active:
        time.sleep(0.02)
    assert not r.active and bench.link.running is True and "Chamber stopped" not in bench.labels()


def test_the_cards_chamber_readout_follows_the_chamber(app, panel):
    bench = panel.bench
    pump(app, 0.4, [panel])
    assert panel.name_lbl.text() == "Chamber" and panel.actual_lbl.text().endswith("°C") and "—" not in panel.actual_lbl.text()
    assert "→ 25.0 °C" in panel.state_lbl.text() and panel.state_lbl.text().endswith("stopped")
    bench.start_chamber()
    pump(app, 0.4, [panel])
    assert panel.state_lbl.text().endswith("running")
    bench.link.inject_error(3, "high pressure (pre-)compressor")
    pump(app, 0.6, [panel])
    assert panel.state_lbl.text().startswith("ALARM") and "high pressure" in panel.state_lbl.text()


def test_program_dataclass_round_trip_through_the_panel_keeps_every_option(app, panel):
    prog = Program([Segment(30, 60, False, "a"), Segment(-5, 120, True, "b")], 0, "stop", 0.7, 900.0)
    panel.set_program(prog)
    assert Program.from_dict(panel.to_config()["program"]).to_dict() == prog.to_dict()
    assert panel.table.item(1, 4).text() == "b" and panel.repeat.value() == 0 and panel.end.currentData() == "stop"
