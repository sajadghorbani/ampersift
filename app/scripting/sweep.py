"""Sweeps: step, ramp and repeat one quantity of one device over time - a supply's voltage or current limit, an attenuator channel's
attenuation, a chamber's temperature, a PPK2 / Arc voltage - with the engine of the Sweep card (``devices/sweep.py``).

``targets()`` lists what can be swept (each has a key ``"<source id>|<param>"``), ``program(...)`` / ``parse(text, target)`` make a program,
``run(target, program)`` runs it on the engine's own thread and returns a ``SweepRun`` to wait for, pause or stop. Values are in the
unit of the quantity (V, A, dB, °C) and durations in seconds. A sweep a script started is stopped when the script ends, unless it was
started ``detach=True``.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence

from ..devices import sweep as engine
from ..devices.sweep import Program, ProgramError, Segment, SweepRunner
from ..devices.sweep_targets import SweepTarget, find_target, list_targets
from .devices import _wrap, device, device_call
from .runtime import DeviceError, Host, ScriptError, current_host, current_run, wait_until


@dataclass(frozen=True)
class Target:
    """What can be swept: ``key`` (``"<source id>|<param>"``), the ``source`` id and name, the ``param`` (``voltage``, ``current``,
    ``att:<n>``, ``att:all``, ``temperature``), a ``label``, the ``unit`` and the ``lo`` .. ``hi`` range the device takes. ``note`` says
    why it cannot be swept now ("" = it can)."""
    key: str
    source: str
    source_name: str
    param: str
    label: str
    unit: str
    lo: float
    hi: float
    note: str = ""

    @property
    def title(self) -> str:
        return f"{self.source_name} · {self.label}"


def _target(t: SweepTarget) -> Target:
    p = t.profile
    return Target(t.key, t.source_id, t.source_name, t.param, t.label, p.unit, p.lo / 1000.0, p.hi / 1000.0, t.note)


def targets() -> List[Target]:
    """Everything that can be swept among the configured sources, in the order of the source list."""
    return [_target(t) for t in list_targets(current_host().ctx.manager)]


def _engine_target(host: Host, tgt, param: Optional[str] = None) -> SweepTarget:
    if isinstance(tgt, Target):
        tgt = tgt.key
    if isinstance(tgt, str) and "|" in tgt and param is None:
        found = find_target(host.ctx.manager, tgt)
        if found is None:
            raise ScriptError(f"there is nothing to sweep as {tgt!r}; ampersift.sweep.targets() lists the keys")
        return found
    dev = device(tgt)
    key = dev.id if param is None else f"{dev.id}|{param}"
    found = find_target(host.ctx.manager, key)
    if found is None:
        what = "" if param is None else f" {param!r}"
        raise ScriptError(f"{dev.name} has no sweepable quantity{what}; its targets: "
                          f"{', '.join(t.param for t in list_targets(host.ctx.manager) if t.source_id == dev.id) or 'none'}")
    return found


def target(source, param: Optional[str] = None) -> Target:
    """One target: by key (``"psu-1a2b3c|voltage"``), or a device (handle, name or id) and a ``param`` - ``target("Bench PSU",
    "current")``, ``target(att, "att:2")``. Without ``param`` the device's first quantity."""
    return _target(_engine_target(current_host(), source, param))


def _segments(steps: Sequence, scale: float = 1000.0) -> List[Segment]:
    out = []
    for i, st in enumerate(steps, 1):
        if isinstance(st, Segment):
            out.append(st)
            continue
        if not isinstance(st, (tuple, list)) or len(st) not in (2, 3):
            raise ScriptError(f"step {i}: write (value, seconds) or (value, seconds, 'ramp'), not {st!r}")
        ramp = len(st) == 3 and str(st[2]).lower() == "ramp"
        if len(st) == 3 and not ramp:
            raise ScriptError(f"step {i}: the third item can only be 'ramp'")
        out.append(Segment(int(round(float(st[0]) * scale)), float(st[1]), ramp))
    return out


def program(steps: Sequence, repeat: int = 1, end: str = "keep", settle: Optional[float] = None,
            settle_timeout: Optional[float] = None) -> Program:
    """A program from steps - ``(value, seconds)`` or ``(value, seconds, "ramp")`` in the unit of the quantity - ``repeat`` cycles
    (0: until stopped) and an ``end`` action: ``"keep"`` the last value, ``"initial"`` go back to the first, ``"off"`` switch the device
    off. ``settle`` (a device that reads back, i.e. a chamber): wait until it is within that tolerance before a step's time starts."""
    prog = Program(_segments(steps), int(repeat), end)
    if settle is not None:
        prog.settle_tol = int(round(abs(float(settle)) * 1000))
    if settle_timeout is not None:
        prog.settle_timeout_s = float(settle_timeout)
    return prog


def parse(text: str, target) -> Program:
    """A program from the Sweep card's text - ``"2V 200min, 3V 10min, ramp 1V 30s, repeat 3, then off"`` - read for a target's quantity."""
    host = current_host()
    try:
        return engine.parse_text(text, _engine_target(host, target).profile)
    except ProgramError as exc:
        raise ScriptError(str(exc)) from None


