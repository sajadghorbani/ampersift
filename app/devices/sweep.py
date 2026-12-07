"""Sweeps: a *program* of steps and ramps of one quantity over time ("2V 200min, 3V 10min, ramp 1V 30s, repeat 3, then off"), a text
syntax for it, and a runner that applies the steps on schedule to anything that can be swept: a supply's voltage or current limit, an
attenuator channel, a chamber's temperature. What is swept is described by a ``Profile`` (unit, range, resolution, how a ramp is cut
into steps, whether the device reads its value back so a step can wait until it is reached).

Qt-free. The runner calls ``set_value(v)`` from its own thread (never from the UI thread), with timing taken from a monotonic clock,
so a busy UI cannot make a step late. Values are integers in thousandths of the unit (mV, mA, mdB, m°C) so programs stay exact.
Nothing here touches hardware by itself.
"""
from __future__ import annotations

import math
import re
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Callable, Dict, Iterator, List, Optional, Tuple

MIN_MV, MAX_MV = 800, 5000                      # the PPK2's source-meter range
MIN_STEP_S = 0.05                               # nothing shorter than 50 ms (USB command + settling)
RAMP_STEP_MV = 10
RAMP_MIN_INTERVAL_S = 0.1
SETTLE_TIMEOUT_S = 4 * 3600.0                   # longest wait for a step's value
END_ACTIONS = ("keep", "initial", "off")        # when finished: leave the last value / go back to the first / switch the device off


class ProgramError(ValueError):
    pass


