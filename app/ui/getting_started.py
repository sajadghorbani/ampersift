"""The first-run checklist (*Help ▸ Getting started*): what to do to see the application work, ticked off by what the application sees - a source exists, it delivers,
a marker was added, a recording was made, a script was opened - not by clicks on the list. It opens by itself the first time the application starts with no sources and
can be switched off for good.

``status(ctx)`` is the Qt-free half (what each step is and whether it is done; steps that were done stay done, they are remembered in the preferences); ``GettingStartedDialog``
shows it with a button per step that does the step.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, List

from PyQt6 import QtCore, QtWidgets

from ..core.events import KIND_MARKER, Event
from ..core.errors import SourceState

Qt = QtCore.Qt
PREF = "getting_started"
REFRESH_MS = 800
CONNECTED = (SourceState.RUNNING, SourceState.STALLED)


@dataclass(frozen=True)
class Step:
    key: str
    title: str
    hint: str
    done: Callable[[Any, Any], bool]       # (ctx, window or None) -> bool
    action: str = ""                      # the label of the button that does it ("" = nothing to press)
    optional: bool = False


def _delivering(ctx, win=None) -> bool:
    now = ctx.manager.clock.now()
    for spec in list(ctx.manager.specs.values()):
        try:
            h = ctx.manager.session.health_for(spec.id).snapshot(now)
        except Exception:                                                  # noqa: BLE001  (a source that is being removed)
            continue
        if h.samples_total > 0 or h.lines_total > 0:
            return True
    return any(s.frames_total > 0 for s in ctx.live.scopes.values())


def _connected(ctx, win=None) -> bool:
    now = ctx.manager.clock.now()
    for spec in list(ctx.manager.specs.values()):
        try:
            if ctx.manager.session.health_for(spec.id).snapshot(now).state in CONNECTED:
                return True
        except Exception:                                                  # noqa: BLE001
            continue
    return False


def _scripts_open(win) -> bool:
    """Whether a Scripts card is open in some tab of the window."""
    try:
        return win is not None and any(p.panel_type == "scripts" for t in win.tabs.tabs() for p in t.panels())
    except Exception:                                                      # noqa: BLE001
        return False


STEPS = (
    Step("device", "Add a source", "A PPK2, a serial port, an instrument or an oscilloscope: Acquisition ▸ Add source (or Detect). No hardware yet? The demo set is two "
         "simulated PPK2 and two simulated UARTs.", lambda ctx, win: bool(ctx.manager.specs), "Add the demo set"),
    Step("connect", "Connect it", "Select it in the Devices list and press Connect, or Acquisition ▸ Connect all (Ctrl+Shift+C).", _connected, "Connect all"),
    Step("data", "Watch it deliver", "The current, the UART log and the numbers of the instruments appear in the cards of the Dashboard tab.", _delivering),
    Step("marker", "Mark a moment", "A marker is a note on the timeline that every card shows. It is also the way to find a moment again later (Events card ▸ Add marker, "
         "or ampersift.marker in a script).", lambda ctx, win: bool(ctx.live.events.all((KIND_MARKER,))), "Add a marker now"),
    Step("record", "Record a run", "A recording keeps everything every source delivers, to open again later without hardware (File ▸ Open recording).",
         lambda ctx, win: ctx.recorder is not None, "Start recording"),
    Step("script", "Try a script", "Tools ▸ Scripts: pick a sample from Examples - they use simulated devices - and press Run. Everything the window does, a script can do.",
         lambda ctx, win: getattr(ctx, "script_host", None) is not None or _scripts_open(win), "Open Scripts"),
    Step("automate", "Let another program in", "Remote control starts a WebSocket API for scripts and programs on this or another computer. A rig without a window can publish "
         "its numbers to Prometheus and MQTT too (docs/INTEGRATION.md).",
         lambda ctx, win: bool(getattr(ctx, "publishers", None)) or getattr(win, "control", None) is not None, "Remote control…", True),
)


def _prefs(ctx) -> Dict[str, Any]:
    p = ctx.settings.prefs.get(PREF)
    if not isinstance(p, dict):
        p = ctx.settings.prefs[PREF] = {}
    return p


def remembered(ctx) -> List[str]:
    keys = _prefs(ctx).get("done", [])
    return [k for k in keys if isinstance(k, str)]


def dismissed(ctx) -> bool:
    return bool(_prefs(ctx).get("dismissed"))


def status(ctx, win=None) -> List[Dict[str, Any]]:
    """Every step as ``{"key", "title", "hint", "done", "optional", "action"}``. A step that was done once stays done - also after a restart - and is saved when it first
    turns done; ``win`` is the main window when there is one (whether a Scripts card is open and the control API runs are things only it knows)."""
    seen = set(remembered(ctx))
    fresh = []
    out = []
    for s in STEPS:
        try:
            now_done = bool(s.done(ctx, win))
        except Exception:                                                  # noqa: BLE001  (a check must never break the window)
            now_done = False
        if now_done and s.key not in seen:
            fresh.append(s.key)
        out.append({"key": s.key, "title": s.title, "hint": s.hint, "done": now_done or s.key in seen, "optional": s.optional, "action": s.action})
    if fresh:
        p = _prefs(ctx)
        p["done"] = sorted(seen | set(fresh))
        try:
            ctx.settings.save()
        except OSError:
            pass
    return out


def progress(rows: List[Dict[str, Any]]) -> tuple:
    """``(done, total)`` of the steps that are not optional."""
    core = [r for r in rows if not r["optional"]]
    return sum(1 for r in core if r["done"]), len(core)


def should_open(ctx) -> bool:
    """Whether the application should open the checklist by itself: a new installation (no source, never switched off)."""
    return not ctx.manager.specs and not dismissed(ctx)


def dismiss(ctx, forever: bool = True) -> None:
    _prefs(ctx)["dismissed"] = bool(forever)
    try:
        ctx.settings.save()
    except OSError:
        pass


class GettingStartedDialog(QtWidgets.QDialog):
    """A window that stays beside the application (not modal) with the steps, a progress line and a button per step."""

    def __init__(self, win) -> None:
        super().__init__(win)
        self.win, self.ctx = win, win.ctx
        self.setWindowTitle("Getting started")
        self.setModal(False)
        self.setMinimumWidth(700)
        lay = QtWidgets.QVBoxLayout(self)
        self.head = QtWidgets.QLabel()
        self.head.setStyleSheet("font-size:12pt; font-weight:600;")
        lay.addWidget(self.head)
        self.bar = QtWidgets.QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(6)
        lay.addWidget(self.bar)
        self.rows: Dict[str, Dict[str, Any]] = {}
        for s in STEPS:
            box = QtWidgets.QFrame()
            box.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
            row = QtWidgets.QHBoxLayout(box)
            row.setContentsMargins(0, 4, 0, 4)
            mark = QtWidgets.QLabel("○")
            mark.setFixedWidth(22)
            mark.setStyleSheet("font-size:14pt;")
            text = QtWidgets.QLabel()
            text.setWordWrap(True)
            text.setTextFormat(Qt.TextFormat.RichText)
            text.setMinimumHeight(64)                                      # (a wrapped label is not asked for its height before the dialog is sized: leave room for title and two lines)
            row.addWidget(mark, 0, Qt.AlignmentFlag.AlignTop)
            row.addWidget(text, 1)
            btn = None
            if s.action:
                btn = QtWidgets.QPushButton(s.action)
                btn.clicked.connect(lambda _=False, k=s.key: self.do(k))
                row.addWidget(btn, 0, Qt.AlignmentFlag.AlignTop)
            lay.addWidget(box)
            self.rows[s.key] = {"mark": mark, "text": text, "button": btn, "step": s}
        self.done_note = QtWidgets.QLabel("")
        self.done_note.setWordWrap(True)
        lay.addWidget(self.done_note)
        foot = QtWidgets.QHBoxLayout()
        self.never = QtWidgets.QCheckBox("Do not open this by itself again")
        self.never.setChecked(dismissed(self.ctx))
        foot.addWidget(self.never)
        foot.addStretch(1)
        close = QtWidgets.QPushButton("Close")
        close.clicked.connect(self.close)
        foot.addWidget(close)
        lay.addLayout(foot)
        self._timer = QtCore.QTimer(self)
        self._timer.setInterval(REFRESH_MS)
        self._timer.timeout.connect(self.refresh)
        self.refresh()

    # ---------------------------------------------------------------- showing
    def showEvent(self, ev) -> None:
        super().showEvent(ev)
        self._timer.start()
        self.refresh()

    def hideEvent(self, ev) -> None:
        self._timer.stop()
        super().hideEvent(ev)

    def closeEvent(self, ev) -> None:
        dismiss(self.ctx, self.never.isChecked())
        super().closeEvent(ev)

    def refresh(self) -> List[Dict[str, Any]]:
        rows = status(self.ctx, self.win)
        done, total = progress(rows)
        self.head.setText(f"Getting started - {done} of {total} done")
        self.bar.setRange(0, total)
        self.bar.setValue(done)
        for r in rows:
            w = self.rows[r["key"]]
            w["mark"].setText("✓" if r["done"] else "○")
            w["mark"].setStyleSheet("font-size:14pt; color:%s;" % ("#5ad17a" if r["done"] else "#8da2c4"))
            tag = " <i>(optional)</i>" if r["optional"] else ""
            w["text"].setText(f"<b>{r['title']}</b>{tag}<br><span style='color:#8da2c4'>{r['hint']}</span>")
            if w["button"] is not None:
                w["button"].setEnabled(not r["done"] or r["key"] in ("marker", "script", "automate"))
        self.done_note.setText("That is the basics. Help ▸ Getting started opens this again; the full guide is in the README." if done == total else "")
        return rows

    # ---------------------------------------------------------------- doing a step
    def do(self, key: str) -> None:
        w, ctx = self.win, self.ctx
        if key == "device":
            w.add_demo_sources()
        elif key == "connect":
            w.a_connect_all.trigger()
        elif key == "marker":
            now = ctx.live.clock.now()
            n = len(ctx.live.events.all((KIND_MARKER,))) + 1
            ctx.live.events.add(Event(t_ns=now, kind=KIND_MARKER, label=f"M{n}", color="#ffd23f"))
        elif key == "record":
            if ctx.recording_state() not in ("recording", "paused"):
                w.a_record.trigger()
        elif key == "script":
            w.a_scripts.trigger()
        elif key == "automate":
            w.a_api.trigger()
        self.refresh()
