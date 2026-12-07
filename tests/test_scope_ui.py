"""The oscilloscope in the sidebar and the Device Control page: the Add menus, the settings dialog and its round trip into ScopeParams
(model, firmware, hints, recording, recovery; the saved acquisition settings are kept), the card (sub line, the channel readings kept for the tooltip, tooltip,
narrow widths, menu, removal, status-bar counter) and the control page (Run / Stop / Single / Force / Autoset, Calibrate asking first,
flash backup, MULTI mode, refusals, fitting a small card). Simulated scopes only; nothing here touches a USB device."""
import time

import numpy as np
import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.devices.assets import default_firmware  # noqa: E402
from app.devices.scope import DRIVER_HINT, FIRMWARE_HINT, FLASH_SIZE, INSTALL_HINT, ScopeFrame  # noqa: E402
from app.devices.specs import KIND_SCOPE, SCOPE_MODELS, ScopeParams, ScopeSettings, SourceSpec  # noqa: E402
from app.ui import workspace  # noqa: E402
from app.ui.dialogs import ScopeDialog, edit_source_dialog  # noqa: E402
from app.ui.icons import icon  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402
from app.ui.sidebar import DeviceCard, ScopeLabel, _si  # noqa: E402
from app.ui.workspace import PanelDock, create_panel  # noqa: E402

Accepted = QtWidgets.QDialog.DialogCode.Accepted
Yes = QtWidgets.QMessageBox.StandardButton.Yes
No = QtWidgets.QMessageBox.StandardButton.No
REAL, SIM = "Oscilloscope (OWON, Hantek, Tektronix DPO4034)…", "Simulated oscilloscope…"


@pytest.fixture(scope="module")
def app():
    return get_app()


