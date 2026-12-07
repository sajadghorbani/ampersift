"""The LuxProbe interface: the menus (one entry for the kind), the settings dialog, the sidebar card, the card with its DEFINE and RUN modes (mouse tools, the
inspector built from the decoder's own description, teaching, undo) and the overlay at 60 % opacity. Simulated source only."""
import json
import time

import numpy as np
import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtCore, QtGui, QtWidgets  # noqa: E402
from PyQt6.QtTest import QTest  # noqa: E402

from ui_harness import make_ctx, pump  # noqa: E402
from app.devices.specs import KIND_LUXPROBE, LuxProbeParams, SourceSpec  # noqa: E402
from app.luxprobe import OVERLAY_OPACITY, ProbeConfig, Shape, synthetic as S  # noqa: E402
from app.ui import luxprobe_overlay as overlay  # noqa: E402
from app.ui.dialogs import LuxProbeDialog, edit_source_dialog  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402
from app.ui.panels import luxprobe as panel_mod  # noqa: E402
from app.ui.panels.luxprobe import LuxProbePanel  # noqa: E402
from app.ui.panels import luxprobe_canvas as canvas_mod  # noqa: E402
from app.ui.workspace import PANEL_TYPES, PRESETS, TAB_NAMES, TAB_PRESETS, create_panel, panel_menu_groups  # noqa: E402

Qt = QtCore.Qt
ENTRY = "LuxProbe (camera)…"


@pytest.fixture
def ctx(app, tmp_path):
    c = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    yield c
    c.shutdown()


@pytest.fixture
def probe(ctx):
    spec = SourceSpec.new(KIND_LUXPROBE, "LuxProbe #1", simulated=True)
    ctx.manager.add(spec)
    ctx.sources_changed.emit()
    ctx.manager.connect(spec.id)
    return spec


@pytest.fixture
def win(app, ctx):
    w = MainWindow(ctx, restore_workspace=False)
    w.resize(1500, 900)
    w.show()
    pump(app, 0.4, [w.tabs])
    yield w
    w.close()


def wait(app, cond, timeout=15.0, widgets=()):
    end = time.time() + timeout
    while time.time() < end:
        for w in widgets:
            w.refresh()
        app.processEvents()
        if cond():
            return True
        time.sleep(0.02)
    return cond()


def make_panel(app, ctx, probe, mode=None, size=(1100, 700)):
    p = LuxProbePanel(ctx)
    p.resize(*size)
    p.show()
    assert wait(app, lambda: ctx.manager.luxprobe_state(probe.id).get("analysed", 0) >= 8, widgets=[p])
    if mode:
        p.set_mode(mode)
    wait(app, lambda: p.frame is not None, widgets=[p])
    return p


def drag(app, canvas, a, b, steps=5):
    pa = QtCore.QPoint(int(a[0]), int(a[1]))
    QTest.mousePress(canvas, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, pa)
    for i in range(1, steps + 1):
        x, y = a[0] + (b[0] - a[0]) * i / steps, a[1] + (b[1] - a[1]) * i / steps
        QTest.mouseMove(canvas, QtCore.QPoint(int(x), int(y)))
        app.processEvents()
    QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QtCore.QPoint(int(b[0]), int(b[1])))
    app.processEvents()


# ------------------------------------------------------------------------------------------------------------------------------ menus
def test_the_kind_has_one_entry_in_both_add_menus_and_a_tools_entry(app, win):
    sb = win.sidebar
    devices_btn = [b for b in sb.body.findChildren(QtWidgets.QToolButton) if b.text() == "Add"][0]
    dev = [a.text() for a in devices_btn.menu().actions() if a.text()]
    assert dev.count(ENTRY) == 1 and dev.index("Oscilloscope (OWON, Hantek, Tektronix DPO4034)…") < dev.index(ENTRY) < dev.index("Otii Arc / Arc Pro…")
    assert dev.count("Simulated LuxProbe…") == 1 and not [t for t in dev if "LuxProbe" in t and t not in (ENTRY, "Simulated LuxProbe…")]
    acq = next(a.menu() for a in win.menubar.actions() if "Acquisition" in a.text())
    add = next(a.menu() for a in acq.actions() if a.text() == "Add source")
    labels = [a.text() for a in add.actions() if a.text()]
    assert labels.count(ENTRY) == 1 and labels.count("Simulated LuxProbe…") == 1 and labels.index("Oscilloscope (OWON, Hantek, Tektronix DPO4034)…") < labels.index(ENTRY)
    tools = next(a.menu() for a in win.menubar.actions() if "Tools" in a.text())
    assert "LuxProbe…" in [a.text() for a in tools.actions()]
    assert next(a for a in tools.actions() if a.text() == "LuxProbe…").toolTip()


