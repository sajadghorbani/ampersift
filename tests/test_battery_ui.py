"""Battery Simulation tab: registration, the minimal runtime card, setup, an end-to-end run on a simulated PPK2, the temperature
input from a simulated chamber, the model panel's editing and the datasheet import wizard. Simulators only."""
import json
import time

import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtCore  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.battery.model import KIND_MANUAL, BatteryModel  # noqa: E402
from app.core.events import KIND_EXTERNAL  # noqa: E402
from app.devices.specs import KIND_CHAMBER, SourceSpec  # noqa: E402
from app.ui.battery_ctl import BatteryStartError, controller, format_duration  # noqa: E402
from app.ui.panels.battery import BatterySetupDialog  # noqa: E402
from app.ui.panels.battery_import_dialog import BatteryImportDialog  # noqa: E402
from app.ui.workspace import PANEL_TYPES, PRESETS, TAB_NAMES, TAB_PRESETS, WorkspaceTab, create_panel  # noqa: E402

Qt = QtCore.Qt


@pytest.fixture(scope="module")
def app():
    return get_app()


def wait(app, cond, timeout=15.0, step=0.03):
    end = time.time() + timeout
    while time.time() < end:
        app.processEvents()
        if cond():
            return True
        time.sleep(step)
    return False


def source_ctx(tmp_path, mode="source", connect=True):
    ctx = make_ctx(tmp_path, n_ppk=1, n_uart=0, connect=False)
    sid = next(iter(ctx.live.stream_ids()))
    spec = ctx.manager.specs[sid]
    p = spec.ppk2()
    p.mode = mode
    spec.params = p.to_dict()
    ctx.manager.update_spec(spec)
    if connect:
        ctx.manager.connect(sid)
        assert wait(get_app(), lambda: ctx.manager.snapshot()[sid].state.value == "running", 10)
    return ctx, sid


# ------------------------------------------------------------------------------------------ registration
def test_the_tab_and_its_panels_exist(app, tmp_path):
    assert "batterysim" in PRESETS and "batterysim" in TAB_PRESETS and TAB_NAMES["batterysim"] == "Battery Simulation"
    for key in ("battery_setup", "battery_info", "battery_runtime", "battery_chart", "battery_status", "battery_events", "battery_curves", "battery_effect",
                "battery_model"):
        assert key in PANEL_TYPES
    assert "battery_import" not in PANEL_TYPES and "battery_params" not in PANEL_TYPES     # the import is a modal now (Tools menu)
    ctx = make_ctx(tmp_path, n_ppk=1, n_uart=0, connect=False)
    tab = WorkspaceTab(ctx, "b")
    tab.apply_preset("batterysim")
    assert sorted(p.panel_type for p in tab.panels()) == sorted(
        ["battery_setup", "battery_info", "battery_runtime", "battery_chart", "battery_status", "battery_events", "battery_curves", "battery_effect"])
    tab.clear()
    ctx.shutdown()


def test_the_datasheet_import_and_the_library_are_modals_under_the_tools_menu(app, tmp_path, monkeypatch):
    from app.ui.main_window import MainWindow
    from app.ui.panels import battery_import_dialog, battery_runtime
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    win = MainWindow(ctx, restore_workspace=False)
    tools = next(a.menu() for a in win.menubar.actions() if a.text().replace("&", "") == "Tools")
    texts = [a.text() for a in tools.actions()]
    assert "Battery datasheet import…" in texts and "Battery model library…" in texts
    seen = []
    monkeypatch.setattr(battery_import_dialog, "open_import", lambda parent, c, pdf="": seen.append(("import", parent is win)))
    monkeypatch.setattr(battery_runtime, "open_library", lambda parent, c: seen.append(("library", parent is win)))
    win.a_battery_import.trigger()
    win.a_battery_library.trigger()
    assert seen == [("import", True), ("library", True)]
    win.close()


def test_format_duration():
    assert format_duration(0) == "00:00" and format_duration(754) == "12:34" and format_duration(3 * 3600 + 5 * 60 + 9) == "3:05:09"
    assert format_duration(5 * 86400 + 7200) == "5 d 02 h" and format_duration(float("nan")) == "—" and format_duration(1e12) == "> 10 years"


