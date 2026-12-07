"""Shared pieces of the Battery Simulation tab: the advanced setup dialog and the confirmed start of a run.

The panels of the tab are in ``battery_setup.py`` (model, sensor, initial state, start), ``battery_runtime.py`` (read-outs, chart, status,
events) and ``battery_views.py`` (curves, temperature effect, parameters); the modal dialogs are ``battery_import_dialog.py`` and the
model library (``battery_model.py``). All share one ``BatteryController`` (``ui/battery_ctl.py``).
"""
from __future__ import annotations

from typing import Optional

from PyQt6 import QtCore, QtWidgets

from ...core.errors import VoltageControlError
from .. import theme
from ..battery_ctl import INITIAL_MODES, BatteryController, BatteryStartError

Qt = QtCore.Qt
CURVE_COLORS = [theme.GREEN, theme.BLUE, theme.ORANGE, theme.PURPLE, theme.CYAN, "#ff6fb5", "#ffd23f", "#7ee0c3"]
STATE_TEXT = {"idle": "not running", "running": "running", "paused": "paused", "depleted": "battery empty", "error": "stopped by an error"}


# ================================================================================================= setup dialog
class BatterySetupDialog(QtWidgets.QDialog):
    """Battery, instrument, temperature input, initial state and options. Applies to the controller on OK."""

    def __init__(self, ctl: BatteryController, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.ctl = ctl
        self.setWindowTitle("Battery simulation setup")
        self.setMinimumWidth(480)
        running = ctl.running
        cfg = ctl.cfg
        form = QtWidgets.QFormLayout()
        form.setContentsMargins(14, 10, 14, 4)
        form.setVerticalSpacing(8)

        self.model = QtWidgets.QComboBox()
        for m in ctl.library.all():
            self.model.addItem(f"{m.name}  ·  {'built-in' if m.builtin else 'user' + ('' if m.approved else ' (draft)')}", m.id)
        self.model.setCurrentIndex(max(0, self.model.findData(cfg["model"])))
        self.model.setEnabled(not running)
        form.addRow("Battery", self.model)

        self.source = QtWidgets.QComboBox()
        for sid, name, kind in ctl.instruments():
            self.source.addItem(f"{name}  ·  {ctl.limits_for(ctl.manager.specs[sid]).note}", sid)
        if not self.source.count():
            self.source.addItem("(no PPK2, Otii Arc or power supply added)", "")
        self.source.setCurrentIndex(max(0, self.source.findData(cfg["source"])))
        self.source.setEnabled(not running)
        form.addRow("Instrument (acts as the battery)", self.source)

        self.temp = QtWidgets.QComboBox()
        for tid, label in ctl.temperature_sources():
            self.temp.addItem(label, tid)
        self.temp.setCurrentIndex(max(0, self.temp.findData(cfg["temp"])))
        self.temp.setToolTip("An instrument channel that measures °C (a climate chamber, a multimeter in temperature mode), or a fixed value")
        form.addRow("Temperature input", self.temp)
        self.temp_manual = QtWidgets.QDoubleSpinBox()
        self.temp_manual.setRange(-80, 150)
        self.temp_manual.setDecimals(1)
        self.temp_manual.setSuffix(" °C")
        self.temp_manual.setValue(float(cfg["temp_manual_c"]))
        self.temp_manual.setToolTip("Used when the input is 'Manual', and while the sensor does not answer")
        form.addRow("Manual / fallback temperature", self.temp_manual)

        self.mode = QtWidgets.QComboBox()
        for k, label in INITIAL_MODES:
            self.mode.addItem(label, k)
        self.mode.setCurrentIndex(max(0, self.mode.findData(cfg["initial_mode"])))
        self.value = QtWidgets.QDoubleSpinBox()
        self.value.setDecimals(3)
        self.mode.currentIndexChanged.connect(self._mode_changed)
        self._mode_changed()
        self.value.setValue(float(cfg["initial_value"]))
        for w in (self.mode, self.value):
            w.setEnabled(not running)
        form.addRow("Initial state", self.mode)
        form.addRow("", self.value)

        adv = QtWidgets.QGroupBox("Options")
        af = QtWidgets.QFormLayout(adv)
        self.load = QtWidgets.QComboBox()
        self.load.addItem("Constant current (typical for a microcontroller)", "current")
        self.load.addItem("Constant power (a regulator-fed load)", "power")
        self.load.setCurrentIndex(max(0, self.load.findData(cfg["load_mode"])))
        self.load.setToolTip("How the load is assumed to behave as the battery voltage falls, for the remaining-runtime estimate")
        af.addRow("Load behaviour", self.load)
        self.dut_min = QtWidgets.QDoubleSpinBox()
        self.dut_min.setRange(0.0, 60.0)
        self.dut_min.setDecimals(2)
        self.dut_min.setSuffix(" V")
        self.dut_min.setSpecialValueText("battery cut-off")
        self.dut_min.setValue(float(cfg["dut_min_v"]))
        self.dut_min.setToolTip("The DUT stops working below this voltage; the battery counts as empty there (0 = the battery's own cut-off)")
        self.dut_min.setEnabled(not running)
        af.addRow("DUT minimum voltage", self.dut_min)
        self.window = QtWidgets.QDoubleSpinBox()
        self.window.setRange(10, 86400)
        self.window.setDecimals(0)
        self.window.setSuffix(" s")
        self.window.setValue(float(cfg["est_window_s"]))
        self.window.setToolTip("The remaining runtime is estimated from the load of this long a period")
        self.window.setEnabled(not running)
        af.addRow("Load averaging for the estimate", self.window)
        self.scale = QtWidgets.QDoubleSpinBox()
        self.scale.setRange(1, 100000)
        self.scale.setDecimals(0)
        self.scale.setPrefix("× ")
        self.scale.setValue(float(cfg["time_scale"]))
        self.scale.setToolTip("Accelerated test: the battery is discharged this many times faster than real time (the DUT still runs in real time)")
        self.scale.setEnabled(not running)
        af.addRow("Time acceleration", self.scale)
        self.end = QtWidgets.QComboBox()
        self.end.addItem("Switch the DUT supply off", "off")
        self.end.addItem("Leave the supply at its last voltage", "hold")
        self.end.setCurrentIndex(max(0, self.end.findData(cfg["end_action"])))
        af.addRow("When the battery is empty", self.end)
        self.power_on = QtWidgets.QCheckBox("Switch the DUT supply on when the simulation starts")
        self.power_on.setChecked(bool(cfg["power_on_start"]))
        af.addRow("", self.power_on)

        lay = QtWidgets.QVBoxLayout(self)
        lay.addLayout(form)
        lay.addWidget(adv)
        self.note = QtWidgets.QLabel("")
        self.note.setWordWrap(True)
        self.note.setProperty("dim", True)
        lay.addWidget(self.note)
        bb = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.model.currentIndexChanged.connect(self._describe)
        self._describe()

    def _mode_changed(self) -> None:
        mode = self.mode.currentData()
        if mode == "soc":
            self.value.setRange(0.0, 100.0)
            self.value.setSuffix(" %")
        elif mode == "used":
            self.value.setRange(0.0, 1e6)
            self.value.setSuffix(" mAh")
        else:
            self.value.setRange(0.0, 60.0)
            self.value.setSuffix(" V")

    def _describe(self) -> None:
        m = self.ctl.library.get(self.model.currentData())
        if m is None:
            self.note.setText("")
            return
        n = m.kind_counts()
        quality = f"{n['datasheet']} datasheet · {n['graph']} from graphs · {n['estimated']} estimated · {n['manual']} manual"
        warn = m.warnings()
        self.note.setText(f"{m.name}: {quality}." + (f"\n{warn[0]}" if warn else ""))

    def _ok(self) -> None:
        self.ctl.select_model(self.model.currentData())
        self.ctl.set_config(source=self.source.currentData() or "", temp=self.temp.currentData(), temp_manual_c=self.temp_manual.value(),
                            load_mode=self.load.currentData(), est_window_s=self.window.value(), time_scale=self.scale.value(),
                            end_action=self.end.currentData(), power_on_start=self.power_on.isChecked(),
                            dut_min_v=self.dut_min.value(), initial_mode=self.mode.currentData(), initial_value=self.value.value())
        self.accept()


def confirm_and_start(parent: QtWidgets.QWidget, ctl: BatteryController, confirmed: set) -> bool:
    """Start the simulation after the checks and, once per instrument, a confirmation. True when it started."""
    bad = ctl.problems()
    if bad:
        QtWidgets.QMessageBox.warning(parent, "Battery simulation", "\n".join(bad))
        return False
    sp = ctl.spec()
    m = ctl.model()
    lim = ctl.limits_for(sp)
    if sp.id not in confirmed:
        top = m.get("v_nominal")
        text = (f"Start simulating {m.name} on {sp.name}?\n\nThe {lim.note} will output the battery's voltage (about {top:g} V, "
                f"within {lim.min_v:g}-{lim.max_v:g} V) onto whatever is connected to its output")
        text += " and its DUT supply will be switched on." if ctl.cfg["power_on_start"] else "."
        if QtWidgets.QMessageBox.question(parent, "Start battery simulation", text) != QtWidgets.QMessageBox.StandardButton.Yes:
            return False
        confirmed.add(sp.id)
    try:
        ctl.start()
    except (BatteryStartError, VoltageControlError) as exc:
        hint = getattr(exc, "hint", "")
        QtWidgets.QMessageBox.warning(parent, "Battery simulation", f"{exc}\n\n{hint}" if hint else str(exc))
        return False
    except Exception as exc:                                    # a driver failure must not take the UI down
        QtWidgets.QMessageBox.warning(parent, "Battery simulation", f"{type(exc).__name__}: {exc}")
        return False
    return True
