"""RF attenuator control: the card for a Mini-Circuits RC4DAT / RC8DAT programmable attenuator (and the panel that shows it alone).

The model's name is the title, with three icon buttons (settings, re-read, connect / disconnect). Every channel is a card: its number
in the channel's colour, a lock switch, the attenuation in big digits with step buttons (type a value, use the arrows, the mouse wheel
or the Up / Down keys; Shift steps by 1 dB, Ctrl by 10 dB) and a slider from 0 dB to the model's maximum. There is nothing to apply: a
change is sent about a fifth of a second after the last edit (a slider that is being dragged sends as it goes, at most a few times a
second) and the card then shows what the attenuator took (it rounds to its step). The switch is a view-side choice - an attenuator has
no channel switch of its own: a channel that is "off" is locked, its value cannot be changed by accident. (A sweep sets several
channels, or all of them, over time: see sweep.py.)
"""
from __future__ import annotations

import time
from typing import Dict, List, Optional

from PyQt6 import QtCore, QtGui, QtWidgets

from ...core.errors import VoltageControlError
from ...devices.specs import KIND_ATT, AttModel, SourceSpec, att_model
from .. import theme
from ..context import AppContext
from ..dialogs import edit_source_dialog
from ..icons import icon
from ..widgets import ElidedLabel, ResponsiveGrid, ToggleSwitch
from ..workers import run_task
from .base import Panel

Qt = QtCore.Qt

CHANNEL_COLORS = ["#1f8fff", "#2ecc71", "#ff9a1f", "#9b6bff", "#22d3ee", "#ff6b9d", "#ffd23f", "#ff5d73"]
SEND_DELAY_MS = 220                                   # a typed / stepped value is sent this long after the last edit
DRAG_SEND_MS = 160                                    # while a slider is dragged: at most this often
HOLD_S = 3.0                                          # the attenuator's own value does not overwrite an edit for this long
DIM = "#7e94c9"


def tint(color: str, f: float = 0.62) -> str:
    """``color`` mixed with white (the big digits take a light version of the channel's colour)."""
    c = QtGui.QColor(color)
    return QtGui.QColor(int(c.red() + (255 - c.red()) * f), int(c.green() + (255 - c.green()) * f),
                        int(c.blue() + (255 - c.blue()) * f)).name()


class ColorToggle(ToggleSwitch):
    """The switch of the application's look in a size that suits a channel card, green when on."""

    def __init__(self, checked: bool = True) -> None:
        super().__init__(checked)
        self.setFixedSize(46, 24)

    def paintEvent(self, _ev) -> None:
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        on = self.isChecked()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QtGui.QColor("#22c36f" if on else "#2a3d63"))
        p.drawRoundedRect(self.rect().adjusted(0, 1, 0, -1), 11, 11)
        p.setBrush(QtGui.QColor("#ffffff" if on else "#9fb2d8"))
        x = self.width() - 21 if on else 3
        p.drawEllipse(QtCore.QRect(x, 3, 18, 18))


class Chevron(QtWidgets.QToolButton):
    """An up or down chevron button that repeats while it is held."""

    def __init__(self, up: bool) -> None:
        super().__init__()
        self.up = up
        self.setAutoRepeat(True)
        self.setAutoRepeatDelay(380)
        self.setAutoRepeatInterval(90)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet("QToolButton{border:none;background:transparent;}QToolButton:hover{background:rgba(255,255,255,0.07);}"
                           "QToolButton:pressed{background:rgba(255,255,255,0.14);}")

    def paintEvent(self, ev) -> None:
        super().paintEvent(ev)
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        pen = QtGui.QPen(QtGui.QColor("#ffffff" if self.underMouse() and self.isEnabled() else "#a9bde6"), 2.4)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        if not self.isEnabled():
            pen.setColor(QtGui.QColor("#3c4d70"))
        p.setPen(pen)
        cx, cy = self.width() / 2, self.height() / 2
        d = 4.5 if self.up else -4.5
        p.drawPolyline(QtGui.QPolygonF([QtCore.QPointF(cx - 6, cy + d / 2), QtCore.QPointF(cx, cy - d / 2), QtCore.QPointF(cx + 6, cy + d / 2)]))