# ------------------------------------------------------------------------------------------ runtime card
def test_the_idle_read_outs_show_the_fresh_cell_and_start_needs_an_instrument(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    p = create_panel(ctx, "battery_runtime")
    p.show()
    pump(app, 0.2, [p])
    assert p.t_state.value.text() == "1198 mAh" and p.t_state.detail.text() == "of 1200 mAh (100%)"      # usable to the cut-off, of nominal
    assert p.t_volt.value.text() == "3.18 V" and p.t_temp.value.text() == "23.0 °C" and p.t_temp.detail.text() == "(manual)"
    assert p.t_elapsed.value.text() == "0 s" and p.t_remaining.value.text() == "—"
    setup = create_panel(ctx, "battery_setup")
    setup.show()
    assert setup.b_start.text().strip().endswith("Start Simulation") and setup.inst.currentData() in ("", None)
    with pytest.raises(BatteryStartError):
        setup.ctl.start()
    p.cleanup()
    setup.cleanup()
    ctx.shutdown()


def test_setup_dialog_applies_to_the_controller_and_is_remembered(app, tmp_path):
    ctx, sid = source_ctx(tmp_path, connect=False)
    ctl = controller(ctx)
    d = BatterySetupDialog(ctl)
    assert d.source.currentData() == sid
    d.temp_manual.setValue(-10)
    d.mode.setCurrentIndex(d.mode.findData("used"))
    d.value.setValue(200)
    d.load.setCurrentIndex(d.load.findData("power"))
    d._ok()
    assert ctl.cfg["source"] == sid and ctl.cfg["temp_manual_c"] == -10 and ctl.cfg["initial_mode"] == "used" and ctl.cfg["load_mode"] == "power"
    saved = json.loads(open(ctx.settings.path, encoding="utf-8").read())["battery_sim"]
    assert saved["temp_manual_c"] == -10 and saved["source"] == sid               # the setup survives a restart
    st = ctl.preview()
    assert st.used_mah == 0 and st.soc == pytest.approx(1 - 200 / ctl._preview.q_ref_mah(1.0, -10), abs=0.01)
    d.deleteLater()
    ctx.shutdown()


def test_problems_say_why_a_run_cannot_start(app, tmp_path):
    ctx, sid = source_ctx(tmp_path, mode="ampere", connect=False)
    ctl = controller(ctx)
    ctl.set_config(source=sid)
    text = " ".join(ctl.problems())
    assert "Ampere Meter mode" in text and "not connected" in text
    ctx.shutdown()


def test_initial_state_can_be_given_as_percent_used_capacity_or_voltage(app, tmp_path):
    ctx, sid = source_ctx(tmp_path, connect=False)
    ctl = controller(ctx)
    eng = ctl.make_engine(23.0)
    assert ctl.initial_soc(eng, 23.0)[0] == pytest.approx(1.0)
    ctl.set_config(initial_mode="soc", initial_value=40.0)
    assert ctl.initial_soc(eng, 23.0)[0] == pytest.approx(0.4)
    ctl.set_config(initial_mode="used", initial_value=600.0)
    assert ctl.initial_soc(eng, 23.0)[0] == pytest.approx(0.5, abs=0.01)
    ctl.set_config(initial_mode="voltage", initial_value=2.85)
    soc, _ = ctl.initial_soc(eng, 23.0)
    assert eng.open_voltage(1 - soc, 23.0) == pytest.approx(2.85, abs=0.01)
    ctl.set_config(initial_mode="voltage", initial_value=9.0)
    assert ctl.initial_soc(eng, 23.0)[0] == 1.0 and "full" in ctl.initial_soc(eng, 23.0)[1]
    ctx.shutdown()


# ------------------------------------------------------------------------------------------ end to end
def test_a_run_drives_the_supply_to_the_cutoff_and_ends_with_the_dut_off(app, tmp_path):
    ctx, sid = source_ctx(tmp_path)
    ctl = controller(ctx)
    ctl.set_config(source=sid, initial_mode="soc", initial_value=3.0, time_scale=100000.0, power_on_start=True, end_action="off")
    panel = create_panel(ctx, "battery_runtime")
    panel.show()
    ctl.start()
    assert ctl.running

    def done():
        panel.refresh()
        return ctl.state in ("depleted", "error")

    assert wait(app, done, 60)
    assert ctl.state == "depleted", ctl.error_text
    p = ctl.progress()
    assert p["soc"] < 0.03 and p["used_mah"] > 5 and p["estimate"] is not None
    # the voltage the instrument was asked for fell with the battery and stayed within the PPK2's range
    mvs = [mv for _t, mv in ctx.live.streams[sid].voltage_steps]
    assert len(mvs) > 5 and all(800 <= v <= 5000 for v in mvs)
    assert 2100 < mvs[0] < 2300 and mvs == sorted(mvs, reverse=True) and min(mvs) < 2100     # 3 % charge is on the knee: ~2.16 V falling to the cut-off
    labels = [e.label for e in ctx.live.events.all((KIND_EXTERNAL,))]
    assert any(label.startswith("Battery simulation:") for label in labels) and any(label.startswith("Battery empty") for label in labels)
    assert "DUT on" in labels and "DUT off" in labels
    for _ in range(4):
        panel.refresh()
    assert panel.t_remaining.value.text() == "0 s" and panel.t_remaining.detail.text() == "battery empty"
    hist = ctl.history()
    assert hist and hist[0][1] > hist[-1][1]                                 # the voltage fell over the run
    kinds = [k for _t, k, _x, _s in ctl.events]
    assert "start" in kinds and "warn" in kinds                              # started ... battery empty, in the recent events
    panel.cleanup()
    ctx.shutdown()


def test_stopping_leaves_the_supply_and_pause_freezes_the_battery(app, tmp_path):
    ctx, sid = source_ctx(tmp_path)
    ctl = controller(ctx)
    ctl.set_config(source=sid, time_scale=1000.0, power_on_start=False)
    ctl.start()
    assert wait(app, lambda: ctl.progress()["elapsed_s"] > 30, 20)
    ctl.pause_resume()
    assert ctl.state == "paused"
    time.sleep(0.4)                                                           # let the loop notice the pause
    frozen = ctl.progress()["used_mah"]
    time.sleep(0.8)
    assert ctl.progress()["used_mah"] == pytest.approx(frozen, abs=1e-9)
    ctl.pause_resume()
    assert wait(app, lambda: ctl.progress()["used_mah"] > frozen, 10)
    ctl.stop()
    assert wait(app, lambda: ctl.state == "idle", 5)
    ctx.shutdown()


def test_the_temperature_comes_from_a_chamber_channel(app, tmp_path):
    ctx, sid = source_ctx(tmp_path)
    spec = SourceSpec.new(KIND_CHAMBER, "Sim chamber", simulated=True)
    ctx.manager.add(spec)
    ctx.manager.connect(spec.id)
    assert wait(app, lambda: ctx.manager.snapshot()[spec.id].state.value == "running" and ctx.live.series[spec.id].latest() is not None, 20)
    ctl = controller(ctx)
    options = dict(ctl.temperature_sources())
    tid = next(k for k, v in options.items() if v == "Sim chamber · T")
    ctl.set_config(temp=tid, temp_manual_c=99.0)
    t, src = ctl.temperature_reading()
    assert t is not None and t != 99.0 and src == "Sim chamber"
    ctl.set_config(temp="series:gone:0")
    assert ctl.temperature_reading()[0] is None                               # a vanished sensor: no reading, never a stale one
    ctx.shutdown()


# ------------------------------------------------------------------------------------------ model panel
def test_the_model_panel_shows_provenance_and_edits_only_user_models(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    p = create_panel(ctx, "battery_model")
    p.show()
    assert p.name_lbl.text() == "HCB CP502440" and not p.editable
    kinds = {p.params.item(r, 0).text(): p.params.item(r, 3).text() for r in range(p.params.rowCount())}
    assert "Datasheet" in kinds["Nominal capacity *"] and "Estimated" in kinds["Relaxation time"]
    assert p.dc.rowCount() == 3 and p.tc.rowCount() == 3 and "page 2" in p.dc.item(0, 5).text()
    # a copy can be edited; editing marks the value manual, keeps the old source and drops the approval
    p.view_id = p.lib.save(p.model().copy("copy-1", "Copy 1")).id
    p.ctl.library_changed()
    assert p.editable
    row = next(r for r in range(p.params.rowCount()) if p.params.item(r, 0).text().startswith("Nominal capacity"))
    p.params.item(row, 1).setText("1100")
    m = p.lib.get("copy-1")
    assert m.params["capacity_mah"].value == 1100 and m.params["capacity_mah"].kind == KIND_MANUAL and "was 1200" in m.params["capacity_mah"].note
    assert not m.approved and (tmp_path / "batteries" / "copy-1.json").exists()
    p._approve()
    assert p.lib.get("copy-1").approved
    p._run_checks()
    assert p.checks.count() > 3
    p.cleanup()
    ctx.shutdown()


def test_parse_points_accepts_spreadsheet_text():
    from app.ui.panels.battery_model import parse_points
    assert parse_points("0\t3,1\n100\t2,9\n") == [(0.0, 3.1), (100.0, 2.9)]
    assert parse_points("0, 3.1\n100 2.9\nnot numbers\n") == [(0.0, 3.1), (100.0, 2.9)]
    assert parse_points("hello") == []


def test_a_new_manual_model_works_with_a_warning(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    p = create_panel(ctx, "battery_model")
    m = BatteryModel(id=p.lib.new_id("Hand made"), name="Hand made")
    for k, v in (("capacity_mah", 800), ("v_nominal", 3.6), ("cutoff_v", 3.0)):
        m.set(k, v, kind=KIND_MANUAL, source="entered by user")
    p.view_id = p.lib.save(m).id
    p.ctl.library_changed()
    p._use()
    assert p.ctl.model().name == "Hand made" and any("No discharge curves" in w for w in p.model().warnings())
    p.cleanup()
    ctx.shutdown()


# ------------------------------------------------------------------------------------------ right-hand views
def labels_of(widget):
    from PyQt6 import QtWidgets
    return " ".join(w.text() for kind in (QtWidgets.QLabel, QtWidgets.QPushButton) for w in widget.findChildren(kind))


def test_curves_and_effect_views_draw_without_error(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    curves = create_panel(ctx, "battery_curves")
    effect = create_panel(ctx, "battery_effect")
    for w in (curves, effect):
        w.show()
    assert curves.combo.count() >= 3 and "Discharge at 23 °C" in curves.combo.itemText(0)
    for k in range(curves.combo.count()):
        curves.combo.setCurrentIndex(k)
        app.processEvents()
        assert curves.plot.getPlotItem().listDataItems()
    assert "1 mA" in curves.legend.text() and "300 mA (0.25 C)" in curves.legend.text()
    for k in range(effect.combo.count()):
        effect.combo.setCurrentIndex(k)
        app.processEvents()
        assert effect.plot.getPlotItem().listDataItems()
    assert effect.to_config()["view"] == "rate"
    # the selectors are not drawn: the choices are in each card's options menu, and the title says which one is shown
    from PyQt6 import QtWidgets
    assert not curves.combo.isVisibleTo(curves) and not effect.combo.isVisibleTo(effect)
    menu = QtWidgets.QMenu()
    effect.fill_card_menu(menu)
    shown = menu.actions()[0].menu().actions()
    assert [a.text() for a in shown] == [t for _k, t in effect.VIEWS] and [a.isChecked() for a in shown] == [False, False, True]
    shown[0].trigger()
    assert effect.combo.currentData() == "cap" and effect.title == "Temperature Effect · Capacity vs. Temperature"
    curves.combo.setCurrentIndex(0)
    assert curves.title == "Battery Model Curves · Discharge at 23 °C"
    curves.set_title("My curves")
    curves.combo.setCurrentIndex(1)
    assert curves.title == "My curves"                                                     # a title the user typed stays
    for w in (curves, effect):
        w.cleanup()
    ctx.shutdown()


def test_the_setup_panel_drives_the_controller_and_shows_the_model(app, tmp_path):
    ctx, sid = source_ctx(tmp_path, connect=False)
    p = create_panel(ctx, "battery_setup")
    p.show()
    pump(app, 0.2, [p])
    assert p.name.text() == "HCB CP502440" and p.badge.text() == "Predefined" and "1200 mAh" in p.sub.text()
    assert not hasattr(p, "tabs")                                                  # the details are the Battery Info panel
    # the controls write through to the controller
    p.inst.setCurrentIndex(p.inst.findData(sid))
    assert p.ctl.cfg["source"] == sid
    p.soc_spin.setValue(35)
    assert p.ctl.cfg["initial_mode"] == "soc" and p.ctl.cfg["initial_value"] == 35.0 and p.soc.value() == 35
    p.temp.setValue(-5)
    assert p.ctl.cfg["temp_manual_c"] == -5.0
    assert p.sensor.itemData(0) == "manual" and p.sensor_state.text().endswith("Manual value")
    p.cleanup()
    ctx.shutdown()


def test_the_info_panel_shows_model_datasheet_or_parameters_chosen_from_its_menu(app, tmp_path):
    from PyQt6 import QtWidgets
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    p = create_panel(ctx, "battery_info")
    p.show()
    assert p.title == "Battery Info · Model" and not hasattr(p, "tabs")
    text = labels_of(p.page)
    assert "Nominal voltage" in text and "Min. discharge voltage" in text and "Internal resistance" in text and "300 mA (0.25 C)" in text
    assert "Simulation Dynamics" in text and "Datasheet" in text                       # the dot legend names the kinds
    menu = QtWidgets.QMenu()
    p.fill_card_menu(menu)
    shown = menu.actions()[0].menu().actions()
    assert [a.text() for a in shown] == ["Model", "Datasheet", "Parameters"] and [a.isChecked() for a in shown] == [True, False, False]
    shown[1].trigger()
    assert p.view == "datasheet" and p.title == "Battery Info · Datasheet"
    text = labels_of(p.page)
    assert "CP502440 data sheet.pdf" in text and "AI-assisted" in text and "Values from the datasheet" in text and "Curves from the graphs" in text
    assert "Predefined (HCB)" in text and "Manufacturer + Graphs" in text and "Medium" in text and "Data type" in text and "Confidence" in text
    shown[2].trigger()
    assert p.title == "Battery Info · Parameters" and "Relaxation time" in labels_of(p.page) and "Nominal capacity" in labels_of(p.page)
    assert p.to_config()["view"] == "parameters"
    q = create_panel(ctx, "battery_info", config={"view": "datasheet"})
    assert q.view == "datasheet" and q.title == "Battery Info · Datasheet"
    p.set_title("My info")
    p.set_view("model")
    assert p.title == "My info"                                                        # a title the user typed stays
    for w in (p, q):
        w.cleanup()
    ctx.shutdown()


def test_status_panel_quick_actions_and_the_events_log(app, tmp_path):
    ctx, sid = source_ctx(tmp_path)
    ctl = controller(ctx)
    ctl.set_config(source=sid, time_scale=2000.0, power_on_start=False)
    status = create_panel(ctx, "battery_status")
    events = create_panel(ctx, "battery_events")
    chart = create_panel(ctx, "battery_chart")
    for w in (status, events, chart):
        w.show()
    assert status.name.text() == "HCB CP502440" and status.b_run.text().endswith("Start") and not status.b_stop.isEnabled()
    ctl.start()
    assert wait(app, lambda: (status.refresh(), events.refresh(), chart.refresh(), ctl.progress()["elapsed_s"] > 60)[-1], 20)
    status._dynamic()
    assert status.b_run.text().endswith("Pause") and status.b_stop.isEnabled()
    assert "Running" in status.state.text() and "Real-time" in status.load_row[1].text() and "V / 0" in status.out_row[1].text()
    events._fill()
    assert events.table.item(events.table.rowCount() - 1, 2).text().startswith("Simulation started: HCB CP502440")   # oldest at the bottom
    assert wait(app, lambda: len(ctl.history()) >= 2, 10)                          # the history gets a point per real second
    for _ in range(12):
        chart.refresh()
    assert chart._n >= 2
    status._run_clicked()                                                        # Pause
    assert ctl.state == "paused" and any(k == "pause" for _t, k, _x, _s in ctl.events)
    status._run_clicked()                                                        # Resume
    assert ctl.state == "running"
    events._clear()
    assert events.table.rowCount() == 0
    ctl.stop()
    assert wait(app, lambda: ctl.state == "idle", 5)
    status.b_reset.click()                                                       # forget the run
    assert ctl.progress() is None and not ctl.history()
    for w in (status, events, chart):
        w.cleanup()
    ctx.shutdown()


def test_the_library_modal_hosts_the_model_editor(app, tmp_path):
    from app.ui.panels.battery_model import BatteryLibraryDialog
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    d = BatteryLibraryDialog(ctx)
    d.show()
    assert d.panel.name_lbl.text() == "HCB CP502440" and d.panel.dc.rowCount() == 3
    d.accept()
    ctx.shutdown()


# ------------------------------------------------------------------------------------------ datasheet import modal
def synthetic(tmp_path):
    from test_battery import synthetic_interpretation, synthetic_pdf
    pdf = tmp_path / "datasheet.pdf"
    synthetic_pdf(pdf)
    return pdf, synthetic_interpretation()


def test_import_modal_goes_from_pdf_to_an_approved_model(app, tmp_path, monkeypatch):
    pytest.importorskip("pypdf")
    from PyQt6 import QtWidgets
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", lambda *a, **k: QtWidgets.QMessageBox.StandardButton.No)
    pdf, interp = synthetic(tmp_path)
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    d = BatteryImportDialog(ctx)
    d.resize(1100, 760)
    d.show()
    assert d.stack.currentIndex() == 0 and d.s1.currentIndex() == 0 and not d.b_next.isEnabled()      # the drop zone, nothing to continue with
    d.load_pdf(str(pdf))
    assert wait(app, lambda: d.ictx is not None, 15)
    assert d.charts.count() == 1 and d.b_next.isEnabled() and d.file_name.text() == "datasheet.pdf"
    assert "p1c1" in d.sent_text.toPlainText() and "Nominal capacity" in d.page_text.toPlainText()    # what an LLM would receive is shown
    assert d._recent() and d._recent()[0] == str(pdf)                                                 # remembered for next time
    d._go(1)
    assert d.stepper.current == 1 and not d.b_next.isEnabled()
    # no consent, no call
    d.key.setText("sk-test")
    d._run_ai()
    assert "Tick the box" in d.status2.text()
    # the pasted answer takes the same path as the API answer
    d.answer.setPlainText("```json\n" + json.dumps(interp) + "\n```")
    d._use_answer()
    assert d.stack.currentIndex() == 2 and d.draft is not None and d.draft.ai_assisted and d.chip_ai.isVisibleTo(d)
    texts = [d.issue_list.item(i).text() for i in range(d.issue_list.count())]
    assert any("not found in the datasheet text" in t for t in texts)                 # the invented quote is called out
    assert "Datasheet" in d.rows["capacity_mah"].kind.text() and "Estimated" in d.rows["v_nominal"].kind.text()
    assert "page 1" in d.rows["capacity_mah"].source.text() and d.rows["capacity_mah"].edit.text() == "200"
    assert d.curves.rowCount() == 2 and not d.b_approve.isEnabled()                    # approval needs the user's review
    d.reviewed.setChecked(True)
    assert d.b_approve.isEnabled()
    # checks and the on-datasheet verification both work
    d._run_checks()
    assert d.check_list.count() >= 3
    d.view.setCurrentIndex(d.view.findData("verify"))
    app.processEvents()
    assert d.verify.pixmap() is not None and "digitised points" in d.vnote.text()
    d.view.setCurrentIndex(0)
    # a curve can be left out; the model is built without it
    d.curves.item(1, 0).setCheckState(Qt.CheckState.Unchecked)
    assert len(d._final_model().discharge_curves) == 1
    d.curves.item(1, 0).setCheckState(Qt.CheckState.Checked)
    # correcting a value marks it manual
    d._param_edited("v_nominal", "2.9")
    assert d.draft.params["v_nominal"].kind == KIND_MANUAL and "Manual" in d.rows["v_nominal"].kind.text()
    d.reviewed.setChecked(True)
    d.name.setText("Synthetic cell")
    d._save(True)
    saved = d.saved_model
    assert saved is not None and saved.id == "synthetic-cell" and saved.approved and not saved.builtin and saved.ai_assisted
    assert len(saved.discharge_curves) == 2 and (tmp_path / "batteries" / "synthetic-cell.json").exists()
    assert d.ctl.library.get("synthetic-cell") is not None and d.result() == QtWidgets.QDialog.DialogCode.Accepted
    ctx.shutdown()


def test_import_can_start_empty_and_never_sends_without_consent_and_a_key(app, tmp_path, monkeypatch):
    pytest.importorskip("pypdf")
    from app.battery import ai_import
    called = []
    monkeypatch.setattr(ai_import, "call_anthropic", lambda *a, **k: called.append(1) or "{}")
    pdf, _interp = synthetic(tmp_path)
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    d = BatteryImportDialog(ctx, pdf=str(pdf))
    d.show()
    assert wait(app, lambda: d.ictx is not None, 15)
    d._go(1)
    d.consent.setChecked(False)
    d._run_ai()
    d.key.setText("")
    d.consent.setChecked(True)
    d._run_ai()
    assert not called and "API key" in d.status2.text()                          # neither without consent nor without a key
    d._empty_model()
    assert d.stack.currentIndex() == 2 and not d.draft.ai_assisted and not d.draft.discharge_curves
    assert d.rows["capacity_mah"].edit.text() == "" and "required" in d.rows["capacity_mah"].edit.placeholderText()
    d.reviewed.setChecked(True)
    assert not d.b_approve.isEnabled()                                             # required values are missing
    for key, val in (("capacity_mah", "300"), ("v_nominal", "3.6"), ("cutoff_v", "3.0")):
        d._param_edited(key, val)
    assert d.b_approve.isEnabled()
    d.reject()
    ctx.shutdown()


def test_import_failures_are_shown_not_raised(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    d = BatteryImportDialog(ctx)
    d.show()
    bad = tmp_path / "not-a.pdf"
    bad.write_bytes(b"this is not a pdf")
    d.load_pdf(str(bad))
    assert wait(app, lambda: "Cannot read" in d.warn1.text(), 15) and not d.b_next.isEnabled()
    d.reject()
    ctx.shutdown()


# ------------------------------------------------------------------------------------------ the other instruments
def _run_short(app, ctx, sid, **cfg):
    ctl = controller(ctx)
    ctl.set_config(source=sid, initial_mode="soc", initial_value=4.0, time_scale=100000.0, power_on_start=True, end_action="off", **cfg)
    assert not ctl.problems(), ctl.problems()
    ctl.start()
    assert wait(app, lambda: ctl.state in ("depleted", "error"), 90)
    assert ctl.state == "depleted", ctl.error_text
    return ctl


def test_a_simulated_otii_arc_acts_as_the_battery(app, tmp_path):
    from app.devices.specs import KIND_OTII
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    spec = SourceSpec.new(KIND_OTII, "Arc", simulated=True)
    spec.params = dict(spec.params, power_on_start=True)
    ctx.manager.add(spec)
    ctx.manager.connect(spec.id)
    assert wait(app, lambda: ctx.manager.snapshot()[spec.id].state.value == "running", 20)
    ctl = _run_short(app, ctx, spec.id)
    assert ctl.limits_for(spec).min_v == 0.5 and ctl.limits_for(spec).max_v == 5.0
    mvs = [mv for _t, mv in ctx.live.streams[spec.id].voltage_steps]
    assert len(mvs) > 3 and all(500 <= v <= 5000 for v in mvs) and min(mvs) < 2100
    assert "Battery empty" in " ".join(e.label for e in ctx.live.events.all((KIND_EXTERNAL,)))
    ctx.shutdown()


def test_a_bench_supply_acts_as_the_battery_using_its_own_current_reading(app, tmp_path):
    from app.devices.specs import KIND_PSU
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    spec = SourceSpec.new(KIND_PSU, "Supply", simulated=True)
    ctx.manager.add(spec)
    ctx.manager.connect(spec.id)
    assert wait(app, lambda: ctx.manager.snapshot()[spec.id].state.value == "running" and ctx.live.series[spec.id].latest() is not None, 20)
    ctl = controller(ctx)
    lim = ctl.limits_for(spec)
    assert lim.min_v == 0.0 and lim.max_v == spec.psu().limits()[0] and lim.max_a == spec.psu().limits()[1]
    ctl.set_config(source=spec.id, initial_mode="soc", initial_value=100.0, time_scale=1000.0, power_on_start=True)
    ctl.start()
    assert wait(app, lambda: ctl.progress()["elapsed_s"] > 20, 30)
    st = ctx.manager.instrument_state(spec.id)
    assert 2.5 < st.get("vset", 0) < 3.3 and st.get("output")                  # the supply's setpoint follows the battery, output on
    ctl.stop()
    ctx.shutdown()


def test_the_add_panel_menu_has_a_submenu_for_each_category(app, tmp_path):
    from app.ui.main_window import MainWindow
    from app.ui.workspace import PANEL_TYPES, panel_menu_groups
    groups = panel_menu_groups()
    assert [g[0] for g in groups] == ["Power and analysis", "Logs and signals", "Instruments and control", "Widgets - indicators",
                                      "Widgets - plots", "Widgets - analysis", "Widgets - monitors", "Battery simulation", "Scripting"]
    listed = [k for _c, items in groups for k, _l in items]
    assert sorted(listed) == sorted(PANEL_TYPES) and len(listed) == len(set(listed))      # every panel type once, none lost
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    win = MainWindow(ctx, restore_workspace=False)
    view = next(a.menu() for a in win.menubar.actions() if a.text().replace("&", "") == "View")
    add = next(a.menu() for a in view.actions() if a.text() == "Add panel to this tab")
    subs = {a.text(): [x.text() for x in a.menu().actions()] for a in add.actions() if a.menu() is not None}
    assert list(subs) == [g[0] for g in groups] and "Battery Info (model, datasheet, parameters)" in subs["Battery simulation"]
    assert "Current Consumption" in subs["Power and analysis"] and "UART Logs" in subs["Logs and signals"]
    n_before = len(win.tabs.current_tab().panels())
    next(x for x in add.actions()[0].menu().actions() if x.text() == "Markers").trigger()
    assert len(win.tabs.current_tab().panels()) == n_before + 1
    win.close()


def test_the_read_outs_and_the_status_cards_reflow_when_the_panel_is_narrow(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    run = create_panel(ctx, "battery_runtime")
    status = create_panel(ctx, "battery_status")
    tiles = [run.t_elapsed, run.t_remaining, run.t_state, run.t_volt, run.t_temp]
    cards = [status.grid._items[i] for i in range(3)]
    for panel, items, wide, narrow in ((run, tiles, 5, 2), (status, cards, 3, 1)):
        panel.show()
        panel.resize(900, 420)
        pump(app, 0.15)
        assert panel.grid.columns == wide
        panel.resize(300, 420)
        pump(app, 0.15)
        assert panel.grid.columns <= narrow + 1 and panel.grid.columns < wide              # more rows instead of squeezed cards
        for w in items:
            assert w.geometry().right() <= panel.grid.width() + 1 and w.width() >= w.minimumWidth()      # nothing is cut off or squeezed
        panel.resize(900, 420)
        pump(app, 0.15)
        assert panel.grid.columns == wide                                                 # and it goes back
    run.cleanup()
    status.cleanup()
    ctx.shutdown()