@pytest.fixture
def win(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    w = MainWindow(ctx, restore_workspace=False)
    w.show()
    yield w
    w.ctx.manager.disconnect_all()
    w.close()


def wait_for(cond, timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        QtWidgets.QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.02)
    return False


def device_menu(win):
    btn = next(b for b in win.sidebar.body.findChildren(QtWidgets.QToolButton) if b.text() == "Add")
    return btn.menu()


def add_menu(win):
    acq = next(a.menu() for a in win.menubar.actions() if "Acquisition" in a.text())
    return next(a.menu() for a in acq.actions() if a.text() == "Add source")


def add_sim(win, monkeypatch, **params):
    """Add a simulated scope through the sidebar (dialog accepted unchanged)."""
    monkeypatch.setattr(ScopeDialog, "exec", lambda self: Accepted)
    spec = win.sidebar.add_source(KIND_SCOPE, True)
    assert spec is not None
    spec.params.update(params)
    return spec


def connect(win, spec):
    win.ctx.manager.connect(spec.id)
    assert wait_for(lambda: win.ctx.manager.snapshot()[spec.id].state.value == "running")
    assert wait_for(lambda: win.ctx.live.scopes.get(spec.id) is not None and win.ctx.live.scopes[spec.id].latest() is not None)


def card_of(win, spec):
    win.sidebar.update_status()
    return win.sidebar._cards[spec.id]


# ---------------------------------------------------------------------------------------------------------- menus
def test_both_add_menus_list_the_scope_entries_next_to_the_other_instruments(app, win):
    dev = [a.text() for a in device_menu(win).actions() if a.text()]
    assert dev.index("Climate chamber (Vötsch VT 4002)…") < dev.index(REAL) < dev.index("Otii Arc / Arc Pro…")
    assert dev.index("Simulated climate chamber…") < dev.index(SIM) < dev.index("Simulated Otii Arc…")
    assert dev.index(REAL) < dev.index("Simulated PPK2…") < dev.index(SIM)
    assert not any("Detect" in t and "scope" in t.lower() for t in dev)                      # no USB device is probed
    texts = [a.text() for a in add_menu(win).actions()]
    assert texts.index("Climate chamber (Vötsch VT 4002)…") < texts.index(REAL) < texts.index("Otii Arc / Arc Pro…")
    assert texts.index("Simulated climate chamber…") < texts.index(SIM) < texts.index("Simulated Otii Arc…")


def test_new_scope_sources_get_the_next_free_name_a_colour_and_nothing_is_connected(app, win, monkeypatch):
    seen = []
    monkeypatch.setattr(ScopeDialog, "exec", lambda self: (seen.append((self.spec.kind, self.spec.name, dict(self.spec.params),
                                                                       self.spec.simulated, self.firmware_row.isVisibleTo(self))), Accepted)[1])
    connected = []
    monkeypatch.setattr(win.ctx.manager, "connect", lambda sid: connected.append(sid))
    next(a for a in device_menu(win).actions() if a.text() == REAL).trigger()
    next(a for a in add_menu(win).actions() if a.text() == REAL).trigger()
    next(a for a in device_menu(win).actions() if a.text() == SIM).trigger()
    next(a for a in add_menu(win).actions() if a.text() == SIM).trigger()
    assert seen == [(KIND_SCOPE, "Scope #1", {}, False, True), (KIND_SCOPE, "Scope #2", {}, False, True),
                    (KIND_SCOPE, "Sim scope #1", {}, True, False), (KIND_SCOPE, "Sim scope #2", {}, True, False)]
    assert not connected
    specs = list(win.ctx.manager.specs.values())
    assert len(specs) == 4 and len({s.color for s in specs}) == 4 and all(s.color for s in specs)
    assert [s.simulated for s in specs] == [False, False, True, True]
    assert list(win.sidebar._cards) == [s.id for s in specs]
    assert not win.ctx.manager.workers                                                     # adding starts no worker


def test_cancelling_the_dialog_adds_nothing(app, win, monkeypatch):
    monkeypatch.setattr(ScopeDialog, "exec", lambda self: QtWidgets.QDialog.DialogCode.Rejected)
    assert win.sidebar.add_source(KIND_SCOPE, False) is None
    assert not win.ctx.manager.specs


def test_the_scope_icon_paints_and_differs_from_the_other_icons(app):
    names = ("scope", "chamber", "meter", "psu", "attenuator", "otii", "wave", "uart")
    imgs = {k: icon(k, "#ffd23f", 20).pixmap(20, 20).toImage() for k in names}
    assert any(imgs["scope"].pixelColor(x, y).alpha() > 0 for x in range(20) for y in range(20))
    for other in names[1:]:
        assert imgs["scope"] != imgs[other]


# ---------------------------------------------------------------------------------------------------------- dialog
def test_scope_dialog_defaults_come_from_scope_params_and_tooltips_carry_the_hints(app, win):
    d = ScopeDialog(win, SourceSpec.new(KIND_SCOPE, "Scope #1"))
    d.show()
    p = ScopeParams()
    assert d.model.currentData() == "vds1022" and [d.model.itemText(i) for i in range(d.model.count())] == [
        m["label"] for m in SCOPE_MODELS.values()]
    assert d.firmware.text() == default_firmware("owon") and d.fps.value() == p.fps and d.record.isChecked() and d.record_fps.value() == p.record_fps
    assert d.run_on_connect.isChecked() and d.stall.value() == p.stall_timeout_s
    assert d.auto_reconnect.isChecked() and not d.auto_connect.isChecked() and d.buttons.button(
        QtWidgets.QDialogButtonBox.StandardButton.Ok).isEnabled()
    assert not d.seed.isVisible()
    tip = d.model.toolTip()
    assert "40 V with a x1 probe" in tip and "400 V with a x1 probe" in tip and "isolated" in tip
    from app.devices.owon_native import DRIVER_HINT as NATIVE_HINT
    assert NATIVE_HINT in tip and INSTALL_HINT not in tip and d.form.labelForField(d.model).toolTip() == tip      # native USB is the default
    d.link.setCurrentIndex(d.link.findData("package"))
    tip = d.model.toolTip()
    assert INSTALL_HINT in tip and DRIVER_HINT in tip and d.form.labelForField(d.model).toolTip() == tip
    d.link.setCurrentIndex(d.link.findData("native"))
    assert FIRMWARE_HINT in d.firmware.toolTip() and FIRMWARE_HINT in d.browse.toolTip() and FIRMWARE_HINT in d.browse_dir.toolTip()
    assert "app/assets/firmware/owon" in FIRMWARE_HINT
    d.close()


def test_scope_dialog_round_trips_every_field_and_keeps_the_saved_settings(app, win):
    spec = SourceSpec.new(KIND_SCOPE, "Scope #1")
    saved = ScopeSettings().merge({"timebase_s": 1e-3, "trigger": {"level": 1.5}}).to_dict()
    spec.params = {"settings": saved}
    d = ScopeDialog(win, spec)
    d.show()
    d.name_edit.setText("Bench scope")
    d.color_btn.color = "#112233"
    d.model.setCurrentIndex(d.model.findData("vds1022i"))
    d.firmware.setText(r"C:\owon\fpga\VDS1022_FPGAV3.bin")
    d.fps.setValue(25.0)
    d.record.setChecked(False)
    assert not d.record_fps.isEnabled()
    d.record.setChecked(True)
    d.record_fps.setValue(2.5)
    d.run_on_connect.setChecked(False)
    d.stall.setValue(12)
    d.auto_reconnect.setChecked(False)
    d.auto_connect.setChecked(True)
    out = d.result_spec()
    assert out.params == ScopeParams(model="vds1022i", firmware=r"C:\owon\fpga\VDS1022_FPGAV3.bin", fps=25.0, record_frames=True,
                                     record_fps=2.5, stall_timeout_s=12.0, run_on_connect=False, settings=saved).to_dict()
    assert (out.name, out.color, out.auto_reconnect, out.auto_connect) == ("Bench scope", "#112233", False, True)
    d.close()
    again = ScopeDialog(win, out)
    again.show()
    assert again.name_edit.text() == "Bench scope" and again.color_btn.color == "#112233" and again.model.currentData() == "vds1022i"
    assert again.firmware.text() == r"C:\owon\fpga\VDS1022_FPGAV3.bin" and again.fps.value() == 25.0 and again.record_fps.value() == 2.5
    assert not again.run_on_connect.isChecked() and again.stall.value() == 12 and not again.auto_reconnect.isChecked()
    assert again.auto_connect.isChecked() and again.result_spec().params == out.params
    again.close()


def test_browse_buttons_fill_the_firmware_field_and_a_missing_path_is_marked(app, win, monkeypatch, tmp_path):
    fw = tmp_path / "VDS1022_FPGAV3.bin"
    fw.write_bytes(b"x")
    d = ScopeDialog(win, SourceSpec.new(KIND_SCOPE, "Scope #1"))
    d.show()
    monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileName", staticmethod(lambda *a, **k: (str(fw), "")))
    d.browse.click()
    assert d.firmware.text() == str(fw) and "does not exist" not in d.firmware.toolTip() and not d.firmware.styleSheet()
    monkeypatch.setattr(QtWidgets.QFileDialog, "getExistingDirectory", staticmethod(lambda *a, **k: str(tmp_path)))
    d.browse_dir.click()
    assert d.firmware.text() == str(tmp_path)
    monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileName", staticmethod(lambda *a, **k: ("", "")))
    d.browse.click()
    assert d.firmware.text() == str(tmp_path)                                              # cancelling keeps the field
    d.firmware.setText(str(tmp_path / "missing.bin"))
    assert "does not exist" in d.firmware.toolTip() and FIRMWARE_HINT in d.firmware.toolTip() and d.firmware.styleSheet()
    assert d.buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Ok).isEnabled()      # a hint, not a block
    d.firmware.setText("")
    assert not d.firmware.styleSheet()
    d.close()


