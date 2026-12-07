"""Capture rules: "when this happens, capture the oscilloscope" (the rules of Tools > Capture on event).

A rule watches a channel - a PPK2's current, a multimeter reading, a UART field, a number a script publishes - for leaving the window
``below`` .. ``above``, or the timeline for an event (a UART line that matched a ``rules`` pattern, a marker ...), or the scope's own frames for a decoded
message (a UART text or an I2C transaction the scope's decoder reads, which is the first frame captured). When it happens the
application captures ``frames`` frames of an oscilloscope, writes each as a CSV file and puts a marker on the timeline at the moment it
saw the event (the marker carries the file names). A rule fires once per excursion and then holds off for ``holdoff`` seconds. The rules
are saved with the settings and work without a script running; ``fire`` performs one by hand, ``history`` says what happened.
The capture starts when the application *sees* the event (within about 50 ms): for the signal before it use the scope's own trigger
(``arm="single"``) or a recording.
"""
from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..analysis import capture_rules as _cr
from ..analysis.capture_rules import CaptureRule
from ..core.events import KIND_MARKER, Event
from . import channels as _channels
from . import devices, export
from .runtime import DeviceError, ScriptError, ScriptStopped, current_host, current_run, note, wait_until

FRAME_TIMEOUT_S = 10.0
HISTORY = 200                                                          # (the runner keeps this many)
MARKER_COLOR = "#ff6b6b"


def _runner():
    return current_host().ctx.captures


def _key(rule) -> Optional[str]:
    return rule.get("id") if isinstance(rule, dict) else getattr(rule, "id", rule)


def _row(runner, rule: CaptureRule) -> Dict[str, Any]:
    return {**rule.to_dict(), "fires": runner.fires(rule.id)}


def _apply(runner, rules: List[CaptureRule]) -> None:
    runner.set_rules(rules)
    runner.ctx.save_settings()


def all() -> List[Dict[str, Any]]:                                    # noqa: A001 - ampersift.captures.all
    """The capture rules, as dicts: the fields of ``add`` (``name``, ``when``, ``channel``, ``above``, ``below``, ``hold_s``, ``event``,
    ``regex``, ``kinds``, ``scope``, ``arm``, ``frames``, ``folder``, ``marker``, ``holdoff_s``, ``max_fires``, ``enabled``), their ``id`` and
    how often each has ``fires``."""
    runner = _runner()
    return [_row(runner, r) for r in runner.rules]


