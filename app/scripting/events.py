"""Events: the markers, annotations, pattern hits and device events on the session timeline.

Times are seconds on the session timeline - the one the charts and recordings use; ``now()`` is the present moment on it. Markers and
annotations are persisted events: they are saved in a recording and drawn on the charts like the ones made with the mouse.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ..core.events import KIND_ANNOTATION, KIND_EDGE, KIND_EXTERNAL, KIND_MARKER, KIND_PATTERN, Event
from .runtime import Host, ScriptError, current_host, wait_until

KINDS = {"marker": KIND_MARKER, "annotation": KIND_ANNOTATION, "pattern": KIND_PATTERN, "edge": KIND_EDGE, "external": KIND_EXTERNAL}
DEFAULT_COLOR = "#ffd23f"


@dataclass(frozen=True)
class EventInfo:
    """One event: ``id``, ``t`` (s), ``kind`` (marker / annotation / pattern / edge / external), ``label``, ``source`` (a source id or
    ""), ``end`` (s, for a span), ``color``, ``data`` (what the creator attached)."""
    id: int
    t: float
    kind: str
    label: str = ""
    source: str = ""
    end: Optional[float] = None
    color: str = ""
    data: Dict[str, Any] = field(default_factory=dict)


def _info(ev: Event) -> EventInfo:
    return EventInfo(ev.id, ev.t_ns / 1e9, ev.kind, ev.label, ev.source_id, None if ev.t_end_ns is None else ev.t_end_ns / 1e9,
                     ev.color, dict(ev.data))


def _session(host: Host, session: str):
    sess = host.ctx.session(session)
    if sess is None:
        raise ScriptError(f"there is no session {session!r}")
    return sess


def now() -> float:
    """The present moment on the session timeline, in seconds."""
    return current_host().ctx.live.clock.now() / 1e9


def _kinds(kinds) -> Optional[List[str]]:
    if kinds is None:
        return None
    one = [kinds] if isinstance(kinds, str) else list(kinds)
    bad = [k for k in one if k not in KINDS]
    if bad:
        raise ScriptError(f"unknown event kind(s) {', '.join(map(repr, bad))}; the kinds are {', '.join(KINDS)}")
    return [KINDS[k] for k in one]


def events(kinds=None, since: Optional[float] = None, until: Optional[float] = None, source=None, session: str = "live",
           limit: int = 100_000) -> List[EventInfo]:
    """The events of a session (default the live one), oldest first: only ``kinds`` (a name or a list), between ``since`` and ``until``
    (s), of one ``source`` (a device, name or id)."""
    host = current_host()
    sess = _session(host, session)
    sid = None
    if source is not None:
        from . import devices
        sid = devices.device(source).id
    t0 = -(1 << 62) if since is None else int(since * 1e9)
    t1 = (1 << 62) if until is None else int(until * 1e9)
    found = sess.events.query(t0, t1, _kinds(kinds), None if sid is None else [sid], limit)
    return [_info(e) for e in sorted(found, key=lambda e: e.t_ns)]


def _source_id(source) -> str:
    if source is None:
        return ""
    from . import devices
    return devices.device(source).id


def marker(label: str = "Marker", t: Optional[float] = None, source=None, color: str = DEFAULT_COLOR) -> EventInfo:
    """Put a marker on the timeline at ``t`` (default now), optionally tied to a source."""
    host = current_host()
    t_ns = host.ctx.live.clock.now() if t is None else int(t * 1e9)
    return _info(host.ctx.live.events.add(Event(t_ns=t_ns, kind=KIND_MARKER, label=str(label), source_id=_source_id(source), color=color)))


def annotate(text: str, t: Optional[float] = None, source=None, color: str = DEFAULT_COLOR, y: Optional[float] = None) -> EventInfo:
    """Write a text annotation on the charts at ``t`` (default now). ``y`` is the current in amperes the note sits at on a current
    chart (default: the newest current of ``source`` or of the first PPK2 / Arc)."""
    host = current_host()
    ctx = host.ctx
    sid = _source_id(source)
    if y is None:
        ids = [sid] if sid else ctx.live.stream_ids()
        st = ctx.stream(("live", ids[0])) if ids else None
        rng = st.time_range() if st is not None else None
        ws = st.stats(rng[1] - 50_000_000, rng[1]) if rng else None
        y_ua = float(ws.mean_ua) if ws is not None and ws.mean_ua == ws.mean_ua else 0.0
    else:
        y_ua = float(y) * 1e6
    t_ns = ctx.live.clock.now() if t is None else int(t * 1e9)
    return _info(ctx.live.events.add(Event(t_ns=t_ns, kind=KIND_ANNOTATION, label=str(text), source_id=sid, color=color,
                                           data={"shape": "text", "y": y_ua})))


def remove_event(event) -> bool:
    """Delete an event (an ``EventInfo`` or its id) from the live session."""
    return current_host().ctx.live.events.remove(int(getattr(event, "id", event)))


def wait_event(label: Optional[str] = None, kinds=None, regex: bool = False, timeout: Optional[float] = 10.0,
               since: Optional[float] = None) -> EventInfo:
    """Wait for an event that happens from now on (or after ``since``, s) whose label contains ``label`` (matches it with ``regex``)
    and whose kind is among ``kinds``. Returns it; raises ``TimeoutError``."""
    host = current_host()
    rx = None if label is None else re.compile(label if regex else re.escape(label))
    t0 = (host.ctx.live.clock.now() / 1e9) if since is None else float(since)

    def found():
        for e in events(kinds, since=t0):
            if rx is None or rx.search(e.label):
                return e
        return None
    return wait_until(found, timeout, raise_on_timeout=True, what=f"an event {label!r}" if label else "an event")