def test_a_simulated_scope_dialog_asks_for_name_colour_and_seed_only(app, win):
    spec = SourceSpec.new(KIND_SCOPE, "Sim scope #1", simulated=True)
    spec.params = {"fps": 20.0, "settings": ScopeSettings().merge({"timebase_s": 2e-3}).to_dict()}
    d = ScopeDialog(win, spec)
    d.show()
    assert d.name_edit.isVisible() and d.color_btn.isVisible() and d.seed.isVisible()
    for w in (d.model, d.firmware_row, d.fps, d.record_row, d.run_on_connect, d.stall, d.auto_reconnect, d.auto_connect):
        assert not w.isVisible()
    d.name_edit.setText("Sim bench")
    out = d.result_spec()
    assert out.name == "Sim bench" and out.params == spec.params | ScopeParams(fps=20.0, settings=spec.params["settings"]).to_dict()
    assert not out.sim                                                                    # the default seed is not stored
    d.seed.setValue(7)
    assert d.result_spec().sim == {"seed": 7}
    d.close()


def test_edit_source_dialog_routes_the_scope_to_its_own_dialog(app, win, monkeypatch):
    seen = []
    monkeypatch.setattr(QtWidgets.QDialog, "exec", lambda self: (seen.append(type(self).__name__), Accepted)[1])
    for sim in (False, True):
        assert edit_source_dialog(win, SourceSpec.new(KIND_SCOPE, "x", simulated=sim)) is not None
    assert seen == ["ScopeDialog", "ScopeDialog"]


# ------------------------------------------------------------------------------------------------------- cards
def test_the_sub_line_shows_the_model_and_what_the_scope_is_doing(app, win):
    sub = win.sidebar._scope_sub
    real, sim = SourceSpec.new(KIND_SCOPE, "A"), SourceSpec.new(KIND_SCOPE, "B", simulated=True)
    iso = SourceSpec.new(KIND_SCOPE, "C", model="vds1022i")
    assert (sub(real, None), sub(sim, None), sub(iso, None)) == ("VDS1022", "VDS1022  ·  simulated", "VDS1022I")
    assert sub(real, {"run": "run", "fps": 12.04}) == "VDS1022  ·  Run 12 fps"
    assert sub(real, {"run": "run", "fps": 0.0}) == "VDS1022  ·  Run" and sub(real, {"run": "run", "fps": 0.4}) == "VDS1022  ·  Run 0.4 fps"
    assert sub(real, {"run": "stop"}) == "VDS1022  ·  Stop" and sub(real, {"run": "single"}) == "VDS1022  ·  Single"
    assert sub(iso, {"run": "run", "fps": 3.0, "roll": True}) == "VDS1022I  ·  Roll"
    assert sub(real, {"run": "stop", "roll": True}) == "VDS1022  ·  Stop"
    assert sub(real, {"run": "run", "fps": 5.0, "busy": True}) == "VDS1022  ·  Calibrating"
    mgr = win.ctx.manager
    specs = {"real": real, "sim": sim}
    for s in specs.values():
        mgr.add(s)
    win.ctx.sources_changed.emit()
    assert {k: win.sidebar._cards[s.id].sub.text() for k, s in specs.items()} == {"real": "VDS1022", "sim": "VDS1022  ·  simulated"}
    assert all(not win.sidebar._cards[s.id].run_state.isVisibleTo(win.sidebar) for s in specs.values())


