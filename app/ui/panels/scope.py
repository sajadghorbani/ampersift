"""Oscilloscope card: the waveform of an OWON VDS1022 / VDS1022I (or a simulated scope) with run controls, trigger, cursors,
measurements, math / FFT, serial decoding and every acquisition setting.

Layout: a top bar (Run / Stop / Single, Force, Autoset, timebase, readouts, status), the waveform (``scope_view.ScopeView``) over
the Measurements / Cursors / Channels / Decode tabs, and the Channel / Trigger / Acquisition / Math settings tabs on the right
(``scope_controls``). The instrument's settings live in the manager (``scope_state`` / ``scope_command("set_settings")``): a
control change is merged into a local copy at once (the markers move immediately) and sent from a pool thread, the controls
follow the scope's state again when the user is not editing them. Display options (averaging, persistence, math, FFT, cursors,
measurement and decode choices) belong to the card and are saved with the layout.

Frames reach the card through the ScopeStore listener on the worker thread; the listener only wakes the UI thread, which repaints
at most ``MAX_HZ`` times a second, so the UI stays responsive at the scope's frame rate. A scope in roll mode shows the newest
``timebase`` seconds of the store's roll buffer; a stopped scope or a recording shows ``latest()`` / ``frame_near()``.
"""
from __future__ import annotations

import collections
import copy
import time
from typing import Dict, List, Optional, Tuple

import numpy as np
from PyQt6 import QtCore, QtGui, QtWidgets

from ...analysis import scope_measure as sm
from ...core.errors import VoltageControlError
from ...devices.scope import ScopeFrame
from ...devices.specs import SCOPE_DIVS_Y, SCOPE_MODELS, ScopeSettings
from ...storage.scope_store import ScopeStore, export_frame_csv
from .. import theme
from ..chartkit import fill_device_menu
from ..context import AppContext, SourceRef
from ..workers import run_task
from .base import Panel
from .scope_controls import (DEFAULT_MEASURES, PAIR_MEASURES, BottomTabs, SettingsPanel, TopBar, fmt_per_div)
from .scope_view import CH_COLORS, ScopeView, TraceMap, fmt_si

Qt = QtCore.Qt
MAX_HZ = 30                                           # most waveform repaints per second
ANALYSIS_S = 0.2                                      # measurements / decode are refreshed at most this often
ROLL_POINTS = 1400                                    # most points per trace of a roll window
NOTICE_S = 9.0                                        # how long an error notice stays
DEFAULT_DISP = {
    "average": 1, "persist": 0.0, "selected": "CH1",
    "math_on": False, "math_op": "CH1-CH2", "math_scale": 1.0, "math_pos": 0.5,
    "fft_on": False, "fft_source": "CH1", "fft_window": "hann", "fft_unit": "dBV", "fft_span": 1.0,
    "cursors_x": False, "cursors_y": False, "x1": None, "x2": None, "y1": 3.5, "y2": 6.5,
    "measures": list(DEFAULT_MEASURES), "measure_window": "frame", "measure_source": "app",
    "decode": {"protocol": "", "source": "CH1", "sda": "CH2", "baud": 9600, "bits": 8, "parity": "N", "stop": 1.0,
               "idle_high": True, "msb": False},
    "bottom_tab": 0, "settings_visible": True,
}


class _Bridge(QtCore.QObject):
    """Carries the worker thread's "a frame arrived" call to the UI thread."""
    wake = QtCore.pyqtSignal()
    scope_measured = QtCore.pyqtSignal(object)            # (values, stamp, error) read by the scope itself, from a helper thread


def deep_merge(base: dict, extra: dict) -> dict:
    out = dict(base)
    for k, v in extra.items():
        out[k] = deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