def test_the_panel_is_a_card_type_a_tab_and_a_layout_preset():
    assert PANEL_TYPES["luxprobe"][0] == "LuxProbe" and PANEL_TYPES["luxprobe"][1] is LuxProbePanel
    assert "luxprobe" in PRESETS and "luxprobe" in TAB_PRESETS and TAB_NAMES["luxprobe"] == "LuxProbe"
    assert any(k == "luxprobe" for k, _l in dict(panel_menu_groups())["Instruments and control"])


def test_tools_luxprobe_opens_the_tab_of_the_first_probe_and_focuses_it_next_time(app, win, ctx, probe):
    tab = win.open_luxprobe_tab()
    assert tab.preset == "luxprobe" and tab.preset_arg == probe.id and win.tabs.tabText(win.tabs.indexOf(tab)) == "LuxProbe"
    kinds = [p.panel_type for p in tab.panels()]
    assert kinds.count("luxprobe") == 1 and "series" in kinds
    assert win.open_luxprobe_tab() is tab
    assert win.tabs.open_device_tab(probe.id) is tab


def test_tools_luxprobe_adds_a_probe_first_when_there_is_none(app, win, ctx, monkeypatch):
    asked = []
    monkeypatch.setattr(win.sources, "add_source", lambda kind, sim, model="": asked.append(kind))
    assert win.open_luxprobe_tab() is None and asked == [KIND_LUXPROBE]


# --------------------------------------------------------------------------------------------------------------------------- dialog
def test_the_settings_dialog_chooses_the_camera_and_keeps_the_profile(app):
    spec = SourceSpec.new(KIND_LUXPROBE, "Cam", color="#abc")
    spec.params = LuxProbeParams(backend="file", camera="C:/pics/a.png", fps=7.0, probe=S.demo_config().to_dict()).to_dict()
    dlg = LuxProbeDialog(None, spec)
    assert dlg.backend.currentData() == "file" and dlg.camera.currentText() == "C:/pics/a.png" and not dlg.browse_btn.isHidden() and dlg.refresh_btn.isHidden()
    assert dlg.fps.value() == 7 and dlg.hz.value() == 15.0
    dlg.backend.setCurrentIndex(dlg.backend.findData("opencv"))
    dlg.camera.setEditText("2")
    dlg.size.setCurrentIndex(dlg.size.findData("1280x720"))
    dlg.fps.setValue(30)
    dlg.lock.setChecked(True)
    dlg.exposure.setValue(8.0)
    dlg.hz.setValue(5.0)
    dlg.stall.setValue(9)
    out = dlg.result_spec().luxprobe()
    assert (out.backend, out.camera, out.width, out.height, out.fps, out.lock_exposure, out.exposure, out.stall_timeout_s) == ("opencv", "2", 1280, 720, 30.0, True, 8.0, 9.0)
    assert out.probe["process_hz"] == 5.0 and len(out.probe["rois"]) == 7                       # (the profile is kept; the rate is part of it)
    qt = LuxProbeDialog(None, SourceSpec.new(KIND_LUXPROBE, "Q", color="#abc"))
    qt.backend.setCurrentIndex(qt.backend.findData("qt"))
    n = qt.camera.count()
    assert qt.camera.lineEdit().placeholderText().startswith(f"{n} camera") or "No camera found" in qt.camera.lineEdit().placeholderText()
    assert qt.result_spec().luxprobe().backend == "qt"
    assert {qt.backend.itemData(i) for i in range(qt.backend.count())} == {"qt", "opencv", "file"}