def test_si_formatting_rounds_up_into_the_next_prefix():
    assert _si(999.6, "Hz") == "1.00 kHz" and _si(999.4, "Hz") == "999 Hz" and _si(1000.0, "Hz") == "1.00 kHz"
    assert _si(12.34, "Hz") == "12.3 Hz" and _si(2.5e6, "Hz") == "2.50 MHz" and _si(0.5, "Vpp") == "500 mVpp"
    assert _si(3.3, "Vpp") == "3.30 Vpp" and _si(0.0, "Vpp") == "0 Vpp" and _si(150e3, "Hz") == "150 kHz"


def test_the_simulated_scope_card_shows_its_state_and_keeps_the_channel_readings_for_the_tooltip(app, win, monkeypatch):
    mgr = win.ctx.manager
    spec = add_sim(win, monkeypatch, fps=30.0)
    assert spec.name == "Sim scope #1"
    card = win.sidebar._cards[spec.id]
    assert card.value.text() == "idle" and not card.run_state.isVisibleTo(win.sidebar)
    connect(win, spec)
    assert wait_for(lambda: (win.sidebar.update_status(), "Run" in card.sub.text())[1])
    assert card.sub.text().startswith("VDS1022  ·  Run")
    assert card.value.text() == "" and not card.run_state.isVisibleTo(win.sidebar)                 # (no "CH1 1.00 kHz" / "CH2 off" on the card)
    tip = card.toolTip()
    assert "State: running" in tip and "frames/s" in tip and "Device: Simulated OWON VDS1022" in tip
    assert "Highest input voltage: 40 V with a x1 probe" in tip and "CH1 " in tip and "CH2 " in tip
    mgr.scope_command(spec.id, "stop")
    assert wait_for(lambda: (win.sidebar.update_status(), card.sub.text() == "VDS1022  ·  Stop")[1])
    mgr.scope_command(spec.id, "single")
    assert wait_for(lambda: (win.sidebar.update_status(), card.sub.text() == "VDS1022  ·  Stop")[1] and mgr.scope_state(spec.id)["frames"] > 0)
    mgr.disconnect(spec.id)
    assert wait_for(lambda: mgr.snapshot()[spec.id].state.value != "running")
    win.sidebar.update_status()
    assert not card.run_state.isVisibleTo(win.sidebar) and not card.value.text().startswith("CH1")
    assert card.value.text() in ("idle", "stopping", "error") and card.sub.text() == "VDS1022  ·  simulated"


def test_a_signal_without_a_frequency_shows_its_peak_to_peak_and_a_missing_channel_says_off(app, win, monkeypatch):
    spec = add_sim(win, monkeypatch)
    ramp = np.linspace(0.0, 3.3, 5000, dtype=np.float32)
    frame = ScopeFrame(t_ns=1, sample_rate=1e6, trigger_index=2500, channels={"CH1": ramp}, seq=5)

    class Store:
        def latest(self):
            return frame
    monkeypatch.setattr(win.ctx.live, "scopes", {spec.id: Store()})
    assert win.sidebar._scope_lines(spec.id) == ("CH1 3.30 Vpp", "CH2 off")
    frame.channels["CH2"] = np.full(5000, 1.0, dtype=np.float32)
    frame.seq = 6
    assert win.sidebar._scope_lines(spec.id) == ("CH1 3.30 Vpp", "CH2 0 Vpp")
    monkeypatch.setattr(win.ctx.live, "scopes", {})
    frame.seq = 7
    assert win.sidebar._scope_lines(spec.id) == ("CH1 —", "CH2 —")


@pytest.mark.parametrize("width", [236, 250, 340])
def test_the_card_is_shortened_not_clipped_in_the_narrow_and_wide_sidebar(app, win, monkeypatch, width):
    sb = win.sidebar
    spec = add_sim(win, monkeypatch)
    card = sb._cards[spec.id]
    card.value.setText("CH1 123 kHz")
    card.set_second_line("CH2 1.80 Vpp")
    card.sub.setText("VDS1022I  ·  Run 12 fps")
    sb.setFixedWidth(width)
    for _ in range(6):
        QtWidgets.QApplication.processEvents()
    assert card.width() <= sb.width()
    for w in (card.name, card.sub, card.value, card.run_state):
        assert w.width() > 8
    assert card.menu_btn.geometry().right() <= card.rect().right()
    assert card.value.geometry().right() < card.menu_btn.geometry().left()
    assert card.name.width() >= 45 and card.sub.width() >= 45
    assert card.value.text() == "CH1 123 kHz" and card.run_state.text() == "CH2 1.80 Vpp"      # the full text stays available
    shown = [QtWidgets.QLabel.text(w) for w in (card.value, card.run_state)]
    for w, text in zip((card.value, card.run_state), shown):
        assert w.fontMetrics().horizontalAdvance(text) <= w.width()
    assert shown[0].startswith("CH") == shown[1].startswith("CH")                           # both lines use the same spelling
    assert QtWidgets.QLabel.text(card.sub) in ("VDS1022I  ·  Run 12 fps", "Run 12 fps") or card.sub.width() < 90
    if width >= 340:
        assert shown == ["CH1 123 kHz", "CH2 1.80 Vpp"]


