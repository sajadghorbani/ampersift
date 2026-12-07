"""Colours are chosen with swatches / a hex field - Qt's colour dialog (white, truncated on this theme) is never opened."""
import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtCore, QtWidgets  # noqa: E402

from ui_harness import get_app, pump  # noqa: E402
from app.ui import automation as am  # noqa: E402
from app.ui.colorpick import SWATCHES, TEXT_SWATCHES, ColorPopup, SwatchPicker, normalize_hex  # noqa: E402
from app.ui.dialogs import ColorButton  # noqa: E402

Qt = QtCore.Qt


@pytest.fixture(scope="module")
def app():
    return get_app()


@pytest.fixture(autouse=True)
def no_qt_color_dialog(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("QColorDialog must not be used")
    monkeypatch.setattr(QtWidgets.QColorDialog, "getColor", staticmethod(boom))
    monkeypatch.setattr(QtWidgets.QColorDialog, "exec", boom)


def test_hex_normalisation():
    assert normalize_hex("#FFAA00") == "#ffaa00" and normalize_hex("ffaa00") == "#ffaa00" and normalize_hex(" #0b1220 ") == "#0b1220"
    for bad in ("", "#fff", "#12345", "#12345g", "red", "##123456", "#1234567"):
        assert normalize_hex(bad) is None


def test_swatch_picker_choose_by_click_by_hex_and_programmatically(app):
    p = SwatchPicker("#2f7bff", SWATCHES[:8])
    seen = []
    p.changed.connect(seen.append)
    assert len(p._sw) == 8 and p.hex.text() == "#2f7bff"
    p._sw[3].click()
    assert p.color == "#ff5d73" and seen == ["#ff5d73"] and p.hex.text() == "#ff5d73"
    assert [s.hex for s in p._sw if "#ffffff" in s.styleSheet().split("border:")[1][:20]] == ["#ff5d73"]       # the chosen one has the ring
    p.hex.setText("")
    p.hex.textEdited.emit("#123abc")
    assert p.color == "#123abc" and seen[-1] == "#123abc"
    p.hex.textEdited.emit("#12")                                    # incomplete: the colour stays, the field is not marked as an error
    assert p.color == "#123abc" and p.hex.styleSheet() != ""
    p.hex.textEdited.emit("#12zz12")
    assert p.color == "#123abc" and "border" in p.hex.styleSheet()
    n = len(seen)
    p.set_color("#000000")                                         # programmatic changes do not signal
    assert p.color == "#000000" and len(seen) == n


def test_color_button_opens_a_swatch_popup_that_fits_on_screen_and_picks(app):
    host = QtWidgets.QWidget()
    host.resize(300, 100)
    btn = ColorButton("#ff9f43")
    btn.setParent(host)
    host.show()
    btn.click()
    pop = btn._popup
    assert isinstance(pop, ColorPopup) and pop.isVisible()
    assert len(pop.swatches) == len(SWATCHES) == 24
    scr = host.screen().availableGeometry()
    assert scr.contains(pop.geometry())
    assert pop.width() == pop.sizeHint().width() >= 240 and pop.height() == pop.sizeHint().height()      # not squeezed by the window system
    pop.swatches[0].click()
    assert btn.color == "#2f7bff" and "#2f7bff" in btn.styleSheet() and not pop.isVisible()
    btn.click()
    btn._popup.hex.setText("#abcdef")
    btn._popup._hex_enter()
    assert btn.color == "#abcdef"
    btn.click()
    btn._popup.hex.setText("nope")
    btn._popup._hex_enter()
    assert btn.color == "#abcdef" and btn._popup.isVisible()       # an invalid entry keeps the popup open and the colour unchanged
    btn._popup.close()
    host.close()


def test_automation_dialog_colours_use_swatches_for_button_and_text_and_nothing_else(app):
    d = am.AutomationDialog(None, am.new_automation("Flash", "#2f7bff", "west flash"))
    assert isinstance(d.color, SwatchPicker) and isinstance(d.text_color, SwatchPicker)
    assert not d.findChildren(ColorButton)
    assert [s.hex for s in d.text_color._sw] == TEXT_SWATCHES and len(d.color._sw) == 16
    # button colour: click a swatch / type a hex
    d.color._sw[2].click()
    assert d.color.color == "#ff9f43" and "background:#ff9f43" in d.preview.styleSheet()
    d.color.hex.textEdited.emit("#112233")
    assert d.color.color == "#112233" and d.result_cfg()["color"] == "#112233"
    # text colour: automatic until a swatch is clicked
    assert d.auto_text.isChecked() and d.result_cfg()["text_color"] == ""
    d.text_color._sw[2].click()                                    # yellow
    assert not d.auto_text.isChecked() and d.result_cfg()["text_color"] == "#ffd23f" and "color:#ffd23f" in d.preview.styleSheet()
    d.text_color.hex.textEdited.emit("#00ff88")
    assert d.result_cfg()["text_color"] == "#00ff88"
    d.auto_text.setChecked(True)                                   # back to automatic: black or white for the new button colour
    assert d.result_cfg()["text_color"] == "" and d.text_color.color in ("#0b1220", "#ffffff")
    # an old configuration with a saved text colour opens with it selected
    d2 = am.AutomationDialog(None, dict(am.new_automation("A", "#2f7bff", "x"), text_color="#ff5d73"))
    assert not d2.auto_text.isChecked() and d2.text_color.color == "#ff5d73" and d2.result_cfg()["text_color"] == "#ff5d73"


def test_the_dialog_fits_its_rows_without_clipping(app):
    d = am.AutomationDialog(None, am.new_automation("Flash", "#2f7bff", "west flash"))
    d.show()
    pump(app, 0.3)
    for sp in (d.color, d.text_color):
        assert sp.sizeHint().width() <= sp.width() + 2 and sp.width() <= d.width()
        assert all(s.isVisible() for s in sp._sw) and sp.hex.isVisible()
    d.close()
