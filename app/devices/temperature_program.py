"""Programmable chamber temperature: a *program* of temperature steps over time ("85C 2h, -20C 30min, 25C 10m"), a text syntax for
it, and a runner that applies the steps to a climate chamber on schedule.

Qt-free. The runner calls ``set_setpoint(c)`` from its own thread (never from the UI thread) with timing from a monotonic clock.
A ramp is a software ramp: the setpoint moves in steps of at most 0.5 K at least every 10 s. With ``settle_tol_c`` > 0 the hold
time of a constant step only starts once ``get_actual()`` is within the tolerance of the step's temperature; the wait is limited
by ``settle_timeout_s`` and ends the run with an error when exceeded. The runner never switches a chamber on; its end action
``stop`` is the only thing that switches it off. Nothing here touches hardware by itself.
"""
from __future__ import annotations

import math
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterator, List, Optional, Tuple

from .voltage_program import ProgramError, fmt_duration, parse_duration

MIN_C, MAX_C = -40.0, 180.0                     # the VT 4002's usual working range
MIN_STEP_S = 5.0                                # nothing shorter than 5 s (the chamber's own cycle)
RAMP_STEP_C = 0.5                               # a ramp moves the setpoint by at most this much per step ...
RAMP_MAX_INTERVAL_S = 10.0                      # ... and at least this often
SETTLE_TIMEOUT_S = 4 * 3600.0                   # longest wait for a step's temperature
END_ACTIONS = ("keep", "initial", "stop")       # when finished: leave the last setpoint / go back to the first / switch the chamber off


def snap_c(c: float) -> float:
    """A temperature at the chamber's 0.1 °C resolution."""
    return round(float(c), 1)


def fmt_c(c: float) -> str:
    return f"{snap_c(c):g}"


def _ramp_steps(before: float, target: float, duration_s: float) -> int:
    return max(1, math.ceil(duration_s / RAMP_MAX_INTERVAL_S), math.ceil(abs(target - before) / RAMP_STEP_C - 1e-9))


@dataclass
class Segment:
    c: float
    duration_s: float
    ramp: bool = False                           # True: slide linearly from the previous temperature to ``c`` over the duration
    label: str = ""

    def to_dict(self) -> dict:
        return {"c": float(self.c), "duration_s": float(self.duration_s), "ramp": bool(self.ramp), "label": self.label}

    @staticmethod
    def from_dict(d: dict) -> "Segment":
        return Segment(float(d["c"]), float(d["duration_s"]), bool(d.get("ramp", False)), str(d.get("label", "")))


