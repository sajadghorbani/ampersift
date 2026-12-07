"""Session: the in-memory dataset behind charts, logs and analysis.

A session is either *live* (filled by acquisition workers, bounded memory) or a
*recording* opened read-only from disk.  Presentation code consumes only this
interface, so live view, playback and offline analysis share all code.
"""
from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from ..core.clock import SessionClock
from ..core.errors import ErrorLog, SourceHealth
from ..core.events import EventStore
from .log_store import LogStore, LogStoreBase
from .power_stream import PowerStream
from .scope_store import ScopeStore
from .series_stream import SeriesStream


@dataclass
class SourceInfo:
    id: str
    kind: str               # "ppk2" | "otii" | "uart" | "meter" | "psu" | "attenuator" | "chamber" | "scope"
    name: str
    color: str
    meta: Dict = field(default_factory=dict)
    logs: bool = False      # this source also feeds the session's log store (a UART source, or an Otii capturing its UART log)


class Session:
    def __init__(self, name: str = "Live", clock: Optional[SessionClock] = None, kind: str = "live",
                 retention_s: float = 120.0, max_log_lines: int = 500_000,
                 session_id: Optional[str] = None) -> None:
        self.id = session_id or uuid.uuid4().hex[:8]
        self.name = name
        self.kind = kind                     # "live" | "recording"
        self.clock = clock or SessionClock()
        self.retention_s = retention_s
        self.streams: Dict[str, PowerStream] = {}
        self.series: Dict[str, SeriesStream] = {}             # readings of bench instruments (multimeter, power supply)
        self.scopes: Dict[str, ScopeStore] = {}               # waveform frames / roll data of oscilloscopes
        self.sources: Dict[str, SourceInfo] = {}
        self.log: LogStoreBase = LogStore(max_log_lines) if kind == "live" else None   # type: ignore[assignment]
        self.events = EventStore()
        self.errors = ErrorLog()
        self.health: Dict[str, SourceHealth] = {}
        self.layout_version = 0              # bumps when sources/streams are added or removed
        self.path = None                     # recording directory, if any
        self.meta: Dict = {}
        self.time_offset_ns = 0              # display offset when overlaying several sessions
        self._lock = threading.RLock()
        self._stream_listeners: List[Callable[[PowerStream], None]] = []
        self._series_listeners: List[Callable[[SeriesStream], None]] = []
        self._scope_listeners: List[Callable[[ScopeStore], None]] = []

    # ----------------------------------------------------------------- sources
    def register_source(self, info: SourceInfo) -> None:
        with self._lock:
            self.sources[info.id] = info
            self.layout_version += 1
            if (info.kind == "uart" or info.logs) and isinstance(self.log, LogStore):
                self.log.register_source(info.id)

    def update_source(self, source_id: str, **fields) -> None:
        with self._lock:
            info = self.sources.get(source_id)
            if info:
                for k, v in fields.items():
                    setattr(info, k, v)
            for st in (self.streams.get(source_id), self.series.get(source_id), self.scopes.get(source_id)):
                if st:
                    if "name" in fields:
                        st.name = fields["name"]
                    if "color" in fields:
                        st.color = fields["color"]
            self.layout_version += 1

    def remove_source(self, source_id: str) -> None:
        with self._lock:
            self.sources.pop(source_id, None)
            st = self.streams.pop(source_id, None)
            ser = self.series.pop(source_id, None)
            sco = self.scopes.pop(source_id, None)
            self.health.pop(source_id, None)
            self.layout_version += 1
        for s in (st, ser, sco):
            if s is not None:
                s.close()

    def add_stream(self, stream: PowerStream) -> None:
        with self._lock:
            old = self.streams.get(stream.source_id)
            self.streams[stream.source_id] = stream
            self.layout_version += 1
            listeners = list(self._stream_listeners)
        if old is not None and old is not stream:
            old.close()
        for fn in listeners:
            fn(stream)

    def on_stream_added(self, fn: Callable[[PowerStream], None]) -> None:
        self._stream_listeners.append(fn)

    def add_series(self, series: SeriesStream) -> None:
        with self._lock:
            old = self.series.get(series.source_id)
            self.series[series.source_id] = series
            self.layout_version += 1
            listeners = list(self._series_listeners)
        if old is not None and old is not series:
            old.close()
        for fn in listeners:
            fn(series)

    def on_series_added(self, fn: Callable[[SeriesStream], None]) -> None:
        self._series_listeners.append(fn)

    def add_scope(self, store: ScopeStore) -> None:
        with self._lock:
            old = self.scopes.get(store.source_id)
            self.scopes[store.source_id] = store
            self.layout_version += 1
            listeners = list(self._scope_listeners)
        if old is not None and old is not store:
            old.close()
        for fn in listeners:
            fn(store)

    def on_scope_added(self, fn: Callable[[ScopeStore], None]) -> None:
        self._scope_listeners.append(fn)

    def scope_ids(self) -> List[str]:
        with self._lock:
            return [sid for sid in self.sources if sid in self.scopes]

    def series_ids(self) -> List[str]:
        with self._lock:
            return [sid for sid in self.sources if sid in self.series]

    def stream_ids(self) -> List[str]:
        with self._lock:
            return [sid for sid, s in self.sources.items() if s.kind in ("ppk2", "otii") and sid in self.streams]

    def uart_ids(self) -> List[str]:
        """Sources whose lines appear in the UART log: dedicated UART sources and sources that capture a UART log
        (an Otii Arc with ``uart_log`` enabled)."""
        with self._lock:
            return [sid for sid, s in self.sources.items() if s.kind == "uart" or s.logs]

    def health_for(self, source_id: str, nominal_rate_hz: float = 0.0) -> SourceHealth:
        with self._lock:
            h = self.health.get(source_id)
            if h is None:
                h = self.health[source_id] = SourceHealth(source_id, nominal_rate_hz)
            return h

    def source_name(self, source_id: str) -> str:
        info = self.sources.get(source_id)
        return info.name if info else source_id

    def source_color(self, source_id: str) -> str:
        info = self.sources.get(source_id)
        return info.color if info else "#aaaaaa"

    # ------------------------------------------------------------------ extent
    def time_extent(self) -> Optional[Tuple[int, int]]:
        lo, hi = None, None
        with self._lock:
            streams = list(self.streams.values()) + list(self.series.values()) + list(self.scopes.values())
        for s in streams:
            r = s.time_range()
            if r:
                lo = r[0] if lo is None else min(lo, r[0])
                hi = r[1] if hi is None else max(hi, r[1])
        log = self.log
        if log is not None and log.end > log.start:
            t0, t1 = log.time_of(log.start), log.time_of(log.end - 1)
            if t0 is not None:
                lo = t0 if lo is None else min(lo, t0)
                hi = t1 if hi is None else max(hi, t1)
        return (lo, hi) if lo is not None else None

    def close(self) -> None:
        for s in list(self.streams.values()) + list(self.series.values()) + list(self.scopes.values()):
            s.close()
        log = self.log
        if log is not None and hasattr(log, "close"):
            log.close()
