"""Sweep card on a voltage (graphical voltage program) and the kind-specific Device Control card. Simulator only - the real
PPK2 is never asked to drive a voltage by these tests."""
import json
import math
import time

import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtCore, QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.core.events import KIND_EXTERNAL  # noqa: E402
from app.devices.specs import KIND_UART  # noqa: E402
from app.devices.sweep import parse_text  # noqa: E402
from app.ui.panels import sweep as vm  # noqa: E402
from app.ui.workspace import PANEL_TYPES, PRESETS, WorkspaceTab, create_panel  # noqa: E402

Qt = QtCore.Qt


@pytest.fixture(scope="module")
def app():
    return get_app()


def source_ctx(tmp_path, mode="source", connect=True):
    ctx = make_ctx(tmp_path, n_ppk=1, n_uart=1, connect=False)
    sid = next(iter(ctx.live.stream_ids()))
    spec = ctx.manager.specs[sid]
    p = spec.ppk2()
    p.mode = mode
    spec.params = p.to_dict()
    ctx.manager.update_spec(spec)
    if connect:
        ctx.manager.connect(sid)
        end = time.time() + 8
        while time.time() < end and ctx.manager.snapshot()[sid].state.value != "running":
            time.sleep(0.05)
    return ctx, sid


@pytest.fixture
def panel(app, tmp_path):
    ctx, sid = source_ctx(tmp_path)
    p = create_panel(ctx, "sweep")
    p.resize(560, 900)
    p.show()
    pump(app, 0.3)
    yield p
    p.cleanup()
    p.deleteLater()
    ctx.shutdown()


def wait_state(app, p, states, seconds=15):
    end = time.time() + seconds
    while time.time() < end:
        p.refresh()
        app.processEvents()
        if p.runner is not None and p.runner.state in states:
            return True
        time.sleep(0.03)
    return False


def tick(p, n=4):
    for _ in range(n):
        p.refresh()


# ------------------------------------------------------------------------------------------ registration
def test_the_card_and_a_ready_made_tab_exist(app, tmp_path):
    assert PANEL_TYPES["sweep"][0] == "Sweep" and "sweep" in PRESETS and "voltage" not in PANEL_TYPES
    ctx = make_ctx(tmp_path, n_ppk=1, n_uart=0, connect=False)
    tab = WorkspaceTab(ctx, "v")
    tab.apply_preset("sweep")
    assert sorted(p.panel_type for p in tab.panels()) == ["devicectl", "power_chart", "stats", "sweep"]
    tab.clear()
    ctx.shutdown()


# ------------------------------------------------------------------------------------------ text <-> table <-> graph
def test_the_example_program_in_text_fills_the_table_and_the_graph(app, panel):
    panel.text.setText("2V 200min, 3V 10min, 1V 10s")
    panel._text_committed()
    segs = panel.program.segments
    assert [(s.mv, s.duration_s) for s in segs] == [(2000, 12000.0), (3000, 600.0), (1000, 10.0)]
    assert panel.table.rowCount() == 3
    assert [panel.table.item(i, 2).text() for i in range(3)] == ["3 h 20 min", "10 min", "10 s"]
    assert [round(panel.table.cellWidget(i, 1).value(), 2) for i in range(3)] == [2.0, 3.0, 1.0]
    assert "3 steps" in panel.status.text() and "3 h 30 min 10 s" in panel.status.text()
    blocks = panel.item.blocks
    assert len(blocks) == 3 and blocks[0].w > blocks[1].w > blocks[2].w and blocks[2].w >= 0.6
    assert blocks[0].w / blocks[2].w < 4                                     # compressed: 3 h 20 min is not 1200x wider than 10 s
    assert [lab for _, lab in panel.axis.marks] == ["0", "3 h 20 min", "3 h 30 min", "3 h 30 min 10 s"]
    assert panel.start_at.count() == 3


