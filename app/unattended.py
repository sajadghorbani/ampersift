"""Running without anyone watching (``python -m app --serve --record --reconnect``, ``ampersift.unattended``): a recording that rolls over to a new one every so often
and keeps only the newest few, and a watchdog that connects a source again when it failed and gave up.

Both are driven by one timer on the GUI thread (``Unattended``, one per application context, ``ctx.unattended``); every decision is a method with a clock argument, so the
tests need no waiting.

* ``RollingRecorder`` starts a recording named ``name`` and, every ``every_s`` seconds, finishes it and starts the next - a rig that runs for weeks then holds recordings
  of a day each, not one that grew without end. A recording that failed (the disk was full) is started again, at most every 30 s. A recording somebody stopped on purpose
  (the control API, a script) is left stopped. With ``keep`` the oldest recordings *this feature made* beyond the newest ``keep`` are deleted - only those, only finished
  ones, only folders in the recordings directory: the names it made are kept in ``.rolling-<name>.json`` there, so the limit also holds across a restart.
* ``Reconnector`` connects a source that is in the ``error`` state (failed and not retrying) every ``every_s`` seconds - when it is one that connects at start or was up
  since this process began; a source somebody disconnected on purpose (state ``idle``) is left alone.
"""
from __future__ import annotations

import json
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

TICK_MS = 1000
RETRY_S = 30.0
MIN_EVERY_S = 60.0                                                          # (a recording of less than a minute is a mistake)


