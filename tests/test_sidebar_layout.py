"""The sidebar: Devices, Logs and Automation share one header style with an Add button; the divider between the device
list and the automation buttons is thin."""
import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return get_app()


@pytest.fixture
def win(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0)
    w = MainWindow(ctx, restore_workspace=False)
    w.resize(1500, 900)
    w.show()
    pump(app, 0.5, [w.tabs])
    yield w
    w.close()
    ctx.shutdown()


def labels(widget):
    return [l.text() for l in widget.findChildren(QtWidgets.QLabel)]


def test_sections_are_named_devices_logs_and_automation_each_with_an_add_button(app, win):
    sb = win.sidebar
    names = labels(sb.body)
    assert "Devices" in names and "Logs" in names
    assert "PPK2 Devices" not in names and "UART Connections" not in names
    assert [b.text() for b in sb.body.findChildren(QtWidgets.QToolButton) if b.text()] == ["Add", "Add"]
    assert "Automation" in labels(sb.automation)
    assert [b.text() for b in sb.automation.findChildren(QtWidgets.QToolButton) if b.text()] == ["Add"]
    assert not any(b.text() == "Detect" for b in sb.findChildren(QtWidgets.QToolButton))


def test_there_is_no_header_above_the_first_section_and_the_divider_is_thin(app, win):
    sb = win.sidebar
    first = sb.split.widget(0)
    titles = [l for l in first.findChildren(QtWidgets.QLabel) if l.text() == "Devices"]
    assert len(titles) == 1 and titles[0].property("dim")                  # the one "Devices" is the section header, not a title
    assert sb.split.handleWidth() <= 5


def test_the_add_buttons_offer_detect_by_hand_and_simulated_entries(app, win):
    sb = win.sidebar
    devices_btn, logs_btn = [b for b in sb.body.findChildren(QtWidgets.QToolButton) if b.text() == "Add"]
    dev = [a.text() for a in devices_btn.menu().actions() if a.text()]
    log = [a.text() for a in logs_btn.menu().actions() if a.text()]
    assert dev == ["Detect PPK2 devices…", "PPK2 (enter the port)…", "Multimeter (OWON, Keithley)…", "Power supply (OWON, Korad, East Tester)…",
                   "RF attenuator (Mini-Circuits RC4DAT / RC8DAT)…",
                   "Climate chamber (Vötsch VT 4002)…", "Oscilloscope (OWON, Hantek, Tektronix DPO4034)…", "Function generator (UNI-T UTG932E)…", "LuxProbe (camera)…", "Otii Arc / Arc Pro…",
                   "Simulated PPK2…", "Simulated multimeter…",
                   "Simulated power supply…", "Simulated RF attenuator…", "Simulated climate chamber…", "Simulated oscilloscope…",
                   "Simulated function generator…", "Simulated LuxProbe…", "Simulated Otii Arc…"]
    assert log == ["Detect UART ports…", "UART (enter the port)…", "Simulated UART…"]
    auto_btn = next(b for b in sb.automation.findChildren(QtWidgets.QToolButton) if b.text() == "Add")
    assert auto_btn.menu() is None                                         # opens the new-button dialog directly