class ValueField(QtWidgets.QFrame):
    """A number with its unit and step buttons: big digits you can type into, a column of up / down chevrons on the right."""

    valueChanged = QtCore.pyqtSignal(float)              # by the user (typing, the arrows, the wheel, the Up / Down keys)

    def __init__(self, unit: str = "dB", big: bool = True, color: str = "#cfe3ff") -> None:
        super().__init__()
        self.setObjectName("attValue")
        self._lo, self._hi, self._step, self._dec = 0.0, 63.0, 0.25, 2
        self._value = 0.0
        self.snapper = None
        self._big = big
        lay = QtWidgets.QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        self.edit = QtWidgets.QLineEdit("0.00")
        self.edit.setFrame(False)
        self.edit.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight)      # (the digits sit against their unit)
        self.edit.setValidator(QtGui.QRegularExpressionValidator(QtCore.QRegularExpression(r"[0-9]{0,3}[.,]?[0-9]{0,3}")))
        self.edit.editingFinished.connect(self._typed)
        self.edit.installEventFilter(self)
        self.unit = QtWidgets.QLabel(unit)                                                         # digits and unit form one group, centred in the box
        self.unit.setContentsMargins(6 if big else 4, 0, 0, 0)
        lay.addStretch(1)
        lay.addWidget(self.edit)
        lay.addWidget(self.unit)
        lay.addStretch(2)                                  # (twice the room on the right: a little left of the middle)
        self.buttons = QtWidgets.QFrame()
        self.buttons.setObjectName("attSteps")
        bl = QtWidgets.QVBoxLayout(self.buttons)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(0)
        self.up, self.down = Chevron(True), Chevron(False)
        self.up.clicked.connect(lambda: self._nudge(+1))
        self.down.clicked.connect(lambda: self._nudge(-1))
        bl.addWidget(self.up, 1)
        bl.addWidget(self.down, 1)
        self.buttons.setFixedWidth(44 if big else 34)
        lay.addWidget(self.buttons)
        self.setFixedHeight(58 if big else 40)
        self.set_color(color)

    def set_color(self, color: str) -> None:
        self._color = color
        self.setStyleSheet(
            f"QFrame#attValue{{background:#0b1426; border:1px solid #22314d; border-radius:9px;}}"
            f"QFrame#attValue QLineEdit{{background:transparent; border:none; padding:0; color:{color}; font-size:{'30px' if self._big else '16px'}; font-weight:700; selection-background-color:{theme.SELECT};}}"
            f"QFrame#attValue QLabel{{color:{DIM}; font-size:{'17px' if self._big else '13px'}; font-weight:600; background:transparent;}}"
            f"QFrame#attSteps{{border-left:1px solid #22314d; background:transparent;}}")
        self.edit.ensurePolished()                         # (so its font is the styled one) room for 120.00, no more:
        self.edit.setFixedWidth(self.edit.fontMetrics().horizontalAdvance("888.88") + 6)

    def set_range(self, lo: float, hi: float, step: float, decimals: int = 2) -> None:
        self._lo, self._hi, self._step, self._dec = lo, hi, step, decimals

    def value(self) -> float:
        return self._value

    def set_value(self, v: float) -> None:
        self._value = float(v)
        self._show()

    def _show(self) -> None:
        if not self.edit.hasFocus():
            self.edit.setText(f"{self._value:.{self._dec}f}")

    def _snap(self, v: float) -> float:
        v = max(self._lo, min(self._hi, float(v)))
        return float(self.snapper(v)) if self.snapper is not None else round(v / self._step) * self._step

    def _typed(self) -> None:
        text = self.edit.text().replace(",", ".").strip()
        try:
            v = self._snap(float(text))
        except ValueError:
            self.edit.setText(f"{self._value:.{self._dec}f}")
            return
        self.edit.setText(f"{v:.{self._dec}f}")
        if abs(v - self._value) > 1e-9:
            self._value = v
            self.valueChanged.emit(v)

    def _nudge(self, direction: int, mods: Optional[Qt.KeyboardModifier] = None) -> None:
        mods = QtWidgets.QApplication.keyboardModifiers() if mods is None else mods
        mult = 40 if mods & Qt.KeyboardModifier.ControlModifier else 4 if mods & Qt.KeyboardModifier.ShiftModifier else 1
        v = self._snap(self._value + direction * self._step * mult)
        if abs(v - self._value) > 1e-9:
            self._value = v
            self.edit.setText(f"{v:.{self._dec}f}")
            self.valueChanged.emit(v)

    def eventFilter(self, obj, ev) -> bool:
        if obj is self.edit and ev.type() == QtCore.QEvent.Type.KeyPress and ev.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            self._nudge(1 if ev.key() == Qt.Key.Key_Up else -1, ev.modifiers())
            return True
        return super().eventFilter(obj, ev)

    def wheelEvent(self, ev) -> None:
        d = ev.angleDelta().y()
        if d:
            self._nudge(1 if d > 0 else -1)
        ev.accept()

    def setEnabled(self, on: bool) -> None:
        super().setEnabled(on)
        self.edit.setEnabled(on)


