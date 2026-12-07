"""Capture rules: "when this happens, capture the oscilloscope".

A rule watches one thing and, when it happens, makes a scope capture a frame (or several), save them as CSV and put a marker on the timeline:

* ``when="channel"``: a channel - the current of a PPK2, a multimeter reading, a UART field, a number a script publishes - leaves the window
  ``below`` .. ``above`` (either bound may be left out) and stays out for ``hold_s`` seconds. A PPK2's current is watched through its
  min / max envelope, so a spike shorter than the poll interval is still seen.
* ``when="decode"``: a frame of the oscilloscope carries a decoded message - an asynchronous serial (UART) text on ``channel`` at ``baud``, or an I2C
  transaction on ``channel`` (SCL) and ``channel2`` (SDA) - that matches ``event`` (empty: any message). The frame that held it is the first one captured.
* ``when="event"``: an event arrives on the timeline - a UART line that matched a pattern rule (``kinds=["pattern"]``), a marker, a device
  event - whose label contains ``event`` (matches it as a regular expression with ``regex``).

A rule fires once per excursion (it has to end, and re-enter, to fire again) and then holds off for ``holdoff_s``; ``max_fires`` stops it for
good after that many captures. This module is the pure part - the rule, its validation, the state machines that decide *when* it fires; the
polling lives in ``ui/capture.py`` and the capture itself in ``scripting/captures.py``.
"""
from __future__ import annotations

import re
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

import numpy as np

from ..core.events import KIND_ANNOTATION, KIND_EDGE, KIND_EXTERNAL, KIND_MARKER, KIND_PATTERN, Event

WHEN = ("channel", "event", "decode")
PROTOCOLS = ("uart", "i2c")
ARM = ("next", "single", "force")
KIND_NAMES = {"marker": KIND_MARKER, "annotation": KIND_ANNOTATION, "pattern": KIND_PATTERN, "edge": KIND_EDGE, "external": KIND_EXTERNAL}
MAX_FRAMES = 50
DATA_KEY = "capture_rule"                    # what the markers a rule makes carry, so that a rule never fires on a capture marker