def test_scope_label_spellings_go_from_full_to_tight_to_bare(app):
    a, b = ScopeLabel(""), ScopeLabel("")
    a.peer, b.peer = b, a
    host = QtWidgets.QWidget()
    for w in (a, b):
        w.setParent(host)
    a.setText("CH1 1.00 kHz")
    b.setText("CH2 1.80 Vpp")
    assert a._spellings() == ("CH1 1.00 kHz", "CH1 1.00kHz", "1.00kHz")
    assert b._spellings() == ("CH2 1.80 Vpp", "CH2 1.80Vpp", "1.80Vpp")
    fm = a.fontMetrics()
    wide = [max(fm.horizontalAdvance(s[k]) for s in (a._spellings(), b._spellings())) for k in range(3)]
    assert wide[0] > wide[1] > wide[2]
    for k, room in enumerate(w + 2 for w in wide):
        a.setGeometry(0, 0, room, 20)
        b.setGeometry(0, 20, room, 20)
        a._apply()
        b._apply()
        assert QtWidgets.QLabel.text(a) == a._spellings()[k] and QtWidgets.QLabel.text(b) == b._spellings()[k], (k, room)
    host.close()


def test_card_menu_opens_the_oscilloscope_edits_and_removes_a_scope_and_it_counts_as_an_instrument(app, win, monkeypatch):
    sb, mgr = win.sidebar, win.ctx.manager
    spec = add_sim(win, monkeypatch)
    win._update_status_bar()
    assert win.cnt_inst.text() == "1 instrument" and win.cnt_ppk.text() == "0 PPK2 devices" and win.cnt_uart.text() == "0 UART sources"
    offered, choice = [], {"name": "Open Oscilloscope"}

    def fake_exec(self, *_a):
        acts = [a for a in self.actions() if a.text()]
        offered[:] = [a.text() for a in acts]
        next(a for a in acts if a.text() == choice["name"]).trigger()
    monkeypatch.setattr(QtWidgets.QMenu, "exec", fake_exec)
    opened = []
    monkeypatch.setattr(sb, "open_scope", lambda sid: opened.append(sid))
    sb._menu(spec.id, win.pos())
    assert offered == ["Connect", "Disconnect", "Reconnect", "Open Oscilloscope", "Settings…", "Remove"]
    assert opened == [spec.id]

    def edit(self):
        assert isinstance(self, ScopeDialog)
        self.name_edit.setText("Scope A")
        self.color_btn.color = "#112233"
        return Accepted
    monkeypatch.setattr(ScopeDialog, "exec", edit)
    choice["name"] = "Settings…"
    sb._menu(spec.id, win.pos())
    assert mgr.specs[spec.id].name == "Scope A" and mgr.specs[spec.id].color == "#112233" and sb._cards[spec.id].name.text() == "Scope A"
    assert mgr.specs[spec.id].simulated

    monkeypatch.setattr(QtWidgets.QMessageBox, "question", lambda *a, **k: Yes)
    choice["name"] = "Remove"
    sb._menu(spec.id, win.pos())
    assert spec.id not in mgr.specs and spec.id not in sb._cards
    win._update_status_bar()
    assert win.cnt_inst.text() == "0 instruments"


def test_open_oscilloscope_uses_the_tab_preset_when_it_exists_and_never_raises(app, win, monkeypatch):
    sb = win.sidebar
    spec = add_sim(win, monkeypatch)
    said = []
    win.ctx.status_message.connect(said.append)
    monkeypatch.setattr(workspace, "TAB_PRESETS", [p for p in workspace.TAB_PRESETS if p != "scope"])
    sb.open_scope(spec.id)                                                                # no preset registered: a message, no exception
    assert said and "Oscilloscope" in said[-1]
    monkeypatch.setattr(workspace, "TAB_PRESETS", list(workspace.TAB_PRESETS) + ["scope"])
    calls = []
    monkeypatch.setattr(win.tabs, "open_preset", lambda preset, source=None: calls.append((preset, source)))
    sb.open_scope(spec.id)
    assert calls == [("scope", spec.id)]
    calls.clear()
    monkeypatch.setattr(win.tabs, "open_preset", lambda preset: calls.append(preset))
    sb.open_scope(spec.id)
    assert calls == ["scope"]
    said.clear()
    monkeypatch.setattr(win.tabs, "open_preset", lambda *a: 1 / 0)
    sb.open_scope(spec.id)
    assert said and "Cannot open the Oscilloscope" in said[-1]