class SweepRun:
    """A program running on a device. ``state`` (idle / running / paused / finished / error), ``error``, ``progress()``; ``pause()``,
    ``resume()``, ``stop()``; ``wait()`` returns when it has ended."""

    def __init__(self, host: Host, tgt: SweepTarget, prog: Program, runner: SweepRunner, ended: threading.Event,
                 applied: Optional[Dict[str, Any]] = None) -> None:
        self._host, self._target, self.program, self._runner, self._ended = host, tgt, prog, runner, ended
        self._applied = applied if applied is not None else {}

    def __repr__(self) -> str:
        return f"<SweepRun {self._target.title} {self.state}>"

    @property
    def target(self) -> Target:
        return _target(self._target)

    @property
    def state(self) -> str:
        return self._runner.state

    @property
    def error(self) -> str:
        return self._runner.error

    @property
    def done(self) -> bool:
        return self._ended.is_set()

    @property
    def value(self) -> Optional[float]:
        """The value last applied - the end action's included - in the unit of the quantity."""
        v = self._applied.get("v", self._runner.current)
        return None if v is None else v / 1000.0

    def progress(self) -> Dict[str, Any]:
        """``state``, ``elapsed_s``, ``total_s`` (inf when it repeats for ever), ``remaining_s``, ``segment``, ``cycle``, ``value`` and
        ``actual`` (in the unit), ``settling``, ``error``."""
        p = dict(self._runner.progress())
        for k in ("value", "actual"):
            p[k] = None if p.get(k) is None else p[k] / 1000.0
        p.pop("mv", None)
        return p

    def pause(self) -> None:
        self._runner.pause()

    def resume(self) -> None:
        self._runner.resume()

    def stop(self) -> None:
        """Stop the run (the device keeps the value it has; no end action is performed)."""
        self._runner.stop(join=True)

    def wait(self, timeout: Optional[float] = None, raise_on_error: bool = True) -> "SweepRun":
        """Wait until the run has ended, its end action included. A program that fails raises ``DeviceError`` with the reason
        (``raise_on_error`` False: look at ``state`` and ``error``). Raises ``TimeoutError`` after ``timeout`` seconds."""
        try:
            if not wait_until(self._ended.is_set, timeout, interval=0.02):
                raise TimeoutError(f"the sweep did not end within {timeout:g} s")
        except BaseException:
            if current_run() is not None and current_run().stop_requested:
                self._runner.stop(join=False)
            raise
        if raise_on_error and self._runner.state == engine.SweepRunner.ERROR:
            raise DeviceError(f"The sweep of {self._target.title} failed: {self._runner.error}")
        return self


def run(tgt, prog, wait: bool = True, time_scale: float = 1.0, mark: bool = True, detach: bool = False,
        timeout: Optional[float] = None) -> SweepRun:
    """Run ``prog`` (a ``Program``, a text, or a list of steps) on ``tgt`` (see ``target``). With ``wait`` the call returns when the
    program has ended (``timeout``: seconds to wait at most) and raises ``DeviceError`` if it failed; otherwise it returns at once with
    the ``SweepRun``. ``time_scale`` > 1 plays it faster than real time; ``mark`` puts every step on the charts as an event. It refuses,
    with the reason, when the device is not connected, cannot take a step's value or the end action is not possible for it."""
    host = current_host()
    mgr = host.ctx.manager
    t = _engine_target(host, tgt)
    profile = t.profile
    if isinstance(prog, str):
        try:
            prog = engine.parse_text(prog, profile)
        except ProgramError as exc:
            raise ScriptError(str(exc)) from None
    elif not isinstance(prog, Program):
        prog = program(prog)
    prog = Program.from_dict(prog.to_dict())
    problems = prog.problems(profile=profile)
    if prog.end_action == "off" and not profile.off_label:
        problems.append(f"{profile.device} cannot be switched off: the end action 'off' is not possible.")
    if problems:
        raise ScriptError(" ".join(problems))
    if t.note:
        raise DeviceError(f"{t.source_name} cannot be swept now: {t.note}.")
    _wrap(host, mgr.specs[t.source_id])._need_connection()                       # (connects it, or says how to, as every device call does)
    last = {"v": None}
    applied: Dict[str, Any] = {}
    step = 2 * profile.drag_snap
    holder: Dict[str, SweepRunner] = {}
    ended = threading.Event()

    def apply(v: int) -> None:
        r = holder["runner"]
        seg = prog.segments[min(r.segment, len(prog.segments) - 1)]
        do_mark = mark and (not seg.ramp or last["v"] is None or abs(v - last["v"]) >= step)
        device_call(t.apply, mgr, v, mark=bool(do_mark))
        applied["v"] = v
        if do_mark:
            last["v"] = v

    def finished(action: str) -> None:
        try:
            device_call(t.finish, mgr, prog, action, mark=mark)
            if action == "initial":
                applied["v"] = prog.first_value
        finally:
            ended.set()

    runner = SweepRunner(apply, on_finish=finished, time_scale=float(time_scale),
                         get_actual=(lambda: t.actual(mgr)) if profile.settle else None)
    holder["runner"] = runner
    try:
        runner.start(prog, profile=profile)
    except ProgramError as exc:
        raise ScriptError(str(exc)) from None
    handle = SweepRun(host, t, prog, runner, ended, applied)
    me = current_run()
    if me is not None and not detach:
        me.add_cleanup(lambda: runner.stop(join=True) if runner.active else None)
    if wait:
        handle.wait(timeout)
    return handle
