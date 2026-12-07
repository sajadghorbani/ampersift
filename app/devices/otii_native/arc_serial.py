"""
otii_arc.py — a Python module for the Qoitech Otii Arc serial protocol.

This module implements the text protocol the Otii Arc speaks on its USB CDC
serial port (VID 0x0FCE / PID 0xD1E6, 115200 8N1, LF-terminated lines).

It was built following:

  * protocol traffic recorded from Arc hardware (hardware 1.3 /
    firmware 1.1.6) while the reference desktop application was driving it,
  * the established average-current measurement workflow, and
  * the reference client's complete Arc command surface, which also
    documents commands that appear in no recorded session (`uart`,
    `writetx`, `writetxhex`, `calsense`, `intres`, `setname`, `uartbaud`,
    `4wire`, `download`, `reset`, ...).

Argument and reply behaviour is documented per method; see
ARC_PROTOCOL.md next to this file for the full protocol write-up.
Behaviour not yet confirmed against hardware is flagged as inferred in
the per-method notes.

Quick start — measure the average current of a DUT:

    from otii_arc import Arc, find_arc_ports

    arc = Arc(find_arc_ports()[0])
    with arc:
        arc.init()
        arc.set_range("low")
        arc.set_channel("mc")          # main current
        amps = arc.measure_average_current(main_voltage=3.3, duration=2.0)
        print(f"DUT current: {amps * 1e6:.1f} uA")

    # (measure_average_current runs with the output on; mainvolt/expvolt may
    # also be set explicitly with arc.set_main_voltage(...) etc.)

Offline self test (no hardware, no pyserial needed):

    python -m otii_arc --self-test

Third-party dependency: pyserial >= 3.5 (only required for real ports):

    python -m pip install pyserial
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
import threading
import time
import warnings
from collections import deque
from dataclasses import dataclass
from typing import (
    Any,
    Callable,
    Deque,
    Dict,
    Generator,
    List,
    Optional,
    Sequence,
    Tuple,
    Union,
)

__version__ = "0.1.0"

_LOG = logging.getLogger("otii_arc")

# ---------------------------------------------------------------------------
# Protocol constants
# ---------------------------------------------------------------------------

#: Serial line settings of the Arc serial protocol: 115200 baud, 8 data
#: bits, no parity, 1 stop bit, no flow control, every line LF-terminated
#: (the device sends no CRLF).
BAUD_RATE = 115200

#: USB identity of the Arc.
USB_VID = 0x0FCE
USB_PID = 0xD1E6

#: Default LED blink pattern: `led <on_ms>:<off_ms>`.
DEFAULT_LED_PATTERN = "500:500"

#: Hardware revisions the Otii application knows.  Firmware 1.1.6 was
#: verified against hardware 1.3.
SUPPORTED_HARDWARE = ("1.0", "1.1", "1.2", "1.3", "3.0")

#: The 19 channel names the application asks about with ``getchgain``.
#: On firmware 1.1.6, ``ae`` and ``me`` answered ``badarg``, so
#: they are in this table only because the application probes them.
CHANNEL_NAMES: Tuple[str, ...] = (
    "ac", "ad", "ae", "at", "av", "i1", "i2", "in",
    "mc", "md", "me", "mr", "mv", "rx", "sn", "sp", "tp", "vb", "vj",
)

#: Channel groups in the fixed relative order they appear in `d:` data lines,
#: independent of the order the channels were selected (verified with eight
#: channels selected).  Parsing here reads groups in the order
#: they arrive; the complete canonical order for all possible channel sets is
#: not established.  Group semantics as far as observed:
#:   mc  main current: 4 samples/line + a coarse other-range tick + a flag
#:   mv  main voltage, one reading/line, mV (0 while the output is off)
#:   ac / av / sn / sp  raw 1 integer/line each, units not established
#:   i1 / i2  digital inputs, 0 or 1
STREAM_GROUP_ORDER: Tuple[str, ...] = ("mc", "mv", "ac", "av", "sn", "sp",
                                       "i1", "i2")

#: Channel gains reported by ``getchgain``.  For `mc` the established decode
#: uses raw counts divided by the gain (gain 1e9, i.e. values are
#: treated as nanoamperes); this raw unit has not been verified against a
#: known current.  `rx` answered a gain of -1.
CHANNEL_GAINS: Dict[str, int] = {
    "ad": 1_000_000_000,
    "mc": 1_000_000_000,
    "ac": 10_000_000,
    "at": 1_000_000,
    "in": 1_000_000,
    "av": 1_000,
    "mv": 1_000,
    "sn": 1_000,
    "sp": 1_000,
    "vb": 1_000,
    "vj": 1_000,
    "i1": 1,
    "i2": 1,
    "md": 1,
    "mr": 1,
    "tp": 1,
    "rx": -1,
}

#: Back-compat alias for :data:`CHANNEL_GAINS`.
CAPTURE_GAINS = CHANNEL_GAINS

#: Alert kinds of unsolicited ``alert:<kind>`` lines, mapped to the texts the
#: application shows for them.  Only `low-vbus` and `over-current` were
#: observed on the wire; the other kinds are handled by the same parser.
ALERT_KINDS: Dict[str, str] = {
    "over-current": "Over-current detected, main power switched off.",
    "over-voltage": "Over-voltage detected, main power switched off.",
    "high-temperature": "High temperature detected, main power switched off.",
    "high-vdc": "Input over-voltage detected, disabling external DC jack.",
    "low-vbus": "USB under-voltage detected, main power switched off.",
    "voltcal-fail": "Voltage calibration failed.",
}


# ---------------------------------------------------------------------------
# Line parsing (offline usable - all methods/functions here are pure)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Reply:
    """A `<command>:ok[:<values>]` answer line to one of our commands."""

    #: first token of the line, i.e. the command word ("getmainvolt", ...)
    token: str
    #: second field, normally "ok" or "badarg"
    status: str
    #: values after ":ok", ":"-separated, as strings
    values: Tuple[str, ...]
    #: the complete raw line
    raw: str

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    @property
    def value(self) -> str:
        return self.values[0] if self.values else ""

    def ints(self) -> Tuple[int, ...]:
        return tuple(int(v) for v in self.values)


def parse_reply(line: str) -> Reply:
    fields = line.split(":")
    return Reply(
        token=fields[0],
        status=fields[1] if len(fields) > 1 else "",
        values=tuple(fields[2:]),
        raw=line,
    )


@dataclass(frozen=True)
class AlertLine:
    """An unsolicited ``alert:<kind>`` line from the device."""

    kind: str
    raw: str

    @property
    def description(self) -> str:
        return ALERT_KINDS.get(self.kind, "Unknown alert")


@dataclass(frozen=True)
class UpdateLine:
    """An unsolicited ``update:<key>[:<value>...]`` line from the device.

    Observed on the wire: ``update:4wire:disabled`` (unprompted).
    The reference measurement workflow documents the unhandled
    ``update:main:off`` (main output switched off by protection).
    Any other shapes are passed through by :class:`Arc` via ``on_update``.
    """

    key: str
    values: Tuple[str, ...]
    raw: str


@dataclass(frozen=True)
class MonitorSample:
    """One of the periodic ``m:`` lines (every ~200 ms with ``monitor on``).

    Observed layout::

        m:<counter>:mc=<value>,<L|H>:mv=<mV>:sn=<n>:sp=<n>:oc=<n>:vb=<n>:vj=<n>:tp=<n>

    ``counter`` is a millisecond counter (it rose by 200 per line at the
    0.2 s rate and restarts when ``start`` is sent).  Note: the ``mv`` of
    ``m:`` lines tracks the *configured* output voltage (it stays at the set
    level even while the output is off), unlike the ``mv`` of ``d:`` lines.
    """

    counter: int
    fields: Dict[str, Tuple[str, ...]]
    raw: str

    @property
    def mc_value(self) -> Optional[int]:
        vals = self.fields.get("mc")
        return int(vals[0]) if vals else None

    @property
    def mc_flag(self) -> Optional[str]:
        vals = self.fields.get("mc")
        return vals[1] if vals and len(vals) > 1 else None

    @property
    def mv(self) -> Optional[int]:
        vals = self.fields.get("mv")
        return int(vals[0]) if vals else None


def parse_monitor_line(line: str) -> MonitorSample:
    if not line.startswith("m:"):
        raise ValueError(f"not a monitor line: {line!r}")
    parts = line.split(":")
    counter = int(parts[1])
    fields: Dict[str, Tuple[str, ...]] = {}
    for chunk in parts[2:]:
        key, _, raw_val = chunk.partition("=")
        fields[key] = tuple(raw_val.split(","))
    return MonitorSample(counter=counter, fields=fields, raw=line)


@dataclass(frozen=True)
class DataSample:
    """One of the 1000-per-second ``d:`` lines (one millisecond per line).

    Observed layout for `mc`+`mv`::

        d:<n>:mc=<v1>,<v2>,<v3>,<v4>,<high>,<flag>:mv=<mV>

    ``<n>`` starts at 1 when ``start`` is sent and increases by exactly 1 per
    line, without gaps (a jump means the host missed lines).  Each line
    therefore carries four 4000 Hz current samples when `mc` is enabled;
    groups appear in the fixed channel order, for only the channels enabled
    with ``setch``.
    """

    counter: int
    #: channel name -> comma-separated fields of that group, in line order
    groups: Dict[str, Tuple[str, ...]]
    raw: str

    # -- generic accessor ----------------------------------------------------

    def int_group(self, ch: str) -> Tuple[int, ...]:
        """Numeric fields of one channel group."""
        try:
            vals = self.groups[ch]
        except KeyError:
            raise KeyError(f"channel {ch!r} is not part of this sample") from None
        return tuple(int(v) for v in vals if re.fullmatch(r"[+-]?\d+", v))

    # -- main current (mc) ---------------------------------------------------

    @property
    def mc_group(self) -> Tuple[str, ...]:
        try:
            return self.groups["mc"]
        except KeyError:
            raise KeyError("channel 'mc' is not part of this sample") from None

    @property
    def mc_flag(self) -> str:
        """Last field of the `mc` group.  "L" appeared on every recorded line
        (= low range); anything else indicates the high range."""
        return self.mc_group[-1]

    @property
    def mc_low_ticks(self) -> Tuple[int, ...]:
        """The four per-millisecond current samples, raw counts (low range).
        Observed extremes on hardware: -2610..1212 with the output on and
        nothing connected."""
        return self.int_group("mc")[:4]

    @property
    def mc_high_tick(self) -> Optional[int]:
        """The fifth field: an occasional coarse reading from the *other*
        (high) range.  Observed values were spaced roughly 82,500 apart
        (-182000 .. 210000 while output was on); what it measures and its unit
        are not established.  The reference measurement workflow uses it,
        times four, only when the flag is not "L"."""
        vals = self.groups.get("mc")
        if not vals or len(vals) < 5 or not re.fullmatch(r"[+-]?\d+", vals[4] or ""):
            return None
        return int(vals[4])

    def mc_currents(self, gain: int = CHANNEL_GAINS["mc"],
                    low_flag: str = "L") -> Tuple[float, ...]:
        """Four inferred current samples in amperes.

        Implements the established decode rule: with flag == ``low_flag``,
        each of the four low-range values divided by the channel gain is one
        sample; otherwise the high-range value counts for all four samples.
        The raw unit (nanoamperes for gain 1e9) is an unverified inference.
        """
        if self.mc_flag == low_flag:
            return tuple(v / gain for v in self.mc_low_ticks)
        high = self.mc_high_tick
        if high is None:
            raise ValueError("malformed mc group for the high-range rule")
        return tuple(float(high) / gain for _ in range(4))

    # -- main voltage (mv) ---------------------------------------------------

    @property
    def mv(self) -> Optional[int]:
        """Measured output voltage in mV (0 while the main output is off)."""
        vals = self.groups.get("mv")
        return int(vals[0]) if vals else None


def parse_data_line(line: str) -> DataSample:
    if not line.startswith("d:"):
        raise ValueError(f"not a data line: {line!r}")
    parts = line.split(":")
    counter = int(parts[1])
    groups: Dict[str, Tuple[str, ...]] = {}
    for chunk in parts[2:]:
        key, _, raw_val = chunk.partition("=")
        groups[key] = tuple(raw_val.split(","))  # dict keeps line order
    return DataSample(counter=counter, groups=groups, raw=line)


# ---------------------------------------------------------------------------
# Port discovery
# ---------------------------------------------------------------------------


def find_arc_ports() -> List[str]:
    """Return serial port names of connected Arc units.

    Matches the observed USB identity (VID 0x0FCE / PID 0xD1E6), falling back
    to a description/name heuristics for odd driver reports.  Needs pyserial.
    """
    import serial.tools.list_ports

    ports: List[str] = []
    for p in serial.tools.list_ports.comports():
        blob = f"{p.hwid or ''} {p.description or ''}"
        if (re.search(r"(?i)vid[:_]?pid[=:].*0FCE.*D1E6", blob)
                or re.search(r"(?i)0FCE[:_]D1E6", blob)):
            ports.append(p.device)
    if not ports:
        for p in serial.tools.list_ports.comports():
            desc = (p.description or "").lower()
            if "qoitech" in desc or ("arc" in desc and "serial" in desc):
                ports.append(p.device)
    return sorted(set(ports))


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class ArcError(RuntimeError):
    """A device-level failure (a reply whose status field is not ``ok``)."""


class ArcBadArgument(ArcError):
    """The device answered ``<command>:badarg``."""


class ArcTimeout(ArcError):
    """No matching reply arrived within the command timeout."""


class ArcConnectionError(ArcError):
    """The port could not be opened or the reader stopped."""


BoolArg = Union[bool, str]


def _on_off(value: BoolArg) -> str:
    if isinstance(value, str):
        v = value.strip().lower()
        aliases = {"enabled": "on", "disabled": "off", "true": "on",
                   "false": "off", "1": "on", "0": "off"}
        v = aliases.get(v, v)
        if v not in ("on", "off"):
            raise ValueError(f"expected on/off style value, got {value!r}")
        return v
    return "on" if value else "off"


# ---------------------------------------------------------------------------
# The driver
# ---------------------------------------------------------------------------


class Arc:
    """Driver for one Qoitech Otii Arc on a serial (COM / ttyUSB) port.

    A background reader thread parses everything the device sends:

      * replies (``<cmd>:ok...`` / ``<cmd>:badarg``) go to the waiting caller,
      * ``d:`` data lines to ``on_data`` and to the queue drained by
        :meth:`read_data`,
      * ``m:`` monitor lines to ``on_monitor`` and :meth:`read_monitor`,
      * ``alert:`` lines to ``on_alert`` plus an ERROR/warning log entry,
      * ``update:`` lines to ``on_update``; ``update:main:on/off`` is in
        addition reflected in :attr:`main_power_is_on` and ``on_main_change``,
      * anything else to ``on_unexpected`` (or a debug log line).

    Call :meth:`init` after opening the port.  Units, arguments and replies
    are documented per method; ARC_PROTOCOL.md holds the full set.
    """

    def __init__(
        self,
        port: str,
        *,
        baudrate: int = BAUD_RATE,
        open_now: bool = True,
        line_timeout: float = 0.15,
        command_timeout: float = 5.0,
        on_data: Optional[Callable[[DataSample], None]] = None,
        on_monitor: Optional[Callable[[MonitorSample], None]] = None,
        on_alert: Optional[Callable[[AlertLine], None]] = None,
        on_update: Optional[Callable[[UpdateLine], None]] = None,
        on_unexpected: Optional[Callable[[str], None]] = None,
        on_main_change: Optional[Callable[[bool], None]] = None,
    ) -> None:
        self.port = port
        self.baudrate = baudrate
        self.line_timeout = line_timeout
        self.command_timeout = command_timeout

        self.on_data = on_data
        self.on_monitor = on_monitor
        self.on_alert = on_alert
        self.on_update = on_update
        self.on_unexpected = on_unexpected
        self.on_main_change = on_main_change

        self._ser: Any = None
        self._stop = threading.Event()
        self._reader: Optional[threading.Thread] = None
        self._write_lock = threading.Lock()
        self._pending: Dict[str, Deque[Reply]] = {}
        self._pending_cond = threading.Condition()
        # last seen d:/m: counters, for gap ("Missed N samples") detection
        self._counters: Dict[str, int] = {}
        # bounded queues draining stream data (oldest entries evaporate)
        self._queues: Dict[str, Deque[Any]] = {
            "d": deque(maxlen=5000),
            "m": deque(maxlen=64),
        }
        self._main_power: bool = False

        if open_now:
            self.open()

    # -- lifecycle -----------------------------------------------------------

    def open(self) -> None:
        import serial

        if self._ser is not None:
            return
        try:
            self._ser = serial.Serial(
                port=self.port,
                baudrate=self.baudrate,
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_ONE,
                timeout=self.line_timeout,
                write_timeout=1.0,
                xonxoff=False,
                rtscts=False,
            )
        except (OSError, serial.SerialException) as exc:
            raise ArcConnectionError(f"cannot open {self.port!r}: {exc}") from exc
        # The application asserts DTR, then DTR+RTS (wValue 3) after opening;
        # on USB CDC this is mostly ceremonial, but mirror it anyway.
        try:
            self._ser.dtr = True
            self._ser.rts = True
        except (OSError, serial.SerialException):
            pass
        self._stop.clear()
        self._reader = threading.Thread(target=self._read_loop, daemon=True,
                                        name="otii-arc-reader")
        self._reader.start()

    def close(self) -> None:
        self._stop.set()
        if self._reader is not None:
            self._reader.join(timeout=2.0)
            self._reader = None
        if self._ser is not None:
            try:
                self._ser.close()
            finally:
                self._ser = None
        self._wake_pending()

    def __enter__(self) -> "Arc":
        self.open()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        try:
            self.safe_shutdown()
        finally:
            self.close()

    @property
    def main_power_is_on(self) -> bool:
        """Local belief about the main output state; ``update:main:off``
        lines from the device keep it honest."""
        return self._main_power

    # -- reader thread -------------------------------------------------------

    def _read_loop(self) -> None:
        try:
            while not self._stop.is_set() and self._ser is not None:
                try:
                    raw = self._ser.readline()
                except (OSError, Exception) as exc:  # noqa: BLE001 - keep loop honest
                    _LOG.warning("serial read failed (%s); reader stopping", exc)
                    break
                if not raw:
                    continue
                line = raw.decode("ascii", "replace").strip()
                if not line:
                    continue
                try:
                    self._dispatch(line)
                except Exception:  # a broken callback must not kill the reader
                    _LOG.exception("dispatch error for line %r", line)
        finally:
            self._wake_pending()

    def _dispatch(self, line: str) -> None:
        token = line.split(":", 1)[0]

        if token == "d":
            sample = parse_data_line(line)
            self._watch_counter("d", sample.counter)
            self._queues["d"].append(sample)
            if self.on_data:
                self.on_data(sample)
        elif token == "m":
            sample = parse_monitor_line(line)
            self._watch_counter("m", sample.counter)
            self._queues["m"].append(sample)
            if self.on_monitor:
                self.on_monitor(sample)
        elif token == "alert":
            alert = AlertLine(kind=line.split(":", 1)[1] if ":" in line else "",
                              raw=line)
            _LOG.error("device alert: %s (%s)", alert.kind, alert.description)
            if self.on_alert:
                self.on_alert(alert)
        elif token == "update":
            payload = line.split(":", 1)[1] if ":" in line else ""
            parts = tuple(payload.split(":"))
            update = UpdateLine(key=parts[0] if parts else "",
                                values=parts[1:] or tuple(), raw=line)
            if update.key == "main" and update.values:
                self._set_main_power(update.values[0] == "on")
            if self.on_update:
                self.on_update(update)
        else:
            self._deliver(parse_reply(line))

    def _watch_counter(self, key: str, counter: int) -> None:
        if key != "d":
            self._counters[key] = counter
            return
        prev = self._counters.get("d")
        if prev is not None and counter != prev + 1:
            missed = counter - prev - 1
            if missed > 0:
                _LOG.warning("missed %d sample line(s) (%d -> %d)",
                             missed, prev, counter)
        self._counters["d"] = counter

    def _set_main_power(self, state: bool) -> None:
        changed = self._main_power != state
        self._main_power = state
        if changed and self.on_main_change:
            self.on_main_change(state)
        if changed:
            _LOG.info("main power is %s", "on" if state else "off")

    # -- reply plumbing ------------------------------------------------------

    def _deliver(self, reply: Reply) -> None:
        with self._pending_cond:
            queue = self._pending.get(reply.token)
            if queue is not None:
                queue.append(reply)
                self._pending_cond.notify_all()
            elif self.on_unexpected is not None:
                self.on_unexpected(reply.raw)
            else:
                _LOG.debug("unexpected line: %r", reply.raw)

    def _wake_pending(self) -> None:
        with self._pending_cond:
            self._pending.clear()
            self._pending_cond.notify_all()

    # -- command sending -----------------------------------------------------

    def _parts(self, token: str,
               argument: Optional[Union[str, int, Sequence[Any]]]) -> Tuple[str, ...]:
        parts = [token]
        if isinstance(argument, (str, int)):
            parts.append(str(argument))
        elif argument is not None:
            parts.extend(str(a) for a in argument)
        return tuple(parts)

    def command(self, token: str,
                argument: Optional[Union[str, int, Sequence[Any]]] = None,
                *,
                timeout: Optional[float] = None) -> Reply:
        """Send ``<token>[ <argument parts>]`` and wait for the ``<token>:`` reply.

        The device expects bare-LF-terminated lines; the length limit reported
        by its own ``getmaxcmdlen`` was 255 characters, which (with the
        "presumably the longest command line the device accepts" caveat) this
        driver enforces up front.  ``timeout`` defaults to
        ``self.command_timeout`` (raise it for slow commands like calibrate).
        """
        parts = self._parts(token, argument)
        line = " ".join(parts)
        if len(line) > 255:
            raise ValueError(f"command line is {len(line)} characters; the device's "
                             "own getmaxcmdlen reported 255")

        timeout = self.command_timeout if timeout is None else timeout
        deadline = time.monotonic() + timeout

        with self._pending_cond:
            if self._ser is None:
                raise ArcConnectionError("port is not open")
            queue: Deque[Reply] = self._pending.setdefault(token, deque())
            queue.clear()  # replies of a previous same-token command are stale

        with self._write_lock:
            self._write_line(line)

        with self._pending_cond:
            while time.monotonic() < deadline:
                if queue:
                    return queue.popleft()
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    self._pending_cond.wait(remaining)
            raise ArcTimeout(f"no reply for {line!r} within {timeout:.1f}s "
                             "(slow commands like calibrate need a longer timeout)")

    def _write_line(self, line: str) -> None:
        ser = self._ser
        if ser is None:
            raise ArcConnectionError("port is not open")
        ser.write((line + "\n").encode("ascii"))
        ser.flush()

    def _ok_reply(self, token: str,
                  argument: Optional[Union[str, int, Sequence[Any]]] = None,
                  *,
                  timeout: Optional[float] = None) -> Reply:
        reply = self.command(token, argument, timeout=timeout)
        if not reply.ok:
            head = " ".join(self._parts(token, argument))
            detail = ":" + ":".join(reply.values) if reply.values else ""
            raise ArcBadArgument(f"{head!r} answered {reply.status!r}{detail}")
        return reply

    def send_command(self, line: str, *,
                     timeout: Optional[float] = None) -> Reply:
        """Send any raw command line; useful for exploring firmware variants
        (the application's automation API exposes the same escape hatch as
        ``send_command``).  The first word becomes the routing token."""
        parts = tuple(line.split())
        if not parts:
            raise ValueError("empty command")
        return self.command(parts[0],
                            parts[1:] if len(parts) > 1 else None,
                            timeout=timeout)

    # ------------------------------------------------------------------
    # Session / identity   [verified on hardware unless noted]
    # ------------------------------------------------------------------

    def init(self) -> Reply:
        """``init -> init:ok`` - start a session; the application sends this
        first (~1 ms before the getters)."""
        return self._ok_reply("init")

    def get_uid(self, timeout: float = 5.0) -> str:
        """``getuid -> getuid:ok:<id>`` - 32 hex digits documenting the unit
        (the value is hex-encoded ASCII text; its content is deliberately not
        reproduced here, it is an identity, not a secret)."""
        return self._ok_reply("getuid", timeout=timeout).value

    def uid_ascii(self) -> str:
        """:meth:`get_uid` decoded from hex to its ASCII identity text."""
        raw = self.get_uid()
        try:
            return bytes.fromhex(raw).decode("ascii", "replace")
        except ValueError:
            return raw

    def get_name(self) -> Tuple[str, str]:
        """``getname -> getname:ok:Arc1,3`` split at the first comma.

        The observed answer ended with `,3`; what that trailing suffix means
        (name revision? hardware? a second field?) is not established.
        Returns ``(name, suffix)``.
        """
        value = self._ok_reply("getname").value
        name, _sep, extra = value.partition(",")
        return name, extra

    def set_name(self, name: str) -> Reply:
        """``setname [<name>]`` - part of the Arc command set, but it was
        never sent in a recorded session.  The argument format is
        not established; anything unusual will answer ``badarg``, which this
        call surfaces as :class:`ArcBadArgument`.

        Open item: ``getname``'s odd ``Arc1,3`` answer may relate to a
        two-part name.
        """
        return self._ok_reply("setname", name)

    def get_version(self) -> Tuple[str, str]:
        """``version -> version:ok:1.3:1.1.6`` - ``(hardware revision,
        firmware version)``.  Hardware revisions the application accepts:
        :data:`SUPPORTED_HARDWARE`.  Unknown revisions log a warning."""
        reply = self._ok_reply("version")
        if len(reply.values) < 2:
            raise ArcError(f"unexpected version reply: {reply.raw!r}")
        hw, fw = reply.values[0], reply.values[1]
        if hw not in SUPPORTED_HARDWARE:
            _LOG.warning("hardware revision %r not in the application's "
                         "known set %r", hw, SUPPORTED_HARDWARE)
        return hw, fw

    # ------------------------------------------------------------------
    # Main supply
    # ------------------------------------------------------------------

    def main(self, state: BoolArg) -> Reply:
        """``main on`` / ``main off`` - switch the main (DUT) output.

        The observed application ordering is ``start`` *before* ``main on``
        and ``stop`` after ``main off`` (2.45 s earlier!) and on the other end
        ``stop`` before ``main off``.  Over-current/over-voltage events may
        switch the output off by themselves (``alert:`` + ``update:``).
        """
        state = _on_off(state)
        reply = self._ok_reply("main", state)
        self._set_main_power(state == "on")
        return reply

    def get_main(self) -> bool:
        """``getmain -> getmain:ok:off``; True means on."""
        return self._ok_reply("getmain").value == "on"

    def set_main_voltage(self, millivolts: int) -> Reply:
        """``mainvolt 1870`` - main output voltage in **millivolts**.

        Unit verified against hardware: ``mainvolt 1870`` made the subsequent
        readings show ~1872 mV.  Distribution limits come from
        :meth:`get_supply_limits` (500..3750 on the observed unit).
        """
        if not 0 <= millivolts <= 10_000:
            raise ValueError("millivolts out of a sane range (0..10000)")
        return self._ok_reply("mainvolt", millivolts)

    def get_main_voltage(self) -> int:
        """``getmainvolt -> getmainvolt:ok:3000`` (mV)."""
        return self._ok_reply("getmainvolt").ints()[0]

    def set_max_current(self, milliamps: int) -> Reply:
        """``setmaxcur 4710`` - current limit setting, in milliamperes
        (inferred: values sent by the application are read back unchanged by
        ``getmaxcur``, so the getter shares the unit).  Persisted by
        :meth:`commit`."""
        return self._ok_reply("setmaxcur", milliamps)

    def get_max_current(self) -> int:
        """``getmaxcur -> getmaxcur:ok:689`` (unit as :meth:`set_max_current`)."""
        return self._ok_reply("getmaxcur").ints()[0]

    def set_range(self, level: str) -> Reply:
        """``range low`` / ``range high``.  On hardware ``range high`` was
        set and undone before any stream started, so a *high-range stream*
        was never recorded; hardware meaning beyond "up to 18 mA" is not
        established."""
        level = level.strip().lower()
        if level not in ("low", "high"):
            raise ValueError("range must be 'low' or 'high'")
        return self._ok_reply("range", level)

    def get_requested_range(self) -> str:
        """``getreqrange -> getreqrange:ok:low``.  Relation to the ``range``
        setting is not established (both commands exist)."""
        return self._ok_reply("getreqrange").value

    def set_exp_voltage(self, millivolts: int) -> Reply:
        """``expvolt 3300`` - expansion/digital-pin voltage in mV (send
        ``volts * 1000``).  Persisted by :meth:`commit`."""
        return self._ok_reply("expvolt", millivolts)

    def get_exp_voltage(self) -> int:
        """``getexpvolt -> getexpvolt:ok:3000`` (mV)."""
        return self._ok_reply("getexpvolt").ints()[0]

    def src_current_limit(self, enabled: BoolArg) -> Reply:
        """``srccurlimit on/off``; a following :meth:`commit` answered
        ``Nothing to commit``, so this is (likely) not a persisted setting."""
        return self._ok_reply("srccurlimit", _on_off(enabled))

    def get_src_current_limit(self) -> bool:
        """``getsrccurlimit -> getsrccurlimit:ok:off``."""
        return self._ok_reply("getsrccurlimit").value == "on"

    # -- resistance-related settings ----------------------------------------

    def set_adc_resistor(self, microohms: int) -> Reply:
        """``adcres <n>`` - *inferred*: the ADC (sense) resistor in µΩ.

        Interpretation: the application's automation example calls
        ``set_adc_resistor(0.01)`` on an **Arc**, i.e. 0.01 Ω =
        10 000 µΩ; the Arc command set offers both ``adcres`` (with getter
        ``getadcres``) and ``intres``; the used values 1000 (default) and
        20000 (application) both fit a µΩ scale.
        Persisted by :meth:`commit` (``commit:ok:1 page updated`` arrives
        right after ``adcres 20000`` in recorded sessions).
        """
        return self._ok_reply("adcres", int(microohms))

    def get_adc_resistor(self) -> int:
        """``getadcres -> getadcres:ok:1000`` (inferring µΩ, see setter)."""
        return self._ok_reply("getadcres").ints()[0]

    def set_internal_resistor(self, value: int) -> Reply:
        """``intres <n>`` - second Arc command connected to resistances.
        No Arc-side getter exists (``getintres`` belongs to the separate
        Power Box device's command family), and no recorded session ever
        sent it: unit and meaning are unknown.  Kept for completeness;
        expect ``badarg`` for garbage."""
        return self._ok_reply("intres", int(value))

    # -- digital IO / auxiliary supply -------------------------------------

    def gpo(self, index: int, state: BoolArg) -> Reply:
        """``gpo1 on/off``, ``gpo2 on/off`` (index 1 or 2)."""
        if index not in (1, 2):
            raise ValueError("GPO index must be 1 or 2")
        return self._ok_reply(f"gpo{index}", _on_off(state))

    def gpo1(self, state: BoolArg) -> Reply:
        return self.gpo(1, state)

    def gpo2(self, state: BoolArg) -> Reply:
        return self.gpo(2, state)

    def get_gpo(self, index: int) -> bool:
        """``getgpo1/getgpo2 -> [...]:ok:off``."""
        if index not in (1, 2):
            raise ValueError("GPO index must be 1 or 2")
        return self._ok_reply(f"getgpo{index}").value == "on"

    def enable_5v(self, state: BoolArg) -> Reply:
        """``enable5v on/off`` - the auxiliary 5 V supply of the expansion
        header (the application pairs it with :meth:`uart` / expansion
        functions: ``enable_uart`` + ``enable_exp_port``)."""
        return self._ok_reply("enable5v", _on_off(state))

    def get_5v(self) -> bool:
        """``get5v -> get5v:ok:off``."""
        return self._ok_reply("get5v").value == "on"

    def set_4wire(self, state: BoolArg) -> Reply:
        """``4wire on/off`` - four-wire (Kelvin) measurement mode; observed
        default state ``get4wire:ok:disabled``.  Setter and getter are part
        of the command set; the argument form (``on``/``off`` vs
        ``enabled``/``disabled``) is not established and may need device
        experimentation."""
        return self._ok_reply("4wire", _on_off(state))

    def get_4wire(self) -> bool:
        """``get4wire -> get4wire:ok:disabled``; True when enabled/on."""
        value = self._ok_reply("get4wire").value
        return value in ("enabled", "on", "true")

    # -- UART passthrough ----------------------------------------------------

    def uart(self, state: BoolArg) -> Reply:
        """``uart on/off`` - UART passthrough mode on the expansion header.

        The ``uart`` command is part of the command set but never appeared
        in a recorded session; its on/off argument follows the neighbouring
        ``on``/``off`` spelling.  The application pairs it with
        ``enable_uart(true)`` and ``set_exp_voltage(...)`` before use.  How
        received bytes reach back to the host in this protocol is not
        established (the reference automation layer exposes
        ``get_rx``/``read_rx``; the tokens ``getrx``/``readrx`` belong to the
        separate Power Box family).
        """
        return self._ok_reply("uart", _on_off(state))

    def set_uart_baud(self, baud: int) -> Reply:
        """``uartbaud 230400`` (the observed default value came from
        ``getuartbaud:ok:230400``)."""
        return self._ok_reply("uartbaud", int(baud))

    def get_uart_baud(self) -> int:
        """``getuartbaud -> getuartbaud:ok:230400``."""
        return self._ok_reply("getuartbaud").ints()[0]

    def write_tx(self, payload: bytes, *, max_chunk: Optional[int] = None) -> List["Reply"]:
        """``writetx <text>`` - push ASCII bytes into the UART TX path.

        Command lines are length-limited (~255), so the payload is chunked;
        each chunk is sent with ``writetx`` and must return ``ok``.  Precondition
        (``uart on``?  expansion voltage?  free pin use?) is not established.
        """
        return self._write_uart_chunks("writetx", payload, max_chunk,
                                       transform=lambda b: b.decode("ascii", "replace"))

    def write_tx_hex(self, payload: bytes, *, max_chunk: Optional[int] = None) -> List["Reply"]:
        """``writetxhex <hex>`` - same, with the payload sent hex-encoded."""
        return self._write_uart_chunks("writetxhex", payload, max_chunk,
                                       transform=lambda b: b.hex())

    def _write_uart_chunks(self, token: str, payload: bytes,
                           max_chunk: Optional[int],
                           transform: Callable[[bytes], str]) -> List["Reply"]:
        budget: Optional[int] = max_chunk
        try:
            if budget is None:
                maxlen = self._ok_reply("getmaxcmdlen").ints()[0]
                budget = max(4, maxlen - len(token) - 2)
        except (ArcError, ValueError):
            budget = max_chunk or 128
        out: List[Reply] = []
        for start in range(0, max(len(payload), 1), budget):
            piece = bytes(payload[start:start + budget])
            out.append(self._ok_reply(token, transform(piece)))
        return out

    # -- calibration -------------------------------------------------------

    def calibrate(self, timeout: float = 30.0) -> Reply:
        """``calibrate`` - full main-path calibration; **blocks** for ~3.7 s
        (the device answers only when done).

        Behaviour observed while it runs (verified on hardware): the Arc
        sweeps the output between the supply limits (500 .. 3748 mV in ~0.2 s
        steps); if a stream is running it keeps streaming but ``mv`` reads 0
        and the DUT is disconnected for the duration; a 31-line gap is
        observed in the ``d:`` counter at the end; the first
        post-calibration voltage read-back changed by ~3 mV.  A later
        :meth:`commit` stored the calibration (``2 pages updated``).
        """
        return self._ok_reply("calibrate", timeout=timeout)

    def calibrate_sense(self, *args: Any, timeout: float = 30.0) -> Reply:
        """``calsense [<args>]`` - part of the Arc command set; not sent in
        any recorded session.  Its argument format is unknown; this call
        sends it bare unless arguments are given.  Expect a multi-second
        blocking answer like :meth:`calibrate`."""
        return self._ok_reply("calsense", args if args else None,
                              timeout=timeout)

    def get_cal_time(self) -> int:
        """``getcaltime -> getcaltime:ok:4000``.  Meaning not established."""
        return self._ok_reply("getcaltime").ints()[0]

    def get_cal_status(self) -> Tuple[str, str, str, bool]:
        """``getcalstatus -> getcalstatus:ok:304551:0:0:false``.

        The four value fields are not established.  On two units the first
        field was close to the device's millisecond counter; on a third unit
        it was wildly different (1687459 against ~495000), so it is *not*
        simply the calibration age.  Returns ``(a, b, c, flag)``.
        """
        reply = self._ok_reply("getcalstatus")
        values = list(reply.values) + [""] * (4 - len(reply.values))
        return (values[0], values[1], values[2], values[3] == "true")

    # -- limits [observed values, semantics inferred] -----------------------

    def get_supply_limits(self) -> Tuple[int, int, int]:
        """``getsupplylimits -> getsupplylimits:ok:500:3750:4200``.

        Three numbers, meaning not stated by the firmware; the calibration
        sweep hit exactly 500 mV and 3748 mV, so the first two look like the
        lower/upper main-output limits (4200 possibly an absolute worst-case
        or an input limit).  Stored as ``(min, max, other)``.
        """
        return self._ok_reply("getsupplylimits").ints()

    def get_oc_limits(self) -> Tuple[int, int]:
        """``getoclimits -> getoclimits:ok:1:5000``.  Meaning not established."""
        return self._ok_reply("getoclimits").ints()

    # -- channels -----------------------------------------------------------

    def set_channel(self, channel: str) -> Reply:
        """``setch mc`` - include a channel in the streams.  Valid names:
        :data:`CHANNEL_NAMES` (those that get ``badarg`` from ``getchgain``
        may still be rejected here)."""
        if channel not in CHANNEL_NAMES:
            raise ValueError(f"unknown channel {channel!r}; known: {CHANNEL_NAMES}")
        return self._ok_reply("setch", channel)

    def clear_channel(self, channel: str) -> Reply:
        """``clrch mc`` - drop a channel from the streams."""
        if channel not in CHANNEL_NAMES:
            raise ValueError(f"unknown channel {channel!r}; known: {CHANNEL_NAMES}")
        return self._ok_reply("clrch", channel)

    def get_channel_gain(self, channel: str) -> Tuple[int, str]:
        """``getchgain mc -> getchgain:ok:1000000000:mc`` - ``(gain, channel)``.

        The reply repeats the channel; the reference measurement flow accepts
        the reply only when that echo matches the request (this driver does
        the same).  Unknown names answer ``badarg`` (:class:`ArcBadArgument`);
        ``ae`` and ``me`` never answered on the observed firmware."""
        reply = self._ok_reply("getchgain", channel)
        if len(reply.values) < 2:
            raise ArcError(f"unexpected getchgain reply: {reply.raw!r}")
        gain, echoed = int(reply.values[0]), reply.values[1]
        if echoed != channel:
            raise ArcError(f"getchgain echoed {echoed!r}, not {channel!r}")
        return gain, echoed

    def get_max_cmd_len(self) -> Reply:
        """``getmaxcmdlen -> getmaxcmdlen:ok:255``."""
        return self._ok_reply("getmaxcmdlen")

    # ------------------------------------------------------------------
    # Streaming control
    # ------------------------------------------------------------------

    def led(self, pattern: Union[str, int, Tuple[int, int]]) -> Reply:
        """``led 500:500`` / ``led 1`` / ``led 0`` - LED control.

        Observed patterns: ``500:500`` (application startup), plain ``1``
        (reference measurement, while running) and ``0`` (to switch off) -
        i.e. a colon-separated ``<on_ms>:<off_ms>`` or a small integer.
        """
        arg = f"{pattern[0]}:{pattern[1]}" if isinstance(pattern, tuple) else str(pattern)
        return self._ok_reply("led", arg)

    def monitor(self, enabled: BoolArg) -> Reply:
        """``monitor on`` / ``monitor off`` - toggle the ~5 Hz ``m:`` lines.

        The monitor keeps running *during* a stream and during calibration
        (which is how the sweep was observed).  Its ms counter restarts at 0
        when :meth:`start` is sent.
        """
        return self._ok_reply("monitor", _on_off(enabled))

    def commit(self) -> Reply:
        """``commit -> commit:ok:<text>`` where the text was observed as
        ``1 page updated``, ``2 pages updated`` or ``Nothing to commit``.

        Verified reply texts (verified against hardware): ``mainvolt``,
        ``setmaxcur``, ``expvolt``, ``adcres`` and a finished
        calibration are stored by commit; ``srccurlimit``, ``range``,
        ``setch``, ``led`` and the output switches apparently are not.
        Settings survive across sessions (a later session read back the
        committed 1870/4710 values at boot).
        """
        reply = self._ok_reply("commit")
        if reply.value == "Nothing to commit":
            _LOG.debug("commit: nothing to write")
        else:
            _LOG.debug("commit: %s", ":".join(reply.values))
        return reply

    def start(self) -> Reply:
        """``start -> start:ok`` - begin the 1000-per-second ``d:``
        stream.  The device resets its counters: ``d:`` counts from 1 and the
        ``m:`` ms counter restarts."""
        reply = self._ok_reply("start")
        self._counters["d"] = 0
        self._counters["m"] = 0
        return reply

    def stop(self) -> Reply:
        """``stop -> stop:ok`` - end of ``d:`` stream."""
        self._counters.pop("d", None)
        return self._ok_reply("stop")

    # ------------------------------------------------------------------
    # Firmware upgrade path  [experimental; wire detail still open]
    # ------------------------------------------------------------------

    def firmware_download(self, *args: Any, timeout: float = 10.0) -> Reply:
        """``download [<args>]`` - part of the firmware upgrade path.

        The application's upgrade sequence uses this plus the ``binary``
        chunk marker and a ``reset`` ("Restarting to upgrade, be right
        back!").  A bare ``download`` (no argument) was refused with
        ``badarg`` on hardware, so at least one argument is required;
        the framing and page format are unknown.  This method exists for
        exploration, not for real upgrades.
        """
        return self._ok_reply("download", args if args else None,
                              timeout=timeout)

    def firmware_reset(self, timeout: float = 10.0) -> Reply:
        """``reset`` - expected to reboot the device into upgraded firmware
        or upgrade mode (it is part of the upgrade sequence)."""
        return self._ok_reply("reset", timeout=timeout)

    # ------------------------------------------------------------------
    # Stream consumption
    # ------------------------------------------------------------------

    def read_data(self) -> Generator[DataSample, None, None]:
        """Iterate ``d:`` samples as they arrive (call after :meth:`start`).

        The queue keeps the newest 5000 lines; if you stop consuming, old
        samples are dropped rather than stale, and the ms-counter gaps are
        logged through the ``missed ... sample line(s)`` warning.  Ends when
        the port closes; cancellation is safe at any time.
        """
        queue = self._queues["d"]
        while self._ser is not None and not self._stop.is_set():
            try:
                yield queue.popleft()
            except IndexError:
                if self._stop.wait(0.001):
                    break

    def read_monitor(self) -> Generator[MonitorSample, None, None]:
        """Iterate ``m:`` samples (call after :meth:`monitor(True)`)."""
        queue = self._queues["m"]
        while self._ser is not None and not self._stop.is_set():
            try:
                yield queue.popleft()
            except IndexError:
                if self._stop.wait(0.02):
                    break

    def monitor_for(self, seconds: float) -> Generator[MonitorSample, None, None]:
        """Iterate monitor lines for ``seconds`` seconds, then stop."""
        end = time.monotonic() + seconds
        for sample in self.read_monitor():
            yield sample
            if time.monotonic() >= end:
                break

    # ------------------------------------------------------------------
    # High-level measurement
    # ------------------------------------------------------------------

    def measure_average_current(
        self,
        *,
        duration: float = 1.0,
        wait: float = 0.0,
        discard: int = 500,
        range_: str = "low",
        calibrate_first: bool = False,
        wait_for_gpi: Sequence[Tuple[str, str]] = (),
        set_voltage: Optional[int] = None,
        set_exp_voltage: Optional[int] = None,
        unit: str = "A",
    ) -> float:
        """Measure the average current with the established measurement
        workflow.

        Steps (with the observed ordering): enable ``mc``, optional
        calibration, set the range (default low, "up to 18 mA"), request the
        ``mc`` gain, ``led 1`` / ``start`` then ``main on``, optionally wait
        for the digital inputs to reach a state, discard
        ``discard + wait*1000`` lines for stabilisation, then sum the
        per-sample current of ``duration*1000`` lines (flag "L": the four low
        values each count as one sample; any other flag: the coarse fifth
        field counts once for all four), and finally ``main off`` and
        ``stop``.  The average is ``sum / count / gain`` amperes.

        ``unit`` selects the return: "A", "mA" ("milli") or "uA"/"µA"
        (micro) — the same units the reference measurement uses.
        """
        for ch, want in wait_for_gpi:
            if ch not in ("i1", "i2") or want not in ("on", "off"):
                raise ValueError("wait_for_gpi entries must be ('i1'|'i2', 'on'|'off')")
        if unit.lower() not in ("a", "ma", "ua", "µa"):
            raise ValueError("unit must be 'A', 'mA' or 'uA'")

        warn = warnings  # local alias to keep the call sites short
        if wait_for_gpi:
            for ch, _ in wait_for_gpi:
                self.set_channel(ch)

        self.set_channel("mc")
        self.set_range(range_)
        gain, _ = self.get_channel_gain("mc")
        gain = abs(gain) or 1

        started = False
        main_was_on = False
        try:
            if set_voltage is not None:
                self.set_main_voltage(set_voltage)
            if set_exp_voltage is not None:
                self.set_exp_voltage(set_exp_voltage)
            if calibrate_first:
                warn.warn("calibrate_first disconnects the DUT briefly and "
                          "sweeps the output to the supply limits")

            self.led(1)
            self.start()
            started = True
            self.main(True)
            main_was_on = True

            if calibrate_first:
                self.calibrate()
            if wait_for_gpi:
                deadline = time.monotonic() + 30.0
                for sample in self.read_data():
                    ok = all(
                        (sample.groups.get(ch, ("?",))[0] == "1") == (want == "on")
                        for ch, want in wait_for_gpi
                    )
                    if ok:
                        break
                    if time.monotonic() > deadline:
                        raise ArcTimeout("timed out waiting for the GPIO state")

            skip = discard + int(round(wait * 1000))
            target = int(round(duration * 1000)) * 4      # 4 samples per line
            total = 0.0
            count = 0
            for sample in self.read_data():
                if skip > 0:
                    skip -= 1
                    continue
                for current in sample.mc_currents(gain):
                    total += current
                count += 4
                if count >= target:
                    break
            if count == 0:
                raise ArcError("no current samples collected")
            average = total / count
        finally:
            # the established end sequencing
            if main_was_on:
                try:
                    self.main(False)
                except ArcError:
                    pass
            try:
                self.led(0)
            except ArcError:
                pass
            if started:
                try:
                    self.stop()
                except ArcError:
                    pass

        scale = {"a": 1.0, "ma": 1e3, "ua": 1e6, "µa": 1e6}[unit.lower()]
        return average * scale

    def safe_shutdown(self) -> None:
        """Best-effort quiet-down for context-manager exit: main off, LED off,
        monitor off, stream stop (order mirrors the observed session end)."""
        for attempt in (
            ("main", (False,)),
            ("led", (0,)),
            ("monitor", (False,)),
            ("stop", ()),
        ):
            try:
                getattr(self, attempt[0])(*attempt[1])
            except (ArcError, ValueError):
                pass


# ---------------------------------------------------------------------------
# Offline self test - no pyserial, no hardware
# ---------------------------------------------------------------------------

_SELFTEST_LINES = (
    # known reply shapes/values from hardware:
    "d:1:mc=0,0,0,0,0000,L:mv=0",
    "d:2801:mc=-199,127,37,203,-17000,L:mv=1872",
    "d:1:mc=0,0,0,0,0000,L:mv=0:ac=-5:av=0:sn=27:sp=27:i1=0:i2=0",
    "d:5319:mc=-5,260,-128,-5,45000,L:mv=2240:ac=-1:av=1:sn=27:sp=27:i1=0:i2=0",
    "m:304778:mc=0,L:mv=3004:sn=27:sp=27:oc=26291:vb=4900:vj=0:tp=26",
    "init:ok",
    "getuid:ok:" + "DEADBEEF" * 4,
    "getname:ok:Arc1,3",
    "version:ok:1.3:1.1.6",
    "getsupplylimits:ok:500:3750:4200",
    "getcalstatus:ok:304551:0:0:false",
    "getchgain:ok:1000000000:mc",
    "getchgain:badarg",
    "commit:ok:1 page updated",
    "commit:ok:Nothing to commit",
    "setch:ok",
    "monitor:ok",
    "update:4wire:disabled",
    "alert:low-vbus",
    "alert:over-current",
)


def self_test(verbose: bool = True) -> None:
    """Check the offline line parsers against the known line shapes."""
    failures: List[str] = []

    def check(name: str, condition: bool) -> None:
        if verbose:
            print(f"  [{'PASS' if condition else 'FAIL'}] {name}")
        if not condition:
            failures.append(name)

    s = parse_data_line(_SELFTEST_LINES[1])
    check("d: counter parsed", s.counter == 2801)
    check("d: only enabled groups listed", set(s.groups) == {"mc", "mv"})
    check("d: four low ticks", s.mc_low_ticks == (-199, 127, 37, 203))
    check("d: coarse high tick", s.mc_high_tick == -17000)
    check("d: flag field", s.mc_flag == "L")
    check("d: mv in mV", s.mv == 1872)
    check("d: mc_currents -> device dB values", all(
        round(a * 1_000_000_000) == raw
        for a, raw in zip(s.mc_currents(), s.mc_low_ticks)))

    eight = parse_data_line(_SELFTEST_LINES[2])
    check("d: mc present in multi-line", "mc" in eight.groups)
    check("d: i1/i2 parsed", eight.groups["i1"] == ("0",))
    eight2 = parse_data_line(_SELFTEST_LINES[3])
    check("d: ac/av values", eight2.groups["ac"] == ("-1",) and eight2.groups["av"] == ("1",))
    check("d: group order fixed (not selection order)",
          list(eight2.groups) == list(STREAM_GROUP_ORDER))

    m = parse_monitor_line(_SELFTEST_LINES[4])
    check("m: counter", m.counter == 304778)
    check("m: mc value/flag", m.mc_value == 0 and m.mc_flag == "L")
    check("m: mv", m.mv == 3004)
    check("m: vb/tp", m.fields.get("vb") == ("4900",) and m.fields.get("tp") == ("26",))

    r = parse_reply(_SELFTEST_LINES[9])
    check("getsupplylimits ints", r.ints() == (500, 3750, 4200))
    r = parse_reply(_SELFTEST_LINES[10])
    check("getcalstatus has 4 fields", len(r.values) == 4 and r.values[3] == "false")
    r = parse_reply(_SELFTEST_LINES[11])
    check("getchgain gain + echo",
          int(r.values[0]) == 1_000_000_000 and r.values[1] == "mc")
    r = parse_reply(_SELFTEST_LINES[12])
    check("badarg detected", r.status == "badarg" and not r.ok)
    r = parse_reply(_SELFTEST_LINES[13])
    check("commit pages text", r.value == "1 page updated")
    check("uid line shape 32 hex",
          len(parse_reply(_SELFTEST_LINES[6]).value) == 32)

    # high-range decode rule (established usage; not yet observed live)
    hr = DataSample(counter=1, groups={"mc": ("0", "0", "0", "0", "-120000", "H")},
                    raw="d:1:mc=0,0,0,0,-120000,H:mv=0")
    values = hr.mc_currents()
    check("high-range rule: 5th field x4 samples", len(values) == 4 and all(
        v == -120000 / CHANNEL_GAINS["mc"] for v in values))

    check("alert kinds mapped",
          AlertLine("low-vbus", "x").description == ALERT_KINDS["low-vbus"]
          and "Unknown" in AlertLine("??", "x").description)
    check("on/off parsing", _on_off(True) == "on" and _on_off(False) == "off"
          and _on_off("enabled") == "on" and _on_off("disabled") == "off")
    check("supported hardware list matches the reference client",
          SUPPORTED_HARDWARE == ("1.0", "1.1", "1.2", "1.3", "3.0"))

    if failures:
        raise AssertionError("self test failed: " + ", ".join(failures))
    if verbose:
        print(f"otii_arc self test: all checks passed "
              f"({_SELFTEST_LINES.__len__()} reference lines exercised).")


def _main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="otii_arc",
        description="Offline tooling for the otii_arc Arc serial driver. "
                    "--self-test needs neither pyserial nor hardware.")
    parser.add_argument("--self-test", action="store_true",
                        help="run the offline line-parser self test")
    parser.add_argument("--list-ports", action="store_true",
                        help="list serial ports that look like an Arc (needs pyserial)")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)

    logging.basicConfig(level=args.log_level.upper(),
                        format="%(levelname)s %(name)s: %(message)s")

    if args.self_test:
        self_test(verbose=True)
        return 0
    if args.list_ports:
        print("Arc-looking ports:", find_arc_ports() or "<none found>")
        return 0

    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(_main())
