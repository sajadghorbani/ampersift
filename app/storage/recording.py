"""Recording (write) and playback (read) of sessions.  Format: see docs/RECORDING_FORMAT.md.

A recording is a directory of append-only files.  Everything needed to read it
is recoverable from the files themselves, so an interrupted recording (crash,
power loss, disk full) opens with all data that reached the disk.

    manifest.json        versioned header (format_version) + source configs
    power/<id>.f32       float32 LE microamperes, NaN = lost sample
    power/<id>.logic.u8  logic byte per sample (same index space)
    power/<id>.anchors   (idx, t_ns, run) records - the sample time map
    power/<id>.runs.jsonl, power/<id>.losses.jsonl
    power/<id>.L<k>.<field>.bin + <id>.pyr.json   pyramid cache (rebuilt if missing/stale)
    uart/<id>.log + <id>.idx                      timestamped lines
    series/<id>.bin                               readings of a multimeter / power supply: (int64 t_ns, float64 x channels)
    scope/<id>.frames, scope/<id>.roll            oscilloscope frames / roll chunks (JSON header + float32 samples per record)
    events.jsonl, errors.jsonl
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np

from .. import __version__
from ..core.clock import SessionClock
from ..core.errors import ErrorRecord
from ..core.events import PERSISTED_KINDS, Event
from .levels import FileLevelWriter, MemmapArray, MemmapLevel, level_path
from .log_store import IDX_DTYPE, REC_HEADER, FileLogStore
from .power_stream import LossNote, PowerStream, Run
from .pyramid import BLOCK_SIZES, NUM_LEVELS, PyramidBuilder
from .scope_store import ScopeStore, ScopeWriter, open_scope_store
from .series_stream import Channel, SeriesStream
from .session import Session, SourceInfo

FORMAT_NAME = "ippk-recording"
FORMAT_VERSION = 1
ANCHOR_DTYPE = np.dtype([("idx", "<i8"), ("t", "<i8"), ("run", "<i4"), ("pad", "<i4")])

STATE_IDLE, STATE_RECORDING, STATE_PAUSED, STATE_STOPPED, STATE_ERROR = "idle", "recording", "paused", "stopped", "error"


def _safe_name(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", s).strip("_") or "session"


def _atomic_json(path: Path, obj) -> None:
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(obj, indent=2), encoding="utf-8")
    os.replace(tmp, path)


class EventJournal:
    """Append-only journal of user events (add / update / delete), replayed on load."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def append(self, op: str, ev: Optional[Event] = None, event_id: Optional[int] = None) -> None:
        rec = {"op": op}
        if ev is not None:
            rec["event"] = ev.to_dict()
        if event_id is not None:
            rec["id"] = event_id
        with self._lock, open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")

    def load(self) -> List[Event]:
        events: Dict[int, Event] = {}
        if not self.path.exists():
            return []
        with open(self.path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue                       # truncated final line after a crash
                op = rec.get("op")
                if op in ("add", "upd") and "event" in rec:
                    ev = Event.from_dict(rec["event"])
                    events[ev.id] = ev
                elif op == "del":
                    events.pop(int(rec.get("id", -1)), None)
        return sorted(events.values(), key=lambda e: e.t_ns)


class PowerWriter:
    """Writes one stream's samples, logic, time map and pyramid to disk (stream listener)."""

    def __init__(self, directory: Path, stream: PowerStream, on_error: Callable[[str], None]) -> None:
        self.dir = directory
        self.stream = stream
        self.sid = stream.source_id
        self.on_error = on_error
        self.lock = threading.Lock()
        self.failed = False
        self.closed = False
        self.paused = False
        self.file_idx = 0
        self.run_id = -1
        self._run: Optional[Run] = None
        self._new_run_reason: Optional[str] = "record-start"
        self._raw = open(self.dir / f"{self.sid}.f32", "ab")
        self._logic = open(self.dir / f"{self.sid}.logic.u8", "ab") if stream.with_logic else None
        self._anchors = open(self.dir / f"{self.sid}.anchors", "ab")
        self._runs = open(self.dir / f"{self.sid}.runs.jsonl", "a", encoding="utf-8")
        self._losses = open(self.dir / f"{self.sid}.losses.jsonl", "a", encoding="utf-8")
        self.file_idx = self._raw.tell() // 4
        self._levels = [FileLevelWriter(self.dir, self.sid, k, stream.with_logic) for k in range(NUM_LEVELS)]
        self._builder = PyramidBuilder(self._levels, stream.with_logic)

    # -- listener protocol ---------------------------------------------------
    def on_run_begin(self, stream, t_ns, reason) -> None:
        with self.lock:
            self._new_run_reason = reason

    def _start_run(self, t_ns: int) -> None:
        self.run_id += 1
        self._run = Run(self.file_idx, self._new_run_reason or "")
        rec = {"run": self.run_id, "first_idx": self.file_idx, "t_ns": int(t_ns), "reason": self._new_run_reason}
        self._runs.write(json.dumps(rec) + "\n")
        self._new_run_reason = None

    def on_samples(self, stream, idx0, current, logic, t_first_ns) -> None:
        if self.closed:
            return
        if self.paused or self.failed:
            if self.paused:
                self._new_run_reason = self._new_run_reason or "resume"
            return
        try:
            with self.lock:
                if self._new_run_reason is not None or self._run is None:
                    self._start_run(t_first_ns)
                before = len(self._run.a_idx)
                self._run.add_anchor(self.file_idx, t_first_ns, stream.dt_ns, stream.rate_hz)
                if len(self._run.a_idx) > before:
                    self._anchors.write(np.array([(self.file_idx, int(self._run.a_t.view()[-1]), self.run_id, 0)],
                                                 dtype=ANCHOR_DTYPE).tobytes())
                self._raw.write(np.ascontiguousarray(current, dtype="<f4").tobytes())
                if self._logic is not None:
                    self._logic.write(np.ascontiguousarray(logic, dtype=np.uint8).tobytes())
                self._builder.feed(current, logic)
                self.file_idx += len(current)
        except OSError as exc:
            self._fail(exc)

    def on_gap(self, stream, idx0, n) -> None:
        if self.closed or self.paused or self.failed:
            return
        try:
            with self.lock:
                if self._run is None:
                    return
                step = 1 << 18
                left = n
                while left > 0:
                    m = min(left, step)
                    nan = np.full(m, np.nan, dtype=np.float32)
                    self._raw.write(nan.tobytes())
                    lg = np.zeros(m, dtype=np.uint8)
                    if self._logic is not None:
                        self._logic.write(lg.tobytes())
                    self._builder.feed(nan, lg if self._logic is not None else None)
                    self.file_idx += m
                    left -= m
        except OSError as exc:
            self._fail(exc)

    def on_loss(self, stream, note: LossNote) -> None:
        if self.closed or self.paused or self.failed:
            return
        try:
            with self.lock:
                self._losses.write(json.dumps(asdict(note)) + "\n")
        except OSError as exc:
            self._fail(exc)

    # -- control ---------------------------------------------------------------
    def _fail(self, exc: Exception) -> None:
        if not self.failed:
            self.failed = True
            self.on_error(f"Recording of {self.sid} stopped: {exc}")

    def flush(self) -> None:
        failure = None
        with self.lock:
            if self.closed:
                return
            for fh in (self._raw, self._logic, self._anchors, self._runs, self._losses):
                if fh is not None:
                    try:
                        fh.flush()
                    except (OSError, ValueError) as exc:
                        failure = exc
            try:
                for lw in self._levels:
                    lw.flush()
            except (OSError, ValueError) as exc:
                failure = exc
        if failure is not None:
            self._fail(failure)

    def close(self) -> dict:
        self.flush()
        with self.lock:
            self.closed = True
            n = self.file_idx
            for fh in (self._raw, self._logic, self._anchors, self._runs, self._losses):
                if fh is not None:
                    fh.close()
            for lw in self._levels:
                lw.close()
        _atomic_json(self.dir / f"{self.sid}.pyr.json",
                     {"raw_samples": n, "with_logic": self._logic is not None,
                      "levels": [n // b for b in BLOCK_SIZES]})
        return {"samples": n, "runs": self.run_id + 1}


class UartWriter:
    def __init__(self, directory: Path, source_id: str) -> None:
        self.log = open(directory / f"{source_id}.log", "ab")
        self.idx = open(directory / f"{source_id}.idx", "ab")
        self.offset = self.log.tell()
        self.lines = 0

    def write(self, t_ns: int, text: str, flags: int) -> None:
        payload = text.encode("utf-8", errors="replace")
        self.log.write(REC_HEADER.pack(len(payload), int(t_ns), int(flags)) + payload)
        self.idx.write(np.array([(int(t_ns), self.offset)], dtype=IDX_DTYPE).tobytes())
        self.offset += REC_HEADER.size + len(payload)
        self.lines += 1

    def flush(self) -> None:
        self.log.flush()
        self.idx.flush()

    def close(self) -> None:
        self.flush()
        self.log.close()
        self.idx.close()


class SeriesWriter:
    """Writes the readings of one instrument (series listener): records of ``int64 t_ns`` and one float64 per channel."""

    def __init__(self, directory: Path, series: SeriesStream, on_error: Callable[[str], None]) -> None:
        self.series = series
        self.sid = series.source_id
        self.on_error = on_error
        self.dtype = series_dtype(len(series.channels))
        self.lock = threading.Lock()
        self.paused = False
        self.failed = False
        self.closed = False
        self._fh = open(directory / f"{self.sid}.bin", "ab")
        self.rows = self._fh.tell() // self.dtype.itemsize

    def __call__(self, series, idx, t_ns, values) -> None:
        if self.paused or self.failed or self.closed:
            return
        rec = np.empty(len(t_ns), dtype=self.dtype)
        rec["t"] = t_ns
        rec["v"] = values
        with self.lock:
            try:
                self._fh.write(rec.tobytes())
                self.rows += len(rec)
            except (OSError, ValueError) as exc:
                self.failed = True
                self.on_error(f"{self.sid}: {exc}")

    def flush(self) -> None:
        with self.lock:
            if not self.closed:
                try:
                    self._fh.flush()
                except (OSError, ValueError) as exc:
                    self.failed = True
                    self.on_error(f"{self.sid}: {exc}")

    def close(self) -> dict:
        self.flush()
        with self.lock:
            self.closed = True
            self._fh.close()
        return {"rows": self.rows}


def series_dtype(n_channels: int) -> np.dtype:
    return np.dtype([("t", "<i8"), ("v", "<f8", (n_channels,))])


class Recorder:
    """Records a live session (all PPK2 streams and UART logs) to a directory."""

    def __init__(self, session: Session, root_dir, name: str = "", sources_config: Optional[Callable[[], List[dict]]] = None,
                 rules: Optional[Callable[[], List[dict]]] = None, hub=None) -> None:
        self.session = session
        self.root = Path(root_dir)
        self.name = name or session.name
        self.sources_config = sources_config or (lambda: [])
        self.rules = rules or (lambda: [])
        self.hub = hub
        self.state = STATE_IDLE
        self.path: Optional[Path] = None
        self.error = ""
        self._power: Dict[str, PowerWriter] = {}
        self._uart: Dict[str, UartWriter] = {}
        self._series: Dict[str, SeriesWriter] = {}
        self._scope: Dict[str, ScopeWriter] = {}
        self._lock = threading.RLock()
        self._err_lock = threading.Lock()      # separate from _lock: error listeners run under writer locks
        self._journal: Optional[EventJournal] = None
        self._errors_fh = None
        self._flusher: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._segments: List[dict] = []
        self._seg_start: Optional[int] = None
        self._created_wall_ns = 0
        self._manifest_warned_ns = -10 ** 18

    # -------------------------------------------------------------- lifecycle
    def start(self) -> Path:
        with self._lock:
            if self.state in (STATE_RECORDING, STATE_PAUSED):
                raise RuntimeError("already recording")
            stamp = time.strftime("%Y%m%d_%H%M%S")
            self.path = self.root / f"{stamp}_{_safe_name(self.name)}"
            n = 1
            while self.path.exists():
                n += 1
                self.path = self.root / f"{stamp}_{_safe_name(self.name)}_{n}"
            (self.path / "power").mkdir(parents=True)
            (self.path / "uart").mkdir()
            (self.path / "series").mkdir()
            (self.path / "scope").mkdir()
            self._created_wall_ns = time.time_ns()
            self._journal = EventJournal(self.path / "events.jsonl")
            self._errors_fh = open(self.path / "errors.jsonl", "a", encoding="utf-8")
            self.error = ""
            self.state = STATE_RECORDING
            self._seg_start = self.session.clock.now()
            try:
                for st in list(self.session.streams.values()):
                    self._attach_stream(st)
                for se in list(self.session.series.values()):
                    self._attach_series(se)
                for sc in list(self.session.scopes.values()):
                    self._attach_scope(sc)
            except Exception:
                self._rollback_start()
                raise
            self.session.on_stream_added(self._attach_stream)
            self.session.on_series_added(self._attach_series)
            self.session.on_scope_added(self._attach_scope)
            if self.hub is not None:
                self.hub.listeners.append(self._on_log)
            self.session.events.add_listener(self._on_event)
            self.session.errors.add_listener(self._on_error)
            # events that already exist (e.g. markers placed before recording)
            for ev in self.session.events.all(PERSISTED_KINDS):
                self._journal.append("add", ev)
            self._write_manifest("recording")
            self._stop.clear()
            self._flusher = threading.Thread(target=self._flush_loop, name="recorder-flush", daemon=True)
            self._flusher.start()
            return self.path

    def _rollback_start(self) -> None:
        for w in self._power.values():
            w.stream.remove_listener(w)
            try:
                w.close()
            except Exception:
                pass
        self._power.clear()
        for sw in self._series.values():
            sw.series.remove_listener(sw)
            try:
                sw.close()
            except Exception:
                pass
        self._series.clear()
        for sw in self._scope.values():
            sw.store.remove_listener(sw)
            sw.close()
        self._scope.clear()
        if self._errors_fh:
            self._errors_fh.close()
            self._errors_fh = None
        self.state = STATE_IDLE

    def _attach_stream(self, stream: PowerStream) -> None:
        with self._lock:
            if self.state not in (STATE_RECORDING, STATE_PAUSED):
                return
            old = self._power.get(stream.source_id)
            if old is not None:
                if old.stream is stream:
                    return
                # the device's stream was replaced (e.g. sample rate changed): continue with the new one
                old.stream.remove_listener(old)
                old.close()
            w = PowerWriter(self.path / "power", stream, self._report_error)
            w.paused = self.state == STATE_PAUSED
            self._power[stream.source_id] = w
            stream.add_listener(w)

    def _attach_series(self, series: SeriesStream) -> None:
        with self._lock:
            if self.state not in (STATE_RECORDING, STATE_PAUSED):
                return
            old = self._series.get(series.source_id)
            if old is not None:
                if old.series is series:
                    return
                old.series.remove_listener(old)
                old.close()
            w = SeriesWriter(self.path / "series", series, self._report_error)
            w.paused = self.state == STATE_PAUSED
            self._series[series.source_id] = w
            series.add_listener(w)

    def _attach_scope(self, store: ScopeStore) -> None:
        with self._lock:
            if self.state not in (STATE_RECORDING, STATE_PAUSED):
                return
            old = self._scope.get(store.source_id)
            if old is not None:
                if old.store is store:
                    return
                old.store.remove_listener(old)
                old.close()
            meta = store.meta
            w = ScopeWriter(self.path / "scope", store, self._report_error, record_frames=bool(meta.get("record_frames", True)),
                            record_fps=float(meta.get("record_fps", 5.0)))
            w.paused = self.state == STATE_PAUSED
            self._scope[store.source_id] = w
            store.add_listener(w)

    def pause(self) -> None:
        with self._lock:
            if self.state != STATE_RECORDING:
                return
            self.state = STATE_PAUSED
            self._close_segment()
            for w in self._power.values():
                w.paused = True
                w._new_run_reason = "resume"
            for sw in self._series.values():
                sw.paused = True
            for cw in self._scope.values():
                cw.paused = True

    def resume(self) -> None:
        with self._lock:
            if self.state != STATE_PAUSED:
                return
            self.state = STATE_RECORDING
            self._seg_start = self.session.clock.now()
            for w in self._power.values():
                w.paused = False
            for sw in self._series.values():
                sw.paused = False
            for cw in self._scope.values():
                cw.paused = False

    def _close_segment(self) -> None:
        if self._seg_start is not None:
            self._segments.append({"start_ns": self._seg_start, "end_ns": self.session.clock.now()})
            self._seg_start = None

    def stop(self) -> Optional[Path]:
        with self._lock:
            if self.state not in (STATE_RECORDING, STATE_PAUSED, STATE_ERROR):
                return self.path
            self._stop.set()
            self._close_segment()
            for sid, w in list(self._power.items()):
                w.stream.remove_listener(w)
            for sw in self._series.values():
                sw.series.remove_listener(sw)
            for cw in self._scope.values():
                cw.store.remove_listener(cw)
            if self.hub is not None and self._on_log in self.hub.listeners:
                self.hub.listeners.remove(self._on_log)
            self.session.errors.remove_listener(self._on_error)
            summaries = {sid: w.close() for sid, w in self._power.items()}
            summaries.update({sid: sw.close() for sid, sw in self._series.items()})
            summaries.update({sid: cw.close() for sid, cw in self._scope.items()})
            for u in self._uart.values():
                u.close()
            with self._err_lock:
                if self._errors_fh:
                    self._errors_fh.close()
                    self._errors_fh = None
            if self.state != STATE_ERROR:
                self.state = STATE_STOPPED
            self._write_manifest("complete", summaries)
        if self._flusher:
            self._flusher.join(2.0)
        return self.path

    # ------------------------------------------------------------- data feeds
    def _on_log(self, t_ns: int, source_id: str, text: str, flags: int) -> None:
        if self.state != STATE_RECORDING:
            return
        try:
            with self._lock:
                w = self._uart.get(source_id)
                if w is None:
                    w = self._uart[source_id] = UartWriter(self.path / "uart", source_id)
                w.write(t_ns, text, flags)
        except OSError as exc:
            self._report_error(f"Recording of UART {source_id} stopped: {exc}")

    def _on_event(self, what: str, ev: Event) -> None:
        if self.state not in (STATE_RECORDING, STATE_PAUSED) or ev.kind not in PERSISTED_KINDS:
            return
        try:
            if what == "add":
                self._journal.append("add", ev)
            elif what == "update":
                self._journal.append("upd", ev)
            elif what == "remove":
                self._journal.append("del", event_id=ev.id)
        except OSError as exc:
            self._report_error(f"Could not write events: {exc}")

    def _on_error(self, rec: ErrorRecord) -> None:
        try:
            with self._err_lock:       # not _lock: writers report errors under their own locks while stop() holds _lock
                if self._errors_fh:
                    self._errors_fh.write(json.dumps(rec.to_dict()) + "\n")
        except (OSError, ValueError):
            pass

    def _report_error(self, msg: str) -> None:
        self.error = msg
        self.state = STATE_ERROR if self.state in (STATE_RECORDING, STATE_PAUSED) else self.state
        self.session.errors.record(ErrorRecord(self.session.clock.now(), "recorder", "error", "recording_failed", msg,
                                               "Acquisition continues; free disk space or choose another folder and start a new recording."))

    # ------------------------------------------------------------------ misc
    def _flush_loop(self) -> None:
        while not self._stop.wait(1.0):
            try:
                with self._lock:
                    writers = list(self._power.values()) + list(self._series.values()) + list(self._scope.values())
                    uarts = list(self._uart.values())
                for w in writers:
                    w.flush()
                for u in uarts:
                    u.flush()
                with self._lock:
                    if not self._stop.is_set() and self.state in (STATE_RECORDING, STATE_PAUSED):
                        self._write_manifest("recording")
            except Exception:
                pass

    def stats(self) -> dict:
        with self._lock:
            return {"state": self.state, "path": str(self.path) if self.path else "", "error": self.error,
                    "samples": sum(w.file_idx for w in self._power.values()) + sum(w.rows for w in self._series.values()),
                    "lines": sum(u.lines for u in self._uart.values()),
                    "frames": sum(w.frames for w in self._scope.values())}

    def _write_manifest(self, status: str, summaries: Optional[dict] = None) -> None:
        clock = self.session.clock
        sources = []
        cfgs = {c["id"]: c for c in self.sources_config()}
        for sid, info in self.session.sources.items():
            entry = {"id": sid, "kind": info.kind, "name": info.name, "color": info.color,
                     "logs": bool(getattr(info, "logs", False)),
                     "config": cfgs.get(sid, {})}
            st = self.session.streams.get(sid)
            if st is not None:
                entry["power"] = {"rate_hz": st.rate_hz, "with_logic": st.with_logic, "voltage_mv": st.voltage_mv,
                                  "voltage_initial_mv": st.voltage_initial_mv,
                                  "voltage_basis": st.voltage_basis, "meta": st.meta,
                                  "samples_flushed": self._power[sid].file_idx if sid in self._power else 0}
            se = self.session.series.get(sid)
            if se is not None:
                entry["series"] = {"channels": [c.to_dict() for c in se._initial_channels],
                                   "channel_history": [{"t_ns": t, "channels": [c.to_dict() for c in chans]}
                                                       for t, chans in se.channel_history],
                                   "meta": se.meta, "rows_flushed": self._series[sid].rows if sid in self._series else 0}
            sc = self.session.scopes.get(sid)
            if sc is not None:
                cw = self._scope.get(sid)
                entry["scope"] = {"meta": sc.meta, "frames_flushed": cw.frames if cw else 0,
                                  "roll_samples_flushed": cw.roll_samples if cw else 0}
            sources.append(entry)
        manifest = {
            "format": FORMAT_NAME, "format_version": FORMAT_VERSION, "app_version": __version__,
            "name": self.name, "status": status, "created_wall_ns": self._created_wall_ns,
            "clock": {"t0_wall_ns": clock.t0_wall_ns, "t0_perf_ns": clock.t0_perf_ns, "unit": "ns since session start"},
            "segments": self._segments + ([{"start_ns": self._seg_start, "end_ns": None}] if self._seg_start is not None else []),
            "sources": sources, "rules": self.rules(), "summaries": summaries or {},
            "error": self.error,
        }
        try:
            _atomic_json(self.path / "manifest.json", manifest)
        except OSError as exc:
            # transient (antivirus / viewer holding the file): the data files are authoritative, keep recording
            now = self.session.clock.now()
            if now - self._manifest_warned_ns > 10_000_000_000:
                self._manifest_warned_ns = now
                self.session.errors.record(ErrorRecord(now, "recorder", "warning", "manifest_write",
                                                       f"Could not update manifest.json: {exc}",
                                                       "Recording continues; the manifest is rewritten every second."))


# =====================================================================  reading
class RecordingFormatError(Exception):
    pass


def read_manifest(path) -> dict:
    p = Path(path)
    mf = p / "manifest.json"
    if not mf.exists():
        raise RecordingFormatError(f"{p} is not a recording (manifest.json missing)")
    try:
        m = json.loads(mf.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise RecordingFormatError(f"manifest.json is corrupt: {exc}")
    if m.get("format") != FORMAT_NAME:
        raise RecordingFormatError("unrecognised recording format")
    if int(m.get("format_version", 0)) > FORMAT_VERSION:
        raise RecordingFormatError(
            f"recording uses format version {m['format_version']}, newer than this application supports "
            f"({FORMAT_VERSION}). Update the application to open it.")
    return m


def _load_runs(power_dir: Path, sid: str, n_samples: int) -> List[Run]:
    anchors_path = power_dir / f"{sid}.anchors"
    arr = np.empty(0, dtype=ANCHOR_DTYPE)
    if anchors_path.exists():
        n = anchors_path.stat().st_size // ANCHOR_DTYPE.itemsize
        arr = np.fromfile(anchors_path, dtype=ANCHOR_DTYPE, count=n)
        arr = arr[arr["idx"] < n_samples]                 # anchors beyond the samples that reached disk
    reasons: Dict[int, str] = {}
    rp = power_dir / f"{sid}.runs.jsonl"
    if rp.exists():
        for line in rp.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                r = json.loads(line)
                reasons[int(r["run"])] = r.get("reason", "")
            except (ValueError, KeyError):
                continue
    runs: List[Run] = []
    for rid in np.unique(arr["run"]) if len(arr) else []:
        sel = arr[arr["run"] == rid]
        run = Run(int(sel["idx"][0]), reasons.get(int(rid), ""))
        run.a_idx.append(sel["idx"].astype(np.int64))
        run.a_t.append(sel["t"].astype(np.int64))
        runs.append(run)
    runs.sort(key=lambda r: r.first_idx)
    for a, b in zip(runs, runs[1:]):
        a.end_idx = b.first_idx
    if runs:
        runs[-1].end_idx = n_samples
    return runs


def _pyramid_valid(power_dir: Path, sid: str, n: int, with_logic: bool) -> bool:
    meta = power_dir / f"{sid}.pyr.json"
    if not meta.exists():
        return False
    try:
        m = json.loads(meta.read_text())
    except ValueError:
        return False
    if m.get("raw_samples") != n or bool(m.get("with_logic")) != with_logic:
        return False
    from .pyramid import FIELD_DTYPES, LOGIC_FIELDS, POWER_FIELDS
    names = POWER_FIELDS + (LOGIC_FIELDS if with_logic else ())
    for k in range(NUM_LEVELS):
        want = n // BLOCK_SIZES[k]
        for f in names:
            p = level_path(power_dir, sid, k, f)
            if not p.exists() or p.stat().st_size // np.dtype(FIELD_DTYPES[f]).itemsize != want:
                return False
    return True


def rebuild_pyramid(power_dir: Path, sid: str, n: int, with_logic: bool,
                    progress: Optional[Callable[[float], None]] = None,
                    cancel: Optional[Callable[[], bool]] = None) -> bool:
    """(Re)build pyramid files from the raw samples. Returns False if cancelled."""
    raw = power_dir / f"{sid}.f32"
    lgp = power_dir / f"{sid}.logic.u8"
    levels = [FileLevelWriter(power_dir, sid, k, with_logic) for k in range(NUM_LEVELS)]
    builder = PyramidBuilder(levels, with_logic)
    step = 1 << 21
    try:
        with open(raw, "rb") as fr, (open(lgp, "rb") if with_logic else _NullCtx()) as fl:
            done = 0
            while done < n:
                if cancel is not None and cancel():
                    return False
                m = min(step, n - done)
                x = np.fromfile(fr, dtype="<f4", count=m)
                lg = np.fromfile(fl, dtype=np.uint8, count=m) if with_logic else None
                if len(x) < m or (lg is not None and len(lg) < m):
                    m = min(len(x), len(lg) if lg is not None else len(x))
                    x = x[:m]
                    lg = lg[:m] if lg is not None else None
                    n = done + m
                builder.feed(x, lg)
                done += m
                if progress:
                    progress(done / max(1, n))
                if m == 0:
                    break
    finally:
        for lw in levels:
            lw.close()
    _atomic_json(power_dir / f"{sid}.pyr.json", {"raw_samples": n, "with_logic": with_logic,
                                                 "levels": [n // b for b in BLOCK_SIZES]})
    return True


class _NullCtx:
    def __enter__(self):
        return None

    def __exit__(self, *a):
        return False


def open_recording(path, progress: Optional[Callable[[str, float], None]] = None,
                   cancel: Optional[Callable[[], bool]] = None) -> Session:
    """Open a recording read-only (no hardware needed). Repairs interrupted recordings in memory."""
    path = Path(path)
    m = read_manifest(path)
    wall0 = int(m.get("clock", {}).get("t0_wall_ns", 0))
    # id from the full path: recordings made on the same day must not collide, and re-opening one is detectable
    sid = "r" + hashlib.sha1(str(path.resolve()).encode("utf-8")).hexdigest()[:8]
    sess = Session(m.get("name", path.name), SessionClock(0, wall0), kind="recording", session_id=sid)
    sess.path = path
    sess.meta = {"status": m.get("status"), "format_version": m.get("format_version"),
                 "interrupted": m.get("status") != "complete", "rules": m.get("rules", []),
                 "segments": m.get("segments", []), "sources": m.get("sources", []), "app_version": m.get("app_version")}
    power_dir = path / "power"
    uart_files: Dict[str, Tuple[Path, Path]] = {}
    for si, src in enumerate(m.get("sources", [])):
        sid = src["id"]
        lg, ix = path / "uart" / f"{sid}.log", path / "uart" / f"{sid}.idx"
        sess.register_source(SourceInfo(sid, src["kind"], src["name"], src.get("color", "#4aa3ff"),
                                        {"config": src.get("config", {})},
                                        logs=bool(src.get("logs")) or lg.exists()))
        if lg.exists():                                 # a UART source, or an Otii that captured its UART log
            uart_files[sid] = (lg, ix)
        if src["kind"] in ("ppk2", "otii") and "power" in src:
            pw = src["power"]
            raw_path = power_dir / f"{sid}.f32"
            if not raw_path.exists():
                continue
            with_logic = bool(pw.get("with_logic")) and (power_dir / f"{sid}.logic.u8").exists()
            n = raw_path.stat().st_size // 4
            if with_logic:
                n = min(n, (power_dir / f"{sid}.logic.u8").stat().st_size)
            if not _pyramid_valid(power_dir, sid, n, with_logic):
                target = power_dir
                try:
                    ok = rebuild_pyramid(target, sid, n, with_logic,
                                         (lambda f, sid=sid: progress(f"Indexing {src['name']}", f)) if progress else None,
                                         cancel)
                except OSError as exc:
                    raise RecordingFormatError(
                        f"The recording has no usable index for {src['name']} and its folder is read-only "
                        f"({exc}). Copy the recording to a writable location and open it again.")
                if not ok:
                    raise RecordingFormatError("cancelled")
            else:
                target = power_dir
            runs = _load_runs(power_dir, sid, n)
            raw = MemmapArray(raw_path, np.float32, n)
            logic = MemmapArray(power_dir / f"{sid}.logic.u8", np.uint8, n) if with_logic else None
            levels = [MemmapLevel(target, sid, k, with_logic, n // BLOCK_SIZES[k]) for k in range(NUM_LEVELS)]
            losses: List[LossNote] = []
            lp = power_dir / f"{sid}.losses.jsonl"
            if lp.exists():
                for line in lp.read_text(encoding="utf-8", errors="replace").splitlines():
                    try:
                        losses.append(LossNote(**json.loads(line)))
                    except (ValueError, TypeError):
                        continue
            stream = PowerStream(sid, src["name"], pw["rate_hz"], with_logic=with_logic,
                                 voltage_mv=pw.get("voltage_mv"), voltage_basis=pw.get("voltage_basis"),
                                 color=src.get("color", "#4aa3ff"), raw=raw, logic=logic, levels=levels, runs=runs,
                                 losses=losses, meta=pw.get("meta") or {})
            if pw.get("voltage_initial_mv") is not None:
                stream.voltage_initial_mv = pw["voltage_initial_mv"]
            sess.add_stream(stream)
        elif "scope" in src:
            sc = open_scope_store(path / "scope", sid, src["name"], color=src.get("color", "#ffd23f"),
                                  meta=src["scope"].get("meta") or {})
            sess.add_scope(sc)
        elif "series" in src:
            info = src["series"]
            chans = [Channel(c["name"], c["unit"]) for c in info.get("channels", [])]
            bin_path = path / "series" / f"{sid}.bin"
            if chans and bin_path.exists():
                dt = series_dtype(len(chans))
                n = bin_path.stat().st_size // dt.itemsize                  # a trailing partial record is ignored
                data = np.fromfile(bin_path, dtype=dt, count=n)
                ser = SeriesStream(sid, src["name"], chans, color=src.get("color", "#4aa3ff"), meta=info.get("meta") or {},
                                   keep_all=True)
                ser.extend(data["t"], data["v"])
                ser.restore_channels(chans, [(h["t_ns"], [Channel(c["name"], c["unit"]) for c in h["channels"]])
                                             for h in info.get("channel_history", [])])
                sess.add_series(ser)
    sess.log = FileLogStore(uart_files)
    ev_path = path / "events.jsonl"
    for ev in EventJournal(ev_path).load():
        sess.events.add(ev)
        if ev.data.get("voltage_step") and ev.source_id in sess.streams:        # a programmed supply: restore its timeline
            sess.streams[ev.source_id].note_voltage(ev.t_ns, float(ev.data["voltage_mv"]))
    ep = path / "errors.jsonl"
    if ep.exists():
        for line in ep.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                sess.errors.record(ErrorRecord(**json.loads(line)))
            except (ValueError, TypeError):
                continue
    # annotations added while viewing are persisted next to the recording (if writable)
    if os.access(path, os.W_OK):
        journal = EventJournal(ev_path)

        def persist(what, ev, journal=journal):
            if ev.kind not in PERSISTED_KINDS:
                return
            try:
                if what == "add":
                    journal.append("add", ev)
                elif what == "update":
                    journal.append("upd", ev)
                elif what == "remove":
                    journal.append("del", event_id=ev.id)
            except OSError:
                pass

        sess.events.add_listener(persist)
    return sess