class ChannelCard(QtWidgets.QFrame):
    """One channel: its name in the channel's colour, switch, value field, slider and its range labels."""

    commit = QtCore.pyqtSignal(int, float)                # (channel number, dB) the user wants

    def __init__(self, number: int, model: AttModel) -> None:
        super().__init__()
        self.number, self.model = number, model
        self.color = CHANNEL_COLORS[(number - 1) % len(CHANNEL_COLORS)]
        self.held_until = 0.0
        self.setObjectName("attChannel")
        self.setStyleSheet("QFrame#attChannel{background:#0e1a2f; border:1px solid #1d3358; border-radius:12px;}")
        self.setMinimumWidth(196)
        self.setMaximumHeight(236)                         # (taller room is left empty below the cards rather than stretching them)
        v = QtWidgets.QVBoxLayout(self)
        v.setContentsMargins(14, 12, 14, 12)
        v.setSpacing(10)
        top = QtWidgets.QHBoxLayout()
        top.setSpacing(12)
        self.name = QtWidgets.QLabel(f"CH {number}")                  # (just the bold name, in the channel's colour)
        self._paint_name(True)
        self.switch = ColorToggle(True)
        self.switch.setToolTip(f"On: CH {number} can be changed. Off: it is locked - its value, slider and arrows are disabled so it "
                               "cannot be changed by accident. (The attenuator itself has no channel switch.)")
        top.addWidget(self.name)
        top.addStretch(1)
        top.addWidget(self.switch)
        v.addLayout(top)
        v.addStretch(1)                                    # (a tall card centres its value and slider under the header)
        self.field = ValueField("dB", True, tint(self.color))
        self.field.snapper = model.snap
        self.field.set_range(0.0, model.max_db, model.step_db)
        self.field.setToolTip(f"Attenuation of CH {number}: type a value, use the arrows, the mouse wheel or the Up / Down keys "
                              f"(Shift: 1 dB, Ctrl: 10 dB). {model.step_db:g} dB steps, 0-{model.max_db:g} dB.")
        v.addWidget(self.field)
        self.slider = QtWidgets.QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, self._ticks(model.max_db))
        self.slider.setSingleStep(1)
        self.slider.setPageStep(max(1, int(round(1.0 / self._unit()))))
        self.slider.setFixedHeight(26)
        self._style_slider()
        v.addWidget(self.slider)
        ends = QtWidgets.QHBoxLayout()
        ends.setContentsMargins(2, 0, 2, 0)
        lo, hi = QtWidgets.QLabel("0 dB"), QtWidgets.QLabel(f"{model.max_db:g} dB")
        for lbl in (lo, hi):
            lbl.setStyleSheet(f"color:{DIM}; font-size:12px; border:none; background:transparent;")
        ends.addWidget(lo)
        ends.addStretch(1)
        ends.addWidget(hi)
        v.addLayout(ends)
        v.addStretch(1)
        self._pending: Optional[float] = None
        self._timer = QtCore.QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._send_pending)
        self._drag_timer = QtCore.QTimer(self)
        self._drag_timer.setSingleShot(True)
        self._drag_timer.timeout.connect(self._send_pending)
        self.field.valueChanged.connect(self._field_changed)
        self.slider.valueChanged.connect(self._slider_changed)
        self.slider.sliderReleased.connect(self._slider_released)
        self._loading = False

    # ---- slider geometry: one tick per device step (the fine step of a model that has two)
    def _unit(self) -> float:
        return self.model.step_db

    def _ticks(self, db: float) -> int:
        return int(round(db / self._unit()))

    def _style_slider(self) -> None:
        c, t = self.color, tint(self.color, 0.55)
        self.slider.setStyleSheet(
            "QSlider{background:transparent;}"
            "QSlider::groove:horizontal{height:7px; background:#1a2742; border-radius:3px;}"
            f"QSlider::sub-page:horizontal{{background:{c}; border-radius:3px;}}"
            f"QSlider::handle:horizontal{{width:20px; height:20px; margin:-7px 0; border-radius:10px; background:{t}; border:2px solid {c};}}"
            f"QSlider::handle:horizontal:hover{{background:white;}}"
            "QSlider::sub-page:horizontal:disabled{background:#2a3d63;}")

    # ---- values
    def value(self) -> float:
        return self.field.value()

    def set_value(self, db: float, force: bool = False) -> None:
        """Show ``db`` (the attenuator's own value) unless the user is editing this channel."""
        if not force and (time.monotonic() < self.held_until or self.field.edit.hasFocus() or self.slider.isSliderDown()):
            return
        self._loading = True
        try:
            self.field.set_value(db)
            self.slider.setValue(self._ticks(db))
        finally:
            self._loading = False

    def set_active(self, connected: bool) -> None:
        """Controls are live when the attenuator is connected and the channel's switch is on."""
        on = connected and self.switch.isChecked()
        for w in (self.field, self.slider):
            w.setEnabled(on)
        self.switch.setEnabled(True)
        self._paint_name(self.switch.isChecked())

    def _paint_name(self, on: bool) -> None:
        self.name.setStyleSheet(f"color:{self.color if on else '#5f7196'}; font-size:18px; font-weight:800; letter-spacing:1px; "
                                "border:none; background:transparent;")

    # ---- edits
    def _hold(self) -> None:
        self.held_until = time.monotonic() + HOLD_S

    def _field_changed(self, v: float) -> None:
        self._hold()
        self._loading = True
        try:
            self.slider.setValue(self._ticks(v))
        finally:
            self._loading = False
        self._pending = v
        self._timer.start(SEND_DELAY_MS)

    def _slider_changed(self, ticks: int) -> None:
        if self._loading:
            return
        v = self.model.snap(ticks * self._unit())
        self._hold()
        self._loading = True
        try:
            self.field.set_value(v)
        finally:
            self._loading = False
        self._pending = v
        if self.slider.isSliderDown():
            if not self._drag_timer.isActive():
                self._drag_timer.start(DRAG_SEND_MS)                  # while dragging: send as it goes, a few times a second
        else:
            self._timer.start(SEND_DELAY_MS)

    def _slider_released(self) -> None:
        self._drag_timer.stop()
        self._timer.start(30)

    def _send_pending(self) -> None:
        if self._pending is None:
            return
        v, self._pending = self._pending, None
        self.commit.emit(self.number, v)