def test_a_simulated_probes_dialog_asks_for_noise_glare_and_scanning_only(app):
    spec = SourceSpec.new(KIND_LUXPROBE, "S", color="#abc", simulated=True)
    dlg = LuxProbeDialog(None, spec)
    assert not hasattr(dlg, "backend")
    dlg.sim_noise.setValue(4.0)
    dlg.sim_glare.setValue(0.3)
    dlg.sim_mux.setChecked(False)
    dlg.sim_fps.setValue(5)
    out = dlg.result_spec()
    assert out.sim == {"fps": 5, "noise": 4.0, "glare": 0.3, "mux": False} and out.simulated
    assert len(out.luxprobe().probe["rois"]) == 7


def test_the_dialog_is_chosen_for_the_kind(app, monkeypatch):
    seen = []
    monkeypatch.setattr(LuxProbeDialog, "exec", lambda self: seen.append(type(self).__name__) or 0)
    assert edit_source_dialog(None, SourceSpec.new(KIND_LUXPROBE, "x", color="#abc")) is None and seen == ["LuxProbeDialog"]


# ------------------------------------------------------------------------------------------------------------------------ sidebar card
def test_the_sidebar_card_says_where_the_pictures_come_from_and_keeps_the_readings_in_the_tooltip(app, win, ctx, probe):
    sb = win.sidebar
    sb.rebuild()
    card = sb._cards[probe.id]
    assert card.kind == KIND_LUXPROBE and card.sub.text().startswith("Simulated panel  ·  7 regions")
    assert wait(app, lambda: (sb.update_status(), "fps" in card.sub.text() and "display: 1" in card.toolTip())[1], 20)
    assert card.value.text() == "" and "region" in card.sub.text()
    tip = card.toolTip()
    assert "State: running" in tip and "display: 1" in tip and "Camera: Simulated panel" in tip and "... and" in tip
    assert not card.run_state.isVisible()
    menu_actions = []
    orig = QtWidgets.QMenu.exec
    QtWidgets.QMenu.exec = lambda self, *a: menu_actions.extend(x.text() for x in self.actions()) or None
    try:
        sb._menu(probe.id, QtCore.QPoint(0, 0))
    finally:
        QtWidgets.QMenu.exec = orig
    assert "Open LuxProbe" in menu_actions and "Settings…" in menu_actions
    before = win.tabs.count()
    sb.tabs.open_preset("luxprobe", probe.id)
    assert win.tabs.count() == before + 1
    ctx.manager.disconnect(probe.id)
    sb.update_status()
    assert card.value.text() == "idle"


def test_the_card_is_found_by_the_sidebar_for_a_probe_that_was_added_in_the_dialog(app, win, ctx, monkeypatch):
    from app.ui import sidebar as sidebar_mod

    def fake(parent, spec):
        spec.params = LuxProbeParams(backend="file", camera="C:/x/panel.png").to_dict()
        return spec
    monkeypatch.setattr(sidebar_mod, "edit_source_dialog", fake)
    spec = win.sidebar.add_source(KIND_LUXPROBE, False)
    assert spec.name == "LuxProbe #1" and spec in ctx.manager.specs.values() and ctx.manager.session.series[spec.id].channels == []
    card = win.sidebar._cards[spec.id]
    assert card.sub.text() == "panel.png  ·  0 regions"
    sim = win.sidebar.add_source(KIND_LUXPROBE, True)
    assert sim is not None and sim.name.startswith("Sim LuxProbe")


# ------------------------------------------------------------------------------------------------------------------ the card: RUN mode
def test_the_run_mode_overlays_the_values_at_sixty_percent(app, ctx, probe, monkeypatch):
    assert OVERLAY_OPACITY == 0.6 and overlay.OVERLAY_OPACITY == 0.6
    p = make_panel(app, ctx, probe, "run")
    seen = []
    real = canvas_mod.paint_overlay
    monkeypatch.setattr(canvas_mod, "paint_overlay", lambda *a, **k: (seen.append(k.get("opacity")), real(*a, **k))[1])
    p.canvas.repaint()
    assert seen and seen[-1] == 0.6
    p.set_mode("define")
    p.canvas.repaint()
    assert seen[-1] == 1.0                                                                       # (outlines are solid while editing)
    p.set_mode("run")
    assert p.canvas.mode == "run" and p.stack.currentIndex() == 1 and p.mode_seg is not None
    img = p.canvas.grab().toImage()
    assert img.width() > 300 and not img.isNull()