def test_a_bad_text_is_explained_and_the_program_is_kept(app, panel):
    before = panel.program.to_dict()
    panel.text.setText("3V banana")
    panel._text_live("3V banana")
    assert panel.status.text().startswith("✗")
    panel._text_committed()
    assert panel.program.to_dict() == before and panel.status.text().startswith("✗")
    panel.text.setText("9V 10s")                                            # parses, but is out of range
    panel._text_committed()
    assert panel.status.text().startswith("✗") and "outside" in panel.status.text() and not panel.b_run.isEnabled()
    panel.text.setText("3V 10s")
    panel._text_committed()
    assert panel.status.text().startswith("✔") and panel.b_run.isEnabled()


def test_keywords_in_the_text_drive_repeat_and_end_action(app, panel):
    panel.text.setText("3.3V 10s, 1.8V 5s, repeat 4, then off")
    panel._text_committed()
    assert panel.program.repeat == 4 and panel.program.end_action == "off"
    assert panel.repeat.value() == 4 and panel.end.currentData() == "off" and "4× = 1 min" in panel.status.text()
    panel.repeat.setValue(0)
    assert panel.program.repeat == 0 and "forever" in panel.text.text() and "until stopped" in panel.status.text()
    panel.end.setCurrentIndex(panel.end.findData("initial"))
    assert panel.program.end_action == "initial" and "return" in panel.text.text()


def test_table_edits_update_text_and_graph(app, panel):
    panel.set_program(parse_text("3V 10s, 2V 20s"))
    panel.table.item(0, 2).setText("1h30m")
    assert panel.program.segments[0].duration_s == 5400 and "1 h 30 min" in panel.text.text()
    panel.table.item(1, 2).setText("nonsense")                                 # rejected, the cell reverts
    assert panel.program.segments[1].duration_s == 20 and panel.table.item(1, 2).text() == "20 s"
    assert panel.status.text().startswith("✗")
    panel.table.cellWidget(1, 1).setValue(1.85)
    assert panel.program.segments[1].mv == 1850 and "1.85 V" in panel.text.text()
    panel.table.cellWidget(1, 3).findChild(QtWidgets.QCheckBox).setChecked(True)
    assert panel.program.segments[1].ramp and "ramp 1.85 V" in panel.text.text() and panel.item.blocks[1].ramp
    panel.table.item(0, 4).setText("warm-up")
    assert panel.program.segments[0].label == "warm-up"


def test_step_buttons_add_duplicate_delete_and_move(app, panel):
    panel.set_program(parse_text("3V 10s, 2V 20s, 1V 30s"))
    panel._select(1)
    panel.b_dup.click()
    assert [s.mv for s in panel.program.segments] == [3000, 2000, 2000, 1000] and panel._selected == 2
    panel.b_up.click()
    assert panel._selected == 1
    panel.b_del.click()
    assert [s.mv for s in panel.program.segments] == [3000, 2000, 1000]
    panel._select(2)
    panel.b_up.click()
    assert [s.mv for s in panel.program.segments] == [3000, 1000, 2000]
    panel.b_down.click()
    assert [s.mv for s in panel.program.segments] == [3000, 2000, 1000]
    panel.b_add.click()
    assert len(panel.program.segments) == 4 and panel.program.segments[-1].mv == 1000 and panel.table.rowCount() == 4
    panel._select(-1)
    panel.b_del.click()                                                       # nothing selected: nothing happens
    assert len(panel.program.segments) == 4