def add(name: str, when: str = "channel", channel=None, above: Optional[float] = None, below: Optional[float] = None, hold: float = 0.0,
        event: str = "", regex: bool = False, kinds=("pattern",), scope=None, arm: str = "next", frames: int = 1, folder=None,
        marker: bool = True, holdoff: float = 5.0, max_fires: int = 0, enabled: bool = True, protocol: str = "uart", channel2=None, baud: float = 0.0,
        bits: int = 8, parity: str = "N", stop: float = 1.0, idle_high: bool = True, msb_first: bool = False) -> Dict[str, Any]:
    """Add a capture rule and return it as a dict. A rule of the same ``name`` is replaced (so a script can run again and again).

    * ``when="channel"``: ``channel`` (a ``Channel``, its label ``"PPK A · I"`` or key) leaves the window ``below`` .. ``above`` - in the unit of
      the channel, amperes for a current; give one bound or both - and stays out for ``hold`` seconds.
    * ``when="event"``: an event of ``kinds`` (names of ``events``: ``"pattern"`` is a UART line a ``rules`` pattern matched, ``"marker"``,
      ``"annotation"``, ``"edge"``, ``"external"``) whose label contains ``event`` (a regular expression with ``regex``; empty: any).
    * ``when="decode"``: a frame of the oscilloscope carries a decoded message that contains ``event`` (a regular expression with ``regex``; empty: any
      message). ``protocol="uart"``: the text of the characters on the scope channel ``channel`` (``"CH1"``) at ``baud`` (``bits``, ``parity`` N / E / O / M / S,
      ``stop`` bits, ``idle_high`` False for RS-232 levels, ``msb_first``); a byte with a parity or framing error reads ``?``. ``protocol="i2c"``: ``channel`` is
      SCL and ``channel2`` SDA, and the message reads ``START ADDR 0x50 W ACK DATA 0x12 ACK STOP`` (``NACK`` when not acknowledged). The frame that held the
      message is the first of the ``frames`` captured, so ``frames=1`` needs no waiting; the scope needs a sample rate of at least 4 samples per bit.
    * the capture: ``frames`` frames of ``scope`` (an oscilloscope, its name or id; default the first) - ``arm="next"`` takes the next frames the
      scope delivers (it is started when stopped, and stopped again), ``"single"`` arms a single trigger and waits for the scope's own trigger,
      ``"force"`` forces a trigger; written as CSV to ``folder`` (default ``captures`` in the recordings folder). ``marker`` puts a marker on
      the timeline.
    * ``holdoff`` seconds after a capture the rule ignores excursions; ``max_fires`` (0: no limit) stops it for good.

    A rule never connects a scope by itself: a capture of a scope that is not connected is recorded in ``history`` as an error."""
    host = current_host()
    chan = "" if channel is None else (channel.key if hasattr(channel, "key") else str(channel))       # (a Channel, a Signal, a label or a key)
    if when == "channel" and chan:
        chan = _channels.channel(chan).key                             # (a channel that does not exist is refused, listing those that do)
    scope_id = ""
    if scope is not None:
        dev = devices.device(scope)
        if not isinstance(dev, devices.Scope):
            raise ScriptError(f"{dev.name} is not an oscilloscope.")
        scope_id = dev.id
    where = "" if folder is None else str(folder)
    rule = CaptureRule(name=str(name), when=when, channel=chan, above=None if above is None else float(above), below=None if below is None else float(below),
                       hold_s=float(hold), event=str(event), regex=bool(regex), kinds=[str(k) for k in ([kinds] if isinstance(kinds, str) else kinds)],
                       protocol=str(protocol), channel2="" if channel2 is None else str(channel2), baud=float(baud), bits=int(bits), parity=str(parity).upper(),
                       stop=float(stop), idle_high=bool(idle_high), msb_first=bool(msb_first), scope=scope_id, arm=str(arm), frames=int(frames), folder=where,
                       marker=bool(marker), holdoff_s=float(holdoff), max_fires=int(max_fires), enabled=bool(enabled))
    problems = rule.problems()
    if problems:
        raise ScriptError(f"the capture rule {rule.name!r} cannot work: " + "; ".join(problems))
    runner = host.ctx.captures
    rules = runner.rules
    same = next((r for r in rules if r.name == rule.name), None)
    if same is not None:
        rule.id = same.id
        rules = [rule if r.id == same.id else r for r in rules]
    else:
        rules.append(rule)
    host.call_gui(_apply, runner, rules)
    return _row(runner, rule)


def remove(rule) -> bool:
    """Delete a rule (its name, its id or the dict ``add`` returned); False when there is none."""
    host = current_host()
    runner = host.ctx.captures
    found = runner.find(rule)
    if found is None:
        return False
    host.call_gui(_apply, runner, [r for r in runner.rules if r.id != found.id])
    return True


def clear() -> None:
    """Delete every capture rule."""
    host = current_host()
    host.call_gui(_apply, host.ctx.captures, [])


def set_enabled(rule, enabled: bool) -> bool:
    """Switch a rule on or off; False when there is none. Switching it on starts it afresh: it looks at what happens from then on."""
    host = current_host()
    runner = host.ctx.captures
    found = runner.find(rule)
    if found is None:
        return False
    host.call_gui(_apply, runner, [CaptureRule.from_dict({**r.to_dict(), "enabled": bool(enabled)}) if r.id == found.id else r for r in runner.rules])
    return True


def reset(rule=None) -> None:
    """Forget the counters and the holdoff of a rule (all rules when None): a rule that reached ``max_fires`` can fire again."""
    host = current_host()
    runner = host.ctx.captures
    found = None if rule is None else runner.find(rule)
    if rule is not None and found is None:
        raise ScriptError(f"there is no capture rule {_key(rule)!r}")
    host.call_gui(runner.reset, None if found is None else found.id)


def history(limit: int = 50) -> List[Dict[str, Any]]:
    """The last ``limit`` captures, oldest first, as dicts: ``n``, ``rule`` (id), ``name``, ``cause`` (what made it fire), ``t`` (s on the
    timeline, ``now()``), ``wall`` (epoch seconds), ``state`` (``capturing``, ``done``, ``error``, ``skipped``), ``scope``, ``frames``,
    ``files`` (the CSV files), ``marker`` (the id of its event) and ``error``."""
    return _runner().history(limit)


def wait(rule=None, timeout: Optional[float] = 30.0) -> Dict[str, Any]:
    """Wait for the next capture to finish - of ``rule`` (its name, id or dict; any rule when None) - and return its history entry (``state``
    ``done`` or ``error``). A capture that is already running counts; one that finished before the call does not. Raises ``TimeoutError``."""
    runner = _runner()
    found = None if rule is None else runner.find(rule)
    if rule is not None and found is None:
        raise ScriptError(f"there is no capture rule {_key(rule)!r}")
    over = ("done", "error")
    before = {h["n"] for h in runner.history(HISTORY) if h["state"] in over}

    def finished():
        for h in runner.history(HISTORY):
            if h["n"] not in before and h["state"] in over and (found is None or h["rule"] == found.id):
                return h
        return None
    return wait_until(finished, timeout, raise_on_timeout=True, what=f"a capture of {found.name!r}" if found else "a capture")