def test_the_overlay_is_painted_translucent_over_the_picture_and_names_every_region(app):
    rgb = np.full((400, 640, 3), 120, np.uint8)
    cfg = S.demo_config()
    plane = (640, 400)
    from app.luxprobe import Pipeline
    pipe = Pipeline(cfg)
    pipe.warmup = False
    res = pipe.process(S.CameraView(S.DemoBoard(mux=False), (640, 400), noise=0.0).frame(3.0))
    plain = overlay.render_picture(rgb, res, cfg, overlay=False)
    shown = overlay.render_picture(rgb, res, cfg, overlay=True)
    assert overlay.to_qimage(rgb).size() == shown.size() == QtCore.QSize(640, 400) and plain.pixelColor(10, 10) == QtGui.QColor(120, 120, 120)
    poly = overlay.region_polygon(cfg, cfg.roi("display"), 640, 400, plane)
    assert len(poly) == 4 and shown != plain
    text, ok = overlay.chip_text(cfg.roi("display"), res)
    assert ok and text.endswith("V") and overlay.chip_text(cfg.roi("display"), None) == ("", False)
    img = QtGui.QImage(200, 100, QtGui.QImage.Format.Format_RGB888)
    img.fill(QtGui.QColor(255, 255, 255))
    p = QtGui.QPainter(img)
    one = ProbeConfig(plane=[200, 100])
    one.add_roi("only", [0.0, 0.0, 1.0, 1.0], "led", color="#000000")
    overlay.paint_overlay(p, {one.rois[0].id: [(20, 40), (180, 40), (180, 90), (20, 90)]}, one, None, opacity=0.6)
    p.end()
    edge = img.pixelColor(100, 40)                                                               # (the outline is black at 60 % over white: about 102)
    assert 85 <= edge.red() <= 140 and edge.red() == edge.green() == edge.blue()


def test_the_property_table_lists_every_property_with_value_confidence_and_age(app, ctx, probe):
    p = make_panel(app, ctx, probe, "run")
    assert wait(app, lambda: p.props.rowCount() >= 18, widgets=[p])
    names = [p.props.item(r, 0).text() for r in range(p.props.rowCount())]
    assert names[0] == "display" and "fault_led.blink_hz" in names and "clock.seconds" in names
    row = names.index("display")
    assert p.props.item(row, 1).text().endswith("V") and p.props.item(row, 2).text().endswith("%") and p.props.item(row, 3).text().endswith(" s")
    assert "Source: Simulated panel" in p.run_info.text() and "analysed" in p.run_info.text()
    assert "fps" in p.status.text() and "7 regions" in p.status.text()


# ----------------------------------------------------------------------------------------------------------------------- DEFINE mode
def test_define_mode_shows_the_regions_and_builds_the_inspector_from_the_decoder(app, ctx, probe):
    p = make_panel(app, ctx, probe, "define")
    p.set_view("plane")
    wait(app, lambda: p.canvas.view == "plane" and p.canvas.image is not None, widgets=[p])
    assert [p.region_list.item(i).text().split("   ")[0] for i in range(p.region_list.count())] == [r.name for r in p.cfg.rois]
    assert p.region_list.count() == 7
    p._select(p.cfg.roi("display").id)
    assert p.detail_box.title() == "Region: display" and p._form is not None
    assert set(p._form._getters) >= {"digits", "decimals", "charset", "slant"} and p._form.values()["digits"] == 4 and "templates" not in p._form._getters
    kinds = [w.title() for w in p.detail_box.findChildren(QtWidgets.QGroupBox)]
    assert "Picture processing" in kinds and "Teach" not in kinds and "What the decoder sees" in kinds
    p._select(p.cfg.roi("power_led").id)
    assert "Teach" in [w.title() for w in p.detail_box.findChildren(QtWidgets.QGroupBox)]
    assert {b.text() for b in p.detail_box.findChildren(QtWidgets.QPushButton)} >= {"Lamp is ON now", "Lamp is OFF now"}
    p._select("")
    assert p.detail_box.title() == "Region" and p._form is None


