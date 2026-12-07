"""What the application publishes: one snapshot of its numbers - the newest value of every channel, the state of every device, counters - taken on the GUI
thread (the UART field tracker belongs to it) and turned into the text formats of the two publishers: Prometheus exposition and MQTT messages. No network here."""
from __future__ import annotations

import json
import math
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Tuple

from .. import __version__
from ..core.errors import SourceState
from ..ui.channels import ChannelData, list_channels

CONNECTED = (SourceState.RUNNING, SourceState.STALLED)
KIND_NAMES = {"p": "power", "s": "series", "u": "uart_field", "v": "signal"}      # (the channel kinds of ui.channels, spelled out)


@dataclass
class Sample:
    """One number to publish: a metric ``name`` with ``labels``, its ``value`` and, for Prometheus, its ``help`` text and ``kind`` (gauge / counter)."""
    name: str
    labels: Dict[str, str]
    value: float
    help: str = ""
    kind: str = "gauge"


@dataclass
class Snapshot:
    samples: List[Sample] = field(default_factory=list)
    channels: List[Dict[str, Any]] = field(default_factory=list)          # the channels with a value: source, channel, unit, kind, value, age
    devices: List[Dict[str, Any]] = field(default_factory=list)           # source, id, kind, state, up
    t: float = 0.0


def collect(ctx) -> Snapshot:
    """Take the snapshot (call it on the GUI thread, e.g. through ``host.call_gui``)."""
    snap = Snapshot(t=time.time())
    add = snap.samples.append
    add(Sample("ampersift_up", {}, 1.0, "1 while the application runs"))
    add(Sample("ampersift_info", {"version": __version__}, 1.0, "the application version"))
    now = ctx.manager.clock.now()
    for spec in list(ctx.manager.specs.values()):
        try:
            h = ctx.manager.session.health_for(spec.id).snapshot(now)
        except Exception:                                                  # noqa: BLE001  (a source that is being removed)
            continue
        labels = {"source": spec.name, "source_id": spec.id, "kind": spec.kind}
        up = h.state in CONNECTED
        snap.devices.append({"source": spec.name, "id": spec.id, "kind": spec.kind, "state": h.state.value, "up": up})
        add(Sample("ampersift_device_up", labels, 1.0 if up else 0.0, "1 when the source is connected and delivering"))
        add(Sample("ampersift_device_samples_total", labels, float(h.samples_total), "readings or frames received", "counter"))
        add(Sample("ampersift_device_lines_total", labels, float(h.lines_total), "UART lines received", "counter"))
        add(Sample("ampersift_device_dropped_total", labels, float(h.dropped_exact + h.dropped_estimated), "readings lost", "counter"))
    for sid, store in list(ctx.live.scopes.items()):
        spec = ctx.manager.specs.get(sid)
        add(Sample("ampersift_scope_frames_total", {"source": spec.name if spec else sid, "source_id": sid}, float(store.frames_total), "oscilloscope frames received", "counter"))
    for info in list_channels(ctx):
        if info.session != "live":
            continue
        try:
            got = ChannelData(ctx, info).latest()
        except Exception:                                                  # noqa: BLE001
            continue
        if got is None or not math.isfinite(got[1]):
            continue
        kind = KIND_NAMES.get(info.kind, info.kind)
        labels = {"source": info.source_name, "source_id": info.source, "channel": info.name, "unit": info.unit, "kind": kind}
        add(Sample("ampersift_channel_value", labels, float(got[1]), "the newest value of a channel, in its unit"))
        add(Sample("ampersift_channel_age_seconds", labels, float(got[0]), "how long ago that value arrived"))
        snap.channels.append({"source": info.source_name, "source_id": info.source, "channel": info.name, "unit": info.unit, "kind": kind, "value": float(got[1]), "age": float(got[0])})
    counts: Dict[str, int] = {}
    for ev in ctx.live.events.all():
        counts[ev.kind] = counts.get(ev.kind, 0) + 1
    for kind, n in sorted(counts.items()):
        add(Sample("ampersift_events", {"kind": kind}, float(n), "events on the timeline"))
    add(Sample("ampersift_recording_active", {}, 1.0 if ctx.recording_state() in ("recording", "paused") else 0.0, "1 while a recording is being made"))
    captures = getattr(ctx, "captures", None)
    if captures is not None:
        for rule in captures.rules:
            add(Sample("ampersift_capture_fires_total", {"rule": rule.name}, float(captures.fires(rule.id)), "times a capture rule fired", "counter"))
    return snap


def _label_value(v: str) -> str:
    return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def prometheus_text(snap: Snapshot) -> str:
    """The snapshot in the Prometheus text exposition format (version 0.0.4): ``# HELP`` and ``# TYPE`` once per metric, then its samples."""
    out: List[str] = []
    seen = set()
    for s in snap.samples:
        if s.name not in seen:
            seen.add(s.name)
            if s.help:
                out.append(f"# HELP {s.name} {s.help}")
            out.append(f"# TYPE {s.name} {s.kind}")
        labels = ",".join(f'{k}="{_label_value(v)}"' for k, v in s.labels.items())
        value = repr(float(s.value)) if math.isfinite(s.value) else ("NaN" if math.isnan(s.value) else "+Inf" if s.value > 0 else "-Inf")
        out.append(f"{s.name}{'{' + labels + '}' if labels else ''} {value}")
    return "\n".join(out) + "\n"


_BAD_TOPIC = re.compile(r"[/+#\x00]")


def topic_part(text: str) -> str:
    """A name as one level of an MQTT topic: no ``/``, ``+``, ``#`` or NUL in it."""
    return _BAD_TOPIC.sub("_", str(text)).strip() or "_"


def mqtt_messages(snap: Snapshot, prefix: str) -> List[Tuple[str, bytes]]:
    """``(topic, payload)`` for each channel (``<prefix>/channel/<source>/<channel>``: JSON with ``value``, ``unit``, ``t``, ``age``) and each device
    (``<prefix>/device/<source>/state``: the state as text)."""
    out: List[Tuple[str, bytes]] = []
    for c in snap.channels:
        payload = {"value": c["value"], "unit": c["unit"], "t": snap.t, "age": c["age"], "source": c["source"], "channel": c["channel"], "kind": c["kind"]}
        out.append((f"{prefix}/channel/{topic_part(c['source'])}/{topic_part(c['channel'])}", json.dumps(payload).encode("utf-8")))
    for d in snap.devices:
        out.append((f"{prefix}/device/{topic_part(d['source'])}/state", d["state"].encode("utf-8")))
    return out