@dataclass
class CaptureRule:
    name: str
    when: str = "channel"                    # "channel" | "event"
    channel: str = ""                        # a channel label ("PPK A · I") or key; the unit of the channel is the unit of above / below
    above: Optional[float] = None
    below: Optional[float] = None
    hold_s: float = 0.0                      # how long the channel has to stay out of its window before the rule fires
    event: str = ""                          # text of the label of the event ("" = any label)
    regex: bool = False
    kinds: List[str] = field(default_factory=lambda: ["pattern"])
    protocol: str = "uart"                   # decode rules: "uart" | "i2c"
    channel2: str = ""                       # decode rules, I2C: the SDA channel of the scope (``channel`` is SCL); UART and I2C channels are scope channels (CH1 ...)
    baud: float = 0.0                        # decode rules, UART
    bits: int = 8
    parity: str = "N"                        # "N" | "E" | "O" | "M" | "S"
    stop: float = 1.0
    idle_high: bool = True
    msb_first: bool = False
    scope: str = ""                          # the oscilloscope: its name or id ("" = the first one)
    arm: str = "next"                        # "next" (the next frame), "single" (arm a single trigger and wait for it), "force" (force a trigger)
    frames: int = 1
    folder: str = ""                         # where the CSV files go ("" = the "captures" folder of the recordings folder)
    marker: bool = True
    holdoff_s: float = 5.0
    max_fires: int = 0                       # 0 = no limit
    enabled: bool = True
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:6])

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @staticmethod
    def from_dict(d: Dict[str, Any]) -> "CaptureRule":
        names = set(CaptureRule.__dataclass_fields__)
        rule = CaptureRule(**{k: v for k, v in d.items() if k in names})
        rule.kinds = list(rule.kinds or [])
        return rule

    def problems(self) -> List[str]:
        """Why this rule cannot work (empty when it can)."""
        out: List[str] = []
        if not str(self.name).strip():
            out.append("the rule needs a name")
        if self.when not in WHEN:
            out.append(f"'when' is {self.when!r}; it must be one of {', '.join(WHEN)}")
        elif self.when == "channel":
            if not str(self.channel).strip():
                out.append("a channel rule needs a channel")
            if self.above is None and self.below is None:
                out.append("a channel rule needs 'above' or 'below' (or both)")
            elif self.above is not None and self.below is not None and self.below >= self.above:
                out.append(f"'below' ({self.below:g}) must be less than 'above' ({self.above:g}): the rule fires outside the window below .. above")
        elif self.when == "decode":
            if self.protocol not in PROTOCOLS:
                out.append(f"'protocol' is {self.protocol!r}; it must be one of {', '.join(PROTOCOLS)}")
            if not str(self.channel).strip():
                out.append("a decode rule needs the scope channel the signal is on")
            if self.protocol == "uart":
                if not float(self.baud) > 0:
                    out.append("a UART decode rule needs a baud rate above 0")
                if not 5 <= int(self.bits) <= 9:
                    out.append("a UART has 5 to 9 data bits")
                if self.parity not in ("N", "E", "O", "M", "S"):
                    out.append(f"'parity' is {self.parity!r}; it must be one of N, E, O, M, S")
                if float(self.stop) not in (1.0, 1.5, 2.0):
                    out.append("a UART has 1, 1.5 or 2 stop bits")
            elif self.protocol == "i2c":
                if not str(self.channel2).strip():
                    out.append("an I2C decode rule needs the SDA channel (channel2); channel is SCL")
                elif self.channel2 == self.channel:
                    out.append("SCL and SDA must be different channels")
            if self.regex:
                try:
                    re.compile(self.event)
                except re.error as exc:
                    out.append(f"the message pattern {self.event!r} is not a valid regular expression ({exc})")
        else:
            bad = [k for k in self.kinds if k not in KIND_NAMES]
            if bad:
                out.append(f"unknown event kind(s) {', '.join(map(repr, bad))}; the kinds are {', '.join(KIND_NAMES)}")
            if not self.kinds:
                out.append("an event rule needs at least one kind of event")
            if self.regex:
                try:
                    re.compile(self.event)
                except re.error as exc:
                    out.append(f"the event pattern {self.event!r} is not a valid regular expression ({exc})")
        if self.arm not in ARM:
            out.append(f"'arm' is {self.arm!r}; it must be one of {', '.join(ARM)}")
        if not 1 <= int(self.frames) <= MAX_FRAMES:
            out.append(f"'frames' must be between 1 and {MAX_FRAMES}")
        if self.hold_s < 0 or self.holdoff_s < 0:
            out.append("'hold' and 'holdoff' cannot be negative")
        if self.max_fires < 0:
            out.append("'max_fires' cannot be negative")
        return out

    def describe(self, channel_label: str = "") -> str:
        """One line: what the rule watches for (``channel_label`` is how to name the channel; the rule holds its key)."""
        if self.when == "channel":
            bounds = " or ".join(x for x in ((f"> {self.above:g}" if self.above is not None else ""),
                                              (f"< {self.below:g}" if self.below is not None else "")) if x)
            hold = f" for {self.hold_s:g} s" if self.hold_s else ""
            return f"{channel_label or self.channel} {bounds}{hold}"
        if self.when == "decode":
            link = f"UART {self.baud:g} baud on {self.channel}" if self.protocol == "uart" else f"I2C on {self.channel} / {self.channel2}"
            return f"{link}" + (f" matching /{self.event}/" if self.regex and self.event else f" containing {self.event!r}" if self.event else "")
        what = f"{'/'.join(self.kinds)} event" + (f" matching /{self.event}/" if self.regex and self.event else f" containing {self.event!r}" if self.event else "")
        return what


@dataclass
class RuleState:
    """What a rule remembers between polls."""
    fires: int = 0
    last_fire_ns: Optional[int] = None
    since_ns: Optional[int] = None           # when the channel left its window (the streak in progress)
    armed: bool = False                      # the streak in progress may fire (it did not begin during a holdoff, the rule is not spent)
    latched: bool = False                    # the streak in progress has fired: it has to end first
    seen_ns: int = 0                         # the newest reading looked at


def ready(rule: CaptureRule, state: RuleState, t_ns: int) -> bool:
    """Whether a rule may fire at ``t_ns``: not spent, and not within its holdoff after the last capture."""
    if rule.max_fires and state.fires >= rule.max_fires:
        return False
    return state.last_fire_ns is None or t_ns - state.last_fire_ns >= int(rule.holdoff_s * 1e9)


def violations(rule: CaptureRule, lo: np.ndarray, hi: np.ndarray) -> np.ndarray:
    """Which readings are out of the window (NaN - an overload - is never a violation: it carries no value)."""
    out = np.zeros(len(hi), dtype=bool)
    with np.errstate(invalid="ignore"):
        if rule.above is not None:
            out |= np.asarray(hi) > rule.above
        if rule.below is not None:
            out |= np.asarray(lo) < rule.below
    return out