def test_the_preview_shows_what_the_decoder_sees_and_the_sample_points(app, ctx, probe):
    p = make_panel(app, ctx, probe, "define")
    p.set_view("plane")
    p._select(p.cfg.roi("display").id)
    assert wait(app, lambda: p._detail["crop"].pixmap() is not None and not p._detail["crop"].pixmap().isNull(), widgets=[p])
    assert p._detail["mask"].pixmap().width() == p._detail["crop"].pixmap().width() and p._detail["reading"].text()
    assert wait(app, lambda: len(p.canvas.shapes) == 4 * 8 * 5, widgets=[p])
    assert p.canvas.shapes_patch[0] > 10 and all(isinstance(s, Shape) for s in p.canvas.shapes)
    img = p.canvas.grab().toImage()
    assert not img.isNull()


def test_changing_a_setting_applies_it_to_the_probe_and_is_saved_with_the_source(app, ctx, probe):
    p = make_panel(app, ctx, probe, "define")
    p._select(p.cfg.roi("display").id)
    digits = p._form._getters["digits"]
    spin = next(w for w in p._form.findChildren(QtWidgets.QSpinBox) if w.value() == 4)
    spin.setValue(3)
    p._params_edited()
    stored = next(r for r in probe.params["probe"]["rois"] if r["name"] == "display")
    assert stored["params"]["digits"] == 3 and p.cfg.roi("display").params["digits"] == 3 and digits() == 3
    assert wait(app, lambda: ctx.manager.workers[probe.id].transport.config.roi("display").params["digits"] == 3, widgets=[p])
    p._set_roi_field("unit", "mV")
    assert probe.params["probe"]["rois"][0]["unit"] == "mV"
    p._rename("volts")
    assert probe.params["probe"]["rois"][0]["name"] == "volts" and p.region_list.item(0).text().startswith("volts")
    p._rename("pressure")                                                                        # (a name that is taken is refused)
    assert probe.params["probe"]["rois"][0]["name"] == "volts"
    p._change_decoder("fourteen_segment")
    assert p.cfg.roi("volts").decoder == "fourteen_segment" and "chars" in p._form._getters
    assert p._last_decoder == "fourteen_segment"


def test_undo_and_redo_step_through_the_changes(app, ctx, probe):
    p = make_panel(app, ctx, probe, "define")
    assert not p.undo_btn.isEnabled()
    p._select(p.cfg.roi("clock").id)
    p._set_roi_field("unit", "s")
    p._set_roi_field("scale", 2.0)
    assert p.undo_btn.isEnabled() and p.cfg.roi("clock").scale == 2.0
    p.undo()
    assert p.cfg.roi("clock").scale == 1.0 and p.cfg.roi("clock").unit == "s" and probe.params["probe"]["rois"][-1]["scale"] == 1.0
    p.undo()
    assert p.cfg.roi("clock").unit == "" and not p.undo_btn.isEnabled() and p.redo_btn.isEnabled()
    p.redo()
    p.redo()
    assert p.cfg.roi("clock").scale == 2.0 and p.cfg.roi("clock").unit == "s" and not p.redo_btn.isEnabled()
    p.undo()
    p._set_roi_field("scale", 3.0)
    assert not p.redo_btn.isEnabled()                                                            # (a new change ends the redo history)


def test_regions_are_added_duplicated_and_deleted_with_the_buttons_and_the_keyboard(app, ctx, probe):
    p = make_panel(app, ctx, probe, "define")
    n = len(p.cfg.rois)
    p._add_region()
    assert len(p.cfg.rois) == n + 1 and p.canvas.selected == p.cfg.rois[-1].id and p.view == "plane" and p.cfg.rois[-1].name == "Region"
    p._duplicate_region()
    assert len(p.cfg.rois) == n + 2 and p.cfg.rois[-1].name == "Region 2" and p.cfg.rois[-1].rect[0] > p.cfg.rois[-2].rect[0]
    assert len(probe.params["probe"]["rois"]) == n + 2
    QTest.keyClick(p.canvas, Qt.Key.Key_Delete)
    assert len(p.cfg.rois) == n + 1 and p.canvas.selected == ""
    p._select(p.cfg.rois[-1].id)
    p._delete_selected()
    assert len(p.cfg.rois) == n
    p.undo()
    assert len(p.cfg.rois) == n + 1