def test_graph_gestures_edit_voltage_and_duration_and_select(app, panel):
    panel.set_program(parse_text("3V 10s, 2V 10min"))
    b0, b1 = panel.item.blocks
    # hit testing: top edge, right edge, body, outside
    px_x = panel.vb.width() / (panel.vb.viewRange()[0][1] - panel.vb.viewRange()[0][0])
    assert panel._hit(b0.x0 + b0.w / 2, 3.0, 0, 0) == (0, "top")
    assert panel._hit(b0.x0 + b0.w / 2, 1.5, 0, 0) == (0, "body")
    assert panel._hit(b0.x0 + b0.w - 2 / px_x, 1.5, 0, 0) == (0, "right")
    assert panel._hit(b1.x0 + b1.w / 2, 5.2, 0, 0) == (-1, "")
    # dragging the top edge sets the voltage, snapped to 50 mV
    panel._grab(0, "top", b0.x0 + 0.2, 3.62, True)
    assert panel.program.segments[0].mv == 3600 and panel._selected == 0
    panel._grab(1, "top", b1.x0 + 0.2, 0.1, True)
    assert panel.program.segments[1].mv == 800                                # clamped to the PPK2 range
    # dragging the right edge sets the duration (compressed axis: inverse of the width function), snapped to a round value
    panel._grab(0, "right", b0.x0 + 1.0 + math.log10(120), 3.0, True)
    assert panel.program.segments[0].duration_s == 120
    panel.scale_combo.setCurrentIndex(panel.scale_combo.findData("true"))
    b0 = panel.item.blocks[0]
    panel._grab(0, "right", b0.x0 + 45.0, 3.0, True)
    assert panel.program.segments[0].duration_s == 45
    panel.scale_combo.setCurrentIndex(panel.scale_combo.findData("equal"))
    assert all(b.w == 1.0 for b in panel.item.blocks)
    # selecting by clicking a block mirrors into the table
    panel._grab(1, "select", 0, 0, True)
    assert panel._selected == 1 and [r.row() for r in panel.table.selectionModel().selectedRows()] == [1]
    # the viewbox reports gestures through its signals
    got = []
    panel.vb.sigGrab.connect(lambda *a: got.append(a))
    panel.vb.sigGrab.emit(0, "top", 1.0, 3.0, False)
    assert got and got[0][1] == "top"


def test_double_click_on_empty_space_adds_a_step_and_the_scale_modes_render(app, panel):
    n = len(panel.program.segments)
    panel._add_at(99.0)
    assert len(panel.program.segments) == n + 1
    for key in ("compressed", "equal", "true"):
        panel.scale_combo.setCurrentIndex(panel.scale_combo.findData(key))
        assert len(panel.item.blocks) == n + 1 and panel.axis.marks[-1][0] == pytest.approx(panel.item.total_w)
    assert panel.to_config()["scale"] == "true"


# ------------------------------------------------------------------------------------------ programs library
def test_examples_saved_programs_and_file_import_export(app, panel, monkeypatch, tmp_path):
    for name, text in vm.EXAMPLES.items():
        prog = parse_text(text)
        assert prog.problems() == [], name                                    # every shipped example is valid
    panel.load_text(vm.EXAMPLES["Requirement example"])
    assert [s.mv for s in panel.program.segments] == [2000, 3000, 1000]
    monkeypatch.setattr(QtWidgets.QInputDialog, "getText", staticmethod(lambda *a, **k: ("Mine", True)))
    panel._save_as()
    assert "Mine" in panel.ctx.settings.data["voltage_programs"]
    panel.load_text("1V 5s")
    menu = QtWidgets.QMenu()
    panel._fill_programs_menu(menu)
    assert [a.text() for a in menu.actions() if a.menu()][:2] == ["Examples", "My programs"]
    my = next(a for a in menu.actions() if a.text() == "My programs").menu()
    next(a for a in my.actions() if a.text() == "Mine").trigger()
    assert [s.mv for s in panel.program.segments] == [2000, 3000, 1000]
    out = tmp_path / "p.json"
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: (str(out), "")))
    panel._export()
    assert json.loads(out.read_text(encoding="utf-8"))["segments"][0]["value"] == 2000
    panel.load_text("4V 3s")
    monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileName", staticmethod(lambda *a, **k: (str(out), "")))
    panel._import()
    assert [s.mv for s in panel.program.segments] == [2000, 3000, 1000]
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"segments": [{"mv": 9999, "duration_s": 5}]}), encoding="utf-8")
    shown = []
    monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileName", staticmethod(lambda *a, **k: (str(bad), "")))
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning", staticmethod(lambda *a, **k: shown.append(a[2])))
    panel._import()
    assert shown and "outside" in shown[0] and [s.mv for s in panel.program.segments] == [2000, 3000, 1000]


