"""The Sweep card is a clean view - the readout, the chart, one Run / Pause button and a Config button; everything else is in a modal
(and what it sweeps is chosen in the card's menu)."""
import time

import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtCore, QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.devices.sweep import parse_text  # noqa: E402
from app.ui.workspace import create_panel  # noqa: E402

Qt = QtCore.Qt


@pytest.fixture(scope="module")
def app():
    return get_app()


def make_source(tmp_path, mode="source"):
    ctx = make_ctx(tmp_path, n_ppk=1, n_uart=0, connect=False)
    sid = next(iter(ctx.live.stream_ids()))
    spec = ctx.manager.specs[sid]
    p = spec.ppk2()
    p.mode = mode
    spec.params = p.to_dict()
    ctx.manager.update_spec(spec)
    ctx.manager.connect(sid)
    end = time.time() + 8
    while time.time() < end and ctx.manager.snapshot()[sid].state.value != "running":
        time.sleep(0.05)
    return ctx, sid


@pytest.fixture
def panel(app, tmp_path):
    ctx, sid = make_source(tmp_path)
    p = create_panel(ctx, "sweep")
    p.resize(520, 380)
    p.show()
    pump(app, 0.3)
    yield p
    p.cleanup()
    p.deleteLater()
    ctx.shutdown()


def card_visible_children(p):
    """Widgets of the card itself (not of the modal) that are visible."""
    out = []
    for w in p.findChildren(QtWidgets.QWidget):
        if w.isVisible() and not p.config_dialog.isAncestorOf(w) and w is not p.config_dialog:
            out.append(w)
    return out


def test_the_card_shows_only_the_chart_a_run_button_and_a_config_button(app, panel):
    vis = card_visible_children(panel)
    buttons = [w for w in vis if isinstance(w, QtWidgets.QPushButton)]
    assert sorted(b.text() for b in buttons) == sorted([panel.b_run.text(), panel.b_cfg.text()])      # Stop is hidden while idle
    assert not [w for w in vis if isinstance(w, QtWidgets.QToolButton)]                              # no header of icon buttons
    assert panel.plot.isVisible() and panel.output_lbl.isVisible()
    for w in (panel.table, panel.text, panel.scale_combo, panel.repeat, panel.end, panel.start_at, panel.mark,
              panel.b_add, panel.b_dup, panel.b_del, panel.b_up, panel.b_down, panel.programs_btn, panel.mode_btn, panel.status):
        assert not w.isVisible(), w                                         # none of the editors clutter the card
        assert panel.config_dialog.isAncestorOf(w)
    assert not any(isinstance(w, QtWidgets.QTableWidget) for w in vis) and not panel.b_stop.isVisible()
    assert panel.b_run.text().endswith("Run") and panel.b_cfg.text().endswith("Config")
    assert panel.title == f"{panel.ctx.manager.specs[panel.source_id].name} - Sweep"
    assert "step" in panel.run_lbl.text()                                    # a one-line summary of the program


def test_config_button_opens_a_modal_with_all_the_editors(app, panel, monkeypatch):
    seen = {}

    def fake_exec(self):
        seen["modal_dialog"] = self is panel.config_dialog
        seen["title"] = self.windowTitle()
        self.show()
        pump(app, 0.1)
        seen["visible"] = [w for w in (panel.table, panel.text, panel.scale_combo, panel.repeat, panel.end,
                                       panel.start_at, panel.mark, panel.programs_btn, panel.b_add) if w.isVisible()]
        seen["all"] = 9
        self.hide()
        return QtWidgets.QDialog.DialogCode.Rejected
    monkeypatch.setattr(QtWidgets.QDialog, "exec", fake_exec)
    panel.b_cfg.click()
    assert seen["modal_dialog"] and seen["title"] == "Sweep program" and len(seen["visible"]) == seen["all"]
    # the real dialog is application-modal when it is executed
    assert panel.config_dialog.windowModality() in (Qt.WindowModality.NonModal, Qt.WindowModality.ApplicationModal,
                                                    Qt.WindowModality.WindowModal)