def test_a_region_is_drawn_moved_and_resized_with_the_mouse_on_the_straightened_view(app, ctx, probe):
    p = make_panel(app, ctx, probe, "define")
    p.set_view("plane")
    assert wait(app, lambda: p.canvas.view == "plane" and p.canvas.image is not None, widgets=[p])
    c = p.canvas
    n = len(p.cfg.rois)
    a, b = c._plane_to_view(0.05, 0.80), c._plane_to_view(0.25, 0.92)
    drag(app, c, a, b)
    assert len(p.cfg.rois) == n + 1
    new = p.cfg.rois[-1]
    assert abs(new.rect[0] - 0.05) < 0.02 and abs(new.rect[1] - 0.80) < 0.02 and abs(new.rect[2] - 0.20) < 0.03 and abs(new.rect[3] - 0.12) < 0.03 and c.selected == new.id
    assert probe.params["probe"]["rois"][-1]["rect"] == new.rect and new.decoder == "seven_segment"
    x0 = new.rect[0]
    mid = c._plane_to_view(new.rect[0] + new.rect[2] / 2, new.rect[1] + new.rect[3] / 2)
    drag(app, c, mid, (mid[0] + 60, mid[1] - 20))
    assert new.rect[0] > x0 + 0.02 and new.rect[1] < 0.80
    w0, h0 = new.rect[2], new.rect[3]
    corner = c._plane_to_view(new.rect[0] + new.rect[2], new.rect[1] + new.rect[3])                # (the bottom-right handle)
    drag(app, c, corner, (corner[0] + 40, corner[1] + 15))
    assert new.rect[2] > w0 + 0.01 and new.rect[3] > h0 and new.rect[0] + new.rect[2] <= 1.0
    far = c._plane_to_view(0.0, 0.0)
    drag(app, c, c._plane_to_view(new.rect[0] + new.rect[2], new.rect[1] + new.rect[3]), (far[0] - 400, far[1] - 400))          # (dragged far past the corner: stays in the plane, has a size)
    assert new.rect[2] >= canvas_mod.MIN_ROI and new.rect[3] >= canvas_mod.MIN_ROI and 0.0 <= new.rect[0] and new.rect[1] >= 0.0
    p.undo()
    p.undo()
    assert p.cfg.rois[-1].rect != new.rect
    empty = c._plane_to_view(0.5, 0.97)
    drag(app, c, empty, (empty[0] + 2, empty[1] + 2))                                              # (a click, not a rectangle)
    assert c.selected == ""


def test_the_corners_of_the_plane_are_dragged_on_the_camera_view(app, ctx, probe):
    p = make_panel(app, ctx, probe, "define")
    p.cfg.quad = None
    p._set_corners()
    assert p.view == "camera" and p.cfg.quad == panel_mod.DEFAULT_QUAD and probe.params["probe"]["quad"] == panel_mod.DEFAULT_QUAD
    pts = p.canvas._corner_points()
    start = (pts[0].x(), pts[0].y())
    drag(app, p.canvas, start, (start[0] + 30, start[1] + 20))
    assert p.cfg.quad[0][0] > panel_mod.DEFAULT_QUAD[0][0] and p.cfg.quad[0][1] > panel_mod.DEFAULT_QUAD[0][1] and p.cfg.quad[1] == panel_mod.DEFAULT_QUAD[1]
    assert probe.params["probe"]["quad"][0] == p.cfg.quad[0]
    before = [list(q) for q in p.cfg.quad]
    c1 = p.canvas._corner_points()[1]
    drag(app, p.canvas, (c1.x(), c1.y()), (pts[3].x(), pts[3].y() + 50))                             # (a corner dragged across the others: a bow tie is refused)
    assert p.cfg.quad == before and probe.params["probe"]["quad"] == before                          # (refused: the profile went back to the last good one)
    p.undo()
    p._whole_picture()
    assert p.cfg.quad is None and probe.params["probe"]["quad"] is None
    p.set_view("plane")
    assert wait(app, lambda: p.canvas.view == "plane", widgets=[p])
    p.plane_auto.setChecked(False)
    p.plane_w.setValue(500)
    p.plane_h.setValue(300)
    p._plane_edited()
    assert p.cfg.plane == [500, 300] and probe.params["probe"]["plane"] == [500, 300]
    p.plane_auto.setChecked(True)
    assert p.cfg.plane is None