def test_config_round_trip_keeps_program_scale_and_device(app, panel):
    panel.set_program(parse_text("2V 5min, ramp 3V 30s, repeat 3, then return"))
    panel.scale_combo.setCurrentIndex(panel.scale_combo.findData("equal"))
    panel.mark.setChecked(False)
    cfg = json.loads(json.dumps(panel.to_config()))
    q = create_panel(panel.ctx, "sweep", config=cfg)
    assert q.program.to_dict() == panel.program.to_dict() and q.scale_mode == "equal" and not q.mark.isChecked()
    assert q.source_id == panel.source_id and q.table.rowCount() == 2
    q.cleanup()


# ------------------------------------------------------------------------------------------ running a program
def test_running_a_program_drives_the_simulated_ppk2_marks_steps_and_ends_cleanly(app, panel, monkeypatch):
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", staticmethod(lambda *a, **k: QtWidgets.QMessageBox.StandardButton.Yes))
    panel.time_scale = 4.0
    panel.set_program(parse_text("3V 4s, 2V 4s, 1V 4s, then off"))
    panel.run()
    assert panel.runner is not None and panel.runner.active
    assert not panel.table.isEnabled() and not panel.text.isEnabled() and not panel.dlg_run.isEnabled()   # locked while running
    assert panel.b_run.text() == "Pause" and panel.b_stop.isVisibleTo(panel) and panel.playhead.isVisible()
    assert wait_state(app, panel, ("finished", "error"))
    tick(panel, 6)
    assert panel.runner.state == "finished", panel.runner.error
    sid = panel.source_id
    tr = panel.ctx.manager.workers[sid].transport
    assert [mv for _, mv in tr.voltage_history] == [3000.0, 2000.0, 1000.0] and tr.dut_on is False
    labels = [e.label for e in panel.ctx.live.events.all((KIND_EXTERNAL,))]
    assert labels.count("3.00 V") == 1 and "2.00 V" in labels and "1.00 V" in labels and "DUT off" in labels
    assert panel.table.isEnabled() and panel.text.isEnabled() and panel.b_run.isEnabled() and not panel.b_stop.isVisibleTo(panel)
    assert panel.b_run.text().endswith("Run")
    assert panel.run_lbl.text().startswith("Finished") and panel.progress.value() == 1000
    assert panel.output_lbl.text() == "1.00 V"


def test_pause_resume_stop_and_start_at_a_step(app, panel, monkeypatch):
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", staticmethod(lambda *a, **k: QtWidgets.QMessageBox.StandardButton.Yes))
    panel.time_scale = 20.0
    panel.set_program(parse_text("3V 60s, 2V 60s, 1V 60s"))
    panel.start_at.setCurrentIndex(1)
    panel.run()
    end = time.time() + 5
    tr = panel.ctx.manager.workers[panel.source_id].transport
    while time.time() < end and not tr.voltage_history:
        time.sleep(0.02)
    assert tr.voltage_history[0][1] == 2000.0                                  # step 1 (3 V) was skipped
    panel.b_run.click()                                                        # the one button pauses ...
    tick(panel, 6)
    assert panel.runner.state == "paused" and panel.b_run.text() == "Resume" and panel.run_lbl.text().startswith("Paused")
    n = len(tr.voltage_history)
    time.sleep(0.5)
    assert len(tr.voltage_history) == n
    panel.b_run.click()                                                        # ... and resumes
    assert panel.runner.state == "running" and panel.b_run.text() == "Pause"
    panel.b_stop.click()
    assert wait_state(app, panel, ("idle",))
    tick(panel, 6)
    assert panel.run_lbl.text() == "Stopped" and panel.table.isEnabled() and panel.b_run.isEnabled()


