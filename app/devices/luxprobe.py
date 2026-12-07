"""The LuxProbe device: a camera that reads displays, lamps, dials and counters and publishes what it reads as *device properties*.

``LuxProbeDriver`` owns the frame source and the vision pipeline (``app/luxprobe``, no Qt) and is used only by its worker thread, like
every other instrument driver; ``LuxProbeWorker`` runs it as a source of the application:

* every analysed frame appends one row to the source's ``SeriesStream`` - one channel per numeric property (a number, a lamp's state as
  0 / 1 / 2, a bool as 0 / 1; NaN while a region cannot be read) - so every card, chart, recording, script, Prometheus / MQTT publisher
  and the control API sees the values like those of any instrument;
* the typed properties (text, colour names, confidence, age) are in ``worker.state`` / ``manager.luxprobe_state``;
* a region marked ``on_change`` adds a timeline event whenever its reading changes;
* the newest picture and result (for the panel) are in ``worker.view()``.

The profile (the plane's corners and the regions) lives in the source's settings (``LuxProbeParams.probe``) and can be changed while the
device runs (``set_config``); regions that did not change keep their accumulated frames.
"""
from __future__ import annotations

import copy
import functools
import math
import os
import threading
import time
from collections import deque
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

import numpy as np

from ..core.clock import SessionClock
from ..core.errors import DeviceDisconnected, DeviceOpenError, ErrorLog, SourceHealth
from ..core.events import KIND_EXTERNAL, Event
from ..luxprobe import (ConfigError, FrameResult, Pipeline, ProbeConfig, SourceError, create_source, load_plugins, property_specs, source_class,
                        source_kinds, synthetic)
from ..storage.series_stream import Channel, SeriesStream
from .specs import SourceSpec
from .workers import SourceWorker

SIM_OPTIONS = ("fps", "noise", "glare", "mux", "size", "seed")        # what a simulated LuxProbe's ``sim`` settings may give the virtual camera
FPS_WINDOW = 30
PLUGINS_ENV = "AMPERSIFT_LUXPROBE_PLUGINS"                               # set to 0 to leave the user's decoder plugins unloaded


def load_user_plugins() -> List[str]:
    """Load the user's decoder plugins (``~/.ampersift/luxprobe/*.py`` and the entry point group ``ampersift.luxprobe.decoders``) - once, when this module is
    first imported, which is before any saved source is added, so that a profile that uses a plugin's decoder can be read. Returns what was loaded (a plugin
    that failed is named with its error); ``AMPERSIFT_LUXPROBE_PLUGINS=0`` loads nothing."""
    if os.environ.get(PLUGINS_ENV, "1").strip().lower() in ("0", "false", "no", "off"):
        return []
    return load_plugins()


PLUGINS_LOADED = load_user_plugins()


@functools.lru_cache(maxsize=1)
def _demo_profile() -> Dict[str, Any]:
    return synthetic.demo_config().to_dict()


def probe_dict(spec: SourceSpec) -> Dict[str, Any]:
    """The profile of a LuxProbe source as a dict (a simulated one without a profile gets the virtual panel's, which is made once)."""
    probe = spec.luxprobe().probe
    if probe:
        return probe
    return copy.deepcopy(_demo_profile()) if spec.simulated else {}


def probe_config(spec: SourceSpec) -> ProbeConfig:
    """The profile of a LuxProbe source (a simulated one without a profile gets the virtual panel's)."""
    return ProbeConfig.from_dict(probe_dict(spec)) if probe_dict(spec) else ProbeConfig()


def region_count(spec: SourceSpec) -> int:
    """How many regions the profile of a LuxProbe source has."""
    return len(probe_dict(spec).get("rois", []))


def property_channels(spec: SourceSpec) -> List[Channel]:
    """The channels a LuxProbe records: its numeric properties, in the order of the profile."""
    try:
        cfg = probe_config(spec)
    except ConfigError:
        return []
    return [Channel(ps.name, ps.unit) for ps in property_specs(cfg) if ps.numeric]