# ------------------------------------------------------------------------------------------------ the capture itself
def _scope(ref: str) -> devices.Scope:
    if ref:
        dev = devices.device(ref)
        if not isinstance(dev, devices.Scope):
            raise DeviceError(f"{dev.name} is not an oscilloscope.")
        return dev
    found = devices.devices("scope")
    if not found:
        raise DeviceError("There is no oscilloscope to capture with.", "Add one (Add source > Oscilloscope, or ampersift.add_device('scope', ...)).")
    return found[0]


def _grab(dev: devices.Scope, rule: CaptureRule, first=None):
    """The frames of one capture, and the scope left as it was found (stopped again when it was stopped, running again after a single). ``first`` is the frame
    that held the message a decode rule read: it counts as the first of the frames, and with one frame the scope is not touched."""
    frames = [] if first is None else [first]
    need = rule.frames - len(frames)
    if need <= 0:
        return frames
    before = dev.status().get("run", "stop")
    try:
        if rule.arm == "single":
            for _ in range(need):
                dev.single()
                frames.append(dev.wait_frame(FRAME_TIMEOUT_S, triggered=True))
        else:
            if before != "run":
                dev.run()
            if rule.arm == "force":
                for _ in range(need):
                    dev.force()
                    frames.append(dev.wait_frame(FRAME_TIMEOUT_S))
            else:
                frames.extend(dev.capture(need, FRAME_TIMEOUT_S))
    finally:
        try:
            if before == "stop" and dev.status().get("run") != "stop":
                dev.stop()
            elif before == "run" and rule.arm == "single":
                dev.run()
        except Exception:                                                # noqa: BLE001  (leaving the scope tidy must not hide why the capture failed)
            pass
    return frames


def _folder(host, rule: CaptureRule) -> Path:
    from .paths import resolve_path
    return resolve_path(rule.folder) if rule.folder else Path(host.ctx.settings.recordings_dir()) / "captures"


def fire(rule, t: Optional[float] = None, cause: str = "") -> Dict[str, Any]:
    """Perform a rule's capture now, in this script, and return its history entry (``state`` ``done``): as if the rule had seen its event at ``t``
    (seconds on the timeline, default now). ``cause`` is the text the history shows. A scope that is not connected is connected only if this
    script allows it (``ampersift.auto_connect``). The rule's holdoff and counters are not touched. Raises what went wrong (also recorded in
    ``history`` as an ``error``)."""
    host = current_host()
    runner = host.ctx.captures
    found = runner.find(rule)
    if found is None:
        raise ScriptError(f"there is no capture rule {_key(rule)!r}; the rules are {', '.join(r.name for r in runner.rules) or 'none'}")
    t_s = host.ctx.live.clock.now() / 1e9 if t is None else float(t)
    entry = runner.begin(found, t_s, cause or "fired by hand")
    try:
        dev = _scope(found.scope)
        runner.update(entry, scope=dev.name)
        frames = _grab(dev, found, getattr(current_run(), "matched_frame", None))
        folder = _folder(host, found)
        stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"
        base = re.sub(r"[^\w.-]+", "_", found.name).strip("_") or "capture"
        files = []
        for i, f in enumerate(frames, 1):
            path = folder / (f"{base}_{stamp}" + (f"_{i}" if len(frames) > 1 else "") + ".csv")
            export.frame(f, path)
            files.append(str(path))
        marker_id = None
        if found.marker:
            ev = host.ctx.live.events.add(Event(t_ns=int(t_s * 1e9), kind=KIND_MARKER, label=found.name, source_id=dev.id, color=MARKER_COLOR,
                                                data={_cr.DATA_KEY: found.id, "files": files, "cause": entry["cause"]}))
            marker_id = ev.id
        runner.update(entry, state="done", frames=len(frames), files=files, marker=marker_id)
        note(f"capture rule {found.name!r}: {len(frames)} frame(s) of {dev.name}")
    except ScriptStopped:
        runner.update(entry, state="error", error="stopped")
        raise
    except Exception as exc:                                             # noqa: BLE001  (every failure is told in the history, then raised)
        runner.update(entry, state="error", error=str(exc) or type(exc).__name__)
        raise
    return dict(entry)