# ------------------------------------------------------------------------------------------------ what is swept
@dataclass(frozen=True)
class Profile:
    """The quantity a sweep drives and the limits of the device that takes it. Values are thousandths of ``unit``.

    * ``lo`` / ``hi``: what the device accepts; ``quantum``: the smallest change it takes (entries snap to it).
    * ``ramp``: ``"smooth"`` cuts a ramp into steps of at least ``ramp_res`` no faster than every ``ramp_min_interval_s`` (a supply);
      ``"coarse"`` into steps of at most ``ramp_max_step`` at least every ``ramp_max_interval_s`` (a chamber that reacts slowly).
    * ``settle``: the device reads its value back, so a constant step can wait until the reading is within a tolerance.
    * ``off_label``: what the end action "off" does ("" = the device cannot be switched off)."""
    key: str = "voltage"
    unit: str = "V"
    name: str = "Voltage"
    noun: str = "voltage"
    device: str = "PPK2"
    lo: int = MIN_MV
    hi: int = MAX_MV
    decimals: int = 2
    quantum: int = 1
    min_step_s: float = MIN_STEP_S
    ramp: str = "smooth"
    ramp_res: int = RAMP_STEP_MV
    ramp_min_interval_s: float = RAMP_MIN_INTERVAL_S
    ramp_max_step: int = 500
    ramp_max_interval_s: float = 10.0
    settle: bool = False
    drag_snap: int = 50
    off_label: str = "Switch the DUT supply off"

    # ---- numbers
    def snap(self, v: float) -> int:
        q = max(1, int(self.quantum))
        return int(round(round(float(v) / q) * q))

    def clamp(self, v: float) -> int:
        return self.snap(max(self.lo, min(self.hi, float(v))))

    def fmt(self, v: float, unit: bool = True, decimals: Optional[int] = None) -> str:
        """"3.3 V", "-20 °C", "12.25 dB" (``decimals`` fixed: "3.30")."""
        x = round(float(v) / 1000.0, 6)
        text = f"{x:.{decimals}f}" if decimals is not None else f"{x:g}"
        return f"{text} {self.unit}" if unit else text

    def range_text(self) -> str:
        sep = " to " if self.lo < 0 else "-"
        return f"{self.lo / 1000:g}{sep}{self.hi / 1000:g} {self.unit}"

    def end_label(self, action: str) -> str:
        return {"keep": f"Keep the last {self.noun}", "initial": f"Return to the first {self.noun}", "off": self.off_label}[action]

    # ---- ramps
    def ramp_count(self, before: float, target: float, duration_s: float) -> int:
        """How many steps a ramp from ``before`` to ``target`` over ``duration_s`` is cut into."""
        span = abs(float(target) - float(before))
        if self.ramp == "coarse":
            return max(1, math.ceil(duration_s / self.ramp_max_interval_s), math.ceil(span / self.ramp_max_step - 1e-9))
        return max(1, min(int(duration_s / self.ramp_min_interval_s), int(span // max(1, self.ramp_res))))

    # ---- text
    @property
    def value_re(self) -> str:
        return _VALUE_RES.get(self.key, _VALUE_RES["voltage"])

    def parse_value(self, tok: str) -> int:
        """"3V", "3300 mV", "1,8" -> 3000 / 3300 / 1800 (thousandths of the unit)."""
        t = tok.strip()
        m = _PARSE_RES.get(self.key, _PARSE_RES["voltage"]).match(t)
        if not m:
            raise ProgramError(f"Cannot read the {self.noun} {tok!r} (examples: {_EXAMPLES.get(self.key, _EXAMPLES['voltage'])}).")
        val = _num(m.group(1))
        unit = (m.group(2) or "").lower() if m.lastindex and m.lastindex >= 2 else ""
        if self.key == "voltage":
            mv = val if unit == "mv" else val * 1000 if unit.startswith("v") else (val * 1000 if val <= 6 else val)
        elif self.key == "current":
            mv = val if unit == "ma" else val * 1000 if unit.startswith("a") else (val * 1000 if val <= 20 else val)
        elif self.key == "temperature":
            mv = round(val, 1) * 1000
        else:
            mv = val * 1000
        return int(round(mv))


_NUM = r"\d+(?:[.,]\d+)?"
_SNUM = r"[-+−]?\d+(?:[.,]\d+)?"
_C_UNIT = r"(?:\s*(?:°\s*c|º\s*c|deg\s*c|celsius|c)\b)?"
_VALUE_RES = {
    "voltage": rf"{_NUM}\s*(?:mv|v|volts?)?",
    "current": rf"{_NUM}\s*(?:ma|a|amps?)?",
    "attenuation": rf"{_NUM}\s*(?:db)?",
    "temperature": rf"{_SNUM}{_C_UNIT}",
}
_PARSE_RES = {
    "voltage": re.compile(rf"^({_NUM})\s*(mv|v|volts?)?$", re.I),
    "current": re.compile(rf"^({_NUM})\s*(ma|a|amps?)?$", re.I),
    "attenuation": re.compile(rf"^({_NUM})\s*(db)?$", re.I),
    "temperature": re.compile(rf"^({_SNUM}){_C_UNIT}$", re.I),
}
_EXAMPLES = {"voltage": "3V, 2.5 V, 3300 mV", "current": "0.5A, 500 mA", "attenuation": "20 dB, 12.5", "temperature": "85C, -20 °C, 22.5"}
_STEP_EXAMPLE = {"voltage": "3V", "current": "0.5A", "attenuation": "20dB", "temperature": "85C"}

PPK2_PROFILE = Profile()


# ------------------------------------------------------------------------------------------------ segments and programs
@dataclass
class Segment:
    value: int                                   # thousandths of the unit (mV for a voltage sweep)
    duration_s: float
    ramp: bool = False                           # True: slide linearly from the previous value to ``value`` over the duration
    label: str = ""

    @property
    def mv(self) -> int:                         # (the name from the days of voltage-only programs)
        return self.value

    @mv.setter
    def mv(self, v: int) -> None:
        self.value = v

    def to_dict(self) -> dict:
        return {"value": int(self.value), "duration_s": float(self.duration_s), "ramp": bool(self.ramp), "label": self.label}

    @staticmethod
    def from_dict(d: dict) -> "Segment":
        v = d["value"] if "value" in d else d["mv"] if "mv" in d else round(float(d["c"]) * 1000)
        return Segment(int(v), float(d["duration_s"]), bool(d.get("ramp", False)), str(d.get("label", "")))


@dataclass
class Program:
    segments: List[Segment] = field(default_factory=list)
    repeat: int = 1                              # number of cycles; 0 = until stopped
    end_action: str = "keep"
    settle_tol: int = 0                          # > 0: a constant step's hold time starts when the actual value is this close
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
    def first_value(self) -> int:
        return self.segments[0].value if self.segments else 0

    def problems(self, lo: Optional[int] = None, hi: Optional[int] = None, device: Optional[str] = None,
                 profile: Profile = PPK2_PROFILE) -> List[str]:
        """What is wrong with the program for a device that can take ``lo``..``hi`` (default: the profile's)."""
        p = profile if lo is None and hi is None and device is None else replace(
            profile, lo=profile.lo if lo is None else lo, hi=profile.hi if hi is None else hi,
            device=profile.device if device is None else device)
        out = []
        if not self.segments:
            out.append("The program has no steps.")
        for i, s in enumerate(self.segments, 1):
            if not p.lo <= s.value <= p.hi:
                out.append(f"Step {i}: {p.fmt(s.value, decimals=2 if p.key == 'voltage' else None)} is outside the {p.device} range "
                           f"({p.range_text()}).")
            if not (s.duration_s >= p.min_step_s) or not math.isfinite(s.duration_s):
                out.append(f"Step {i}: the duration must be at least {fmt_duration(p.min_step_s)}.")
        if self.repeat < 0:
            out.append("The repeat count cannot be negative.")
        if self.end_action not in END_ACTIONS:
            out.append(f"Unknown end action {self.end_action!r}.")
        if not math.isfinite(self.settle_tol) or self.settle_tol < 0:
            out.append(f"The {p.noun} tolerance cannot be negative.")
        if not self.settle_timeout_s > 0:
            out.append("The wait limit for a step must be positive.")
        return out

    def validate(self, lo: Optional[int] = None, hi: Optional[int] = None, device: Optional[str] = None,
                 profile: Profile = PPK2_PROFILE) -> None:
        p = self.problems(lo, hi, device, profile)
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
        """(cycle, segment index, seconds into the segment) at run time ``t`` (clamped to the end for finite programs)."""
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

    def value_at(self, t: float, start: Optional[float] = None) -> float:
        """The programmed value (a float on ramps) at run time ``t``; ``start`` is where a ramp in the first step starts."""
        if not self.segments:
            return 0.0
        cycle, i, dt = self.locate(t)
        seg = self.segments[i]
        if not seg.ramp:
            return float(seg.value)
        prev = self.segments[i - 1].value if i > 0 else (self.segments[-1].value if cycle > 0 else (seg.value if start is None else start))
        f = 0.0 if seg.duration_s <= 0 else min(1.0, dt / seg.duration_s)
        return prev + (seg.value - prev) * f

    mv_at = value_at

    def n_events(self, profile: Profile = PPK2_PROFILE) -> int:
        n = 0
        for i, s in enumerate(self.segments):
            before = self.segments[i - 1].value if i > 0 else self.segments[-1].value
            n += profile.ramp_count(before, s.value, s.duration_s) if s.ramp else 1
        return n * (self.repeat or 1)

    def schedule(self, start_segment: int = 0, start_value: Optional[float] = None,
                 profile: Profile = PPK2_PROFILE) -> Iterator[Tuple[float, int, int, int]]:
        """Yield (time s from run start, value, segment index, cycle) for every change, lazily (loops may be endless).
        ``start_value`` is the value a ramp in the first step starts from (default: the step's own, i.e. no ramp)."""
        cycle = 0
        offset = -sum(s.duration_s for s in self.segments[:max(0, start_segment)])
        first = True
        while True:
            t = offset
            prev: Optional[int] = None
            for i, seg in enumerate(self.segments):
                if first and i < start_segment:
                    t += seg.duration_s
                    prev = seg.value
                    continue
                if prev is not None:
                    before = prev
                elif cycle > 0:
                    before = self.segments[-1].value
                else:
                    before = seg.value if start_value is None else start_value
                if not seg.ramp:
                    yield (max(0.0, t), int(seg.value), i, cycle)
                else:
                    n = profile.ramp_count(before, seg.value, seg.duration_s)
                    for k in range(1, n + 1):
                        yield (max(0.0, t + seg.duration_s * (k - 1) / n), profile.snap(before + (seg.value - before) * k / n), i, cycle)
                t += seg.duration_s
                prev = seg.value
            first = False
            cycle += 1
            offset = t
            if self.repeat and cycle >= self.repeat:
                return

    # ------------------------------------------------------------------ persistence
    def to_dict(self) -> dict:
        return {"segments": [s.to_dict() for s in self.segments], "repeat": int(self.repeat), "end_action": self.end_action,
                "settle_tol": int(self.settle_tol), "settle_timeout_s": float(self.settle_timeout_s)}

    @staticmethod
    def from_dict(d: dict) -> "Program":
        end = d.get("end_action", "keep")
        end = "off" if end == "stop" else end                # (a chamber program's "stop the chamber")
        tol = d["settle_tol"] if "settle_tol" in d else round(float(d.get("settle_tol_c", 0.0)) * 1000)
        return Program([Segment.from_dict(x) for x in d.get("segments", [])], int(d.get("repeat", 1)), end, int(tol),
                       float(d.get("settle_timeout_s", SETTLE_TIMEOUT_S)))


# ------------------------------------------------------------------------------------------------ text syntax
_DUR_UNITS = {"ms": 0.001, "msec": 0.001, "s": 1.0, "sec": 1.0, "secs": 1.0, "second": 1.0, "seconds": 1.0,
              "m": 60.0, "min": 60.0, "mins": 60.0, "minute": 60.0, "minutes": 60.0,
              "h": 3600.0, "hr": 3600.0, "hrs": 3600.0, "hour": 3600.0, "hours": 3600.0, "d": 86400.0, "day": 86400.0, "days": 86400.0}
_DUR_PART_RE = re.compile(rf"({_NUM})\s*([a-z]+)", re.I)
_SPLIT_RE = re.compile(r"\s*(?:,|;|\n|\bthen\b|->|→|\band\b)\s*", re.I)
_TIMEOUT_RE = re.compile(r"^(?:(?:settle|wait)\s+)?timeout\s+(.+)$", re.I)


def _num(s: str) -> float:
    return float(s.replace(",", ".").replace("−", "-"))


def parse_voltage(tok: str) -> int:
    return PPK2_PROFILE.parse_value(tok)


def parse_duration(text: str) -> float:
    """"200min", "10 s", "1h30m", "250 ms", "1.5h" -> seconds."""
    t = text.strip().lower()
    if not t:
        raise ProgramError("A step needs a duration (for example 10s, 5min, 1h30m).")
    parts = _DUR_PART_RE.findall(t)
    if not parts or "".join(f"{a}{b}" for a, b in parts).replace(" ", "") != re.sub(r"\s+", "", t).replace("for", ""):
        # tolerate a bare number as seconds
        if re.fullmatch(_NUM, t):
            return _num(t)
        raise ProgramError(f"Cannot read the duration {text!r} (examples: 10s, 5min, 1h30m).")
    total = 0.0
    for a, unit in parts:
        if unit not in _DUR_UNITS:
            raise ProgramError(f"Unknown time unit {unit!r} in {text!r} (use ms, s, min, h).")
        total += _num(a) * _DUR_UNITS[unit]
    return total


def parse_text(text: str, profile: Profile = PPK2_PROFILE) -> Program:
    """"2V 200min, 3V 10min, 1V 10s, ramp 3.3V 30s, repeat 5, then off" -> Program (``profile`` says what the values are: volts,
    amperes, dB, °C). Raises ProgramError with a helpful message."""
    prog = Program()
    if not text.strip():
        return prog
    step_re = re.compile(rf"^({profile.value_re})\s*(?:for|over|in|:|@)?\s*(.+)$", re.I)
    settle_re = re.compile(rf"^(?:settle|wait)(?:\s+(?:for|to|within|until))?\s*(?:±|\+/-)?\s*({profile.value_re})$", re.I)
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
        if low in ("off", "dut off", "end off", "then off", "stop", "chamber off", "stop chamber", "end stop"):
            prog.end_action = "off"
            continue
        if low in ("keep", "end keep"):
            prog.end_action = "keep"
            continue
        if low in ("return", "back", "initial", "end initial"):
            prog.end_action = "initial"
            continue
        if profile.settle:
            if low in ("settle off", "wait off", "no settle", "no wait", "nowait"):
                prog.settle_tol = 0
                continue
            m = _TIMEOUT_RE.match(tok)
            if m:
                prog.settle_timeout_s = parse_duration(m.group(1))
                continue
            m = settle_re.match(tok)
            if m:
                prog.settle_tol = abs(profile.parse_value(m.group(1)))
                continue
        ramp = False
        if low.startswith("ramp"):
            ramp, tok = True, tok[4:].strip()
        tok = re.sub(r"^(?:to|at)\s+", "", tok, flags=re.I)
        m = step_re.match(tok)
        if not m:
            raise ProgramError(f"Cannot read the step {raw.strip()!r}. Write the {profile.noun} and a duration, e.g. "
                               f"{_STEP_EXAMPLE.get(profile.key, '3V')} 10min.")
        prog.segments.append(Segment(profile.parse_value(m.group(1)), parse_duration(m.group(2)), ramp))
    return prog


def fmt_duration(s: float) -> str:
    """"250 ms", "10 s", "1 min 30 s", "3 h 30 min 10 s" (whole units, no fractional minutes)."""
    if not math.isfinite(s):
        return "∞"
    if s < 1:
        return f"{s * 1000:.0f} ms"
    if s < 60:
        return f"{s:g} s"
    h = int(s // 3600)
    rest = s - 3600 * h
    m = int(rest // 60)
    sec = round(rest - 60 * m, 3)
    parts = []
    if h:
        parts.append(f"{h} h")
    if m:
        parts.append(f"{m} min")
    if sec > 1e-9:
        parts.append(f"{sec:g} s")
    return " ".join(parts) if parts else "0 s"


def format_text(prog: Program, profile: Profile = PPK2_PROFILE) -> str:
    parts = []
    for s in prog.segments:
        parts.append(("ramp " if s.ramp else "") + f"{profile.fmt(s.value)} {fmt_duration(s.duration_s)}")
    if prog.settle_tol > 0 and profile.settle:
        parts.append(f"settle {profile.fmt(prog.settle_tol)}")
        if prog.settle_timeout_s != SETTLE_TIMEOUT_S:
            parts.append(f"settle timeout {fmt_duration(prog.settle_timeout_s)}")
    if prog.repeat == 0:
        parts.append("repeat forever")
    elif prog.repeat > 1:
        parts.append(f"repeat {prog.repeat}")
    if prog.end_action != "keep":
        parts.append({"off": "then off", "initial": "then return"}[prog.end_action])
    return ", ".join(parts)


# ------------------------------------------------------------------------------------------------ runner
class SweepRunner:
    """Applies a program on schedule in its own thread. ``set_value(v)`` may raise; the run then stops with ``error`` set.

    ``get_actual()`` (optional) returns the device's actual value (None / NaN when unknown): it is where a ramp in the first step
    starts and, with ``program.settle_tol`` > 0, what a constant step waits for (program time stands still meanwhile, up to
    ``program.settle_timeout_s``, then the run ends with an error). ``on_finish(action)`` is called once the run has ended, with the
    end action to perform ("" when stopped or failed): the runner never performs "initial" or "off" itself.
    ``time_scale`` > 1 plays the program faster than real time (tests / dry runs against the simulator)."""

    IDLE, RUNNING, PAUSED, FINISHED, ERROR = "idle", "running", "paused", "finished", "error"

    def __init__(self, set_value: Callable[[int], None], on_finish: Optional[Callable[[str], None]] = None, time_scale: float = 1.0,
                 get_actual: Optional[Callable[[], Optional[float]]] = None) -> None:
        self._set = set_value
        self._get_actual = get_actual
        self._on_finish = on_finish
        self.time_scale = float(time_scale)
        self.program = Program()
        self.profile = PPK2_PROFILE
        self.state = self.IDLE
        self.error = ""
        self.current: Optional[int] = None
        self.actual: Optional[float] = None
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
    def start(self, program: Program, start_segment: int = 0, profile: Optional[Profile] = None, lo: Optional[int] = None,
              hi: Optional[int] = None, device: Optional[str] = None) -> None:
        p = profile or self.profile
        if lo is not None or hi is not None or device is not None:
            p = replace(p, lo=p.lo if lo is None else lo, hi=p.hi if hi is None else hi, device=p.device if device is None else device)
        program.validate(profile=p)
        if self._thread is not None and self._thread.is_alive():
            raise ProgramError("A program is already running.")
        if program.settle_tol > 0 and (self._get_actual is None or not p.settle):
            raise ProgramError(f"Waiting for the {p.noun} needs the device's actual {p.noun}.")
        self.profile, self.program = p, program
        self.error = ""
        self.state = self.RUNNING
        self.segment, self.cycle, self.steps_applied = max(0, start_segment), 0, 0
        self.current, self.settling, self.settle_waited_s = None, False, 0.0
        self._stop, self._paused = False, False
        self._prog_t = sum(s.duration_s for s in program.segments[:max(0, start_segment)])
        self._tick_since = time.monotonic()
        self._wake.clear()
        self._thread = threading.Thread(target=self._run, args=(max(0, start_segment),), name="sweep", daemon=True)
        self._thread.start()

    def _update_tick(self) -> None:
        """Program time advances while the run is neither paused nor waiting for the device (call with the lock held)."""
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

    @property
    def current_mv(self) -> Optional[int]:
        return self.current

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
                "segment": self.segment, "cycle": self.cycle, "value": self.current, "mv": self.current, "actual": self.actual,
                "error": self.error, "settling": self.settling, "settle_waited_s": self.settle_waited_s,
                "settle_tol": self.program.settle_tol}

    # ---- thread
    def _wait_until(self, t_prog: float) -> bool:
        """Block until program time ``t_prog`` (pauses and settle waits extend the wait). False when stopped."""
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

    def read_actual(self) -> Optional[float]:
        if self._get_actual is None:
            return None
        v = self._get_actual()
        self.actual = float(v) if v is not None and math.isfinite(v) else None
        return self.actual

    def _settle(self, v: int) -> bool:
        """Wait until the actual value is within the tolerance of ``v``; program time stands still. False when stopped."""
        tol, limit, p = self.program.settle_tol, self.program.settle_timeout_s, self.profile
        with self._lock:
            self.settling, self.settle_waited_s = True, 0.0
            self._update_tick()
        try:
            last = time.monotonic()
            while not self._stop:
                if not self._paused:
                    a = self.read_actual()
                    if a is not None and abs(a - v) <= tol:
                        return True
                    if self.settle_waited_s > limit:
                        raise ProgramError(f"Step {self.segment + 1}: the {p.device} did not come within {p.fmt(tol)} of {p.fmt(v)} in "
                                           f"{fmt_duration(limit)}" + (f" (last {p.fmt(a, decimals=1)})." if a is not None else "."))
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

    def _run(self, start_segment: int) -> None:
        action = ""
        program, profile = self.program, self.profile
        try:
            start_v = self.read_actual() if start_segment == 0 and profile.settle else None
            offset = self._prog_t
            for t, v, seg, cyc in program.schedule(start_segment, start_v, profile):
                if not self._wait_until(t + offset):          # (schedule times are relative to the run start)
                    break
                self.segment, self.cycle = seg, cyc          # (visible to the callback: it may treat ramp steps differently)
                ramp = program.segments[seg].ramp
                if not (ramp and self.current is not None and v == self.current):
                    self._set(int(v))
                    self.steps_applied += 1
                self.current = int(v)
                if program.settle_tol > 0 and not ramp and not self._settle(int(v)):
                    break
            else:
                end = program.total_s
                if math.isfinite(end) and self._wait_until(end):
                    self.state = self.FINISHED
                    action = program.end_action
        except Exception as exc:                       # a failed command ends the run visibly - never silently
            self.error = str(exc) if isinstance(exc, ProgramError) else f"{type(exc).__name__}: {exc}"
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