def make_source(spec: SourceSpec):
    """The frame source a LuxProbe source uses: the virtual camera when simulated, else the backend its settings name."""
    if spec.simulated:
        return create_source("synthetic", **{k: v for k, v in spec.sim.items() if k in SIM_OPTIONS})
    from . import luxprobe_sources                                               # (registers the camera / file sources; no Qt is imported here)
    p = spec.luxprobe()
    if p.backend not in luxprobe_sources.BACKENDS or p.backend not in source_kinds():
        raise DeviceOpenError(f"the camera backend {p.backend!r} is not known", hint=f"The backends are {', '.join(luxprobe_sources.BACKENDS)}.")
    ok, why = source_class(p.backend).availability()
    if not ok:
        raise DeviceOpenError(f"the {p.backend} camera backend is not available: {why}", hint="Choose another source in the LuxProbe's settings.")
    return create_source(p.backend, camera=p.camera, width=p.width, height=p.height, fps=p.fps, lock_exposure=p.lock_exposure, exposure=p.exposure)


class LuxProbeDriver:
    """Source + pipeline of one LuxProbe (used by its worker thread only, apart from ``view`` and ``state`` which any thread may call)."""

    def __init__(self, spec: SourceSpec, clock: SessionClock) -> None:
        self.spec, self.clock = spec, clock
        self.config = probe_config(spec)
        self.pipeline = Pipeline(self.config)
        self.source = make_source(spec)
        self.config_version = 0
        self.info: Dict[str, str] = {}
        self._lock = threading.Lock()
        self._latest: Optional[Tuple[int, np.ndarray, int]] = None          # (sequence number, picture, session time)
        self._result: Optional[FrameResult] = None
        self._arrivals: Deque[float] = deque(maxlen=FPS_WINDOW)
        self._processed: Deque[float] = deque(maxlen=FPS_WINDOW)
        self._last_processed = 0.0
        self.frames = 0
        self.dropped = 0
        self.seq = 0

    # ---- lifecycle
    def open(self) -> None:
        try:
            self.source.open()
        except SourceError as exc:
            raise DeviceOpenError(str(exc), hint=exc.hint) from None
        self.info = dict(self.source.info)

    def close(self) -> None:
        self.source.close()

    # ---- the loop
    def step(self, timeout: float = 0.25) -> Optional[FrameResult]:
        """Read pictures for up to ``timeout`` seconds; return the result of the first one that is due for analysis (the rate is capped at
        ``process_hz``; the pictures in between only refresh what the panel shows). None when no picture came or none was due."""
        end = time.monotonic() + timeout
        while True:
            try:
                frame = self.source.read(max(0.0, min(end - time.monotonic(), 0.25)))
            except SourceError as exc:
                raise DeviceDisconnected(str(exc), hint=exc.hint) from None
            now = time.monotonic()
            if frame is not None:
                self.frames += 1
                self.seq += 1
                self._arrivals.append(now)
                t_ns = self.clock.now()
                with self._lock:
                    self._latest = (self.seq, frame.image, t_ns)
                if now - self._last_processed >= 1.0 / float(self.config.process_hz) - 1e-3:
                    self._last_processed = now
                    result = self.pipeline.process(frame.image, t_ns)
                    self._processed.append(now)
                    with self._lock:
                        self._result = result
                    return result
                self.dropped += 1
            if now >= end:
                return None

    # ---- commands (run on the worker thread)
    def set_config(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Use a new profile now; returns it as stored. Raises ``ConfigError`` for a profile that cannot be used."""
        cfg = ProbeConfig.from_dict(data)
        self.pipeline.set_config(cfg)
        self.config = cfg
        self.config_version += 1
        return cfg.to_dict()

    def teach(self, roi: str, hint: Dict[str, Any]) -> Dict[str, Any]:
        """Teach a region's decoder from the last pictures; returns ``{"updates": the learnt settings, "probe": the whole profile}``."""
        updates = self.pipeline.teach(roi, **hint)
        self.config_version += 1
        return {"updates": updates, "probe": self.config.to_dict()}

    def set_controls(self, values: Dict[str, Any]) -> Dict[str, Any]:
        """Change camera settings (none given: just report them); a source without any refuses a change."""
        return self.source.set_controls(**values) if values else self.source.controls()

    def controls(self) -> Dict[str, Any]:
        return self.source.controls()

    # ---- looking
    def view(self) -> Tuple[Optional[Tuple[int, np.ndarray, int]], Optional[FrameResult]]:
        """``((sequence number, picture, time), newest result)``: what the panel draws. The picture is never modified after it is stored."""
        with self._lock:
            return self._latest, self._result

    @staticmethod
    def _rate(times: Deque[float]) -> float:
        return (len(times) - 1) / (times[-1] - times[0]) if len(times) >= 2 and times[-1] > times[0] else 0.0

    def state(self) -> Dict[str, Any]:
        res = self._result
        latest = self._latest
        size = (int(latest[1].shape[1]), int(latest[1].shape[0])) if latest is not None else None
        props = {n: p.to_dict() for n, p in res.properties.items()} if res is not None else {}
        rois = {r.name: r.to_dict() for r in res.results.values()} if res is not None else {}
        return {"fps": round(self._rate(self._arrivals), 2), "process_fps": round(self._rate(self._processed), 2),
                "latency_ms": round(self.pipeline.ms_avg, 2), "frames": self.frames, "analysed": self.pipeline.frames, "dropped": self.dropped,
                "frame": size, "plane": list(res.plane_size) if res is not None else None, "source": dict(self.info), "error": res.error if res else "",
                "properties": props, "rois": rois, "seq": res.seq if res is not None else 0, "t": res.t_ns / 1e9 if res is not None else 0.0}


class LuxProbeWorker(SourceWorker):
    """Runs a ``LuxProbeDriver`` as a source: analysed frames become rows of the series, changes become events."""

    def __init__(self, spec: SourceSpec, clock: SessionClock, errors: ErrorLog, health: SourceHealth, series: SeriesStream, events,
                 ensure_series: Callable[[List[Channel]], SeriesStream]) -> None:
        super().__init__(spec, clock, errors, health)
        self.series = series
        self.events = events
        self._ensure_series = ensure_series
        self.state: Dict[str, Any] = {}
        self._seen_version = -1
        self._names: List[str] = []

    def _stall_timeout(self) -> float:
        return float(self.spec.luxprobe().stall_timeout_s)

    def _open(self) -> None:
        self.transport = LuxProbeDriver(self.spec, self.clock)
        self.transport.open()
        for k, v in self.transport.info.items():
            self.health.set_note(k, str(v))
        self._seen_version = -1
        self._sync_series()
        self.state = self.transport.state()

    def _close(self) -> None:
        self._drain_commands(DeviceDisconnected("the LuxProbe was disconnected"))
        tr, self.transport = self.transport, None
        if tr is not None:
            tr.close()

    def _sync_series(self) -> None:
        """Make the series carry the channels of the profile (a changed set of regions starts a new series)."""
        drv: LuxProbeDriver = self.transport
        if self._seen_version == drv.config_version:
            return
        self._seen_version = drv.config_version
        specs = [ps for ps in property_specs(drv.config) if ps.numeric]
        self._names = [ps.name for ps in specs]
        self.series = self._ensure_series([Channel(ps.name, ps.unit) for ps in specs])

    def view(self):
        drv = self.transport
        return drv.view() if drv is not None else (None, None)

    def _pump(self) -> None:
        self._drain_commands()
        drv: LuxProbeDriver = self.transport
        self._sync_series()
        res = drv.step(0.25)
        if res is None:
            self.state = drv.state()
            return
        if res.error:
            self.log("warning", "geometry", f"{self.spec.name}: {res.error}", "Set the four corners of the hardware plane again.")
        row = [res.properties[n].numeric() if n in res.properties else math.nan for n in self._names]
        self.series.append(res.t_ns, row)
        self.health.on_samples(1, 8 * len(row), self.clock.now())
        for ch in res.changes:
            roi = drv.config.find(ch["roi"])
            self.events.add(Event(t_ns=ch["t_ns"], kind=KIND_EXTERNAL, label=f"{ch['name']}: {ch['new']}", source_id=self.spec.id,
                                  color=roi.color if roi is not None else "", data={"luxprobe": {"property": ch["name"], "old": ch["old"], "new": ch["new"]}}))
        self.state = drv.state()

    # ---- commands (the base class runs them on this thread: ``command("set_config", dict)`` ...)