def _log(text: str) -> None:
    try:
        print(f"{time.strftime('%H:%M:%S')}  [unattended] {text}", file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


def _marker_name(name: str) -> str:
    return ".rolling-" + (re.sub(r"[^A-Za-z0-9_.-]", "_", name) or "rig") + ".json"


class RollingRecorder:
    def __init__(self, ctx, name: str = "rig", every_s: float = 24 * 3600.0, keep: int = 0, clock: Callable[[], float] = time.monotonic,
                 log: Callable[[str], None] = _log) -> None:
        if every_s and every_s < MIN_EVERY_S:
            raise ValueError(f"a recording rolls over at most once a minute (every={every_s / 3600:g} h is too short)")
        if keep < 0:
            raise ValueError("keep is a number of recordings (0 keeps them all)")
        self.ctx, self.name, self.every_s, self.keep, self.clock, self.log = ctx, str(name).strip() or "rig", float(every_s), int(keep), clock, log
        self.made: List[str] = []                                           # folder names of the recordings this feature started, oldest first
        self.rolled = 0
        self.removed = 0
        self.started_at: Optional[float] = None
        self.next_try = 0.0
        self.last_error = ""
        self.stopped = False

    # ---------------------------------------------------------------- the marker file
    def _root(self) -> Path:
        return Path(self.ctx.settings.recordings_dir())

    def _marker(self) -> Path:
        return self._root() / _marker_name(self.name)

    def _load(self) -> List[str]:
        try:
            data = json.loads(self._marker().read_text(encoding="utf-8"))
            return [n for n in data.get("made", []) if isinstance(n, str) and n and n == Path(n).name and n not in (".", "..")]
        except (OSError, ValueError, AttributeError):
            return []

    def _save(self) -> None:
        try:
            self._marker().write_text(json.dumps({"name": self.name, "made": self.made}, indent=1), encoding="utf-8")
        except OSError as exc:
            self.log(f"cannot write {self._marker().name}: {exc}")

    # ---------------------------------------------------------------- the recording
    def start(self) -> Path:
        """Start the first recording (``RuntimeError`` / ``OSError`` when that cannot be done: the caller says so and stops). A recording that is already running is taken
        over: it is rolled at the usual time."""
        self.made = [n for n in self._load() if (self._root() / n).is_dir()]
        if self.ctx.recording_state() in ("recording", "paused"):
            path = self.ctx.recorder.path
        else:
            path = self.ctx.start_recording(self.name)
        self._made(path)
        self.started_at = self.clock()
        return path

    def _made(self, path: Optional[Path]) -> None:
        if path is not None and path.name not in self.made:
            self.made.append(path.name)
        self._save()

    def tick(self, now: Optional[float] = None) -> None:
        now = self.clock() if now is None else now
        if self.stopped or now < self.next_try:
            return
        state = self.ctx.recording_state()
        try:
            if state == "error":
                self.log(f"the recording failed ({getattr(self.ctx.recorder, 'error', '') or 'no reason given'}): starting a new one")
                self._begin(now)
            elif state in ("recording", "paused") and self.every_s and self.started_at is not None and now - self.started_at >= self.every_s:
                self.roll(now)
        except (OSError, RuntimeError) as exc:
            self.last_error = str(exc)
            self.next_try = now + RETRY_S
            self.log(f"cannot start a recording: {exc} (trying again in {RETRY_S:g} s)")

    def _begin(self, now: float) -> Path:
        path = self.ctx.start_recording(self.name)
        self._made(path)
        self.started_at = now
        self.last_error = ""
        return path

    def roll(self, now: Optional[float] = None) -> Path:
        """Finish the current recording and start the next one now; the oldest beyond ``keep`` are deleted."""
        now = self.clock() if now is None else now
        rec = self.ctx.recorder
        if rec is not None and rec.state in ("recording", "paused", "error"):
            rec.stop()
            self.ctx.recording_changed.emit()
        path = self._begin(now)
        self.rolled += 1
        self.log(f"rolled over to {path.name}")
        self.prune()
        return path

    def prune(self) -> List[str]:
        """Delete the recordings this feature made beyond the newest ``keep``; returns their names. Anything that is not a finished recording folder of ours is left."""
        if not self.keep or len(self.made) <= self.keep:
            return []
        root = self._root().resolve()
        gone: List[str] = []
        for name in list(self.made[:-self.keep]):
            folder = (root / name)
            ok = folder.parent.resolve() == root and folder.is_dir() and not folder.is_symlink() and name == Path(name).name
            if ok:
                try:
                    ok = json.loads((folder / "manifest.json").read_text(encoding="utf-8")).get("status") == "complete"
                except (OSError, ValueError, AttributeError):
                    ok = False
            if not folder.exists():
                self.made.remove(name)                                      # (somebody else removed it)
                continue
            if not ok:
                continue                                                    # (not finished, not ours any more, not a recording: not touched)
            try:
                shutil.rmtree(folder)
            except OSError as exc:
                self.log(f"cannot delete {name}: {exc}")
                continue
            self.made.remove(name)
            gone.append(name)
        if gone:
            self.removed += len(gone)
            self.log(f"deleted {len(gone)} old recording{'s' if len(gone) != 1 else ''}: {', '.join(gone)}")
        self._save()
        return gone

    def stop(self) -> None:
        """Stop rolling; the recording that runs is finished too (what ``ampersift.unattended.stop`` promises)."""
        self.stopped = True
        rec = self.ctx.recorder
        if rec is not None and rec.state in ("recording", "paused"):
            rec.stop()
            self.ctx.recording_changed.emit()

    def status(self) -> Dict[str, Any]:
        rec = self.ctx.recorder
        return {"name": self.name, "every_hours": self.every_s / 3600.0, "keep": self.keep, "recording": self.ctx.recording_state(), "path": str(rec.path) if rec is not None and rec.path else "",
                "rolled": self.rolled, "removed": self.removed, "recordings": list(self.made), "last_error": self.last_error}


class Reconnector:
    def __init__(self, ctx, every_s: float = 30.0, clock: Callable[[], float] = time.monotonic, log: Callable[[str], None] = _log) -> None:
        if not every_s >= 1.0:
            raise ValueError("a source is tried again at most once a second")
        self.ctx, self.every_s, self.clock, self.log = ctx, float(every_s), clock, log
        self.attempts = 0
        self.last: Dict[str, str] = {}
        self._seen_up: set = set()
        self._next: Dict[str, float] = {}

    def states(self) -> Dict[str, str]:
        now = self.ctx.manager.clock.now()
        out = {}
        for spec in list(self.ctx.manager.specs.values()):
            try:
                out[spec.id] = self.ctx.manager.session.health_for(spec.id).snapshot(now).state.value
            except Exception:                                              # noqa: BLE001  (a source that is being removed)
                continue
        return out

    def tick(self, now: Optional[float] = None) -> int:
        """Look at the sources; connect each failed one that is due. Returns how many were tried."""
        now = self.clock() if now is None else now
        tried = 0
        specs = self.ctx.manager.specs
        for sid, state in self.states().items():
            spec = specs.get(sid)
            if spec is None:
                continue
            if state in ("running", "stalled"):
                self._seen_up.add(sid)
            if state != "error" or not (spec.auto_connect or sid in self._seen_up) or now < self._next.get(sid, 0.0):
                continue
            self._next[sid] = now + self.every_s
            self.attempts += 1
            tried += 1
            self.last[sid] = state
            self.log(f"{spec.name} failed: connecting it again")
            try:
                self.ctx.manager.connect(sid)
            except Exception as exc:                                       # noqa: BLE001
                self.log(f"cannot connect {spec.name}: {exc}")
        return tried

    def status(self) -> Dict[str, Any]:
        return {"every": self.every_s, "attempts": self.attempts, "states": self.states()}


class Unattended:
    """The timer and the two helpers of one application context (``ctx.unattended``). Create and use it on the GUI thread."""

    def __init__(self, ctx) -> None:
        from PyQt6 import QtCore
        self.ctx = ctx
        self.rolling: Optional[RollingRecorder] = None
        self.watchdog: Optional[Reconnector] = None
        self._timer = QtCore.QTimer()
        self._timer.setInterval(TICK_MS)
        self._timer.timeout.connect(self.tick)

    def tick(self) -> None:
        for helper in (self.rolling, self.watchdog):
            if helper is not None:
                try:
                    helper.tick()
                except Exception as exc:                                   # noqa: BLE001  (one failing look must not end the others)
                    _log(f"{type(helper).__name__}: {type(exc).__name__}: {exc}")

    def _sync(self) -> None:
        if (self.rolling or self.watchdog) and not self._timer.isActive():
            self._timer.start()
        elif not (self.rolling or self.watchdog):
            self._timer.stop()

    def record(self, name: str = "rig", every_hours: float = 24.0, keep: int = 0) -> RollingRecorder:
        """Start a rolling recording (replacing one that was running); ``ValueError`` for a wrong option, ``OSError`` / ``RuntimeError`` when it cannot start."""
        rolling = RollingRecorder(self.ctx, name, float(every_hours) * 3600.0, int(keep))
        if self.rolling is not None:
            self.rolling.stopped = True                                    # (the recording that runs is taken over, not finished)
        rolling.start()
        self.rolling = rolling
        self._sync()
        return rolling

    def reconnect(self, every: float = 30.0) -> Reconnector:
        self.watchdog = Reconnector(self.ctx, every)
        self._sync()
        return self.watchdog

    def stop(self, which: Optional[str] = None) -> List[str]:
        """Stop ``"record"``, ``"reconnect"`` or both; returns what was stopped."""
        if which not in (None, "record", "reconnect"):
            raise ValueError("stop 'record', 'reconnect' or both (None)")
        out = []
        if which in (None, "record") and self.rolling is not None:
            self.rolling.stop()
            self.rolling = None
            out.append("record")
        if which in (None, "reconnect") and self.watchdog is not None:
            self.watchdog = None
            out.append("reconnect")
        self._sync()
        return out

    def status(self) -> Dict[str, Any]:
        return {"record": self.rolling.status() if self.rolling is not None else None, "reconnect": self.watchdog.status() if self.watchdog is not None else None}

    def shutdown(self) -> None:
        self._timer.stop()


def of(ctx) -> Unattended:
    """The ``Unattended`` of an application context (made on first use, on the GUI thread)."""
    u = getattr(ctx, "unattended", None)
    if u is None:
        u = ctx.unattended = Unattended(ctx)
    return u
