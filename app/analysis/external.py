"""External timestamped events: CSV import and a live localhost UDP listener.

The PPK2 provides eight logic inputs (D0..D7) which are handled as part of the
power stream.  Other digital hardware (logic analysers, test fixtures, scripts)
can feed this tool through:

* ``import_events_csv`` - an event table with timestamps in any time base
  (session-relative, or wall-clock epoch) plus an alignment offset;
* ``ExternalEventListener`` - UDP datagrams on 127.0.0.1, timestamped on arrival
  with the session clock (``label`` or ``label,level`` per datagram).
"""
from __future__ import annotations

import csv
import math
import socket
import threading
from typing import List, Optional

from ..core.clock import SessionClock
from ..core.events import KIND_EXTERNAL, EventStore, Event

UNIT_NS = {"s": 1e9, "ms": 1e6, "us": 1e3, "ns": 1.0}


def import_events_csv(path, *, time_unit: str = "s", time_base: str = "session", offset_s: float = 0.0,
                      clock: Optional[SessionClock] = None, source_id: str = "external",
                      color: str = "#38d9d9") -> List[Event]:
    """Read ``time,label[,channel[,level]]`` rows (header optional).

    ``time_base``: "session" (seconds on this session's timeline) or "epoch"
    (wall-clock Unix time, converted with the session clock's wall anchor).
    ``offset_s`` is added after conversion - use it to align an external source.
    A row with a ``level`` (0/1) becomes an edge-labelled event.
    """
    if time_unit not in UNIT_NS:
        raise ValueError(f"time_unit must be one of {sorted(UNIT_NS)}")
    if time_base == "epoch" and clock is None:
        raise ValueError("epoch time base needs the session clock")
    events: List[Event] = []
    with open(path, newline="", encoding="utf-8-sig") as fh:
        for lineno, row in enumerate(csv.reader(fh), 1):
            if not row or row[0].strip().startswith("#"):
                continue
            try:
                t = float(row[0])
            except ValueError:
                if lineno == 1:
                    continue                        # header
                raise ValueError(f"line {lineno}: time column is not a number: {row[0]!r}")
            if not math.isfinite(t):
                raise ValueError(f"line {lineno}: time column is not a finite number: {row[0]!r}")
            t_ns = t * UNIT_NS[time_unit]
            if time_base == "epoch":
                t_ns = t_ns - clock.t0_wall_ns
            t_ns += offset_s * 1e9
            label = row[1].strip() if len(row) > 1 else "event"
            data = {}
            if len(row) > 2 and row[2].strip():
                data["channel"] = row[2].strip()
            if len(row) > 3 and row[3].strip():
                lvl = row[3].strip()
                data["level"] = lvl
                label = f"{label} {'rising' if lvl in ('1', 'H', 'high', 'true') else 'falling'}"
            events.append(Event(t_ns=int(round(t_ns)), kind=KIND_EXTERNAL, label=label, source_id=source_id,
                                color=color, data=data))
    return events


class ExternalEventListener:
    """UDP listener on 127.0.0.1:<port>. Datagram: ``label`` or ``label,level``."""

    def __init__(self, events: EventStore, clock: SessionClock, port: int = 47321, source_id: str = "udp") -> None:
        self.events, self.clock, self.port, self.source_id = events, clock, port, source_id
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self.received = 0

    def start(self) -> None:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(("127.0.0.1", self.port))
        s.settimeout(0.2)
        self.port = s.getsockname()[1]
        self._sock = s
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="ext-events", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                data, _addr = self._sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break
            t = self.clock.now()
            text = data.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            label, _, level = text.partition(",")
            d = {}
            if level.strip():
                d["level"] = level.strip()
                label = f"{label.strip()} {'rising' if level.strip() in ('1', 'H', 'high') else 'falling'}"
            self.events.add(Event(t_ns=t, kind=KIND_EXTERNAL, label=label.strip(), source_id=self.source_id,
                                  color="#38d9d9", data=d))
            self.received += 1

    def stop(self) -> None:
        self._stop.set()
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
        if self._thread:
            self._thread.join(1.0)
