"""Port detection: a table dialog that lists serial ports (never opens them), skips the PPK2's own interfaces and adds
the ticked ones with their own baud rate and name."""
import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtCore, QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx  # noqa: E402
from app.devices import transports  # noqa: E402
from app.devices.specs import KIND_PPK2, KIND_UART  # noqa: E402
from app.ui import sidebar as sidebar_mod  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402
from app.ui.portpicker import PortPickerDialog  # noqa: E402

Qt = QtCore.Qt
PORTS = [
    {"device": "COM4", "description": "nRF Connect USB CDC ACM (COM4)", "vid": 0x1915, "pid": 0xC00A, "serial_number": "C8A5", "location": ""},
    {"device": "COM5", "description": "USB Serial Device (COM5)", "vid": 0x1915, "pid": 0xC00A, "serial_number": "C8A5", "location": ""},
    {"device": "COM6", "description": "USB Serial Device (COM6)", "vid": 0x04D8, "pid": 0x00DD, "serial_number": "X1", "location": ""},
    {"device": "COM8", "description": "Standard Serial over Bluetooth link (COM8)", "vid": None, "pid": None, "serial_number": "", "location": ""},
    {"device": "COM6", "description": "Standard Serial over Bluetooth link (COM6)", "vid": None, "pid": None, "serial_number": "", "location": ""},
]


@pytest.fixture(scope="module")
def app():
    return get_app()


@pytest.fixture
def win(app, tmp_path, monkeypatch):
    monkeypatch.setattr(transports, "serial_ports", lambda: PORTS)
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    w = MainWindow(ctx, restore_workspace=False)
    w.show()
    yield w
    w.close()


def picker(win, uart=True, ports=None):
    lister = transports.detect_uart_ports if ports is None else (lambda: ports)
    return PortPickerDialog(win, "t", "intro", lister, uart=uart, names=win.sidebar._free_names("UART"), configured=lambda: set())


def test_detection_skips_the_ppk2_flags_bluetooth_and_dedupes(monkeypatch):
    monkeypatch.setattr(transports, "serial_ports", lambda: PORTS)
    found = transports.detect_uart_ports()
    assert [p["device"] for p in found] == ["COM6", "COM8"]
    assert found[0]["note"] == "" and "Bluetooth" in found[1]["note"]


def test_dialog_is_a_table_with_filter_virtual_toggle_select_buttons_and_defaults(app, win):
    d = picker(win)
    d.show()
    assert d.table.columnCount() == 7 and d.table.rowCount() == 2
    assert [d.table.horizontalHeaderItem(i).text() for i in range(1, 7)] == ["Port", "Device", "USB ID", "Serial number", "Baud", "Name"]
    assert not d.table.isRowHidden(0) and d.table.isRowHidden(1)                 # the Bluetooth port is hidden by default
    assert d.table.item(0, 3).text() == "04D8:00DD" and d.table.item(0, 4).text() == "X1"
    assert d.table.cellWidget(0, 5).currentText() == "115200" and d.table.item(0, 6).text() == "UART #1"
    assert [p["device"] for p in d.checked_ports()] == ["COM6"]                   # only the real USB serial is ticked
    d.show_virtual.setChecked(True)
    assert not d.table.isRowHidden(1) and "Bluetooth (virtual)" in d.table.item(1, 2).text() and "usually not a target" in d.table.item(1, 2).toolTip()
    d._set_all(True)
    assert len(d.checked_ports()) == 2 and d.ok.isEnabled() and d.count.text() == "2 selected"
    d._set_all(False)
    assert d.checked_ports() == [] and not d.ok.isEnabled()
    d.filter.setText("blue")
    assert d.table.isRowHidden(0) and not d.table.isRowHidden(1)
    d.filter.setText("nothing-like-this")
    assert d.empty.isVisible() and "filter" in d.empty.text().lower() and not d.table.isVisible()
    d.close()


def test_empty_state_explains_what_to_do_and_refresh_picks_up_new_ports(app, win):
    ports = []
    d = PortPickerDialog(win, "t", "i", lambda: list(ports), uart=True, names=win.sidebar._free_names("UART"), configured=lambda: set())
    d.show()
    assert d.empty.isVisible() and "No serial ports" in d.empty.text() and not d.ok.isEnabled()
    ports.append({"device": "COM12", "description": "USB Serial Device (COM12)", "vid": 0x0403, "pid": 0x6001,
                  "serial_number": "A1", "note": ""})
    d.refresh()
    assert d.table.rowCount() == 1 and not d.empty.isVisible() and [p["device"] for p in d.checked_ports()] == ["COM12"]
    d.close()


