"""Left sidebar: connected PPK2 / Otii devices, bench instruments and UART connections (status, port, live value) and tab navigation."""
from __future__ import annotations

import inspect
import re
from typing import Dict, Optional, Tuple

from PyQt6 import QtCore, QtWidgets

from ..analysis.scope_measure import measure
from ..core.errors import SourceState
from ..core.units import format_quantity
from ..storage.series_stream import fmt_value
from ..devices.instruments import XDM_FUNCTIONS
from ..devices.luxprobe import region_count
from ..devices.otii_direct import connection_summary
from ..devices.specs import (AWG_MODELS, INSTRUMENT_KINDS, KIND_ATT, KIND_AWG, KIND_CHAMBER, KIND_LUXPROBE, KIND_METER, KIND_OTII, KIND_PPK2, KIND_PSU, KIND_SCOPE, KIND_UART,
                             LUXPROBE_BACKENDS, METER_MODELS, POWER_KINDS, PSU_MODELS, SCOPE_CHANNELS, SCOPE_KINDS, SCOPE_MODELS, SimParams, SourceSpec,
                             UartParams, VISION_KINDS, next_color)
from ..devices.transports import detect_ppk2, detect_uart_ports
from .context import AppContext
from .dialogs import edit_source_dialog
from .icons import icon
from .theme import ERR, GREEN, STATE_COLORS, TEXT_DIM
from .widgets import ElidedLabel, section
from .automation import AutomationPanel
from .portpicker import PortPickerDialog
from .workspace import WorkspaceTabs

Qt = QtCore.Qt


CARD_ICONS = {KIND_PPK2: "wave", KIND_OTII: "otii", KIND_UART: "uart", KIND_METER: "meter", KIND_PSU: "psu", KIND_ATT: "attenuator",
              KIND_CHAMBER: "chamber", KIND_SCOPE: "scope", KIND_LUXPROBE: "luxprobe", KIND_AWG: "funcgen"}
# what a new source of a non-default model starts with (no port or network is probed)
# the simulated sources the UI offers under --simulate: (menu label, kind)
SIMULATED_SOURCES = (("PPK2", KIND_PPK2), ("UART", KIND_UART), ("multimeter", KIND_METER), ("power supply", KIND_PSU),
                     ("RF attenuator", KIND_ATT), ("climate chamber", KIND_CHAMBER), ("oscilloscope", KIND_SCOPE), ("function generator", KIND_AWG), ("LuxProbe", KIND_LUXPROBE),
                     ("Otii Arc", KIND_OTII))
MODEL_PRESETS = {"dmm6500": {"model": "dmm6500", "connection": "tcp"}, "kd3005p": {"model": "kd3005p", "baudrate": 9600},
                 "etp3005a": {"model": "etp3005a", "baudrate": 9600}}


def _si(value: float, unit: str) -> str:
    """Three significant digits with an SI prefix ("1.00 kHz", "999 Hz", "3.30 V"); a value that rounds up to the next prefix moves on to it."""
    a = abs(value)
    if a == 0:
        return f"0 {unit}"
    scale, prefix = next(((s, p) for s, p in ((1e9, "G"), (1e6, "M"), (1e3, "k"), (1.0, ""), (1e-3, "m"), (1e-6, "µ")) if a >= s * 0.9995),
                         (1e-9, "n"))
    v = value / scale
    return f"{v:.{0 if abs(v) >= 99.95 else 1 if abs(v) >= 9.995 else 2}f} {prefix}{unit}"


class ChannelsLabel(ElidedLabel):
    """The right-hand reading of an attenuator card ("15 · 25 · 10 · 58 dB") or a chamber card ("23.4 → 85.0 °C"): tighter spellings
    are tried before it is cut short."""

    def sizeHint(self) -> QtCore.QSize:
        return QtCore.QSize(self.fontMetrics().horizontalAdvance(self._full) + 4, QtWidgets.QLabel.sizeHint(self).height())

    def _spellings(self) -> Tuple[str, str, str]:
        """The full text, a tighter spelling and the barest one."""
        tight = self._full.replace(" · ", "·").replace(" → ", "→").replace(" °C", "°C")
        return self._full, tight, tight.removesuffix(" dB").removesuffix("°C")

    def _apply(self) -> None:
        spellings = self._spellings()
        fm, room = self.fontMetrics(), max(0, self.width() - 2)
        shown = next((t for t in spellings if fm.horizontalAdvance(t) <= room), None)
        if shown is None:
            shown = fm.elidedText(spellings[-1], Qt.TextElideMode.ElideRight, room)
        QtWidgets.QLabel.setText(self, shown if self.width() > 10 else self._full)


class StateLabel(ChannelsLabel):
    """The sub line of an oscilloscope card ("VDS1022  ·  Run 9 fps"): the state alone when the model does not fit with it."""

    def _spellings(self) -> Tuple[str, str, str]:
        state = self._full.split("·")[-1].strip()
        return self._full, state, state