def test_editing_a_real_scope_through_its_card_keeps_its_settings(app, win, monkeypatch):
    sb, mgr = win.sidebar, win.ctx.manager
    saved = ScopeSettings().merge({"timebase_s": 2e-3}).to_dict()
    spec = mgr.add(SourceSpec.new(KIND_SCOPE, "Scope", firmware=r"C:\fw", settings=saved))
    win.ctx.sources_changed.emit()

    def edit(self):
        assert self.firmware.text() == r"C:\fw"
        self.model.setCurrentIndex(self.model.findData("vds1022i"))
        return Accepted
    monkeypatch.setattr(ScopeDialog, "exec", edit)
    sb._select(spec.id)
    sb.configure_selected()
    p = mgr.specs[spec.id].scope()
    assert (p.model, p.firmware, p.settings) == ("vds1022i", r"C:\fw", saved)
    assert sb._cards[spec.id].sub.text() == "VDS1022I"


def test_device_card_class_still_builds_every_other_kind(app):
    card = DeviceCard("x", "Name", "#ffd23f", KIND_SCOPE, "VDS1022")
    assert isinstance(card.value, ScopeLabel) and isinstance(card.run_state, ScopeLabel) and card.value.peer is card.run_state


# ------------------------------------------------------------------------------------------------------ control page
def scope_spec(name="Scope", **kw):
    return SourceSpec.new(KIND_SCOPE, name, simulated=True, fps=30.0, **kw)


@pytest.fixture
def rig(app, tmp_path):
    """A context with one simulated scope (not connected yet) and a Device Control card on it."""
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    sid = ctx.manager.add(scope_spec()).id
    ctx.sources_changed.emit()
    p = create_panel(ctx, "devicectl")
    p.resize(420, 340)
    p.show()
    pump(app, 0.3, [p])
    yield ctx, p, sid
    ctx.manager.disconnect_all()
    p.cleanup()
    p.deleteLater()
    ctx.shutdown()


def wait(app, cond, panel=None, seconds=8.0):
    end = time.time() + seconds
    while time.time() < end:
        if panel is not None:
            panel.refresh()
        app.processEvents()
        if cond():
            return True
        time.sleep(0.03)
    return False


def connect_panel(app, ctx, p, sid):
    ctx.manager.connect(sid)
    assert wait(app, lambda: ctx.manager.snapshot()[sid].state.value == "running" and ctx.manager.scope_state(sid)["frames"] > 0, p)
    assert wait(app, lambda: p.s_run.isEnabled() and p.s_pill.text() != "--", p)


def ask_log(monkeypatch, answer=Yes):
    calls = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "question",
                        staticmethod(lambda parent, title, text, *a, **k: calls.append((title, text)) or answer))
    return calls


def labels(ctx, sid):
    return [e.label for e in ctx.live.events.all() if e.source_id == sid]


def test_the_scope_page_is_built_and_disabled_until_connected(app, rig):
    ctx, p, sid = rig
    assert p.stack.currentIndex() == 7 and p.title == "Scope - Control" and p.port_lbl.text() == "simulated"
    buttons = (p.s_run, p.s_stop, p.s_single, p.s_force, p.s_autoset, p.s_calibrate, p.s_flash, p.s_multi)
    assert not any(w.isEnabled() for w in buttons) and p.s_open.isEnabled()
    for w in buttons:
        assert "Start the instrument to change this." in w.toolTip(), w
    assert p.s_pill.text() == "--" and p.s_live.text() == "" and p.s_multi.currentData() == "trigger_out"
    assert "OWON VDS1022: highest input voltage 40 V with a x1 probe." == p.s_note.text()
    connect_panel(app, ctx, p, sid)
    assert all(w.isEnabled() for w in buttons) and all("Start the instrument" not in w.toolTip() for w in buttons)
    assert p.s_pill.text() in ("Trig'd", "Auto") and "Sa/s" in p.s_live.text()
    assert wait(app, lambda: "fps" in p.s_live.text(), p)
    assert ctx.manager.scope_state(sid)["run"] == "run" and labels(ctx, sid) == []         # connecting sent no command