@dataclass
class Program:
    segments: List[Segment] = field(default_factory=list)
    repeat: int = 1                              # number of cycles; 0 = until stopped
    end_action: str = "keep"
    settle_tol_c: float = 0.0                    # > 0: a constant step's hold time starts when the actual temperature is this close
    settle_timeout_s: float = SETTLE_TIMEOUT_S   # longest wait per step for that

    # ------------------------------------------------------------------ properties
    @property
    def cycle_s(self) -> float:
        return sum(s.duration_s for s in self.segments)

    @property
    def total_s(self) -> float:
        """Programmed duration of the whole run, without settle waits (inf when it repeats forever)."""
        return math.inf if self.repeat == 0 else self.cycle_s * self.repeat

    @property
    def first_c(self) -> float:
        return self.segments[0].c if self.segments else 0.0

    def problems(self, lo_c: float = MIN_C, hi_c: float = MAX_C, device: str = "chamber") -> List[str]:
        """What is wrong with the program for a chamber that accepts ``lo_c``..``hi_c``."""
        out = []
        if not self.segments:
            out.append("The program has no steps.")
        for i, s in enumerate(self.segments, 1):
            if not math.isfinite(s.c) or not lo_c <= s.c <= hi_c:
                out.append(f"Step {i}: {s.c:g} °C is outside the {device} range ({lo_c:g} to {hi_c:g} °C).")
            if not (s.duration_s >= MIN_STEP_S) or not math.isfinite(s.duration_s):
                out.append(f"Step {i}: the duration must be at least {MIN_STEP_S:g} s.")
        if self.repeat < 0:
            out.append("The repeat count cannot be negative.")
        if self.end_action not in END_ACTIONS:
            out.append(f"Unknown end action {self.end_action!r}.")
        if not math.isfinite(self.settle_tol_c) or self.settle_tol_c < 0:
            out.append("The temperature tolerance cannot be negative.")
        if not self.settle_timeout_s > 0:
            out.append("The wait limit for a step must be positive.")
        return out

    def validate(self, lo_c: float = MIN_C, hi_c: float = MAX_C, device: str = "chamber") -> None:
        p = self.problems(lo_c, hi_c, device)
        if p:
            raise ProgramError(" ".join(p))

    # ------------------------------------------------------------------ evaluation
    def _starts(self) -> List[float]:
        t, out = 0.0, []
        for s in self.segments:
            out.append(t)
            t += s.duration_s
        return out

    def locate(self, t: float) -> Tuple[int, int, float]:
        """(cycle, segment index, seconds into the segment) at program time ``t`` (clamped to the end for finite programs)."""
        cyc_s = self.cycle_s
        if cyc_s <= 0:
            return 0, 0, 0.0
        cycle = int(t // cyc_s)
        if self.repeat and cycle >= self.repeat:
            return self.repeat - 1, len(self.segments) - 1, self.segments[-1].duration_s
        tc = t - cycle * cyc_s
        starts = self._starts()
        for i in range(len(self.segments) - 1, -1, -1):
            if tc >= starts[i]:
                return cycle, i, tc - starts[i]
        return cycle, 0, 0.0

    def c_at(self, t: float, start_c: Optional[float] = None) -> float:
        """The programmed temperature (a float on ramps) at program time ``t``; ``start_c`` is where a ramp in the first step starts."""
        if not self.segments:
            return 0.0
        cycle, i, dt = self.locate(t)
        seg = self.segments[i]
        if not seg.ramp:
            return float(seg.c)
        prev = self.segments[i - 1].c if i > 0 else (self.segments[-1].c if cycle > 0 else (seg.c if start_c is None else start_c))
        f = 0.0 if seg.duration_s <= 0 else min(1.0, dt / seg.duration_s)
        return prev + (seg.c - prev) * f

    def n_events(self) -> int:
        n = 0
        for i, s in enumerate(self.segments):
            before = self.segments[i - 1].c if i > 0 else self.segments[-1].c
            n += _ramp_steps(before, s.c, s.duration_s) if s.ramp else 1
        return n * (self.repeat or 1)

    def schedule(self, start_segment: int = 0, start_c: Optional[float] = None) -> Iterator[Tuple[float, float, int, int]]:
        """Yield (time s from run start, setpoint °C, segment index, cycle) for every setpoint change, lazily (loops may be
        endless). ``start_c`` is the temperature a ramp in the first step starts from (default: the step's own, i.e. no ramp)."""
        cycle = 0
        offset = -sum(s.duration_s for s in self.segments[:max(0, start_segment)])
        first = True
        while True:
            t = offset
            prev_c: Optional[float] = None
            for i, seg in enumerate(self.segments):
                if first and i < start_segment:
                    t += seg.duration_s
                    prev_c = seg.c
                    continue
                if prev_c is not None:
                    before = prev_c
                elif cycle > 0:
                    before = self.segments[-1].c
                else:
                    before = seg.c if start_c is None else start_c
                if not seg.ramp:
                    yield (max(0.0, t), snap_c(seg.c), i, cycle)
                else:
                    n = _ramp_steps(before, seg.c, seg.duration_s)
                    for k in range(1, n + 1):
                        yield (max(0.0, t + seg.duration_s * (k - 1) / n), snap_c(before + (seg.c - before) * k / n), i, cycle)
                t += seg.duration_s
                prev_c = seg.c
            first = False
            cycle += 1
            offset = t
            if self.repeat and cycle >= self.repeat:
                return

    # ------------------------------------------------------------------ persistence
    def to_dict(self) -> dict:
        return {"segments": [s.to_dict() for s in self.segments], "repeat": int(self.repeat), "end_action": self.end_action,
                "settle_tol_c": float(self.settle_tol_c), "settle_timeout_s": float(self.settle_timeout_s)}

    @staticmethod
    def from_dict(d: dict) -> "Program":
        return Program([Segment.from_dict(x) for x in d.get("segments", [])], int(d.get("repeat", 1)), d.get("end_action", "keep"),
                       float(d.get("settle_tol_c", 0.0)), float(d.get("settle_timeout_s", SETTLE_TIMEOUT_S)))


# ------------------------------------------------------------------------------------------------ text syntax
_NUM = r"[-+−]?\d+(?:[.,]\d+)?"
_UNIT = r"(?:\s*(?:°\s*c|º\s*c|deg\s*c|celsius|c)\b)?"
_TEMP_RE = re.compile(rf"^({_NUM}){_UNIT}$", re.I)
_STEP_RE = re.compile(rf"^({_NUM}{_UNIT})\s*(?:for|over|in|:|@)?\s*(.+)$", re.I)
_SETTLE_RE = re.compile(rf"^(?:settle|wait)(?:\s+(?:for|to|within|until))?\s*(?:±|\+/-)?\s*({_NUM}){_UNIT}$", re.I)
_TIMEOUT_RE = re.compile(r"^(?:(?:settle|wait)\s+)?timeout\s+(.+)$", re.I)
_SPLIT_RE = re.compile(r"\s*(?:,|;|\n|\bthen\b|->|→|\band\b)\s*", re.I)


def _num(s: str) -> float:
    return float(s.replace(",", ".").replace("−", "-"))


def parse_temperature(tok: str) -> float:
    """"85C", "-20 °C", "22.5", "1,5 c" -> °C."""
    m = _TEMP_RE.match(tok.strip())
    if not m:
        raise ProgramError(f"Cannot read the temperature {tok!r} (examples: 85C, -20 °C, 22.5).")
    return snap_c(_num(m.group(1)))


def parse_text(text: str) -> Program:
    """"85C 2h, -20C 30min, ramp to 60C over 45min, settle 1C, repeat 3, then stop" -> Program. Raises ProgramError."""
    prog = Program()
    if not text.strip():
        return prog
    for raw in [p for p in _SPLIT_RE.split(text.strip()) if p.strip()]:
        tok = raw.strip()
        low = tok.lower()
        m = re.fullmatch(r"(?:repeat|loop|x)\s*(\d+)(?:\s*(?:x|times))?", low) or re.fullmatch(r"(\d+)\s*x", low)
        if m:
            prog.repeat = max(1, int(m.group(1)))
            continue
        if low in ("forever", "repeat forever", "loop forever", "loop", "repeat"):
            prog.repeat = 0
            continue
        if low in ("stop", "off", "chamber off", "stop chamber", "end stop"):
            prog.end_action = "stop"
            continue
        if low in ("keep", "end keep"):
            prog.end_action = "keep"
            continue
        if low in ("return", "back", "initial", "end initial"):
            prog.end_action = "initial"
            continue
        if low in ("settle off", "wait off", "no settle", "no wait", "nowait"):
            prog.settle_tol_c = 0.0
            continue
        m = _TIMEOUT_RE.match(tok)
        if m:
            prog.settle_timeout_s = parse_duration(m.group(1))
            continue
        m = _SETTLE_RE.match(tok)
        if m:
            prog.settle_tol_c = abs(_num(m.group(1)))
            continue
        ramp = False
        if low.startswith("ramp"):
            ramp, tok = True, tok[4:].strip()
        tok = re.sub(r"^(?:to|at)\s+", "", tok, flags=re.I)
        m = _STEP_RE.match(tok)
        if not m:
            raise ProgramError(f"Cannot read the step {raw.strip()!r}. Write a temperature and a duration, e.g. 85C 2h.")
        prog.segments.append(Segment(parse_temperature(m.group(1)), parse_duration(m.group(2)), ramp))
    return prog


def format_text(prog: Program) -> str:
    parts = []
    for s in prog.segments:
        parts.append((f"ramp to {fmt_c(s.c)} °C over " if s.ramp else f"{fmt_c(s.c)} °C ") + fmt_duration(s.duration_s))
    if prog.settle_tol_c > 0:
        parts.append(f"settle {prog.settle_tol_c:g} °C")
        if prog.settle_timeout_s != SETTLE_TIMEOUT_S:
            parts.append(f"settle timeout {fmt_duration(prog.settle_timeout_s)}")
    if prog.repeat == 0:
        parts.append("repeat forever")
    elif prog.repeat > 1:
        parts.append(f"repeat {prog.repeat}")
    if prog.end_action != "keep":
        parts.append({"stop": "then stop", "initial": "then return"}[prog.end_action])
    return ", ".join(parts)


# ------------------------------------------------------------------------------------------------ runner
class ChamberRunner:
    """Applies a program on schedule in its own thread.

    ``set_setpoint(c)`` writes a setpoint (it may raise: the run then stops with ``error`` set); ``get_actual()`` returns the
    chamber's actual temperature (None / NaN when unknown), used for the settle wait and as the start of a ramp in the first
    step; ``set_run(on)`` is only called with False, by the end action ``stop``. ``on_finish(action)`` is called once the run
    has ended, with the end action that was performed ("" when stopped or failed). ``time_scale`` > 1 plays the program faster
    than real time (tests / dry runs against the simulator). Program time does not advance while paused or while waiting for a
    step's temperature."""

    IDLE, RUNNING, PAUSED, FINISHED, ERROR = "idle", "running", "paused", "finished", "error"

    def __init__(self, set_setpoint: Callable[[float], None], get_actual: Optional[Callable[[], Optional[float]]] = None,
                 on_finish: Optional[Callable[[str], None]] = None, set_run: Optional[Callable[[bool], None]] = None,
                 time_scale: float = 1.0) -> None:
        self._set = set_setpoint
        self._get_actual = get_actual
        self._on_finish = on_finish
        self._set_run = set_run
        self.time_scale = float(time_scale)
        self.program = Program()
        self.state = self.IDLE
        self.error = ""
        self.current_c: Optional[float] = None
        self.actual_c: Optional[float] = None
        self.segment = 0
        self.cycle = 0
        self.steps_applied = 0
        self.settling = False
        self.settle_waited_s = 0.0
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = False
        self._paused = False
        self._thread: Optional[threading.Thread] = None
        self._prog_t = 0.0                       # program time accumulated before ``_tick_since``
        self._tick_since: Optional[float] = None  # monotonic time since which program time advances (None: frozen)

    # ---- control
    def start(self, program: Program, start_segment: int = 0, lo_c: float = MIN_C, hi_c: float = MAX_C, device: str = "chamber") -> None:
        program.validate(lo_c, hi_c, device)
        if self._thread is not None and self._thread.is_alive():
            raise ProgramError("A program is already running.")
        if program.settle_tol_c > 0 and self._get_actual is None:
            raise ProgramError("Waiting for the temperature needs the chamber's actual temperature.")
        if program.end_action == "stop" and self._set_run is None:
            raise ProgramError("The end action \"stop the chamber\" needs a way to switch the chamber off.")
        self.program = program
        self.error = ""
        self.state = self.RUNNING
        self.segment, self.cycle, self.steps_applied = max(0, start_segment), 0, 0
        self.current_c, self.settling, self.settle_waited_s = None, False, 0.0
        self._stop, self._paused = False, False
        self._prog_t = sum(s.duration_s for s in program.segments[:max(0, start_segment)])
        self._tick_since = time.monotonic()
        self._wake.clear()
        self._thread = threading.Thread(target=self._run, args=(max(0, start_segment),), name="chamber-program", daemon=True)
        self._thread.start()

    def _update_tick(self) -> None:
        """Program time advances while the run is neither paused nor waiting for a temperature (call with the lock held)."""
        ticking = not self._paused and not self.settling and self.state in (self.RUNNING, self.PAUSED)
        now = time.monotonic()
        if self._tick_since is not None and not ticking:
            self._prog_t += (now - self._tick_since) * self.time_scale
            self._tick_since = None
        elif self._tick_since is None and ticking:
            self._tick_since = now

    def pause(self) -> None:
        with self._lock:
            if self.state == self.RUNNING:
                self._paused, self.state = True, self.PAUSED
                self._update_tick()

    def resume(self) -> None:
        with self._lock:
            if self.state == self.PAUSED:
                self._paused, self.state = False, self.RUNNING
                self._update_tick()
        self._wake.set()

    def stop(self, join: bool = True) -> None:
        self._stop = True
        self._wake.set()
        t = self._thread
        if join and t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=3.0)

    @property
    def active(self) -> bool:
        return self.state in (self.RUNNING, self.PAUSED)

    def elapsed_s(self) -> float:
        """Program time that has passed (excluding pauses and settle waits)."""
        if self.state == self.IDLE:
            return 0.0
        with self._lock:
            extra = 0.0 if self._tick_since is None else (time.monotonic() - self._tick_since) * self.time_scale
            return self._prog_t + extra

    def progress(self) -> Dict:
        total = self.program.total_s
        el = min(self.elapsed_s(), total) if math.isfinite(total) else self.elapsed_s()
        return {"state": self.state, "elapsed_s": el, "total_s": total, "remaining_s": (total - el) if math.isfinite(total) else math.inf,
                "segment": self.segment, "cycle": self.cycle, "c": self.current_c, "actual": self.actual_c, "error": self.error,
                "settling": self.settling, "settle_waited_s": self.settle_waited_s, "settle_tol_c": self.program.settle_tol_c}

    # ---- thread
    def _wait_until(self, t_prog: float) -> bool:
        """Block until program time ``t_prog``. False when stopped."""
        while not self._stop:
            if self._paused:
                self._wake.wait(0.2)
                self._wake.clear()
                continue
            remaining = (t_prog - self.elapsed_s()) / self.time_scale
            if remaining <= 0:
                return True
            self._wake.wait(min(remaining, 0.25))
            self._wake.clear()
        return False

    def _actual(self) -> Optional[float]:
        if self._get_actual is None:
            return None
        v = self._get_actual()
        self.actual_c = float(v) if v is not None and math.isfinite(v) else None
        return self.actual_c

    def _settle(self, c: float) -> bool:
        """Wait until the actual temperature is within the tolerance of ``c``; program time stands still. False when stopped."""
        tol, limit = self.program.settle_tol_c, self.program.settle_timeout_s
        with self._lock:
            self.settling, self.settle_waited_s = True, 0.0
            self._update_tick()
        try:
            last = time.monotonic()
            while not self._stop:
                if not self._paused:
                    a = self._actual()
                    if a is not None and abs(a - c) <= tol:
                        return True
                    if self.settle_waited_s > limit:
                        raise ProgramError(f"Step {self.segment + 1}: the chamber did not come within {tol:g} °C of {c:g} °C in "
                                           f"{fmt_duration(limit)}" + (f" (last {a:.1f} °C)." if a is not None else "."))
                self._wake.wait(min(1.0, 0.5 / self.time_scale))
                self._wake.clear()
                now = time.monotonic()
                if not self._paused:
                    self.settle_waited_s += (now - last) * self.time_scale
                last = now
            return False
        finally:
            with self._lock:
                self.settling = False
                self._update_tick()

    def _end_action(self, action: str) -> None:
        if action == "initial":
            self._set(snap_c(self.program.first_c))
            self.current_c = snap_c(self.program.first_c)
        elif action == "stop":
            self._set_run(False)

    def _run(self, start_segment: int) -> None:
        action = ""
        program = self.program
        try:
            start_c = self._actual() if start_segment == 0 else None
            offset = self._prog_t
            for t, c, seg, cyc in program.schedule(start_segment, start_c):
                if not self._wait_until(t + offset):
                    break
                self.segment, self.cycle = seg, cyc
                ramp = program.segments[seg].ramp
                if not (ramp and self.current_c is not None and abs(c - self.current_c) < 1e-9):
                    self._set(c)
                    self.steps_applied += 1
                self.current_c = c
                if program.settle_tol_c > 0 and not ramp and not self._settle(c):
                    break
            else:
                end = program.total_s
                if math.isfinite(end) and self._wait_until(end):
                    self._end_action(program.end_action)
                    self.state = self.FINISHED
                    action = program.end_action
        except Exception as exc:                       # a failed command ends the run visibly - never silently
            self.error = f"{type(exc).__name__}: {exc}" if not isinstance(exc, ProgramError) else str(exc)
            self.state = self.ERROR
        finally:
            with self._lock:
                if self.state in (self.RUNNING, self.PAUSED):
                    self.state = self.IDLE if self._stop else self.FINISHED
                self._paused = False
                self._update_tick()
            if self._on_finish is not None:
                try:
                    self._on_finish(action if self.state == self.FINISHED else "")
                except Exception as exc:
                    self.error = self.error or f"end action failed: {exc}"