def test_run_is_refused_in_ampere_mode_when_not_connected_and_when_declined(app, tmp_path, monkeypatch):
    ctx, sid = source_ctx(tmp_path, mode="ampere")
    p = create_panel(ctx, "sweep")
    p.show()
    pump(app, 0.2)
    msgs = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "information", staticmethod(lambda *a, **k: msgs.append(a[2])))
    p.run()
    assert p.runner is None and msgs and "Ampere Meter" in msgs[0]
    assert p.mode_btn.isVisibleTo(p.config_dialog) and "Ampere Meter mode" in p.mode_lbl.text()
    # switching to source mode restarts the device in that mode after confirmation
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", staticmethod(lambda *a, **k: QtWidgets.QMessageBox.StandardButton.Yes))
    p._switch_to_source()
    end = time.time() + 15
    while time.time() < end and ctx.manager.specs[sid].ppk2().mode != "source":
        pump(app, 0.1)
    assert ctx.manager.specs[sid].ppk2().mode == "source"
    pump(app, 1.0)
    p._update_mode_row()
    assert not p.mode_btn.isVisibleTo(p.config_dialog) and "Source Voltage mode" in p.mode_lbl.text()
    # declining the safety question starts nothing
    ctx.manager.workers[sid].request_stop()
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", staticmethod(lambda *a, **k: QtWidgets.QMessageBox.StandardButton.No))
    end = time.time() + 8
    while time.time() < end and ctx.manager.snapshot()[sid].state.value == "running":
        time.sleep(0.05)
    msgs.clear()
    p.run()                                                                   # stopped device
    assert p.runner is None and msgs and "Connect" in msgs[0]
    ctx.manager.connect(sid)
    end = time.time() + 10
    while time.time() < end and ctx.manager.snapshot()[sid].state.value != "running":
        time.sleep(0.05)
    p.run()
    assert p.runner is None                                                   # declined: nothing was sent
    tr = getattr(ctx.manager.workers[sid], "transport", None)
    assert tr is None or not tr.voltage_history
    p.cleanup()
    ctx.shutdown()


def test_a_failure_during_a_run_is_shown_and_ends_the_run(app, panel, monkeypatch):
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", staticmethod(lambda *a, **k: QtWidgets.QMessageBox.StandardButton.Yes))
    panel.time_scale = 10.0
    panel.set_program(parse_text("3V 5s, 2V 5s"))
    panel.run()
    end = time.time() + 5
    tr = panel.ctx.manager.workers[panel.source_id].transport
    while time.time() < end and not tr.voltage_history:
        time.sleep(0.02)
    panel.ctx.manager.workers[panel.source_id].request_stop()                # the device goes away mid-run
    assert wait_state(app, panel, ("error",))
    tick(panel, 6)
    assert "Stopped:" in panel.run_lbl.text() and panel.table.isEnabled()


def test_closing_the_card_stops_its_program_but_leaves_the_supply(app, tmp_path, monkeypatch):
    ctx, sid = source_ctx(tmp_path)
    p = create_panel(ctx, "sweep")
    p.show()
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", staticmethod(lambda *a, **k: QtWidgets.QMessageBox.StandardButton.Yes))
    p.set_program(parse_text("3V 30s, 2V 30s"))
    p.run()
    time.sleep(0.3)
    r = p.runner
    p.cleanup()
    end = time.time() + 3
    while time.time() < end and r.active:
        time.sleep(0.02)
    assert not r.active
    ctx.shutdown()