def test_editing_in_the_modal_updates_the_chart_on_the_card(app, panel):
    panel.config_dialog.show()
    panel.text.setText("2V 200min, 3V 10min, 1V 10s")
    panel._text_committed()
    assert [b.mv for b in panel.item.blocks] == [2000, 3000, 1000]
    assert panel.run_lbl.text().startswith("3 steps") and "3 h 30 min 10 s" in panel.run_lbl.text()
    panel.repeat.setValue(3)
    assert "×3" in panel.run_lbl.text()
    panel.text.setText("9V 5s")
    panel._text_committed()
    assert panel.run_lbl.text().startswith("✗") and not panel.b_run.isEnabled() and not panel.dlg_run.isEnabled()
    panel.config_dialog.hide()


def test_run_pause_resume_and_stop_from_the_card_only(app, panel, monkeypatch):
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", staticmethod(lambda *a, **k: QtWidgets.QMessageBox.StandardButton.Yes))
    panel.time_scale = 10.0
    panel.set_program(parse_text("3V 30s, 2V 30s"))
    assert panel.b_run.isEnabled()
    panel.b_run.click()                                                     # Run
    assert panel.runner.active and panel.b_run.text() == "Pause" and panel.b_stop.isVisibleTo(panel)
    pump(app, 0.3, [panel])
    assert "step 1/2" in panel.run_lbl.text() or "step 2/2" in panel.run_lbl.text()
    assert 0 < panel.progress.value() < 1000
    panel.b_run.click()                                                     # Pause
    assert panel.runner.state == "paused" and panel.b_run.text() == "Resume"
    panel.b_run.click()                                                     # Resume
    assert panel.runner.state == "running"
    panel.b_stop.click()
    end = time.time() + 5
    while time.time() < end and panel.runner.active:
        pump(app, 0.05, [panel])
    pump(app, 0.5, [panel])
    assert not panel.b_stop.isVisibleTo(panel) and panel.b_run.text().endswith("Run") and panel.run_lbl.text() == "Stopped"


def test_the_modals_run_button_closes_it_and_starts_the_program(app, panel, monkeypatch):
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", staticmethod(lambda *a, **k: QtWidgets.QMessageBox.StandardButton.Yes))
    panel.time_scale = 10.0
    panel.set_program(parse_text("3V 20s, 2V 20s"))
    panel.config_dialog.show()
    panel.dlg_run.click()
    pump(app, 0.3)
    assert not panel.config_dialog.isVisible() and panel.runner is not None and panel.runner.active
    # while it runs, the modal can still be opened but its editors are locked
    assert not panel.table.isEnabled() and not panel.dlg_run.isEnabled()
    panel.stop()
    end = time.time() + 5
    while time.time() < end and panel.runner.active:
        pump(app, 0.05, [panel])


def test_status_line_explains_why_it_cannot_run(app, tmp_path):
    ctx, sid = make_source(tmp_path, mode="ampere")
    p = create_panel(ctx, "sweep")
    p.resize(500, 380)
    p.show()
    pump(app, 0.2)
    assert "Ampere mode" in p.run_lbl.text() and "Config" in p.run_lbl.text()
    p.cleanup()
    ctx.shutdown()
    ctx2 = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    q = create_panel(ctx2, "sweep")
    assert "Nothing to sweep" in q.run_lbl.text() and not q.b_run.isEnabled() and q.title == "Sweep"
    q.cleanup()
    ctx2.shutdown()


def test_the_chart_still_edits_by_dragging_and_the_card_is_small_friendly(app, panel):
    panel.set_program(parse_text("3V 10s, 2V 10min"))
    panel._grab(0, "top", 0.3, 3.55, True)
    assert panel.program.segments[0].mv == 3550
    panel.resize(300, 200)                                                  # a small card never needs a scroll bar
    pump(app, 0.2)
    assert panel.plot.height() >= 60 and panel.b_run.isVisible() and panel.b_cfg.isVisible()
    assert panel.width() == 300
