"""A chart shows the devices chosen in its card menu, and each line's colour / width / style is editable from the legend."""
import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtCore, QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.ui import trace_style  # noqa: E402
from app.ui.workspace import create_panel  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return get_app()


@pytest.fixture
def chart(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=2, n_uart=0, connect=True)
    ch = create_panel(ctx, "power_chart")
    ch.resize(900, 400)
    ch.show()
    pump(app, 1.0, [ch])
    yield ch
    ch.cleanup()
    ctx.shutdown()


def entries(menu):
    return {a.text(): a for a in menu.actions()}


def test_card_menu_chooses_which_devices_a_chart_shows(app, chart):
    menu = QtWidgets.QMenu()
    chart.fill_card_menu(menu)
    top = entries(menu)
    assert "Devices shown" in top and "Line colour and style" in top
    devices = entries(top["Devices shown"].menu())
    names = [chart.ctx.source_name(r) for r in chart.traces]
    assert len(names) == 2 and all(devices[n].isChecked() for n in names)
    devices[names[1]].setChecked(False)                               # hide the second device in this chart
    assert [chart.ctx.source_name(r) for r in chart.traces] == [names[0]]
    assert len(chart.legend.findChildren(QtWidgets.QLabel)) == 1
    again = QtWidgets.QMenu()
    chart.fill_card_menu(again)
    assert len(entries(entries(again)["Line colour and style"].menu())) == 1


def test_a_trace_can_be_recoloured_restyled_and_the_style_is_saved(app, chart):
    ref = chart.traces[0]
    device_color = chart.ctx.source_color(ref)
    chart.set_trace_style(ref, {"color": "#ff0000", "width": 3.0, "dash": "dash", "band": False})
    mean, band = chart._items[ref]["mean"], chart._items[ref]["band"]
    assert mean.opts["pen"].color().name() == "#ff0000" and mean.opts["pen"].widthF() == 3.0
    assert mean.opts["pen"].style() == QtCore.Qt.PenStyle.DashLine and not band.isVisible()
    assert "#ff0000" in chart.legend.findChildren(QtWidgets.QPushButton)[0].styleSheet()
    cfg = chart.to_config()
    other = create_panel(chart.ctx, "power_chart")
    other.apply_config(cfg)
    assert other._style(ref) == {"color": "#ff0000", "width": 3.0, "dash": "dash", "band": False}
    other.cleanup()
    chart.set_trace_style(ref, {"color": device_color, "width": 1.3, "dash": "solid", "band": True})
    assert "color" not in chart.trace_styles[chart._style_key(ref)]       # the device colour is the default, not an override
    assert chart._color(ref) == device_color


def test_clicking_a_legend_square_opens_the_style_dialog_and_cancel_restores(app, chart, monkeypatch):
    ref = chart.traces[0]
    before = chart._style(ref)
    seen = {}

    def fake_exec(self):
        seen["dialog"] = self
        self.line_width.setValue(4.0)                                      # edits show at once ...
        seen["width_while_open"] = chart._style(ref)["width"]
        self.dash.setCurrentIndex(self.dash.findData("dot"))
        self._cancel()                                                # ... and Cancel puts the old style back
        return 0
    monkeypatch.setattr(trace_style.TraceStyleDialog, "exec", fake_exec)
    chart.legend.findChildren(QtWidgets.QPushButton)[0].click()
    assert isinstance(seen["dialog"], trace_style.TraceStyleDialog) and seen["width_while_open"] == 4.0
    assert chart._style(ref) == before


def test_the_legend_is_visible_and_the_real_dialog_opens(app, chart):
    pump(app, 0.3, [chart])
    assert chart.legend.width() > 40 and chart.legend.height() > 8 and chart.legend.x() + chart.legend.width() <= chart.glw.width()
    ref = chart.traces[0]
    dlg = trace_style.TraceStyleDialog(chart, "PPK A", chart._style(ref), chart.ctx.source_color(ref))
    dlg.show()
    pump(app, 0.2)
    assert dlg.isVisible() and dlg.line_width.value() == pytest.approx(1.3)
    dlg.line_width.setValue(2.0)
    dlg.dash.setCurrentIndex(dlg.dash.findData("dashdot"))
    assert dlg.values() == {"color": chart._style(ref)["color"], "width": 2.0, "dash": "dashdot", "band": True}
    dlg.close()
