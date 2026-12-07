"""The capture rules at work: polls what the rules watch and starts the capture when one fires (rules: ``analysis/capture_rules.py``).

One ``CaptureRunner`` belongs to the ``AppContext`` (``ctx.captures``). Every 50 ms - on the GUI thread, which the UART field tracker needs -
it looks at the readings that arrived since the last look for each enabled channel rule, at the events that arrived for each event rule and at the
scope frames that arrived for each decode rule (a listener on the scope's frame store queues them; the frame that held the message is the first one captured).
A rule that fires runs ``ampersift.captures.fire`` on a script thread of its own (the capture waits for frames, which the GUI thread must not
do); that function writes the history entry, so a rule fired by hand from a script is in the history too.
"""
from __future__ import annotations

import collections
import threading
import time
from typing import Any, Deque, Dict, List, Optional, Tuple

import numpy as np
from PyQt6 import QtCore

from ..analysis import capture_rules as cr
from ..analysis.capture_rules import CaptureRule, RuleState
from ..core.events import Event
from ..devices.specs import SCOPE_KINDS
from .channels import KIND_FIELD, ChannelData, list_channels

POLL_MS = 50
HISTORY = 200
GUARD_NS = 1_000_000                       # readings within 1 ms of the newest one already seen wait for the next look (a binned reading may be shifted a little)
FIRST_LOOK_S = 0.5
RESOLVE_EVERY_S = 1.0
MAX_WINDOW_S = 10.0
MAX_POINTS = 4000
QUEUE = 2000                               # events held between two looks
FRAMES = 60                                # scope frames held between two looks