class ScopeLabel(ChannelsLabel):
    """One channel line of an oscilloscope card ("CH1 1.00 kHz"): the space before the unit goes first, then the channel name.
    Both lines of a card (``peer``) always use the same spelling."""

    peer: Optional["ScopeLabel"] = None

    def _spellings(self) -> Tuple[str, str, str]:
        tight = re.sub(r"(\d) ([^\d\s])", r"\1\2", self._full)
        return self._full, tight, re.sub(r"^CH\d ", "", tight)

    def _fit(self) -> int:
        """Index of the first spelling that fits the label's width (the last one when none does)."""
        fm, room = self.fontMetrics(), max(0, self.width() - 2)
        return next((i for i, t in enumerate(self._spellings()) if fm.horizontalAdvance(t) <= room), 2)

    def _apply(self) -> None:
        level = max(self._fit(), self.peer._fit() if self.peer is not None else 0)
        shown = self._spellings()[level]
        room = max(0, self.width() - 2)
        if self.fontMetrics().horizontalAdvance(shown) > room:
            shown = self.fontMetrics().elidedText(shown, Qt.TextElideMode.ElideRight, room)
        QtWidgets.QLabel.setText(self, shown if self.width() > 10 else self._full)

    def setText(self, text: str) -> None:
        super().setText(text)
        if self.peer is not None:
            self.peer._apply()


class DeviceCard(QtWidgets.QFrame):
    clicked = QtCore.pyqtSignal(str)
    menu_requested = QtCore.pyqtSignal(str, QtCore.QPoint)

    def __init__(self, sid: str, name: str, color: str, kind: str, sub: str) -> None:
        super().__init__()
        self.sid = sid
        self.kind = kind
        self.setObjectName("deviceCard")
        self.setProperty("selected", False)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        lay = QtWidgets.QHBoxLayout(self)
        lay.setContentsMargins(8, 7, 4, 7)
        lay.setSpacing(8)
        ic = QtWidgets.QLabel()
        ic.setPixmap(icon(CARD_ICONS.get(kind, "uart"), color, 20).pixmap(20, 20))
        ic.setFixedWidth(22)
        lay.addWidget(ic)
        mid = QtWidgets.QVBoxLayout()
        mid.setSpacing(1)
        self.name = ElidedLabel(name)
        self.name.setStyleSheet("font-weight:600;")
        self.sub = StateLabel(sub) if kind == KIND_SCOPE else ElidedLabel(sub)
        self.sub.setProperty("dim", True)
        self.sub.setStyleSheet("font-size:8pt;")
        mid.addWidget(self.name)
        mid.addWidget(self.sub)
        lay.addLayout(mid, 1)
        shrinks = kind in (KIND_ATT, KIND_CHAMBER, KIND_SCOPE)   # channel settings / actual -> setpoint / channel readings: shortened when narrow
        self.value = (ScopeLabel("") if kind == KIND_SCOPE else ChannelsLabel("")) if shrinks else QtWidgets.QLabel("")
        self.value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.value.setStyleSheet(f"color:{color}; font-weight:600;")
        if shrinks:
            f = self.value.font()
            f.setPointSizeF(8.5)
            self.value.setFont(f)
        self.run_state = ScopeLabel("") if kind == KIND_SCOPE else QtWidgets.QLabel("")    # chamber: stopped / running / ALARM; scope: CH2
        self.run_state.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.run_state.setStyleSheet(f"color:{TEXT_DIM}; font-size:8pt;")
        if kind == KIND_SCOPE:
            self.run_state.setFont(self.value.font())
            self.value.peer, self.run_state.peer = self.run_state, self.value
        if kind in (KIND_CHAMBER, KIND_SCOPE):
            right = QtWidgets.QVBoxLayout()
            right.setSpacing(1)
            right.addWidget(self.value)
            right.addWidget(self.run_state)
            lay.addLayout(right)
        else:
            self.run_state.setVisible(False)
            lay.addWidget(self.value)
        self.badge = QtWidgets.QLabel("")                        # power supply: output ON / OFF
        self.badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.badge.setVisible(False)
        lay.addWidget(self.badge)
        self.menu_btn = QtWidgets.QToolButton()
        self.menu_btn.setIcon(icon("dots", TEXT_DIM, 14))
        self.menu_btn.setStyleSheet("QToolButton{border:none;padding:2px;}")
        self.menu_btn.clicked.connect(lambda: self.menu_requested.emit(self.sid, self.menu_btn.mapToGlobal(QtCore.QPoint(0, self.menu_btn.height()))))
        lay.addWidget(self.menu_btn)
        self.color = color

    def set_output(self, on: Optional[bool]) -> None:
        """The ON / OFF pill of a power supply card (None hides it: not connected, state unknown)."""
        self.badge.setVisible(on is not None)
        if on is None:
            return
        self.badge.setText("ON" if on else "OFF")
        self.badge.setToolTip("Output is on" if on else "Output is off")
        col = GREEN if on else TEXT_DIM
        self.badge.setStyleSheet(f"color:{col}; border:1px solid {col}; border-radius:6px; padding:0 5px; font-size:7.5pt; font-weight:700;")

    def set_run_state(self, text: str, alarm: bool = False) -> None:
        """The state line of a chamber card (empty hides it: not connected)."""
        self.run_state.setText(text)
        self.run_state.setVisible(bool(text))
        self.run_state.setStyleSheet(f"color:{ERR if alarm else TEXT_DIM}; font-size:8pt;" + ("font-weight:700;" if alarm else ""))

    def set_second_line(self, text: str) -> None:
        """The CH2 line of an oscilloscope card, in the card's colour (empty hides it: not connected)."""
        self.run_state.setText(text)
        self.run_state.setVisible(bool(text))
        self.run_state.setStyleSheet(f"color:{self.color}; font-weight:600;")

    def resizeEvent(self, ev) -> None:
        super().resizeEvent(ev)
        if isinstance(self.value, ChannelsLabel):               # the name keeps at least 60 % (a chamber: 63 %, a scope: 67 %) of the room
            room = max(60, int(self.width() * (0.37 if self.kind == KIND_CHAMBER else 0.33 if self.kind == KIND_SCOPE else 2 / 5)))
            self.value.setMaximumWidth(room)
            if self.kind == KIND_SCOPE:
                self.run_state.setMaximumWidth(room)

    def set_selected(self, on: bool) -> None:
        self.setProperty("selected", on)
        self.style().unpolish(self)
        self.style().polish(self)

    def mousePressEvent(self, ev) -> None:
        if ev.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.sid)
        elif ev.button() == Qt.MouseButton.RightButton:
            self.menu_requested.emit(self.sid, ev.globalPosition().toPoint())
        super().mousePressEvent(ev)

    def mouseDoubleClickEvent(self, ev) -> None:
        self.menu_requested.emit(self.sid + "|settings", ev.globalPosition().toPoint())