def test_a_lamp_is_taught_from_the_card_and_a_refusal_is_explained(app, ctx, probe, monkeypatch):
    p = make_panel(app, ctx, probe, "define")
    p._select(p.cfg.roi("power_led").id)
    p._commit()
    p._set_roi_field("unit", "")
    warned = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning", staticmethod(lambda *a: warned.append(a[2])))
    p._teach({"state": "on", "color": "go"})
    stored = next(r for r in probe.params["probe"]["rois"] if r["name"] == "power_led")
    assert stored["params"]["level_on"] > 0.3 and "go" in stored["params"]["palette"] and not warned
    assert not p.undo_btn.isEnabled()                                                              # (the lesson is part of the profile now: no step to undo)
    p._select(p.cfg.roi("display").id)
    p._teach({"text": "1"})
    assert warned and "nothing to teach" in warned[0]
    ctx.manager.disconnect(probe.id)
    p._select(p.cfg.roi("power_led").id)
    p._teach({"state": "off"})
    assert "not connected" in warned[-1]


def test_a_profile_is_saved_and_loaded_from_the_card_menu(app, ctx, probe, tmp_path, monkeypatch):
    p = make_panel(app, ctx, probe, "define")
    path = str(tmp_path / "x.luxprobe.json")
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: (path, "")))
    p.save_profile()
    assert json.loads(open(path).read())["rois"][0]["name"] == "display"
    p._delete_region(p.cfg.roi("clock").id)
    monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileName", staticmethod(lambda *a, **k: (path, "")))
    p.load_profile()
    assert len(p.cfg.rois) == 7 and len(probe.params["probe"]["rois"]) == 7
    bad = tmp_path / "bad.json"
    bad.write_text("{}[")
    warned = []
    monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileName", staticmethod(lambda *a, **k: (str(bad), "")))
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning", staticmethod(lambda *a: warned.append(a[2])))
    p.load_profile()
    assert warned and "cannot read the profile" in warned[0] and len(p.cfg.rois) == 7
    shot = str(tmp_path / "shot.png")
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: (shot, "")))
    p.save_snapshot()
    assert QtGui.QImage(shot).width() == 640


def test_the_card_menu_has_the_device_freeze_and_the_files(app, ctx, probe):
    p = make_panel(app, ctx, probe, "run")
    menu = QtWidgets.QMenu()
    p.fill_card_menu(menu)
    texts = [a.text() for a in menu.actions() if a.text()]
    assert texts[0] == "Device" and "Freeze the picture" in texts and "Save profile…" in texts and "Load profile…" in texts and "Undo" in texts
    dev = menu.actions()[0].menu()
    assert [a.text() for a in dev.actions()] == ["LuxProbe #1"] and dev.actions()[0].isChecked()
    freeze = next(a for a in menu.actions() if a.text() == "Freeze the picture")
    seq = p.frame_seq
    freeze.setChecked(True)
    pump(app, 0.8, [p])
    assert p.frozen and p.frame_seq == seq
    freeze.setChecked(False)
    assert wait(app, lambda: p.frame_seq > seq, widgets=[p])