class CaptureRunner(QtCore.QObject):
    changed = QtCore.pyqtSignal()                 # the rules changed
    firing = QtCore.pyqtSignal(dict)              # a history entry was added or updated (a copy of it)

    def __init__(self, ctx) -> None:
        super().__init__()
        self.ctx = ctx
        self._lock = threading.RLock()
        self._rules: List[CaptureRule] = ctx.settings.get_capture_rules()
        self._states: Dict[str, RuleState] = {}
        self._events: Deque[Event] = collections.deque(maxlen=QUEUE)
        self._frames: Deque[Tuple[str, Any]] = collections.deque(maxlen=FRAMES)       # (scope id, frame) from the workers' listeners
        self._listened: Dict[str, Tuple[Any, Any]] = {}                               # scope id -> (its frame store, the listener we gave it)
        self._history: List[Dict[str, Any]] = []
        self._count = 0
        self._channels: Dict[str, Tuple[str, Optional[ChannelData], float]] = {}      # rule id -> (channel text, data, time of the lookup)
        self._busy: Dict[str, Any] = {}               # rule id -> the script run that is capturing
        self._watching = False
        self._timer = QtCore.QTimer(self)
        self._timer.setInterval(POLL_MS)
        self._timer.timeout.connect(self.poll)
        ctx.live.events.add_listener(self._on_event)
        self._sync()

    # ---------------------------------------------------------------- the rules
    @property
    def rules(self) -> List[CaptureRule]:
        with self._lock:
            return [CaptureRule.from_dict(r.to_dict()) for r in self._rules]

    def find(self, key) -> Optional[CaptureRule]:
        """A rule by its id or name (or the dict / rule that names it)."""
        key = key.get("id") if isinstance(key, dict) else getattr(key, "id", key)
        with self._lock:
            return next((r for r in self._rules if key in (r.id, r.name)), None)

    def fires(self, rule_id: str) -> int:
        with self._lock:
            st = self._states.get(rule_id)
            return st.fires if st else 0

    def set_rules(self, rules: List[CaptureRule]) -> None:
        """Replace the rules (GUI thread). A rule whose settings are unchanged keeps its counters; one that was edited or switched on starts afresh."""
        with self._lock:
            old = {r.id: r for r in self._rules}
            self._rules = [CaptureRule.from_dict(r.to_dict()) for r in rules]
            keep: Dict[str, RuleState] = {}
            for r in self._rules:
                before = old.get(r.id)
                if before is not None and r.id in self._states:
                    same = {**before.to_dict(), "enabled": r.enabled, "name": r.name} == r.to_dict()
                    if same and r.enabled and before.enabled:
                        keep[r.id] = self._states[r.id]
                    elif same and r.enabled:                                    # (switched on: count on, but look afresh)
                        keep[r.id] = RuleState(fires=self._states[r.id].fires, last_fire_ns=self._states[r.id].last_fire_ns)
            self._states = keep
            self._channels = {k: v for k, v in self._channels.items() if k in keep}
        self.ctx.settings.set_capture_rules(self._rules)
        self._sync()
        self.changed.emit()

    def reset(self, rule_id: Optional[str] = None) -> None:
        """Forget the counters and the holdoff of one rule (or of every rule): a rule that was spent can fire again."""
        with self._lock:
            for r in self._rules:
                if rule_id in (None, r.id):
                    self._states.pop(r.id, None)
        self.changed.emit()

    def _sync(self) -> None:
        with self._lock:
            watch = any(r.enabled for r in self._rules)
        self._watching = watch
        if watch and not self._timer.isActive():
            self._timer.start()
        elif not watch:
            self._timer.stop()
            self._events.clear()
            self._frames.clear()
        if not watch:
            self._unlisten()

    def shutdown(self) -> None:
        self._timer.stop()
        self._watching = False
        self._unlisten()
        for run in list(self._busy.values()):
            run.stop()

    # ---------------------------------------------------------------- history
    def history(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(h) for h in self._history[-max(0, int(limit)):]]

    def count(self) -> int:
        """The number of the newest history entry (0 before the first)."""
        with self._lock:
            return self._count

    def begin(self, rule: CaptureRule, t_s: float, cause: str = "") -> Dict[str, Any]:
        """A capture starts (called by ``captures.fire``): a new history entry, state ``capturing``."""
        with self._lock:
            self._count += 1
            entry = {"n": self._count, "rule": rule.id, "name": rule.name, "cause": cause, "t": float(t_s), "wall": time.time(),
                     "state": "capturing", "scope": "", "frames": 0, "files": [], "marker": None, "error": ""}
            self._history.append(entry)
            del self._history[:-HISTORY]
            snap = dict(entry)
        self.firing.emit(snap)
        return entry

    def update(self, entry: Dict[str, Any], **fields: Any) -> None:
        with self._lock:
            entry.update(fields)
            snap = dict(entry)
        self.firing.emit(snap)

    def skip(self, rule: CaptureRule, t_s: float, cause: str, why: str) -> None:
        entry = self.begin(rule, t_s, cause)
        self.update(entry, state="skipped", error=why)

    # ---------------------------------------------------------------- watching
    def _on_event(self, what: str, ev: Event) -> None:
        if what == "add" and self._watching:                    # (any thread: only queue it; the next look decides)
            self._events.append(ev)

    def _state(self, rule: CaptureRule) -> RuleState:
        with self._lock:
            return self._states.setdefault(rule.id, RuleState())

    def _scope_id(self, rule: CaptureRule) -> str:
        """The oscilloscope a rule uses: the one it names, else the first there is ("" without one)."""
        if rule.scope:
            return rule.scope
        return next((sid for sid, spec in self.ctx.manager.specs.items() if spec.kind in SCOPE_KINDS), "")

    def _listen(self, sid: str) -> None:
        if sid in self._listened:
            return
        store = self.ctx.live.scopes.get(sid)
        if store is None:
            return

        def on_frame(_store, frame, sid=sid) -> None:                    # (a worker thread: only queue it)
            if self._watching and not frame.roll and not frame.peak:
                self._frames.append((sid, frame))
        store.add_listener(on_frame)
        self._listened[sid] = (store, on_frame)

    def _unlisten(self, keep=()) -> None:
        for sid in [s for s in self._listened if s not in keep]:
            store, fn = self._listened.pop(sid)
            store.remove_listener(fn)

    def poll(self) -> None:
        """One look at everything the enabled rules watch (the timer calls it; tests call it too)."""
        with self._lock:
            rules = [r for r in self._rules if r.enabled]
        incoming = []
        while self._events:
            try:
                incoming.append(self._events.popleft())
            except IndexError:
                break
        wanted = {self._scope_id(r) for r in rules if r.when == "decode" and not r.problems()} - {""}
        for sid in wanted:
            self._listen(sid)
        self._unlisten(keep=wanted)
        frames = []
        while self._frames:
            try:
                frames.append(self._frames.popleft())
            except IndexError:
                break
        for rule in rules:
            if rule.problems():
                continue
            if rule.when == "event":
                st = self._state(rule)
                for ev in incoming:
                    if cr.feed_event(rule, st, ev):
                        self._trigger(rule, ev.t_ns, f"event {ev.label!r}" if ev.label else f"a {ev.kind} event")
            elif rule.when == "decode":
                st = self._state(rule)
                sid = self._scope_id(rule)
                for fsid, frame in frames:
                    if fsid != sid:
                        continue
                    text = cr.decode_text(rule, frame)
                    if cr.feed_decoded(rule, st, int(frame.t_ns), text):
                        shown = text if len(text) <= 60 else text[:57] + "..."
                        self._trigger(rule, int(frame.t_ns), f"{rule.protocol.upper()} message {shown!r}", frame)
            else:
                self._poll_channel(rule)

    def _resolve(self, rule: CaptureRule) -> Optional[ChannelData]:
        have = self._channels.get(rule.id)
        if have is not None and have[0] == rule.channel and (have[1] is not None and have[1].alive() or time.monotonic() - have[2] < RESOLVE_EVERY_S):
            return have[1] if have[1] is not None and have[1].alive() else None
        data = None
        for info in list_channels(self.ctx):
            if info.session == "live" and rule.channel in (info.key, info.label):
                data = ChannelData(self.ctx, info)
                break
        self._channels[rule.id] = (rule.channel, data, time.monotonic())
        return data

    def _poll_channel(self, rule: CaptureRule) -> None:
        data = self._resolve(rule)
        if data is None:
            return
        st = self._state(rule)
        anchor = data.anchor_ns()
        if st.seen_ns == 0:                                      # (the first look: only what happens from now on counts)
            st.seen_ns = anchor
            return
        if data.info.kind == KIND_FIELD:
            self.ctx.uart_fields.update(force=True)
        seconds = min(MAX_WINDOW_S, max(0.1, (anchor - st.seen_ns) / 1e9 + 0.05))
        t_rel, _mean, lo, hi = data.window_full(seconds, MAX_POINTS)
        if not len(t_rel):
            return
        t_abs = (anchor + np.asarray(t_rel) * 1e9).astype(np.int64)
        keep = t_abs > st.seen_ns + GUARD_NS
        if not keep.any():
            return
        for t_ns in cr.feed_channel(rule, st, t_abs[keep], np.asarray(lo)[keep], np.asarray(hi)[keep]):
            self._trigger(rule, int(t_ns), f"{rule.describe(data.label)} (seen {self._seen_value(rule, lo, hi, keep)})")

    @staticmethod
    def _seen_value(rule: CaptureRule, lo, hi, keep) -> str:
        """The value that broke the rule, for the history: the largest above the window, else the smallest below it."""
        hi, lo = np.asarray(hi)[keep], np.asarray(lo)[keep]
        if rule.above is not None and np.isfinite(hi).any() and np.nanmax(hi) > rule.above:
            return f"{np.nanmax(hi):.4g}"
        return f"{np.nanmin(lo):.4g}" if np.isfinite(lo).any() else "?"

    # ---------------------------------------------------------------- firing
    def fire_now(self, rule_id: str, cause: str = "fired by hand") -> bool:
        """Perform one rule's capture now (the dialog's *Capture now*); False when there is no such rule. Its counters are not touched."""
        rule = self.find(rule_id)
        if rule is None:
            return False
        self._trigger(rule, int(self.ctx.live.clock.now()), cause)
        return True

    def _trigger(self, rule: CaptureRule, t_ns: int, cause: str, frame=None) -> None:
        t_s = t_ns / 1e9
        run = self._busy.get(rule.id)
        if run is not None and run.alive:
            self.skip(rule, t_s, cause, "the previous capture of this rule is still running")
            return
        from ..scripting import install_module, runtime
        from ..scripting.host import host_for
        install_module()
        source = f"import ampersift as ap\nap.captures.fire({rule.id!r}, {t_s!r}, {cause!r})\n"
        run = runtime.ScriptRun(host_for(self.ctx), source, f"<capture {rule.name}>", name=f"capture {rule.name}", argv=[])
        run.options.auto_connect = False                         # (a rule never connects a scope by itself)
        run.matched_frame = frame                                # (a decode rule: the frame that held the message is the first one captured)
        self._busy[rule.id] = run
        run.start()
