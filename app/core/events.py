"""Timestamped events: user markers, annotations, pattern hits, edges, external events."""
from __future__ import annotations

import bisect
import itertools
import threading
from dataclasses import asdict, dataclass, field
from typing import Callable, Dict, Iterable, List, Optional

KIND_MARKER = "marker"          # user point marker
KIND_ANNOTATION = "annotation"  # user span (t_end_ns set) or point note
KIND_PATTERN = "pattern"        # UART text rule hit
KIND_EDGE = "edge"              # logic transition
KIND_EXTERNAL = "external"      # imported / external timestamped event

PERSISTED_KINDS = (KIND_MARKER, KIND_ANNOTATION, KIND_EXTERNAL)


@dataclass
class Event:
    t_ns: int
    kind: str
    label: str = ""
    source_id: str = ""
    t_end_ns: Optional[int] = None
    color: str = ""
    data: Dict = field(default_factory=dict)
    id: int = 0

    def to_dict(self) -> dict:
        return asdict(self)

    @staticmethod
    def from_dict(d: dict) -> "Event":
        return Event(
            t_ns=int(d["t_ns"]), kind=d.get("kind", KIND_MARKER), label=d.get("label", ""),
            source_id=d.get("source_id", ""), t_end_ns=d.get("t_end_ns"),
            color=d.get("color", ""), data=d.get("data") or {}, id=int(d.get("id", 0)),
        )


class EventStore:
    """Time-ordered, thread-safe, bounded event container.

    Persisted kinds (user markers / annotations / external) are never evicted
    by the capacity limit; derived kinds (pattern hits, edges) are evicted
    oldest-first.
    """

    def __init__(self, capacity: int = 200_000) -> None:
        self._lock = threading.RLock()
        self._events: List[Event] = []   # sorted by t_ns (stable)
        self._times: List[int] = []
        self._ids = itertools.count(1)
        self._capacity = capacity
        self.version = 0
        self._listeners: List[Callable[[str, Event], None]] = []

    def add_listener(self, fn: Callable[[str, Event], None]) -> None:
        self._listeners.append(fn)

    def remove_listener(self, fn: Callable[[str, Event], None]) -> None:
        try:
            self._listeners.remove(fn)
        except ValueError:
            pass

    def _notify(self, what: str, ev: Event) -> None:
        for fn in list(self._listeners):
            try:
                fn(what, ev)
            except Exception:
                pass

    def add(self, ev: Event) -> Event:
        with self._lock:
            if not ev.id:
                ev.id = next(self._ids)
            else:
                # keep id counter ahead of loaded ids
                nxt = next(self._ids)
                self._ids = itertools.count(max(nxt, ev.id + 1))
            i = bisect.bisect_right(self._times, ev.t_ns)
            self._times.insert(i, ev.t_ns)
            self._events.insert(i, ev)
            self.version += 1
            self._evict_locked()
        self._notify("add", ev)
        return ev

    def _evict_locked(self) -> None:
        extra = len(self._events) - self._capacity
        if extra <= 0:
            return
        if extra <= 64:                  # the usual case (one add over capacity): drop in place, no full rebuild
            idxs: List[int] = []
            for i, ev in enumerate(self._events):
                if ev.kind not in PERSISTED_KINDS:
                    idxs.append(i)
                    if len(idxs) >= extra:
                        break
            for i in reversed(idxs):
                del self._events[i]
                del self._times[i]
            return
        keep: List[Event] = []
        removed = 0
        for ev in self._events:
            if removed < extra and ev.kind not in PERSISTED_KINDS:
                removed += 1
                continue
            keep.append(ev)
        if removed:
            self._events = keep
            self._times = [e.t_ns for e in keep]

    def remove(self, event_id: int) -> bool:
        with self._lock:
            for i, ev in enumerate(self._events):
                if ev.id == event_id:
                    del self._events[i]
                    del self._times[i]
                    self.version += 1
                    break
            else:
                return False
        self._notify("remove", ev)
        return True

    def update(self, event_id: int, **fields) -> Optional[Event]:
        with self._lock:
            for ev in self._events:
                if ev.id == event_id:
                    for k, v in fields.items():
                        setattr(ev, k, v)
                    # re-sort if time changed
                    self._events.sort(key=lambda e: e.t_ns)
                    self._times = [e.t_ns for e in self._events]
                    self.version += 1
                    break
            else:
                return None
        self._notify("update", ev)
        return ev

    def clear(self, kinds: Optional[Iterable[str]] = None) -> None:
        with self._lock:
            if kinds is None:
                self._events.clear()
                self._times.clear()
            else:
                ks = set(kinds)
                self._events = [e for e in self._events if e.kind not in ks]
                self._times = [e.t_ns for e in self._events]
            self.version += 1

    def query(self, t0_ns: int, t1_ns: int, kinds: Optional[Iterable[str]] = None,
              source_ids: Optional[Iterable[str]] = None, limit: int = 100_000) -> List[Event]:
        ks = set(kinds) if kinds is not None else None
        ss = set(source_ids) if source_ids is not None else None
        with self._lock:
            lo = bisect.bisect_left(self._times, t0_ns)
            hi = bisect.bisect_right(self._times, t1_ns)
            out = []
            for ev in self._events[lo:hi]:
                if ks is not None and ev.kind not in ks:
                    continue
                if ss is not None and ev.source_id not in ss:
                    continue
                out.append(ev)
                if len(out) >= limit:
                    break
            # spans that started before t0 but extend into the window
            if ks is None or KIND_ANNOTATION in ks:
                for ev in itertools.islice(self._events, lo):
                    if ev.t_end_ns is not None and ev.t_end_ns >= t0_ns and (ss is None or ev.source_id in ss):
                        out.append(ev)
            return out

    def all(self, kinds: Optional[Iterable[str]] = None) -> List[Event]:
        ks = set(kinds) if kinds is not None else None
        with self._lock:
            return [e for e in self._events if ks is None or e.kind in ks]

    def nearest(self, t_ns: int, kinds: Optional[Iterable[str]] = None) -> Optional[Event]:
        ks = set(kinds) if kinds is not None else None
        with self._lock:
            i = bisect.bisect_left(self._times, t_ns)
            best, best_d = None, None
            # scan outward a bounded distance for a matching kind
            for j in range(max(0, i - 50), min(len(self._events), i + 50)):
                ev = self._events[j]
                if ks is not None and ev.kind not in ks:
                    continue
                d = abs(ev.t_ns - t_ns)
                if best is None or d < best_d:
                    best, best_d = ev, d
            return best

    def __len__(self) -> int:
        return len(self._events)