def test_the_note_names_the_isolated_model_and_its_limit(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    ctx.manager.add(scope_spec("Iso", model="vds1022i"))
    ctx.sources_changed.emit()
    p = create_panel(ctx, "devicectl")
    p.show()
    pump(app, 0.2, [p])
    assert p.s_note.text() == "OWON VDS1022I: isolated inputs, highest input voltage 400 V with a x1 probe."
    p.cleanup()
    ctx.shutdown()


def press(app, p, button):
    """Click a page button once it is usable (a command in flight disables them all)."""
    assert wait(app, lambda: button.isEnabled(), p)
    button.click()


def test_run_stop_single_and_force_reach_the_scope(app, rig):
    ctx, p, sid = rig
    connect_panel(app, ctx, p, sid)
    press(app, p, p.s_stop)
    assert wait(app, lambda: ctx.manager.scope_state(sid)["run"] == "stop" and p.s_pill.text() == "Stop", p)
    press(app, p, p.s_run)
    assert wait(app, lambda: ctx.manager.scope_state(sid)["run"] == "run", p)
    press(app, p, p.s_stop)
    assert wait(app, lambda: ctx.manager.scope_state(sid)["run"] == "stop", p)
    before = ctx.manager.scope_state(sid)["frames"]
    press(app, p, p.s_single)
    assert wait(app, lambda: ctx.manager.scope_state(sid)["frames"] > before, p)
    assert wait(app, lambda: ctx.manager.scope_state(sid)["run"] == "stop", p)
    press(app, p, p.s_force)
    assert wait(app, lambda: p.s_force.isEnabled() and not p._s_busy, p)
    assert p.s_status.text() == ""
    assert labels(ctx, sid) == ["Stop", "Run", "Stop", "Single"]


def test_autoset_changes_the_scope_settings_and_is_an_event(app, rig):
    ctx, p, sid = rig
    connect_panel(app, ctx, p, sid)
    ctx.manager.scope_command(sid, "set_settings", {"timebase_s": 0.1})
    assert ctx.manager.scope_state(sid)["settings"]["timebase_s"] == 0.1
    press(app, p, p.s_autoset)
    assert wait(app, lambda: "Autoset" in labels(ctx, sid), p)
    assert wait(app, lambda: p.s_autoset.isEnabled() and not p._s_busy, p)
    assert ctx.manager.scope_state(sid)["settings"]["timebase_s"] < 0.1                     # the simulated scope fits the 1 kHz signal
    assert p.s_status.text() == ""


def test_calibrate_asks_first_and_names_the_probes(app, rig, monkeypatch):
    ctx, p, sid = rig
    connect_panel(app, ctx, p, sid)
    calls = ask_log(monkeypatch, No)
    press(app, p, p.s_calibrate)
    pump(app, 0.4, [p])
    assert len(calls) == 1 and "Disconnect the probes before calibrating." in calls[0][1] and "Scope" in calls[0][1]
    assert "Calibrated" not in labels(ctx, sid) and not p._s_busy                         # declined: nothing happened
    calls = ask_log(monkeypatch, Yes)
    press(app, p, p.s_calibrate)
    assert wait(app, lambda: "Calibrated" in labels(ctx, sid), p)
    assert len(calls) == 1 and wait(app, lambda: p.s_calibrate.isEnabled() and not p._s_busy, p)
    assert wait(app, lambda: "Calibration finished" in p.s_status.text(), p)


def test_the_flash_backup_is_written_to_the_chosen_file_and_nothing_is_written_back(app, rig, monkeypatch, tmp_path):
    ctx, p, sid = rig
    connect_panel(app, ctx, p, sid)
    target = tmp_path / "flash.bin"
    shown = []
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName",
                        staticmethod(lambda parent, title, start, flt, *a, **k: (shown.append((title, start)), (str(target), ""))[1]))
    press(app, p, p.s_flash)
    assert wait(app, lambda: target.exists() and p.s_flash.isEnabled() and not p._s_busy, p)
    assert shown == [("Save flash backup", "Scope-flash.bin")]
    data = target.read_bytes()
    assert len(data) == FLASH_SIZE and data.startswith(b"\xaa\x55")
    assert wait(app, lambda: "Flash backup saved: flash.bin (2,002 bytes)" in p.s_status.text(), p)
    calls = [c[0] for c in ctx.manager.workers[sid].transport.calls]
    assert "read_flash" in calls and not any("write" in c or "sync" in c for c in calls)
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: ("", "")))
    target.unlink()
    p.s_flash.click()                                                                       # cancelled: no file, no command
    pump(app, 0.3, [p])
    assert not target.exists() and not p._s_busy


def test_the_multi_mode_combo_sends_the_mode_and_follows_the_scope(app, rig):
    ctx, p, sid = rig
    connect_panel(app, ctx, p, sid)
    assert [p.s_multi.itemData(i) for i in range(p.s_multi.count())] == ["trigger_out", "trigger_in", "out_low", "out_high"]
    p.s_multi.setCurrentIndex(p.s_multi.findData("out_high"))
    assert wait(app, lambda: ctx.manager.scope_state(sid)["settings"]["multi"] == "out_high", p)
    assert "MULTI high" in labels(ctx, sid)
    ctx.manager.scope_command(sid, "set_multi", "out_low")                                  # changed elsewhere
    assert wait(app, lambda: p.s_multi.currentData() == "out_low", p)
    assert ctx.manager.scope_state(sid)["settings"]["multi"] == "out_low" and p.s_status.text() == ""