def test_ppk2_dialog_has_no_baud_column_and_ticks_the_library_match(app, win):
    cands = [{"device": "COM4", "description": "nRF Connect USB CDC ACM (COM4)", "vid": 0x1915, "pid": 0xC00A, "serial_number": "C8A5",
              "matched_by": "ppk2_api"},
             {"device": "COM5", "description": "USB Serial Device (COM5)", "vid": 0x1915, "pid": 0xC00A, "serial_number": "C8A5",
              "matched_by": "nordic-vid"}]
    d = PortPickerDialog(win, "t", "i", lambda: cands, uart=False, names=win.sidebar._free_names("PPK2"), configured=lambda: set())
    d.show()
    assert d.table.isColumnHidden(5)
    assert [p["device"] for p in d.checked_ports()] == ["COM4"]
    assert "recognised by the PPK2 library" in d.table.item(0, 2).text() and "Nordic USB device" in d.table.item(1, 2).text()
    d.close()


def test_detect_button_adds_the_ticked_ports_with_their_baud_and_name_and_skips_configured_ones(app, win, monkeypatch):
    sb = win.sidebar
    connected = []
    monkeypatch.setattr(win.ctx.manager, "connect", lambda sid: connected.append(sid))
    btns = [b for b in sb.body.findChildren(QtWidgets.QToolButton) if b.text() == "Add"]
    assert len(btns) == 2                                                           # the Devices and Logs sections
    seen = {}

    def fake_exec(self):
        seen["rows"] = self.table.rowCount()
        self.show_virtual.setChecked(True)
        self.table.cellWidget(0, 5).setCurrentText("921600")
        self.table.item(0, 6).setText("Target console")
        self.table.item(1, 0).setCheckState(Qt.CheckState.Checked)                  # also take the Bluetooth one
        return QtWidgets.QDialog.DialogCode.Accepted

    monkeypatch.setattr(PortPickerDialog, "exec", fake_exec)
    btns[1].menu().actions()[0].trigger()                                           # Logs > Add > Detect UART ports...
    uarts = [s for s in win.ctx.manager.specs.values() if s.kind == KIND_UART]
    assert seen["rows"] == 2 and sorted(s.uart().port for s in uarts) == ["COM6", "COM8"]
    first = next(s for s in uarts if s.uart().port == "COM6")
    assert first.name == "Target console" and first.uart().baudrate == 921600
    assert next(s for s in uarts if s.uart().port == "COM8").uart().baudrate == 115200
    assert sorted(connected) == sorted(s.id for s in uarts)
    assert any(c.sub.text().startswith("COM6") for c in sb._cards.values())
    seen.clear()
    monkeypatch.setattr(PortPickerDialog, "exec", lambda self: (seen.update(rows=self.table.rowCount()), QtWidgets.QDialog.DialogCode.Rejected)[1])
    sb.detect_uart()                                                                # nothing left to offer
    assert seen["rows"] == 0


def test_ppk2_detect_adds_a_device_with_the_chosen_name(app, win, monkeypatch):
    cands = [{"device": "COM4", "description": "nRF Connect USB CDC ACM (COM4)", "vid": 0x1915, "pid": 0xC00A, "serial_number": "C8A5",
              "matched_by": "ppk2_api"}]
    monkeypatch.setattr(sidebar_mod, "detect_ppk2", lambda: cands)
    monkeypatch.setattr(win.ctx.manager, "connect", lambda sid: None)

    def fake_exec(self):
        self.table.item(0, 6).setText("Bench PPK")
        return QtWidgets.QDialog.DialogCode.Accepted
    monkeypatch.setattr(PortPickerDialog, "exec", fake_exec)
    win.sidebar.detect_ppk2()
    ppk = [s for s in win.ctx.manager.specs.values() if s.kind == KIND_PPK2]
    assert len(ppk) == 1 and ppk[0].name == "Bench PPK" and ppk[0].ppk2().port == "COM4"


def test_menu_entries_exist(app, win):
    assert win.a_detect_uart.text().startswith("Detect UART")
    texts = [e[0] for e in win.sidebar.device_menu + win.sidebar.log_menu if e]
    assert "Detect UART ports…" in texts and "Detect PPK2 devices…" in texts