class OscilloscopePanel(Panel):
    panel_type = "scope"
    default_title = "Oscilloscope"
    has_header = False

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        self.ref: Optional[SourceRef] = None
        self._pending_ref: Optional[SourceRef] = None
        self.pinned = False
        self.disp: Dict = copy.deepcopy(DEFAULT_DISP)
        self.settings = ScopeSettings().normalised()
        self.state: dict = {}
        self._frame_settings_key = None
        self._editable = True
        self._controls_stale = False                        # a control was skipped by the last load (the user was editing it)
        self._store: Optional[ScopeStore] = None
        self._tick = 0
        self._frame: Optional[ScopeFrame] = None           # the frame shown (averaged)
        self._traces: Dict[str, Tuple[np.ndarray, np.ndarray]] = {}
        self._rate = 1.0
        self._roll = False
        self._extent = (-5e-3, 5e-3)
        self._painted_key = None
        self._analysis_t = 0.0
        self._analysis_key = None
        self._disp_rev = 0
        self._settings_rev = 0
        self._avg: collections.deque = collections.deque()
        self._avg_sum: Dict[str, np.ndarray] = {}
        self._avg_key = None
        self._last_frame: Optional[ScopeFrame] = None
        self._busy = False                                  # a long device command (autoset, calibrate, flash) runs
        self._notice_until = 0.0
        self._pending_changes: dict = {}
        self._inflight = False
        self._run_pending: Optional[tuple] = None                       # (run state, deadline) of a command the device has not confirmed
        self._last_edit = 0.0
        self._tasks: list = []
        self._auto_hidden = False
        self._wake_flag = False
        self._export_task = None

        # ---------------------------------------------------------------- widgets
        self.top = TopBar()
        self._root.addWidget(self.top)
        self.note = QtWidgets.QLabel("")
        self.note.setContentsMargins(12, 0, 12, 4)
        self.note.setWordWrap(True)
        self.note.setVisible(False)
        self._root.addWidget(self.note)

        self.view = ScopeView()
        self.bottom = BottomTabs(self.disp)
        self.settings_panel = SettingsPanel(self.disp)
        self.vsplit = QtWidgets.QSplitter(Qt.Orientation.Vertical)
        self.vsplit.setChildrenCollapsible(False)
        self.vsplit.addWidget(self._framed(self.view))
        self.vsplit.addWidget(self._framed(self.bottom, margins=(8, 2, 8, 6)))
        self.vsplit.setStretchFactor(0, 1)
        self.vsplit.setStretchFactor(1, 0)
        self.hsplit = QtWidgets.QSplitter(Qt.Orientation.Horizontal)
        self.hsplit.setChildrenCollapsible(False)
        self.hsplit.addWidget(self.vsplit)
        self.settings_frame = self._framed(self.settings_panel, margins=(4, 2, 4, 4))
        self.settings_frame.setMinimumWidth(236)
        self.settings_frame.setMaximumWidth(380)
        self.hsplit.addWidget(self.settings_frame)
        self.hsplit.setStretchFactor(0, 1)
        self.hsplit.setStretchFactor(1, 0)
        self.hsplit.setContentsMargins(8, 0, 8, 8)
        self._root.addWidget(self.hsplit, 1)
        self._sizes_set = False

        self.bridge = _Bridge()
        self.bridge.wake.connect(self._on_wake)
        self.bridge.scope_measured.connect(self._on_scope_measured)
        self._scope_vals: Dict[str, Dict[str, Optional[float]]] = {}
        self._scope_note = ""
        self._scope_busy = False
        self._scope_t = 0.0
        self.throttle = QtCore.QTimer(self)
        self.throttle.setSingleShot(True)
        self.throttle.timeout.connect(self._paint_if_needed)
        self.send_timer = QtCore.QTimer(self)
        self.send_timer.setSingleShot(True)
        self.send_timer.setInterval(45)
        self.send_timer.timeout.connect(self._flush)
        self.note_timer = QtCore.QTimer(self)
        self.note_timer.setSingleShot(True)
        self.note_timer.timeout.connect(self._hide_note)

        # ---------------------------------------------------------------- wiring
        t = self.top
        t.run.connect(lambda: self._command("run"))
        t.stop.connect(lambda: self._command("stop"))
        t.single.connect(lambda: self._command("single"))
        t.force.connect(lambda: self._command("force"))
        t.autoset.connect(self._autoset)
        t.timebase.connect(lambda per_div: self._edit({"time_per_div": per_div}))
        t.settings_toggled.connect(self._show_settings)
        sp = self.settings_panel
        sp.changed.connect(self._edit)
        sp.display_changed.connect(self._display_changed)
        sp.clear_persistence.connect(self.view.clear_persistence)
        sp.calibrate_requested.connect(self._calibrate)
        sp.flash_requested.connect(self._flash)
        sp.select_channel.connect(self.select_channel)
        v = self.view
        v.offset_changed.connect(self._offset_dragged)
        v.offset_released.connect(lambda _c: self._flush())
        v.level_changed.connect(lambda volts: self._edit({"trigger": {"level": volts}}))
        v.position_changed.connect(lambda pos: self._edit({"trigger": {"position": pos}}))
        v.trigger_released.connect(self._flush)
        v.cursors_changed.connect(self._cursors_dragged)
        v.channel_clicked.connect(self.select_channel)
        v.wheel_turned.connect(self._wheel)
        self.bottom.measure.changed.connect(self._display_rewrite)
        self.bottom.cursors.changed.connect(self._cursor_edited)
        self.bottom.decode.changed.connect(self._display_rewrite)
        self.bottom.currentChanged.connect(self._tab_changed)
        for key, fn in (("Space", self._toggle_run), ("S", lambda: self._command("single")), ("F", lambda: self._command("force")),
                        ("A", self._autoset)):
            QtGui.QShortcut(QtGui.QKeySequence(key), self, activated=fn, context=Qt.ShortcutContext.WidgetWithChildrenShortcut)
        ctx.sources_changed.connect(self._pick_default)
        ctx.sessions_changed.connect(self._pick_default)
        ctx.playhead_changed.connect(self._invalidate)
        ctx.focus_source_changed.connect(self._focus_changed)
        ctx.mode_changed.connect(self._invalidate)
        self.settings_panel.load_display()
        self._pick_default()

    @staticmethod
    def _framed(w: QtWidgets.QWidget, margins=(0, 0, 0, 0)) -> QtWidgets.QFrame:
        f = QtWidgets.QFrame()
        f.setObjectName("card")
        lay = QtWidgets.QVBoxLayout(f)
        lay.setContentsMargins(*margins)
        lay.setSpacing(0)
        lay.addWidget(w)
        return f

    # ================================================================== device
    def _live(self) -> bool:
        return self.ref is not None and self.ref[0] == "live"

    def _refs(self) -> List[SourceRef]:
        out: List[SourceRef] = []
        for sid, sess in self.ctx.sessions.items():
            out.extend((sid, s) for s in sess.scope_ids())
        return out

    def store(self) -> Optional[ScopeStore]:
        if self.ref is None:
            return None
        sess = self.ctx.session(self.ref[0])
        return sess.scopes.get(self.ref[1]) if sess else None

    def spec(self):
        return self.ctx.manager.specs.get(self.ref[1]) if self._live() else None

    def _pick_default(self) -> None:
        refs = self._refs()
        if self._pending_ref is not None and self._pending_ref in refs:
            self.ref, self._pending_ref = self._pending_ref, None
        elif self.ref not in refs:
            if self._pending_ref is not None:
                self.ref = None
            else:
                focus = ("live", self.ctx.focus_source)
                self.ref = focus if focus in refs else (refs[0] if refs else None)
        self._attach()
        self._retitle()
        self._reset_run_state()
        self._invalidate()

    def _focus_changed(self, source_id: str) -> None:
        ref = ("live", source_id)
        if not self.pinned and ref in self._refs() and ref != self.ref:
            self.set_device(ref)

    def set_device(self, ref: SourceRef) -> None:
        if ref != self.ref:
            self.ref, self._pending_ref = ref, None
            self._attach()
            self._retitle()
            self._reset_run_state()
            self._invalidate()

    def _reset_run_state(self) -> None:
        """Forget what belongs to the previous scope: frames being averaged, persistence, pending edits, the cursors."""
        self._avg.clear()
        self._avg_sum.clear()
        self._avg_key = None
        self._last_frame = None
        self._frame = None
        self._traces = {}
        self._pending_changes = {}
        self.view.clear_persistence()
        self.view.set_decoded([], "CH1")
        self.state = {}
        self.disp["x1"] = self.disp["x2"] = None
        self._poll_state(force=True)

    def _attach(self) -> None:
        st = self.store()
        if st is self._store:
            return
        if self._store is not None:
            self._store.remove_listener(self._on_store)
        self._store = st
        if st is not None:
            st.add_listener(self._on_store)

    def _retitle(self) -> None:
        self.auto_title("Oscilloscope", self.ctx.source_name(self.ref) if self.ref else "")

    def on_sessions_changed(self) -> None:
        self._pick_default()

    def _model_limit(self) -> str:
        sp = self.spec()
        if sp is None:
            return ""
        label = SCOPE_MODELS.get(sp.scope().model, SCOPE_MODELS["vds1022"])["label"]
        return f"{label}: {sp.scope().max_input_v:g} V at the input with a 1x probe"

    # ================================================================== the store listener (worker thread)
    def _on_store(self, _store, _frame) -> None:
        if not self._wake_flag:
            self._wake_flag = True
            self.bridge.wake.emit()

    def _on_wake(self) -> None:
        self._wake_flag = False
        if self.isVisible() and not self.throttle.isActive():
            self.throttle.start(int(1000 / MAX_HZ))

    def _invalidate(self, *_a) -> None:
        self._painted_key = None
        self._analysis_key = None

    # ================================================================== state of the scope
    def _poll_state(self, force: bool = False) -> None:
        """Take over ``scope_state``; settings are adopted unless the user is editing or a send is under way."""
        if self._live():
            st = self.ctx.manager.scope_state(self.ref[1])
        else:
            st = {}
        pend = self._run_pending
        if pend is not None:                                            # a run / stop / single command is on its way:
            if st.get("run") == pend[0] or time.monotonic() > pend[1]:  # keep showing it until the device agrees (or the wait is over)
                self._run_pending = None
            elif st:
                st = dict(st, run=pend[0])
        self.state = st
        editing = bool(self._pending_changes) or self._inflight or time.monotonic() - self._last_edit < 0.6
        if st.get("settings") and (force or not editing):
            self._adopt(st["settings"])
            if self._controls_stale:
                self._controls_stale = not self.settings_panel.load(self.settings, self._editable)
        self._show_state()

    def _adopt(self, d: dict, editable: bool = True) -> None:
        key = repr(d)
        if key == self._frame_settings_key and editable == self._editable:
            return
        self._frame_settings_key = key
        self._editable = editable
        try:
            self.settings = ScopeSettings.from_dict(d).normalised()
        except (TypeError, ValueError, KeyError):
            return
        self._settings_rev += 1
        self._controls_stale = not self.settings_panel.load(self.settings, editable)
        self._apply_settings()

    def _show_state(self) -> None:
        st = self.state
        live = self._live()
        connected = bool(st.get("connected"))
        busy = bool(st.get("busy")) or self._busy
        s = self.settings
        status = "busy" if busy else (st.get("status") or "stop") if connected else ("offline" if live else "stop")
        run = st.get("run", "stop") if connected else "stop"
        self.top.set_run(run if connected else "", connected and not busy)
        self.top.set_hw(s.hw)
        self.top.set_timebase(s.time_per_div)
        store = self._store
        if s.roll_active and store is not None:
            memory = f"Roll {self._count(store.roll_samples)}"
        else:
            n = self._frame.n if self._frame is not None else 5000
            memory = f"{self._count(n)}pts/ch"
        self.top.set_readouts(s.sample_rate if live or self._frame is None else self._frame.sample_rate, memory, status,
                              float(st.get("fps", 0.0)) if connected else 0.0)
        self.settings_panel.setEnabled(not busy)

    @staticmethod
    def _count(n: int) -> str:
        return f"{n / 1e6:.1f} M" if n >= 1e6 else f"{n / 1e3:.1f} k" if n >= 1e4 else f"{n} "

    # ================================================================== editing the scope's settings
    def _edit(self, changes: dict) -> None:
        """A user change: merge it into the local settings (markers and axes follow at once), send it from a pool thread."""
        if not self._live():
            return
        try:
            new = self.settings.merge(changes)
        except ValueError as exc:
            self._notice(str(exc))
            self.settings_panel.load(self.settings)
            return
        self._last_edit = time.monotonic()
        self.settings = new
        self._frame_settings_key = repr(new.to_dict())
        self._settings_rev += 1
        if {"timebase_s", "time_per_div", "sample_rate"} & set(changes):          # the newest timebase wins over an unsent one
            self._pending_changes = {k: v for k, v in self._pending_changes.items() if k not in ("timebase_s", "time_per_div", "sample_rate")}
        self._pending_changes = deep_merge(self._pending_changes, changes)
        self._apply_settings()
        self.settings_panel.load(new)
        self.send_timer.start()

    def _flush(self) -> None:
        if self._inflight or not self._pending_changes or not self._live():
            return
        changes, self._pending_changes = self._pending_changes, {}
        sid = self.ref[1]
        self._inflight = True

        def done(result) -> None:
            self._inflight = False
            if isinstance(result, dict) and not self._pending_changes:
                self._frame_settings_key = None
                self._adopt(result)
            if self._pending_changes:
                self.send_timer.start()

        def failed(msg: str) -> None:
            self._inflight = False
            self._pending_changes = {}
            self._notice(msg)
            self._poll_state(force=True)

        self._run(lambda _c, _p: self.ctx.manager.scope_command(sid, "set_settings", changes), done, failed)

    def _run(self, fn, done=None, failed=None):
        """Run ``fn`` in the thread pool; a ``VoltageControlError`` becomes a notice with its hint."""
        def fail(msg: str) -> None:
            if failed is not None:
                failed(msg)
            else:
                self._notice(msg)

        def work(c, p):
            try:
                return fn(c, p)
            except VoltageControlError as exc:
                raise RuntimeError(f"{exc} {exc.hint}".strip())

        t = run_task(work, on_done=done, on_fail=lambda m: fail(m.split(": ", 1)[1] if m.startswith("RuntimeError: ") else m))
        self._tasks = [x for x in self._tasks if not getattr(x, "_finished", False)][-8:] + [t]
        return t

    def _command(self, name: str) -> None:
        if not self._live() or not self.state.get("connected"):
            return
        sid = self.ref[1]
        if name in ("run", "stop", "single"):                       # the buttons show the new state at once; the next poll confirms it
            self.state = dict(self.state, run=name)
            self._run_pending = (name, time.monotonic() + 1.5)
            self._show_state()

        def finished(_r=None) -> None:
            if name == "single":                                    # the device leaves "single" by itself after the frame
                self._run_pending = None
            self._poll_state()

        def failed(msg: str) -> None:
            self._run_pending = None
            self._notice(msg)
            self._poll_state()

        self._run(lambda _c, _p: self.ctx.manager.scope_command(sid, name), finished, failed)

    def current_run(self) -> str:
        """The run state to act on: the one just requested while the device has not confirmed it, else the device's own."""
        pend = self._run_pending
        if pend is not None and time.monotonic() <= pend[1]:
            return pend[0]
        if self._live():
            return self.ctx.manager.scope_state(self.ref[1]).get("run", "stop")
        return self.state.get("run", "stop")

    def _toggle_run(self) -> None:
        self._command("stop" if self.current_run() == "run" else "run")

    def _autoset(self) -> None:
        if not self._live() or not self.state.get("connected") or self._busy:
            return
        sid = self.ref[1]
        self._busy = True
        self._show_state()

        def done(result) -> None:
            self._busy = False
            if isinstance(result, dict):
                self._adopt(result)
            self.view.clear_persistence()
            self._poll_state(force=True)

        def failed(msg: str) -> None:
            self._busy = False
            self._notice(msg)
            self._poll_state()

        self._run(lambda _c, _p: self.ctx.manager.scope_command(sid, "autoset"), done, failed)

    def _calibrate(self) -> None:
        if not self._live() or not self.state.get("connected") or self._busy:
            return
        ans = QtWidgets.QMessageBox.question(
            self, "Calibrate the oscilloscope",
            "Disconnect the probes from both inputs and from any circuit before calibrating.\n\n"
            "The scope runs its own zero-offset calibration (about a minute) and the card stays busy meanwhile. Calibrate now?")
        if ans != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        sid = self.ref[1]
        self._busy = True
        self._show_state()

        def finished(_r=None) -> None:
            self._busy = False
            self._poll_state(force=True)
            self._notice("Calibration finished", ok=True)

        def failed(msg: str) -> None:
            self._busy = False
            self._notice(msg)
            self._poll_state()

        self._run(lambda _c, _p: self.ctx.manager.scope_command(sid, "calibrate"), finished, failed)

    def _flash(self, path: Optional[str] = None) -> None:
        """Read the scope's flash and save it (never written back)."""
        if not self._live() or not self.state.get("connected"):
            return
        sid = self.ref[1]
        if not path:
            path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Save flash backup", f"{self.ctx.source_name(self.ref)}-flash.bin",
                                                            "Binary file (*.bin)")
        if not path:
            return

        def work(_c, _p):
            data = self.ctx.manager.scope_command(sid, "read_flash")
            with open(path, "wb") as fh:
                fh.write(data)
            return len(data)

        self._run(work, lambda n: self._notice(f"Saved the flash backup ({n} bytes) to {path}", ok=True))

    def _notice(self, text: str, ok: bool = False) -> None:
        self.note.setText(text)
        self.note.setStyleSheet(f"color:{theme.GREEN if ok else theme.ORANGE}; font-size:8.5pt;")
        self.note.setVisible(bool(text))
        self.note_timer.start(int(NOTICE_S * 1000))
        self.ctx.status_message.emit(text)

    def _hide_note(self) -> None:
        self.note.setVisible(False)

    # ================================================================== marker / wheel / selection callbacks
    def select_channel(self, name: str) -> None:
        if name != self.disp["selected"]:
            self.disp["selected"] = name
            self._apply_settings()
            self._invalidate()

    def _offset_dragged(self, ch: str, frac: float) -> None:
        if ch == "MATH":
            self.disp["math_pos"] = frac
            self.settings_panel.load_display()
            self._display_rewrite()
        else:
            self._edit({"channels": {ch: {"offset": frac}}})
            self.select_channel(ch)

    def _wheel(self, steps: int, ctrl: bool) -> None:
        if not ctrl:
            vals = list(self.settings.hw.time_per_div())
            i = min(range(len(vals)), key=lambda k: abs(vals[k] - self.settings.time_per_div))
            j = min(len(vals) - 1, max(0, i - steps))             # wheel up = faster timebase
            if j != i:
                self._edit({"time_per_div": vals[j]})
            return
        sel = self.disp["selected"]
        if sel == "MATH":
            from .scope_controls import MATH_SCALES
            i = min(range(len(MATH_SCALES)), key=lambda k: abs(MATH_SCALES[k] - self.disp["math_scale"]))
            self.disp["math_scale"] = MATH_SCALES[min(len(MATH_SCALES) - 1, max(0, i - steps))]
            self.settings_panel.load_display()
            self._display_rewrite()
            return
        c = self.settings.channels.get(sel)
        if c is None:
            return
        ranges = self.settings.hw.ranges_for(c.probe)
        i = min(range(len(ranges)), key=lambda k: abs(ranges[k] - c.range_v))
        j = min(len(ranges) - 1, max(0, i - steps))
        if j != i:
            self._edit({"channels": {sel: {"range_v": ranges[j]}}})

    # ================================================================== display options
    def _display_changed(self, key: str) -> None:
        if key in ("persist",):
            p = float(self.disp["persist"])
            self.view.set_persistence(None if p < 0 else p)
        if key == "average":
            self._avg.clear()
            self._avg_sum.clear()
            self._avg_key = None
            self._last_frame = None
        self._display_rewrite()

    def _display_rewrite(self) -> None:
        self._disp_rev += 1
        self._invalidate()
        self._apply_settings()
        self._paint_if_needed()

    def _tab_changed(self, i: int) -> None:
        self.disp["bottom_tab"] = i
        self._analysis_key = None

    def _show_settings(self, on: bool) -> None:
        self.disp["settings_visible"] = bool(on)
        self.settings_frame.setVisible(on)

    # ================================================================== geometry from the settings
    def _maps(self, s: ScopeSettings) -> Dict[str, TraceMap]:
        maps: Dict[str, TraceMap] = {}
        for name in s.hw.channels:
            c = s.channels[name]
            if c.enabled:
                maps[name] = TraceMap(CH_COLORS[name], c.offset * SCOPE_DIVS_Y, c.volts_per_div, c.label)
        if self.disp["math_on"]:
            maps["MATH"] = TraceMap(CH_COLORS["MATH"], float(self.disp["math_pos"]) * SCOPE_DIVS_Y, float(self.disp["math_scale"]), "Math")
        return maps

    def _apply_settings(self) -> None:
        """Push the current settings (and display options) into the view: scales, markers, trigger, extent."""
        s = self.settings
        maps = self._maps(s)
        sel = self.disp["selected"]
        if sel not in maps:
            sel = next(iter(maps), "CH1")
        v = self.view
        v.set_extent(*self._extent_for(s), self._roll_now(s))
        v.set_maps(maps, sel)
        tr = s.trigger
        level = None if tr.source == "EXT" else tr.level
        v.set_trigger(tr.source, level, tr.position, True)
        self.bottom.measure.set_scope_source(bool(s.hw.measurements))
        v.set_cursor_bounds()
        self._place_cursors()
        v.set_fft_visible(bool(self.disp["fft_on"]))

    def _roll_now(self, s: ScopeSettings) -> bool:
        if self._frame is not None and not self._live():
            return self._frame.roll
        return s.roll_active and (self._live())

    def _extent_for(self, s: ScopeSettings) -> Tuple[float, float]:
        f = self._frame
        if self._roll_now(s):
            return (-s.timebase_s, 0.0)
        if f is not None and f.n:
            return (-f.trigger_index / f.sample_rate, (f.n - f.trigger_index) / f.sample_rate)
        t = s.timebase_s
        return (-s.trigger.position * t, (1 - s.trigger.position) * t)

    # ================================================================== cursors
    def _place_cursors(self) -> None:
        d, v = self.disp, self.view
        x0, x1 = v.x0, v.x1
        span = x1 - x0
        if d["x1"] is None or d["x2"] is None or not all(x0 - 1e-12 <= d[k] <= x1 + 1e-12 for k in ("x1", "x2")):
            mid = x0 + span / 2                                  # new or no longer on the screen: two divisions either side of the centre
            d["x1"], d["x2"] = mid - span * 0.2, mid + span * 0.2
        for k in ("x1", "x2"):
            v.set_cursor(k, d[k])
        for k in ("y1", "y2"):
            v.set_cursor(k, float(d[k]))
        v.show_cursors(bool(d["cursors_x"]), bool(d["cursors_y"]))

    def _cursors_dragged(self) -> None:
        for k in ("x1", "x2", "y1", "y2"):
            self.disp[k] = self.view.cursor_value(k)
        self._analysis_key = None
        self._update_analysis(force=True)

    def _cursor_edited(self, key: str) -> None:
        pg = self.bottom.cursors
        if key in ("cursors_x", "cursors_y"):
            self.view.show_cursors(bool(self.disp["cursors_x"]), bool(self.disp["cursors_y"]))
        elif key in ("x1", "x2"):
            self.disp[key] = float(getattr(pg, key).value())
            self.view.set_cursor(key, self.disp[key])
        else:
            m = self.view.maps.get(self.disp["selected"])
            if m is not None:
                self.disp[key] = float(m.offset_div + getattr(pg, key).value() / m.vdiv)
                self.view.set_cursor(key, self.disp[key])
        self._analysis_key = None
        self._update_analysis(force=True)

    # ================================================================== painting
    def refresh(self) -> None:
        self._tick += 1
        if not self.isVisible():
            return
        if not self._sizes_set:
            self._initial_sizes()
        if self._tick % 4 == 1:
            self._poll_state()
        self._paint_if_needed()
        self._update_analysis()

    def _initial_sizes(self) -> None:
        self._sizes_set = True
        w, h = self.hsplit.width(), self.vsplit.height()
        if w > 100:
            self.hsplit.setSizes([w - 292, 292])
        if h > 100:
            self.vsplit.setSizes([max(180, h - 200), 200])

    def showEvent(self, ev) -> None:
        super().showEvent(ev)
        QtCore.QTimer.singleShot(0, self._initial_sizes)
        self._invalidate()

    def resizeEvent(self, ev) -> None:
        super().resizeEvent(ev)
        w = self.width()
        if w < 560 and not self.settings_frame.isHidden() and self.disp["settings_visible"]:
            self.settings_frame.setVisible(False)
            self._auto_hidden = True
        elif w >= 660 and self._auto_hidden and self.disp["settings_visible"]:
            self.settings_frame.setVisible(True)
            self._auto_hidden = False

    def _source_frame(self) -> Optional[ScopeFrame]:
        st = self._store
        if st is None:
            return None
        if self._live():
            return st.latest()
        ref = self.ref
        if self.ctx.playback_session == ref[0] and self.ctx.playhead_s is not None:
            return st.frame_near(int(self.ctx.session_ns(ref[0], self.ctx.playhead_s)))
        return st.latest()

    def _data_key(self) -> tuple:
        st = self._store
        ph = self.ctx.playhead_s if self.ctx.playback_session == (self.ref[0] if self.ref else None) else None
        return (self.ref, id(st), st.version if st is not None else 0, self._settings_rev, self._disp_rev, ph, self.ctx.display_paused)

    def _paint_if_needed(self) -> None:
        if self.ctx.display_paused or not self.isVisible():
            return
        key = self._data_key()
        if key == self._painted_key:
            return
        self._painted_key = key
        self._paint()

    def _paint(self) -> None:
        st = self._store
        v = self.view
        if st is None:
            v.set_traces({})
            v.set_message("No oscilloscope yet. Add one in the sidebar (Add device ▸ Simulated oscilloscope…).")
            self._frame = None
            return
        if not self._live():
            self._adopt_frame_settings()
        s = self.settings
        roll = self._roll_now(s)
        frame = None
        traces: Dict[str, Tuple[np.ndarray, np.ndarray]] = {}
        clipped: Dict[str, bool] = {}
        if roll:
            traces, rate = self._roll_traces(st, s)
            self._frame = None
            self._rate = rate
        else:
            raw = self._source_frame()
            if raw is not None and raw.roll:
                raw = None
            frame = self._ingest(raw) if raw is not None else None
            self._frame = frame
            if frame is not None:
                t = frame.times_s()
                traces = {n: (t, y) for n, y in frame.channels.items() if n in s.channels and s.channels[n].enabled}
                clipped = {n: bool(c) for n, c in frame.clipped.items()}
                self._rate = frame.sample_rate
        if self.disp["math_on"] and "CH1" in traces and "CH2" in traces:
            a, b = traces["CH1"], traces["CH2"]
            n = min(len(a[1]), len(b[1]))
            traces["MATH"] = (a[0][:n], sm.math_channel(self.disp["math_op"], a[1], b[1]))
        self._traces = traces
        self._roll = roll
        ext = self._extent_for(s)
        if (ext, roll) != ((v.x0, v.x1), v.roll):
            v.set_extent(ext[0], ext[1], roll)
            self._place_cursors()
            v.set_trigger(s.trigger.source, None if s.trigger.source == "EXT" else s.trigger.level, s.trigger.position, True)
        v.set_traces(traces, clipped)
        v.set_message("" if traces else self._empty_text())
        self._update_fft()
        self._analysis_key = None
        self._update_analysis(force=True)
        self._show_state()

    def _empty_text(self) -> str:
        st = self.state
        if not self._live():
            return "No waveform in this recording"
        if not st.get("connected"):
            return "Connect the oscilloscope to see its waveform"
        if st.get("status") == "wait":
            return "Waiting for a trigger"
        return "Waiting for the first frame…"

    def _adopt_frame_settings(self) -> None:
        """A recording's settings are those the frame was taken with; its controls are read-only."""
        f = self._source_frame()
        if f is not None and f.settings:
            self._adopt(f.settings, editable=False)

    def _roll_traces(self, st: ScopeStore, s: ScopeSettings) -> Tuple[Dict[str, Tuple[np.ndarray, np.ndarray]], float]:
        rng = st.roll_range()
        if rng is None:
            return {}, s.sample_rate
        end = rng[1]
        if not self._live() and self.ctx.playback_session == self.ref[0] and self.ctx.playhead_s is not None:
            end = min(end, max(rng[0], int(self.ctx.session_ns(self.ref[0], self.ctx.playhead_s))))
        span = s.timebase_s
        out = {}
        for name in s.hw.channels:
            if not s.channels[name].enabled:
                continue
            t, mean, lo, hi = st.roll_window(end - int(span * 1e9), end, name, ROLL_POINTS)
            if not len(t):
                continue
            x = (t - end) / 1e9
            if len(t) > 1 and np.any(lo != hi):                     # decimated: min / max pairs keep the spikes
                out[name] = (np.repeat(x, 2), np.column_stack([lo, hi]).ravel().astype(np.float32))
            else:
                out[name] = (x, mean.astype(np.float32))
        n = max((len(v[1]) for v in out.values()), default=0)
        return out, (n / span if span > 0 and n else s.sample_rate)

    def _ingest(self, frame: ScopeFrame) -> ScopeFrame:
        """Average the newest ``average`` frames that share their geometry; the frame itself when averaging is off."""
        n = int(self.disp["average"])
        if n <= 1:
            self._avg.clear()
            self._avg_sum.clear()
            return frame
        key = (frame.sample_rate, frame.trigger_index, tuple(sorted(frame.channels)), frame.n, frame.peak)
        if key != self._avg_key:
            self._avg.clear()
            self._avg_sum.clear()
            self._avg_key = key
        if frame is not self._last_frame or not self._avg:
            self._last_frame = frame
            self._avg.append(frame)
            for name, y in frame.channels.items():
                self._avg_sum[name] = self._avg_sum.get(name, 0.0) + y.astype(np.float64)
            while len(self._avg) > n:
                old = self._avg.popleft()
                for name, y in old.channels.items():
                    self._avg_sum[name] = self._avg_sum[name] - y
        k = len(self._avg)
        if k <= 1:
            return frame
        return ScopeFrame(t_ns=frame.t_ns, sample_rate=frame.sample_rate, trigger_index=frame.trigger_index,
                          channels={name: (tot / k).astype(np.float32) for name, tot in self._avg_sum.items()},
                          clipped=frame.clipped, triggered=frame.triggered, roll=False, seq=frame.seq, peak=frame.peak,
                          settings=frame.settings)

    # ================================================================== FFT
    def _update_fft(self) -> None:
        d = self.disp
        if not d["fft_on"]:
            return
        src = d["fft_source"]
        tr = self._traces.get(src)
        if tr is None or len(tr[1]) < 16 or self._rate <= 0:
            self.view.set_fft(np.empty(0), np.empty(0), d["fft_unit"], [], src)
            return
        y = tr[1]
        if self._roll and len(y) > 8192:
            y = y[-8192:]
        freqs, mags = sm.fft_spectrum(y, self._rate, d["fft_window"], d["fft_unit"])
        peaks = sm.fft_peaks(freqs, mags, 5, d["fft_unit"])
        self.view.fft_span = float(d["fft_span"])
        self.view.set_fft(freqs, mags, d["fft_unit"], peaks, "Math" if src == "MATH" else src)

    # ================================================================== measurements, cursors, channels, decode
    def _update_analysis(self, force: bool = False) -> None:
        now = time.monotonic()
        if not self.isVisible() or (not force and now - self._analysis_t < ANALYSIS_S):
            return
        key = (self._painted_key, self.disp["bottom_tab"], repr(self.disp["measures"]), self.disp["measure_window"], self.disp["measure_source"],
               self._scope_t,
               repr(self.disp["decode"]), self.disp["x1"], self.disp["x2"], self.disp["y1"], self.disp["y2"], self.disp["cursors_x"],
               self.disp["selected"])
        if key == self._analysis_key:
            return
        self._analysis_key = key
        self._analysis_t = now
        tab = self.bottom.currentIndex()
        if tab == 0:
            self._measure_tab()
        elif tab == 1:
            self._cursor_tab()
        elif tab == 2:
            self._channels_tab()
        self._decode()
        if tab == 3:
            pass

    def _window(self) -> Tuple[Optional[float], Optional[float]]:
        d = self.disp
        if d["measure_window"] == "cursors" and d["cursors_x"] and d["x1"] is not None:
            return min(d["x1"], d["x2"]), max(d["x1"], d["x2"])
        return None, None

    def _slice(self, name: str, t0: Optional[float], t1: Optional[float]) -> np.ndarray:
        x, y = self._traces[name]
        if t0 is None:
            return y
        i0, i1 = int(np.searchsorted(x, t0)), int(np.searchsorted(x, t1, side="right"))
        return y[i0:i1]

    def _measure_tab(self) -> None:
        d = self.disp
        t0, t1 = self._window()
        cols = [(n, CH_COLORS[n]) for n in ("CH1", "CH2", "CH3", "CH4", "MATH") if n in self._traces]
        if d["measure_source"] == "scope" and self.settings.hw.measurements:
            self._scope_measure_tab(cols)
            return
        keys = [k for k in d["measures"] if k in sm.MEASUREMENTS]
        values: Dict[str, Dict[str, float]] = {}
        for name, _c in cols:
            y = self._slice(name, t0, t1)
            values[name] = sm.measure(y, self._rate, keys) if len(y) > 2 else {}
        if any(k in PAIR_MEASURES for k in d["measures"]) and "CH1" in self._traces and "CH2" in self._traces:
            a, b = self._slice("CH1", t0, t1), self._slice("CH2", t0, t1)
            deg, delay = sm.phase_delay(a, b, self._rate) if len(a) > 8 and len(b) > 8 else (float("nan"), float("nan"))
            values.setdefault("CH2", {}).update(phase=deg, delay=delay)
        note = "between the cursors" if t0 is not None else ("roll window" if self._roll else "")
        if not cols:
            note = ""
        self.bottom.measure.set_values(cols, values, note)
        if d["measure_window"] == "cursors" and not d["cursors_x"]:
            self.bottom.measure.note.setText("switch on the X cursors (Cursors tab)")

    # ---- measurements made by the scope (scopes that have them): read in a helper thread about once a second
    APP_TO_SCOPE = {"top": "high", "base": "low", "pos_width": "pwidth", "neg_width": "nwidth", "pos_duty": "pduty", "neg_duty": "nduty",
                    "overshoot": "povershoot", "cycle_mean": "cmean", "cycle_rms": "crms"}

    def _scope_measure_tab(self, cols) -> None:
        cols = [c for c in cols if c[0] != "MATH"]
        now = time.monotonic()
        if not self._scope_busy and now - self._scope_t >= 1.0 and self._live() and cols:
            self._start_scope_measure([c[0] for c in cols])
        self.bottom.measure.set_values(cols, self._scope_vals, self._scope_note or "asking the scope ...")

    def _start_scope_measure(self, names) -> None:
        import threading
        spec = self.spec()
        hw = self.settings.hw
        pairs = {k: self.APP_TO_SCOPE.get(k, k) for k in self.disp["measures"] if k in sm.MEASUREMENTS}
        kinds = [v for v in pairs.values() if v in hw.measurements]
        if spec is None or not kinds:
            self._scope_t = time.monotonic()
            self._scope_note = "the scope has no such measurement" if spec is not None else ""
            return
        sid = spec.id
        self._scope_busy = True

        def work() -> None:
            values: Dict[str, Dict[str, Optional[float]]] = {}
            error = ""
            try:
                for name in names:
                    got = self.ctx.manager.scope_command(sid, "measure", name, list(dict.fromkeys(kinds)))
                    values[name] = {app: (got[tek][0] if tek in got else None) for app, tek in pairs.items()}
            except Exception as exc:
                error = str(exc)
            try:
                self.bridge.scope_measured.emit((values, time.monotonic(), error))
            except RuntimeError:
                pass                                                  # the panel was closed meanwhile

        threading.Thread(target=work, name="scope-measure", daemon=True).start()

    def _on_scope_measured(self, payload) -> None:
        values, stamp, error = payload
        self._scope_busy = False
        self._scope_t = stamp
        if error:
            self._scope_note = f"the scope did not answer: {error}"
        else:
            self._scope_vals = values
            self._scope_note = "measured by the scope"
        self._update_analysis(force=True)

    def _cursor_tab(self) -> None:
        d, v = self.disp, self.view
        m = v.maps.get(d["selected"])
        x1, x2 = d["x1"], d["x2"]
        y1v = m.to_volts(d["y1"]) if m else float("nan")
        y2v = m.to_volts(d["y2"]) if m else float("nan")
        f = self._frame
        cv = sm.cursor_values(f if (f is not None and not self._roll) else None, x1, x2, y1v, y2v)
        rows = []
        for name in ("CH1", "CH2", "CH3", "CH4", "MATH"):
            if name in self._traces:
                x, y = self._traces[name]
                if name in cv["channels"] and name != "MATH":
                    r = cv["channels"][name]
                else:
                    a = float(np.interp(x1, x, y, left=np.nan, right=np.nan))
                    b = float(np.interp(x2, x, y, left=np.nan, right=np.nan))
                    r = {"x1": a, "x2": b, "dv": b - a}
                rows.append((name, CH_COLORS[name], r))
        self.bottom.cursors.show_values(cv, y1v, y2v, d["selected"] if m else "—", rows)

    def _channels_tab(self) -> None:
        s = self.settings
        rows = []
        for name in s.hw.channels:
            c = s.channels[name]
            clipped = bool(self._frame.clipped.get(name)) if self._frame is not None else False
            ppk = ""
            if name in self._traces and len(self._traces[name][1]):
                y = self._traces[name][1]
                ppk = fmt_si(float(np.nanmax(y) - np.nanmin(y)), "V")
            rows.append((name + (f" {c.label}" if c.label else ""), CH_COLORS[name],
                         ["on" if c.enabled else "off", c.coupling, f"{c.probe:g}×", fmt_per_div(c.range_v),
                          f"{(c.offset - 0.5) * SCOPE_DIVS_Y:+.2f} div", ppk if c.enabled else "—", "yes" if clipped else "no"]))
        if self.disp["math_on"]:
            rows.append((f"Math {self.disp['math_op']}", CH_COLORS["MATH"],
                         ["on", "—", "—", fmt_si(float(self.disp["math_scale"]), "V") + "/div",
                          f"{(self.disp['math_pos'] - 0.5) * SCOPE_DIVS_Y:+.2f} div", "—", "—"]))
        self.bottom.channels.set_rows(rows)

    def _decode(self) -> None:
        """Decode the chosen protocol on the frame shown: packets into the table and over the trace."""
        d = self.disp["decode"]
        proto = d["protocol"]
        dec = self.bottom.decode
        if not proto or self._roll or self._frame is None:
            self.view.set_decoded([], d["source"])
            dec.set_packets([], "" if not proto else "Decoding needs a triggered frame (not roll mode)." if self._roll else "")
            return
        f = self._frame
        rate, ti = f.sample_rate, f.trigger_index
        rows, items = [], []
        info = ""
        try:
            if proto == "uart":
                y = f.channels.get(d["source"])
                if y is None:
                    raise ValueError(f"{d['source']} is off")
                pk = sm.decode_uart(y, rate, d["baud"], d["bits"], d["parity"], d["stop"], d["idle_high"], None, d["msb"])
                for p in pk:
                    t0, t1 = (p.start - ti) / rate, (p.end - ti) / rate
                    flags = ", ".join(x for x, on in (("parity", p.parity_error), ("framing", p.frame_error)) if on)
                    rows.append((fmt_si(t0, "s"), p.text, f"0x{p.value:02X}", flags))
                    items.append((t0, t1, p.text.replace("<", "&lt;"), theme.ERR if flags else "#a6f3ff"))
                info = f"{len(pk)} character{'s' if len(pk) != 1 else ''} on {d['source']} at {d['baud']} baud" if pk else \
                    f"No character found on {d['source']} at {d['baud']} baud"
                channel = d["source"]
            else:
                scl, sda = f.channels.get(d["source"]), f.channels.get(d["sda"])
                if scl is None or sda is None:
                    raise ValueError(f"{d['source']} and {d['sda']} must both be on")
                pk = sm.decode_i2c(scl, sda, rate)
                for p in pk:
                    t0, t1 = (p.start - ti) / rate, (p.end - ti) / rate
                    if p.kind in ("start", "restart", "stop"):
                        rows.append((fmt_si(t0, "s"), p.kind.upper(), "", ""))
                        continue
                    label = f"0x{p.value:02X}" + (" R" if p.kind == "address" and p.read else " W" if p.kind == "address" else "")
                    flags = "" if p.ack else "NACK"
                    rows.append((fmt_si(t0, "s"), "address" if p.kind == "address" else "data", label, flags))
                    items.append((t0, t1, label, theme.ERR if flags else (theme.GREEN if p.kind == "address" else "#9cc4ff")))
                n_addr = sum(1 for p in pk if p.kind == "address")
                info = f"{len(pk)} items, {n_addr} address{'es' if n_addr != 1 else ''} (SCL {d['source']}, SDA {d['sda']})" if pk else \
                    f"No I2C traffic found (SCL {d['source']}, SDA {d['sda']})"
                channel = d["source"]
        except ValueError as exc:
            info = str(exc)
            channel = d["source"]
            rows, items = [], []
        dec.set_packets(rows, info)
        self.view.set_decoded(items, channel)

    # ================================================================== menu
    def fill_card_menu(self, menu: QtWidgets.QMenu) -> None:
        """The card's title-bar menu: the scope, the frame export and the display actions."""
        dev = menu.addMenu("Device")
        fill_device_menu(dev, self._refs(), self.ref, self.ctx.source_name, self.set_device, "(no oscilloscope yet)")
        limit = self._model_limit()
        if limit:
            dev.setToolTipsVisible(True)
            dev.setToolTip(limit)
            info = dev.addAction(limit)
            info.setEnabled(False)
        menu.addAction("Export current frame as CSV…", lambda: self.export_csv())
        menu.addAction("Clear persistence", self.view.clear_persistence)
        a = menu.addAction("Show the settings tabs")
        a.setCheckable(True)
        a.setChecked(bool(self.disp["settings_visible"]))
        a.toggled.connect(self.top.b_settings.setChecked)
        menu.addAction("Reset the scope's settings", self.reset_settings)

    def reset_settings(self) -> None:
        """Back to the default channels, timebase and trigger (the run state is left as it is)."""
        d = ScopeSettings().normalised().to_dict()
        d.pop("run_state", None)
        self._edit(d)

    # ================================================================== export / image
    def export_csv(self, path: Optional[str] = None):
        """The displayed frame (with the math trace when it is on) as CSV; asks for the file unless ``path`` is given."""
        f = self._frame
        if f is None:
            self.ctx.status_message.emit("No frame to export yet")
            return None
        if not path:
            path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Export frame", f"{self.ctx.source_name(self.ref)}-frame.csv",
                                                            "CSV (*.csv)")
        if not path:
            return None
        extra = {"MATH": self._traces["MATH"][1]} if "MATH" in self._traces else None
        sess = self.ctx.session(self.ref[0])
        wall0 = sess.clock.t0_wall_ns / 1e9 if sess is not None and getattr(sess, "clock", None) is not None else 0.0
        self._export_task = run_task(lambda c, p: export_frame_csv(f, path, extra, wall0),
                                     on_done=lambda n: self.ctx.status_message.emit(f"Exported {n:,} samples to {path}"),
                                     on_fail=lambda e: QtWidgets.QMessageBox.warning(self, "Export failed", e))
        return self._export_task

    def image_widget(self) -> QtWidgets.QWidget:
        return self.view

    def image_body(self):
        return lambda p, scale: self.view.paint_image(p, scale)

    # ================================================================== config
    def to_config(self) -> Dict:
        cfg = super().to_config()
        keep = {k: v for k, v in self.disp.items() if k not in ("x1", "x2") or v is not None}
        cfg.update(device=list(self.ref) if self.ref else (list(self._pending_ref) if self._pending_ref else None),
                   pinned=self.pinned, disp=copy.deepcopy(keep))
        return cfg

    def apply_config(self, cfg: Dict) -> None:
        super().apply_config(cfg)
        self.pinned = bool(cfg.get("pinned", False))
        for k, val in (cfg.get("disp") or {}).items():
            if k in DEFAULT_DISP:
                if isinstance(DEFAULT_DISP[k], dict) and isinstance(val, dict):
                    self.disp[k].update({kk: vv for kk, vv in val.items() if kk in DEFAULT_DISP[k]})
                else:
                    self.disp[k] = copy.deepcopy(val)
        self.disp["measures"] = [k for k in self.disp["measures"] if k in sm.MEASUREMENTS or k in PAIR_MEASURES] or list(DEFAULT_MEASURES)
        self.settings_panel.load_display()
        self.bottom.decode.load()
        self.bottom.setCurrentIndex(min(max(0, int(self.disp["bottom_tab"])), self.bottom.count() - 1))
        self.top.b_settings.setChecked(bool(self.disp["settings_visible"]))
        p = float(self.disp["persist"])
        self.view.set_persistence(None if p < 0 else p)
        d = cfg.get("device")
        if d:
            want = (str(d[0]), str(d[1]))
            if want != self.ref:
                self._pending_ref = want
                self.ref = None
        self._pick_default()
        self._display_rewrite()

    def cleanup(self) -> None:
        super().cleanup()
        if self._store is not None:
            self._store.remove_listener(self._on_store)
            self._store = None
        for sig, slot in ((self.ctx.sources_changed, self._pick_default), (self.ctx.sessions_changed, self._pick_default),
                          (self.ctx.playhead_changed, self._invalidate), (self.ctx.focus_source_changed, self._focus_changed),
                          (self.ctx.mode_changed, self._invalidate)):
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
