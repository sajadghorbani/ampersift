"""Automation buttons: selectable text colour (automatic contrast by default) and the softer monospace font."""
import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtGui, QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.ui import automation as am  # noqa: E402
from app.ui import theme  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return get_app()


def test_default_text_colour_is_automatic_and_follows_the_button_colour(app):
    cfg = am.new_automation("x", "#ffd23f", "echo")
    assert cfg["text_color"] == "" and am.text_color_of(cfg) == "#0b1220"              # light button -> dark text
    cfg["color"] = "#0b1220"
    assert am.text_color_of(cfg) == "#ffffff"
    cfg["text_color"] = "#ff00aa"
    assert am.text_color_of(cfg) == "#ff00aa"                                         # a chosen colour always wins


def test_dialog_edits_the_text_colour_and_previews_it(app):
    d = am.AutomationDialog(None, am.new_automation("Flash", "#2f7bff", "west flash"))
    assert d.auto_text.isChecked() and d.result_cfg()["text_color"] == ""
    assert d._chosen_text_color() == "#ffffff" and "color:#ffffff" in d.preview.styleSheet()
    d._set_color("#ffd23f")                                                           # still automatic: black on yellow
    assert d.text_color.color == "#0b1220" and "color:#0b1220" in d.preview.styleSheet()
    d.auto_text.setChecked(False)
    d.text_color.color = "#ff0000"
    d.text_color._paint()
    d._refresh_preview()
    assert "color:#ff0000" in d.preview.styleSheet() and d.result_cfg()["text_color"] == "#ff0000"
    d.auto_text.setChecked(True)
    assert d.result_cfg()["text_color"] == "" and d.preview.text() == "Flash"
    d2 = am.AutomationDialog(None, dict(am.new_automation("A", "#2f7bff", "x"), text_color="#00ff00"))
    assert not d2.auto_text.isChecked() and d2.text_color.color == "#00ff00" and d2.result_cfg()["text_color"] == "#00ff00"
    d.caption.setText("")
    assert d.preview.text() == "Preview"


def test_button_uses_the_chosen_text_colour_and_it_persists(app, tmp_path, monkeypatch):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    w = MainWindow(ctx, restore_workspace=False)
    w.show()
    pump(app, 0.2)
    panel = w.sidebar.automation

    def fake_exec(self):
        self.caption.setText("Reset")
        self._set_color("#ff9f43")
        self.auto_text.setChecked(False)
        self.text_color.color = "#101010"
        self.command.setPlainText("echo")
        return QtWidgets.QDialog.DialogCode.Accepted
    monkeypatch.setattr(am.AutomationDialog, "exec", fake_exec)
    panel.add()
    cfg = panel.items()[0]
    assert cfg["text_color"] == "#101010"
    b = panel._buttons[cfg["id"]]
    assert "color:#101010" in b.styleSheet() and "background:#ff9f43" in b.styleSheet()
    ctx.save_settings()
    from app.config.settings import Settings
    s2 = Settings(ctx.settings.path)
    s2.load()
    assert s2.data["automations"][0]["text_color"] == "#101010"
    # a button saved before this option existed keeps its automatic colour
    old = {"id": "old1", "caption": "Old", "color": "#ffd23f", "command": "x", "shell": "bash"}
    b2 = am.AutomationButton(old)
    assert "color:#0b1220" in b2.styleSheet()
    w.close()


def test_monospace_font_is_the_softer_family_and_log_text_is_slightly_dimmer(app):
    f = theme.mono_font(9)
    assert f.families()[0] == "Cascadia Mono" and "Consolas" in f.families()           # fallbacks follow
    assert QtGui.QFontInfo(f).family() in ("Cascadia Mono", "Consolas", "JetBrains Mono", "Cascadia Code", "Courier New",
                                           "DejaVu Sans Mono", "Menlo", "SF Mono") or QtGui.QFontInfo(f).fixedPitch()
    assert f.pointSizeF() == pytest.approx(9 * 0.97) and f.weight() == QtGui.QFont.Weight.Normal
    assert f.letterSpacingType() == QtGui.QFont.SpacingType.PercentageSpacing and f.letterSpacing() == 101
    assert theme.MONO_TEXT != theme.TEXT and QtGui.QColor(theme.MONO_TEXT).lightness() < QtGui.QColor(theme.TEXT).lightness()


def test_swatches_keep_their_size_while_the_caption_is_typed(app):
    d = am.AutomationDialog(None, am.new_automation("", "#2f7bff", "echo"))
    d.show()
    pump(app, 0.2)
    swatches = d.text_color.findChildren(QtWidgets.QPushButton) + d.color.findChildren(QtWidgets.QPushButton)
    assert swatches and {(s.width(), s.height()) for s in swatches} == {(20, 20)}
    for text in ("e", "er", "erase chip"):
        d.caption.setText(text)
        pump(app, 0.1)
    assert {(s.width(), s.height()) for s in swatches} == {(20, 20)}
    d.close()


def test_a_success_mark_on_a_button_fades_and_a_failure_stays(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0)
    panel = am.AutomationPanel(ctx)
    ctx.settings.data["automations"] = [am.new_automation("ok", "#2f7bff", "echo"), am.new_automation("bad", "#ff5d73", "exit 1")]
    panel.rebuild()
    ok_id, bad_id = [c["id"] for c in panel.items()]
    panel._set_state(ok_id, "ok")
    panel._set_state(bad_id, "fail")
    panel._clear_ok(ok_id)
    panel._clear_ok(bad_id)
    assert panel._buttons[ok_id].state == "" and panel._buttons[bad_id].state == "fail"
    ctx.shutdown()