class AttenuatorCard(QtWidgets.QWidget):
    """The whole control of one attenuator (see the module text). Host it in a panel and call ``refresh`` about three times a second."""

    def __init__(self, ctx: AppContext, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.spec: Optional[SourceSpec] = None
        self.model: AttModel = att_model("rc4dat-6g-60")
        self.channels: List[ChannelCard] = []
        self.connected = False
        self._message = ("", 0.0, False)               # (text, shown until, is an error)
        self._busy = 0
        self.setObjectName("attCard")
        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(14, 10, 14, 12)
        root.setSpacing(10)

        head = QtWidgets.QHBoxLayout()
        head.setSpacing(10)
        self.title = QtWidgets.QLabel("RC4DAT")
        self.title.setStyleSheet("font-size:27px; font-weight:700; letter-spacing:1.5px; color:#f3f6ff;")
        head.addWidget(self.title, 1)
        self.b_cfg = self._icon_button("gear", "Settings: address, model, polling")
        self.b_read = self._icon_button("refresh", "Read the attenuation of every channel from the attenuator now")
        self.b_link = self._icon_button("chain_broken", "Connect")
        for b in (self.b_cfg, self.b_read, self.b_link):
            head.addWidget(b)
        root.addLayout(head)

        self.status = ElidedLabel("")
        self.status.setProperty("dim", True)
        root.addWidget(self.status)

        self.scroll = QtWidgets.QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.grid = ResponsiveGrid(min_w=198, spacing=10)
        self.grid.top_aligned = True
        self.scroll.setWidget(self.grid)
        root.addWidget(self.scroll, 1)

        self.b_cfg.clicked.connect(self.open_config)
        self.b_read.clicked.connect(self.read_now)
        self.b_link.clicked.connect(self.toggle_link)
        self._build(self.model)

    @staticmethod
    def _icon_button(kind: str, tip: str) -> QtWidgets.QToolButton:
        b = QtWidgets.QToolButton()
        b.setIcon(icon(kind, "#c7d4ee", 22))
        b.setIconSize(QtCore.QSize(22, 22))
        b.setFixedSize(48, 48)
        b.setToolTip(tip)
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        b.setStyleSheet("QToolButton{border:1px solid #1d3358; background:#0e1a2f; border-radius:10px;}"
                        "QToolButton:hover{border-color:#2f7bff; background:#12213d;}QToolButton:pressed{background:#173868;}"
                        "QToolButton:disabled{border-color:#16253f;}")
        return b

    # ------------------------------------------------------------------ source and model
    def _build(self, model: AttModel) -> None:
        """One card per channel of ``model`` (rebuilt only when the model changes)."""
        for ch in self.channels:
            self.grid.grid.removeWidget(ch)
            ch.setParent(None)
            ch.deleteLater()
        self.grid._items.clear()
        self.grid.column_choices = (1, 2) if model.channels <= 4 else (1, 2, 4)        # 2 x 2 and 4 x 2, never 3 + 1
        self.channels = []
        self.model = model
        self.title.setText(model.label)
        for n in range(1, model.channels + 1):
            c = ChannelCard(n, model)
            c.commit.connect(self._commit)
            c.switch.toggled.connect(lambda _on, cc=c: cc.set_active(self.connected))
            self.channels.append(c)
            self.grid.add(c)
        self.set_connected(self.connected)

    def set_source(self, spec: Optional[SourceSpec]) -> None:
        self.spec = spec if spec is not None and spec.kind == KIND_ATT else None
        model = att_model(self.spec.att().model) if self.spec is not None else self.model
        if model.key != self.model.key or len(self.channels) != model.channels:
            self._build(model)
        self.b_cfg.setEnabled(self.spec is not None)
        self.b_link.setEnabled(self.spec is not None)
        self._paint_status()

    # ------------------------------------------------------------------ connection state
    def set_connected(self, connected: bool) -> None:
        self.connected = connected
        for c in self.channels:
            c.set_active(connected)
        self.b_read.setEnabled(connected)
        self.b_link.setIcon(icon("chain" if connected else "chain_broken", theme.GREEN if connected else "#c7d4ee", 22))
        self.b_link.setToolTip("Connected: click to disconnect" if connected else "Not connected: click to connect")
        self._paint_status()

    def refresh(self, connected: bool, state: Optional[dict] = None, health=None) -> None:
        """Follow the attenuator: its channel values (except those being edited), the model it reports and its state line."""
        if connected != self.connected:
            self.set_connected(connected)
        state = state or {}
        label = state.get("model")
        if label and self.title.text() != label and att_model(label).key == self.model.key:
            self.title.setText(label)                  # (the device's own spelling)
        vals = state.get("att") or []
        for i, c in enumerate(self.channels):
            v = vals[i] if i < len(vals) else float("nan")
            if v == v:
                c.set_value(float(v))
        self._health = health
        self._paint_status()

    def _paint_status(self) -> None:
        text, until, err = self._message
        if text and time.monotonic() < until:
            self.status.setText(text)
            self.status.setToolTip(text)
            self.status.setStyleSheet(f"color:{theme.ERR};" if err else f"color:{theme.GREEN};")
            return
        sp = self.spec
        h = getattr(self, "_health", None)
        if sp is None:
            line = "No RF attenuator configured: add one in the sidebar"
        else:
            where = "simulated" if sp.simulated else f"{sp.att().host or 'no address'}:{sp.att().http_port}"
            state = (h.state.value if h is not None else ("running" if self.connected else "stopped"))
            rate = f" · {h.rate_hz:.1f} readings/s" if h is not None and getattr(h, "rate_hz", 0) else ""
            line = f"{sp.name} · {state}{rate} · {where} · {self.model.spec_text}"
        self.status.setText(line)
        self.status.setToolTip(line)
        self.status.setStyleSheet("")

    def say(self, text: str, error: bool = False, seconds: float = 8.0) -> None:
        self._message = (text, time.monotonic() + seconds, error)
        self._paint_status()

    # ------------------------------------------------------------------ commands
    def _run(self, fn, done=None) -> None:
        """Run a manager call that talks to the attenuator off the UI thread; a refusal is shown in the status line."""
        self._busy += 1

        def work(cancel, prog):
            try:
                return ("", fn())
            except VoltageControlError as exc:
                return (f"{exc}" + (f" {exc.hint}" if getattr(exc, "hint", "") else ""), None)

        def finished(res) -> None:
            self._busy = max(0, self._busy - 1)
            err, got = res
            if err:
                self.say(err, True, 10.0)
                self._revert()
            elif done is not None:
                done(got)

        def failed(err: str) -> None:
            self._busy = max(0, self._busy - 1)
            self.say(str(err), True, 10.0)
            self._revert()

        run_task(work, on_done=finished, on_fail=failed)

    def _revert(self) -> None:
        """After a refusal the cards show what the attenuator has."""
        if self.spec is None:
            return
        st = self.ctx.manager.instrument_state(self.spec.id)
        for i, c in enumerate(self.channels):
            vals = st.get("att") or []
            if i < len(vals) and vals[i] == vals[i]:
                c.held_until = 0.0
                c.set_value(float(vals[i]), force=True)

    def _commit(self, channel: int, db: float) -> None:
        sp = self.spec
        if sp is None or not self.connected:
            return
        sid = sp.id

        def done(got) -> None:
            c = self.channels[channel - 1]
            c.held_until = time.monotonic() + 1.0
            c.set_value(float(got), force=True)

        self._run(lambda: self.ctx.manager.set_attenuation(sid, channel, db), done)

    def read_now(self) -> None:
        sp = self.spec
        if sp is None or not self.connected:
            return
        sid = sp.id

        def done(vals) -> None:
            for i, c in enumerate(self.channels):
                if i < len(vals):
                    c.held_until = 0.0
                    c.set_value(float(vals[i]), force=True)
            self.say("Read from the attenuator", False, 3.0)

        self._run(lambda: self.ctx.manager.instrument_command(sid, "read"), done)

    def toggle_link(self) -> None:
        sp = self.spec
        if sp is None:
            return
        if self.connected or self.ctx.manager.is_active(sp.id):
            self.b_link.setEnabled(False)
            run_task(lambda c, p: self.ctx.manager.disconnect(sp.id), on_done=lambda _r: self.b_link.setEnabled(True),
                     on_fail=lambda _e: self.b_link.setEnabled(True))
        else:
            self.ctx.manager.connect(sp.id)

    def open_config(self) -> None:
        sp = self.spec
        if sp is None:
            return
        try:
            new = edit_source_dialog(self, SourceSpec.from_dict(sp.to_dict()))
        except Exception as exc:                          # a dialog that cannot edit this kind must not take the card down
            self.ctx.status_message.emit(f"Cannot edit {sp.name}: {type(exc).__name__}: {exc}")
            return
        if new is not None:
            self.ctx.manager.update_spec(new)
            self.ctx.sources_changed.emit()
            self.ctx.save_settings()


class AttenuatorPanel(Panel):
    """The attenuator card as a panel of its own (the Device Control panel shows the same card on its attenuator page)."""

    panel_type = "attenuator"
    default_title = "Attenuator Control"
    has_header = False
    has_title_bar = False                                  # the card has its own title (the model) and buttons

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        self.source_id: Optional[str] = None
        self.pinned = False
        self._tick = 0
        self.card = AttenuatorCard(ctx)
        self._root.addWidget(self.card, 1)
        ctx.sources_changed.connect(self._fill)
        ctx.focus_source_changed.connect(self._focus)
        self._fill()

    def _specs(self) -> List[SourceSpec]:
        return [s for s in self.ctx.manager.specs.values() if s.kind == KIND_ATT]

    def spec(self) -> Optional[SourceSpec]:
        return self.ctx.manager.specs.get(self.source_id) if self.source_id else None

    def _fill(self) -> None:
        specs = self._specs()
        ids = [s.id for s in specs]
        if self.source_id not in ids:
            fs = self.ctx.focus_source
            self.source_id = fs if fs in ids else (ids[0] if ids else None)
        self._adopt()

    def _adopt(self) -> None:
        sp = self.spec()
        self.auto_title("Attenuator Control", sp.name if sp is not None else "")
        self.card.set_source(sp)

    def on_sessions_changed(self) -> None:
        self._fill()

    def fill_card_menu(self, menu: QtWidgets.QMenu) -> None:
        sub = menu.addMenu("Attenuator")
        specs = self._specs()
        if not specs:
            sub.addAction("(no RF attenuator yet)").setEnabled(False)
        for s in specs:
            act = sub.addAction(s.name)
            act.setCheckable(True)
            act.setChecked(s.id == self.source_id)
            act.triggered.connect(lambda _=False, sid=s.id: self._choose(sid))

    def _choose(self, sid: str) -> None:
        self.source_id = sid
        self.pinned = True
        self._adopt()

    def _focus(self, sid: str) -> None:
        if not self.pinned and sid != self.source_id and sid in [s.id for s in self._specs()]:
            self.source_id = sid
            self._adopt()

    def refresh(self) -> None:
        self._tick += 1
        if self._tick % 3 or not self.isVisible():
            return
        sp = self.spec()
        h = self.ctx.manager.snapshot().get(sp.id) if sp is not None else None
        connected = h is not None and h.state.value == "running"
        self.card.refresh(connected, self.ctx.manager.instrument_state(sp.id) if connected else {}, h)

    def to_config(self) -> Dict:
        cfg = super().to_config()
        cfg.update(source=self.source_id, pinned=self.pinned)
        return cfg

    def apply_config(self, cfg: Dict) -> None:
        super().apply_config(cfg)
        sid = cfg.get("source")
        if sid and sid in self.ctx.manager.specs:
            self.source_id = sid
        self.pinned = bool(cfg.get("pinned", False))
        self._adopt()

    def cleanup(self) -> None:
        super().cleanup()
        for sig, slot in ((self.ctx.sources_changed, self._fill), (self.ctx.focus_source_changed, self._focus)):
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