def feed_channel(rule: CaptureRule, state: RuleState, t_ns: np.ndarray, lo: np.ndarray, hi: np.ndarray) -> List[int]:
    """Look at readings (``t_ns`` ascending, ``lo`` / ``hi`` the smallest and largest value of each column - the value itself for a channel that
    has no envelope) and return the times (ns) at which the rule fires: the first reading of each excursion that lasted ``hold_s``."""
    t_ns = np.asarray(t_ns)
    if not len(t_ns):
        return []
    new = t_ns > state.seen_ns
    if not new.all():
        t_ns, lo, hi = t_ns[new], np.asarray(lo)[new], np.asarray(hi)[new]
        if not len(t_ns):
            return []
    state.seen_ns = int(t_ns[-1])
    viol = violations(rule, lo, hi)
    if not viol.any() and state.since_ns is None:
        return []                                                       # (the usual case: nothing out of the window, nothing in progress)
    hold_ns = int(rule.hold_s * 1e9)
    fires: List[int] = []
    for k in range(len(t_ns)):
        tk = int(t_ns[k])
        if viol[k]:
            if state.since_ns is None:
                state.since_ns = tk
                state.armed = ready(rule, state, tk)
                state.latched = False
            if state.armed and not state.latched and tk - state.since_ns >= hold_ns:
                fires.append(state.since_ns)
                state.latched = True
                state.fires += 1
                state.last_fire_ns = tk
        else:
            state.since_ns, state.armed, state.latched = None, False, False
    return fires


def matches_event(rule: CaptureRule, ev: Event) -> bool:
    """Whether an event is the one an event rule waits for (a capture marker never is: a rule must not fire on its own marker)."""
    if rule.when != "event" or not rule.enabled or DATA_KEY in (ev.data or {}):
        return False
    if ev.kind not in {KIND_NAMES[k] for k in rule.kinds if k in KIND_NAMES}:
        return False
    if not rule.event:
        return True
    if rule.regex:
        try:
            return re.search(rule.event, ev.label or "") is not None
        except re.error:
            return False
    return rule.event.lower() in (ev.label or "").lower()


def feed_event(rule: CaptureRule, state: RuleState, ev: Event) -> bool:
    """An event reaches an event rule: True when the rule fires (the holdoff and ``max_fires`` are applied, and counted)."""
    if not matches_event(rule, ev) or not ready(rule, state, ev.t_ns):
        return False
    state.fires += 1
    state.last_fire_ns = ev.t_ns
    return True


def describe_i2c(packets) -> str:
    """The items of an I2C transaction as text: ``START ADDR 0x50 W ACK DATA 0x12 ACK STOP`` (what a decode rule's pattern is matched against)."""
    parts = []
    for p in packets:
        if p.kind in ("start", "restart", "stop"):
            parts.append(p.kind.upper())
        elif p.kind == "address":
            parts.append(f"ADDR 0x{p.value:02X} {'R' if p.read else 'W'} {'ACK' if p.ack else 'NACK'}")
        else:
            parts.append(f"DATA 0x{p.value:02X} {'ACK' if p.ack else 'NACK'}")
    return " ".join(parts)


def decode_text(rule: CaptureRule, frame) -> Optional[str]:
    """What a decode rule reads in a frame of the scope: the characters of a UART (a byte with a parity or framing error shows as ``?``) or the items of an
    I2C transaction (``describe_i2c``); empty when nothing was decoded, None when the frame cannot be decoded (no such channel, a baud rate the sample rate is
    too low for)."""
    from . import scope_measure as sm
    ch = frame.channels.get(rule.channel)
    if ch is None:
        return None
    try:
        if rule.protocol == "uart":
            packets = sm.decode_uart(ch, frame.sample_rate, float(rule.baud), int(rule.bits), rule.parity, float(rule.stop), bool(rule.idle_high), None, bool(rule.msb_first))
            return "".join(chr(p.value) if 0 <= p.value < 256 and not (p.parity_error or p.frame_error) else "?" for p in packets)
        sda = frame.channels.get(rule.channel2)
        if sda is None:
            return None
        return describe_i2c(sm.decode_i2c(ch, sda, frame.sample_rate))
    except ValueError:
        return None


def matches_decoded(rule: CaptureRule, text: Optional[str]) -> bool:
    """Whether a decoded message is the one a decode rule waits for: not empty, and - when the rule has a pattern - containing it (case-insensitively; a
    regular expression with ``regex``)."""
    if rule.when != "decode" or not rule.enabled or not text:
        return False
    if not rule.event:
        return True
    if rule.regex:
        try:
            return re.search(rule.event, text) is not None
        except re.error:
            return False
    return rule.event.lower() in text.lower()


def feed_decoded(rule: CaptureRule, state: RuleState, t_ns: int, text: Optional[str]) -> bool:
    """A frame's decoded message reaches a decode rule: True when the rule fires (holdoff and ``max_fires`` applied and counted)."""
    if not matches_decoded(rule, text) or not ready(rule, state, t_ns):
        return False
    state.fires += 1
    state.last_fire_ns = t_ns
    return True