# ------------------------------------------------------------------------------------------ Device Control per kind
def test_device_control_shows_the_settings_of_the_selected_kind(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=1, n_uart=1, connect=False)
    p = create_panel(ctx, "devicectl")
    p.resize(380, 760)
    p.show()
    pump(app, 0.2)
    ppk_id = next(iter(ctx.live.stream_ids()))
    uart_id = next(s.id for s in ctx.manager.specs.values() if s.kind == KIND_UART)
    p.combo.setCurrentIndex(p.combo.findData(ppk_id))
    assert p.stack.currentIndex() == 0 and p.mode.isVisible() and p.volt.isVisible() and not p.u_baud.isVisible()
    assert "Sweep" in p.mode.toolTip()                       # (the explanation lives in the Mode tooltip)
    p.combo.setCurrentIndex(p.combo.findData(uart_id))
    pump(app, 0.1)
    assert p.stack.currentIndex() == 1 and p.u_baud.isVisible() and p.u_eol.isVisible() and not p.mode.isVisible() and not p.volt.isVisible()
    assert [p.u_parity.itemText(i) for i in range(p.u_parity.count())] == ["None", "Even", "Odd", "Mark", "Space"]
    assert p.u_baud.currentText() == "115200" and p.port_lbl.text() == "simulated"
    assert not p.u_baud.isEnabled() and p.u_eol.isEnabled()                    # a simulated UART has no serial line settings
    # editing line handling applies to this UART only (and restarts only it)
    p.u_eol.setCurrentIndex(p.u_eol.findData("crlf"))
    p.u_flush.setValue(400)
    assert p.apply_btn.isVisible() or p.apply_btn.isVisibleTo(p)
    p._apply()
    end = time.time() + 5
    while time.time() < end and ctx.manager.specs[uart_id].uart().eol != "crlf":
        pump(app, 0.1)
    u = ctx.manager.specs[uart_id].uart()
    assert u.eol == "crlf" and u.partial_flush_ms == 400
    assert ctx.manager.specs[ppk_id].ppk2().mode == "ampere"
    pump(app, 0.5)
    p.refresh()
    p._tick = 9
    p.refresh()
    assert "line rate" in p.info.toPlainText() and "queue" not in p.info.toPlainText()
    p.cleanup()
    ctx.shutdown()


def test_real_uart_page_enables_the_serial_line_settings_and_builds_params(app, tmp_path, monkeypatch):
    from app.devices.specs import SourceSpec, UartParams
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    spec = SourceSpec.new(KIND_UART, "Console")
    spec.params = UartParams(port="COM77", baudrate=921600, bytesize=7, parity="E", stopbits=2.0, rtscts=True).to_dict()
    ctx.manager.add(spec)
    p = create_panel(ctx, "devicectl")
    p.show()
    pump(app, 0.1)
    assert p.stack.currentIndex() == 1 and p.u_baud.isEnabled() and p.u_port.isEnabled()
    assert (p.u_baud.currentText(), p.u_bits.currentData(), p.u_parity.currentData(), p.u_stop.currentData(), p.u_rtscts.isChecked()) == \
        ("921600", 7, "E", 2.0, True)
    p.u_baud.setCurrentText("57600")
    p.u_parity.setCurrentIndex(p.u_parity.findData("N"))
    p.u_xon.setChecked(True)
    p._apply()
    end = time.time() + 5
    while time.time() < end and ctx.manager.specs[spec.id].uart().baudrate != 57600:
        pump(app, 0.1)
    u = ctx.manager.specs[spec.id].uart()
    assert (u.baudrate, u.parity, u.xonxoff, u.bytesize, u.port) == (57600, "N", True, 7, "COM77")
    shown = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning", staticmethod(lambda *a, **k: shown.append(a[2])))
    p.u_baud.setCurrentText("fast")
    p._apply()
    assert shown and "whole number" in shown[0] and ctx.manager.specs[spec.id].uart().baudrate == 57600
    p.cleanup()
    ctx.shutdown()
