"""The left column of the Battery Simulation tab: the battery model, the temperature sensor, the initial state and Start.

The model's details (Model / Datasheet / Parameters) are the separate *Battery Info* panel (``battery_info.py``)."""
from __future__ import annotations

from typing import Optional

from PyQt6 import QtCore, QtGui, QtWidgets

from .. import theme
from ..battery_ctl import controller
from ..context import AppContext
from .base import Panel
from .battery import BatterySetupDialog, confirm_and_start
from .battery_common import Card, Chip, DotLabel

Qt = QtCore.Qt


class ClickCard(Card):
    clicked = QtCore.pyqtSignal()

    def mousePressEvent(self, ev: QtGui.QMouseEvent) -> None:
        if ev.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(ev)


def _title(text: str) -> QtWidgets.QLabel:
    t = QtWidgets.QLabel(text)
    t.setStyleSheet("font-weight:600;")
    return t


class BatterySetupPanel(Panel):
    panel_type = "battery_setup"
    default_title = "Battery Model"
    has_header = False

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        self.ctl = controller(ctx)
        self._confirmed: set = set()
        self._loading = False
        self._tick = 0
        body = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(body)
        lay.setContentsMargins(12, 2, 12, 10)
        lay.setSpacing(10)

        # ---- the model: selector + add, summary card
        row = QtWidgets.QHBoxLayout()
        self.combo = QtWidgets.QComboBox()
        self.combo.setStyleSheet(f"QComboBox{{background:{theme.PANEL_ALT}; border:1px solid {theme.BORDER}; border-radius:8px; padding:6px 10px;}}")
        self.combo.currentIndexChanged.connect(self._model_picked)
        self.b_add = QtWidgets.QToolButton()
        self.b_add.setText("+  Add")
        self.b_add.setPopupMode(QtWidgets.QToolButton.ToolButtonPopupMode.InstantPopup)
        self.b_add.setStyleSheet(f"QToolButton{{background:{theme.PANEL_ALT}; border:1px solid {theme.BORDER_HI}; border-radius:8px; padding:6px 12px;}}"
                                 "QToolButton::menu-indicator{image:none;}")
        menu = QtWidgets.QMenu(self.b_add)
        menu.addAction("Import a datasheet (PDF)…", self.open_import)
        menu.addAction("Enter a battery by hand…", self._new_manual)
        menu.addAction("Import a model file…", self._import_file)
        self.b_add.setMenu(menu)
        row.addWidget(self.combo, 1)
        row.addWidget(self.b_add)
        lay.addLayout(row)

        self.card = ClickCard(margins=(12, 10, 10, 10))
        self.card.setCursor(Qt.CursorShape.PointingHandCursor)
        self.card.setToolTip("Open the battery model library")
        card_row = QtWidgets.QHBoxLayout()
        text = QtWidgets.QVBoxLayout()
        text.setSpacing(3)
        head = QtWidgets.QHBoxLayout()
        self.name = QtWidgets.QLabel("")
        self.name.setStyleSheet("font-size:11pt; font-weight:700;")
        self.badge = Chip("", theme.GREEN)
        head.addWidget(self.name)
        head.addWidget(self.badge)
        head.addStretch(1)
        self.sub = QtWidgets.QLabel("")
        self.sub.setProperty("dim", True)
        text.addLayout(head)
        text.addWidget(self.sub)
        chev = QtWidgets.QLabel("›")
        chev.setStyleSheet(f"font-size:16pt; color:{theme.TEXT_DIM};")
        card_row.addLayout(text, 1)
        card_row.addWidget(chev)
        self.card.lay.addLayout(card_row)
        self.card.clicked.connect(self.open_library)
        lay.addWidget(self.card)

        # ---- temperature sensor
        sc = Card()
        sc.lay.addWidget(_title("Temperature Sensor"))
        self.sensor = QtWidgets.QComboBox()
        self.sensor.currentIndexChanged.connect(self._sensor_picked)
        sc.lay.addWidget(self.sensor)
        srow = QtWidgets.QHBoxLayout()
        self.sensor_state = DotLabel("")
        self.sensor_value = QtWidgets.QLabel("")
        self.sensor_value.setStyleSheet("font-weight:600;")
        srow.addWidget(self.sensor_state, 1)
        srow.addWidget(self.sensor_value)
        sc.lay.addLayout(srow)
        lay.addWidget(sc)

        # ---- initial state
        ic = Card()
        ic.lay.addWidget(_title("Initial Battery State"))
        ic.lay.addWidget(self._dim("State of Charge"))
        srow = QtWidgets.QHBoxLayout()
        self.soc = QtWidgets.QSlider(Qt.Orientation.Horizontal)
        self.soc.setRange(0, 100)
        self.soc_spin = QtWidgets.QSpinBox()
        self.soc_spin.setRange(0, 100)
        self.soc_spin.setSuffix(" %")
        self.soc.valueChanged.connect(self.soc_spin.setValue)
        self.soc_spin.valueChanged.connect(self.soc.setValue)
        self.soc_spin.valueChanged.connect(self._soc_changed)
        srow.addWidget(self.soc, 1)
        srow.addWidget(self.soc_spin)
        ic.lay.addLayout(srow)
        self.soc_hint = QtWidgets.QLabel("")
        self.soc_hint.setProperty("dim", True)
        self.soc_hint.setWordWrap(True)
        self.soc_hint.setStyleSheet("font-size:8.5pt;")
        self.soc_hint.hide()
        ic.lay.addWidget(self.soc_hint)
        trow = QtWidgets.QHBoxLayout()
        trow.addWidget(self._dim("Temperature (initial)"), 1)
        self.temp = QtWidgets.QDoubleSpinBox()
        self.temp.setRange(-80, 150)
        self.temp.setDecimals(0)
        self.temp.setSuffix(" °C")
        self.temp.setToolTip("The temperature when no sensor is selected, and the fallback while the sensor does not answer")
        self.temp.valueChanged.connect(lambda v: None if self._loading else self.ctl.set_config(temp_manual_c=float(v)))
        trow.addWidget(self.temp)
        ic.lay.addLayout(trow)
        lay.addWidget(ic)

        # ---- instrument, start
        ctrl = Card()
        irow = QtWidgets.QHBoxLayout()
        irow.addWidget(self._dim("Instrument (acts as the battery)"), 1)
        ctrl.lay.addLayout(irow)
        self.inst = QtWidgets.QComboBox()
        self.inst.currentIndexChanged.connect(self._inst_picked)
        ctrl.lay.addWidget(self.inst)
        brow = QtWidgets.QHBoxLayout()
        self.b_start = QtWidgets.QPushButton("▶   Start Simulation")
        self.b_start.setProperty("kind", "start")
        self.b_start.setMinimumHeight(34)
        self.b_more = QtWidgets.QToolButton()
        self.b_more.setText("⋮")
        self.b_more.setPopupMode(QtWidgets.QToolButton.ToolButtonPopupMode.InstantPopup)
        self.b_more.setStyleSheet(f"QToolButton{{border:1px solid {theme.BORDER_HI}; border-radius:8px; padding:6px 10px; font-size:12pt;}}"
                                  "QToolButton::menu-indicator{image:none;}")
        mm = QtWidgets.QMenu(self.b_more)
        mm.addAction("Advanced setup…", self.advanced)
        mm.addAction("Battery model library…", self.open_library)
        mm.addAction("Import a datasheet…", self.open_import)
        self.b_more.setMenu(mm)
        brow.addWidget(self.b_start, 1)
        brow.addWidget(self.b_more)
        ctrl.lay.addLayout(brow)
        lay.addWidget(ctrl)
        lay.addStretch(1)

        self._root.addWidget(self.scroll_body(body), 1)
        self.b_start.clicked.connect(self._start_clicked)
        self.ctl.changed.connect(self._refresh_all)
        self.ctl.run_state_changed.connect(lambda _s: self._enable())
        ctx.sources_changed.connect(self._refresh_all)
        self._refresh_all()

    @staticmethod
    def _dim(text: str) -> QtWidgets.QLabel:
        l = QtWidgets.QLabel(text)
        l.setProperty("dim", True)
        return l

    # ------------------------------------------------------------------ dialogs and actions
    def open_import(self) -> None:
        from .battery_import_dialog import open_import
        open_import(self, self.ctx)

    def open_library(self) -> None:
        from .battery_runtime import open_library
        open_library(self, self.ctx)

    def advanced(self) -> None:
        BatterySetupDialog(self.ctl, self).exec()

    def _new_manual(self) -> None:
        from .battery_model import new_manual_model
        new_manual_model(self, self.ctl)

    def _import_file(self) -> None:
        from .battery_model import import_model_file
        import_model_file(self, self.ctl)

    def _start_clicked(self) -> None:
        if self.ctl.running:
            self.ctl.stop()
        else:
            confirm_and_start(self, self.ctl, self._confirmed)
        self._enable()

    # ------------------------------------------------------------------ pickers
    def _model_picked(self) -> None:
        if self._loading:
            return
        mid = self.combo.currentData()
        m = self.ctl.library.get(mid) if mid else None
        if m is None:
            return
        bad = m.problems()
        if bad:
            QtWidgets.QMessageBox.warning(self, "Battery model", "This model cannot be simulated yet:\n" + "\n".join(bad))
            self._refresh_all()
            return
        self.ctl.select_model(mid)

    def _sensor_picked(self) -> None:
        if not self._loading and self.sensor.currentData():
            self.ctl.set_config(temp=self.sensor.currentData())

    def _inst_picked(self) -> None:
        if not self._loading and self.inst.currentData():
            self.ctl.set_config(source=self.inst.currentData())

    def _soc_changed(self, v: int) -> None:
        if not self._loading:
            self.ctl.set_config(initial_mode="soc", initial_value=float(v))

    # ------------------------------------------------------------------ filling
    def _refresh_all(self) -> None:
        self._loading = True
        cfg = self.ctl.cfg
        self.combo.clear()
        for m in self.ctl.library.all():
            self.combo.addItem(f"{m.name}  ({'Predefined' if m.builtin else 'Draft' if not m.approved else 'User'})", m.id)
        self.combo.setCurrentIndex(max(0, self.combo.findData(cfg["model"])))
        self.sensor.clear()
        for tid, label in self.ctl.temperature_sources():
            self.sensor.addItem(label, tid)
        self.sensor.setCurrentIndex(max(0, self.sensor.findData(cfg["temp"])))
        self.inst.clear()
        for sid, name, _kind in self.ctl.instruments():
            self.inst.addItem(name, sid)
        if not self.inst.count():
            self.inst.addItem("(no PPK2, Otii Arc or supply added)", "")
        self.inst.setCurrentIndex(max(0, self.inst.findData(cfg["source"])))
        if self.inst.currentData() and cfg["source"] != self.inst.currentData():
            cfg["source"] = self.inst.currentData()               # what the combo shows is what is selected
        mode = str(cfg["initial_mode"])
        if mode == "soc":
            self.soc_spin.setValue(int(round(float(cfg["initial_value"]))))
            self.soc_hint.setText("")
            self.soc_hint.hide()
        else:
            st = self.ctl.preview()
            if st is not None:
                self.soc_spin.setValue(int(round(st.soc * 100)))
            self.soc_hint.setText(f"Set in Advanced setup as {'used capacity' if mode == 'used' else 'open-circuit voltage'}: "
                                  f"{float(cfg['initial_value']):g} {'mAh' if mode == 'used' else 'V'}. Moving the slider replaces it.")
            self.soc_hint.show()
        self.temp.setValue(float(cfg["temp_manual_c"]))
        self._loading = False
        self._fill_model()
        self._refresh_sensor()
        self._enable()

    def _enable(self) -> None:
        running = self.ctl.running
        for w in (self.combo, self.b_add, self.inst, self.soc, self.soc_spin):
            w.setEnabled(not running)
        self.b_start.setText("■   Stop Simulation" if running else "▶   Start Simulation")
        self.b_start.setProperty("kind", "" if running else "start")
        self.b_start.style().unpolish(self.b_start)
        self.b_start.style().polish(self.b_start)
        self.b_start.setEnabled(self.ctl.model() is not None)
        self.b_start.setToolTip("" if self.ctl.spec() is not None else "Choose the instrument first")

    def _fill_model(self) -> None:
        """The summary card: name, whether it is predefined / imported / a draft, chemistry, capacity and voltage."""
        m = self.ctl.model()
        if m is None:
            self.name.setText("No battery model")
            self.badge.hide()
            self.sub.setText("")
            return
        self.name.setText(m.name)
        self.badge.show()
        if m.builtin:
            self.badge.set("Predefined", theme.GREEN)
        elif not m.approved:
            self.badge.set("Draft", theme.ORANGE, "Not yet approved")
        else:
            self.badge.set("Imported" if m.source_file else "User", theme.BLUE)
        self.sub.setText(f"{m.chemistry.split('(')[0].strip() or '—'}  ·  {m.get('capacity_mah'):.0f} mAh  ·  {m.get('v_nominal'):g} V (nominal)")

    def _refresh_sensor(self) -> None:
        temp, src = self.ctl.temperature_reading()
        manual = str(self.ctl.cfg["temp"]) == "manual"
        if manual:
            self.sensor_state.set("Manual value", theme.TEXT_DIM)
            self.sensor_value.setText(f"{float(self.ctl.cfg['temp_manual_c']):.1f} °C")
        elif temp is None:
            self.sensor_state.set("No reading", theme.ORANGE)
            self.sensor_state.setToolTip(src)
            self.sensor_value.setText("—")
        else:
            self.sensor_state.set("Connected", theme.GREEN)
            self.sensor_state.setToolTip(src)
            self.sensor_value.setText(f"{temp:.1f} °C")

    def refresh(self) -> None:
        self._tick += 1
        self.ctl.poll()
        if self._tick % 6 == 0 and self.isVisible():
            self._refresh_sensor()
            if self.ctl.running != (not self.combo.isEnabled()):
                self._enable()

    def cleanup(self) -> None:
        super().cleanup()
        for sig, slot in ((self.ctl.changed, self._refresh_all), (self.ctx.sources_changed, self._refresh_all)):
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