def test_the_card_remembers_its_probe_mode_and_view_and_follows_a_new_probe(app, ctx, probe):
    p = make_panel(app, ctx, probe, "run")
    p.set_view("plane")
    cfg = p.to_config()
    assert cfg["source"] == probe.id and cfg["mode"] == "run" and cfg["view"] == "plane" and cfg["pinned"] is False
    q = create_panel(ctx, "luxprobe", config=cfg)
    assert q.sid == probe.id and q.mode == "run" and q.view == "plane" and q.pinned
    r = create_panel(ctx, "luxprobe", config={"source": "no-such-probe"})
    assert r.sid == ""
    spec = SourceSpec.new(KIND_LUXPROBE, "LuxProbe #2", simulated=True)
    ctx.manager.add(spec)
    ctx.sources_changed.emit()
    assert r.sid == "" and r._pending == "no-such-probe"
    s = LuxProbePanel(ctx)
    assert s.sid in (probe.id, spec.id) and s.title.endswith("LuxProbe")
    s.cleanup()


def test_a_card_without_a_probe_or_a_picture_says_what_to_do(app, ctx):
    p = LuxProbePanel(ctx)
    p.resize(900, 600)
    p.show()
    p.refresh()
    assert p.sid == "" and "No LuxProbe yet" in p.canvas.message and p.mode == ""
    spec = SourceSpec.new(KIND_LUXPROBE, "L", simulated=True)
    ctx.manager.add(spec)
    ctx.sources_changed.emit()
    p.refresh()
    assert p.sid == spec.id and "Connect the LuxProbe" in p.canvas.message and p.status.text().startswith("not connected")
    assert p.canvas.grab().toImage().width() > 100


def test_a_change_made_by_a_script_reaches_the_open_card(app, ctx, probe):
    p = make_panel(app, ctx, probe, "define")
    profile = S.demo_config().to_dict()
    profile["rois"] = profile["rois"][:3]
    ctx.manager.luxprobe_command(probe.id, "set_config", profile)
    assert wait(app, lambda: len(p.cfg.rois) == 3 and p.region_list.count() == 3, widgets=[p])


def test_other_cards_do_not_adopt_the_probe(app, ctx, probe):
    from app.ui.panels.devicectl import DeviceControlPanel
    p = DeviceControlPanel(ctx)
    assert probe.id not in [p.combo.itemData(i) for i in range(p.combo.count())] and p.spec() is None                  # (its UART page would have rewritten the probe's settings)
    before = dict(probe.params)
    p.refresh()
    assert probe.params == before


def test_the_instruments_tab_gives_the_probe_its_card_and_a_chart(app, win, ctx, probe):
    tab = win.tabs.new_tab(preset="instruments")
    kinds = [p.panel_type for p in tab.panels()]
    assert "luxprobe" in kinds and "series" in kinds and "devicectl" not in kinds
    win._fill_tabs_menu()
    devices = next(a.menu() for a in win.menu_tabs.actions() if a.text() == "Device tabs")
    assert "LuxProbe #1" in [a.text() for a in devices.actions()]
    devices.actions()[[a.text() for a in devices.actions()].index("LuxProbe #1")].trigger()
    assert win.tabs.currentWidget().preset == "luxprobe"


def test_the_canvas_geometry_helpers():
    assert np.allclose(canvas_mod.handle_points([0.1, 0.2, 0.4, 0.2]), [(0.1, 0.2), (0.5, 0.2), (0.5, 0.4), (0.1, 0.4), (0.3, 0.2), (0.5, 0.3), (0.3, 0.4), (0.1, 0.3)])
    r = [0.2, 0.2, 0.4, 0.4]
    assert canvas_mod.resize_rect(r, 2, 0.9, 0.8) == pytest.approx([0.2, 0.2, 0.7, 0.6])
    assert canvas_mod.resize_rect(r, 0, 0.1, 0.0) == pytest.approx([0.1, 0.0, 0.5, 0.6])
    far = canvas_mod.resize_rect(r, 0, 5.0, 5.0)
    assert far[2] == pytest.approx(canvas_mod.MIN_ROI) and far[3] == pytest.approx(canvas_mod.MIN_ROI)
    assert canvas_mod.resize_rect(r, 4, 0.9, 0.05) == pytest.approx([0.2, 0.05, 0.4, 0.55])
    assert canvas_mod.resize_rect(r, 7, 0.1, 0.9)[0] == pytest.approx(0.1)