def test_a_usbscope50_page_offers_its_reference_output_instead_of_a_multi_port(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    ctx.manager.add(SourceSpec.new(KIND_SCOPE, "Elan", model="usbscope50"))
    ctx.sources_changed.emit()
    p = create_panel(ctx, "devicectl")
    p.resize(420, 340)
    p.show()
    pump(app, 0.3, [p])
    assert [p.s_multi.itemData(i) for i in range(p.s_multi.count())] == ["comp_off", "comp_on"]
    assert p.s_multi_lbl.text() == "Reference output" and not p.s_multi.isHidden()
    assert p.s_multi.currentData() == "comp_off" and "1 kHz" in p.s_multi.itemText(1)
    p.cleanup()
    ctx.shutdown()


def test_the_status_line_follows_the_scope_and_a_stopped_scope_says_so(app, rig):
    ctx, p, sid = rig
    connect_panel(app, ctx, p, sid)
    ctx.manager.scope_command(sid, "stop")
    assert wait(app, lambda: p.s_pill.text() == "Stop" and "fps" not in p.s_live.text().replace("0.0 fps", ""), p)
    assert "Sa/s" in p.s_live.text()
    ctx.manager.scope_command(sid, "run")
    assert wait(app, lambda: p.s_pill.text() in ("Trig'd", "Auto") and "fps" in p.s_live.text(), p)


def test_refused_commands_show_message_and_hint_in_the_status_line(app, rig, monkeypatch):
    ctx, p, sid = rig
    connect_panel(app, ctx, p, sid)
    boxes = []
    for name in ("warning", "critical", "information"):
        monkeypatch.setattr(QtWidgets.QMessageBox, name, staticmethod(lambda *a, **k: boxes.append(a) or Yes))
    ctx.manager.disconnect(sid)                                                             # the command reaches a scope that is not connected
    p._connected = True
    p._scope_command("run")
    assert wait(app, lambda: "not connected" in p.s_status.text(), p)
    assert "Connect the oscilloscope first." in p.s_status.text() and p.s_status.styleSheet().count("color") == 1
    assert not p._s_busy and not boxes
    p._connected = False
    p._message = ("", 0.0)
    p._scope_command("run")                                                                 # not connected as far as the page knows: ignored
    pump(app, 0.3, [p])
    assert p.s_status.text() == ""


def test_the_page_fits_a_small_card_and_the_info_tab_lists_the_device(app, rig):
    ctx, p, sid = rig
    connect_panel(app, ctx, p, sid)
    dock = PanelDock(p)
    dock.resize(420, 340)
    dock.show()
    pump(app, 0.5, [p])
    bar = p.findChildren(QtWidgets.QScrollArea)[0].verticalScrollBar()
    assert not bar.isVisible(), bar.maximum()
    for w in p.stack.currentWidget().findChildren(QtWidgets.QWidget):
        if w.isVisible() and isinstance(w, (QtWidgets.QPushButton, QtWidgets.QComboBox)):
            assert w.height() >= w.minimumSizeHint().height() - 1, w
    p.s_status.setText("x")
    for _ in range(60):
        p.refresh()
        time.sleep(0.02)
        app.processEvents()
    text = p.info.toPlainText()
    assert "oscilloscope (simulated)" in text and "frames/s" in text and "max input" in text and "40 V" in text, text
    assert "device" in text and "serial" in text and "firmware" in text, text
    dock.close()


def test_open_oscilloscope_goes_through_the_sidebar(app, rig, monkeypatch):
    ctx, p, sid = rig
    opened = []

    class Window:
        sidebar = type("S", (), {"open_scope": staticmethod(lambda s: opened.append(s))})

    monkeypatch.setattr(p, "window", lambda: Window)
    p.s_open.click()
    assert opened == [sid]
    said = []
    ctx.status_message.connect(said.append)
    monkeypatch.setattr(p, "window", lambda: p)
    p.s_open.click()
    assert opened == [sid] and said


def test_start_stop_connection_and_config_work_for_the_scope(app, rig, monkeypatch):
    ctx, p, sid = rig
    p.b_start.click()
    assert wait(app, lambda: ctx.manager.snapshot()[sid].state.value == "running" and p.s_run.isEnabled(), p)
    p.b_stop.click()
    assert wait(app, lambda: ctx.manager.snapshot()[sid].state.value != "running" and not p.s_run.isEnabled(), p)
    assert p.s_pill.text() == "--"
    seen = []
    monkeypatch.setattr(QtWidgets.QDialog, "exec", lambda self: (seen.append(type(self).__name__), QtWidgets.QDialog.DialogCode.Rejected)[1])
    p.b_cfg.click()
    assert seen == ["ScopeDialog"]