class DevicesSidebar(QtWidgets.QWidget):
    def __init__(self, ctx: AppContext, tabs: WorkspaceTabs) -> None:
        super().__init__()
        self.ctx = ctx
        self.tabs = tabs
        self.setMinimumWidth(236)
        self.setMaximumWidth(340)
        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        self.split = QtWidgets.QSplitter(Qt.Orientation.Vertical)
        self.split.setChildrenCollapsible(False)
        self.split.setHandleWidth(4)
        self.split.setStyleSheet("QSplitter::handle:vertical{background:transparent; border-top:1px solid #24406f; margin:0 14px;}"
                                 "QSplitter::handle:vertical:hover{border-top:2px solid #2f7bff;}")
        root.addWidget(self.split)
        devices = QtWidgets.QWidget()
        devices.setMinimumHeight(120)
        outer = QtWidgets.QVBoxLayout(devices)
        outer.setContentsMargins(10, 4, 10, 0)
        outer.setSpacing(2)
        self.device_menu = [("Detect PPK2 devices…", self.detect_ppk2), ("PPK2 (enter the port)…", lambda: self.add_source(KIND_PPK2, False)),
                            ("Multimeter (OWON, Keithley)…", lambda: self.add_source(KIND_METER, False)),           # one entry per kind of instrument: the model is chosen in its dialog
                            ("Power supply (OWON, Korad, East Tester)…", lambda: self.add_source(KIND_PSU, False)),
                            ("RF attenuator (Mini-Circuits RC4DAT / RC8DAT)…", lambda: self.add_source(KIND_ATT, False)),
                            ("Climate chamber (Vötsch VT 4002)…", lambda: self.add_source(KIND_CHAMBER, False)),
                            ("Oscilloscope (OWON, Hantek, Tektronix DPO4034)…", lambda: self.add_source(KIND_SCOPE, False)),
                            ("Function generator (UNI-T UTG932E)…", lambda: self.add_source(KIND_AWG, False)),
                            ("LuxProbe (camera)…", lambda: self.add_source(KIND_LUXPROBE, False)),
                            ("Otii Arc / Arc Pro…", lambda: self.add_source(KIND_OTII, False))]
        if self.ctx.simulate:
            self.device_menu += [None] + [(f"Simulated {label}…", lambda k=kind: self.add_source(k, True))
                                          for label, kind in SIMULATED_SOURCES if kind != KIND_UART]
        self.log_menu = [("Detect UART ports…", self.detect_uart), ("UART (enter the port)…", lambda: self.add_source(KIND_UART, False))]
        if self.ctx.simulate:
            self.log_menu += [None, ("Simulated UART…", lambda: self.add_source(KIND_UART, True))]
        # scrollable device area
        self.scroll = QtWidgets.QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.body = QtWidgets.QWidget()
        self.body_lay = QtWidgets.QVBoxLayout(self.body)
        self.body_lay.setContentsMargins(0, 0, 4, 0)
        self.body_lay.setSpacing(6)
        self.scroll.setWidget(self.body)
        outer.addWidget(self.scroll, 1)
        self.split.addWidget(devices)
        # automation buttons (the draggable border above resizes devices vs automation)
        self.automation = AutomationPanel(ctx)
        self.automation.setMinimumHeight(90)
        self.split.addWidget(self.automation)
        self.split.setStretchFactor(0, 3)
        self.split.setStretchFactor(1, 2)
        saved = ctx.settings.prefs.get("sidebar_split")
        self.split.setSizes([int(x) for x in saved] if saved and len(saved) == 2 else [620, 330])
        self.split.splitterMoved.connect(self._split_moved)

        self._cards: Dict[str, DeviceCard] = {}
        self._scope_cache: Dict[str, tuple] = {}                 # scope id -> (frame key, card lines): a frame is measured once
        self._selected = ""
        ctx.sources_changed.connect(self.rebuild)
        ctx.sessions_changed.connect(self.rebuild)
        self.rebuild()

    # --------------------------------------------------------------------------- build
    def _clear_body(self) -> None:
        while self.body_lay.count():
            it = self.body_lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()

    def rebuild(self) -> None:
        self._clear_body()
        self._cards.clear()
        specs = list(self.ctx.manager.specs.values())
        ppk = [s for s in specs if s.kind in POWER_KINDS or s.kind in INSTRUMENT_KINDS or s.kind in SCOPE_KINDS or s.kind in VISION_KINDS]
        uart = [s for s in specs if s.kind == KIND_UART]
        self.body_lay.addWidget(section("Devices", "wave", ("Add", self.device_menu, "Find connected devices or add one by hand")))
        if not ppk:
            self.body_lay.addWidget(self._hint("No devices yet - press Add"))
        for s in ppk:
            self._add_card(s)
        self.body_lay.addWidget(section("Logs", "uart", ("Add", self.log_menu, "List the serial ports and add the ones you pick")))
        if not uart:
            self.body_lay.addWidget(self._hint("No logs yet - press Add"))
        for s in uart:
            self._add_card(s)
        recs = [s for s in self.ctx.sessions.values() if s.kind == "recording"]
        if recs:
            self.body_lay.addWidget(section("Recordings", "chart"))
        for sess in recs:
            self.body_lay.addWidget(self._recording_card(sess))
        self.body_lay.addStretch(1)
        if self._selected not in self._cards and self._cards:
            self._selected = next(iter(self._cards))
        for sid, c in self._cards.items():
            c.set_selected(sid == self._selected)
        self.update_status()

    def _hint(self, text: str) -> QtWidgets.QLabel:
        l = QtWidgets.QLabel(text)
        l.setWordWrap(True)
        l.setProperty("dim", True)
        l.setStyleSheet("font-size:8.5pt;")
        return l

    def _add_card(self, s: SourceSpec) -> None:
        if s.kind == KIND_PPK2:
            port = "simulated" if s.simulated else (s.ppk2().port or "no port")
            sub = f"{port}   {s.ppk2().mode}"
        elif s.kind == KIND_OTII:
            o = s.otii()
            sub = "simulated" if s.simulated else connection_summary(o)
            if o.uart_log and not s.simulated:                 # the target's own UART is being captured too
                sub += f"   UART {int(o.uart_baudrate)}"
        elif s.kind in INSTRUMENT_KINDS:
            sub = self._instrument_sub(s, s.meter().function if s.kind == KIND_METER else "")
        elif s.kind == KIND_SCOPE:
            sub = self._scope_sub(s, None)
        elif s.kind in VISION_KINDS:
            sub = self._luxprobe_sub(s, None)
        else:
            u = s.uart()
            sub = f"{'simulated' if s.simulated else (u.port or 'no port')}   {u.baudrate}"
        card = DeviceCard(s.id, s.name, s.color, s.kind, sub)
        card.clicked.connect(self._select)
        card.menu_requested.connect(self._menu)
        self._cards[s.id] = card
        self.body_lay.addWidget(card)

    @staticmethod
    def _scope_sub(s: SourceSpec, state: Optional[dict]) -> str:
        """The scope's model and, once connected, what it is doing ("VDS1022  ·  Run 12 fps", "Stop", "Roll"); a simulated one says so."""
        model = SCOPE_MODELS.get(s.scope().model, SCOPE_MODELS["vds1022"])["label"].split()[-1]
        if not state:
            return f"{model}  ·  simulated" if s.simulated else model
        run, fps = state.get("run", "stop"), float(state.get("fps") or 0.0)
        if state.get("busy"):
            text = "Calibrating"
        elif state.get("roll") and run != "stop":
            text = "Roll"
        elif run == "run":
            text = "Run" + (f" {fps:.0f} fps" if fps >= 0.95 else f" {fps:.1f} fps" if fps > 0 else "")
        else:
            text = run.capitalize()
        return f"{model}  ·  {text}"

    @staticmethod
    def _luxprobe_sub(s: SourceSpec, state: Optional[dict]) -> str:
        """Where the LuxProbe's pictures come from and, once connected, how many regions it reads at what rate ("Simulated panel  ·  7 regions  ·  10 fps")."""
        p = s.luxprobe()
        where = "Simulated panel" if s.simulated else (p.camera.replace("\\", "/").rsplit("/", 1)[-1] or "default camera") if p.backend == "file" or p.camera else LUXPROBE_BACKENDS.get(p.backend, p.backend)
        n = region_count(s)
        text = f"{where}  ·  {n} region{'s' if n != 1 else ''}"
        if state and state.get("connected"):
            fps = float(state.get("fps") or 0.0)
            text += f"  ·  {fps:.0f} fps" if fps >= 0.95 else (f"  ·  {fps:.1f} fps" if fps > 0 else "")
        return text

    @staticmethod
    def _instrument_sub(s: SourceSpec, function: str) -> str:
        """Where the instrument is reached, then its model (when not the OWON default) and, for a multimeter, its function."""
        if s.kind == KIND_CHAMBER:
            return "simulated" if s.simulated else f"{s.chamber().port or 'no port'}  ·  addr {s.chamber().address:02d}"
        if s.kind == KIND_ATT:
            return "simulated" if s.simulated else (s.att().host or "no address")
        if s.kind == KIND_AWG:
            p = s.awg()
            where = {"tcp": p.host or "no address", "visa": p.visa_resource or "no resource"}.get(p.connection, p.port or "no port")
            return "simulated" if s.simulated else f"{where}  ·  {AWG_MODELS.get(p.model, {'label': p.model})['label'].split()[-1]}"
        if s.kind == KIND_METER:
            p = s.meter()
            where = p.port or "no port"
            if p.model == "dmm6500":
                where = {"tcp": p.host or "no address", "visa": p.visa_resource or "no resource"}.get(p.connection, where)
            model = "" if p.model == "xdm1041" else METER_MODELS.get(p.model, p.model).split()[-1]
            tail = " ".join(x for x in (model, XDM_FUNCTIONS.get(function, ("", "", function, False))[2]) if x)
        else:
            p = s.psu()
            where = p.port or "no port"
            tail = "" if p.model == "spe6053" else PSU_MODELS.get(p.model, {"label": p.model})["label"].split()[-1]
        where = "simulated" if s.simulated else where
        return f"{where}   {tail}" if tail else where

    def _recording_card(self, sess) -> QtWidgets.QWidget:
        card = QtWidgets.QFrame()
        card.setObjectName("deviceCard")
        lay = QtWidgets.QHBoxLayout(card)
        lay.setContentsMargins(10, 6, 4, 6)
        l = QtWidgets.QVBoxLayout()
        n = ElidedLabel(f"▶ {sess.name}")
        n.setStyleSheet("font-weight:600;")
        n_inst = len(sess.series_ids())
        d = ElidedLabel(f"{len(sess.stream_ids())} PPK2 · {len(sess.uart_ids())} UART" + (f" · {n_inst} instrument" if n_inst else "")
                             + (" · recovered" if sess.meta.get("interrupted") else ""))
        d.setProperty("dim", True)
        l.addWidget(n)
        l.addWidget(d)
        lay.addLayout(l, 1)
        x = QtWidgets.QToolButton()
        x.setIcon(icon("close", TEXT_DIM, 12))
        x.setToolTip("Close this recording")
        x.clicked.connect(lambda _=False, sid=sess.id: self.ctx.close_session(sid))
        lay.addWidget(x)
        return card

    def _split_moved(self, *_a) -> None:
        self.ctx.settings.prefs["sidebar_split"] = [int(x) for x in self.split.sizes()]

    # --------------------------------------------------------------------------- status
    def update_status(self) -> None:
        snaps = self.ctx.manager.snapshot()
        for sid, card in self._cards.items():
            h, spec = snaps.get(sid), self.ctx.manager.specs.get(sid)
            if h is None or spec is None:
                continue
            running = h.state == SourceState.RUNNING
            if spec.kind in POWER_KINDS:
                if running:
                    card.value.setText(self._live_current(sid))
                    card.value.setStyleSheet(f"color:{card.color}; font-weight:600;")
                else:
                    card.value.setText(h.state.value)
                    card.value.setStyleSheet(f"color:{STATE_COLORS.get(h.state.value, TEXT_DIM)};")
            elif spec.kind in INSTRUMENT_KINDS:
                state = self.ctx.manager.instrument_state(sid) if running else {}
                if running:
                    card.value.setText(self._live_reading(spec, sid))
                    card.value.setStyleSheet(f"color:{card.color}; font-weight:600;")
                else:
                    card.value.setText(h.state.value)
                    card.value.setStyleSheet(f"color:{STATE_COLORS.get(h.state.value, TEXT_DIM)};")
                if spec.kind == KIND_PSU:
                    switch = spec.psu().output_switch()                  # (a supply without a switch has no state to show)
                    card.set_output(bool(state["output"]) if running and "output" in state and switch else None)
                elif spec.kind == KIND_CHAMBER:
                    alarm = bool(state.get("error"))
                    card.set_run_state("" if not running else "ALARM" if alarm else "running" if state.get("running") else "stopped", alarm)
                elif spec.kind == KIND_METER and running and state.get("function"):
                    card.sub.setText(self._instrument_sub(spec, state["function"]))
            elif spec.kind in SCOPE_KINDS:
                state = self.ctx.manager.scope_state(sid) if running else {}
                if running:                                                          # (a connected scope's card says what it is doing in its sub line; the channel readings are in the tooltip)
                    card.value.setText("")
                    card.set_second_line("")
                else:
                    card.value.setText(h.state.value)
                    card.value.setStyleSheet(f"color:{STATE_COLORS.get(h.state.value, TEXT_DIM)};")
                    card.set_second_line("")
                card.sub.setText(self._scope_sub(spec, state))
            elif spec.kind in VISION_KINDS:
                state = self.ctx.manager.luxprobe_state(sid) if running else {}
                card.value.setText("" if running else h.state.value)                 # (a running probe's card says what it is doing in its sub line; the readings are in the tooltip)
                card.value.setStyleSheet(f"color:{STATE_COLORS.get(h.state.value, TEXT_DIM)};")
                card.sub.setText(self._luxprobe_sub(spec, state))
            else:
                card.value.setText("Connected" if running else h.state.value)
                card.value.setStyleSheet(f"color:{GREEN if running else STATE_COLORS.get(h.state.value, TEXT_DIM)}; font-size:8.5pt;")
            tip = [f"State: {h.state.value}"]
            if spec.kind in POWER_KINDS:
                tip.append(f"Rate: {h.rate_hz / 1000:.1f} kSa/s   dropped: {h.dropped_exact:,} (+~{h.dropped_estimated:,} est.)")
            elif spec.kind in INSTRUMENT_KINDS:
                tip.append(f"Rate: {h.rate_hz:.1f} readings/s")
                notes = h.notes if isinstance(getattr(h, "notes", None), dict) else {}
                if notes.get("device"):
                    tip.append(f"Device: {notes['device']}")
                if notes.get("warning"):
                    tip.append(f"Warning: {notes['warning']}")
                if spec.kind == KIND_CHAMBER and state.get("error"):
                    text = state.get("error_text") or "the chamber reports an alarm"
                    if notes.get("warning") == text:
                        tip.pop()                                 # the alarm line replaces the identical warning line
                    tip.append(f"ALARM: {text}")
                if spec.kind == KIND_ATT and running:
                    st = self.ctx.live.series.get(sid)
                    last = st.latest() if st is not None else None
                    if last is not None:
                        tip.append("Attenuation: " + ", ".join(f"CH{i + 1} {float(v):g} dB" for i, v in enumerate(last[1][:4])))
            elif spec.kind in SCOPE_KINDS:
                tip.append(f"Rate: {h.rate_hz:.1f} frames/s")
                notes = h.notes if isinstance(getattr(h, "notes", None), dict) else {}
                for key, label in (("device", "Device"), ("serial", "Serial"), ("hardware", "Hardware"), ("fpga", "FPGA"),
                                   ("firmware", "Firmware"), ("warning", "Warning")):
                    if notes.get(key):
                        tip.append(f"{label}: {notes[key]}")
                if running:
                    tip.append("   ".join(self._scope_lines(sid)))
                p = spec.scope()
                isolated = " (isolated inputs)" if SCOPE_MODELS.get(p.model, {}).get("isolated") else ""
                tip.append(f"Highest input voltage: {p.max_input_v:g} V with a x1 probe{isolated}")
            elif spec.kind in VISION_KINDS:
                tip.append(f"Pictures: {h.rate_hz:.1f} analysed per second")
                notes = h.notes if isinstance(getattr(h, "notes", None), dict) else {}
                if notes.get("camera"):
                    tip.append(f"Camera: {notes['camera']}")
                props = (state.get("properties") or {}) if running else {}
                for name, prop in list(props.items())[:14]:
                    tip.append(f"{name}: {(prop['text'] + ' ' + prop['unit']).strip() if prop['valid'] else '--'}")
                if len(props) > 14:
                    tip.append(f"... and {len(props) - 14} more")
            else:
                tip.append(f"Lines: {h.lines_total:,}")
            if h.last_error:
                tip.append(f"Last error: {h.last_error}")
            card.setToolTip("\n".join(tip))

    def _scope_lines(self, sid: str) -> Tuple[str, str]:
        """The CH1 and CH2 readings of a connected scope (the card's tooltip), measured on its newest frame: the frequency of a periodic signal,
        else its peak-to-peak voltage ("CH1 1.00 kHz", "CH2 1.80 Vpp")."""
        store = self.ctx.live.scopes.get(sid)
        frame = store.latest() if store is not None else None
        key = (getattr(frame, "seq", None), getattr(frame, "t_ns", None))
        if self._scope_cache.get(sid, (None,))[0] == key:
            return self._scope_cache[sid][1]
        lines = []
        for ch in SCOPE_CHANNELS:
            y = frame.channels.get(ch) if frame is not None else None
            if frame is None:
                text = "—"
            elif y is None:
                text = "off"
            else:
                try:
                    m = measure(y, frame.sample_rate, ("freq", "pk2pk"))
                except Exception:                               # a damaged frame must not stop the card from updating
                    m = {"freq": float("nan"), "pk2pk": float("nan")}
                f, vpp = m["freq"], m["pk2pk"]
                text = _si(f, "Hz") if f == f and f > 0 else _si(vpp, "Vpp") if vpp == vpp else "—"
            lines.append(f"{ch} {text}")
        self._scope_cache[sid] = (key, (lines[0], lines[1]))
        return lines[0], lines[1]

    def _live_current(self, sid: str) -> str:
        st = self.ctx.live.streams.get(sid)
        if st is None:
            return ""
        r = st.time_range()
        if not r:
            return "—"
        res = st.stats(r[1] - 80_000_000, r[1])
        return "—" if res is None or res.n_valid == 0 else format_quantity(res.mean_ua, "uA", 3)

    def _live_reading(self, spec: SourceSpec, sid: str) -> str:
        """The newest reading: a multimeter in the unit of its function, a supply as measured volts, an attenuator as its dB settings (one per channel)."""
        st = self.ctx.live.series.get(sid)
        last = st.latest() if st is not None else None
        if last is None:
            return "—"
        t_ns, vals = last
        if spec.kind == KIND_ATT:
            return " · ".join("–" if v != v else f"{float(v):g}" for v in vals) + " dB"
        if spec.kind == KIND_AWG:                              # the channels that are on, with their frequency
            chans = self.ctx.manager.instrument_state(sid).get("channels", {})
            on = [f"CH{n} {format_quantity(float(c['frequency']), 'Hz', 3)}" for n, c in sorted(chans.items()) if c.get("output") and "frequency" in c]
            return " · ".join(on) if on else "outputs off"
        if spec.kind == KIND_PSU:
            return f"{float(vals[0]):.3f} V"
        if spec.kind == KIND_CHAMBER:
            return " → ".join("--" if v != v else f"{float(v):.1f}" for v in vals[:2]) + " °C"
        return fmt_value(float(vals[0]), st.channels_at(t_ns)[0].unit)

    # --------------------------------------------------------------------------- actions
    def _select(self, sid: str) -> None:
        self._selected = sid
        for k, c in self._cards.items():
            c.set_selected(k == sid)
        self.ctx.set_focus_source(sid)

    def _selected_id(self) -> Optional[str]:
        return self._selected if self._selected in self.ctx.manager.specs else None

    def _menu(self, key: str, pos: QtCore.QPoint) -> None:
        sid = key.split("|")[0]
        if key.endswith("|settings"):
            self._select(sid)
            self.configure_selected()
            return
        self._select(sid)
        m = QtWidgets.QMenu(self)
        mgr = self.ctx.manager
        active = mgr.is_active(sid)
        a = m.addAction("Connect", lambda: mgr.connect(sid))
        a.setEnabled(not active)
        b = m.addAction("Disconnect", lambda: self._async(lambda: mgr.disconnect(sid)))
        b.setEnabled(active)
        m.addAction("Reconnect", lambda: mgr.reconnect(sid))
        m.addSeparator()
        spec = mgr.specs.get(sid)
        if spec is not None and (spec.kind in POWER_KINDS or spec.kind in INSTRUMENT_KINDS):
            m.addAction("Open dedicated cards (new tab)", lambda: self.tabs.open_device_tab(sid))
        elif spec is not None and spec.kind in SCOPE_KINDS:
            m.addAction("Open Oscilloscope", lambda: self.open_scope(sid))
        elif spec is not None and spec.kind in VISION_KINDS:
            m.addAction("Open LuxProbe", lambda: self.tabs.open_preset("luxprobe", sid))
        elif spec is not None:
            m.addAction("Add a log card for this UART", lambda: self._add_uart_card(sid, spec.name))
        m.addSeparator()
        m.addAction("Settings…", self.configure_selected)
        m.addAction("Remove", self.remove_selected)
        m.exec(pos)

    def open_scope(self, sid: str) -> None:
        """Open (or focus) the Oscilloscope tab for this scope; says so in the status bar when that tab is not available."""
        from . import workspace
        try:
            if "scope" not in workspace.TAB_PRESETS:
                raise LookupError("the Oscilloscope tab is not available in this build")
            open_preset = self.tabs.open_preset
            if len(inspect.signature(open_preset).parameters) > 1:
                open_preset("scope", sid)
            else:
                open_preset("scope")
        except Exception as exc:                                 # opening a tab must never take the sidebar down
            self.ctx.status_message.emit(f"Cannot open the Oscilloscope: {exc}")

    def _add_uart_card(self, sid: str, name: str) -> None:
        tab = self.tabs.current_tab()
        if tab is None:
            return
        sync = "A" if tab.sync_switch.isChecked() else ""
        anchor = next((d for d in tab.docks.values() if d.panel.panel_type == "uart_log"), None)
        tab.add_panel("uart_log", {"sources": [sid], "title": f"UART - {name}", "sync_group": sync}, split_with=anchor)

    def _async(self, fn) -> None:
        from .workers import run_task
        run_task(lambda c, p: fn())

    def next_color(self, kind: str) -> str:
        return next_color(kind, {s.color for s in self.ctx.manager.specs.values()})

    def next_name(self, prefix: str) -> str:
        n = 1
        names = {s.name for s in self.ctx.manager.specs.values()}
        while f"{prefix} #{n}" in names:
            n += 1
        return f"{prefix} #{n}"

    def add_source(self, kind: str, simulated: bool, model: str = "") -> Optional[SourceSpec]:
        """Ask for the settings of a new source (``model`` opens its dialog with a non-default multimeter / supply chosen - the menus leave the choice to the dialog's
        Model box) and add it; nothing is connected."""
        base = ("Sim " if simulated else "") + {KIND_PPK2: "PPK2", KIND_OTII: "Otii", KIND_METER: "DMM", KIND_PSU: "PSU", KIND_ATT: "ATT",
                                                KIND_CHAMBER: "chamber" if simulated else "Chamber",
                                                KIND_SCOPE: "scope" if simulated else "Scope", KIND_LUXPROBE: "LuxProbe",
                                                KIND_AWG: "Generator"}.get(kind, "UART")
        extra = {"power_on_start": True} if simulated and kind == KIND_OTII else dict(MODEL_PRESETS.get(model, {}))
        spec = SourceSpec.new(kind, self.next_name(base), self.next_color(kind), simulated, **extra)
        if simulated and kind in (KIND_PPK2, KIND_UART):
            n = len(self.ctx.manager.specs)
            spec.sim = SimParams(seed=n + 1, sleep_ua=3.2 * (1 + 6 * (n % 3)), period_s=1.0 + 0.4 * (n % 3)).to_dict()
        spec = edit_source_dialog(self, spec)
        if spec is None:
            return None
        self.ctx.manager.add(spec)
        self.ctx.sources_changed.emit()
        self.ctx.save_settings()
        return spec

    def _free_names(self, prefix: str):
        """A function giving the i-th unused default name ("UART #1", "UART #3", ...)."""
        taken = {s.name for s in self.ctx.manager.specs.values()}
        free, n = [], 1
        while len(free) < 64:
            if f"{prefix} #{n}" not in taken:
                free.append(f"{prefix} #{n}")
            n += 1
        return lambda i: free[i] if i < len(free) else f"{prefix} #{100 + i}"

    def detect_ppk2(self) -> None:
        configured = lambda: {s.ppk2().port for s in self.ctx.manager.specs.values() if s.kind == KIND_PPK2 and not s.simulated}
        dlg = PortPickerDialog(
            self, "Detect PPK2 devices",
            "Tick the PPK2 devices to add.",
            detect_ppk2, uart=False, names=self._free_names("PPK2"), configured=configured,
            details="A PPK2 can show up as more than one serial interface with the same serial number - the one the PPK2 "
                    "library recognises is ticked by default; if connecting fails, try the other.\nPorts are only listed, not opened.")
        if dlg.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return
        added = []
        for p in dlg.checked_ports():
            spec = SourceSpec.new(KIND_PPK2, p["name"], self.next_color(KIND_PPK2))
            spec.params = {"port": p["device"]}
            self.ctx.manager.add(spec)
            added.append(spec)
        if not added:
            return
        self.ctx.sources_changed.emit()
        self.ctx.save_settings()
        if dlg.connect_now.isChecked():
            for spec in added:
                self.ctx.manager.connect(spec.id)
        self.ctx.status_message.emit(f"Added {len(added)} PPK2 device{'s' if len(added) != 1 else ''}")

    def detect_uart(self) -> None:
        configured = lambda: {s.uart().port for s in self.ctx.manager.specs.values() if s.kind == KIND_UART and not s.simulated}
        dlg = PortPickerDialog(
            self, "Detect UART ports",
            "Tick the serial ports to add and choose each baud rate.",
            detect_uart_ports, uart=True, names=self._free_names("UART"), configured=configured,
            details="Added as 8N1; data bits, parity and line ending can be changed later in the source's settings.\n"
                    "Ports are only listed, not opened; the PPK2's own interfaces are left out.")
        if dlg.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return
        added = []
        for p in dlg.checked_ports():
            spec = SourceSpec.new(KIND_UART, p["name"], self.next_color(KIND_UART))
            spec.params = UartParams(port=p["device"], baudrate=p["baud"]).to_dict()
            self.ctx.manager.add(spec)
            added.append(spec)
        if not added:
            return
        self.ctx.sources_changed.emit()
        self.ctx.save_settings()
        if dlg.connect_now.isChecked():
            for spec in added:
                self.ctx.manager.connect(spec.id)
        self.ctx.status_message.emit(f"Added {len(added)} UART source{'s' if len(added) != 1 else ''}")

    def configure_selected(self) -> None:
        sid = self._selected_id()
        if sid is None:
            return
        spec = self.ctx.manager.specs[sid]
        new = edit_source_dialog(self, SourceSpec.from_dict(spec.to_dict()))
        if new is None:
            return
        self.ctx.manager.update_spec(new)
        self.ctx.sources_changed.emit()
        self.ctx.save_settings()

    def remove_selected(self) -> None:
        sid = self._selected_id()
        if sid is None:
            return
        name = self.ctx.manager.specs[sid].name
        if QtWidgets.QMessageBox.question(self, "Remove device", f"Remove {name}? Data already recorded stays in the recording; "
                                          f"the live buffer for it is discarded.") != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        self.ctx.manager.remove(sid)
        self.ctx.sources_changed.emit()
        self.ctx.save_settings()

    def connect_all(self) -> None:
        self.ctx.manager.connect_all()
        self.update_status()

    def disconnect_all(self) -> None:
        self.ctx.manager.disconnect_all()
        self.update_status()
